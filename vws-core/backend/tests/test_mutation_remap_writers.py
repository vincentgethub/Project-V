"""OPS-06: the pin-input writers reproduce the committed pins, translate by fingerprint and fail closed; no pin is written."""

import csv
import io
import json
import sys
from pathlib import Path

import pytest

from backend.core.errors import DataIntegrityError
from scripts import mutation_c1 as c1
from scripts import mutation_remap as remap
from scripts.mutation_children import ADDED_PATH, ADDED_PLACEMENT_PATH, NEW_FUNCTIONS_PATH
from scripts.mutation_fingerprints import FIELDS, MAP_PATH, read_map
from scripts.mutation_pilot import CONFIG, POOL
from scripts.mutation_pilot_pool import CLASSIFICATION, KILLS_SHA256, sha256_of

ROOT = Path(__file__).resolve().parents[2]
F1, F2 = "m.xǁCǁf", "m.xǁCǁg"


def key(function: str, number: int) -> str:
    return f"{function}__mutmut_{number}"


def rows_of(pairs: list[tuple[str, str, str]]) -> list[dict[str, str]]:
    return [
        dict(zip(FIELDS, (old, new, fingerprint, "", ""), strict=True))
        for old, new, fingerprint in pairs
    ]


def test_every_writer_reproduces_the_committed_pin_byte_for_byte_from_the_committed_map() -> None:
    rows = read_map(ROOT)
    assert remap.write_added_ids(ROOT, rows) == (ROOT / ADDED_PATH).read_bytes()
    assert (
        remap.write_added_placement(ROOT, rows, rows) == (ROOT / ADDED_PLACEMENT_PATH).read_bytes()
    )
    assert remap.write_new_functions(ROOT, rows, rows) == (ROOT / NEW_FUNCTIONS_PATH).read_bytes()
    classification = list(
        csv.DictReader(
            (ROOT / CLASSIFICATION).read_text(encoding="utf-8").splitlines(), strict=True
        )
    )
    assert remap.write_extra_ids(ROOT, classification, rows) == (ROOT / c1.EXTRA_PATH).read_bytes()
    out = remap.write_pool(ROOT, rows)
    assert out[POOL] == (ROOT / POOL).read_bytes()
    assert out[CONFIG] == (ROOT / CONFIG).read_bytes()
    assert out[CLASSIFICATION].decode().splitlines() == [",".join(remap.CLASS_FIELDS)]


def test_translate_id_moves_exact_holders_and_never_guesses() -> None:
    old = {
        key(F1, 1): "fp1",
        key(F1, 2): "fp2",
        key(F1, 3): "fp3",
        key(F1, 4): "fp4",
        key(F1, 5): "fp5",
    }
    new = {
        key(F1, 1): "fp1",  # same
        key(F1, 12): "fp2",  # moved
        key(F1, 20): "fp4",  # ambiguous: two holders
        key(F1, 21): "fp4",
        key(F2, 7): "fp5",  # other function: not exact
    }
    holders = remap.holders(new)
    assert remap.translate_id(key(F1, 1), old, new, holders) == ("SAME", key(F1, 1))
    assert remap.translate_id(key(F1, 2), old, new, holders) == ("MOVED", key(F1, 12))
    assert remap.translate_id(key(F1, 3), old, new, holders) == ("VANISHED", None)
    assert remap.translate_id(key(F1, 4), old, new, holders) == ("AMBIGUOUS", None)
    assert remap.translate_id(key(F1, 5), old, new, holders) == ("AMBIGUOUS", None)
    with pytest.raises(DataIntegrityError) as caught:
        remap.translate_id("absent", old, new, holders)
    assert str(caught.value) == "OPS-06 fingerprint: ID is not in the old map"


def manifest(ids: list[list[str]]) -> dict[str, object]:
    return {
        "schema_version": 1,
        "entries": [
            {
                "source_function": F1,
                "reason": "r",
                "commit_url": "u",
                "placement": [{"child": f"p-{i}", "ids": chunk} for i, chunk in enumerate(ids, 1)],
            }
        ],
    }


def test_manifest_translation_carries_placement_and_fails_closed(tmp_path: Path) -> None:
    a, b, c = key(F1, 1), key(F1, 2), key(F1, 3)
    old_rows = rows_of([("", a, "fa"), ("", b, "fb"), ("", c, "fc")])
    (tmp_path / "m.json").write_text(json.dumps(manifest([[a, b], [c]])), encoding="utf-8")
    a2, d = key(F1, 10), key(F1, 11)
    new_rows = rows_of(
        [("", a2, "fa"), ("", b, "fb"), ("", d, "fnew")]
    )  # a moved, c vanished, d new
    with pytest.raises(DataIntegrityError) as caught:
        remap.write_manifest(tmp_path, "m.json", old_rows, new_rows, sorted([a2, b, d]))
    assert str(caught.value).startswith(
        "OPS-06 fingerprint: derived IDs without a reviewed placement: "
    )
    assert d in str(caught.value)
    produced = json.loads(
        remap.write_manifest(tmp_path, "m.json", old_rows, new_rows, sorted([a2, b]))
    )
    assert [chunk["ids"] for chunk in produced["entries"][0]["placement"]] == [sorted([a2, b])]
    with pytest.raises(DataIntegrityError) as stale:
        remap.write_manifest(tmp_path, "m.json", old_rows, new_rows, [a2])
    assert str(stale.value) == "OPS-06 fingerprint: placed IDs that are not derived any more"


def test_classification_and_extra_ids_are_derived_from_the_two_maps() -> None:
    renumbered, gone, multi, kept = key(F1, 1), key(F1, 2), key(F1, 3), key(F1, 4)
    pool = [(renumbered, "f1"), (gone, "f2"), (multi, "f3"), (kept, "f4")]
    new_fp = {key(F1, 9): "f1", key(F1, 10): "f3", key(F1, 11): "f3", kept: "f4"}
    rows = remap.derive_classification(pool, new_fp, {key(F1, 11)})
    assert {row["pool_id"]: row["bucket"] for row in rows} == {
        renumbered: "RENUMBERED_EXACT",
        gone: "GONE",
        multi: "MULTI_ID",
    }
    multi_row = next(row for row in rows if row["bucket"] == "MULTI_ID")
    assert multi_row["new_ids"] == key(F1, 10) + "|" + key(F1, 11)
    assert multi_row["new_id_count"] == "2" and multi_row["new_ids_already_in_298_NEW"] == "1"
    assert remap.derive_extra_ids(rows, {key(F1, 11)}) == [key(F1, 10)]
    with pytest.raises(DataIntegrityError) as caught:
        remap.derive_classification([(renumbered, "f1")], {key(F2, 1): "f1"}, set())
    assert str(caught.value) == "OPS-06 fingerprint: pool row moved to another function"


def test_pool_translation_keeps_the_kills_hash_and_writes_nothing_without_the_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "config").mkdir()
    a, b = key(F1, 1), key(F1, 2)
    pool = f"id,fingerprint\n{a},fa\n{b},fb\n"
    (tmp_path / POOL).write_text(pool, encoding="utf-8")
    config = {
        "schema_version": 1,
        "pool_sha256": sha256_of(pool),
        "pool_rows": 2,
        "source_unqualified_kills_sha256": KILLS_SHA256,
    }
    (tmp_path / CONFIG).write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    a2 = key(F1, 7)
    new_rows = rows_of([("", a2, "fa"), ("", b, "fb")])
    out = remap.write_pool(tmp_path, new_rows)
    new_text = out[POOL].decode()
    assert new_text == f"id,fingerprint\n{b},fb\n{a2},fa\n"
    written = json.loads(out[CONFIG])
    assert written["pool_sha256"] == sha256_of(new_text) and written["pool_rows"] == 2
    assert written["source_unqualified_kills_sha256"] == KILLS_SHA256
    tampered = dict(config, source_unqualified_kills_sha256="sha256:" + "0" * 64)
    (tmp_path / CONFIG).write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(DataIntegrityError) as caught:
        remap.write_pool(tmp_path, new_rows)
    assert (
        str(caught.value)
        == "OPS-06 fingerprint: kills hash is not the original and is never recomputed"
    )
    (tmp_path / CONFIG).write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    before = (tmp_path / POOL).read_bytes()
    (tmp_path / MAP_PATH).parent.mkdir(parents=True)
    old_map = rows_of([("", a, "fa"), ("", b, "fb")])
    for path, rows in ((tmp_path / MAP_PATH, old_map), (tmp_path / "new.csv", new_rows)):
        with path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=FIELDS, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["x"])
    assert remap.main(["pool", "--new-map", "new.csv"]) == 0
    assert "DIFFERS" in capsys.readouterr().out
    assert (tmp_path / POOL).read_bytes() == before  # dry run: nothing written
    assert remap.main(["pool", "--new-map", str(tmp_path / "absent.csv")]) == 1
    assert "map file is missing" in capsys.readouterr().out


def test_the_workflow_matrix_is_generated_from_the_plan_and_changes_only_the_matrix() -> None:
    outputs = c1.matrix_outputs(ROOT)
    assert len(outputs) == 2
    for path, text in outputs.items():
        # the writer may only change the chunk matrix of the committed copy (re-planning moves the names)
        committed = path.read_text(encoding="utf-8")
        assert c1.MATRIX_BLOCK.sub("", text.decode("utf-8")) == c1.MATRIX_BLOCK.sub("", committed)
    original = next(iter(outputs)).read_text(encoding="utf-8")
    names = [f"c1-{n}" for n in range(1, 28)]
    changed = c1.matrix_text(original, names)
    assert changed.count("          - c1-") == 27
    assert c1.MATRIX_BLOCK.sub("", changed) == c1.MATRIX_BLOCK.sub("", original)
    assert c1.matrix_text(changed, names) == changed  # idempotent
    with pytest.raises(DataIntegrityError) as caught:
        c1.matrix_text("no matrix here\n", names)
    assert str(caught.value) == "OPS-06: workflow chunk matrix block"
    assert io.StringIO(changed).readline() == io.StringIO(original).readline()


def test_the_c1_selection_writer_adds_the_survivor_tests_first_and_changes_nothing_else(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(ROOT)
    selection = remap.c1_selection(ROOT)
    assert selection == (remap.SURVIVOR_TESTS, *c1.C1_ADDITIONAL_TESTS)
    assert (
        remap.SURVIVOR_TESTS not in c1.C1_ADDITIONAL_TESTS
    )  # the committed constants stay as pinned
    assert remap.main(["c1-selection"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["c1_additional_tests"] == list(selection)
    with pytest.raises(DataIntegrityError, match="survivor behavior tests are missing"):
        remap.c1_selection(tmp_path)
