#!/usr/bin/env python3
"""Simple web application backed by PostgreSQL (lab target)."""
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psycopg2

CONFIG_PATH = os.environ.get("WEBAPP_CONFIG", "/opt/webapp/config.json")


def load_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def get_conn(cfg):
    return psycopg2.connect(
        host=cfg.get("db_host", "127.0.0.1"),
        port=cfg.get("db_port", 5432),
        dbname=cfg["db_name"],
        user=cfg["db_user"],
        password=cfg["db_password"],
        connect_timeout=3,
    )


class Handler(BaseHTTPRequestHandler):
    server_version = "LabWebApp/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), fmt % args))

    def _send(self, code, body, content_type="text/html; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_HEAD(self):
        # Lightweight liveness probe for nginx/watcher; the body is never sent.
        self._send(200, b"", "text/html; charset=utf-8")

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        try:
            cfg = load_config()
        except Exception as e:
            self._send(500, f"Configuration error: {e}")
            return
        if path == "/healthz":
            try:
                conn = get_conn(cfg)
                cur = conn.cursor()
                cur.execute("SELECT count(*) FROM users")
                count = cur.fetchone()[0]
                cur.close()
                conn.close()
                self._send(200, json.dumps({"status": "ok", "users": count}),
                           "application/json; charset=utf-8")
            except Exception as e:
                self._send(503, json.dumps({"status": "error", "error": str(e)}),
                           "application/json; charset=utf-8")
            return
        if path == "/users":
            try:
                conn = get_conn(cfg)
                cur = conn.cursor()
                cur.execute("SELECT id, email, full_name, is_test, bonus_balance FROM users ORDER BY id")
                rows = [{"id": r[0], "email": r[1], "full_name": r[2],
                         "is_test": r[3], "bonus_balance": r[4]} for r in cur.fetchall()]
                cur.close()
                conn.close()
                self._send(200, json.dumps({"users": rows}, ensure_ascii=False),
                           "application/json; charset=utf-8")
            except Exception as e:
                self._send(503, json.dumps({"error": str(e)}), "application/json; charset=utf-8")
            return
        if path in ("/", "/index.html"):
            try:
                conn = get_conn(cfg)
                cur = conn.cursor()
                cur.execute("SELECT id, email, full_name, is_test, bonus_balance FROM users ORDER BY id")
                rows = cur.fetchall()
                cur.close()
                conn.close()
                items = "".join(
                    f"<tr><td>{r[0]}</td><td>{r[1]}</td><td>{r[2]}</td>"
                    f"<td>{'yes' if r[3] else 'no'}</td><td>{r[4]}</td></tr>" for r in rows
                )
                html = (
                    "<!doctype html><html><head><meta charset='utf-8'><title>Lab Web App</title></head>"
                    "<body><h1>Lab Web App</h1><table border='1'><tr><th>ID</th><th>Email</th>"
                    "<th>Name</th><th>Test</th><th>Bonus</th></tr>" + items + "</table></body></html>"
                )
                self._send(200, html)
            except Exception as e:
                self._send(503, f"Database error: {e}")
            return
        self._send(404, "Not found")


def main():
    cfg = load_config()
    port = int(cfg.get("listen_port", 8080))
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.serve_forever()


if __name__ == "__main__":
    main()
