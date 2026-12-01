"""OPS-06 storage N+1: `held_quantity` (one aggregate over the direct children) equals the per-child reference.

The reference below is the previous algorithm (one fills query per child order) written against the same ORM
classes. Every scenario is compared for every entry and for `before_seq` in {None, below, on and above each fill}.
`build_scenarios` and `compare_all` are reused unchanged by the PostgreSQL equivalence script in the evidence folder.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from backend.core.database import Base, ExecutionFillRecord, ExecutionOrderRecord
from backend.execution.storage import held_quantity

HASH = "0" * 64
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def reference_filled(session: Session, order_id: UUID, before_seq: int | None) -> int:
    total = 0
    for fill in session.scalars(
        select(ExecutionFillRecord).where(ExecutionFillRecord.execution_order_id == order_id)
    ):
        if before_seq is None or fill.seq < before_seq:
            total += fill.qty
    return total


def reference_held(session: Session, entry_id: UUID, before_seq: int | None) -> int:
    children = session.scalars(
        select(ExecutionOrderRecord).where(ExecutionOrderRecord.parent_execution_id == entry_id)
    )
    return reference_filled(session, entry_id, before_seq) - sum(
        reference_filled(session, row.id, before_seq) for row in children
    )


class Seq:
    def __init__(self) -> None:
        self.orders = 0
        self.fills = 0


def add_order(
    session: Session, seq: Seq, *, parent: UUID | None, role: str, qty: int, number: int
) -> UUID:
    seq.orders += 1
    entry = role == "ENTRY"
    row = ExecutionOrderRecord(
        id=uuid4(),
        seq=seq.orders,
        created_at=NOW,
        prev_hash=HASH,
        row_hash=HASH,
        order_id=uuid4(),
        parent_execution_id=parent,
        client_order_id=f"held-{number}-{seq.orders}",
        account_id="acct",
        environment="PAPER",
        symbol="AAA",
        role=role,
        side="BUY" if entry else "SELL",
        order_type="LIMIT" if entry else "STOP",
        qty=qty,
        limit_price=Decimal("10") if entry else None,
        stop_price=None if entry else Decimal("9"),
        target_price=None,
        time_in_force="GTC",
        config_hash=HASH,
        valid_until=None,
    )
    session.add(row)
    return row.id


def add_fill(session: Session, seq: Seq, order: UUID, qty: int) -> None:
    seq.fills += 1
    session.add(
        ExecutionFillRecord(
            id=uuid4(),
            seq=seq.fills,
            created_at=NOW,
            prev_hash=HASH,
            row_hash=HASH,
            execution_order_id=order,
            broker_fill_id=f"fill-{seq.fills}",
            qty=qty,
            price=Decimal("10"),
            filled_at=NOW,
        )
    )


def build_scenarios(session: Session) -> dict[str, UUID]:
    """Edge and normal shapes; returns name -> entry id. Fill seqs interleave across orders."""
    seq = Seq()
    named: dict[str, UUID] = {}

    def entry(name: str, qty: int, fills: tuple[int, ...]) -> UUID:
        eid = add_order(session, seq, parent=None, role="ENTRY", qty=qty, number=len(named))
        named[name] = eid
        for amount in fills:
            add_fill(session, seq, eid, amount)
        return eid

    entry("no_fills_no_children", 5, ())
    entry("fills_no_children", 10, (10,))
    e = entry("unfilled_child_cancelled", 10, (10,))
    add_order(session, seq, parent=e, role="STOP", qty=10, number=1)
    e = entry("partial_fills_partial_children", 10, (4, 6))
    c1 = add_order(session, seq, parent=e, role="STOP", qty=10, number=2)
    c2 = add_order(session, seq, parent=e, role="TARGET", qty=10, number=3)
    add_fill(session, seq, c1, 3)
    add_fill(session, seq, c2, 2)
    e = entry("fully_sold", 10, (10,))
    c = add_order(session, seq, parent=e, role="EXIT", qty=10, number=4)
    add_fill(session, seq, c, 10)
    e = entry("oversold_negative", 10, (10,))
    c = add_order(session, seq, parent=e, role="REPAIR", qty=12, number=5)
    add_fill(session, seq, c, 12)
    e = entry("grandchild_not_counted", 10, (10,))
    c = add_order(session, seq, parent=e, role="STOP", qty=10, number=6)
    add_fill(session, seq, c, 1)
    g = add_order(session, seq, parent=c, role="REPAIR", qty=10, number=7)
    add_fill(session, seq, g, 5)
    a = entry("sibling_isolation_a", 10, (10,))
    b = entry("sibling_isolation_b", 10, (10,))
    add_fill(session, seq, add_order(session, seq, parent=a, role="STOP", qty=10, number=8), 7)
    add_fill(session, seq, add_order(session, seq, parent=b, role="STOP", qty=10, number=9), 2)
    e = entry("children_but_entry_unfilled", 10, ())
    add_fill(session, seq, add_order(session, seq, parent=e, role="STOP", qty=10, number=10), 4)
    e = entry("many_children_one_fill_each", 100, (100,))
    for index in range(25):
        add_fill(
            session,
            seq,
            add_order(session, seq, parent=e, role="STOP", qty=1, number=100 + index),
            1,
        )
    big = (
        2**31 - 1
    )  # the Integer column maximum; the children's sum exceeds 32 bits (SUM(integer) is bigint on PostgreSQL)
    e = entry("near_int32_max", big, (big,))
    for index in range(3):
        add_fill(
            session,
            seq,
            add_order(session, seq, parent=e, role="STOP", qty=big, number=5000 + index),
            big,
        )
    rng = random.Random(20261201)
    for index in range(40):
        e = entry(f"random_{index}", 50, tuple(rng.randint(1, 9) for _ in range(rng.randint(0, 4))))
        for child in range(rng.randint(0, 5)):
            c = add_order(
                session,
                seq,
                parent=e,
                role=rng.choice(("STOP", "TARGET", "EXIT", "REPAIR")),
                qty=10,
                number=1000 + index * 10 + child,
            )
            for _ in range(rng.randint(0, 3)):
                add_fill(session, seq, c, rng.randint(1, 9))
    session.flush()
    return named


def compare_all(session: Session, named: dict[str, UUID]) -> tuple[int, int]:
    """Returns (comparisons, distinct non-zero results); raises AssertionError on the first difference."""
    top = session.scalars(
        select(ExecutionFillRecord.seq).order_by(ExecutionFillRecord.seq.desc())
    ).first()
    assert top is not None
    cuts: list[int | None] = [None, 10**9, *range(top + 2)]  # on, below and above every fill seq
    count, values = 0, set()
    for name, entry_id in [*named.items(), ("absent_entry", uuid4())]:
        for cut in cuts:
            expected = reference_held(session, entry_id, cut)
            actual = held_quantity(session, entry_id, before_seq=cut)
            assert type(actual) is int, (name, cut, type(actual))
            assert actual == expected, (name, cut, actual, expected)
            count += 1
            values.add(actual)
    return count, len(values - {0})


@pytest.mark.parametrize("url", ["sqlite://"])
def test_held_quantity_aggregate_equals_the_per_child_reference(url: str) -> None:
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        named = build_scenarios(session)
        count, distinct = compare_all(session, named)
        assert count > 10000
        assert distinct > 5
        assert held_quantity(session, named["partial_fills_partial_children"]) == 5
        assert held_quantity(session, named["no_fills_no_children"]) == 0
        assert held_quantity(session, named["oversold_negative"]) == -2
        assert held_quantity(session, named["children_but_entry_unfilled"]) == -4
        assert held_quantity(session, named["grandchild_not_counted"]) == 9
        assert held_quantity(session, named["sibling_isolation_a"]) == 3
        assert held_quantity(session, named["near_int32_max"]) == (2**31 - 1) - 3 * (2**31 - 1)
    engine.dispose()
