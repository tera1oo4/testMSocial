"""Backup service: creates a restorable snapshot before the first mutation of a task.

Backups are stored on the persistent agent_backups volume:
  /var/lib/agent/backups/task-<id>/<timestamp>/dump.sql      (pg_dumpall --clean --if-exists)
  /var/lib/agent/backups/task-<id>/<timestamp>/files.tar.gz  (config/app directories)
  /var/lib/agent/backups/task-<id>/<timestamp>/manifest.json
"""
import hashlib
import json
import os
from datetime import datetime, timezone

from . import policy
from .config import BACKUP_DIR
from .gate import run_internal
from .journal import log_event

DB_BACKUP_COMMANDS = [
    "sudo -u postgres pg_dumpall --clean --if-exists",
    "sudo pg_dumpall --clean --if-exists",
]
FILES_BACKUP_COMMAND = "sudo tar --ignore-failed-read -czf - /etc /var/www /opt /srv /home"


class BackupError(Exception):
    pass


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def latest_backup(task_id):
    root = os.path.join(BACKUP_DIR, f"task-{task_id}")
    if not os.path.isdir(root):
        return None
    for name in sorted(os.listdir(root), reverse=True):
        d = os.path.join(root, name)
        if os.path.isfile(os.path.join(d, "manifest.json")):
            return d
    return None


def create_backup(executor, task_id, need_db=True):
    """Create (or return existing) backup for the task. Logs every command."""
    root = os.path.join(BACKUP_DIR, f"task-{task_id}")
    os.makedirs(root, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = os.path.join(root, ts)
    os.makedirs(dest, exist_ok=True)
    manifest = {
        "task": str(task_id),
        "created_at": ts,
        "db_dump": None,
        "files_archive": None,
        "commands": [],
        "need_db": need_db,
    }

    # 1. Database dump (pg_dumpall). Try peer auth as postgres, then sudo as root.
    dump_path = os.path.join(dest, "dump.sql")
    db_ok = False
    for cmd in DB_BACKUP_COMMANDS:
        err, code, size = executor.run_to_file(cmd, dump_path, timeout=600)
        log_event(task_id, "system", "command", cmd, exit_code=code)
        manifest["commands"].append({"command": cmd, "exit_code": code, "stderr": err[:500]})
        if code == 0 and size > 0:
            db_ok = True
            manifest["db_dump"] = {
                "file": "dump.sql", "bytes": size, "sha256": _sha256(dump_path),
                "command": cmd,
            }
            break
        try:
            if os.path.exists(dump_path) and os.path.getsize(dump_path) == 0:
                os.remove(dump_path)
        except OSError:
            pass
    if not db_ok:
        manifest["db_dump"] = {"error": "pg_dumpall failed or PostgreSQL not found"}

    # 2. Config/app files archive
    archive_path = os.path.join(dest, "files.tar.gz")
    err, code, size = executor.run_to_file(FILES_BACKUP_COMMAND, archive_path, timeout=600)
    log_event(task_id, "system", "command", FILES_BACKUP_COMMAND, exit_code=code)
    manifest["commands"].append({"command": FILES_BACKUP_COMMAND, "exit_code": code, "stderr": err[:500]})
    files_ok = code == 0 and size > 0
    if code in (0, 1) and size > 0:
        # tar --ignore-failed-read can return 1 for changed files; archive is usable.
        files_ok = True
    manifest["files_archive"] = {
        "file": "files.tar.gz", "bytes": size, "exit_code": code,
        "sha256": _sha256(archive_path) if os.path.exists(archive_path) else None,
    } if files_ok else {"error": "tar backup failed", "exit_code": code}

    manifest["db_ok"] = db_ok
    manifest["files_ok"] = files_ok
    manifest_path = os.path.join(dest, "manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    log_event(task_id, "system", "command",
              f"backup created: {dest} (db_ok={db_ok}, files_ok={files_ok})", exit_code=0 if db_ok or not need_db else 1)
    if need_db and not db_ok:
        raise BackupError(f"database backup failed, refusing data change (see {dest})")
    if not db_ok and not files_ok:
        raise BackupError(f"backup failed, refusing to change server (see {dest})")
    return dest, manifest


def ensure_backup(executor, task_id, need_db=False):
    existing = latest_backup(task_id)
    if existing:
        try:
            with open(os.path.join(existing, "manifest.json"), encoding="utf-8") as f:
                man = json.load(f)
            if not need_db or man.get("db_ok"):
                return existing, man
        except Exception:
            pass
    return create_backup(executor, task_id, need_db=need_db)
