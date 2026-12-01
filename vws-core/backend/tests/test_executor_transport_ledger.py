"""R2: exact kill tests for the executor's transport-ledger code (C1 survivors of run 46207424790).

Every call whose mutant would raise is captured and then asserted by exact type, exact message and state, so a
mutant fails an assertion instead of crashing the test. Nothing here edits or reuses a committed test body.
"""

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal, TypeVar
from uuid import uuid4

import pytest

from backend.core.database import ExecutionOrderRecord, SecurityEvent
from backend.core.errors import (
    ConfigurationError,
    DataIntegrityError,
    ProviderError,
    ReconciliationError,
)
from backend.core.system_state import SystemState
from backend.execution.alpaca_executor import AlpacaExecutor
from backend.execution.exit_variants import StopRaiseApproval, stop_raise_plan
from backend.execution.models import BrokerOrder
from backend.execution.worker import SingleAttemptWorker, TransportRecord, TransportState
from backend.tests.test_attempt_fence import (
    HaltNotices,
    PhysicalPaperBroker,
    coverage,
    evidence,
    held_position,
)
from backend.tests.test_attempt_timeout import prepared_submit
from backend.tests.test_auto_execution import AUTO, executor
from backend.tests.test_swarm_and_callbacks import Harness, make_research_harness
from backend.tests.test_v_stop_raises import entered as raise_entered
from backend.tests.test_v_stop_raises import target_filled as raise_target_filled

harness = make_research_harness
T = TypeVar("T")

CONTRADICTION = "Durable transport contradiction requires operator review; no restoration"
REPAIR_FAILED = "Journaled protection and old-level restoration could not be confirmed; HALTED"
PENDING = "EX-05: unresolved physical attempt forbids a conflicting repair"
AMBIGUOUS = "Ambiguous order and failed lookup; HALTED, no retry"


def captured(call: Callable[[], object]) -> Exception:
    """The Exception (never a BaseException) the call raises; AssertionError if it raises nothing."""
    try:
        result = call()
    except Exception as error:
        return error
    raise AssertionError(f"nothing was raised; the call returned {result!r}")


async def captured_async(awaitable: Awaitable[object]) -> Exception:
    """Async twin of captured(): the raised Exception, or AssertionError if nothing is raised."""
    try:
        result = await awaitable
    except Exception as error:
        return error
    raise AssertionError(f"nothing was raised; the awaitable returned {result!r}")


def completed(call: Callable[[], T]) -> T:
    """The call's result; an Exception from a mutant becomes an AssertionError that names it."""
    try:
        return call()
    except Exception as error:
        raise AssertionError(f"unexpected {type(error).__name__}: {error}") from error


async def completed_async(awaitable: Awaitable[T]) -> T:
    """Async twin of completed()."""
    try:
        return await awaitable
    except Exception as error:
        raise AssertionError(f"unexpected {type(error).__name__}: {error}") from error


async def entered(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> tuple[AlpacaExecutor, ExecutionOrderRecord]:
    """The durable ENTRY intent, journaled by admission and stopped before any physical attempt.

    Nothing after the journal runs, so no outcome row is written and a mutant of _outcome cannot
    fail this setup: it can only fail the assertions of the test that calls _outcome itself.
    """
    built, intent, _request, _guard = await prepared_submit(h, PhysicalPaperBroker(h), monkeypatch)
    return built, intent


Kind = Literal[
    "EXECUTION_ATTEMPT_ABANDONED",
    "EXECUTION_ATTEMPT_UNCERTAIN",
    "EXECUTION_ATTEMPT_REFUSED",
    "EXECUTION_ATTEMPT_CONTRADICTION",
]


def abandoned(
    client_order_id: str | None, kind: Kind = "EXECUTION_ATTEMPT_ABANDONED"
) -> TransportRecord:
    return TransportRecord(
        uuid4(), client_order_id, TransportState.ABANDONED, "timeout", kind, True
    )


def detail_for(
    built: AlpacaExecutor, h: Harness, proof: TransportRecord, **override: Any
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "attempt_id": str(proof.attempt_id),
        "client_order_id": proof.client_order_id,
        "account_id": built.modes.account_id,
        "environment": built.environment,
        "state": proof.state.value,
        "reason": proof.reason,
        "timestamp": h.clock.now().isoformat(),
        "never_entered_transport": proof.never_entered_transport,
        "broker_order_id": None,
    }
    return {**base, **override}


def stub_proof(
    built: AlpacaExecutor,
    monkeypatch: pytest.MonkeyPatch,
    proof: TransportRecord,
    entry: ExecutionOrderRecord,
) -> list[str]:
    calls: list[str] = []

    def durable(client_order_id: str) -> TransportRecord | None:
        calls.append(client_order_id)
        return proof if client_order_id == entry.client_order_id else None

    monkeypatch.setattr(built.worker, "durable_abandonment", durable)
    return calls


# ---- _durable_transport_proof (alpaca_executor.py:955-976) ----


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_DTP_1_a_matching_durable_abandoned_event_returns_the_same_proof_object(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, entry = await entered(harness, monkeypatch)
    try:
        proof = abandoned(entry.client_order_id)
        calls = stub_proof(built, monkeypatch, proof, entry)
        built._record_transport(proof)
        got = completed(lambda: built._durable_transport_proof(entry))
        assert got is proof
        assert calls == [entry.client_order_id]
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_DTP_2_no_worker_proof_means_no_proof_and_no_ledger_query_result(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, entry = await entered(harness, monkeypatch)
    try:
        calls = stub_proof(built, monkeypatch, abandoned("another-client-id"), entry)
        assert completed(lambda: built._durable_transport_proof(entry)) is None
        assert calls == [entry.client_order_id]
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_DTP_3_a_worker_proof_without_any_ledger_event_is_refused(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, entry = await entered(harness, monkeypatch)
    try:
        stub_proof(built, monkeypatch, abandoned(entry.client_order_id), entry)
        assert completed(lambda: built._durable_transport_proof(entry)) is None
    finally:
        await built.close()


NEAR_MISSES: dict[str, dict[str, Any]] = {
    "attempt_id": {"attempt_id": "00000000-0000-4000-8000-000000000001"},
    "client_order_id": {"client_order_id": "vws-other-client-id"},
    "account_id": {"account_id": "another-account"},
    "environment": {"environment": "LIVE"},
    "state": {"state": "ENTERED"},
    "never_entered_transport": {"never_entered_transport": False},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("field", sorted(NEAR_MISSES))
async def test_DTP_4_an_event_wrong_in_exactly_one_field_is_not_proof(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    built, entry = await entered(harness, monkeypatch)
    try:
        proof = abandoned(entry.client_order_id)
        stub_proof(built, monkeypatch, proof, entry)
        harness.state.ledger.append(
            SecurityEvent,
            kind="EXECUTION_ATTEMPT_ABANDONED",
            detail=detail_for(built, harness, proof, **NEAR_MISSES[field]),
        )
        assert completed(lambda: built._durable_transport_proof(entry)) is None
        # The same event with the right field is accepted, so only that field decided.
        harness.state.ledger.append(
            SecurityEvent,
            kind="EXECUTION_ATTEMPT_ABANDONED",
            detail=detail_for(built, harness, proof),
        )
        assert completed(lambda: built._durable_transport_proof(entry)) is proof
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_DTP_5_an_event_of_another_kind_is_not_proof(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, entry = await entered(harness, monkeypatch)
    try:
        proof = abandoned(entry.client_order_id)
        stub_proof(built, monkeypatch, proof, entry)
        harness.state.ledger.append(
            SecurityEvent,
            kind="EXECUTION_ATTEMPT_UNCERTAIN",
            detail=detail_for(built, harness, proof),
        )
        assert completed(lambda: built._durable_transport_proof(entry)) is None
    finally:
        await built.close()


# ---- _record_transport (alpaca_executor.py:666-690) ----


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize(
    ("kind", "state", "never", "paused"),
    [
        ("EXECUTION_ATTEMPT_ABANDONED", TransportState.ABANDONED, True, True),
        ("EXECUTION_ATTEMPT_UNCERTAIN", TransportState.ENTERED, False, True),
        ("EXECUTION_ATTEMPT_CONTRADICTION", TransportState.ABANDONED, True, False),
    ],
)
async def test_REC_1_the_record_is_written_with_exactly_the_evidence_fields(
    harness: Harness,
    kind: Kind,
    state: TransportState,
    never: bool,
    paused: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built, entry = await entered(harness, monkeypatch)
    try:
        broker_id = uuid4()
        record = TransportRecord(uuid4(), entry.client_order_id, state, "cancelled", kind, never)
        assert completed(lambda: built._record_transport(record, broker_order_id=broker_id)) is None
        saved = evidence(harness, kind)[-1]
        stamp = datetime.fromisoformat(saved["timestamp"])
        assert stamp.tzinfo is not None and stamp <= harness.clock.now()
        assert {key: value for key, value in saved.items() if key != "timestamp"} == {
            "attempt_id": str(record.attempt_id),
            "client_order_id": entry.client_order_id,
            "account_id": built.modes.account_id,
            "environment": built.environment,
            "state": state.value,
            "reason": "cancelled",
            "never_entered_transport": never,
            "broker_order_id": str(broker_id),
        }
        if paused:
            pause = built.modes._read()
            assert pause is not None and pause.paused
        assert harness.state.current() != SystemState.HALTED
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_REC_2_without_a_broker_order_the_field_is_stored_as_null(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, entry = await entered(harness, monkeypatch)
    try:
        record = abandoned(entry.client_order_id, "EXECUTION_ATTEMPT_ABANDONED")
        assert completed(lambda: built._record_transport(record)) is None
        assert evidence(harness, "EXECUTION_ATTEMPT_ABANDONED")[-1]["broker_order_id"] is None
    finally:
        await built.close()


# ---- _journaled_stop_repair contradiction query (alpaca_executor.py:2616-2630) ----


def steps(h: Harness) -> list[str | None]:
    return [row.get("step") for row in evidence(h, "PROTECTION_REPAIR")]


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("which", ["new_client_id", "old_client_id"])
async def test_JSR_1_a_contradiction_for_either_repair_id_forbids_restoration(
    harness: Harness, which: str
) -> None:
    built, client, entry, _ = await held_position(harness)
    try:
        assert entry.stop_price is not None
        qty = int(client.positions[0]["qty"])
        journal = built._begin_protection_repair(entry, qty, entry.stop_price, entry.stop_price)
        built._record_transport(
            abandoned(str(journal[which]), "EXECUTION_ATTEMPT_CONTRADICTION"),
            broker_order_id=uuid4(),
        )
        before = len(client.transport)
        got = await captured_async(
            built._journaled_stop_repair(entry, qty, entry.stop_price, entry.stop_price)
        )
        assert type(got) is DataIntegrityError
        assert str(got) == CONTRADICTION
        assert "CANCEL" not in steps(harness)
        assert not [kind for kind, _ in client.transport[before:] if kind in {"submit", "cancel"}]
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("miss", ["kind", "account_id", "environment", "client_order_id"])
async def test_JSR_2_an_event_that_misses_one_criterion_is_not_a_contradiction(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, miss: str
) -> None:
    built, client, entry, _ = await held_position(harness)
    try:
        assert entry.stop_price is not None
        qty = int(client.positions[0]["qty"])
        journal = built._begin_protection_repair(entry, qty, entry.stop_price, entry.stop_price)
        proof = abandoned(str(journal["new_client_id"]), "EXECUTION_ATTEMPT_CONTRADICTION")
        kind = (
            "EXECUTION_ATTEMPT_UNCERTAIN" if miss == "kind" else "EXECUTION_ATTEMPT_CONTRADICTION"
        )
        override = {
            "account_id": {"account_id": "another-account"},
            "environment": {"environment": "LIVE"},
            "client_order_id": {"client_order_id": "vws-other-client-id"},
        }.get(miss, {})
        harness.state.ledger.append(
            SecurityEvent, kind=kind, detail=detail_for(built, harness, proof, **override)
        )
        monkeypatch.setattr(
            SingleAttemptWorker, "has_pending_attempts", property(lambda self: True)
        )
        got = await captured_async(
            built._journaled_stop_repair(entry, qty, entry.stop_price, entry.stop_price)
        )
        assert type(got) is ReconciliationError
        assert str(got) == REPAIR_FAILED
        assert type(got.__cause__) is ReconciliationError and str(got.__cause__) == PENDING
        assert harness.state.current() == SystemState.HALTED
        assert "CANCEL" not in steps(harness)
    finally:
        await built.close()


# ---- _outcome (alpaca_executor.py:894-943) ----


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_OUT_1_a_plain_error_outcome_is_stored_without_a_reason_key(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, entry = await entered(harness, monkeypatch)
    try:
        assert completed(lambda: built._outcome(entry, "ERROR", ProviderError("canary"))) is None
        assert evidence(harness, "EXECUTION_SUBMIT_OUTCOME")[-1] == {
            "execution_order_id": str(entry.id),
            "account_id": built.modes.account_id,
            "environment": built.environment,
            "outcome": "ERROR",
            "error_type": "ProviderError",
        }
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_OUT_2_a_fenced_not_sent_outcome_keeps_its_static_reason(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, entry = await entered(harness, monkeypatch)
    try:
        assert (
            completed(
                lambda: built._outcome(
                    entry, "NOT_SENT", ProviderError("canary"), reason="fenced before transport"
                )
            )
            is None
        )
        assert evidence(harness, "EXECUTION_SUBMIT_OUTCOME")[-1] == {
            "execution_order_id": str(entry.id),
            "account_id": built.modes.account_id,
            "environment": built.environment,
            "outcome": "NOT_SENT",
            "error_type": "ProviderError",
            "reason": "fenced before transport",
        }
    finally:
        await built.close()


# ---- _lookup_after_attempt (alpaca_executor.py:945-953) ----


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_LAA_1_a_failed_lookup_halts_with_the_lookup_fault_and_a_static_message(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, entry = await entered(harness, monkeypatch)
    try:
        notices = HaltNotices()
        harness.state.notifier.delegate = notices

        async def failing(client_id: str) -> None:
            raise DataIntegrityError("offline lookup canary")

        monkeypatch.setattr(built, "_lookup", failing)
        got = await captured_async(built._lookup_after_attempt(entry, ProviderError("original")))
        assert type(got) is ProviderError
        assert str(got) == AMBIGUOUS
        assert got.__cause__ is None and got.__suppress_context__ is True
        assert harness.state.current() == SystemState.HALTED
        assert ("HALTED", "fault: DataIntegrityError") in notices.calls
        outcome = evidence(harness, "EXECUTION_SUBMIT_OUTCOME")[-1]
        assert outcome["outcome"] == "ERROR" and outcome["error_type"] == "ProviderError"
    finally:
        await built.close()


# ---- order_context argument (lines 866, 1756, 1932, 1947) ----


def spy_context(built: AlpacaExecutor, monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    seen: list[str | None] = []
    original = built.worker.order_context

    @contextmanager
    def spy(client_order_id: str) -> Iterator[None]:
        seen.append(client_order_id)
        with original(client_order_id):
            yield

    monkeypatch.setattr(built.worker, "order_context", spy)
    return seen


LOOKUP_UNAVAILABLE = "Client-ID lookup is unavailable; never retry this intent"


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_CTX_2_read_bound_and_cancel_bind_the_instruction_client_id(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, client, entry, old_stop = await held_position(harness)
    try:
        seen = spy_context(built, monkeypatch)
        broker = await completed_async(built._read_bound(old_stop))
        assert isinstance(broker, BrokerOrder)
        assert broker.client_order_id == old_stop.client_order_id
        assert seen == [old_stop.client_order_id]
        seen.clear()
        got = await completed_async(built._cancel_and_poll(old_stop, broker, verify_fills=False))
        assert isinstance(got, BrokerOrder) and not got.is_open
        assert len(seen) >= 2 and set(seen) == {old_stop.client_order_id}
    finally:
        await built.close()


# ---- _confirm_abandoned_submit (alpaca_executor.py:978-1006) ----

NOT_ENTERED_NOTICE = (
    "{env} · HALTED: durable never-entered proof contradicts a broker order; "
    "protection repair refused; inspect broker urgently."
)


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_CAS_1_without_a_broker_order_the_submit_is_recorded_not_sent_and_halted(
    harness: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built, entry = await entered(harness, monkeypatch)
    try:
        notices = HaltNotices()
        harness.state.notifier.delegate = notices
        proof = abandoned(entry.client_order_id)
        await completed_async(
            built._confirm_abandoned_submit(entry, proof, None, ProviderError("canary"))
        )
        assert evidence(harness, "EXECUTION_SUBMIT_OUTCOME")[-1] == {
            "execution_order_id": str(entry.id),
            "account_id": built.modes.account_id,
            "environment": built.environment,
            "outcome": "NOT_SENT",
            "error_type": "ProviderError",
            "reason": "fenced before transport",
        }
        assert harness.state.current() == SystemState.HALTED
        assert notices.calls == [("HALTED", "fenced before transport")]
        assert evidence(harness, "EXECUTION_ATTEMPT_CONTRADICTION") == ()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_CAS_2_a_broker_order_contradicts_the_proof_with_exact_evidence_and_notice(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, _client, _entry, old_stop = await held_position(harness)
    try:
        broker = await completed_async(built._read_bound(old_stop))
        assert isinstance(broker, BrokerOrder)
        notices = HaltNotices()
        harness.state.notifier.delegate = notices
        sent: list[tuple[str, bool, object]] = []

        async def notice(text: str, urgent: bool, order_id: object) -> None:
            sent.append((text, urgent, order_id))

        monkeypatch.setattr(built, "_trade_notice", notice)
        proof = abandoned(old_stop.client_order_id)
        got = await captured_async(
            built._confirm_abandoned_submit(old_stop, proof, broker, ProviderError("canary"))
        )
        assert type(got) is DataIntegrityError
        assert str(got) == "Broker order contradicts never-entered evidence; no restoration"
        saved = evidence(harness, "EXECUTION_ATTEMPT_CONTRADICTION")[-1]
        assert {key: value for key, value in saved.items() if key != "timestamp"} == {
            "attempt_id": str(proof.attempt_id),
            "client_order_id": old_stop.client_order_id,
            "account_id": built.modes.account_id,
            "environment": built.environment,
            "state": TransportState.ABANDONED.value,
            "reason": "timeout",
            "never_entered_transport": True,
            "broker_order_id": str(broker.order_id),
        }
        outcome = evidence(harness, "EXECUTION_SUBMIT_OUTCOME")[-1]
        assert outcome["outcome"] == "ERROR" and outcome["error_type"] == "ProviderError"
        assert "reason" not in outcome
        assert harness.state.current() == SystemState.HALTED
        assert notices.calls[-1] == ("HALTED", "Broker order contradicts durable never-sent proof")
        assert sent == [(NOT_ENTERED_NOTICE.format(env=built.environment), True, old_stop.order_id)]
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_INIT_1_construction_wires_the_transport_recorder_and_the_halt_callback(
    harness: Harness,
) -> None:
    built = completed(lambda: executor(harness, PhysicalPaperBroker(harness)))
    try:
        assert type(built) is AlpacaExecutor
        assert built.worker._recorder == built._record_transport
        assert built.worker._refusal_error == built.state.halt_for_error
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_INIT_2_the_worker_refuses_a_missing_recorder_or_halt_callback_by_name(
    harness: Harness,
) -> None:
    built = executor(harness, PhysicalPaperBroker(harness))
    try:
        missing: Any = None
        no_recorder = captured(
            lambda: built.worker.set_transport_recorder(
                missing, on_refusal_error=built.state.halt_for_error
            )
        )
        assert type(no_recorder) is ConfigurationError
        assert str(no_recorder) == "Order worker requires a transport recorder"
        no_callback = captured(
            lambda: built.worker.set_transport_recorder(
                built._record_transport, on_refusal_error=missing
            )
        )
        assert type(no_callback) is ConfigurationError
        assert str(no_callback) == "Order worker requires a refusal-error HALT callback"
        assert built.worker._recorder == built._record_transport
        assert built.worker._refusal_error == built.state.halt_for_error
    finally:
        await built.close()


# ---- _journaled_stop_repair: full repair and standalone refusal ----


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_JSR_4_a_full_repair_cancels_the_old_stop_once_and_restores_exact_coverage(
    harness: Harness,
) -> None:
    built, client, entry, _old_stop = await held_position(harness)
    try:
        qty = int(client.positions[0]["qty"])
        assert entry.stop_price is not None
        before = len(client.transport)
        level, journal = await completed_async(
            built._journaled_stop_repair(entry, qty, entry.stop_price, entry.stop_price)
        )
        assert level == entry.stop_price
        assert [kind for kind, _ in client.transport[before:]].count("cancel") == 1
        assert steps(harness) == [None, "CANCEL", "SUBMIT", "SUBMIT"]
        assert journal["step"] == "SUBMIT"
        assert coverage(harness, client, entry) == qty
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_JSR_5_standalone_repair_without_a_recorded_approval_is_refused_by_name(
    harness: Harness,
) -> None:
    built, client, entry, _old_stop = await held_position(harness)
    try:
        qty = int(client.positions[0]["qty"])
        assert entry.stop_price is not None
        got = await captured_async(
            built._journaled_stop_repair(
                entry, qty, entry.stop_price, entry.stop_price, standalone_repair=True
            )
        )
        assert type(got) is DataIntegrityError
        assert str(got) == "Standalone stop repair requires a recorded approval"
        assert "SELECT" not in steps(harness)
        assert not built.modes.entries_enabled
    finally:
        await built.close()


async def raise_plan(
    h: Harness, built: AlpacaExecutor, entry: ExecutionOrderRecord
) -> StopRaiseApproval:
    """A recorded, valid stop-raise approval for the held entry (the committed EX-05 recipe)."""
    inputs = await built._fresh_exit_inputs(entry)
    assert entry.stop_price is not None
    plan = stop_raise_plan(
        built._held_entry(entry),
        await built._held_observation(entry, inputs),
        built.calendar,
        h.clock.now(),
        raise_id=uuid4(),
        qty=entry.qty,
        old_stop=entry.stop_price,
        last_trade=inputs.market.last_price,
        quote_at=inputs.market.last_price_ts,
        stale_quote_seconds=h.settings.stale_quote_seconds,
        trail_atr_mult=Decimal(3),
        config_hash=h.settings.config_hash,
        yaml_hash=h.config.config_hash,
    )
    assert plan is not None
    h.state.ledger.append(
        SecurityEvent, kind="STOP_RAISE_APPROVAL", detail=plan.model_dump(mode="json")
    )
    return plan


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_JSR_3_standalone_repair_selects_the_approved_stop_and_a_completed_raise_is_rebased(
    harness: Harness,
) -> None:
    built, client, entry = await raise_entered(harness)
    try:
        await raise_target_filled(harness, built, client)
        plan = await raise_plan(harness, built, entry)
        await built._cancel_sells(entry)
        before = len(client.posts)
        level, journal = await completed_async(
            built._journaled_stop_repair(
                entry,
                entry.qty,
                plan.old_stop,
                plan.new_stop,
                approval=plan,
                standalone_repair=True,
            )
        )
        raise_hex = plan.raise_id.hex
        assert level == plan.new_stop
        assert steps(harness) == [None, "CANCEL", "SELECT", "SUBMIT", "SUBMIT"]
        assert journal["step"] == "SUBMIT"
        assert journal["new_client_id"] == "vws-m-" + raise_hex + "-r"
        assert journal["old_client_id"] == "vws-m-" + raise_hex
        assert len(client.posts) - before == 1
        assert client.posts[-1] == {
            "symbol": entry.symbol,
            "qty": str(entry.qty),
            "side": "sell",
            "type": "stop",
            "time_in_force": "gtc",
            "client_order_id": "vws-m-" + raise_hex + "-r",
            "stop_price": f"{plan.new_stop:.2f}",
        }
        # A completed raise is rebased: its own IDs are not reused as new repair IDs.
        built._stop_moved(plan, "REPAIRED", level)
        again, rebased = await completed_async(
            built._journaled_stop_repair(
                entry, entry.qty, plan.new_stop, plan.new_stop, approval=plan
            )
        )
        assert again == plan.new_stop
        assert steps(harness)[5:] == [None, "REBASE", "CANCEL", "SUBMIT", "SUBMIT"]
        assert rebased["approval"] is None and rebased["superseded_approval"] is not None
        assert rebased["standalone"] is True
        assert rebased["new_client_id"] == "vws-j-" + rebased["repair_id"] + "-new"
        assert rebased["old_client_id"] == "vws-j-" + rebased["repair_id"] + "-old"
    finally:
        await built.close()


async def journaled_with_order(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> tuple[AlpacaExecutor, PhysicalPaperBroker, ExecutionOrderRecord, dict[str, Any]]:
    """A journaled ENTRY intent plus the fake broker's own order for it, without enter() or any outcome."""
    client = PhysicalPaperBroker(h)
    built, intent, request, _guard = await prepared_submit(h, client, monkeypatch)
    raw = client._submit_paper(request)
    return built, client, intent, raw


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_LOOK_1_a_known_client_id_is_looked_up_bound_and_returned(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, client, intent, _raw = await journaled_with_order(harness, monkeypatch)
    try:
        seen = spy_context(built, monkeypatch)
        before = len(client.lookups)
        found = await completed_async(built._lookup(intent.client_order_id))
        assert isinstance(found, BrokerOrder)
        assert found.client_order_id == intent.client_order_id
        assert client.lookups[before:] == [intent.client_order_id]
        assert seen == [intent.client_order_id]
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_LOOK_2_an_unknown_client_id_is_a_verified_404_and_returns_none(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, client, _intent, _raw = await journaled_with_order(harness, monkeypatch)
    try:
        seen = spy_context(built, monkeypatch)
        before = len(client.lookups)
        assert await completed_async(built._lookup("vws-context-probe")) is None
        assert client.lookups[before:] == ["vws-context-probe"]
        assert seen == ["vws-context-probe"]
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_LOOK_3_a_transport_failure_is_the_static_unavailable_refusal(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, client, intent, _raw = await journaled_with_order(harness, monkeypatch)
    try:

        def unavailable(client_id: str) -> dict[str, Any]:
            raise TimeoutError("lookup transport canary")

        monkeypatch.setattr(client, "get_order_by_client_id", unavailable)
        got = await captured_async(built._lookup(intent.client_order_id))
        assert type(got) is ProviderError
        assert str(got) == LOOKUP_UNAVAILABLE
        assert got.__cause__ is None and got.__suppress_context__ is True
        assert harness.state.current() != SystemState.HALTED
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_LOOK_4_a_lookup_that_returns_another_order_is_refused(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, client, _intent, raw = await journaled_with_order(harness, monkeypatch)
    try:
        monkeypatch.setattr(client, "get_order_by_client_id", lambda client_id: raw)
        got = await captured_async(built._lookup("vws-another-client-id"))
        assert type(got) is ReconciliationError
        assert str(got) == "Client-ID lookup returned another order"
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_READ_1_an_entry_is_read_bound_observed_and_its_stop_child_is_proved(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, _client, intent, _raw = await journaled_with_order(harness, monkeypatch)
    try:
        seen = spy_context(built, monkeypatch)
        parent = await completed_async(built._read_bound(intent))
        assert isinstance(parent, BrokerOrder)
        assert parent.client_order_id == intent.client_order_id
        assert seen == [intent.client_order_id]
        observed = evidence(harness, "EXECUTION_ORDER_OBSERVED")
        names = [row["broker_order"]["client_order_id"] for row in observed]
        assert names[0] == intent.client_order_id and len(names) == 3
        assert all(name.startswith("generated-") for name in names[1:])
        stop = next(row for row in built._instructions() if row.role == "STOP")
        child = await completed_async(built._read_bound(stop))
        assert isinstance(child, BrokerOrder)
        assert child.client_order_id == stop.client_order_id
        assert child.parent_id == parent.order_id
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_READ_2_a_previously_bound_order_that_disappears_is_refused_with_its_cause(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, client, intent, _raw = await journaled_with_order(harness, monkeypatch)
    try:
        assert isinstance(await completed_async(built._read_bound(intent)), BrokerOrder)

        def gone(order_id: object, filter: object = None) -> dict[str, Any]:
            raise TimeoutError("bound read canary")

        monkeypatch.setattr(client, "get_order_by_id", gone)
        got = await captured_async(built._read_bound(intent))
        assert type(got) is ReconciliationError
        assert str(got) == "Previously bound broker order disappeared"
        assert type(got.__cause__) is TimeoutError and str(got.__cause__) == "bound read canary"
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_JSR_6_a_rejected_new_stop_cancels_it_and_restores_the_old_level(
    harness: Harness,
) -> None:
    built, client, entry = await raise_entered(harness)
    try:
        await raise_target_filled(harness, built, client)
        plan = await raise_plan(harness, built, entry)
        await built._cancel_sells(entry)
        client.raise_fault = "reject-once"
        before = len(client.posts)
        level, journal = await completed_async(
            built._journaled_stop_repair(
                entry, entry.qty, plan.old_stop, plan.new_stop, approval=plan
            )
        )
        raise_hex = plan.raise_id.hex
        assert level == plan.old_stop
        assert steps(harness) == [None, "CANCEL", "SUBMIT", "CANCEL_NEW", "RESTORE"]
        assert journal["step"] == "RESTORE"
        sent = client.posts[before:]
        assert [post["client_order_id"] for post in sent] == [
            "vws-m-" + raise_hex,
            "vws-m-" + raise_hex + "-r",
        ]
        assert sent[-1]["stop_price"] == f"{plan.old_stop:.2f}"
    finally:
        await built.close()


def seeded_order(h: Harness, client: PhysicalPaperBroker, client_id: str) -> dict[str, Any]:
    """A broker order the fake already holds, written by hand: no admission, no enter(), no journal."""
    raw: dict[str, Any] = {
        "id": str(uuid4()),
        "client_order_id": client_id,
        "symbol": "AAPL",
        "side": "buy",
        "type": "limit",
        "qty": "1",
        "filled_qty": "0",
        "status": "new",
        "time_in_force": "day",
        "order_class": "simple",
        "limit_price": "10.00",
        "submitted_at": h.clock.now().isoformat(),
        "legs": None,
    }
    client.orders[client_id] = raw
    return raw


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_LOOK_5_a_direct_lookup_without_enter_returns_the_exact_broker_order(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = PhysicalPaperBroker(harness)
    built = executor(harness, client)
    try:
        raw = seeded_order(harness, client, "vws-direct-1")
        seen = spy_context(built, monkeypatch)
        found = await completed_async(built._lookup("vws-direct-1"))
        assert isinstance(found, BrokerOrder)
        assert found.client_order_id == "vws-direct-1"
        assert str(found.order_id) == raw["id"]
        assert client.lookups == ["vws-direct-1"]
        assert seen == ["vws-direct-1"]
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_LOOK_6_a_direct_lookup_of_an_unknown_id_is_a_verified_404_and_returns_none(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = PhysicalPaperBroker(harness)
    built = executor(harness, client)
    try:
        seen = spy_context(built, monkeypatch)
        assert await completed_async(built._lookup("vws-direct-missing")) is None
        assert client.lookups == ["vws-direct-missing"]
        assert seen == ["vws-direct-missing"]
    finally:
        await built.close()
