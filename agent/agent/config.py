import os
from dataclasses import dataclass

BASE_DIR = "/var/lib/agent"
STATE_DIR = os.path.join(BASE_DIR, "state")
MEMORY_DIR = os.path.join(BASE_DIR, "memory")
BACKUP_DIR = os.path.join(BASE_DIR, "backups")
JOURNAL_PATH = "/var/log/agent/journal.jsonl"


@dataclass
class Config:
    deepseek_api_key: str
    deepseek_base_url: str
    deepseek_model: str
    target_host: str
    target_user: str
    target_key: str
    target_ssh_port: int
    telegram_token: str
    telegram_chat_id: str
    watcher_enabled: bool
    watcher_interval: int
    ssh_timeout: int
    max_verify_rounds: int
    max_agent_turns: int
    web_enabled: bool
    web_host: str
    web_port: int
    web_user: str
    web_password: str

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            deepseek_api_key=os.environ.get("DEEPSEEK_API_KEY", "").strip(),
            deepseek_base_url=os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/"),
            deepseek_model=os.environ.get("DEEPSEEK_MODEL", "deepseek-chat"),
            target_host=os.environ.get("TARGET_SSH_HOST", "target"),
            target_user=os.environ.get("TARGET_SSH_USER", "ops"),
            target_key=os.environ.get("TARGET_SSH_KEY", "/keys/id_ed25519"),
            target_ssh_port=int(os.environ.get("TARGET_SSH_PORT", "22") or "22"),
            telegram_token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
            watcher_enabled=os.environ.get("WATCHER_ENABLED", "0").lower() in ("1", "true", "yes"),
            watcher_interval=int(os.environ.get("WATCHER_INTERVAL_SEC", "300")),
            ssh_timeout=int(os.environ.get("SSH_TIMEOUT_SEC", "60")),
            max_verify_rounds=int(os.environ.get("MAX_VERIFY_ROUNDS", "4")),
            max_agent_turns=int(os.environ.get("MAX_AGENT_TURNS", "18")),
            web_enabled=os.environ.get("WEB_ENABLED", "1").lower() in ("1", "true", "yes"),
            web_host=os.environ.get("WEB_HOST", "0.0.0.0"),
            web_port=int(os.environ.get("WEB_PORT", "8080")),
            web_user=os.environ.get("WEB_USER", "admin"),
            web_password=os.environ.get("WEB_PASSWORD", ""),
        )

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_token and self.telegram_chat_id)
