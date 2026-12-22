FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
        openssh-server sudo nginx postgresql postgresql-contrib \
        python3 python3-psycopg2 cron curl ca-certificates openssl \
        iproute2 procps less cron logrotate \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --shell /bin/bash ops

COPY webapp /opt/webapp
COPY nginx/site.conf /etc/nginx/sites-available/webapp.conf
COPY nginx/remove-default.sh /opt/lab/remove-default.sh
COPY sql/seed.sql /opt/lab/seed.sql
COPY cron/dbbackup /etc/cron.d/dbbackup
COPY init/webapp-init /etc/init.d/webapp
COPY entrypoint.sh /usr/local/bin/lab-entrypoint.sh

RUN chmod 0755 /etc/init.d/webapp /usr/local/bin/lab-entrypoint.sh /opt/lab/remove-default.sh \
    && chmod 0644 /etc/cron.d/dbbackup \
    && chmod 0644 /etc/nginx/sites-available/webapp.conf \
    && ln -sf /etc/nginx/sites-available/webapp.conf /etc/nginx/sites-enabled/webapp.conf \
    && rm -f /etc/nginx/sites-enabled/default \
    && chown -R root:root /opt/webapp \
    && chmod 0755 /opt/webapp/app.py \
    && mkdir -p /var/log/webapp /var/backups/postgres /etc/ssl/lab /keys /run/sshd \
    && chown www-data:www-data /var/log/webapp

EXPOSE 22 80 443

ENTRYPOINT ["/usr/local/bin/lab-entrypoint.sh"]
