"""AX-25/31/42: actual admission and monitor boundary faults, no network."""

from datetime import timedelta
from decimal import Decimal
from typing import Any, cast
from uuid import uuid4

import pytest

from backend.core.config import Settings
from backend.core.database import Order
from backend.core.errors import DataIntegrityError, ExecutionDisabledError
from backend.core.system_state import SystemState
from backend.domain.compliance_models import TradeRecord
from backend.domain.models import Intent, PortfolioSnapshot, Position, Side, TradeProposal
from backend.execution.models import Submission
from backend.execution.policy import live_ceiling_reasons
from backend.tests.test_auto_execution import (
    AUTO,
    FakeTradingClient,
    executor,
    fill_entry,
    journal_existing_partial_repair,
)
from backend.tests.test_domain import proposal as make_proposal
from backend.tests.test_swarm_and_callbacks import Harness, deliver, make_research_harness

harness = make_research_harness


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_final_cro_keeps_registry_and_additional_blackout_policy_on_a_clear_entry(
    harness: Harness,
) -> None:
    from backend.domain.instruments import InstrumentRegistry
    from backend.domain.models import BlackoutWindow
    from backend.risk.risk_cro import ChiefRiskOfficer

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    original = built.risk.cro.registry
    registry_window = BlackoutWindow(
        start=harness.clock.now() + timedelta(days=1),
        end=harness.clock.now() + timedelta(days=2),
        reason="offline registry window",
    )
    explicit_window = registry_window.model_copy(update={"reason": "offline explicit window"})
    groups = {
        tuple(sorted(original.identical_group(symbol)))
        for symbol in original.symbols
        if len(original.identical_group(symbol)) > 1
    }
    registry = InstrumentRegistry(
        [original.get(symbol) for symbol in original.symbols],
        etf_weights=original._weights,
        identical_groups={f"group-{index}": group for index, group in enumerate(sorted(groups))},
        blackout_windows=(registry_window,),
    )
    built.risk.cro = ChiefRiskOfficer(
        built.risk.cro.config,
        registry,
        built.risk.cro.calendar,
        blackout_windows=(explicit_window,),
    )
    built.risk.additional_blackouts = lambda: ()
    try:
        await built.enter(alert.proposal_id)
        assert len(client.posts) == 1 and client.posts[0]["side"] == "buy"
        assert harness.state.current() == SystemState.RUNNING
        harness.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("persisted_marks", [False, True])
async def test_final_pure_cro_approval_has_no_database_io_before_broker_submit(
    harness: Harness,
    monkeypatch: pytest.MonkeyPatch,
    persisted_marks: bool,
) -> None:
    from typing import Any

    from sqlalchemy import event

    from backend.domain.models import Decision, TradeProposal, Verdict
    from backend.execution.alpaca_executor import ExactLimit, ExactStop
    from backend.risk.risk_cro import ChiefRiskOfficer

    alert = await deliver(harness)
    cro_calls = 0
    armed = False
    submitted = False
    evaluate = ChiefRiskOfficer.evaluate

    def observed_evaluate(
        officer: ChiefRiskOfficer, proposal: TradeProposal, *args: Any, **kwargs: Any
    ) -> Verdict:
        nonlocal cro_calls, armed
        verdict = evaluate(officer, proposal, *args, **kwargs)
        if proposal.proposal_id == alert.proposal_id:
            cro_calls += 1
            if cro_calls == 2:
                assert verdict.decision == Decision.APPROVED
                armed = True
        return verdict

    def reject_intervening_io(*args: Any, **kwargs: Any) -> None:
        assert not armed, "Database I/O occurred between final pure CRO approval and broker submit"

    class GuardedPaperBroker(FakeTradingClient):
        def submit_order(self, order_data: ExactLimit | ExactStop) -> dict[str, Any]:
            nonlocal armed, submitted
            assert armed and cro_calls == 2
            armed, submitted = False, True
            return super()._submit_paper(order_data)

    client = GuardedPaperBroker(harness)
    built = executor(harness, client)
    if not persisted_marks:
        built.risk.marks = None
    monkeypatch.setattr(ChiefRiskOfficer, "evaluate", observed_evaluate)
    event.listen(harness.state.engine, "before_cursor_execute", reject_intervening_io)
    try:
        await built.enter(alert.proposal_id)
        assert submitted and len(client.posts) == 1 and cro_calls == 2
        harness.state.ledger.verify_chain()
    finally:
        armed = False
        event.remove(harness.state.engine, "before_cursor_execute", reject_intervening_io)
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("fault", ["mutable_windows", "excess_windows", "missing_stop"])
async def test_final_cro_refuses_changed_unverifiable_policy_or_request_before_send(
    harness: Harness,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    from typing import Any, cast

    from backend.core.errors import ProviderError
    from backend.domain.models import BlackoutWindow, TradeProposal
    from backend.execution.alpaca_executor import ExactLimit

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    changed = False
    original_lookup = built._lookup
    window = BlackoutWindow(
        start=harness.clock.now() + timedelta(days=1),
        end=harness.clock.now() + timedelta(days=2),
        reason="offline dynamic evidence",
    )

    def windows() -> tuple[BlackoutWindow, ...]:
        if not changed:
            return ()
        return (
            cast(tuple[BlackoutWindow, ...], []) if fault == "mutable_windows" else (window,) * 501
        )

    async def late_change(client_id: str) -> Any:
        nonlocal changed
        changed = True
        return await original_lookup(client_id)

    if fault == "missing_stop":
        original_requests = built._entry_requests

        def incomplete_request(proposal: TradeProposal) -> tuple[ExactLimit, ...]:
            return tuple(
                request.model_copy(update={"stop_loss": None})
                for request in original_requests(proposal)
            )

        monkeypatch.setattr(built, "_entry_requests", incomplete_request)
    else:
        built.risk.additional_blackouts = windows
    monkeypatch.setattr(built, "_lookup", late_change)
    try:
        with pytest.raises(ProviderError) as refusal:
            await built.enter(alert.proposal_id)
        assert type(refusal.value) is ProviderError
        assert str(refusal.value) == "Automatic entry failed closed; inspect persisted intent"
        assert client.posts == []
        assert harness.state.current() == SystemState.HALTED
        harness.state.ledger.verify_chain()
    finally:
        await built.close()


def test_physical_submit_guard_has_no_await_or_io_after_approval() -> None:
    """The final synchronous guard hands control directly to physical submit."""
    import ast
    import inspect
    import textwrap

    from backend.execution.alpaca_executor import AlpacaExecutor
    from backend.execution.worker import SingleAttemptWorker

    enter = ast.parse(textwrap.dedent(inspect.getsource(AlpacaExecutor.enter)))
    guard = next(
        node
        for node in ast.walk(enter)
        if isinstance(node, ast.FunctionDef) and node.name == "submit_guard"
    )
    assert not any(
        isinstance(node, (ast.Await, ast.AsyncWith, ast.AsyncFor)) for node in ast.walk(guard)
    )
    final = guard.body[-1]
    assert isinstance(final, ast.If)
    evaluation = next(
        index
        for index, node in enumerate(final.body)
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Attribute)
        and node.value.func.attr == "evaluate"
    )
    # Only pure verdict validation and the veto-only branch follow the final
    # evaluation; durable observations have already finished.
    following = final.body[evaluation + 1 :]
    assert len(following) == 2 and isinstance(following[0], ast.Assign)
    checked = following[0].value
    assert isinstance(checked, ast.Call) and isinstance(checked.func, ast.Attribute)
    assert checked.func.attr == "_checked" and isinstance(following[1], ast.If)
    worker = ast.parse(textwrap.dedent(inspect.getsource(SingleAttemptWorker.attempt)))
    work = next(
        node
        for node in ast.walk(worker)
        if isinstance(node, ast.FunctionDef) and node.name == "work"
    )
    assert not any(isinstance(node, ast.Await) for node in ast.walk(work))
    guarded = next(node for node in work.body if isinstance(node, ast.Try))
    assert len(guarded.body) == 2
    assert isinstance(guarded.body[0], ast.Expr) and isinstance(guarded.body[0].value, ast.Call)
    assert (
        isinstance(guarded.body[0].value.func, ast.Name)
        and guarded.body[0].value.func.id == "guard"
    )
    assert isinstance(guarded.body[1], ast.Return) and isinstance(guarded.body[1].value, ast.Call)
    assert (
        isinstance(guarded.body[1].value.func, ast.Name)
        and guarded.body[1].value.func.id == "operation"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize(
    "blocker", ["CRO-01", "CRO-09", "CRO-10", "CRO-11", "CRO-12", "CRO-13", "clear"]
)
async def test_final_full_cro_rechecks_after_last_await_before_sending(
    harness: Harness,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    blocker: str,
) -> None:
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from backend.core.database import SecurityEvent
    from backend.core.errors import EntryAdmissionRevoked
    from backend.domain.models import BlackoutWindow, CapitalStatus, Decision, TradeProposal
    from backend.execution.models import BrokerOrder
    from backend.notifications.callbacks import FreshInputs
    from backend.risk.risk_cro import ChiefRiskOfficer

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    _, _, final = built._loaded(alert.proposal_id, None)
    final = final.model_copy(update={"qty": 8})

    async def reduce_to_eight(proposal: TradeProposal, inputs: FreshInputs) -> int:
        return 8

    built.size_entry = reduce_to_eight
    window = BlackoutWindow(
        start=harness.clock.now() + timedelta(seconds=1),
        end=harness.clock.now() + timedelta(seconds=30),
        reason="offline timing regression",
    )
    if blocker == "CRO-11":
        built.risk.additional_blackouts = lambda: (window,)
    original_lookup = built._lookup
    changed = False

    if blocker == "CRO-01":
        assert built.risk.marks is not None
        observe = built.risk.marks.observe

        def halt_during_final_observation(snapshot: PortfolioSnapshot) -> PortfolioSnapshot:
            observed = observe(snapshot)
            if changed:
                harness.state.escalate(
                    SystemState.HALTED, "Offline host HALT during final observation"
                )
            return observed

        monkeypatch.setattr(built.risk.marks, "observe", halt_during_final_observation)

    async def transition_before_send(client_id: str) -> BrokerOrder | None:
        nonlocal changed
        if not changed:
            changed = True
            harness.clock.current += timedelta(seconds=2)
            inputs = harness.source.inputs
            if blocker in {"CRO-09", "CRO-10"}:
                equity = Decimal(9000 if blocker == "CRO-09" else 9700)
                harness.source.inputs = inputs.model_copy(
                    update={"portfolio": inputs.portfolio.model_copy(update={"equity": equity})}
                )
            elif blocker == "CRO-12":
                assert inputs.capital is not None
                harness.source.inputs = inputs.model_copy(
                    update={
                        "capital": inputs.capital.model_copy(
                            update={"status": CapitalStatus.BUFFER_BREACH, "deployable": Decimal(0)}
                        )
                    }
                )
            elif blocker == "CRO-13":
                harness.source.inputs = inputs.model_copy(
                    update={
                        "market": inputs.market.model_copy(
                            update={"next_earnings_date": harness.clock.now().date()}
                        )
                    }
                )
        return await original_lookup(client_id)

    monkeypatch.setattr(built, "_lookup", transition_before_send)
    try:
        if blocker == "clear":
            await built.enter(alert.proposal_id)
            assert len(client.posts) == 1
            assert client.posts[0]["qty"] == "8" and client.posts[0]["side"] == "buy"
        else:
            with pytest.raises(ExecutionDisabledError) as refusal:
                await built.enter(alert.proposal_id)
            assert type(refusal.value) in {ExecutionDisabledError, EntryAdmissionRevoked}
            assert client.posts == []
            officer = ChiefRiskOfficer(
                built.risk.cro.config,
                built.risk.cro.registry,
                built.risk.cro.calendar,
                blackout_windows=(window,) if blocker == "CRO-11" else (),
            )
            inputs = harness.source.inputs
            assert (
                officer.max_allowed_qty(final, inputs.portfolio, inputs.market, harness.clock.now())
                == 8
            )
            verdict = officer.evaluate(
                final,
                inputs.portfolio,
                inputs.market,
                SystemState.HALTED if blocker == "CRO-01" else SystemState.RUNNING,
                harness.clock.now(),
                deployable=inputs.capital,
                daily_loss_blocked=blocker == "CRO-10",
            )
            assert verdict.decision == Decision.VETOED
            assert any(row.rule_id == blocker and not row.passed for row in verdict.results)
            expected_message = (
                "Final full CRO blocks entry: CRO-09,CRO-10"
                if blocker == "CRO-09"
                else f"Final full CRO blocks entry: {blocker}"
            )
            assert type(refusal.value) is EntryAdmissionRevoked
            assert str(refusal.value) == expected_message
            assert f"risk_veto rule_id={blocker}" in caplog.text
            with Session(harness.state.engine) as session:
                refusals = tuple(
                    session.scalars(
                        select(SecurityEvent).where(SecurityEvent.kind == "AUTO_ENTRY_BLOCKED")
                    )
                )
                assert len(refusals) == 1
                assert refusals[0].detail == {
                    "proposal_id": str(alert.proposal_id),
                    "reason": expected_message,
                }
        assert changed
        harness.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_42_ceiling_refuses_configuration_drift_before_any_durable_entry(
    harness: Harness,
) -> None:
    order = recorded_imported_card(harness, "valid")
    harness.source.inputs = harness.source.inputs.model_copy(
        update={
            "market": harness.source.inputs.market.model_copy(update={"last_price": Decimal(100)})
        }
    )
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    calls = 0

    async def changed_configuration(proposal_id: object) -> None:
        nonlocal calls
        assert proposal_id == order.proposal_id
        calls += 1
        if calls == 2:
            # A refusal-only policy snapshot. No live guard is acquired, no
            # host setting is saved, and every broker object remains a paper fake.
            built.settings = Settings.validated_copy(
                harness.settings.model_copy(
                    update={
                        "execution_mode": "AUTO_LIVE",
                        "paper_trading": False,
                        "live_trading_enabled": True,
                        "live_trading_confirm": "I_ACCEPT_REAL_MONEY_RISK",
                        "live_max_order_notional": Decimal(1),
                        "live_max_daily_orders": 5,
                        "live_max_open_positions": 3,
                        "live_max_gross_exposure_pct": Decimal(1),
                        "live_max_risk_per_trade": Decimal("0.01"),
                        "live_daily_loss_limit": Decimal("0.02"),
                    }
                )
            )

    built.realtime_entry = changed_configuration
    try:
        with pytest.raises(ExecutionDisabledError) as caught:
            await built.enter(order.proposal_id)
        assert type(caught.value) is ExecutionDisabledError
        assert str(caught.value) == "AX-42 live ceilings block entry"
        assert calls == 2 and client.posts == []
        assert built._instructions() == ()
        assert built.live_guard is None
        assert harness.settings.execution_mode == "AUTO_PAPER" and harness.settings.paper_trading
        harness.state.ledger.verify_chain()
    finally:
        built.settings = harness.settings
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_25_halt_between_preflight_and_serialized_admission_never_submits(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager

    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session

    from backend.core.database import transaction
    from backend.execution import alpaca_executor

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)

    @contextmanager
    def halt_before_serialization(engine: Engine) -> Iterator[Session]:
        harness.state.escalate(SystemState.HALTED, "Owner halted during admission")
        with transaction(engine) as session:
            yield session

    monkeypatch.setattr(alpaca_executor, "transaction", halt_before_serialization)
    with pytest.raises(ExecutionDisabledError) as caught:
        await built.enter(alert.proposal_id)
    assert type(caught.value) is ExecutionDisabledError
    assert str(caught.value) == "Serialized state or mode check blocks entry"
    assert client.posts == []
    assert built._instructions() == ()
    assert harness.state.current() == SystemState.HALTED
    harness.state.ledger.verify_chain()
    await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO, {**AUTO, "auto_max_entries_per_day": 1}], indirect=True)
async def test_AX_25_second_research_card_cannot_bypass_daily_or_pending_entry_limits(
    harness: Harness,
) -> None:
    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    await built.enter(alert.proposal_id)
    harness.clock.current += timedelta(seconds=1)
    harness.request = harness.request.model_copy(
        update={
            "candidate": harness.request.candidate.model_copy(update={"as_of": harness.clock.now()})
        }
    )
    second = await deliver(harness)
    assert second.proposal_id != alert.proposal_id
    with pytest.raises(ExecutionDisabledError) as caught:
        await built.enter(second.proposal_id)
    assert type(caught.value) is ExecutionDisabledError
    assert str(caught.value) == (
        "AX-25 daily entry cap reached"
        if harness.settings.auto_max_entries_per_day == 1
        else "AX-25 persisted position or pending intent blocks duplicate entry"
    )
    assert len(client.posts) == 1
    harness.state.ledger.verify_chain()
    await built.close()


def recorded_imported_card(
    harness: Harness, fault: str, *, stop: Decimal = Decimal(95), symbol: str = "NVDA"
) -> Order:
    from typing import cast

    from backend.core.clock import FrozenClock
    from backend.core.database import (
        Alert,
        AlertEvent,
        ApprovalEvent,
        ResearchReport,
        RiskDecision,
        RiskRuleResult,
        Signal,
    )
    from backend.tests.test_ledger import _order, _snapshot

    ledger = harness.state.ledger
    extra: dict[str, object] = {}
    if fault in {"no_target", "valid"}:
        snapshot_id = (
            harness.request.data_snapshot_id
            if fault == "valid"
            else _snapshot(ledger, cast(FrozenClock, harness.clock)).id
        )
        signal = ledger.append(
            Signal,
            agent_name="offline_manual_research",
            symbol=symbol if fault == "valid" else "AAPL",
            direction="BUY",
            confidence=Decimal("0.8"),
            structured_thesis={"setup": {}},
            invalidation="below stop",
            data_snapshot_id=snapshot_id,
            prompt_hash=None,
        )
        extra["signal_id"] = signal.id
        if fault == "valid":
            extra["symbol"] = symbol
    order = _order(
        ledger,
        cast(FrozenClock, harness.clock),
        account_id="offline-paper",
        stop_price=stop,
        target_price=None if fault == "no_target" else Decimal(105),
        **extra,
    )
    for decision_number in range(2):
        failed = fault == "blocked" and decision_number == 1
        decision = ledger.append(
            RiskDecision,
            proposal_id=order.proposal_id,
            decision="VETOED" if failed else "APPROVED",
            config_hash="0" * 64
            if fault == "config" and decision_number == 1
            else harness.settings.config_hash,
            snapshot_hash="a" * 64,
            evaluated_at=harness.clock.now(),
        )
        rules = range(1, 14) if fault == "missing_rule" and decision_number == 1 else range(1, 15)
        for rule in rules:
            ledger.append(
                RiskRuleResult,
                risk_decision_id=decision.id,
                rule_id=f"CRO-{rule:02d}",
                passed=0 if failed and rule == 1 else 1,
                severity="BLOCK",
                observed={"source": "offline imported proof"},
                limit={},
                message="offline research decision",
            )
    alert = ledger.append(
        Alert,
        proposal_id=order.proposal_id,
        signal_id=order.signal_id,
        symbol=order.symbol,
        playbook="BASE_BREAKOUT",
        score=Decimal(5) if fault == "low_score" else Decimal("8.5"),
        card_text="Offline imported research card",
        config_hash=harness.settings.config_hash,
        expires_at=harness.clock.now() + timedelta(hours=1),
    )
    ledger.append(
        ResearchReport,
        alert_id=alert.id,
        agent_name="desk_policy",
        status="OK",
        payload={"yaml_hash": "0" * 64 if fault == "wrong_yaml" else harness.config.config_hash},
    )
    if fault != "undelivered":
        ledger.append(
            AlertEvent,
            alert_id=alert.id,
            state="SENT",
            telegram_chat_id=123,
            telegram_message_id=456,
            reason="offline imported card delivery",
        )
    if fault == "consumed":
        ledger.append(
            ApprovalEvent,
            alert_id=alert.id,
            action="USER_VETOED",
            telegram_user_id=123,
            ts=harness.clock.now(),
            reasons=[],
        )
    return order


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize(
    "fault", ["position", "open_order", "stop", "client_collision", "stop_distance"]
)
async def test_AX_25_fresh_broker_reservations_and_price_boundary_refuse_another_entry(
    harness: Harness, fault: str
) -> None:
    from backend.core.errors import ProviderError, ReconciliationError
    from backend.domain.models import OpenOrder, ProtectiveStop

    order = recorded_imported_card(
        harness, "valid", stop=Decimal("99.99") if fault == "stop_distance" else Decimal(95)
    )
    market = harness.source.inputs.market.model_copy(
        update={"last_price": Decimal("99.99") if fault == "stop_distance" else Decimal(100)}
    )
    portfolio = harness.source.inputs.portfolio
    if fault == "position":
        portfolio = portfolio.model_copy(
            update={
                "positions": {
                    "NVDA": Position(qty=1, avg_cost=Decimal(100), last_price=Decimal(100))
                }
            }
        )
    elif fault == "open_order":
        portfolio = portfolio.model_copy(
            update={
                "open_orders": (
                    OpenOrder(
                        symbol="NVDA",
                        side=Side.BUY,
                        qty=1,
                        limit_price=Decimal(100),
                        stop_price=Decimal(95),
                    ),
                )
            }
        )
    elif fault == "stop":
        portfolio = portfolio.model_copy(
            update={
                "protective_stops": (ProtectiveStop(symbol="NVDA", qty=1, stop_price=Decimal(95)),)
            }
        )
    harness.source.inputs = harness.source.inputs.model_copy(
        update={"market": market, "portfolio": portfolio}
    )
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    if fault == "client_collision":
        client.orders["vws-" + order.proposal_id.hex] = {
            "id": str(uuid4()),
            "client_order_id": "vws-" + order.proposal_id.hex,
            "symbol": "NVDA",
            "side": "buy",
            "type": "limit",
            "order_class": "simple",
            "time_in_force": "gtc",
            "qty": "2",
            "filled_qty": "0",
            "status": "new",
            "limit_price": "100.00",
            "stop_price": None,
            "submitted_at": harness.clock.now().isoformat(),
            "legs": None,
        }
    error_type = ProviderError if fault == "client_collision" else ExecutionDisabledError
    with pytest.raises(error_type) as caught:
        await built.enter(order.proposal_id)
    assert type(caught.value) is error_type
    assert str(caught.value) == (
        "Automatic entry failed closed; inspect persisted intent"
        if fault == "client_collision"
        else "Bracket stop lacks Alpaca's one-cent base-price distance"
        if fault == "stop_distance"
        else "Fresh CRO or compliance blocks entry"
        if fault in {"position", "open_order"}
        else "AX-25 existing position or pending order blocks duplicate entry"
    )
    if fault == "client_collision":
        assert type(caught.value.__context__) is ReconciliationError
        assert (
            str(caught.value.__context__)
            == "An unrecorded order already uses this proposal client ID"
        )
    assert client.posts == []
    assert built._instructions() == ()
    harness.state.ledger.verify_chain()
    await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize(
    "fault",
    [
        "blocked",
        "config",
        "missing_rule",
        "low_score",
        "wrong_yaml",
        "undelivered",
        "consumed",
        "no_target",
    ],
)
async def test_AX_20_imported_research_proof_must_be_complete_current_and_single_use(
    harness: Harness, fault: str
) -> None:
    order = recorded_imported_card(harness, fault)
    ledger = harness.state.ledger
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    try:
        with pytest.raises(ExecutionDisabledError) as caught:
            await built.enter(order.proposal_id)
        assert type(caught.value) is ExecutionDisabledError
        expected = (
            "Recorded research CRO evidence is incomplete or blocked"
            if fault in {"blocked", "config", "missing_rule"}
            else "Auto entry requires one long entry bracket"
            if fault == "no_target"
            else "Research policy, delivered candidate or single-use decision differs"
        )
        assert str(caught.value) == expected
        assert client.posts == [] and client.lookups == []
        ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_20_delivered_card_without_both_research_cro_checks_cannot_enter(
    harness: Harness,
) -> None:
    from typing import cast

    from backend.core.clock import FrozenClock
    from backend.core.database import Alert, AlertEvent, ResearchReport
    from backend.tests.test_ledger import _order

    order = _order(
        harness.state.ledger,
        cast(FrozenClock, harness.clock),
        account_id="offline-paper",
        target_price=Decimal(105),
    )
    alert = harness.state.ledger.append(
        Alert,
        proposal_id=order.proposal_id,
        signal_id=order.signal_id,
        symbol=order.symbol,
        playbook="BASE_BREAKOUT",
        score=Decimal("8.5"),
        card_text="Offline delivered card without CRO proof",
        config_hash=harness.settings.config_hash,
        expires_at=harness.clock.now() + timedelta(hours=1),
    )
    harness.state.ledger.append(
        ResearchReport,
        alert_id=alert.id,
        agent_name="desk_policy",
        status="OK",
        payload={"yaml_hash": harness.config.config_hash},
    )
    harness.state.ledger.append(
        AlertEvent,
        alert_id=alert.id,
        state="SENT",
        telegram_chat_id=123,
        telegram_message_id=456,
        reason="offline delivery without research CRO decisions",
    )
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    try:
        with pytest.raises(ExecutionDisabledError) as caught:
            await built.enter(order.proposal_id)
        assert type(caught.value) is ExecutionDisabledError
        assert str(caught.value) == "AX-20 requires both recorded research CRO checks"
        assert client.posts == [] and client.lookups == []
        harness.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("veto_at", [None, 1, 2])
async def test_XA_01_entry_rechecks_realtime_evidence_before_and_after_refresh(
    harness: Harness, veto_at: int | None
) -> None:
    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    calls: list[object] = []

    async def evidence(proposal_id: object) -> None:
        calls.append(proposal_id)
        if len(calls) == veto_at:
            raise ExecutionDisabledError("Paper realtime evidence revoked")

    built.realtime_entry = evidence
    try:
        if veto_at is None:
            await built.enter(alert.proposal_id)
            assert calls == [alert.proposal_id, alert.proposal_id]
            assert len(client.posts) == 1
        else:
            with pytest.raises(ExecutionDisabledError) as caught:
                await built.enter(alert.proposal_id)
            assert type(caught.value) is ExecutionDisabledError
            assert str(caught.value) == "Paper realtime evidence revoked"
            assert calls == [alert.proposal_id] * veto_at
            assert client.posts == []
        harness.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_EX_01_single_share_overlay_cannot_create_two_entry_legs(harness: Harness) -> None:
    from backend.tests.test_v_execution import variant

    variant(harness, "SPLIT_1R")
    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)

    async def one_share(proposal: object, inputs: object) -> int:
        return 1

    built.size_entry = one_share
    try:
        with pytest.raises(ExecutionDisabledError) as caught:
            await built.enter(alert.proposal_id)
        assert type(caught.value) is ExecutionDisabledError
        assert str(caught.value) == "EX-01: split entry requires at least two shares"
        assert client.posts == []
        harness.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.parametrize("harness", [AUTO], indirect=True)
def test_EX_01_entry_without_target_cannot_be_serialized_for_broker(harness: Harness) -> None:
    from backend.core.errors import DataIntegrityError

    client = FakeTradingClient(harness)
    built = executor(harness, client)
    candidate = make_proposal()
    assert candidate.target_price is None
    with pytest.raises(DataIntegrityError) as caught:
        built._entry_requests(candidate)
    assert type(caught.value) is DataIntegrityError
    assert str(caught.value) == "EX: ordered entry levels required"
    assert client.posts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("fault", ["account", "filing_issuer", "filing_future"])
async def test_AX_20_fresh_account_and_filing_provenance_fail_closed_before_submit(
    harness: Harness, fault: str
) -> None:
    import hashlib

    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from backend.core.database import SystemEvent
    from backend.core.errors import ProviderError
    from backend.data.sec_edgar import SecPayload

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    inputs = harness.source.inputs
    if fault == "account":
        harness.source.inputs = inputs.model_copy(
            update={
                "portfolio": inputs.portfolio.model_copy(
                    update={"account_id": "another-paper-account"}
                )
            }
        )
    else:
        raw = b'{"cik":1045810}'
        payload = SecPayload(
            kind="COMPANYFACTS",
            cik="0001045810",
            fetched_at=harness.clock.now()
            + (timedelta(seconds=1) if fault == "filing_future" else timedelta()),
            raw=raw,
            data_sha256=hashlib.sha256(raw).hexdigest(),
        )
        harness.source.inputs = inputs.model_copy(
            update={
                "filings": payload,
                "expected_cik": "0000789019" if fault == "filing_issuer" else payload.cik,
            }
        )
    with pytest.raises(ProviderError) as caught:
        await built.enter(alert.proposal_id)
    assert type(caught.value) is ProviderError
    assert str(caught.value) == "Automatic entry failed closed; inspect persisted intent"
    assert client.posts == []
    assert harness.state.current() == SystemState.HALTED
    with Session(harness.state.engine) as session:
        halt = session.scalar(select(SystemEvent).order_by(SystemEvent.seq.desc()))
        assert halt is not None
        assert halt.reason == (
            "fault: ReconciliationError" if fault == "account" else "fault: DataIntegrityError"
        )
    await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_FA_08_fresh_missing_fundamentals_cannot_reuse_research_pass(
    harness: Harness,
) -> None:
    import hashlib
    import json

    from backend.agents.fundamentals import FrameworkStatus, compute_fundamentals
    from backend.core.config import YamlConfig
    from backend.data.sec_edgar import SecPayload
    from backend.tests.test_fundamentals import synthetic

    values = harness.config.model_dump(mode="python")
    values["fundamentals"]["mode"] = "require"
    harness.config = YamlConfig.model_validate(values)
    harness.swarm.config = harness.config
    data = synthetic()
    data["cik"] = 1045810
    raw = json.dumps(data).encode()
    payload = SecPayload(
        kind="COMPANYFACTS",
        cik="0001045810",
        fetched_at=harness.clock.now(),
        raw=raw,
        data_sha256=hashlib.sha256(raw).hexdigest(),
    )

    class PaperFilings:
        async def cik_for(self, symbol: str) -> str:
            assert symbol == "NVDA"
            return "0001045810"

        async def companyfacts(self, symbol: str) -> SecPayload:
            assert symbol == "NVDA"
            return payload

    harness.swarm.fundamentals = PaperFilings()
    report = compute_fundamentals(
        harness.gate.risk.cro.registry.get("NVDA"),
        payload,
        harness.clock.now(),
        harness.config.fundamentals,
    )
    assert report.framework_status == FrameworkStatus.PASS
    alert = await deliver(harness)
    assert harness.source.inputs.filings is None
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    with pytest.raises(ExecutionDisabledError) as caught:
        await built.enter(alert.proposal_id)
    assert type(caught.value) is ExecutionDisabledError
    assert str(caught.value) == "FA-08 fresh fundamental framework blocks entry"
    assert client.posts == []
    await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "harness", [AUTO, {**AUTO, "day_trade_regime": "LEGACY_PDT"}], indirect=True
)
async def test_AX_25_actual_submit_refuses_settled_cash_or_two_legacy_day_trades(
    harness: Harness,
) -> None:
    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    if h.settings.day_trade_regime == "LEGACY_PDT":
        history = tuple(
            TradeRecord(
                trade_id=uuid4(),
                account_id="offline-paper",
                symbol="NVDA",
                side=side,
                qty=1,
                price=Decimal(100),
                ts=h.clock.now() - timedelta(days=1, minutes=minute),
            )
            for minute, side in ((4, Side.BUY), (3, Side.SELL), (2, Side.BUY), (1, Side.SELL))
        )
        h.source.inputs = h.source.inputs.model_copy(update={"history": history})
    else:
        h.source.inputs = h.source.inputs.model_copy(
            update={
                "portfolio": h.source.inputs.portfolio.model_copy(
                    update={"settled_cash": Decimal(0)}
                )
            }
        )
    with pytest.raises(ExecutionDisabledError):
        await built.enter(alert.proposal_id)
    assert not client.posts
    h.state.ledger.verify_chain()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize(
    "equity,state",
    [
        ("9800", SystemState.RUNNING),
        ("9000", SystemState.REDUCE_ONLY),
        ("8500", SystemState.HALTED),
    ],
)
async def test_AX_30_daily_loss_and_drawdown_cancel_remainder_but_preserve_stop(
    harness: Harness, equity: str, state: SystemState
) -> None:
    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    await built.enter(alert.proposal_id)
    parent, _ = await fill_entry(h, client, built, partial=True)
    journal_existing_partial_repair(built)

    async def portfolio() -> PortfolioSnapshot:
        return h.source.inputs.portfolio.model_copy(
            update={
                "equity": Decimal(equity),
                "cash": Decimal(equity) - Decimal(100),
                "settled_cash": Decimal(equity) - Decimal(100),
                "positions": {
                    "NVDA": Position(qty=1, avg_cost=Decimal(100), last_price=Decimal(100))
                },
            }
        )

    built.portfolio = portfolio
    await built.monitor()
    assert h.state.current() == state
    assert parent["status"] == "canceled" and len(client.posts) == 2
    assert client.posts[-1]["type"] == "stop" and client.posts[-1]["qty"] == "1"
    if state == SystemState.RUNNING:
        assert built.risk.marks is not None and built.risk.marks.daily_loss_blocked(h.clock.now())
    with pytest.raises(ExecutionDisabledError):
        await built.enter(uuid4())
    assert len(client.posts) == 2
    h.state.ledger.verify_chain()


@pytest.mark.parametrize("boundary", ["notional", "daily", "positions", "gross", "risk", "loss"])
def test_AX_42_exact_live_ceiling_boundary_and_first_excess(
    harness: Harness, boundary: str
) -> None:
    h = harness
    proposal = make_proposal(
        stop_price=Decimal(99), target_price=Decimal(103), account_id="offline-paper"
    )
    portfolio = h.request.portfolio
    values = {
        "live_max_order_notional": Decimal(1000),
        "live_max_daily_orders": 5,
        "live_max_open_positions": 3,
        "live_max_gross_exposure_pct": Decimal(1),
        "live_max_risk_per_trade": Decimal("0.01"),
        "live_daily_loss_limit": Decimal("0.02"),
    }
    daily = 0
    if boundary == "notional":
        values["live_max_order_notional"] = Decimal(100)
    elif boundary == "daily":
        daily = 4
    elif boundary == "positions":
        values["live_max_open_positions"] = 1
    elif boundary == "gross":
        values["live_max_gross_exposure_pct"] = Decimal("0.01")
    elif boundary == "risk":
        values["live_max_risk_per_trade"] = (
            Decimal(1) + Decimal(100) * h.settings.stop_slippage_buffer
        ) / portfolio.equity
    elif boundary == "loss":
        # The daily loss cutoff itself blocks; the nearest cent above permits entry.
        portfolio = portfolio.model_copy(update={"equity": Decimal("9800.01")})
    settings = Settings.validated_copy(h.settings.model_copy(update=values))
    assert not live_ceiling_reasons(settings, proposal, portfolio, daily)
    if boundary in {"notional", "gross"}:
        proposal = proposal.model_copy(update={"limit_price": Decimal("100.01")})
    elif boundary == "daily":
        daily += 1
    elif boundary == "positions":
        portfolio = portfolio.model_copy(
            update={
                "positions": {"NVDA": Position(qty=1, avg_cost=Decimal(1), last_price=Decimal(1))}
            }
        )
    elif boundary == "risk":
        proposal = proposal.model_copy(update={"stop_price": Decimal("98.99")})
    else:
        portfolio = portfolio.model_copy(update={"equity": Decimal(9800)})
    reasons = live_ceiling_reasons(settings, proposal, portfolio, daily)
    expected = {
        "notional": "notional",
        "daily": "daily entry",
        "positions": "open-position",
        "gross": "gross-exposure",
        "risk": "per-trade risk",
        "loss": "daily loss",
    }[boundary]
    assert len(reasons) == 1 and expected in reasons[0]


# ---- Block 44: exact AX-42 live-ceiling kill tests (execution.policy.live_ceiling_reasons). ----
# Same BASE-selected file as the boundary test above; real Settings, TradeProposal and
# PortfolioSnapshot validation, no broker. Every reason is compared as the whole exact tuple and
# every refusal by exact type and message, so a mutant fails an assertion rather than crashing.

B44_LIVE: dict[str, object] = {
    "live_max_order_notional": Decimal(1000),
    "live_max_daily_orders": 5,
    "live_max_open_positions": 3,
    "live_max_gross_exposure_pct": Decimal(1),
    "live_max_risk_per_trade": Decimal("0.01"),
    "live_daily_loss_limit": Decimal("0.02"),
}


def b44_inputs(h: Harness, **live: object) -> tuple[Settings, TradeProposal, PortfolioSnapshot]:
    """Clean inputs: one 1-share AAPL entry at 100 with a 99 stop into a flat 10000 account."""
    settings = Settings.validated_copy(h.settings.model_copy(update={**B44_LIVE, **live}))
    proposal = make_proposal(
        stop_price=Decimal(99), target_price=Decimal(103), account_id="offline-paper"
    )
    portfolio = PortfolioSnapshot.model_validate(
        {
            **h.request.portfolio.model_dump(),
            "equity": Decimal(10000),
            "day_start_equity": Decimal(10000),
            "positions": {},
            "open_orders": (),
            "protective_stops": (),
        }
    )
    return settings, proposal, portfolio


def b44_reasons(
    settings: Settings, proposal: TradeProposal, portfolio: PortfolioSnapshot, daily: int
) -> tuple[str, ...]:
    try:
        return live_ceiling_reasons(settings, proposal, portfolio, daily)
    except Exception as error:
        raise AssertionError(f"unexpected {type(error).__name__}: {error}") from error


def b44_refusal(
    settings: Settings, proposal: TradeProposal, portfolio: PortfolioSnapshot, daily: int
) -> Exception:
    try:
        result = live_ceiling_reasons(settings, proposal, portfolio, daily)
    except Exception as error:
        return error
    raise AssertionError(f"nothing was raised; the call returned {result!r}")


def test_AX_42_B44_clean_inputs_have_no_reason(harness: Harness) -> None:
    settings, proposal, portfolio = b44_inputs(harness)
    assert b44_reasons(settings, proposal, portfolio, 0) == ()


@pytest.mark.parametrize("daily", [-1, True])
def test_AX_42_B44_entry_count_must_be_a_nonnegative_int_exactly(
    harness: Harness, daily: int
) -> None:
    settings, proposal, portfolio = b44_inputs(harness)
    got = b44_refusal(settings, proposal, portfolio, daily)
    assert type(got) is DataIntegrityError
    assert str(got) == "Entry count must be a nonnegative integer"


def test_AX_42_B44_a_missing_live_entry_stop_is_refused_exactly(harness: Harness) -> None:
    settings, proposal, portfolio = b44_inputs(harness)
    # Only a REDUCE/EXIT sell validates without a stop; the live ceiling refuses it by name.
    unprotected = make_proposal(
        side=Side.SELL,
        intent=Intent.EXIT,
        stop_price=None,
        target_price=None,
        account_id="offline-paper",
    )
    got = b44_refusal(settings, unprotected, portfolio, 0)
    assert type(got) is DataIntegrityError
    assert str(got) == "AX-42: live entry stop is unavailable"


def test_AX_42_B44_total_open_risk_adds_the_new_trade_and_is_strict_at_the_ceiling(
    harness: Harness,
) -> None:
    # The new trade risks (100 - 99) x 1 = 1 on a flat book; min(live, portfolio) x 10000 is the cap.
    settings, proposal, portfolio = b44_inputs(harness, live_max_open_risk=Decimal("0.0001"))
    assert b44_reasons(settings, proposal, portfolio, 0) == ()
    below, proposal, portfolio = b44_inputs(harness, live_max_open_risk=Decimal("0.00005"))
    assert b44_reasons(below, proposal, portfolio, 0) == ("AX-42: live total open-risk ceiling",)


@pytest.mark.parametrize(
    ("live", "expected"),
    [
        ({"live_max_order_notional": Decimal(99)}, "AX-42: live order notional ceiling"),
        ({"live_max_gross_exposure_pct": Decimal("0.0099")}, "AX-42: live gross-exposure ceiling"),
        ({"live_max_risk_per_trade": Decimal("0.0001")}, "AX-42: live per-trade risk ceiling"),
    ],
)
def test_AX_42_B44_each_ceiling_names_itself_exactly(
    harness: Harness, live: dict[str, object], expected: str
) -> None:
    settings, proposal, portfolio = b44_inputs(harness, **live)
    assert b44_reasons(settings, proposal, portfolio, 0) == (expected,)


def test_AX_42_B44_daily_entry_and_daily_loss_reasons_are_exact(harness: Harness) -> None:
    settings, proposal, portfolio = b44_inputs(harness)
    assert b44_reasons(settings, proposal, portfolio, 5) == ("AX-42: live daily entry ceiling",)
    lost = portfolio.model_copy(update={"equity": Decimal(9800)})
    assert b44_reasons(settings, proposal, lost, 0) == (
        "AX-42: live daily loss blocks new entries",
    )


def test_AX_42_B44_a_zero_share_position_is_not_an_open_name(harness: Harness) -> None:
    settings, proposal, portfolio = b44_inputs(harness, live_max_open_positions=1)
    flat = portfolio.model_copy(
        update={"positions": {"NVDA": Position(qty=0, avg_cost=Decimal(1), last_price=Decimal(1))}}
    )
    assert b44_reasons(settings, proposal, flat, 0) == ()
    held = portfolio.model_copy(
        update={"positions": {"NVDA": Position(qty=1, avg_cost=Decimal(1), last_price=Decimal(1))}}
    )
    assert b44_reasons(settings, proposal, held, 0) == ("AX-42: live open-position ceiling",)


def test_AX_42_B44_a_pending_buy_counts_as_an_open_name_and_as_gross(harness: Harness) -> None:
    from backend.domain.models import OpenOrder

    # One pending BUY of 1 MSFT at 50: two names against a cap of one, and gross 150 vs 120.
    pending = (OpenOrder(symbol="MSFT", side=Side.BUY, qty=1, limit_price=Decimal(50)),)
    settings, proposal, portfolio = b44_inputs(harness, live_max_open_positions=1)
    booked = portfolio.model_copy(update={"open_orders": pending})
    assert b44_reasons(settings, proposal, booked, 0) == ("AX-42: live open-position ceiling",)
    gross, proposal, portfolio = b44_inputs(harness, live_max_gross_exposure_pct=Decimal("0.012"))
    assert b44_reasons(gross, proposal, portfolio, 0) == ()
    booked = portfolio.model_copy(update={"open_orders": pending})
    assert b44_reasons(gross, proposal, booked, 0) == ("AX-42: live gross-exposure ceiling",)


# ---- Block 89a: `AlpacaExecutor.enter` E01-E05 survivors (alpaca_executor.py:1173-1349) ----


async def b89a_ending(call: object) -> tuple[str, object]:
    import asyncio
    from collections.abc import Awaitable
    from typing import cast

    task = asyncio.ensure_future(cast(Awaitable[object], call))
    await asyncio.wait([task])
    if task.cancelled():
        return "cancelled", None
    error = task.exception()
    if error is not None:
        return "raised", error
    return "returned", task.result()


def b89a_seed_entry_with_fill(
    h: Harness,
    *,
    order_id: object,
    symbol: str,
    qty: int,
    environment: str = "PAPER",
    role: str = "ENTRY",
    fill_qty: int | None = None,
) -> None:
    from sqlalchemy import func, select
    from sqlalchemy.orm import Session

    from backend.core.database import ExecutionFillRecord, ExecutionOrderRecord

    now = h.clock.now()
    with Session(h.state.engine) as session:
        max_seq = session.scalar(select(func.max(ExecutionOrderRecord.seq))) or 0
        rec = ExecutionOrderRecord(
            id=uuid4(),
            seq=int(max_seq) + 1000,
            created_at=now,
            prev_hash="0" * 64,
            row_hash=uuid4().hex + uuid4().hex,
            order_id=order_id,
            parent_execution_id=None,
            client_order_id="b89a-" + uuid4().hex,
            account_id="offline-paper",
            environment=environment,
            symbol=symbol,
            role=role,
            side="BUY" if role == "ENTRY" else "SELL",
            order_type="LIMIT",
            qty=qty,
            limit_price=Decimal("100.00"),
            stop_price=Decimal("95.00"),
            target_price=Decimal("110.00"),
            time_in_force="GTC",
            config_hash=h.settings.config_hash,
            valid_until=now + timedelta(hours=1),
        )
        session.add(rec)
        if fill_qty is not None and fill_qty > 0:
            max_fill = session.scalar(select(func.max(ExecutionFillRecord.seq))) or 0
            session.add(
                ExecutionFillRecord(
                    id=uuid4(),
                    seq=int(max_fill) + 1000,
                    created_at=now,
                    prev_hash="0" * 64,
                    row_hash=uuid4().hex + uuid4().hex,
                    execution_order_id=rec.id,
                    broker_fill_id="b89a-fill-" + uuid4().hex,
                    qty=fill_qty,
                    price=Decimal("100.00"),
                    filled_at=now,
                )
            )
        session.commit()


def b89a_stop_order(
    h: Harness,
    *,
    symbol: str,
    qty: int,
    status: str = "new",
    filled_qty: int = 0,
) -> dict[str, object]:
    return {
        "id": str(uuid4()),
        "client_order_id": "b89a-stop-" + uuid4().hex,
        "symbol": symbol,
        "side": "sell",
        "type": "stop",
        "qty": str(qty),
        "filled_qty": str(filled_qty),
        "status": status,
        "time_in_force": "gtc",
        "order_class": "simple",
        "stop_price": "95.00",
        "legs": None,
        "submitted_at": h.clock.now().isoformat(),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_B89a_enter_binds_lock_timeout_refresh_arrival_playbook_fundamentals_and_filters_foreign(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import hashlib

    from sqlalchemy import select
    from sqlalchemy.orm import Session

    import backend.execution.alpaca_executor as ae
    from backend.agents.fundamentals import compute_fundamentals as orig_fund
    from backend.core.database import SecurityEvent
    from backend.data.sec_edgar import SecPayload
    from backend.execution.modes import account_lock as orig_lock

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    raw = b'{"cik":1045810}'
    payload = SecPayload(
        kind="COMPANYFACTS",
        cik="0001045810",
        fetched_at=harness.clock.now(),
        raw=raw,
        data_sha256=hashlib.sha256(raw).hexdigest(),
    )
    assert harness.source.inputs is not None
    harness.source.inputs = harness.source.inputs.model_copy(
        update={"filings": payload, "expected_cik": payload.cik}
    )

    lock_calls: list[tuple[object, object]] = []

    def spy_lock(account_id: Any, environment: Any) -> asyncio.Lock:
        lock_calls.append((account_id, environment))
        return orig_lock(account_id, environment)

    monkeypatch.setattr(ae, "account_lock", spy_lock)

    timeout_delays: list[object] = []
    orig_timeout = asyncio.timeout

    def spy_timeout(delay: Any) -> object:
        timeout_delays.append(delay)
        return orig_timeout(delay)

    monkeypatch.setattr(asyncio, "timeout", spy_timeout)

    playbook_calls: list[object] = []
    orig_playbook = built._assert_playbook

    def spy_playbook(playbook: Any) -> None:
        playbook_calls.append(playbook)
        orig_playbook(playbook)

    monkeypatch.setattr(built, "_assert_playbook", spy_playbook)

    refresh_symbols: list[object] = []
    orig_refresh = built.source.refresh

    async def spy_refresh(symbol: Any) -> object:
        refresh_symbols.append(symbol)
        return await orig_refresh(symbol)

    monkeypatch.setattr(built.source, "refresh", spy_refresh)

    fund_calls: list[tuple[object, ...]] = []

    def spy_fund(*args: Any) -> object:
        fund_calls.append(args)
        return orig_fund(*args)

    monkeypatch.setattr(ae, "compute_fundamentals", spy_fund)

    try:
        ending = await b89a_ending(built.enter(alert.proposal_id))
        assert ending[0] == "returned", ending
        assert lock_calls == [(built.modes.account_id, built.environment)]
        assert timeout_delays and all(d == 30 for d in timeout_delays)
        assert playbook_calls and all(p == alert.playbook for p in playbook_calls)
        assert refresh_symbols == ["NVDA", "NVDA"]
        assert built._arrival_quotes.get("NVDA") == harness.source.inputs.market
        assert len(fund_calls) == 1
        assert fund_calls[0][1] == payload
        assert len(fund_calls[0]) == 4 and fund_calls[0][3] == built.config.fundamentals
        with Session(harness.state.engine) as session:
            arrivals = list(
                session.scalars(select(SecurityEvent).where(SecurityEvent.kind == "ORDER_ARRIVAL"))
            )
            assert len(arrivals) == 1
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize(
    "case",
    [
        "captured_sum",
        "foreign_env",
        "foreign_role",
        "suspended",
        "pending_cancel",
        "two_stops_ok",
        "partial_fill",
        "zero_continue",
    ],
)
async def test_B89a_protection_veto_sums_captured_entries_and_stops_and_skips_zero_held(
    harness: Harness, case: str
) -> None:
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    with Session(harness.state.engine) as session:
        order = session.scalar(select(Order).where(Order.proposal_id == alert.proposal_id))
        assert order is not None
        order_id = order.id

    if case == "captured_sum":
        b89a_seed_entry_with_fill(harness, order_id=order_id, symbol="NVDA", qty=2, fill_qty=2)
        b89a_seed_entry_with_fill(harness, order_id=order_id, symbol="NVDA", qty=3, fill_qty=3)
        stop = b89a_stop_order(harness, symbol="NVDA", qty=4)
        client.orders[str(stop["client_order_id"])] = stop
    elif case == "foreign_env":
        b89a_seed_entry_with_fill(
            harness, order_id=order_id, symbol="NVDA", qty=2, environment="LIVE", fill_qty=2
        )
        client.positions = [
            {"symbol": "ZZZ", "qty": "5", "side": "long", "asset_class": "us_equity"}
        ]
    elif case == "foreign_role":
        b89a_seed_entry_with_fill(
            harness, order_id=order_id, symbol="NVDA", qty=2, role="STOP", fill_qty=2
        )
        client.positions = [
            {"symbol": "ZZZ", "qty": "5", "side": "long", "asset_class": "us_equity"}
        ]
    elif case in {"suspended", "pending_cancel"}:
        client.positions = [
            {"symbol": "AAPL", "qty": "5", "side": "long", "asset_class": "us_equity"}
        ]
        stop = b89a_stop_order(harness, symbol="AAPL", qty=5, status=case)
        client.orders[str(stop["client_order_id"])] = stop
    elif case == "two_stops_ok":
        client.positions = [
            {"symbol": "AAPL", "qty": "10", "side": "long", "asset_class": "us_equity"}
        ]
        s1 = b89a_stop_order(harness, symbol="AAPL", qty=5)
        s2 = b89a_stop_order(harness, symbol="AAPL", qty=5)
        client.orders[str(s1["client_order_id"])] = s1
        client.orders[str(s2["client_order_id"])] = s2
    elif case == "partial_fill":
        client.positions = [
            {"symbol": "AAPL", "qty": "6", "side": "long", "asset_class": "us_equity"}
        ]
        stop = b89a_stop_order(harness, symbol="AAPL", qty=5, filled_qty=2)
        client.orders[str(stop["client_order_id"])] = stop
    else:  # zero_continue: "NVDA" (0 held) sorts before "ZZZ" (5 held, no stop)
        b89a_seed_entry_with_fill(harness, order_id=order_id, symbol="NVDA", qty=2, fill_qty=0)
        client.positions = [
            {"symbol": "ZZZ", "qty": "5", "side": "long", "asset_class": "us_equity"}
        ]

    try:
        ending = await b89a_ending(built.enter(alert.proposal_id))
        if case == "two_stops_ok":
            assert ending[0] == "returned", ending
        else:
            assert ending[0] == "raised", ending
            assert type(ending[1]) is ExecutionDisabledError
            expected = (
                "Protection veto: ZZZ has held shares but no active stop"
                if case in {"foreign_env", "foreign_role"}
                else (
                    "Protection veto: NVDA held shares exceed protected shares"
                    if case == "captured_sum"
                    else (
                        "Protection veto: AAPL held shares exceed protected shares"
                        if case == "partial_fill"
                        else (
                            "Protection veto: ZZZ has held shares but no active stop"
                            if case == "zero_continue"
                            else "Protection veto: AAPL has held shares but no active stop"
                        )
                    )
                )
            )
            assert str(ending[1]) == expected
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_B89a_paused_mode_blocks_entry_with_exact_message(harness: Harness) -> None:
    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    built.modes.downgrade("PAUSE", actor="owner")
    try:
        ending = await b89a_ending(built.enter(alert.proposal_id))
        assert ending[0] == "raised", ending
        assert type(ending[1]) is ExecutionDisabledError
        assert str(ending[1]) == "Effective mode or account state blocks entries"
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("split", [False, True])
async def test_B89a_known_order_recovery_preserves_recovered_flag_and_broker_orders(
    harness: Harness, split: bool
) -> None:
    from backend.tests.test_v_execution import variant

    if split:
        variant(harness, "SPLIT_1R")
    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    try:
        first = await b89a_ending(built.enter(alert.proposal_id))
        assert first[0] == "returned", first
        second = await b89a_ending(built.enter(alert.proposal_id))
        assert second[0] == "returned", second
        sub = cast(Submission, second[1])
        assert sub.recovered_after_ambiguity is True
        if split:
            assert len(sub.broker_orders) == 2
        else:
            assert sub.broker_orders == ()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("fault", ["proposal_account", "stale_market", "future_filing"])
async def test_B89a_fresh_inputs_refusals_keep_exact_messages(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    import hashlib

    from backend.core.errors import ProviderError, ReconciliationError
    from backend.data.sec_edgar import SecPayload
    from backend.domain.models import MarketStatus

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    assert harness.source.inputs is not None
    if fault == "proposal_account":
        orig_loaded = built._loaded

        def loaded_other(proposal_id: Any, click: Any) -> object:
            order, al, prop = orig_loaded(proposal_id, click)
            return order, al, prop.model_copy(update={"account_id": "other-account"})

        monkeypatch.setattr(built, "_loaded", loaded_other)
    elif fault == "stale_market":
        harness.source.inputs = harness.source.inputs.model_copy(
            update={
                "market": harness.source.inputs.market.model_copy(
                    update={"status": MarketStatus.SUSPECT}
                )
            }
        )
    else:
        raw = b'{"cik":1045810}'
        payload = SecPayload(
            kind="COMPANYFACTS",
            cik="0001045810",
            fetched_at=harness.clock.now() + timedelta(seconds=1),
            raw=raw,
            data_sha256=hashlib.sha256(raw).hexdigest(),
        )
        harness.source.inputs = harness.source.inputs.model_copy(
            update={"filings": payload, "expected_cik": payload.cik}
        )
    try:
        ending = await b89a_ending(built.enter(alert.proposal_id))
        assert ending[0] == "raised", ending
        err = ending[1]
        if fault == "stale_market":
            assert type(err) is ExecutionDisabledError
            assert str(err) == "STALE or SUSPECT evidence blocks entry"
        elif fault == "proposal_account":
            assert isinstance(err, ProviderError)
            assert type(err.__context__) is ReconciliationError
            assert str(err.__context__) == "Fresh portfolio belongs to another account"
        else:
            assert isinstance(err, ProviderError)
            assert type(err.__context__) is DataIntegrityError
            assert str(err.__context__) == "Fresh filing issuer or timestamp differs"
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize(
    "mode", ["auto_live_quarter", "overlay_max", "overlay_zero", "overlay_over"]
)
async def test_B89a_auto_live_quarter_sizing_and_overlay_boundaries(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from backend.core.errors import ProviderError
    from backend.notifications.callbacks import FreshInputs

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    orig_loaded = built._loaded

    def loaded_twenty(proposal_id: Any, click: Any) -> object:
        order, al, prop = orig_loaded(proposal_id, click)
        return order, al, prop.model_copy(update={"qty": 20})

    if mode == "auto_live_quarter":
        monkeypatch.setattr(built, "_loaded", loaded_twenty)
        calls = 0

        async def toggle_live(proposal_id: object) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                built.settings = Settings.validated_copy(
                    harness.settings.model_copy(
                        update={
                            "execution_mode": "AUTO_LIVE",
                            "paper_trading": False,
                            "live_trading_enabled": True,
                            "live_trading_confirm": "I_ACCEPT_REAL_MONEY_RISK",
                            "live_max_order_notional": Decimal(10000),
                            "live_max_daily_orders": 5,
                            "live_max_open_positions": 3,
                            "live_max_gross_exposure_pct": Decimal(1),
                            "live_max_risk_per_trade": Decimal("0.01"),
                            "live_daily_loss_limit": Decimal("0.02"),
                        }
                    )
                )
            else:
                built.settings = harness.settings

        built.realtime_entry = toggle_live
    else:
        seen_args: list[tuple[object, object]] = []

        async def overlay(proposal: TradeProposal, inputs: FreshInputs) -> int:
            seen_args.append((proposal, inputs))
            assert isinstance(proposal, TradeProposal)
            assert isinstance(inputs, FreshInputs)
            if mode == "overlay_max":
                return proposal.qty
            if mode == "overlay_zero":
                return 0
            return proposal.qty + 1

        built.size_entry = overlay

    try:
        ending = await b89a_ending(built.enter(alert.proposal_id))
        if mode == "auto_live_quarter":
            assert ending[0] == "returned", ending
            assert cast(Submission, ending[1]).broker_order.qty == 5
        elif mode == "overlay_max":
            assert ending[0] == "returned", ending
            assert len(seen_args) == 1
        elif mode == "overlay_zero":
            assert ending[0] == "raised", ending
            assert type(ending[1]) is ExecutionDisabledError
            assert str(ending[1]) == "Reducing entry overlays produce zero shares"
        else:
            assert ending[0] == "raised", ending
            err = ending[1]
            assert isinstance(err, ProviderError)
            assert type(err.__context__) is DataIntegrityError
            assert str(err.__context__) == "XK-03/06: entry overlays must only reduce whole shares"
    finally:
        built.settings = harness.settings
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [{**AUTO, "day_trade_regime": "LEGACY_PDT"}], indirect=True)
async def test_B89a_legacy_pdt_passes_symbol_and_side_and_blocks_with_exact_message(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    import backend.execution.alpaca_executor as ae
    from backend.risk.compliance import day_trade_activity as orig_dt

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    now = harness.clock.now()
    history = (
        TradeRecord(
            trade_id=uuid4(),
            symbol="MSFT",
            side=Side.BUY,
            qty=1,
            price=Decimal("100.00"),
            ts=now - timedelta(hours=2),
            account_id="offline-paper",
        ),
        TradeRecord(
            trade_id=uuid4(),
            symbol="MSFT",
            side=Side.SELL,
            qty=1,
            price=Decimal("101.00"),
            ts=now - timedelta(hours=1, minutes=30),
            account_id="offline-paper",
        ),
        TradeRecord(
            trade_id=uuid4(),
            symbol="AAPL",
            side=Side.BUY,
            qty=1,
            price=Decimal("100.00"),
            ts=now - timedelta(hours=1),
            account_id="offline-paper",
        ),
        TradeRecord(
            trade_id=uuid4(),
            symbol="AAPL",
            side=Side.SELL,
            qty=1,
            price=Decimal("101.00"),
            ts=now - timedelta(minutes=30),
            account_id="offline-paper",
        ),
    )
    assert harness.source.inputs is not None
    harness.source.inputs = harness.source.inputs.model_copy(update={"history": history})

    seen: list[tuple[object, object]] = []

    def spy_dt(
        calendar: Any,
        account_id: Any,
        symbol: Any,
        side: Any,
        hist: Any,
        at: Any,
    ) -> object:
        seen.append((symbol, side))
        return orig_dt(calendar, account_id, symbol, side, hist, at)

    monkeypatch.setattr(ae, "day_trade_activity", spy_dt)
    try:
        ending = await b89a_ending(built.enter(alert.proposal_id))
        assert ending[0] == "raised", ending
        assert type(ending[1]) is ExecutionDisabledError
        assert str(ending[1]) == "AX-25 legacy five-session day-trade count blocks entry"
        assert seen == [("NVDA", Side.BUY)]
    finally:
        await built.close()


# ---- Block 89b: `AlpacaExecutor.enter` E06-E13 survivors (alpaca_executor.py:1350-1651) ----


def b89b_seed_pending_row(
    h: Harness,
    *,
    order_id: object,
    symbol: str = "NVDA",
    account_id: str = "offline-paper",
    environment: str = "PAPER",
    role: str = "ENTRY",
    fill_qty: int = 0,
    event_state: str | None = None,
) -> object:
    from sqlalchemy import func, select
    from sqlalchemy.orm import Session

    from backend.core.database import ExecutionFillRecord, ExecutionOrderRecord, OrderEvent

    now = h.clock.now()
    rec_id = uuid4()
    with Session(h.state.engine) as session:
        template = session.scalar(select(Order).limit(1))
        assert template is not None
        max_ord = session.scalar(select(func.max(Order.seq))) or 0
        session.add(
            Order(
                id=order_id,
                seq=int(max_ord) + 1000,
                created_at=now,
                prev_hash="0" * 64,
                row_hash=uuid4().hex + uuid4().hex,
                proposal_id=uuid4(),
                signal_id=template.signal_id,
                client_order_id="b89b-ord-" + uuid4().hex,
                account_id=account_id,
                symbol=symbol,
                side="BUY",
                intent=template.intent,
                qty=2,
                limit_price=Decimal("100.00"),
                stop_price=Decimal("95.00"),
                target_price=Decimal("110.00"),
                source=template.source,
                order_type=template.order_type,
            )
        )
        session.flush()
        max_seq = session.scalar(select(func.max(ExecutionOrderRecord.seq))) or 0
        rec = ExecutionOrderRecord(
            id=rec_id,
            seq=int(max_seq) + 1000,
            created_at=now,
            prev_hash="0" * 64,
            row_hash=uuid4().hex + uuid4().hex,
            order_id=order_id,
            parent_execution_id=None,
            client_order_id="b89b-" + uuid4().hex,
            account_id=account_id,
            environment=environment,
            symbol=symbol,
            role=role,
            side="BUY" if role == "ENTRY" else "SELL",
            order_type="LIMIT",
            qty=2,
            limit_price=Decimal("100.00"),
            stop_price=Decimal("95.00"),
            target_price=Decimal("110.00"),
            time_in_force="GTC",
            config_hash=h.settings.config_hash,
            valid_until=now + timedelta(hours=1),
        )
        session.add(rec)
        if fill_qty > 0:
            max_fill = session.scalar(select(func.max(ExecutionFillRecord.seq))) or 0
            session.add(
                ExecutionFillRecord(
                    id=uuid4(),
                    seq=int(max_fill) + 1000,
                    created_at=now,
                    prev_hash="0" * 64,
                    row_hash=uuid4().hex + uuid4().hex,
                    execution_order_id=rec_id,
                    broker_fill_id="b89b-fill-" + uuid4().hex,
                    qty=fill_qty,
                    price=Decimal("100.00"),
                    filled_at=now,
                )
            )
        if event_state is not None:
            max_ev = session.scalar(select(func.max(OrderEvent.seq))) or 0
            session.add(
                OrderEvent(
                    id=uuid4(),
                    seq=int(max_ev) + 1000,
                    created_at=now,
                    prev_hash="0" * 64,
                    row_hash=uuid4().hex + uuid4().hex,
                    order_id=order_id,
                    state=event_state,
                    reason="b89b test event",
                    broker_order_id=None,
                )
            )
        session.commit()
    return rec_id


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize(
    "case",
    [
        "foreign_account",
        "foreign_env",
        "foreign_role",
        "closed_binding",
        "held_one",
        "canceled_event",
        "pos_qty_0",
        "pos_qty_1",
        "open_order_other_sym",
    ],
)
async def test_B89b_duplicate_entry_persisted_and_portfolio_guards(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    import backend.execution.alpaca_executor as ae
    from backend.domain.models import OpenOrder, Position
    from backend.execution.models import BrokerOrder

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    assert harness.source.inputs is not None

    if case in {
        "foreign_account",
        "foreign_env",
        "foreign_role",
        "closed_binding",
        "held_one",
        "canceled_event",
    }:
        monkeypatch.setattr(built.state.ledger, "verify_chain", lambda *a, **kw: None)
        other_order_id = uuid4()
        if case == "foreign_account":
            b89b_seed_pending_row(harness, order_id=other_order_id, account_id="other-acct")
        elif case == "foreign_env":
            b89b_seed_pending_row(harness, order_id=other_order_id, environment="LIVE")
        elif case == "foreign_role":
            b89b_seed_pending_row(harness, order_id=other_order_id, role="STOP")
        elif case == "closed_binding":
            rec_id = b89b_seed_pending_row(harness, order_id=other_order_id)
            closed = BrokerOrder(
                order_id=uuid4(),
                client_order_id="b89b-closed",
                symbol="NVDA",
                side="buy",
                order_type="limit",
                order_class="bracket",
                time_in_force="gtc",
                qty=2,
                filled_qty=0,
                status="canceled",
                limit_price=Decimal("100.00"),
                stop_price=Decimal("95.00"),
                submitted_at=harness.clock.now(),
            )
            monkeypatch.setattr(ae, "bindings", lambda session: {rec_id: closed})
        elif case == "held_one":
            rec_id = b89b_seed_pending_row(
                harness, order_id=other_order_id, fill_qty=1, event_state="CANCELED"
            )
            stop = b89a_stop_order(harness, symbol="NVDA", qty=1)
            client.orders[str(stop["client_order_id"])] = stop
            closed = BrokerOrder(
                order_id=uuid4(),
                client_order_id="b89b-closed-held",
                symbol="NVDA",
                side="buy",
                order_type="limit",
                order_class="bracket",
                time_in_force="gtc",
                qty=2,
                filled_qty=1,
                status="canceled",
                limit_price=Decimal("100.00"),
                stop_price=Decimal("95.00"),
                submitted_at=harness.clock.now(),
            )
            monkeypatch.setattr(ae, "bindings", lambda session: {rec_id: closed})
        else:  # canceled_event
            b89b_seed_pending_row(harness, order_id=other_order_id, event_state="CANCELED")
    else:
        # Inject portfolio mutations right after CRO (before L1380 duplicate check).
        orig_risk = built.risk.evaluate

        def mutate_after_risk(proposal: Any, portfolio: Any, *args: Any, **kwargs: Any) -> object:
            res = orig_risk(proposal, portfolio, *args, **kwargs)
            from backend.domain.models import PortfolioSnapshot

            assert isinstance(portfolio, PortfolioSnapshot)
            if case == "pos_qty_0":
                pos = dict(portfolio.positions)
                pos["NVDA"] = Position(
                    qty=0, avg_cost=Decimal("100.00"), last_price=Decimal("100.00")
                )
                portfolio.__dict__["positions"] = pos
            elif case == "pos_qty_1":
                pos = dict(portfolio.positions)
                pos["NVDA"] = Position(
                    qty=1, avg_cost=Decimal("100.00"), last_price=Decimal("100.00")
                )
                portfolio.__dict__["positions"] = pos
            else:  # open_order_other_sym
                portfolio.__dict__["open_orders"] = (
                    OpenOrder(
                        symbol="MSFT",
                        side=Side.BUY,
                        qty=1,
                        limit_price=Decimal("100.00"),
                        stop_price=Decimal("95.00"),
                    ),
                )
            return res

        monkeypatch.setattr(built.risk, "evaluate", mutate_after_risk)

    try:
        ending = await b89a_ending(built.enter(alert.proposal_id))
        if case == "held_one":
            assert ending[0] == "raised", ending
            assert type(ending[1]) is ExecutionDisabledError
            assert (
                str(ending[1])
                == "AX-25 persisted position or pending intent blocks duplicate entry"
            )
        elif case == "pos_qty_1":
            assert ending[0] == "raised", ending
            assert type(ending[1]) is ExecutionDisabledError
            assert (
                str(ending[1]) == "AX-25 existing position or pending order blocks duplicate entry"
            )
        else:
            assert ending[0] == "returned", ending
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("case", ["missing_target", "exact_one_cent"])
async def test_B89b_bracket_stop_target_and_one_cent_boundary(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    assert harness.source.inputs is not None
    captured_market: list[object] = []
    orig_risk = built.risk.evaluate

    def capture_market(
        proposal: Any, portfolio: Any, market: Any, *args: Any, **kwargs: Any
    ) -> object:
        captured_market.append(market)
        return orig_risk(proposal, portfolio, market, *args, **kwargs)

    monkeypatch.setattr(built.risk, "evaluate", capture_market)
    orig_reqs = built._entry_requests

    def hook_reqs(proposal: TradeProposal) -> object:
        reqs = orig_reqs(proposal)
        if case == "missing_target":
            proposal.__dict__["target_price"] = None
        else:
            assert proposal.stop_price is not None
            captured_market[-1].__dict__["last_price"] = proposal.stop_price + Decimal("0.01")
        return reqs

    monkeypatch.setattr(built, "_entry_requests", hook_reqs)
    try:
        ending = await b89a_ending(built.enter(alert.proposal_id))
        if case == "missing_target":
            assert ending[0] == "raised", ending
            assert type(ending[1]) is ExecutionDisabledError
            assert str(ending[1]) == "Bracket stop lacks Alpaca's one-cent base-price distance"
        else:
            assert ending[0] == "returned", ending
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize(
    "case", ["expired_exact", "closed_window", "stale_portfolio", "exact_stale_boundary"]
)
async def test_B89b_submit_guard_expiry_window_and_freshness_boundaries(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    import backend.execution.alpaca_executor as ae
    from backend.core.errors import EntryAdmissionRevoked

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    assert harness.source.inputs is not None

    captured_prop: list[TradeProposal] = []
    captured_port: list[object] = []
    orig_risk = built.risk.evaluate

    def capture_port(proposal: Any, portfolio: Any, *args: Any, **kwargs: Any) -> object:
        captured_port.append(portfolio)
        return orig_risk(proposal, portfolio, *args, **kwargs)

    monkeypatch.setattr(built.risk, "evaluate", capture_port)

    orig_reqs = built._entry_requests

    def capture_prop(proposal: TradeProposal) -> object:
        captured_prop.append(proposal)
        return orig_reqs(proposal)

    monkeypatch.setattr(built, "_entry_requests", capture_prop)

    orig_lookup = built._lookup

    async def hook_lookup(client_order_id: str) -> object:
        res = await orig_lookup(client_order_id)
        if case == "expired_exact":
            captured_prop[-1].__dict__["expires_at"] = harness.clock.now()
        elif case == "closed_window":
            monkeypatch.setattr(ae, "entry_window", lambda *a: False)
        elif case == "stale_portfolio":
            old_as_of = harness.clock.now() - timedelta(
                seconds=built.settings.stale_quote_seconds + 1
            )
            captured_port[-1].__dict__["as_of"] = old_as_of
        else:  # exact_stale_boundary
            exact_as_of = harness.clock.now() - timedelta(
                seconds=built.settings.stale_quote_seconds
            )
            captured_port[-1].__dict__["as_of"] = exact_as_of
        return res

    monkeypatch.setattr(built, "_lookup", hook_lookup)
    try:
        ending = await b89a_ending(built.enter(alert.proposal_id))
        if case == "exact_stale_boundary":
            assert ending[0] == "returned", ending
        else:
            assert ending[0] == "raised", ending
            assert type(ending[1]) is EntryAdmissionRevoked
            assert str(ending[1]) == "Final mode, state, expiry or freshness guard blocks entry"
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("case", ["exact_500", "over_500", "dedup_custom_window"])
async def test_B89b_submit_guard_additional_blackouts_limit_and_dedup(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    from backend.core.errors import EntryAdmissionRevoked, ProviderError
    from backend.domain.models import BlackoutWindow

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    now = harness.clock.now()
    future_win = BlackoutWindow(
        start=now + timedelta(days=5),
        end=now + timedelta(days=6),
        symbol="MSFT",
        reason="future window",
    )
    refresh_calls = 0
    orig_refresh = built.source.refresh

    async def hook_refresh(symbol: str) -> object:
        nonlocal refresh_calls
        refresh_calls += 1
        res = await orig_refresh(symbol)
        if refresh_calls == 2:
            if case == "exact_500":
                built.risk.additional_blackouts = lambda: tuple(future_win for _ in range(500))
            elif case == "over_500":
                built.risk.additional_blackouts = lambda: tuple(future_win for _ in range(501))
            else:  # dedup_custom_window
                active_win = BlackoutWindow(
                    start=now - timedelta(hours=1),
                    end=now + timedelta(hours=1),
                    symbol="NVDA",
                    reason="custom active blackout",
                )
                built.risk.cro.blackout_windows = built.risk.cro.blackout_windows + (active_win,)
                built.risk.additional_blackouts = lambda: ()
        return res

    monkeypatch.setattr(built.source, "refresh", hook_refresh)
    try:
        ending = await b89a_ending(built.enter(alert.proposal_id))
        if case == "exact_500":
            assert ending[0] == "returned", ending
        elif case == "over_500":
            assert ending[0] == "raised", ending
            err = ending[1]
            assert isinstance(err, ProviderError)
            inner = err.__context__
            if isinstance(inner, ProviderError) and inner.__context__ is not None:
                inner = inner.__context__
            assert type(inner) is DataIntegrityError
            assert str(inner) == "CRO-11: bounded immutable extra windows required"
        else:
            assert ending[0] == "raised", ending
            assert type(ending[1]) is EntryAdmissionRevoked
            assert "Final full CRO blocks entry:" in str(ending[1])
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize(
    "case", ["final_cro_daily_loss", "serialized_manual", "serialized_expired"]
)
async def test_B89b_final_cro_recheck_and_serialized_guards(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    from backend.core.errors import EntryAdmissionRevoked

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)

    eval_daily_loss: list[object] = []
    checked_daily_loss: list[object] = []
    escalate_reasons: list[object] = []
    veto_calls: list[tuple[object, object]] = []

    if case == "final_cro_daily_loss":
        assert built.risk.marks is not None
        refresh_calls = 0
        orig_refresh = built.source.refresh

        async def arm_dl(symbol: str) -> object:
            nonlocal refresh_calls
            refresh_calls += 1
            res = await orig_refresh(symbol)
            if refresh_calls == 2:
                assert built.risk.marks is not None
                guard_dl_calls = 0

                def fake_dl(at: object) -> bool:
                    nonlocal guard_dl_calls
                    guard_dl_calls += 1
                    return guard_dl_calls >= 2

                monkeypatch.setattr(built.risk.marks, "daily_loss_blocked", fake_dl)
            return res

        monkeypatch.setattr(built.source, "refresh", arm_dl)

        orig_eval = built.risk.cro.evaluate

        def spy_eval(*args: Any, **kwargs: Any) -> object:
            eval_daily_loss.append(kwargs.get("daily_loss_blocked"))
            return orig_eval(*args, **kwargs)

        monkeypatch.setattr(built.risk.cro, "evaluate", spy_eval)

        orig_checked = built.risk._checked

        def spy_checked(*args: Any, **kwargs: Any) -> object:
            checked_daily_loss.append(
                args[4] if len(args) > 4 else kwargs.get("daily_loss_blocked")
            )
            return orig_checked(*args, **kwargs)

        monkeypatch.setattr(built.risk, "_checked", spy_checked)

        orig_escalate = built.state.escalate

        def spy_escalate(state: Any, reason: Any) -> object:
            escalate_reasons.append(reason)
            return orig_escalate(state, reason)

        monkeypatch.setattr(built.state, "escalate", spy_escalate)

        orig_record = built.risk.veto_sink.record

        def spy_record(rule_id: Any, proposal_id: Any) -> object:
            veto_calls.append((rule_id, proposal_id))
            return orig_record(rule_id, proposal_id)

        monkeypatch.setattr(built.risk.veto_sink, "record", spy_record)
    elif case == "serialized_manual":
        monkeypatch.setattr(built.modes, "in_session", lambda session: ("MANUAL", False))
    else:  # serialized_expired
        captured_prop: list[TradeProposal] = []
        orig_reqs = built._entry_requests

        def capture_prop(proposal: TradeProposal) -> object:
            captured_prop.append(proposal)
            return orig_reqs(proposal)

        monkeypatch.setattr(built, "_entry_requests", capture_prop)
        orig_in_session = built.modes.in_session

        def expire_in_session(session: Any) -> tuple[str, bool]:
            captured_prop[-1].__dict__["expires_at"] = harness.clock.now()
            return orig_in_session(session)

        monkeypatch.setattr(built.modes, "in_session", expire_in_session)

    try:
        ending = await b89a_ending(built.enter(alert.proposal_id))
        assert ending[0] == "raised", ending
        if case == "final_cro_daily_loss":
            assert type(ending[1]) is EntryAdmissionRevoked
            assert True in eval_daily_loss
            assert True in checked_daily_loss
            assert "Final full CRO entry recheck" in escalate_reasons
            assert len(veto_calls) == 1
            assert veto_calls[0][1] == alert.proposal_id
        else:
            assert type(ending[1]) is ExecutionDisabledError
            assert str(ending[1]) == "Serialized state or mode check blocks entry"
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("hybrid", [False, True])
async def test_B89b_approval_evidence_hold_sessions_json_mode_and_reasons(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, hybrid: bool
) -> None:
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from backend.core.config import YamlConfig
    from backend.core.database import OrderEvent, SecurityEvent
    from backend.notifications.callbacks import CallbackClick, callback_data

    values = harness.config.model_dump(mode="python")
    values["evaluation"]["max_hold_sessions"] = 10
    harness.config = YamlConfig.model_validate(values)
    harness.swarm.config = harness.config
    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)

    notice_calls: list[tuple[object, object, object]] = []
    orig_notice = built._trade_notice

    async def spy_notice(text: str, urgent: bool, order_id: Any) -> None:
        notice_calls.append((text, urgent, order_id))
        await orig_notice(text, urgent, order_id)

    monkeypatch.setattr(built, "_trade_notice", spy_notice)

    click = None
    if hybrid:
        with Session(harness.state.engine) as session:
            delivery = harness.state.ledger._latest_alert_event(session, alert.id)
            assert (
                delivery is not None
                and delivery.telegram_message_id is not None
                and delivery.telegram_chat_id is not None
            )
            msg_id = delivery.telegram_message_id
            chat_id = delivery.telegram_chat_id
        click = CallbackClick(
            user_id=harness.settings.telegram_allowed_user_ids[0],
            chat_id=chat_id,
            message_id=msg_id,
            chat_type="private",
            data=callback_data("A", alert.proposal_id, chat_id, harness.settings),
        )

    try:
        ending = await b89a_ending(built.enter(alert.proposal_id, click=click))
        assert ending[0] == "returned", ending
        sub = cast(Submission, ending[1])
        assert sub.broker_orders == ()
        with Session(harness.state.engine) as session:
            order = session.scalar(select(Order).where(Order.proposal_id == alert.proposal_id))
            assert order is not None
            ev = session.scalar(
                select(SecurityEvent).where(SecurityEvent.kind == "AUTO_ENTRY_APPROVAL")
            )
            assert ev is not None
            assert ev.detail.get("hold_sessions") == 10
            checked_at = ev.detail.get("checked_at")
            assert isinstance(checked_at, str) and checked_at.endswith("Z")
            approved = session.scalar(
                select(OrderEvent).where(
                    OrderEvent.order_id == order.id, OrderEvent.state == "APPROVED"
                )
            )
            assert approved is not None
            expected_approved = "AUTO_HYBRID_APPROVED" if hybrid else "AUTO_APPROVED"
            assert approved.reason == expected_approved
            submitted_ev = session.scalar(
                select(OrderEvent).where(
                    OrderEvent.order_id == order.id, OrderEvent.state == "SUBMITTED"
                )
            )
            assert submitted_ev is not None
            assert (
                submitted_ev.reason
                == "durable client-ID intent; broker acknowledgement not yet confirmed"
            )
            assert len(notice_calls) == 1
            text, urgent, oid = notice_calls[0]
            assert urgent is False
            assert oid == order.id
            assert isinstance(text, str) and f"Submitted {built._quantity(order.qty)} " in text
    finally:
        built.settings = harness.settings
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("case", ["split_physical_and_orders", "revoked_with_fill", "blocked_280"])
async def test_B89b_split_physical_proposal_revocation_stop_and_blocked_truncation(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    import backend.execution.alpaca_executor as ae
    from backend.core.database import ExecutionOrderRecord, SecurityEvent
    from backend.core.errors import EntryAdmissionRevoked
    from backend.tests.test_v_execution import variant

    if case == "split_physical_and_orders":
        variant(harness, "SPLIT_1R")

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    with Session(harness.state.engine) as session:
        order = session.scalar(select(Order).where(Order.proposal_id == alert.proposal_id))
        assert order is not None
        order_qty = order.qty

    eval_qtys: list[int] = []
    finalize_reasons: list[object] = []
    ensure_stop_calls: list[tuple[object, object]] = []

    if case == "split_physical_and_orders":
        orig_eval = built.risk.cro.evaluate

        def spy_eval(prop: TradeProposal, *args: Any, **kwargs: Any) -> object:
            eval_qtys.append(prop.qty)
            return orig_eval(prop, *args, **kwargs)

        monkeypatch.setattr(built.risk.cro, "evaluate", spy_eval)
    elif case == "revoked_with_fill":

        async def revoke_with_fill(
            instruction: ExecutionOrderRecord, request: object, *, guard: object
        ) -> object:
            monkeypatch.setattr(
                ae,
                "held_quantity",
                lambda session, eid: 1 if eid == instruction.id else 0,
            )
            raise EntryAdmissionRevoked("revoked for test")

        monkeypatch.setattr(built, "_submit", revoke_with_fill)
        orig_finalize = built._finalize_entry_cancellation

        async def spy_finalize(
            instruction: ExecutionOrderRecord, *, reason: str, cancel_open: bool = True
        ) -> object:
            finalize_reasons.append(reason)
            return await orig_finalize(instruction, reason=reason, cancel_open=cancel_open)

        monkeypatch.setattr(built, "_finalize_entry_cancellation", spy_finalize)

        async def spy_ensure_stop(managed: object, qty: object) -> None:
            ensure_stop_calls.append((managed, qty))

        monkeypatch.setattr(built, "_ensure_stop", spy_ensure_stop)
    else:  # blocked_280

        def fail_long() -> None:
            raise ExecutionDisabledError("x" * 300)

        monkeypatch.setattr(built, "_assert_ops", fail_long)

    try:
        ending = await b89a_ending(built.enter(alert.proposal_id))
        if case == "split_physical_and_orders":
            assert ending[0] == "returned", ending
            sub = cast(Submission, ending[1])
            assert len(sub.broker_orders) == 2
            # Final CRO rechecks use each split leg's smaller request.qty, not full proposal.qty.
            assert len(eval_qtys) >= 2
            assert all(q < order_qty for q in eval_qtys[-2:])
        elif case == "revoked_with_fill":
            assert ending[0] == "raised", ending
            assert type(ending[1]) is EntryAdmissionRevoked
            assert finalize_reasons == [
                "final guard revoked admission before physical request; no submit"
            ]
            assert len(ensure_stop_calls) == 1
            assert ensure_stop_calls[0][1] == 1
        else:
            assert ending[0] == "raised", ending
            assert type(ending[1]) is ExecutionDisabledError
            with Session(harness.state.engine) as session:
                ev = session.scalar(
                    select(SecurityEvent).where(SecurityEvent.kind == "AUTO_ENTRY_BLOCKED")
                )
                assert ev is not None
                reason = ev.detail.get("reason")
                assert isinstance(reason, str) and len(reason) == 280
    finally:
        await built.close()


# ---- Block 90b: `AlpacaExecutor.enter` mutants 8 and 132 ----


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_B90b_enter_protection_veto_passes_live_session_to_protection_repairs(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.orm import Session

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    seen_sessions: list[object] = []
    orig_repairs = built._protection_repairs

    def spy_repairs(session: Any = None) -> Any:
        seen_sessions.append(session)
        return orig_repairs(session)

    monkeypatch.setattr(built, "_protection_repairs", spy_repairs)
    try:
        ending = await b89a_ending(built.enter(alert.proposal_id))
        assert ending[0] == "returned", ending
        assert len(seen_sessions) >= 3
        assert all(isinstance(s, Session) for s in seen_sessions)
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_B90b_enter_known_order_recovery_orders_existing_entries_by_seq(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from backend.core.database import ExecutionOrderRecord

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    with Session(harness.state.engine) as session:
        order = session.scalar(select(Order).where(Order.proposal_id == alert.proposal_id))
        assert order is not None
        order_id = order.id

    now = harness.clock.now()
    # Insert higher seq FIRST (lower SQLite rowid) and lower seq SECOND (higher rowid).
    with Session(harness.state.engine) as session:
        for seq_val, cid in ((2000, "b90b-leg-high-seq"), (1000, "b90b-leg-low-seq")):
            session.add(
                ExecutionOrderRecord(
                    id=uuid4(),
                    seq=seq_val,
                    created_at=now,
                    prev_hash="0" * 64,
                    row_hash=uuid4().hex + uuid4().hex,
                    order_id=order_id,
                    parent_execution_id=None,
                    client_order_id=cid,
                    account_id="offline-paper",
                    environment="PAPER",
                    symbol="NVDA",
                    role="ENTRY",
                    side="BUY",
                    order_type="LIMIT",
                    qty=1,
                    limit_price=Decimal("100.00"),
                    stop_price=Decimal("95.00"),
                    target_price=Decimal("110.00"),
                    time_in_force="GTC",
                    config_hash=harness.settings.config_hash,
                    valid_until=now + timedelta(hours=1),
                )
            )
            client.orders[cid] = {
                "id": str(uuid4()),
                "client_order_id": cid,
                "symbol": "NVDA",
                "side": "buy",
                "type": "limit",
                "qty": "1",
                "filled_qty": "0",
                "status": "new",
                "time_in_force": "gtc",
                "order_class": "bracket",
                "limit_price": "100.00",
                "stop_price": "95.00",
                "legs": None,
                "submitted_at": now.isoformat(),
            }
        session.commit()

    monkeypatch.setattr(built.state.ledger, "verify_chain", lambda *a, **kw: None)
    monkeypatch.setattr(built, "_observe", lambda *a, **kw: None)
    try:
        ending = await b89a_ending(built.enter(alert.proposal_id))
        assert ending[0] == "returned", ending
        sub = cast(Submission, ending[1])
        assert sub.broker_order.client_order_id == "b90b-leg-low-seq"
        assert [bo.client_order_id for bo in sub.broker_orders] == [
            "b90b-leg-low-seq",
            "b90b-leg-high-seq",
        ]
    finally:
        await built.close()


def test_B99_live_ceiling_total_open_risk_multiplies_by_proposal_quantity(
    harness: Harness,
) -> None:
    # Three shares risk (100 - 99) x 3 = 3; the total open-risk cap is 0.0002 x 10000 = 2.
    settings, _, portfolio = b44_inputs(harness, live_max_open_risk=Decimal("0.0002"))
    proposal = make_proposal(
        qty=3, stop_price=Decimal(99), target_price=Decimal(103), account_id="offline-paper"
    )
    assert b44_reasons(settings, proposal, portfolio, 0) == ("AX-42: live total open-risk ceiling",)
    two = make_proposal(
        qty=2, stop_price=Decimal(99), target_price=Decimal(103), account_id="offline-paper"
    )
    assert b44_reasons(settings, two, portfolio, 0) == ()


def test_B99_live_ceiling_gross_exposure_adds_positions_and_pending_buys(
    harness: Harness,
) -> None:
    from backend.domain.models import OpenOrder

    # Held 50 + pending BUY 20 + new entry 100 = 170, above the 150 gross cap.
    settings, proposal, portfolio = b44_inputs(
        harness, live_max_gross_exposure_pct=Decimal("0.015")
    )
    pending = (OpenOrder(symbol="MSFT", side=Side.BUY, qty=1, limit_price=Decimal(20)),)
    held = {"NVDA": Position(qty=1, avg_cost=Decimal(50), last_price=Decimal(50))}
    only_pending = portfolio.model_copy(update={"open_orders": pending})
    assert b44_reasons(settings, proposal, only_pending, 0) == ()
    combined = portfolio.model_copy(update={"positions": held, "open_orders": pending})
    assert b44_reasons(settings, proposal, combined, 0) == ("AX-42: live gross-exposure ceiling",)
