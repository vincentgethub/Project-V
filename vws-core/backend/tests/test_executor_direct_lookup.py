"""R3: direct tests of AlpacaExecutor._lookup that never run the production enter().

The executor comes from the unchanged executor() helper and the fake broker is seeded by hand, so no fixture reaches
_lookup through admission. A mutant of _lookup therefore fails these assertions instead of crashing in setup.
"""

from typing import Any
from uuid import uuid4

import pytest

from backend.core.errors import ProviderError, ReconciliationError
from backend.execution.models import BrokerOrder
from backend.tests.test_attempt_fence import PhysicalPaperBroker
from backend.tests.test_auto_execution import AUTO, executor
from backend.tests.test_executor_transport_ledger import (
    captured_async,
    completed_async,
    spy_context,
)
from backend.tests.test_swarm_and_callbacks import Harness, make_research_harness

harness = make_research_harness


def seeded_order(
    h: Harness, client: PhysicalPaperBroker, client_id: str, *, held_as: str | None = None
) -> dict[str, Any]:
    """A broker order the fake already holds (stored under `client_id`), written by hand: no admission, no journal."""
    raw: dict[str, Any] = {
        "id": str(uuid4()),
        "client_order_id": held_as or client_id,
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
async def test_DLK_1_a_known_client_id_is_looked_up_bound_and_returned_exactly(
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
async def test_DLK_2_an_unknown_client_id_is_a_verified_404_and_returns_none(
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


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_DLK_3_a_lookup_that_returns_another_order_is_refused_by_name(
    harness: Harness,
) -> None:
    client = PhysicalPaperBroker(harness)
    built = executor(harness, client)
    try:
        seeded_order(harness, client, "vws-direct-3", held_as="vws-someone-else")
        err = await captured_async(built._lookup("vws-direct-3"))
        assert type(err) is ReconciliationError
        assert str(err) == "Client-ID lookup returned another order"
        assert client.lookups == ["vws-direct-3"]
    finally:
        await built.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [AUTO], indirect=True)
async def test_DLK_4_a_transport_failure_is_the_static_unavailable_refusal(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = PhysicalPaperBroker(harness)

    def unavailable(client_id: str) -> dict[str, Any]:
        client.lookups.append(client_id)
        raise TimeoutError("synthetic lookup outage")

    monkeypatch.setattr(client, "get_order_by_client_id", unavailable)
    built = executor(harness, client)
    try:
        err = await captured_async(built._lookup("vws-direct-4"))
        assert type(err) is ProviderError
        assert str(err) == "Client-ID lookup is unavailable; never retry this intent"
        assert client.lookups == ["vws-direct-4"]
    finally:
        await built.close()
