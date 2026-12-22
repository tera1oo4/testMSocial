"""Telegram channel (optional). Uses the same db task API as the CLI."""
import json
import threading
import time
import urllib.parse
import urllib.request

from . import db
from .config import Config
from .journal import log_event

API_BASE = "https://api.telegram.org"


class TelegramChannel(threading.Thread):
    def __init__(self, cfg: Config):
        super().__init__(daemon=True, name="telegram")
        self.cfg = cfg
        self.stop_event = threading.Event()
        self.offset = db.kv_get("telegram_offset", 0) or 0

    def api(self, method, params=None, timeout=30):
        url = f"{API_BASE}/bot{self.cfg.telegram_token}/{method}"
        data = json.dumps(params or {}).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def send(self, text):
        chunks = [text[i:i + 3800] for i in range(0, len(text), 3800)] or [text]
        for chunk in chunks:
            try:
                self.api("sendMessage", {"chat_id": self.cfg.telegram_chat_id, "text": chunk})
            except Exception as e:
                log_event("", "system", "result", f"telegram send error: {e}")
                break

    def run(self):
        while not self.stop_event.is_set():
            try:
                self._send_pending()
                self._poll()
            except Exception as e:
                log_event("", "system", "result", f"telegram loop error: {e}")
                time.sleep(3)

    def _send_pending(self):
        for note in db.pop_notifications():
            self.send(note["text"])

    def _poll(self):
        params = {"timeout": 20, "allowed_updates": ["message"]}
        if self.offset:
            params["offset"] = self.offset
        try:
            res = self.api("getUpdates", params, timeout=35)
        except Exception:
            time.sleep(2)
            return
        for upd in res.get("result") or []:
            self.offset = max(self.offset, upd.get("update_id", 0) + 1)
            db.kv_set("telegram_offset", self.offset)
            msg = upd.get("message") or {}
            chat_id = str((msg.get("chat") or {}).get("id", ""))
            text = (msg.get("text") or "").strip()
            if not text:
                continue
            if chat_id != str(self.cfg.telegram_chat_id):
                continue
            self._handle_text(text)

    def _handle_text(self, text):
        parts = text.split(None, 1)
        cmd = parts[0].lower()
        rest = parts[1] if len(parts) > 1 else ""
        try:
            if cmd in ("/start", "/help"):
                self.send("Команды:\n/ask <задача> — поставить задачу\n/status [id] — состояние\n"
                          "/approve <id> — одобрить план\n/reject <id> <причина> — отклонить план\n"
                          "/reply <id> <текст> — ответить на вопрос\nПросто текст без команды тоже создаёт задачу.")
            elif cmd == "/ask":
                if not rest.strip():
                    self.send("Использование: /ask <текст задачи>")
                    return
                tid = db.create_task(rest.strip(), source="human")
                self.send(f"Задача #{tid} принята.")
            elif cmd == "/status":
                if rest.strip():
                    t = db.get_task(rest.strip(), full=True)
                    self.send(json.dumps(t, ensure_ascii=False, indent=2) if t else "Задача не найдена.")
                else:
                    self.send(json.dumps(db.list_tasks(), ensure_ascii=False, indent=2))
            elif cmd == "/approve":
                if not rest.strip():
                    self.send("Использование: /approve <id>")
                    return
                t = db.approve_task(rest.strip())
                self.send(f"План задачи #{rest.strip()} одобрен ({t['state']}).")
            elif cmd == "/reject":
                sub = rest.split(None, 1)
                if len(sub) < 2:
                    self.send("Использование: /reject <id> <причина>")
                    return
                t = db.reject_task(sub[0], sub[1])
                self.send(f"План задачи #{sub[0]} отклонён ({t['state']}).")
            elif cmd == "/reply":
                sub = rest.split(None, 1)
                if len(sub) < 2:
                    self.send("Использование: /reply <id> <текст>")
                    return
                t = db.reply_task(sub[0], sub[1])
                self.send(f"Ответ для задачи #{sub[0]} передан ({t['state']}).")
            elif text.startswith("/"):
                self.send("Неизвестная команда. /help")
            else:
                tid = db.create_task(text, source="human")
                self.send(f"Задача #{tid} принята.")
        except Exception as e:
            self.send(f"Ошибка: {e}")


def start_channel(cfg: Config):
    if not cfg.telegram_enabled:
        return None
    ch = TelegramChannel(cfg)
    ch.start()
    return ch
