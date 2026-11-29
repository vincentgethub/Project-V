"""OPS-06: span-aware unchanged-line rule and alignment-aware twin pairing for the fingerprint map."""

from typing import Any

import pytest

from backend.core.errors import DataIntegrityError
from scripts import mutation_fingerprints as fingerprints

FILE = "backend/execution/alpaca_executor.py"


def row(line: int, end_line: int | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "id": extra.pop("id", "id" + str(line)),
        "fingerprint": extra.pop("fingerprint", "sha256:" + "0" * 64),
        "file": FILE,
        "function": extra.pop("function", "AlpacaExecutor._outcome"),
        "line": line,
        "end_line": line if end_line is None else end_line,
        **extra,
    }


# ---- D1: a NEW or GONE identity is explained when ANY line of its node span was edited ----


def test_D1_span_that_overlaps_an_edited_line_is_accepted_for_the_12_outcome_rows() -> None:
    # six GONE rows: node 871-873, only 872 edited on the old side; six NEW rows: node 912-916, 913 edited
    gone = [row(871, 873, id="g" + str(n)) for n in range(6)]
    new = [row(912, 916, id="n" + str(n)) for n in range(6)]
    for record in gone:
        fingerprints.require_explained_by_edit(record, {872})
    for record in new:
        fingerprints.require_explained_by_edit(record, {913})


@pytest.mark.parametrize("edited", [{871}, {873}, {872}, {870, 874, 873}])
def test_D1_any_single_edited_line_inside_the_span_is_enough(edited: set[int]) -> None:
    fingerprints.require_explained_by_edit(row(871, 873), edited)


def test_D1_nine_single_line_twins_on_unchanged_lines_are_still_rejected_as_they_stand() -> None:
    # a one-line node on an unchanged line, far from the inserted lines 1042 and 2615
    for line, edited in ((1047, {1042}), (2620, {2615})):
        with pytest.raises(DataIntegrityError, match="unchanged line"):
            fingerprints.require_explained_by_edit(row(line, id="twin"), edited)


def test_D1_synthetic_pure_churn_row_with_no_real_edit_is_rejected() -> None:
    with pytest.raises(DataIntegrityError, match="unchanged line"):
        fingerprints.require_explained_by_edit(row(500, 500, id="churn"), set())


def test_D1_multi_line_row_whose_whole_span_is_unchanged_is_rejected() -> None:
    with pytest.raises(DataIntegrityError, match="unchanged line"):
        fingerprints.require_explained_by_edit(row(100, 110, id="wide"), {99, 111, 5000})


def test_D1_a_missing_end_line_falls_back_to_the_start_line_only() -> None:
    record = row(10)
    del record["end_line"]
    fingerprints.require_explained_by_edit(record, {10})
    with pytest.raises(DataIntegrityError, match="unchanged line"):
        fingerprints.require_explained_by_edit(record, {11})


# ---- E1: duplicate-fingerprint twins are paired through the diff alignment, never by order ----


def twin(line: int, ordinal: int, path: str = "0", **extra: Any) -> dict[str, Any]:
    return row(
        line,
        id="m" + str(ordinal) + "@" + str(line),
        ordinal=ordinal,
        ast_path=((path, 0),),
        **extra,
    )


def test_E1_twins_resolve_to_the_truly_inserted_line_not_the_first_new_row() -> None:
    # before: one twin at 1042.  after: five lines inserted at 1042 (a NEW twin on 1042) pushed the old twin to 1047.
    blocks = {FILE: [(0, 0, 1041), (1041, 1046, 500)]}
    old, inserted, shifted = twin(1042, 1), twin(1042, 1), twin(1047, 2)
    inserted["id"] = "new-inserted"
    shifted["id"] = "new-shifted"
    pairs = fingerprints.pair_group([old], [inserted, shifted], blocks)
    assert (old, shifted) in pairs and (None, inserted) in pairs and len(pairs) == 2
    # the order-based pairing of the old code would have matched the inserted row and left 1047 unexplained
    fingerprints.require_explained_by_edit(inserted, set(range(1042, 1047)))


def test_E1_second_twin_block_resolves_to_line_2615() -> None:
    blocks = {FILE: [(0, 0, 2614), (2614, 2619, 100)]}
    old, inserted, shifted = twin(2615, 1), twin(2615, 1), twin(2620, 2)
    pairs = fingerprints.pair_group([old], [inserted, shifted], blocks)
    assert (old, shifted) in pairs and (None, inserted) in pairs
    assert inserted["line"] == 2615


def test_E1_gone_twin_is_the_deleted_line_not_the_last_old_row() -> None:
    blocks = {FILE: [(0, 0, 99), (100, 99, 50)]}  # old line 100 deleted; old 150 -> new 149
    deleted, kept, survivor = twin(100, 1), twin(150, 2), twin(149, 1)
    pairs = fingerprints.pair_group([deleted, kept], [survivor], blocks)
    assert (kept, survivor) in pairs and (deleted, None) in pairs


def test_E1_ambiguous_group_that_cannot_be_matched_one_to_one_fails_closed() -> None:
    blocks: dict[str, list[tuple[int, int, int]]] = {FILE: []}  # nothing aligns
    with pytest.raises(DataIntegrityError, match="ambiguous duplicate"):
        fingerprints.pair_group([twin(10, 1), twin(20, 2)], [twin(30, 1), twin(40, 2)], blocks)
    with pytest.raises(DataIntegrityError, match="ambiguous duplicate"):
        fingerprints.pair_group([twin(10, 1), twin(20, 2)], [twin(30, 1)], blocks)


def test_E1_a_lone_unaligned_old_and_new_row_is_still_one_to_one() -> None:
    old, new = twin(10, 1), twin(30, 1)
    assert fingerprints.pair_group([old], [new], {FILE: []}) == [(old, new)]


def test_E1_tie_break_for_identical_rows_on_the_same_line_is_function_path_ordinal() -> None:
    blocks = {FILE: [(0, 0, 100)]}
    old = twin(50, 1)
    low, high = twin(50, 1, path="1"), twin(50, 2, path="1")
    high_path = twin(50, 1, path="2")
    for shuffled in ([high_path, high, low], [low, high_path, high], [high, low, high_path]):
        pairs = fingerprints.pair_group([old], list(shuffled), blocks)
        assert (old, low) in pairs
        assert {id(b) for a, b in pairs if a is None} == {id(high), id(high_path)}


def test_E1_unique_fingerprints_pair_exactly_as_before_even_when_far_apart() -> None:
    old, new = twin(5, 1), twin(900, 1)
    assert fingerprints.pair_group([old], [new], {FILE: []}) == [(old, new)]
    assert fingerprints.pair_group([old], [], {FILE: []}) == [(old, None)]
    assert fingerprints.pair_group([], [new], {FILE: []}) == [(None, new)]


def test_E1_real_generator_rows_for_an_inserted_twin_statement_are_all_explained() -> None:
    import difflib

    before = 'def f(log):\n    log("x")\n    value = 1\n    log("x")\n    return value\n'
    after = (
        'def f(log):\n    log("x")\n    log("x")\n    value = 1\n    log("x")\n    return value\n'
    )
    old_rows = fingerprints.mutation_rows(FILE, before)
    new_rows = fingerprints.mutation_rows(FILE, after)
    matcher = difflib.SequenceMatcher(a=before.splitlines(), b=after.splitlines(), autojunk=False)
    blocks = {FILE: [(a, c, b - a) for tag, a, b, c, _ in matcher.get_opcodes() if tag == "equal"]}
    changed_new: set[int] = set()
    for tag, _a, _b, c, d in matcher.get_opcodes():
        if tag != "equal":
            changed_new.update(range(c + 1, d + 1))
    groups_old: dict[str, list[dict[str, Any]]] = {}
    groups_new: dict[str, list[dict[str, Any]]] = {}
    for item in old_rows:
        groups_old.setdefault(item["fingerprint"], []).append(item)
    for item in new_rows:
        groups_new.setdefault(item["fingerprint"], []).append(item)
    twin_groups = [
        key for key in groups_new if len(groups_new[key]) > 1 or len(groups_old.get(key, ())) > 1
    ]
    assert twin_groups
    for key in twin_groups:
        for old, new in fingerprints.pair_group(groups_old.get(key, []), groups_new[key], blocks):
            if old is None and new is not None:
                fingerprints.require_explained_by_edit(new, changed_new)


# ---- D1 on GONE rows: a span check only, never a remap ----


def test_D1_gone_row_with_a_fully_unchanged_old_span_is_still_rejected() -> None:
    gone = row(871, 873, id="gone-unchanged")
    with pytest.raises(DataIntegrityError, match="unchanged line"):
        fingerprints.classify_pair(gone, None, changed_old={500, 874}, changed_new={871, 872, 873})


def test_D1_gone_row_with_an_edited_old_span_stays_gone_and_is_never_new_or_matched() -> None:
    gone = row(871, 873, id="gone-edited")
    # even when the new side edited the very same line numbers and a same-line new row exists
    assert (
        fingerprints.classify_pair(gone, None, changed_old={872}, changed_new={871, 872, 873})
        == "GONE"
    )
    twin_on_same_lines = row(871, 873, id="new-same-lines")
    blocks = {FILE: [(0, 0, 870), (873, 873, 50)]}  # old 871-873 edited, new 871-873 edited
    pairs = fingerprints.pair_group([gone], [], blocks)
    assert pairs == [(gone, None)]
    assert all(new is not twin_on_same_lines for _, new in pairs)


def test_D1_new_row_is_judged_on_the_new_side_and_matched_rows_need_no_edit() -> None:
    new = row(912, 916, id="n")
    assert fingerprints.classify_pair(None, new, changed_old=set(), changed_new={913}) == "NEW"
    with pytest.raises(DataIntegrityError, match="unchanged line"):
        fingerprints.classify_pair(None, new, changed_old={913}, changed_new=set())
    assert (
        fingerprints.classify_pair(row(1), row(9), changed_old=set(), changed_new=set())
        == "MATCHED"
    )
