"""Offline empirical OCR confidence calibration benchmark (CPU-only, 0 LLM tokens).

Reads diverse real sample PDFs and images strictly read-only from the Track 2 tasks
directory, runs both bundled CPU OCR engines (Tesseract 5 LSTM + RapidOCR PP-OCR),
and reports confidence percentiles, cross-engine agreement, garble rates, and
score-scale offset between engines across document categories.

Usage:
    python scripts/calibrate_ocr_confidence.py
    python scripts/calibrate_ocr_confidence.py --max-samples 54 --workers 4
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import dataclasses
import difflib
import json
import math
import os
import re
import sys
import time
import unicodedata
from pathlib import Path
from typing import Any

import pymupdf

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from vnpt_harness.tools.cpu_ocr import (  # noqa: E402
    default_tessdata_dir,
    recognize_rapidocr,
    recognize_tesseract,
)

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp"}
PDF_EXT = ".pdf"
BUCKETS: list[tuple[str, float, float]] = [
    ("<50", -1e9, 50.0),
    ("50-65", 50.0, 65.0),
    ("65-75", 65.0, 75.0),
    ("75-85", 75.0, 85.0),
    (">=85", 85.0, 1e9),
]
FINE_BUCKETS: list[tuple[str, float, float]] = [
    ("<50", -1e9, 50.0),
    ("50-65", 50.0, 65.0),
    ("65-75", 65.0, 75.0),
    ("75-80", 75.0, 80.0),
    ("80-85", 80.0, 85.0),
    ("85-90", 85.0, 90.0),
    ("90-93", 90.0, 93.0),
    ("93-95", 93.0, 95.0),
    (">=95", 95.0, 1e9),
]
_NUM_RE = re.compile(r"\d+(?:[.,:/-]\d+)*")
_GARBLE_CHAR_RE = re.compile(r"[^\w\s.,:;!?/%()\[\]{}+=*#@&'\"€$₫°–—-]", re.UNICODE)


@dataclasses.dataclass(frozen=True)
class SampleSpec:
    path: Path
    rel_path: str
    category: str
    page: int = 1
    embedded_text: str = ""


@dataclasses.dataclass
class SampleResult:
    rel_path: str
    category: str
    page: int
    tess_conf: float
    rapid_conf: float
    tess_len: int
    rapid_len: int
    tess_garble: float
    rapid_garble: float
    cross_sim_raw: float
    cross_sim_folded: float
    num_jaccard: float | None
    gt_sim_tess: float | None
    gt_sim_rapid: float | None
    tess_ms: float
    rapid_ms: float


def _fold_text(text: str) -> str:
    s = unicodedata.normalize("NFD", (text or "").lower().replace("đ", "d"))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return " ".join(s.split())


def _norm_raw(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", (text or "").lower()).split())


def _char_similarity(a: str, b: str, *, max_chars: int = 2500) -> float:
    a_s, b_s = a[:max_chars], b[:max_chars]
    if not a_s and not b_s:
        return 1.0
    if not a_s or not b_s:
        return 0.0
    return difflib.SequenceMatcher(None, a_s, b_s, autojunk=False).ratio()


def _numeric_jaccard(a: str, b: str) -> float | None:
    na = set(_NUM_RE.findall(a or ""))
    nb = set(_NUM_RE.findall(b or ""))
    if not na and not nb:
        return None
    union = na | nb
    return len(na & nb) / len(union) if union else None


def _garble_rate(text: str) -> float:
    """Heuristic garble score in [0, 1]: unusual symbol ratio + isolated single-char noise."""
    stripped = (text or "").strip()
    if not stripped:
        return 1.0
    non_ws = "".join(stripped.split())
    if not non_ws:
        return 1.0
    weird_chars = len(_GARBLE_CHAR_RE.findall(non_ws))
    tokens = stripped.split()
    single_non_num = sum(1 for tok in tokens if len(tok) == 1 and not tok.isdigit())
    symbol_ratio = weird_chars / max(1, len(non_ws))
    single_ratio = single_non_num / max(1, len(tokens))
    return min(1.0, symbol_ratio * 2.5 + single_ratio * 0.5)


def _categorize_file(rel_path: str, is_pdf: bool, embedded_len: int) -> str:
    low = rel_path.lower().replace("\\", "/")
    name = Path(low).name
    if "hoa-don-viet-tay" in low or "/phieu_thu/" in low:
        return "handwritten_receipt"
    if (
        "/hoa_don/" in low
        or name.startswith("hd_")
        or "tim-hoa-don" in low
        or "tong-theo-cua-hang" in low
        or "tong-tien-hoa-don" in low
    ):
        return "receipt_invoice"
    if name.startswith("img_"):
        return "stamped_camera_scan"
    if any(
        tok in name
        for tok in (
            "bang_",
            "bien_ban_kiem_ke",
            "phieu_giao",
            "danh_sach",
            "phu_luc",
            "thong_bao_",
            "cap_nhat_nhom",
            "trang_0",
        )
    ) or any(tok in low for tok in ("/bien_ban_kiem_ke/", "/phieu_giao/")):
        return "ruled_table"
    if is_pdf:
        return "printed_scanned_pdf" if embedded_len < 80 else "printed_typed_pdf"
    return "ruled_table"


def _discover_samples(tasks_dir: Path, max_samples: int) -> list[SampleSpec]:
    """Discover a balanced, diverse read-only sample set across categories and tasks."""
    if not tasks_dir.is_dir():
        raise FileNotFoundError(f"Tasks directory not found: {tasks_dir}")

    buckets: dict[str, list[SampleSpec]] = collections.defaultdict(list)
    seen_groups: set[tuple[str, str, str]] = set()

    roots = [d for d in (tasks_dir / "public", tasks_dir / "examples") if d.is_dir()]
    if not roots:
        roots = [tasks_dir]

    all_files: list[Path] = []
    for root in roots:
        for p in sorted(root.rglob("*")):
            if not p.is_file() or "tests" in p.parts:
                continue
            ext = p.suffix.lower()
            if ext == PDF_EXT or ext in IMAGE_EXTS:
                all_files.append(p)

    for p in all_files:
        rel = str(p.relative_to(tasks_dir))
        parts = Path(rel).parts
        split = parts[0] if parts else ""
        task_name = parts[1] if len(parts) > 1 else ""
        task_family = task_name.rsplit(".s", 1)[0]
        stem_prefix = re.sub(r"\d+", "", p.stem.lower())[:24]
        ext = p.suffix.lower()

        if ext == PDF_EXT:
            group_key = (split, task_family, f"pdf:{stem_prefix}")
            if group_key in seen_groups:
                continue
            try:
                doc = pymupdf.open(p)
                page_count = len(doc)
                if page_count == 0:
                    doc.close()
                    continue
                p0_text = doc[0].get_text("text").strip()
                cat = _categorize_file(rel, True, len(p0_text))
                pages_to_check = [1]
                if cat in ("printed_scanned_pdf", "stamped_camera_scan") and page_count >= 2:
                    pages_to_check.append(2)
                for pg_num in pages_to_check:
                    txt = doc[pg_num - 1].get_text("text").strip()
                    pg_cat = _categorize_file(rel, True, len(txt))
                    buckets[pg_cat].append(
                        SampleSpec(path=p, rel_path=rel, category=pg_cat, page=pg_num, embedded_text=txt)
                    )
                doc.close()
                seen_groups.add(group_key)
            except Exception:
                continue
        else:
            cat = _categorize_file(rel, False, 0)
            if cat in ("handwritten_receipt", "receipt_invoice", "stamped_camera_scan"):
                group_key = (split, task_name, f"img:{p.name[:22]}")
            else:
                group_key = (split, task_family, f"img:{stem_prefix}")
            if group_key in seen_groups:
                continue
            seen_groups.add(group_key)
            buckets[cat].append(SampleSpec(path=p, rel_path=rel, category=cat, page=1, embedded_text=""))

    target_order = [
        "handwritten_receipt",
        "receipt_invoice",
        "stamped_camera_scan",
        "ruled_table",
        "printed_scanned_pdf",
        "printed_typed_pdf",
    ]
    base_weights = {
        "handwritten_receipt": 0.22,
        "receipt_invoice": 0.20,
        "stamped_camera_scan": 0.14,
        "ruled_table": 0.16,
        "printed_scanned_pdf": 0.18,
        "printed_typed_pdf": 0.10,
    }
    selected: list[SampleSpec] = []
    for cat in target_order:
        pool = buckets.get(cat, [])
        quota = max(1, round(max_samples * base_weights[cat]))
        if len(pool) <= quota:
            selected.extend(pool)
        else:
            step = len(pool) / quota
            for i in range(quota):
                selected.append(pool[int(i * step)])

    selected_keys = {(s.rel_path, s.page) for s in selected}
    if len(selected) < max_samples:
        for cat in target_order:
            for item in buckets.get(cat, []):
                if len(selected) >= max_samples:
                    break
                key = (item.rel_path, item.page)
                if key not in selected_keys:
                    selected.append(item)
                    selected_keys.add(key)

    return selected[:max_samples]


def _load_sample_bytes(sample: SampleSpec) -> bytes:
    if sample.path.suffix.lower() != PDF_EXT:
        return sample.path.read_bytes()
    doc = pymupdf.open(sample.path)
    try:
        page = doc[sample.page - 1]
        rect = page.rect
        max_dim = max(rect.width, rect.height, 1.0)
        # Match offline_worker.py doc_ocr rendering scale (~2200px max edge, capped at 3x)
        scale = min(3.0, max(1.5, 2200.0 / max_dim))
        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
        return pix.tobytes("png")
    finally:
        doc.close()


def _init_worker() -> None:
    os.environ.setdefault("OMP_NUM_THREADS", "1")
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    os.environ.setdefault("MKL_NUM_THREADS", "1")


def _process_one(sample: SampleSpec) -> SampleResult:
    tdir = default_tessdata_dir()
    if tdir is None:
        raise RuntimeError("Bundled Tesseract 5 vie.traineddata not found")
    raw = _load_sample_bytes(sample)

    ts0 = time.perf_counter()
    t_res = recognize_tesseract(raw, layout="auto", tessdata_dir=tdir)
    tess_ms = (time.perf_counter() - ts0) * 1000.0

    rs0 = time.perf_counter()
    r_res = recognize_rapidocr(raw)
    rapid_ms = (time.perf_counter() - rs0) * 1000.0

    t_txt = str(t_res.get("text") or "")
    r_txt = str(r_res.get("text") or "")
    t_conf = float(t_res.get("confidence") or 0.0)
    r_conf = float(r_res.get("confidence") or 0.0)

    cross_raw = _char_similarity(_norm_raw(t_txt), _norm_raw(r_txt))
    cross_folded = _char_similarity(_fold_text(t_txt), _fold_text(r_txt))
    num_jac = _numeric_jaccard(t_txt, r_txt)

    gt_t: float | None = None
    gt_r: float | None = None
    if len(sample.embedded_text) >= 80:
        gt_folded = _fold_text(sample.embedded_text)
        gt_t = _char_similarity(_fold_text(t_txt), gt_folded)
        gt_r = _char_similarity(_fold_text(r_txt), gt_folded)

    return SampleResult(
        rel_path=sample.rel_path,
        category=sample.category,
        page=sample.page,
        tess_conf=t_conf,
        rapid_conf=r_conf,
        tess_len=len(t_txt),
        rapid_len=len(r_txt),
        tess_garble=_garble_rate(t_txt),
        rapid_garble=_garble_rate(r_txt),
        cross_sim_raw=round(cross_raw, 4),
        cross_sim_folded=round(cross_folded, 4),
        num_jaccard=round(num_jac, 4) if num_jac is not None else None,
        gt_sim_tess=round(gt_t, 4) if gt_t is not None else None,
        gt_sim_rapid=round(gt_r, 4) if gt_r is not None else None,
        tess_ms=round(tess_ms, 1),
        rapid_ms=round(rapid_ms, 1),
    )


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return math.nan
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    k = (len(s) - 1) * (p / 100.0)
    lo = math.floor(k)
    hi = math.ceil(k)
    if lo == hi:
        return s[lo]
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def _dist_stats(values: list[float]) -> dict[str, float]:
    if not values:
        return {"n": 0}
    return {
        "n": len(values),
        "min": round(min(values), 1),
        "p10": round(_percentile(values, 10), 1),
        "p25": round(_percentile(values, 25), 1),
        "p50": round(_percentile(values, 50), 1),
        "p75": round(_percentile(values, 75), 1),
        "p90": round(_percentile(values, 90), 1),
        "max": round(max(values), 1),
        "mean": round(sum(values) / len(values), 1),
    }


def _bucket_report(
    results: list[SampleResult],
    *,
    engine: str,
    buckets: list[tuple[str, float, float]],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for label, lo, hi in buckets:
        items = [
            r
            for r in results
            if lo <= (r.tess_conf if engine == "tesseract" else r.rapid_conf) < hi
        ]
        if not items:
            rows.append({"bucket": label, "n": 0})
            continue
        garbles = [r.tess_garble if engine == "tesseract" else r.rapid_garble for r in items]
        nums = [r.num_jaccard for r in items if r.num_jaccard is not None]
        gts = [
            (r.gt_sim_tess if engine == "tesseract" else r.gt_sim_rapid)
            for r in items
            if (r.gt_sim_tess if engine == "tesseract" else r.gt_sim_rapid) is not None
        ]
        cats = collections.Counter(r.category for r in items)
        rows.append(
            {
                "bucket": label,
                "n": len(items),
                "mean_cross_folded": round(sum(r.cross_sim_folded for r in items) / len(items), 3),
                "mean_cross_raw": round(sum(r.cross_sim_raw for r in items) / len(items), 3),
                "mean_num_jaccard": round(sum(nums) / len(nums), 3) if nums else None,
                "mean_garble_pct": round(100.0 * sum(garbles) / len(garbles), 1),
                "mean_gt_sim": round(sum(gts) / len(gts), 3) if gts else None,
                "high_agree_pct": round(
                    100.0 * sum(1 for r in items if r.cross_sim_folded >= 0.75) / len(items), 1
                ),
                "low_agree_pct": round(
                    100.0 * sum(1 for r in items if r.cross_sim_folded < 0.60) / len(items), 1
                ),
                "categories": dict(sorted(cats.items())),
            }
        )
    return rows


def _fmt(val: float | None, width: int = 6, suffix: str = "") -> str:
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return "-".rjust(width)
    return f"{val}{suffix}".rjust(width)


def _print_dist_table(title: str, rows: list[tuple[str, dict[str, float]]]) -> None:
    print(f"\n=== {title} ===")
    header = (
        f"{'Group':<24} {'n':>4} {'min':>6} {'p10':>6} {'p25':>6} "
        f"{'p50':>6} {'p75':>6} {'p90':>6} {'max':>6} {'mean':>6}"
    )
    print(header)
    print("-" * len(header))
    for name, st in rows:
        if not st.get("n"):
            print(f"{name:<24} {'0':>4}")
            continue
        print(
            f"{name:<24} {int(st['n']):>4} {st['min']:>6.1f} {st['p10']:>6.1f} {st['p25']:>6.1f} "
            f"{st['p50']:>6.1f} {st['p75']:>6.1f} {st['p90']:>6.1f} {st['max']:>6.1f} {st['mean']:>6.1f}"
        )


def _print_bucket_table(title: str, rows: list[dict[str, Any]]) -> None:
    print(f"\n=== {title} ===")
    header = (
        f"{'Bucket':<8} {'n':>4} {'FoldSim':>8} {'RawSim':>8} {'NumJac':>8} "
        f"{'Garble%':>8} {'HiAgr%':>7} {'LoAgr%':>7} {'GT_Sim':>7}  Categories"
    )
    print(header)
    print("-" * (len(header) + 22))
    for r in rows:
        if not r["n"]:
            print(f"{r['bucket']:<8} {'0':>4}")
            continue
        cats_str = ", ".join(f"{k}:{v}" for k, v in r["categories"].items())
        print(
            f"{r['bucket']:<8} {r['n']:>4} {_fmt(r['mean_cross_folded'], 8)} {_fmt(r['mean_cross_raw'], 8)} "
            f"{_fmt(r['mean_num_jaccard'], 8)} {_fmt(r['mean_garble_pct'], 7, '%')} "
            f"{_fmt(r['high_agree_pct'], 6, '%')} {_fmt(r['low_agree_pct'], 6, '%')} "
            f"{_fmt(r['mean_gt_sim'], 7)}  {cats_str}"
        )


def _print_threshold_sweep(results: list[SampleResult], engine: str, cutoffs: list[float]) -> None:
    print(f"\n=== Threshold Sensitivity Sweep ({engine}) ===")
    header = (
        f"{'Trust>=':<8} {'Trusted_n':>9} {'Trusted%':>8} {'TrustFold':>10} {'TrustNumJ':>10} "
        f"{'HW_Leak':>8} {'LoAgrLeak':>10}"
    )
    print(header)
    print("-" * len(header))
    n_all = max(1, len(results))
    for th in cutoffs:
        trusted = [r for r in results if (r.tess_conf if engine == "tesseract" else r.rapid_conf) >= th]
        if not trusted:
            print(f"{th:<8.1f} {'0':>9} {'0.0%':>8} {'-':>10} {'-':>10} {'0':>8} {'0':>10}")
            continue
        mean_fold = sum(r.cross_sim_folded for r in trusted) / len(trusted)
        nums = [r.num_jaccard for r in trusted if r.num_jaccard is not None]
        mean_num = sum(nums) / len(nums) if nums else math.nan
        hw_leak = sum(1 for r in trusted if r.category == "handwritten_receipt")
        lo_leak = sum(1 for r in trusted if r.cross_sim_folded < 0.70)
        print(
            f"{th:<8.1f} {len(trusted):>9} {100.0 * len(trusted) / n_all:>7.1f}% "
            f"{mean_fold:>10.3f} {_fmt(round(mean_num, 3) if not math.isnan(mean_num) else None, 10)} "
            f"{hw_leak:>8} {lo_leak:>10}"
        )


def run_calibration(
    tasks_dir: Path,
    max_samples: int,
    workers: int = 4,
    json_out: Path | None = None,
) -> dict[str, Any]:
    if default_tessdata_dir() is None:
        raise RuntimeError("Bundled Tesseract 5 vie.traineddata not found")

    t0 = time.perf_counter()
    samples = _discover_samples(tasks_dir, max_samples=max_samples)
    print(f"Discovered {len(samples)} diverse read-only samples from {tasks_dir}", flush=True)
    cat_counts = collections.Counter(s.category for s in samples)
    print("Category breakdown:", dict(sorted(cat_counts.items())), flush=True)

    results: list[SampleResult] = []
    if workers <= 1 or len(samples) <= 2:
        for idx, sample in enumerate(samples, 1):
            results.append(_process_one(sample))
            if idx % 10 == 0 or idx == len(samples):
                print(f"  processed {idx}/{len(samples)} ({time.perf_counter() - t0:.1f}s)", flush=True)
    else:
        with concurrent.futures.ProcessPoolExecutor(
            max_workers=workers, initializer=_init_worker
        ) as pool:
            for idx, res in enumerate(pool.map(_process_one, samples), 1):
                results.append(res)
                if idx % 10 == 0 or idx == len(samples):
                    print(f"  processed {idx}/{len(samples)} ({time.perf_counter() - t0:.1f}s)", flush=True)

    total_elapsed = time.perf_counter() - t0
    categories = sorted({r.category for r in results})

    tess_rows = [("ALL (tesseract)", _dist_stats([r.tess_conf for r in results]))]
    rapid_rows = [("ALL (rapidocr)", _dist_stats([r.rapid_conf for r in results]))]
    for cat in categories:
        c_items = [r for r in results if r.category == cat]
        tess_rows.append((cat, _dist_stats([r.tess_conf for r in c_items])))
        rapid_rows.append((cat, _dist_stats([r.rapid_conf for r in c_items])))

    _print_dist_table("Tesseract 5 LSTM MeanTextConf Percentiles", tess_rows)
    _print_dist_table("RapidOCR PP-OCR Avg Score (0-100) Percentiles", rapid_rows)

    deltas = [r.rapid_conf - r.tess_conf for r in results]
    delta_rows = [("ALL (rapid - tess)", _dist_stats(deltas))]
    for cat in categories:
        c_items = [r for r in results if r.category == cat]
        delta_rows.append((cat, _dist_stats([r.rapid_conf - r.tess_conf for r in c_items])))
    _print_dist_table("Score Scale Offset: RapidOCR - Tesseract", delta_rows)

    tess_buckets = _bucket_report(results, engine="tesseract", buckets=BUCKETS)
    rapid_buckets = _bucket_report(results, engine="rapidocr", buckets=BUCKETS)
    tess_fine = _bucket_report(results, engine="tesseract", buckets=FINE_BUCKETS)
    rapid_fine = _bucket_report(results, engine="rapidocr", buckets=FINE_BUCKETS)

    _print_bucket_table("Tesseract Confidence Buckets (Standard)", tess_buckets)
    _print_bucket_table("RapidOCR Confidence Buckets (Standard)", rapid_buckets)
    _print_bucket_table("Tesseract Confidence Buckets (Fine)", tess_fine)
    _print_bucket_table("RapidOCR Confidence Buckets (Fine)", rapid_fine)

    _print_threshold_sweep(results, "tesseract", [75.0, 80.0, 85.0, 88.0, 90.0, 92.0, 94.0])
    _print_threshold_sweep(results, "rapidocr", [80.0, 85.0, 88.0, 90.0, 92.0, 94.0, 95.0, 96.0])

    print("\n=== Sample Diagnostics (Lowest 15 Cross-Engine Agreement) ===")
    worst = sorted(results, key=lambda r: r.cross_sim_folded)[:15]
    for r in worst:
        print(
            f"  [{r.category:<19}] T={r.tess_conf:5.1f} R={r.rapid_conf:5.1f} "
            f"fold={r.cross_sim_folded:.2f} numJ={_fmt(r.num_jaccard, 4)} "
            f"garbT={r.tess_garble * 100:4.1f}% garbR={r.rapid_garble * 100:4.1f}% "
            f"len=({r.tess_len},{r.rapid_len}) {r.rel_path}#p{r.page}"
        )

    print(
        f"\nCompleted {len(results)} samples in {total_elapsed:.1f}s using {workers} workers "
        f"(avg Tesseract {sum(r.tess_ms for r in results) / max(1, len(results)):.0f}ms, "
        f"RapidOCR {sum(r.rapid_ms for r in results) / max(1, len(results)):.0f}ms).",
        flush=True,
    )

    payload = {
        "n_samples": len(results),
        "elapsed_sec": round(total_elapsed, 2),
        "tesseract_dist": dict(tess_rows),
        "rapidocr_dist": dict(rapid_rows),
        "delta_rapid_minus_tess": dict(delta_rows),
        "tesseract_buckets": tess_buckets,
        "rapidocr_buckets": rapid_buckets,
        "tesseract_fine_buckets": tess_fine,
        "rapidocr_fine_buckets": rapid_fine,
        "samples": [dataclasses.asdict(r) for r in results],
    }
    if json_out is not None:
        json_out.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Wrote JSON report to {json_out}")
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline empirical OCR confidence calibration")
    parser.add_argument(
        "--tasks-dir",
        type=Path,
        default=REPO_ROOT.parent / "track2-kit" / "kit" / "tasks",
        help="Read-only path to Track 2 tasks directory",
    )
    parser.add_argument(
        "--max-samples",
        type=int,
        default=48,
        help="Maximum number of diverse pages/images to benchmark (default: 48)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=min(2, os.cpu_count() or 1),
        help="Parallel CPU worker processes (default: min(2, cpu_count))",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Optional path to save full JSON calibration metrics",
    )
    args = parser.parse_args(argv)
    run_calibration(
        args.tasks_dir,
        max_samples=max(1, args.max_samples),
        workers=max(1, args.workers),
        json_out=args.json_out,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
