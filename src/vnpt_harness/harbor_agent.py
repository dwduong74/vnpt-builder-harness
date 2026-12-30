"""Official Harbor 0.27.0 BaseAgent implementation for VNPT AI Hackathon Track 2 - The Builder (v0.4).

v0.4 architectural upgrades (grounded in b0001 100-task forensic audit + Chachamaru127/claude-code-harness + revfactory/harness):
1. Fixed false `DISPLAY=:99` GUI detection (only enables `x11_99` when `/tmp/.X11-unix/X*` socket exists).
2. Deploys zero-dependency `/tmp/vh_xlsx.py` stdlib Excel reader/patcher/writer at Turn 0 (fixes all `openpyxl` crashes).
3. Activates V Flash (35B · 128K · Vision) via `batch_vision_read` with traceable coverage & missing reporting.
4. Enables `V Swift` thinking (`enable_thinking=True`) + per-model adaptive rate-limit pacing.
5. Enforces Chachamaru 4-Contract Blind Reviewer + Non-Executing V Pro Advisor + `/app/files/*` SHA-256 integrity manifest.

Usage with `track2`:
    track2 run -p tasks/examples/d1.tra-cuu-doanh-so.s0001 --agent-import-path vnpt_harness.harbor_agent:VNPTBuilderHarborAgent
    track2 batch run --batch-id b0002 --agent-import-path vnpt_harness.harbor_agent:VNPTBuilderHarborAgent -n 2
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from harbor.agents.base import AgentCapabilities, BaseAgent
from harbor.agents.terminus_2.terminus_2 import Terminus2
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext

from vnpt_harness import __version__
from vnpt_harness.config import HarnessConfig
from vnpt_harness.core.loop import BuilderAgentLoop
from vnpt_harness.core.plan_state import TaskContract, UpdateTaskPlanTool
from vnpt_harness.core.probe import EnvironmentInfo
from vnpt_harness.core.task_profiler import prepare
from vnpt_harness.core.task_state import TaskState
from vnpt_harness.core.verifier import (
    extract_expected_json_schema,
    instruction_forbids_input_edits,
    instruction_requires_output,
    parse_remote_stage_a_output,
)
from vnpt_harness.llm.gateway import OpenAIGatewayProvider
from vnpt_harness.llm.quota import MinuteBudget
from vnpt_harness.llm.router import ThreeTierRouter
from vnpt_harness.prompts import load_builder_system_prompt, select_domain_persona
from vnpt_harness.tools import period_ledger, period_scan
from vnpt_harness.tools.b2b_orders import B2BOrders
from vnpt_harness.tools.b2b_orders import configuration as b2b_configuration
from vnpt_harness.tools.cpu_ocr import available_ocr_engines, default_tessdata_dir
from vnpt_harness.tools.gui_ledger import GuiLedger
from vnpt_harness.tools.mail_contract import required_label
from vnpt_harness.tools.mailbox_inventory import MailboxInventory
from vnpt_harness.tools.mailbox_scan import fold, mailbox_seeds
from vnpt_harness.tools.offline_documents import (
    _REMOTE as _OFFLINE_WORKER_REMOTE,
)
from vnpt_harness.tools.offline_documents import (
    _WORKER as _OFFLINE_WORKER_PATH,
)
from vnpt_harness.tools.offline_documents import (
    Worker as OfflineDocumentWorker,
)
from vnpt_harness.tools.offline_documents import (
    register_offline_tools,
)
from vnpt_harness.tools.registry import ToolRegistry
from vnpt_harness.tools.remote_tools import (
    RemoteBashTool,
    RemoteBatchVisionTool,
    RemoteBizHttpTool,
    RemoteInspectDocumentTool,
    RemotePythonTool,
    RemoteReadFileTool,
    RemoteUnifiedGuiTool,
    RemoteVerifyArtifactTool,
    RemoteViewImageTool,
    RemoteWriteFileTool,
)
from vnpt_harness.tools.verifier_probe import _analyze_db_diff_jsonl as _analyze_db_diff_jsonl
from vnpt_harness.tools.verifier_probe import _reconcile_output_json_with_db as _reconcile_output_json_with_db
from vnpt_harness.tools.verifier_probe import _restore_verified_snapshot_dir as _restore_verified_snapshot_dir
from vnpt_harness.tools.verifier_probe import _summarize_db_diff_jsonl as _summarize_db_diff_jsonl
from vnpt_harness.types import LLMResponse

logger = logging.getLogger(__name__)

_XLSX_HELPER_PATH = Path(__file__).parent / "tools" / "xlsx_stdlib.py"
_BATCH_HTTP_HELPER_PATH = Path(__file__).parent / "tools" / "batch_http.py"
_VERIFIER_PROBE_HELPER_PATH = Path(__file__).parent / "tools" / "verifier_probe.py"

_GUI_LEDGER_AMOUNT_CUES = (
    "so tien",
    "tong tien",
    "phieu chi",
    "han muc",
    "thanh toan",
    "chi phi",
    "hoan ung",
    "tam ung",
    "ngan sach",
    "gia tri",
    "vnd",
    "tong_tien",
    "approved_amount",
)


def _safe_b2b_configuration(instruction: str) -> dict[str, Any] | None:
    """Fail-open wrapper around `b2b_configuration` so unseen prompts can never abort `run()`."""
    try:
        cfg = b2b_configuration(instruction)
    except Exception as exc:
        logger.warning("b2b_configuration failed (%s); failing open.", exc)
        return None
    if cfg is None:
        return None
    if not isinstance(cfg, dict) or not all(
        isinstance(cfg.get(key), str) and cfg.get(key) for key in ("day", "entry", "workbook")
    ):
        logger.warning("b2b_configuration returned incomplete payload; failing open.")
        return None
    return cfg


def _safe_required_label(instruction: str) -> str | None:
    """Fail-open wrapper around `required_label`."""
    try:
        return required_label(instruction)
    except Exception as exc:
        logger.warning("required_label failed (%s); failing open.", exc)
        return None


async def _safe_period_audit(
    instruction: str,
    state: TaskState,
    biz: Any,
) -> dict[str, Any] | None:
    """Run independent period audit strictly fail-open so partial data or errors never abort `run()`."""
    try:
        policy_text: list[str] = []
        for source in state.memory.summary():
            if isinstance(source, dict) and source.get("type") == "pdf" and source.get("path"):
                units = state.memory.units(source["path"])
                if units and not any(clipped for _, _, clipped in units):
                    policy_text.append("\n".join(body for _, body, _ in units))
        outputs = state.requirements.get("outputs") if isinstance(state.requirements, dict) else []
        spec = period_scan.profile(instruction, policy_text, outputs or [], fold)
    except Exception as exc:
        state.counters["period_audit_unavailable"] += 1
        logger.warning("period_scan.profile failed (%s); failing open.", exc)
        return None

    if not spec:
        return None
    if not isinstance(spec, dict) or not all(
        isinstance(spec.get(key), str) and spec.get(key) for key in ("file", "field", "period", "url")
    ):
        state.counters["period_audit_unavailable"] += 1
        logger.warning("period_scan.profile returned partial spec; failing open.")
        return None

    try:
        async with asyncio.timeout(24):
            independent = await biz.collect_period(spec, timeout_seconds=23)
        if not isinstance(independent, dict) or type(independent.get("net")) is not int:
            state.counters["period_audit_unavailable"] += 1
            reason = independent.get("reason", "incomplete source") if isinstance(independent, dict) else "invalid payload"
            logger.info("Period audit unavailable: %s", reason)
            return None
        period_expected = {"file": spec["file"], "field": spec["field"], "value": independent["net"]}
        state.counters["period_audit_ready"] += 1
        state.counters["period_audit_adjustments"] = independent.get("adjustments_checked", 0)
        state.inventory += (
            "\n[Đối chiếu CPU độc lập qua các bảng liên kết trong ứng dụng. "
            "Tổng tiền hàng và phiếu hoàn đã phân kỳ. Dùng giá trị net cho khóa tương ứng.]\n"
            + json.dumps({"field": spec["field"], "period": spec["period"], **independent}, ensure_ascii=False)
        )
        return period_expected
    except Exception as exc:
        state.counters["period_audit_unavailable"] += 1
        logger.warning("Period audit collection failed (%s); failing open.", exc)
        return None


def _configure_gui_ledger(
    gui: Any,
    state: TaskState,
    folded_task: str,
    *,
    gui_mode: str | None,
    gui_local_only: bool,
) -> GuiLedger | None:
    """Enable GuiLedger for X11 approval tasks; keep non-amount tasks optional (fail-open)."""
    try:
        outputs = state.requirements.get("outputs") if isinstance(state.requirements, dict) else None
        if not (
            gui_mode == "x11_99"
            and not gui_local_only
            and all(word in folded_task for word in ("duyet", "tu choi"))
            and any(word in folded_task for word in ("tat ca", "moi ", "tung ", "voi moi"))
            and outputs
        ):
            return None
        has_amount_cue = any(cue in folded_task for cue in _GUI_LEDGER_AMOUNT_CUES)
        return GuiLedger(gui, state.counters, required=has_amount_cue)
    except Exception as exc:
        logger.warning("GuiLedger initialization failed (%s); failing open.", exc)
        return None

_MODULE_ROUTE_SEMANTICS: dict[str, tuple[str, ...]] = {
    "catalog": ("catalog", "product"),
    "stock": ("stock", "inventory"),
    "inventory": ("inventory", "stock"),
    "finance": ("finance", "expense", "voucher", "payment"),
    "expense": ("expense", "voucher", "payment"),
    "expenses": ("expense", "voucher", "payment"),
    "credit": ("credit",),
    "hr": ("hr", "leave"),
    "leave": ("leave",),
    "order": ("order",),
    "orders": ("order",),
}


def _prioritize_web_routes(
    routes: list[str],
    active_modules: list[str] | None = None,
    *,
    limit: int = 45,
) -> list[str]:
    """Sort discovered web routes by actionability and active backend modules before capping."""
    active_tokens: set[str] = set()
    for mod in active_modules or ():
        mk = str(mod).split("(", 1)[0].strip().lower()
        if not mk:
            continue
        active_tokens.add(mk)
        if len(mk) > 4 and mk.endswith("s"):
            active_tokens.add(mk[:-1])
        for alias in _MODULE_ROUTE_SEMANTICS.get(mk, ()):
            active_tokens.add(alias)

    def _route_path_lower(route: str) -> str:
        s = route.strip()
        for pref in ("FORM:", "KEYS:", "API_OK:", "LANDING:"):
            if s.startswith(pref):
                s = s[len(pref) :].strip()
        for verb in ("POST ", "PUT ", "PATCH ", "DELETE ", "GET "):
            if s.startswith(verb):
                s = s[len(verb) :].strip()
        url_part = s.split(" ", 1)[0]
        if "://" in url_part:
            rest = url_part.split("://", 1)[1]
            return ("/" + rest.split("/", 1)[1]).lower() if "/" in rest else "/"
        return url_part.lower()

    def _priority_key(route: str) -> tuple[int, int, str]:
        s = route.strip()
        path_l = _route_path_lower(s)
        is_api = "/api/" in path_l or s.startswith("API_OK:")
        is_active = any(tok in path_l for tok in active_tokens)
        if s.startswith("FORM:"):
            return (0, 0 if is_active else 1, s)
        if s.startswith(("POST ", "PUT ", "PATCH ", "DELETE ", "KEYS:")):
            return (1, 0 if is_active else 1, s)
        if is_active:
            return (2, 0 if is_api else 1, s)
        if is_api:
            return (3, 0, s)
        if s.startswith("LANDING:"):
            return (4, 0, s)
        return (5, 0, s)

    return sorted(dict.fromkeys(routes), key=_priority_key)[:limit]



# Exported as a module-level constant so unit tests compile() it and guarantee 0 syntax/escape errors!
_TURN0_PROBE_SCRIPT = r"""
import hashlib, importlib.util, json, os, pathlib, re, shutil, socket, stat, tempfile, time, urllib.parse, urllib.request

app = pathlib.Path('/app')
all_files = sorted(p for p in app.rglob('*') if p.is_file()) if app.exists() else []
files = [str(p.relative_to(app)) for p in all_files][:60]
has_xlsx = any(p.suffix.lower() in ('.xlsx', '.xlsm') for p in all_files)
img_count = sum(1 for p in all_files if p.suffix.lower() in ('.png', '.jpg', '.jpeg', '.webp'))
pdf_count = sum(1 for p in all_files if p.suffix.lower() == '.pdf')
office_doc_count = sum(1 for p in all_files if p.suffix.lower() in ('.docx', '.pptx', '.doc', '.xls'))

# Snapshot SHA-256 manifest of /app/files/* to detect accidental input mutation
manifest = {}
files_dir = app / 'files'
if files_dir.is_dir():
    for fp in sorted(p for p in files_dir.rglob('*') if p.is_file())[:200]:
        try:
            if fp.stat().st_size <= 20 * 1024 * 1024:
                manifest[str(fp)] = hashlib.sha256(fp.read_bytes()).hexdigest()[:16]
        except Exception as exc:
            raise RuntimeError(f'Unable to hash original input file {fp}: {exc}') from exc
try:
    pathlib.Path('/tmp/.vh_files_manifest.json').write_text(json.dumps(manifest, ensure_ascii=False), encoding='utf-8')
except Exception:
    pass

# Immutable backup of /app/.session
has_session = False
sess = app / '.session'
backup = pathlib.Path('/tmp/.vh_session_backup')
if sess.is_file():
    raw_sess = sess.read_text(encoding='utf-8', errors='replace').strip()
    if raw_sess:
        has_session = True
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir='/tmp', delete=False) as tmp:
                tmp.write(raw_sess + '\n')
                os.fchmod(tmp.fileno(), stat.S_IRUSR)
            os.replace(tmp.name, backup)
        except Exception:
            pass

# Internal Biz App hosts (/etc/hosts + Docker internal DNS probe)
biz_hosts = []
hosts_file = pathlib.Path('/etc/hosts')
if hosts_file.is_file():
    for ln in hosts_file.read_text(encoding='utf-8', errors='replace').splitlines():
        ln = ln.split('#', 1)[0].strip()
        if not ln:
            continue
        for tok in ln.split()[1:]:
            if tok.endswith('.local') and tok != 'gui.local' and tok not in biz_hosts:
                biz_hosts.append(tok)
for cand in ('shop.local', 'mail.local', 'erp.local'):
    if cand not in biz_hosts:
        try:
            socket.gethostbyname(cand)
            biz_hosts.append(cand)
        except Exception:
            pass

# Strict GUI backend detection (NEVER trust ENV DISPLAY without an active X11 socket!)
has_gui_token = (app / '.gui_token').is_file()
gui_mode = None
gui_display = ':99'
if has_gui_token:
    gui_mode = 'http_8000'
else:
    x11_dir = pathlib.Path('/tmp/.X11-unix')
    x_socks = sorted(p.name for p in x11_dir.glob('X*')) if x11_dir.is_dir() else []
    if 'X99' in x_socks:
        gui_mode = 'x11_99'
        gui_display = ':99'
    elif x_socks:
        gui_mode = 'x11_99'
        gui_display = ':' + x_socks[0][1:]

# Turn-0 Web API Bootstrap: discover live routes from landing page & linked JS bundles (0 LLM tokens)
web_routes = []
web_modules = []
if biz_hosts:
    import json as _json

    def _read_probe_cookie():
        for cp in (backup, sess):
            if cp.is_file():
                for ln in cp.read_text(encoding='utf-8', errors='replace').splitlines():
                    ln = ln.strip()
                    if ln and not ln.startswith('#') and '=' in ln and '\t' not in ln:
                        return ln
        return ''

    raw_ck = _read_probe_cookie()
    ck_hdr = {'Cookie': raw_ck} if raw_ck else {}

    class _ProbeCookieRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            nreq = super().redirect_request(req, fp, code, msg, headers, newurl)
            if nreq is not None and raw_ck:
                nreq.add_unredirected_header('Cookie', raw_ck)
            return nreq

    probe_opener = urllib.request.build_opener(_ProbeCookieRedirect)
    probe_deadline = time.monotonic() + 10.0
    js_ep_re = re.compile(
        r'`(/(?:api|admin|erp|mail|shop|orders|products|inventory|tickets|attachments|outbox|v\d+)(?:[^`"\'\s<>;]|\$\{[^}`\r\n]{1,60}\})*)`'
        r'|["\'](/(?:api|admin|erp|mail|shop|orders|products|inventory|tickets|attachments|outbox|v\d+)[^"\'\s<>;]{0,120})["\']'
    )
    js_rel_ep_re = re.compile(
        r'`([a-z][a-z0-9_-]{1,30}/(?:[^`"\'\s<>;]*\$\{[^}`\r\n]{1,60}\}(?:[^`"\'\s<>;]|\$\{[^}`\r\n]{1,60}\})*))`'
        r'|["\']([a-z][a-z0-9_-]{1,30}/)["\'](?=\s*\+\s*[^+;\n]{1,60}\s*\+\s*["\']/)'
    )
    js_concat_re = re.compile(r'\s*\+\s*[^+;\n]{1,60}\s*\+\s*["\'](/[^"\'\s<>;]{1,60})["\']')
    js_split_re = re.compile(r'\b(?:fetch|axios|api|request)\s*[.(]|\.\s*open\s*\(')
    js_method_re = re.compile(r'\bmethod\s*:\s*["\'`](POST|PUT|PATCH|DELETE|GET)["\'`]', flags=re.I)
    js_after_arg_verb_re = re.compile(r'^\s*,\s*["\'`](POST|PUT|PATCH|DELETE)["\'`]', flags=re.I)
    js_before_get_re = re.compile(r'\(\s*["\'`]GET["\'`]\s*,\s*$', flags=re.I)
    js_before_verb_re = re.compile(
        r'(?:\b(post|put|patch|delete)\s*\(\s*$'
        r'|\b[a-zA-Z_$][\w$]*\s*\(\s*["\'`](POST|PUT|PATCH|DELETE)["\'`]\s*,\s*$'
        r'|\bmethod\s*:\s*["\'`](POST|PUT|PATCH|DELETE)["\'`][^;]{0,60}$)',
        flags=re.I,
    )
    js_api_v_base_re = re.compile(r'["\'`](/api/v\d+)(?:/|["\'`$])')
    js_api_base_re = re.compile(r'["\'`](/api)(?:/|["\'`$])')

    for host in biz_hosts[:3]:
        if time.monotonic() > probe_deadline:
            break
        base = f'http://{host}:8080'
        host_forms = []
        host_js_write = []
        host_js_other = []
        host_api_ok = []
        host_hrefs = []
        try:
            req = urllib.request.Request(base + '/', headers=ck_hdr)
            with probe_opener.open(req, timeout=2.5) as resp:
                final_u = resp.geturl()
                html = resp.read().decode('utf-8', errors='replace')[:40000]
            web_routes.append(f'LANDING:{final_u}')
            hrefs = re.findall(r'(?:href|action)=["\'](/[^"\'#? ]{1,80})', html)
            for h in dict.fromkeys(hrefs):
                if not h.startswith('/static/') and not h.startswith('/assets/'):
                    host_hrefs.append(f'{base}{h}')
            for fm in re.finditer(r'<form\b([^>]*)>(.*?)</form>', html, flags=re.I | re.S):
                attrs, body = fm.group(1), fm.group(2)
                mm = re.search(r'method=["\']?([a-zA-Z]+)', attrs, flags=re.I)
                am = re.search(r'action=["\']([^"\']+)["\']', attrs, flags=re.I)
                fields = list(dict.fromkeys(re.findall(r'<(?:input|textarea|select)\b[^>]*\bname=["\']([^"\']+)["\']', body, flags=re.I)))[:12]
                if am or fields:
                    fmethod = (mm.group(1) if mm else 'GET').upper()
                    faction = am.group(1) if am else '/'
                    host_forms.append(f'FORM:{fmethod} {base}{faction} fields={",".join(fields)}')
            js_srcs = re.findall(r'<script\b[^>]*\bsrc=["\']([^"\']+\.js(?:\?[^"\']*)?)["\']', html, flags=re.I)
            base_netloc = urllib.parse.urlsplit(base).netloc
            for js in list(dict.fromkeys(js_srcs))[:4]:
                if time.monotonic() > probe_deadline:
                    break
                jurl = urllib.parse.urljoin(final_u, js)
                if urllib.parse.urlsplit(jurl).netloc != base_netloc:
                    continue
                try:
                    jreq = urllib.request.Request(jurl, headers=ck_hdr)
                    with probe_opener.open(jreq, timeout=2.0) as jr:
                        jtxt = jr.read().decode('utf-8', errors='replace')[:120000]
                    api_bm = js_api_v_base_re.search(jtxt) or js_api_base_re.search(jtxt)
                    api_base = api_bm.group(1) if api_bm else ''
                    def _js_keys(seg, seg_before=''):
                        cand = ''
                        ms = re.search(r'JSON\.stringify\s*\(\s*\{([^{}]{2,240})\}', seg)
                        if ms:
                            cand = ms.group(1)
                        else:
                            for mo in re.finditer(r'\{([^{}]{2,240})\}', seg):
                                bdy = mo.group(1)
                                if not re.search(r'\b(?:method|headers|credentials|Content-Type)\b', bdy):
                                    cand = bdy
                                    break
                        if not cand and seg_before:
                            mb_obj = None
                            for mo in re.finditer(r'=\s*\{([^{}]{2,220})\}', seg_before):
                                bdy = mo.group(1)
                                if not re.search(r'\b(?:method|headers|credentials|Content-Type)\b', bdy):
                                    mb_obj = bdy
                            if mb_obj:
                                cand = mb_obj
                        if not cand:
                            return ''
                        ks = []
                        for k in re.findall(r'(?:^|,)\s*["\']?([A-Za-z_][A-Za-z0-9_]*)["\']?\s*(?::|,|$)', cand):
                            if k not in ('method', 'headers', 'body', 'credentials', 'mode', 'cache') and k not in ks:
                                ks.append(k)
                        return f' (keys: {", ".join(ks[:8])})' if ks else ''
                    for m in js_ep_re.finditer(jtxt):
                        raw_ep = m.group(1) or m.group(2)
                        ep = re.sub(r'\$\{[^}]+\}', '{param}', raw_ep)
                        if m.group(2) and ep.endswith('/'):
                            cm = js_concat_re.match(jtxt[m.end():m.end() + 120])
                            if cm:
                                ep = ep + '{param}' + cm.group(1)
                        ctx_after = js_split_re.split(jtxt[m.end():m.end() + 260], maxsplit=1)[0]
                        ctx_before = jtxt[max(0, m.start() - 100):m.start()]
                        verb = ''
                        ma = js_method_re.search(ctx_after)
                        if ma:
                            cand_v = ma.group(1).upper()
                            if cand_v in ('POST', 'PUT', 'PATCH', 'DELETE'):
                                verb = cand_v
                        if not verb:
                            mb = js_before_verb_re.search(ctx_before)
                            if mb:
                                verb = (mb.group(1) or mb.group(2) or mb.group(3) or '').upper()
                        if not verb and not js_before_get_re.search(ctx_before):
                            mv = js_after_arg_verb_re.match(ctx_after)
                            if mv:
                                verb = mv.group(1).upper()
                        if verb:
                            host_js_write.append(f'{verb} {base}{ep}')
                            if verb in ('POST', 'PUT', 'PATCH'):
                                k_hint = _js_keys(ctx_after, jtxt[max(0, m.start() - 220):m.start()])
                                if k_hint:
                                    host_js_write.append(f'KEYS:{verb} {base}{ep}{k_hint}')
                        else:
                            host_js_other.append(f'{base}{ep}')
                    for m in js_rel_ep_re.finditer(jtxt):
                        raw_rel = m.group(1) or m.group(2)
                        rel_ep = re.sub(r'\$\{[^}]+\}', '{param}', raw_rel)
                        if m.group(2) and rel_ep.endswith('/'):
                            cm = js_concat_re.match(jtxt[m.end():m.end() + 120])
                            if cm:
                                rel_ep = rel_ep + '{param}' + cm.group(1)
                            else:
                                continue
                        ctx_after = js_split_re.split(jtxt[m.end():m.end() + 260], maxsplit=1)[0]
                        ctx_before = jtxt[max(0, m.start() - 100):m.start()]
                        verb = ''
                        ma = js_method_re.search(ctx_after)
                        if ma:
                            cand_v = ma.group(1).upper()
                            if cand_v in ('POST', 'PUT', 'PATCH', 'DELETE'):
                                verb = cand_v
                        if not verb:
                            mb = js_before_verb_re.search(ctx_before)
                            if mb:
                                verb = (mb.group(1) or mb.group(2) or mb.group(3) or '').upper()
                        if not verb and not js_before_get_re.search(ctx_before):
                            mv = js_after_arg_verb_re.match(ctx_after)
                            if mv:
                                verb = mv.group(1).upper()
                        if verb:
                            full_rel = f'{base}{api_base}/{rel_ep}' if api_base else rel_ep
                            host_js_write.append(f'{verb} {full_rel}')
                            if verb in ('POST', 'PUT', 'PATCH'):
                                k_hint = _js_keys(ctx_after, jtxt[max(0, m.start() - 220):m.start()])
                                if k_hint:
                                    host_js_write.append(f'KEYS:{verb} {full_rel}{k_hint}')
                except Exception:
                    pass
            if time.monotonic() <= probe_deadline:
                try:
                    mereq = urllib.request.Request(base + '/api/v1/me', headers=ck_hdr)
                    with probe_opener.open(mereq, timeout=1.5) as mer:
                        if 200 <= getattr(mer, 'status', 200) < 300:
                            me_raw = mer.read(32768).decode('utf-8', errors='replace')
                            me_obj = _json.loads(me_raw)
                            if isinstance(me_obj, dict):
                                host_api_ok.append(f'API_OK:{base}/api/v1/me')
                                mods = me_obj.get('modules')
                                if isinstance(mods, list):
                                    for item in mods:
                                        if isinstance(item, dict):
                                            if item.get('enabled') is False or item.get('active') is False:
                                                continue
                                            mk = str(item.get('key') or item.get('id') or item.get('name') or '').strip()
                                            ml = str(item.get('label') or item.get('title') or '').strip()
                                            if mk:
                                                entry = f'{mk} ({ml})' if (ml and ml.lower() != mk.lower()) else mk
                                                if entry not in web_modules:
                                                    web_modules.append(entry)
                                        elif isinstance(item, str) and item.strip():
                                            entry = item.strip()
                                            if entry not in web_modules:
                                                web_modules.append(entry)
                except Exception:
                    pass
            if len(html) < 2500 and time.monotonic() <= probe_deadline:
                for api_ep in ('/api/v1/mails', '/api/v1/outbox'):
                    try:
                        areq = urllib.request.Request(base + api_ep, headers=ck_hdr)
                        with probe_opener.open(areq, timeout=1.5) as ar:
                            if 200 <= getattr(ar, 'status', 200) < 300:
                                host_api_ok.append(f'API_OK:{base}{api_ep}')
                    except Exception:
                        pass
            web_routes.extend(host_forms)
            web_routes.extend(host_js_write)
            web_routes.extend(host_js_other)
            web_routes.extend(host_api_ok)
            web_routes.extend(host_hrefs[:10])
        except Exception:
            pass

    _mod_sem = {
        'catalog': ('catalog', 'product'),
        'stock': ('stock', 'inventory'),
        'inventory': ('inventory', 'stock'),
        'finance': ('finance', 'expense', 'voucher', 'payment'),
        'expense': ('expense', 'voucher', 'payment'),
        'expenses': ('expense', 'voucher', 'payment'),
        'credit': ('credit',),
        'hr': ('hr', 'leave'),
        'leave': ('leave',),
        'order': ('order',),
        'orders': ('order',),
    }
    _active_toks = set()
    for _m in web_modules:
        _mk = str(_m).split('(', 1)[0].strip().lower()
        if not _mk:
            continue
        _active_toks.add(_mk)
        if len(_mk) > 4 and _mk.endswith('s'):
            _active_toks.add(_mk[:-1])
        for _al in _mod_sem.get(_mk, ()):
            _active_toks.add(_al)

    def _route_path_l(_r):
        _s = _r.strip()
        for _pf in ('FORM:', 'API_OK:', 'LANDING:'):
            if _s.startswith(_pf):
                _s = _s[len(_pf):].strip()
        for _vb in ('POST ', 'PUT ', 'PATCH ', 'DELETE ', 'GET '):
            if _s.startswith(_vb):
                _s = _s[len(_vb):].strip()
        _u = _s.split(' ', 1)[0]
        if '://' in _u:
            _rest = _u.split('://', 1)[1]
            return ('/' + _rest.split('/', 1)[1]).lower() if '/' in _rest else '/'
        return _u.lower()

    def _route_prio(_r):
        _s = _r.strip()
        _pl = _route_path_l(_s)
        _is_api = '/api/' in _pl or _s.startswith('API_OK:')
        _is_act = any(_t in _pl for _t in _active_toks)
        if _s.startswith('FORM:'):
            return (0, 0 if _is_act else 1, _s)
        if _s.startswith(('POST ', 'PUT ', 'PATCH ', 'DELETE ')):
            return (1, 0 if _is_act else 1, _s)
        if _is_act:
            return (2, 0 if _is_api else 1, _s)
        if _is_api:
            return (3, 0, _s)
        if _s.startswith('LANDING:'):
            return (4, 0, _s)
        return (5, 0, _s)

    web_routes = sorted(dict.fromkeys(web_routes), key=_route_prio)[:45]
else:
    web_routes = []

tools = [t for t in ('python3', 'pdftotext', 'pdftoppm', 'libreoffice', 'curl', 'jq', 'xdotool', 'xclip', 'scrot', 'import') if shutil.which(t)]
py_pkgs = [p for p in ('openpyxl', 'pandas', 'pymupdf', 'pypdf', 'pdfplumber', 'bs4', 'requests', 'PIL', 'docx') if importlib.util.find_spec(p) is not None]
print(json.dumps({
    'files': files,
    'has_output': (app / 'output').exists(),
    'has_session': has_session,
    'biz_hosts': biz_hosts,
    'web_routes': web_routes,
    'web_modules': web_modules,
    'gui_mode': gui_mode,
    'gui_display': gui_display,
    'has_xlsx': has_xlsx,
    'img_count': img_count,
    'pdf_count': pdf_count,
    'office_doc_count': office_doc_count,
    'has_vh_xlsx': pathlib.Path('/tmp/vh_xlsx.py').is_file(),
    'has_vh_batch_http': pathlib.Path('/tmp/vh_batch_http.py').is_file(),
    'tools': tools,
    'py_pkgs': py_pkgs,
}, ensure_ascii=False))
"""


@dataclass(slots=True)
class _RemoteProbeMeta:
    probe_ok: bool = False
    probe_error: str = ""
    has_session: bool = False
    biz_hosts: list[str] = field(default_factory=list)
    web_routes: list[str] = field(default_factory=list)
    web_modules: list[str] = field(default_factory=list)
    gui_mode: str | None = None  # "http_8000" | "x11_99" | None
    gui_display: str = ":99"
    has_xlsx_files: bool = False
    has_vh_xlsx: bool = False
    has_vh_batch_http: bool = False
    image_file_count: int = 0
    pdf_count: int = 0
    office_doc_count: int = 0


def _count_mail_attachments(mail_catalog: Any) -> int:
    """Count attachments discovered during Turn-0 mailbox prefetch (0 if unavailable)."""
    snap = getattr(mail_catalog, "snapshot", None) if mail_catalog is not None else None
    if not isinstance(snap, dict):
        return 0
    files_cnt = snap.get("files")
    if isinstance(files_cnt, int) and files_cnt > 0:
        return files_cnt
    mails = snap.get("mail")
    if isinstance(mails, list):
        return sum(len(m.get("attachments", [])) for m in mails if isinstance(m, dict))
    return 0


def _register_dynamic_document_tools(
    registry: ToolRegistry,
    environment: BaseEnvironment,
    *,
    router: Any,
    state: TaskState,
    probe_meta: _RemoteProbeMeta,
    has_web: bool,
    is_gui_task: bool,
    ocr_dir: Path | None,
    b2b_config: dict[str, Any] | None,
    mail_attachments: int = 0,
    worker: OfflineDocumentWorker | None = None,
    worker_preloaded: bool = False,
) -> dict[str, Any]:
    """Register only the document/OCR/vision tools justified by Turn-0 container + memory evidence."""
    mem_summary = state.memory.summary() if state is not None else []
    has_visual_pdf = any(
        bool(row.get("check_visual"))
        for row in mem_summary
        if isinstance(row, dict) and row.get("type") == "pdf"
    )
    mem_pdf_count = sum(1 for row in mem_summary if isinstance(row, dict) and row.get("type") == "pdf")
    mem_img_count = sum(
        1
        for row in mem_summary
        if isinstance(row, dict) and row.get("type") in ("image", "png", "jpeg", "jpg", "webp")
    )
    mem_office_count = sum(
        1 for row in mem_summary if isinstance(row, dict) and row.get("type") in ("docx", "pptx", "doc", "xls")
    )

    pdf_count = max(probe_meta.pdf_count, mem_pdf_count)
    img_count = max(probe_meta.image_file_count, mem_img_count)
    office_doc_count = max(probe_meta.office_doc_count, mem_office_count)
    has_images = img_count > 0
    has_pdfs = pdf_count > 0
    has_office_docs = office_doc_count > 0
    # Web/mail tasks can serve scanned PDFs or image attachments discovered after Turn 1.
    may_have_visuals = has_images or has_visual_pdf or has_web

    readers: list[Any] = []
    include_catalog = False
    include_visual_tools = False

    if is_gui_task:
        if has_pdfs or has_office_docs:
            readers.append(RemoteInspectDocumentTool(environment, router=router))
        if has_images or has_visual_pdf:
            readers.append(RemoteViewImageTool(environment))
    else:
        if may_have_visuals:
            readers.append(RemoteInspectDocumentTool(environment, router=router))
            readers.append(RemoteViewImageTool(environment))
            if img_count >= 2 or pdf_count >= 2 or has_web or has_visual_pdf:
                readers.append(
                    RemoteBatchVisionTool(
                        environment,
                        router=router,
                        state=state,
                        table_preview=True,
                        pdf_sheets=b2b_config is not None,
                    )
                )
            include_visual_tools = True
        elif has_pdfs or has_office_docs:
            readers.append(RemoteInspectDocumentTool(environment, router=router))

        include_catalog = False if b2b_config is not None else (pdf_count + img_count + mail_attachments) >= 6

    effective_ocr_dir = None if b2b_config is not None else (ocr_dir if include_visual_tools and not is_gui_task else None)
    if readers or include_catalog or include_visual_tools:
        register_offline_tools(
            registry,
            environment,
            state=state,
            table_grid=include_visual_tools and not is_gui_task,
            ocr_dir=effective_ocr_dir,
            worker_preloaded=worker_preloaded,
            worker=worker,
            readers=tuple(readers),
            include_index=False,
            include_catalog=include_catalog,
            include_visual_tools=include_visual_tools,
        )

    return {
        "pdf_count": pdf_count,
        "img_count": img_count,
        "office_doc_count": office_doc_count,
        "has_visual_pdf": has_visual_pdf,
        "mail_attachments": mail_attachments,
        "may_have_visuals": may_have_visuals,
    }


def _build_harbor_system_prompt(
    instruction: str,
    probe_meta: _RemoteProbeMeta,
    registered_tool_names: set[str],
    *,
    has_web: bool,
    period_helper_ready: bool = False,
    reply_label: str | None = None,
    mail_catalog: Any = None,
    b2b_work: Any = None,
    gui_local_only: bool = False,
    has_gui_ledger: bool = False,
) -> tuple[str, str]:
    """Assemble a lean, tool-accurate system prompt mentioning ONLY registered tools."""
    is_gui_task = probe_meta.gui_mode is not None
    reg_names = set(registered_tool_names)

    persona_key, persona_block = select_domain_persona(
        instruction,
        has_web=has_web,
        has_gui=is_gui_task,
        has_xlsx=probe_meta.has_xlsx_files or ".xlsx" in instruction.lower(),
    )
    sys_prompt = load_builder_system_prompt(
        has_desktop_mcp=False,
        has_browser=False,
        domain_persona=persona_block,
    )
    sys_prompt += (
        "\n\n## Kỷ luật thực thi & Kiểm toán trước khi ghi\n"
        "- Gộp tính toán trên CPU; khi đã đủ dữ kiện cho một đầu ra, hãy ghi và đọc lại sớm (không dồn toàn bộ sang cuối giờ). "
        "Chỉ gọi `verify_artifact` khi tệp đã hoàn tất.\n"
        "- Trước mọi thao tác ghi/duyệt/từ chối/điều chỉnh không thể hoàn tác, đọc 100% danh sách mục tiêu (kể cả phân trang/bộ lọc), quy chế và phụ lục; "
        "chạy 1 script `python_exec` kiểm toán in đầy đủ bảng đối chiếu kèm `assert` từng điều khoản rồi mới ghi hàng loạt và đọc lại toàn bộ.\n"
        "- Với bài tổ chức/khôi phục/rà soát tệp trong `/app/output/`: kiểm tra mốc ngày chuỗi gói cha-con, khoảng hiệu lực & trạng thái `DA_HUY_BO`, "
        "đảm bảo 100% tệp nguồn được phân loại đủ và tạo đủ thư mục con đích trước khi gọi `verify_artifact`.\n"
    )

    if b2b_work and "b2b_orders" in reg_names:
        sys_prompt += (
            "\n## QUY TRÌNH ƯU TIÊN SỐ 1: ĐƠN HÀNG B2B (b2b_orders)\n"
            "BẮT BUỘC gọi `b2b_orders(action='sources')` NGAY Ở LƯỢT 1 (cùng `inspect_document` đọc quy chế nếu đề có nêu) "
            "TRƯỚC mọi đọc `manifest.json`/bash/OCR thủ công để lấy danh mục đúng ngày, thư mới nhất, mã khách, mã hàng và bảng giá hiện hành. "
            "Từ danh mục, gom các tệp scan được yêu cầu đối chiếu theo nhóm tệp không trùng bằng `batch_vision_read`, tối đa 80 trang/lượt, "
            "câu hỏi ngắn về SKU, số lượng, giá, nhóm hoặc trạng thái và dấu hiệu lực. "
            "Ảnh PDF nhiều trang ngắn được ghép theo số trang. Dùng `doc_table` cho vùng chưa rõ. "
            "Đối chiếu dấu hiệu lực và giữ nguyên mọi dòng đặt hợp lệ. "
            "Gọi `b2b_orders(action='plan', requests=[...], group_updates=[...], stock_updates=[...])`. "
            "Phân loại từng thư trong `latest` đúng một lần: `order`, `quote` nếu yêu cầu báo tổng tiền, "
            "hoặc `ignore` nếu chỉ hỏi giá/nhắc việc. Không cần đưa thư trong `price_only` vào `requests`. "
            "Mỗi `order`/`quote` gồm `lines [{sku,qty,quoted_price?}]` — BẮT BUỘC truyền `quoted_price` cho mọi dòng hàng có ghi đơn giá trong đơn gốc để tool phát hiện chính xác `gia_lech`. "
            "Với đơn còn giao theo CSV, chỉ truyền `reference` và `base_warehouse` đã đọc được; "
            "tool tự đọc phụ lục của thư và sổ giao, áp dụng sửa đổi và tính giá. "
            "`group_updates` nhận `{message,customer,value}` với `value` `le`, `dai ly` hoặc `du an`. "
            "`stock_updates` nhận `{message,sku,value}` với `value` `true` nếu được bán, `false` nếu ngừng. "
            "Dùng đúng thông báo hiệu lực, không lấy dòng bị đánh chéo. Khi `plan` khớp nguồn, "
            "gọi `b2b_orders(action='commit')` ngay để lưu đủ dòng, đọc lại, gửi đúng thư và lưu JSON. "
            "Chừa ít nhất 75 giây cho ghi và xác nhận. Nếu `commit` báo lỗi, đọc kết quả từng khách "
            "và dùng lại `commit` để kiểm tra các bước đã lưu; không tự POST trùng qua `python_exec`. "
            "Khi `commit` báo `answer_saved=true`, tệp đã lưu từ bộ đối chiếu, chuyển thẳng sang xác nhận.\n"
        )

    if period_helper_ready:
        sys_prompt += (
            "\nNếu quy chế phân bổ tiền hoàn theo ngày khóa sổ, dùng trong python_exec "
            "from vh_period_ledger import reconcile. Gọi reconcile(orders, adjustments, period, close_day, "
            "expected_adjustments=N) với kỳ YYYY-MM, ngày khóa sổ lấy từ quy chế và N dòng trên nguồn hoàn tiền đầy đủ. "
            "orders lấy TOÀN BỘ danh sách đơn để tra id, date theo ngày ghi nhận, group theo mã đối tượng, "
            "eligible theo điều kiện đề, gross tiền hàng cho đơn trong kỳ. adjustments là TOÀN BỘ phiếu hoàn "
            "đọc độc lập với danh sách đơn trong kỳ, mỗi dòng có id, order_id, posted_at, amount nguyên. "
            "Gọi print('PERIOD_LEDGER', kết_quả) trước khi xuất tệp. Dùng trường net và groups sau đối chiếu. "
            "Tách rõ phạm vi từng câu hỏi: nếu quy chế loại một hạng đối tượng khỏi báo cáo riêng "
            "(VD khách Nội bộ không đưa vào báo cáo khách hàng nhưng vẫn tính trong tổng toàn chuỗi), "
            "bắt buộc lọc lại `groups` theo đúng hạng/thuộc tính hợp lệ và in bảng đối chiếu (mã, hạng, net) trước khi ghi tệp. "
            "Kiểm tra carry_in và carry_out, gồm khoản của đơn kỳ trước lập sau ngày khóa sổ.\n"
        )

    doc_lines: list[str] = []
    if "inspect_document" in reg_names:
        if "batch_vision_read" in reg_names:
            doc_lines.append(
                "Dùng `inspect_document` đọc đầy đủ quy chế, điều khoản và trang cần thiết "
                "(KHÔNG gọi đồng thời ≥ 3 `inspect_document` cho PDF scan trong cùng 1 lượt vì ngữ cảnh chỉ giữ tối đa 2 ảnh — hãy dùng `batch_vision_read`)."
            )
        else:
            doc_lines.append(
                "Dùng `inspect_document` đọc đầy đủ quy chế, điều khoản và toàn bộ trang tài liệu PDF/Office cần thiết."
            )
    if "doc_catalog" in reg_names:
        doc_lines.append(
            "Khi có nhiều PDF scan (như `/app/ho_so/` ≥ 6 tệp), BẮT BUỘC gọi `doc_catalog` cho cả thư mục TRƯỚC "
            "để đối chiếu tiêu đề trên 1 ảnh và lọc đúng tệp khớp danh mục rồi mới đọc chi tiết."
        )
    if "doc_ocr" in reg_names:
        verify_tool = "`batch_vision_read`" if "batch_vision_read" in reg_names else "`view_image`/`doc_crop`"
        doc_lines.append(
            "Với trang PDF scan/ảnh chữ in, ưu tiên `doc_ocr` (CPU OCR chính thức Tesseract 5 LSTM & RapidOCR, 0 token, hỗ trợ `pages=[1,2,3,...]` tối đa 6 trang/lượt) trước. "
            f"Định tuyến theo `confidence_tier` (Tesseract >=90 / 80-89 / <80; RapidOCR >=93 / 88-92 / <88): "
            f"`CPU_TRUSTED` dùng trực tiếp 0 token; `VERIFY_FLASH` xác minh qua {verify_tool} nếu cần; "
            "`ESCALATE_PRO` (hoặc chữ viết tay mờ, con dấu đỏ, chữ ký) xác minh bằng `doc_crop`/`view_image`."
        )
    if "doc_table" in reg_names:
        fallback_ocr = "`doc_ocr(engine='rapidocr')`, " if "doc_ocr" in reg_names else ""
        doc_lines.append(
            "Với bảng scan có đường kẻ liền (bảng nhóm giá, trạng thái ngừng bán, cột dấu tích `✓`/`✗`), BẮT BUỘC ưu tiên "
            "`doc_table(path=..., page=1, checkbox_columns=[...])` — tự OCR từng ô bằng Tesseract 5 LSTM (`text`, `conf`) và phân tích dấu `tick`/`cross` kèm ảnh R/C. "
            f"Dùng `columns`, `row_offset=next_row_offset` nếu còn hàng; xác minh ô `mark=null` trên ảnh gốc. "
            f"Nếu không có lưới, chuyển sang {fallback_ocr}`doc_crop` hoặc `inspect_document`. Một bảng không thay thế đọc đủ quy chế/phụ lục."
        )
    if "doc_crop" in reg_names:
        doc_lines.append(
            "Dùng `doc_crop(path=..., page=1, box=[0,500,1000,1000])` để soi cận cảnh vùng số nhỏ/dấu/chữ ký; vùng cắt không phải bằng chứng đã đọc đủ tài liệu."
        )
    if "batch_vision_read" in reg_names:
        if probe_meta.image_file_count >= 3:
            doc_lines.append(
                f"Phát hiện {probe_meta.image_file_count} tệp ảnh: gọi `batch_vision_read(paths=[...], question='...')` theo lô sau khi lọc bằng CPU "
                "(không chạy `pdftoppm` hàng loạt trong `bash`); nếu `[COVERAGE REPORT]` báo còn phần chưa đọc, gọi tiếp danh sách còn lại."
            )
        else:
            doc_lines.append(
                "Với nhiều trang scan/ảnh cần đọc cùng lúc, dùng `batch_vision_read(paths=[...], question='...')` "
                "(không gọi Vision cho bản trùng, trang chữ rõ hoặc tệp văn bản)."
            )
    if "view_image" in reg_names and not is_gui_task:
        doc_lines.append("Chỉ gọi `view_image` riêng cho 1–2 ảnh mờ hoặc soi cận cảnh vùng nhỏ (`region`).")

    if doc_lines:
        sys_prompt += "\n\n## Tài liệu & Đọc ảnh (ưu tiên CPU)\n" + "\n".join(f"- {ln}" for ln in doc_lines) + "\n"

    if probe_meta.has_xlsx_files or ".xlsx" in instruction.lower():
        sys_prompt += (
            "\n\n## Xử lý Excel `.xlsx` (dùng `/tmp/vh_xlsx.py`, KHÔNG có `openpyxl`)\n"
            "- Khi `verify_artifact`, chỉ truyền `expected_columns` nếu đề quy định tên cột; điền vùng ô trên mẫu thì đọc lại đúng tọa độ và so từng ô. "
            "Dùng `excel_checks` nếu có tổng (VD `[{'sheet':'Bán hàng','range':'C2:C8','total_cell':'C9','require_formula':True}]`) và `expected` khi có số đối chiếu độc lập; "
            "không tự thêm công thức khi đề không yêu cầu; nếu `formulas_unverified > 0`, kiểm tra riêng các công thức còn lại.\n"
            "- Dùng `/tmp/vh_xlsx.py` trong `python_exec` (giữ nguyên 100% UTF-8 tiếng Việt, định dạng và công thức):\n"
            "  ```python\n"
            "  import sys; sys.path.insert(0, '/tmp'); import vh_xlsx\n"
            "  data = vh_xlsx.read_xlsx('/app/files/data.xlsx')  # data[sheet]['cells']['A1'], data[sheet]['rows']\n"
            "  vh_xlsx.update_xlsx_cells('/app/files/data.xlsx', '/app/output/data.xlsx', {'Sheet1': {'C2': 1500000, 'D2': 'OK'}})\n"
            "  vh_xlsx.write_new_xlsx('/app/output/moi.xlsx', {'KetQua': [['Cot1', 'Cot2'], ['A', 100]]})\n"
            "  ```\n"
            "- **TUYỆT ĐỐI KHÔNG** chạy `libreoffice --convert-to csv` vì làm hỏng dấu UTF-8 tiếng Việt."
        )
        if "làm thêm" in instruction.casefold():
            sys_prompt += (
                "\n- Tính làm thêm từ tất cả cột ngày của bảng giờ làm thêm theo chính tiêu đề sheet. "
                "Phân loại ngày thường/cuối tuần/ngày lễ theo quy chế trước khi nhân hệ số. "
                "Đối chiếu tổng giờ từng nhóm với tổng giờ nguồn cho từng mã, kể cả giờ làm thêm ngày không chấm công. "
                "In ví dụ thực tế của mỗi nhóm có giờ và kiểm tra lại từng cột tiền sau khi lưu."
            )

    if has_web and "biz_http" in reg_names:
        hosts_hint = ", ".join(probe_meta.biz_hosts) if probe_meta.biz_hosts else "shop.local / mail.local / erp.local"
        modules_hint = (
            "\n- **Module đang bật (`/api/v1/me`):** "
            + ", ".join(f"`{m}`" for m in probe_meta.web_modules)
            + " (chỉ gọi API thuộc các module đang bật; không đoán 404 các module bị tắt)"
            if probe_meta.web_modules
            else ""
        )
        routes_hint = (
            "\n- **Routes đã phát hiện ở Turn 0:** " + ", ".join(f"`{r}`" for r in probe_meta.web_routes[:45])
            if probe_meta.web_routes
            else ""
        )
        sys_prompt += (
            "\n\n## Web App nội bộ (`biz_http` + gom batch `python_exec`)\n"
            f"- Ứng dụng web nội bộ ({hosts_hint}), phiên tại `/app/.session` (bản sao bất biến `/tmp/.vh_session_backup`).{modules_hint}{routes_hint}\n"
            "- Dùng `biz_http` cho 1–2 trang đầu để khảo sát bảng và tên trường `<form>`/`<input>`.\n"
            "- Đối chiếu từng chứng từ theo mã gốc, tính chênh lệch bằng Python; với từng bản ghi (kể cả từ chối), in bằng chứng ngắn (mã, trước, quyết định, đọc lại); không in cookie.\n"
            "- **Chống timeout:** Nếu cần đọc/cập nhật **≥ 4 mục**, viết **1 script `python_exec`** dùng `urllib.request` + `urllib.parse` + `html.parser` "
            "(KHÔNG dùng regex mong manh tách bảng HTML) + header `Cookie: pathlib.Path('/tmp/.vh_session_backup').read_text().strip()` xử lý toàn bộ trong 1 lượt; "
            "khi gửi thư trên `mail.local`, xem đúng `<form action=... method=...>` thay vì đoán JSON endpoint.\n"
            "- **Gộp cập nhật API hàng loạt (`vh_batch_http`):** Khi cập nhật **≥ 4 bản ghi** trên endpoint API đã xác nhận, ưu tiên gom snapshot trạng thái gốc + ghi POST/PUT + đọc lại GET + sinh báo cáo trong **1 `python_exec`** "
            "(có thể `import sys; sys.path.insert(0, '/tmp'); import vh_batch_http` với `capture_baseline` + `execute_batch_updates`) thay vì gọi `biz_http` 20–30 lần qua nhiều lượt LLM.\n"
            "- **TUYỆT ĐỐI KHÔNG** gửi `POST`/`PUT`/`DELETE` thử nghiệm (`test`, `probe`, `amount=0`, `amount=1`) lên API nghiệp vụ để dò schema hay để cố \"hủy\" phiếu đã tạo (mọi phiếu tạo mới đều lưu vĩnh viễn vào DB chấm điểm). Luôn tính kiểm tra điều kiện quy chế (ngày hạn, chênh lệch, ngưỡng) bằng `python_exec` TRƯỚC khi gửi `POST` đầu tiên.\n"
            "- **TUYỆT ĐỐI KHÔNG** chạy `curl -b /app/.session -c /app/.session`."
        )
        if {"da_doi_gia_ban", "giu_gia_ban"} <= extract_expected_json_schema(instruction).keys():
            sys_prompt += (
                "\n- Để kiểm chứng `da_doi_gia_ban`, ưu tiên `execute_batch_updates` với `verify_url` GET từng mã. "
                "Với `biz_http` hoặc script `urllib.request`, bắt buộc GET từng mã trước ghi rồi GET lại sau lần ghi cuối. "
                "Phân nhóm mã theo `price` trước/sau."
            )
        if reply_label:
            sys_prompt += (
                f"\n- Với thư có nhãn, bắt buộc gửi từng thư bằng `biz_http` để kiểm tra dòng '{reply_label}: <giá trị>' "
                "trong body (văn bản thuần, không Markdown, không đặt trong tiêu đề). Đọc lại thư đã gửi theo người nhận và `in_reply_to`, so khớp nguyên dòng."
            )
        if mail_catalog and "mailbox_inventory" in reg_names:
            sys_prompt += (
                "\n- Nếu có `manifest_path`, đọc JSON bằng `python_exec` để lọc ngày/loại thư/tệp đính kèm trước khi tải lại thư hay đọc ảnh; "
                "dùng `mailbox_inventory` cho danh mục ngắn hoặc thư riêng, đọc CSV/XLSX/PDF có chữ bằng CPU trước."
            )

    if is_gui_task and "desktop_gui" in reg_names:
        res_hint = (
            "1280x720 (HTTP gui.local:8000)"
            if probe_meta.gui_mode == "http_8000"
            else f"1280x800 (X11 DISPLAY={probe_meta.gui_display})"
        )
        sys_prompt += (
            f"\n\n## Desktop GUI (`desktop_gui` — {res_hint})\n"
            "- Ứng dụng chạy trong màn hình desktop ảo, **TUYỆT ĐỐI KHÔNG** thử `curl`/`urllib`/`socket` truy cập `erp.local` hay `gui.local` từ `bash`/`python_exec` (mạng container bị cô lập, mất lượt vô ích); mọi dữ liệu app chỉ đọc qua ảnh `desktop_gui`.\n"
            "- Bắt đầu bằng `desktop_gui(action='screenshot')`. Không suy ra đã lưu chỉ từ thay đổi pixel.\n"
            "- **Giữ trí nhớ xuyên lượt:** Khi đọc quy chế hoặc chi tiết chứng từ/đơn hàng trên màn hình, **luôn ghi tóm tắt ngắn các điều khoản/số liệu vừa đọc ngay vào nội dung tin nhắn (`content`)** cùng lúc gọi thao tác tiếp theo (không chỉ ghi trong suy nghĩ nội bộ) để giữ nguyên trí nhớ khi ảnh cũ bị ẩn.\n"
            "- **Ghi chú gọn (`/tmp/gui_notes.json`):** Chỉ ghi 1 lần sau khi đọc xong quy chế PDF (Điều 1–5, mã lý do, công thức) — KHÔNG ghi đè lặp lại toàn bộ file nhiều lần qua `write_file`; dùng `python_exec` tính cộng dồn theo thứ tự thời gian TRƯỚC khi bấm Duyệt/Từ chối.\n"
            "- **Gom thao tác lặp (`batch`):** Khi đã biết tọa độ trên màn hình (lọc lại danh sách dropdown→chọn mục→bấm Lọc, hoặc chọn Duyệt/Từ chối→nhập mã lý do→bấm Lưu), **BẮT BUỘC gom 2–4 thao tác chắc chắn vào 1 lệnh `batch(actions=[...])`** thay vì gửi từng click lẻ để tiết kiệm quota; đo bảng bằng `screenshot(observation='local', region=[x1,y1,x2,y2])`; ưu tiên `desktop_gui` thay cho chụp ảnh thủ công qua `bash`.\n"
        )
        if gui_local_only:
            sys_prompt += "Chế độ local chặn mọi ảnh đính kèm. Chỉ phân tích CPU, không đoán chữ hay vị trí nút.\n"
        else:
            if probe_meta.gui_mode == "http_8000":
                sys_prompt += (
                    "- Trên `http_8000` (`1280x720`), `screenshot(observation='full')` đã hiển thị rõ chữ trình duyệt: "
                    "**KHÔNG lặp `zoom_region` khi cuộn đọc quy chế/bảng** và **KHÔNG spam `ctrl+minus`/`ctrl+=`** (chỉ dùng tối đa 2–3 lần `zoom_region` cả bài khi cần soi con dấu/chữ ký/số nhỏ). "
                    "Đọc quy chế PDF bằng `screenshot(observation='full')` + `scroll(dy=3)` (`dy > 0` cuộn xuống, `dy < 0` cuộn lên; trên PDF 1 trang dùng `dy=3` để không trượt quá xuống khoảng trắng cuối trang; hoặc `key: ['Page_Down']` nếu nhiều trang) trong ≤ 4 lượt rồi chuyển NGAY sang tab nghiệp vụ (nhấn chính xác tọa độ tab trên thanh trình duyệt, lọc/chọn đúng các mục cần xử lý trong phạm vi đề, chỉ tra đúng đối tượng liên quan — không duyệt lan man toàn bộ danh sách) để thực hiện Duyệt/Từ chối (cuộn xuống nút lưu trên trang web dài bằng `scroll(dy=6)` hoặc `key: ['End']`); "
                    "sau giao dịch cuối gọi `screenshot(observation='full')` đối chiếu toàn cảnh trước khi tính tổng.\n"
                )
            else:
                sys_prompt += (
                    "- **Đọc PDF quy chế trong ≤ 5 lượt:** Bấm thu nhỏ `-` hoặc click vùng PDF rồi dùng `key: ['Page_Down']` (không cuộn chuột nhỏ 10–30 lần); ghi nguyên văn vào `/tmp/gui_notes.json` rồi chuyển ngay sang tab ứng dụng.\n"
                    "- Ảnh toàn cảnh có lưới 1:1; **KHÔNG lặp `zoom_region` khi cuộn đọc quy chế/bảng** (chỉ dùng `zoom_region(x1,y1,x2,y2)` soi số nhỏ/dấu/chữ ký); "
                    "sau giao dịch cuối gọi `screenshot(observation='full')` đối chiếu toàn cảnh trước khi tính tổng.\n"
                )
            if probe_meta.gui_mode == "x11_99":
                sys_prompt += (
                    "Nếu cửa sổ bảng bị cắt cột trên X11, gọi `desktop_gui(action='maximize_window')` trước. "
                    "Đọc nhóm 1–2 dòng bằng `desktop_gui(action='inspect_panel', region=[x1,y1,x2,y2], list_region=[l,t,r,b], targets=[[x,y], [x,y]])` "
                    "để chọn dòng và ghép ảnh chứng từ trong 1 lượt, so khớp mã trên ảnh rồi chuyển phiếu còn thiếu.\n"
                )
            if has_gui_ledger and "gui_ledger" in reg_names:
                sys_prompt += (
                    "Ngay sau ảnh toàn cảnh danh sách gọi `gui_ledger(action='start', frame_id, rows=[{id,amount}])` cho toàn bộ mã đúng phạm vi đề "
                    "(nếu ứng dụng không có bảng mã và số tiền nguyên, bỏ qua `gui_ledger` và đối chiếu trực tiếp bằng ảnh toàn cảnh `desktop_gui`). "
                    "Sau khi thao tác và chụp toàn cảnh mới, gọi `gui_ledger(action='verify', frame_id, rows=[{id,amount,status,reason}])` rồi ghi kết quả theo `approved_amount`/`rejected_count` sau khi hết `missing`.\n"
                )

    return persona_key, sys_prompt


def _parse_vnpt_models(default_model: str) -> tuple[str, str, str]:
    """Resolve (v-flash, v-swift, v-pro) from VNPTAI_MODELS env var without hardcoding."""
    raw = os.environ.get("VNPTAI_MODELS", "")
    names = [m.strip() for m in raw.split(",") if m.strip()]
    by_short = {m.split("/")[-1].lower(): m for m in names}

    swift = by_short.get("v-swift") or (names[0] if names else default_model)
    flash = by_short.get("v-flash") or swift
    pro = by_short.get("v-pro") or swift
    return flash, swift, pro


class _TrajectoryRecorder:
    """Atomically persists `self.logs_dir / trajectory.json` after EVERY LLM response (Track 2 mandatory)."""

    def __init__(self, logs_dir: Path, agent_name: str, agent_version: str) -> None:
        self._path = logs_dir / "trajectory.json"
        self._steps: list[dict[str, Any]] = []
        self._meta = {
            "schema_version": "vnpt-track2-v1",
            "agent": agent_name,
            "version": agent_version,
        }

    def record(self, resp: LLMResponse) -> None:
        step_entry = {
            "step": len(self._steps) + 1,
            "timestamp": round(time.time(), 3),
            "model": resp.model,
            "tier": resp.tier.value,
            "response_id": resp.response_id,
            "finish_reason": resp.finish_reason,
            "content": resp.text,
            "reasoning_content": resp.reasoning_content,
            "tool_calls": [
                {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                for tc in resp.tool_calls
            ],
            "usage": {
                "prompt_tokens": resp.usage.input_tokens,
                "completion_tokens": resp.usage.output_tokens,
                "total_tokens": resp.usage.total_tokens,
            },
            "latency_ms": round(resp.latency_ms, 1),
        }
        self._steps.append(step_entry)
        self._flush()

    def _flush(self) -> None:
        payload = {**self._meta, "steps": self._steps}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._path)


async def _probe_remote_container(
    environment: BaseEnvironment,
    *,
    skip_xlsx_upload: bool = False,
) -> tuple[EnvironmentInfo, _RemoteProbeMeta]:
    """Single fast Turn-0 container probe via environment.upload_file() + environment.exec() (0 LLM tokens).

    - Uploads zero-dependency `/tmp/vh_xlsx.py` via Harbor `upload_file` (skipped if already staged by `setup()`).
    - Keeps the task's recovery copy readable only by the container user.
    - Snapshots SHA-256 hashes of `/app/files/*` into `/tmp/.vh_files_manifest.json` (read-only gate guardrail).
    - Detects internal Biz App hosts (`*.local` in `/etc/hosts`).
    - Detects BOTH GUI backends strictly: `http_8000` (`/app/.gui_token`) OR active X11 socket (`/tmp/.X11-unix/X*`).
      NEVER trusts `ENV DISPLAY=:99` without an active X11 socket!
    """
    if not skip_xlsx_upload:
        try:
            await environment.upload_file(source_path=_XLSX_HELPER_PATH, target_path="/tmp/vh_xlsx.py")
        except Exception as exc:
            logger.warning("Failed to upload /tmp/vh_xlsx.py (%s); continuing with inline fallback.", exc)

    b64 = base64.b64encode(_TURN0_PROBE_SCRIPT.encode("utf-8")).decode("ascii")
    meta = _RemoteProbeMeta()
    top_files: list[str] = []
    tools: list[str] = ["python3"]
    has_out = False
    try:
        res = await environment.exec(
            command=f"PYTHONIOENCODING=utf-8 python3 -c \"import base64; exec(base64.b64decode('{b64}').decode())\"",
            timeout_sec=15,
        )
        lines = [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]
        if not lines:
            raise ValueError(f"Empty probe stdout (rc={getattr(res, 'return_code', '?')}, stderr={str(getattr(res, 'stderr', ''))[:200]})")
        data = json.loads(lines[-1])
        meta.probe_ok = True
        top_files = list(data.get("files", []))
        has_out = bool(data.get("has_output", False))
        meta.has_session = bool(data.get("has_session", False))
        meta.biz_hosts = list(data.get("biz_hosts", []))
        meta.web_modules = list(data.get("web_modules", []))
        meta.web_routes = _prioritize_web_routes(
            list(data.get("web_routes", [])),
            meta.web_modules,
            limit=45,
        )
        meta.gui_mode = data.get("gui_mode")
        meta.gui_display = str(data.get("gui_display") or ":99")
        meta.has_xlsx_files = bool(data.get("has_xlsx", False))
        meta.has_vh_xlsx = bool(data.get("has_vh_xlsx", False))
        meta.has_vh_batch_http = bool(data.get("has_vh_batch_http", False))
        if skip_xlsx_upload and not meta.has_vh_xlsx:
            try:
                await environment.upload_file(source_path=_XLSX_HELPER_PATH, target_path="/tmp/vh_xlsx.py")
                meta.has_vh_xlsx = True
            except Exception as exc:
                logger.warning("Fallback upload of /tmp/vh_xlsx.py failed (%s).", exc)
        meta.image_file_count = int(data.get("img_count", 0) or 0)
        meta.pdf_count = int(data.get("pdf_count", 0) or 0)
        meta.office_doc_count = int(data.get("office_doc_count", 0) or 0)
        tools = list(data.get("tools", tools))
        py_pkgs = list(data.get("py_pkgs", []))
        tools.append("py_pkgs:" + (",".join(py_pkgs) if py_pkgs else "stdlib_only(urllib.request/html.parser/json/csv/re) + /tmp/vh_xlsx.py"))
        if meta.has_session:
            tools.append("biz_http(cookie:/app/.session đã sao lưu an toàn)")
        if meta.biz_hosts:
            tools.append("biz_hosts:" + ",".join(meta.biz_hosts))
        if meta.web_modules:
            tools.append("active_modules:" + ", ".join(meta.web_modules))
        if meta.web_routes:
            tools.append("discovered_routes:" + ", ".join(meta.web_routes[:45]))
        if meta.gui_mode == "http_8000":
            tools.append("desktop_gui(http://gui.local:8000 1280x720)")
        elif meta.gui_mode == "x11_99":
            tools.append(f"desktop_gui(X11 DISPLAY={meta.gui_display} 1280x800)")
    except Exception as exc:
        meta.probe_ok = False
        meta.probe_error = str(exc)[:300]
        logger.warning("Remote Turn-0 probe failed (%s); continuing with defaults.", exc)

    has_gui = meta.gui_mode is not None
    display_val = (
        "http://gui.local:8000 (1280x720)"
        if meta.gui_mode == "http_8000"
        else (f"X11 {meta.gui_display} (1280x800)" if meta.gui_mode == "x11_99" else "")
    )
    env_info = EnvironmentInfo(
        os_name="Linux (Track 2 Docker)",
        cwd="/app",
        has_display=has_gui,
        display_value=display_val,
        has_computer_use_linux=False,
        has_chromium=False,
        output_dir_exists=has_out,
        output_dir_path="/app/output",
        top_level_files=top_files,
        listening_ports=[8080] if (meta.has_session or meta.biz_hosts) else [],
        available_tools=tools,
    )
    return env_info, meta


class VNPTBuilderHarborAgent(BaseAgent):
    """Official Track 2 Harbor Agent powered by VNPT Builder Harness v0.4."""

    MODEL_CONNECTION = Terminus2.MODEL_CONNECTION
    capabilities = AgentCapabilities(base_url=True)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._setup_uploaded: set[str] = set()

    @staticmethod
    def name() -> str:
        return "vnpt-builder-harness"

    def version(self) -> str | None:
        return __version__

    async def setup(self, environment: BaseEnvironment) -> None:
        """Pre-stage static Python helper scripts in `/tmp/` using Harbor's 360s setup budget.

        Strictly follows BTC Track 2 ruling: static tool preparation only —
        ZERO reading of `/app/files`, ZERO task inspection, ZERO LLM calls.
        """
        if not hasattr(self, "_setup_uploaded"):
            self._setup_uploaded = set()
        static_helpers = (
            (_XLSX_HELPER_PATH, "/tmp/vh_xlsx.py"),
            (_OFFLINE_WORKER_PATH, _OFFLINE_WORKER_REMOTE),
            (Path(period_ledger.__file__), "/tmp/vh_period_ledger.py"),
            (_BATCH_HTTP_HELPER_PATH, "/tmp/vh_batch_http.py"),
            (_VERIFIER_PROBE_HELPER_PATH, "/tmp/vh_verifier_probe.py"),
        )
        for src, dst in static_helpers:
            if not src.is_file():
                logger.warning("setup(): static helper missing on host: %s", src)
                continue
            try:
                async with asyncio.timeout(15):
                    await environment.upload_file(source_path=src, target_path=dst)
                self._setup_uploaded.add(dst)
            except Exception as exc:
                logger.warning(
                    "setup(): failed to pre-upload %s -> %s (%s); will fallback in run().",
                    src.name,
                    dst,
                    exc,
                )

    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        started = time.monotonic()
        if not hasattr(self, "_setup_uploaded"):
            self._setup_uploaded = set()
        uploaded = self._setup_uploaded

        async def _ensure_verifier_probe_uploaded() -> None:
            if "/tmp/vh_verifier_probe.py" in uploaded:
                return
            try:
                async with asyncio.timeout(5):
                    await environment.upload_file(
                        source_path=_VERIFIER_PROBE_HELPER_PATH,
                        target_path="/tmp/vh_verifier_probe.py",
                    )
                uploaded.add("/tmp/vh_verifier_probe.py")
            except Exception as exc:
                logger.warning("verifier_probe fallback upload failed (%s); continuing.", exc)

        base_url = self.model_connection.resolved_base_url
        api_key = self.model_connection.api_key
        default_model = self.model_connection.model_id or "vnptai-hackathon-2026/v-swift"
        model_flash, model_swift, model_pro = _parse_vnpt_models(default_model)

        routing_profile = os.getenv("VNPT_ROUTING_PROFILE", "public").strip().lower()
        default_tier = "swift" if routing_profile == "private" else "pro"
        gateway_stream = os.getenv("VNPT_GATEWAY_STREAM", "false").strip().lower() in ("1", "yes", "true", "on")
        pro_routine_effort = os.getenv("VNPT_PRO_ROUTINE_EFFORT", "off").strip().lower()
        critic_reasoning_effort = os.getenv("VNPT_CRITIC_REASONING_EFFORT", "off").strip().lower()
        swift_enable_thinking = os.getenv("VNPT_SWIFT_ENABLE_THINKING", "true").strip().lower() in ("1", "yes", "true", "on")
        cfg = HarnessConfig(
            base_url=base_url,
            api_key=api_key,
            model_flash=model_flash,
            model_swift=model_swift,
            model_pro=model_pro,
            orchestrator_context_window=64_000,
            reader_context_window=128_000,
            compaction_trigger_ratio=0.55,  # Compact at ~35.2K so multi-step GUI/web facts survive while staying safely inside 64K
            compaction_target_ratio=0.30,   # Retain ~19.2K recent turns + pinned Turn-0 + pinned TaskContract
            temperature=0.0,
            max_response_tokens=8192,
            max_images_in_context=2,
            max_turns=70,
            swift_enable_thinking=swift_enable_thinking,
            default_orchestrator_tier=default_tier,  # public: Pro-first; private: Swift default + Pro planning/recovery/Critic (optimizes 1:2:4 token score & 3/3 stability)
            gateway_stream=gateway_stream,
            pro_routine_effort=pro_routine_effort,
            pro_deep_effort="medium",         # Deep reasoning on Turn 1, error/stuck recovery & high-stakes vision
            critic_reasoning_effort=critic_reasoning_effort,
            task_timeout_seconds=585.0,       # Leave 15s safety margin under 600s BTC limit
            warn_at_seconds=450.0,            # 7m30s: remind to finish required mutations & readbacks without skipping them
            wrapup_at_seconds=520.0,          # 8m40s: leave ~65s for final write, read-back, and Critic
            enable_browser_tool=False,
            enable_desktop_mcp="false",
            enable_critic=True,
            max_critic_cycles=1,
            cwd=Path("/app"),
            log_dir=self.logs_dir,
        )

        recorder = _TrajectoryRecorder(self.logs_dir, self.name(), __version__)
        raw_pq = os.getenv("VNPT_PRIVATE_QUOTA", "").strip().lower()
        if raw_pq in ("0", "no", "false", "off"):
            private_quota = False
        elif raw_pq in ("1", "yes", "true", "on"):
            private_quota = True
        else:
            private_quota = routing_profile == "private"
        minute_budget = MinuteBudget.for_private() if private_quota else MinuteBudget.for_public()
        gateway = OpenAIGatewayProvider(
            base_url=cfg.base_url,
            api_key=cfg.api_key,
            temperature=cfg.temperature,
            max_retries=6,
            request_timeout=90.0,
            min_call_interval_sec=0.0,  # No legacy process-wide per-model pacer on private tasks.
            cooldown_interval_sec=3.0,
            cooldown_duration_sec=35.0,
            on_response=recorder.record,
            minute_budget=minute_budget,
            default_stream=cfg.gateway_stream,
        )
        router = ThreeTierRouter(cfg, gateway, deadline_monotonic=started + cfg.task_timeout_seconds)

        try:
            async with asyncio.timeout(12):
                env_info, probe_meta = await _probe_remote_container(
                    environment,
                    skip_xlsx_upload="/tmp/vh_xlsx.py" in uploaded,
                )
        except TimeoutError:
            env_info = EnvironmentInfo(
                os_name="Linux", cwd="/app", has_display=False, display_value="",
                has_computer_use_linux=False, has_chromium=False,
                output_dir_exists=False, output_dir_path="/app/output",
            )
            probe_meta = _RemoteProbeMeta(probe_error="Probe timeout")
        if probe_meta.gui_mode is not None:
            cfg.max_turns = 70
            # On http_8000 browser GUI, spatial grounding & multi-step PDF/ERP rules degrade
            # sharply with reasoning_effort=None (causes zoom spam & ID hallucinations); enable
            # "low" routine effort unless explicitly overridden via VNPT_PRO_ROUTINE_EFFORT.
            if probe_meta.gui_mode == "http_8000" and "VNPT_PRO_ROUTINE_EFFORT" not in os.environ:
                cfg.pro_routine_effort = "low"
        contract = TaskContract()
        registry = ToolRegistry()
        state = TaskState(started + cfg.task_timeout_seconds, telemetry=gateway.telemetry)
        b2b_config = _safe_b2b_configuration(instruction) if probe_meta.gui_mode is None else None
        b2b_work = None

        # Register the 6 lean core remote tools (all via environment.exec)
        from vnpt_harness.core.action_policy import ActionPolicyLedger

        action_ledger = ActionPolicyLedger(task_id=self.logs_dir.name)
        is_gui_task = probe_meta.gui_mode is not None
        has_web = probe_meta.has_session or bool(probe_meta.biz_hosts)
        expected_paths_init, _ = instruction_requires_output(instruction)
        observe_price_requests = has_web and not is_gui_task and (
            {"da_doi_gia_ban", "giu_gia_ban"} <= extract_expected_json_schema(instruction).keys()
        )
        registry.register(UpdateTaskPlanTool(contract))
        registry.register(RemoteVerifyArtifactTool(environment))
        registry.register(RemotePythonTool(environment, gui_mode=is_gui_task, observe_price_requests=observe_price_requests))
        registry.register(RemoteBashTool(environment, gui_mode=is_gui_task))
        registry.register(RemoteReadFileTool(environment))
        writer = RemoteWriteFileTool(environment, expected_output_paths=expected_paths_init)
        registry.register(writer)

        # Attach offline document worker before Turn-0 memory profiling (0 LLM tokens)
        offline_worker = OfflineDocumentWorker(environment, preloaded=_OFFLINE_WORKER_REMOTE in uploaded)
        state.memory.worker = offline_worker
        state.inventory = await prepare(state, instruction, probe_meta, started)

        # Only register biz_http when the main container actually hosts internal web auth/hosts
        folded_task = fold(instruction)
        period_helper_ready = False
        if has_web and ("doanh so thuan" in folded_task or
                        ("khoa so" in folded_task and "hoan tien" in folded_task)):
            if "/tmp/vh_period_ledger.py" in uploaded:
                period_helper_ready = True
                state.counters["period_helper_ready"] += 1
            else:
                try:
                    async with asyncio.timeout(5):
                        await environment.upload_file(
                            source_path=Path(period_ledger.__file__),
                            target_path="/tmp/vh_period_ledger.py",
                        )
                    period_helper_ready = True
                    state.counters["period_helper_ready"] += 1
                except Exception as exc:
                    state.counters["period_helper_unavailable"] += 1
                    logger.warning("period_ledger upload failed (%s); failing open.", exc)
        reply_label = _safe_required_label(instruction)
        mail_catalog = None
        period_expected = None
        if has_web:
            await _ensure_verifier_probe_uploaded()
            if "/tmp/vh_batch_http.py" not in uploaded and not probe_meta.has_vh_batch_http:
                try:
                    async with asyncio.timeout(5):
                        await environment.upload_file(
                            source_path=_BATCH_HTTP_HELPER_PATH,
                            target_path="/tmp/vh_batch_http.py",
                        )
                    probe_meta.has_vh_batch_http = True
                except Exception as exc:
                    logger.warning("batch_http fallback upload failed (%s); continuing.", exc)
            biz = RemoteBizHttpTool(environment, reply_label=reply_label, action_ledger=action_ledger)
            registry.register(biz)
            if period_helper_ready:
                period_expected = await _safe_period_audit(instruction, state, biz)
            state.prep_s = time.monotonic() - started
            if probe_meta.gui_mode is None and os.getenv("VNPT_MAIL_PREFETCH", "1") != "0":
                try:
                    seeds = mailbox_seeds(instruction, probe_meta.web_routes)
                    if seeds:
                        mail_catalog = MailboxInventory(biz, seeds, state)
                        state.inventory += await mail_catalog.prime()
                        state.prep_s = time.monotonic() - started
                        registry.register(mail_catalog)
                except Exception as exc:
                    logger.warning("Mailbox prefetch failed (%s); failing open.", exc)
                    mail_catalog = None
                if (
                    b2b_config
                    and mail_catalog
                    and mail_catalog.snapshot
                    and mail_catalog.snapshot.get("listing_seen")
                    and not mail_catalog.snapshot.get("errors")
                ):
                    try:
                        b2b_work = B2BOrders(
                            b2b_config,
                            mail_catalog,
                            state,
                            RemoteBizHttpTool(environment, max_output_chars=200_000, action_ledger=action_ledger),
                            writer,
                        )
                        registry.register(b2b_work)
                        state.inventory = (
                            "[B2B CHUYÊN DỤNG ĐÃ SẴN SÀNG] BẮT BUỘC gọi b2b_orders(action='sources') NGAY Ở LƯỢT 1 "
                            "(cùng inspect_document đọc quy chế nếu đề có nêu) TRƯỚC mọi đọc manifest.json/bash/OCR thủ công.\n"
                            + state.inventory
                        )
                    except Exception as exc:
                        logger.warning("B2BOrders initialization failed (%s); failing open.", exc)
                        b2b_work = None

        gui_local_only = os.getenv("VNPT_GUI_LOCAL_ONLY", "").strip().lower() in ("1", "yes", "true", "on")
        if probe_meta.gui_mode is not None:
            # A temporary image may itself be a screenshot. Keep this per-task and apply to all tiers.
            gateway.allow_image_attachments = not gui_local_only
            gui = RemoteUnifiedGuiTool(
                environment,
                mode=probe_meta.gui_mode,
                display=probe_meta.gui_display,
                local_only=gui_local_only,
                prefer_full_view=True,  # Always return 1:1 gridded full-screen + crosshair (delta offset crops blind VLMs on X11!)
            )
            registry.register(gui)
            ledger = _configure_gui_ledger(
                gui,
                state,
                folded_task,
                gui_mode=probe_meta.gui_mode,
                gui_local_only=gui_local_only,
            )
            if ledger is not None:
                state.gui_ledger = ledger
                registry.register(state.gui_ledger)

        # Data-driven dynamic document / OCR / vision tool registration
        ocr_dir = default_tessdata_dir() if (not is_gui_task and available_ocr_engines()) else None
        mail_attachments = _count_mail_attachments(mail_catalog)
        doc_profile = _register_dynamic_document_tools(
            registry,
            environment,
            router=router,
            state=state,
            probe_meta=probe_meta,
            has_web=has_web,
            is_gui_task=is_gui_task,
            ocr_dir=ocr_dir,
            b2b_config=b2b_config,
            mail_attachments=mail_attachments,
            worker=offline_worker,
            worker_preloaded=_OFFLINE_WORKER_REMOTE in uploaded,
        )

        reg_names = {s.name for s in registry.list_specs()}
        persona_key, sys_prompt = _build_harbor_system_prompt(
            instruction,
            probe_meta,
            reg_names,
            has_web=has_web,
            period_helper_ready=period_helper_ready,
            reply_label=reply_label,
            mail_catalog=mail_catalog,
            b2b_work=b2b_work,
            gui_local_only=gui_local_only,
            has_gui_ledger=state.gui_ledger is not None,
        )

        require_runtime_price_evidence = has_web and probe_meta.gui_mode is None
        require_outbox_mail = bool(
            any(
                phrase in folded_task
                for phrase in ("gui thu", "tra loi thu", "gui email", "tra loi email", "gui phan hoi qua thu")
            )
            and ("khong gui thu" not in folded_task)
            and (has_web or is_gui_task)
        )
        require_doc_type_codes = bool("ma loai" in folded_task)

        async def _remote_verifier_probe() -> dict[str, Any]:
            await _ensure_verifier_probe_uploaded()
            expected_paths, mentions_out = instruction_requires_output(instruction)
            expected_schema = extract_expected_json_schema(instruction)
            forbid_input_edits = instruction_forbids_input_edits(instruction)
            py = (
                "import json, sys; sys.path.insert(0, '/tmp'); import vh_verifier_probe as vp\n"
                f"out = vp.run_stage_a_probe("
                f"expected_paths={expected_paths!r}, "
                f"mentions_out={mentions_out!r}, "
                f"expected_schema={expected_schema!r}, "
                f"forbid_input_edits={forbid_input_edits!r}, "
                f"period_expected={period_expected!r}, "
                f"require_runtime_price_evidence={require_runtime_price_evidence!r}, "
                f"require_outbox_mail={require_outbox_mail!r}, "
                f"require_doc_type_codes={require_doc_type_codes!r})\n"
                "print('__STAGE_A_JSON__' + json.dumps(out, ensure_ascii=False))\n"
            )
            b64 = base64.b64encode(py.encode("utf-8")).decode("ascii")
            res = await environment.exec(
                command=f"PYTHONIOENCODING=utf-8 python3 -c \"import base64; exec(base64.b64decode('{b64}').decode())\"",
                timeout_sec=15,
            )
            result = parse_remote_stage_a_output(
                getattr(res, "return_code", None),
                getattr(res, "stdout", None),
                getattr(res, "stderr", None),
            )
            if b2b_work and getattr(getattr(b2b_work, "app", None), "progress", None):
                if not b2b_work.saved:
                    result["issues"].append("Luồng B2B chưa xác nhận lưu đủ đơn, thư và đầu ra đã đối chiếu.")
                else:
                    counts = {k: v for k, v in state.counters.items() if k.startswith("b2b_")}
                    result["evidence_blocks"].append("B2B đọc lại đơn, dòng hàng và thư đã lưu: " + json.dumps(counts))
            return result

        async def _remote_snapshot_restorer() -> dict[str, Any]:
            await _ensure_verifier_probe_uploaded()
            expected_paths, mentions_out = instruction_requires_output(instruction)
            expected_schema = extract_expected_json_schema(instruction)
            py = (
                "import json, sys; from pathlib import Path; sys.path.insert(0, '/tmp'); import vh_verifier_probe as vp\n"
                f"res = vp._restore_verified_snapshot_dir("
                f"Path('/app/output'), Path('/tmp/.vh_verified_snapshot'), Path('/out/db_diff.jsonl'), "
                f"expected_paths={expected_paths!r}, mentions_out={mentions_out!r}, "
                f"expected_schema={expected_schema!r}, period_expected={period_expected!r}, "
                f"require_runtime_price_evidence={require_runtime_price_evidence!r})\n"
                "print('__SNAP_RESTORE_JSON__' + json.dumps(res, ensure_ascii=False))\n"
            )
            b64 = base64.b64encode(py.encode("utf-8")).decode("ascii")
            res = await environment.exec(
                command=f"PYTHONIOENCODING=utf-8 python3 -c \"import base64; exec(base64.b64decode('{b64}').decode())\"",
                timeout_sec=10,
            )
            lines = [ln.strip() for ln in (getattr(res, "stdout", None) or "").splitlines() if ln.strip()]
            for ln in reversed(lines):
                if ln.startswith("__SNAP_RESTORE_JSON__"):
                    return json.loads(ln[len("__SNAP_RESTORE_JSON__") :])
            return {"restored": False, "reason": "no_restore_output"}

        trace_file = self.logs_dir / "harness_trace.jsonl"
        loop_kwargs: dict[str, Any] = {
            "config": cfg,
            "router": router,
            "tools": registry,
            "system_prompt": sys_prompt,
            "contract": contract,
            "trace_file": trace_file,
            "remote_stage_a_checker": _remote_verifier_probe,
            "agent_version": __version__,
            "state": state,
            "probe_diagnostics": {
                "probe_ok": probe_meta.probe_ok,
                "probe_error": probe_meta.probe_error,
                "has_session": probe_meta.has_session,
                "biz_hosts": probe_meta.biz_hosts,
                "web_modules": probe_meta.web_modules,
                "web_routes_count": len(probe_meta.web_routes),
                "gui_mode": probe_meta.gui_mode,
                "has_vh_xlsx": probe_meta.has_vh_xlsx,
                "has_vh_batch_http": probe_meta.has_vh_batch_http,
                "image_file_count": doc_profile["img_count"],
                "pdf_count": doc_profile["pdf_count"],
                "office_doc_count": doc_profile["office_doc_count"],
                "has_visual_pdf": doc_profile["has_visual_pdf"],
                "registered_tools": sorted(reg_names),
                "persona": persona_key,
            },
        }
        loop_sig = inspect.signature(BuilderAgentLoop.__init__)
        if "remote_snapshot_restorer" in loop_sig.parameters:
            loop_kwargs["remote_snapshot_restorer"] = _remote_snapshot_restorer
        if "action_ledger" in loop_sig.parameters:
            loop_kwargs["action_ledger"] = action_ledger
        loop = BuilderAgentLoop(**loop_kwargs)

        try:
            report = await loop.run(instruction, env_info=env_info, started=started)
            if not report.success_exit and "remote_snapshot_restorer" not in loop_kwargs:
                try:
                    async with asyncio.timeout(10):
                        snap_res = await _remote_snapshot_restorer()
                    if isinstance(snap_res, dict) and snap_res.get("restored"):
                        logger.warning(
                            "Restored Stage-A-verified output snapshot after non-passing exit: %s",
                            snap_res.get("restored_files"),
                        )
                except Exception as exc:
                    logger.debug("Post-run snapshot restore check skipped (%s).", exc)
        finally:
            state.memory.db.close()

        # Populate Harbor AgentContext token metrics
        context.n_input_tokens = int(report.token_summary.get("total_input_tokens", 0))
        context.n_output_tokens = int(report.token_summary.get("total_output_tokens", 0))
