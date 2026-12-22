import fcntl
import json
import os
import threading
from datetime import datetime, timezone

from .config import JOURNAL_PATH

_lock = threading.Lock()


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stringify(content) -> str:
    if isinstance(content, str):
        s = content
    else:
        try:
            s = json.dumps(content, ensure_ascii=False, sort_keys=True)
        except Exception:
            s = str(content)
    if len(s) > 16000:
        s = s[:16000] + "\n...[truncated]"
    return s


def log_event(task, actor, event_type, content, exit_code=None, path=JOURNAL_PATH):
    """Append one JSON event line to the append-only journal."""
    event = {
        "ts": now_iso(),
        "task": str(task) if task is not None else "",
        "actor": actor,
        "type": event_type,
        "content": _stringify(content),
        "exit_code": exit_code,
    }
    line = json.dumps(event, ensure_ascii=False) + "\n"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with _lock:
        with open(path, "a", encoding="utf-8") as f:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            except OSError:
                pass
            f.write(line)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
