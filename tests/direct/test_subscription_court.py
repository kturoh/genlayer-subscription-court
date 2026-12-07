"""Direct-mode tests for SubscriptionDisputeCourt (genlayer-test 0.30.1).

Toolchain notes — read before touching the harness (see also
``tests/direct/conftest.py`` and the rental-deposit test file this was
adapted from):

- genlayer-test 0.30.1 targets the GenVM v0.3 SDK layout; the v0.6 std
  moved modules under ``genlayer.py.*``. ``conftest.py`` rebinds the
  loader's helpers and its contract allocator to the v0.6 layout.
- The v0.6 std snapshots ``gl.message`` once, at contract import time,
  and the loader only injects the message then. ``_sync_message()``
  rebuilds that snapshot from the VM before every call, so sender /
  value / warp changes made by a test are actually seen by the contract.
- The loader never captures the ``run_nondet_unsafe`` validator in this
  version (its patch targets ``genlayer.vm``, which does not exist in the
  v0.6 std, and only covers ``run_nondet`` anyway).
  ``_install_nondet_shim()`` aliases ``genlayer.vm`` to
  ``genlayer.gl.vm`` and replaces ``run_nondet_unsafe`` with a direct
  executor that records the validator for ``vm.run_validator()``.
- ``emit_transfer`` is a no-op in direct mode (the mock has no handler
  for the transfer message) and a payable ``value`` is not deducted from
  the sender. These tests therefore assert the contract's own payout
  accounting (``provider_paid`` / ``subscriber_paid`` / ``status`` /
  ``outcome``), not balances. Real value movement is only exercised on a
  live network / GenLayer Studio.
- Always run pytest with stdin from ``/dev/null``: the std reads the
  message context from fd 0 at import time, and a bare ``pytest`` run
  inherits a pipe that blocks forever on the first contract import.
"""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

AMOUNT = 10 * 10**18  # 10 GEN per period, in atto units
T0 = "2026-12-07T00:00:00Z"
T0_EPOCH = int(datetime(2026, 12, 7, tzinfo=timezone.utc).timestamp())
DAY = 86400

PROVIDER_EVIDENCE = "Uptime log: service up 99.9% this period, access records attached."
SUBSCRIBER_CLAIM = "Service was down for three days: no access, support tickets unanswered."
SUBSCRIBER_EVIDENCE = "Support tickets #41-43 and downtime screenshots."
EVIDENCE_URL = "https://example.com/period-proof"
EVIDENCE_PAGE = "Uptime report: 99.9% availability, access log attached."


# --------------------------------------------------------------------------
# harness helpers
# --------------------------------------------------------------------------


def _sync_message(vm):
    """Rebuild the v0.6 std's ``gl.message`` snapshot from the VM state.

    The std builds ``gl.message`` once at import from the dict decoded
    off fd 0; later ``vm.sender`` / ``vm.value`` / ``vm.warp`` changes
    are invisible to the contract unless this runs first.
    """
    import genlayer.gl as gl_mod
    import genlayer._internal.msg as msg_mod
    from genlayer.py.types import Address, u256

    raw = vm.get_message_raw()

    def _addr(a):
        return a if isinstance(a, Address) else Address(a)

    message_raw = msg_mod.message_raw
    message_raw.clear()
    message_raw.update(
        {
            "contract_address": _addr(raw["contract_address"]),
            "sender_address": _addr(raw["sender_address"]),
            "origin_address": _addr(raw["origin_address"]),
            "stack": raw["stack"],
            "value": u256(raw["value"]),
            "datetime": raw["datetime"],
            "is_init": raw["is_init"],
            "chain_id": u256(raw["chain_id"]),
            "create2": raw["create2"],
            "entry_kind": raw["entry_kind"],
            "entry_data": raw["entry_data"],
            "entry_stage_data": raw["entry_stage_data"],
        }
    )
    gl_mod.message = gl_mod.MessageType(
        contract_address=message_raw["contract_address"],
        sender_address=message_raw["sender_address"],
        origin_address=message_raw["origin_address"],
        value=u256(message_raw["value"]),
        chain_id=u256(message_raw["chain_id"]),
    )


def _install_nondet_shim(vm):
    """Make ``run_nondet_unsafe`` testable in direct mode.

    Aliases ``genlayer.vm`` (missing in the v0.6 std) to
    ``genlayer.gl.vm`` so ``vm.run_validator()`` can import it, and
    replaces ``run_nondet_unsafe`` with a direct executor that runs the
    leader immediately and records ``(result, leader, validator)`` for
    ``vm.run_validator()``.
    """
    import sys

    import genlayer.gl.vm as gl_vm
    from gltest.direct import wasi_mock

    sys.modules.setdefault("genlayer.vm", gl_vm)
    if getattr(gl_vm, "_direct_test_patched", False):
        return

    def _direct_run_nondet_unsafe(leader_fn, validator_fn, /):
        _vm = wasi_mock.get_vm()
        _vm._in_nondet = True
        try:
            result = leader_fn()
        finally:
            _vm._in_nondet = False
        _vm._captured_validators.append((result, leader_fn, validator_fn))
        return result

    gl_vm.run_nondet_unsafe = _direct_run_nondet_unsafe
    gl_vm._direct_test_patched = True


def _hex(addr) -> str:
    """Canonical checksummed-hex string for a test address."""
    from genlayer.py.types import Address

    return Address(addr).as_hex if not isinstance(addr, Address) else addr.as_hex


@pytest.fixture
def env(direct_vm, direct_deploy, direct_alice, direct_bob):
    contract = direct_deploy("contracts/subscription_court.py")
    _install_nondet_shim(direct_vm)
    direct_vm.warp(T0)
    _sync_message(direct_vm)
    return SimpleNamespace(
        vm=direct_vm, contract=contract, subscriber=direct_alice, provider=direct_bob
    )


def _as(env, addr):
    """Act as ``addr`` for the next call(s)."""
    env.vm.sender = addr
    _sync_message(env.vm)


def _warp(env, iso):
    env.vm.warp(iso)
    _sync_message(env.vm)


def _create(env, amount=AMOUNT, period_days=30, dispute_days=7, provider=None):
    env.vm.deal(env.subscriber, 100 * AMOUNT)
    _as(env, env.subscriber)
    env.vm.value = amount
    _sync_message(env.vm)
    sub_id = env.contract.create_subscription(
        provider if provider is not None else env.provider,
        amount,
        period_days,
        dispute_days,
    )
    env.vm.value = 0
    _sync_message(env.vm)
    return sub_id


def _sub(env, sub_id):
    return json.loads(env.contract.get_subscription(sub_id))


def _period(env, sub_id, period_id=0):
    return json.loads(env.contract.get_period(sub_id, period_id))


def _fund(env, sub_id, amount=AMOUNT):
    env.vm.deal(env.subscriber, 100 * AMOUNT)
    _as(env, env.subscriber)
    env.vm.value = amount
    _sync_message(env.vm)
    period_id = env.contract.fund_next_period(sub_id)
    env.vm.value = 0
    _sync_message(env.vm)
    return period_id


def _deliver(env, sub_id, period_id=0, evidence=PROVIDER_EVIDENCE, url=""):
    _as(env, env.provider)
    env.contract.submit_period_delivery(sub_id, period_id, evidence, url)


def _confirm(env, sub_id, period_id=0):
    _as(env, env.subscriber)
    env.contract.confirm_period(sub_id, period_id)


def _dispute(env, sub_id, period_id=0, claim=SUBSCRIBER_CLAIM, evidence=SUBSCRIBER_EVIDENCE):
    _as(env, env.subscriber)
    env.contract.open_dispute(sub_id, period_id, claim, evidence)


def _disputed(env, period_id=0, with_url=False):
    sub_id = _create(env)
    _deliver(env, sub_id, period_id, url=EVIDENCE_URL if with_url else "")
    _dispute(env, sub_id, period_id)
    return sub_id


def _mock_verdict(vm, verdict, provider_bps=0, confidence=80, reasoning="Judged."):
    vm.mock_llm(
        "adjudicator",
        json.dumps(
            {
                "verdict": verdict,
                "provider_bps": provider_bps,
                "confidence": confidence,
                "reasoning": reasoning,
            }
        ),
    )


def _mock_page(vm, body=EVIDENCE_PAGE):
    vm.mock_web("example.com", {"body": body})


def _adjudicate(env, sub_id, period_id=0):
    _as(env, env.subscriber)
    env.contract.adjudicate(sub_id, period_id)


# --------------------------------------------------------------------------
# creation
# --------------------------------------------------------------------------


def test_create_and_read_fields(env):
    sub_id = _create(env)
    assert sub_id == 0
    rec = _sub(env, 0)
    assert rec["subscriber"] == _hex(env.subscriber)
    assert rec["provider"] == _hex(env.provider)
    assert rec["period_amount"] == AMOUNT
    assert rec["period_days"] == 30
    assert rec["status"] == "ACTIVE"
    assert rec["period_count"] == 1
    assert rec["created_at"] == T0_EPOCH
    p = _period(env, 0, 0)
    assert p["status"] == "PERIOD_FUNDED"
    assert p["period_amount"] == AMOUNT
    assert p["period_deadline"] == T0_EPOCH + 30 * DAY
    assert p["dispute_deadline"] == T0_EPOCH + 37 * DAY
    assert p["provider_paid"] == 0
    assert p["subscriber_paid"] == 0


def test_total_subscriptions_counts(env):
    _create(env)
    _create(env)
    assert env.contract.total_subscriptions() == 2


def test_create_rejects_value_mismatch(env):
    env.vm.deal(env.subscriber, 100 * AMOUNT)
    _as(env, env.subscriber)
    env.vm.value = AMOUNT // 2
    _sync_message(env.vm)
    with env.vm.expect_revert("Sent value must equal the period amount"):
        env.contract.create_subscription(env.provider, AMOUNT, 30, 7)


def test_create_rejects_zero_amount(env):
    env.vm.deal(env.subscriber, 100 * AMOUNT)
    _as(env, env.subscriber)
    env.vm.value = 0
    _sync_message(env.vm)
    with env.vm.expect_revert("Period amount must be positive"):
        env.contract.create_subscription(env.provider, 0, 30, 7)


def test_create_rejects_same_subscriber_and_provider(env):
    with env.vm.expect_revert("Subscriber and provider must differ"):
        _create(env, provider=env.subscriber)


def test_create_rejects_zero_address_provider(env):
    zero = bytes(20)
    with env.vm.expect_revert("Provider address must be set"):
        _create(env, provider=zero)


@pytest.mark.parametrize("period_days", [0, 91])
def test_create_rejects_bad_period_days(env, period_days):
    with env.vm.expect_revert("Period must be"):
        _create(env, period_days=period_days, dispute_days=7)


@pytest.mark.parametrize("dispute_days", [0, 31])
def test_create_rejects_bad_dispute_days(env, dispute_days):
    with env.vm.expect_revert("Dispute window must be"):
        _create(env, period_days=30, dispute_days=dispute_days)


def test_unknown_subscription_id_rejected(env):
    with env.vm.expect_revert("Unknown subscription id"):
        env.contract.get_subscription(99)


def test_unknown_period_id_rejected(env):
    sub_id = _create(env)
    with env.vm.expect_revert("Unknown period id"):
        env.contract.get_period(sub_id, 99)


# --------------------------------------------------------------------------
# happy path + funding next periods
# --------------------------------------------------------------------------


def test_happy_path_confirm_pays_provider_full_period(env):
    sub_id = _create(env)
    _deliver(env, sub_id)
    _confirm(env, sub_id)
    p = _period(env, sub_id, 0)
    assert p["status"] == "CONFIRMED"
    assert p["outcome"] == "release"
    assert p["provider_bps"] == 10000
    assert p["provider_paid"] == AMOUNT
    assert p["subscriber_paid"] == 0


def test_fund_next_period_only_after_terminal(env):
    sub_id = _create(env)
    # Previous period still open: funding the next one is rejected.
    with env.vm.expect_revert("Previous period must be settled"):
        _fund(env, sub_id)
    _deliver(env, sub_id)
    _confirm(env, sub_id)
    period_id = _fund(env, sub_id)
    assert period_id == 1
    assert _sub(env, sub_id)["period_count"] == 2
    p = _period(env, sub_id, 1)
    assert p["status"] == "PERIOD_FUNDED"
    assert p["period_deadline"] == T0_EPOCH + 30 * DAY


def test_fund_next_period_requires_subscriber(env):
    sub_id = _create(env)
    _deliver(env, sub_id)
    _confirm(env, sub_id)
    _as(env, env.provider)
    env.vm.value = AMOUNT
    _sync_message(env.vm)
    with env.vm.expect_revert("Only the subscriber can do this"):
        env.contract.fund_next_period(sub_id)


def test_only_provider_can_deliver(env):
    sub_id = _create(env)
    _as(env, env.subscriber)
    with env.vm.expect_revert("Only the provider can do this"):
        env.contract.submit_period_delivery(sub_id, 0, PROVIDER_EVIDENCE, "")


def test_only_subscriber_can_confirm(env):
    sub_id = _create(env)
    _deliver(env, sub_id)
    _as(env, env.provider)
    with env.vm.expect_revert("Only the subscriber can do this"):
        env.contract.confirm_period(sub_id, 0)


def test_confirm_requires_delivered_state(env):
    sub_id = _create(env)
    _as(env, env.subscriber)
    with env.vm.expect_revert("Only a delivered period can be confirmed"):
        env.contract.confirm_period(sub_id, 0)


def test_double_confirm_rejected(env):
    sub_id = _create(env)
    _deliver(env, sub_id)
    _confirm(env, sub_id)
    _as(env, env.subscriber)
    with env.vm.expect_revert("Only a delivered period can be confirmed"):
        env.contract.confirm_period(sub_id, 0)


def test_deliver_twice_rejected(env):
    sub_id = _create(env)
    _deliver(env, sub_id)
    _as(env, env.provider)
    with env.vm.expect_revert("Only a funded period can be delivered"):
        env.contract.submit_period_delivery(sub_id, 0, PROVIDER_EVIDENCE, "")


def test_deliver_after_period_deadline_rejected(env):
    sub_id = _create(env)
    _warp(env, "2027-01-07T00:00:01Z")  # past 2027-01-06 period deadline
    _as(env, env.provider)
    with env.vm.expect_revert("Period deadline has passed"):
        env.contract.submit_period_delivery(sub_id, 0, PROVIDER_EVIDENCE, "")


def test_deliver_rejects_empty_evidence_and_bad_url(env):
    sub_id = _create(env)
    _as(env, env.provider)
    with env.vm.expect_revert("Delivery evidence must be"):
        env.contract.submit_period_delivery(sub_id, 0, "", "")
    with env.vm.expect_revert("Evidence URL must be an http(s) URL"):
        env.contract.submit_period_delivery(sub_id, 0, PROVIDER_EVIDENCE, "ftp://example.com/x")


# --------------------------------------------------------------------------
# timeouts
# --------------------------------------------------------------------------


def test_timeout_refund_after_period_deadline(env):
    sub_id = _create(env)
    _warp(env, "2027-01-07T00:00:01Z")  # past 2027-01-06 period deadline
    _as(env, env.subscriber)
    env.contract.claim_period_timeout_refund(sub_id, 0)
    p = _period(env, sub_id, 0)
    assert p["status"] == "REFUNDED"
    assert p["outcome"] == "refund"
    assert p["subscriber_paid"] == AMOUNT
    assert p["provider_paid"] == 0


def test_timeout_refund_before_deadline_rejected(env):
    sub_id = _create(env)
    _as(env, env.subscriber)
    with env.vm.expect_revert("Period deadline has not passed yet"):
        env.contract.claim_period_timeout_refund(sub_id, 0)


def test_refunded_period_is_final(env):
    sub_id = _create(env)
    _warp(env, "2027-01-07T00:00:01Z")
    _as(env, env.subscriber)
    env.contract.claim_period_timeout_refund(sub_id, 0)
    with env.vm.expect_revert("Only a funded, undelivered period can be refunded"):
        env.contract.claim_period_timeout_refund(sub_id, 0)
    _as(env, env.provider)
    with env.vm.expect_revert("Only a funded period can be delivered"):
        env.contract.submit_period_delivery(sub_id, 0, PROVIDER_EVIDENCE, "")


def test_silent_subscriber_collect_after_dispute_window(env):
    sub_id = _create(env)
    _deliver(env, sub_id)
    _warp(env, "2027-01-14T00:00:01Z")  # past 2027-01-13 dispute deadline
    _as(env, env.provider)
    env.contract.claim_after_window(sub_id, 0)
    p = _period(env, sub_id, 0)
    assert p["status"] == "CONFIRMED"
    assert p["outcome"] == "release"
    assert p["provider_paid"] == AMOUNT
    assert p["subscriber_paid"] == 0


def test_collect_before_window_and_confirm_after_window_rejected(env):
    sub_id = _create(env)
    _deliver(env, sub_id)
    _as(env, env.provider)
    with env.vm.expect_revert("Dispute window has not closed yet"):
        env.contract.claim_after_window(sub_id, 0)
    _warp(env, "2027-01-14T00:00:01Z")
    _as(env, env.subscriber)
    with env.vm.expect_revert("Dispute window has closed"):
        env.contract.confirm_period(sub_id, 0)


# --------------------------------------------------------------------------
# cancel
# --------------------------------------------------------------------------


def test_cancel_by_subscriber(env):
    sub_id = _create(env)
    _as(env, env.subscriber)
    env.contract.cancel_subscription(sub_id)
    assert _sub(env, sub_id)["status"] == "CANCELLED"


def test_cancel_by_provider(env):
    sub_id = _create(env)
    _as(env, env.provider)
    env.contract.cancel_subscription(sub_id)
    assert _sub(env, sub_id)["status"] == "CANCELLED"


def test_cancel_rejected_for_third_party(env, direct_charlie):
    sub_id = _create(env)
    _as(env, direct_charlie)
    with env.vm.expect_revert("Only the subscriber or the provider can cancel"):
        env.contract.cancel_subscription(sub_id)


def test_cancel_twice_rejected(env):
    sub_id = _create(env)
    _as(env, env.subscriber)
    env.contract.cancel_subscription(sub_id)
    with env.vm.expect_revert("Only an active subscription can be cancelled"):
        env.contract.cancel_subscription(sub_id)


def test_in_flight_period_still_settles_after_cancel(env):
    sub_id = _create(env)
    _as(env, env.subscriber)
    env.contract.cancel_subscription(sub_id)
    _deliver(env, sub_id)
    _confirm(env, sub_id)
    p = _period(env, sub_id, 0)
    assert p["status"] == "CONFIRMED"
    assert p["provider_paid"] == AMOUNT


def test_no_funding_after_cancel(env):
    sub_id = _create(env)
    _deliver(env, sub_id)
    _confirm(env, sub_id)
    _as(env, env.subscriber)
    env.contract.cancel_subscription(sub_id)
    with env.vm.expect_revert("Only an active subscription can fund a new period"):
        _fund(env, sub_id)


# --------------------------------------------------------------------------
# disputes
# --------------------------------------------------------------------------


def test_dispute_flow_and_second_dispute_rejected(env):
    sub_id = _disputed(env)
    p = _period(env, sub_id, 0)
    assert p["status"] == "DISPUTED"
    assert p["disputer"] == "subscriber"
    assert p["dispute_claim"] == SUBSCRIBER_CLAIM
    _as(env, env.subscriber)
    with env.vm.expect_revert("Only a delivered period can be disputed"):
        env.contract.open_dispute(sub_id, 0, "again", "again")


def test_only_subscriber_can_dispute(env, direct_charlie):
    sub_id = _create(env)
    _deliver(env, sub_id)
    _as(env, direct_charlie)
    with env.vm.expect_revert("Only the subscriber can do this"):
        env.contract.open_dispute(sub_id, 0, SUBSCRIBER_CLAIM, SUBSCRIBER_EVIDENCE)


def test_dispute_rejects_empty_claim_or_evidence(env):
    sub_id = _create(env)
    _deliver(env, sub_id)
    _as(env, env.subscriber)
    with env.vm.expect_revert("Dispute claim must be"):
        env.contract.open_dispute(sub_id, 0, "", SUBSCRIBER_EVIDENCE)
    with env.vm.expect_revert("Dispute evidence must be"):
        env.contract.open_dispute(sub_id, 0, SUBSCRIBER_CLAIM, "")


def test_dispute_requires_delivered_state(env):
    sub_id = _create(env)
    _as(env, env.subscriber)
    with env.vm.expect_revert("Only a delivered period can be disputed"):
        env.contract.open_dispute(sub_id, 0, SUBSCRIBER_CLAIM, SUBSCRIBER_EVIDENCE)


# --------------------------------------------------------------------------
# adjudication
# --------------------------------------------------------------------------


def test_adjudicate_release_pays_provider_full_period(env):
    sub_id = _disputed(env)
    _mock_verdict(env.vm, "release", provider_bps=10000, confidence=90)
    _adjudicate(env, sub_id)
    p = _period(env, sub_id, 0)
    assert p["status"] == "ADJUDICATED"
    assert p["outcome"] == "release"
    assert p["provider_bps"] == 10000
    assert p["provider_paid"] == AMOUNT
    assert p["subscriber_paid"] == 0
    assert p["confidence"] == 90
    assert env.vm.run_validator() is True


def test_adjudicate_refund(env):
    sub_id = _disputed(env)
    _mock_verdict(env.vm, "refund", provider_bps=0, confidence=85)
    _adjudicate(env, sub_id)
    p = _period(env, sub_id, 0)
    assert p["status"] == "ADJUDICATED"
    assert p["outcome"] == "refund"
    assert p["provider_paid"] == 0
    assert p["subscriber_paid"] == AMOUNT
    assert env.vm.run_validator() is True


def test_adjudicate_split(env):
    sub_id = _disputed(env)
    _mock_verdict(env.vm, "split", provider_bps=2000, confidence=70)
    _adjudicate(env, sub_id)
    p = _period(env, sub_id, 0)
    assert p["status"] == "ADJUDICATED"
    assert p["outcome"] == "split"
    assert p["provider_bps"] == 2000
    assert p["provider_paid"] == 2 * 10**18
    assert p["subscriber_paid"] == 8 * 10**18
    assert env.vm.run_validator() is True


def test_adjudicate_with_evidence_url_uses_fetched_page(env):
    sub_id = _disputed(env, with_url=True)
    _mock_page(env.vm)
    _mock_verdict(env.vm, "release", provider_bps=10000, confidence=95)
    _adjudicate(env, sub_id)
    p = _period(env, sub_id, 0)
    assert p["outcome"] == "release"
    assert p["provider_paid"] == AMOUNT


def test_adjudicate_tolerates_dead_evidence_url(env):
    # No web mock registered: the fetch fails, the text evidence alone
    # is still judged and adjudication must not block.
    sub_id = _disputed(env, with_url=True)
    _mock_verdict(env.vm, "release", provider_bps=10000, confidence=60)
    _adjudicate(env, sub_id)
    p = _period(env, sub_id, 0)
    assert p["status"] == "ADJUDICATED"
    assert p["outcome"] == "release"


def test_adjudicate_rejects_unparsable_llm(env):
    sub_id = _disputed(env)
    env.vm.mock_llm("adjudicator", "not json at all")
    with env.vm.expect_revert("[LLM_ERROR]"):
        _adjudicate(env, sub_id)


def test_adjudicate_requires_disputed_state(env):
    sub_id = _create(env)
    _mock_verdict(env.vm, "release", provider_bps=10000)
    with env.vm.expect_revert("Only a disputed period can be adjudicated"):
        _adjudicate(env, sub_id)
    _deliver(env, sub_id)
    _dispute(env, sub_id)
    _adjudicate(env, sub_id)
    with env.vm.expect_revert("Only a disputed period can be adjudicated"):
        _adjudicate(env, sub_id)


def test_validator_disagrees_when_llm_changes(env):
    sub_id = _disputed(env)
    _mock_verdict(env.vm, "release", provider_bps=10000, confidence=90)
    _adjudicate(env, sub_id)
    # The validator re-runs the adjudication against the CURRENT mocks:
    # with a different verdict now, it must disagree.
    env.vm.clear_mocks()
    _mock_verdict(env.vm, "refund", provider_bps=0, confidence=90)
    assert env.vm.run_validator() is False


def test_validator_rejects_leader_error(env):
    import genlayer.gl.vm as gl_vm

    sub_id = _disputed(env)
    _mock_verdict(env.vm, "release", provider_bps=10000, confidence=90)
    _adjudicate(env, sub_id)
    # Leader errored, validator re-running the same work succeeds:
    # canonical handling says disagree (a new leader must be picked).
    assert (
        env.vm.run_validator(
            leader_error=gl_vm.UserError("[EXPECTED] simulated leader failure")
        )
        is False
    )


# --------------------------------------------------------------------------
# exact-consensus tests (DESIGN FIX, 5 Dec 2026)
#
# Consensus now binds the exact payout: validators must return the
# IDENTICAL provider_bps (zero tolerance). A validator agreeing on 50%
# while the leader pays 45% or 55% was the Dec 4 rejection flaw.
# In direct mode the leader's write already landed before the validator
# runs, so "no settlement" is asserted as the validator rejecting the
# leader's outcome (run_validator() is False) — on a live network that
# rejection means consensus fails and no settlement is stored or paid.
# --------------------------------------------------------------------------


@pytest.mark.parametrize("validator_bps", [4500, 5500])
def test_exact_consensus_rejects_nearby_split(env, validator_bps):
    sub_id = _disputed(env)
    _mock_verdict(env.vm, "split", provider_bps=5000, confidence=80)
    _adjudicate(env, sub_id)
    # Re-run validator now returns a nearby-but-different share:
    # 45% (or 55%) vs the leader's 50% must NOT reach consensus.
    env.vm.clear_mocks()
    _mock_verdict(env.vm, "split", provider_bps=validator_bps, confidence=80)
    assert env.vm.run_validator() is False


def test_exact_consensus_split_pays_exact_amounts(env):
    sub_id = _disputed(env)
    _mock_verdict(env.vm, "split", provider_bps=2500, confidence=80)
    _adjudicate(env, sub_id)
    p = _period(env, sub_id, 0)
    assert env.vm.run_validator() is True
    assert p["status"] == "ADJUDICATED"
    assert p["outcome"] == "split"
    assert p["provider_bps"] == 2500
    # 10 GEN at 2500 bps pays the provider exactly 2.5 GEN, subscriber 7.5 GEN.
    assert p["provider_paid"] == 25 * 10**17
    assert p["subscriber_paid"] == 75 * 10**17
    assert p["provider_paid"] + p["subscriber_paid"] == AMOUNT
    assert p["provider_paid"] == AMOUNT * 2500 // 10000


def test_exact_consensus_full_release_split_10000(env):
    sub_id = _disputed(env)
    _mock_verdict(env.vm, "split", provider_bps=10000, confidence=80)
    _adjudicate(env, sub_id)
    p = _period(env, sub_id, 0)
    assert env.vm.run_validator() is True
    assert p["provider_bps"] == 10000
    assert p["provider_paid"] == AMOUNT
    assert p["subscriber_paid"] == 0


def test_exact_consensus_refund_zero(env):
    sub_id = _disputed(env)
    _mock_verdict(env.vm, "refund", provider_bps=0, confidence=80)
    _adjudicate(env, sub_id)
    p = _period(env, sub_id, 0)
    assert env.vm.run_validator() is True
    assert p["provider_bps"] == 0
    assert p["provider_paid"] == 0
    assert p["subscriber_paid"] == AMOUNT


def test_exact_consensus_release_keeps_exact_full_period(env):
    sub_id = _disputed(env)
    _mock_verdict(env.vm, "release", provider_bps=10000, confidence=90)
    _adjudicate(env, sub_id)
    p = _period(env, sub_id, 0)
    assert env.vm.run_validator() is True
    assert p["provider_bps"] == 10000
    assert p["provider_paid"] == AMOUNT
    assert p["subscriber_paid"] == 0


def test_exact_consensus_refund_rejects_split_share(env):
    sub_id = _disputed(env)
    _mock_verdict(env.vm, "refund", provider_bps=0, confidence=80)
    _adjudicate(env, sub_id)
    # Validator re-run returning a split (500 bps) instead of a refund
    # must disagree: the agreed payout (0 to provider) would differ.
    env.vm.clear_mocks()
    _mock_verdict(env.vm, "split", provider_bps=500, confidence=80)
    assert env.vm.run_validator() is False


def test_confidence_tolerance_kept_within_20(env):
    # Confidence ±20 tolerance is kept (it does not affect the payout):
    # same bps, confidence 80 vs 90 must still agree.
    sub_id = _disputed(env)
    _mock_verdict(env.vm, "split", provider_bps=2500, confidence=80)
    _adjudicate(env, sub_id)
    env.vm.clear_mocks()
    _mock_verdict(env.vm, "split", provider_bps=2500, confidence=90)
    assert env.vm.run_validator() is True
