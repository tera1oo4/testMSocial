"""Enforcement point for every command sent to the target host.

- run_read: only read-only commands (validated by policy.py), any state.
- run_plan_step: only exact commands of the currently approved plan, only while
  executing, after approval bound to plan_id + plan_hash.
- preconditions: read-only checks re-run right before execution; if the target
  changed since planning, approval is invalidated and a new plan is required.
- All commands and denials are journaled with exit codes.
"""
from . import policy
from .journal import log_event, now_iso
from .policy import PolicyDenied

MAX_OUTPUT = 12000


def _format_output(out, err, code):
    parts = []
    if out:
        parts.append(out)
    if err:
        parts.append(("[stderr]\n" + err) if out else err)
    text = "\n".join(parts)
    if len(text) > MAX_OUTPUT:
        text = text[:MAX_OUTPUT] + f"\n...[output truncated, total {len(text)} chars]"
    return text, code


def run_read(executor, task_id, actor, command, journal_log=True):
    """Validate and run a read-only command. Returns dict with output/exit_code."""
    try:
        policy.check_read_command(command)
    except PolicyDenied as e:
        if journal_log:
            policy.log_denied(task_id, actor, command, str(e))
        return {
            "ok": False,
            "denied": True,
            "exit_code": 126,
            "output": f"POLICY DENY: {e}. Only read-only diagnostics are allowed here. "
                      f"To change the server propose a plan with submit_plan.",
        }
    out, err, code = executor.run(command)
    text, code = _format_output(out, err, code)
    if journal_log:
        log_event(task_id, actor, "command", command, exit_code=code)
    return {"ok": code == 0, "denied": False, "exit_code": code, "output": text}


def run_internal(executor, task_id, actor, command, timeout=None, journal_log=True):
    """Run a fixed internal command (backup/dump) not supplied by the model."""
    out, err, code = executor.run(command, timeout=timeout)
    text, code = _format_output(out, err, code)
    if journal_log:
        log_event(task_id, actor, "command", command, exit_code=code)
    return {"ok": code == 0, "exit_code": code, "output": text}


def verify_approval(task, plan):
    """Check that task holds an approval bound to this exact plan."""
    from .db import plan_hash
    if task["state"] != "executing":
        raise PolicyDenied(f"mutations require executing state, current state is {task['state']}")
    if not task.get("approved_plan_id") or not task.get("approved_hash"):
        raise PolicyDenied("no approved plan for this task")
    if task["approved_plan_id"] != task.get("plan_id"):
        raise PolicyDenied("approved plan_id does not match current plan")
    ph = plan_hash(plan)
    if task["approved_hash"] != ph or task.get("plan_hash") != ph:
        raise PolicyDenied("approved plan hash does not match current plan (plan was modified)")
    return True


def run_plan_step(executor, task, plan, step_index):
    """Execute one exact step of the approved plan. Raises PolicyDenied otherwise."""
    steps = plan.get("steps") or []
    if step_index < 0 or step_index >= len(steps):
        raise PolicyDenied("plan step index out of range")
    if task["state"] != "executing":
        raise PolicyDenied(f"mutations require executing state, current state is {task['state']}")
    verify_approval(task, plan)
    step = steps[step_index]
    command = step.get("command", "")
    # Re-validate the command against denylist right before execution.
    try:
        policy.validate_plan_step(command)
    except PolicyDenied as e:
        policy.log_denied(task["id"], "ops", command, str(e))
        raise
    out, err, code = executor.run(command)
    text, code = _format_output(out, err, code)
    log_event(task["id"], "ops", "command", command, exit_code=code)
    return {"ok": code == 0, "exit_code": code, "output": text, "step_index": step_index}


def check_preconditions(executor, task_id, plan):
    """Run plan preconditions as read-only commands; return (ok, details)."""
    details = []
    ok_all = True
    for pre in plan.get("preconditions") or []:
        cmd = pre["command"]
        res = run_read(executor, task_id, "system", cmd)
        out = res["output"]
        reasons = []
        if res.get("denied"):
            reasons.append("precondition was denied by policy")
        if "expect_exit_code" in pre and res["exit_code"] != pre["expect_exit_code"]:
            reasons.append(f"exit_code={res['exit_code']} expected {pre['expect_exit_code']}")
        if "expect_contains" in pre and pre["expect_contains"] not in out:
            reasons.append(f"output does not contain {pre['expect_contains']!r}")
        if "expect_not_contains" in pre and pre["expect_not_contains"] in out:
            reasons.append(f"output contains unexpected {pre['expect_not_contains']!r}")
        good = not reasons
        if not good:
            ok_all = False
        details.append({
            "command": cmd,
            "ok": good,
            "reasons": reasons,
            "exit_code": res["exit_code"],
            "output": out[:1500],
        })
    return ok_all, details
