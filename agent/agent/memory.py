"""Persistent agent memory (facts about servers, past mistakes, lessons)."""
import json
import os
import re
import threading
from datetime import datetime, timezone

from .config import MEMORY_DIR

MEMORY_FILE = os.path.join(MEMORY_DIR, "notes.jsonl")
_lim = threading.Lock()
MAX_NOTES = 60
MAX_CHARS = 7000

SECRET_RE = re.compile(r"(?i)(password|passwd|pwd|secret|token|api[_-]?key)\s*[:=]\s*\S+")


def scrub(text: str) -> str:
    text = SECRET_RE.sub(lambda m: m.group(1) + "=<redacted>", text)
    text = re.sub(r"sk-[A-Za-z0-9_\-]{12,}", "<redacted-key>", text)
    return text


def remember(task_id, author, note: str):
    os.makedirs(MEMORY_DIR, exist_ok=True)
    note = scrub(str(note)).strip()
    if not note:
        return
    if len(note) > 1200:
        note = note[:1200] + "..."
    rec = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "task": str(task_id),
        "author": author,
        "note": note,
    }
    with _lim:
        with open(MEMORY_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass


def load_notes(limit=MAX_NOTES):
    if not os.path.exists(MEMORY_FILE):
        return []
    records = []
    try:
        with open(MEMORY_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except Exception:
                    continue
    except OSError:
        return []
    return records[-limit:]


def memory_prompt(limit=MAX_NOTES):
    notes = load_notes(limit)
    if not notes:
        return "(память пуста)"
    lines = []
    total = 0
    for rec in reversed(notes):
        line = f"- [{rec.get('ts','')}] task {rec.get('task','')} ({rec.get('author','')}): {rec.get('note','')}"
        if total + len(line) > MAX_CHARS:
            break
        lines.append(line)
        total += len(line)
    lines.reverse()
    return "\n".join(lines)
