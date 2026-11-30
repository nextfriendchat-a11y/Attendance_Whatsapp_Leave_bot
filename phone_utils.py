"""Phone helpers matching Website/lib/phone.js (default country Pakistan, +92)."""

from __future__ import annotations

import re

DEFAULT_COUNTRY_CODE = "92"


def normalize_phone(value: str | None) -> str | None:
    if not value:
        return None
    raw = re.sub(r"@.*$", "", str(value).strip())
    digits = re.sub(r"[^\d+]", "", raw)
    if digits.startswith("+"):
        digits = re.sub(r"\D", "", digits[1:])
    elif digits.startswith("00"):
        digits = digits[2:]
    elif digits.startswith("0"):
        digits = DEFAULT_COUNTRY_CODE + digits[1:]
    elif len(digits) == 10 and digits.startswith("3"):
        digits = DEFAULT_COUNTRY_CODE + digits
    digits = re.sub(r"\D", "", digits)
    if not 10 <= len(digits) <= 15:
        return None
    return "+" + digits


def to_chat_id(phone: str | None) -> str | None:
    e164 = normalize_phone(phone)
    return f"{e164[1:]}@c.us" if e164 else None


def phone_from_chat_id(chat_id: str | None) -> str | None:
    """Only @c.us ids carry the phone number; @lid ids do not."""
    if chat_id and chat_id.endswith("@c.us"):
        return normalize_phone(chat_id)
    return None
