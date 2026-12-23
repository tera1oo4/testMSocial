"""Low-token watcher: deterministic cheap SSH probes, consecutive-failure debounce,
deduplication and cooldown before escalating to a task for the ops agent.

The watcher itself never calls the LLM: it only creates a task when a real,
repeatable anomaly is confirmed. That keeps token spend near zero.
"""
import json
import threading
import time

from . import db, gate
from .journal import log_event

PROBES = [
    # (signature, command)
    ("disk_root_90", "df -P /"),
    ("inodes_root_90", "df -Pi /"),
    ("nginx_config_invalid", "sudo nginx -t"),
    ("failed_systemd_units", "systemctl --failed --no-legend --no-pager"),
    ("https_local_unavailable", "curl -skI --max-time 5 https://127.0.0.1/"),
    ("postgres_unavailable", "pg_isready"),
]


def _detect(sig, res):
    out = res.get("output") or ""
    code = res.get("exit_code")
    if res.get("denied"):
        return False, ""
    if sig in ("disk_root_90", "inodes_root_90"):
        for line in out.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 5:
                try:
                    pct = int(parts[4].rstrip("%"))
                    if pct >= 90:
                        return True, line
                except ValueError:
                    continue
        return False, ""
    if sig == "nginx_config_invalid":
        if "command not found" in out or code == 127:
            return False, ""
        return code != 0, out.strip()[:500]
    if sig == "failed_systemd_units":
        if "command not found" in out or code == 127:
            return False, ""
        lines = [l for l in out.splitlines() if l.strip() and "loaded units listed" not in l and "0 loaded units" not in l]
        return bool(lines) and code == 0, "\n".join(lines)[:500]
    if sig == "https_local_unavailable":
        if "command not found" in out or code == 127:
            return False, ""
        bad = code != 0
        status = ""
        for line in out.splitlines():
            if line.startswith("HTTP/"):
                status = line.strip()
                try:
                    sc = int(line.split()[1])
                    # 501 means the upstream does not implement HEAD; it is not an outage.
                    if sc >= 500 and sc != 501:
                        bad = True
                except Exception:
                    pass
                break
        return bad, (status or out.strip()[:300])
    if sig == "postgres_unavailable":
        if "command not found" in out or code == 127:
            return False, ""
        return code != 0, out.strip()[:300]
    return False, ""


class Watcher(threading.Thread):
    def __init__(self, cfg, executor):
        super().__init__(daemon=True, name="watcher")
        self.cfg = cfg
        self.executor = executor
        self.stop_event = threading.Event()

    def run(self):
        # small startup delay
        if self.stop_event.wait(15):
            return
        while not self.stop_event.is_set():
            try:
                self.check_once()
            except Exception as e:
                log_event("", "watcher", "result", f"watcher error: {e}")
            if self.stop_event.wait(max(30, self.cfg.watcher_interval)):
                return

    def check_once(self):
        anomalies = []
        for sig, cmd in PROBES:
            res = gate.run_read(self.executor, "", "watcher", cmd)
            bad, detail = _detect(sig, res)
            if bad:
                anomalies.append({"signature": sig, "detail": detail})
        state = db.kv_get("watcher_state", {}) or {}
        now = time.time()
        if not anomalies:
            # reset streaks; keep cooldown info briefly
            for k in list(state.keys()):
                if "streak" in state[k]:
                    state[k]["streak"] = 0
            db.kv_set("watcher_state", state)
            return
        signature = "+".join(sorted(a["signature"] for a in anomalies))
        entry = state.setdefault(signature, {"streak": 0, "last_alert_ts": 0, "last_task": None})
        entry["streak"] = int(entry.get("streak", 0)) + 1
        entry["last_seen"] = now
        cooldown = 1800
        active_task = None
        if entry.get("last_task"):
            t = db.get_task(entry["last_task"])
            if t and t["state"] not in ("done", "failed"):
                active_task = entry["last_task"]
        should_alert = (
            entry["streak"] >= 2
            and not active_task
            and (now - float(entry.get("last_alert_ts", 0)) >= cooldown)
        )
        if should_alert:
            desc = "; ".join(f"{a['signature']}: {a['detail'][:200]}" for a in anomalies)
            request = (
                "Watcher обнаружил повторяющуюся проблему на сервере (проверка выполнена два раза подряд). "
                f"Наблюдения: {desc}. Продиагностируй причину и предложи план исправления."
            )
            tid = db.create_task(request, source="watcher")
            entry["last_alert_ts"] = now
            entry["last_task"] = tid
            entry["streak"] = 0
            human = f"Watcher: обнаружена проблема ({signature}) — создана задача #{tid}. {desc[:300]}"
            db.notify(tid, human)
            log_event(tid, "watcher", "result", f"watcher escalated: {desc[:1000]}")
        db.kv_set("watcher_state", state)
