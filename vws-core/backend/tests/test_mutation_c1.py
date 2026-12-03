"""OPS-06: S2 kill-evidence plan, chunk shards and aggregate (survivor, missing and non-assertion failures)."""

import json
from pathlib import Path
from typing import Any

import pytest

from backend.core.errors import DataIntegrityError
from scripts import mutation_c1 as c1
from scripts.mutation_fingerprints import read_map
from scripts.mutation_inventory import build_manifest

ROOT = Path(__file__).resolve().parents[2]


def good_rows(root: Path = ROOT) -> dict[str, list[dict[str, Any]]]:
    fingerprints = {row["new_id"]: row["fingerprint"] for row in read_map(root) if row["new_id"]}
    return {
        chunk["chunk"]: [
            {
                "id": key,
                "fingerprint": fingerprints[key],
                "line": 1,
                "operator": "operator_x",
                "mutated_text": "x",
                "reason": "assertion",
                "killing_test": "backend/tests/test_x.py::test_a",
            }
            for key in chunk["ids"]
        ]
        for chunk in c1.verified_chunks(root)
    }


def write(directory: Path, rows: dict[str, list[dict[str, Any]]]) -> None:
    for name, items in rows.items():
        (directory / (name + "-c1-rows.csv")).write_bytes(c1.encoded_rows(items))


def test_C1_target_is_every_new_row_plus_the_pinned_extras_and_chunks_stay_under_the_limit() -> (
    None
):
    new, extra = c1.target_ids(ROOT)
    plan = c1.plan(ROOT)
    assert len(new) == 292 and len(extra) == 0 and not new & extra
    ids = [key for chunk in plan["chunks"] for key in chunk["ids"]]
    assert len(ids) == len(set(ids)) == plan["target"] == 292 and set(ids) == new | extra
    assert all(
        chunk["projected_minutes"]
        == round(c1.chunk_minutes(tuple(chunk["additional_tests"]), chunk["ids"]), 1)
        and chunk["projected_minutes"] <= c1.LIMIT_MINUTES
        for chunk in plan["chunks"]
    )
    assert c1.verified_chunks(ROOT) == plan["chunks"]


@pytest.mark.parametrize("tamper", ["add_id", "drop_id", "reason", "trailing_byte"])
def test_C1_extra_id_list_is_hash_pinned(tmp_path: Path, tamper: str) -> None:
    committed = (ROOT / c1.EXTRA_PATH).read_bytes()
    data = json.loads(committed)
    # The untouched committed bytes pass the pin (so a wrong pin or an edited committed list fails here).
    (tmp_path / "config").mkdir()
    (tmp_path / c1.EXTRA_PATH).write_bytes(committed)
    assert c1.extra_ids(tmp_path) == frozenset(data["ids"])
    current = sorted(row["new_id"] for row in read_map(ROOT) if row["new_id"] and row["old_id"])
    if tamper == "add_id":
        data["ids"] = sorted({*data["ids"], current[0]})
    elif tamper == "drop_id":  # drop one ID; on an empty list, swap in another existing ID
        data["ids"] = data["ids"][1:] if data["ids"] else [current[-1]]
    elif tamper == "reason":
        data["reason"] = data["reason"] + " (edited)"
    tampered = (json.dumps(data, ensure_ascii=True, indent=2) + "\n").encode("utf-8")
    if tamper == "trailing_byte":
        tampered = committed + b"\n"
    assert tampered != committed  # every tamper really changes the file; none is a silent no-op
    (tmp_path / c1.EXTRA_PATH).write_bytes(tampered)
    with pytest.raises(DataIntegrityError, match="C1 extra-ID list hash"):
        c1.extra_ids(tmp_path)


def test_C1_chunk_is_a_native_shard_and_normal_children_are_not_chunks() -> None:
    assert c1.chunk_shard(ROOT, "executor-b-2-1") is None
    with pytest.raises(DataIntegrityError, match="unknown C1 chunk"):
        c1.chunk_shard(ROOT, "c1-99")
    shard = c1.chunk_shard(ROOT, "c1-1")
    assert shard is not None and shard.ids == tuple(c1.verified_chunks(ROOT)[0]["ids"])


def test_C1_native_manifest_for_a_chunk_selects_exactly_its_ids() -> None:
    manifest = build_manifest(ROOT, "c1-3")
    chunk = c1.verified_chunks(ROOT)[2]
    assert manifest["shard"] == "c1-3" and manifest["selected"] == chunk["ids"]
    assert manifest["patterns"] == chunk["ids"] and manifest["expected_count"] == chunk["count"]


def test_C1_aggregate_passes_only_when_every_target_has_an_assertion_kill(tmp_path: Path) -> None:
    write(tmp_path, good_rows())
    summary = c1.aggregate(ROOT, tmp_path)
    assert summary["target"] == 292 and summary["assertion_kills"] == 292
    assert (tmp_path / "c1-evidence.csv").is_file()


@pytest.mark.parametrize(
    "bad", ["survived", "timeout", "crash", "suspicious", "caught by type check"]
)
def test_C1_aggregate_rejects_a_survivor_or_a_kill_that_is_not_an_assertion(
    tmp_path: Path, bad: str
) -> None:
    rows = good_rows()
    rows["c1-2"][0]["reason"] = bad
    write(tmp_path, rows)
    with pytest.raises(DataIntegrityError, match="survivor or non-assertion kill"):
        c1.aggregate(ROOT, tmp_path)
    summary = json.loads((tmp_path / "c1-summary.json").read_text(encoding="utf-8"))
    assert summary["assertion_kills"] == 291


def test_C1_aggregate_rejects_an_assertion_kill_without_a_killing_test_or_with_a_wrong_fingerprint(
    tmp_path: Path,
) -> None:
    rows = good_rows()
    rows["c1-1"][0]["killing_test"] = ""
    write(tmp_path, rows)
    with pytest.raises(DataIntegrityError, match="survivor or non-assertion kill"):
        c1.aggregate(ROOT, tmp_path)
    rows = good_rows()
    rows["c1-1"][0]["fingerprint"] = "sha256:" + "0" * 64
    write(tmp_path, rows)
    with pytest.raises(DataIntegrityError, match="survivor or non-assertion kill"):
        c1.aggregate(ROOT, tmp_path)


@pytest.mark.parametrize("fault", ["missing-chunk", "missing-row", "extra-row", "duplicate-row"])
def test_C1_aggregate_rejects_missing_or_unexpected_rows(tmp_path: Path, fault: str) -> None:
    rows = good_rows()
    if fault == "missing-chunk":
        del rows["c1-4"]
    elif fault == "missing-row":
        rows["c1-4"].pop()
    elif fault == "extra-row":
        rows["c1-4"].append({**rows["c1-4"][0], "id": "backend.x__mutmut_1"})
    else:
        rows["c1-4"].append(dict(rows["c1-4"][0]))
    write(tmp_path, rows)
    with pytest.raises(DataIntegrityError, match="C1 chunk rows"):
        c1.aggregate(ROOT, tmp_path)


def test_C1_kill_row_names_the_first_assertion_test_and_ignores_crashes() -> None:
    record = {
        "id": "a__mutmut_1",
        "fingerprint": "sha256:x",
        "native_status": "killed",
        "reason": "assertion",
    }
    detail = {
        "line": 7,
        "operator": "op",
        "mutated_text": "y",
        "failures": [
            {"test": "t::crash", "kind": "crash"},
            {"test": "t::b", "kind": "assertion"},
            {"test": "t::a", "kind": "assertion"},
        ],
    }
    assert c1.kill_row(record, detail)["killing_test"] == "t::a"
    survivor = {**record, "native_status": "survived", "reason": "survived"}
    row = c1.kill_row(survivor, {**detail, "failures": []})
    assert row["reason"] == "survived" and row["killing_test"] == ""


def test_C1_workflow_is_dispatch_plus_branch_push_read_only_no_secrets_and_matches_the_plan() -> (
    None
):
    import yaml

    path = ROOT.parent / ".github/workflows/s2-kill-evidence.yml"
    text = path.read_text(encoding="utf-8")
    workflow = yaml.safe_load(text)
    assert workflow[True] == {"workflow_dispatch": {}, "push": {"branches": ["s2-repin"]}}
    assert workflow["permissions"] == {"contents": "read"}
    assert "secrets." not in text and "continue-on-error" not in text
    chunks = [chunk["chunk"] for chunk in c1.verified_chunks(ROOT)]
    assert workflow["jobs"]["kill-evidence"]["strategy"]["matrix"]["chunk"] == chunks
    assert workflow["jobs"]["kill-evidence"]["timeout-minutes"] <= 120
    assert (ROOT / ".github/workflows/s2-kill-evidence.yml").read_bytes() == path.read_bytes()
    ci = (ROOT.parent / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "s2-repin" not in ci  # ci.yml is untouched by this workflow
