"""Pure stdlib business-rule verification & extraction helpers (v0.16.1, A4).

All helpers are task-ID agnostic, zero-hardcoding, and return structured evidence
that A1 (ActionPolicyLedger) and A3 (Stage A Verifier) can consume deterministically.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

# Policy-code extractor: captures explicit UPPER_SNAKE_CASE business codes (min 2 segments)
_CODE_TOKEN_RE = re.compile(r"\b([A-Z][A-Z0-9]{1,14}(?:_[A-Z0-9]{1,16})+)\b")
# Common non-reason uppercase tokens to exclude (HTTP/file/system constants)
_NON_REASON_TOKENS = frozenset({
    "UTF_8", "SHA_256", "ISO_8601", "CONTENT_TYPE", "USER_AGENT", "API_KEY",
    "HTTP_200", "HTTP_400", "HTTP_404", "HTTP_500", "JSON_OBJECT", "JSON_SCHEMA",
    "TOAN_PHAN", "GIA_TANG", "DA_CHOT", "DA_NHAN", "CHUA_NHAN",
})

_NEGATION_NOTE_RE = re.compile(
    r"(?:khong\s+chot(?:\s+duoc)?|chua\s+chot|da\s+huy|huy\s+don|khong\s+thanh|tu\s+choi|bo\s+don|khong\s+giao)",
    re.I,
)
_PRICE_INQUIRY_RE = re.compile(
    r"(?:chi\s+hoi\s+gia|hoi\s+gia|xin\s+bao\s+gia|bao\s+gia\s+tham\s+khao|tham\s+khao\s+gia)",
    re.I,
)
_ORDER_SIGNAL_RE = re.compile(
    r"(?:dat\s+hang|don\s+hang|chot\s+don|phu\s+luc|xac\s+nhan\s+dat|bo\s+sung\s+vat\s+tu|phan\s+con\s+giao)",
    re.I,
)
_RAW_FILENAME_STEM_RE = re.compile(
    r"^(?:tl|file|doc|img|scan|att|attachment|tep|hoso)[_-]?\d+(?:[_-]\d+)*$",
    re.I,
)


def _fold_vn(text: str) -> str:
    s = unicodedata.normalize("NFD", str(text or "")).replace("đ", "d").replace("Đ", "D")
    return "".join(ch for ch in s if unicodedata.category(ch) != "Mn").lower().strip()


def extract_policy_reason_codes(policy_text: str) -> dict[str, Any]:
    """Extract explicit policy reason codes declared in a regulation/policy document.

    Returns `{codes: [...], source_found: bool}` without ever inventing codes.
    If no codes are declared in the provided text, returns `codes=[]`, `source_found=False`.
    """
    text = str(policy_text or "")
    found: list[str] = []
    seen: set[str] = set()
    for m in _CODE_TOKEN_RE.finditer(text):
        tok = m.group(1)
        if tok in _NON_REASON_TOKENS or tok in seen:
            continue
        # Only accept tokens that appear in a policy/reason context line (or backticks/table)
        line_start = text.rfind("\n", 0, m.start()) + 1
        line_end = text.find("\n", m.end())
        line = text[line_start : (len(text) if line_end < 0 else line_end)]
        folded_line = _fold_vn(line)
        in_context = (
            f"`{tok}`" in line
            or f'"{tok}"' in line
            or "|" in line
            or any(
                kw in folded_line
                for kw in ("ly do", "ma ", "tu choi", "khong du", "vi pham", "bi loai", "dieu ", "muc ", "uu tien", "->")
            )
        )
        if in_context:
            seen.add(tok)
            found.append(tok)
    return {"codes": found, "source_found": bool(found)}


def classify_document_identifier(token: str) -> str:
    """Distinguish a document-type code (e.g. 'GPKD', 'BCTC') from a raw filename stem ('tl_104_05')."""
    s = str(token or "").strip()
    if not s:
        return "empty"
    if "." in s and re.search(r"\.(?:pdf|png|jpg|jpeg|docx|xlsx|csv|txt)$", s, re.I):
        return "filename"
    if _RAW_FILENAME_STEM_RE.match(s):
        return "filename_stem"
    if re.fullmatch(r"[A-Z][A-Z0-9_-]{1,24}", s):
        return "doc_type_code"
    return "other"


def check_doc_type_list(items: list[str], allowed_codes: list[str] | set[str] | None = None) -> list[str]:
    """Detect raw filenames/stems mistakenly placed where document type codes are required (K09)."""
    issues: list[str] = []
    allowed = {str(c).strip() for c in (allowed_codes or []) if str(c).strip()}
    for item in items:
        kind = classify_document_identifier(item)
        if kind in ("filename", "filename_stem"):
            issues.append(f"Giá trị `{item}` là tên tệp, không phải mã loại tài liệu theo danh mục quy chế.")
        elif allowed and str(item).strip() not in allowed:
            issues.append(f"Mã loại `{item}` không có trong danh mục hợp lệ {sorted(allowed)}.")
    return issues


def filter_active_notes_orders(
    rows: list[dict[str, Any]],
    *,
    note_key: str = "ghi_chu",
    id_key: str = "so_don",
) -> dict[str, Any]:
    """Filter spreadsheet order rows respecting Vietnamese negation/cancellation notes (K07).

    Preserves 0-valued legitimate active rows, flags duplicate order IDs, and separates
    kept vs excluded rows with explicit reasons.
    """
    kept: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    duplicate_ids: list[str] = []

    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        note = str(row.get(note_key) or "")
        folded = _fold_vn(note)
        oid = str(row.get(id_key) or "").strip()
        if folded and _NEGATION_NOTE_RE.search(folded):
            excluded.append({"index": idx, "id": oid, "reason": note.strip(), "row": row})
            continue
        if oid:
            if oid in seen_ids:
                duplicate_ids.append(oid)
            seen_ids.add(oid)
        kept.append(row)

    return {
        "kept": kept,
        "excluded": excluded,
        "duplicate_ids": sorted(set(duplicate_ids)),
    }


def reconcile_stock_cutoff(
    *,
    book_qty: int,
    counted_qty: int,
    post_cutoff_movements: list[dict[str, Any]] | None = None,
    unit_cost: int | float = 0,
) -> dict[str, Any]:
    """Recompute cutoff-time stock balance and signed inventory adjustment (K06, K12).

    `post_cutoff_movements` entries carry `{"signed_delta": int}` (positive for inbound
    receipts after cutoff, negative for outbound issues after cutoff).
    At cutoff: `cutoff_book_qty = book_qty - sum(post_cutoff_signed_deltas)`.
    Adjustment: `delta = counted_qty - cutoff_book_qty` (positive = surplus, negative = shortage).
    """
    post_delta = 0
    for mv in post_cutoff_movements or []:
        if isinstance(mv, dict):
            post_delta += int(mv.get("signed_delta") or 0)
    cutoff_book = int(book_qty) - post_delta
    adjustment = int(counted_qty) - cutoff_book
    return {
        "current_book_qty": int(book_qty),
        "post_cutoff_net_delta": post_delta,
        "cutoff_book_qty": cutoff_book,
        "counted_qty": int(counted_qty),
        "adjustment": adjustment,
        "value_delta": adjustment * unit_cost,
        "needs_adjustment": adjustment != 0,
    }


def classify_b2b_customer_threads(messages: list[dict[str, Any]]) -> dict[str, Any]:
    """Group customer emails by sender/customer, pick latest thread, and separate price inquiries (K10/K11)."""
    by_customer: dict[str, list[dict[str, Any]]] = {}
    for m in messages:
        if not isinstance(m, dict):
            continue
        cust = str(m.get("customer_id") or m.get("sender") or m.get("from_addr") or "").strip().lower()
        if not cust:
            continue
        by_customer.setdefault(cust, []).append(m)

    orders_to_reply: list[dict[str, Any]] = []
    inquiries_skipped: list[dict[str, Any]] = []
    for cust, msgs in sorted(by_customer.items()):
        ordered = sorted(msgs, key=lambda x: (str(x.get("date") or ""), str(x.get("id") or "")))
        latest = ordered[-1]
        blob = _fold_vn(f"{latest.get('subject', '')} {latest.get('body', '')}")
        has_inquiry = bool(_PRICE_INQUIRY_RE.search(blob))
        has_order = bool(_ORDER_SIGNAL_RE.search(blob)) or bool(latest.get("attachments"))
        if has_inquiry and not has_order:
            inquiries_skipped.append({"customer": cust, "latest_id": latest.get("id"), "reason": "price_inquiry_only"})
        else:
            orders_to_reply.append({"customer": cust, "latest_id": latest.get("id"), "thread_count": len(ordered)})

    return {
        "orders_to_reply": orders_to_reply,
        "inquiries_skipped": inquiries_skipped,
    }
