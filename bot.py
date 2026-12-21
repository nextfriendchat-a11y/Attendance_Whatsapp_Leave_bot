"""
Servion WhatsApp leave bot (SL / CL) — runs 24/7.

Polls the OpenWA session for incoming messages, runs the leave conversation, marks the leave
in the attendance system through the Website bot API, and notifies managers + HR.

Usage:
    python bot.py            # run forever
    python bot.py --check    # verify OpenWA + Website configuration and exit
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import tempfile
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from conversation import ConversationEngine
from openwa_client import OpenWAClient, OpenWAError, OpenWARateLimited
from phone_utils import normalize_phone, phone_from_chat_id
from website_client import WebsiteClient, WebsiteError

HERE = Path(__file__).resolve().parent
STATE_PATH = HERE / "state.json"
MAX_PROCESSED_IDS = 5000
CONTACTS_TTL_SECONDS = 600
TEXT_TYPES = {"text", "chat", ""}
MAX_CHATS_PER_POLL = 5  # keeps requests per poll low so OpenWA's rate limiter is not hit
UNREAD_RECHECK_SECONDS = 60  # how often a chat that stays "unread" is re-fetched when nothing new arrived

log = logging.getLogger("bot")
_running = True


def setup_logging() -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(os.getenv("LOG_LEVEL", "INFO").upper())
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    root.addHandler(console)
    file_handler = RotatingFileHandler(HERE / "bot.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)


def require_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        sys.exit(f"Missing {name} in Whatsapp/.env (see .env.example)")
    return value


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            log.warning("state.json unreadable, starting fresh: %s", err)
    return {}


def save_state(state: dict) -> None:
    state["processed"] = state.get("processed", [])[-MAX_PROCESSED_IDS:]
    fd, tmp = tempfile.mkstemp(dir=HERE, prefix=".state-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_PATH)


def message_id(msg: dict) -> str:
    mid = msg.get("id")
    if isinstance(mid, dict):
        mid = mid.get("_serialized") or mid.get("id")
    return str(mid or "")


def message_ts(msg: dict) -> float:
    ts = msg.get("timestamp") or 0
    try:
        ts = float(ts)
    except (TypeError, ValueError):
        return 0.0
    return ts / 1000 if ts > 1e12 else ts


def is_outgoing(msg: dict) -> bool:
    """OpenWA uses direction=outgoing; older payloads used fromMe."""
    if msg.get("fromMe"):
        return True
    return str(msg.get("direction") or "").lower() in {"outgoing", "out"}


class Bot:
    def __init__(self, openwa: OpenWAClient, website: WebsiteClient, tz: ZoneInfo, state: dict, backlog_seconds: int):
        self.openwa = openwa
        self.website = website
        self.tz = tz
        self.state = state
        self.state.setdefault("processed", [])
        self.state.setdefault("chat_ts", {})
        self.state.setdefault("chat_seen", {})
        self.state.setdefault("unread_checked", {})
        self.state.setdefault("since", time.time() - backlog_seconds)
        self.processed = set(self.state["processed"])
        self.own_phone: str | None = None
        self._contacts: dict[str, str] = {}
        self._contacts_at = 0.0
        self.engine = ConversationEngine(website, self.send, lambda: datetime.now(self.tz), state)

    def send(self, chat_id: str, text: str) -> bool:
        try:
            self.openwa.send_text(chat_id, text)
            return True
        except OpenWAError as err:
            log.error("send to %s failed: %s", chat_id, err)
            return False

    def resolve_phone(self, msg: dict, chat_id: str) -> str | None:
        phone = phone_from_chat_id(chat_id) or phone_from_chat_id(msg.get("from"))
        if phone:
            return phone
        contact = msg.get("contact") or {}
        phone = normalize_phone(contact.get("number"))
        if phone:
            return phone
        if time.time() - self._contacts_at > CONTACTS_TTL_SECONDS:
            try:
                self._contacts = {
                    c.get("id"): c.get("number") for c in self.openwa.contacts() if c.get("id") and c.get("number")
                }
                self._contacts_at = time.time()
            except OpenWAError as err:
                log.warning("contacts lookup failed: %s", err)
        return normalize_phone(self._contacts.get(chat_id))

    def poll_once(self) -> None:
        changed = False
        chats = self.openwa.chats()
        since = float(self.state["since"])
        unread_checked = self.state["unread_checked"]
        fetched = 0
        for chat in chats:
            chat_id = chat.get("id") or ""
            if not chat_id or chat.get("isGroup") or chat.get("kind") not in (None, "individual"):
                continue
            if chat_id in ("0@c.us", "status@broadcast"):
                continue
            last = float(self.state["chat_ts"].get(chat_id, since))
            chat_ts = message_ts(chat)
            seen = float(self.state["chat_seen"].get(chat_id, 0))
            unread = bool(chat.get("unreadCount"))
            already_seen = bool(chat_ts) and (chat_ts < since or chat_ts <= seen)
            if already_seen:
                # Nothing new since we last looked. A chat that merely stays "unread" is re-checked
                # at most once per UNREAD_RECHECK_SECONDS instead of on every poll.
                if not unread:
                    continue
                if time.time() - float(unread_checked.get(chat_id, 0)) < UNREAD_RECHECK_SECONDS:
                    continue
            if fetched >= MAX_CHATS_PER_POLL:
                break  # the rest are picked up on the next poll
            fetched += 1
            try:
                messages = self.openwa.messages(chat_id, limit=20)
            except OpenWARateLimited:
                if changed:
                    save_state(self.state)
                raise
            except OpenWAError as err:
                log.warning("messages for %s failed: %s", chat_id, err)
                continue
            if chat_ts:
                self.state["chat_seen"][chat_id] = chat_ts
                changed = True
            if unread:
                unread_checked[chat_id] = time.time()
                changed = True
            handled_any = False
            for msg in sorted(messages, key=message_ts):
                mid = message_id(msg)
                ts = message_ts(msg)
                if not mid or mid in self.processed or is_outgoing(msg) or ts < last:
                    continue
                self.processed.add(mid)
                self.state["processed"].append(mid)
                self.state["chat_ts"][chat_id] = max(ts, float(self.state["chat_ts"].get(chat_id, 0)))
                changed = handled_any = True
                self.handle_message(chat_id, msg, mid)
            if handled_any or unread:
                self.openwa.mark_read(chat_id)
        if changed:
            save_state(self.state)

    def handle_message(self, chat_id: str, msg: dict, mid: str) -> None:
        msg_type = str(msg.get("type") or "").lower()
        body = str(msg.get("body") or "").strip()
        if msg_type not in TEXT_TYPES or not body:
            self.send(chat_id, "Please send a text message. Send *SL* or *CL* to apply for leave.")
            return
        phone = self.resolve_phone(msg, chat_id)
        if phone and self.own_phone and phone == self.own_phone:
            return
        log.info("message from %s (%s): %s", chat_id, phone or "unknown phone", body[:80].replace("\n", " "))
        try:
            self.engine.handle(chat_id, body, phone, mid)
        except Exception:  # noqa: BLE001 — one bad message must not stop the bot
            log.exception("handling message %s failed", mid)
            self.send(chat_id, "Sorry, something went wrong. Please try again in a few minutes.")

    def run(self, poll_seconds: float) -> None:
        try:
            info = self.openwa.session() or {}
            self.own_phone = normalize_phone(info.get("phone"))
            log.info("OpenWA session %s status=%s phone=%s", info.get("name"), info.get("status"), self.own_phone)
        except OpenWAError as err:
            log.warning("Could not read session info (will keep trying): %s", err)
        try:
            self.website.lookup("+920000000000", None)  # same harmless probe as --check
        except WebsiteError as err:
            log.error("Website bot API check failed at startup: %s", err)
        backoff = poll_seconds
        while _running:
            try:
                self.poll_once()
                backoff = poll_seconds
            except OpenWARateLimited as err:
                backoff = min(max(backoff * 2, err.retry_after), 120)
                log.warning("OpenWA rate limit hit; pausing polling for %.0fs", backoff)
            except (OpenWAError, WebsiteError) as err:
                log.error("poll failed: %s", err)
                backoff = min(backoff * 2, 120)
            except Exception:  # noqa: BLE001
                log.exception("unexpected poll error")
                backoff = min(backoff * 2, 120)
            time.sleep(backoff)
        save_state(self.state)
        log.info("Bot stopped")


def start_health_server() -> None:
    """Answer HTTP requests with 200 OK so hosts that need a Web Service port (Render) keep the bot running.

    Only starts when the PORT environment variable is set (Render sets it automatically).
    """
    port = os.getenv("PORT", "").strip()
    if not port:
        return

    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self._reply(with_body=True)

        def do_HEAD(self) -> None:  # noqa: N802
            self._reply(with_body=False)

        def _reply(self, with_body: bool) -> None:
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if with_body:
                self.wfile.write(body)

        def log_message(self, format: str, *args) -> None:  # noqa: A002 — silence per-request logs
            return

    server = ThreadingHTTPServer(("0.0.0.0", int(port)), HealthHandler)
    threading.Thread(target=server.serve_forever, name="health", daemon=True).start()
    log.info("Health server listening on port %s", port)


def check(openwa: OpenWAClient, website: WebsiteClient) -> int:
    ok = True
    try:
        info = openwa.session()
        print(f"OpenWA: session '{info.get('name')}' status={info.get('status')} phone={info.get('phone')}")
        if info.get("status") != "ready":
            print("  WARNING: session is not 'ready' — scan the QR in the OpenWA dashboard.")
            ok = False
    except OpenWAError as err:
        print(f"OpenWA: FAILED — {err}")
        ok = False
    try:
        res = website.lookup("+920000000000", None)
        print(f"Website bot API: OK (server date {res.get('today', {}).get('date')})")
    except WebsiteError as err:
        print(f"Website bot API: FAILED — {err}")
        ok = False
    return 0 if ok else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="Servion WhatsApp SL/CL bot")
    parser.add_argument("--check", action="store_true", help="verify configuration and exit")
    args = parser.parse_args()

    load_dotenv(HERE / ".env")
    setup_logging()

    openwa = OpenWAClient(
        require_env("OPENWA_BASE_URL"),
        require_env("OPENWA_API_KEY"),
        require_env("OPENWA_SESSION_ID"),
    )
    website = WebsiteClient(require_env("WEBSITE_BASE_URL"), require_env("BOT_API_SECRET"))

    if args.check:
        sys.exit(check(openwa, website))

    def stop(*_):
        global _running
        _running = False

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    tz = ZoneInfo(os.getenv("TIMEZONE", "Asia/Karachi"))
    state = load_state()
    bot = Bot(openwa, website, tz, state, int(os.getenv("BACKLOG_SECONDS", "300")))
    start_health_server()
    log.info("Starting WhatsApp leave bot (poll every %ss)", os.getenv("POLL_SECONDS", "8"))
    bot.run(float(os.getenv("POLL_SECONDS", "8")))


if __name__ == "__main__":
    main()
