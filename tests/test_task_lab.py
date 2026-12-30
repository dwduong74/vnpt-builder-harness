"""Regression tests for censored historical reports and one isolated Track2 trial."""

import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import task_lab as lab
from vnpt_harness import __version__
from vnpt_harness.config import HarnessConfig
from vnpt_harness.core.guards import TimeBudgetGuard
from vnpt_harness.core.loop import BuilderAgentLoop
from vnpt_harness.core.plan_state import TaskContract
from vnpt_harness.core.verifier import TwoStageVerifier
from vnpt_harness.llm.router import CriticVerdict, ThreeTierRouter
from vnpt_harness.tools.registry import ToolRegistry
from vnpt_harness.tools.shell_and_files import WriteFileTool
from vnpt_harness.types import LLMResponse, TokenUsage, ToolCall

TASK = "d1.example.s0100"


def trace(stage, version=__version__):
    return "\n".join(map(json.dumps, [
        {"event": "run_start", "version": version},
        {"event": "tool_result", "turn": 2, "tool": "bash", "output_preview": "do not export"},
        {"event": "two_stage_verifier", "stage": stage, "passed": True, "turn": 3},
        {"event": "run_end", "report": {"stop_reason": "completed", "verification_status": "verified_pass"}},
    ]))


def test_zip_skip_is_not_a_pass(tmp_path):
    path = tmp_path / "batch.zip"
    with zipfile.ZipFile(path, "w") as z:
        base = f"job/{TASK}__Abc1234/"
        z.writestr(base + "agent/harness_trace.jsonl", trace("bypassed", "0.6.0"))
        z.writestr(base + "agent/trajectory.json", "not JSON")
        z.writestr(base + "result.json", "not JSON")
    row, = lab.audit(path)
    assert row["reasons"] == "no_critic"
    assert "do not export" not in str(row)


def test_interrupted_and_malformed():
    row = lab.diagnose(TASK, [b"{"])
    assert {"bad_trace", "interrupted"} <= set(row["reasons"].split())


@pytest.mark.parametrize("group,score,expected", [("examples", 1.0, 0), ("examples", 0.25, 1), ("public", None, 0)])
@pytest.mark.parametrize("gui_local_only", [False, True])
def test_single_job(tmp_path, monkeypatch, group, score, expected, gui_local_only):
    monkeypatch.delenv("VNPT_GUI_LOCAL_ONLY", raising=False)
    monkeypatch.setattr(lab, "KIT", tmp_path)
    task = tmp_path / "tasks" / group / TASK
    task.mkdir(parents=True)

    def fake(cmd, *, cwd, env, check):
        assert Path(cmd[cmd.index("-p") + 1]) == task
        assert cmd[1] == "run" and cmd[cmd.index("-k") + 1] == cmd[cmd.index("-n") + 1] == "1"
        assert cwd == tmp_path / ".task-lab" and env["PYTHONPATH"] == str(lab.ROOT / "src")
        assert env.get("VNPT_GUI_LOCAL_ONLY") == ("1" if gui_local_only else None)
        trial = Path(cmd[cmd.index("-o") + 1]) / cmd[-1] / (TASK + "__Abc1234")
        (trial / "agent").mkdir(parents=True)
        (trial / "result.json").touch()
        (trial / "agent/trajectory.json").touch()
        (trial / "agent/harness_trace.jsonl").write_text(trace("stage_b"))
        if score is not None:
            (trial / "verifier").mkdir()
            (trial / "verifier/reward.txt").write_text(str(score))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(lab.subprocess, "run", fake)
    assert lab.run_one(TASK, gui_local_only=gui_local_only) == expected
    assert len(list((tmp_path / ".task-lab").glob("*.csv"))) == 1


def test_reject_multiple_tasks():
    with pytest.raises(ValueError):
        lab.run_one("../public")


def test_clean_batch_requires_explicit_execution(tmp_path, monkeypatch):
    monkeypatch.setattr(lab, "KIT", tmp_path)
    (tmp_path / "jobs/b0004").mkdir(parents=True)
    for i in range(100):
        (tmp_path / f"tasks/public/d1.demo.s{i:04}").mkdir(parents=True)
    calls = []

    def fake(cmd, *, cwd, env, check):
        assert env["PYTHONUTF8"] == "1" and env["PYTHONIOENCODING"] == "utf-8"
        assert cwd == tmp_path / ".task-lab"
        calls.append(cmd)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(lab.subprocess, "run", fake)
    assert lab.run_batch("b0004", execute=True) == 2
    assert lab.run_batch("b0004_r1") == 0
    assert not calls
    assert lab.run_batch("b0004_r1", execute=True) == 0
    assert calls[0][1:5] == ["batch", "run", "--batch-id", "b0004_r1"]


def test_budget_includes_probe():
    guard = TimeBudgetGuard(total_seconds=585, started=100, clock=lambda: 129)
    assert guard.remaining == 556
    assert guard.deadline_monotonic == 685
    guard.record_model_latency(45_000)
    assert guard.finish_reserve == 150
    guard.record_model_latency(34_000)
    assert guard.finish_reserve == 181
    for _ in range(6):
        guard.record_model_latency(3_000)
    assert guard.finish_reserve == 150


def test_independent_readbacks(tmp_path):
    v = TwoStageVerifier(cwd=tmp_path, task_text="update", contract=TaskContract())
    v.note_tool_execution("biz_http", {"method": "POST"}, "OK", False)
    v.note_tool_execution("desktop_gui", {"action": "click"}, "saved", False, images=[object()])
    assert v.pending_channels == {"web"}
    v.note_tool_execution("biz_http", {"method": "GET"}, "error", True)
    assert not v.post_mutation_readback_verified
    v.note_tool_execution("biz_http", {"method": "GET"}, "updated", False)
    assert v.post_mutation_readback_verified


async def test_review_after_repair_keeps_latest_gui(tmp_path):
    final = object()

    class Router:
        calls = 0

        async def run_critic(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return CriticVerdict(False, "FAIL", ["missing value"])
            assert "missing value" in kwargs["action_summary"]
            assert final in kwargs["images"]
            return CriticVerdict(True)

    v = TwoStageVerifier(cwd=tmp_path, task_text="update", contract=TaskContract(), router=Router())
    v.note_tool_execution("desktop_gui", {"action": "screenshot"}, "before", False, images=[object()])
    assert (await v.verify_before_finish()).should_retry
    v.note_tool_execution("desktop_gui", {"action": "click"}, "saved", False, images=[final])
    v.note_tool_execution("view_image", {}, "invoice", False, images=[object()])
    assert (await v.verify_before_finish()).passed


async def test_last_turn_verified_and_aux_deadline(tmp_path):
    class Gateway:
        async def complete(self, *, model, tier, tools, **kwargs):
            calls = []
            if tools:
                calls = [ToolCall(id="one", name="write_file", arguments={"path": "output/a.txt", "content": "OK"})]
            elif "trích xuất" in kwargs["system_prompt"]:
                assert kwargs["deadline_monotonic"] == 111
            return LLMResponse(text='{"verdict":"PASS","defects":[],"fix_instructions":""}', tool_calls=calls,
                               finish_reason="tool_calls" if calls else "stop", usage=TokenUsage(), tier=tier, model=model)

    cfg = HarnessConfig(base_url="http://mock", api_key="test", model_flash="flash", model_swift="swift",
                        model_pro="pro", cwd=tmp_path, max_turns=1)
    router = ThreeTierRouter(cfg, Gateway(), deadline_monotonic=111)
    await router.offload_flash(instruction="read", content="x")
    reg = ToolRegistry()
    reg.register(WriteFileTool(tmp_path))
    loop = BuilderAgentLoop(config=cfg, router=router, tools=reg, system_prompt="test")
    report = await loop.run("Ghi OK vào output/a.txt")
    assert report.success_exit and report.turns == 1
    assert (tmp_path / "output/a.txt").read_text() == "OK"
