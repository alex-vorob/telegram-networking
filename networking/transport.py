"""HTTP client for the Telegram Bot API. Exceptions never contain the token URL."""
from pathlib import Path

import requests


class TelegramError(RuntimeError):
    def __init__(self, method, code, description="", retry_after=0, *, before_send=False):
        self.code = int(code)
        self.description = description
        self.retry_after = int(retry_after or 0)
        self.before_send = before_send
        super().__init__(f"Telegram {method} (HTTP {self.code})")


class Telegram:
    def __init__(self, token):
        if not token or ":" not in token or any(ch.isspace() for ch in token):
            raise ValueError("Некорректный формат bot-token")
        self._base = f"https://api.telegram.org/bot{token}/"
        self.session = requests.Session()

    def _send(self, method, *, timeout=25, **kwargs):
        try:
            response = self.session.post(self._base + method, timeout=(6, timeout), **kwargs)
        except requests.ConnectTimeout:
            raise TelegramError(method, 503, before_send=True) from None
        except requests.RequestException:
            raise TelegramError(method, 503) from None
        try:
            result = response.json()
        except ValueError:
            raise TelegramError(method, response.status_code if not response.ok else 502) from None
        if not result.get("ok"):
            raise TelegramError(method, result.get("error_code", response.status_code),
                                result.get("description", ""), (result.get("parameters") or {}).get("retry_after"))
        return result["result"]

    def call(self, method, **params):
        return self._send(method, json=params, timeout=25 + int(params.get("timeout", 0)))

    def document(self, chat_id, path):
        with Path(path).open("rb") as pdf:
            return self._send("sendDocument", data={"chat_id": str(chat_id)},
                              files={"document": ("Резюме.pdf", pdf, "application/pdf")})
