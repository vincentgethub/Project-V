"""OPS-06: hash-pinned manifest that owns and places NEW IDs of functions with no original owner."""

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from backend.core.errors import DataIntegrityError
from scripts import mutation_children as children
from scripts.mutation_fingerprints import BASE_COMMIT_URL
from scripts.mutation_inventory import EXPECTED_TOTAL

ROOT = Path(__file__).resolve().parents[2]

SOURCE = "backend.execution.alpaca_executor.xǁAlpacaExecutorǁ_new_fn"


def manifest(**override: Any) -> dict[str, Any]:
    ids = [SOURCE + "__mutmut_" + str(number) for number in (1, 2, 3)]
    entry = {
        "source_function": SOURCE,
        "owner": "executor-b-2",
        "reason": "function introduced after the baseline; owner chosen by measured shard headroom",
        "commit_url": "https://github.com/vincentgethub/Project-V/commit/" + "c" * 40,
        "placement": [
            {"child": "executor-b-2-20", "ids": ids[:2]},
            {"child": "executor-b-2-18", "ids": ids[2:]},
        ],
    }
    entry.update(override)
    return {
        "schema_version": 1,
        "base_commit_url": BASE_COMMIT_URL,
        "entries": [entry],
    }


def write(tmp_path: Path, data: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "config").mkdir(exist_ok=True)
    raw = (json.dumps(data, ensure_ascii=True, indent=2) + "\n").encode("utf-8")
    (tmp_path / children.NEW_FUNCTIONS_PATH).write_bytes(raw)
    monkeypatch.setattr(
        children, "NEW_FUNCTIONS_SHA256", "sha256:" + hashlib.sha256(raw).hexdigest()
    )
    for name in ("mutation-parent-jobs.json", "mutation-child-counts.json"):
        (tmp_path / "config" / name).write_bytes((ROOT / "config" / name).read_bytes())
    return tmp_path


def test_OPS_06_listed_ownerless_new_ids_get_their_owner_and_explicit_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = write(tmp_path, manifest(), monkeypatch)
    placed = children.new_function_placement(root)
    assert {key: placed[key] for key in sorted(placed)} == {
        SOURCE + "__mutmut_1": ("executor-b-2", "executor-b-2-20"),
        SOURCE + "__mutmut_2": ("executor-b-2", "executor-b-2-20"),
        SOURCE + "__mutmut_3": ("executor-b-2", "executor-b-2-18"),
    }


def test_OPS_06_ownerless_new_id_not_in_the_manifest_fails_closed() -> None:
    with pytest.raises(DataIntegrityError, match="NEW mutation source-function owner"):
        children.new_function_owner("m.f__mutmut_9", {})


@pytest.mark.parametrize("tamper", ["extra-entry", "dropped-id", "reordered"])
def test_OPS_06_new_function_manifest_is_hash_pinned(tmp_path: Path, tamper: str) -> None:
    (tmp_path / "config").mkdir()
    data = json.loads((ROOT / children.NEW_FUNCTIONS_PATH).read_text(encoding="utf-8"))
    if tamper == "extra-entry":
        data["entries"].append({**data["entries"][0], "source_function": "x"})
    elif tamper == "dropped-id":
        data["entries"][0]["placement"][0]["ids"].pop()
    else:
        data["entries"].reverse()
    (tmp_path / children.NEW_FUNCTIONS_PATH).write_text(
        json.dumps(data, ensure_ascii=True, indent=2) + "\n", encoding="utf-8"
    )
    with pytest.raises(DataIntegrityError, match="new-function manifest hash"):
        children.new_function_placement(tmp_path)


@pytest.mark.parametrize(
    "bad",
    [
        {"owner": "no-such-parent"},
        {"commit_url": "not-a-url"},
        {"reason": ""},
        {
            "placement": [{"child": "executor-a-1-1", "ids": [SOURCE + "__mutmut_1"]}]
        },  # not a child of the owner
        {
            "placement": [{"child": "executor-b-2-99", "ids": [SOURCE + "__mutmut_1"]}]
        },  # no such child
        {
            "placement": [{"child": "executor-b-2-1", "ids": ["other.fn__mutmut_1"]}]
        },  # wrong function
        {
            "placement": [
                {"child": "executor-b-2-1", "ids": [SOURCE + "__mutmut_1"]},
                {"child": "executor-b-2-2", "ids": [SOURCE + "__mutmut_1"]},  # placed twice
            ]
        },
    ],
)
def test_OPS_06_malformed_manifest_entries_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: dict[str, Any]
) -> None:
    root = write(tmp_path, manifest(**bad), monkeypatch)
    with pytest.raises(DataIntegrityError, match="new-function manifest"):
        children.new_function_placement(root)


def test_OPS_06_manifest_must_equal_the_ownerless_new_set_exactly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ownerless = {SOURCE + "__mutmut_1", SOURCE + "__mutmut_2", SOURCE + "__mutmut_3"}
    root = write(tmp_path, manifest(), monkeypatch)
    placed = children.new_function_placement(root)
    children.require_manifest_equals(set(placed), ownerless)
    with pytest.raises(DataIntegrityError, match="differs from ownerless NEW IDs"):
        children.require_manifest_equals(set(placed), ownerless | {SOURCE + "__mutmut_4"})
    with pytest.raises(DataIntegrityError, match="differs from ownerless NEW IDs"):
        children.require_manifest_equals(set(placed) | {"m.g__mutmut_1"}, ownerless)


def test_OPS_06_placed_ids_land_in_their_child_and_move_no_existing_id() -> None:
    placed = children.new_function_placement(ROOT)
    counts = children.child_counts(ROOT)
    owned = children.owned_mutants(ROOT)
    approved = children.approved_additions(ROOT)
    split = children.build_split(ROOT)
    holders = {key: row["shard"] for row in split["shards"] for key in row["ids"]}
    assert placed
    for key, (owner, child) in placed.items():
        assert holders[key] == child and child.rsplit("-", 1)[0] == owner
    for owner, rows in owned.items():
        values = sorted(row for row in rows if row[2] not in approved and row[2] not in placed)
        size = counts[owner]
        for index in range(size):
            child = next(row for row in split["shards"] if row["shard"] == f"{owner}-{index + 1}")
            existing = sorted(k for k in child["ids"] if k not in approved and k not in placed)
            assert existing == sorted(row[2] for row in values[index::size])
    keys = [key for row in split["shards"] for key in row["ids"]]
    assert len(keys) == len(set(keys)) == EXPECTED_TOTAL
