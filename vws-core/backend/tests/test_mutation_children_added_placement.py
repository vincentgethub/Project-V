"""OPS-06: explicit, hash-pinned placement of the approved shared-owner NEW IDs, and an exact stripe exclusion."""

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
SOURCE = "backend.execution.alpaca_executor.xǁAlpacaExecutorǁ_submit"


def manifest(**override: Any) -> dict[str, Any]:
    ids = [SOURCE + "__mutmut_" + str(number) for number in (1, 2, 3)]
    entry = {
        "source_function": SOURCE,
        "reason": "approved shared-owner IDs placed by measured shard headroom",
        "commit_url": "https://github.com/vincentgethub/Project-V/commit/" + "c" * 40,
        "placement": [
            {"child": "executor-b-3-2", "ids": ids[:2]},
            {"child": "executor-b-1-2", "ids": ids[2:]},
        ],
    }
    entry.update(override)
    return {"schema_version": 1, "base_commit_url": BASE_COMMIT_URL, "entries": [entry]}


def write(tmp_path: Path, data: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "config").mkdir(exist_ok=True)
    raw = (json.dumps(data, ensure_ascii=True, indent=2) + "\n").encode("utf-8")
    (tmp_path / children.ADDED_PLACEMENT_PATH).write_bytes(raw)
    monkeypatch.setattr(
        children, "ADDED_PLACEMENT_SHA256", "sha256:" + hashlib.sha256(raw).hexdigest()
    )
    for name in ("mutation-parent-jobs.json", "mutation-child-counts.json"):
        (tmp_path / "config" / name).write_bytes((ROOT / "config" / name).read_bytes())
    return tmp_path


def test_OPS_06_placement_names_the_owner_through_the_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    placed = children.added_id_placement(write(tmp_path, manifest(), monkeypatch))
    assert placed == {
        SOURCE + "__mutmut_1": ("executor-b-3", "executor-b-3-2"),
        SOURCE + "__mutmut_2": ("executor-b-3", "executor-b-3-2"),
        SOURCE + "__mutmut_3": ("executor-b-1", "executor-b-1-2"),
    }


@pytest.mark.parametrize("tamper", ["extra-entry", "dropped-id", "reordered"])
def test_OPS_06_added_placement_manifest_is_hash_pinned(tmp_path: Path, tamper: str) -> None:
    (tmp_path / "config").mkdir()
    data = json.loads((ROOT / children.ADDED_PLACEMENT_PATH).read_text(encoding="utf-8"))
    if tamper == "extra-entry":
        data["entries"].append({**data["entries"][0], "source_function": "x"})
    elif tamper == "dropped-id":
        data["entries"][0]["placement"][0]["ids"].pop()
    else:
        data["entries"].reverse()
    (tmp_path / children.ADDED_PLACEMENT_PATH).write_text(
        json.dumps(data, ensure_ascii=True, indent=2) + "\n", encoding="utf-8"
    )
    with pytest.raises(DataIntegrityError, match="added-ID placement manifest hash"):
        children.added_id_placement(tmp_path)


@pytest.mark.parametrize(
    "bad",
    [
        {"commit_url": "not-a-url"},
        {"reason": ""},
        {"placement": [{"child": "executor-b-2-99", "ids": [SOURCE + "__mutmut_1"]}]},
        {"placement": [{"child": "no-such-parent-1", "ids": [SOURCE + "__mutmut_1"]}]},
        {"placement": [{"child": "executor-b-2-1", "ids": ["other.fn__mutmut_1"]}]},
        {
            "placement": [
                {"child": "executor-b-2-1", "ids": [SOURCE + "__mutmut_1"]},
                {"child": "executor-b-2-2", "ids": [SOURCE + "__mutmut_1"]},
            ]
        },
        {"placement": [{"child": "risk-sizing-1-1", "ids": [SOURCE + "__mutmut_1"]}]},
    ],
)
def test_OPS_06_malformed_added_placement_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: dict[str, Any]
) -> None:
    root = write(tmp_path, manifest(**bad), monkeypatch)
    with pytest.raises(DataIntegrityError, match="added-ID placement manifest"):
        children.added_id_placement(root)


def test_OPS_06_stripe_exclusion_must_equal_the_manifest_set_exactly() -> None:
    named = {"a__mutmut_1", "a__mutmut_2", "a__mutmut_3"}
    children.require_stripe_exclusion(set(named), set(named))
    for excluded in (
        {"a__mutmut_1", "a__mutmut_2"},  # a prefix of the manifest set
        {"a__mutmut_1", "a__mutmut_3"},  # a subset
        named | {"a__mutmut_4"},  # a superset
        {"a__mutmut_1", "a__mutmut_2", "a__mutmut_4"},  # same size, different member
        set(),
    ):
        with pytest.raises(DataIntegrityError, match="stripe exclusion differs from manifest set"):
            children.require_stripe_exclusion(excluded, set(named))


def test_OPS_06_approved_ids_sit_in_their_explicit_children_and_off_the_old_children() -> None:
    approved = children.approved_additions(ROOT)
    placed = children.added_id_placement(ROOT)
    assert set(placed) == set(approved)  # exact-set check, not a subset
    split = children.build_split(ROOT)
    holders = {key: row["shard"] for row in split["shards"] for key in row["ids"]}
    for key, (owner, child) in placed.items():
        assert holders[key] == child and child.rsplit("-", 1)[0] == owner
    assert not {holders[key] for key in approved} & {"executor-a-1-1", "executor-b-1-1"}
    keys = [key for row in split["shards"] for key in row["ids"]]
    assert len(keys) == len(set(keys)) == EXPECTED_TOTAL
