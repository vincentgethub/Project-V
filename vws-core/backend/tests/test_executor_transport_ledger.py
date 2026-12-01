"""R2: exact kill tests for the executor's transport-ledger code (C1 survivors of run 46207424790).

Every call whose mutant would raise is captured and then asserted by exact type, exact message and state, so a
mutant fails an assertion instead of crashing the test. Nothing here edits or reuses a committed test body.
"""

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Literal, TypeVar
from uuid import uuid4

import pytest

from backend.core.database import ExecutionOrderRecord, SecurityEvent
from backend.core.errors import (
    DataIntegrityError,
    ProviderError,
    ReconciliationError,
)
from backend.core.system_state import SystemState
from backend.execution.alpaca_executor import AlpacaExecutor
from backend.execution.models import BrokerOrder
from backend.execution.worker import SingleAttemptWorker, TransportRecord, TransportState
from backend.tests.test_attempt_fence import (
    HaltNotices,
    PhysicalPaperBroker,
    evidence,
    held_position,
)
from backend.tests.test_auto_execution import AUTO, executor
from backend.tests.test_swarm_and_callbacks import Harness, deliver, make_research_harness

harness = make_research_harness
T = TypeVar("T")

CONTRADICTION = "Durable transport contradiction requires operator review; no restoration"
REPAIR_FAILED = "Journaled protection and old-level restoration could not be confirmed; HALTED"
PENDING = "EX-05: unresolved physical attempt forbids a conflicting repair"
AMBIGUOUS = "Ambiguous order and failed lookup; HALTED, no retry"


def captured(call: Callable[[], T]) -> T | Exception:
    try:
        return call()
    except Exception as error:
        return error


async def captured_async(awaitable: Awaitable[T]) -> T | Exception:
    try:
        return await awaitable
    except Exception as error:
        return error


async def entered(h: Harness) -> tuple[AlpacaExecutor, ExecutionOrderRecord]:
    built = executor(h, PhysicalPaperBroker(h))
    await built.enter((await deliver(h)).proposal_id)
    return built, next(row for row in built._instructions() if row.role == "ENTRY")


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
    built, entry = await entered(harness)
    try:
        proof = abandoned(entry.client_order_id)
        calls = stub_proof(built, monkeypatch, proof, entry)
        built._record_transport(proof)
        got = captured(lambda: built._durable_transport_proof(entry))
        assert got is proof
        assert calls == [entry.client_order_id]
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_DTP_2_no_worker_proof_means_no_proof_and_no_ledger_query_result(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, entry = await entered(harness)
    try:
        calls = stub_proof(built, monkeypatch, abandoned("another-client-id"), entry)
        assert captured(lambda: built._durable_transport_proof(entry)) is None
        assert calls == [entry.client_order_id]
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_DTP_3_a_worker_proof_without_any_ledger_event_is_refused(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, entry = await entered(harness)
    try:
        stub_proof(built, monkeypatch, abandoned(entry.client_order_id), entry)
        assert captured(lambda: built._durable_transport_proof(entry)) is None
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
    built, entry = await entered(harness)
    try:
        proof = abandoned(entry.client_order_id)
        stub_proof(built, monkeypatch, proof, entry)
        harness.state.ledger.append(
            SecurityEvent,
            kind="EXECUTION_ATTEMPT_ABANDONED",
            detail=detail_for(built, harness, proof, **NEAR_MISSES[field]),
        )
        assert captured(lambda: built._durable_transport_proof(entry)) is None
        # The same event with the right field is accepted, so only that field decided.
        harness.state.ledger.append(
            SecurityEvent,
            kind="EXECUTION_ATTEMPT_ABANDONED",
            detail=detail_for(built, harness, proof),
        )
        assert captured(lambda: built._durable_transport_proof(entry)) is proof
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_DTP_5_an_event_of_another_kind_is_not_proof(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, entry = await entered(harness)
    try:
        proof = abandoned(entry.client_order_id)
        stub_proof(built, monkeypatch, proof, entry)
        harness.state.ledger.append(
            SecurityEvent,
            kind="EXECUTION_ATTEMPT_UNCERTAIN",
            detail=detail_for(built, harness, proof),
        )
        assert captured(lambda: built._durable_transport_proof(entry)) is None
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
    harness: Harness, kind: Kind, state: TransportState, never: bool, paused: bool
) -> None:
    built, entry = await entered(harness)
    try:
        broker_id = uuid4()
        record = TransportRecord(uuid4(), entry.client_order_id, state, "cancelled", kind, never)
        assert captured(lambda: built._record_transport(record, broker_order_id=broker_id)) is None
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
async def test_REC_2_without_a_broker_order_the_field_is_stored_as_null(harness: Harness) -> None:
    built, entry = await entered(harness)
    try:
        record = abandoned(entry.client_order_id, "EXECUTION_ATTEMPT_ABANDONED")
        assert captured(lambda: built._record_transport(record)) is None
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
async def test_OUT_1_a_plain_error_outcome_is_stored_without_a_reason_key(harness: Harness) -> None:
    built, entry = await entered(harness)
    try:
        assert captured(lambda: built._outcome(entry, "ERROR", ProviderError("canary"))) is None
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
async def test_OUT_2_a_fenced_not_sent_outcome_keeps_its_static_reason(harness: Harness) -> None:
    built, entry = await entered(harness)
    try:
        assert (
            captured(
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
    built, entry = await entered(harness)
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


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_CTX_1_lookup_binds_the_looked_up_client_id(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, _ = await entered(harness)
    try:
        seen = spy_context(built, monkeypatch)
        captured_result = await captured_async(built._lookup("vws-context-probe"))
        assert not isinstance(captured_result, Exception) or type(captured_result) is ProviderError
        assert seen == ["vws-context-probe"]
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_CTX_2_read_bound_and_cancel_bind_the_instruction_client_id(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, client, entry, old_stop = await held_position(harness)
    try:
        seen = spy_context(built, monkeypatch)
        broker = await captured_async(built._read_bound(old_stop))
        assert isinstance(broker, BrokerOrder)
        assert broker.client_order_id == old_stop.client_order_id
        assert seen == [old_stop.client_order_id]
        seen.clear()
        got = await captured_async(built._cancel_and_poll(old_stop, broker, verify_fills=False))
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
) -> None:
    built, entry = await entered(harness)
    try:
        notices = HaltNotices()
        harness.state.notifier.delegate = notices
        proof = abandoned(entry.client_order_id)
        got = await captured_async(
            built._confirm_abandoned_submit(entry, proof, None, ProviderError("canary"))
        )
        assert got is None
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
        broker = await captured_async(built._read_bound(old_stop))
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
