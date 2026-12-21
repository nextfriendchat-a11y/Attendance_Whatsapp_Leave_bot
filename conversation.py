"""SL/CL conversation flow.

type -> month -> single/multiple -> date(s) -> confirm -> apply + notify managers and HR.

Current and next month are applied directly. An earlier month (up to 12 months back) is sent to HR,
who reply APPROVE <ref> or REJECT <ref> on WhatsApp; only then is the leave marked.
"""

from __future__ import annotations

import logging
import os
import re
import time
from datetime import date, datetime, timedelta
from typing import Callable

from phone_utils import normalize_phone, to_chat_id
from website_client import WebsiteClient, WebsiteError

log = logging.getLogger("conversation")

SESSION_TIMEOUT_SECONDS = 15 * 60
MAX_RANGE_DAYS = 31
MAX_MONTHS_BACK = 12

TYPE_NAMES = {"SL": "Sick Leave (SL)", "CL": "Casual Leave (CL)", "AL": "Annual Leave (AL)"}

YES = {"yes", "y", "confirm", "ok", "okay", "haan", "han", "ji", "jee"}
NO = {"no", "n", "nahi", "nai", "nope"}
CANCEL = {"cancel", "stop", "exit", "quit", "reset"}
BALANCE = {"balance", "leaves", "leave balance", "my leaves", "remaining"}

MONTH_NAMES = {
    "january": 1, "jan": 1,
    "february": 2, "feb": 2,
    "march": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5,
    "june": 6, "jun": 6,
    "july": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10,
    "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}

HELP_TEXT = (
    "Servion HR leave assistant\n\n"
    "Send *SL* to apply for Sick Leave\n"
    "Send *CL* to apply for Casual Leave\n"
    "Send *BALANCE* to see your remaining leaves\n"
    "Send *LINK* to get the attendance portal link\n"
    "Send *CANCEL* at any time to stop"
)

CLOCK_HELP_TEXT = (
    "Remote attendance\n\n"
    "Send *CLOCK IN* (or *LOGIN*) when you start work\n"
    "Send *CLOCK OUT* (or *LOGOUT*) when you finish"
)

_CLOCK_POLITE = r"(?:\s+(?:please|pls|plz))?[.!]*"
_CLOCK_IN_RE = re.compile(
    r"(?:(?:clock|check|punch|log)[\s\-_.]*in|login|clockin|checkin|punchin)" + _CLOCK_POLITE
)
_CLOCK_OUT_RE = re.compile(
    r"(?:(?:clock|check|punch|log)[\s\-_.]*out|logout|clockout|checkout|punchout)" + _CLOCK_POLITE
)

HR_HELP_TEXT = (
    "HR commands\n\n"
    "*PENDING* - list leave requests waiting for approval\n"
    "*APPROVE <ref>* - approve a request\n"
    "*REJECT <ref>* - reject a request"
)

Sender = Callable[[str, str], bool]

LINK_KEYWORDS = {"link", "links", "url", "portal", "website", "site", "web", "weblink", "lnk"}
LINK_FILLER = {
    "what", "whats", "what's", "is", "are", "the", "a", "an", "your", "our", "my", "me", "us", "of", "for", "to",
    "send", "give", "share", "tell", "need", "want", "get", "pls", "plz", "please", "hi", "hello", "hey", "salam",
    "bot", "attendance", "portal", "website", "site", "web", "employee", "login", "hr", "servion", "official",
    "address", "page", "app", "it", "this", "can", "you", "i", "where", "do", "find", "again", "new", "latest",
    "bhejo", "bhej", "dena", "de", "do", "dein", "dijiye", "kya", "hai", "ka", "ki", "ko", "mujhe", "mujhay",
    "chahiye", "chahie", "btao", "batao", "bataiye", "yeh", "ye", "wo", "woh", "aur", "or",
}


def detect_type(text: str) -> str | None:
    t = text.lower().strip()
    if re.fullmatch(r"(sl|s\.l\.?|sick|sick leave|sick leaves)", t):
        return "SL"
    if re.fullmatch(r"(cl|c\.l\.?|casual|casual leave|casual leaves)", t):
        return "CL"
    if re.fullmatch(r"(leave|apply leave|apply|chutti|chhutti|off)", t):
        return "ASK"
    return None


def is_link_request(text: str) -> bool:
    """True when the message is just asking for the portal link, e.g. 'link', 'what is the link', 'link bhejo'."""
    if re.search(r"\d", text):
        return False
    words = re.findall(r"[a-z']+", text.lower())
    if not words or len(words) > 8:
        return False
    return any(w in LINK_KEYWORDS for w in words) and all(w in LINK_KEYWORDS or w in LINK_FILLER for w in words)


def parse_clock(text: str) -> str | None:
    """'in' for clock-in / login, 'out' for clock-out / logout; None when the text is not a clock command."""
    t = re.sub(r"\s+", " ", text.lower().strip())
    if _CLOCK_IN_RE.fullmatch(t):
        return "in"
    if _CLOCK_OUT_RE.fullmatch(t):
        return "out"
    return None


def parse_hr_command(text: str) -> tuple[str, str | None] | None:
    """('approve'|'reject', ref) or ('pending', None); None when the text is not an HR command."""
    t = re.sub(r"\s+", " ", text.lower().strip())
    if t == "pending":
        return "pending", None
    m = re.fullmatch(r"(approve|approved|reject|rejected|decline|deny)\s+([a-z0-9]{4,8})(?:\s.*)?", t)
    if m:
        decision = "approve" if m.group(1).startswith("approve") else "reject"
        return decision, m.group(2).upper()
    return None


def fmt_date(d: date) -> str:
    return d.strftime("%a %d-%b-%Y")


def out_when(res: dict) -> str:
    """Date the clock-out actually happened (only set for an overnight clock-out)."""
    return fmt_date(date.fromisoformat(res["outDate"])) if res.get("outDate") else ""


def shift_of(res: dict) -> str:
    """' (shift of Thu 17-Dec-2026)' when a clock-out after midnight was attached to the previous day's record."""
    if res.get("overnight") and res.get("date"):
        return f" (shift of {fmt_date(date.fromisoformat(res['date']))})"
    return ""


def fmt_num(n: float) -> str:
    return str(int(n)) if float(n).is_integer() else f"{n:.1f}"


def is_weekend(d: date) -> bool:
    """Only Sunday is skipped; Saturday is allowed (some staff work alternate Saturdays)."""
    return d.weekday() == 6


# —— month helpers ——
def month_index(year: int, month: int) -> int:
    return year * 12 + month - 1


def add_months(year: int, month: int, delta: int) -> tuple[int, int]:
    idx = month_index(year, month) + delta
    return idx // 12, idx % 12 + 1


def month_label(year: int, month: int) -> str:
    return date(year, month, 1).strftime("%B %Y")


def resolve_month(text: str, today: date, allow_numeric: bool) -> tuple[int, int] | str:
    """Resolve typed text to (year, month) within [12 months back, next month], or an error message."""
    t = re.sub(r"\s+", " ", text.lower().strip())
    now_idx = month_index(today.year, today.month)
    lo, hi = now_idx - MAX_MONTHS_BACK, now_idx + 1
    out_of_range = (
        f"I can accept the current month, next month, or an earlier month up to {MAX_MONTHS_BACK} months back."
    )

    month: int | None = None
    year: int | None = None
    m = re.fullmatch(r"([a-z]+)\.?(?:[\s\-/]*(\d{2,4}))?", t)
    if m and m.group(1) in MONTH_NAMES:
        month = MONTH_NAMES[m.group(1)]
        year = int(m.group(2)) if m.group(2) else None
    elif allow_numeric:
        m = re.fullmatch(r"(\d{4})[-/.](\d{1,2})", t)
        if m:
            year, month = int(m.group(1)), int(m.group(2))
        else:
            m = re.fullmatch(r"(\d{1,2})(?:[-/.\s](\d{2,4}))?", t)
            if m:
                month = int(m.group(1))
                year = int(m.group(2)) if m.group(2) else None
    if month is None or not 1 <= month <= 12:
        return "Please send a month name (e.g. *October*) or number 1-12, optionally with the year (e.g. *10-2026*)."

    if year is not None:
        if year < 100:
            year += 2000
        if not lo <= month_index(year, month) <= hi:
            return out_of_range
        return year, month

    # No year: prefer the current month, then next month, then the most recent earlier occurrence.
    candidates = [0, 1] + [-k for k in range(1, MAX_MONTHS_BACK + 1)]
    for delta in candidates:
        y, mo = add_months(today.year, today.month, delta)
        if mo == month:
            return y, mo
    return out_of_range


def parse_single(text: str, today: date, year: int, month: int) -> date | str:
    label = month_label(year, month)
    t = text.lower().strip()
    chosen: date | None = None
    if t in {"today", "aaj"}:
        chosen = today
    elif t == "tomorrow":
        chosen = today + timedelta(days=1)
    else:
        m = re.fullmatch(r"(\d{1,2})", t)
        if m:
            try:
                return date(year, month, int(m.group(1)))
            except ValueError:
                return f"{label} has no day {m.group(1)}. Please send a valid day number."
        m = re.fullmatch(r"(\d{1,2})[-/.](\d{1,2})(?:[-/.](\d{2,4}))?", t)
        if m:
            y = int(m.group(3)) if m.group(3) else year
            if y < 100:
                y += 2000
            try:
                chosen = date(y, int(m.group(2)), int(m.group(1)))
            except ValueError:
                return "That date is not valid. Please send the day number, e.g. *5*."
        else:
            return (
                f"Please send only the day number, e.g. *5* (month is {label}), "
                "or *today* / *tomorrow*."
            )
    if (chosen.year, chosen.month) != (year, month):
        return f"{fmt_date(chosen)} is not in {label}. Please send a day in {label}."
    return chosen


def parse_range(text: str, year: int, month: int) -> tuple[date, date] | str:
    label = month_label(year, month)
    t = text.lower().strip()
    m = re.fullmatch(r"(\d{1,2})\s*(?:-|to|till|until|se)\s*(\d{1,2})", t)
    if not m:
        return f"Please send the range as day numbers, e.g. *3-6* (month is {label})."
    try:
        start = date(year, month, int(m.group(1)))
        end = date(year, month, int(m.group(2)))
    except ValueError:
        return f"Those days are not valid for {label}. Example: *3-6*."
    if end < start:
        return "The end day must be after the start day. Example: *3-6*."
    if (end - start).days + 1 > MAX_RANGE_DAYS:
        return f"A request can cover at most {MAX_RANGE_DAYS} days."
    return start, end


def working_days(start: date, end: date) -> list[date]:
    out = []
    d = start
    while d <= end:
        if not is_weekend(d):
            out.append(d)
        d += timedelta(days=1)
    return out


def describe_dates(days: list[date]) -> str:
    if len(days) == 1:
        return fmt_date(days[0])
    return f"{fmt_date(days[0])} to {fmt_date(days[-1])} ({len(days)} working days)\n" + "\n".join(
        f"• {fmt_date(d)}" for d in days
    )


def notified_line(recipients: list[dict]) -> str:
    has_manager = any("manager" in (r.get("roles") or []) for r in recipients)
    has_hr = any("hr" in (r.get("roles") or []) for r in recipients)
    if has_manager and has_hr:
        return "Your manager and HR have been notified."
    if has_hr:
        return "HR has been notified (no manager is linked to you)."
    if has_manager:
        return "Your manager has been notified."
    return "No manager or HR contact is configured yet, so please inform them directly."


class ConversationEngine:
    def __init__(self, website: WebsiteClient, send: Sender, now_fn: Callable[[], datetime], state: dict):
        self.website = website
        self.send = send
        self.now_fn = now_fn
        self.state = state.setdefault("conversations", {})

    # —— state helpers ——
    def _get(self, chat_id: str) -> dict:
        conv = self.state.get(chat_id)
        if conv and time.time() - conv.get("updated", 0) > SESSION_TIMEOUT_SECONDS:
            conv = None
        if not conv:
            conv = {"step": "idle"}
            self.state[chat_id] = conv
        return conv

    def _set(self, chat_id: str, **fields) -> None:
        conv = {"step": "idle", **fields, "updated": time.time()}
        self.state[chat_id] = conv

    def _reset(self, chat_id: str) -> None:
        self.state.pop(chat_id, None)

    # —— entry point ——
    def handle(self, chat_id: str, text: str, phone: str | None, message_id: str | None) -> None:
        raw = (text or "").strip()
        lower = re.sub(r"\s+", " ", raw.lower())

        m = re.fullmatch(r"link\s+(\S+)\s+(\d{3,8})", lower)
        if m:
            self._handle_link(chat_id, phone, m.group(1), m.group(2))
            return

        try:
            who = self.website.lookup(phone, chat_id)
        except WebsiteError as err:
            log.error("lookup failed for %s: %s", chat_id, err)
            self.send(chat_id, "Sorry, the leave system is not reachable right now. Please try again in a few minutes.")
            return

        if is_link_request(lower):
            self._reset(chat_id)
            # Prefer the link from the website (admin-editable). Fall back to PORTAL_URL in Whatsapp/.env
            # when the website response has none (e.g. the website has not been redeployed yet).
            portal_url = (who.get("portalUrl") or os.getenv("PORTAL_URL") or "").strip()
            if portal_url:
                self.send(chat_id, f"Attendance portal link:\n{portal_url}")
            else:
                log.warning(
                    "Link request from %s but no portal URL: lookup returned none and PORTAL_URL is unset "
                    "(redeploy the Website or set PORTAL_URL in Whatsapp/.env)",
                    chat_id,
                )
                self.send(chat_id, "Sorry, the portal link is not available right now. Please ask HR for the link.")
            return

        if not who.get("found"):
            self.send(
                chat_id,
                "Your WhatsApp number is not registered with Servion HR.\n\n"
                "To link it once, reply:\n*LINK <employee code> <PIN>*\n"
                "e.g. LINK 49 1234 (the same PIN you use on the employee portal).",
            )
            return

        contact = who.get("contact") or {}

        # HR approval commands work even for HR contacts that are not linked to an employee.
        hr_cmd = parse_hr_command(lower)
        if hr_cmd:
            self._handle_hr_command(chat_id, phone, contact, hr_cmd)
            return

        employee = who.get("employee")
        if not employee:
            if contact.get("isHr"):
                self.send(chat_id, f"Hi {contact.get('name', '')}.\n\n{HR_HELP_TEXT}")
            else:
                self.send(
                    chat_id,
                    f"Hi {contact.get('name', '')}, this number is not linked to an employee record. "
                    "Please contact HR to link it.",
                )
            return

        clock_action = parse_clock(lower)
        if clock_action:
            self._reset(chat_id)
            self._handle_clock(chat_id, employee, who, clock_action, message_id)
            return

        if lower in CANCEL:
            self._reset(chat_id)
            self.send(chat_id, "Cancelled. Send *SL* or *CL* to start again.")
            return
        if lower in BALANCE:
            self._reset(chat_id)
            self.send(chat_id, self._balance_text(employee, who.get("balance")))
            return

        conv = self._get(chat_id)
        step = conv.get("step", "idle")
        today = self.now_fn().date()

        if step == "idle":
            leave_type = detect_type(lower)
            if leave_type == "ASK":
                self._set(chat_id, step="type")
                self.send(chat_id, f"Hi {employee['name']}, which leave?\n1. Sick Leave (SL)\n2. Casual Leave (CL)")
            elif leave_type in ("SL", "CL"):
                self._ask_month(chat_id, employee, leave_type, today)
            else:
                help_text = HELP_TEXT
                if who.get("remoteAllowed"):
                    help_text += "\n\n" + CLOCK_HELP_TEXT
                if contact.get("isHr"):
                    help_text += "\n\n" + HR_HELP_TEXT
                self.send(chat_id, f"Hi {employee['name']}.\n\n{help_text}")
            return

        if step == "type":
            leave_type = {"1": "SL", "2": "CL"}.get(lower) or detect_type(lower)
            if leave_type in ("SL", "CL"):
                self._ask_month(chat_id, employee, leave_type, today)
            else:
                self.send(chat_id, "Please reply *1* for Sick Leave (SL) or *2* for Casual Leave (CL).")
            return

        leave_type = conv.get("type")

        if step == "month":
            self._handle_month(chat_id, lower, leave_type, today)
            return

        if step == "past_month":
            resolved = resolve_month(lower, today, allow_numeric=True)
            if isinstance(resolved, str):
                self.send(chat_id, resolved)
                return
            self._after_month(chat_id, leave_type, resolved[0], resolved[1], today)
            return

        year = conv.get("year")
        month = conv.get("month")
        past = bool(conv.get("past"))
        if year is None or month is None:
            self._reset(chat_id)
            self.send(chat_id, HELP_TEXT)
            return
        label = month_label(year, month)

        if step == "mode":
            if lower in {"1", "single", "one", "single day", "1 day"}:
                self._set(chat_id, step="single", type=leave_type, year=year, month=month, past=past)
                example = today.day if (today.year, today.month) == (year, month) else 5
                self.send(
                    chat_id,
                    f"Which date? Send only the day number (e.g. *{example}*) — month is {label}."
                    + ("\nYou can also send *today* or *tomorrow*." if (today.year, today.month) == (year, month) else ""),
                )
            elif lower in {"2", "multiple", "multi", "many", "multiple days", "range"}:
                self._set(chat_id, step="range", type=leave_type, year=year, month=month, past=past)
                self.send(
                    chat_id,
                    f"Send the range as day numbers, e.g. *3-6* — month is {label}.\n"
                    "Sundays are skipped automatically.",
                )
            else:
                self.send(chat_id, "Please reply *1* for a single day or *2* for multiple days.")
            return

        if step == "single":
            parsed = parse_single(lower, today, year, month)
            if isinstance(parsed, str):
                self.send(chat_id, parsed)
                return
            if is_weekend(parsed):
                self.send(chat_id, f"{fmt_date(parsed)} is a Sunday. Please send another day.")
                return
            self._ask_confirm(chat_id, leave_type, [parsed], year, month, past)
            return

        if step == "range":
            parsed = parse_range(lower, year, month)
            if isinstance(parsed, str):
                self.send(chat_id, parsed)
                return
            days = working_days(*parsed)
            if not days:
                self.send(chat_id, "That range has only Sundays. Please send another range.")
                return
            self._ask_confirm(chat_id, leave_type, days, year, month, past)
            return

        if step == "confirm":
            if lower in YES:
                dates = [date.fromisoformat(d) for d in conv.get("dates", [])]
                self._reset(chat_id)
                if past:
                    self._request_approval(chat_id, employee, leave_type, dates, who.get("teams") or [])
                else:
                    self._apply(chat_id, employee, leave_type, dates, message_id)
            elif lower in NO:
                self._reset(chat_id)
                self.send(chat_id, "Cancelled. Nothing was marked. Send *SL* or *CL* to start again.")
            else:
                self.send(chat_id, "Please reply *YES* to confirm or *NO* to cancel.")
            return

        self._reset(chat_id)
        self.send(chat_id, HELP_TEXT)

    # —— steps ——
    def _ask_month(self, chat_id: str, employee: dict, leave_type: str, today: date) -> None:
        self._set(chat_id, step="month", type=leave_type)
        nxt = add_months(today.year, today.month, 1)
        self.send(
            chat_id,
            f"{TYPE_NAMES[leave_type]} for {employee['name']}.\n\n"
            "Which month?\n"
            f"1. {month_label(today.year, today.month)} (this month)\n"
            f"2. {month_label(*nxt)} (next month)\n"
            "3. An earlier month (needs HR approval)",
        )

    def _handle_month(self, chat_id: str, lower: str, leave_type: str, today: date) -> None:
        if lower == "1":
            self._after_month(chat_id, leave_type, today.year, today.month, today)
            return
        if lower == "2":
            year, month = add_months(today.year, today.month, 1)
            self._after_month(chat_id, leave_type, year, month, today)
            return
        if lower == "3":
            self._set(chat_id, step="past_month", type=leave_type)
            prev_name = date(*add_months(today.year, today.month, -1), 1).strftime("%B")
            self.send(
                chat_id,
                f"Which earlier month? Send the month name (e.g. *{prev_name}*) "
                f"or number 1-12, optionally with the year (e.g. *10-{today.year}*). "
                f"Up to {MAX_MONTHS_BACK} months back.\nHR must approve it before it is marked.",
            )
            return
        if lower.isdigit():
            self.send(chat_id, "Please reply *1* (this month), *2* (next month) or *3* (earlier month).")
            return
        resolved = resolve_month(lower, today, allow_numeric=False)
        if isinstance(resolved, str):
            self.send(chat_id, "Please reply *1* (this month), *2* (next month) or *3* (earlier month), or send a month name.")
            return
        self._after_month(chat_id, leave_type, resolved[0], resolved[1], today)

    def _after_month(self, chat_id: str, leave_type: str, year: int, month: int, today: date) -> None:
        past = month_index(year, month) < month_index(today.year, today.month)
        self._set(chat_id, step="mode", type=leave_type, year=year, month=month, past=past)
        note = "\n\nThis is an earlier month, so HR must approve it." if past else ""
        self.send(
            chat_id,
            f"{TYPE_NAMES[leave_type]} for *{month_label(year, month)}*.{note}\n\n"
            "Is it for a single day or multiple days?\n1. Single day\n2. Multiple days",
        )

    def _ask_confirm(
        self, chat_id: str, leave_type: str, days: list[date], year: int, month: int, past: bool
    ) -> None:
        self._set(
            chat_id,
            step="confirm",
            type=leave_type,
            year=year,
            month=month,
            past=past,
            dates=[d.isoformat() for d in days],
        )
        if len(days) == 1:
            body = f"Please confirm:\n*{TYPE_NAMES[leave_type]}* on *{fmt_date(days[0])}* (1 day)."
        else:
            lines = "\n".join(f"• {fmt_date(d)}" for d in days)
            body = (
                f"Please confirm:\n*{TYPE_NAMES[leave_type]}* from *{fmt_date(days[0])}* to "
                f"*{fmt_date(days[-1])}* — {len(days)} working days:\n{lines}"
            )
        if past:
            tail = (
                "\n\nThis is an earlier month, so it needs *HR approval*. Nothing is marked until HR approves.\n"
                "Reply *YES* to send the request to HR or *NO* to cancel."
            )
        else:
            tail = "\n\nReply *YES* to confirm or *NO* to cancel."
        self.send(chat_id, body + tail)

    # —— apply directly (current / next month) ——
    def _apply(self, chat_id: str, employee: dict, leave_type: str, days: list[date], message_id: str | None) -> None:
        try:
            res = self.website.apply_leave(employee["code"], leave_type, [d.isoformat() for d in days], message_id)
        except WebsiteError as err:
            log.error("apply-leave failed for %s: %s", employee["code"], err)
            self.send(chat_id, f"Sorry, your leave could not be saved ({err}). Please try again or contact HR.")
            return

        text = self._result_text(res, leave_type, "has been marked")
        if text is None:
            skipped = [r for r in res.get("results", []) if not r.get("applied")]
            reasons = "\n".join(f"• {r['date']}: {r.get('reason', '')}" for r in skipped)
            self.send(chat_id, f"No leave was marked:\n{reasons}\n\nPlease contact HR if this is wrong.")
            return
        self.send(chat_id, text + "\n" + notified_line(res.get("recipients") or []))
        self._notify(res, employee, leave_type)

    def _result_text(self, res: dict, leave_type: str, verb: str) -> str | None:
        applied = [date.fromisoformat(d) for d in res.get("applied", [])]
        if not applied:
            return None
        skipped = [r for r in res.get("results", []) if not r.get("applied")]
        remaining = res.get("remaining", 0)
        total = (res.get("balance") or {}).get(leave_type.lower(), {}).get("total", 0)
        lines = "\n".join(f"• {fmt_date(d)}" for d in applied)
        msg = f"Your *{TYPE_NAMES[leave_type]}* {verb} for {len(applied)} day(s):\n{lines}"
        if skipped:
            msg += "\n\nNot marked:\n" + "\n".join(f"• {r['date']}: {r.get('reason', '')}" for r in skipped)
        msg += f"\n\nRemaining {leave_type}: *{fmt_num(remaining)}* of {fmt_num(total)}"
        if res.get("overdrawn"):
            msg += f"\n⚠️ You have exceeded your {leave_type} entitlement. HR has been informed."
        return msg

    def _notify(
        self,
        res: dict,
        employee: dict,
        leave_type: str,
        approved_by: str | None = None,
        skip_phone: str | None = None,
    ) -> None:
        recipients = res.get("recipients") or []
        if not recipients:
            log.warning("No manager/HR recipients configured for %s", employee["code"])
            return
        applied = [date.fromisoformat(d) for d in res.get("applied", [])]
        if not applied:
            return
        remaining = res.get("remaining", 0)
        total = (res.get("balance") or {}).get(leave_type.lower(), {}).get("total", 0)
        teams = ", ".join(res.get("teams") or []) or "—"
        stamp = self.now_fn().strftime("%d-%b-%Y %I:%M %p")
        text = (
            "*Leave notification*\n\n"
            f"Employee: *{employee['name']}* (Code {employee['code']})\n"
            f"Team: {teams}\n"
            f"Type: *{TYPE_NAMES[leave_type]}*\n"
            f"Date: {describe_dates(applied)}\n"
            f"Remaining {leave_type}: {fmt_num(remaining)} of {fmt_num(total)}"
        )
        if res.get("overdrawn"):
            text += f"\n⚠️ Exceeds entitlement by {fmt_num(-remaining)} day(s)"
        if approved_by:
            text += f"\n\nEarlier-month leave approved by HR ({approved_by}) via WhatsApp on {stamp}. Marked in attendance."
        else:
            text += f"\n\nApplied via WhatsApp on {stamp}. Marked in attendance automatically."

        notified = []
        for r in recipients:
            if skip_phone and normalize_phone(r.get("phone")) == skip_phone:
                continue
            chat = to_chat_id(r.get("phone"))
            ok = bool(chat) and self.send(chat, text)
            notified.append({"name": r.get("name"), "phone": r.get("phone"), "ok": ok})
        if res.get("requestId"):
            self.website.notified(res["requestId"], notified)

    # —— remote attendance: CLOCK IN / CLOCK OUT ——
    def _handle_clock(self, chat_id: str, employee: dict, who: dict, action: str, message_id: str | None) -> None:
        if not who.get("remoteAllowed"):
            self.send(
                chat_id,
                "Remote attendance is not enabled for your account, so you cannot clock in or out on WhatsApp. "
                "Please contact HR.",
            )
            return
        try:
            res = self.website.clock(employee["code"], action, message_id)
        except WebsiteError as err:
            log.warning("clock %s failed for %s: %s", action, employee["code"], err)
            self.send(chat_id, f"Could not clock {action}: {err}")
            return

        when = fmt_date(date.fromisoformat(res["date"])) if res.get("date") else ""
        if action == "in":
            text = f"✅ Clocked in at *{res.get('time12h', '')}* — {when}."
            if res.get("isLate"):
                mins = int(round(float(res.get("lateHours") or 0) * 60))
                deadline = f" (deadline {res['shiftStart12h']})" if res.get("shiftStart12h") else ""
                text += f"\n⚠️ You are late by {mins} min{deadline}."
            text += "\n\nSend *CLOCK OUT* when you finish."
        else:
            text = (
                f"✅ Clocked out at *{res.get('time12h', '')}* — {out_when(res) or when}"
                f"{shift_of(res)}.\n"
                f"You clocked in at {res.get('timeIn12h', '')}. Thank you!"
            )
        self.send(chat_id, text + "\n" + notified_line(res.get("recipients") or []))
        self._notify_clock(res, employee, action)

    def _notify_clock(self, res: dict, employee: dict, action: str) -> None:
        recipients = res.get("recipients") or []
        if not recipients:
            log.warning("No manager/HR recipients configured for %s", employee["code"])
            return
        teams = ", ".join(res.get("teams") or []) or "—"
        stamp = self.now_fn().strftime("%d-%b-%Y %I:%M %p")
        when = fmt_date(date.fromisoformat(res["date"])) if res.get("date") else ""
        label = "Clock in" if action == "in" else "Clock out"
        text = (
            "*Remote attendance*\n\n"
            f"Employee: *{employee['name']}* (Code {employee['code']})\n"
            f"Team: {teams}\n"
            f"Action: *{label}* at {res.get('time12h', '')}\n"
            f"Date: {out_when(res) or when}{shift_of(res)}"
        )
        if action == "in" and res.get("isLate"):
            mins = int(round(float(res.get("lateHours") or 0) * 60))
            text += f"\n⚠️ Late by {mins} min"
        if action == "out" and res.get("timeIn12h"):
            text += f"\nClocked in at: {res['timeIn12h']}"
        text += f"\n\nMarked via WhatsApp on {stamp}."
        for r in recipients:
            chat = to_chat_id(r.get("phone"))
            if not chat or not self.send(chat, text):
                log.warning("Could not notify %s about %s", r.get("name"), label)

    # —— earlier month: request HR approval ——
    def _request_approval(
        self, chat_id: str, employee: dict, leave_type: str, days: list[date], teams: list[str]
    ) -> None:
        try:
            res = self.website.request_approval(employee["code"], leave_type, [d.isoformat() for d in days])
        except WebsiteError as err:
            log.error("request-approval failed for %s: %s", employee["code"], err)
            self.send(chat_id, f"Sorry, your request could not be sent ({err}). Please try again or contact HR.")
            return

        approval = res.get("approval") or {}
        ref = approval.get("ref", "")
        recipients = res.get("recipients") or []
        if not recipients:
            self.send(
                chat_id,
                f"Your request (ref *{ref}*) was saved, but no HR contact is configured to approve it. "
                "Please contact HR directly.",
            )
            return

        stamp = self.now_fn().strftime("%d-%b-%Y %I:%M %p")
        text = (
            "*Leave approval request*\n\n"
            f"Employee: *{employee['name']}* (Code {employee['code']})\n"
            f"Team: {', '.join(teams) or '—'}\n"
            f"Type: *{TYPE_NAMES[leave_type]}*\n"
            f"Date: {describe_dates(days)}\n"
            f"Ref: *{ref}*\n\n"
            "This is an earlier month, so it needs HR approval.\n"
            f"Reply *APPROVE {ref}* or *REJECT {ref}*.\n"
            f"Requested via WhatsApp on {stamp}."
        )
        notified = []
        for r in recipients:
            chat = to_chat_id(r.get("phone"))
            ok = bool(chat) and self.send(chat, text)
            notified.append({"name": r.get("name"), "phone": r.get("phone"), "ok": ok})
        self.website.notified(None, notified, approval_ref=ref)

        if any(n["ok"] for n in notified):
            self.send(
                chat_id,
                f"Your request has been sent to HR (ref *{ref}*). You will be notified when HR decides. "
                "Nothing is marked until it is approved.",
            )
        else:
            self.send(
                chat_id,
                f"Your request (ref *{ref}*) was saved, but HR could not be reached on WhatsApp. "
                "Please contact HR directly.",
            )

    # —— HR commands ——
    def _handle_hr_command(
        self, chat_id: str, phone: str | None, contact: dict, cmd: tuple[str, str | None]
    ) -> None:
        action, ref = cmd
        if not contact.get("isHr"):
            self.send(chat_id, "Only HR can approve or reject leave requests.")
            return

        if action == "pending":
            try:
                res = self.website.pending()
            except WebsiteError as err:
                self.send(chat_id, f"Could not load pending requests ({err}).")
                return
            items = res.get("pending") or []
            if not items:
                self.send(chat_id, "No leave requests are waiting for approval.")
                return
            lines = []
            for p in items:
                dates = [date.fromisoformat(d) for d in p.get("dates", [])]
                span = fmt_date(dates[0]) if len(dates) == 1 else f"{fmt_date(dates[0])} to {fmt_date(dates[-1])}"
                lines.append(
                    f"*{p['ref']}* — {p.get('employeeName', '')} (Code {p.get('employeeCode', '')}), "
                    f"{p.get('type', '')}, {len(dates)} day(s): {span}"
                )
            self.send(chat_id, "Pending leave requests:\n\n" + "\n".join(lines) + "\n\nReply *APPROVE <ref>* or *REJECT <ref>*.")
            return

        try:
            res = self.website.decide_leave(ref or "", action, phone, chat_id)
        except WebsiteError as err:
            log.warning("decide-leave failed for %s: %s", ref, err)
            self.send(chat_id, str(err))
            return

        approval = res.get("approval") or {}
        name = approval.get("employeeName", "")
        leave_type = approval.get("type", "")
        hr_name = contact.get("name", "HR")
        employee_chat = to_chat_id(res.get("employeePhone"))

        if res.get("decision") == "rejected":
            self.send(chat_id, f"Rejected request *{ref}* ({name}). The employee has been informed.")
            if employee_chat:
                self.send(
                    employee_chat,
                    f"Your *{TYPE_NAMES.get(leave_type, leave_type)}* request (ref *{ref}*) was *rejected* by HR. "
                    "Nothing was marked. Please contact HR if you have questions.",
                )
            return

        employee = res.get("employee") or {"code": approval.get("employeeCode", ""), "name": name}
        applied = res.get("applied") or []
        if not applied:
            skipped = [r for r in res.get("results", []) if not r.get("applied")]
            reasons = "\n".join(f"• {r['date']}: {r.get('reason', '')}" for r in skipped)
            self.send(chat_id, f"Approved *{ref}*, but no day could be marked:\n{reasons}")
            if employee_chat:
                self.send(
                    employee_chat,
                    f"HR approved your request (ref *{ref}*), but no day could be marked:\n{reasons}\n"
                    "Please contact HR.",
                )
            return

        self.send(chat_id, f"Approved request *{ref}* ({name}): {len(applied)} day(s) marked.")
        if employee_chat:
            text = self._result_text(res, leave_type, f"was approved by HR ({hr_name}) and marked")
            if text:
                self.send(employee_chat, text + "\n" + notified_line(res.get("recipients") or []))
        self._notify(res, employee, leave_type, approved_by=hr_name, skip_phone=normalize_phone(phone))

    def _handle_link(self, chat_id: str, phone: str | None, code: str, pin: str) -> None:
        try:
            res = self.website.link(chat_id, phone, code, pin)
        except WebsiteError as err:
            self.send(chat_id, f"Could not link: {err}")
            return
        name = (res.get("employee") or {}).get("name", "")
        self.send(
            chat_id,
            f"Linked to *{name}*. Please delete your PIN message from this chat.\n\n{HELP_TEXT}",
        )

    @staticmethod
    def _balance_text(employee: dict, balance: dict | None) -> str:
        b = balance or {}
        year = b.get("year", "")
        lines = []
        for key, label in (("sl", "Sick (SL)"), ("cl", "Casual (CL)"), ("al", "Annual (AL)")):
            x = b.get(key) or {"total": 0, "used": 0, "remaining": 0}
            lines.append(f"{label}: *{fmt_num(x['remaining'])}* left of {fmt_num(x['total'])} (used {fmt_num(x['used'])})")
        return f"Leave balance {year} — {employee['name']}\n\n" + "\n".join(lines)
