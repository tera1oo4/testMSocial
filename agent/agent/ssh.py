import os
import stat
import subprocess
import threading

from .config import STATE_DIR

_ensure_lock = threading.Lock()


class SSHError(Exception):
    pass


class HostExecutor:
    """Single SSH transport to the target host.

    The policy gate lives in gate.py; every call made through gate.py is logged
    to the journal. This class only knows how to run a command over SSH.
    """

    def __init__(self, cfg):
        self.cfg = cfg
        self.known_hosts = os.path.join(STATE_DIR, "known_hosts")
        self.key_copy = os.path.join(STATE_DIR, "ssh_key")

    def _prepare_key(self):
        src = self.cfg.target_key
        if not src or not os.path.exists(src):
            raise SSHError(f"SSH key not found at TARGET_SSH_KEY={src!r}")
        with _ensure_lock:
            try:
                src_stat = os.stat(src)
                need = True
                if os.path.exists(self.key_copy):
                    dst_stat = os.stat(self.key_copy)
                    if (dst_stat.st_mtime_ns, dst_stat.st_size) == (src_stat.st_mtime_ns, src_stat.st_size):
                        need = False
                if need:
                    with open(src, "rb") as f:
                        data = f.read()
                    tmp = self.key_copy + ".tmp"
                    with open(tmp, "wb") as f:
                        f.write(data)
                    os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
                    os.replace(tmp, self.key_copy)
                else:
                    os.chmod(self.key_copy, stat.S_IRUSR | stat.S_IWUSR)
            except OSError as e:
                raise SSHError(f"cannot prepare SSH key: {e}")
        return self.key_copy

    def _base_cmd(self):
        key = self._prepare_key()
        os.makedirs(STATE_DIR, exist_ok=True)
        return [
            "ssh",
            "-i", key,
            "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"UserKnownHostsFile={self.known_hosts}",
            "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=10",
            "-o", "ServerAliveCountMax=3",
            "-o", "LogLevel=ERROR",
            "-T",
            "-p", str(self.cfg.target_ssh_port),
            f"{self.cfg.target_user}@{self.cfg.target_host}",
        ]

    @staticmethod
    def _host_key_changed(stderr: str) -> bool:
        return ("REMOTE HOST IDENTIFICATION HAS CHANGED" in stderr or
                "Host key verification failed" in stderr)

    def _forget_host_key(self):
        """Remove stale host key after the target was recreated/re-keyed."""
        with _ensure_lock:
            try:
                if os.path.exists(self.known_hosts):
                    names = [self.cfg.target_host]
                    if self.cfg.target_ssh_port != 22:
                        names.append(f"[{self.cfg.target_host}]:{self.cfg.target_ssh_port}")
                    for name in names:
                        subprocess.run(
                            ["ssh-keygen", "-R", name, "-f", self.known_hosts],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, timeout=10,
                        )
                    for suffix in (".old",):
                        old = self.known_hosts + suffix
                        if os.path.exists(old):
                            try:
                                os.remove(old)
                            except OSError:
                                pass
            except Exception:
                try:
                    if os.path.exists(self.known_hosts):
                        os.remove(self.known_hosts)
                except OSError:
                    pass

    def run(self, command: str, timeout=None):
        """Run command on target; return (stdout, stderr, exit_code)."""
        timeout = timeout or self.cfg.ssh_timeout
        try:
            cmd = self._base_cmd() + [command]
        except SSHError as e:
            return "", str(e), 255
        try:
            for attempt in range(2):
                proc = subprocess.run(
                    cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, timeout=timeout,
                )
                out = proc.stdout.decode("utf-8", errors="replace")
                err = proc.stderr.decode("utf-8", errors="replace")
                if proc.returncode == 255 and attempt == 0 and self._host_key_changed(err):
                    # The lab/checking target may be recreated with a new host key while
                    # known_hosts lives on a persistent volume. Forget the old key and retry once.
                    self._forget_host_key()
                    continue
                return out, err, proc.returncode
            return out, err, proc.returncode
        except subprocess.TimeoutExpired as e:
            out = (e.stdout or b"").decode("utf-8", errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
            return out, f"command timed out after {timeout}s", 124
        except Exception as e:
            return "", f"ssh execution failed: {e}", 255

    def run_to_file(self, command: str, local_path: str, timeout=600):
        """Run command and stream stdout into a local file (used for backups).

        Returns (stderr, exit_code, bytes_written).
        """
        timeout = timeout or 600
        try:
            cmd = self._base_cmd() + [command]
        except SSHError as e:
            return str(e), 255, 0
        try:
            for attempt in range(2):
                with open(local_path, "wb") as f:
                    proc = subprocess.run(
                        cmd, stdin=subprocess.DEVNULL, stdout=f,
                        stderr=subprocess.PIPE, timeout=timeout,
                    )
                err = proc.stderr.decode("utf-8", errors="replace")
                if proc.returncode == 255 and attempt == 0 and self._host_key_changed(err):
                    self._forget_host_key()
                    continue
                size = os.path.getsize(local_path)
                return err, proc.returncode, size
            return err, proc.returncode, os.path.getsize(local_path) if os.path.exists(local_path) else 0
        except subprocess.TimeoutExpired:
            return f"command timed out after {timeout}s", 124, os.path.getsize(local_path) if os.path.exists(local_path) else 0
        except Exception as e:
            return f"backup command failed: {e}", 255, 0
