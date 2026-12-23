"""Web channel: browser UI + JSON API over the same Task API as CLI/Telegram.

Every action calls db.create_task / approve_task / reject_task / reply_task, so
the web channel cannot bypass the approval gate in orchestrator.py.
"""
import base64
import hmac
import html
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import db
from .config import Config
from .journal import log_event

MAX_FORM_BYTES = 64 * 1024

FEEDBACK = {
    "created": ("ok", "Задача создана."),
    "approved": ("ok", "План одобрен."),
    "rejected": ("ok", "План отклонён."),
    "replied": ("ok", "Ответ передан агенту."),
}


def _esc(value) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


class WebChannel(threading.Thread):
    def __init__(self, cfg: Config):
        super().__init__(daemon=True, name="web")
        self.cfg = cfg
        self.stop_event = threading.Event()
        handler = _make_handler(cfg)
        self.httpd = ThreadingHTTPServer((cfg.web_host, cfg.web_port), handler)
        self.httpd.daemon_threads = True

    @property
    def address(self):
        return self.httpd.server_address

    def run(self):
        try:
            self.httpd.serve_forever(poll_interval=0.5)
        except Exception as e:
            log_event("", "system", "result", f"web server error: {e}")
        finally:
            try:
                self.httpd.server_close()
            except Exception:
                pass

    def stop(self):
        self.stop_event.set()
        try:
            self.httpd.shutdown()
        except Exception:
            pass


def _make_handler(cfg: Config):
    class Handler(BaseHTTPRequestHandler):
        server_version = "OpsAgentWeb/1.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            # Keep request logs out of stdout; errors are journaled by callers.
            pass

        # ---------- helpers ----------
        def _authorized(self):
            if not cfg.web_password:
                return True
            header = self.headers.get("Authorization", "")
            if not header.startswith("Basic "):
                return False
            try:
                decoded = base64.b64decode(header[6:].strip()).decode("utf-8")
            except Exception:
                return False
            user, sep, password = decoded.partition(":")
            if not sep:
                return False
            return (hmac.compare_digest(user, cfg.web_user or "") and
                    hmac.compare_digest(password, cfg.web_password))

        def _require_auth(self):
            if self._authorized():
                return True
            body = b"Authentication required\n"
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="ops-agent", charset="UTF-8"')
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return False

        def _send(self, code, body, content_type):
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _html(self, body, code=200):
            self._send(code, body, "text/html; charset=utf-8")

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj, ensure_ascii=False),
                       "application/json; charset=utf-8")

        def _redirect(self, location):
            self.send_response(303)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _read_form(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if length < 0 or length > MAX_FORM_BYTES:
                raise ValueError("слишком большой запрос")
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            parsed = urllib.parse.parse_qs(raw, keep_blank_values=True)
            return {k: (v[0] if v else "") for k, v in parsed.items()}

        # ---------- GET ----------
        def do_GET(self):
            if self.path.split("?", 1)[0] == "/healthz":
                self._json({"status": "ok"})
                return
            if not self._require_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)
            if path in ("/", "/index.html"):
                self._dashboard(query)
                return
            if path == "/api/tasks":
                self._json(db.list_tasks())
                return
            if path.startswith("/api/tasks/"):
                tid = path.rsplit("/", 1)[-1]
                try:
                    task = db.get_task(tid, full=True)
                except Exception:
                    task = None
                if task is None:
                    self._json({"error": f"task {tid} not found"}, 404)
                else:
                    self._json(task)
                return
            self._html("<h1>404</h1>", 404)

        # ---------- POST ----------
        def do_POST(self):
            if not self._require_auth():
                return
            path = urllib.parse.urlparse(self.path).path
            try:
                form = self._read_form()
            except Exception as e:
                self._json({"error": str(e)}, 400)
                return
            try:
                if path == "/ask":
                    text = (form.get("text") or "").strip()
                    if not text:
                        raise ValueError("текст задачи пуст")
                    tid = db.create_task(text, source="human")
                    self._redirect(f"/?notice=created&task={urllib.parse.quote(tid)}")
                elif path == "/approve":
                    tid = (form.get("id") or "").strip()
                    db.approve_task(tid)
                    self._redirect(f"/?notice=approved&task={urllib.parse.quote(tid)}")
                elif path == "/reject":
                    tid = (form.get("id") or "").strip()
                    reason = (form.get("reason") or "").strip()
                    if not reason:
                        raise ValueError("причина отклонения пуста")
                    db.reject_task(tid, reason)
                    self._redirect(f"/?notice=rejected&task={urllib.parse.quote(tid)}")
                elif path == "/reply":
                    tid = (form.get("id") or "").strip()
                    text = (form.get("text") or "").strip()
                    if not text:
                        raise ValueError("текст ответа пуст")
                    db.reply_task(tid, text)
                    self._redirect(f"/?notice=replied&task={urllib.parse.quote(tid)}")
                else:
                    self._json({"error": "not found"}, 404)
            except Exception as e:
                log_event("", "system", "result", f"web action error ({path}): {e}")
                self._redirect("/?error=" + urllib.parse.quote(str(e)))

        # ---------- dashboard ----------
        def _dashboard(self, query):
            error = (query.get("error") or [""])[0]
            notice = (query.get("notice") or [""])[0]
            auto = (query.get("auto") or [""])[0] == "1"
            tasks = db.list_tasks()
            task_blocks = []
            for t in reversed(tasks):
                full = db.get_task(t["id"], full=True) or t
                tid = t["id"]
                state = t["state"]
                request = full.get("request", "")
                message = t.get("message", "")
                usage = full.get("usage") or {}
                plan = full.get("plan")
                plan_id = full.get("plan_id")
                approved_id = full.get("approved_plan_id")
                backup = full.get("backup_path") or ""
                controls = []
                if state == "awaiting_approval":
                    controls.append(f'''
                    <div class="actions">
                      <form method="post" action="/approve" class="inline">
                        <input type="hidden" name="id" value="{_esc(tid)}">
                        <button class="approve" type="submit">Одобрить план</button>
                      </form>
                      <form method="post" action="/reject" class="inline reject-form">
                        <input type="hidden" name="id" value="{_esc(tid)}">
                        <input type="text" name="reason" placeholder="Причина отклонения" required>
                        <button class="reject" type="submit">Отклонить</button>
                      </form>
                    </div>''')
                elif state == "awaiting_reply":
                    controls.append(f'''
                    <div class="actions">
                      <form method="post" action="/reply" class="reply-form">
                        <input type="hidden" name="id" value="{_esc(tid)}">
                        <input type="text" name="text" placeholder="Ответ агенту" required>
                        <button type="submit">Ответить</button>
                      </form>
                    </div>''')
                plan_block = ""
                if plan:
                    plan_block = f'''
                    <details>
                      <summary>План { _esc(plan_id or '') } (JSON)</summary>
                      <pre>{_esc(json.dumps(plan, ensure_ascii=False, indent=2))}</pre>
                    </details>'''
                meta_bits = [f"источник: {_esc(full.get('source',''))}"]
                if usage.get("total_tokens"):
                    meta_bits.append(f"токены: {_esc(usage.get('total_tokens'))}")
                if backup:
                    meta_bits.append(f"backup: {_esc(backup)}")
                if approved_id:
                    meta_bits.append(f"одобрен план: {_esc(approved_id)}")
                task_blocks.append(f'''
                <article class="task state-{_esc(state)}">
                  <header>
                    <span class="tid">#{_esc(tid)}</span>
                    <span class="badge">{_esc(state)}</span>
                    <span class="meta">{' · '.join(meta_bits)}</span>
                  </header>
                  <div class="request"><b>Задача:</b> {_esc(request)}</div>
                  <pre class="message">{_esc(message)}</pre>
                  {plan_block}
                  {''.join(controls)}
                </article>''')
            if not task_blocks:
                task_blocks.append('<p class="empty">Задач пока нет. Создайте первую задачу выше.</p>')

            flash = ""
            if notice and notice in FEEDBACK:
                kind, text = FEEDBACK[notice]
                task_ref = _esc((query.get("task") or [""])[0])
                suffix = f" (задача #{task_ref})" if task_ref else ""
                flash = f'<div class="flash {kind}">{_esc(text)}{suffix}</div>'
            if error:
                flash = f'<div class="flash error">Ошибка: {_esc(error)}</div>'

            refresh = '<meta http-equiv="refresh" content="5">' if auto else ""
            toggle = ('<a href="/">Выключить автообновление</a>' if auto
                      else '<a href="/?auto=1">Включить автообновление (5с)</a>')
            page = f'''<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{refresh}
<title>Ops-агент — панель дежурного</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ font-family: system-ui, -apple-system, "Segoe UI", sans-serif; max-width: 1000px;
         margin: 0 auto; padding: 20px; background: #f5f6f8; color: #1e2329; }}
  h1 {{ margin: 0 0 4px; font-size: 24px; }}
  .sub {{ color: #5b6675; margin-bottom: 18px; font-size: 14px; }}
  .card, .task {{ background: #fff; border: 1px solid #d9dee5; border-radius: 10px;
                 padding: 16px; margin-bottom: 14px; }}
  .task.state-done {{ border-left: 5px solid #2e7d32; }}
  .task.state-failed {{ border-left: 5px solid #c62828; }}
  .task.state-awaiting_approval {{ border-left: 5px solid #ef6c00; }}
  .task.state-awaiting_reply {{ border-left: 5px solid #6a1b9a; }}
  .task.state-investigating, .task.state-executing, .task.state-verifying {{ border-left: 5px solid #1565c0; }}
  .task header {{ display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-bottom: 8px; }}
  .tid {{ font-weight: 700; font-size: 18px; }}
  .badge {{ background: #e8edf4; border-radius: 999px; padding: 2px 10px; font-size: 13px; }}
  .meta {{ color: #687384; font-size: 12px; }}
  textarea {{ width: 100%; min-height: 80px; box-sizing: border-box; padding: 10px;
             border: 1px solid #b9c2ce; border-radius: 8px; font: inherit; }}
  input[type=text] {{ padding: 8px; border: 1px solid #b9c2ce; border-radius: 6px;
                     font: inherit; min-width: 220px; }}
  button {{ padding: 8px 14px; border: 0; border-radius: 6px; cursor: pointer;
            background: #1565c0; color: #fff; font: inherit; }}
  button.approve {{ background: #2e7d32; }}
  button.reject {{ background: #c62828; }}
  .actions {{ display: flex; flex-wrap: wrap; gap: 10px; margin-top: 10px; align-items: center; }}
  form.inline {{ display: inline-flex; gap: 8px; align-items: center; flex-wrap: wrap; }}
  .request {{ margin-bottom: 8px; }}
  pre.message {{ white-space: pre-wrap; word-break: break-word; background: #f7f9fb;
                border: 1px solid #e2e7ee; border-radius: 6px; padding: 10px;
                max-height: 360px; overflow: auto; font-size: 13px; }}
  details {{ margin-top: 8px; }}
  details pre {{ background: #f7f9fb; border: 1px solid #e2e7ee; border-radius: 6px;
                padding: 10px; overflow: auto; font-size: 12px; max-height: 300px; }}
  .flash {{ padding: 10px 14px; border-radius: 8px; margin-bottom: 14px; }}
  .flash.ok {{ background: #e8f5e9; border: 1px solid #a5d6a7; }}
  .flash.error {{ background: #ffebee; border: 1px solid #ef9a9a; }}
  .topline {{ display: flex; justify-content: space-between; gap: 10px; flex-wrap: wrap; align-items: center; }}
  a {{ color: #1565c0; }}
  .empty {{ color: #687384; }}
</style>
</head>
<body>
  <div class="topline">
    <div>
      <h1>Ops-агент — панель дежурного</h1>
      <div class="sub">Постановка задач, чтение диагноза/плана, одобрение или отклонение.
        CLI: <code>docker compose exec agent status</code></div>
    </div>
    <div><a href="/">Обновить</a> · {toggle}</div>
  </div>
  {flash}
  <section class="card">
    <form method="post" action="/ask">
      <label for="task-text"><b>Новая задача</b> (например: «Сайт не открывается» или
        «Удали тестовых пользователей»)</label>
      <textarea id="task-text" name="text" required placeholder="Опишите задачу дежурного..."></textarea>
      <div style="margin-top:10px"><button type="submit">Поставить задачу</button></div>
    </form>
  </section>
  <h2 style="font-size:18px">Задачи</h2>
  {''.join(task_blocks)}
</body>
</html>'''
            self._html(page)

    return Handler


def start_web(cfg: Config):
    if not cfg.web_enabled:
        return None
    try:
        srv = WebChannel(cfg)
    except Exception as e:
        log_event("", "system", "result", f"web channel failed to start on {cfg.web_host}:{cfg.web_port}: {e}")
        return None
    srv.start()
    log_event("", "system", "result", f"web channel listening on {cfg.web_host}:{cfg.web_port}")
    return srv
