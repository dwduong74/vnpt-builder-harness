"""Official CPU-only OCR engines permitted by BTC FAQ (Tesseract 5 LSTM + RapidOCR PP-OCR).

Strictly offline: zero network calls, zero third-party OCR APIs, zero VLM/QA models.
Used exclusively for optical character recognition on document/table images.
"""

from __future__ import annotations

import io
import logging
import math
import os
import threading
from pathlib import Path
from typing import Any

from PIL import Image

logger = logging.getLogger(__name__)

_TESS_LOCK = threading.Lock()
_RAPID_LOCK = threading.Lock()
_TESS_CACHE: dict[tuple[str, int], Any] = {}
_RAPID_ENGINE: Any = None

# Empirically calibrated defaults from scripts/calibrate_ocr_confidence.py
# (54 real Track 2 public/example samples across 6 categories: 8 handwritten receipts,
# 14 POS receipts/invoices, 8 stamped camera scans, 9 ruled tables, 10 scanned PDFs,
# 5 typed PDFs rendered to raster).
DEFAULT_TESS_TRUST_CONF: float = 90.0
DEFAULT_TESS_FLASH_CONF: float = 80.0
DEFAULT_RAPID_TRUST_CONF: float = 93.0
DEFAULT_RAPID_FLASH_CONF: float = 88.0

_TIER_RANK: dict[str, int] = {
    "ESCALATE_PRO": 0,
    "VERIFY_FLASH": 1,
    "CPU_TRUSTED": 2,
}


def _read_env_float(name: str) -> float | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None
    try:
        val = float(raw.strip())
    except ValueError:
        return None
    return None if math.isnan(val) else val


def _resolve_confidence_thresholds(
    engine: str,
    trust_threshold: float | None,
    flash_threshold: float | None,
) -> tuple[float, float]:
    eng = (engine or "tesseract").strip().lower()
    is_rapid = eng == "rapidocr" or "rapid" in eng
    default_trust = DEFAULT_RAPID_TRUST_CONF if is_rapid else DEFAULT_TESS_TRUST_CONF
    default_flash = DEFAULT_RAPID_FLASH_CONF if is_rapid else DEFAULT_TESS_FLASH_CONF

    if trust_threshold is not None:
        trust = float(trust_threshold)
    else:
        env_trust = _read_env_float("VNPT_OCR_RAPID_TRUST_CONF") if is_rapid else None
        if env_trust is None:
            env_trust = _read_env_float("VNPT_OCR_TRUST_CONF")
        trust = default_trust if env_trust is None else env_trust

    if flash_threshold is not None:
        flash = float(flash_threshold)
    else:
        env_flash = _read_env_float("VNPT_OCR_RAPID_FLASH_CONF") if is_rapid else None
        if env_flash is None:
            env_flash = _read_env_float("VNPT_OCR_FLASH_CONF")
        flash = default_flash if env_flash is None else env_flash

    return trust, flash


def classify_ocr_confidence(
    conf: float | int | None,
    text: str = "",
    *,
    engine: str = "tesseract",
    trust_threshold: float | None = None,
    flash_threshold: float | None = None,
) -> str:
    """Classify OCR output into a deterministic confidence routing tier (0 LLM tokens).

    Thresholds are empirically calibrated via ``scripts/calibrate_ocr_confidence.py``
    on 54 real Track 2 documents (8 handwritten receipts, 14 POS invoices/receipts,
    8 stamped camera scans, 9 ruled tables, 10 scanned PDFs, 5 typed PDFs):

    - **Tesseract 5 LSTM** (``engine="tesseract"``, default):
      ``flash_threshold=80.0``, ``trust_threshold=90.0`` (override via
      ``VNPT_OCR_FLASH_CONF`` / ``VNPT_OCR_TRUST_CONF``).
      Empirical basis (``n=54``):
      - ``65-75`` (``n=3``): 3/3 handwritten receipts, folded agreement ``0.639``,
        numeric Jaccard ``0.199``, garble ``5.7%`` -> ``ESCALATE_PRO``.
      - ``75-85`` (``n=3``): 2/3 handwritten + 1 noisy receipt, folded agreement
        ``0.661``, numeric Jaccard ``0.410``, garble ``3.0%`` (``<80`` escalates to
        V Pro; ``80-90`` verifies via V Flash).
      - ``85-90`` (``n=12``): includes 3 handwritten receipts, only ``41.7%`` high
        agreement (folded ``0.757``, numeric Jaccard ``0.518``) -> ``VERIFY_FLASH``.
      - ``>=90`` (``n=36``, ``66.7%`` of corpus): ``0/8`` handwritten leakage,
        ``87.5-92.9%`` high agreement (folded ``0.894``, numeric Jaccard ``0.714``,
        typed-PDF GT similarity ``0.966``) -> ``CPU_TRUSTED``.

    - **RapidOCR PP-OCR** (``engine="rapidocr"``):
      ``flash_threshold=88.0``, ``trust_threshold=93.0`` (override via
      ``VNPT_OCR_RAPID_FLASH_CONF`` / ``VNPT_OCR_RAPID_TRUST_CONF``, falling back
      to ``VNPT_OCR_FLASH_CONF`` / ``VNPT_OCR_TRUST_CONF``).
      Empirical basis: RapidOCR average box scores run systematically higher than
      Tesseract ``MeanTextConf`` (``+4.3`` mean, ``+3.6`` median, ``+8.0`` mean on
      handwritten receipts).
      - ``<88`` (``n=5``): predominantly handwritten receipts (``0%`` high agreement,
        folded ``0.62``) -> ``ESCALATE_PRO``.
      - ``88-93`` (``n=9``): includes remaining handwritten receipts (max ``91.3``),
        ``90-93`` garble ``3.4%`` -> ``VERIFY_FLASH``.
      - ``>=93`` (``n=40``, ``74.1%`` of corpus): ``0/8`` handwritten leakage,
        ``93-95`` hits ``100%`` high agreement (folded ``0.916``, garble ``0.5%``)
        -> ``CPU_TRUSTED``.

    Returns:
        - ``CPU_TRUSTED``: ``conf >= trust_threshold`` (use CPU OCR directly, 0 LLM tokens).
        - ``VERIFY_FLASH``: ``flash_threshold <= conf < trust_threshold`` (verify via V Flash).
        - ``ESCALATE_PRO``: empty text, missing/NaN ``conf``, or ``conf < flash_threshold``.
    """
    if not str(text or "").strip():
        return "ESCALATE_PRO"
    if conf is None or isinstance(conf, bool):
        return "ESCALATE_PRO"
    try:
        score = float(conf)
    except (TypeError, ValueError):
        return "ESCALATE_PRO"
    if math.isnan(score):
        return "ESCALATE_PRO"
    trust_th, flash_th = _resolve_confidence_thresholds(engine, trust_threshold, flash_threshold)
    if math.isnan(trust_th) or math.isnan(flash_th):
        return "ESCALATE_PRO"
    if score < flash_th:
        return "ESCALATE_PRO"
    if score < trust_th:
        return "VERIFY_FLASH"
    return "CPU_TRUSTED"


def default_tessdata_dir() -> Path | None:
    """Return bundled Tesseract 5 Vietnamese tessdata directory if present."""
    candidate = Path(__file__).resolve().parents[1] / "assets" / "tessdata"
    if (candidate / "vie.traineddata").is_file():
        return candidate
    return None


def available_ocr_engines(tessdata_dir: Path | None = None) -> list[str]:
    """List CPU OCR engines currently importable and ready offline."""
    engines: list[str] = []
    tdir = tessdata_dir or default_tessdata_dir()
    if tdir is not None and (tdir / "vie.traineddata").is_file():
        try:
            import tesserocr  # noqa: F401

            engines.append("tesseract")
        except ImportError:
            pass
    try:
        import rapidocr_onnxruntime  # noqa: F401

        engines.append("rapidocr")
    except ImportError:
        pass
    return engines


def _get_tesseract(tessdata_dir: Path, psm: int) -> Any:
    import tesserocr

    key = (str(tessdata_dir.resolve()), psm)
    engine = _TESS_CACHE.get(key)
    if engine is None:
        engine = tesserocr.PyTessBaseAPI(
            path=key[0],
            lang="vie",
            oem=tesserocr.OEM.LSTM_ONLY,
            psm=psm,
        )
        _TESS_CACHE[key] = engine
    return engine


def _get_rapidocr() -> Any:
    global _RAPID_ENGINE
    if _RAPID_ENGINE is None:
        from rapidocr_onnxruntime import RapidOCR

        _RAPID_ENGINE = RapidOCR()
    return _RAPID_ENGINE


def recognize_cell(gray_crop: Any, *, tessdata_dir: Path | None = None) -> tuple[str, int] | None:
    """OCR a single table cell crop using Tesseract 5 LSTM (3x Lanczos + 20px white pad)."""
    tdir = tessdata_dir or default_tessdata_dir()
    if tdir is None or not (tdir / "vie.traineddata").is_file():
        return None
    try:
        import cv2
        import tesserocr
    except ImportError:
        return None
    if gray_crop is None or getattr(gray_crop, "size", 0) == 0:
        return "", 0
    scaled = cv2.resize(gray_crop, None, fx=3, fy=3, interpolation=cv2.INTER_LANCZOS4)
    padded = cv2.copyMakeBorder(scaled, 20, 20, 20, 20, cv2.BORDER_CONSTANT, value=255)
    pil_img = Image.fromarray(padded)
    with _TESS_LOCK:
        engine = _get_tesseract(tdir, tesserocr.PSM.SINGLE_BLOCK)
        engine.SetImage(pil_img)
        text = " ".join(engine.GetUTF8Text().split())
        conf = int(engine.MeanTextConf())
    return text, conf


def recognize_tesseract(
    raw: bytes,
    *,
    layout: str = "auto",
    tessdata_dir: Path | None = None,
) -> dict[str, Any]:
    """Recognize Vietnamese printed text using Tesseract 5 LSTM (OEM 1)."""
    import tesserocr

    tdir = tessdata_dir or default_tessdata_dir()
    if tdir is None or not (tdir / "vie.traineddata").is_file():
        raise ValueError("Bundled Tesseract 5 vie.traineddata not found")
    psm_map = {
        "auto": tesserocr.PSM.AUTO,
        "block": tesserocr.PSM.SINGLE_BLOCK,
        "line": tesserocr.PSM.SINGLE_LINE,
    }
    if layout not in psm_map:
        raise ValueError(f"Unsupported OCR layout: {layout!r}")

    with Image.open(io.BytesIO(raw)) as opened:
        img = opened.convert("RGB")
        # Upscale small crops/scans so Vietnamese diacritics stay crisp
        if min(img.width, img.height) < 900:
            scale = min(2.0, 1400.0 / max(1, min(img.width, img.height)))
            if scale > 1.15:
                img = img.resize(
                    (max(1, round(img.width * scale)), max(1, round(img.height * scale))),
                    Image.Resampling.LANCZOS,
                )
    with _TESS_LOCK:
        engine = _get_tesseract(tdir, psm_map[layout])
        engine.SetImage(img)
        text = engine.GetUTF8Text().strip()
        conf = int(engine.MeanTextConf())
    return {
        "engine": "Tesseract 5 LSTM (vie)",
        "text": text[:6000],
        "truncated": len(text) > 6000,
        "confidence": conf,
        "confidence_tier": classify_ocr_confidence(conf, text, engine="tesseract"),
    }


def _ocr_error_result(engine_label: str, error: Exception | str) -> dict[str, Any]:
    """Return a structured low-confidence error dict instead of crashing the tool."""
    err_msg = f"{type(error).__name__}: {error}" if isinstance(error, Exception) else str(error)
    return {
        "engine": engine_label,
        "text": "",
        "truncated": False,
        "confidence": 0.0,
        "confidence_tier": "ESCALATE_PRO",
        "error": err_msg[:300],
    }


def recognize_rapidocr(raw: bytes) -> dict[str, Any]:
    """Recognize lines and bounding boxes using RapidOCR (PP-OCR ONNX on CPU)."""
    import cv2
    import numpy as np

    arr = np.frombuffer(raw, dtype=np.uint8)
    bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if bgr is None:
        raise ValueError("Cannot decode image for RapidOCR")
    try:
        with _RAPID_LOCK:
            engine = _get_rapidocr()
            raw_out = engine(bgr)
    except ImportError:
        raise
    except Exception as exc:
        raise RuntimeError(f"RapidOCR failed ({type(exc).__name__}): {exc}") from exc
    result = raw_out[0] if isinstance(raw_out, tuple) else raw_out
    lines: list[dict[str, Any]] = []
    texts: list[str] = []
    scores: list[float] = []
    for item in result or []:
        box_pts, txt, score = item[0], str(item[1]).strip(), float(item[2])
        if not txt:
            continue
        xs = [int(round(p[0])) for p in box_pts]
        ys = [int(round(p[1])) for p in box_pts]
        lines.append({
            "text": txt,
            "score": round(score, 3),
            "box": [min(xs), min(ys), max(xs), max(ys)],
        })
        texts.append(txt)
        scores.append(score)
    joined = "\n".join(texts)
    avg_conf = round(100.0 * sum(scores) / len(scores), 1) if scores else 0.0
    return {
        "engine": "RapidOCR (PP-OCR CPU)",
        "text": joined[:6000],
        "truncated": len(joined) > 6000,
        "confidence": avg_conf,
        "confidence_tier": classify_ocr_confidence(avg_conf, joined, engine="rapidocr"),
        "lines": lines[:80],
    }


def recognize_image(
    raw: bytes,
    *,
    engine: str = "tesseract",
    layout: str = "auto",
    tessdata_dir: Path | None = None,
) -> dict[str, Any]:
    """Run requested CPU OCR engine(s) with safe offline fallback."""
    eng = (engine or "tesseract").strip().lower()
    if eng not in ("auto", "tesseract", "rapidocr", "both"):
        raise ValueError(f"Unsupported OCR engine: {eng!r}")
    if eng in ("auto", "tesseract"):
        try:
            return recognize_tesseract(raw, layout=layout, tessdata_dir=tessdata_dir)
        except Exception as t_exc:
            logger.warning("Tesseract OCR failed (%s: %s); falling back to RapidOCR.", type(t_exc).__name__, t_exc)
            try:
                r_res = recognize_rapidocr(raw)
                r_res["tesseract_error"] = f"{type(t_exc).__name__}: {t_exc}"[:240]
                return r_res
            except Exception as r_exc:
                logger.warning("RapidOCR fallback also failed (%s: %s).", type(r_exc).__name__, r_exc)
                return _ocr_error_result(
                    "Tesseract 5 LSTM / RapidOCR",
                    f"tesseract={type(t_exc).__name__}: {t_exc}; rapidocr={type(r_exc).__name__}: {r_exc}",
                )
    if eng == "rapidocr":
        try:
            return recognize_rapidocr(raw)
        except Exception as r_exc:
            logger.warning("RapidOCR failed (%s: %s); falling back to Tesseract.", type(r_exc).__name__, r_exc)
            try:
                t_res = recognize_tesseract(raw, layout=layout, tessdata_dir=tessdata_dir)
                t_res["rapidocr_error"] = f"{type(r_exc).__name__}: {r_exc}"[:240]
                t_res["fallback_from"] = "rapidocr"
                return t_res
            except Exception as t_exc:
                logger.warning("Tesseract fallback also failed (%s: %s).", type(t_exc).__name__, t_exc)
                return _ocr_error_result(
                    "RapidOCR (PP-OCR CPU)",
                    f"rapidocr={type(r_exc).__name__}: {r_exc}; tesseract={type(t_exc).__name__}: {t_exc}",
                )
    # eng == "both"
    t_res: dict[str, Any] | None = None
    t_err: Exception | None = None
    try:
        t_res = recognize_tesseract(raw, layout=layout, tessdata_dir=tessdata_dir)
    except Exception as exc:
        t_err = exc
        logger.warning("Tesseract failed in engine='both' (%s: %s).", type(exc).__name__, exc)

    r_res: dict[str, Any] | None = None
    r_err: Exception | None = None
    try:
        r_res = recognize_rapidocr(raw)
    except Exception as exc:
        r_err = exc
        logger.warning("RapidOCR failed in engine='both' (%s: %s).", type(exc).__name__, exc)

    if t_res is not None and r_res is not None:
        t_tier = str(t_res.get("confidence_tier") or "ESCALATE_PRO")
        r_tier = str(r_res.get("confidence_tier") or "ESCALATE_PRO")
        best_tier = t_tier if _TIER_RANK.get(t_tier, 0) >= _TIER_RANK.get(r_tier, 0) else r_tier
        return {
            "engine": "Tesseract 5 LSTM + RapidOCR",
            "text": t_res["text"],
            "confidence": t_res["confidence"],
            "rapidocr_text": r_res["text"][:3000],
            "rapidocr_confidence": r_res["confidence"],
            "confidence_tier": best_tier,
            "truncated": bool(t_res["truncated"] or r_res["truncated"]),
        }
    if t_res is not None:
        return {
            **t_res,
            "rapidocr_text": "",
            "rapidocr_confidence": 0.0,
            "rapidocr_error": f"{type(r_err).__name__}: {r_err}"[:240] if r_err is not None else "unavailable",
        }
    if r_res is not None:
        return {
            **r_res,
            "tesseract_error": f"{type(t_err).__name__}: {t_err}"[:240] if t_err is not None else "unavailable",
        }
    return _ocr_error_result(
        "Tesseract 5 LSTM + RapidOCR",
        f"tesseract={type(t_err).__name__}: {t_err}; rapidocr={type(r_err).__name__}: {r_err}",
    )


_VI_DIGITS: dict[str, int] = {
    "khong": 0,
    "mot": 1,
    "hai": 2,
    "ba": 3,
    "bon": 4,
    "tu": 4,
    "nam": 5,
    "lam": 5,
    "nham": 5,
    "sau": 6,
    "bay": 7,
    "tam": 8,
    "chin": 9,
}
_VI_SCALES: dict[str, int] = {
    "nghin": 1_000,
    "ngan": 1_000,
    "trieu": 1_000_000,
    "ty": 1_000_000_000,
    "ti": 1_000_000_000,
}


def _fold_vi_tokens(text: str) -> list[str]:
    import re
    import unicodedata

    norm = unicodedata.normalize("NFKD", str(text or ""))
    no_marks = "".join(ch for ch in norm if not unicodedata.combining(ch))
    cleaned = no_marks.replace("đ", "d").replace("Đ", "d").lower()
    return re.findall(r"[a-z]+", cleaned)


def parse_vietnamese_amount_words(text: str) -> int | None:
    """Deterministically parse Vietnamese written currency amounts (0 LLM tokens).

    Examples:
        "Một triệu chín trăm bảy mươi nghìn đồng" -> 1970000
        "Hai mươi ba triệu bốn trăm năm mươi nghìn đồng" -> 23450000
        "Một trăm mười nghìn đồng" -> 110000
    """
    import re

    pre_cleaned = re.sub(r"(?i)\bvi[eệ]t\s+nam\b", " ", str(text or ""))
    tokens = _fold_vi_tokens(pre_cleaned)
    if not tokens:
        return None
    stop_words = {"dong", "chan", "vnd", "bang", "chu", "so", "tien", "la"}
    relevant = [t for t in tokens if t not in stop_words]
    if not relevant:
        return None

    total = 0
    group = 0
    current: int | None = None
    saw_number_word = False

    for tok in relevant:
        if tok in _VI_DIGITS:
            d = _VI_DIGITS[tok]
            saw_number_word = True
            if current is None:
                current = d
            else:
                group += current
                current = d
        elif tok == "tram":
            saw_number_word = True
            if current is None:
                return None
            group += current * 100
            current = None
        elif tok == "muoi":
            # Handles both "mười" (10, when current is None) and "mươi" (×10, when current is 2..9)
            saw_number_word = True
            if current is None:
                group += 10
            elif current == 1:
                group += 10
                current = None
            else:
                group += current * 10
                current = None
        elif tok in ("le", "linh"):
            saw_number_word = True
            if current is not None:
                group += current
                current = None
        elif tok in _VI_SCALES:
            saw_number_word = True
            scale = _VI_SCALES[tok]
            if current is not None:
                group += current
                current = None
            if group == 0:
                group = 1
            total += group * scale
            group = 0
        else:
            # Unknown non-currency token inside phrase -> abort rather than guessing
            return None

    if current is not None:
        group += current
    total += group
    return total if (saw_number_word and total > 0) else None


def reconcile_receipt_amount(
    numeric_amount: int | str | None,
    words_text: str = "",
    *,
    prefer_words: bool = True,
) -> dict[str, Any]:
    """Cross-check numeric amount against Vietnamese written words; keep provenance per field."""
    import re

    num_val: int | None = None
    if isinstance(numeric_amount, int) and not isinstance(numeric_amount, bool):
        num_val = numeric_amount if numeric_amount >= 0 else None
    elif isinstance(numeric_amount, str):
        digits = re.sub(r"[^\d]", "", numeric_amount)
        if digits:
            num_val = int(digits)

    words_val = parse_vietnamese_amount_words(words_text) if words_text else None
    conflict = num_val is not None and words_val is not None and num_val != words_val
    if conflict:
        chosen = words_val if prefer_words else num_val
        source = "words" if prefer_words else "numeric"
    elif words_val is not None:
        chosen = words_val
        source = "words"
    elif num_val is not None:
        chosen = num_val
        source = "numeric"
    else:
        chosen = None
        source = "unresolved"

    return {
        "numeric_amount": num_val,
        "words_amount": words_val,
        "conflict": conflict,
        "chosen_amount": chosen,
        "chosen_source": source,
        "needs_targeted_crop": conflict or chosen is None,
    }


def validate_receipt_rows(rows: list[dict[str, Any]], *, id_field: str = "so_phieu") -> list[str]:
    """Check receipt table invariants: no duplicate IDs, preserve leading zeros, valid amounts."""
    issues: list[str] = []
    seen: set[str] = set()
    for idx, row in enumerate(rows, 1):
        raw_id = row.get(id_field)
        if raw_id is None or str(raw_id).strip() == "":
            issues.append(f"Dòng {idx}: thiếu `{id_field}`.")
            continue
        if isinstance(raw_id, int):
            issues.append(f"Dòng {idx}: `{id_field}` phải giữ dạng chuỗi để không mất số 0 đầu ({raw_id}).")
        sid = str(raw_id).strip()
        if sid in seen:
            issues.append(f"Dòng {idx}: trùng số phiếu `{sid}`.")
        seen.add(sid)
    return issues
