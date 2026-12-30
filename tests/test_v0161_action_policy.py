"""Tests for A1: ActionPolicyLedger and KeyedWriteLedger pre-dispatch reservation (v0.16.1)."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from vnpt_harness.core.action_policy import (
    ERR_ALREADY_CONFIRMED,
    ERR_OUT_OF_SCOPE,
    ERR_READBACK_REQUIRED,
    ERR_VALUE_MISMATCH,
    STATE_MISMATCH,
    STATE_NOT_APPLIED,
    STATE_PLANNED,
    STATE_RESERVED,
    STATE_SENT_UNCERTAIN,
    ActionPolicyLedger,
    Intent,
    Observation,
    Scope,
    build_action_key,
    validate_batch_intents,
)
from vnpt_harness.tools.batch_http import KeyedWriteLedger


def test_mail_two_different_bodies_same_thread_blocked_before_dispatch() -> None:
    """K01/K20 regression: body A then body B on same in_reply_to must share one business key."""
    ledger = ActionPolicyLedger(task_id="synthetic-mail-01")
    intent_a = Intent(
        operation="mail_reply",
        entity_id="M-401",
        parent_id="M-401",
        recipient="vendor@example.test",
        expected_fields={"body": "Nội dung A"},
    )
    intent_b = Intent(
        operation="mail_reply",
        entity_id="M-401",
        parent_id="M-401",
        recipient="vendor@example.test",
        expected_fields={"body": "Nội dung B sau phản biện Critic"},
    )
    assert build_action_key(intent_a) == build_action_key(intent_b)

    d1 = ledger.reserve(intent_a, channel="biz_http")
    assert d1.allow is True
    ledger.mark_dispatched(d1.action_key, uncertain=True, channel="biz_http")

    # Even with different body and different tool channel, second dispatch is blocked!
    d2 = ledger.reserve(intent_b, channel="python_exec")
    assert d2.allow is False
    assert d2.reason == ERR_READBACK_REQUIRED

    # After observing confirmation, still blocked with ALREADY_CONFIRMED
    chk = ledger.observe(
        Observation(
            action_key=d1.action_key,
            observed_id="outbox-1",
            observed_fields={"body": "Nội dung A"},
            source="mail_outbox_get",
            exists=True,
        )
    )
    assert chk.status == "confirmed"
    d3 = ledger.reserve(intent_b, channel="biz_http")
    assert d3.allow is False
    assert d3.reason == ERR_ALREADY_CONFIRMED


def test_two_valid_emails_same_recipient_different_obligations_both_allowed() -> None:
    """Positive case: same recipient, two distinct source threads -> both allowed."""
    ledger = ActionPolicyLedger(task_id="synthetic-mail-02")
    i1 = Intent(operation="mail_reply", entity_id="M-501", parent_id="M-501", recipient="buyer@example.test")
    i2 = Intent(operation="mail_reply", entity_id="M-502", parent_id="M-502", recipient="buyer@example.test")
    assert build_action_key(i1) != build_action_key(i2)
    assert ledger.reserve(i1).allow is True
    assert ledger.reserve(i2).allow is True


def test_multiple_distinct_operations_same_entity_allowed() -> None:
    """Updating an order AND replying to its email on the same entity must both be allowed."""
    ledger = ActionPolicyLedger(task_id="synthetic-multi-op")
    upd = Intent(operation="order_update", entity_id="ORD-100", expected_fields={"status": "approved"})
    mail = Intent(operation="mail_reply", entity_id="ORD-100", recipient="ops@example.test")
    assert build_action_key(upd) != build_action_key(mail)
    assert ledger.reserve(upd).allow is True
    assert ledger.reserve(mail).allow is True


def test_concurrent_reservations_same_key_only_one_succeeds() -> None:
    """Atomic pre-dispatch reservation guarantees only 1 concurrent caller wins."""
    ledger = ActionPolicyLedger(task_id="synthetic-race")
    intent = Intent(operation="voucher_approve", entity_id="V-900")
    results: list[bool] = []
    barrier = threading.Barrier(6)

    def worker() -> None:
        barrier.wait()
        dec = ledger.reserve(intent, channel="biz_http")
        results.append(dec.allow)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results.count(True) == 1
    assert results.count(False) == 5


def test_release_unsent_allows_retry_but_timeout_after_dispatch_blocks_until_readback() -> None:
    ledger = ActionPolicyLedger(task_id="synthetic-timeout")
    intent = Intent(operation="stock_adjust", entity_id="SKU-01", expected_fields={"qty": 10})

    # Case 1: Proven cancelled BEFORE transport -> release_unsent restores planned state
    d1 = ledger.reserve(intent)
    assert d1.allow is True
    assert ledger.get_record(d1.action_key)["state"] == STATE_RESERVED
    assert ledger.release_unsent(d1.action_key, reason="validation_failed_pre_send") is True
    assert ledger.get_record(d1.action_key)["state"] == STATE_PLANNED

    # Now reserve again and dispatch -> timeout -> sent_uncertain
    d2 = ledger.reserve(intent)
    assert d2.allow is True
    ledger.mark_dispatched(d2.action_key, uncertain=True, error="ReadTimeout")
    assert ledger.get_record(d2.action_key)["state"] == STATE_SENT_UNCERTAIN

    # Release cannot unlock a dispatched key, and blind retry is blocked!
    assert ledger.release_unsent(d2.action_key) is False
    d3 = ledger.reserve(intent)
    assert d3.allow is False
    assert d3.reason == ERR_READBACK_REQUIRED

    # Stale observation (seq <= dispatch_seq) must NOT confirm!
    stale = ledger.observe(
        Observation(action_key=d2.action_key, observed_id="SKU-01", observed_fields={"qty": 10}, sequence=1)
    )
    assert stale.status == "readback_required"

    # Fresh observation proving server did NOT apply -> transitions to not_applied -> retry allowed
    not_app = ledger.observe(
        Observation(action_key=d2.action_key, observed_id="SKU-01", observed_fields={}, exists=False)
    )
    assert not_app.status == "incomplete"
    assert ledger.get_record(d2.action_key)["state"] == STATE_NOT_APPLIED
    d4 = ledger.reserve(intent)
    assert d4.allow is True


def test_scope_enforcement_out_of_scope_and_valid_empty_scope() -> None:
    """K02 regression: out-of-scope entity rejected pre-dispatch; valid empty scope reconciles cleanly."""
    ledger = ActionPolicyLedger(task_id="synthetic-scope")
    ledger.register_scope(
        Scope(
            operation="claim_decision",
            allowed_ids={"CL-1", "CL-2"},
            excluded_ids={"CL-9"},
            source_refs=["dept_filter=Accounting"],
            complete=True,
        )
    )
    assert ledger.reserve(Intent(operation="claim_decision", entity_id="CL-9")).reason == ERR_OUT_OF_SCOPE
    assert ledger.reserve(Intent(operation="claim_decision", entity_id="CL-3")).reason == ERR_OUT_OF_SCOPE
    assert ledger.reserve(Intent(operation="claim_decision", entity_id="CL-1")).allow is True

    # Valid empty scope (e.g. all items legitimately rejected or none in dept)
    empty_ledger = ActionPolicyLedger(task_id="synthetic-empty")
    empty_ledger.register_scope(Scope(operation="claim_decision", allowed_ids=set(), complete=True))
    chk = empty_ledger.reconcile("claim_decision")
    assert chk.status == "valid_empty"


def test_batch_validation_zero_amount_policy_and_immutable_baseline() -> None:
    intents = [
        Intent(operation="refund_create", entity_id="REF-1", amount=0, allow_zero_amount=False),
        Intent(operation="refund_create", entity_id="REF-2", amount=0, allow_zero_amount=True),
        Intent(operation="refund_create", entity_id="REF-3", amount=50000),
    ]
    decs = validate_batch_intents(intents)
    assert decs[0].allow is False and decs[0].reason == ERR_VALUE_MISMATCH
    assert decs[1].allow is True
    assert decs[2].allow is True

    # Immutable first baseline preserved across subsequent reads
    ledger = ActionPolicyLedger(task_id="synthetic-baseline")
    ledger.record_baseline("SKU-A", {"price": 100000, "cost": 80000}, source="get_1")
    ledger.record_baseline("SKU-A", {"price": 95000, "cost": 80000}, source="get_after")
    assert ledger.get_baseline("SKU-A")["fields"]["price"] == 100000


def test_mismatch_stops_further_writes_and_task_isolation(tmp_path: Path) -> None:
    l1 = ActionPolicyLedger(task_id="task-A", persist_path=tmp_path / "ledger_a.json")
    l2 = ActionPolicyLedger(task_id="task-B", persist_path=tmp_path / "ledger_b.json")

    intent = Intent(operation="price_update", entity_id="P-01", expected_fields={"price": 120000})
    d1 = l1.reserve(intent)
    assert d1.allow is True
    l1.mark_dispatched(d1.action_key, uncertain=True)
    obs = l1.observe(Observation(action_key=d1.action_key, observed_id="P-01", observed_fields={"price": 999999}))
    assert obs.status == "mismatch"
    assert l1.get_record(d1.action_key)["state"] == STATE_MISMATCH
    assert l1.reserve(intent).allow is False
    assert l1.reconcile().status == "mismatch"

    # Task B with the EXACT same entity ID is completely isolated from Task A
    assert l2.reserve(intent).allow is True

    # Never allow persisting inside /app/output
    with pytest.raises(ValueError, match="/app/output"):
        ActionPolicyLedger(task_id="bad", persist_path="/app/output/.ledger.json")


def test_keyed_write_ledger_pre_dispatch_reserve_and_release(tmp_path: Path) -> None:
    kw = KeyedWriteLedger(tmp_path / "kw.json")
    ok1, reason1 = kw.reserve("mail:M-401", decision={"to": "a@b.test"})
    assert ok1 is True and reason1 == ""
    ok2, reason2 = kw.reserve("mail:M-401", decision={"to": "a@b.test", "body": "changed"})
    assert ok2 is False and reason2 == ERR_READBACK_REQUIRED
    assert kw.can_submit("mail:M-401") is False

    # Unsent release allows reserve again
    assert kw.release_unsent("mail:M-401", reason="precheck_abort") is True
    assert kw.can_submit("mail:M-401") is True
    ok3, _ = kw.reserve("mail:M-401")
    assert ok3 is True
    kw.mark_submitted("mail:M-401", outcome="uncertain")
    assert kw.release_unsent("mail:M-401") is False
    kw.mark_readback("mail:M-401", exists=True, observed={"sent": True}, matches_expected=True)
    ok4, reason4 = kw.reserve("mail:M-401")
    assert ok4 is False and reason4 == ERR_ALREADY_CONFIRMED
    assert kw.summary()["confirmed"] == ["mail:M-401"]
