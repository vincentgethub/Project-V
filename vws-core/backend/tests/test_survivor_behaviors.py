"""Targeted behavior tests for the `_submit` / `_journaled_stop_repair` mutants that survived the C1 sample.

New file only: committed tests are untouched. Every test follows the captured() rule: it catches `Exception` only,
asserts the exact exception type, then the exact message, then the persisted state, so a mutant fails by AssertionError.
`_submit` is driven directly with its physical worker stubbed, so no fixture reaches the mutated lines through enter().
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from backend.core.errors import DataIntegrityError, EntryAdmissionRevoked
from backend.core.system_state import SystemState
from backend.execution.alpaca_executor import AlpacaExecutor
from backend.execution.worker import AttemptNotStartedError
from backend.tests.test_attempt_fence import PhysicalPaperBroker, evidence
from backend.tests.test_attempt_timeout import prepared_submit
from backend.tests.test_auto_execution import AUTO
from backend.tests.test_executor_transport_ledger import (
    abandoned,
    captured_async,
    completed_async,
    raise_plan,
    stub_proof,
)
from backend.tests.test_swarm_and_callbacks import Harness, make_research_harness
from backend.tests.test_v_stop_raises import entered as raise_entered
from backend.tests.test_v_stop_raises import target_filled as raise_target_filled

harness = make_research_harness


def worker_raises(
    built: AlpacaExecutor, monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    """Make only the FIRST physical attempt (the order submit) fail exactly like the real worker would, before any HTTP.

    Later attempts (client-ID lookups) go through the real worker unchanged.
    """
    original = built.worker.attempt
    calls: list[int] = []

    async def attempt(
        operation: Callable[[], Any], *, guard: Callable[[], None] = lambda: None
    ) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise error
        return await original(operation, guard=guard)

    monkeypatch.setattr(built.worker, "attempt", attempt)


def outcomes(h: Harness) -> list[dict[str, Any]]:
    return [dict(row) for row in evidence(h, "EXECUTION_SUBMIT_OUTCOME")]


async def finished(call: Awaitable[object]) -> Exception:
    """Run the call as its own task and return the Exception it ended with.

    A task that ended by cancellation (the original CancelledError escaping) is reported as a failed assertion,
    never as a crash: only Exception is caught, the task state is inspected.
    """
    task = asyncio.ensure_future(call)
    await asyncio.wait([task])
    assert not task.cancelled(), "the call ended cancelled instead of raising an Exception"
    error = task.exception()
    assert error is not None, "the call returned instead of raising"
    assert isinstance(error, Exception)
    return error


# ---- #44: a cancelled attempt whose lookup finds the broker order contradicts the never-entered proof ----


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_SUR_44_cancel_with_durable_proof_and_a_broker_order_is_a_contradiction(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = PhysicalPaperBroker(harness)
    built, intent, request, guard = await prepared_submit(harness, client, monkeypatch)
    try:
        proof = abandoned(intent.client_order_id)
        stub_proof(built, monkeypatch, proof, intent)
        built._record_transport(proof)
        broker_raw = client._submit_paper(request)
        worker_raises(built, monkeypatch, asyncio.CancelledError())
        error = await finished(built._submit(intent, request, guard=guard))
        assert type(error) is DataIntegrityError
        assert str(error) == "Broker order contradicts never-entered evidence; no restoration"
        assert client.lookups[-1] == intent.client_order_id
        assert len(evidence(harness, "EXECUTION_ATTEMPT_CONTRADICTION")) == 1
        recorded = evidence(harness, "EXECUTION_ATTEMPT_CONTRADICTION")[0]
        assert recorded["broker_order_id"] == broker_raw["id"]
        assert recorded["client_order_id"] == intent.client_order_id
        assert [(row["outcome"], row["error_type"]) for row in outcomes(harness)] == [
            ("ERROR", "ProviderError")
        ]
        assert built.state.current() == SystemState.HALTED
    finally:
        await built.close()


# ---- #52 / #56: a verified no-send is recorded as NOT_SENT with the exact error type ----


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_SUR_52_attempt_not_started_records_not_sent_with_its_error_type(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, intent, request, guard = await prepared_submit(
        harness, PhysicalPaperBroker(harness), monkeypatch
    )
    try:
        worker_raises(built, monkeypatch, AttemptNotStartedError("worker never started"))
        error = await captured_async(built._submit(intent, request, guard=guard))
        assert type(error) is EntryAdmissionRevoked
        assert str(error) == "worker never started"
        rows = outcomes(harness)
        assert len(rows) == 1
        assert rows[0]["outcome"] == "NOT_SENT"
        assert rows[0]["error_type"] == "AttemptNotStartedError"
        assert rows[0]["execution_order_id"] == str(intent.id)
        assert "reason" not in rows[0]
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_SUR_56_a_guard_revocation_is_recorded_as_not_sent_and_reraised_unchanged(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, intent, request, guard = await prepared_submit(
        harness, PhysicalPaperBroker(harness), monkeypatch
    )
    try:
        revoked = EntryAdmissionRevoked("host downgraded before the physical request")
        worker_raises(built, monkeypatch, revoked)
        error = await captured_async(built._submit(intent, request, guard=guard))
        assert type(error) is EntryAdmissionRevoked
        assert error is revoked
        assert str(error) == "host downgraded before the physical request"
        rows = outcomes(harness)
        assert len(rows) == 1
        assert rows[0]["outcome"] == "NOT_SENT"
        assert rows[0]["error_type"] == "EntryAdmissionRevoked"
        assert rows[0]["execution_order_id"] == str(intent.id)
    finally:
        await built.close()


# ---- #187 / #219: an existing primary stop-raise order makes the old repair ID a distinct journal ID ----


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_SUR_187_219_an_existing_primary_order_gets_a_distinct_old_repair_id(
    harness: Harness,
) -> None:
    built, client, entry = await raise_entered(harness)
    try:
        await raise_target_filled(harness, built, client)
        plan = await raise_plan(harness, built, entry)
        primary = "vws-m-" + plan.raise_id.hex
        await completed_async(built._repair_stop(entry, entry.qty, approval=plan))
        await built._cancel_sells(entry)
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
        assert level == plan.new_stop
        assert journal["new_client_id"] == primary + "-r"
        assert journal["old_client_id"] == "vws-j-" + journal["repair_id"] + "-old"
        assert journal["old_client_id"] != primary
    finally:
        await built.close()
