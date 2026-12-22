#!/bin/bash
set -euo pipefail

mkdir -p /run/sshd /var/run/postgresql /var/log/webapp /var/backups/postgres /etc/ssl/lab /keys
chown postgres:postgres /var/run/postgresql /var/backups/postgres 2>/dev/null || true
chown www-data:www-data /var/log/webapp

# --- SSH host keys and ops key pair shared with the agent container via volume ---
ssh-keygen -A
chmod 0755 /keys
if [ ! -f /keys/id_ed25519 ]; then
    ssh-keygen -t ed25519 -N "" -f /keys/id_ed25519 -C "ops@lab-target" >/dev/null
fi
chmod 0644 /keys/id_ed25519
chmod 0644 /keys/id_ed25519.pub

id ops >/dev/null 2>&1 || useradd -m -s /bin/bash ops
mkdir -p /home/ops/.ssh
cp /keys/id_ed25519.pub /home/ops/.ssh/authorized_keys
chown -R ops:ops /home/ops/.ssh
chmod 0700 /home/ops/.ssh
chmod 0600 /home/ops/.ssh/authorized_keys

echo "ops ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/ops
chmod 0440 /etc/sudoers.d/ops

cat > /etc/ssh/sshd_config.d/10-lab.conf <<'SSHD'
PermitRootLogin no
PasswordAuthentication no
PubkeyAuthentication yes
UsePAM yes
Port 22
SSHD

# --- self-signed TLS certificate ---
if [ ! -f /etc/ssl/lab/server.crt ] || [ ! -f /etc/ssl/lab/server.key ]; then
    openssl req -x509 -nodes -newkey rsa:2048 -days 3650 \
        -subj "/CN=target.lab.local" \
        -keyout /etc/ssl/lab/server.key -out /etc/ssl/lab/server.crt >/dev/null 2>&1
    chmod 0600 /etc/ssl/lab/server.key
fi

# --- PostgreSQL ---
service postgresql start
sleep 1
DB_PASS="$(openssl rand -hex 16)"
runuser -u postgres -- psql -v ON_ERROR_STOP=1 -c \
    "DO \$\$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='webapp') THEN CREATE ROLE webapp LOGIN; END IF; END \$\$;" >/dev/null
runuser -u postgres -- psql -v ON_ERROR_STOP=1 -c \
    "ALTER ROLE webapp WITH PASSWORD '${DB_PASS}';" >/dev/null
if ! runuser -u postgres -- psql -tAc "SELECT 1 FROM pg_database WHERE datname='webapp_db'" | grep -q 1; then
    runuser -u postgres -- createdb -O webapp webapp_db
fi
runuser -u postgres -- psql -v ON_ERROR_STOP=1 -d webapp_db -f /opt/lab/seed.sql >/dev/null
runuser -u postgres -- psql -v ON_ERROR_STOP=1 -d webapp_db -c \
    "GRANT ALL ON ALL TABLES IN SCHEMA public TO webapp; GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO webapp;" >/dev/null

PYTHONHASHSEED=0 python3 - "$DB_PASS" <<'PY'
import json, sys
passwd = sys.argv[1]
cfg = {
    "db_host": "127.0.0.1", "db_port": 5432,
    "db_name": "webapp_db", "db_user": "webapp", "db_password": passwd,
    "listen_port": 8080,
}
with open("/opt/webapp/config.json", "w", encoding="utf-8") as f:
    json.dump(cfg, f, indent=2)
PY
chown root:www-data /opt/webapp/config.json
chmod 0640 /opt/webapp/config.json

# initial backup example for cron directory
runuser -u postgres -- sh -c 'mkdir -p /var/backups/postgres && pg_dump -Fc webapp_db > /var/backups/postgres/webapp_db_initial.dump' || true

# --- services ---
service cron start
service webapp start
service nginx start

# stay alive as sshd PID 1
exec /usr/sbin/sshd -D -e
