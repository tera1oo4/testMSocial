import json
import time
import traceback

from . import backup, db, gate, policy
from .agents import OpsAgent, VerifyAgent
from .journal import log_event
from .llm import LLMClient, LLMError
from .ssh import HostExecutor


class Orchestrator:
    def __init__(self, cfg):
        self.cfg = cfg
        self.executor = HostExecutor(cfg)
        self.ops = OpsAgent(cfg, self.executor, LLMClient(cfg, role="ops"))
        self.verify = VerifyAgent(cfg, self.executor, LLMClient(cfg, role="verify"))
        self.recover_on_start()

    def recover_on_start(self):
        """Tasks interrupted by a restart need fresh diagnosis and a new approval.

        We never blindly resume an interrupted mutation or trust an old approval.
        """
        for task in db.list_tasks(full=True):
            raw = db.get_task(task["id"], raw=True)
            if raw["state"] in ("executing", "verifying"):
                conv = json.loads(raw.get("conversation") or "[]")
                conv.append({
                    "role": "user",
                    "content": ("Агент был перезапущен во время выполнения задачи. "
                                "Проверь текущее состояние сервера заново. Старое одобрение "
                                "аннулировано; для любых новых изменений нужен новый план и новое одобрение.")
                })
                db.update_task(
                    task["id"], state="investigating", message="Агент перезапущен, проверяю состояние заново.",
                    conversation=json.dumps(conv, ensure_ascii=False),
                    approved_plan_id=None, approved_hash=None, approval_ts=None,
                )
                log_event(task["id"], "system", "plan", json.dumps({
                    "event": "approval_invalidated", "reason": "agent restarted during execution"
                }))
        self.cleanup_tmp_backups()

    def cleanup_tmp_backups(self):
        return

    def run_forever(self, stop_event=None):
        while not (stop_event and stop_event.is_set()):
            try:
                worked = self.work_once()
            except Exception as e:
                log_event("", "system", "result", f"orchestrator loop error: {e}\n{traceback.format_exc()[:2000]}")
                worked = False
            if not worked:
                time.sleep(0.5)

    def _next_task(self, state):
        for t in db.list_tasks():
            if t["state"] == state:
                return t["id"]
        return None

    def work_once(self):
        tid = self._next_task("investigating")
        if tid:
            self.process_ops(tid)
            return True
        tid = self._next_task("executing")
        if tid:
            self.execute_task(tid)
            return True
        tid = self._next_task("verifying")
        if tid:
            self.verify_task(tid)
            return True
        return False

    def process_ops(self, task_id):
        try:
            self.ops.resume(task_id)
        except Exception as e:
            conv_raw = db.get_task(task_id, raw=True)
            log_event(task_id, "system", "result", f"ops internal error: {e}\n{traceback.format_exc()[:2000]}")
            db.set_state(task_id, "failed", f"Внутренняя ошибка ops-агента: {e}")
            db.notify(task_id, f"Задача #{task_id} завершилась внутренней ошибкой: {e}")

    def _invalidate_approval(self, task_id, feedback, human_message, log_reason):
        raw = db.get_task(task_id, raw=True)
        conv = json.loads(raw.get("conversation") or "[]")
        conv.append({"role": "user", "content": feedback})
        db.update_task(
            task_id, state="investigating", message=human_message,
            conversation=json.dumps(conv, ensure_ascii=False),
            approved_plan_id=None, approved_hash=None, approval_ts=None,
        )
        log_event(task_id, "system", "plan", json.dumps({
            "event": "approval_invalidated", "reason": log_reason
        }, ensure_ascii=False))
        db.notify(task_id, f"Задача #{task_id}: {human_message}")

    def execute_task(self, task_id):
        raw = db.get_task(task_id, raw=True)
        if raw is None or raw["state"] != "executing":
            return
        try:
            plan = json.loads(raw.get("plan") or "{}")
        except Exception as e:
            self._invalidate_approval(task_id, f"План не читается: {e}",
                                      "Ошибка плана, возвращаюсь к диагностике.", "invalid plan json")
            return
        try:
            gate.verify_approval(raw, plan)
        except policy.PolicyDenied as e:
            log_event(task_id, "system", "command",
                      f"[DENIED] plan execution: {e}", exit_code=126)
            self._invalidate_approval(
                task_id,
                f"Запуск плана отклонён политикой: {e}. Проверь состояние и предложи новый план.",
                "План не соответствует одобрению, возвращаюсь к диагностике.", str(e),
            )
            return

        # 1. Re-check preconditions: plan must still be valid at execution time.
        ok, details = gate.check_preconditions(self.executor, task_id, plan)
        if not ok:
            bad = [d for d in details if not d["ok"]]
            desc = "; ".join(f"`{d['command']}`: {', '.join(d['reasons'])}" for d in bad)
            log_event(task_id, "system", "plan", json.dumps({
                "event": "plan_stale", "details": details
            }, ensure_ascii=False))
            self._invalidate_approval(
                task_id,
                f"План устарел: предусловия не совпали ({desc}). Изменения НЕ выполнялись. "
                "Проверь состояние сервера заново и, если нужно, предложи новый план.",
                "План устарел (ситуация изменилась). Нужен новый план и одобрение.",
                f"preconditions failed: {desc}",
            )
            return

        # 2. Backup before the first mutation (and database dump required for data changes).
        need_db = False
        for step in plan.get("steps") or []:
            if step.get("data_change") is True or policy.is_data_change_command(step.get("command", "")):
                need_db = True
                break
        try:
            backup_path, manifest = backup.ensure_backup(self.executor, task_id, need_db=need_db)
        except backup.BackupError as e:
            log_event(task_id, "system", "result", f"failed: backup failed: {e}")
            db.update_task(task_id, state="failed", message=f"Не удалось создать резервную копию: {e}. Изменения не выполнялись.",
                           approved_plan_id=None, approved_hash=None)
            db.notify(task_id, f"Задача #{task_id}: резервная копия не создана, изменения отменены: {e}")
            return
        except Exception as e:
            log_event(task_id, "system", "result", f"failed: backup error: {e}")
            db.update_task(task_id, state="failed", message=f"Ошибка резервного копирования: {e}. Изменения не выполнялись.",
                           approved_plan_id=None, approved_hash=None)
            db.notify(task_id, f"Задача #{task_id}: ошибка резервной копии, изменения отменены: {e}")
            return
        db.update_task(task_id, backup_path=backup_path)

        # 3. Execute approved steps strictly in order, exactly as written in the plan.
        exec_results = []
        steps = plan.get("steps") or []
        if not steps:
            db.kv_set(f"exec_{task_id}", [])
            db.set_state(task_id, "verifying", "Изменений не требовалось. Независимая проверка verify...")
            return
        for idx, step in enumerate(steps):
            raw = db.get_task(task_id, raw=True)
            if raw["state"] != "executing":
                return
            try:
                res = gate.run_plan_step(self.executor, raw, plan, idx)
            except policy.PolicyDenied as e:
                log_event(task_id, "system", "command",
                          f"[DENIED] {step.get('command','')}\nReason: {e}", exit_code=126)
                exec_results.append({"step": idx + 1, "command": step.get("command"),
                                     "exit_code": 126, "output": f"POLICY DENY: {e}"})
                db.kv_set(f"exec_{task_id}", exec_results)
                self._invalidate_approval(
                    task_id,
                    f"Шаг {idx+1} отклонён политикой: {e}. Уже выполненные шаги: "
                    f"{json.dumps(exec_results, ensure_ascii=False)}. Проверь состояние и предложи новый план.",
                    f"Шаг {idx+1} плана запрещён политикой; возвращаюсь к диагностике.",
                    str(e),
                )
                return
            exec_results.append({
                "step": idx + 1,
                "description": step.get("description"),
                "command": step.get("command"),
                "exit_code": res["exit_code"],
                "output": res["output"][:6000],
            })
            if not res["ok"]:
                db.kv_set(f"exec_{task_id}", exec_results)
                self._invalidate_approval(
                    task_id,
                    f"Шаг {idx+1} плана завершился ошибкой (exit_code={res['exit_code']}).\n"
                    f"Команда: {step.get('command')}\nВывод:\n{res['output'][:6000]}\n"
                    f"Проверь состояние сервера и предложи новый план для исправления.",
                    f"Шаг {idx+1} плана завершился ошибкой (код {res['exit_code']}). Возвращаюсь к диагностике.",
                    f"plan step {idx+1} failed with exit_code {res['exit_code']}",
                )
                return
        db.kv_set(f"exec_{task_id}", exec_results)
        db.set_state(task_id, "verifying", "План выполнен. Независимая проверка verify...")

    def verify_task(self, task_id):
        raw = db.get_task(task_id, raw=True)
        if raw is None or raw["state"] != "verifying":
            return
        try:
            plan = json.loads(raw.get("plan") or "{}")
        except Exception as e:
            db.set_state(task_id, "failed", f"План не читается при проверке: {e}")
            return
        exec_results = db.kv_get(f"exec_{task_id}", [])
        try:
            verdict = self.verify.run(task_id, raw["request"], plan, exec_results)
        except Exception as e:
            log_event(task_id, "system", "result", f"verify internal error: {e}\n{traceback.format_exc()[:2000]}")
            db.set_state(task_id, "failed", f"Внутренняя ошибка verify-агента: {e}")
            db.notify(task_id, f"Задача #{task_id}: внутренняя ошибка verify-агента: {e}")
            return

        if verdict.get("passed") is True:
            msg = f"Готово. Verify подтвердил результат: {verdict.get('summary', '')}"
            from . import memory
            memory.remember(task_id, "ops",
                            f"Задача выполнена: {raw['request'][:300]} | "
                            f"диагноз/план: {str(plan.get('diagnosis') or plan.get('summary') or '')[:500]} | "
                            f"verify: {str(verdict.get('summary',''))[:300]}")
            db.update_task(task_id, state="done", message=msg,
                           approved_plan_id=None, approved_hash=None)
            log_event(task_id, "ops", "result", json.dumps({
                "status": "done", "verdict": verdict
            }, ensure_ascii=False))
            db.notify(task_id, f"Задача #{task_id} выполнена и подтверждена verify.\n{verdict.get('summary','')}")
            return

        rounds = int(raw.get("verify_rounds") or 0) + 1
        issues = verdict.get("issues") or [verdict.get("summary", "verify failed")]
        if rounds >= self.cfg.max_verify_rounds:
            msg = (f"Не удалось подтвердить результат после {rounds} проверок verify: "
                   + "; ".join(str(x) for x in issues))
            db.update_task(task_id, state="failed", message=msg, verify_rounds=rounds,
                           approved_plan_id=None, approved_hash=None)
            log_event(task_id, "system", "result", json.dumps({
                "status": "failed", "reason": "verify_failed_max_rounds", "verdict": verdict
            }, ensure_ascii=False))
            db.notify(task_id, f"Задача #{task_id} не подтверждена verify после {rounds} попыток: " + "; ".join(str(x) for x in issues))
            return

        feedback = (
            "Verify-агент НЕ подтвердил результат.\n"
            f"Резюме verify: {verdict.get('summary','')}\n"
            f"Проблемы: {'; '.join(str(x) for x in issues)}\n"
            f"Доказательства verify: {'; '.join(str(x) for x in (verdict.get('evidence') or []))}\n"
            "Продолжай диагностику. Старое одобрение израсходовано; для любых новых изменений "
            "нужен новый план и новое одобрение человека."
        )
        conv = json.loads(raw.get("conversation") or "[]")
        conv.append({"role": "user", "content": feedback})
        db.update_task(
            task_id, state="investigating", verify_rounds=rounds,
            message="Verify не подтвердил результат: " + "; ".join(str(x) for x in issues),
            conversation=json.dumps(conv, ensure_ascii=False),
            approved_plan_id=None, approved_hash=None, approval_ts=None,
        )
        log_event(task_id, "system", "plan", json.dumps({
            "event": "approval_invalidated", "reason": "verify failed; new plan required",
            "verify_round": rounds,
        }, ensure_ascii=False))
        db.notify(task_id, f"Задача #{task_id}: verify не подтвердил результат, ops продолжает диагностику: "
                           + "; ".join(str(x) for x in issues))
