"""Unit tests for vnpt-builder-harness v0.15.4: Critic strict json_schema & Round 2 Private Dockerfile."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from openai import BadRequestError

from vnpt_harness.config import HarnessConfig
from vnpt_harness.llm.gateway import OpenAIGatewayProvider
from vnpt_harness.llm.router import _CRITIC_JSON_OBJECT, _CRITIC_JSON_SCHEMA, ThreeTierRouter
from vnpt_harness.types import LLMResponse, ModelTier, TokenUsage

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE_PATH = REPO_ROOT / "Dockerfile"


def _make_vnpt_cfg(**overrides: Any) -> HarnessConfig:
    defaults: dict[str, Any] = {
        "base_url": "https://api.genai.vnpt.vn/llm/v1",
        "api_key": "test-key",
        "model_flash": "vnptai-hackathon-2026/v-flash",
        "model_swift": "vnptai-hackathon-2026/v-swift",
        "model_pro": "vnptai-hackathon-2026/v-pro",
        "default_orchestrator_tier": "pro",
    }
    defaults.update(overrides)
    return HarnessConfig(**defaults)


class _RecordingGateway(OpenAIGatewayProvider):
    def __init__(self, responses: list[LLMResponse | Exception]) -> None:
        super().__init__(base_url="https://api.genai.vnpt.vn/llm/v1", api_key="test-key")
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def complete(self, **kwargs: Any) -> LLMResponse:
        self.calls.append(kwargs)
        outcome = self._responses.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.mark.asyncio
async def test_run_critic_sends_strict_json_schema_on_vnpt_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("VNPT_CRITIC_JSON_SCHEMA", raising=False)
    gw = _RecordingGateway(
        [
            LLMResponse(
                text='{"verdict":"PASS","defects":[],"fix_instructions":""}',
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(input_tokens=120, output_tokens=20),
                tier=ModelTier.PRO,
                model="vnptai-hackathon-2026/v-pro",
            )
        ]
    )
    router = ThreeTierRouter(_make_vnpt_cfg(), gw)

    verdict = await router.run_critic(
        task_prompt="Produce summary.json",
        contract_block="Output path: /app/output/summary.json",
        artifacts_evidence="summary.json verified",
        action_summary="Wrote summary.json",
        use_pro=True,
    )

    assert verdict.passed is True
    assert verdict.verdict == "PASS"
    assert len(gw.calls) == 1

    extra_body = gw.calls[0]["extra_body"]
    assert extra_body == _CRITIC_JSON_SCHEMA
    rf = extra_body["response_format"]
    assert rf["type"] == "json_schema"
    js = rf["json_schema"]
    assert js["name"] == "critic_verdict"
    assert js["strict"] is True
    schema = js["schema"]
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"verdict", "defects", "fix_instructions"}
    assert schema["properties"]["verdict"]["enum"] == ["PASS", "FAIL", "UNCERTAIN"]
    assert schema["properties"]["defects"] == {"type": "array", "items": {"type": "string"}}
    assert schema["properties"]["fix_instructions"] == {"type": "string"}


@pytest.mark.asyncio
async def test_run_critic_env_opt_out_falls_back_to_json_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VNPT_CRITIC_JSON_SCHEMA", "0")
    gw = _RecordingGateway(
        [
            LLMResponse(
                text='{"verdict":"PASS","defects":[],"fix_instructions":""}',
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(input_tokens=80, output_tokens=15),
                tier=ModelTier.SWIFT,
                model="vnptai-hackathon-2026/v-swift",
            )
        ]
    )
    router = ThreeTierRouter(_make_vnpt_cfg(), gw)

    verdict = await router.run_critic(
        task_prompt="Produce summary.json",
        contract_block="contract",
        artifacts_evidence="evidence",
        action_summary="actions",
        use_pro=False,
    )

    assert verdict.passed is True
    assert len(gw.calls) == 1
    assert gw.calls[0]["extra_body"] == _CRITIC_JSON_OBJECT


@pytest.mark.asyncio
async def test_run_critic_http_400_on_json_schema_falls_back_to_json_object_and_retries_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("VNPT_CRITIC_JSON_SCHEMA", raising=False)
    req = httpx.Request("POST", "https://api.genai.vnpt.vn/llm/v1/chat/completions")
    resp = httpx.Response(
        400,
        request=req,
        json={"error": {"message": "Invalid parameter: response_format json_schema is not supported"}},
    )
    bad_req = BadRequestError(
        message="Error code: 400 - Invalid parameter: response_format json_schema is not supported",
        response=resp,
        body={"error": {"message": "Invalid parameter: response_format json_schema is not supported"}},
    )
    gw = _RecordingGateway(
        [
            bad_req,
            LLMResponse(
                text='{"verdict":"FAIL","defects":["[MAJOR] Missing total row"],"fix_instructions":"Add total row"}',
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(input_tokens=90, output_tokens=25),
                tier=ModelTier.PRO,
                model="vnptai-hackathon-2026/v-pro",
            ),
        ]
    )
    router = ThreeTierRouter(_make_vnpt_cfg(), gw)

    verdict = await router.run_critic(
        task_prompt="Produce report.xlsx",
        contract_block="contract",
        artifacts_evidence="evidence",
        action_summary="actions",
        use_pro=True,
    )

    assert verdict.passed is False
    assert verdict.verdict == "FAIL"
    assert verdict.defects == ["[MAJOR] Missing total row"]
    assert verdict.fix_instructions == "Add total row"
    assert len(gw.calls) == 2
    assert gw.calls[0]["model"] == "vnptai-hackathon-2026/v-pro"
    assert gw.calls[0]["extra_body"] == _CRITIC_JSON_SCHEMA
    assert gw.calls[1]["model"] == "vnptai-hackathon-2026/v-pro"
    assert gw.calls[1]["extra_body"] == _CRITIC_JSON_OBJECT
    assert router.pro_fallbacks == []


def test_dockerfile_round2_private_compliance() -> None:
    text = DOCKERFILE_PATH.read_text(encoding="utf-8")
    non_comment_lines = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    joined_active = "\n".join(non_comment_lines)

    # Required Round 2 Private base image, pinned Harbor, WORKDIR, and read-only/non-root env vars
    assert re.search(r"^FROM\s+python:3\.12-slim\s*$", joined_active, flags=re.MULTILINE)
    assert "harbor==0.27.0" in joined_active
    assert re.search(r"^WORKDIR\s+/harness\s*$", joined_active, flags=re.MULTILINE)
    assert "VNPT_ROUTING_PROFILE=private" in joined_active
    assert "HOME=/tmp" in joined_active
    assert "TMPDIR=/tmp" in joined_active
    assert "XDG_CACHE_HOME=/tmp/.cache" in joined_active
    assert "PYTHONUNBUFFERED=1" in joined_active
    assert "PYTHONIOENCODING=UTF-8" in joined_active
    assert "PYTHONPATH=/harness" in joined_active
    assert "chmod -R a+rX /harness" in joined_active
    assert "COPY src/vnpt_harness /harness/vnpt_harness" in joined_active
    assert "vie.traineddata" in joined_active

    # Forbidden directives, bloated browser/binary downloads, and secret files
    assert not re.search(r"^\s*VOLUME\b", text, flags=re.MULTILINE | re.IGNORECASE)
    assert "playwright install" not in text.lower()
    assert "computer-use-linux" not in text.lower()
    assert "api-keys.json" not in text.lower()
    assert ".env.team" not in text.lower()
