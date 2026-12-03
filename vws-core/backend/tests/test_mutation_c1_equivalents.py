"""OPS-06: the C1 exemption covers approved_equivalents() and nothing else (_submit #33-#36 owner approval, note 7b6d0c08 item 7)."""

import json
from pathlib import Path
from typing import Any

import pytest

from backend.core.errors import DataIntegrityError
from backend.tests.test_mutation_c1 import good_rows, write
from scripts import mutation_c1 as c1
from scripts.check_mutations import approved_equivalents

ROOT = Path(__file__).resolve().parents[2]
SUBMIT = "backend.execution.alpaca_executor.x\u01c1AlpacaExecutor\u01c1_submit__mutmut_"
FOUR = frozenset(SUBMIT + str(number) for number in (33, 34, 35, 36))


def survive(rows: dict[str, list[dict[str, Any]]], keys: set[str]) -> int:
    hit = 0
    for items in rows.values():
        for row in items:
            if row["id"] in keys:
                row["reason"] = "survived"
                row["killing_test"] = ""
                hit += 1
    return hit


def test_C1_the_approved_set_is_the_six_tax_ids_plus_exactly_submit_33_to_36() -> None:
    approved = approved_equivalents()
    assert len(approved) == 10
    assert {key for key in approved if not key.startswith("backend.tax.")} == FOUR
    new, extra = c1.target_ids(ROOT)
    assert approved & (new | extra) == FOUR


def test_C1_exempts_the_four_approved_equivalents_when_they_survive(tmp_path: Path) -> None:
    rows = good_rows()
    assert survive(rows, set(FOUR)) == 4
    write(tmp_path, rows)
    summary = c1.aggregate(ROOT, tmp_path)
    assert summary["approved_equivalents"] == sorted(FOUR) and summary["survivors"] == []
    assert summary["assertion_kills"] == summary["target"] - 4


@pytest.mark.parametrize("number", [31, 32, 37, 38])
def test_C1_does_not_exempt_the_neighbours_of_the_approved_four(
    tmp_path: Path, number: int
) -> None:
    rows = good_rows()
    assert survive(rows, {SUBMIT + str(number)}) == 1
    write(tmp_path, rows)
    with pytest.raises(DataIntegrityError, match="survivor or non-assertion kill"):
        c1.aggregate(ROOT, tmp_path)
    summary = json.loads((tmp_path / "c1-summary.json").read_text(encoding="utf-8"))
    assert summary["survivors"] == [SUBMIT + str(number)] and summary["approved_equivalents"] == []


def test_C1_does_not_exempt_any_other_target_id(tmp_path: Path) -> None:
    new, extra = c1.target_ids(ROOT)
    others = sorted((new | extra) - FOUR)
    rows = good_rows()
    keys = {others[0], others[len(others) // 2], others[-1]}
    assert survive(rows, keys) == 3
    write(tmp_path, rows)
    with pytest.raises(DataIntegrityError, match="survivor or non-assertion kill"):
        c1.aggregate(ROOT, tmp_path)
    summary = json.loads((tmp_path / "c1-summary.json").read_text(encoding="utf-8"))
    assert summary["survivors"] == sorted(keys)


def test_C1_an_approved_id_with_a_wrong_fingerprint_is_not_exempt(tmp_path: Path) -> None:
    rows = good_rows()
    survive(rows, {SUBMIT + "33"})
    for items in rows.values():
        for row in items:
            if row["id"] == SUBMIT + "33":
                row["fingerprint"] = "sha256:" + "0" * 64
    write(tmp_path, rows)
    with pytest.raises(DataIntegrityError, match="survivor or non-assertion kill"):
        c1.aggregate(ROOT, tmp_path)
