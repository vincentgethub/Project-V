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
import math
import os
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

from scripts.mutation_fingerprints import BASE_COMMIT_URL, mutation_rows, read_map
from scripts.mutation_inventory import Shard, load_shards, require

CHUNKS_PATH = "config/mutation-c1-chunks.json"
EXTRA_PATH = "config/mutation-c1-extra-ids.json"
# SHA-256 of EXTRA_PATH: the pilot-pool IDs that lost their exception (reviewed, never edited by hand).
EXTRA_SHA256 = "sha256:dcfc03684f8b43294c9bc6572c93c236eb55973ad1eb18e7b4a38675a3a69b57"
RESULTS = "build/mutation-results"
# Measured: the slowest executor children in runs 44306742137 and 44234757576 needed about 1.9 to 1.95
# minutes per assigned ID including job setup (lower bounds: those jobs hit the 120 minute limit).
MINUTES_PER_ID = 2.0
LIMIT_MINUTES = 100.0
MAX_CHUNK = math.floor(LIMIT_MINUTES / MINUTES_PER_ID)
# R1: C1 selects these tests in addition to its home shard's, listed first. test_attempt_fence.py is the only existing file
# that reaches the abandoned-attempt code (run 46207424790: 55 "no tests" rows and many survivors there);
# test_executor_transport_ledger.py holds the exact-type, exact-message kill tests for the transport ledger. The 135 normal
# children keep their approved selection.
C1_ADDITIONAL_TESTS: tuple[str, ...] = (
    "backend/tests/test_executor_transport_ledger.py",
    "backend/tests/test_attempt_fence.py",
)
ROW_FIELDS = ("id", "fingerprint", "line", "operator", "mutated_text", "reason", "killing_test")


def source_function(key: str) -> str:
    return key.rsplit("__mutmut_", 1)[0]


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
    """Balanced contiguous chunks per (paths, additional tests) group, each projected <= the limit."""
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
        count = math.ceil(len(keys) / MAX_CHUNK)
        base, rest = divmod(len(keys), count)
        start = 0
        for index in range(count):
            size = base + (1 if index < rest else 0)
            ids = keys[start : start + size]
            start += size
            chunks.append(
                {
                    "chunk": "c1-" + str(len(chunks) + 1),
                    "parent": home[ids[0]].parent,
                    "paths": list(paths),
                    "additional_tests": list(tests),
                    "count": len(ids),
                    "projected_minutes": round(len(ids) * MINUTES_PER_ID, 1),
                    "ids": ids,
                }
            )
    return {
        "schema_version": 1,
        "base_commit_url": BASE_COMMIT_URL,
        "minutes_per_id": MINUTES_PER_ID,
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
    survivors = [row["id"] for row in rows if row["reason"] == "survived"]
    bad = [
        row["id"]
        for row in rows
        if row["reason"] != "assertion"
        or not row["killing_test"]
        or row["fingerprint"] != fingerprints[row["id"]]
    ]
    summary = {
        "target": len(ids),
        "new_rows": len(new),
        "extra_ids": len(extra),
        "assertion_kills": len(ids) - len(bad),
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
        elif mode == "rows":
            name = os.environ["VWS_MUTATION_SHARD"]
            rows = chunk_rows(root, name)
            (root / RESULTS / (name + "-c1-rows.csv")).write_bytes(encoded_rows(rows))
            print("C1 rows written:", name, len(rows))
        elif mode == "aggregate":
            summary = aggregate(root, root / RESULTS)
            print("C1 aggregate PASS:", json.dumps(summary, sort_keys=True))
        else:
            print("Usage: python -m scripts.mutation_c1 plan [--check] | rows | aggregate")
            return 2
        return 0
    except Exception as error:
        print("C1 FAIL:", type(error).__name__, error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
