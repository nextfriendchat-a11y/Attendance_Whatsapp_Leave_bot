"""Minimal OpenWA REST client (X-API-Key auth)."""

from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import quote

import requests

log = logging.getLogger("openwa")


class OpenWAError(RuntimeError):
    pass


class OpenWAClient:
    def __init__(self, base_url: str, api_key: str, session_id: str, timeout: float = 90.0):
        self.base = base_url.rstrip("/") + "/api"
        self.session_id = session_id
        self.timeout = timeout
        self.http = requests.Session()
        self.http.headers.update({"X-API-Key": api_key, "Content-Type": "application/json"})

    def _url(self, path: str) -> str:
        return f"{self.base}/sessions/{self.session_id}{path}"

    def _request(self, method: str, path: str, *, retries: int = 3, **kwargs: Any) -> Any:
        delay = 2.0
        last_err: Exception | None = None
        for attempt in range(1, retries + 1):
            try:
                res = self.http.request(method, self._url(path), timeout=self.timeout, **kwargs)
                if res.status_code >= 500 or res.status_code == 429:
                    raise OpenWAError(f"{method} {path} -> HTTP {res.status_code}: {res.text[:200]}")
                if not res.ok:
                    raise OpenWAError(f"{method} {path} -> HTTP {res.status_code}: {res.text[:200]}")
                if not res.content:
                    return None
                try:
                    return res.json()
                except ValueError:
                    return res.text
            except (requests.RequestException, OpenWAError) as err:
                last_err = err
                retryable = not isinstance(err, OpenWAError) or "HTTP 5" in str(err) or "HTTP 429" in str(err)
                if not retryable or attempt == retries:
                    break
                log.warning("OpenWA %s %s failed (attempt %d): %s", method, path, attempt, err)
                time.sleep(delay)
                delay *= 2
        raise OpenWAError(str(last_err))

    def session(self) -> dict:
        return self._request("GET", "")

    def chats(self) -> list[dict]:
        data = self._request("GET", "/chats")
        return data if isinstance(data, list) else (data or {}).get("chats", [])

    def messages(self, chat_id: str, limit: int = 20) -> list[dict]:
        data = self._request("GET", f"/messages?chatId={quote(chat_id, safe='')}&limit={limit}&offset=0")
        if isinstance(data, list):
            return data
        return (data or {}).get("messages", [])

    def contacts(self) -> list[dict]:
        data = self._request("GET", "/contacts")
        return data if isinstance(data, list) else (data or {}).get("contacts", [])

    def send_text(self, chat_id: str, text: str) -> Any:
        return self._request("POST", "/messages/send-text", json={"chatId": chat_id, "text": text})

    def mark_read(self, chat_id: str) -> None:
        try:
            self._request("POST", "/chats/read", retries=1, json={"chatId": chat_id})
        except OpenWAError as err:
            log.debug("mark_read failed for %s: %s", chat_id, err)
