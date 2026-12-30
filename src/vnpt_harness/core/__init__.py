"""Core orchestration loop, context compaction, TaskContract, TwoStageVerifier, and Track 2 guards."""

from vnpt_harness.core.context import ContextAndImagePruner
from vnpt_harness.core.guards import OutputVerifierGate, StuckLoopDetector, TimeBudgetGuard
from vnpt_harness.core.loop import BuilderAgentLoop, RunReport
from vnpt_harness.core.plan_state import TaskContract, UpdateTaskPlanTool
from vnpt_harness.core.probe import EnvironmentInfo, probe_environment
from vnpt_harness.core.verifier import TwoStageVerifier, VerificationOutcome

__all__ = [
    "BuilderAgentLoop",
    "ContextAndImagePruner",
    "EnvironmentInfo",
    "OutputVerifierGate",
    "RunReport",
    "StuckLoopDetector",
    "TaskContract",
    "TimeBudgetGuard",
    "TwoStageVerifier",
    "UpdateTaskPlanTool",
    "VerificationOutcome",
    "probe_environment",
]
