"""AX-03/21/22/28/30: real protocol wiring with fake broker and Telegram I/O."""

import asyncio
import copy
import re
import ssl
from collections.abc import Awaitable
from datetime import timedelta
from decimal import Decimal
from typing import Any, TypeVar, cast
from uuid import uuid4

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from backend.core.clock import FrozenClock
from backend.core.database import ApprovalEvent, AutoJobRun, ExecutionFillRecord, TradeTicket
from backend.core.errors import (
    ConfigurationError,
    DataIntegrityError,
    ExecutionDisabledError,
    ProviderError,
    ReconciliationError,
)
from backend.core.system_state import SystemState
from backend.domain.models import MarketStatus
from backend.execution.alpaca_executor import ExactTakeProfit, ManagedTradingStream
from backend.execution.jobs import AutoJobs
from backend.execution.models import Submission
from backend.execution.modes import ModeStore
from backend.net.egress import EgressPolicy, build_allowlist
from backend.notifications.callbacks import CallbackClick
from backend.tests import test_swarm_and_callbacks
from backend.tests.test_auto_execution import (
    AUTO,
    FakeTradingClient,
    executor,
    fill_entry,
    journal_existing_partial_repair,
)
from backend.tests.test_swarm_and_callbacks import (
    Harness,
    click,
    deliver,
)
from backend.tests.test_swarm_and_callbacks import (
    proposal as proposal_of,
)


class _HarnessBuiltInTest:
    """AX-15: build the research harness on first use, inside the test call.

    A broken harness build then fails the test body with an explicit assertion
    naming the exact exception type and message, instead of a fixture setup error.
    """

    def __init__(self, engine: Engine, request: pytest.FixtureRequest) -> None:
        self._engine = engine
        self._request = request
        self._built: Harness | None = None

    def _get(self) -> Harness:
        if self._built is None:
            built: Harness | None = None
            error: Exception | None = None
            try:
                build_harness = vars(test_swarm_and_callbacks.make_research_harness)["__wrapped__"]
                built = build_harness(self._engine, self._request)
            except Exception as caught:
                error = caught
            assert error is None, f"research harness build raised {type(error).__name__}: {error}"
            assert isinstance(built, Harness)
            self._built = built
        return self._built

    @property
    def settings(self) -> Any:
        return self._get().settings

    @settings.setter
    def settings(self, value: Any) -> None:
        self._get().settings = value

    @property
    def config(self) -> Any:
        return self._get().config

    @config.setter
    def config(self, value: Any) -> None:
        self._get().config = value

    @property
    def clock(self) -> Any:
        return self._get().clock

    @clock.setter
    def clock(self, value: Any) -> None:
        self._get().clock = value

    @property
    def state(self) -> Any:
        return self._get().state

    @state.setter
    def state(self, value: Any) -> None:
        self._get().state = value

    @property
    def swarm(self) -> Any:
        return self._get().swarm

    @swarm.setter
    def swarm(self, value: Any) -> None:
        self._get().swarm = value

    @property
    def request(self) -> Any:
        return self._get().request

    @request.setter
    def request(self, value: Any) -> None:
        self._get().request = value

    @property
    def source(self) -> Any:
        return self._get().source

    @source.setter
    def source(self, value: Any) -> None:
        self._get().source = value

    @property
    def news(self) -> Any:
        return self._get().news

    @news.setter
    def news(self, value: Any) -> None:
        self._get().news = value

    @property
    def gate(self) -> Any:
        return self._get().gate

    @gate.setter
    def gate(self, value: Any) -> None:
        self._get().gate = value


@pytest.fixture(name="harness")
def harness(engine: Engine, request: pytest.FixtureRequest) -> _HarnessBuiltInTest:
    """AX-15: defer the research harness build to the test body."""
    return _HarnessBuiltInTest(engine, request)


@pytest.mark.parametrize(
    "status", [None, "new", "held", "suspended", "pending_cancel", "canceled", "filled"]
)
def test_EX_05_durable_repair_guard_requires_live_broker_confirmation(
    clock: FrozenClock, status: str | None
) -> None:
    from backend.execution.alpaca_executor import _require_active_durable_repair, parse_order

    broker = (
        None
        if status is None
        else parse_order(
            {
                "id": str(uuid4()),
                "client_order_id": "offline-durable-stop",
                "symbol": "NVDA",
                "side": "sell",
                "type": "stop",
                "order_class": "simple",
                "time_in_force": "gtc",
                "qty": "1",
                "filled_qty": "1" if status == "filled" else "0",
                "status": status,
                "stop_price": "99.12",
                "limit_price": None,
                "submitted_at": clock.now().isoformat(),
                "legs": None,
            }
        )
    )
    if status == "new":
        _require_active_durable_repair(broker)
    else:
        with pytest.raises(ReconciliationError) as refused:
            _require_active_durable_repair(broker)
        assert type(refused.value) is ReconciliationError
        assert str(refused.value) == "EX-05: durable repair cannot be repeated"


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_28_generated_child_update_is_bound_from_fresh_parent_before_reconciliation(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typing import Any

    from backend.core.database import ExecutionOrderRecord

    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    original_submit = client._submit_paper

    def incomplete_response(request: Any) -> dict[str, Any]:
        raw = original_submit(request)
        return {**raw, "legs": None}

    monkeypatch.setattr(client, "_submit_paper", incomplete_response)
    built = executor(harness, client)
    stream = None
    captured: list[str] = []

    async def capture() -> None:
        captured.append("canonical activities")

    try:
        await built.enter(alert.proposal_id)
        assert len(built._instructions()) == 1
        parent = next(iter(client.orders.values()))
        child = next(row for row in parent["legs"] if row["type"] == "stop")
        stream = ManagedTradingStream(
            built, EgressPolicy(build_allowlist(mode="AUTO_PAPER"), harness.state.ledger), capture
        )
        message = {"stream": "trade_updates", "data": {"event": "new", "order": child}}
        await stream._update(message)
        await stream._update(message)
        assert captured == ["canonical activities", "canonical activities"]
        with Session(harness.state.engine) as session:
            assert len(tuple(session.scalars(select(ExecutionOrderRecord)))) == 3
        assert len(client.posts) == 1
        assert parent["status"] == "new" and all(row["status"] == "held" for row in parent["legs"])
        assert harness.state.current() == SystemState.RUNNING
        harness.state.ledger.verify_chain()
    finally:
        if stream is not None:
            await stream.aclose()
        await built.close()


@pytest.mark.parametrize(
    "known_order,confirmed_absence", [(False, False), (False, True), (True, False)]
)
def test_AX_27_unknown_sell_guard_retains_exact_integrity_failure(
    clock: FrozenClock, known_order: bool, confirmed_absence: bool
) -> None:
    from uuid import uuid4

    from backend.core.errors import ReconciliationError
    from backend.execution.alpaca_executor import _require_known_sell_outcome, parse_order

    broker = (
        parse_order(
            {
                "id": str(uuid4()),
                "client_order_id": "offline-known-stop",
                "symbol": "NVDA",
                "side": "sell",
                "type": "stop",
                "order_class": "simple",
                "time_in_force": "gtc",
                "qty": "1",
                "filled_qty": "0",
                "status": "new",
                "stop_price": "99.12",
                "limit_price": None,
                "submitted_at": clock.now().isoformat(),
                "legs": None,
            }
        )
        if known_order
        else None
    )
    if not known_order and not confirmed_absence:
        with pytest.raises(ReconciliationError) as refused:
            _require_known_sell_outcome(broker, confirmed_absence)
        assert type(refused.value) is ReconciliationError
        assert (
            str(refused.value)
            == "An unknown sell outcome prevents a conflicting stop or replacement"
        )
    else:
        _require_known_sell_outcome(broker, confirmed_absence)


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_EX_05_unfilled_sibling_cannot_arm_a_trailing_stop(harness: Harness) -> None:
    from backend.core.database import ExecutionOrderRecord
    from backend.tests.test_v_execution import variant

    variant(harness, "SPLIT_1R_TRAIL")
    alert = await deliver(harness)
    client = FakeTradingClient(harness)
    built = executor(harness, client)

    async def unreachable_observation(*args: object) -> object:
        raise AssertionError("Unfilled shares have no completed held observation")

    built.held_exit_observation = unreachable_observation  # type: ignore[assignment]
    await built.enter(alert.proposal_id)
    with Session(harness.state.engine) as session:
        entries = tuple(
            session.scalars(
                select(ExecutionOrderRecord)
                .where(ExecutionOrderRecord.role == "ENTRY")
                .order_by(ExecutionOrderRecord.seq)
            )
        )
    assert len(entries) == 2
    assert built._split_profit_taken(entries[1]) is False
    assert len(client.posts) == 2
    await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_EX_05_manual_trailing_suggestion_is_single_and_never_submits(
    harness: Harness,
) -> None:
    from backend.core.database import SecurityEvent
    from backend.execution.exit_variants import StopRaiseApproval
    from backend.tests.test_v_stop_raises import entered, target_filled

    built, client, entry = await entered(harness)
    assert entry.stop_price is not None
    await target_filled(harness, built, client)
    built.modes.downgrade("MANUAL", actor="offline owner")
    await built.monitor()
    await built.monitor()
    with Session(harness.state.engine) as session:
        rows = tuple(
            session.scalars(
                select(SecurityEvent).where(SecurityEvent.kind == "STOP_RAISE_SUGGESTED")
            )
        )
        assert len(rows) == 1
        suggested = StopRaiseApproval.recorded(rows[0].detail)
        assert suggested.entry_id == entry.id and suggested.qty == entry.qty
        assert suggested.old_stop == entry.stop_price
        assert suggested.new_stop == entry.stop_price + Decimal(4)
        assert (
            tuple(
                session.scalars(
                    select(SecurityEvent).where(
                        SecurityEvent.kind.in_(("STOP_RAISE_APPROVAL", "STOP_MOVED"))
                    )
                )
            )
            == ()
        )
    assert len(client.posts) == 2
    assert built.modes.effective == "MANUAL"
    harness.state.ledger.verify_chain()
    await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("fault", ["host", "ledger", "sdk_endpoint"])
async def test_AX_28_stream_refuses_cross_account_or_unbound_paper_transport(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    from types import SimpleNamespace
    from typing import Any, cast

    from alpaca.trading.stream import TradingStream

    client = FakeTradingClient(harness)
    built = executor(harness, client)
    policy = EgressPolicy(build_allowlist(mode="AUTO_PAPER"), harness.state.ledger)
    if fault == "host":
        policy = EgressPolicy(frozenset({"data.alpaca.markets"}), harness.state.ledger)
    elif fault == "ledger":
        policy = EgressPolicy(policy.hosts, cast(Any, SimpleNamespace(engine=object())))
    else:
        original = TradingStream.__init__

        def changed_endpoint(self: TradingStream, **kwargs: Any) -> None:
            assert kwargs["paper"] is True and kwargs["raw_data"] is True
            original(self, **kwargs)
            self._endpoint = "wss://unbound.invalid/stream"

        monkeypatch.setattr(TradingStream, "__init__", changed_endpoint)

    async def capture() -> None:
        raise AssertionError("Unbound stream cannot capture account activity")

    with pytest.raises(ConfigurationError) as caught:
        ManagedTradingStream(built, policy, capture)
    assert type(caught.value) is ConfigurationError
    assert str(caught.value) == (
        "Trade stream endpoint differs from its bound account"
        if fault == "sdk_endpoint"
        else "Trade stream account or egress policy differs"
    )
    assert client.posts == [] and client.lookups == []
    await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("fault", ["start_cancel", "consume_cancel", "clean_stop"])
async def test_AX_28_stream_cancellation_and_requested_stop_never_reconnect(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    calls: list[str] = []

    async def capture() -> None:
        raise AssertionError("No update was received")

    stream = ManagedTradingStream(
        built, EgressPolicy(build_allowlist(mode="AUTO_PAPER"), harness.state.ledger), capture
    )

    async def connect() -> None:
        calls.append("connect")
        if fault == "start_cancel":
            raise asyncio.CancelledError("Paper stream task canceled")

    async def consume() -> None:
        calls.append("consume")
        if fault == "consume_cancel":
            raise asyncio.CancelledError("Paper stream task canceled")
        stream._should_run = False

    monkeypatch.setattr(stream, "_start_ws", connect)
    monkeypatch.setattr(stream, "_consume", consume)
    if fault == "clean_stop":
        await stream._run_forever()
    else:
        with pytest.raises(asyncio.CancelledError) as caught:
            await stream._run_forever()
        assert type(caught.value) is asyncio.CancelledError
        assert str(caught.value) == "Paper stream task canceled"
    assert calls == (["connect"] if fault == "start_cancel" else ["connect", "consume"])
    assert harness.state.current() == SystemState.RUNNING
    assert client.posts == [] and client.lookups == []
    await stream.aclose()
    await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("failure", ["authentication", "disconnect"])
async def test_AX_28_retry_budget_is_finite_and_audited(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """A broken paper feed must yield to REST protection after three attempts."""
    from backend.core.database import SecurityEvent

    h = harness
    client = FakeTradingClient(h)
    built = executor(h, client)
    attempts: list[str] = []
    delays: list[float] = []
    notices: list[tuple[str, bool]] = []

    async def capture() -> object:
        raise AssertionError("An unauthenticated feed cannot publish fills")

    async def notice(text: str, urgent: bool) -> None:
        notices.append((text, urgent))

    built.notify = notice
    stream = ManagedTradingStream(
        built, EgressPolicy(build_allowlist(mode="AUTO_PAPER"), h.state.ledger), capture
    )

    async def connect() -> None:
        attempts.append("connect")
        if len(attempts) > 3:
            # A fake broker refuses further work; never let a planted retry loop hang.
            raise asyncio.CancelledError("Paper fake exhausted its three-connection budget")
        if failure == "authentication":
            raise ProviderError("Paper authentication refused")

    async def consume() -> None:
        return None

    async def delay(seconds: float) -> None:
        delays.append(seconds)

    monkeypatch.setattr(stream, "_start_ws", connect)
    monkeypatch.setattr(stream, "_consume", consume)
    monkeypatch.setattr(asyncio, "sleep", delay)
    await stream.start()
    assert stream._runner is not None
    await stream._runner
    with pytest.raises(ConfigurationError) as caught:
        await stream.start()
    assert type(caught.value) is ConfigurationError
    assert str(caught.value) == "A trade stream cannot be started twice"
    assert attempts == ["connect", "connect", "connect"]
    assert delays == [1, 2]
    with Session(h.state.engine) as session:
        failures = tuple(
            session.scalars(
                select(SecurityEvent)
                .where(SecurityEvent.kind == "TRADE_STREAM_FAILED")
                .order_by(SecurityEvent.seq)
            )
        )
    assert [row.detail for row in failures] == [
        {
            "account_id": "offline-paper",
            "environment": "PAPER",
            "error_type": "ProviderError",
            "attempt": n,
        }
        for n in (1, 2, 3)
    ]
    assert h.state.current() == SystemState.HALTED
    assert notices == [
        ("PAPER · HALTED: trade stream unavailable; REST stop monitoring continues.", True)
    ]
    assert client.posts == []
    await stream.aclose()
    await built.close()
    h.state.ledger.verify_chain()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize(
    "findings,message",
    [
        (None, "EX-06: live paper-raise and OCO/OTO integration evidence unavailable"),
        ([], "EX-06: typed paper-raise evidence is UNVERIFIED"),
        (("",), "EX-06: typed paper-raise evidence is UNVERIFIED"),
        (("x" * 501,), "EX-06: typed paper-raise evidence is UNVERIFIED"),
        (("missing",) * 51, "EX-06: typed paper-raise evidence is UNVERIFIED"),
        (
            ("OCO unproved", "29 paper raises"),
            "EX-06: live stop raises locked: OCO unproved; 29 paper raises",
        ),
    ],
)
async def test_EX_06_live_raise_refusal_keeps_exact_audit_reason(
    harness: Harness, findings: object, message: str
) -> None:
    from typing import Any, cast

    client = FakeTradingClient(harness)
    built = executor(harness, client)
    if findings is not None:
        built.stop_raise_readiness = cast(Any, lambda: findings)
    with pytest.raises(ExecutionDisabledError) as caught:
        built._assert_live_raises()
    assert type(caught.value) is ExecutionDisabledError
    assert str(caught.value) == message
    assert client.posts == [] and client.lookups == []
    assert built.environment == "PAPER"
    await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_EX_06_empty_verified_raise_findings_allow_only_the_guard(harness: Harness) -> None:
    client = FakeTradingClient(harness)
    built = executor(harness, client)
    built.stop_raise_readiness = lambda: ()
    built._assert_live_raises()
    assert built.environment == "PAPER" and client.posts == []
    await built.close()


@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize(
    "fault", [None, "manual", "endpoint_type", "session_type", "missing_retry"]
)
def test_AX_15_paper_transport_binding_is_atomic_and_closes_old_session(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, fault: str | None
) -> None:
    from types import SimpleNamespace
    from typing import Any, cast

    from alpaca.trading.client import TradingClient

    from backend.execution.alpaca_executor import configure_execution_client

    h = harness
    closed: list[bool] = []
    session = TradingClient(
        api_key="TEST_ONLY_PAPER_ID", secret_key="TEST_ONLY_PAPER_SECRET", paper=True, raw_data=True
    )._session
    monkeypatch.setattr(session, "close", lambda: closed.append(True))
    client = SimpleNamespace(
        _base_url="https://paper-api.alpaca.markets",
        _session=session,
        _retry=10,
        _use_raw_data=False,
    )
    settings = h.settings
    if fault == "manual":
        settings = settings.model_copy(update={"execution_mode": "MANUAL"})
    elif fault == "endpoint_type":
        client._base_url = None
    elif fault == "session_type":
        client._session = object()
    elif fault == "missing_retry":
        del client._retry
    policy = EgressPolicy(build_allowlist(mode="AUTO_PAPER"), h.state.ledger)
    if fault:
        expected = (
            "MANUAL cannot acquire an order transport"
            if fault == "manual"
            else "Pinned Alpaca SDK transport contract changed"
        )
        with pytest.raises(ConfigurationError) as caught:
            configure_execution_client(
                cast(Any, client), settings, policy, before_request=lambda: None
            )
        assert str(caught.value) == expected
        assert type(caught.value) is ConfigurationError
        assert closed == []
    else:
        configure_execution_client(cast(Any, client), settings, policy, before_request=lambda: None)
        assert closed == [True]
        assert client._session is not session
        assert client._retry == 0 and client._use_raw_data is True
        assert client._session.trust_env is False
        client._session.close()


@pytest.mark.parametrize("harness", [AUTO], indirect=True)
def test_AX_15_factory_closes_paper_session_when_endpoint_binding_fails(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    import backend.execution.alpaca_executor as implementation

    closed: list[bool] = []
    client = SimpleNamespace(
        _base_url=None, _session=SimpleNamespace(close=lambda: closed.append(True)), _retry=0
    )

    def paper_client(**kwargs: object) -> object:
        assert kwargs["paper"] is True and kwargs["raw_data"] is True
        return client

    monkeypatch.setattr(implementation, "TradingClient", paper_client)
    with pytest.raises(ConfigurationError) as caught:
        implementation.make_execution_client(
            harness.settings,
            EgressPolicy(build_allowlist(mode="AUTO_PAPER"), harness.state.ledger),
            before_request=lambda: None,
        )
    assert type(caught.value) is ConfigurationError
    assert str(caught.value) == "Pinned Alpaca SDK transport contract changed"
    assert closed == [True]


@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("manual", [False, True])
def test_AX_15_client_factory_never_constructs_manual_or_nonpaper_transport(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, manual: bool
) -> None:
    from typing import Any

    from alpaca.trading.client import TradingClient

    import backend.execution.alpaca_executor as implementation

    calls: list[dict[str, Any]] = []
    original = TradingClient

    def paper_client(**kwargs: Any) -> TradingClient:
        assert kwargs == {
            "api_key": "TEST_ONLY_PAPER_ID",
            "secret_key": "TEST_ONLY_PAPER_SECRET",
            "paper": True,
            "raw_data": True,
        }
        calls.append(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(implementation, "TradingClient", paper_client)
    settings = (
        harness.settings.model_copy(update={"execution_mode": "MANUAL"})
        if manual
        else harness.settings
    )
    policy = EgressPolicy(build_allowlist(mode="AUTO_PAPER"), harness.state.ledger)
    if manual:
        with pytest.raises(ConfigurationError) as caught:
            implementation.make_execution_client(settings, policy, before_request=lambda: None)
        assert str(caught.value) == "MANUAL cannot create an execution client"
        assert type(caught.value) is ConfigurationError
        assert calls == []
    else:
        client = implementation.make_execution_client(settings, policy, before_request=lambda: None)
        assert len(calls) == 1
        assert (
            getattr(client._base_url, "value", client._base_url)
            == "https://paper-api.alpaca.markets"
        )
        assert client._retry == 0 and client._use_raw_data is True
        client._session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize(
    "fault",
    [
        None,
        "same_root",
        "manual",
        "status",
        "currency",
        "id",
        "trading_blocked",
        "account_blocked",
        "trade_suspended_by_user",
        "oto_status",
        "oco_status",
        "stop_status",
        "changed_child",
        "wrong_root",
    ],
)
async def test_EX_06_paper_cancel_inspection_uses_only_fresh_bound_gets(
    harness: Harness, fault: str | None
) -> None:
    from typing import Any
    from uuid import UUID

    from backend.core.errors import DataIntegrityError
    from backend.execution.alpaca_executor import inspect_paper_cancel_semantics

    h = harness
    root_ids = (UUID(int=710), UUID(int=720))
    stop_ids = (UUID(int=711), UUID(int=721))
    records: dict[UUID, dict[str, Any]] = {}
    reads: list[tuple[UUID, object]] = []
    for root_id, stop_id, side, kind in zip(
        root_ids, stop_ids, ("buy", "sell"), ("oto", "oco"), strict=True
    ):
        stop = {
            "id": str(stop_id),
            "client_order_id": "paper-stop-" + str(stop_id),
            "symbol": "NVDA",
            "side": "sell",
            "type": "stop",
            "order_class": "simple",
            "qty": "1",
            "filled_qty": "0",
            "status": "canceled",
            "time_in_force": "gtc",
            "stop_price": "90.00",
            "submitted_at": h.clock.now().isoformat(),
            "legs": None,
        }
        records[stop_id] = stop
        records[root_id] = {
            **stop,
            "id": str(root_id),
            "client_order_id": "paper-root-" + str(root_id),
            "side": side,
            "type": "limit",
            "order_class": kind,
            "limit_price": "100.00",
            "stop_price": None,
            "legs": [dict(stop)],
        }
    account = FakeTradingClient(h).get_account()
    if fault in {
        "status",
        "currency",
        "id",
        "trading_blocked",
        "account_blocked",
        "trade_suspended_by_user",
    }:
        account[fault] = {"status": "INACTIVE", "currency": "CAD", "id": 1}.get(fault, True)
    elif fault == "oto_status":
        records[root_ids[0]]["status"] = "new"
    elif fault == "oco_status":
        records[root_ids[1]]["status"] = "new"
    elif fault == "stop_status":
        records[stop_ids[0]]["status"] = "new"
        records[root_ids[0]]["legs"][0]["status"] = "new"
    elif fault == "changed_child":
        records[stop_ids[0]]["stop_price"] = "91.00"
    elif fault == "wrong_root":
        records[root_ids[0]]["id"] = str(uuid4())

    class PaperReader:
        async def run(self, operation: Any) -> Any:
            return operation()

    class PaperBroker:
        _base_url = "https://paper-api.alpaca.markets"

        def get_account(self) -> dict[str, Any]:
            return account

        def get_order_by_id(self, identity: UUID, filter: object = None) -> object:
            reads.append((identity, filter))
            return records[identity]

    settings = (
        h.settings.model_copy(update={"execution_mode": "MANUAL"})
        if fault == "manual"
        else h.settings
    )
    second = root_ids[0] if fault == "same_root" else root_ids[1]
    if fault:
        error_type: type[Exception]
        if fault in {"manual", "same_root"}:
            error_type, message = (
                ExecutionDisabledError,
                "EX-06: two distinct explicit AUTO_PAPER roots required",
            )
        elif fault in {
            "status",
            "currency",
            "id",
            "trading_blocked",
            "account_blocked",
            "trade_suspended_by_user",
        }:
            error_type, message = (
                ReconciliationError,
                "EX-06: bound active USD paper account unavailable",
            )
        elif fault == "wrong_root":
            error_type, message = (
                DataIntegrityError,
                "EX-06: root must expose its one actual stop leg",
            )
        elif fault in {"stop_status", "changed_child"}:
            error_type, message = (
                DataIntegrityError,
                "EX-06: fresh generated stop cancellation differs",
            )
        else:
            error_type, message = (
                DataIntegrityError,
                "EX-06: OTO stop and OCO siblings not proved canceled",
            )
        with pytest.raises(error_type) as caught:
            await inspect_paper_cancel_semantics(
                settings, PaperReader(), PaperBroker(), root_ids[0], second
            )
        assert str(caught.value) == message
        assert type(caught.value) is error_type
    else:
        oto, oco = await inspect_paper_cancel_semantics(
            settings, PaperReader(), PaperBroker(), *root_ids
        )
        assert (oto.order_id, oco.order_id) == root_ids
        assert (oto.legs[0].order_id, oco.legs[0].order_id) == stop_ids
        assert [identity for identity, _ in reads] == [
            root_ids[0],
            stop_ids[0],
            root_ids[1],
            stop_ids[1],
        ]
        assert [getattr(options, "nested", None) for _, options in reads] == [
            True,
            None,
            True,
            None,
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_21_parallel_veto_during_refresh_preserves_the_human_decision(
    harness: Harness,
) -> None:
    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    h.gate.bind_auto(built, built.modes)

    def veto() -> None:
        h.state.ledger.append(
            ApprovalEvent, alert_id=alert.id, action="USER_VETOED", telegram_user_id=123, reasons=[]
        )
        h.source.inputs = h.source.inputs.model_copy(
            update={
                "market": h.source.inputs.market.model_copy(update={"status": MarketStatus.SUSPECT})
            }
        )

    h.source.hook = veto

    async def ack(text: str) -> None:
        assert text == "Re-checking…"

    result = await h.gate.handle(click(h, "A"), acknowledge=ack)
    assert result.status == "FAILED" and h.state.ledger.current_alert_status(alert.id) == "REJECTED"
    assert not client.posts
    assert h.state.current() == SystemState.RUNNING
    h.state.ledger.verify_chain()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_21_missing_lifecycle_on_refusal_is_a_durable_fault(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from uuid import UUID

    from sqlalchemy.orm import Session

    h = harness
    await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    h.gate.bind_auto(built, built.modes)

    def missing(session: Session, alert_id: UUID) -> None:
        return None

    async def refused(proposal_id: UUID, *, click: CallbackClick | None = None) -> Submission:
        monkeypatch.setattr(h.state.ledger, "_latest_alert_event", missing)
        raise ExecutionDisabledError("Synthetic missing lifecycle at refusal boundary")

    monkeypatch.setattr(built, "enter", refused)

    async def ack(text: str) -> None:
        assert text == "Re-checking…"

    result = await h.gate.handle(click(h, "A"), acknowledge=ack)
    assert result.status == "FAILED" and h.state.current() == SystemState.HALTED
    assert not client.posts


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [{**AUTO, "auto_min_score": Decimal("10")}], indirect=True)
@pytest.mark.parametrize("failure", ["fresh_veto", "broker_rejection"])
async def test_AX_21_refused_hybrid_click_is_consumed_without_retry(
    harness: Harness, failure: str
) -> None:
    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    h.gate.bind_auto(built, built.modes)
    if failure == "fresh_veto":
        built.modes.downgrade("PAUSE", actor="offline owner")
    else:
        client.failure = "reject"

    async def ack(text: str) -> None:
        assert text == "Re-checking…"

    result = await h.gate.handle(click(h, "A"), acknowledge=ack)
    assert result.status == "FAILED"
    assert h.state.ledger.current_alert_status(alert.id) == (
        "REVALIDATION_FAILED" if failure == "fresh_veto" else "AUTO_APPROVED"
    )
    duplicate = await h.gate.handle(click(h, "A"), acknowledge=ack)
    assert duplicate.status == "HANDLED"
    assert len(client.posts) == (0 if failure == "fresh_veto" else 1)
    with Session(h.state.engine) as session:
        approvals = tuple(session.scalars(select(ApprovalEvent)))
        assert len(approvals) == (1 if failure == "fresh_veto" else 0)
        assert session.scalar(select(TradeTicket)) is None
    assert h.state.current() == SystemState.RUNNING
    h.state.ledger.verify_chain()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [{**AUTO, "telegram_mask_amounts": True}], indirect=True)
async def test_SEC_53_hybrid_acknowledgement_masks_share_count(harness: Harness) -> None:
    h = harness
    await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    h.gate.bind_auto(built, built.modes)

    async def ack(text: str) -> None:
        assert text == "Re-checking…"

    result = await h.gate.handle(click(h, "A"), acknowledge=ack)
    assert result.status == "AUTO_SUBMITTED" and result.text is not None
    assert "Submitted ••• NVDA BUY LIMIT" in result.text
    assert f"Submitted {h.request.candidate.qty} " not in result.text
    assert len(client.posts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize(
    "binding", ["missing_modes", "missing_executor", "rebound", "wrong_policy"]
)
async def test_AX_11_invalid_approval_binding_never_places_order(
    harness: Harness, binding: str
) -> None:
    h = harness
    await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    if binding == "wrong_policy":
        changed = h.settings.model_copy(update={"auto_min_score": Decimal("10")})
        with pytest.raises(ConfigurationError, match="binding differs"):
            h.gate.bind_auto(built, ModeStore(changed, h.state, "offline-paper"))
    elif binding == "rebound":
        h.gate.bind_auto(built, built.modes)
        with pytest.raises(ConfigurationError, match="binding differs"):
            h.gate.bind_auto(built, built.modes)
    else:
        if binding == "missing_executor":
            h.gate.modes = built.modes

        async def ack(text: str) -> None:
            assert text == "Re-checking…"

        result = await h.gate.handle(click(h, "A"), acknowledge=ack)
        assert result.status == "FAILED" and h.state.current() == SystemState.HALTED
    assert not client.posts


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_28_stream_stops_after_three_auth_failures_and_rest_monitor_survives(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = harness
    client = FakeTradingClient(h)
    built = executor(h, client)
    attempts = []

    async def sync() -> object:
        raise AssertionError("Failed authentication cannot publish fills")

    stream = ManagedTradingStream(
        built, EgressPolicy(build_allowlist(mode="AUTO_PAPER"), h.state.ledger), sync
    )

    async def refused() -> None:
        attempts.append("auth")
        if len(attempts) > 3:
            raise asyncio.CancelledError("Paper fake exhausted its three-connection budget")
        raise ProviderError("Synthetic stream authentication refusal")

    async def no_delay(seconds: float) -> None:
        assert seconds in {1, 2}

    monkeypatch.setattr(stream, "_start_ws", refused)
    monkeypatch.setattr(asyncio, "sleep", no_delay)
    await stream._run_forever()
    assert attempts == ["auth"] * 3 and h.state.current() == SystemState.HALTED
    assert not client.posts
    # REST still performs bounded reconciliation after stream failure.
    await built.monitor()
    await stream.aclose()
    h.state.ledger.verify_chain()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_21_real_approval_gate_submits_once_and_never_creates_ticket(
    harness: Harness,
) -> None:
    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    h.gate.bind_auto(built, built.modes)
    acknowledged = []

    async def ack(text: str) -> None:
        acknowledged.append(text)

    result = await h.gate.handle(click(h, "A"), acknowledge=ack)
    assert result.status == "AUTO_SUBMITTED" and result.text is not None
    assert "PAPER" in result.text and "LIMIT" in result.text
    assert acknowledged == ["Re-checking…"] and len(client.posts) == 1
    assert h.state.ledger.current_alert_status(alert.id) == "AUTO_APPROVED"
    duplicate = await h.gate.handle(click(h, "A"), acknowledge=ack)
    assert duplicate.status == "HANDLED" and len(client.posts) == 1
    with Session(h.state.engine) as session:
        assert session.scalar(select(TradeTicket)) is None
    h.state.ledger.verify_chain()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_03_persisted_manual_downgrade_returns_ticket_without_order(
    harness: Harness,
) -> None:
    h = harness
    await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    h.gate.bind_auto(built, built.modes)
    built.modes.downgrade("MANUAL", actor="offline owner")

    async def ack(text: str) -> None:
        pass

    result = await h.gate.handle(click(h, "A"), acknowledge=ack)
    assert result.status == "TICKET" and len(client.posts) == 0
    h.state.ledger.verify_chain()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_22_scheduled_double_tick_has_one_bound_session_run(harness: Harness) -> None:
    h = harness
    await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    captures = []

    async def sync() -> object:
        captures.append("activity")
        return None

    jobs = AutoJobs(h.settings, built.modes, built.calendar, built, sync)
    await asyncio.gather(jobs.tick("auto_entry"), jobs.tick("auto_entry"))
    assert len(client.posts) == 1 and len(captures) == 1
    with Session(h.state.engine) as session:
        rows = tuple(session.scalars(select(AutoJobRun)))
        assert len(rows) == 1 and rows[0].outcome == "PASS"
        assert rows[0].account_id == "offline-paper" and rows[0].environment == "PAPER"
        assert rows[0].counts == {"submitted": 1, "refused": 0}
    assert not jobs.due("auto_entry", h.clock.now() + timedelta(minutes=1))
    assert jobs.due(
        "auto_poll", built.calendar.session_close(h.clock.now().date()) + timedelta(minutes=1)
    )
    h.state.ledger.verify_chain()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_30_poll_capture_failure_does_not_suppress_stop_repair(harness: Harness) -> None:
    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    await built.enter(alert.proposal_id)
    await fill_entry(h, client, built, partial=True)
    journal_existing_partial_repair(built)

    async def sync() -> object:
        h.state.halt_for_error(ProviderError("synthetic poll fault"))
        raise ProviderError("synthetic poll fault")

    jobs = AutoJobs(h.settings, built.modes, built.calendar, built, sync)
    await jobs.tick("auto_poll")
    assert h.state.current() == SystemState.HALTED
    assert len(client.posts) == 2 and client.posts[-1]["type"] == "stop"
    with Session(h.state.engine) as session:
        run = session.scalar(select(AutoJobRun))
        assert run is not None and run.outcome == "FAIL"
    h.state.ledger.verify_chain()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_28_stream_reuses_canonical_capture_and_reconciles_duplicate_notification(
    harness: Harness,
) -> None:
    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    await built.enter(alert.proposal_id)
    parent, _ = await fill_entry(h, client, built)
    calls = []

    async def sync() -> object:
        calls.append("canonical activities")
        return None

    stream = ManagedTradingStream(
        built, EgressPolicy(build_allowlist(mode="AUTO_PAPER"), h.state.ledger), sync
    )
    context = stream._websocket_params["ssl"]
    assert (
        isinstance(context, ssl.SSLContext)
        and context.verify_mode == ssl.CERT_REQUIRED
        and context.check_hostname
    )
    assert (
        stream._websocket_params["max_queue"] == 64
        and stream._websocket_params["max_size"] == 1_048_576
    )
    message = {"stream": "trade_updates", "data": {"event": "fill", "order": parent}}
    await stream._update(message)
    await stream._update(message)
    assert len(calls) == 2 and len(client.posts) == 1
    with Session(h.state.engine) as session:
        assert len(tuple(session.scalars(select(ExecutionFillRecord)))) == 1
    await stream.aclose()
    h.state.ledger.verify_chain()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("fault", ["envelope", "event", "foreign_order"])
async def test_AX_28_stream_unknown_evidence_halts_without_order(
    harness: Harness, fault: str
) -> None:
    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    await built.enter(alert.proposal_id)
    parent = next(iter(client.orders.values()))
    message: object = {"stream": "trade_updates", "data": {"event": "new", "order": parent}}
    if fault == "envelope":
        message = {"stream": "unknown"}
    elif fault == "event":
        message = {"stream": "trade_updates", "data": {"event": "untrusted", "order": parent}}
    else:
        message = {
            "stream": "trade_updates",
            "data": {
                "event": "new",
                "order": {**parent, "id": str(uuid4()), "client_order_id": "foreign-manual"},
            },
        }

    async def sync() -> object:
        raise AssertionError("Invalid evidence must not reach canonical capture")

    stream = ManagedTradingStream(
        built, EgressPolicy(build_allowlist(mode="AUTO_PAPER"), h.state.ledger), sync
    )
    with pytest.raises(ReconciliationError):
        await stream._update(message)
    assert h.state.current() == SystemState.HALTED and len(client.posts) == 1
    await stream.aclose()
    h.state.ledger.verify_chain()


def test_AX_take_profit_serializes_whole_dollars_with_exact_cents() -> None:
    assert ExactTakeProfit(limit_price=Decimal("105")).to_request_fields() == {
        "limit_price": "105.00"
    }


@pytest.mark.parametrize(
    "harness",
    [{**AUTO, "telegram_mask_amounts": True}, {**AUTO, "telegram_mask_amounts": False}],
    indirect=True,
)
def test_AX_trade_notice_quantity_obeys_the_amount_mask(harness: Harness) -> None:
    built = executor(harness, FakeTradingClient(harness))
    assert built._quantity(9) == ("•" * 3 if harness.settings.telegram_mask_amounts else "9")


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_stale_exit_snapshot_has_exact_refusal_and_keeps_existing_orders(
    harness: Harness,
) -> None:
    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    try:
        await built.enter(alert.proposal_id)
        entry = built._instructions()[0]
        before = copy.deepcopy(client.orders)
        h.source.inputs = h.source.inputs.model_copy(
            update={
                "portfolio": h.source.inputs.portfolio.model_copy(
                    update={
                        "as_of": h.clock.now()
                        - timedelta(seconds=h.settings.stale_quote_seconds + 1)
                    }
                )
            }
        )
        message = "A fresh bound IEX quote and broker snapshot are required for an exit limit"
        with pytest.raises(ExecutionDisabledError, match=re.escape(message)) as caught:
            await built._fresh_exit_inputs(entry)
        assert type(caught.value) is ExecutionDisabledError and str(caught.value) == message
        assert client.orders == before and len(client.posts) == 1
        h.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_foreign_manual_broker_order_has_exact_reconciliation_refusal(
    harness: Harness,
) -> None:
    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    try:
        await built.enter(alert.proposal_id)
        parent = next(iter(client.orders.values()))
        foreign = {
            **parent,
            "id": str(uuid4()),
            "client_order_id": "unbound-manual-order",
            "legs": None,
        }
        client.orders[foreign["id"]] = foreign
        message = "Unknown broker order; manual trading belongs in a different account"
        with pytest.raises(ReconciliationError, match=re.escape(message)) as caught:
            await built._reconcile()
        with pytest.raises(
            ReconciliationError, match=re.escape("Broker reconciliation failed closed")
        ):
            await built.reconcile()
        assert type(caught.value) is ReconciliationError and str(caught.value) == message
        assert h.state.current() == SystemState.HALTED and len(client.posts) == 1
        h.state.ledger.verify_chain()
    finally:
        await built.close()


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


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("event", ["partial_fill", "canceled", "rejected"])
async def test_AX_trade_stream_accepts_each_real_entry_event_without_false_halt(
    harness: Harness, event: str
) -> None:
    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    stream = None
    captures: list[Any] = []
    try:
        await built.enter(alert.proposal_id)
        if event == "partial_fill":
            parent, _ = await fill_entry(h, client, built, partial=True)
            parent = copy.deepcopy(parent)
            journal_existing_partial_repair(built)
            await built.monitor()
        else:
            parent = next(iter(client.orders.values()))
            parent["status"] = event

        async def capture() -> None:
            captures.append(event)

        stream = ManagedTradingStream(
            built, EgressPolicy(build_allowlist(mode="AUTO_PAPER"), h.state.ledger), capture
        )
        await _awaited_or_assert(
            "stream._update",
            stream._update({"stream": "trade_updates", "data": {"event": event, "order": parent}}),
        )
        assert captures == [event] and h.state.current() == SystemState.RUNNING
        assert len(client.posts) == (2 if event == "partial_fill" else 1)
        assert sum(row["side"] == "buy" for row in client.posts) == 1
        h.state.ledger.verify_chain()
    finally:
        if stream is not None:
            await stream.aclose()
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_unknown_stream_event_keeps_the_exact_integrity_fault(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = harness
    client = FakeTradingClient(h)
    built = executor(h, client)
    stream = None
    errors: list[Any] = []
    halt = h.state.halt_for_error

    def record(error: Exception) -> None:
        errors.append(error)
        halt(error)

    monkeypatch.setattr(h.state, "halt_for_error", record)

    async def capture() -> None:
        raise AssertionError("Unknown events must not capture fills")

    try:
        stream = ManagedTradingStream(
            built, EgressPolicy(build_allowlist(mode="AUTO_PAPER"), h.state.ledger), capture
        )
        with pytest.raises(ReconciliationError, match=re.escape("Trade update failed closed")):
            await stream._update({"stream": "trade_updates", "data": {"event": "unknown"}})
        assert len(errors) == 1 and type(errors[0]) is DataIntegrityError
        assert str(errors[0]) == "Trade update event is unknown"
        assert h.state.current() == SystemState.HALTED and client.posts == []
        h.state.ledger.verify_chain()
    finally:
        if stream is not None:
            await stream.aclose()
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_monitor_cross_account_snapshot_records_the_exact_fault(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = harness
    client = FakeTradingClient(h)
    built = executor(h, client)
    errors: list[Any] = []
    halt = h.state.halt_for_error

    async def wrong_account() -> Any:
        return h.source.inputs.portfolio.model_copy(update={"account_id": "another-paper-account"})

    def record(error: Exception) -> None:
        errors.append(error)
        halt(error)

    built.portfolio = wrong_account
    monkeypatch.setattr(h.state, "halt_for_error", record)
    try:
        await built.monitor()
        assert len(errors) == 1 and type(errors[0]) is ReconciliationError
        assert str(errors[0]) == "Monitor snapshot account differs"
        assert h.state.current() == SystemState.HALTED and (not built.modes.entries_enabled)
        assert client.posts == []
        h.state.ledger.verify_chain()
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_stream_constructor_binds_both_paper_credentials_and_keepalive(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alpaca.trading.stream import TradingStream

    h = harness
    built = executor(h, FakeTradingClient(h))
    recorded: list[Any] = []
    original = TradingStream.__init__
    stream = None

    def record(self: Any, **kwargs: Any) -> None:
        recorded.append(kwargs)
        original(self, **kwargs)

    monkeypatch.setattr(TradingStream, "__init__", record)

    async def capture() -> None:
        return None

    try:
        assert h.settings.broker_api_key is not None and h.settings.broker_secret_key is not None
        stream = ManagedTradingStream(
            built, EgressPolicy(build_allowlist(mode="AUTO_PAPER"), h.state.ledger), capture
        )
        assert len(recorded) == 1
        assert recorded[0]["api_key"] == h.settings.broker_api_key.get_secret_value()
        assert recorded[0]["secret_key"] == h.settings.broker_secret_key.get_secret_value()
        assert recorded[0]["paper"] is True and recorded[0]["raw_data"] is True
        assert recorded[0]["websocket_params"]["ping_interval"] == 10
        assert recorded[0]["websocket_params"]["ping_timeout"] == 20
    finally:
        if stream is not None:
            await stream.aclose()
        await built.close()


@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("fault", ["user", "chat_type", "chat", "message", "wire"])
@pytest.mark.asyncio
async def test_AX_hybrid_approval_refuses_each_bad_binding_with_exact_message(
    harness: Harness, fault: str
) -> None:
    from backend.tests.test_swarm_and_callbacks import click

    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    changes: dict[str, dict[str, Any]] = {
        "user": {"user_id": 999},
        "chat_type": {"chat_type": "group"},
        "chat": {"chat_id": 999},
        "message": {"message_id": 999},
        "wire": {"data": "invalid-wire"},
    }
    try:
        message = "Hybrid approval is not privately authenticated and message-bound"
        with pytest.raises(ExecutionDisabledError, match=re.escape(message)) as caught:
            built._loaded(alert.proposal_id, click(h, "A", **changes[fault]))
        assert type(caught.value) is ExecutionDisabledError and str(caught.value) == message
        assert client.posts == []
        h.state.ledger.verify_chain()
    finally:
        await built.close()


async def _b50_ack(text: str) -> None:
    assert text == "Re-checking…"


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("binding", ["missing_modes", "missing_executor"])
async def test_AX_11_unbound_automatic_approval_halts_with_exact_configuration_error(
    harness: Harness, binding: str
) -> None:
    h = harness
    await deliver(h)
    built = executor(h, FakeTradingClient(h))
    if binding == "missing_executor":
        h.gate.modes = built.modes
    message = "AX-11: automatic approval has no guarded executor"
    with pytest.raises(ConfigurationError) as caught:
        await h.gate._handle(click(h, "A"), "A", proposal_of(h), _b50_ack)
    assert type(caught.value) is ConfigurationError and str(caught.value) == message


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_21_refused_hybrid_click_records_exact_actor_reason_and_text(
    harness: Harness,
) -> None:
    h = harness
    alert = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    h.gate.bind_auto(built, built.modes)
    built.modes.downgrade("PAUSE", actor="offline owner")
    result = await h.gate.handle(click(h, "A"), acknowledge=_b50_ack)
    assert (result.status, result.text) == ("FAILED", "Entry refused by fresh checks.")
    with Session(h.state.engine) as session:
        rows = list(
            session.scalars(select(ApprovalEvent).where(ApprovalEvent.alert_id == alert.id))
        )
        assert [(r.action, r.telegram_user_id, r.reasons) for r in rows] == [
            (
                "REVALIDATION_FAILED",
                123,
                [{"rule_id": "AX-21", "message": "Auto entry refused by fresh checks"}],
            )
        ]
    assert not client.posts
    h.state.ledger.verify_chain()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO, {**AUTO, "telegram_mask_amounts": True}], indirect=True)
async def test_AX_21_hybrid_submission_acknowledgement_is_exact_paper_text(
    harness: Harness,
) -> None:
    h = harness
    await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    h.gate.bind_auto(built, built.modes)
    result = await h.gate.handle(click(h, "A"), acknowledge=_b50_ack)
    assert result.status == "AUTO_SUBMITTED" and len(client.posts) == 1
    post = client.posts[0]
    quantity = "•••" if h.settings.telegram_mask_amounts else str(post["qty"])
    price = Decimal(str(post["limit_price"]))
    assert result.text == (
        f"PAPER · Submitted {quantity} {post['symbol']} BUY LIMIT "
        f"${price:.2f}; fill and broker stops are monitored."
    )
    h.state.ledger.verify_chain()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_21_missing_lifecycle_on_refusal_has_exact_integrity_error(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from uuid import UUID

    h = harness
    await deliver(h)
    built = executor(h, FakeTradingClient(h))
    h.gate.bind_auto(built, built.modes)

    def missing(session: Session, alert_id: UUID) -> None:
        return None

    async def refused(proposal_id: UUID, *, click: CallbackClick | None = None) -> Submission:
        monkeypatch.setattr(h.state.ledger, "_latest_alert_event", missing)
        raise ExecutionDisabledError("Synthetic missing lifecycle at refusal boundary")

    monkeypatch.setattr(built, "enter", refused)
    message = "AX-21: refusal lost its alert lifecycle"
    with pytest.raises(DataIntegrityError) as caught:
        await h.gate._handle(click(h, "A"), "A", proposal_of(h), _b50_ack)
    assert type(caught.value) is DataIntegrityError and str(caught.value) == message


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_21_manual_only_watch_card_is_refused_with_exact_text(harness: Harness) -> None:
    h = harness
    from backend.core.database import AlertEvent

    manual = h.request.model_copy(update={"manual_only": True})
    researched = await h.swarm.run(manual)
    assert researched.status == "ALERT" and researched.alert_id is not None
    h.state.ledger.append(
        AlertEvent,
        alert_id=researched.alert_id,
        state="SENT",
        telegram_chat_id=123,
        telegram_message_id=456,
        reason="fake offline delivery",
    )
    client = FakeTradingClient(h)
    built = executor(h, client)
    h.gate.bind_auto(built, built.modes)
    result = await h.gate.handle(click(h, "A"), acknowledge=_b50_ack)
    assert (result.status, result.text) == (
        "FAILED",
        "Watch cards are manual only; automatic order refused.",
    )
    assert not client.posts
    h.state.ledger.verify_chain()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_AX_21_refusal_consumption_ignores_another_orders_entry_record(
    harness: Harness,
) -> None:
    from uuid import uuid4

    from backend.core.database import Alert, AlertEvent, Order, ResearchReport
    from backend.notifications.callbacks import callback_data

    h = harness
    first = await deliver(h)
    client = FakeTradingClient(h)
    built = executor(h, client)
    h.gate.bind_auto(built, built.modes)
    submitted = await h.gate.handle(click(h, "A"), acknowledge=_b50_ack)
    assert submitted.status == "AUTO_SUBMITTED" and len(client.posts) == 1

    proposal_id = uuid4()
    with Session(h.state.engine) as session:
        order = session.scalar(select(Order).where(Order.proposal_id == first.proposal_id))
        assert order is not None
        clone = {
            "signal_id": order.signal_id,
            "account_id": order.account_id,
            "symbol": order.symbol,
            "side": order.side,
            "intent": order.intent,
            "qty": order.qty,
            "limit_price": order.limit_price,
            "stop_price": order.stop_price,
            "target_price": order.target_price,
            "source": order.source,
            "order_type": order.order_type,
        }
        alert_fields = {
            "signal_id": first.signal_id,
            "symbol": first.symbol,
            "playbook": first.playbook,
            "score": first.score,
            "status": first.status,
            "card_text": first.card_text,
            "config_hash": first.config_hash,
            "expires_at": first.expires_at,
        }
    h.state.ledger.append(
        Order,
        proposal_id=proposal_id,
        client_order_id="vws-research-" + proposal_id.hex,
        **clone,
    )
    second = h.state.ledger.append(Alert, proposal_id=proposal_id, **alert_fields)
    h.state.ledger.append(
        ResearchReport,
        alert_id=second.id,
        agent_name="desk_policy",
        status="OK",
        payload={"yaml_hash": h.config.config_hash},
    )
    h.state.ledger.append(
        AlertEvent,
        alert_id=second.id,
        state="SENT",
        telegram_chat_id=123,
        telegram_message_id=456,
        reason="fake offline delivery",
    )
    second_click = CallbackClick.model_validate(
        dict(
            user_id=123,
            chat_id=123,
            message_id=456,
            chat_type="private",
            data=callback_data("A", proposal_id, 123, h.settings),
        )
    )
    built.modes.downgrade("PAUSE", actor="offline owner")
    result = await h.gate.handle(second_click, acknowledge=_b50_ack)
    assert (result.status, result.text) == ("FAILED", "Entry refused by fresh checks.")
    assert h.state.ledger.current_alert_status(second.id) == "REVALIDATION_FAILED"
    with Session(h.state.engine) as session:
        rows = list(
            session.scalars(select(ApprovalEvent).where(ApprovalEvent.alert_id == second.id))
        )
        assert [(r.action, r.telegram_user_id) for r in rows] == [("REVALIDATION_FAILED", 123)]
    assert len(client.posts) == 1
    h.state.ledger.verify_chain()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize(
    ("portfolio_age", "quote_age", "submitted"),
    [
        (timedelta(0), timedelta(0), True),
        (timedelta(0), "limit", True),
        ("limit+1us", timedelta(0), False),
        (timedelta(0), "limit+1us", False),
    ],
)
async def test_AX_final_freshness_guard_uses_both_inclusive_stale_limits(
    harness: Harness, portfolio_age: object, quote_age: object, submitted: bool
) -> None:
    """The final submit guard blocks when either snapshot is stale, and accepts a quote at the limit."""
    h = harness
    await deliver(h)
    limit = timedelta(seconds=h.settings.stale_quote_seconds)
    now = h.clock.now()

    def age(value: object) -> timedelta:
        if value == "limit":
            return limit
        if value == "limit+1us":
            return limit + timedelta(microseconds=1)
        assert isinstance(value, timedelta)
        return value

    inputs = h.source.inputs
    h.source.inputs = inputs.model_copy(
        update={
            "portfolio": inputs.portfolio.model_copy(
                update={"as_of": now - age(portfolio_age)} if portfolio_age != timedelta(0) else {}
            ),
            "market": inputs.market.model_copy(
                update={"last_price_ts": now - age(quote_age)} if quote_age != timedelta(0) else {}
            ),
        }
    )
    client = FakeTradingClient(h)
    built = executor(h, client)
    h.gate.bind_auto(built, built.modes)
    try:
        result = await h.gate.handle(click(h, "A"), acknowledge=_b50_ack)
        if submitted:
            assert result.status == "AUTO_SUBMITTED" and len(client.posts) == 1
        else:
            assert not client.posts and result.status != "AUTO_SUBMITTED"
        h.state.ledger.verify_chain()
    finally:
        await built.close()


class _B95Stream:
    """Isolated stream collaborators; records every external effect in order."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from contextlib import nullcontext
        from types import SimpleNamespace

        from backend.execution import alpaca_executor

        self.calls: list[tuple[Any, ...]] = []
        self.engine = object()
        self.broker = SimpleNamespace(
            client_order_id="client-1", order_id="broker-1", symbol="NVDA"
        )
        self.instructions: list[Any] = [
            SimpleNamespace(id="instruction-1", client_order_id="client-1")
        ]
        self.proved: dict[str, Any] = {}
        self.after_prepare: dict[str, Any] | None = None
        self.timeouts: list[Any] = []
        self.order = {"id": "broker-1"}

        def parse(raw: object) -> Any:
            self.calls.append(("parse", raw))
            return self.broker

        def database(engine: object) -> Any:
            assert engine is self.engine
            return nullcontext("session")

        def bindings(session: object) -> dict[str, Any]:
            assert session == "session"
            self.calls.append(("bindings",))
            return dict(self.proved)

        async def prepare(*args: Any, **kwargs: Any) -> None:
            self.calls.append(("prepare", args, kwargs))
            if self.after_prepare is not None:
                self.proved = dict(self.after_prepare)

        async def capture() -> None:
            self.calls.append(("capture", self.stream._update_lock.locked()))

        async def reconcile() -> None:
            self.calls.append(("reconcile", self.stream._update_lock.locked()))

        def halt(error: Exception) -> None:
            self.calls.append(("halt", type(error).__name__, error.args))

        async def notify(*args: Any, **kwargs: Any) -> None:
            self.calls.append(("notify", args, kwargs))

        original_timeout = asyncio.timeout

        def timeout(delay: float | None) -> asyncio.Timeout:
            self.timeouts.append(delay)
            return original_timeout(delay)

        monkeypatch.setattr(alpaca_executor, "parse_order", parse)
        monkeypatch.setattr(alpaca_executor, "DatabaseSession", database)
        monkeypatch.setattr(alpaca_executor, "bindings", bindings)
        monkeypatch.setattr(asyncio, "timeout", timeout)

        self.stream: Any = object.__new__(ManagedTradingStream)
        self.stream._update_lock = asyncio.Lock()
        self.stream.capture_fills = capture
        self.stream.executor = cast(
            Any,
            SimpleNamespace(
                state=SimpleNamespace(engine=self.engine, halt_for_error=halt),
                environment="PAPER",
                _instructions=lambda: list(self.instructions),
                prepare_fills=prepare,
                reconcile=reconcile,
                notify=notify,
            ),
        )

    def message(self, event: str = "fill") -> dict[str, Any]:
        return {"stream": "trade_updates", "data": {"event": event, "order": self.order}}

    async def run(self, message: object) -> list[tuple[str, tuple[Any, ...], bool]]:
        errors: list[tuple[str, tuple[Any, ...], bool]] = []
        try:
            await self.stream._update(message)
        except Exception as exc:
            errors.append((type(exc).__name__, exc.args, exc.__suppress_context__))
        assert not self.stream._update_lock.locked()
        return errors

    async def assert_success(self, message: object, prepared: bool = False) -> None:
        assert await self.run(message) == []
        expected: list[tuple[Any, ...]] = [("parse", self.order), ("bindings",)]
        if prepared:
            expected.extend([("prepare", (("NVDA",),), {}), ("bindings",)])
        expected.extend([("capture", True), ("reconcile", True)])
        assert self.calls == expected
        assert self.timeouts == [600]

    async def assert_halted(
        self, message: object, error_type: str, error_text: str, prefix: list[tuple[Any, ...]]
    ) -> None:
        assert await self.run(message) == [
            ("ReconciliationError", ("Trade update failed closed",), True)
        ]
        assert self.calls == [
            *prefix,
            ("halt", error_type, (error_text,)),
            (
                "notify",
                ("PAPER · HALTED: trade update could not be reconciled.", True),
                {},
            ),
        ]
        assert self.timeouts == []


@pytest.mark.parametrize(
    "event",
    [
        "new",
        "accepted",
        "pending_new",
        "fill",
        "partial_fill",
        "canceled",
        "expired",
        "rejected",
        "pending_cancel",
        "stopped",
        "suspended",
        "done_for_day",
        "order_cancel_rejected",
        "order_replace_rejected",
        "replaced",
    ],
)
@pytest.mark.asyncio
async def test_B95_stream_update_accepts_supported_events_for_matching_client_id(
    monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    h = _B95Stream(monkeypatch)
    await h.assert_success(h.message(event))


@pytest.mark.parametrize("case", ["wrong_stream", "missing_stream", "not_a_dict"])
@pytest.mark.asyncio
async def test_B95_stream_update_halts_on_unverifiable_envelope(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    h = _B95Stream(monkeypatch)
    message: object = h.message()
    if case == "wrong_stream":
        message = {"stream": "account_updates", "data": {"event": "fill", "order": h.order}}
    elif case == "missing_stream":
        message = {"data": {"event": "fill", "order": h.order}}
    else:
        message = ["trade_updates"]
    await h.assert_halted(
        message, "DataIntegrityError", "Trade update envelope is unverifiable", []
    )


@pytest.mark.parametrize("matching", [True, False])
@pytest.mark.asyncio
async def test_B95_stream_update_uses_proved_broker_binding(
    monkeypatch: pytest.MonkeyPatch, matching: bool
) -> None:
    from types import SimpleNamespace

    h = _B95Stream(monkeypatch)
    h.instructions = [SimpleNamespace(id="instruction-1", client_order_id="other-client")]
    h.proved = {
        "instruction-1": SimpleNamespace(order_id="broker-1" if matching else "broker-other")
    }
    if matching:
        await h.assert_success(h.message())
    else:
        await h.assert_halted(
            h.message(),
            "ReconciliationError",
            "Unbound trade update; use a separate manual account",
            [("parse", h.order), ("bindings",), ("prepare", (("NVDA",),), {}), ("bindings",)],
        )


@pytest.mark.parametrize("discovered", ["matching", "unrelated", "none"])
@pytest.mark.asyncio
async def test_B95_stream_update_rechecks_bindings_after_preparing_fills(
    monkeypatch: pytest.MonkeyPatch, discovered: str
) -> None:
    from types import SimpleNamespace

    h = _B95Stream(monkeypatch)
    h.instructions = []
    if discovered == "matching":
        h.after_prepare = {"child": SimpleNamespace(order_id="broker-1")}
    elif discovered == "unrelated":
        h.after_prepare = {"child": SimpleNamespace(order_id="broker-other")}
    if discovered == "matching":
        await h.assert_success(h.message(), prepared=True)
    else:
        await h.assert_halted(
            h.message(),
            "ReconciliationError",
            "Unbound trade update; use a separate manual account",
            [("parse", h.order), ("bindings",), ("prepare", (("NVDA",),), {}), ("bindings",)],
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_B103_stream_run_records_loop_stop_event_running_flag_and_connect_timeout(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = harness
    client = FakeTradingClient(h)
    built = executor(h, client)
    timeouts: list[float | None] = []
    running_during_consume: list[object] = []

    async def capture() -> None:
        raise AssertionError("No update was received")

    stream = ManagedTradingStream(
        built, EgressPolicy(build_allowlist(mode="AUTO_PAPER"), h.state.ledger), capture
    )

    real_sleep = asyncio.sleep

    async def connect() -> None:
        # Yield to the event loop so a planted non-yielding retry loop stays cancellable.
        await real_sleep(0)

    async def consume() -> None:
        running_during_consume.append(stream._running)
        stream._should_run = False

    original_timeout = asyncio.timeout

    def timeout(delay: float | None) -> asyncio.Timeout:
        timeouts.append(delay)
        return original_timeout(delay)

    monkeypatch.setattr(stream, "_start_ws", connect)
    monkeypatch.setattr(stream, "_consume", consume)
    monkeypatch.setattr(asyncio, "timeout", timeout)
    task = asyncio.create_task(stream._run_forever())
    done, pending = await asyncio.wait({task}, timeout=5)
    if pending:
        task.cancel()
        await asyncio.wait({task}, timeout=5)
    assert task in done
    assert not task.cancelled()
    assert task.exception() is None
    assert stream._loop is asyncio.get_running_loop()
    assert isinstance(stream._stop_stream_event, asyncio.Event)
    assert running_during_consume == [True]
    assert timeouts == [30]
    assert h.state.current() == SystemState.RUNNING
    await stream.aclose()
    assert stream._stop_stream_event.is_set()
    assert client.posts == []
    await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_B103_stream_exhaustion_records_exact_halt_reason_and_stops_after_three(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.core.database import SystemEvent

    h = harness
    client = FakeTradingClient(h)
    built = executor(h, client)
    attempts: list[str] = []
    timeouts: list[float | None] = []

    async def capture() -> None:
        raise AssertionError("A refused feed cannot publish fills")

    stream = ManagedTradingStream(
        built, EgressPolicy(build_allowlist(mode="AUTO_PAPER"), h.state.ledger), capture
    )

    real_sleep = asyncio.sleep

    async def refused() -> None:
        attempts.append("connect")
        # Yield to the event loop so a planted non-yielding retry loop stays cancellable.
        await real_sleep(0)
        raise ProviderError("Paper authentication refused")

    async def no_delay(seconds: float) -> None:
        assert seconds in {1, 2}
        await real_sleep(0)

    original_timeout = asyncio.timeout

    def timeout(delay: float | None) -> asyncio.Timeout:
        timeouts.append(delay)
        return original_timeout(delay)

    monkeypatch.setattr(stream, "_start_ws", refused)
    monkeypatch.setattr(asyncio, "sleep", no_delay)
    monkeypatch.setattr(asyncio, "timeout", timeout)
    task = asyncio.create_task(stream._run_forever())
    done, pending = await asyncio.wait({task}, timeout=5)
    if pending:
        task.cancel()
        await asyncio.wait({task}, timeout=5)
    assert task in done
    assert not task.cancelled()
    assert task.exception() is None
    assert attempts == ["connect", "connect", "connect"]
    assert timeouts == [30, 30, 30]
    assert h.state.current() == SystemState.HALTED
    with Session(h.state.engine) as session:
        reasons = tuple(
            session.scalars(
                select(SystemEvent.reason)
                .where(SystemEvent.event_type == "ESCALATE")
                .order_by(SystemEvent.seq)
            )
        )
    assert reasons[-1:] == (
        "Trade stream exhausted three connection attempts; REST stop monitoring continues",
    )
    await stream.aclose()
    await built.close()
    h.state.ledger.verify_chain()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_B104_stream_constructor_binds_timeouts_and_update_handler(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alpaca.trading.stream import TradingStream

    h = harness
    built = executor(h, FakeTradingClient(h))
    recorded: list[Any] = []
    original = TradingStream.__init__

    def record(self: Any, **kwargs: Any) -> None:
        recorded.append(kwargs)
        original(self, **kwargs)

    monkeypatch.setattr(TradingStream, "__init__", record)

    async def capture() -> None:
        return None

    stream = None
    try:
        stream = ManagedTradingStream(
            built, EgressPolicy(build_allowlist(mode="AUTO_PAPER"), h.state.ledger), capture
        )
        assert len(recorded) == 1
        params = recorded[0].get("websocket_params", {})
        assert params.get("open_timeout") == 10
        assert params.get("close_timeout") == 5
        assert stream._websocket_params.get("open_timeout") == 10
        assert stream._websocket_params.get("close_timeout") == 5
        assert stream._trade_updates_handler == stream._update
        assert stream._trade_updates_handler is not None
    finally:
        if stream is not None:
            await stream.aclose()
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_B104_stream_constructor_binds_live_endpoint_to_live_host(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alpaca.trading.stream import TradingStream

    from backend.tests.test_execution_controls import live_settings

    h = harness
    built = executor(h, FakeTradingClient(h))
    live = live_settings()
    built.settings = live
    built.store.delete("ALPACA_PAPER_KEY_ID")
    built.store.delete("ALPACA_PAPER_SECRET")
    built.store.set("ALPACA_LIVE_KEY_ID", live.broker_api_key)
    built.store.set("ALPACA_LIVE_SECRET", live.broker_secret_key)
    recorded: list[Any] = []
    original = TradingStream.__init__

    def record(self: Any, **kwargs: Any) -> None:
        recorded.append(kwargs)
        original(self, **kwargs)

    monkeypatch.setattr(TradingStream, "__init__", record)

    async def capture() -> None:
        return None

    stream = None
    try:
        refusal: ConfigurationError | None = None
        try:
            stream = ManagedTradingStream(
                built, EgressPolicy(build_allowlist(mode="AUTO_LIVE"), h.state.ledger), capture
            )
        except ConfigurationError as error:
            refusal = error
        assert refusal is None
        assert stream is not None
        assert len(recorded) == 1
        assert recorded[0].get("paper") is False
        assert str(getattr(stream._endpoint, "value", stream._endpoint)) == (
            "wss://api.alpaca.markets/stream"
        )
    finally:
        if stream is not None:
            await stream.aclose()
        await built.close()


@pytest.mark.parametrize("harness", [AUTO], indirect=True)
def test_B106_make_execution_client_binds_policy_and_before_request(harness: Harness) -> None:
    import backend.execution.alpaca_executor as implementation

    policy = EgressPolicy(build_allowlist(mode="AUTO_PAPER"), harness.state.ledger)

    def before_request() -> None:
        return None

    client = implementation.make_execution_client(
        harness.settings, policy, before_request=before_request
    )
    try:
        session = client._session
        assert vars(session)["_policy"] is policy
        assert vars(session)["_before_request"] is before_request
    finally:
        client._session.close()


class _B107EndpointBox:
    """AX-15: a non-string endpoint carrier whose .value is the exact paper endpoint."""

    value = "https://paper-api.alpaca.markets"


def _b107_capture_error(call: Any) -> Exception | None:
    error: Exception | None = None
    try:
        call()
    except Exception as caught:
        error = caught
    return error


def _b107_paper_client() -> Any:
    from types import SimpleNamespace

    from alpaca.trading.client import TradingClient

    session = TradingClient(
        api_key="TEST_ONLY_PAPER_ID", secret_key="TEST_ONLY_PAPER_SECRET", paper=True, raw_data=True
    )._session
    return SimpleNamespace(
        _base_url="https://paper-api.alpaca.markets",
        _session=session,
        _retry=10,
        _use_raw_data=False,
    )


@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize("missing", ["_base_url", "_session"])
def test_B107_configure_execution_client_rejects_a_missing_transport_attribute(
    harness: Harness, missing: str
) -> None:
    from backend.execution.alpaca_executor import configure_execution_client

    client = _b107_paper_client()
    old_session = client._session
    delattr(client, missing)
    policy = EgressPolicy(build_allowlist(mode="AUTO_PAPER"), harness.state.ledger)
    try:
        error = _b107_capture_error(
            lambda: configure_execution_client(
                cast(Any, client), harness.settings, policy, before_request=lambda: None
            )
        )
        assert type(error) is ConfigurationError, f"raised {type(error).__name__}: {error}"
        assert str(error) == "Pinned Alpaca SDK transport contract changed"
        if missing == "_session":
            assert "_session" not in vars(client)
        else:
            assert vars(client).get("_session") is old_session
    finally:
        old_session.close()
        bound = vars(client).get("_session")
        if bound is not None and bound is not old_session:
            bound.close()


@pytest.mark.parametrize("harness", [AUTO], indirect=True)
def test_B107_configure_execution_client_unwraps_a_non_string_endpoint_carrier(
    harness: Harness,
) -> None:
    from backend.execution.alpaca_executor import configure_execution_client

    client = _b107_paper_client()
    old_session = client._session
    client._base_url = _B107EndpointBox()
    policy = EgressPolicy(build_allowlist(mode="AUTO_PAPER"), harness.state.ledger)
    error = _b107_capture_error(
        lambda: configure_execution_client(
            cast(Any, client), harness.settings, policy, before_request=lambda: None
        )
    )
    try:
        assert error is None, f"raised {type(error).__name__}: {error}"
        assert client._session is not old_session
        assert client._retry == 0 and client._use_raw_data is True
    finally:
        old_session.close()
        bound = vars(client).get("_session")
        if bound is not None and bound is not old_session:
            bound.close()


@pytest.mark.parametrize("harness", [AUTO], indirect=True)
def test_B107_configure_execution_client_binds_policy_and_before_request(
    harness: Harness,
) -> None:
    from backend.execution.alpaca_executor import configure_execution_client

    client = _b107_paper_client()
    old_session = client._session
    policy = EgressPolicy(build_allowlist(mode="AUTO_PAPER"), harness.state.ledger)

    def before_request() -> None:
        return None

    try:
        configure_execution_client(
            cast(Any, client), harness.settings, policy, before_request=before_request
        )
        session = client._session
        assert session is not old_session
        assert vars(session).get("_policy") is policy
        assert vars(session).get("_before_request") is before_request
    finally:
        old_session.close()
        bound = vars(client).get("_session")
        if bound is not None and bound is not old_session:
            bound.close()


def _b108_cancel_records(
    h: Harness, root_ids: tuple[Any, Any], stop_ids: tuple[Any, Any]
) -> dict[Any, dict[str, Any]]:
    records: dict[Any, dict[str, Any]] = {}
    for root_id, stop_id, side, kind in zip(
        root_ids, stop_ids, ("buy", "sell"), ("oto", "oco"), strict=True
    ):
        stop = {
            "id": str(stop_id),
            "client_order_id": "paper-stop-" + str(stop_id),
            "symbol": "NVDA",
            "side": "sell",
            "type": "stop",
            "order_class": "simple",
            "qty": "1",
            "filled_qty": "0",
            "status": "canceled",
            "time_in_force": "gtc",
            "stop_price": "90.00",
            "submitted_at": h.clock.now().isoformat(),
            "legs": None,
        }
        records[stop_id] = stop
        records[root_id] = {
            **stop,
            "id": str(root_id),
            "client_order_id": "paper-root-" + str(root_id),
            "side": side,
            "type": "limit",
            "order_class": kind,
            "limit_price": "100.00",
            "stop_price": None,
            "legs": [dict(stop)],
        }
    return records


class _B108PaperReader:
    async def run(self, operation: Any) -> Any:
        return operation()


class _B108PaperBroker:
    _base_url = "https://paper-api.alpaca.markets"

    def __init__(self, account: dict[str, Any], records: dict[Any, dict[str, Any]]) -> None:
        self.account = account
        self.records = records

    def get_account(self) -> dict[str, Any]:
        return self.account

    def get_order_by_id(self, identity: Any, filter: object = None) -> object:
        return self.records[identity]


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_B108_paper_cancel_inspection_accepts_a_filled_oto_root(harness: Harness) -> None:
    from uuid import UUID

    from backend.execution.alpaca_executor import inspect_paper_cancel_semantics

    h = harness
    root_ids = (UUID(int=710), UUID(int=720))
    stop_ids = (UUID(int=711), UUID(int=721))
    records = _b108_cancel_records(h, root_ids, stop_ids)
    records[root_ids[0]]["status"] = "filled"
    records[root_ids[0]]["filled_qty"] = "1"
    broker = _B108PaperBroker(FakeTradingClient(h).get_account(), records)
    result: tuple[Any, Any] | None = None
    error: Exception | None = None
    try:
        result = await inspect_paper_cancel_semantics(
            h.settings, _B108PaperReader(), broker, *root_ids
        )
    except Exception as caught:
        error = caught
    assert error is None, f"raised {type(error).__name__}: {error}"
    assert result is not None
    oto, oco = result
    assert (oto.order_id, oco.order_id) == root_ids
    assert oto.status == "filled"


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
@pytest.mark.parametrize(
    "case,message",
    [
        ("leg_type", "EX-06: root must expose its one actual stop leg"),
        ("oto_side", "EX-06: OTO stop and OCO siblings not proved canceled"),
        ("oco_side", "EX-06: OTO stop and OCO siblings not proved canceled"),
    ],
)
async def test_B108_paper_cancel_inspection_refuses_each_single_mismatch(
    harness: Harness, case: str, message: str
) -> None:
    from uuid import UUID

    from backend.execution.alpaca_executor import inspect_paper_cancel_semantics

    h = harness
    root_ids = (UUID(int=710), UUID(int=720))
    stop_ids = (UUID(int=711), UUID(int=721))
    records = _b108_cancel_records(h, root_ids, stop_ids)
    if case == "leg_type":
        records[root_ids[0]]["legs"][0]["type"] = "limit"
        records[root_ids[0]]["legs"][0]["limit_price"] = "100.00"
    elif case == "oto_side":
        records[root_ids[0]]["side"] = "sell"
    else:
        records[root_ids[1]]["side"] = "buy"
    broker = _B108PaperBroker(FakeTradingClient(h).get_account(), records)
    error: Exception | None = None
    try:
        await inspect_paper_cancel_semantics(h.settings, _B108PaperReader(), broker, *root_ids)
    except Exception as caught:
        error = caught
    assert type(error) is DataIntegrityError, f"raised {type(error).__name__}: {error}"
    assert str(error) == message
