"""OPS-06: S2 kill evidence. Plan, run and aggregate native mutation checks for the C1 target IDs only.

The target is every NEW map row (``new_id`` with an empty ``old_id``) plus the pinned extra IDs whose
pilot exception was lost. Each chunk runs through the unchanged native shard runner; an aggregate step
fails on any survivor, any missing row or any kill that is not an audited assertion kill.
"""

from __future__ import annotations

import csv
import functools
import hashlib
import io
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

from scripts.check_mutations import approved_equivalents
from scripts.mutation_fingerprints import BASE_COMMIT_URL, mutation_rows, read_map
from scripts.mutation_inventory import Shard, load_shards, require

CHUNKS_PATH = "config/mutation-c1-chunks.json"
EXTRA_PATH = "config/mutation-c1-extra-ids.json"
# SHA-256 of EXTRA_PATH: the pilot-pool IDs that lost their exception (reviewed, never edited by hand).
EXTRA_SHA256 = "sha256:a627401e52d64d48af808997228ba297d9b8c63298979358d49073cfc1489393"
RESULTS = "build/mutation-results"
LIMIT_MINUTES = 100.0
MAX_CHUNK = 50
# R1: C1 selects these tests in addition to its home shard's, listed first. test_attempt_fence.py is the only existing file
# that reaches the abandoned-attempt code (run 46207424790: 55 "no tests" rows and many survivors there);
# test_executor_transport_ledger.py holds the exact-type, exact-message kill tests for the transport ledger. The 135 normal
# children keep their approved selection.
C1_ADDITIONAL_TESTS: tuple[str, ...] = (
    "backend/tests/test_executor_transport_ledger.py",
    "backend/tests/test_attempt_fence.py",
)
# Measured-overhead model (replaces the flat 2.0 minutes per ID, which ignored a fixed 23-45 minute overhead per chunk and
# the 9 minute test_attempt_fence.py pass). Worst-case minutes of a chunk =
#   SETUP + HOME_PASS (stats + clean + forced-fail of the home selection) + EXTRA_PASSES x sum(TEST_PASS of the C1 files)
#   + sum over its IDs of max(MIN_ID_MINUTES, WORKER_FACTOR x MUTANT_SECONDS[function] / 60).
# Sources: CI run 46207424790 (c1-1..c1-5 audit files: F0 max 45.3 = SETUP + HOME_PASS, b max 0.448 = (job - F0) / mutant sum,
# per-function mean mutant seconds) and the session-nov30b local post-R1 maxima (258 audit) for the two functions that were
# "no tests" in CI. test_attempt_fence.py 543 s and the ledger file 33 s per pass were measured in session-dec01a (333).
SETUP_MINUTES = 3.0
HOME_PASS_MINUTES = 42.3
EXTRA_PASSES = 2  # stats and clean; the forced-fail run stops at its first failure
TEST_PASS_MINUTES: dict[str, float] = {
    "backend/tests/test_executor_transport_ledger.py": 0.55,
    "backend/tests/test_attempt_fence.py": 9.05,
}
# Re-plan v2 (block 15 paperwork, Boss amendment 16:42 CT): every function is priced at FULL measured weight. The earlier 0.45
# factor was fitted as (job time - F0) / sum of mutant seconds on mutants that mostly die early; a surviving or hanging
# mutant costs its whole measured time, so a chunk's stated worst case must be the full-weight sum.
WORKER_FACTOR = 1.0
MIN_ID_MINUTES = 0.5
# At most one _submit ID per chunk: _submit is priced at its mutmut timeout, so two of them in one chunk would not fit.
MAX_SUBMIT_PER_CHUNK = 1
# Seconds per executed mutant by source function. _submit is the timeout-priced weight 1990 s = max(measured 1098.90 s,
# ceil((1098.90 + 1) x 0.9 x 2) + 10) from the accepted 13746e4 solo mapped _submit run (session-dec01i).
MUTANT_SECONDS: dict[str, int] = {
    "__init__": 3,
    "_cancel_and_poll": 343,
    "_confirm_abandoned_submit": 263,
    "_durable_transport_proof": 123,
    "_finalize_entry_cancellation": 56,
    "_journaled_stop_repair": 685,
    "_lookup": 110,
    "_lookup_after_attempt": 58,
    "_outcome": 569,
    "_read_bound": 335,
    "_record_transport": 11,
    "_submit": 1990,
}
ROW_FIELDS = ("id", "fingerprint", "line", "operator", "mutated_text", "reason", "killing_test")


def source_function(key: str) -> str:
    return key.rsplit("__mutmut_", 1)[0]


def function_name(key: str) -> str:
    return source_function(key).rsplit("ǁ", 1)[-1]


def fixed_overhead(tests: tuple[str, ...]) -> float:
    """Minutes every chunk costs before its first mutant: setup, the home passes and the extra C1 file passes."""
    require(
        set(C1_ADDITIONAL_TESTS) <= set(TEST_PASS_MINUTES),
        "C1 test file without a measured pass time",
    )
    extra = sum(TEST_PASS_MINUTES[path] for path in C1_ADDITIONAL_TESTS if path in tests)
    return round(SETUP_MINUTES + HOME_PASS_MINUTES + EXTRA_PASSES * extra, 3)


def id_minutes(key: str) -> float:
    name = function_name(key)
    require(name in MUTANT_SECONDS, "C1 function without a measured mutant time: " + name)
    return round(max(MIN_ID_MINUTES, WORKER_FACTOR * MUTANT_SECONDS[name] / 60), 3)


def chunk_minutes(tests: tuple[str, ...], ids: list[str]) -> float:
    return round(fixed_overhead(tests) + sum(id_minutes(key) for key in ids), 3)


def submit_count(ids: list[str]) -> int:
    return sum(function_name(key) == "_submit" for key in ids)


def fill(keys: list[str], tests: tuple[str, ...], budget: float) -> list[list[str]]:
    """Contiguous greedy fill: at most MAX_CHUNK IDs, MAX_SUBMIT_PER_CHUNK _submit IDs and `budget` worst-case minutes."""
    chunks: list[list[str]] = []
    current: list[str] = []
    for key in keys:
        if current and (
            len(current) == MAX_CHUNK
            or submit_count([*current, key]) > MAX_SUBMIT_PER_CHUNK
            or chunk_minutes(tests, [*current, key]) > budget + 1e-9
        ):
            chunks.append(current)
            current = []
        current.append(key)
    chunks.append(current)
    return chunks


def split(keys: list[str], tests: tuple[str, ...]) -> list[list[str]]:
    """Fewest chunks that fit LIMIT_MINUTES, then the smallest worst chunk (balanced), in the tool's own ID order."""
    require(
        all(chunk_minutes(tests, [key]) <= LIMIT_MINUTES for key in keys),
        "a single C1 ID exceeds the chunk limit",
    )
    fewest = len(fill(keys, tests, LIMIT_MINUTES))
    low, high = 0, round(LIMIT_MINUTES * 10)
    while low < high:
        middle = (low + high) // 2
        if len(fill(keys, tests, middle / 10)) <= fewest:
            high = middle
        else:
            low = middle + 1
    return fill(keys, tests, low / 10)


def native_number(key: str) -> int:
    return int(key.rsplit("__mutmut_", 1)[1])


def extra_ids(root: Path) -> frozenset[str]:
    raw = (root / EXTRA_PATH).read_bytes()
    require("sha256:" + hashlib.sha256(raw).hexdigest() == EXTRA_SHA256, "C1 extra-ID list hash")
    data = json.loads(raw)
    ids: list[str] = data["ids"]
    require(
        data["schema_version"] == 1
        and data["base_commit_url"] == BASE_COMMIT_URL
        and ids == sorted(set(ids))
        and all("__mutmut_" in key for key in ids),
        "C1 extra-ID list format",
    )
    return frozenset(ids)


def target_ids(root: Path) -> tuple[frozenset[str], frozenset[str]]:
    """(NEW map rows, extra IDs); the extras must exist and must not repeat a NEW row."""
    mapping = read_map(root)
    new = frozenset(row["new_id"] for row in mapping if row["new_id"] and not row["old_id"])
    current = {row["new_id"] for row in mapping if row["new_id"]}
    extra = extra_ids(root)
    require(extra <= current and not extra & new, "C1 extra IDs must be existing, non-NEW IDs")
    return new, extra


@functools.cache
def cached_plan(root: Path) -> str:
    return json.dumps(plan(root), ensure_ascii=True, indent=2) + "\n"


def plan(root: Path) -> dict[str, Any]:
    """Contiguous chunks per (paths, additional tests) group, each projected (worst case) <= the limit."""
    new, extra = target_ids(root)
    target = new | extra
    shards = load_shards(root / "config/mutation-shards.json")
    home: dict[str, Shard] = {key: shard for shard in shards for key in shard.ids}
    require(target <= set(home), "C1 target ID outside the partition")
    groups: dict[tuple[tuple[str, ...], tuple[str, ...]], list[str]] = defaultdict(list)
    for key in sorted(target, key=lambda k: (source_function(k), native_number(k))):
        require(
            not set(C1_ADDITIONAL_TESTS) & set(home[key].additional_tests)
            and all((root / path).is_file() for path in C1_ADDITIONAL_TESTS),
            "C1 additional test missing or already selected",
        )
        groups[home[key].paths, C1_ADDITIONAL_TESTS + home[key].additional_tests].append(key)
    chunks: list[dict[str, Any]] = []
    for (paths, tests), keys in sorted(groups.items()):
        for ids in split(keys, tests):
            chunks.append(
                {
                    "chunk": "c1-" + str(len(chunks) + 1),
                    "parent": home[ids[0]].parent,
                    "paths": list(paths),
                    "additional_tests": list(tests),
                    "count": len(ids),
                    "overhead_minutes": round(fixed_overhead(tests), 1),
                    "projected_minutes": round(chunk_minutes(tests, ids), 1),
                    "ids": ids,
                }
            )
    require(
        all(
            c["projected_minutes"] <= LIMIT_MINUTES
            and c["count"] <= MAX_CHUNK
            and submit_count(c["ids"]) <= MAX_SUBMIT_PER_CHUNK
            for c in chunks
        ),
        "C1 chunk over the limit",
    )
    return {
        "schema_version": 1,
        "base_commit_url": BASE_COMMIT_URL,
        "model": {
            "setup_minutes": SETUP_MINUTES,
            "home_pass_minutes": HOME_PASS_MINUTES,
            "extra_passes": EXTRA_PASSES,
            "test_pass_minutes": TEST_PASS_MINUTES,
            "worker_factor": WORKER_FACTOR,
            "min_id_minutes": MIN_ID_MINUTES,
            "mutant_seconds": MUTANT_SECONDS,
        },
        "limit_minutes": LIMIT_MINUTES,
        "new_rows": len(new),
        "extra_ids": len(extra),
        "target": len(target),
        "chunks": chunks,
    }


def encoded_plan(root: Path) -> bytes:
    return cached_plan(root).encode("utf-8")


def verified_chunks(root: Path) -> list[dict[str, Any]]:
    """The committed chunk file must equal the deterministic plan."""
    raw = (root / CHUNKS_PATH).read_bytes()
    require(raw == encoded_plan(root), "C1 chunk plan differs from the deterministic plan")
    chunks: list[dict[str, Any]] = json.loads(raw)["chunks"]
    return chunks


MATRIX_WORKFLOW = ".github/workflows/s2-kill-evidence.yml"
MATRIX_BLOCK = re.compile(r"(      matrix:\n        chunk:\n)((?:          - c1-\d+\n)+)")


def matrix_text(workflow: str, names: list[str]) -> str:
    """The workflow text with its chunk matrix replaced by the plan's chunk names (nothing else changes)."""
    require(len(MATRIX_BLOCK.findall(workflow)) == 1, "workflow chunk matrix block")
    require(bool(names) and len(names) == len(set(names)), "chunk names")
    block = "".join(f"          - {name}\n" for name in names)
    return MATRIX_BLOCK.sub(lambda match: match.group(1) + block, workflow)


def matrix_outputs(root: Path) -> dict[Path, bytes]:
    """Both committed copies of the workflow (repo root and vws-core), regenerated from the deterministic plan."""
    names = [chunk["chunk"] for chunk in json.loads(encoded_plan(root))["chunks"]]
    outputs: dict[Path, bytes] = {}
    for path in (root.parent / MATRIX_WORKFLOW, root / MATRIX_WORKFLOW):
        outputs[path] = matrix_text(path.read_text(encoding="utf-8"), names).encode("utf-8")
    return outputs


def chunk_shard(root: Path, name: str) -> Shard | None:
    """A C1 chunk as a native shard (so the unchanged runner and manifest builder apply), or None."""
    if re.fullmatch(r"c1-\d+", name) is None:
        return None
    rows = {row["chunk"]: row for row in verified_chunks(root)}
    require(name in rows, "unknown C1 chunk")
    row = rows[name]
    return Shard(
        name,
        row["parent"],
        tuple(row["paths"]),
        tuple(row["additional_tests"]),
        tuple(row["ids"]),
        "c1",
    )


def kill_row(record: dict[str, Any], detail: dict[str, Any]) -> dict[str, Any]:
    tests = sorted(
        {failure["test"] for failure in detail["failures"] if failure["kind"] == "assertion"}
    )
    return {
        "id": record["id"],
        "fingerprint": record["fingerprint"],
        "line": detail["line"],
        "operator": detail["operator"],
        "mutated_text": detail["mutated_text"],
        "reason": record["reason"]
        if record["native_status"] == "killed"
        else record["native_status"],
        "killing_test": tests[0] if tests else "",
    }


def chunk_rows(root: Path, name: str) -> list[dict[str, Any]]:
    report = json.loads((root / RESULTS / (name + ".json")).read_text(encoding="utf-8"))
    selected: list[str] = report["manifest"]["selected"]
    audit = {row["id"]: row for row in report.get("fingerprint_records", [])}
    details: dict[str, dict[str, Any]] = {}
    for filename in report["manifest"]["paths"]:
        for mutation in mutation_rows(filename, (root / filename).read_text(encoding="utf-8")):
            details[mutation["id"]] = {
                "line": mutation["line"],
                "operator": mutation["operator"],
                "mutated_text": mutation["mutated_text"],
                "failures": [],
            }
    rows = []
    for key in selected:
        record = audit.get(key) or {
            "id": key,
            "fingerprint": report["manifest"]["fingerprints"][key],
            "native_status": "not checked",
            "reason": "missing",
        }
        rows.append(
            kill_row(record, {**details[key], "failures": audit.get(key, {}).get("failures", [])})
        )
    return rows


def encoded_rows(rows: list[dict[str, Any]]) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=ROW_FIELDS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(sorted(rows, key=lambda row: (row["fingerprint"], row["id"])))
    return stream.getvalue().encode("utf-8")


def aggregate(root: Path, directory: Path) -> dict[str, Any]:
    """Fail on any survivor, any missing or extra row, or any kill that is not an assertion kill."""
    chunks = verified_chunks(root)
    new, extra = target_ids(root)
    fingerprints = {row["new_id"]: row["fingerprint"] for row in read_map(root) if row["new_id"]}
    rows: list[dict[str, str]] = []
    for chunk in chunks:
        path = directory / (chunk["chunk"] + "-c1-rows.csv")
        require(path.is_file(), "C1 chunk rows missing: " + chunk["chunk"])
        with path.open(encoding="utf-8", newline="") as stream:
            reader = csv.DictReader(stream)
            require(tuple(reader.fieldnames or ()) == ROW_FIELDS, "C1 row columns")
            chunk_rows_read = list(reader)
        require(
            [row["id"] for row in sorted(chunk_rows_read, key=lambda r: r["id"])]
            == sorted(chunk["ids"]),
            "C1 chunk rows differ from the plan: " + chunk["chunk"],
        )
        rows.extend(chunk_rows_read)
    ids = [row["id"] for row in rows]
    require(
        len(ids) == len(set(ids)) and set(ids) == set(new | extra), "C1 rows differ from target"
    )
    # Owner-approved equivalents (approved_equivalents(), nothing else) may survive here; every other ID must be an assertion kill.
    approved = approved_equivalents(root / "config/tax-equivalent-mutants.json")
    exempt = [
        row["id"]
        for row in rows
        if row["id"] in approved
        and row["reason"] == "survived"
        and row["fingerprint"] == fingerprints[row["id"]]
    ]
    survivors = [
        row["id"] for row in rows if row["reason"] == "survived" and row["id"] not in exempt
    ]
    bad = [
        row["id"]
        for row in rows
        if row["id"] not in exempt
        and (
            row["reason"] != "assertion"
            or not row["killing_test"]
            or row["fingerprint"] != fingerprints[row["id"]]
        )
    ]
    summary = {
        "target": len(ids),
        "new_rows": len(new),
        "extra_ids": len(extra),
        "assertion_kills": len(ids) - len(bad) - len(exempt),
        "approved_equivalents": sorted(exempt),
        "survivors": sorted(survivors),
        "not_assertion_kills": sorted(bad),
    }
    (directory / "c1-evidence.csv").write_bytes(encoded_rows([dict(row) for row in rows]))
    (directory / "c1-summary.json").write_text(
        json.dumps(summary, ensure_ascii=True, indent=2) + "\n", encoding="utf-8"
    )
    require(not bad and not survivors, "C1 survivor or non-assertion kill")
    return summary


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    root = Path.cwd()
    try:
        if mode == "plan":
            content = encoded_plan(root)
            if "--check" in sys.argv:
                require(
                    (root / CHUNKS_PATH).read_bytes() == content, "committed C1 chunk plan differs"
                )
            else:
                (root / CHUNKS_PATH).write_bytes(content)
            data = json.loads(content)
            print(
                "C1 plan PASS:",
                data["target"],
                "target IDs;",
                len(data["chunks"]),
                "chunks;",
                "max projected minutes",
                max(c["projected_minutes"] for c in data["chunks"]),
            )
            for chunk in data["chunks"]:
                print(
                    "  ",
                    chunk["chunk"],
                    chunk["count"],
                    "IDs",
                    chunk["projected_minutes"],
                    "min worst case",
                )
        elif mode == "matrix":
            for path, text in matrix_outputs(root).items():
                if "--check" in sys.argv:
                    require(
                        path.read_bytes() == text, "workflow chunk matrix differs from the plan"
                    )
                else:
                    path.write_bytes(text)
            print(
                "C1 matrix PASS:",
                "checked" if "--check" in sys.argv else "written",
                "2 workflow copies",
            )
        elif mode == "rows":
            name = os.environ["VWS_MUTATION_SHARD"]
            rows = chunk_rows(root, name)
            (root / RESULTS / (name + "-c1-rows.csv")).write_bytes(encoded_rows(rows))
            print("C1 rows written:", name, len(rows))
        elif mode == "aggregate":
            summary = aggregate(root, root / RESULTS)
            print("C1 aggregate PASS:", json.dumps(summary, sort_keys=True))
        else:
            print(
                "Usage: python -m scripts.mutation_c1 plan [--check] | matrix [--check] | rows | aggregate"
            )
            return 2
        return 0
    except Exception as error:
        print("C1 FAIL:", type(error).__name__, error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
