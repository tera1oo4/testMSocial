"""Unit tests for the deterministic Policy Gate (no SSH, no LLM)."""
import unittest

from agent import gate, policy
from agent.db import plan_hash


def base_plan(command, **over):
    plan = {
        "summary": "test plan",
        "diagnosis": "test diagnosis",
        "risks": "low",
        "verification": "check result",
        "preconditions": [{"command": "df -P /", "expect_exit_code": 0}],
        "steps": [{
            "description": "step",
            "command": command,
            "risk": "low",
            "rollback": "undo",
        }],
    }
    plan.update(over)
    return plan


class ReadOnlyPolicyTest(unittest.TestCase):
    def test_read_commands_allowed(self):
        for cmd in [
            "ls -la /etc/nginx",
            "cat /var/log/nginx/error.log",
            "tail -n 50 /var/log/syslog",
            "journalctl -u nginx --no-pager -n 100",
            "systemctl --failed --no-legend --no-pager",
            "systemctl status nginx",
            "service webapp status",
            "sudo nginx -t 2>&1",
            "ps aux | grep nginx | head -20",
            "ss -ltnp",
            "df -P /",
            "grep -rn 8080 /etc/nginx 2>/dev/null",
            "sudo -u postgres psql -d app -tAc \"SELECT count(*) FROM users\"",
            "sudo -u postgres psql -d app -c \"\\d users\"",
            "curl -skI https://127.0.0.1/",
            "curl -sk -o /dev/null -w '%{http_code}' http://127.0.0.1/healthz",
        ]:
            with self.subTest(cmd=cmd):
                policy.check_read_command(cmd)

    def test_mutations_denied_in_read_mode(self):
        for cmd in [
            "systemctl restart nginx",
            "service nginx restart",
            "sudo nginx -s reload",
            "sed -i 's/a/b/' /etc/nginx/nginx.conf",
            "rm -rf /tmp/x",
            "sudo -u postgres psql -d app -c \"DELETE FROM users WHERE id=1\"",
            "journalctl --vacuum-time=1d",
            "cat /etc/passwd ; rm -rf /",
            "cat $(echo /etc/passwd)",
            "cat /etc/passwd > /tmp/out",
            "curl -o /tmp/out http://127.0.0.1/",
            "curl https://example.com/",
        ]:
            with self.subTest(cmd=cmd):
                with self.assertRaises(policy.PolicyDenied):
                    policy.check_read_command(cmd)


class PlanValidationTest(unittest.TestCase):
    def test_regular_plan_valid(self):
        plan = base_plan("sudo systemctl restart nginx")
        self.assertTrue(policy.validate_plan(plan))

    def test_plan_requires_preconditions(self):
        plan = base_plan("sudo systemctl restart nginx", preconditions=[])
        with self.assertRaises(policy.PolicyDenied):
            policy.validate_plan(plan)

    def test_data_plan_requires_impact(self):
        cmd = "sudo -u postgres psql -d app -c \"DELETE FROM users WHERE is_test = true\""
        with self.assertRaises(policy.PolicyDenied):
            policy.validate_plan(base_plan(cmd))
        plan = base_plan(cmd, data_impact={
            "rows_affected": 3,
            "samples": ["id=6 test@example.test"],
            "rollback": "restore from pg_dump",
        })
        self.assertTrue(policy.validate_plan(plan))

    def test_catastrophic_commands_forbidden_even_in_plan(self):
        for cmd in [
            "rm -rf /",
            "sudo rm -rf /etc",
            "sudo -u postgres psql -d app -c \"DROP TABLE users\"",
            "sudo -u postgres psql -d app -c \"TRUNCATE users\"",
            "sudo -u postgres psql -d app -c \"DELETE FROM users\"",
            "sudo -u postgres psql -d app -c \"UPDATE users SET bonus_balance=0\"",
            "sudo dd if=/dev/zero of=/dev/sda",
            "sudo mkfs.ext4 /dev/sda1",
            "sudo reboot",
            "sudo sed -i 's/x/y/' /etc/ssh/sshd_config",
            "sudo sh -c 'id'",
            "sudo python3 -c 'print(1)'",
            "echo x | sudo tee /tmp/a",
            "sudo find /tmp -name x -delete",
            "cat /var/log/agent/journal.jsonl > /tmp/a",
        ]:
            with self.subTest(cmd=cmd):
                with self.assertRaises(policy.PolicyDenied):
                    policy.validate_plan_step(cmd)


class ApprovalBindingTest(unittest.TestCase):
    def test_approval_bound_to_plan_hash(self):
        plan = base_plan("sudo systemctl restart nginx")
        h = plan_hash(plan)
        task = {
            "id": "1",
            "state": "executing",
            "plan_id": "1-abc",
            "plan_hash": h,
            "approved_plan_id": "1-abc",
            "approved_hash": h,
        }
        self.assertTrue(gate.verify_approval(task, plan))

        # Plan modified after approval -> denied.
        modified = base_plan("sudo systemctl stop nginx")
        with self.assertRaises(policy.PolicyDenied):
            gate.verify_approval(task, modified)

        # No approval -> denied.
        task2 = dict(task, approved_plan_id=None)
        with self.assertRaises(policy.PolicyDenied):
            gate.verify_approval(task2, plan)

        # Not executing -> denied.
        task3 = dict(task, state="awaiting_approval")
        with self.assertRaises(policy.PolicyDenied):
            gate.verify_approval(task3, plan)


if __name__ == "__main__":
    unittest.main()
