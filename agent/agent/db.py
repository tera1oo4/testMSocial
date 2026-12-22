import hashlib
import json
import os
import sqlite3
import threading
from datetime import datetime, timezone

from .config import STATE_DIR
from .journal import log_event, now_iso

DB_PATH = os.path.join(STATE_DIR, "state.db")
_lock = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    state TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    request TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'human',
    conversation TEXT NOT NULL DEFAULT '[]',
    plan TEXT,
    plan_id TEXT,
    plan_hash TEXT,
    approved_plan_id TEXT,
    approved_hash TEXT,
    approval_ts TEXT,
    verify_rounds INTEGER NOT NULL DEFAULT 0,
    backup_path TEXT,
    usage_prompt INTEGER NOT NULL DEFAULT 0,
    usage_completion INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    text TEXT NOT NULL,
    sent INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS usage_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT,
    role TEXT,
    model TEXT,
    prompt_tokens INTEGER DEFAULT 0,
    completion_tokens INTEGER DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

STATES = {"investigating", "awaiting_approval", "awaiting_reply", "executing",
          "verifying", "done", "failed"}


def _connect():
    os.makedirs(STATE_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db():
    with _lock:
        conn = _connect()
        try:
            conn.executescript(SCHEMA)
            conn.commit()
        finally:
            conn.close()


def plan_hash(plan: dict) -> str:
    blob = json.dumps(plan, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _row_to_task(row, full=False):
    if row is None:
        return None
    d = dict(row)
    try:
        d["conversation"] = json.loads(d.get("conversation") or "[]")
    except Exception:
        d["conversation"] = []
    try:
        d["plan"] = json.loads(d["plan"]) if d.get("plan") else None
    except Exception:
        pass
    # Contract fields
    out = {
        "id": str(d["id"]),
        "state": d["state"],
        "message": d["message"],
    }
    if full:
        out.update({
            "request": d["request"],
            "source": d["source"],
            "plan": d["plan"],
            "plan_id": d["plan_id"],
            "approved_plan_id": d["approved_plan_id"],
            "verify_rounds": d["verify_rounds"],
            "backup_path": d["backup_path"],
            "usage": {
                "prompt_tokens": d["usage_prompt"],
                "completion_tokens": d["usage_completion"],
                "total_tokens": d["usage_prompt"] + d["usage_completion"],
            },
            "created_at": d["created_at"],
            "updated_at": d["updated_at"],
        })
    return out


def create_task(request: str, source: str = "human") -> str:
    init_db()
    ts = now_iso()
    with _lock:
        conn = _connect()
        try:
            cur = conn.execute(
                "INSERT INTO tasks(state, message, request, source, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?)",
                ("investigating", "Задача принята, идёт диагностика.", request, source, ts, ts),
            )
            tid = str(cur.lastrowid)
            conn.commit()
        finally:
            conn.close()
    log_event(tid, source if source in ("human", "watcher") else "system", "task", request)
    return tid


def get_task(task_id, raw=False, full=False):
    init_db()
    with _lock:
        conn = _connect()
        try:
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (int(task_id),)).fetchone()
        finally:
            conn.close()
    if row is None:
        return None
    return dict(row) if raw else _row_to_task(row, full=full)


def list_tasks(full=False):
    init_db()
    with _lock:
        conn = _connect()
        try:
            rows = conn.execute("SELECT * FROM tasks ORDER BY id").fetchall()
        finally:
            conn.close()
    return [_row_to_task(r, full=full) for r in rows]


def update_task(task_id, **fields):
    if not fields:
        return
    fields["updated_at"] = now_iso()
    cols = ", ".join(f"{k}=?" for k in fields)
    vals = list(fields.values()) + [int(task_id)]
    with _lock:
        conn = _connect()
        try:
            conn.execute(f"UPDATE tasks SET {cols} WHERE id=?", vals)
            conn.commit()
        finally:
            conn.close()


def set_state(task_id, state, message=None):
    assert state in STATES, state
    fields = {"state": state}
    if message is not None:
        fields["message"] = message
    update_task(task_id, **fields)


def save_conversation(task_id, conversation):
    update_task(task_id, conversation=json.dumps(conversation, ensure_ascii=False))


def set_plan(task_id, plan, message):
    ph = plan_hash(plan)
    pid = f"{task_id}-{ph[:10]}"
    # New plan invalidates any previous approval.
    update_task(
        task_id,
        plan=json.dumps(plan, ensure_ascii=False),
        plan_id=pid,
        plan_hash=ph,
        approved_plan_id=None,
        approved_hash=None,
        approval_ts=None,
        state="awaiting_approval",
        message=message,
    )
    log_event(task_id, "ops", "plan", json.dumps({
        "plan_id": pid, "hash": ph, "plan": plan
    }, ensure_ascii=False))
    notify(task_id, f"План #{pid} готов:\n{message}\n\nОдобрить: /approve {task_id}\nОтклонить: /reject {task_id} <причина>")
    return pid, ph


def approve_task(task_id) -> dict:
    init_db()
    with _lock:
        conn = _connect()
        try:
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (int(task_id),)).fetchone()
            if row is None:
                raise ValueError(f"task {task_id} not found")
            if row["state"] != "awaiting_approval":
                raise ValueError(f"task {task_id} is in state {row['state']}, not awaiting_approval")
            if not row["plan_id"] or not row["plan_hash"]:
                raise ValueError(f"task {task_id} has no plan to approve")
            conn.execute(
                "UPDATE tasks SET state=?, message=?, approved_plan_id=?, approved_hash=?, "
                "approval_ts=?, updated_at=? WHERE id=?",
                ("executing", "План одобрен человеком. Выполняю.", row["plan_id"],
                 row["plan_hash"], now_iso(), now_iso(), int(task_id)),
            )
            conn.commit()
            plan_id = row["plan_id"]
            ph = row["plan_hash"]
            # touch row count not needed
        finally:
            conn.close()
    log_event(task_id, "human", "approval", json.dumps({"plan_id": plan_id, "hash": ph}))
    return get_task(task_id, full=True)


def reject_task(task_id, reason: str) -> dict:
    init_db()
    with _lock:
        conn = _connect()
        try:
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (int(task_id),)).fetchone()
            if row is None:
                raise ValueError(f"task {task_id} not found")
            if row["state"] != "awaiting_approval":
                raise ValueError(f"task {task_id} is in state {row['state']}, not awaiting_approval")
            conv = json.loads(row["conversation"] or "[]")
            conv.append({"role": "user", "content": f"Человек отклонил план. Причина: {reason}. "
                                                     "Учти причину, при необходимости задай вопрос или предложи новый план."})
            conn.execute(
                "UPDATE tasks SET state=?, message=?, conversation=?, approved_plan_id=NULL, "
                "approved_hash=NULL, updated_at=? WHERE id=?",
                ("investigating", f"План отклонён: {reason}", json.dumps(conv, ensure_ascii=False),
                 now_iso(), int(task_id)),
            )
            conn.commit()
        finally:
            conn.close()
    log_event(task_id, "human", "rejection", reason)
    return get_task(task_id, full=True)


def reply_task(task_id, text: str) -> dict:
    init_db()
    with _lock:
        conn = _connect()
        try:
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (int(task_id),)).fetchone()
            if row is None:
                raise ValueError(f"task {task_id} not found")
            if row["state"] != "awaiting_reply":
                raise ValueError(f"task {task_id} is in state {row['state']}, not awaiting_reply")
            conv = json.loads(row["conversation"] or "[]")
            conv.append({"role": "user", "content": f"Ответ дежурного на вопрос: {text}"})
            conn.execute(
                "UPDATE tasks SET state=?, message=?, conversation=?, updated_at=? WHERE id=?",
                ("investigating", "Ответ получен, продолжаю.", json.dumps(conv, ensure_ascii=False),
                 now_iso(), int(task_id)),
            )
            conn.commit()
        finally:
            conn.close()
    log_event(task_id, "human", "reply", text)
    return get_task(task_id, full=True)


def add_usage(task_id, role, model, prompt_tokens, completion_tokens):
    init_db()
    with _lock:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO usage_log(task_id, role, model, prompt_tokens, completion_tokens, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (str(task_id) if task_id is not None else None, role, model,
                 int(prompt_tokens or 0), int(completion_tokens or 0), now_iso()),
            )
            conn.execute(
                "UPDATE tasks SET usage_prompt=usage_prompt+?, usage_completion=usage_completion+?, "
                "updated_at=? WHERE id=?",
                (int(prompt_tokens or 0), int(completion_tokens or 0), now_iso(), int(task_id)),
            )
            conn.commit()
        finally:
            conn.close()


def notify(task_id, text: str):
    """Queue a message for the external channel (telegram)."""
    init_db()
    with _lock:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO notifications(task_id, text, created_at) VALUES (?,?,?)",
                (str(task_id), text, now_iso()),
            )
            conn.commit()
        finally:
            conn.close()


def pop_notifications(limit=20):
    init_db()
    with _lock:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT * FROM notifications WHERE sent=0 ORDER BY id LIMIT ?", (limit,)
            ).fetchall()
            if rows:
                ids = [r["id"] for r in rows]
                conn.execute(
                    f"UPDATE notifications SET sent=1 WHERE id IN ({','.join('?' * len(ids))})", ids
                )
                conn.commit()
        finally:
            conn.close()
    return [dict(r) for r in rows]


def kv_get(key, default=None):
    init_db()
    with _lock:
        conn = _connect()
        try:
            row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        finally:
            conn.close()
    if row is None:
        return default
    try:
        return json.loads(row["value"])
    except Exception:
        return row["value"]


def kv_set(key, value):
    init_db()
    raw = json.dumps(value, ensure_ascii=False)
    with _lock:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO kv(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, raw),
            )
            conn.commit()
        finally:
            conn.close()


def usage_summary():
    init_db()
    with _lock:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT task_id, role, model, SUM(prompt_tokens) p, SUM(completion_tokens) c, COUNT(*) n "
                "FROM usage_log GROUP BY task_id, role, model"
            ).fetchall()
        finally:
            conn.close()
    return [dict(r) for r in rows]
