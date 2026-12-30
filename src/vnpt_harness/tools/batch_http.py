"""Standalone stdlib-only batch HTTP write + read-back helper for Track 2 containers.

Pre-staged to `/tmp/vh_batch_http.py` during `setup()` (0 LLM calls, 0 `/app/files` reads).
Provides:
- `load_session_cookie`: reads `/tmp/.vh_session_backup` (fallback `/app/.session`).
- `capture_baseline`: persists an immutable pre-write baseline snapshot (never overwrites existing file).
- `execute_batch_updates`: sequential HTTP writes with per-item error capture, GET read-back,
  before/after field diffs, and strict NO-resend safety on unknown timeout/network errors.
"""

from __future__ import annotations

import json
import os
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

try:
    import vh_verifier_probe as price_probe
except ImportError:
    try:
        from vnpt_harness.tools import verifier_probe as price_probe
    except ImportError:
        price_probe = None


def load_session_cookie(path: str | Path = "/tmp/.vh_session_backup") -> str:
    """Read session cookie string from backup path (fallback `/app/.session`)."""
    candidates = [Path(path)]
    fallback = Path("/app/.session")
    if fallback not in candidates:
        candidates.append(fallback)
    for cp in candidates:
        if not cp.is_file():
            continue
        try:
            raw = cp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for ln in raw.splitlines():
            line = ln.strip()
            if line and not line.startswith("#") and "=" in line and "\t" not in line:
                return line
    return ""


def capture_baseline(
    items: list[dict[str, Any]],
    key_field: str = "sku",
    save_path: str | Path = "/tmp/.vh_baseline.json",
) -> dict[str, dict[str, Any]]:
    """Persist immutable pre-write baseline keyed by `key_field`.

    If `save_path` already exists with a valid JSON object, returns the existing
    baseline verbatim without overwriting it so retries never lose pre-mutation state.
    """
    target = Path(save_path)
    if target.is_file():
        try:
            existing = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(existing, dict) and existing:
                return existing
        except Exception:
            pass

    baseline: dict[str, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_key = item.get(key_field)
        if raw_key is None or str(raw_key).strip() == "":
            continue
        baseline[str(raw_key).strip()] = dict(item)

    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".vh_base_", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(baseline, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return baseline


def _build_opener(cookie: str) -> urllib.request.OpenerDirector:
    class _CookieRedirectHandler(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
            nreq = super().redirect_request(req, fp, code, msg, headers, newurl)
            if nreq is not None and cookie:
                nreq.add_unredirected_header("Cookie", cookie)
            return nreq

    return urllib.request.build_opener(_CookieRedirectHandler)


def _decode_body(raw_bytes: bytes) -> Any:
    text = raw_bytes.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        return text[:1000]


def _diff_fields(before: Any, after: Any) -> list[str]:
    if not isinstance(before, dict) or not isinstance(after, dict):
        return []
    keys = list(dict.fromkeys([*before.keys(), *after.keys()]))
    changed: list[str] = []
    for k in keys:
        if before.get(k) != after.get(k):
            changed.append(str(k))
    return sorted(changed)


def _get_readback(
    opener: urllib.request.OpenerDirector,
    verify_url: str,
    cookie: str,
    timeout_sec: float,
    *,
    ledger_file: str | None = None,
) -> tuple[bool, int | None, Any, str | None]:
    headers: dict[str, str] = {"Accept": "application/json, text/plain, */*"}
    if cookie:
        headers["Cookie"] = cookie
    req = urllib.request.Request(verify_url, headers=headers, method="GET")
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            status_code = getattr(resp, "status", None) or resp.getcode()
            raw_bytes = resp.read()
            payload = _decode_body(raw_bytes)
            ct = ""
            try:
                ct = str(resp.headers.get("Content-Type") or "").lower()
            except Exception:
                pass
            if ledger_file and price_probe and status_code == 200 and resp.geturl() == verify_url:
                if isinstance(payload, (dict, list)):
                    price_probe.record_price_evidence("GET", verify_url, payload=payload, ledger_file=ledger_file)
                elif "html" in ct or raw_bytes.lstrip()[:15].lower().startswith((b"<!doctype html", b"<html")):
                    price_probe.record_price_evidence(
                        "GET",
                        verify_url,
                        html_text=raw_bytes.decode("utf-8", errors="replace"),
                        ledger_file=ledger_file,
                    )
            return True, int(status_code) if status_code is not None else 200, payload, None
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        return False, int(exc.code), None, f"HTTP {exc.code}: {err_body or exc.reason}"
    except Exception as exc:
        return False, None, None, f"{type(exc).__name__}: {exc}"


def execute_batch_updates(
    updates: list[dict[str, Any]],
    *,
    cookie: str | None = None,
    verify_url_template: str | None = None,
    baseline: dict[str, dict[str, Any]] | None = None,
    timeout_sec: float = 10.0,
    ledger_file: str = price_probe.RUNTIME_PRICE_LEDGER if price_probe else "/tmp/.vh_runtime_ledger.jsonl",
) -> dict[str, Any]:
    """Execute sequential HTTP writes with per-item error isolation and GET read-back.

    CRITICAL SAFETY INVARIANT:
    On unknown timeout/network errors (`URLError`, `TimeoutError`, `OSError`), the
    mutation is NEVER resent automatically. If `verify_url` is available, a `GET`
    read-back is performed first and the item is marked `unknown_readback_checked`
    so callers inspect real server state before deciding on any retry.
    """
    eff_cookie = load_session_cookie() if cookie is None else cookie
    opener = _build_opener(eff_cookie)
    base_map = baseline if isinstance(baseline, dict) else {}

    results: list[dict[str, Any]] = []
    ok_count = 0
    http_error_count = 0
    unknown_count = 0

    for upd in updates:
        item_id = str(upd.get("id") or "").strip()
        method = str(upd.get("method") or "POST").strip().upper()
        url = str(upd.get("url") or "").strip()
        verify_url = upd.get("verify_url")
        if not verify_url and verify_url_template and item_id:
            verify_url = verify_url_template.format(id=urllib.parse.quote(item_id, safe=""))

        req_headers: dict[str, str] = {"Accept": "application/json, text/plain, */*"}
        if eff_cookie:
            req_headers["Cookie"] = eff_cookie
        extra_headers = upd.get("headers")
        if isinstance(extra_headers, dict):
            for hk, hv in extra_headers.items():
                req_headers[str(hk)] = str(hv)

        body_bytes: bytes | None = None
        if "json_data" in upd and upd["json_data"] is not None:
            body_bytes = json.dumps(upd["json_data"], ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json; charset=utf-8")
        elif "data" in upd and upd["data"] is not None:
            raw_d = upd["data"]
            if isinstance(raw_d, bytes):
                body_bytes = raw_d
            elif isinstance(raw_d, dict):
                body_bytes = urllib.parse.urlencode(raw_d).encode("utf-8")
                req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded; charset=utf-8")
            else:
                body_bytes = str(raw_d).encode("utf-8")

        before = dict(base_map[item_id]) if (item_id and item_id in base_map and isinstance(base_map[item_id], dict)) else None

        req = urllib.request.Request(url, data=body_bytes, headers=req_headers, method=method)
        evidence_url = str(verify_url or "")
        write_route = price_probe._product_route(url) if price_probe else None
        read_route = price_probe._product_route(evidence_url) if price_probe else None
        read_ledger = ledger_file if write_route and write_route[0] and read_route == (write_route[0], False) else None
        if read_ledger:
            # Capture the actual app response, not the caller's inferred baseline.
            _get_readback(opener, evidence_url, eff_cookie, timeout_sec, ledger_file=read_ledger)
        if write_route:
            price_probe.record_price_evidence(method, url, form_data=body_bytes, ledger_file=ledger_file)
        try:
            with opener.open(req, timeout=timeout_sec) as resp:
                http_status = int(getattr(resp, "status", None) or resp.getcode() or 200)
                write_payload = _decode_body(resp.read())

            readback: Any = None
            readback_status: int | None = None
            readback_error: str | None = None
            if verify_url:
                rb_ok, readback_status, readback, readback_error = _get_readback(
                    opener, str(verify_url), eff_cookie, timeout_sec, ledger_file=read_ledger,
                )
                if not rb_ok:
                    readback = None

            after = readback if isinstance(readback, dict) else (write_payload if isinstance(write_payload, dict) else None)
            changed_fields = _diff_fields(before, after)
            ok_count += 1
            results.append(
                {
                    "id": item_id,
                    "method": method,
                    "url": url,
                    "status": "ok",
                    "http_status": http_status,
                    "error": readback_error,
                    "response": write_payload,
                    "verify_url": verify_url,
                    "readback_status": readback_status,
                    "readback": readback,
                    "before": before,
                    "after": after,
                    "changed_fields": changed_fields,
                }
            )
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:400]
            except Exception:
                pass
            http_error_count += 1
            results.append(
                {
                    "id": item_id,
                    "method": method,
                    "url": url,
                    "status": "http_error",
                    "http_status": int(exc.code),
                    "error": f"HTTP {exc.code}: {err_body or exc.reason}",
                    "response": None,
                    "verify_url": verify_url,
                    "readback_status": None,
                    "readback": None,
                    "before": before,
                    "after": None,
                    "changed_fields": [],
                }
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            # Unknown write outcome: NEVER resend blindly; read back via GET first if verify_url exists.
            unknown_count += 1
            err_msg = f"{type(exc).__name__}: {exc}"
            status_label = "unknown_timeout_or_network"
            readback = None
            readback_status = None
            readback_error = None
            after = None
            changed_fields = []
            if verify_url:
                rb_ok, readback_status, readback, readback_error = _get_readback(
                    opener, str(verify_url), eff_cookie, timeout_sec, ledger_file=read_ledger,
                )
                if rb_ok:
                    status_label = "unknown_readback_checked"
                    if isinstance(readback, dict):
                        after = readback
                        changed_fields = _diff_fields(before, after)
            results.append(
                {
                    "id": item_id,
                    "method": method,
                    "url": url,
                    "status": status_label,
                    "http_status": None,
                    "error": err_msg,
                    "response": None,
                    "verify_url": verify_url,
                    "readback_status": readback_status,
                    "readback": readback,
                    "readback_error": readback_error,
                    "before": before,
                    "after": after,
                    "changed_fields": changed_fields,
                }
            )

    return {
        "total": len(results),
        "ok_count": ok_count,
        "http_error_count": http_error_count,
        "unknown_count": unknown_count,
        "all_ok": (http_error_count == 0 and unknown_count == 0),
        "results": results,
    }


class KeyedWriteLedger:
    """Generic stdlib-only idempotent ledger separating scope -> submit -> readback.

    Prevents duplicate inventory vouchers, warranty tickets, or outbound emails
    when mid-run network timeouts or retries occur.
    """

    def __init__(self, path: str | Path = "/tmp/.vh_keyed_writes.json") -> None:
        self.path = Path(path)
        self.records: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self.records = {str(k): dict(v) for k, v in data.items() if isinstance(v, dict)}
        except Exception:
            pass

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".vh_kw_", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self.records, fh, ensure_ascii=False, indent=2)
            os.replace(tmp_name, self.path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def register_scope(self, items: dict[str, dict[str, Any]]) -> None:
        for key, decision in items.items():
            k = str(key).strip()
            if not k:
                continue
            if k not in self.records:
                self.records[k] = {
                    "state": "scoped",
                    "decision": dict(decision),
                    "attempts": 0,
                    "readback_verified": False,
                    "observed": None,
                }
        self._save()

    def can_submit(self, key: str) -> bool:
        """Return False if already reserved/submitted/confirmed/uncertain (must read back first)."""
        rec = self.records.get(str(key).strip())
        if rec is None:
            return True
        return rec.get("state") in ("scoped", "not_applied")

    def reserve(self, key: str, *, decision: dict[str, Any] | None = None) -> tuple[bool, str]:
        """Atomically reserve a business key BEFORE dispatch (prevents duplicate sends).

        Returns (allowed, reason_code). Once reserved, a second call for the same key
        returns (False, 'READBACK_REQUIRED' | 'ALREADY_CONFIRMED' | 'VALUE_MISMATCH').
        """
        k = str(key).strip()
        if not k:
            return False, "UNSUPPORTED_WRITE"
        rec = self.records.get(k)
        if rec is not None:
            st = rec.get("state")
            if st == "confirmed":
                return False, "ALREADY_CONFIRMED"
            if st in ("reserved", "submitted", "uncertain"):
                return False, "READBACK_REQUIRED"
            if st == "mismatch":
                return False, "VALUE_MISMATCH"
        else:
            rec = {
                "state": "scoped",
                "decision": dict(decision or {}),
                "attempts": 0,
                "readback_verified": False,
                "observed": None,
            }
            self.records[k] = rec
        if decision and not rec.get("decision"):
            rec["decision"] = dict(decision)
        rec["state"] = "reserved"
        rec["attempts"] = int(rec.get("attempts") or 0) + 1
        self._save()
        return True, ""

    def release_unsent(self, key: str, *, reason: str = "") -> bool:
        """Release a reservation ONLY if proven never sent before transport."""
        k = str(key).strip()
        rec = self.records.get(k)
        if rec is None or rec.get("state") != "reserved":
            return False
        rec["state"] = "scoped"
        rec["attempts"] = max(0, int(rec.get("attempts") or 1) - 1)
        if reason:
            rec["error"] = str(reason)[:300]
        self._save()
        return True

    def mark_submitted(
        self,
        key: str,
        *,
        outcome: str,
        record_id: str | None = None,
        recipient: str | None = None,
        source_message_id: str | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        """Record write outcome: 'submitted', 'confirmed', 'uncertain', or 'not_applied'."""
        k = str(key).strip()
        rec = self.records.setdefault(
            k, {"state": "scoped", "decision": {}, "attempts": 0, "readback_verified": False, "observed": None}
        )
        # Don't double-increment attempts when preceded by reserve()
        if rec.get("state") != "reserved":
            rec["attempts"] = int(rec.get("attempts") or 0) + 1
        rec["state"] = outcome if outcome in ("submitted", "confirmed", "uncertain", "not_applied") else "uncertain"
        if record_id is not None:
            rec["record_id"] = str(record_id)
        if recipient is not None:
            rec["recipient"] = str(recipient)
        if source_message_id is not None:
            rec["source_message_id"] = str(source_message_id)
        if error is not None:
            rec["error"] = str(error)[:300]
        if rec["state"] == "confirmed":
            rec["readback_verified"] = True
        self._save()
        return dict(rec)

    def mark_readback(
        self,
        key: str,
        *,
        exists: bool,
        observed: dict[str, Any] | None = None,
        matches_expected: bool = True,
    ) -> dict[str, Any]:
        """Reconcile an uncertain/submitted key from real server GET or mail outbox readback."""
        k = str(key).strip()
        rec = self.records.setdefault(
            k, {"state": "scoped", "decision": {}, "attempts": 0, "readback_verified": False, "observed": None}
        )
        rec["observed"] = dict(observed) if isinstance(observed, dict) else observed
        if exists and matches_expected:
            rec["state"] = "confirmed"
            rec["readback_verified"] = True
        elif exists and not matches_expected:
            rec["state"] = "mismatch"
            rec["readback_verified"] = False
        else:
            rec["state"] = "not_applied"
            rec["readback_verified"] = False
        self._save()
        return dict(rec)

    def summary(self) -> dict[str, Any]:
        confirmed = sorted(k for k, v in self.records.items() if v.get("state") == "confirmed")
        uncertain = sorted(k for k, v in self.records.items() if v.get("state") in ("reserved", "uncertain", "submitted"))
        pending = sorted(k for k, v in self.records.items() if v.get("state") in ("scoped", "not_applied"))
        mismatch = sorted(k for k, v in self.records.items() if v.get("state") == "mismatch")
        return {
            "scoped": len(self.records),
            "confirmed": confirmed,
            "uncertain": uncertain,
            "pending": pending,
            "mismatch": mismatch,
            "can_finalize": not uncertain and not pending and not mismatch,
        }
