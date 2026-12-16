"""R-02/R-03/R-04/R-05/R-13, CMP-01/CMP-02: tax matching boundaries and faults."""

from __future__ import annotations

import hashlib
import os
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, localcontext
from functools import partial as bind_call
from typing import TypeVar, cast
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from backend.core.errors import DataIntegrityError
from backend.data.history import canonical_bytes
from backend.domain.compliance_models import (
    ExternalAccount,
    Form8949Row,
    TaxLot,
    TaxStatus,
    TradeRecord,
    WashAdjustment,
)
from backend.domain.instruments import InstrumentRegistry
from backend.domain.models import AssetClass, Instrument, Side
from backend.risk.wash_sales import WashSaleMatcher, trade_day

NOW = datetime(2026, 10, 2, 16, tzinfo=UTC)
OLD = NOW - timedelta(days=100)
ACCOUNTS = (
    ExternalAccount(account_id="tax", tax_status=TaxStatus.TAXABLE),
    ExternalAccount(account_id="other", tax_status=TaxStatus.TAXABLE),
    ExternalAccount(account_id="ira", tax_status=TaxStatus.IRA),
    ExternalAccount(account_id="roth", tax_status=TaxStatus.ROTH),
)


_T = TypeVar("_T")


def _returned_or_assert(label: str, thunk: Callable[[], _T]) -> _T:
    """A tax-lot call that is expected to return must fail by assertion, not by raising."""
    result: _T | None = None
    error: Exception | None = None
    try:
        result = thunk()
    except Exception as caught:
        error = caught
    assert error is None, f"{label} raised {type(error).__name__}: {error}"
    return cast(_T, result)


def _first_row(rows: tuple[_T, ...], label: str) -> _T:
    """Row lookup must fail by assertion when a mutant returns no rows."""
    assert len(rows) >= 1, f"{label} returned no rows"
    return rows[0]


@contextmanager
def exact_tax_error(
    message: str, *, detail: str | None = None, detail_type: type[Exception] = ValueError
) -> Iterator[None]:
    """Audit refusal type/text, including the retained reason of a wrapped refusal."""
    error: Exception | None = None
    try:
        yield
    except Exception as caught:
        error = caught
    assert isinstance(error, DataIntegrityError), (
        f"expected DataIntegrityError {message!r}, got "
        + ("no error" if error is None else f"{type(error).__name__}: {error}")
    )
    assert type(error) is DataIntegrityError
    assert str(error) == message
    if detail is not None:
        reason = error.__context__
        assert type(reason) is detail_type
        assert str(reason) == detail


def registry(*, grouped: bool = False) -> InstrumentRegistry:
    """CMP-01/CMP-02: fixture identities are explicit, never inferred."""
    names = tuple(
        Instrument(
            symbol=name,
            asset_class=AssetClass.STOCK,
            gics_sector="Information Technology",
            is_leveraged=False,
            is_inverse=False,
            tradable=True,
        )
        for name in ("AAA", "BBB", "CCC")
    )
    return InstrumentRegistry(names, identical_groups={"paired": ("AAA", "BBB")} if grouped else {})


def buy(
    identifier: int,
    *,
    qty: int = 100,
    ts: datetime = NOW,
    price: Decimal = Decimal("10.00"),
    account: str = "other",
    symbol: str = "AAA",
    drip: bool = False,
) -> TradeRecord:
    """CMP-01/CMP-02: executed replacement fixture."""
    return TradeRecord(
        trade_id=UUID(int=identifier),
        account_id=account,
        symbol=symbol,
        side=Side.BUY,
        qty=qty,
        price=price,
        ts=ts,
        is_drip=drip,
    )


def sale(
    identifier: int,
    *,
    qty: int = 100,
    ts: datetime = NOW,
    loss: Decimal = Decimal("100.00"),
    price: Decimal = Decimal("9.00"),
    account: str = "tax",
    symbol: str = "AAA",
    held_from: datetime | None = OLD,
    origin: UUID | None = None,
) -> TradeRecord:
    """CMP-02: one attested acquisition-lot disposal."""
    return TradeRecord(
        trade_id=UUID(int=identifier),
        account_id=account,
        symbol=symbol,
        side=Side.SELL,
        qty=qty,
        price=price,
        ts=ts,
        realized_loss=loss,
        holding_period_start=held_from,
        acquisition_trade_id=origin,
    )


def adjustment() -> WashAdjustment:
    """CMP-02: valid matched evidence for standalone exporter fault tests."""
    return _first_row(
        _returned_or_assert(
            "WashSaleMatcher(registry()).adjustments",
            bind_call(
                _returned_or_assert(
                    "WashSaleMatcher", bind_call(WashSaleMatcher, registry())
                ).adjustments,
                (sale(1), buy(2)),
                ACCOUNTS,
            ),
        ),
        "result",
    )


def marked_lot(
    identifier: int, *, account: str = "ira", symbol: str = "AAA", acquired: datetime = NOW
) -> TaxLot:
    return TaxLot(
        lot_id=UUID(int=identifier),
        account_id=account,
        symbol=symbol,
        qty=3,
        acquired_at=acquired,
        cost_basis=Decimal("12.50"),
    )


@pytest.mark.parametrize("account", ["ira", "roth", "merrill", "401k"])
@pytest.mark.parametrize(
    "offset,review", [(-31, False), (-30, True), (0, True), (30, True), (31, False)]
)
def test_TX_marked_outside_accounts_review_inclusive_window(
    account: str, offset: int, review: bool
) -> None:
    lot = marked_lot(20, account=account, acquired=NOW + timedelta(days=offset))
    loss = sale(1, loss=Decimal("0.01"))
    result = _returned_or_assert(
        "WashSaleMatcher(registry()).marked_external_lots",
        bind_call(
            _returned_or_assert(
                "WashSaleMatcher", bind_call(WashSaleMatcher, registry())
            ).marked_external_lots,
            loss,
            (lot,),
        ),
    )
    assert result == ((lot,) if review else ())
    # Awareness must not invent a retirement classification, disallowance or basis change.
    assert lot.cost_basis == Decimal("12.50") and lot.qty == 3
    assert loss.realized_loss == Decimal("0.01")


def test_TX_marked_lots_use_declared_identity_and_external_ownership() -> None:
    lots = (
        marked_lot(20, symbol="BBB"),
        marked_lot(21, symbol="CCC"),
        marked_lot(22, account="tax"),
        marked_lot(23, account="merrill"),
    )
    matcher = _returned_or_assert(
        "WashSaleMatcher", bind_call(WashSaleMatcher, registry(grouped=True))
    )
    assert _returned_or_assert(
        "matcher.marked_external_lots", bind_call(matcher.marked_external_lots, sale(1), lots)
    ) == (lots[0], lots[3])
    assert (
        _returned_or_assert(
            "matcher.marked_external_lots",
            bind_call(matcher.marked_external_lots, sale(1, loss=Decimal(0)), lots),
        )
        == ()
    )
    assert (
        _returned_or_assert(
            "matcher.marked_external_lots", bind_call(matcher.marked_external_lots, sale(1), ())
        )
        == ()
    )


def test_TX_marked_window_uses_exchange_date_across_utc_midnight() -> None:
    sold = datetime(2026, 10, 3, 1, tzinfo=UTC)  # October 2 in New York.
    day30 = marked_lot(20, acquired=datetime(2026, 11, 1, 23, tzinfo=UTC))
    day31 = marked_lot(21, acquired=datetime(2026, 11, 2, 23, tzinfo=UTC))
    assert _returned_or_assert(
        "WashSaleMatcher(registry()).marked_external_lots",
        bind_call(
            _returned_or_assert(
                "WashSaleMatcher", bind_call(WashSaleMatcher, registry())
            ).marked_external_lots,
            sale(1, ts=sold),
            (day30, day31),
        ),
    ) == (day30,)


@pytest.mark.parametrize(
    "case", ["buy", "mutable", "duplicate", "unknown", "forged_lot", "forged_sale"]
)
def test_TX_marked_awareness_refuses_invalid_evidence(case: str) -> None:
    lot = marked_lot(20)
    trade = sale(1)
    lots: tuple[TaxLot, ...] = (lot,)
    if case == "buy":
        trade = buy(1)
    elif case == "mutable":
        lots = cast(tuple[TaxLot, ...], [lot])
    elif case == "duplicate":
        lots = (lot, lot)
    elif case == "unknown":
        lots = (marked_lot(20, symbol="ZZZ"),)
    elif case == "forged_lot":
        lots = (lot.model_copy(update={"qty": 0}),)
    else:
        trade = trade.model_copy(update={"qty": 0})
    message = "TX: external marked lot awareness cannot be validated"
    if case in {"buy", "mutable"}:
        message = "TX: sale awareness requires SELL and immutable marked lots"
    elif case == "duplicate":
        message = "TX: duplicate external marked lot"
    elif case == "unknown":
        message = "Symbol is absent from the instrument allowlist"
    with exact_tax_error(message):
        WashSaleMatcher(registry()).marked_external_lots(trade, lots)


def test_cmp_02_same_time_replacements_have_stable_share_priority() -> None:
    earlier_id = buy(2, qty=1, account="ira")
    later_id = buy(3, qty=1, account="other")
    rows = _returned_or_assert(
        "WashSaleMatcher(registry()).adjustments",
        bind_call(
            _returned_or_assert(
                "WashSaleMatcher", bind_call(WashSaleMatcher, registry())
            ).adjustments,
            (later_id, sale(1, qty=1), earlier_id),
            ACCOUNTS,
        ),
    )
    assert len(rows) == 1
    assert (
        _first_row(rows, "rows").replacement_trade_id == earlier_id.trade_id
        and _first_row(rows, "rows").permanent_loss
    )


def test_cmp_02_partial_replacements_cannot_overallocate_remaining_loss() -> None:
    rows = _returned_or_assert(
        "WashSaleMatcher(registry()).adjustments",
        bind_call(
            _returned_or_assert(
                "WashSaleMatcher", bind_call(WashSaleMatcher, registry())
            ).adjustments,
            (
                sale(1, qty=3, loss=Decimal("6")),
                buy(2, qty=1),
                buy(3, qty=5, ts=NOW + timedelta(days=1)),
            ),
            ACCOUNTS,
        ),
    )
    assert [(row.qty, row.disallowed_loss) for row in rows] == [
        (1, Decimal("2")),
        (2, Decimal("4")),
    ]


def test_cmp_02_fifo_disposal_spanning_purchases_keeps_only_retained_shares() -> None:
    rows = _returned_or_assert(
        "WashSaleMatcher(registry()).adjustments",
        bind_call(
            _returned_or_assert(
                "WashSaleMatcher", bind_call(WashSaleMatcher, registry())
            ).adjustments,
            (
                buy(1, qty=2, account="tax", ts=NOW - timedelta(days=3)),
                buy(2, qty=2, account="tax", ts=NOW - timedelta(days=2)),
                sale(3, qty=3, loss=Decimal(0), held_from=None),
                sale(4, account="other", qty=1, loss=Decimal("4"), ts=NOW + timedelta(days=1)),
            ),
            ACCOUNTS,
        ),
    )
    assert len(rows) == 1
    assert _first_row(rows, "rows").replacement_trade_id == UUID(int=2)
    assert _first_row(rows, "rows").qty == 1 and _first_row(
        rows, "rows"
    ).disallowed_loss == Decimal("4")


def test_cmp_02_one_execution_with_gain_and_loss_slices_has_only_a_loss_snapshot() -> None:
    loss = sale(3, qty=1, price=Decimal("10"), loss=Decimal("5"), origin=UUID(int=1))
    gain = sale(
        4,
        qty=1,
        price=Decimal("10"),
        loss=Decimal(0),
        origin=UUID(int=2),
        held_from=OLD + timedelta(days=1),
    )
    history = (
        buy(1, account="tax", qty=1, ts=OLD, price=Decimal("15")),
        buy(2, account="tax", qty=1, ts=OLD + timedelta(days=1), price=Decimal("5")),
        loss.model_copy(update={"execution_id": UUID(int=100)}),
        gain.model_copy(update={"execution_id": UUID(int=100)}),
    )
    matcher = _returned_or_assert("WashSaleMatcher", bind_call(WashSaleMatcher, registry()))
    ordered, _ = _returned_or_assert(
        "matcher._inputs", bind_call(matcher._inputs, history, ACCOUNTS)
    )
    loss_snapshots = _returned_or_assert(
        "matcher._survivors", bind_call(matcher._survivors, ordered)
    )
    assert set(loss_snapshots) == {loss.trade_id}
    assert loss_snapshots[loss.trade_id] == {UUID(int=1): 0, UUID(int=2): 0}
    assert (
        _returned_or_assert(
            "matcher.adjustments", bind_call(matcher.adjustments, history, ACCOUNTS)
        )
        == ()
    )


@pytest.mark.parametrize(
    "first,assigned,requested,expected",
    [(0, [(2, 4)], 3, ((0, 2), (4, 5))), (4, [(0, 2), (5, 6)], 2, ((4, 5), (6, 7)))],
)
def test_cmp_02_retained_share_ranges_skip_previous_matches_without_reusing_them(
    first: int,
    assigned: list[tuple[int, int]],
    requested: int,
    expected: tuple[tuple[int, int], ...],
) -> None:
    # Seven acquired shares; disposed prefixes and already washed ranges are unavailable.
    assert (
        _returned_or_assert(
            "_available_slices",
            bind_call(WashSaleMatcher._available_slices, first, 7, assigned, requested),
        )
        == expected
    )


@pytest.mark.parametrize("offset,expected", [(-31, 0), (-30, 100), (0, 100), (30, 100), (31, 0)])
def test_cmp_01_cmp_02_inclusive_day_30_and_31(offset: int, expected: int) -> None:
    rows = _returned_or_assert(
        "WashSaleMatcher(registry()).adjustments",
        bind_call(
            _returned_or_assert(
                "WashSaleMatcher", bind_call(WashSaleMatcher, registry())
            ).adjustments,
            (buy(2, ts=NOW + timedelta(days=offset)), sale(1)),
            ACCOUNTS,
        ),
    )
    assert sum(row.qty for row in rows) == expected


def test_cmp_02_partial_loss_does_not_absorb_unmatched_loss() -> None:
    rows = _returned_or_assert(
        "WashSaleMatcher(registry()).adjustments",
        bind_call(
            _returned_or_assert(
                "WashSaleMatcher", bind_call(WashSaleMatcher, registry())
            ).adjustments,
            (sale(1), buy(2, qty=10)),
            ACCOUNTS,
        ),
    )
    assert len(rows) == 1
    assert _first_row(rows, "rows").disallowed_loss == Decimal("10.00")
    assert _first_row(rows, "rows").cost_basis == Decimal("100.00")
    assert _first_row(rows, "rows").adjusted_basis == Decimal("110.00")
    exported = _returned_or_assert(
        "form_8949_rows", bind_call(WashSaleMatcher.form_8949_rows, rows)
    )
    assert _first_row(exported, "exported").proceeds == Decimal("90.00")
    assert _first_row(exported, "exported").adjustment == Decimal("10.00")
    assert _first_row(exported, "exported").gain_or_loss == 0
    assert _first_row(exported, "exported").code == "W"


def test_cmp_02_irs_publication_550_example_chronological_matching() -> None:
    acquired = datetime(2024, 9, 20, 16, tzinfo=UTC)
    sold = datetime(2025, 1, 3, 16, tzinfo=UTC)
    rows = _returned_or_assert(
        "WashSaleMatcher(registry()).adjustments",
        bind_call(
            _returned_or_assert(
                "WashSaleMatcher", bind_call(WashSaleMatcher, registry())
            ).adjustments,
            (
                buy(1, ts=acquired, price=Decimal("50.00"), account="tax"),
                buy(2, qty=50, ts=datetime(2024, 12, 13, 16, tzinfo=UTC), price=Decimal("55.00")),
                buy(3, qty=25, ts=datetime(2024, 12, 20, 16, tzinfo=UTC), price=Decimal("45.00")),
                sale(
                    4, ts=sold, price=Decimal("40.00"), loss=Decimal("1000.00"), held_from=acquired
                ),
            ),
            ACCOUNTS,
        ),
    )
    assert [row.qty for row in rows] == [50, 25]
    assert [row.disallowed_loss for row in rows] == [Decimal("500"), Decimal("250")]
    assert [row.adjusted_basis for row in rows] == [Decimal("3250"), Decimal("1375")]
    exported = _returned_or_assert(
        "form_8949_rows", bind_call(WashSaleMatcher.form_8949_rows, rows)
    )
    assert sum(row.adjustment for row in exported) == Decimal("750")
    assert sum(row.proceeds for row in exported) == Decimal("3000")
    assert sum(row.cost_basis for row in exported) == Decimal("3750")


@pytest.mark.parametrize("account", ["ira", "roth"])
def test_cmp_01_ira_roth_permanent_loss_no_basis_increase(account: str) -> None:
    row = _first_row(
        _returned_or_assert(
            "WashSaleMatcher(registry()).adjustments",
            bind_call(
                _returned_or_assert(
                    "WashSaleMatcher", bind_call(WashSaleMatcher, registry())
                ).adjustments,
                (sale(1), buy(2, account=account)),
                ACCOUNTS,
            ),
        ),
        "result",
    )
    assert row.permanent_loss
    assert row.adjusted_basis is None
    assert row.disallowed_loss == Decimal("100")


@pytest.mark.parametrize("account", ["ira", "roth"])
def test_cmp_02_ira_roth_loss_sales_have_no_taxable_loss_deduction(account: str) -> None:
    assert (
        _returned_or_assert(
            "WashSaleMatcher(registry()).adjustments",
            bind_call(
                _returned_or_assert(
                    "WashSaleMatcher", bind_call(WashSaleMatcher, registry())
                ).adjustments,
                (sale(1, account=account), buy(2)),
                ACCOUNTS,
            ),
        )
        == ()
    )


def test_cmp_01_identical_group_and_drip_other_accounts() -> None:
    rows = _returned_or_assert(
        "WashSaleMatcher(registry(grouped=True)).adjustments",
        bind_call(
            _returned_or_assert(
                "WashSaleMatcher", bind_call(WashSaleMatcher, registry(grouped=True))
            ).adjustments,
            (sale(1), buy(2, qty=25, symbol="BBB", drip=True), buy(3, symbol="CCC")),
            ACCOUNTS,
        ),
    )
    assert len(rows) == 1
    assert _first_row(rows, "rows").replacement_trade_id == UUID(int=2)
    assert _first_row(rows, "rows").qty == 25


def test_cmp_02_loss_lot_cannot_replace_its_own_disposed_shares() -> None:
    acquired = NOW - timedelta(days=10)
    original = buy(1, account="tax", ts=acquired)
    loss = sale(2, held_from=acquired, origin=original.trade_id)
    assert (
        _returned_or_assert(
            "WashSaleMatcher(registry()).adjustments",
            bind_call(
                _returned_or_assert(
                    "WashSaleMatcher", bind_call(WashSaleMatcher, registry())
                ).adjustments,
                (loss, original),
                ACCOUNTS,
            ),
        )
        == ()
    )


def test_cmp_02_retained_shares_of_original_purchase_can_replace_sold_slice() -> None:
    acquired = NOW - timedelta(days=10)
    rows = _returned_or_assert(
        "WashSaleMatcher(registry()).adjustments",
        bind_call(
            _returned_or_assert(
                "WashSaleMatcher", bind_call(WashSaleMatcher, registry())
            ).adjustments,
            (
                buy(1, account="tax", ts=acquired),
                sale(2, qty=50, loss=Decimal("50"), held_from=acquired),
            ),
            ACCOUNTS,
        ),
    )
    assert len(rows) == 1
    assert _first_row(rows, "rows").qty == 50


def test_cmp_02_disposed_before_loss_purchase_is_not_available() -> None:
    acquired = NOW - timedelta(days=10)
    rows = _returned_or_assert(
        "WashSaleMatcher(registry()).adjustments",
        bind_call(
            _returned_or_assert(
                "WashSaleMatcher", bind_call(WashSaleMatcher, registry())
            ).adjustments,
            (
                buy(1, ts=acquired),
                sale(
                    2,
                    account="other",
                    loss=Decimal(0),
                    ts=NOW - timedelta(days=5),
                    held_from=acquired,
                ),
                sale(3),
            ),
            ACCOUNTS,
        ),
    )
    assert rows == ()


def test_cmp_02_later_disposal_does_not_erase_prior_valid_match() -> None:
    rows = _returned_or_assert(
        "WashSaleMatcher(registry()).adjustments",
        bind_call(
            _returned_or_assert(
                "WashSaleMatcher", bind_call(WashSaleMatcher, registry())
            ).adjustments,
            (
                sale(1),
                buy(2, ts=NOW + timedelta(days=1)),
                sale(
                    3, account="other", loss=Decimal(0), ts=NOW + timedelta(days=2), held_from=None
                ),
            ),
            ACCOUNTS,
        ),
    )
    assert len(rows) == 1
    assert _first_row(rows, "rows").replacement_trade_id == UUID(int=2)


def test_cmp_02_shared_capacity_does_not_reuse_retained_previously_matched_shares() -> None:
    acquired = NOW - timedelta(days=1)
    rows = _returned_or_assert(
        "WashSaleMatcher(registry()).adjustments",
        bind_call(
            _returned_or_assert(
                "WashSaleMatcher", bind_call(WashSaleMatcher, registry())
            ).adjustments,
            (
                buy(1, ts=acquired),
                sale(2, qty=75, loss=Decimal("75")),
                sale(
                    3,
                    qty=25,
                    account="other",
                    loss=Decimal(0),
                    ts=NOW + timedelta(days=1),
                    held_from=acquired,
                ),
                sale(4, ts=NOW + timedelta(days=2)),
            ),
            ACCOUNTS,
        ),
    )
    assert [row.qty for row in rows] == [75, 25]
    assert sum(row.qty for row in rows) == 100
    assert sum(row.disallowed_loss for row in rows) == 100


def test_cmp_02_multiple_loss_sales_exhaust_replacement_capacity() -> None:
    rows = _returned_or_assert(
        "WashSaleMatcher(registry()).adjustments",
        bind_call(
            _returned_or_assert(
                "WashSaleMatcher", bind_call(WashSaleMatcher, registry())
            ).adjustments,
            (
                sale(1),
                sale(2, ts=NOW + timedelta(days=1)),
                buy(3, qty=150, ts=NOW + timedelta(days=2)),
            ),
            ACCOUNTS,
        ),
    )
    assert [row.qty for row in rows] == [100, 50]
    assert [row.disallowed_loss for row in rows] == [Decimal("100"), Decimal("50")]


def test_cmp_02_micro_loss_proportions_and_full_residual_are_exact() -> None:
    rows = _returned_or_assert(
        "WashSaleMatcher(registry()).adjustments",
        bind_call(
            _returned_or_assert(
                "WashSaleMatcher", bind_call(WashSaleMatcher, registry())
            ).adjustments,
            (
                sale(1, qty=3, loss=Decimal("1.000001")),
                buy(2, qty=1),
                buy(3, qty=1),
                buy(4, qty=1),
                buy(5),
            ),
            ACCOUNTS,
        ),
    )
    assert [row.disallowed_loss for row in rows] == [
        Decimal("0.333333"),
        Decimal("0.333334"),
        Decimal("0.333334"),
    ]
    assert sum(row.disallowed_loss for row in rows) == Decimal("1.000001")


def test_r_02_cmp_02_loss_smaller_than_micro_allocation_fails_typed() -> None:
    with exact_tax_error("Wash loss allocation is below supported micro-unit precision"):
        WashSaleMatcher(registry()).adjustments(
            (sale(1, qty=100, loss=Decimal("0.000001")), buy(2, qty=1)), ACCOUNTS
        )


def test_r_04_cmp_02_ambient_decimal_precision_cannot_change_matching() -> None:
    matcher = _returned_or_assert("WashSaleMatcher", bind_call(WashSaleMatcher, registry()))
    history = (sale(1, qty=3, loss=Decimal("1.000001")), buy(2, qty=2))
    expected = _returned_or_assert(
        "matcher.adjustments", bind_call(matcher.adjustments, history, ACCOUNTS)
    )
    with localcontext() as context:
        context.prec = 2
        assert (
            _returned_or_assert(
                "matcher.adjustments", bind_call(matcher.adjustments, history, ACCOUNTS)
            )
            == expected
        )
        assert (
            _first_row(
                _returned_or_assert(
                    "matcher.form_8949_rows", bind_call(matcher.form_8949_rows, expected)
                ),
                "result",
            ).gain_or_loss
            == 0
        )


def test_r_05_cmp_02_holding_period_tacking_uses_calendar_days_across_dst() -> None:
    ny = ZoneInfo("America/New_York")
    acquired = datetime(2026, 10, 15, 0, 30, tzinfo=ny).astimezone(UTC)
    sold = datetime(2026, 11, 4, 0, 30, tzinfo=ny).astimezone(UTC)
    replacement = datetime(2026, 11, 5, 0, 30, tzinfo=ny).astimezone(UTC)
    row = _first_row(
        _returned_or_assert(
            "WashSaleMatcher(registry()).adjustments",
            bind_call(
                _returned_or_assert(
                    "WashSaleMatcher", bind_call(WashSaleMatcher, registry())
                ).adjustments,
                (sale(1, ts=sold, held_from=acquired), buy(2, ts=replacement)),
                ACCOUNTS,
            ),
        ),
        "result",
    )
    assert _returned_or_assert("trade_day", bind_call(trade_day, row.holding_period_start)) == date(
        2026, 10, 16
    )
    assert row.holding_period_start.astimezone(ny).hour == 0


def test_r_05_cmp_02_utc_midnight_window_uses_new_york_trade_date() -> None:
    assert _returned_or_assert(
        "trade_day", bind_call(trade_day, datetime(2026, 10, 2, 1, tzinfo=UTC))
    ) == date(2026, 10, 1)


@given(
    qty=st.integers(1, 10000),
    replacement_qty=st.integers(1, 10000),
    loss_micro=st.integers(10000, 10000000),
)
def test_r_03_r_04_cmp_02_property_partial_matches_are_proportional_and_deterministic(
    qty: int, replacement_qty: int, loss_micro: int
) -> None:
    matcher = _returned_or_assert("WashSaleMatcher", bind_call(WashSaleMatcher, registry()))
    loss = Decimal(loss_micro) / 1000000
    history = (sale(1, qty=qty, loss=loss), buy(2, qty=replacement_qty))
    rows = _returned_or_assert(
        "matcher.adjustments", bind_call(matcher.adjustments, history, ACCOUNTS)
    )
    assert rows == _returned_or_assert(
        "matcher.adjustments", bind_call(matcher.adjustments, tuple(reversed(history)), ACCOUNTS)
    )
    assert sum(row.qty for row in rows) == min(qty, replacement_qty)
    expected_micro = loss_micro * min(qty, replacement_qty) // qty
    assert sum(row.disallowed_loss for row in rows) == Decimal(expected_micro) / 1000000
    assert sum(row.disallowed_loss for row in rows) <= loss


@pytest.mark.parametrize("bad_price", [Decimal("9.001"), Decimal("NaN"), Decimal(0), 9.0, "9.00"])
def test_r_13_cmp_02_execution_price_requires_decimal_cents(bad_price: object) -> None:
    raised_error: Exception | None = None
    try:
        TradeRecord.model_validate({**buy(1).model_dump(), "price": bad_price})
    except Exception as caught:
        raised_error = caught
    assert isinstance(raised_error, ValidationError), "expected ValidationError, got " + (
        "no error" if raised_error is None else f"{type(raised_error).__name__}: {raised_error}"
    )


@pytest.mark.parametrize("bad_qty", [True, 1.0, "1", 0, -1])
def test_r_01_cmp_02_quantity_is_strict_positive_integer(bad_qty: object) -> None:
    raised_error_2: Exception | None = None
    try:
        TradeRecord.model_validate({**buy(1).model_dump(), "qty": bad_qty})
    except Exception as caught:
        raised_error_2 = caught
    assert isinstance(raised_error_2, ValidationError), "expected ValidationError, got " + (
        "no error"
        if raised_error_2 is None
        else f"{type(raised_error_2).__name__}: {raised_error_2}"
    )


def test_r_04_cmp_02_fractional_cent_tax_basis_is_preserved() -> None:
    lot = TaxLot(
        lot_id=UUID(int=1),
        account_id="tax",
        symbol="AAA",
        qty=3,
        acquired_at=OLD,
        cost_basis=Decimal("10.333333"),
        funding_settlement_date=date(2026, 7, 1),
    )
    assert lot.cost_basis == Decimal("10.333333")


def test_r_02_cmp_02_tax_lot_preserves_actual_date_and_explicit_tacked_start() -> None:
    lot = TaxLot(
        lot_id=UUID(int=1),
        account_id="tax",
        symbol="AAA",
        qty=3,
        acquired_at=NOW - timedelta(days=10),
        cost_basis=Decimal("10.333333"),
        acquisition_trade_id=UUID(int=2),
        holding_period_start=OLD,
    )
    assert lot.acquired_at == NOW - timedelta(days=10)
    assert lot.holding_period_start == OLD
    assert TaxLot.model_validate(lot) == lot
    same_start = lot.model_copy(
        update={"holding_period_start": lot.acquired_at, "acquisition_trade_id": None}
    )
    assert TaxLot.model_validate(same_start).holding_period_start == lot.acquired_at


@pytest.mark.parametrize(
    "changes",
    [
        {"holding_period_start": NOW + timedelta(days=1)},
        {"holding_period_start": OLD, "acquisition_trade_id": None},
        {"holding_period_start": datetime(2026, 7, 1)},
    ],
)
def test_r_02_r_05_cmp_02_tax_lot_rejects_future_unidentified_or_naive_tacking(
    changes: dict[str, object],
) -> None:
    lot = TaxLot(
        lot_id=UUID(int=1),
        account_id="tax",
        symbol="AAA",
        qty=1,
        acquired_at=NOW,
        cost_basis=Decimal("10.00"),
    )
    raised_error_3: Exception | None = None
    try:
        TaxLot.model_validate(lot.model_copy(update=changes))
    except Exception as caught:
        raised_error_3 = caught
    assert isinstance(raised_error_3, ValidationError), "expected ValidationError, got " + (
        "no error"
        if raised_error_3 is None
        else f"{type(raised_error_3).__name__}: {raised_error_3}"
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"side": Side.BUY},
        {"holding_period_start": None},
        {"holding_period_start": NOW + timedelta(days=1)},
    ],
)
def test_r_02_cmp_02_loss_sale_requires_consistent_holding_evidence(
    changes: dict[str, object],
) -> None:
    raised_error_4: Exception | None = None
    try:
        TradeRecord.model_validate({**sale(1).model_dump(), **changes})
    except Exception as caught:
        raised_error_4 = caught
    assert isinstance(raised_error_4, ValidationError), "expected ValidationError, got " + (
        "no error"
        if raised_error_4 is None
        else f"{type(raised_error_4).__name__}: {raised_error_4}"
    )


def test_r_02_cmp_02_buy_cannot_reference_disposal_and_drip_is_buy_only() -> None:
    raised_error_5: Exception | None = None
    try:
        TradeRecord.model_validate({**buy(1).model_dump(), "acquisition_trade_id": UUID(int=2)})
    except Exception as caught:
        raised_error_5 = caught
    assert isinstance(raised_error_5, ValidationError), "expected ValidationError, got " + (
        "no error"
        if raised_error_5 is None
        else f"{type(raised_error_5).__name__}: {raised_error_5}"
    )
    assert re.search("acquisition reference", str(raised_error_5)), (
        f"ValidationError message {str(raised_error_5)!r} does not match "
        + repr("acquisition reference")
    )

    raised_error_6: Exception | None = None
    try:
        TradeRecord.model_validate({**sale(1).model_dump(), "is_drip": True})
    except Exception as caught:
        raised_error_6 = caught
    assert isinstance(raised_error_6, ValidationError), "expected ValidationError, got " + (
        "no error"
        if raised_error_6 is None
        else f"{type(raised_error_6).__name__}: {raised_error_6}"
    )
    assert re.search("DRIP", str(raised_error_6)), (
        f"ValidationError message {str(raised_error_6)!r} does not match " + repr("DRIP")
    )


@pytest.mark.parametrize("changes", [{"qty": True}, {"price": Decimal("9.001")}, {"side": "FAKE"}])
def test_r_02_cmp_02_forged_trade_models_fail_typed(changes: dict[str, object]) -> None:
    forged = buy(1).model_copy(update=changes)
    raised_error_7: Exception | None = None
    try:
        WashSaleMatcher(registry()).adjustments((forged,), ACCOUNTS)
    except Exception as caught:
        raised_error_7 = caught
    assert isinstance(raised_error_7, DataIntegrityError), "expected DataIntegrityError, got " + (
        "no error"
        if raised_error_7 is None
        else f"{type(raised_error_7).__name__}: {raised_error_7}"
    )


def test_r_02_cmp_02_invalid_history_ownership_ids_and_symbol_fail_typed() -> None:
    matcher = _returned_or_assert("WashSaleMatcher", bind_call(WashSaleMatcher, registry()))
    for history, accounts in (
        ((buy(1), buy(1)), ACCOUNTS),
        ((buy(1, account="unknown"),), ACCOUNTS),
        ((buy(1, symbol="ZZZ"),), ACCOUNTS),
        ((buy(1),), (*ACCOUNTS, ACCOUNTS[0])),
        ((buy(1),), (ACCOUNTS[0].model_copy(update={"tax_status": "FAKE"}),)),
    ):
        raised_error_13: Exception | None = None
        try:
            matcher.adjustments(history, accounts)
        except Exception as caught:
            raised_error_13 = caught
        assert isinstance(raised_error_13, DataIntegrityError), (
            "expected DataIntegrityError, got "
            + (
                "no error"
                if raised_error_13 is None
                else f"{type(raised_error_13).__name__}: {raised_error_13}"
            )
        )

    raised_error_8: Exception | None = None
    try:
        matcher.adjustments(cast(tuple[TradeRecord, ...], [buy(1)]), ACCOUNTS)
    except Exception as caught:
        raised_error_8 = caught
    assert isinstance(raised_error_8, DataIntegrityError), "expected DataIntegrityError, got " + (
        "no error"
        if raised_error_8 is None
        else f"{type(raised_error_8).__name__}: {raised_error_8}"
    )

    raised_error_9: Exception | None = None
    try:
        matcher.adjustments((), cast(tuple[ExternalAccount, ...], list(ACCOUNTS)))
    except Exception as caught:
        raised_error_9 = caught
    assert isinstance(raised_error_9, DataIntegrityError), "expected DataIntegrityError, got " + (
        "no error"
        if raised_error_9 is None
        else f"{type(raised_error_9).__name__}: {raised_error_9}"
    )


def test_r_02_cmp_02_disposal_origin_wrong_account_missing_and_oversized_fail_typed() -> None:
    acquired = NOW - timedelta(days=5)
    original = buy(1, account="tax", ts=acquired)
    matcher = _returned_or_assert("WashSaleMatcher", bind_call(WashSaleMatcher, registry()))
    for history in (
        (sale(2, origin=UUID(int=99)),),
        (original, sale(2, account="other", origin=original.trade_id)),
        (original, sale(2, origin=original.trade_id, held_from=NOW - timedelta(days=1))),
        (original, sale(2, qty=101, origin=original.trade_id, held_from=acquired)),
        (original, buy(3, account="tax", ts=acquired), sale(2, held_from=acquired)),
    ):
        raised_error_14: Exception | None = None
        try:
            matcher.adjustments(history, ACCOUNTS)
        except Exception as caught:
            raised_error_14 = caught
        assert isinstance(raised_error_14, DataIntegrityError), (
            "expected DataIntegrityError, got "
            + (
                "no error"
                if raised_error_14 is None
                else f"{type(raised_error_14).__name__}: {raised_error_14}"
            )
        )


def test_cmp_02_explicit_origin_can_supply_tacked_earlier_holding_start() -> None:
    acquired = NOW - timedelta(days=5)
    original = buy(1, account="tax", ts=acquired)
    rows = _returned_or_assert(
        "WashSaleMatcher(registry()).adjustments",
        bind_call(
            _returned_or_assert(
                "WashSaleMatcher", bind_call(WashSaleMatcher, registry())
            ).adjustments,
            (original, sale(2, held_from=OLD, origin=original.trade_id), buy(3)),
            ACCOUNTS,
        ),
    )
    assert _first_row(rows, "rows").acquired_date == _returned_or_assert(
        "trade_day", bind_call(trade_day, acquired)
    )
    assert _returned_or_assert(
        "trade_day", bind_call(trade_day, _first_row(rows, "rows").holding_period_start)
    ) == _returned_or_assert("trade_day", bind_call(trade_day, OLD))


def test_r_02_cmp_02_registry_ingress_forgery_and_unexpected_fault_are_typed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with exact_tax_error("Wash matcher requires an explicit instrument registry"):
        WashSaleMatcher(cast(InstrumentRegistry, None))

    def fault(_: InstrumentRegistry) -> InstrumentRegistry:
        raise RuntimeError("registry failure")

    monkeypatch.setattr(InstrumentRegistry, "validated_copy", fault)
    with exact_tax_error("Cannot verify wash-sale registry"):
        WashSaleMatcher(registry())


def test_r_02_cmp_02_matching_unexpected_fault_is_typed(monkeypatch: pytest.MonkeyPatch) -> None:
    matcher = _returned_or_assert("WashSaleMatcher", bind_call(WashSaleMatcher, registry()))

    def fault(_: tuple[TradeRecord, ...]) -> dict[UUID, dict[UUID, int]]:
        raise RuntimeError("inventory failure")

    monkeypatch.setattr(matcher, "_survivors", fault)
    with exact_tax_error("Cannot verify wash-sale matching evidence"):
        matcher.adjustments((sale(1), buy(2)), ACCOUNTS)


def test_r_02_cmp_02_tied_disposal_without_original_metadata_is_unverifiable() -> None:
    with exact_tax_error("Tied BUY/SELL execution requires original-lot metadata"):
        WashSaleMatcher(registry()).adjustments(
            (buy(1, account="tax"), sale(2, loss=Decimal(0), held_from=None)), ACCOUNTS
        )


def test_r_02_cmp_02_adjustment_helper_cannot_guess_missing_holding_period() -> None:
    forged = sale(1).model_copy(update={"holding_period_start": None})
    with exact_tax_error("Loss sale lacks holding-period metadata"):
        WashSaleMatcher._adjustment(forged, buy(2), 1, Decimal("1"), {"other": TaxStatus.TAXABLE})


def test_r_02_cmp_02_exporter_revalidates_and_rejects_duplicate_slices() -> None:
    row = adjustment()
    with exact_tax_error("Form 8949 evidence repeats a loss/replacement slice"):
        WashSaleMatcher.form_8949_rows((row, row))
    with exact_tax_error("Form 8949 evidence must be an immutable tuple"):
        WashSaleMatcher.form_8949_rows(cast(tuple[WashAdjustment, ...], [row]))
    with exact_tax_error("Cannot verify Form 8949 wash-sale evidence"):
        WashSaleMatcher.form_8949_rows(
            (row.model_copy(update={"disallowed_loss": Decimal("999")}),)
        )
    assert (
        _returned_or_assert("form_8949_rows", bind_call(WashSaleMatcher.form_8949_rows, ())) == ()
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"cost_basis": Decimal("1")},
        {"acquired_date": date(2030, 1, 1)},
        {"permanent_loss": True},
        {"adjusted_basis": None},
        {"adjusted_basis": Decimal("100")},
    ],
)
def test_r_02_cmp_02_wash_adjustment_internal_totals_are_checked(
    changes: dict[str, object],
) -> None:
    raised_error_10: Exception | None = None
    try:
        WashAdjustment.model_validate({**adjustment().model_dump(), **changes})
    except Exception as caught:
        raised_error_10 = caught
    assert isinstance(raised_error_10, ValidationError), "expected ValidationError, got " + (
        "no error"
        if raised_error_10 is None
        else f"{type(raised_error_10).__name__}: {raised_error_10}"
    )


def test_r_02_cmp_02_form_8949_model_checks_totals_and_dates() -> None:
    row = _first_row(
        _returned_or_assert(
            "form_8949_rows", bind_call(WashSaleMatcher.form_8949_rows, (adjustment(),))
        ),
        "result",
    )
    raised_error_11: Exception | None = None
    try:
        Form8949Row.model_validate({**row.model_dump(), "gain_or_loss": Decimal("1")})
    except Exception as caught:
        raised_error_11 = caught
    assert isinstance(raised_error_11, ValidationError), "expected ValidationError, got " + (
        "no error"
        if raised_error_11 is None
        else f"{type(raised_error_11).__name__}: {raised_error_11}"
    )

    raised_error_12: Exception | None = None
    try:
        Form8949Row.model_validate({**row.model_dump(), "date_acquired": date(2030, 1, 1)})
    except Exception as caught:
        raised_error_12 = caught
    assert isinstance(raised_error_12, ValidationError), "expected ValidationError, got " + (
        "no error"
        if raised_error_12 is None
        else f"{type(raised_error_12).__name__}: {raised_error_12}"
    )


@pytest.mark.parametrize(
    "case,message",
    [
        ("mutable_trades", "Wash-sale evidence must be immutable tuples"),
        ("mutable_accounts", "Wash-sale evidence must be immutable tuples"),
        ("duplicate_accounts", "Tax account identifiers must be unique"),
        ("duplicate_trades", "Executed trade identifiers must be unique"),
        ("unknown_owner", "Executed trade ownership/tax status is unknown"),
        (
            "execution_slices",
            "Disposal execution slices differ in account, symbol, timestamp or price",
        ),
        ("unavailable_origin", "SELL references an unavailable original purchase"),
        ("wrong_owner_origin", "SELL references an unavailable original purchase"),
        ("later_holding", "SELL holding-period evidence disagrees with purchase"),
        ("ambiguous_origin", "SELL original purchase is ambiguous; supply its ID"),
        ("oversell", "SELL exceeds verified original-purchase inventory"),
    ],
)
def test_cmp_02_refusal_audit_identifies_the_exact_evidence_fault(case: str, message: str) -> None:
    acquired = NOW - timedelta(days=5)
    original = buy(1, account="tax", ts=acquired)
    loss = sale(2, held_from=acquired, origin=original.trade_id)
    history: tuple[TradeRecord, ...] = (original, loss)
    accounts: tuple[ExternalAccount, ...] = ACCOUNTS
    if case == "mutable_trades":
        history = cast(tuple[TradeRecord, ...], list(history))
    elif case == "mutable_accounts":
        accounts = cast(tuple[ExternalAccount, ...], list(accounts))
    elif case == "duplicate_accounts":
        accounts = (*accounts, accounts[0])
    elif case == "duplicate_trades":
        history = (original, original)
    elif case == "unknown_owner":
        history = (buy(1, account="unknown"),)
    elif case == "execution_slices":
        history = (sale(2, price=Decimal("9")), sale(3, price=Decimal("8")))
        history = tuple(row.model_copy(update={"execution_id": UUID(int=100)}) for row in history)
    elif case == "unavailable_origin":
        history = (sale(2, origin=UUID(int=99)),)
    elif case == "wrong_owner_origin":
        history = (original, sale(2, account="other", origin=original.trade_id))
    elif case == "later_holding":
        history = (original, sale(2, origin=original.trade_id, held_from=NOW - timedelta(days=1)))
    elif case == "ambiguous_origin":
        history = (original, buy(3, account="tax", ts=acquired), sale(2, held_from=acquired))
    elif case == "oversell":
        history = (original, sale(2, qty=101, held_from=acquired, origin=original.trade_id))
    with exact_tax_error(message):
        WashSaleMatcher(registry()).adjustments(history, accounts)


@pytest.mark.skipif(
    not hasattr(time, "tzset"), reason="Changing process local timezone requires POSIX tzset"
)
def test_cmp_02_tacked_utc_instant_at_date_limit_is_independent_of_host_timezone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    last_instant = datetime(9999, 12, 31, 23, 59, tzinfo=UTC)
    loss = sale(1, ts=last_instant, held_from=last_instant, qty=1, loss=Decimal("1"))
    replacement = buy(2, ts=last_instant, qty=1)
    tzset = cast(Callable[[], None], vars(time)["tzset"])
    try:
        with monkeypatch.context() as patch:
            patch.setenv("TZ", "TEST-14")
            tzset()
            assert os.environ["TZ"] == "TEST-14"
            row = _first_row(
                _returned_or_assert(
                    "WashSaleMatcher(registry()).adjustments",
                    bind_call(
                        _returned_or_assert(
                            "WashSaleMatcher", bind_call(WashSaleMatcher, registry())
                        ).adjustments,
                        (loss, replacement),
                        ACCOUNTS,
                    ),
                ),
                "result",
            )
            assert row.holding_period_start == last_instant
            assert row.holding_period_start.tzinfo is UTC
            assert row.disallowed_loss == Decimal("1") and row.adjusted_basis == Decimal("11")
    finally:
        tzset()


def test_cmp_02_accepted_padded_loss_keeps_its_existing_wash_audit_identity() -> None:
    row = _returned_or_assert(
        "_adjustment",
        bind_call(
            WashSaleMatcher._adjustment,
            sale(1),
            buy(2),
            1,
            Decimal("1." + "0" * 120),
            {"other": TaxStatus.TAXABLE},
        ),
    )
    assert (row.proceeds, row.cost_basis, row.disallowed_loss, row.adjusted_basis) == (
        Decimal("9"),
        Decimal("10"),
        Decimal("1"),
        Decimal("11"),
    )
    # Frozen accepted 09a713b audit record: retries must retain the same evidence identity.
    assert hashlib.sha256(canonical_bytes(row)).hexdigest() == (
        "a60a51d22bb25688176ee57c36ebbcb1f8dbf1ae5c41691134732476924fecfa"
    )


def test_cmp_02_accepted_padded_8949_slice_keeps_its_existing_audit_identity() -> None:
    evidence = WashAdjustment.model_validate(
        adjustment().model_copy(
            update={
                "proceeds": Decimal("900." + "0" * 120),
                "cost_basis": Decimal("1000." + "0" * 120),
                "disallowed_loss": Decimal("100.00"),
            }
        )
    )
    row = _first_row(
        _returned_or_assert(
            "form_8949_rows", bind_call(WashSaleMatcher.form_8949_rows, (evidence,))
        ),
        "result",
    )
    assert (row.proceeds, row.cost_basis, row.adjustment, row.gain_or_loss) == (
        Decimal("900"),
        Decimal("1000"),
        Decimal("100"),
        Decimal("0"),
    )
    assert row.code == "W" and row.loss_trade_id == evidence.loss_trade_id
    # Frozen accepted 09a713b Form 8949 evidence, including its exact serialized zero.
    assert hashlib.sha256(canonical_bytes(row)).hexdigest() == (
        "99b0be10ab1d3de68a6f9af94ec1a41b6f663defa7fef600c152a43e6e37dca3"
    )
