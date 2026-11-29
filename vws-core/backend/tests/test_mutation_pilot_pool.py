"""OPS-06: the pilot exception pool changes only through scripts.mutation_pilot_pool."""

import csv
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from backend.core.errors import DataIntegrityError
from scripts import mutation_pilot as pilot
from scripts import mutation_pilot_pool as pool_tool
from scripts.mutation_fingerprints import read_map

ROOT = Path(__file__).resolve().parents[2]
KILLS_PIN = "sha256:f9a186d507693c7f1bd45dd439b87f99506ce06809fca27bb03fd6695c5bd87b"
FN = "backend.m.xǁCǁf"


def fp(number: int) -> str:
    return "sha256:" + hashlib.sha256(str(number).encode()).hexdigest()


def key(number: int, function: str = FN) -> str:
    return function + "__mutmut_" + str(number)


def old_text(rows: list[tuple[str, str]]) -> str:
    return "id,fingerprint\n" + "".join(f"{i},{f}\n" for i, f in sorted(rows)) + ""


def classified(*rows: tuple[str, str, str, str, str]) -> list[dict[str, str]]:
    return [
        {
            "pool_id": pid,
            "fingerprint": f,
            "bucket": bucket,
            "action": action,
            "reason": "r",
            "new_ids": new,
        }
        for pid, f, bucket, action, new in rows
    ]


def scenario() -> tuple[str, list[dict[str, str]], dict[str, str]]:
    """Five old rows: unchanged, renumbered, gone, multi (two holders), unchanged."""
    old = [(key(1), fp(1)), (key(2), fp(2)), (key(3), fp(3)), (key(4), fp(4)), (key(5), fp(5))]
    classes = classified(
        (key(2), fp(2), "RENUMBERED_EXACT", "REMAP", key(12)),
        (key(3), fp(3), "GONE", "REMOVE", ""),
        (key(4), fp(4), "MULTI_ID", "LOSE_EXCEPTION", key(14) + "|" + key(24)),
    )
    current = {
        key(1): fp(1),
        key(12): fp(2),
        key(14): fp(4),
        key(24): fp(4),
        key(5): fp(5),
        key(3): fp(33),
        key(2): fp(22),
    }
    return old_text(old), classes, current


def run(text: str, classes: list[dict[str, str]], current: dict[str, str], rows: int = 5) -> Any:
    return pool_tool.regenerate(
        text,
        classes,
        current,
        old_sha256="sha256:" + hashlib.sha256(text.encode()).hexdigest(),
        old_rows=rows,
    )


def test_committed_pool_and_pins_are_consistent_with_the_current_map() -> None:
    config = json.loads((ROOT / pilot.CONFIG).read_text())
    text = (ROOT / pilot.POOL).read_text(encoding="utf-8")
    with (ROOT / pilot.POOL).open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    current = {row["new_id"]: row["fingerprint"] for row in read_map(ROOT) if row["new_id"]}
    assert config["pool_rows"] == len(rows) == len({row["id"] for row in rows}) == 5151
    assert config["pool_sha256"] == "sha256:" + hashlib.sha256(text.encode()).hexdigest()
    assert all(current.get(row["id"]) == row["fingerprint"] for row in rows)
    assert config["source_unqualified_kills_sha256"] == KILLS_PIN
    assert "run 39856462454" in config["source_unqualified_kills_note"]
    assert "expired" in config["source_unqualified_kills_note"]


def test_regeneration_remaps_only_exact_renumbers_and_drops_gone_and_multi() -> None:
    text, classes, current = scenario()
    result = run(text, classes, current)
    assert result.rows == [(key(1), fp(1)), (key(12), fp(2)), (key(5), fp(5))]
    assert result.counts == {"UNCHANGED": 2, "RENUMBERED_EXACT": 1, "GONE": 1, "MULTI_ID": 1}
    assert result.sha256 == "sha256:" + hashlib.sha256(result.text.encode()).hexdigest()
    assert result.text.startswith("id,fingerprint\n") and "\r" not in result.text


def test_an_unclassifiable_row_raises() -> None:
    text, classes, current = scenario()
    current[key(5)] = fp(55)  # row 5 changed and nobody classified it
    with pytest.raises(DataIntegrityError):
        run(text, classes, current)


@pytest.mark.parametrize("bucket", ["PIN_NOT_IN_PRIOR_MAP", "FUNCTION_CHANGED", "SOMETHING_ELSE"])
def test_an_unknown_bucket_raises(bucket: str) -> None:
    text, classes, current = scenario()
    classes[0]["bucket"] = bucket
    with pytest.raises(DataIntegrityError):
        run(text, classes, current)


def test_a_bucket_sum_that_differs_from_the_old_pool_raises() -> None:
    text, classes, current = scenario()
    with pytest.raises(DataIntegrityError):
        run(text, classes, current, rows=6)


def test_a_classification_that_is_not_in_the_old_pool_or_is_duplicated_raises() -> None:
    text, classes, current = scenario()
    with pytest.raises(DataIntegrityError):
        run(text, classes + [dict(classes[0])], current)
    extra = classified((key(9), fp(9), "GONE", "REMOVE", ""))
    with pytest.raises(DataIntegrityError):
        run(text, classes + extra, current)


@pytest.mark.parametrize(
    "fault",
    [
        "remap-not-exact",
        "remap-two-holders",
        "remap-other-function",
        "gone-still-exists",
        "multi-single",
    ],
)
def test_a_classification_the_map_does_not_support_raises(fault: str) -> None:
    text, classes, current = scenario()
    if fault == "remap-not-exact":
        current[key(12)] = fp(99)
    elif fault == "remap-two-holders":
        current[key(13)] = fp(2)
    elif fault == "remap-other-function":
        classes[0]["new_ids"] = key(12, "backend.m.xǁCǁg")
        current[key(12, "backend.m.xǁCǁg")] = fp(2)
        del current[key(12)]
    elif fault == "gone-still-exists":
        current[key(13)] = fp(3)
    else:
        classes[2]["new_ids"] = key(14)
        del current[key(24)]
    with pytest.raises(DataIntegrityError):
        run(text, classes, current)


def test_two_rows_remapping_to_one_id_raises() -> None:
    old = [(key(2), fp(2)), (key(4), fp(2))]
    classes = classified(
        (key(2), fp(2), "RENUMBERED_EXACT", "REMAP", key(12)),
        (key(4), fp(2), "RENUMBERED_EXACT", "REMAP", key(12)),
    )
    current = {key(12): fp(2), key(2): fp(22), key(4): fp(44)}
    with pytest.raises(DataIntegrityError):
        run(old_text(old), classes, current, rows=2)


def write_root(tmp_path: Path, kills: str = KILLS_PIN) -> tuple[Path, Path, Path]:
    text, classes, current = scenario()
    (tmp_path / "config").mkdir()
    (tmp_path / "build/pass7").mkdir(parents=True)
    old = tmp_path / "old.csv"
    old.write_text(text, encoding="utf-8")
    csv_path = tmp_path / "classification.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(classes[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(classes)
    config: dict[str, Any] = {
        "baseline_run": 39856462454,
        "pool_sha256": "sha256:" + "0" * 64,
        "source_unqualified_kills_sha256": kills,
        "source": "s",
    }
    (tmp_path / pilot.CONFIG).write_text(json.dumps(config, indent=2) + "\n")
    (tmp_path / pilot.POOL).write_text("stale\n")
    return old, csv_path, tmp_path


def test_the_tool_leaves_the_kills_field_byte_unchanged_and_refuses_to_change_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, csv_path, root = write_root(tmp_path)
    text, classes, current = scenario()
    monkeypatch.setattr(
        pool_tool, "OLD_POOL_SHA256", "sha256:" + hashlib.sha256(text.encode()).hexdigest()
    )
    monkeypatch.setattr(pool_tool, "OLD_ROWS", 5)
    monkeypatch.setattr(pool_tool, "current_fingerprints", lambda _root: current)
    before = (root / pilot.CONFIG).read_text()
    summary = pool_tool.apply(root, old, csv_path)
    after = json.loads((root / pilot.CONFIG).read_text())
    assert after["source_unqualified_kills_sha256"] == KILLS_PIN
    assert f'"source_unqualified_kills_sha256": "{KILLS_PIN}"' in (root / pilot.CONFIG).read_text()
    assert after["pool_rows"] == 3 == summary["rows"]
    assert after["pool_sha256"] == summary["pool_sha256"]
    assert "run 39856462454" in after["source_unqualified_kills_note"]
    assert before != (root / pilot.CONFIG).read_text()
    changed = {k for k in after if k not in json.loads(before) or after[k] != json.loads(before)[k]}
    assert changed == {"pool_sha256", "pool_rows", "source_unqualified_kills_note"}


def test_the_tool_refuses_when_the_kills_pin_is_not_the_original_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, csv_path, root = write_root(tmp_path, kills="sha256:" + "1" * 64)
    text, _classes, current = scenario()
    monkeypatch.setattr(
        pool_tool, "OLD_POOL_SHA256", "sha256:" + hashlib.sha256(text.encode()).hexdigest()
    )
    monkeypatch.setattr(pool_tool, "OLD_ROWS", 5)
    monkeypatch.setattr(pool_tool, "current_fingerprints", lambda _root: current)
    with pytest.raises(DataIntegrityError):
        pool_tool.apply(root, old, csv_path)
    assert (root / pilot.POOL).read_text() == "stale\n"


def test_the_tool_refuses_an_old_pool_that_is_not_the_pinned_one(tmp_path: Path) -> None:
    old, csv_path, root = write_root(tmp_path)
    with pytest.raises(DataIntegrityError):
        pool_tool.apply(root, old, csv_path)
    assert (root / pilot.POOL).read_text() == "stale\n"
