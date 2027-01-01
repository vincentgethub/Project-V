"""PR/RS/SZ: independent malformed evidence and reduction-only boundary gates."""

from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from backend.core.clock import FrozenClock
from backend.core.config import (
    RelativeStrengthConfig,
    Settings,
    SizingConfig,
    YamlConfig,
    load_yaml_config,
)
from backend.core.errors import DataIntegrityError
from backend.data.market_calendar import MarketCalendar
from backend.domain.instruments import InstrumentRegistry
from backend.domain.models import OpenOrder, ProtectiveStop, Side
from backend.risk.overlays import (
    confidence_multiplier,
    fit_open_risk,
    open_risk,
    volatility_multiplier,
)
from backend.risk.portfolio_sizing import PortfolioSizer
from backend.risk.relative_strength import SECTORS, assess, breadth_regime, relative_return
from backend.risk.risk_cro import ChiefRiskOfficer
from backend.tests.test_risk_cro import _market, _position, _proposal, _registry, _snapshot
from backend.tests.test_v_risk import series

D = Decimal
ROOT = Path(__file__).resolve().parents[2]


def test_CRO14_internal_entry_rule_still_requires_protection(
    clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    cro = ChiefRiskOfficer(Settings(), _registry(), MarketCalendar())
    checked = cro._risk(_proposal(clock), _snapshot(clock))
    monkeypatch.setattr(cro, "_risk", lambda *a: checked)
    forged = _proposal(clock).model_copy(update={"stop_price": None})
    with pytest.raises(DataIntegrityError, match="entry protection"):
        cro._rules(forged, _snapshot(clock), _market(clock), clock.now(), None, False)


@pytest.mark.parametrize("qty", [True, -1, 10**9 + 1])
def test_PR_untrusted_base_quantity_refused(clock: FrozenClock, qty: Any) -> None:
    with pytest.raises(DataIntegrityError):
        fit_open_risk(qty, _proposal(clock), _snapshot(clock), D("0.04"))


@pytest.mark.parametrize("cap", [True, D("NaN"), D("Infinity"), D("-0.01"), D("0.060001")])
def test_PR_untrusted_risk_cap_refused(clock: FrozenClock, cap: Any) -> None:
    with pytest.raises(DataIntegrityError):
        fit_open_risk(1, _proposal(clock), _snapshot(clock), cap)


def test_PR_risk_fit_cannot_mix_accounts_or_unprotected_exit(clock: FrozenClock) -> None:
    with pytest.raises(DataIntegrityError):
        fit_open_risk(1, _proposal(clock), _snapshot(clock, account_id="other"), D("0.04"))
    exit_proposal = _proposal(clock, side=Side.SELL, intent="EXIT", stop_price=None)
    with pytest.raises(DataIntegrityError):
        fit_open_risk(1, exit_proposal, _snapshot(clock), D("0.04"))


def test_PR_excess_and_unrelated_stops_cannot_create_negative_open_risk(clock: FrozenClock) -> None:
    snapshot = _snapshot(
        clock,
        positions={"MSFT": _position(2)},
        protective_stops=(
            ProtectiveStop(symbol="MSFT", qty=5, stop_price=D(90)),
            ProtectiveStop(symbol="MSFT", qty=1, stop_price=D(110)),
            ProtectiveStop(symbol="IBM", qty=10, stop_price=D(90)),
        ),
        open_orders=(
            OpenOrder(symbol="AAPL", side=Side.BUY, qty=2, limit_price=D(100)),
            OpenOrder(symbol="IBM", side=Side.SELL, qty=2, limit_price=D(100)),
        ),
    )
    assert open_risk(snapshot) == 220


@pytest.mark.parametrize("value", [True, D("NaN"), D("Infinity"), D(-1)])
def test_PR_bad_volatility_evidence_refused(value: Any) -> None:
    with pytest.raises(DataIntegrityError):
        volatility_multiplier(value, D("0.16"))
    with pytest.raises(DataIntegrityError):
        volatility_multiplier(D("0.16"), value)


@pytest.mark.parametrize("value", [True, D("NaN"), D(-1), D("10.000001")])
def test_SZ_bad_score_refused_even_when_sizing_is_off(value: Any) -> None:
    with pytest.raises(DataIntegrityError):
        confidence_multiplier(value, SizingConfig())


def test_RS_short_or_misaligned_endpoints_never_produce_rank() -> None:
    assert relative_return(series(1, 126), series(0)) is None
    shifted = tuple((day + timedelta(days=1), price) for day, price in series(1))
    with pytest.raises(DataIntegrityError, match="different completed sessions"):
        relative_return(shifted, series(0))


@pytest.mark.parametrize("case", ["duplicate", "list", "bound", "benchmark"])
def test_RS_invalid_universe_and_missing_benchmark_refused(case: str) -> None:
    registry = InstrumentRegistry.from_csv(ROOT / "config")
    mapping = {"SPY": series(0), "NVDA": series(1)}
    watchlist: Any = ("NVDA",)
    if case == "duplicate":
        watchlist = ("NVDA", "NVDA")
    elif case == "list":
        watchlist = ["NVDA"]
    elif case == "bound":
        mapping.update({f"fake{i}": series(0, 1) for i in range(1000)})
    else:
        mapping.pop("SPY")
    with pytest.raises(DataIntegrityError):
        assess("NVDA", mapping, watchlist, registry, RelativeStrengthConfig())


def test_RS_full_stock_percentile_and_short_optional_series() -> None:
    registry = InstrumentRegistry.from_csv(ROOT / "config")
    config = load_yaml_config(ROOT / "config/config.yaml", allowed_symbols=registry.symbols)
    watchlist = config.watchlist[:20]
    mapping = {name: series(i + 1) for i, name in enumerate(watchlist)}
    mapping.update({name: series(1) for name in SECTORS.values()})
    mapping["SPY"] = series(0)
    assert len(watchlist) == 20
    policy = RelativeStrengthConfig(min_stock_percentile=D(50))
    lowest = assess(watchlist[0], mapping, watchlist, registry, policy)
    highest = assess(watchlist[-1], mapping, watchlist, registry, policy)
    assert lowest.stock_percentile == 0 and lowest.multiplier == 0
    assert highest.stock_percentile == 100 and highest.multiplier == 1
    mapping["XLB"] = series(1, 126)
    mapping[watchlist[0]] = series(1, 126)
    mapping.pop("XLC")
    mapping.pop(watchlist[1])
    partial = assess("XLK", mapping, watchlist, registry, policy)
    assert partial.sector_rank is None and partial.stock_percentile is None
    assert assess("SPY", mapping, watchlist, registry, policy).multiplier == 1


@pytest.mark.parametrize("value", [True, D("NaN"), D(-1), D("1.000001"), None])
def test_RS_missing_or_invalid_breadth_refused_when_required(value: Any) -> None:
    with pytest.raises(DataIntegrityError):
        breadth_regime(True, value, True)


@pytest.mark.parametrize("spy, enabled", [(1, False), (True, 1)])
def test_RS_regime_flags_require_boolean_identity(spy: Any, enabled: Any) -> None:
    with pytest.raises(DataIntegrityError):
        breadth_regime(spy, None, enabled)


@pytest.mark.parametrize(
    "case",
    [
        "session",
        "short_spy",
        "missing_candidate",
        "auto",
        "short_watch",
        "zero_held",
        "correlated",
        "uncorrelated",
    ],
)
def test_PR_sizing_frame_boundary_and_fresh_holdings(clock: FrozenClock, case: str) -> None:
    registry = InstrumentRegistry.from_csv(ROOT / "config")
    policy = load_yaml_config(ROOT / "config/config.yaml", allowed_symbols=registry.symbols)
    rows = series(1, 260)
    mapping = {name: rows for name in (*policy.watchlist, "SPY")}
    session: Any = rows[-1][0]
    book = _snapshot(clock)
    if case == "session":
        session = "2025-09-17"
    elif case == "short_spy":
        mapping["SPY"] = rows[-199:]
    elif case == "missing_candidate":
        mapping.pop("NVDA")
    elif case == "short_watch":
        mapping["MSFT"] = rows[-49:]
    elif case in {"zero_held", "correlated", "uncorrelated"}:
        book = _snapshot(clock, positions={"MSFT": _position(int(case != "zero_held"))})
        if case == "uncorrelated":
            mapping["MSFT"] = tuple(
                (day, (D(100) + D(i * i) / 10000).quantize(D("0.01")))
                for i, (day, _) in enumerate(rows)
            )
    if case in {"session", "short_spy"}:
        with pytest.raises(DataIntegrityError):
            PortfolioSizer(mapping, mapping, registry, policy, session)
        return
    frame = PortfolioSizer(mapping, mapping, registry, policy, session)
    if case in {"missing_candidate", "auto"}:
        with pytest.raises(DataIntegrityError):
            frame.assess("NVDA", D(8), 40, book, auto=None if case == "auto" else False)  # type: ignore[arg-type]
        return
    result = frame.assess("NVDA", D(8), 40, book, auto=False)
    assert result.factors.qty == (30 if case == "correlated" else 40)
    assert frame.assess("NVDA", D(8), 40, book, auto=False) == result


@pytest.mark.parametrize(
    "action, expected", [("annotate", 40), ("half_size", 20), ("no_new_entries", 0)]
)
def test_RS_breadth_only_reduces_automatic_risk_off_entries(
    clock: FrozenClock, action: str, expected: int
) -> None:
    registry = InstrumentRegistry.from_csv(ROOT / "config")
    base = load_yaml_config(ROOT / "config/config.yaml", allowed_symbols=registry.symbols)
    policy = YamlConfig.model_validate(
        {**base.model_dump(), "rs": {"use_breadth": True}, "regime_filter": {"auto": action}}
    )
    rows = series(0, 260)
    mapping = {name: rows for name in (*policy.watchlist, "SPY")}
    frame = PortfolioSizer(mapping, mapping, registry, policy, rows[-1][0])
    assert frame.assess("NVDA", D(8), 40, _snapshot(clock), auto=True).factors.qty == expected
    assert frame.assess("NVDA", D(8), 40, _snapshot(clock), auto=False).factors.qty == 40


_B94_STOCKS = (
    "AAPL",
    "MSFT",
    "NVDA",
    "JNJ",
    "JPM",
    "AMZN",
    "GOOGL",
    "META",
    "AVGO",
    "ORCL",
    "COST",
    "WMT",
    "PG",
    "XOM",
    "CVX",
    "UNH",
    "ABBV",
    "HD",
    "CAT",
    "KO",
    "QQQ",
)


def _b94_registry() -> InstrumentRegistry:
    return InstrumentRegistry.from_csv(ROOT / "config")


def _b94_prices(sectors: bool = True) -> dict[str, Any]:
    mapping: dict[str, Any] = {"SPY": series(0), "NVDA": series(2)}
    if sectors:
        # XLB is strongest; XLK is sixth.
        for index, etf in enumerate(sorted(SECTORS.values())):
            mapping[etf] = series(20 - index)
    return mapping


def _b94_assess(
    symbol: str,
    mapping: dict[str, Any],
    watchlist: tuple[str, ...] = (),
    registry: InstrumentRegistry | None = None,
    **policy: Any,
) -> Any:
    from pydantic import ValidationError

    try:
        return assess(
            symbol,
            mapping,
            watchlist,
            registry if registry is not None else _b94_registry(),
            RelativeStrengthConfig.model_validate(policy),
        )
    except (DataIntegrityError, ValidationError, AttributeError, TypeError, KeyError) as exc:
        failure = f"{type(exc).__name__}: {exc}"
    assert not failure, failure
    return None


def _b94_error(mapping: dict[str, Any], watchlist: tuple[str, ...] = ("NVDA",)) -> tuple[Any, ...]:
    errors: list[tuple[Any, ...]] = []
    try:
        assess("NVDA", mapping, watchlist, _b94_registry(), RelativeStrengthConfig())
    except DataIntegrityError as exc:
        errors.append(tuple(exc.args))
    assert len(errors) == 1, "assessment did not refuse the input"
    return errors[0]


@pytest.mark.parametrize("size", [1000, 1001])
def test_B94_assess_universe_limit_is_inclusive(size: int) -> None:
    mapping = _b94_prices()
    for index in range(size - len(mapping)):
        mapping[f"extra{index}"] = series(0, 1)
    assert len(mapping) == size
    if size == 1000:
        result = _b94_assess("NVDA", mapping, ("NVDA",))
        assert result.symbol == "NVDA"
        assert result.relative_return == D("0.018822")
    else:
        assert _b94_error(mapping) == ("RS-01/02: bounded unique universe required",)


def test_B94_assess_reports_exact_refusal_messages() -> None:
    assert _b94_error(_b94_prices(), ("NVDA", "NVDA")) == (
        "RS-01/02: bounded unique universe required",
    )
    missing = _b94_prices()
    missing.pop("SPY")
    assert _b94_error(missing) == ("RS-01: all-adjusted SPY benchmark is unavailable",)


@pytest.mark.parametrize("watchlist", [(), ("NVDA",), ("AAPL",)])
def test_B94_assess_returns_relative_return_inside_and_outside_watchlist(
    watchlist: tuple[str, ...],
) -> None:
    mapping = _b94_prices()
    mapping["AAPL"] = series(3)
    result = _b94_assess("NVDA", mapping, watchlist)
    # NVDA ends at 102.52; at -63 it is 101.26 and at -126 it is 100.
    expected = ((D("102.52") / D("101.26") - 1) + (D("102.52") / D(100) - 1)) / 2
    assert result.relative_return == expected.quantize(D("0.000001"))
    assert result.relative_return == D("0.018822")
    assert result.stock_percentile is None
    assert result.sector_etf == "XLK"
    assert result.sector_rank == 6
    assert result.top_sectors == ("XLB", "XLC", "XLE", "XLF")
    assert result.multiplier == D(1)
    assert result.reason == "stock percentile n/a: fewer than 20 available symbols"


@pytest.mark.parametrize("short", [False, True])
def test_B94_assess_missing_return_and_unavailable_sectors(short: bool) -> None:
    mapping = _b94_prices(sectors=False)
    if short:
        mapping["NVDA"] = series(2, 126)
    else:
        mapping.pop("NVDA")
    result = _b94_assess(
        "NVDA",
        mapping,
        min_stock_percentile=D(50),
        sector_filter="half_size_outside",
    )
    assert result.relative_return is None
    assert result.stock_percentile is None
    assert result.sector_rank is None
    assert result.top_sectors == ()
    assert result.multiplier == D(0)
    assert result.reason == (
        "sector rank unavailable; stock percentile below threshold or unavailable; "
        "outside top sectors or rank unavailable; "
        "stock percentile n/a: fewer than 20 available symbols"
    )
    annotated = _b94_assess("NVDA", mapping)
    assert annotated.multiplier == D(1)
    assert annotated.reason == (
        "sector rank unavailable; stock percentile n/a: fewer than 20 available symbols"
    )


def _b94_universe(slopes: list[int]) -> tuple[dict[str, Any], tuple[str, ...]]:
    mapping = _b94_prices()
    watchlist = _B94_STOCKS[: len(slopes)]
    for name, slope in zip(watchlist, slopes, strict=True):
        mapping[name] = series(slope)
    return mapping, watchlist


def test_B94_assess_tied_returns_use_midrank_percentile() -> None:
    # NVDA is index 2. Give AAPL and MSFT lower returns, and NVDA, JNJ, JPM equal returns.
    slopes = [0, 1, 2, 2, 2] + list(range(3, 18))
    mapping, watchlist = _b94_universe(slopes)
    result = _b94_assess("NVDA", mapping, watchlist, top_n_sectors=6)
    assert result.stock_percentile == D("15.789474")
    assert result.multiplier == D(1)
    assert result.reason == "all-adjusted sector and stock comparisons available"


@pytest.mark.parametrize(
    "threshold, multiplier, reason",
    [
        ("50", "1", "all-adjusted sector and stock comparisons available"),
        ("50.000001", "0", "stock percentile below threshold or unavailable"),
    ],
)
def test_B94_assess_percentile_equal_to_threshold_passes(
    threshold: str, multiplier: str, reason: str
) -> None:
    slopes = list(range(21))
    slopes[2], slopes[10] = slopes[10], slopes[2]
    mapping, watchlist = _b94_universe(slopes)
    result = _b94_assess(
        "NVDA", mapping, watchlist, top_n_sectors=6, min_stock_percentile=D(threshold)
    )
    assert result.stock_percentile == D(50)
    assert result.multiplier == D(multiplier)
    assert result.reason == reason


@pytest.mark.parametrize("threshold", ["0.5", "1"])
def test_B94_assess_small_positive_percentile_threshold_is_active(threshold: str) -> None:
    slopes = list(range(1, 21))
    slopes[2] = 0
    mapping, watchlist = _b94_universe(slopes)
    result = _b94_assess(
        "NVDA", mapping, watchlist, top_n_sectors=6, min_stock_percentile=D(threshold)
    )
    assert result.stock_percentile == D(0)
    assert result.multiplier == D(0)
    assert result.reason == "stock percentile below threshold or unavailable"


def test_B94_assess_compares_threshold_at_eighty_digit_precision() -> None:
    mapping, watchlist = _b94_universe(list(range(20)))
    # NVDA has two lower returns out of 20: 200 / 19.
    threshold = D(
        "10.526315789473684210526315789473684210526315789473684210526315789473684210526316"
    )
    result = _b94_assess(
        "NVDA", mapping, watchlist, top_n_sectors=6, min_stock_percentile=threshold
    )
    assert result.stock_percentile == D("10.526316")
    assert result.multiplier == D(1)
    assert result.reason == "all-adjusted sector and stock comparisons available"


@pytest.mark.parametrize(
    "mode, top_n, multiplier, reason",
    [
        ("half_size_outside", 6, "1", "stock percentile n/a: fewer than 20 available symbols"),
        ("top_n", 6, "1", "stock percentile n/a: fewer than 20 available symbols"),
        (
            "half_size_outside",
            5,
            "0.5",
            "outside top sectors or rank unavailable; "
            "stock percentile n/a: fewer than 20 available symbols",
        ),
        (
            "top_n",
            5,
            "0",
            "outside top sectors or rank unavailable; "
            "stock percentile n/a: fewer than 20 available symbols",
        ),
    ],
)
def test_B94_assess_sector_filter_includes_last_top_rank(
    mode: str, top_n: int, multiplier: str, reason: str
) -> None:
    result = _b94_assess("NVDA", _b94_prices(), ("NVDA",), sector_filter=mode, top_n_sectors=top_n)
    assert result.sector_etf == "XLK"
    assert result.sector_rank == 6
    assert result.multiplier == D(multiplier)
    assert result.reason == reason


def test_B94_assess_sector_etf_ranks_itself_and_stocks_use_gics_sector() -> None:
    from backend.domain.models import AssetClass, Instrument

    base = _b94_registry()
    instruments = []
    for name in sorted(base.symbols):
        instrument = base.get(name)
        if name == "XLK":
            instrument = Instrument(
                symbol="XLK",
                asset_class=AssetClass.SECTOR_ETF,
                gics_sector="UNKNOWN",
                is_leveraged=False,
                is_inverse=False,
                tradable=True,
            )
        instruments.append(instrument)
    registry = InstrumentRegistry(instruments)
    mapping = _b94_prices()
    mapping["XOM"] = series(1)
    etf = _b94_assess("XLK", mapping, registry=registry)
    assert (etf.sector_etf, etf.sector_rank) == ("XLK", 6)
    stock = _b94_assess("XOM", mapping, registry=registry)
    assert (stock.sector_etf, stock.sector_rank) == ("XLE", 3)
    broad = _b94_assess("SPY", mapping, registry=registry)
    assert (broad.sector_etf, broad.sector_rank) == (None, None)


def _b96_rows(values: list[str] | tuple[str, ...]) -> Any:
    from datetime import date

    # Every series ends on the same completed session, 2025-07-19.
    end = date(2025, 1, 1) + timedelta(days=199)
    return tuple((end - timedelta(days=len(values) - 1 - i), D(v)) for i, v in enumerate(values))


def _b96_registry() -> InstrumentRegistry:
    return InstrumentRegistry.from_csv(ROOT / "config")


def _b96_config(
    watchlist: tuple[str, ...] = ("NVDA",),
    vol_anchor: str = "0.16",
    use_breadth: bool = False,
) -> YamlConfig:
    base = load_yaml_config(ROOT / "config/config.yaml", allowed_symbols=_b96_registry().symbols)
    data = base.model_dump()
    data["watchlist"] = watchlist
    data["pr"] = {**data.get("pr", {}), "vol_anchor": D(vol_anchor)}
    data["rs"] = {**data.get("rs", {}), "use_breadth": use_breadth}
    return YamlConfig.model_validate(data)


def _b96_build(
    split: dict[str, Any],
    all_prices: dict[str, Any] | None = None,
    *,
    config: YamlConfig | None = None,
    registry: InstrumentRegistry | None = None,
    session: Any = None,
) -> tuple[PortfolioSizer | None, tuple[Any, ...]]:
    from datetime import date

    if session is None:
        session = date(2025, 1, 1) + timedelta(days=199)
    try:
        sizer = PortfolioSizer(
            split,
            split if all_prices is None else all_prices,
            registry if registry is not None else _b96_registry(),
            config if config is not None else _b96_config(),
            session,
        )
    except (DataIntegrityError, AttributeError, TypeError, KeyError, IndexError) as exc:
        return None, (type(exc).__name__, *exc.args)
    return sizer, ()


def _b96_ok(
    split: dict[str, Any],
    all_prices: dict[str, Any] | None = None,
    *,
    config: YamlConfig | None = None,
    registry: InstrumentRegistry | None = None,
    session: Any = None,
) -> PortfolioSizer:
    sizer, error = _b96_build(split, all_prices, config=config, registry=registry, session=session)
    assert error == ()
    assert sizer is not None
    return sizer


def _b96_spy() -> Any:
    return _b96_rows(["100"] * 199 + ["150"])


def test_B96_portfolio_sizer_keeps_split_and_adjusted_frames_separate() -> None:
    spy = _b96_spy()
    adjusted = _b96_rows(["90"] * 199 + ["140"])
    watch = _b96_rows(["100"] * 49 + ["120"])
    split = {"SPY": spy, "NVDA": watch}
    all_prices = {"SPY": adjusted}
    sizer = _b96_ok(split, all_prices, config=_b96_config(("NVDA",), use_breadth=True))
    assert dict(sizer._split) == split
    assert dict(sizer._all) == {"SPY": adjusted[-127:]}
    assert len(sizer._all.get("SPY", ())) == 127
    assert sizer.session == spy[-1][0]
    # EMA200 seed is the mean of the first 200 prices.
    assert sizer._average == D("100.25")
    assert sizer._spy_close == D("150")
    assert sizer._breadth == D("1.000000")
    assert sizer._regime == "RISK_ON"
    split.pop("NVDA")
    all_prices.clear()
    assert set(sizer._split) == {"SPY", "NVDA"}
    assert set(sizer._all) == {"SPY"}


@pytest.mark.parametrize("side", ["split", "all"])
@pytest.mark.parametrize("size", [1000, 1001])
def test_B96_portfolio_sizer_universe_limit_is_inclusive(side: str, size: int) -> None:
    from backend.domain.models import AssetClass, Instrument

    spy = _b96_spy()
    short = spy[-1:]
    names = [f"T{i}" for i in range(size - 1)]
    registry = InstrumentRegistry(
        [
            Instrument(
                symbol=name,
                asset_class=AssetClass.STOCK,
                gics_sector="Energy",
                is_leveraged=False,
                is_inverse=False,
                tradable=True,
            )
            for name in ["SPY", *names]
        ]
    )
    large: dict[str, Any] = {"SPY": spy}
    large.update({name: short for name in names})
    small: dict[str, Any] = {"SPY": spy}
    split, adjusted = (large, small) if side == "split" else (small, large)
    config = _b96_config(("SPY",))
    if size == 1000:
        sizer = _b96_ok(split, adjusted, config=config, registry=registry)
        assert max(len(sizer._split), len(sizer._all)) == 1000
    else:
        sizer_or_none, error = _b96_build(split, adjusted, config=config, registry=registry)
        assert sizer_or_none is None
        assert error == (
            "DataIntegrityError",
            "PR/RS: bounded completed-session sizing inputs required",
        )


@pytest.mark.parametrize(
    "case, message",
    [
        ("datetime", "PR/RS: bounded completed-session sizing inputs required"),
        ("string", "PR/RS: bounded completed-session sizing inputs required"),
        ("split_tail", "PR/RS: price series has another completed tail"),
        ("all_tail", "PR/RS: price series has another completed tail"),
        ("missing_spy", "PR/RS: candidate or SPY evidence is unavailable"),
        ("short_spy", "RS-04: SPY EMA200 is unavailable"),
    ],
)
def test_B96_portfolio_sizer_refuses_invalid_frames_with_exact_message(
    case: str, message: str
) -> None:
    from datetime import datetime

    spy = _b96_spy()
    split: dict[str, Any] = {"SPY": spy}
    adjusted: dict[str, Any] = {"SPY": spy}
    session: Any = spy[-1][0]
    if case == "datetime":
        session = datetime(2025, 7, 19)
    elif case == "string":
        session = str(session)
    elif case == "split_tail":
        split = {"SPY": spy[:-1]}
    elif case == "all_tail":
        adjusted = {"SPY": spy[:-1]}
    elif case == "missing_spy":
        split = {"NVDA": spy}
    elif case == "short_spy":
        split = {"SPY": spy[1:]}
    sizer, error = _b96_build(split, adjusted, session=session)
    assert sizer is None
    assert error == ("DataIntegrityError", message)


def test_B96_portfolio_sizer_breadth_uses_final_close_and_fifty_sessions() -> None:
    spy = _b96_rows(["120"] * 198 + ["130", "80"])
    up = _b96_rows(["100"] * 49 + ["120"])
    down = _b96_rows(["100"] * 49 + ["80"])
    flat = _b96_rows(["100"] * 50)
    config = _b96_config(("NVDA", "AAPL", "MSFT"), use_breadth=True)
    sizer = _b96_ok({"SPY": spy, "NVDA": up, "AAPL": down, "MSFT": flat}, config=config)
    assert sizer._breadth == D("0.333333")
    assert sizer._average == D("119.85")
    assert sizer._spy_close == D("80")
    assert sizer._regime == "RISK_OFF"

    short = _b96_ok(
        {"SPY": spy, "NVDA": up[1:], "AAPL": down, "MSFT": flat},
        config=_b96_config(("NVDA", "AAPL", "MSFT")),
    )
    assert short._breadth is None
    assert short._regime == "RISK_OFF"


def test_B96_portfolio_sizer_uses_configured_volatility_anchor() -> None:
    spy = _b96_rows(["100", "101"] * 100)
    default = _b96_ok({"SPY": spy}, config=_b96_config(("SPY",), vol_anchor="0.16"))
    reduced = _b96_ok({"SPY": spy}, config=_b96_config(("SPY",), vol_anchor="0.12"))
    assert D("0.25") < reduced._volatility < default._volatility < D(1)

    from decimal import ROUND_FLOOR, localcontext

    from backend.indicators.portfolio import volatility

    sigma, anchor = volatility(spy, D("0.12"))
    assert anchor == D("0.12")
    with localcontext() as context:
        context.prec = 80
        expected = (D("0.12") / sigma).quantize(D("0.000001"), rounding=ROUND_FLOOR)
    assert reduced._volatility == expected


def _b97_prices(
    start: str, middle: str, previous: str, end: str
) -> tuple[tuple[Any, Decimal], ...]:
    from datetime import date

    values = [D("77")] * 127
    values[0] = D(start)
    values[-64] = D(middle)
    values[-2] = D(previous)
    values[-1] = D(end)
    return tuple((date(2025, 1, 1) + timedelta(days=i), value) for i, value in enumerate(values))


def _b97_return(stock: Any, benchmark: Any) -> tuple[Decimal | None, tuple[Any, ...]]:
    try:
        return relative_return(stock, benchmark), ()
    except (DataIntegrityError, ArithmeticError, IndexError, TypeError) as exc:
        return None, (type(exc).__name__, *exc.args)


def test_B97_relative_return_averages_63_and_126_session_differences() -> None:
    stock = _b97_prices("100", "200", "90", "250")
    benchmark = _b97_prices("400", "100", "120", "200")
    # 63 sessions: 250/200 - 200/100 = -0.75
    # 126 sessions: 250/100 - 200/400 = 2
    result, error = _b97_return(stock, benchmark)
    assert error == ()
    assert result == D("0.625")

    reverse, error = _b97_return(benchmark, stock)
    assert error == ()
    assert reverse == D("-0.625")

    same, error = _b97_return(stock, stock)
    assert error == ()
    assert same == D(0)


@pytest.mark.parametrize("stock_extra, benchmark_extra", [(1, 0), (0, 1), (1, 1), (5, 2)])
def test_B97_relative_return_ignores_sessions_before_the_127_session_window(
    stock_extra: int, benchmark_extra: int
) -> None:
    stock = _b97_prices("100", "200", "90", "250")
    benchmark = _b97_prices("400", "100", "120", "200")
    first_day = stock[0][0]
    longer_stock = (
        tuple((first_day - timedelta(days=i), D("11")) for i in range(stock_extra, 0, -1)) + stock
    )
    longer_benchmark = (
        tuple((first_day - timedelta(days=10 + i), D("13")) for i in range(benchmark_extra, 0, -1))
        + benchmark
    )
    result, error = _b97_return(longer_stock, longer_benchmark)
    assert error == ()
    assert result == D("0.625")


@pytest.mark.parametrize("index", [0, 63, 126])
def test_B97_relative_return_refuses_mismatched_sessions_with_exact_message(index: int) -> None:
    stock = _b97_prices("100", "200", "90", "250")
    benchmark = list(_b97_prices("400", "100", "120", "200"))
    day, price = benchmark[index]
    if index == 126:
        benchmark[index] = (day + timedelta(days=1), price)
    elif index == 0:
        benchmark[index] = (day - timedelta(days=1), price)
    else:
        del benchmark[index]
        benchmark.insert(0, (benchmark[0][0] - timedelta(days=1), price))
    result, error = _b97_return(stock, tuple(benchmark))
    assert result is None
    assert error == (
        "DataIntegrityError",
        "RS-01: return endpoints use different completed sessions",
    )


def test_B97_relative_return_uses_eighty_digit_precision() -> None:
    from decimal import localcontext

    stock = _b97_prices("3", "3", "3", "1")
    benchmark = _b97_prices("1", "1", "1", "1")
    result, error = _b97_return(stock, benchmark)
    assert error == ()
    expected = D(
        "-0.66666666666666666666666666666666666666666666666666666666666666666666666666666665"
    )
    assert result == expected
    with localcontext() as outer:
        outer.prec = 10
        again, error = _b97_return(stock, benchmark)
        assert outer.prec == 10
    assert error == ()
    assert again == expected


def _b98_series(n: int = 100, mode: str = "same") -> Any:
    from datetime import date

    end = date(2025, 1, 1) + timedelta(days=199)
    price = D(100)
    rows = []
    for i in range(n):
        if i:
            x = (i * 7) % 13 - 6
            y = (i * 5) % 11 - 5
            if mode == "same":
                change = D(x) / 100
            elif mode == "partial":
                change = D(x) / 100 + D(y) / 30
            else:
                change = -D(x) / 100
            price = (price * (1 + change)).quantize(D("0.01"))
        rows.append((end - timedelta(days=n - 1 - i), price))
    return tuple(rows)


def _b98_config(**sections: Any) -> YamlConfig:
    data = _b96_config(("NVDA",)).model_dump()
    for section, values in sections.items():
        if section == "watchlist":
            data["watchlist"] = values
        else:
            data[section] = {**data.get(section, {}), **values}
    return YamlConfig.model_validate(data)


def _b98_assess(
    sizer: PortfolioSizer,
    holdings: dict[str, int] | None = None,
    *,
    symbol: str = "NVDA",
    auto: Any = False,
) -> tuple[Any, tuple[Any, ...]]:
    from datetime import UTC, datetime

    from pydantic import ValidationError

    from backend.domain.models import AccountType, PortfolioSnapshot

    book = PortfolioSnapshot(
        account_id="paper-account",
        account_type=AccountType.CASH,
        as_of=datetime(2025, 7, 19, 21, tzinfo=UTC),
        equity=D(10000),
        cash=D(10000),
        settled_cash=D(10000),
        positions={name: _position(qty) for name, qty in (holdings or {}).items()},
        open_orders=(),
        high_water_mark=D(10000),
        day_start_equity=D(10000),
    )
    try:
        return sizer.assess(symbol, D(8), 40, book, auto=auto), ()
    except (DataIntegrityError, ValidationError, IndexError, KeyError, TypeError) as exc:
        return None, (type(exc).__name__, *exc.args)


def _b98_ok(
    sizer: PortfolioSizer,
    holdings: dict[str, int] | None = None,
) -> Any:
    result, error = _b98_assess(sizer, holdings)
    assert error == ()
    assert result is not None
    return result


def test_B98_portfolio_assess_reports_exact_refusal_messages() -> None:
    from typing import cast

    rows = _b98_series()
    sizer = _b96_ok({"SPY": _b96_spy(), "NVDA": rows})
    result, error = _b98_assess(sizer, auto=cast(Any, 1))
    assert result is None
    assert error == ("DataIntegrityError", "PR/RS: explicit automatic-mode identity required")

    result, error = _b98_assess(sizer, symbol="AAPL")
    assert result is None
    assert error == ("DataIntegrityError", "PR/RS: candidate or SPY evidence is unavailable")


@pytest.mark.parametrize(
    "count, expected",
    [(0, "1"), (1, "0.75"), (2, "0.5"), (3, "0.25"), (4, "0.25")],
)
def test_B98_portfolio_assess_counts_each_correlated_holding_up_to_cap(
    count: int, expected: str
) -> None:
    rows = _b98_series()
    names = ("AAPL", "JNJ", "JPM", "MSFT")[:count]
    split: dict[str, Any] = {"SPY": _b96_spy(), "NVDA": rows}
    split.update({name: rows for name in names})
    # A closed position comes first and must not end the scan of later holdings.
    holdings = {"AMZN": 0}
    holdings.update({name: 1 for name in names})
    result = _b98_ok(_b96_ok(split), holdings)
    assert result.factors.correlation == D(expected)
    assert result.correlation_unknown is False


def test_B98_portfolio_assess_correlation_window_uses_last_61_observations() -> None:
    rows = _b98_series(100)
    result = _b98_ok(
        _b96_ok({"SPY": _b96_spy(), "NVDA": rows, "AAPL": rows}),
        {"AAPL": 1},
    )
    assert result.factors.correlation == D("0.75")
    assert result.correlation_unknown is False


@pytest.mark.parametrize("extended", ["candidate", "holding"])
def test_B98_portfolio_assess_excludes_return_before_correlation_window(extended: str) -> None:
    from datetime import date

    end = date(2025, 1, 1) + timedelta(days=199)
    # Days 0..50 are shared. The later observations fall on different days,
    # except for the final session, so they add no shared return.
    long_days = list(range(51)) + list(range(52, 73, 2))
    short_days = list(range(51)) + list(range(51, 69, 2)) + [72]
    assert len(long_days) == 62
    assert len(short_days) == 61

    def make(days: list[int]) -> Any:
        return tuple(
            (end - timedelta(days=72 - day), D(100 + (index * 7) % 11))
            for index, day in enumerate(days)
        )

    long_rows, short_rows = make(long_days), make(short_days)
    candidate, holding = (
        (long_rows, short_rows) if extended == "candidate" else (short_rows, long_rows)
    )
    result = _b98_ok(
        _b96_ok({"SPY": _b96_spy(), "NVDA": candidate, "AAPL": holding}),
        {"AAPL": 1},
    )
    # Only 49 shared returns lie inside both 61-observation windows; 50 are required.
    assert result.correlation_unknown is True
    assert result.factors.correlation == D("0.75")


def test_B98_portfolio_assess_correlation_threshold_is_inclusive() -> None:
    from backend.indicators.portfolio import correlation

    candidate = _b98_series(100)
    holding = _b98_series(100, "partial")
    observed = correlation(candidate[-61:], holding[-61:])
    assert observed == D("0.590685")
    split = {"SPY": _b96_spy(), "NVDA": candidate, "AAPL": holding}

    equal = _b98_ok(
        _b96_ok(split, config=_b98_config(pr={"corr_threshold": D("0.590685")})),
        {"AAPL": 1},
    )
    assert equal.factors.correlation == D("0.75")
    assert equal.correlation_unknown is False

    above = _b98_ok(
        _b96_ok(split, config=_b98_config(pr={"corr_threshold": D("0.590686")})),
        {"AAPL": 1},
    )
    assert above.factors.correlation == D(1)
    assert above.correlation_unknown is False


def test_B98_portfolio_assess_returns_breadth_strength_and_configured_minimum() -> None:
    spy = _b96_spy()
    up = _b96_rows(["100"] * 49 + ["120"])
    down = _b96_rows(["100"] * 49 + ["80"])
    config = _b98_config(
        watchlist=("NVDA", "AAPL"),
        rs={"use_breadth": True, "min_stock_percentile": D(50)},
        sizing={"min_multiplier": D("0.6")},
    )
    result = _b98_ok(_b96_ok({"SPY": spy, "NVDA": up, "AAPL": down}, config=config))
    assert result.breadth == D("0.500000")
    assert result.regime == "RISK_ON"
    assert result.relative_strength.multiplier == D(0)
    assert result.factors.relative_strength == D(0)
    assert result.factors.minimum == D("0.6")


@pytest.mark.parametrize("score", [Decimal(0), Decimal("0.5")])
def test_B108_confidence_multiplier_accepts_scores_from_zero(score: Decimal) -> None:
    result: Decimal | None = None
    error: Exception | None = None
    try:
        result = confidence_multiplier(score, SizingConfig())
    except Exception as caught:
        error = caught
    assert error is None, f"raised {type(error).__name__}: {error}"
    assert result == Decimal(1)


def test_B108_confidence_multiplier_reports_the_exact_invalid_score_message() -> None:
    error: Exception | None = None
    try:
        confidence_multiplier(Decimal(-1), SizingConfig())
    except Exception as caught:
        error = caught
    assert type(error) is DataIntegrityError, f"raised {type(error).__name__}: {error}"
    assert str(error) == "SZ-01: invalid score"
    assert error.args == ("SZ-01: invalid score",)
