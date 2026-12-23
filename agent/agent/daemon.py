import os
import signal
import sys
import threading
import time

from . import db
from .channel import start_channel
from .web import start_web
from .config import BACKUP_DIR, MEMORY_DIR, STATE_DIR, Config
from .journal import log_event
from .orchestrator import Orchestrator
from .watcher import Watcher


def main():
    for d in (STATE_DIR, MEMORY_DIR, BACKUP_DIR, os.path.dirname("/var/log/agent/journal.jsonl")):
        try:
            os.makedirs(d, exist_ok=True)
        except OSError as e:
            print(f"cannot create dir {d}: {e}", file=sys.stderr)
            return 1
    db.init_db()
    cfg = Config.from_env()
    orch = Orchestrator(cfg)
    stop = threading.Event()
    channel = start_channel(cfg)
    web = start_web(cfg)
    watcher = None
    if cfg.watcher_enabled:
        watcher = Watcher(cfg, orch.executor)
        watcher.start()

    def _sig(signum, frame):
        stop.set()

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)
    try:
        orch.run_forever(stop)
    finally:
        if watcher:
            watcher.stop_event.set()
        if channel:
            channel.stop_event.set()
        if web:
            web.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
