"""Run: python test_link_request.py"""

import os
from datetime import datetime

from conversation import ConversationEngine, is_link_request


def check_parser() -> None:
    yes = [
        "link", "Link", "LINK?", "what is the link", "what's the link?", "send me the link", "bot link",
        "attendance link", "portal", "portal link", "website", "url", "link bhejo", "link do", "link dena please",
        "mujhe link chahiye", "send link pls",
    ]
    no = [
        "link 49 1234", "SL", "balance", "clock in", "leave", "", "I want to apply sick leave link",
        "hello", "cancel", "5",
    ]
    for t in yes:
        assert is_link_request(t.lower()), f"should match: {t!r}"
    for t in no:
        assert not is_link_request(t.lower()), f"should not match: {t!r}"


class FakeWebsite:
    def __init__(self, who: dict):
        self.who = who

    def lookup(self, phone, wa_id):
        return self.who


def check_reply() -> None:
    os.environ.pop("PORTAL_URL", None)
    cases = [
        ({"found": True, "portalUrl": "https://new.example.com/"}, "https://new.example.com/"),
        ({"found": False, "portalUrl": "https://new.example.com/"}, "https://new.example.com/"),
        ({"found": False}, "not available"),
    ]
    for who, expected in cases:
        sent: list[str] = []
        engine = ConversationEngine(FakeWebsite(who), lambda c, t: sent.append(t) or True, datetime.now, {})
        engine.handle("123@c.us", "what is the link", "+923001234567", "m1")
        assert len(sent) == 1 and expected in sent[0], (who, sent)

    # Website returns no link -> bot uses PORTAL_URL from its own environment.
    os.environ["PORTAL_URL"] = "https://env.example.com/"
    try:
        sent = []
        engine = ConversationEngine(FakeWebsite({"found": False}), lambda c, t: sent.append(t) or True, datetime.now, {})
        engine.handle("123@c.us", "link", "+923001234567", "m2")
        assert len(sent) == 1 and "https://env.example.com/" in sent[0], sent
    finally:
        os.environ.pop("PORTAL_URL", None)


if __name__ == "__main__":
    check_parser()
    check_reply()
    print("ok")
