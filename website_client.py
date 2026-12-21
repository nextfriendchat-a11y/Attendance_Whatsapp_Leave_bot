"""Client for the Website bot API (/api/bot/*), authenticated with X-Bot-Secret."""

from __future__ import annotations

import logging
import time
from typing import Any

import requests

log = logging.getLogger("website")


class WebsiteError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class WebsiteClient:
    def __init__(self, base_url: str, secret: str, timeout: float = 45.0):
        self.base = base_url.rstrip("/") + "/api/bot"
        self.timeout = timeout
        self.http = requests.Session()
        self.http.headers.update({"X-Bot-Secret": secret, "Content-Type": "application/json"})

    def _post(self, action: str, body: dict, retries: int = 3) -> dict:
        delay = 2.0
        last: Exception | None = None
        for attempt in range(1, retries + 1):
            try:
                res = self.http.post(f"{self.base}/{action}", json=body, timeout=self.timeout)
                data: Any
                try:
                    data = res.json()
                except ValueError:
                    data = {"error": res.text[:200]}
                if res.status_code >= 500:
                    raise WebsiteError(data.get("error") or f"HTTP {res.status_code}", res.status_code)
                if res.status_code in (401, 403):
                    raise WebsiteError(
                        f"Website rejected BOT_API_SECRET (HTTP {res.status_code}) at {self.base}: "
                        "make Whatsapp/.env BOT_API_SECRET equal the website's BOT_API_SECRET and "
                        "WEBSITE_BASE_URL point at that website, then restart both",
                        res.status_code,
                    )
                if not res.ok:
                    # 4xx are final (bad input, wrong PIN, unauthorized).
                    raise WebsiteError(data.get("error") or f"HTTP {res.status_code}", res.status_code)
                return data
            except requests.RequestException as err:
                last = err
            except WebsiteError as err:
                if err.status is not None and err.status < 500:
                    raise
                last = err
            if attempt < retries:
                log.warning("Website %s failed (attempt %d): %s", action, attempt, last)
                time.sleep(delay)
                delay *= 2
        raise WebsiteError(str(last))

    def lookup(self, phone: str | None, wa_id: str | None) -> dict:
        return self._post("lookup", {"phone": phone, "waId": wa_id})

    def link(self, wa_id: str, phone: str | None, code: str, pin: str) -> dict:
        return self._post("link", {"waId": wa_id, "phone": phone, "code": code, "pin": pin}, retries=1)

    def apply_leave(self, code: str, leave_type: str, dates: list[str], wa_message_id: str | None) -> dict:
        # Not retried: after a timeout the days may already be marked, and a retry would report them as skipped.
        return self._post(
            "apply-leave",
            {"code": code, "type": leave_type, "dates": dates, "waMessageId": wa_message_id},
            retries=1,
        )

    def clock(self, code: str, action: str, wa_message_id: str | None) -> dict:
        """Remote attendance: action is 'in' or 'out'. Not retried: a retry after a timeout could be reported as 'already marked'."""
        return self._post(
            "clock",
            {"code": code, "action": action, "waMessageId": wa_message_id},
            retries=1,
        )

    def request_approval(self, code: str, leave_type: str, dates: list[str]) -> dict:
        # Not retried: a retry after a timeout could create a second pending request.
        return self._post("request-approval", {"code": code, "type": leave_type, "dates": dates}, retries=1)

    def decide_leave(self, ref: str, decision: str, phone: str | None, wa_id: str | None) -> dict:
        # Not retried: approving applies the leave.
        return self._post(
            "decide-leave",
            {"ref": ref, "decision": decision, "phone": phone, "waId": wa_id},
            retries=1,
        )

    def pending(self) -> dict:
        return self._post("pending", {})

    def notified(
        self,
        request_id: str | None,
        notified: list[dict],
        approval_ref: str | None = None,
    ) -> None:
        body: dict = {"notified": notified}
        if request_id:
            body["requestId"] = request_id
        if approval_ref:
            body["approvalRef"] = approval_ref
        try:
            self._post("notified", body, retries=2)
        except WebsiteError as err:
            log.warning("Could not record notifications: %s", err)
