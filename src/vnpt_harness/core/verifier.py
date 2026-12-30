"""Two-Stage Independent Verification Gate for VNPT Builder Harness v0.2.

Stage A (0 tokens, deterministic Python):
  - Discovers target deliverables from TaskContract, prompt regex (`output/...`, `/app/output/...`),
    and any files created in the output directory.
  - Runs `audit_artifact_file()` to catch missing files, 0-byte files, invalid JSON, NaN/Infinity,
    CSV column mismatches, and Vietnamese UTF-8 mojibake immediately.

Stage B (Stateless Independent Cross-Model Critic on V Pro):
  - Receives ONLY the original Vietnamese task prompt, TaskContract, real disk/UI artifacts, and a
    10-line action summary — completely free of the orchestrator's self-confirmation bias!
  - Returns structured PASS/FAIL + exact defects & fix instructions (max 2 critic cycles).
"""

from __future__ import annotations

import ast
import inspect
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from vnpt_harness.core.plan_state import TaskContract
from vnpt_harness.llm.router import ThreeTierRouter
from vnpt_harness.tools.artifact_validator import ArtifactAuditResult, audit_artifact_file

logger = logging.getLogger(__name__)


# Matches explicit output file paths in Vietnamese task prompts like `output/report.json` or `/app/output/a.csv`
_OUTPUT_PATH_RE = re.compile(
    r"(?:(?:/app)?/output/[A-Za-z0-9_\-./]+\.[A-Za-z0-9]{1,8}|output/[A-Za-z0-9_\-./]+\.[A-Za-z0-9]{1,8})"
)
_NEGATED_OUTPUT_RE = re.compile(
    r"(?:không|khong)\s+(?:cần|can|phải|phai|cần\s+phải|yêu\s+cầu)?\s*(?:ghi|tạo|lưu|xuất|nộp|viết|đặt)?[^.\n;]{0,65}/app/output[^\s,;)\"]*",
    re.IGNORECASE,
)
_POLICY_REFERENCE_RE = re.compile(r"\b(?:quy\s+chế|quy\s+trình|thể\s+lệ|policy|procedure)\b", re.IGNORECASE)
_POLICY_READ_ACTION_RE = re.compile(
    r"\b(?:đọc|theo|tuân\s+theo|căn\s+cứ|dựa\s+theo|áp\s+dụng|follow|according\s+to)\b"
    r"|/app/(?!output(?:/|\b))[A-Za-z0-9_.-]+/|\.(?:pdf|docx?|txt|md|html?)\b|liên\s+kết|nằm\s+ở",
    re.IGNORECASE,
)
_POLICY_DOCUMENT_RE = re.compile(
    r"(?:quy[_\s-]?(?:ch[eêế]|tr[iì]nh|[đd][iị]nh)"
    r"|th[eể][_\s-]?l[eệ]"
    r"|h[uư][oớ]ng[_\s-]?d[aẫ]n"
    r"|ti[eê]u[_\s-]?chu[aẩ]n"
    r"|th[uư][_\s-]?m[oờ]i[_\s-]?th[aầ]u"
    r"|l[aà]m[_\s-]?r[oõ]"
    r"|ch[ií]nh[_\s-]?s[aá]ch"
    r"|n[oộ]i[_\s-]?quy"
    r"|[đd]i[eề]u[_\s-]?l[eệ]"
    r"|s[oổ][_\s-]?b[aả]o[_\s-]?h[aà]nh"
    r"|policy|policies|procedure|rulebook|guideline|regulation)",
    re.IGNORECASE,
)
_POLICY_PREVIEW_ONLY_TOOLS = frozenset({"doc_index", "doc_search", "doc_catalog", "doc_preview", "doc_crop"})
_POLICY_DIRECT_READ_TOOLS = frozenset(
    {
        "inspect_document",
        "read_file",
        "view_image",
        "batch_vision_read",
        "doc_ocr",
        "doc_table",
        "biz_http",
        "browser_exec",
    }
)
_PYTHON_POLICY_READ_RE = re.compile(
    r"\b(?:open|read_text|read_bytes|read|readlines|PdfReader|pdfplumber|fitz|pypdf|pypdf2"
    r"|Document|ZipFile|pdftotext|urlopen|requests|httpx|http\.client|urllib|BeautifulSoup"
    r"|subprocess|popen|check_output|vh_xlsx)\b"
)
_BASH_POLICY_READ_RE = re.compile(
    r"\b(?:cat|head|tail|less|more|sed|awk|grep|rg|pdftotext|strings|unzip|python3?"
    r"|curl|wget|lynx|w3m|pandoc|soffice|libreoffice|tesseract|antiword|docx2txt)\b"
)
_APP_POLICY_PATH_RE = re.compile(
    r"/app/(?!output(?:/|\b))[A-Za-z0-9_./-]+\.(?:pdf|docx?|txt|md|html?)\b",
    re.IGNORECASE,
)
_INPUT_TARGET_PAT = (
    r"(?:/app/(?!output(?:/|\b))[A-Za-z0-9_.-]+"
    r"|(?:các\s+|cac\s+)?(?:tệp|tep|tập\s+tin|tap\s+tin|file|dữ\s+liệu|du\s+lieu"
    r"|tài\s+liệu|tai\s+lieu|hồ\s+sơ|ho\s+so|thư\s+mục|thu\s+muc)\s+"
    r"(?:gốc|goc|nguồn|nguon|đầu\s+vào|dau\s+vao|ban\s+đầu|ban\s+dau))"
)
_FORBID_INPUT_EDIT_VN_RE = re.compile(
    r"(?:không|khong)\s+(?:được\s+|duoc\s+)?"
    r"(?:sửa|sua|xóa|xoa|thêm|them|thay\s+đổi|thay\s+doi|chỉnh\s+sửa|chinh\s+sua|ghi\s+đè|ghi\s+de|can\s+thiệp)"
    r"[^.\n]{0,55}" + _INPUT_TARGET_PAT,
    re.IGNORECASE,
)
_PRESERVE_INPUT_VN_RE = re.compile(
    r"(?:giữ\s+nguyên|giu\s+nguyen|bảo\s+toàn|bao\s+toan|để\s+nguyên|de\s+nguyen)"
    r"[^.\n]{0,35}" + _INPUT_TARGET_PAT,
    re.IGNORECASE,
)
_FORBID_INPUT_EDIT_EN_RE = re.compile(
    r"(?:do\s+not|don't|must\s+not|never)\s+(?:modify|edit|change|alter|delete|remove|overwrite)"
    r"[^.\n]{0,45}(?:/app/(?!output(?:/|\b))[A-Za-z0-9_.-]+|(?:original|source|input)\s+(?:files?|data|documents?|folder|directory))"
    r"|(?:keep|preserve|leave)[^.\n]{0,30}(?:original|source|input)\s+(?:files?|data|documents?)[^.\n]{0,20}(?:intact|unchanged|unmodified)",
    re.IGNORECASE,
)
_READBACK_OUTPUT_RE = re.compile(
    r"(?:GET\s+after|read[\s-]?back|verified|xác\s+nhận\s+sau\s+ghi|đọc\s+lại|đối\s+chiếu\s+sau)",
    re.IGNORECASE,
)
_WEB_WRITE_FAILURE_RE = re.compile(
    r"(?:"
    r"HTTP\s+Error\s+[45]\d{2}\b"
    r"|HTTP\s+[45]\d{2}\b"
    r"|Unsupported\s+method"
    r"|Method\s+Not\s+Allowed"
    r"|\bstatus\s*[:=]\s*(?:400|401|403|404|405|409|422|500|501|502|503)\b"
    r"|(?:->|=>)\s*(?:400|401|403|404|405|409|422|500|501|502|503)\b"
    r"|LỖI\s*:?[^\n]{0,120}HTTP"
    r"|HTTPError\s*\("
    r")",
    re.IGNORECASE,
)
_WEB_WRITE_SUCCESS_RE = re.compile(
    r"(?:"
    r"\bHTTP(?:/1\.[01])?\s+20[014]\b"
    r"|\bstatus\s*[:=]\s*20[014]\b"
    r"|(?:->|=>)\s*20[014]\b"
    r"|['\"]ok['\"]\s*:\s*(?:true|True)\b"
    r"|['\"]status['\"]\s*:\s*['\"](?:ok|success|updated|created)['\"]"
    r"|['\"]updated['\"]\s*:\s*(?:true|True|[1-9]\d*)\b"
    r")",
    re.IGNORECASE,
)
_GET_ONLY_LINE_RE = re.compile(r"\bGET\b", re.IGNORECASE)
_WRITE_VERB_LINE_RE = re.compile(r"\b(?:POST|PUT|PATCH|DELETE)\b", re.IGNORECASE)
_ENTITY_ID_RE = re.compile(r"\b(?:SP\d{2,}|ORD[-_]?[A-Z0-9]{2,}|[A-Z]{2,5}[-_]?\d{3,})\b")
_NON_ENTITY_ID_RE = re.compile(r"^(?:HTTP[S]?|UTF|SHA|MD|ISO|BASE|PORT|ERR|CODE)\d+$")
_ACTION_SEQ_REF_RE = re.compile(r"(?:hành\s+động\s+|action\s+)?#(\d+)\b", re.IGNORECASE)
_HTTP_STATUS_RE = re.compile(
    r"(?:\bHTTP(?:/1\.[01])?\s+(\d{3})\b|\bstatus\s*[:=]\s*(\d{3})\b|(?:->|=>)\s*(\d{3})\b)",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://[^\s'\"<>]+")
_SKIP_CONTEXT_RE = re.compile(
    r"(?:NGUNG_KINH_DOANH|ngừng\s+kinh\s+doanh|giu_gia|bo_qua|bỏ\s+qua|skip|discontinued)",
    re.IGNORECASE,
)
_PERFORMED_MUTATION_CLAIM_RE = re.compile(
    r"(?<!chưa\s)(?<!không\s)(?<!thiếu\s)(?<!not\s)(?<!never\s)"
    r"(?:"
    r"đã\s+(?:cập\s+nhật|gửi\s+(?:POST|PUT|PATCH|DELETE)|sửa|chỉnh\s+sửa|thay\s+đổi|ghi|xóa|thực\s+hiện\s+(?:POST|PUT|PATCH|DELETE))"
    r"|vẫn\s+(?:cập\s+nhật|gửi\s+(?:POST|PUT|PATCH|DELETE)|sửa|thay\s+đổi)"
    r"|cập\s+nhật\s+(?:nhầm|sai\s+quy\s+định|trái\s+phép)"
    r"|(?:gửi|thực\s+hiện)\s+(?:POST|PUT|PATCH|DELETE)\s+(?:cho|lên|với|tới|đến)"
    r"|already\s+(?:updated|modified|mutated)"
    r"|(?:improperly|wrongly|erroneously)\s+(?:updated|modified|mutated)"
    r")",
    re.IGNORECASE,
)
_STAGE_A_MARKER = "__STAGE_A_JSON__"
_NON_VISUAL_TEXT_EXTENSIONS = frozenset(
    {
        ".csv",
        ".tsv",
        ".txt",
        ".json",
        ".jsonl",
        ".xlsx",
        ".xlsm",
        ".md",
        ".html",
        ".htm",
        ".xml",
        ".yaml",
        ".yml",
        ".log",
        ".py",
    }
)


def _extract_entity_ids(text: str) -> list[str]:
    """Extract deduplicated entity/SKU/order IDs in appearance order, filtering protocol tokens."""
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for m in _ENTITY_ID_RE.finditer(text):
        tok = m.group(0)
        if _NON_ENTITY_ID_RE.match(tok):
            continue
        if tok not in seen:
            seen.add(tok)
            found.append(tok)
    return found


def _extract_http_status_label(result_content: str) -> str:
    if not result_content:
        return ""
    m = _HTTP_STATUS_RE.search(result_content)
    if not m:
        return ""
    code = m.group(1) or m.group(2) or m.group(3)
    return f"HTTP {code}" if code else ""


def _extract_action_metadata(
    tool_name: str,
    args: dict[str, Any],
    result_content: str,
    *,
    mutated: bool,
) -> tuple[str, str, set[str], str]:
    """Extract structured (method, url, targets, http_status_label) for Critic fact-checking."""
    http_label = _extract_http_status_label(result_content)
    if tool_name == "biz_http":
        method = str(args.get("method") or "GET").strip().upper()
        url = str(args.get("url") or "").strip()
        target_chunks = [url]
        for key in ("json_data", "data", "body"):
            val = args.get(key)
            if val is not None:
                target_chunks.append(json.dumps(val, ensure_ascii=False, default=str)[:800])
        targets = set(_extract_entity_ids(" ".join(target_chunks)))
        if not targets and mutated:
            targets = set(_extract_entity_ids(result_content[:400]))
        return method, url, targets, http_label

    if tool_name == "b2b_orders":
        method = str(args.get("action") or "").strip().upper()
        arg_txt = json.dumps(args, ensure_ascii=False, default=str)[:2000]
        targets = set(_extract_entity_ids(f"{arg_txt}\n{result_content[:1200]}"))
        return method, "", targets, http_label

    if tool_name in ("python_exec", "bash"):
        src = str(args.get("code") if tool_name == "python_exec" else args.get("command") or "")
        url_m = _URL_RE.search(src)
        url = url_m.group(0) if url_m else ""
        verb_m = _WRITE_VERB_LINE_RE.search(src) if mutated else re.search(r"\b(POST|PUT|PATCH|DELETE|GET)\b", src, re.IGNORECASE)
        method = verb_m.group(0).upper() if verb_m else ("WRITE" if mutated else "")
        targets: set[str] = set()
        if mutated:
            for line in result_content.splitlines():
                if _SKIP_CONTEXT_RE.search(line):
                    continue
                if _WRITE_VERB_LINE_RE.search(line) or _WEB_WRITE_SUCCESS_RE.search(line) or _WEB_WRITE_FAILURE_RE.search(line):
                    targets.update(_extract_entity_ids(line))
            for um in _URL_RE.finditer(src):
                targets.update(_extract_entity_ids(um.group(0)))
            if not targets:
                for line in src.splitlines():
                    if not _SKIP_CONTEXT_RE.search(line):
                        targets.update(_extract_entity_ids(line))
        elif url:
            targets.update(_extract_entity_ids(url))
        return method, url, targets, http_label

    method = str(args.get("action") or "").strip().upper()
    url = str(args.get("path") or args.get("url") or "").strip()
    targets = set(_extract_entity_ids(url))
    return method, url, targets, http_label


def _is_non_visual_unsupported_ext(reason: Any) -> bool:
    """Return True for batch_vision_read `unsupported_ext:.csv` etc. on text/spreadsheet files."""
    text = str(reason or "").strip().lower()
    if "unsupported_ext:" not in text:
        return False
    ext = text.rsplit("unsupported_ext:", 1)[1].strip()
    if ext and not ext.startswith("."):
        ext = "." + ext
    return ext in _NON_VISUAL_TEXT_EXTENSIONS


def _looks_like_failed_web_write(result_content: str) -> bool:
    """Return True when HTTP mutation output reports 4xx/5xx write failure(s) without any 2xx write success."""
    if not result_content or not _WEB_WRITE_FAILURE_RE.search(result_content):
        return False
    for line in result_content.splitlines():
        if _WEB_WRITE_FAILURE_RE.search(line):
            continue
        if _GET_ONLY_LINE_RE.search(line) and not _WRITE_VERB_LINE_RE.search(line):
            continue
        if _WEB_WRITE_SUCCESS_RE.search(line):
            return False
    return True


def instruction_requires_output(instruction: str) -> tuple[list[str], bool]:
    """Return (expected_paths, requires_output_dir), ignoring negated /app/output mentions."""
    negated_spans = [(m.start(), m.end()) for m in _NEGATED_OUTPUT_RE.finditer(instruction)]
    raw_paths = sorted(set(re.findall(r"/app/output/[A-Za-z0-9_\-./]+\.[A-Za-z0-9]{1,8}", instruction)))
    expected_paths: list[str] = []
    for ep in raw_paths:
        positions = [m.start() for m in re.finditer(re.escape(ep), instruction)]
        if any(not any(s <= pos <= e for s, e in negated_spans) for pos in positions):
            expected_paths.append(ep)

    low = instruction.lower()
    out_positions = [m.start() for m in re.finditer(r"/app/output", low)]
    mentions_out = bool(expected_paths) or any(
        not any(s <= pos <= e for s, e in negated_spans) for pos in out_positions
    )
    return expected_paths, mentions_out


def instruction_forbids_input_edits(instruction: str) -> bool:
    """Return True when instruction explicitly forbids modifying/deleting original input files."""
    return bool(
        _FORBID_INPUT_EDIT_VN_RE.search(instruction)
        or _PRESERVE_INPUT_VN_RE.search(instruction)
        or _FORBID_INPUT_EDIT_EN_RE.search(instruction)
    )


def _extract_referenced_policy_paths(instruction: str) -> set[str]:
    """Extract explicit non-output `/app/...` document paths near policy references in the prompt."""
    ref_spans = [(m.start(), m.end()) for m in _POLICY_REFERENCE_RE.finditer(instruction)]
    if not ref_spans:
        return set()
    found: set[str] = set()
    for match in _APP_POLICY_PATH_RE.finditer(instruction):
        if any(s - 100 <= match.start() <= e + 120 for s, e in ref_spans):
            found.add(match.group(0))
    return found


def instruction_requires_policy_read(instruction: str) -> bool:
    """Return True when a task directs the agent to use a named policy or procedure."""
    return bool(_POLICY_REFERENCE_RE.search(instruction) and _POLICY_READ_ACTION_RE.search(instruction))


def extract_expected_json_schema(instruction: str) -> dict[str, str]:
    """Deterministically extract top-level key -> expected value kind from a prompt's fenced JSON template."""
    schema: dict[str, str] = {}
    for m in re.finditer(r"```json\s*(\{.*?\})\s*```", instruction, flags=re.DOTALL | re.IGNORECASE):
        raw = m.group(1).strip()
        cleaned = re.sub(r"<[^>\n\"]+>", "0", raw)
        cleaned = re.sub(r",\s*\.\.\.(?=\s*[\]}])", "", cleaned)
        cleaned = re.sub(r"\.\.\.", "0", cleaned)
        try:
            obj = json.loads(cleaned)
        except Exception:
            continue
        if isinstance(obj, dict) and obj:
            for k, v in obj.items():
                if isinstance(v, list):
                    schema[str(k)] = "list"
                elif isinstance(v, dict):
                    schema[str(k)] = "dict"
                elif isinstance(v, bool):
                    schema[str(k)] = "bool"
                elif isinstance(v, (int, float)):
                    schema[str(k)] = "number"
                elif isinstance(v, str):
                    schema[str(k)] = "str"
    return schema


def validate_json_schema_types(obj: Any, expected_schema: dict[str, str]) -> list[str]:
    """Validate an output JSON object against extracted top-level keys and container/value types."""
    if not expected_schema:
        return []
    if not isinstance(obj, dict):
        return [f"Đầu ra JSON phải là object có khóa {sorted(expected_schema)}, nhận được {type(obj).__name__}."]
    issues: list[str] = []
    for k, kind in expected_schema.items():
        if k not in obj:
            issues.append(f"Thiếu khóa JSON bắt buộc `{k}`.")
            continue
        val = obj[k]
        if kind == "list" and not isinstance(val, list):
            issues.append(f"Khóa `{k}` phải là mảng JSON (`list`), nhận `{type(val).__name__}`.")
        elif kind == "dict" and not isinstance(val, dict):
            issues.append(f"Khóa `{k}` phải là đối tượng JSON (`dict`), nhận `{type(val).__name__}`.")
        elif kind == "bool" and not isinstance(val, bool):
            issues.append(f"Khóa `{k}` phải là kiểu `bool`, nhận `{type(val).__name__}`.")
        elif kind == "number" and (isinstance(val, bool) or not isinstance(val, (int, float))):
            issues.append(f"Khóa `{k}` phải là số (`int`/`float`), nhận `{type(val).__name__}`.")
        elif kind == "str" and not isinstance(val, str):
            issues.append(f"Khóa `{k}` phải là chuỗi (`str`), nhận `{type(val).__name__}`.")
    return issues


def parse_remote_stage_a_output(
    return_code: int | None,
    stdout: str | None,
    stderr: str | None,
) -> dict[str, Any]:
    if return_code != 0:
        raise RuntimeError(
            f"Remote Stage-A command failed (return_code={return_code}): {(stderr or '')[:300]}"
        )
    lines = [ln.strip() for ln in (stdout or "").splitlines() if ln.strip()]
    if not lines:
        raise ValueError("Remote Stage-A checker returned empty stdout")
    raw_json = ""
    for ln in reversed(lines):
        if ln.startswith(_STAGE_A_MARKER):
            raw_json = ln[len(_STAGE_A_MARKER):].strip()
            break
    if not raw_json:
        raw_json = lines[-1]
    payload = json.loads(raw_json)
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("issues"), list)
        or not isinstance(payload.get("evidence_blocks"), list)
        or any(not isinstance(item, str) for item in payload["issues"] + payload["evidence_blocks"])
    ):
        raise ValueError("Remote Stage-A checker returned an invalid payload")
    if "db_state" in payload and payload["db_state"] is not None and not isinstance(payload["db_state"], dict):
        raise ValueError("Remote Stage-A checker returned an invalid db_state")
    return payload


@dataclass(slots=True)
class VerificationOutcome:
    passed: bool
    stage: str  # "stage_a" | "stage_a_exhausted" | "stage_b" | "bypassed"
    verification_status: str = "verified_pass"  # "verified_pass" | "stage_a_only_unverified" | "critic_protocol_error" | "missing_evidence" | "failed"
    should_retry: bool = False
    feedback_prompt: str = ""
    defects: list[str] = field(default_factory=list)
    used_critic: bool = False


class TwoStageVerifier:
    """Combines 0-token deterministic file auditing with an independent stateless V Pro Critic."""

    def __init__(
        self,
        *,
        cwd: Path,
        task_text: str,
        contract: TaskContract,
        router: ThreeTierRouter | None = None,
        enable_critic: bool = True,
        max_critic_cycles: int = 2,
        remote_stage_a_checker: Callable[[], Awaitable[list[str] | dict[str, Any]]] | None = None,
        gui_record_issue: Callable[[], str | None] | None = None,
        remote_snapshot_restorer: Any | None = None,
        action_ledger: Any | None = None,
    ) -> None:
        self._cwd = cwd
        self._task_text = task_text
        self._contract = contract
        self._router = router
        self._enable_critic = enable_critic
        self._max_critic_cycles = max_critic_cycles
        self._remote_stage_a_checker = remote_stage_a_checker
        self._gui_record_issue = gui_record_issue
        self._remote_snapshot_restorer = remote_snapshot_restorer
        self._action_ledger = action_ledger
        self._post_critic_activity_seq = -1
        self._last_critic_rejection_seq = -1

        self.stage_a_failures = 0
        self.critic_cycles = 0
        self.critic_rejections = 0
        self._last_critic_defects: list[str] = []
        self.mutation_count = 0
        self.readback_count = 0
        self._failed_web_mutations = 0
        self._has_verified_web_mutation = False
        self._failed_web_mutation_events: list[str] = []
        self._last_mutation_seq = -1
        self._last_readback_seq = -1
        self._last_mutation_channel = ""
        self._last_readback_channel = ""
        self.pending_channels: set[str] = set()
        self._mutation_events: list[str] = []
        self._readback_events: list[str] = []
        self._action_seq_records: dict[int, dict[str, Any]] = {}
        self._all_confirmed_mutations: list[str] = []
        self._attempted_mutation_targets: set[str] = set()
        self._confirmed_mutation_targets: set[str] = set()
        self._last_db_state: dict[str, Any] | None = None
        self._coverage_reports: list[str] = []
        self._pending_coverage: dict[str, dict[str, Any]] = {}
        self._expected_schema = extract_expected_json_schema(task_text)
        self._forbid_input_edits = instruction_forbids_input_edits(task_text)
        self._requires_policy_read = instruction_requires_policy_read(task_text)
        self._referenced_policy_paths = _extract_referenced_policy_paths(task_text)
        self._policy_document_read = False
        self._policy_gui_images: list[Any] = []
        self._action_seq = 0
        self._action_history: list[str] = []
        self._files_written: list[str] = []
        self._pinned_reads: list[str] = []
        self._pinned_read_keys: set[str] = set()
        self._policy_extra_chars = 12_000
        self._visual_extra_chars = 8_000
        self._initial_ui_snapshot: str = ""
        self._last_ui_snapshot: str = ""
        self._initial_ui_images: list[Any] = []
        self._last_ui_images: list[Any] = []
        self._last_ui_image_seq = -1

    def note_tool_execution(
        self,
        tool_name: str,
        args: dict[str, Any],
        result_content: str,
        is_error: bool,
        images: list[Any] | None = None,
        gui_view: str | None = None,
    ) -> None:
        status = "ERR" if is_error else "OK"
        arg_preview = json.dumps(args, ensure_ascii=False, default=str)[:180]
        preview_cap = (
            2400
            if tool_name == "python_exec"
            else (1100 if tool_name in ("biz_http", "bash", "verify_artifact", "b2b_orders") else 400)
        )
        flat_out = " ".join(result_content.split())
        if len(flat_out) > preview_cap and tool_name == "python_exec":
            out_preview = flat_out[:1300] + " [...] " + flat_out[-1050:]
        else:
            out_preview = flat_out[:preview_cap]
        entry = f"- [{status}] {tool_name}({arg_preview})"
        if out_preview and tool_name in (
            "python_exec",
            "biz_http",
            "desktop_gui",
            "write_file",
            "verify_artifact",
            "bash",
            "b2b_orders",
        ):
            entry += f" => {out_preview}"
        self._action_history.append(entry)
        if len(self._action_history) > 25:
            self._action_history = self._action_history[-25:]
        if not is_error and tool_name == "write_file":
            p_str = str(args.get("path") or "").strip()
            if p_str and p_str not in self._files_written:
                self._files_written.append(p_str)
            if self.critic_rejections > 0:
                self._post_critic_activity_seq = self._action_seq + 1
        elif not is_error and self.critic_rejections > 0 and tool_name in ("verify_artifact", "python_exec", "biz_http", "desktop_gui"):
            self._post_critic_activity_seq = self._action_seq + 1

        if not is_error and tool_name in (
            "inspect_document", "view_image", "batch_vision_read", "read_file", "doc_ocr", "doc_table", "doc_crop",
            "b2b_orders",
        ):
            read_key = f"{tool_name}({arg_preview})"
            if read_key not in self._pinned_read_keys and len(self._pinned_reads) < 35:
                self._pinned_read_keys.add(read_key)
                # Later clauses often define the comparison baseline and exceptions.
                # Bound the extra context across all documents, including repeated reads.
                text = " ".join(result_content.split())
                is_policy = _POLICY_DOCUMENT_RE.search(arg_preview + " " + text[:600])
                limit = 2600 if tool_name == "b2b_orders" else 1400
                if tool_name in ("batch_vision_read", "view_image", "doc_crop", "doc_ocr"):
                    extra = min(max(0, len(text) - limit), 2_600, self._visual_extra_chars)
                    self._visual_extra_chars -= extra
                    limit += extra
                if is_policy:
                    extra = min(max(0, len(text) - limit), self._policy_extra_chars)
                    self._policy_extra_chars -= extra
                    limit += extra
                read_preview = text[:limit]
                if len(text) > limit:
                    read_preview = text[:limit // 2] + " [ĐÃ LƯỢC PHẦN GIỮA] " + text[-(limit // 2):]
                self._pinned_reads.append(f"- [READ] {read_key}" + (f" => {read_preview}" if read_preview else ""))

        if self._requires_policy_read and not is_error:
            if self._is_policy_read_evidence(tool_name, args, result_content):
                self._policy_document_read = True
            if (
                tool_name == "desktop_gui"
                and args.get("action") == "zoom_region"
                and images
                and len(self._policy_gui_images) < 2
            ):
                self._policy_gui_images.extend(images[: 2 - len(self._policy_gui_images)])

        partial_gui = tool_name == "desktop_gui" and gui_view not in (None, "full")
        if not is_error and not partial_gui and (
            tool_name in ("browser_exec", "biz_http", "desktop_gui", "gui_call")
            or tool_name.startswith("mcp__")
        ):
            if not self._initial_ui_snapshot:
                self._initial_ui_snapshot = result_content[:2500]
            self._last_ui_snapshot = result_content[:2500]

        if not is_error and not partial_gui and images and tool_name in (
            "desktop_gui",
            "view_image",
            "batch_vision_read",
            "inspect_document",
            "browser_exec",
            "gui_call",
        ):
            # A later invoice or PDF preview must not displace a saved UI state.
            if tool_name in ("desktop_gui", "browser_exec", "gui_call") or not self._initial_ui_images:
                self._last_ui_images = list(images[-2:])
            if (
                tool_name in ("desktop_gui", "browser_exec", "gui_call")
                and not self._initial_ui_images
            ):
                self._initial_ui_images = list(images[:2])

        # Structured mutation, read-back, and document-coverage tracking (v0.7.1 + v0.15.8)
        self._action_seq += 1
        mutated = False
        confirmed_mutation = False
        failed_mutation = False
        if not is_error and not partial_gui and images and tool_name == "desktop_gui" and str(args.get("action") or "").lower() != "zoom_region":
            self._last_ui_image_seq = self._action_seq
        if not is_error:
            if tool_name in ("inspect_document", "batch_vision_read") and "[COVERAGE REPORT]" in result_content:
                cov_idx = result_content.find("[COVERAGE REPORT]")
                cov_lines = [ln.strip() for ln in result_content[cov_idx:].splitlines() if ln.strip()]
                cov_snip = cov_lines[:6]
                self._coverage_reports.append(" | ".join(cov_snip))
                json_line = next((ln for ln in cov_lines[1:4] if ln.startswith("{")), "")
                if json_line:
                    try:
                        cov_data = json.loads(json_line)
                        if not isinstance(cov_data, dict):
                            raise ValueError("Coverage report must be a JSON object")
                        self._update_pending_coverage(tool_name, args, cov_data)
                    except (json.JSONDecodeError, TypeError, ValueError) as exc:
                        key = f"coverage_parse_error:{tool_name}:{self._action_seq}"
                        self._pending_coverage[key] = {"decode_errors": [str(exc)]}
                else:
                    key = f"coverage_missing_report:{tool_name}:{self._action_seq}"
                    self._pending_coverage[key] = {"decode_errors": ["Missing coverage JSON"]}

            mutated, readback = self._classify_mutation_readback(tool_name, args, result_content)
            if tool_name == "desktop_gui":
                action = str(args.get("action") or "").lower()
                if partial_gui:
                    readback = False
                elif action == "zoom_region":
                    readback = bool(
                        images
                        and self._last_mutation_channel == "gui"
                        and self._last_ui_image_seq >= self._last_mutation_seq
                    )
                elif images:
                    readback = True

            channel = self._evidence_channel(tool_name)
            if mutated and channel == "web" and _looks_like_failed_web_write(result_content):
                readback = False
                failed_mutation = True
                self._failed_web_mutations += 1
                self._has_verified_web_mutation = False
                self.pending_channels.add("web")
                self._failed_web_mutation_events.append(
                    f"#{self._action_seq} {tool_name}({arg_preview[:90]}) => {out_preview[:140]}"
                )
                self._failed_web_mutation_events = self._failed_web_mutation_events[-8:]
            else:
                if mutated:
                    confirmed_mutation = True
                    self.mutation_count += 1
                    self._last_mutation_seq = self._action_seq
                    self._last_mutation_channel = channel
                    self.pending_channels.add(self._last_mutation_channel)
                    if channel == "web":
                        self._has_verified_web_mutation = True
                    self._mutation_events.append(f"#{self._action_seq} {tool_name}({arg_preview[:90]}) => {out_preview[:140]}")
                    self._mutation_events = self._mutation_events[-12:]
                if readback:
                    self.readback_count += 1
                    self._last_readback_seq = self._action_seq
                    self._last_readback_channel = channel
                    if channel == "web" and self._failed_web_mutations > 0:
                        if self._has_verified_web_mutation:
                            self._failed_web_mutations = 0
                            self.pending_channels.discard("web")
                    else:
                        self.pending_channels.discard(self._last_readback_channel)
                    self._readback_events.append(f"#{self._action_seq} {tool_name}({arg_preview[:90]}) => {out_preview[:140]}")
                    self._readback_events = self._readback_events[-12:]
        elif tool_name in ("python_exec", "bash", "biz_http"):
            mutated, _ = self._classify_mutation_readback(tool_name, args, result_content)
            if mutated:
                failed_mutation = True
            if mutated and _looks_like_failed_web_write(result_content):
                self._failed_web_mutations += 1
                self._has_verified_web_mutation = False
                self.pending_channels.add("web")
                self._failed_web_mutation_events.append(
                    f"#{self._action_seq} {tool_name}({arg_preview[:90]}) => {out_preview[:140]}"
                )
                self._failed_web_mutation_events = self._failed_web_mutation_events[-8:]

        method, url, targets, http_label = _extract_action_metadata(
            tool_name,
            args,
            result_content,
            mutated=mutated,
        )
        if tool_name == "biz_http":
            status_tok = http_label or ("ERR" if (is_error or failed_mutation) else "OK")
            compact_summary = f"#{self._action_seq} {method} {url} -> {status_tok}"
        else:
            t_str = ",".join(sorted(targets)[:10])
            compact_summary = f"#{self._action_seq} {tool_name}({method or status})"
            if t_str:
                compact_summary += f" targets=[{t_str}]"
            if http_label:
                compact_summary += f" -> {http_label}"
            elif out_preview:
                compact_summary += f" => {out_preview[:90]}"

        self._action_seq_records[self._action_seq] = {
            "seq": self._action_seq,
            "tool": tool_name,
            "method": method,
            "url": url,
            "targets": set(targets),
            "mutated": bool(mutated),
            "confirmed": bool(confirmed_mutation),
            "failed": bool(failed_mutation),
            "summary": compact_summary,
        }
        if mutated:
            self._attempted_mutation_targets.update(targets)
        if confirmed_mutation:
            self._confirmed_mutation_targets.update(targets)
            self._all_confirmed_mutations.append(compact_summary)
            if len(self._all_confirmed_mutations) > 80:
                self._all_confirmed_mutations = self._all_confirmed_mutations[-80:]

    def _update_pending_coverage(self, tool_name: str, args: dict[str, Any], cov_data: dict[str, Any]) -> None:
        """Track unread PDF pages, truncated batch items, and decode errors deterministically."""
        if tool_name == "inspect_document":
            path_key = str(args.get("path") or "").strip()
            if not path_key:
                return
            unread = list(cov_data.get("pages_unread") or [])
            read_now = set(cov_data.get("pages_read") or [])
            decode_errs = list(cov_data.get("decode_errors") or [])
            existing = self._pending_coverage.get(path_key)
            if existing and existing.get("pages_unread"):
                rem = [p for p in existing["pages_unread"] if p not in read_now]
                if not rem and not decode_errs:
                    self._pending_coverage.pop(path_key, None)
                    return
                # The new slice excludes earlier pages. Do not mark them unread again.
                unread = rem
            if unread or decode_errs:
                self._pending_coverage[path_key] = {
                    "pages_unread": unread,
                    "decode_errors": decode_errs,
                }
            else:
                self._pending_coverage.pop(path_key, None)
        elif tool_name == "batch_vision_read":
            paths = [str(p) for p in (args.get("paths") or [])]
            trunc = list(cov_data.get("truncated_items") or [])
            decode_errs = list(cov_data.get("decode_errors") or [])
            missing = list(cov_data.get("missing") or [])
            read_paths = {str(p) for p in (cov_data.get("items_read_paths") or [])}
            page_reads: dict[str, set[int]] = {}
            for label in read_paths:
                match = re.fullmatch(r"(.+)#page(\d+)", label)
                if match:
                    page_reads.setdefault(match.group(1), set()).add(int(match.group(2)))

            for p in paths:
                self._pending_coverage.pop(p, None)
            for pending_path, pending in list(self._pending_coverage.items()):
                if pending_path in read_paths:
                    self._pending_coverage.pop(pending_path, None)
                    continue
                pages_read = page_reads.get(pending_path)
                if pages_read and pending.get("pages_unread"):
                    pending["pages_unread"] = [p for p in pending["pages_unread"] if p not in pages_read]
                    if not pending["pages_unread"] and not pending.get("decode_errors"):
                        self._pending_coverage.pop(pending_path, None)
            for info in cov_data.get("pdf_pages_info") or []:
                path = str(info.get("path") or "")
                unread = [int(p) for p in (info.get("unread_pages") or [])]
                read_pages = page_reads.get(path, set())
                unread = [p for p in unread if p not in read_pages]
                if unread:
                    pending = self._pending_coverage.setdefault(path, {})
                    pending["pages_unread"] = unread
                elif path:
                    pending = self._pending_coverage.get(path)
                    if pending:
                        pending.pop("pages_unread", None)
                        if not pending.get("truncated_items") and not pending.get("decode_errors"):
                            self._pending_coverage.pop(path, None)
            for item in missing:
                if isinstance(item, dict):
                    path = str(item.get("path") or "batch")
                    reason = item.get("reason", "missing")
                else:
                    path = "batch"
                    reason = str(item)
                if _is_non_visual_unsupported_ext(reason):
                    continue
                self._pending_coverage[path] = {
                    "missing": reason,
                }
            for item in trunc:
                path = str(item)
                if "#pages" not in path:
                    self._pending_coverage[path] = {"truncated_items": [path]}
            for error in decode_errs:
                path, _, detail = str(error).partition(":")
                self._pending_coverage.setdefault(path or "batch", {}).setdefault("decode_errors", []).append(
                    detail or str(error)
                )

    def _is_policy_read_evidence(self, tool_name: str, args: dict[str, Any], result_content: str) -> bool:
        """Return True when a full-read tool actually read a policy document or policy URL."""
        if tool_name in _POLICY_PREVIEW_ONLY_TOOLS:
            return False

        def matches_target(text: str) -> bool:
            if _POLICY_DOCUMENT_RE.search(text):
                return True
            return any(path in text for path in self._referenced_policy_paths)

        snippet = result_content[:3000]
        if tool_name in _POLICY_DIRECT_READ_TOOLS:
            read_args = json.dumps(args, ensure_ascii=False, default=str)
            return matches_target(f"{read_args}\n{snippet}")
        if tool_name == "python_exec":
            code = str(args.get("code") or "")
            if not _PYTHON_POLICY_READ_RE.search(code):
                return False
            return matches_target(f"{code}\n{snippet}")
        if tool_name == "bash":
            cmd = str(args.get("command") or "")
            if not _BASH_POLICY_READ_RE.search(cmd):
                return False
            return matches_target(f"{cmd}\n{snippet}")
        return False

    def pending_evidence_issues(
        self,
        *,
        include_unread: bool = True,
        allow_unscoped_gui_fail_open: bool = False,
    ) -> list[str]:
        issues: list[str] = []
        if self._action_ledger is not None:
            chk = self._action_ledger.reconcile()
            if chk.status == "mismatch":
                issues.append(
                    f"[VALUE_MISMATCH] Sổ hành động phát hiện mâu thuẫn/ngoài phạm vi: "
                    f"extra={chk.extra_ids[:8]}, mismatches={chk.mismatches[:4]}. {chk.safe_next_action}"
                )
            elif chk.status == "readback_required" and chk.missing_ids:
                issues.append(
                    f"[READBACK_REQUIRED] Còn khóa đã gửi nhưng chưa đọc lại xác nhận trạng thái thực tế: "
                    f"{chk.missing_ids[:10]}. {chk.safe_next_action}"
                )
        if self._gui_record_issue and (defect := self._gui_record_issue()):
            ledger_obj = getattr(self._gui_record_issue, "__self__", None)
            is_unscoped_gui = (
                (ledger_obj is not None and not getattr(ledger_obj, "scope", None))
                or (ledger_obj is None and "Chưa lập danh sách mã" in defect)
            )
            if not (allow_unscoped_gui_fail_open and is_unscoped_gui):
                issues.append(defect)
        if self._requires_policy_read and not self._policy_document_read and not self._policy_gui_images:
            issues.append("Task yêu cầu căn cứ quy chế/quy trình nhưng chưa ghi nhận lần đọc tài liệu đó.")
        if self._failed_web_mutations > 0:
            issues.append(
                f"Phát hiện {self._failed_web_mutations} lần thử ghi dữ liệu Web thất bại do lỗi HTTP (ví dụ 404/405/500/501) "
                "và CHƯA có lần ghi 2xx thành công kèm đọc lại xác nhận sau đó. "
                "Hãy kiểm tra đúng endpoint và phương thức HTTP thực tế (từ form/JS bundle), thực thi cập nhật thành công (HTTP 2xx), "
                "và đọc lại (GET) đúng mã bản ghi cùng các trường đã thay đổi (VD: SKU + price/cost/status) trước khi hoàn tất `answer.json`."
            )
        remaining_pending = self.pending_channels - ({"web"} if self._failed_web_mutations > 0 else set())
        if self.mutation_count > 0 and remaining_pending:
            issues.append(
                f"Đã thực hiện {self.mutation_count} thao tác ghi/GUI nhưng CHƯA có bước đọc lại trạng thái. "
                + self.readback_hint()
            )
        for src, info in self._pending_coverage.items():
            if info.get("decode_errors"):
                issues.append(f"Lỗi đọc/decode Vision tại `{src}`: {info['decode_errors']}")
            elif info.get("missing") and not _is_non_visual_unsupported_ext(info.get("missing")):
                issues.append(f"Không đọc được mục `{src}`: {info['missing']}")
            elif include_unread and info.get("pages_unread"):
                issues.append(f"Tài liệu `{src}` vẫn còn trang chưa đọc: {info['pages_unread']}")
            elif include_unread and info.get("truncated_items"):
                issues.append(f"Lô `{src}` vẫn còn mục bị cắt do giới hạn: {info['truncated_items'][:8]}")
        return issues

    @property
    def post_mutation_readback_verified(self) -> bool:
        return not self.pending_channels and self._failed_web_mutations == 0

    def readback_hint(self) -> str:
        hints = []
        if "web" in self.pending_channels:
            hints.append("Dùng biz_http GET riêng để đọc lại đúng bản ghi đã cập nhật và đối chiếu các trường thay đổi.")
        if "gui" in self.pending_channels:
            hints.append("Dùng desktop_gui(action='screenshot', observation='full') đối chiếu trạng thái đã lưu trước khi kết thúc.")
        return " ".join(hints)

    @staticmethod
    def _evidence_channel(tool_name: str) -> str:
        if tool_name in {"biz_http", "python_exec", "bash", "b2b_orders"}:
            return "web"
        if tool_name == "desktop_gui":
            return "gui"
        return ""

    @staticmethod
    def _classify_mutation_readback(tool_name: str, args: dict[str, Any], result_content: str) -> tuple[bool, bool]:
        """Return (is_mutation, is_readback) for structured Critic verification."""
        if tool_name == "biz_http":
            method = str(args.get("method") or "GET").upper()
            is_mut = method in ("POST", "PUT", "PATCH", "DELETE")
            is_rb = method == "GET"
            return is_mut, is_rb
        if tool_name == "b2b_orders":
            act = str(args.get("action") or "").lower()
            if act == "commit":
                return True, True
            return False, act == "sources"
        if tool_name == "python_exec":
            return TwoStageVerifier._classify_python_http(str(args.get("code") or ""), result_content)
        if tool_name == "bash":
            cmd = str(args.get("command") or "")
            if "python" in cmd and re.search(r"\b(?:urllib|urlopen|requests|httpx|http\.client)\b", cmd):
                heredoc = re.search(r"<<-?\s*['\"]?([A-Za-z0-9_]+)['\"]?\s*\n(.*?)\n\1\b", cmd, flags=re.DOTALL)
                if heredoc:
                    return TwoStageVerifier._classify_python_http(heredoc.group(2), result_content)
                inline_c = re.search(r"""python3?\s+(?:-\S+\s+)*-c\s+(['"])(.*)\1\s*$""", cmd.strip(), flags=re.DOTALL)
                if inline_c:
                    return TwoStageVerifier._classify_python_http(inline_c.group(2), result_content)
                write_matches = list(
                    re.finditer(
                        r"(?:method\s*=\s*['\"](?:POST|PUT|PATCH|DELETE)['\"]|\.(?:post|put|patch|delete)\s*\(|data\s*=\s*(?!None\b)\S|['\"](?:POST|PUT|PATCH|DELETE)['\"])",
                        cmd,
                    )
                )
                read_matches = list(
                    re.finditer(
                        r"(?:method\s*=\s*['\"]GET['\"]|\.(?:get|head)\s*\(|urlopen\s*\([^,)]+\)|['\"]GET['\"])",
                        cmd,
                    )
                )
                if write_matches:
                    last_write = max(m.end() for m in write_matches)
                    return True, any(m.start() >= last_write for m in read_matches)
                return False, bool(read_matches)
            if "curl " in cmd or cmd.startswith("curl "):
                curl_mut_re = re.compile(
                    r"(?:-[A-Za-z]*X\s*(?:POST|PUT|PATCH|DELETE)|--request\s+(?:POST|PUT|PATCH|DELETE)|\s-d(?:\s|=)|--data(?:-[a-z]+)?(?:\s|=)|\s-F(?:\s|=)|--form(?:\s|=))"
                )
                segments = [seg.strip() for seg in re.split(r"&&|\|\||;|\n", cmd) if re.search(r"(?:^|\s)curl\s+", seg)]
                if len(segments) > 1:
                    mut_idxs = [i for i, seg in enumerate(segments) if curl_mut_re.search(seg)]
                    read_idxs = [i for i, seg in enumerate(segments) if not curl_mut_re.search(seg)]
                    if not mut_idxs:
                        return False, bool(read_idxs)
                    return True, any(r > max(mut_idxs) for r in read_idxs)
                is_mut = bool(curl_mut_re.search(cmd))
                is_rb = not is_mut
                return is_mut, is_rb
            return False, False
        if tool_name == "desktop_gui":
            act = str(args.get("action") or "").lower()
            mutating_actions = {"click", "double_click", "type", "key", "drag"}
            if act == "batch":
                sub_actions = args.get("actions") or []
                is_mut = any(
                    str(item.get("action") or item.get("type") or "").lower() in mutating_actions
                    for item in sub_actions
                    if isinstance(item, dict)
                )
            else:
                is_mut = act in mutating_actions
            is_rb = act in ("screenshot", "zoom_region")
            return is_mut, is_rb
        return False, False

    @staticmethod
    def _classify_python_http(code: str, result_content: str = "") -> tuple[bool, bool]:
        """Classify urllib/requests/httpx/http.client calls in source order, including dynamic helpers."""
        try:
            tree = ast.parse(code)
        except SyntaxError:
            if re.search(r"\b(?:urlopen|requests|httpx)\b", code):
                return True, False
            return False, False

        mutating_methods = {"POST", "PUT", "PATCH", "DELETE"}
        read_methods = {"GET", "HEAD", "OPTIONS"}
        http_clients = {
            "requests", "session", "sess", "client", "http", "httpx", "s",
            "api", "conn", "http_client", "web", "erp", "shop", "mail", "urllib3", "pool",
        }

        def call_name(call: ast.Call) -> str:
            if isinstance(call.func, ast.Name):
                return call.func.id
            if isinstance(call.func, ast.Attribute):
                return call.func.attr
            return ""

        def receiver_name(call: ast.Call) -> str:
            if not isinstance(call.func, ast.Attribute):
                return ""
            val = call.func.value
            if isinstance(val, ast.Name):
                return val.id
            if isinstance(val, ast.Attribute):
                return val.attr
            if isinstance(val, ast.Call):
                return call_name(val)
            return ""

        def is_http_client(recv: str) -> bool:
            low = recv.lower()
            return low in http_clients or low.endswith(("session", "client", "conn", "http"))

        def resolve_method_str(node: ast.AST | None, str_vars: dict[str, str]) -> str | None:
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                return node.value.upper()
            if isinstance(node, ast.Name) and node.id in str_vars:
                return str_vars[node.id]
            return None

        def is_none_expr(node: ast.AST | None, none_vars: set[str]) -> bool:
            if node is None:
                return True
            if isinstance(node, ast.Constant) and node.value is None:
                return True
            return isinstance(node, ast.Name) and node.id in none_vars

        def method_action(method: str | None) -> str | None:
            if method in mutating_methods:
                return "mutation"
            if method in read_methods:
                return "readback"
            return None

        def request_action(call: ast.Call, str_vars: dict[str, str], none_vars: set[str]) -> str:
            method_node = next((kw.value for kw in call.keywords if kw.arg == "method"), None)
            method = resolve_method_str(method_node, str_vars)
            if (act := method_action(method)) is not None:
                return act
            data_node = next((kw.value for kw in call.keywords if kw.arg == "data"), None)
            if data_node is None and len(call.args) >= 2:
                data_node = call.args[1]
            if data_node is not None and not is_none_expr(data_node, none_vars):
                return "mutation"
            if method_node is not None and method is None:
                return "dynamic"
            return "readback"

        def bind_call_args(fn: ast.FunctionDef | ast.AsyncFunctionDef, call: ast.Call) -> dict[str, ast.AST | None]:
            pos_params = [a.arg for a in fn.args.posonlyargs + fn.args.args]
            kw_params = [a.arg for a in fn.args.kwonlyargs]
            bound: dict[str, ast.AST | None] = {}
            pad = len(pos_params) - len(fn.args.defaults)
            for idx, default in enumerate(fn.args.defaults):
                bound[pos_params[pad + idx]] = default
            for param, default in zip(kw_params, fn.args.kw_defaults, strict=False):
                if default is not None:
                    bound[param] = default
            for idx, arg in enumerate(call.args):
                if idx < len(pos_params):
                    bound[pos_params[idx]] = arg
            for kw in call.keywords:
                if kw.arg is not None:
                    bound[kw.arg] = kw.value
            return bound

        def referenced_params(node: ast.AST | None, params: set[str], local_deps: dict[str, set[str]]) -> set[str]:
            if node is None:
                return set()
            deps: set[str] = set()
            for child in ast.walk(node):
                if isinstance(child, ast.Name):
                    if child.id in params:
                        deps.add(child.id)
                    elif child.id in local_deps:
                        deps.update(local_deps[child.id])
            return deps

        functions = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]

        def lines_of(node: ast.AST) -> set[int]:
            return {child.lineno for child in ast.walk(node) if hasattr(child, "lineno")}

        function_lines = set().union(*(lines_of(fn) for fn in functions)) if functions else set()

        # Pass 1: Identify dynamic HTTP wrappers (`def req(method, url, data=None)`) and Request builders
        dynamic_wrappers: dict[str, tuple[ast.FunctionDef | ast.AsyncFunctionDef, str | None, str | None]] = {}
        request_builders: dict[str, tuple[ast.FunctionDef | ast.AsyncFunctionDef, str | None, str | None]] = {}

        for fn in functions:
            params = {a.arg for a in fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs}
            local_deps: dict[str, set[str]] = {}
            for node in sorted(ast.walk(fn), key=lambda n: (getattr(n, "lineno", 0), getattr(n, "col_offset", 0))):
                if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                    deps = referenced_params(node.value, params, local_deps)
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for target in targets:
                        if isinstance(target, ast.Name):
                            local_deps[target.id] = deps

            method_param: str | None = None
            data_param: str | None = None
            has_http_exec = False
            has_fixed_mutation = False
            has_request_ctor = False

            for node in ast.walk(fn):
                if not isinstance(node, ast.Call):
                    continue
                name = call_name(node)
                recv = receiver_name(node)
                if name == "Request":
                    has_request_ctor = True
                    m_node = next((kw.value for kw in node.keywords if kw.arg == "method"), None)
                    m_deps = referenced_params(m_node, params, local_deps)
                    if len(m_deps) == 1:
                        method_param = next(iter(m_deps))
                    d_node = next((kw.value for kw in node.keywords if kw.arg == "data"), None)
                    if d_node is None and len(node.args) >= 2:
                        d_node = node.args[1]
                    d_deps = referenced_params(d_node, params, local_deps)
                    if len(d_deps) == 1:
                        data_param = next(iter(d_deps))
                elif name == "urlopen" or (name == "open" and recv.lower() in {"opener", "op", "http", "client", "browser"}):
                    has_http_exec = True
                    d_node = next((kw.value for kw in node.keywords if kw.arg == "data"), None)
                    if d_node is None and len(node.args) >= 2:
                        d_node = node.args[1]
                    d_deps = referenced_params(d_node, params, local_deps)
                    if len(d_deps) == 1:
                        data_param = next(iter(d_deps))
                elif name == "request" and is_http_client(recv):
                    has_http_exec = True
                    m_node = next((kw.value for kw in node.keywords if kw.arg == "method"), None)
                    if m_node is None and node.args:
                        m_node = node.args[0]
                    m_deps = referenced_params(m_node, params, local_deps)
                    if len(m_deps) == 1:
                        method_param = next(iter(m_deps))
                    d_node = next((kw.value for kw in node.keywords if kw.arg in {"data", "json", "body"}), None)
                    d_deps = referenced_params(d_node, params, local_deps)
                    if len(d_deps) == 1:
                        data_param = next(iter(d_deps))
                elif name in {"post", "put", "patch", "delete"} and is_http_client(recv):
                    has_http_exec = True
                    has_fixed_mutation = True

            if (method_param or data_param) and not has_fixed_mutation:
                if has_http_exec:
                    dynamic_wrappers[fn.name] = (fn, method_param, data_param)
                elif has_request_ctor:
                    request_builders[fn.name] = (fn, method_param, data_param)

        def eval_dynamic_call(
            spec: tuple[ast.FunctionDef | ast.AsyncFunctionDef, str | None, str | None],
            call: ast.Call,
            str_vars: dict[str, str],
            none_vars: set[str],
        ) -> str:
            fn, method_param, data_param = spec
            bound = bind_call_args(fn, call)
            if method_param is not None and method_param in bound:
                m_node = bound[method_param]
                if not is_none_expr(m_node, none_vars):
                    method = resolve_method_str(m_node, str_vars)
                    if (act := method_action(method)) is not None:
                        return act
                    if data_param is None:
                        return "dynamic"
            if data_param is not None:
                d_node = bound.get(data_param)
                return "readback" if is_none_expr(d_node, none_vars) else "mutation"
            return "readback"

        def direct_call_action(
            call: ast.Call,
            req_methods: dict[str, str],
            str_vars: dict[str, str],
            none_vars: set[str],
        ) -> str | None:
            name = call_name(call)
            recv = receiver_name(call)
            if name in {"post", "put", "patch", "delete"} and is_http_client(recv):
                return "mutation"
            if name in {"get", "head", "options"} and is_http_client(recv):
                return "readback"
            if name == "request" and is_http_client(recv):
                m_node = next((kw.value for kw in call.keywords if kw.arg == "method"), None)
                if m_node is None and call.args:
                    m_node = call.args[0]
                if (act := method_action(resolve_method_str(m_node, str_vars))) is not None:
                    return act
                d_node = next((kw.value for kw in call.keywords if kw.arg in {"data", "json", "body"}), None)
                if d_node is not None and not is_none_expr(d_node, none_vars):
                    return "mutation"
                return "dynamic"
            if name == "urlopen" or (name == "open" and recv.lower() in {"opener", "op", "http", "client", "browser"}):
                if not call.args:
                    return "unknown"
                arg = call.args[0]
                if isinstance(arg, ast.Name):
                    return req_methods.get(arg.id, "readback")
                if isinstance(arg, ast.Call):
                    arg_name = call_name(arg)
                    if arg_name == "Request":
                        return request_action(arg, str_vars, none_vars)
                    if arg_name in request_builders:
                        return eval_dynamic_call(request_builders[arg_name], arg, str_vars, none_vars)
                data_kw = next((kw.value for kw in call.keywords if kw.arg == "data"), None)
                if data_kw is not None and not is_none_expr(data_kw, none_vars):
                    return "mutation"
                if len(call.args) > 1 and not is_none_expr(call.args[1], none_vars):
                    return "mutation"
                return "readback"
            return None

        def collect_scope_events(
            nodes: list[ast.AST],
            helper_actions: dict[str, list[str]],
        ) -> list[tuple[tuple[int, int, int], str]]:
            req_methods: dict[str, str] = {}
            str_vars: dict[str, str] = {}
            none_vars: set[str] = set()
            scope_events: list[tuple[tuple[int, int, int], str]] = []
            ordered = sorted(nodes, key=lambda n: (getattr(n, "lineno", 0), getattr(n, "col_offset", 0)))
            for node in ordered:
                if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    val = node.value
                    for target in targets:
                        if not isinstance(target, ast.Name):
                            continue
                        if isinstance(val, ast.Call):
                            cname = call_name(val)
                            if cname == "Request":
                                req_methods[target.id] = request_action(val, str_vars, none_vars)
                            elif cname in request_builders:
                                req_methods[target.id] = eval_dynamic_call(
                                    request_builders[cname], val, str_vars, none_vars
                                )
                        elif isinstance(val, ast.Constant) and isinstance(val.value, str):
                            str_vars[target.id] = val.value.upper()
                            none_vars.discard(target.id)
                        elif isinstance(val, ast.Constant) and val.value is None:
                            none_vars.add(target.id)
                            str_vars.pop(target.id, None)
                        else:
                            none_vars.discard(target.id)
                            str_vars.pop(target.id, None)
                    continue
                if not isinstance(node, ast.Call):
                    continue
                pos = (getattr(node, "lineno", 0), getattr(node, "col_offset", 0))
                if isinstance(node.func, ast.Name):
                    fname = node.func.id
                    if fname in dynamic_wrappers:
                        act = eval_dynamic_call(dynamic_wrappers[fname], node, str_vars, none_vars)
                        scope_events.append(((*pos, 0), act))
                        continue
                    if fname in helper_actions:
                        for sub_idx, act in enumerate(helper_actions[fname]):
                            scope_events.append(((*pos, sub_idx), act))
                        continue
                act = direct_call_action(node, req_methods, str_vars, none_vars)
                if act in {"mutation", "readback", "unknown", "dynamic"}:
                    scope_events.append(((*pos, 0), act))
            return scope_events

        # Pass 2: Resolve concrete helper functions (2 rounds for nested calls like `main()` -> `post_all()`)
        helper_actions: dict[str, list[str]] = {}
        for _ in range(2):
            for fn in functions:
                if fn.name in dynamic_wrappers or fn.name in request_builders:
                    continue
                fn_nodes = [n for n in ast.walk(fn) if n is not fn]
                fn_events = collect_scope_events(fn_nodes, helper_actions)
                if fn_events:
                    helper_actions[fn.name] = [act for _, act in fn_events]

        top_nodes = [
            n
            for n in ast.walk(tree)
            if isinstance(n, (ast.Assign, ast.AnnAssign, ast.Call)) and getattr(n, "lineno", 0) not in function_lines
        ]
        events = collect_scope_events(top_nodes, helper_actions)

        mutations = [pos for pos, action in events if action in {"mutation", "unknown"}]
        reads = [pos for pos, action in events if action == "readback"]
        dynamics = [pos for pos, action in events if action == "dynamic"]

        if not mutations:
            if reads:
                return False, True
            if dynamics:
                has_mut_lit = bool(re.search(r"['\"](?:POST|PUT|PATCH|DELETE)['\"]", code))
                has_get_lit = bool(re.search(r"['\"]GET['\"]", code))
                if has_mut_lit:
                    return True, bool(has_get_lit and _READBACK_OUTPUT_RE.search(result_content))
                if has_get_lit:
                    return False, True
                return True, False
            if not events and re.search(r"\b(?:urlopen|requests|httpx)\b", code):
                return True, False
            return False, False

        last_mut = max(mutations)
        if any(pos > last_mut for pos in reads):
            return True, True
        if (
            any(pos > last_mut for pos in dynamics)
            and re.search(r"['\"]GET['\"]", code)
            and _READBACK_OUTPUT_RE.search(result_content)
        ):
            return True, True
        return True, False

    def _discover_candidate_files(self) -> tuple[list[Path], list[Path]]:
        """Return (explicit_expected_files, discovered_output_files)."""
        explicit: list[Path] = []
        seen: set[Path] = set()

        # 1. From TaskContract deliverables (only file-like entries, skip prose like "Web form submitted")
        for item in self._contract.deliverables:
            cleaned = item.strip().strip("`'\"")
            if "/" in cleaned or "." in Path(cleaned).name:
                if " " not in cleaned or Path(cleaned).suffix:
                    p = self._resolve_candidate(cleaned)
                    if p not in seen:
                        seen.add(p)
                        explicit.append(p)

        # 2. From regex over the original Vietnamese task prompt (respecting negations)
        negated_spans = [(m.start(), m.end()) for m in _NEGATED_OUTPUT_RE.finditer(self._task_text)]
        for match_obj in _OUTPUT_PATH_RE.finditer(self._task_text):
            if any(s <= match_obj.start() <= e for s, e in negated_spans):
                continue
            p = self._resolve_candidate(match_obj.group(0))
            if p not in seen:
                seen.add(p)
                explicit.append(p)

        # 3. All files currently sitting inside /app/output or <cwd>/output
        discovered: list[Path] = []
        for out_dir in self._candidate_output_dirs():
            if out_dir.exists() and out_dir.is_dir():
                for f in sorted(out_dir.rglob("*")):
                    if f.is_file() and f not in seen:
                        seen.add(f)
                        discovered.append(f)

        return explicit, discovered

    def _candidate_output_dirs(self) -> list[Path]:
        dirs = [self._cwd / "output"]
        app_out = Path("/app/output")
        if app_out.exists() and app_out.resolve() != (self._cwd / "output").resolve():
            dirs.insert(0, app_out)
        return dirs

    def _resolve_candidate(self, raw: str) -> Path:
        # Map `/app/output/foo.json` gracefully to `<cwd>/output/foo.json` when running local eval outside `/app`
        if raw.startswith("/app/") and not Path("/app").exists():
            rel = raw.removeprefix("/app/")
            return (self._cwd / rel).resolve()
        p = Path(raw)
        return p.resolve() if p.is_absolute() else (self._cwd / p).resolve()

    def _fact_check_critic_defects(self, defects: list[str]) -> tuple[list[str], list[str]]:
        """Fact-check each Critic defect independently against action logs and closed-world DB state.

        Returns `(contradicted_notes, uncontradicted_defects)`.
        Never contradicts on absence when `db_state` is missing or `complete is False`.
        """
        contradicted_notes: list[str] = []
        uncontradicted_defects: list[str] = []
        db_complete = isinstance(self._last_db_state, dict) and self._last_db_state.get("complete") is True
        db_net_keys = (
            {str(k) for k in (self._last_db_state.get("net_changed_keys") or [])}
            if db_complete and isinstance(self._last_db_state, dict)
            else set()
        )

        for defect in defects:
            mentioned_ids = _extract_entity_ids(defect)
            seq_refs = [int(m.group(1)) for m in _ACTION_SEQ_REF_RE.finditer(defect)]
            contradicted_reason = ""

            # Rule 1: `#N` cited alongside an entity ID that `#N` did NOT actually target.
            if seq_refs and mentioned_ids:
                for seq_id in seq_refs:
                    rec = self._action_seq_records.get(seq_id)
                    if not rec:
                        continue
                    rec_targets: set[str] = set(rec.get("targets") or set())
                    if not rec_targets:
                        continue
                    mismatched = [eid for eid in mentioned_ids if eid not in rec_targets]
                    if not mismatched:
                        continue
                    # Trigger if none of the cited IDs match `#N`, or if the defect positively alleges
                    # a mutation on a mismatched ID that isn't in `#N`'s targets.
                    if not (set(mentioned_ids) & rec_targets) or _PERFORMED_MUTATION_CLAIM_RE.search(defect):
                        contradicted_reason = (
                            f"Cáo buộc `{defect}` sai mã hành động: Hành động #{seq_id} thực tế là "
                            f"{rec['summary']} (mục tiêu thực tế: {', '.join(sorted(rec_targets))}), "
                            f"KHÔNG phải {', '.join(mismatched)}."
                        )
                        break

            # Rule 2: Alleged performed mutation on an entity ID under closed-world DB (`complete=True`),
            # where the ID is absent from DB net changes AND all attempted/confirmed mutation targets.
            if not contradicted_reason and db_complete and mentioned_ids and _PERFORMED_MUTATION_CLAIM_RE.search(defect):
                untouched = [
                    eid
                    for eid in mentioned_ids
                    if eid not in db_net_keys
                    and eid not in self._attempted_mutation_targets
                    and eid not in self._confirmed_mutation_targets
                ]
                if untouched:
                    contradicted_reason = (
                        f"Cáo buộc `{defect}` mâu thuẫn với tập khóa đóng kín DB (`complete=True`): "
                        f"các mã {', '.join(untouched)} KHÔNG nằm trong `net_changed_keys` của `/out/db_diff.jsonl` "
                        "và KHÔNG xuất hiện trong bất kỳ thao tác ghi nào đã thử hoặc đã xác nhận."
                    )

            if contradicted_reason:
                contradicted_notes.append(contradicted_reason)
            else:
                uncontradicted_defects.append(defect)

        return contradicted_notes, uncontradicted_defects

    async def maybe_restore_verified_snapshot(self) -> dict[str, Any] | None:
        """Conditionally invoke remote snapshot restorer if configured."""
        if self._remote_snapshot_restorer is None:
            return None
        return await self._remote_snapshot_restorer()

    async def verify_before_finish(
        self,
        *,
        in_wrapup: bool = False,
        current_turn: int = 1,
        deadline_monotonic: float | None = None,
    ) -> VerificationOutcome:
        """Execute Stage A (deterministic) then Stage B (Independent Critic) before letting loop exit."""
        # --- STAGE A: 0-token Deterministic Audit ---
        audits: list[ArtifactAuditResult] = []
        stage_a_issues: list[str] = []
        remote_evidence_blocks: list[str] = []

        if self._remote_stage_a_checker is not None:
            try:
                remote_res = await self._remote_stage_a_checker()
                if isinstance(remote_res, dict):
                    raw_issues = remote_res.get("issues")
                    raw_evidence_blocks = remote_res.get("evidence_blocks")
                    if not isinstance(raw_issues, list) or not isinstance(raw_evidence_blocks, list):
                        raise ValueError("Remote Stage-A checker returned an invalid payload shape")
                    if any(not isinstance(item, str) for item in raw_issues + raw_evidence_blocks):
                        raise ValueError("Remote Stage-A checker fields must contain strings")
                    stage_a_issues = list(raw_issues)
                    remote_evidence_blocks = list(raw_evidence_blocks)
                    if "db_state" in remote_res:
                        db_st = remote_res.get("db_state")
                        self._last_db_state = dict(db_st) if isinstance(db_st, dict) else None
                elif isinstance(remote_res, list) and all(isinstance(item, str) for item in remote_res):
                    stage_a_issues = list(remote_res)
                else:
                    raise ValueError("Remote Stage-A checker returned an unsupported payload")
            except Exception as exc:
                issue = f"Remote Stage-A checker failed; result is unverified: {type(exc).__name__}: {exc}"
                logger.error("%s", issue)
                stage_a_issues = [issue]
        else:
            explicit_files, extra_output_files = self._discover_candidate_files()
            all_files = [*explicit_files, *extra_output_files]
            audits = [audit_artifact_file(p) for p in all_files]

            _, mentions_output_dir = instruction_requires_output(self._task_text)
            if not mentions_output_dir and "output/" in self._task_text.lower():
                mentions_output_dir = "/app/output" not in self._task_text.lower()
            if mentions_output_dir and not all_files and self.stage_a_failures < 2:
                stage_a_issues.append("Thư mục đầu ra (`output` / `/app/output`) hiện đang TRỐNG — chưa có tệp nào được tạo.")

            for p, aud in zip(all_files, audits, strict=False):
                if p in explicit_files and not aud.exists:
                    stage_a_issues.append(f"Thiếu tệp đầu ra bắt buộc theo yêu cầu đề bài: `{p}`")
                elif aud.exists and not aud.valid:
                    for iss in aud.issues:
                        stage_a_issues.append(f"`{p.name}`: {iss}")
                elif aud.exists and aud.valid and p.suffix.lower() == ".json" and self._expected_schema:
                    try:
                        parsed_json = json.loads(p.read_text(encoding="utf-8"))
                        for s_iss in validate_json_schema_types(parsed_json, self._expected_schema):
                            stage_a_issues.append(f"`{p.name}`: {s_iss}")
                    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                        stage_a_issues.append(f"`{p.name}`: không thể xác minh schema JSON: {exc}")

        # Deterministic Read-back & Document Coverage Gates (Stage A, 0 LLM tokens)
        # Never deadlock Stage A by demanding unread pages when wrap-up has locked all reading tools.
        # Similarly, fail open on an unscoped optional/heuristic GuiLedger when output & readback are valid
        # during wrap-up or after an initial Stage A nudge (while ALWAYS enforcing tracked rows).
        allow_unscoped_gui_fail_open = (
            not stage_a_issues
            and (in_wrapup or self.stage_a_failures > 0)
            and self.post_mutation_readback_verified
        )
        stage_a_issues.extend(
            self.pending_evidence_issues(
                include_unread=(self.stage_a_failures == 0 and not in_wrapup),
                allow_unscoped_gui_fail_open=allow_unscoped_gui_fail_open,
            )
        )

        rem_sec = (deadline_monotonic - time.monotonic()) if deadline_monotonic is not None else None
        if stage_a_issues:
            # Separate pure missing-readback evidence from actual data contradictions so the agent
            # NEVER blindly resends writes/vouchers/emails when only read-back evidence is missing!
            missing_only = all(
                any(
                    marker in iss
                    for marker in (
                        "thiếu GET trước ghi hoặc GET đọc lại",
                        "chưa có bước đọc lại",
                        "chưa đọc lại",
                        "trạng thái chưa rõ",
                        "Chưa lập danh sách",
                        "Còn mã chưa đối chiếu",
                    )
                )
                for iss in stage_a_issues
            )
            if self.stage_a_failures < 2 and (rem_sec is None or rem_sec >= 25.0):
                self.stage_a_failures += 1
                bullet_list = "\n".join(f"  - {x}" for x in stage_a_issues)
                if missing_only:
                    action_guidance = (
                        "CHỈ thực hiện đọc lại (`GET` / chụp toàn cảnh mới / kiểm tra outbox) để xác nhận trạng thái thực tế "
                        "của các mục trên rồi gọi `verify_artifact`. TUYỆT ĐỐI KHÔNG gửi lại lệnh ghi/tạo phiếu/gửi thư khi chưa xác nhận!"
                    )
                else:
                    action_guidance = (
                        "Hãy sửa dứt điểm các mâu thuẫn/thiếu sót trên (đọc lại sau ghi bằng GET/screenshot, "
                        "không tạo phiếu hay gửi thư trùng, đúng schema JSON), chạy `verify_artifact` rồi mới kết thúc."
                    )
                return VerificationOutcome(
                    passed=False,
                    stage="stage_a",
                    verification_status="missing_evidence" if missing_only else "failed",
                    should_retry=True,
                    defects=stage_a_issues,
                    feedback_prompt=(
                        "[KIỂM CHỨNG XÁC ĐỊNH THẤT BẠI (STAGE A DETERMINISTIC GATE)]\n"
                        "Phát hiện các thiếu sót/lỗi trực tiếp bằng mã kiểm tra:\n"
                        f"{bullet_list}\n"
                        f"{action_guidance}"
                    ),
                )
            return VerificationOutcome(
                passed=False,
                stage="stage_a_exhausted",
                verification_status="missing_evidence",
                defects=stage_a_issues,
            )

        # --- STAGE B: Independent Stateless Cross-Model Critic ---
        too_late_for_critic = (rem_sec < 30.0) if rem_sec is not None else in_wrapup
        if (
            not self._enable_critic
            or self._router is None
            or too_late_for_critic
            or self.critic_cycles >= self._max_critic_cycles
        ):
            ev_missing = self.pending_evidence_issues(
                include_unread=False,
                allow_unscoped_gui_fail_open=(in_wrapup or self.stage_a_failures > 0)
                and self.post_mutation_readback_verified,
            )
            if self.critic_rejections:
                if (
                    not ev_missing
                    and self._post_critic_activity_seq > self._last_critic_rejection_seq
                    and self._last_critic_rejection_seq >= 0
                ):
                    status = "stage_a_only_unverified"
                    defects = [
                        "Critic rejected an earlier draft; follow-up fixes passed deterministic Stage A, "
                        "but no second Critic cycle ran (unverified by Critic)."
                    ]
                else:
                    status = "failed"
                    defects = self._last_critic_defects or ["Critic rejected the result; no successful verification followed."]
            else:
                status = "missing_evidence" if ev_missing else "stage_a_only_unverified"
                defects = ev_missing or ["Stage A completed, but independent Critic verification did not run."]
            return VerificationOutcome(
                passed=False,
                stage="bypassed",
                verification_status=status,
                defects=defects,
            )

        # Require at least some evidence (output files, remote evidence, UI snapshot, or actions) to critique
        if not audits and not remote_evidence_blocks and not self._last_ui_snapshot and not self._action_history:
            return VerificationOutcome(
                passed=False,
                stage="bypassed",
                verification_status="missing_evidence",
                defects=["No artifact, UI, or action evidence is available for independent verification."],
            )

        self.critic_cycles += 1
        evidence_blocks: list[str] = list(remote_evidence_blocks[:8])
        for aud in audits[:8]:
            evidence_blocks.append(
                f"### Tệp `{aud.path}` — {aud.summary}\n"
                f"Preview nội dung thực tế trên đĩa:\n```\n{aud.preview}\n```"
            )
        if self._last_ui_snapshot:
            evidence_blocks.append(f"### Trạng thái Web/GUI lần cuối:\n```\n{self._last_ui_snapshot}\n```")
        if self._initial_ui_snapshot and self._initial_ui_snapshot != self._last_ui_snapshot:
            evidence_blocks.append(f"### Trạng thái Web/GUI ban đầu:\n```\n{self._initial_ui_snapshot}\n```")
        if self._policy_gui_images and not self._policy_document_read:
            evidence_blocks.append(
                "### Ứng viên bằng chứng đọc quy chế qua GUI\n"
                "Các ảnh đính kèm là vùng phóng to từ giao diện trước thao tác ghi. "
                "Chỉ chấp nhận nếu ảnh hiển thị rõ nội dung quy chế/quy trình liên quan."
            )

        state_summary = {
            "mutation_count": self.mutation_count,
            "failed_web_mutations": self._failed_web_mutations,
            "readback_count": self.readback_count,
            "post_mutation_readback_verified": self.post_mutation_readback_verified,
            "last_mutation_channel": self._last_mutation_channel,
            "last_readback_channel": self._last_readback_channel,
            "files_written": self._files_written[-10:],
            "confirmed_mutations_all": list(self._all_confirmed_mutations[-80:]),
            "mutations": self._mutation_events[-8:],
            "failed_mutations": self._failed_web_mutation_events[-6:],
            "readbacks": self._readback_events[-8:],
        }
        evidence_blocks.append(
            "### [BẰNG CHỨNG MUTATION & READ-BACK]\n```json\n"
            + json.dumps(state_summary, ensure_ascii=False, indent=2)
            + "\n```"
        )
        if self._coverage_reports:
            evidence_blocks.append(
                "### [COVERAGE TÀI LIỆU / ẢNH]\n" + "\n".join(f"- {c}" for c in self._coverage_reports[-6:])
            )

        if not evidence_blocks:
            evidence_blocks.append("(Không có tệp trong `output/` hay snapshot Web/GUI nào được ghi nhận)")

        contract_text = self._contract.to_pinned_block() if self._contract.is_populated else "(Không có TaskContract)"
        pinned_block = (
            "### Các tài liệu / ảnh đã đọc ở các lượt trước (pinned):\n" + "\n".join(self._pinned_reads) + "\n\n"
            if self._pinned_reads
            else ""
        )
        recent_block = "\n".join(self._action_history[-25:]) if self._action_history else "(Chưa gọi tool nào)"
        actions_text = f"{pinned_block}### Hành động gần đây:\n{recent_block}"

        critic_kwargs: dict[str, Any] = {
            "task_prompt": self._task_text,
            "contract_block": contract_text,
            "artifacts_evidence": "\n\n".join(evidence_blocks),
            "action_summary": actions_text,
            "use_pro": True,
        }
        if deadline_monotonic is not None:
            sig = inspect.signature(self._router.run_critic)
            if "deadline_monotonic" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                critic_kwargs["deadline_monotonic"] = deadline_monotonic
        if self._last_critic_defects:
            critic_kwargs["action_summary"] += (
                "\nLần trước cần kiểm tra lại các điểm sau. Đối chiếu với bằng chứng mới nhất, "
                "không coi nhận xét cũ là sự thật.\n" + "\n".join(self._last_critic_defects)[:1200]
            )
        critic_images: list[Any] = []
        for image in [*self._policy_gui_images, *self._last_ui_images, *self._initial_ui_images]:
            if all(image is not existing for existing in critic_images):
                critic_images.append(image)
        if critic_images:
            critic_kwargs["images"] = critic_images[:4]

        critic_verdict = await self._router.run_critic(**critic_kwargs)

        # Deterministic per-defect fact-check before accepting a Critic FAIL (at most 1 re-check per cycle)
        critic_recheck_used = False
        is_protocol_error = any(d.startswith("Phản hồi Critic không hợp lệ:") for d in critic_verdict.defects)
        if (
            not critic_verdict.passed
            and critic_verdict.verdict == "FAIL"
            and not is_protocol_error
            and not critic_recheck_used
        ):
            contradicted_notes, uncontradicted_defects = self._fact_check_critic_defects(critic_verdict.defects)
            rem_after_critic = (deadline_monotonic - time.monotonic()) if deadline_monotonic is not None else None
            if contradicted_notes and (rem_after_critic is None or rem_after_critic >= 25.0):
                critic_recheck_used = True
                recheck_parts = [
                    "\n\n### [ĐỐI CHIẾU BẰNG CHỨNG XÁC ĐỊNH TỪ HỆ THỐNG]",
                    "Hệ thống đã đối chiếu từng cáo buộc với nhật ký hành động `#seq` và `/out/db_diff.jsonl`:",
                    *[f"- {note}" for note in contradicted_notes],
                ]
                if uncontradicted_defects:
                    recheck_parts.append("Các cáo buộc khác chưa bị bác bỏ (giữ nguyên nếu có bằng chứng):")
                    recheck_parts.extend(f"- {d}" for d in uncontradicted_defects)
                recheck_parts.append(
                    "Đánh giá lại toàn bộ verdict dựa trên bằng chứng xác định trên. "
                    "Bác bỏ cáo buộc sai sự thật nhưng VẪN GIỮ nguyên mọi lỗi thật sự khác nếu có bằng chứng."
                )
                recheck_kwargs = dict(critic_kwargs)
                recheck_kwargs["artifacts_evidence"] = critic_kwargs["artifacts_evidence"] + "\n".join(recheck_parts)
                critic_verdict = await self._router.run_critic(**recheck_kwargs)

        if critic_verdict.passed:
            return VerificationOutcome(
                passed=True,
                stage="stage_b",
                verification_status="verified_pass",
                used_critic=True,
            )

        self.critic_rejections += 1
        self._last_critic_rejection_seq = self._action_seq
        if any(d.startswith("Phản hồi Critic không hợp lệ:") for d in critic_verdict.defects):
            # A broken review provides no actionable instruction to change business data.
            return VerificationOutcome(
                passed=False,
                stage="stage_b",
                verification_status="critic_protocol_error",
                should_retry=False,
                used_critic=True,
                defects=[*self._last_critic_defects, *critic_verdict.defects],
            )
        self._last_critic_defects = list(critic_verdict.defects)
        v_stat = "missing_evidence" if critic_verdict.verdict == "UNCERTAIN" else "failed"
        defects_str = "\n".join(f"  - {d}" for d in critic_verdict.defects) or "  - Chưa đáp ứng đầy đủ yêu cầu đề bài."
        fix_note = f"\nHướng khắc phục gợi ý: {critic_verdict.fix_instructions}" if critic_verdict.fix_instructions else ""
        rem_after_stage_b = (deadline_monotonic - time.monotonic()) if deadline_monotonic is not None else None
        allow_post_critic_retry = rem_after_stage_b is None or rem_after_stage_b >= 30.0
        return VerificationOutcome(
            passed=False,
            stage="stage_b",
            verification_status=v_stat,
            should_retry=allow_post_critic_retry,
            defects=critic_verdict.defects,
            used_critic=True,
            feedback_prompt=(
                f"[PHẢN BIỆN ĐỘC LẬP (STAGE B CRITIC - LẦN {self.critic_cycles}/{self._max_critic_cycles}): CHƯA ĐẠT]\n"
                "Đối chiếu đề bài gốc với kết quả thực tế trên đĩa/giao diện phát hiện các điểm sai/thiếu sau:\n"
                f"{defects_str}{fix_note}\n"
                "CẢNH BÁO AN TOÀN GHI: Nếu đã gửi thư (`outbox`), áp mã khuyến mãi, tạo đơn hàng, tạo phiếu hoàn tiền hoặc lưu duyệt/từ chối trên ứng dụng: "
                "**TUYỆT ĐỐI KHÔNG gửi lại thư trùng, KHÔNG tự ý gỡ mã (`remove`), hủy/tạo lại đơn hàng, và KHÔNG duyệt/từ chối thêm bất kỳ bản ghi nào đã bị loại khỏi phạm vi ở lượt trước CHỈ vì Critic nói 'bỏ sót' hoặc suy đoán khi thiếu ngữ cảnh.** "
                "Hãy tự mở đọc lại ĐÚNG điều khoản nguyên văn trong quy chế/thể lệ hoặc tài liệu gốc (VD: dòng Phòng ban/Bộ phận/Trạng thái của đúng mã đó) và đọc lại bằng `GET`/`python_exec` (`assert`) trước; "
                "nếu bằng chứng thực tế xác nhận kết quả đã khớp quy chế thì GIỮ NGUYÊN bản ghi/thư đã lưu và kết thúc kèm bằng chứng, "
                "chỉ sửa khi thật sự có sai sót xác nhận và chạy `verify_artifact` rồi mới kết thúc."
            ),
        )
