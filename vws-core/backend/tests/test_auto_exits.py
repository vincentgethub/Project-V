"""AX-24..31: protected recovery, fixed exits, capped shares and bounded attempts."""

import re
from collections.abc import Awaitable
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Generic, TypeVar, cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.database import DataSnapshot, ExecutionOrderRecord
from backend.core.errors import (
    ExecutionDisabledError,
    OrderRejectedError,
    ProviderError,
    ReconciliationError,
)
from backend.core.system_state import SystemState
from backend.data.data_layer import AsyncAlpacaMarketData, _bars_digest
from backend.data.fill_polling import ObservedFill
from backend.domain.models import MarketStatus, Side
from backend.execution.alpaca_executor import ProtectionRecovery
from backend.execution.modes import ModeStore
from backend.tests.test_auto_execution import (
    AUTO,
    FakeTradingClient,
    executor,
    fill_entry,
    journal_existing_partial_repair,
)
from backend.tests.test_swarm_and_callbacks import Harness, deliver, make_research_harness

harness = make_research_harness
_T = TypeVar("_T")


async def _awaited_or_assert(label: str, pending: Awaitable[_T]) -> _T:
    """An executor step that is expected to return must fail by assertion, not by raising."""
    result: _T | None = None
    error: Exception | None = None
    try:
        result = await pending
    except Exception as caught:
        error = caught
    assert error is None, f"{label} raised {type(error).__name__}: {error}"
    return cast(_T, result)


_E = TypeVar("_E", bound=Exception)


@dataclass(frozen=True)
class _Raised(Generic[_E]):
    value: _E


async def _raises_or_assert(
    expected: type[_E], pending: Awaitable[object], match: str | None = None
) -> _Raised[_E]:
    """A refusal must fail by assertion when it is missing or of another type (pytest.raises semantics)."""
    error: Exception | None = None
    try:
        await pending
    except Exception as caught:
        error = caught
    assert error is not None, f"DID NOT RAISE {expected.__name__}"
    assert isinstance(error, expected), (
        f"expected {expected.__name__}, got {type(error).__name__}: {error}"
    )
    if match is not None:
        assert re.search(match, str(error)) is not None, f"{match!r} not found in {str(error)!r}"
    return _Raised(error)


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("scenario", ["same_hard_event", "canceled_exit"])
async def test_AX_29_completed_broker_cancel_and_repeated_event_keep_bounded_exit_work(
    harness: Harness, scenario: str
) -> None:
    from backend.execution.storage import exit_cycles
    from backend.tests.test_auto_safety import assert_paper_shares_protected

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    try:
        await built.enter(alert.proposal_id)
        await fill_entry(harness, client, built)
        entry = next(row for row in built._instructions() if row.role == "ENTRY")
        if scenario == "same_hard_event":
            built.realtime_exit = lambda symbol, first_fill: ("DELIST", "a" * 64)
            refresh_quotes(harness)
        else:
            refresh_quotes(harness, suspect=True)
        await _awaited_or_assert("monitor", built.monitor())
        previous = next((row for row in built._instructions() if row.role == "EXIT"), None)
        assert previous is not None, "monitor left no EXIT instruction"
        broker = await built._read_bound(previous)
        assert broker is not None
        await built._cancel_confirmed(previous, broker)
        if scenario == "same_hard_event":
            await built._ensure_stop(entry, entry.qty)
            with Session(harness.state.engine) as session:
                cycle = exit_cycles(session)[-1]
            built._cycle_event(cycle, "FAILED")
            assert_paper_shares_protected(harness, client)
            for _ in range(2):
                await _awaited_or_assert("monitor", built.monitor())
            assert len(client.posts) == 3
            with Session(harness.state.engine) as session:
                assert len(exit_cycles(session)) == 2
            assert built._protection_repairs() == () and built.modes.entries_enabled
            assert_paper_shares_protected(harness, client)
        else:
            await _awaited_or_assert("monitor", built.monitor())
            assert len(client.posts) == 4
            current = client.orders[client.posts[-1]["client_order_id"]]
            assert current["type"] == "limit" and current["time_in_force"] == "day"
            assert current["status"] == "new" and current["qty"] == str(entry.qty)
            assert built._protection_repairs() and not built.modes.entries_enabled
            current["status"], current["filled_qty"] = "filled", current["qty"]
            client.positions.clear()
            built.observe_fill(
                ObservedFill(
                    account_id=entry.account_id,
                    broker_fill_id="completed-retry-after-cancel",
                    broker_order_id=UUID(current["id"]),
                    symbol=entry.symbol,
                    side=Side.SELL,
                    qty=entry.qty,
                    price=Decimal(current["limit_price"]),
                    filled_at=harness.clock.now(),
                )
            )
            await _awaited_or_assert("monitor", built.monitor())
            assert built._protection_repairs() == () and built.modes.entries_enabled
            assert len(client.posts) == 4
            assert_paper_shares_protected(harness, client)
        assert harness.state.current() == SystemState.RUNNING
        assert sum(row["side"] == "buy" for row in client.posts) == 1
        harness.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("fault", ["quantity_changed", "terminal_id_collision"])
async def test_AX_29_late_exit_guard_refuses_sell_and_restores_exact_remaining_stop(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    from typing import Any

    from backend.execution.alpaca_executor import parse_order
    from backend.tests.test_auto_safety import assert_paper_shares_protected

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    try:
        await built.enter(alert.proposal_id)
        parent, _ = await fill_entry(harness, client, built)
        entry = next(row for row in built._instructions() if row.role == "ENTRY")
        assert entry.stop_price is not None
        refresh_quotes(harness, suspect=True)
        reasons: list[str] = []
        original_step = built._exit_step

        async def step(managed: ExecutionOrderRecord, qty: int) -> bool:
            try:
                return await original_step(managed, qty)
            except ReconciliationError as error:
                reasons.append(str(error))
                raise

        monkeypatch.setattr(built, "_exit_step", step)
        if fault == "quantity_changed":
            original_cancel = client._cancel_paper
            captured = False

            def cancel(identity: Any) -> None:
                nonlocal captured
                if not captured:
                    assert built._protection_repairs() and not built.modes.entries_enabled
                    captured = True
                    stop = next(row for row in parent["legs"] if row["type"] == "stop")
                    stop["filled_qty"], stop["status"] = "1", "partially_filled"
                    client.positions[0]["qty"] = str(entry.qty - 1)
                    assert entry.stop_price is not None
                    built.observe_fill(
                        ObservedFill(
                            account_id=entry.account_id,
                            broker_fill_id="fill-during-exit-cancel",
                            broker_order_id=UUID(stop["id"]),
                            symbol=entry.symbol,
                            side=Side.SELL,
                            qty=1,
                            price=entry.stop_price,
                            filled_at=harness.clock.now(),
                        )
                    )
                original_cancel(identity)

            monkeypatch.setattr(client, "_cancel_paper", cancel)
        else:
            identity = "vws-x-" + entry.client_order_id.removeprefix("vws-") + "-1"
            client.orders[identity] = {
                "id": str(uuid4()),
                "client_order_id": identity,
                "symbol": entry.symbol,
                "side": "sell",
                "type": "limit",
                "order_class": "simple",
                "time_in_force": "day",
                "qty": str(entry.qty),
                "filled_qty": "0",
                "status": "canceled",
                "limit_price": "100.00",
                "stop_price": None,
                "legs": None,
                "submitted_at": harness.clock.now().isoformat(),
            }

            def open_orders(filter: Any) -> list[dict[str, Any]]:
                assert filter.status.value == "open" and filter.nested
                return [
                    raw
                    for raw in client.orders.values()
                    if parse_order(raw).is_open or any(leg.is_open for leg in parse_order(raw).legs)
                ]

            monkeypatch.setattr(client, "get_orders", open_orders)
        with pytest.raises(ReconciliationError) as failed:
            await built.monitor()
        assert type(failed.value) is ReconciliationError
        assert str(failed.value) == "Automatic monitor failed closed"
        assert reasons == [
            "Exit would exceed verified held broker shares"
            if fault == "quantity_changed"
            else "Exit client ID already exists without a local instruction"
        ]
        assert len(client.posts) == 2 and client.posts[-1]["type"] == "stop"
        assert client.posts[-1]["qty"] == str(entry.qty - int(fault == "quantity_changed"))
        assert client.posts[-1]["stop_price"] == format(entry.stop_price, ".2f")
        assert harness.state.current() == SystemState.HALTED and not built.modes.entries_enabled
        assert built._protection_repairs() == ()
        assert_paper_shares_protected(harness, client)
        harness.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_EX_03_close_above_ema_keeps_next_session_protection_without_an_exit(
    harness: Harness,
) -> None:
    from backend.core.database import SecurityEvent
    from backend.execution.exit_variants import HeldEntry, HeldExitObservation
    from backend.notifications.callbacks import FreshInputs
    from backend.tests.test_auto_safety import assert_paper_shares_protected
    from backend.tests.test_v_execution import variant

    variant(harness, "TRAIL_EMA20")
    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)

    async def observation(entry: HeldEntry, fresh: FreshInputs) -> HeldExitObservation:
        day = built.calendar.last_completed_session(harness.clock.now() - timedelta(minutes=30))
        return HeldExitObservation(
            entry=entry,
            session=day,
            known_at=built.calendar.session_close(day) + timedelta(minutes=30),
            history_sha256="a" * 64,
            close=Decimal(102),
            ema20=Decimal(101),
            atr14=Decimal(2),
            verified_peak=entry.entry_limit + (entry.entry_limit - entry.initial_stop),
        )

    built.held_exit_observation = observation
    try:
        await built.enter(alert.proposal_id)
        parent, _ = await fill_entry(harness, client, built)
        day = built.calendar.add_sessions(harness.clock.now().date(), 1)
        harness.clock.current = built.calendar.session_open(day) + timedelta(minutes=35)
        refresh_quotes(harness)
        await _awaited_or_assert("monitor", built.monitor())
        assert len(client.posts) == 1
        assert all(row["status"] == "new" for row in parent["legs"])
        with Session(harness.state.engine) as session:
            assert (
                session.scalar(
                    select(SecurityEvent).where(SecurityEvent.kind == "HELD_EXIT_SIGNAL")
                )
                is None
            )
        assert harness.state.current() == SystemState.RUNNING
        assert_paper_shares_protected(harness, client)
        harness.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_EX_03_close_below_ema_at_next_session_open_records_signal_and_exits(
    harness: Harness,
) -> None:
    import json

    from backend.core.database import SecurityEvent
    from backend.execution.exit_variants import HeldEntry, HeldExitObservation
    from backend.notifications.callbacks import FreshInputs
    from backend.tests.test_v_execution import variant

    variant(harness, "TRAIL_EMA20")
    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    observed: list[HeldExitObservation] = []

    async def observation(entry: HeldEntry, fresh: FreshInputs) -> HeldExitObservation:
        day = built.calendar.last_completed_session(harness.clock.now() - timedelta(minutes=30))
        result = HeldExitObservation(
            entry=entry,
            session=day,
            known_at=built.calendar.session_close(day) + timedelta(minutes=30),
            history_sha256="a" * 64,
            close=Decimal(100),
            ema20=Decimal(101),
            atr14=Decimal(2),
            verified_peak=entry.entry_limit + (entry.entry_limit - entry.initial_stop),
        )
        observed.append(result)
        return result

    built.held_exit_observation = observation
    try:
        await built.enter(alert.proposal_id)
        parent, _ = await fill_entry(harness, client, built)
        day = built.calendar.add_sessions(harness.clock.now().date(), 1)
        # Boundary: the first instant of the session after the signal session exits.
        harness.clock.current = built.calendar.session_open(day)
        refresh_quotes(harness)
        await _awaited_or_assert("monitor", built.monitor())
        assert len(observed) == 1
        signal = observed[0]
        assert signal.ema_signal is True
        assert built.calendar.add_sessions(signal.session, 1) == day
        assert harness.clock.now() == built.calendar.session_open(day)
        with Session(harness.state.engine) as session:
            events = tuple(
                session.scalars(
                    select(SecurityEvent).where(SecurityEvent.kind == "HELD_EXIT_SIGNAL")
                )
            )
            cycles = tuple(
                session.scalars(
                    select(SecurityEvent)
                    .where(SecurityEvent.kind == "AUTO_EXIT_CYCLE")
                    .order_by(SecurityEvent.seq)
                )
            )
        assert len(events) == 1
        assert events[0].kind == "HELD_EXIT_SIGNAL"
        detail = events[0].detail
        assert detail == signal.model_dump(mode="json")
        assert json.loads(json.dumps(detail)) == detail
        assert detail["session"] == signal.session.isoformat()
        assert HeldExitObservation.recorded(detail) == signal
        assert [event.detail["state"] for event in cycles] == ["ACTIVE"]
        assert cycles[0].detail["reason"] == "EMA20"
        assert len(client.posts) == 2
        assert client.posts[-1]["side"] == "sell" and client.posts[-1]["type"] == "limit"
        assert client.posts[-1]["qty"] == parent["qty"]
        harness.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("state", ["unknown", "refused", "failed_cycle", "activity_lag"])
async def test_AX_29_restart_resolves_exit_journal_only_from_fresh_broker_proof(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    from backend.execution.storage import exit_cycles
    from backend.tests.test_auto_safety import assert_paper_shares_protected

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    try:
        await built.enter(alert.proposal_id)
        await fill_entry(harness, client, built)
        entry = next(row for row in built._instructions() if row.role == "ENTRY")
        refresh_quotes(harness, suspect=True)
        if state in {"unknown", "refused"}:
            client.failure = "ambiguous-missing" if state == "unknown" else "reject"
            original_ensure = built._ensure_stop

            async def interrupted(entry: ExecutionOrderRecord, qty: int) -> None:
                with Session(harness.state.engine) as session:
                    intent = session.scalar(
                        select(ExecutionOrderRecord.id).where(
                            ExecutionOrderRecord.parent_execution_id == entry.id,
                            ExecutionOrderRecord.role == "EXIT",
                        )
                    )
                if intent is not None:
                    raise RuntimeError("offline interruption before stop recovery")
                await original_ensure(entry, qty)

            if state == "refused":
                monkeypatch.setattr(built, "_ensure_stop", interrupted)
            with pytest.raises(ReconciliationError) as caught:
                await built.monitor()
            assert type(caught.value) is ReconciliationError
            assert str(caught.value) == "Automatic monitor failed closed"
            monkeypatch.setattr(built, "_ensure_stop", original_ensure)
            assert harness.state.current() == SystemState.HALTED
            client.failure = None
        else:
            await built.monitor()
            pending = client.orders[client.posts[-1]["client_order_id"]]
            if state == "failed_cycle":
                intent = next(row for row in built._instructions() if row.role == "EXIT")
                broker = await built._read_bound(intent)
                assert broker is not None
                await built._cancel_confirmed(intent, broker)
                with Session(harness.state.engine) as session:
                    cycle = exit_cycles(session)[-1]
                built._cycle_event(cycle, "FAILED")
            else:
                pending["status"], pending["filled_qty"] = "partially_filled", "1"
                # Broker activity arrives before the position snapshot and its
                # canonical fill batch. Do not infer a replacement quantity.
                with pytest.raises(ReconciliationError) as failed:
                    await built.monitor()
                assert type(failed.value) is ReconciliationError
                assert str(failed.value) == "Automatic monitor failed closed"
                assert type(failed.value.__context__) is ReconciliationError
                assert (
                    str(failed.value.__context__)
                    == "Journaled exit does not cover the remaining held shares"
                )
                assert harness.state.current() == SystemState.HALTED
                client.positions[0]["qty"] = str(entry.qty - 1)
                built.observe_fill(
                    ObservedFill(
                        account_id=entry.account_id,
                        broker_fill_id="exit-activity-lag-first",
                        broker_order_id=UUID(pending["id"]),
                        symbol=entry.symbol,
                        side=Side.SELL,
                        qty=1,
                        price=Decimal(pending["limit_price"]),
                        filled_at=harness.clock.now(),
                    )
                )
                await built._resume_protection_repairs()
                assert len(client.posts) == 2 and built._protection_repairs()
                pending["status"], pending["filled_qty"] = "filled", pending["qty"]
                client.positions.clear()
                built.observe_fill(
                    ObservedFill(
                        account_id=entry.account_id,
                        broker_fill_id="exit-activity-lag-rest",
                        broker_order_id=UUID(pending["id"]),
                        symbol=entry.symbol,
                        side=Side.SELL,
                        qty=entry.qty - 1,
                        price=Decimal(pending["limit_price"]),
                        filled_at=harness.clock.now(),
                    )
                )
        if state == "unknown":
            with pytest.raises(ReconciliationError) as unresolved:
                await built._resume_protection_repairs()
            assert type(unresolved.value) is ReconciliationError
            assert str(unresolved.value) == "Journaled exit has an unresolved broker outcome"
            assert len(client.posts) == 2 and built._protection_repairs()
            assert not built.modes.entries_enabled
        else:
            await built._resume_protection_repairs()
            assert built._protection_repairs() == ()
            assert len(client.posts) == (2 if state == "activity_lag" else 3)
            assert built.modes.entries_enabled is (state == "failed_cycle")
            assert_paper_shares_protected(harness, client)
        assert sum(row["side"] == "buy" for row in client.posts) == 1
        harness.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_30_recovery_waits_for_canonical_child_fill_before_acting(
    harness: Harness,
) -> None:
    from backend.execution.storage import held_quantity

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    await built.enter(alert.proposal_id)
    parent, _ = await fill_entry(harness, client, built)
    entry = next(row for row in built._instructions() if row.role == "ENTRY")
    target = next(child for child in parent["legs"] if child["type"] == "limit")
    target["filled_qty"], target["status"] = "1", "partially_filled"
    harness.state.escalate(SystemState.HALTED, "Awaiting canonical paper child activity")
    await built._recover_verified_protection(protection_only=True)
    assert len(client.posts) == 1
    assert target["status"] == "partially_filled"
    built.observe_fill(
        ObservedFill(
            account_id="offline-paper",
            broker_fill_id="delayed-canonical-child-activity",
            broker_order_id=UUID(target["id"]),
            symbol=entry.symbol,
            side=Side.SELL,
            qty=1,
            price=Decimal(target["limit_price"]),
            filled_at=harness.clock.now(),
        )
    )
    client.positions[0]["qty"] = str(entry.qty - 1)
    stop = next(child for child in parent["legs"] if child["type"] == "stop")
    stop["qty"] = str(entry.qty - 1)
    await built._recover_verified_protection(protection_only=True)
    with Session(harness.state.engine) as session:
        assert (
            held_quantity(session, entry.id)
            == int(client.positions[0]["qty"])
            == int(stop["qty"])
            == entry.qty - 1
        )
    assert stop["status"] == "new" and len(client.posts) == 1
    assert harness.state.current() == SystemState.HALTED
    harness.state.ledger.verify_chain()
    await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_27_fill_while_waiting_for_protective_submit_cannot_oversell(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    await built.enter(alert.proposal_id)
    parent, _ = await fill_entry(harness, client, built)
    entry = next(row for row in built._instructions() if row.role == "ENTRY")
    acquire = built.worker.bucket.acquire
    fired = False

    async def target_fills_before_request() -> None:
        nonlocal fired
        with Session(harness.state.engine) as session:
            replacement = session.scalar(
                select(ExecutionOrderRecord).where(ExecutionOrderRecord.role == "REPAIR")
            )
        if replacement is not None and not fired:
            fired = True
            target = next(child for child in parent["legs"] if child["type"] == "limit")
            target["filled_qty"], target["status"] = "1", "partially_filled"
            client.positions[0]["qty"] = str(entry.qty - 1)
            built.observe_fill(
                ObservedFill(
                    account_id="offline-paper",
                    broker_fill_id="target-during-protection-admission",
                    broker_order_id=UUID(target["id"]),
                    symbol=entry.symbol,
                    side=Side.SELL,
                    qty=1,
                    price=Decimal(target["limit_price"]),
                    filled_at=harness.clock.now(),
                )
            )
            next(child for child in parent["legs"] if child["type"] == "stop")["qty"] = str(
                entry.qty - 1
            )
        await acquire()

    monkeypatch.setattr(built.worker.bucket, "acquire", target_fills_before_request)
    with pytest.raises(ReconciliationError) as caught:
        await built._repair_stop(entry, entry.qty)
    assert type(caught.value) is ReconciliationError
    assert str(caught.value) == "Protective stop could not be confirmed; HALTED"
    nested = caught.value.__context__
    assert isinstance(nested, ProviderError)
    assert type(nested.__context__) is ReconciliationError
    assert str(nested.__context__) == "Held shares changed before protective submit"
    assert fired and len(client.posts) == 1
    assert harness.state.current() == SystemState.HALTED
    harness.state.ledger.verify_chain()
    await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_29_unknown_exit_is_never_retried_or_overlapped_by_a_stop(
    harness: Harness,
) -> None:
    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    await built.enter(alert.proposal_id)
    await fill_entry(harness, client, built)
    entry = next(row for row in built._instructions() if row.role == "ENTRY")
    refresh_quotes(harness, suspect=True)
    client.failure = "ambiguous-missing"
    first = await _raises_or_assert(ReconciliationError, built._exit_step(entry, entry.qty))
    assert type(first.value) is ReconciliationError
    assert str(first.value) == "An unknown sell outcome prevents a conflicting stop or replacement"
    assert harness.state.current() == SystemState.HALTED
    assert len(client.posts) == 2
    retry = await _raises_or_assert(ReconciliationError, built._exit_step(entry, entry.qty))
    assert type(retry.value) is ReconciliationError
    assert str(retry.value) == "Pending exit outcome is unverifiable; no retry"
    protection = await _raises_or_assert(ReconciliationError, built._ensure_stop(entry, entry.qty))
    assert type(protection.value) is ReconciliationError
    assert str(protection.value) == "Unconfirmed sell outcome prevents overlapping stop coverage"
    assert len(client.posts) == 2
    assert sum(row["side"] == "buy" for row in client.posts) == 1
    harness.state.ledger.verify_chain()
    await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("fault", ["rejected", "quote_expired"])
async def test_AX_29_failed_exit_restores_broker_stop_without_another_entry(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    from backend.core.database import SecurityEvent
    from backend.core.errors import EntryAdmissionRevoked
    from backend.execution.alpaca_executor import ExactLimit, ExactStop
    from backend.execution.storage import held_quantity

    class RejectExitOnce(FakeTradingClient):
        def _submit_paper(self, order_data: ExactLimit | ExactStop) -> dict[str, object]:
            assert order_data.side is not None
            if (
                fault == "rejected"
                and order_data.side.value == "sell"
                and order_data.type.value == "limit"
            ):
                self.failure = "reject"
            try:
                return super()._submit_paper(order_data)
            finally:
                self.failure = None

    alert = await deliver(harness)
    client = RejectExitOnce(harness)
    built = executor(harness, client)
    await built.enter(alert.proposal_id)
    await fill_entry(harness, client, built)
    entry = next(row for row in built._instructions() if row.role == "ENTRY")
    refresh_quotes(harness, suspect=True)
    acquire = built.worker.bucket.acquire
    expired = False

    async def expire_after_intent() -> None:
        nonlocal expired
        with Session(harness.state.engine) as session:
            exit_intent = session.scalar(
                select(ExecutionOrderRecord).where(ExecutionOrderRecord.role == "EXIT")
            )
        if exit_intent is not None and not expired:
            expired = True
            harness.clock.current += timedelta(seconds=61)
        await acquire()

    if fault == "quote_expired":
        monkeypatch.setattr(built.worker.bucket, "acquire", expire_after_intent)
    error_type = OrderRejectedError if fault == "rejected" else EntryAdmissionRevoked
    caught = await _raises_or_assert(error_type, built._exit_step(entry, entry.qty))
    assert type(caught.value) is error_type
    assert str(caught.value) == (
        "Broker rejected the order; client-ID lookup confirmed no order"
        if fault == "rejected"
        else "Exit quantity, session or quote changed before physical request"
    )
    assert len(client.posts) == (3 if fault == "rejected" else 2)
    assert sum(row["side"] == "buy" for row in client.posts) == 1
    repair = client.orders[client.posts[-1]["client_order_id"]]
    assert repair["status"] == "new" and repair["type"] == "stop"
    with Session(harness.state.engine) as session:
        assert (
            held_quantity(session, entry.id)
            == int(client.positions[0]["qty"])
            == int(repair["qty"])
            == entry.qty
        )
        cycles = tuple(
            session.scalars(
                select(SecurityEvent)
                .where(SecurityEvent.kind == "AUTO_EXIT_CYCLE")
                .order_by(SecurityEvent.seq)
            )
        )
        assert [row.detail["state"] for row in cycles] == ["ACTIVE", "FAILED"]
    harness.state.ledger.verify_chain()
    await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_XA_01_excess_stop_history_refuses_an_incomplete_quote_inventory(
    harness: Harness,
) -> None:
    from backend.core.database import transaction
    from backend.core.errors import DataIntegrityError

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    await built.enter(alert.proposal_id)
    await fill_entry(harness, client, built)
    entry = next(row for row in built._instructions() if row.role == "ENTRY")
    # Valid immutable protection intents, not a fabricated query result. Together
    # with the original bracket stop these exceed the bounded quote inventory.
    with transaction(harness.state.engine) as session:
        for number in range(1000):
            harness.state.ledger.append_in_session(
                session,
                ExecutionOrderRecord,
                order_id=entry.order_id,
                parent_execution_id=entry.id,
                client_order_id=f"vws-history-stop-{number}",
                account_id=entry.account_id,
                environment=entry.environment,
                symbol=entry.symbol,
                role="REPAIR",
                side="SELL",
                order_type="STOP",
                qty=entry.qty,
                limit_price=None,
                stop_price=entry.stop_price,
                target_price=None,
                time_in_force="GTC",
                config_hash=entry.config_hash,
                valid_until=None,
            )
    with pytest.raises(DataIntegrityError) as caught:
        built._record_held_quote(built._held_entry(entry), harness.source.inputs)
    assert type(caught.value) is DataIntegrityError
    assert str(caught.value) == "XA-01: stop quote inventory exceeds its bound"
    assert len(client.posts) == 1
    harness.state.ledger.verify_chain()
    await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_27_inactive_bracket_stops_are_cleared_before_one_exact_repair(
    harness: Harness,
) -> None:
    from backend.execution.storage import bindings, held_quantity

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    await built.enter(alert.proposal_id)
    parent, _ = await fill_entry(harness, client, built)
    entry = next(row for row in built._instructions() if row.role == "ENTRY")
    for child in parent["legs"]:
        if child["type"] == "stop":
            child["status"] = "held"
    await built._ensure_stop(entry, entry.qty)
    assert all(child["status"] == "canceled" for child in parent["legs"])
    assert len(client.posts) == 2
    assert client.posts[-1]["type"] == "stop"
    assert client.posts[-1]["qty"] == str(entry.qty)
    with Session(harness.state.engine) as session:
        assert held_quantity(session, entry.id) == int(client.positions[0]["qty"]) == entry.qty
        active = bindings(session)
        assert (
            sum(
                row.qty - row.filled_qty
                for row in active.values()
                if row.side == "sell" and row.order_type == "stop" and row.status == "new"
            )
            == entry.qty
        )
    harness.state.ledger.verify_chain()
    await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("fault", ["uncaptured_fill", "unbound_child"])
async def test_AX_31_reconciliation_refuses_uncaptured_activities_or_unbound_children(
    harness: Harness, fault: str
) -> None:
    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    await built.enter(alert.proposal_id)
    parent, _ = await fill_entry(harness, client, built, partial=True)
    if fault == "uncaptured_fill":
        parent["filled_qty"] = "2"
    else:
        parent["legs"][0] = {
            **parent["legs"][0],
            "id": str(uuid4()),
            "client_order_id": "unbound-paper-child",
        }
    with pytest.raises(ReconciliationError) as caught:
        await built._reconcile()
    assert type(caught.value) is ReconciliationError
    assert str(caught.value) == (
        "Broker order fills differ from captured activities"
        if fault == "uncaptured_fill"
        else "Unbound bracket child is present in the account"
    )
    with pytest.raises(ReconciliationError) as public_error:
        await built.reconcile()
    assert type(public_error.value) is ReconciliationError
    assert str(public_error.value) == "Broker reconciliation failed closed"
    assert harness.state.current() == SystemState.HALTED
    assert len(client.posts) == 1
    harness.state.ledger.verify_chain()
    await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("operation", ["held_basis", "exit"])
async def test_AX_29_uncaptured_entry_cannot_authorize_a_held_exit(
    harness: Harness, operation: str
) -> None:
    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    await built.enter(alert.proposal_id)
    entry = next(row for row in built._instructions() if row.role == "ENTRY")

    async def held_basis_or_exit() -> None:
        if operation == "held_basis":
            built._held_entry(entry)
        else:
            await built._exit_step(entry, 1)

    caught = await _raises_or_assert(ReconciliationError, held_basis_or_exit())
    assert type(caught.value) is ReconciliationError
    assert str(caught.value) == (
        "EX: held entry lacks its original approval or captured fills"
        if operation == "held_basis"
        else "Exit has no captured entry fill"
    )
    assert len(client.posts) == 1
    harness.state.ledger.verify_chain()
    await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_29_quote_before_acquisition_is_not_held_position_evidence(
    harness: Harness,
) -> None:
    from backend.core.database import SecurityEvent

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    await built.enter(alert.proposal_id)
    await fill_entry(harness, client, built)
    entry = next(row for row in built._instructions() if row.role == "ENTRY")
    held = built._held_entry(entry)
    stale = harness.source.inputs.model_copy(
        update={
            "market": harness.source.inputs.market.model_copy(
                update={"last_price_ts": held.first_fill - timedelta(seconds=1)}
            )
        }
    )
    built._record_held_quote(held, stale)
    with Session(harness.state.engine) as session:
        assert (
            tuple(
                session.scalars(
                    select(SecurityEvent).where(SecurityEvent.kind == "HELD_QUOTE_OBSERVED")
                )
            )
            == ()
        )
    assert len(client.posts) == 1
    harness.state.ledger.verify_chain()
    await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO, {**AUTO, "auto_exits": False}], indirect=True)
async def test_AX_29_closed_session_or_disabled_exits_keep_existing_protection(
    harness: Harness,
) -> None:
    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    await built.enter(alert.proposal_id)
    raw, _ = await fill_entry(harness, client, built)
    entry = next(row for row in built._instructions() if row.role == "ENTRY")
    if harness.settings.auto_exits:
        harness.clock.current += timedelta(hours=7)
    stepped = await _awaited_or_assert("_exit_step", built._exit_step(entry, entry.qty))
    assert stepped is False
    assert len(client.posts) == 1
    assert (
        sum(
            int(child["qty"])
            for child in raw["legs"]
            if child["type"] == "stop" and child["status"] == "new"
        )
        == entry.qty
    )
    harness.state.ledger.verify_chain()
    await built.close()


def refresh_quotes(h: Harness, *, suspect: bool = False) -> None:
    h.source.inputs = h.source.inputs.model_copy(
        update={
            "market": h.source.inputs.market.model_copy(
                update={
                    "last_price_ts": h.clock.now(),
                    "status": MarketStatus.SUSPECT if suspect else MarketStatus.OK,
                }
            ),
            "portfolio": h.source.inputs.portfolio.model_copy(update={"as_of": h.clock.now()}),
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("state", ["RUNNING", "HALTED", "REDUCE_ONLY", "PAUSE", "MANUAL"])
async def test_AX_29_30_SUSPECT_exit_is_limit_capped_and_unblocked(
    harness: Harness, state: str
) -> None:
    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    await built.enter(alert.proposal_id)
    parent, _ = await fill_entry(h, client, built)
    if state in {"HALTED", "REDUCE_ONLY"}:
        h.state.escalate(SystemState(state), "fixture state")
    elif state in {"PAUSE", "MANUAL"}:
        built.modes.downgrade("PAUSE" if state == "PAUSE" else "MANUAL", actor="fixture owner")
    refresh_quotes(h, suspect=True)
    await _awaited_or_assert("monitor", built.monitor())
    assert len(client.posts) == 2
    exit_order = client.posts[-1]
    assert exit_order["side"] == "sell" and exit_order["type"] == "limit"
    assert exit_order["time_in_force"] == "day" and exit_order["qty"] == parent["qty"]
    assert all(row["status"] == "canceled" for row in parent["legs"])
    h.state.ledger.verify_chain()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("restart", [False, True])
async def test_AX_29_working_flatten_journal_blocks_entries_until_confirmed_flat(
    harness: Harness, restart: bool
) -> None:
    from backend.tests.test_auto_safety import assert_paper_shares_protected

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    original = built
    try:
        await built.enter(alert.proposal_id)
        await fill_entry(harness, client, built)
        assert_paper_shares_protected(harness, client)
        refresh_quotes(harness, suspect=True)
        await built.monitor()
        pending = client.orders[client.posts[-1]["client_order_id"]]
        assert pending["side"] == "sell" and pending["type"] == "limit"
        assert len(built._protection_repairs()) == 1
        assert built._protection_repairs()[0]["exit_cycle_id"]
        assert not built.modes.entries_enabled
        if restart:
            built = executor(harness, client)
        with pytest.raises(ExecutionDisabledError) as refused:
            await built.enter(uuid4())
        assert type(refused.value) is ExecutionDisabledError
        assert str(refused.value) == "Open protection repair blocks entry"
        await built.monitor()
        assert len(client.posts) == 2 and pending["status"] == "new"
        assert harness.state.current() == SystemState.RUNNING
        assert len(built._protection_repairs()) == 1
        pending["status"], pending["filled_qty"] = "filled", pending["qty"]
        client.positions.clear()
        built.observe_fill(
            ObservedFill(
                account_id="offline-paper",
                broker_fill_id="journaled-exit-" + uuid4().hex,
                broker_order_id=UUID(pending["id"]),
                symbol="NVDA",
                side=Side.SELL,
                qty=int(pending["qty"]),
                price=Decimal(pending["limit_price"]),
                filled_at=harness.clock.now(),
            )
        )
        await built.monitor()
        assert built._protection_repairs() == () and built.modes.entries_enabled
        assert_paper_shares_protected(harness, client)
        assert harness.state.current() == SystemState.RUNNING
        assert len(client.posts) == 2
        harness.state.ledger.verify_chain()
    finally:
        await built.close()
        if built is not original:
            await original.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_29_pending_exit_within_two_minutes_is_not_repriced(harness: Harness) -> None:
    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    await built.enter(alert.proposal_id)
    await fill_entry(harness, client, built)
    refresh_quotes(harness, suspect=True)
    await _awaited_or_assert("monitor", built.monitor())
    pending = dict(client.posts[-1])
    assert pending["side"] == "sell" and pending["time_in_force"] == "day"
    await _awaited_or_assert("monitor", built.monitor())
    assert len(client.posts) == 2
    assert client.posts[-1] == pending
    assert client.orders[pending["client_order_id"]]["status"] == "new"
    await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_29_completed_exit_closes_cycle_without_quotes_or_another_sell(
    harness: Harness,
) -> None:
    from backend.core.database import SecurityEvent

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    await built.enter(alert.proposal_id)
    await fill_entry(harness, client, built)
    refresh_quotes(harness, suspect=True)
    await _awaited_or_assert("monitor", built.monitor())
    raw = client.orders[client.posts[-1]["client_order_id"]]
    raw["filled_qty"], raw["status"] = raw["qty"], "filled"
    client.positions.clear()
    built.observe_fill(
        ObservedFill(
            account_id="offline-paper",
            broker_fill_id="completed-paper-exit",
            broker_order_id=UUID(raw["id"]),
            symbol="NVDA",
            side=Side.SELL,
            qty=int(raw["qty"]),
            price=Decimal(raw["limit_price"]),
            filled_at=harness.clock.now(),
        )
    )
    harness.source.error = ProviderError("Flat position needs no quote")
    await _awaited_or_assert("monitor", built.monitor())
    with Session(harness.state.engine) as session:
        cycles = tuple(
            session.scalars(
                select(SecurityEvent)
                .where(SecurityEvent.kind == "AUTO_EXIT_CYCLE")
                .order_by(SecurityEvent.seq)
            )
        )
        assert [event.detail["state"] for event in cycles] == ["ACTIVE", "DONE"]
        assert cycles[0].detail["cycle_id"] == cycles[1].detail["cycle_id"]
        assert cycles[1].detail["reason"] == "SUSPECT"
    assert len(client.posts) == 2
    assert all(row["status"] == "canceled" for row in next(iter(client.orders.values()))["legs"])
    assert harness.state.current() == SystemState.RUNNING
    harness.state.ledger.verify_chain()
    await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_29_flat_active_cycle_completes_with_one_routine_notice_and_no_exit_work(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.core.database import SecurityEvent

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    notices: list[tuple[str, bool, UUID]] = []

    async def record(text: str, urgent: bool, order_id: UUID) -> None:
        notices.append((text, urgent, order_id))

    try:
        await built.enter(alert.proposal_id)
        await fill_entry(harness, client, built)
        refresh_quotes(harness, suspect=True)
        await _awaited_or_assert("monitor", built.monitor())
        entry = next((row for row in built._instructions() if row.role == "ENTRY"), None)
        assert entry is not None
        assert entry.symbol == "NVDA"
        raw = client.orders[client.posts[-1]["client_order_id"]]
        raw["filled_qty"], raw["status"] = raw["qty"], "filled"
        client.positions.clear()
        built.observe_fill(
            ObservedFill(
                account_id="offline-paper",
                broker_fill_id="flat-active-cycle-exit",
                broker_order_id=UUID(raw["id"]),
                symbol="NVDA",
                side=Side.SELL,
                qty=int(raw["qty"]),
                price=Decimal(raw["limit_price"]),
                filled_at=harness.clock.now(),
            )
        )
        posts = len(client.posts)
        monkeypatch.setattr(built, "_trade_notice", record)
        exiting = await _awaited_or_assert("exit step", built._exit_step(entry, 0))
        assert exiting is False
        assert len(notices) == 1
        text, urgent, order_id = notices[0]
        assert text == "PAPER · NVDA exit completed; no held shares remain."
        assert urgent is False
        assert order_id == entry.order_id
        with Session(harness.state.engine) as session:
            cycles = tuple(
                session.scalars(
                    select(SecurityEvent)
                    .where(SecurityEvent.kind == "AUTO_EXIT_CYCLE")
                    .order_by(SecurityEvent.seq)
                )
            )
        assert [event.detail["state"] for event in cycles] == ["ACTIVE", "DONE"]
        assert cycles[0].detail["cycle_id"] == cycles[1].detail["cycle_id"]
        again = await _awaited_or_assert("exit step", built._exit_step(entry, 0))
        assert again is False
        assert len(notices) == 1
        assert len(client.posts) == posts
        harness.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_29_unfilled_exit_has_three_reprices_then_one_stop_and_no_repeat_cycle(
    harness: Harness,
) -> None:
    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    await built.enter(alert.proposal_id)
    await fill_entry(h, client, built)
    refresh_quotes(h, suspect=True)
    await _awaited_or_assert("monitor", built.monitor())
    for _ in range(4):
        h.clock.current += timedelta(minutes=2)
        refresh_quotes(h, suspect=True)
        await _awaited_or_assert("monitor", built.monitor())
    assert len(client.posts) == 6
    assert (
        len([row for row in client.posts if row["side"] == "sell" and row["type"] == "limit"]) == 4
    )
    assert client.posts[-1]["type"] == "stop" and client.posts[-1]["time_in_force"] == "gtc"
    assert len({row["client_order_id"] for row in client.posts}) == 6
    await _awaited_or_assert("monitor", built.monitor())
    assert len(client.posts) == 6
    h.state.ledger.verify_chain()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_29_partial_exit_reprices_only_remaining_broker_shares(harness: Harness) -> None:
    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    await built.enter(alert.proposal_id)
    parent, _ = await fill_entry(h, client, built)
    refresh_quotes(h, suspect=True)
    await _awaited_or_assert("monitor", built.monitor())
    raw = client.orders[client.posts[-1]["client_order_id"]]
    raw["filled_qty"], raw["status"] = "1", "partially_filled"
    client.positions[0]["qty"] = str(int(parent["qty"]) - 1)
    built.observe_fill(
        ObservedFill(
            account_id="offline-paper",
            broker_fill_id="partial-exit",
            broker_order_id=UUID(raw["id"]),
            symbol=raw["symbol"],
            side=Side.SELL,
            qty=1,
            price=Decimal(raw["limit_price"]),
            filled_at=h.clock.now(),
        )
    )
    h.clock.current += timedelta(minutes=2)
    refresh_quotes(h, suspect=True)
    await _awaited_or_assert("monitor", built.monitor())
    assert len(client.posts) == 3
    assert client.posts[-1]["qty"] == client.positions[0]["qty"]
    h.state.ledger.verify_chain()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("outcome", ["submitted", "unfilled", "failed"])
async def test_AX_29_exit_notices_keep_exact_text_urgency_binding_and_step_result(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    from backend.core.database import SecurityEvent
    from backend.execution.alpaca_executor import ExactLimit, ExactStop

    class RejectExitOnce(FakeTradingClient):
        def _submit_paper(self, order_data: ExactLimit | ExactStop) -> dict[str, object]:
            assert order_data.side is not None
            if order_data.side.value == "sell" and order_data.type.value == "limit":
                self.failure = "reject"
            try:
                return super()._submit_paper(order_data)
            finally:
                self.failure = None

    h = harness
    alert = await deliver(h)
    client: FakeTradingClient = RejectExitOnce(h) if outcome == "failed" else FakeTradingClient(h)
    built = executor(h, client)
    notices: list[tuple[str, bool, UUID]] = []

    async def record(text: str, urgent: bool, order_id: UUID) -> None:
        notices.append((text, urgent, order_id))

    try:
        await built.enter(alert.proposal_id)
        parent, _ = await fill_entry(h, client, built)
        entry = next((row for row in built._instructions() if row.role == "ENTRY"), None)
        assert entry is not None
        assert entry.symbol == "NVDA"
        refresh_quotes(h, suspect=True)
        monkeypatch.setattr(built, "_trade_notice", record)
        if outcome == "submitted":
            exiting = await _awaited_or_assert("exit step", built._exit_step(entry, entry.qty))
            assert exiting is True
            sell = client.posts[-1]
            assert sell["side"] == "sell" and sell["type"] == "limit"
            price = Decimal(sell["limit_price"])
            expected = (
                f"PAPER · NVDA suspect exit submitted: {entry.qty} shares "
                f"LIMIT ${price:.2f}; attempt 1/4."
            )
            expected_urgent = False
            expected_states = ["ACTIVE"]
        elif outcome == "unfilled":
            await _awaited_or_assert("monitor", built.monitor())
            for _ in range(3):
                h.clock.current += timedelta(minutes=2)
                refresh_quotes(h, suspect=True)
                await _awaited_or_assert("monitor", built.monitor())
            with Session(h.state.engine) as session:
                cycles = tuple(
                    session.scalars(
                        select(SecurityEvent)
                        .where(SecurityEvent.kind == "AUTO_EXIT_CYCLE")
                        .order_by(SecurityEvent.seq)
                    )
                )
            assert cycles and cycles[-1].detail["state"] == "ACTIVE"
            notices.clear()
            h.clock.current += timedelta(minutes=2)
            refresh_quotes(h, suspect=True)
            exiting = await _awaited_or_assert("exit step", built._exit_step(entry, entry.qty))
            assert exiting is False
            with Session(h.state.engine) as session:
                cycles = tuple(
                    session.scalars(
                        select(SecurityEvent)
                        .where(SecurityEvent.kind == "AUTO_EXIT_CYCLE")
                        .order_by(SecurityEvent.seq)
                    )
                )
            assert cycles and cycles[-1].detail["state"] == "FAILED"
            assert client.posts[-1]["type"] == "stop"
            expected = (
                "PAPER · NVDA exit remains unfilled; broker stop restored. "
                "Operator review required."
            )
            expected_urgent = True
            expected_states = ["ACTIVE", "FAILED"]
        else:
            caught = await _raises_or_assert(OrderRejectedError, built._exit_step(entry, entry.qty))
            assert type(caught.value) is OrderRejectedError
            assert str(caught.value) == (
                "Broker rejected the order; client-ID lookup confirmed no order"
            )
            expected = "PAPER · NVDA exit failed; broker stop restored. Operator review required."
            expected_urgent = True
            expected_states = ["ACTIVE", "FAILED"]
        assert notices == [(expected, expected_urgent, entry.order_id)]
        assert notices[0][1] is expected_urgent
        assert notices[0][2] == entry.order_id
        with Session(h.state.engine) as session:
            cycles = tuple(
                session.scalars(
                    select(SecurityEvent)
                    .where(SecurityEvent.kind == "AUTO_EXIT_CYCLE")
                    .order_by(SecurityEvent.seq)
                )
            )
        assert [event.detail["state"] for event in cycles] == expected_states
        assert parent["symbol"] == "NVDA"
        h.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_29_hard_event_exit_uses_entry_identity_and_starts_once_per_event(
    harness: Harness,
) -> None:
    from collections.abc import Iterator
    from datetime import UTC, datetime
    from typing import Literal

    from backend.core.database import ExecutionFillRecord
    from backend.execution.storage import exit_cycles

    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    calls: list[tuple[str, datetime]] = []
    events: Iterator[tuple[Literal["DELIST", "DILUTION"], str]] = iter(
        [("DELIST", "a" * 64), ("DILUTION", "b" * 64), ("DILUTION", "b" * 64)]
    )

    def realtime_exit(
        symbol: str, first_fill: datetime
    ) -> tuple[Literal["DELIST", "DILUTION"], str]:
        calls.append((symbol, first_fill))
        return next(events)

    async def cancel_exit_and_fail_cycle(managed: ExecutionOrderRecord) -> None:
        exits = tuple(row for row in built._instructions() if row.role == "EXIT")
        broker = await built._read_bound(exits[-1])
        assert broker is not None
        await built._cancel_confirmed(exits[-1], broker)
        await _awaited_or_assert("stop restore", built._ensure_stop(managed, managed.qty))
        with Session(h.state.engine) as session:
            cycle = exit_cycles(session)[-1]
        built._cycle_event(cycle, "FAILED")

    try:
        await built.enter(alert.proposal_id)
        await fill_entry(h, client, built)
        entry = next((row for row in built._instructions() if row.role == "ENTRY"), None)
        assert entry is not None
        with Session(h.state.engine) as session:
            fills = tuple(
                session.scalars(
                    select(ExecutionFillRecord).where(
                        ExecutionFillRecord.execution_order_id == entry.id
                    )
                )
            )
        assert len(fills) == 1
        first_fill = fills[0].filled_at
        if first_fill.tzinfo is None:
            first_fill = first_fill.replace(tzinfo=UTC)
        refresh_quotes(h)
        built.realtime_exit = realtime_exit
        started = await _awaited_or_assert("exit step", built._exit_step(entry, entry.qty))
        assert started is True
        assert calls == [(entry.symbol, first_fill)]
        await cancel_exit_and_fail_cycle(entry)
        with Session(h.state.engine) as session:
            cycles = tuple(row for row in exit_cycles(session) if row.entry_id == entry.id)
        assert [(row.reason, row.state) for row in cycles] == [
            ("DELIST", "ACTIVE"),
            ("DELIST", "FAILED"),
        ]
        # A different hard event after an earlier, different event still starts a cycle.
        started = await _awaited_or_assert("exit step", built._exit_step(entry, entry.qty))
        assert started is True
        await cancel_exit_and_fail_cycle(entry)
        with Session(h.state.engine) as session:
            cycles = tuple(row for row in exit_cycles(session) if row.entry_id == entry.id)
        assert [(row.reason, row.state) for row in cycles] == [
            ("DELIST", "ACTIVE"),
            ("DELIST", "FAILED"),
            ("DILUTION", "ACTIVE"),
            ("DILUTION", "FAILED"),
        ]
        posts = len(client.posts)
        # The same hard event is never restarted for this held entry.
        repeated = await _awaited_or_assert("exit step", built._exit_step(entry, entry.qty))
        assert repeated is False
        assert len(client.posts) == posts
        assert calls == [(entry.symbol, first_fill)] * 3
        with Session(h.state.engine) as session:
            cycles = tuple(row for row in exit_cycles(session) if row.entry_id == entry.id)
        assert len({row.cycle_id for row in cycles}) == 2
        h.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("case", ["missing_position", "qty_above_broker", "qty_below_held"])
async def test_AX_29_exit_refuses_unverified_held_shares_and_restores_exact_stop(
    harness: Harness, case: str
) -> None:
    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    try:
        await built.enter(alert.proposal_id)
        await fill_entry(h, client, built)
        entry = next((row for row in built._instructions() if row.role == "ENTRY"), None)
        assert entry is not None
        assert entry.qty >= 2
        refresh_quotes(h, suspect=True)
        qty = entry.qty
        if case == "missing_position":
            client.positions.clear()
        elif case == "qty_above_broker":
            client.positions[0]["qty"] = str(entry.qty - 1)
        else:
            qty = entry.qty - 1
        caught = await _raises_or_assert(ReconciliationError, built._exit_step(entry, qty))
        assert type(caught.value) is ReconciliationError
        # With no verified broker shares the refusal itself cannot restore a stop,
        # so the monitor fails closed; with broker shares present it reports the refusal.
        assert str(caught.value) == (
            "Exit would exceed verified held broker shares"
            if case == "qty_below_held"
            else "Journaled protection and old-level restoration could not be confirmed; HALTED"
        )
        root: BaseException = caught.value
        while root.__context__ is not None:
            root = root.__context__
        assert type(root) is ReconciliationError
        assert str(root) == "Exit would exceed verified held broker shares"
        assert not [row for row in built._instructions() if row.role == "EXIT"]
        assert not [row for row in client.posts if row["type"] == "limit" and row["side"] == "sell"]
        if case == "qty_below_held":
            stops = [row for row in client.posts if row["type"] == "stop" and row["side"] == "sell"]
            assert stops and stops[-1]["qty"] == client.positions[0]["qty"] == str(entry.qty)
        h.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("quote_age", ["exact_limit", "one_second_past"])
async def test_AX_29_exit_guard_accepts_quote_at_stale_limit_and_refuses_later_change(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, quote_age: str
) -> None:
    from backend.core.errors import EntryAdmissionRevoked

    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    try:
        await built.enter(alert.proposal_id)
        await fill_entry(h, client, built)
        entry = next((row for row in built._instructions() if row.role == "ENTRY"), None)
        assert entry is not None
        refresh_quotes(h, suspect=True)
        acquire = built.worker.bucket.acquire
        changed = False

        async def advance_after_intent() -> None:
            nonlocal changed
            with Session(h.state.engine) as session:
                exit_intent = session.scalar(
                    select(ExecutionOrderRecord).where(ExecutionOrderRecord.role == "EXIT")
                )
            if exit_intent is not None and not changed:
                changed = True
                seconds = h.settings.stale_quote_seconds + (quote_age == "one_second_past")
                h.clock.current += timedelta(seconds=seconds)
            await acquire()

        monkeypatch.setattr(built.worker.bucket, "acquire", advance_after_intent)
        if quote_age == "exact_limit":
            started = await _awaited_or_assert("exit step", built._exit_step(entry, entry.qty))
            assert started is True
            assert changed
            sell = client.posts[-1]
            assert sell["side"] == "sell" and sell["type"] == "limit"
            assert sell["qty"] == str(entry.qty)
        else:
            caught = await _raises_or_assert(
                EntryAdmissionRevoked, built._exit_step(entry, entry.qty)
            )
            assert type(caught.value) is EntryAdmissionRevoked
            assert str(caught.value) == (
                "Exit quantity, session or quote changed before physical request"
            )
            assert not [
                row for row in client.posts if row["type"] == "limit" and row["side"] == "sell"
            ]
            repair = client.orders[client.posts[-1]["client_order_id"]]
            assert repair["type"] == "stop" and repair["qty"] == str(entry.qty)
        h.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_29_unfilled_exit_restores_stop_for_every_held_share_after_four_attempts(
    harness: Harness,
) -> None:
    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    try:
        await built.enter(alert.proposal_id)
        await fill_entry(h, client, built)
        entry = next((row for row in built._instructions() if row.role == "ENTRY"), None)
        assert entry is not None
        refresh_quotes(h, suspect=True)
        await _awaited_or_assert("monitor", built.monitor())
        for _ in range(4):
            h.clock.current += timedelta(minutes=2)
            refresh_quotes(h, suspect=True)
            await _awaited_or_assert("monitor", built.monitor())
        restored = client.orders[client.posts[-1]["client_order_id"]]
        assert restored["type"] == "stop" and restored["status"] == "new"
        assert restored["qty"] == str(entry.qty) == client.positions[0]["qty"]
        suffixes = [
            row.client_order_id.rsplit("-", 1)[1]
            for row in built._instructions()
            if row.role == "EXIT"
        ]
        assert suffixes == ["1", "2", "3", "4"]
        h.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_29_rejected_exit_restores_stop_for_every_held_share(
    harness: Harness,
) -> None:
    from backend.execution.alpaca_executor import ExactLimit, ExactStop

    class RejectExitOnce(FakeTradingClient):
        def _submit_paper(self, order_data: ExactLimit | ExactStop) -> dict[str, object]:
            assert order_data.side is not None
            if order_data.side.value == "sell" and order_data.type.value == "limit":
                self.failure = "reject"
            try:
                return super()._submit_paper(order_data)
            finally:
                self.failure = None

    h = harness
    alert = await deliver(h)
    client = RejectExitOnce(h)
    built = executor(h, client)
    try:
        await built.enter(alert.proposal_id)
        await fill_entry(h, client, built)
        entry = next((row for row in built._instructions() if row.role == "ENTRY"), None)
        assert entry is not None
        refresh_quotes(h, suspect=True)
        caught = await _raises_or_assert(OrderRejectedError, built._exit_step(entry, entry.qty))
        assert type(caught.value) is OrderRejectedError
        restored = client.orders[client.posts[-1]["client_order_id"]]
        assert restored["type"] == "stop" and restored["status"] == "new"
        assert restored["qty"] == str(entry.qty) == client.positions[0]["qty"]
        h.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_29_exit_approval_is_journaled_with_utc_z_timestamps(harness: Harness) -> None:
    from backend.core.database import SecurityEvent

    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    try:
        await built.enter(alert.proposal_id)
        await fill_entry(h, client, built)
        entry = next((row for row in built._instructions() if row.role == "ENTRY"), None)
        assert entry is not None
        refresh_quotes(h, suspect=True)
        started = await _awaited_or_assert("exit step", built._exit_step(entry, entry.qty))
        assert started is True
        with Session(h.state.engine) as session:
            approvals = tuple(
                session.scalars(
                    select(SecurityEvent).where(SecurityEvent.kind == "AUTO_EXIT_APPROVAL")
                )
            )
        assert len(approvals) == 1
        detail = approvals[0].detail
        assert detail["attempt"] == 1 and detail["qty"] == entry.qty
        assert detail["entry_id"] == str(entry.id)
        for key in ("quote_at", "checked_at"):
            assert isinstance(detail[key], str)
            assert detail[key].endswith("Z") and "+00:00" not in detail[key]
        h.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_29_exit_guard_refuses_partial_stop_fill_before_physical_request(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.core.errors import EntryAdmissionRevoked

    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    try:
        await built.enter(alert.proposal_id)
        parent, _ = await fill_entry(h, client, built)
        entry = next((row for row in built._instructions() if row.role == "ENTRY"), None)
        assert entry is not None and entry.stop_price is not None
        refresh_quotes(h, suspect=True)
        acquire = built.worker.bucket.acquire
        filled = False

        async def partial_stop_fill_after_intent() -> None:
            nonlocal filled
            with Session(h.state.engine) as session:
                exit_intent = session.scalar(
                    select(ExecutionOrderRecord).where(ExecutionOrderRecord.role == "EXIT")
                )
            if exit_intent is not None and not filled:
                filled = True
                stop = next(row for row in parent["legs"] if row["type"] == "stop")
                stop["filled_qty"], stop["status"] = "1", "partially_filled"
                client.positions[0]["qty"] = str(entry.qty - 1)
                assert entry.stop_price is not None
                built.observe_fill(
                    ObservedFill(
                        account_id=entry.account_id,
                        broker_fill_id="stop-fill-before-exit-request",
                        broker_order_id=UUID(stop["id"]),
                        symbol=entry.symbol,
                        side=Side.SELL,
                        qty=1,
                        price=entry.stop_price,
                        filled_at=h.clock.now(),
                    )
                )
            await acquire()

        monkeypatch.setattr(built.worker.bucket, "acquire", partial_stop_fill_after_intent)
        caught = await _raises_or_assert(EntryAdmissionRevoked, built._exit_step(entry, entry.qty))
        assert type(caught.value) is EntryAdmissionRevoked
        assert str(caught.value) == (
            "Exit quantity, session or quote changed before physical request"
        )
        assert filled
        assert not [row for row in client.posts if row["type"] == "limit" and row["side"] == "sell"]
        h.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_29_one_share_exit_refuses_when_broker_reports_no_position(
    harness: Harness,
) -> None:
    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    try:
        await built.enter(alert.proposal_id)
        await fill_entry(h, client, built, partial=True)
        entry = next((row for row in built._instructions() if row.role == "ENTRY"), None)
        assert entry is not None
        refresh_quotes(h, suspect=True)
        client.positions.clear()
        caught = await _raises_or_assert(ReconciliationError, built._exit_step(entry, 1))
        assert type(caught.value) is ReconciliationError
        root: BaseException = caught.value
        while root.__context__ is not None:
            root = root.__context__
        assert type(root) is ReconciliationError
        assert str(root) == "Exit would exceed verified held broker shares"
        assert not [row for row in built._instructions() if row.role == "EXIT"]
        assert not [row for row in client.posts if row["type"] == "limit" and row["side"] == "sell"]
        h.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_29_exit_after_stop_repair_numbers_attempt_after_repair_rows(
    harness: Harness,
) -> None:
    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    try:
        await built.enter(alert.proposal_id)
        parent, _ = await fill_entry(h, client, built)
        entry = next((row for row in built._instructions() if row.role == "ENTRY"), None)
        assert entry is not None
        for child in parent["legs"]:
            if child["type"] == "stop":
                child["status"] = "held"
        await _awaited_or_assert("stop repair", built._ensure_stop(entry, entry.qty))
        repairs = tuple(row for row in built._instructions() if row.role == "REPAIR")
        assert len(repairs) == 1 and repairs[0].parent_execution_id == entry.id
        repaired = client.orders[client.posts[-1]["client_order_id"]]
        assert repaired["type"] == "stop" and repaired["status"] == "new"
        refresh_quotes(h, suspect=True)
        started = await _awaited_or_assert("exit step", built._exit_step(entry, entry.qty))
        assert started is True
        exits = tuple(row for row in built._instructions() if row.role == "EXIT")
        assert len(exits) == 1
        counted = [
            row
            for row in built._instructions()
            if row.parent_execution_id == entry.id and row.role in {"EXIT", "REPAIR"}
        ]
        assert exits[0].client_order_id == (
            "vws-x-" + entry.client_order_id.removeprefix("vws-") + f"-{len(counted)}"
        )
        assert exits[0].client_order_id.endswith("-2")
        h.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_29_failed_exit_cycle_records_new_york_session_date_and_is_not_restarted(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import time
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from backend.execution.alpaca_executor import ExactLimit, ExactStop
    from backend.execution.storage import exit_cycles

    class RejectExitOnce(FakeTradingClient):
        def _submit_paper(self, order_data: ExactLimit | ExactStop) -> dict[str, object]:
            assert order_data.side is not None
            if order_data.side.value == "sell" and order_data.type.value == "limit":
                self.failure = "reject"
            try:
                return super()._submit_paper(order_data)
            finally:
                self.failure = None

    h = harness
    alert = await deliver(h)
    client = RejectExitOnce(h)
    built = executor(h, client)
    try:
        await built.enter(alert.proposal_id)
        await fill_entry(h, client, built)
        entry = next((row for row in built._instructions() if row.role == "ENTRY"), None)
        assert entry is not None
        refresh_quotes(h, suspect=True)
        # Tokyo is already on the next calendar date while New York is still in session.
        with monkeypatch.context() as tz:
            tz.setenv("TZ", "Asia/Tokyo")
            time.tzset()
            try:
                now = h.clock.now()
                aware = now if now.tzinfo is not None else now.replace(tzinfo=ZoneInfo("UTC"))
                new_york_date = aware.astimezone(ZoneInfo("America/New_York")).date()
                host_date = datetime.fromtimestamp(aware.timestamp()).date()
                assert host_date != new_york_date
                caught = await _raises_or_assert(
                    OrderRejectedError, built._exit_step(entry, entry.qty)
                )
                assert type(caught.value) is OrderRejectedError
                with Session(h.state.engine) as session:
                    cycles = tuple(row for row in exit_cycles(session) if row.entry_id == entry.id)
                assert [(row.state, row.session_date) for row in cycles] == [
                    ("ACTIVE", new_york_date),
                    ("FAILED", new_york_date),
                ]
                posts = len(client.posts)
                repeated = await _awaited_or_assert("exit step", built._exit_step(entry, entry.qty))
                assert repeated is False
                assert len(client.posts) == posts
                with Session(h.state.engine) as session:
                    cycles = tuple(row for row in exit_cycles(session) if row.entry_id == entry.id)
                assert len({row.cycle_id for row in cycles}) == 1
            finally:
                tz.undo()
                time.tzset()
        assert os.environ.get("TZ") != "Asia/Tokyo"
        h.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_29_hard_event_check_receives_earliest_fill_when_entry_fills_arrive_out_of_order(
    harness: Harness,
) -> None:
    from datetime import UTC, datetime
    from typing import Literal

    from backend.core.database import ExecutionFillRecord

    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    calls: list[tuple[str, datetime]] = []

    def realtime_exit(
        symbol: str, first_fill: datetime
    ) -> tuple[Literal["DELIST", "DILUTION"], str]:
        calls.append((symbol, first_fill))
        return "DELIST", "c" * 64

    try:
        await built.enter(alert.proposal_id)
        h.clock.current += timedelta(minutes=1)
        parent, later = await fill_entry(h, client, built, partial=True)
        entry = next((row for row in built._instructions() if row.role == "ENTRY"), None)
        assert entry is not None
        recorded_later = later.filled_at
        # The broker reports the remaining entry shares with an earlier fill time,
        # so the earliest fill is stored after the later one.
        earlier_at = recorded_later - timedelta(seconds=1)
        assert earlier_at >= entry.created_at
        parent["filled_qty"], parent["status"] = str(entry.qty), "filled"
        client.positions[0]["qty"] = str(entry.qty)
        built.observe_fill(
            ObservedFill(
                account_id=later.account_id,
                broker_fill_id="entry-fill-reported-late",
                broker_order_id=later.broker_order_id,
                symbol=entry.symbol,
                side=Side.BUY,
                qty=entry.qty - later.qty,
                price=later.price,
                filled_at=earlier_at,
            )
        )
        with Session(h.state.engine) as session:
            fills = tuple(
                session.scalars(
                    select(ExecutionFillRecord)
                    .where(ExecutionFillRecord.execution_order_id == entry.id)
                    .order_by(ExecutionFillRecord.seq)
                )
            )
        assert len(fills) == 2
        stored = [
            row.filled_at if row.filled_at.tzinfo is not None else row.filled_at.replace(tzinfo=UTC)
            for row in fills
        ]
        assert stored[0] > stored[1]
        earliest = stored[1]
        refresh_quotes(h)
        built.realtime_exit = realtime_exit
        started = await _awaited_or_assert("exit step", built._exit_step(entry, entry.qty))
        assert started is True
        assert calls == [(entry.symbol, earliest)]
        h.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_29_exit_attempt_number_ignores_exit_rows_of_an_earlier_entry(
    harness: Harness,
) -> None:
    h = harness
    client = FakeTradingClient(h)
    built = executor(h, client)
    try:
        alert = await deliver(h)
        await built.enter(alert.proposal_id)
        await fill_entry(h, client, built)
        first = next((row for row in built._instructions() if row.role == "ENTRY"), None)
        assert first is not None
        refresh_quotes(h, suspect=True)
        await _awaited_or_assert("monitor", built.monitor())
        raw = client.orders[client.posts[-1]["client_order_id"]]
        assert raw["side"] == "sell" and raw["type"] == "limit"
        raw["filled_qty"], raw["status"] = raw["qty"], "filled"
        client.positions.clear()
        built.observe_fill(
            ObservedFill(
                account_id="offline-paper",
                broker_fill_id="completed-first-entry-exit",
                broker_order_id=UUID(raw["id"]),
                symbol="NVDA",
                side=Side.SELL,
                qty=int(raw["qty"]),
                price=Decimal(raw["limit_price"]),
                filled_at=h.clock.now(),
            )
        )
        await _awaited_or_assert("monitor", built.monitor())
        assert built.modes.entries_enabled
        h.clock.current += timedelta(seconds=1)
        refresh_quotes(h)
        candidate = h.request.candidate
        h.request = h.request.model_copy(
            update={"candidate": candidate.model_copy(update={"as_of": h.clock.now()})}
        )
        alert = await deliver(h)
        await built.enter(alert.proposal_id)
        entries = tuple(row for row in built._instructions() if row.role == "ENTRY")
        assert len(entries) == 2
        second = entries[-1]
        assert second.id != first.id
        buy = client.orders[client.posts[-1]["client_order_id"]]
        assert buy["side"] == "buy"
        buy["filled_qty"], buy["status"] = buy["qty"], "filled"
        for leg in buy["legs"]:
            leg["status"] = "new"
        client.positions = [
            {"symbol": "NVDA", "qty": buy["qty"], "side": "long", "asset_class": "us_equity"}
        ]
        await built.prepare_fills(("NVDA",))
        built.observe_fill(
            ObservedFill(
                account_id="offline-paper",
                broker_fill_id="second-entry-fill",
                broker_order_id=UUID(buy["id"]),
                symbol="NVDA",
                side=Side.BUY,
                qty=int(buy["qty"]),
                price=Decimal(buy["limit_price"]) - Decimal("0.01"),
                filled_at=h.clock.now(),
            )
        )
        refresh_quotes(h, suspect=True)
        started = await _awaited_or_assert("exit step", built._exit_step(second, second.qty))
        assert started is True
        exits = tuple(row for row in built._instructions() if row.role == "EXIT")
        mine = [row for row in exits if row.parent_execution_id == second.id]
        assert len(exits) == 2 and len(mine) == 1
        assert mine[0].client_order_id == (
            "vws-x-" + second.client_order_id.removeprefix("vws-") + "-1"
        )
        h.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_29_closed_session_with_intact_stop_restores_without_new_repair(
    harness: Harness,
) -> None:
    from backend.core.database import SecurityEvent

    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    try:
        await built.enter(alert.proposal_id)
        await fill_entry(h, client, built)
        entry = next((row for row in built._instructions() if row.role == "ENTRY"), None)
        assert entry is not None
        refresh_quotes(h, suspect=True)
        assert await _awaited_or_assert("exit step", built._exit_step(entry, entry.qty)) is True
        # Protection is restored while the exit cycle is still active.
        await _awaited_or_assert("restore stop", built._ensure_stop(entry, entry.qty))
        stop = client.orders[client.posts[-1]["client_order_id"]]
        assert stop["type"] == "stop" and stop["status"] == "new"
        assert stop["qty"] == str(entry.qty)
        h.clock.current += timedelta(hours=7)
        posts_before = len(client.posts)
        with Session(h.state.engine) as session:
            repairs_before = len(
                tuple(
                    session.scalars(
                        select(SecurityEvent).where(SecurityEvent.kind == "PROTECTION_REPAIR")
                    )
                )
            )
        # The session is closed, so the cycle fails, but the intact stop already covers every share.
        assert (
            await _awaited_or_assert("closed exit step", built._exit_step(entry, entry.qty))
            is False
        )
        assert len(client.posts) == posts_before
        assert client.orders[stop["client_order_id"]]["status"] == "new"
        with Session(h.state.engine) as session:
            repairs_after = len(
                tuple(
                    session.scalars(
                        select(SecurityEvent).where(SecurityEvent.kind == "PROTECTION_REPAIR")
                    )
                )
            )
        assert repairs_after == repairs_before
        h.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_29_failed_exit_after_stop_loss_journals_repair_with_held_quantity(
    harness: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.core.database import SecurityEvent

    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    try:
        await built.enter(alert.proposal_id)
        await fill_entry(h, client, built)
        entry = next((row for row in built._instructions() if row.role == "ENTRY"), None)
        assert entry is not None
        stop_row = next((row for row in built._instructions() if row.order_type == "STOP"), None)
        assert stop_row is not None
        broker_stop = await built._read_bound(stop_row)
        assert broker_stop is not None
        # The protective stop is gone before the exit attempt begins.
        await built._cancel_confirmed(stop_row, broker_stop)

        async def fail_account_check(*args: object, **kwargs: object) -> None:
            raise RuntimeError("account check failed")

        monkeypatch.setattr(built, "_verify_account", fail_account_check)
        refresh_quotes(h, suspect=True)
        with pytest.raises(RuntimeError, match="account check failed"):
            await built._exit_step(entry, entry.qty)
        with Session(h.state.engine) as session:
            repairs = tuple(
                session.scalars(
                    select(SecurityEvent)
                    .where(SecurityEvent.kind == "PROTECTION_REPAIR")
                    .order_by(SecurityEvent.seq)
                )
            )
        assert repairs
        assert [row.detail["qty"] for row in repairs] == [entry.qty] * len(repairs)
        h.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_30_restart_after_downgrade_repairs_stops_but_never_enters(
    harness: Harness,
) -> None:
    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    await built.enter(alert.proposal_id)
    await fill_entry(h, client, built, partial=True)
    journal_existing_partial_repair(built)
    built.modes.downgrade("MANUAL", actor="fixture owner")
    with pytest.raises(ExecutionDisabledError):
        executor(h, client)
    recovered = executor(h, client, constructor=ProtectionRecovery)
    await recovered.monitor()
    assert len(client.posts) == 2 and client.posts[-1]["type"] == "stop"
    with pytest.raises(ExecutionDisabledError, match="cannot submit entries"):
        await recovered.enter(uuid4())
    recovered.modes.resume(operator="fixture owner", phrase="RESUME")
    with pytest.raises(ExecutionDisabledError):
        await recovered.enter(uuid4())
    assert len(client.posts) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_30_missing_quote_never_prevents_valid_stop_repair(harness: Harness) -> None:
    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    await built.enter(alert.proposal_id)
    await fill_entry(h, client, built, partial=True)
    journal_existing_partial_repair(built)
    h.source.error = ProviderError("synthetic quote unavailable")
    with pytest.raises(ReconciliationError):
        await built.monitor()
    assert len(client.posts) == 2 and client.posts[-1]["type"] == "stop"
    assert h.state.current() == SystemState.HALTED
    h.state.ledger.verify_chain()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_25_late_pause_is_a_no_send_and_not_a_broker_failure(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    original = built.worker.bucket.acquire
    fired = False

    async def admission() -> None:
        nonlocal fired
        with Session(h.state.engine) as session:
            exists = session.scalar(select(ExecutionOrderRecord)) is not None
        if exists and not fired:
            fired = True
            built.modes.downgrade("PAUSE", actor="fixture owner")
        await original()

    monkeypatch.setattr(built.worker.bucket, "acquire", admission)
    with pytest.raises(ExecutionDisabledError, match="Final mode"):
        await built.enter(alert.proposal_id)
    assert fired and not client.posts
    assert h.state.current() == SystemState.RUNNING
    await built.monitor()
    h.state.ledger.verify_chain()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_31_third_confirmed_rejection_latches_and_survives_restart(
    harness: Harness,
) -> None:
    h = harness
    client = FakeTradingClient(h)
    client.failure = "reject"
    built = executor(h, client)
    with Session(h.state.engine) as session:
        source = session.get(DataSnapshot, h.request.data_snapshot_id)
        assert source is not None
        bars = tuple(AsyncAlpacaMarketData._cached_bar(row) for row in source.bars)
    for number in range(3):
        if number:
            # Three independent session candidates, with freshly completed
            # synthetic bars. Reusing one research candidate is rightly refused.
            h.clock.current += timedelta(days=1)
            bars = (
                *bars,
                bars[-1].model_copy(
                    update={
                        "timestamp": bars[-1].timestamp + timedelta(days=1),
                        "open": bars[-1].open + Decimal(1),
                        "high": bars[-1].high + Decimal(1),
                        "low": bars[-1].low + Decimal(1),
                        "close": bars[-1].close + Decimal(1),
                    }
                ),
            )
            refresh_quotes(h)
            snapshot = h.state.ledger.append(
                DataSnapshot,
                symbol="NVDA",
                timeframe="1Day",
                feed="SIP",
                adjustment="SPLIT",
                fetched_at=h.clock.now(),
                range_start=bars[0].timestamp,
                range_end=bars[-1].timestamp,
                bar_count=len(bars),
                sha256=_bars_digest(bars)[0],
                bars=[row.model_dump(mode="json") for row in bars],
            )
            found = h.swarm.hunter.hunt(
                "NVDA", bars, h.source.inputs.portfolio, h.source.inputs.market, h.clock.now()
            )
            assert found.candidates
            h.request = h.request.model_copy(
                update={
                    "candidate": found.candidates[0],
                    "data_snapshot_id": snapshot.id,
                    "portfolio": h.source.inputs.portfolio,
                    "market": h.source.inputs.market,
                }
            )
        alert = await deliver(h)
        built = executor(
            h, client
        )  # Fresh synthetic backup/doctor proof each session; counter persists.
        with pytest.raises(OrderRejectedError):
            await built.enter(alert.proposal_id)
        assert h.state.current() == (SystemState.HALTED if number == 2 else SystemState.RUNNING)
    assert len(client.posts) == 3
    assert not ModeStore(h.settings, h.state, "offline-paper").entries_enabled
    h.state.ledger.verify_chain()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_25_confirmed_rejection_does_not_block_the_next_session_entry(
    harness: Harness,
) -> None:
    """A prior entry whose latest durable state is REJECTED is not a pending duplicate."""
    h = harness
    client = FakeTradingClient(h)
    client.failure = "reject"
    with Session(h.state.engine) as session:
        source = session.get(DataSnapshot, h.request.data_snapshot_id)
        assert source is not None
        bars = tuple(AsyncAlpacaMarketData._cached_bar(row) for row in source.bars)
    rejected_orders = []
    for number in range(2):
        if number:
            h.clock.current += timedelta(days=1)
            bars = (
                *bars,
                bars[-1].model_copy(
                    update={
                        "timestamp": bars[-1].timestamp + timedelta(days=1),
                        "open": bars[-1].open + Decimal(1),
                        "high": bars[-1].high + Decimal(1),
                        "low": bars[-1].low + Decimal(1),
                        "close": bars[-1].close + Decimal(1),
                    }
                ),
            )
            refresh_quotes(h)
            snapshot = h.state.ledger.append(
                DataSnapshot,
                symbol="NVDA",
                timeframe="1Day",
                feed="SIP",
                adjustment="SPLIT",
                fetched_at=h.clock.now(),
                range_start=bars[0].timestamp,
                range_end=bars[-1].timestamp,
                bar_count=len(bars),
                sha256=_bars_digest(bars)[0],
                bars=[row.model_dump(mode="json") for row in bars],
            )
            found = h.swarm.hunter.hunt(
                "NVDA", bars, h.source.inputs.portfolio, h.source.inputs.market, h.clock.now()
            )
            assert found.candidates
            h.request = h.request.model_copy(
                update={
                    "candidate": found.candidates[0],
                    "data_snapshot_id": snapshot.id,
                    "portfolio": h.source.inputs.portfolio,
                    "market": h.source.inputs.market,
                }
            )
        alert = await deliver(h)
        built = executor(h, client)
        try:
            outcome: Exception | None = None
            try:
                await built.enter(alert.proposal_id)
            except Exception as error:
                outcome = error
            assert type(outcome) is OrderRejectedError, (
                f"expected OrderRejectedError, got {outcome!r}"
            )
        finally:
            await built.close()
        rejected_orders.append(alert.id)
        assert h.state.current() == SystemState.RUNNING
    assert len(rejected_orders) == 2 and len(client.posts) == 2
    h.state.ledger.verify_chain()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_JSR_completed_raise_is_rebased_with_exact_protected_level_and_repair_ids(
    harness: Harness,
) -> None:
    from uuid import uuid4

    from backend.core.database import SecurityEvent
    from backend.execution.exit_variants import stop_raise_plan
    from backend.tests.test_v_stop_raises import entered as raise_entered
    from backend.tests.test_v_stop_raises import target_filled as raise_target_filled

    h = harness
    built, client, entry = await raise_entered(h)
    try:
        await raise_target_filled(h, built, client)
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
        await built._cancel_sells(entry)
        level, journal = await _awaited_or_assert(
            "standalone repair",
            built._journaled_stop_repair(
                entry,
                entry.qty,
                plan.old_stop,
                plan.new_stop,
                approval=plan,
                standalone_repair=True,
            ),
        )
        assert level == plan.new_stop
        # A completed raise is rebased: its own IDs are not reused as new repair IDs.
        built._stop_moved(plan, "REPAIRED", level)
        again, rebased = await _awaited_or_assert(
            "rebased repair",
            built._journaled_stop_repair(
                entry, entry.qty, plan.new_stop, plan.new_stop, approval=plan
            ),
        )
        assert again == plan.new_stop
        with Session(h.state.engine) as session:
            repairs = [
                row.detail
                for row in session.scalars(
                    select(SecurityEvent)
                    .where(SecurityEvent.kind == "PROTECTION_REPAIR")
                    .order_by(SecurityEvent.seq)
                )
            ]
        rebase_rows = [row for row in repairs if row.get("step") == "REBASE"]
        assert len(rebase_rows) == 1
        rebase = rebase_rows[0]
        protected = f"{plan.new_stop:.2f}"
        assert rebase.get("approval") is None
        assert rebase.get("superseded_approval") == journal["approval"]
        assert rebase.get("superseded_approval") is not None
        assert rebase.get("old_stop") == protected
        assert rebase.get("new_stop") == protected
        assert rebase.get("selected_stop") == protected
        assert rebase.get("standalone") is True
        assert rebase.get("new_client_id") == "vws-j-" + rebase["repair_id"] + "-new"
        assert rebase.get("old_client_id") == "vws-j-" + rebase["repair_id"] + "-old"
        assert rebased["old_stop"] == protected and rebased["new_stop"] == protected
        assert client.posts[-1]["stop_price"] == protected
        h.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_JSR_submit_restore_and_flat_record_qty_steps_and_finish_results(
    harness: Harness,
) -> None:
    from backend.core.database import SecurityEvent

    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    try:
        await built.enter(alert.proposal_id)
        await fill_entry(h, client, built)
        entry = next((row for row in built._instructions() if row.role == "ENTRY"), None)
        assert entry is not None and entry.stop_price is not None

        await _awaited_or_assert(
            "submit repair",
            built._journaled_stop_repair(entry, entry.qty, entry.stop_price, entry.stop_price),
        )
        with Session(h.state.engine) as session:
            repairs1 = [
                row.detail
                for row in session.scalars(
                    select(SecurityEvent)
                    .where(SecurityEvent.kind == "PROTECTION_REPAIR")
                    .order_by(SecurityEvent.seq)
                )
            ]
        assert repairs1[0].get("qty") == entry.qty
        assert [row.get("step") for row in repairs1 if row.get("phase") == "OPEN"] == [
            None,
            "CANCEL",
            "SUBMIT",
        ]
        assert repairs1[-1].get("phase") == "CLOSED"
        assert repairs1[-1].get("result") == "RESTORED"

        mark1 = len(repairs1)
        await _awaited_or_assert(
            "restore-only repair",
            built._journaled_stop_repair(
                entry, entry.qty, entry.stop_price, entry.stop_price, restore_only=True
            ),
        )
        with Session(h.state.engine) as session:
            repairs2 = [
                row.detail
                for row in session.scalars(
                    select(SecurityEvent)
                    .where(SecurityEvent.kind == "PROTECTION_REPAIR")
                    .order_by(SecurityEvent.seq)
                )
            ][mark1:]
        assert [row.get("step") for row in repairs2 if row.get("phase") == "OPEN"] == [
            None,
            "CANCEL",
            "RESTORE",
        ]
        assert repairs2[-1].get("phase") == "CLOSED"
        assert repairs2[-1].get("result") == "RESTORED"

        # Flatten position by recording a full sell fill on the active stop order.
        stop_raw = client.orders[client.posts[-1]["client_order_id"]]
        stop_raw["status"], stop_raw["filled_qty"] = "filled", stop_raw["qty"]
        client.positions = []
        built.observe_fill(
            ObservedFill(
                account_id="offline-paper",
                broker_fill_id="stop-flat-" + uuid4().hex,
                broker_order_id=UUID(stop_raw["id"]),
                symbol=entry.symbol,
                side=Side.SELL,
                qty=entry.qty,
                price=entry.stop_price,
                filled_at=h.clock.now(),
            )
        )
        mark2 = mark1 + len(repairs2)
        await _awaited_or_assert(
            "flat repair",
            built._journaled_stop_repair(entry, entry.qty, entry.stop_price, entry.stop_price),
        )
        with Session(h.state.engine) as session:
            repairs3 = [
                row.detail
                for row in session.scalars(
                    select(SecurityEvent)
                    .where(SecurityEvent.kind == "PROTECTION_REPAIR")
                    .order_by(SecurityEvent.seq)
                )
            ][mark2:]
        assert repairs3[-1].get("phase") == "CLOSED"
        assert repairs3[-1].get("result") == "FLAT"
        h.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_JSR_fallback_and_failure_record_cancel_new_restore_error_type_halt_and_notice(
    harness: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.core.database import SecurityEvent, SystemEvent
    from backend.execution.alpaca_executor import ExactLimit, ExactStop

    class RejectRepairStops(FakeTradingClient):
        def __init__(self, h: Harness) -> None:
            super().__init__(h)
            self.reject_old = False

        def _submit_paper(self, order_data: ExactLimit | ExactStop) -> dict[str, object]:
            cid = order_data.client_order_id or ""
            if cid.endswith("-new") or (self.reject_old and cid.endswith("-old")):
                self.failure = "reject"
            try:
                return super()._submit_paper(order_data)
            finally:
                self.failure = None

    h = harness
    alert = await deliver(h)
    client = RejectRepairStops(h)
    built = executor(h, client)
    notices: list[tuple[str, bool, UUID | None]] = []

    async def capture_notice(text: str, urgent: bool = False, order_id: UUID | None = None) -> None:
        notices.append((text, urgent, order_id))

    try:
        await built.enter(alert.proposal_id)
        await fill_entry(h, client, built)
        entry = next((row for row in built._instructions() if row.role == "ENTRY"), None)
        assert entry is not None and entry.stop_price is not None
        monkeypatch.setattr(built, "_trade_notice", capture_notice)

        # First repair: -new rejects, fallback cancels and restores on -old.
        await _awaited_or_assert(
            "fallback repair",
            built._journaled_stop_repair(entry, entry.qty, entry.stop_price, entry.stop_price),
        )
        with Session(h.state.engine) as session:
            repairs1 = [
                row.detail
                for row in session.scalars(
                    select(SecurityEvent)
                    .where(SecurityEvent.kind == "PROTECTION_REPAIR")
                    .order_by(SecurityEvent.seq)
                )
            ]
        assert [row.get("step") for row in repairs1 if row.get("phase") == "OPEN"] == [
            None,
            "CANCEL",
            "SUBMIT",
            "CANCEL_NEW",
            "RESTORE",
        ]
        assert repairs1[-1].get("phase") == "CLOSED"
        assert repairs1[-1].get("result") == "RESTORED"

        # Second repair: restore_only -old also rejects -> FAILED, HALTED with error_type, bound notice.
        client.reject_old = True
        mark = len(repairs1)
        notices.clear()
        await _raises_or_assert(
            ReconciliationError,
            built._journaled_stop_repair(
                entry, entry.qty, entry.stop_price, entry.stop_price, restore_only=True
            ),
        )
        with Session(h.state.engine) as session:
            repairs2 = [
                row.detail
                for row in session.scalars(
                    select(SecurityEvent)
                    .where(SecurityEvent.kind == "PROTECTION_REPAIR")
                    .order_by(SecurityEvent.seq)
                )
            ][mark:]
            state_events = tuple(session.scalars(select(SystemEvent).order_by(SystemEvent.seq)))
        failed_rows = [row for row in repairs2 if row.get("phase") == "FAILED"]
        assert len(failed_rows) == 1
        assert failed_rows[0].get("error_type") == "OrderRejectedError"
        assert h.state.current() == SystemState.HALTED
        assert state_events[-1].reason == "fault: OrderRejectedError"
        assert len(notices) == 1
        assert notices[0][1] is True and notices[0][2] == entry.order_id
        h.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_JSR_contradiction_blocks_only_matching_repair_event(
    harness: Harness,
) -> None:
    from backend.core.database import SecurityEvent
    from backend.core.errors import DataIntegrityError

    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    try:
        await built.enter(alert.proposal_id)
        await fill_entry(h, client, built)
        entry = next((row for row in built._instructions() if row.role == "ENTRY"), None)
        assert entry is not None and entry.stop_price is not None

        journal1 = built._begin_protection_repair(
            entry, entry.qty, entry.stop_price, entry.stop_price
        )
        # Four near-miss events (each differs on one criterion) must NOT block restoration.
        for kind, account_id, environment, cid in (
            (
                "EXECUTION_ATTEMPT_UNCERTAIN",
                built.modes.account_id,
                built.environment,
                journal1["new_client_id"],
            ),
            (
                "EXECUTION_ATTEMPT_CONTRADICTION",
                "other-account",
                built.environment,
                journal1["new_client_id"],
            ),
            (
                "EXECUTION_ATTEMPT_CONTRADICTION",
                built.modes.account_id,
                "LIVE",
                journal1["new_client_id"],
            ),
            (
                "EXECUTION_ATTEMPT_CONTRADICTION",
                built.modes.account_id,
                built.environment,
                "vws-other-client",
            ),
        ):
            h.state.ledger.append(
                SecurityEvent,
                kind=kind,
                detail={
                    "account_id": account_id,
                    "environment": environment,
                    "client_order_id": cid,
                },
            )
        await _awaited_or_assert(
            "near-miss events do not block repair",
            built._journaled_stop_repair(entry, entry.qty, entry.stop_price, entry.stop_price),
        )

        # An exact-match contradiction on the repair client_order_id MUST forbid restoration.
        journal2 = built._begin_protection_repair(
            entry, entry.qty, entry.stop_price, entry.stop_price
        )
        h.state.ledger.append(
            SecurityEvent,
            kind="EXECUTION_ATTEMPT_CONTRADICTION",
            detail={
                "account_id": built.modes.account_id,
                "environment": built.environment,
                "client_order_id": journal2["new_client_id"],
            },
        )
        caught = await _raises_or_assert(
            DataIntegrityError,
            built._journaled_stop_repair(entry, entry.qty, entry.stop_price, entry.stop_price),
        )
        assert (
            str(caught.value)
            == "Durable transport contradiction requires operator review; no restoration"
        )
        h.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_JSR_standalone_select_and_rebase_overwrite_new_stop_and_close_repair(
    harness: Harness,
) -> None:
    from backend.core.database import SecurityEvent
    from backend.execution.exit_variants import stop_raise_plan
    from backend.tests.test_v_stop_raises import entered as raise_entered
    from backend.tests.test_v_stop_raises import target_filled as raise_target_filled

    h = harness
    built, client, entry = await raise_entered(h)
    try:
        await raise_target_filled(h, built, client)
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
        await built._cancel_sells(entry)

        # Part A: standalone SELECT when primary_identity does not exist yet -> uses primary_identity as old_client_id.
        primary_id = "vws-m-" + plan.raise_id.hex
        await _awaited_or_assert(
            "standalone fresh",
            built._journaled_stop_repair(
                entry,
                entry.qty,
                plan.old_stop,
                plan.new_stop,
                approval=plan,
                standalone_repair=True,
            ),
        )
        with Session(h.state.engine) as session:
            repairs_a = [
                row.detail
                for row in session.scalars(
                    select(SecurityEvent)
                    .where(SecurityEvent.kind == "PROTECTION_REPAIR")
                    .order_by(SecurityEvent.seq)
                )
            ]
        select_a = [row for row in repairs_a if row.get("step") == "SELECT"]
        assert len(select_a) == 1
        assert select_a[0].get("standalone") is True
        assert select_a[0].get("old_client_id") == primary_id

        # Part C: completed-raise REBASE when caller passes a different new_stop -> overwrites new_stop and closes repair.
        built._stop_moved(plan, "REPAIRED", plan.new_stop)
        mark_c = len(repairs_a)
        await _awaited_or_assert(
            "rebased with different new_stop",
            built._journaled_stop_repair(
                entry,
                entry.qty,
                plan.old_stop,
                plan.new_stop + Decimal("1.00"),
                approval=plan,
            ),
        )
        with Session(h.state.engine) as session:
            repairs_c = [
                row.detail
                for row in session.scalars(
                    select(SecurityEvent)
                    .where(SecurityEvent.kind == "PROTECTION_REPAIR")
                    .order_by(SecurityEvent.seq)
                )
            ][mark_c:]
        rebase_c = [row for row in repairs_c if row.get("step") == "REBASE"]
        assert len(rebase_c) == 1
        assert rebase_c[0].get("new_stop") == f"{plan.new_stop:.2f}"
        assert repairs_c[-1].get("phase") == "CLOSED"
        assert built._protection_repairs() == ()
        h.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_JSR_standalone_select_uses_repair_old_client_id_when_primary_exists(
    harness: Harness,
) -> None:
    from backend.core.database import SecurityEvent
    from backend.execution.exit_variants import stop_raise_plan
    from backend.tests.test_v_stop_raises import entered as raise_entered
    from backend.tests.test_v_stop_raises import target_filled as raise_target_filled

    h = harness
    built, client, entry = await raise_entered(h)
    try:
        await raise_target_filled(h, built, client)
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
        await built._cancel_sells(entry)
        # First submit with primary_identity = vws-m-<raise_id> so ExecutionOrderRecord already has it.
        _, journal_primary = await _awaited_or_assert(
            "primary raise submit",
            built._journaled_stop_repair(
                entry, entry.qty, plan.old_stop, plan.new_stop, approval=plan
            ),
        )
        built._finish_protection_repair(journal_primary, result="LIVE")
        with Session(h.state.engine) as session:
            mark = len(
                tuple(
                    session.scalars(
                        select(SecurityEvent).where(SecurityEvent.kind == "PROTECTION_REPAIR")
                    )
                )
            )
        await _awaited_or_assert(
            "standalone after primary exists",
            built._journaled_stop_repair(
                entry,
                entry.qty,
                plan.old_stop,
                plan.new_stop,
                approval=plan,
                standalone_repair=True,
            ),
        )
        with Session(h.state.engine) as session:
            repairs = [
                row.detail
                for row in session.scalars(
                    select(SecurityEvent)
                    .where(SecurityEvent.kind == "PROTECTION_REPAIR")
                    .order_by(SecurityEvent.seq)
                )
            ][mark:]
        select_rows = [row for row in repairs if row.get("step") == "SELECT"]
        assert len(select_rows) == 1
        assert select_rows[0].get("standalone") is True
        assert (
            select_rows[0].get("old_client_id") == "vws-j-" + select_rows[0]["repair_id"] + "-old"
        )
        h.state.ledger.verify_chain()
    finally:
        await built.close()


# ---- Block 90b: `ProtectionRecovery.enter` mutmut_2 and mutmut_3 ----


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_B90b_protection_recovery_enter_refuses_with_exact_message(
    harness: Harness,
) -> None:
    import asyncio

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    await built.enter(alert.proposal_id)
    built.modes.downgrade("MANUAL", actor="fixture owner")
    await built.close()
    recovered = executor(harness, client, constructor=ProtectionRecovery)
    try:
        task = asyncio.ensure_future(recovered.enter(uuid4()))
        await asyncio.wait([task])
        assert not task.cancelled()
        err = task.exception()
        assert type(err) is ExecutionDisabledError
        assert (
            str(err)
            == "Protection recovery cannot submit entries; host resume and restart required"
        )
    finally:
        await recovered.close()


class _B93RepairStop:
    """Offline collaborators for AlpacaExecutor._repair_stop; no broker is contacted."""

    def __init__(self, monkeypatch: "pytest.MonkeyPatch") -> None:
        from datetime import UTC, datetime
        from types import SimpleNamespace

        from sqlalchemy import Table, create_engine
        from sqlalchemy.orm import Session

        from backend.execution import alpaca_executor as ae

        self.now = datetime(2026, 9, 30, 15, 0, tzinfo=UTC)
        self.engine = create_engine("sqlite://")
        cast(Table, ExecutionOrderRecord.__table__).create(self.engine)
        self.entry = ExecutionOrderRecord(
            id=uuid4(),
            seq=1,
            created_at=self.now,
            prev_hash="0" * 64,
            row_hash="1" * 64,
            order_id=uuid4(),
            parent_execution_id=None,
            client_order_id="vws-entry-b93",
            account_id="offline-paper",
            environment="PAPER",
            symbol="NVDA",
            role="ENTRY",
            side="BUY",
            order_type="LIMIT",
            qty=3,
            limit_price=Decimal("100.00"),
            stop_price=Decimal("90.00"),
            target_price=Decimal("120.00"),
            time_in_force="GTC",
            config_hash="a" * 64,
            valid_until=None,
        )
        with Session(self.engine, expire_on_commit=False) as session:
            session.add(self.entry)
            session.commit()
            session.expunge(self.entry)
        self.qty = 3
        self.lookups: list[str] = []
        self.appended: list[dict[str, object]] = []
        self.notices: list[tuple[object, ...]] = []
        self.halts: list[tuple[object, str]] = []
        self.confirmed: object = self.order()
        self.approval = SimpleNamespace(
            raise_id=UUID("12345678-1234-5678-1234-567812345678"),
            old_stop=Decimal("90.00"),
            new_stop=Decimal("95.00"),
            quote_at=self.now,
        )

        async def verify_account() -> None:
            return None

        async def positions() -> dict[str, int]:
            return {"NVDA": self.qty}

        async def lookup(client_id: str) -> None:
            self.lookups.append(client_id)
            return None

        def append(model: object, **fields: object) -> SimpleNamespace:
            assert model is ExecutionOrderRecord
            self.appended.append(dict(fields))
            return SimpleNamespace(**fields)

        async def submit(instruction: object, request: object, *, guard: object) -> None:
            assert callable(guard)
            guard()

        async def read_bound(instruction: object) -> object:
            return self.confirmed

        async def trade_notice(text: object, urgent: object, order_id: object) -> None:
            self.notices.append((text, urgent, order_id))

        def halt(error: object) -> None:
            self.halts.append((type(error).__name__, str(error)))

        self.fake = SimpleNamespace(
            state=SimpleNamespace(
                engine=self.engine,
                ledger=SimpleNamespace(append=append),
                clock=SimpleNamespace(now=lambda: self.now),
                halt_for_error=halt,
            ),
            settings=SimpleNamespace(
                config_hash="a" * 64, stale_quote_seconds=30, telegram_mask_amounts=False
            ),
            store=object(),
            environment="PAPER",
            _verify_account=verify_account,
            _positions=positions,
            _lookup=lookup,
            _submit=submit,
            _read_bound=read_bound,
            _trade_notice=trade_notice,
        )
        self.fake._quantity = lambda quantity: ae.AlpacaExecutor._quantity(
            cast(ae.AlpacaExecutor, self.fake), quantity
        )
        monkeypatch.setattr(ae, "held_quantity", lambda session, entry_id: self.qty)
        monkeypatch.setattr(ae, "current_stop", lambda session, entry: Decimal("90.00"))
        monkeypatch.setattr(ae, "assert_auto_binding", lambda settings, store: None)

    @staticmethod
    def order(**changes: object) -> object:
        from types import SimpleNamespace

        values: dict[str, object] = {
            "is_open": True,
            "status": "new",
            "order_type": "stop",
            "stop_price": Decimal("90.00"),
            "qty": 3,
            "filled_qty": 0,
            "legs": (),
        }
        values.update(changes)
        return SimpleNamespace(**values)

    def add_child(self, role: str, *, other_parent: bool = False) -> None:
        from sqlalchemy import func
        from sqlalchemy.orm import Session

        with Session(self.engine) as session:
            count = session.scalar(select(func.count()).select_from(ExecutionOrderRecord)) or 0
            parent = self.entry.id
            if other_parent:
                parent = uuid4()
            session.add(
                ExecutionOrderRecord(
                    id=uuid4(),
                    seq=count + 1,
                    created_at=self.now,
                    prev_hash="0" * 64,
                    row_hash="2" * 64,
                    order_id=self.entry.order_id,
                    parent_execution_id=parent,
                    client_order_id=f"vws-child-{count}",
                    account_id="offline-paper",
                    environment="PAPER",
                    symbol="NVDA",
                    role=role,
                    side="SELL",
                    order_type="STOP",
                    qty=3,
                    limit_price=None,
                    stop_price=Decimal("90.00"),
                    target_price=None,
                    time_in_force="GTC",
                    config_hash="a" * 64,
                    valid_until=None,
                )
            )
            session.commit()

    async def run(self, **options: object) -> tuple[object, Exception | None]:
        from collections.abc import Callable

        from backend.execution.alpaca_executor import AlpacaExecutor

        method = cast(Callable[..., Awaitable[object]], AlpacaExecutor._repair_stop)
        try:
            result = await method(self.fake, self.entry, self.qty, **options)
        except Exception as error:
            return None, error
        return result, None

    def assert_success(self, outcome: tuple[object, Exception | None]) -> None:
        result, error = outcome
        assert error is None, f"repair raised {type(error).__name__}: {error}; halts={self.halts}"
        assert result is self.confirmed
        assert self.halts == []

    def assert_halt(self, outcome: tuple[object, Exception | None], message: str) -> None:
        result, error = outcome
        assert result is None
        assert type(error) is ReconciliationError, f"unexpected outcome: {error!r}"
        assert str(error) == "Protective stop could not be confirmed; HALTED"
        assert self.halts == [("ReconciliationError", message)]


class _B93Scope:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.scope: _B93RepairStop | None = None

    def __enter__(self) -> _B93RepairStop:
        self.scope = _B93RepairStop(self.monkeypatch)
        return self.scope

    def __exit__(self, *args: object) -> None:
        if self.scope is not None:
            self.scope.engine.dispose()


_b93_scope = _B93Scope


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "roles,expected",
    [
        ((), 1),
        (("REPAIR",), 2),
        (("EXIT",), 2),
        (("REPAIR", "EXIT", "STOP", "TARGET"), 3),
        (("STOP", "TARGET"), 1),
    ],
)
async def test_B93_repair_stop_numbers_only_this_entrys_repair_and_exit_attempts(
    monkeypatch: pytest.MonkeyPatch, roles: tuple[str, ...], expected: int
) -> None:
    with _b93_scope(monkeypatch) as s:
        for role in roles:
            s.add_child(role)
        s.add_child("REPAIR", other_parent=True)
        s.add_child("EXIT", other_parent=True)
        s.assert_success(await s.run())
        client_id = f"vws-x-entry-b93-{expected}"
        assert s.lookups == [client_id]
        assert len(s.appended) == 1
        assert s.appended[0].get("client_order_id") == client_id
        assert s.notices == [
            (
                "PAPER · Stop repaired for 3 NVDA at $90.00 (at broker).",
                True,
                s.entry.order_id,
            )
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [Decimal("90.00"), Decimal("93.00"), Decimal("95.00")])
async def test_B93_repair_stop_accepts_approved_repair_levels_including_upper_bound(
    monkeypatch: pytest.MonkeyPatch, level: Decimal
) -> None:
    with _b93_scope(monkeypatch) as s:
        s.assert_success(await s.run(approval=s.approval, repair=True, repair_level=level))
        client_id = "vws-m-12345678123456781234567812345678-r"
        assert s.lookups == [client_id]
        assert len(s.appended) == 1
        assert s.appended[0].get("client_order_id") == client_id
        assert s.appended[0].get("stop_price") == level
        assert s.appended[0].get("order_type") == "STOP"
        assert s.notices == []


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["no_approval", "not_repair", "below", "above"])
async def test_B93_repair_stop_refuses_repair_level_outside_approved_repair(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    with _b93_scope(monkeypatch) as s:
        approval = None if case == "no_approval" else s.approval
        level = {"below": Decimal("89.99"), "above": Decimal("95.01")}.get(case, Decimal("93.00"))
        result, error = await s.run(
            approval=approval, repair=case != "not_repair", repair_level=level
        )
        assert result is None
        assert type(error) is ReconciliationError, f"unexpected outcome: {error!r}"
        assert str(error) == "EX-05: repair cannot lower proved protection"
        assert s.lookups == [] and s.appended == [] and s.halts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["held", "suspended", "pending_cancel"])
async def test_B93_repair_stop_halts_when_submitted_stop_is_not_active(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    with _b93_scope(monkeypatch) as s:
        s.confirmed = s.order(status=status)
        s.assert_halt(await s.run(), "Submitted protective stop is not confirmed active")
        assert s.notices == [
            (
                "PAPER · HALTED: stop repair failed for NVDA; inspect broker protection urgently.",
                True,
                s.entry.order_id,
            )
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["missing", "closed"])
async def test_B93_repair_stop_halts_when_submitted_stop_is_missing_or_closed(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    with _b93_scope(monkeypatch) as s:
        s.confirmed = None if case == "missing" else s.order(is_open=False)
        s.assert_halt(await s.run(), "Submitted protective stop is not confirmed active")
        assert s.notices == [
            (
                "PAPER · HALTED: stop repair failed for NVDA; inspect broker protection urgently.",
                True,
                s.entry.order_id,
            )
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("age", [0, 30])
async def test_B93_repair_stop_accepts_active_oco_child_up_to_quote_age_limit(
    monkeypatch: pytest.MonkeyPatch, age: int
) -> None:
    with _b93_scope(monkeypatch) as s:
        s.approval.quote_at = s.now - timedelta(seconds=age)
        child = s.order(stop_price=Decimal("95.00"))
        s.confirmed = s.order(order_type="limit", legs=(child,))
        s.assert_success(await s.run(approval=s.approval))
        assert s.lookups == ["vws-m-12345678123456781234567812345678"]
        assert len(s.appended) == 1
        assert s.appended[0].get("order_type") == "LIMIT"
        assert s.notices == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["held", "suspended", "pending_cancel"])
async def test_B93_repair_stop_halts_when_oco_stop_child_is_not_active(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    with _b93_scope(monkeypatch) as s:
        child = s.order(stop_price=Decimal("95.00"), status=status)
        s.confirmed = s.order(order_type="limit", legs=(child,))
        s.assert_halt(
            await s.run(approval=s.approval), "EX-05: OCO stop child is not confirmed active"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "child_qty,filled,active",
    [(5, 2, True), (2, 1, False), (3, 0, True), (4, 0, False)],
)
async def test_B93_repair_stop_checks_remaining_quantity_of_oco_stop_child(
    monkeypatch: pytest.MonkeyPatch, child_qty: int, filled: int, active: bool
) -> None:
    with _b93_scope(monkeypatch) as s:
        child = s.order(stop_price=Decimal("95.00"), qty=child_qty, filled_qty=filled)
        s.confirmed = s.order(order_type="limit", legs=(child,))
        outcome = await s.run(approval=s.approval)
        if active:
            s.assert_success(outcome)
        else:
            s.assert_halt(outcome, "EX-05: OCO stop child is not confirmed active")
