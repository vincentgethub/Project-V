"""OPS-06 T1-T3, T5-T7 (T4, the typed-value tripwire, is held out until it also covers historical totals): the current-ID total is derived from the fingerprint map, never typed; it fails closed."""

import csv
import importlib.metadata
import sys
from pathlib import Path

import pytest

from backend.core.errors import DataIntegrityError
from scripts import mutation_children as children
from scripts import mutation_fingerprints as fingerprints
from scripts import mutation_inventory as inventory
from scripts import mutation_pins as pins
from scripts.mutation_fingerprints import FIELDS, MAP_PATH, read_map
from scripts.mutation_pilot_pool import KILLS_SHA256

ROOT = Path(__file__).resolve().parents[2]


def write_map(root: Path, rows: list[tuple[str, str, str]]) -> None:
    path = root / MAP_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(FIELDS)
        for old, new, fingerprint in rows:
            writer.writerow([old, new, fingerprint, "", ""])


def test_t1_the_total_is_the_number_of_distinct_current_ids_in_the_committed_map() -> None:
    rows = read_map(ROOT)
    current = {row["new_id"] for row in rows if row["new_id"]}
    matched = sum(bool(row["old_id"] and row["new_id"]) for row in rows)
    new = sum(bool(row["new_id"] and not row["old_id"]) for row in rows)
    gone = sum(bool(row["old_id"] and not row["new_id"]) for row in rows)
    total = inventory.expected_total(ROOT)
    assert total == inventory.map_total(ROOT) == len(current) == matched + new
    assert matched + gone == 15457  # the frozen baseline identity stays mandatory
    assert inventory.EXPECTED_TOTAL == total  # compatibility name is derived on access, not stored


def test_t2_tampering_with_the_map_moves_the_total_and_a_missing_map_raises(tmp_path: Path) -> None:
    ids = [f"m.x__mutmut_{n}" for n in range(1, 6)]
    write_map(tmp_path, [("", key, f"sha256:{n}") for n, key in enumerate(ids)])
    assert inventory.map_total(tmp_path) == 5
    write_map(tmp_path, [("", key, f"sha256:{n}") for n, key in enumerate(ids[:-1])])
    assert inventory.map_total(tmp_path) == 4
    write_map(tmp_path, [("", ids[0], "a"), ("", ids[0], "b")])
    with pytest.raises(DataIntegrityError) as caught:
        inventory.map_total(tmp_path)
    assert type(caught.value) is DataIntegrityError
    assert str(caught.value) == "OPS-06: fingerprint map current IDs"
    with pytest.raises(DataIntegrityError) as missing:
        inventory.map_total(tmp_path / "nowhere")
    assert str(missing.value) == "OPS-06: fingerprint map is missing; the total is derived from it"


def test_t3_the_check_requires_the_fresh_inventory_to_equal_the_map(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ids = [f"m.x__mutmut_{n}" for n in range(1, 4)]
    write_map(tmp_path, [("", key, f"sha256:{n}") for n, key in enumerate(ids)])
    content = (tmp_path / MAP_PATH).read_bytes()
    monkeypatch.chdir(tmp_path)
    for fresh, expected_rc in ((3, 0), (4, 1), (2, 1)):
        monkeypatch.setattr(
            fingerprints,
            "generate_map",
            lambda root, baseline, fresh=fresh: (content, {"counts": {}, "fresh_total": fresh}),
        )
        monkeypatch.setattr(sys, "argv", ["x", "--baseline", str(tmp_path), "--check"])
        assert fingerprints.main() == expected_rc
    assert "FAIL" in capsys.readouterr().out


def test_t5_the_pin_file_values_are_recomputed_from_the_map_and_mutmut_is_pinned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = pins.build_pins(ROOT)
    rows = read_map(ROOT)
    assert built["map_total"] == inventory.expected_total(ROOT)
    assert built["old_total"] == 15457 and built["mutmut_version"] == "3.8.0"
    assert built["map"]["matched"] + built["map"]["new"] == built["map_total"]
    assert built["map"]["matched"] + built["map"]["gone"] == 15457
    assert built["map"]["renumbered"] == sum(
        bool(r["old_id"] and r["new_id"] and r["old_id"] != r["new_id"]) for r in rows
    )
    assert built["kills_sha256"] == KILLS_SHA256
    assert pins.encode(built) == pins.encode(pins.build_pins(ROOT))
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "3.9.0")
    with pytest.raises(DataIntegrityError) as caught:
        fingerprints.require_mutmut_version()
    assert str(caught.value) == "OPS-06 fingerprint: mutmut version is not the pinned 3.8.0"


def test_t6_prove_partition_reads_the_root_under_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Path] = []

    def stop(root: Path) -> dict[str, object]:
        seen.append(root)
        raise DataIntegrityError("stop")

    monkeypatch.setattr(children, "build_split", stop)
    with pytest.raises(DataIntegrityError, match="stop"):
        inventory.prove_partition((), {}, tmp_path)
    with pytest.raises(DataIntegrityError, match="stop"):
        inventory.prove_partition((), {})
    assert seen == [tmp_path, ROOT]  # the committed tests omit the root and run in this checkout


def test_t7_the_fresh_enumeration_refuses_any_other_mutmut_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(inventory, "version", lambda name: "3.9.0")
    with pytest.raises(DataIntegrityError) as caught:
        inventory.generate_inventory(ROOT)
    assert str(caught.value) == "OPS-06: unexpected generator version"
