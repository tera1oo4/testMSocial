"""Minimal OpenAI-compatible client for DeepSeek (stdlib only, with retries)."""
import json
import time
import urllib.error
import urllib.request

from . import db


class LLMError(Exception):
    pass


RETRYABLE_CODES = {408, 409, 425, 429, 500, 502, 503, 504, 520, 522, 524}


class LLMClient:
    def __init__(self, cfg, role="ops"):
        self.cfg = cfg
        self.role = role

    def chat(self, task_id, messages, tools=None, max_tokens=3000, temperature=0.1):
        if not self.cfg.deepseek_api_key:
            raise LLMError("DEEPSEEK_API_KEY is not set")
        url = self.cfg.deepseek_base_url.rstrip("/") + "/chat/completions"
        payload = {
            "model": self.cfg.deepseek_model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        headers = {
            "Authorization": f"Bearer {self.cfg.deepseek_api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        last_err = None
        attempts = 5
        for attempt in range(attempts):
            req = urllib.request.Request(url, data=data, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=180) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                obj = json.loads(raw)
                if "error" in obj and not obj.get("choices"):
                    msg = str(obj["error"])
                    if ("cache_only_cold" in msg or "free-queue-full" in msg or "overloaded" in msg.lower()) and attempt < attempts - 1:
                        time.sleep(2 + attempt * 3)
                        continue
                    raise LLMError(f"LLM API error: {msg}")
                choices = obj.get("choices") or []
                if not choices:
                    raise LLMError(f"LLM API returned no choices: {raw[:500]}")
                message = choices[0].get("message") or {}
                usage = obj.get("usage") or {}
                db.add_usage(task_id, self.role, obj.get("model") or self.cfg.deepseek_model,
                             usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0))
                return message
            except urllib.error.HTTPError as e:
                body = ""
                try:
                    body = e.read().decode("utf-8", errors="replace")
                except Exception:
                    pass
                last_err = f"HTTP {e.code}: {body[:600]}"
                if e.code in RETRYABLE_CODES and attempt < attempts - 1:
                    time.sleep(2 + attempt * 4)
                    continue
                if "cache_only_cold" in body or "free-queue-full" in body:
                    if attempt < attempts - 1:
                        time.sleep(2 + attempt * 4)
                        continue
                raise LLMError(last_err)
            except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as e:
                last_err = f"{type(e).__name__}: {e}"
                if attempt < attempts - 1:
                    time.sleep(2 + attempt * 3)
                    continue
                raise LLMError(last_err)
        raise LLMError(last_err or "LLM request failed")
