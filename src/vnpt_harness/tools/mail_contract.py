"""Validate literal line labels from the task before sending a simulated reply."""
from __future__ import annotations

import re
import unicodedata
from typing import Any


def required_label(task):
    paragraph = re.search(r"(?:dòng\s+nhãn|dòng\s+ghi\s+rõ|labelled\s+line)\s*:?\s*\x60([^\x60:\n]{2,70}):", task, re.I)
    return paragraph[1].strip() if paragraph else ""


def check_reply(payload, label):
    if not label or not isinstance(payload, dict) or "in_reply_to" not in payload:
        return
    if not str(payload.get("in_reply_to") or "").strip():
        raise ValueError("Missing in_reply_to")
    body = payload.get("body")
    if not isinstance(body, str):
        raise ValueError("Missing reply body field")
    prefix = unicodedata.normalize("NFC", label) + ": "
    lines = unicodedata.normalize("NFC", body).splitlines()
    matches = [s for s in lines if s.startswith(prefix)]
    if len(matches) != 1 or not matches[0][len(prefix):].strip():
        raise ValueError("Expected one standalone line starting with " + prefix)


def extract_mail_obligation(url: str, payload: Any) -> dict[str, Any]:
    """Identify whether an HTTP write is an outbound mail action and extract its stable obligation key.

    Never hashes body or subject text, so changing draft wording for the same thread/request
    maps to the exact same obligation identity.
    """
    url_s = str(url or "").strip()
    url_low = url_s.lower()
    data = payload if isinstance(payload, dict) else {}

    def _first_val(*keys: str) -> str:
        for k in keys:
            for dk, dv in data.items():
                if str(dk).strip().lower() == k.lower() and dv is not None and str(dv).strip():
                    return str(dv).strip()
        return ""

    parent_id = _first_val(
        "in_reply_to", "inReplyTo", "reply_to", "replyTo", "tra_loi", "thu_goc",
        "moi[tra_loi]", "moi[in_reply_to]", "parent_id", "parentId", "thread_id", "threadId", "ma_thu_goc",
    )
    recipient = _first_val("to", "to_addr", "recipient", "moi[den]", "den", "nguoi_nhan").lower()
    m_param = _first_val("m").lower()
    has_body = bool(_first_val("body", "content", "moi[noi_dung]", "noi_dung", "text", "message"))

    _NON_THREAD_SEGMENTS = frozenset({
        "gui", "send", "reply", "compose", "new", "create", "moi", "tra-loi", "xem", "list", "outbox", "inbox",
    })
    if not parent_id:
        m_url = re.search(r"/(?:mail|thu)/(M-\d+|T-\d+|[A-Za-z0-9_-]{2,40})(?:/reply)?(?:\?|$)", url_s, re.I)
        if m_url and m_url.group(1).lower() not in _NON_THREAD_SEGMENTS:
            parent_id = m_url.group(1)
        else:
            m_q = re.search(r"[?&](?:id|in_reply_to|reply_to|tra_loi)=([A-Za-z0-9_.-]{2,40})", url_s, re.I)
            if m_q and ("thu" in url_low or "mail" in url_low) and m_q.group(1).lower() not in _NON_THREAD_SEGMENTS:
                parent_id = m_q.group(1)

    is_mail_url = (
        "mail.local" in url_low
        or "/mail" in url_low
        or "/outbox" in url_low
        or "m=thu" in url_low
        or m_param == "thu"
    )
    is_mail_write = bool(
        is_mail_url and (parent_id or recipient or has_body)
    ) or bool(parent_id and (recipient or has_body))

    return {
        "is_mail_write": is_mail_write,
        "parent_id": parent_id,
        "recipient": recipient,
    }
