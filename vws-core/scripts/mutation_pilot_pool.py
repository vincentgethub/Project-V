"""OPS-06: regenerate the pilot exception pool after a re-pin; the only way its pins change.

Inputs are the old pinned pool, the fingerprint map and a reviewed classification of every old row
that no longer carries its fingerprint. Only exact, unique, same-function renumbers are remapped;
rows whose mutant no longer exists are removed; rows whose fingerprint now sits on several IDs lose
the exception. Anything the map does not support, or that cannot be classified, fails closed.
Only ``pool_rows`` and ``pool_sha256`` are recomputed. ``source_unqualified_kills_sha256`` describes
the original export of the source run and is never recomputed or changed.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scripts.mutation_fingerprints import read_map
from scripts.mutation_inventory import require
from scripts.mutation_pilot import CONFIG, POOL

# The pool as committed before the S2 re-pin (3c7132d). Historical pins: the tool accepts only this input.
OLD_POOL_SHA256 = "sha256:f607469cfb39ed3b2006bf3fc51945c6564100e5fa697028512524cc214ad9e9"
OLD_ROWS = 5162
# Never recomputed: a hash of run 39856462454's original export, whose artifacts have expired.
KILLS_SHA256 = "sha256:f9a186d507693c7f1bd45dd439b87f99506ce06809fca27bb03fd6695c5bd87b"
KILLS_NOTE = (
    "Describes the original unqualified-kill export of run 39856462454, not the current pool; "
    "it cannot be recomputed because that run's artifacts expired."
)
CLASSIFICATION = "config/mutation-pilot-pool-classification.csv"
ACTIONS = {"RENUMBERED_EXACT": "REMAP", "GONE": "REMOVE", "MULTI_ID": "LOSE_EXCEPTION"}
FIELDS = ("id", "fingerprint")


@dataclass(frozen=True)
class Regenerated:
    rows: list[tuple[str, str]]
    counts: dict[str, int]
    text: str
    sha256: str


def sha256_of(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def function_of(key: str) -> str:
    return key.rsplit("__mutmut_", 1)[0]


def encode(rows: list[tuple[str, str]]) -> str:
    stream = io.StringIO()
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(FIELDS)
    writer.writerows(sorted(rows))
    return stream.getvalue()


def regenerate(
    old_text: str,
    classification: list[dict[str, str]],
    current: dict[str, str],
    *,
    old_sha256: str = OLD_POOL_SHA256,
    old_rows: int = OLD_ROWS,
) -> Regenerated:
    require(sha256_of(old_text) == old_sha256, "pilot pool input is not the pinned old pool")
    old = list(csv.DictReader(io.StringIO(old_text, newline="")))
    require(len(old) == old_rows and len({row["id"] for row in old}) == old_rows, "old pool size")
    old_fingerprint = {row["id"]: row["fingerprint"] for row in old}
    holders: dict[str, list[str]] = defaultdict(list)
    for key, fingerprint in current.items():
        holders[fingerprint].append(key)
    by_row: dict[str, dict[str, str]] = {}
    for entry in classification:
        pid = entry["pool_id"]
        require(pid in old_fingerprint and pid not in by_row, "classification row not in old pool")
        require(entry["fingerprint"] == old_fingerprint[pid], "classification fingerprint")
        require(
            entry["bucket"] in ACTIONS and entry["action"] == ACTIONS[entry["bucket"]],
            "unknown pool bucket",
        )
        by_row[pid] = entry
    kept: list[tuple[str, str]] = []
    counts: Counter[str] = Counter()
    for pid, fingerprint in old_fingerprint.items():
        row = by_row.get(pid)
        if row is None:
            require(current.get(pid) == fingerprint, "unclassifiable pool row")
            kept.append((pid, fingerprint))
            counts["UNCHANGED"] += 1
            continue
        require(current.get(pid) != fingerprint, "classified row still carries its fingerprint")
        found = sorted(holders.get(fingerprint, []))
        named = [value for value in row["new_ids"].split("|") if value]
        bucket = row["bucket"]
        if bucket == "RENUMBERED_EXACT":
            require(len(found) == 1 and named == found, "remap needs one exact unique holder")
            require(function_of(found[0]) == function_of(pid), "remap changed source function")
            kept.append((found[0], fingerprint))
        elif bucket == "GONE":
            require(not found and not named, "gone row still has a mutant")
        else:
            require(len(found) >= 2 and sorted(named) == found, "multi row needs several holders")
        counts[bucket] += 1
    require(set(counts) <= {"UNCHANGED", *ACTIONS}, "pool bucket set")
    require(sum(counts.values()) == len(old) == old_rows, "bucket counts do not sum to old pool")
    require(len(by_row) == sum(counts[name] for name in ACTIONS), "classification coverage")
    require(len({key for key, _ in kept}) == len(kept), "two pool rows remap to one id")
    require(len(kept) == counts["UNCHANGED"] + counts["RENUMBERED_EXACT"], "new pool size")
    text = encode(kept)
    return Regenerated(
        rows=sorted(kept),
        counts={name: counts.get(name, 0) for name in ("UNCHANGED", *ACTIONS)},
        text=text,
        sha256=sha256_of(text),
    )


def current_fingerprints(root: Path) -> dict[str, str]:
    return {row["new_id"]: row["fingerprint"] for row in read_map(root) if row["new_id"]}


def apply(root: Path, old_pool: Path, classification: Path) -> dict[str, Any]:
    raw_config = (root / CONFIG).read_text(encoding="utf-8")
    config: dict[str, Any] = json.loads(raw_config)
    require(
        config.get("source_unqualified_kills_sha256") == KILLS_SHA256,
        "kills hash is not the original and is never recomputed",
    )
    old_text = old_pool.read_text(encoding="utf-8")
    require(sha256_of(old_text) == OLD_POOL_SHA256, "pilot pool input is not the pinned old pool")
    with classification.open(encoding="utf-8", newline="") as handle:
        entries = list(csv.DictReader(handle))
    result = regenerate(
        old_text,
        entries,
        current_fingerprints(root),
        old_sha256=OLD_POOL_SHA256,
        old_rows=OLD_ROWS,
    )
    updated: dict[str, Any] = {}
    for name, value in config.items():
        if name == "source_unqualified_kills_note":
            continue
        if name == "pool_rows":
            continue
        updated[name] = value
        if name == "pool_sha256":
            updated[name] = result.sha256
            updated["pool_rows"] = len(result.rows)
        if name == "source_unqualified_kills_sha256":
            updated["source_unqualified_kills_note"] = KILLS_NOTE
    require(updated["source_unqualified_kills_sha256"] == KILLS_SHA256, "kills hash changed")
    encoded = json.dumps(updated, indent=2) + "\n"
    require(f'"source_unqualified_kills_sha256": "{KILLS_SHA256}"' in encoded, "kills hash line")
    (root / POOL).write_text(result.text, encoding="utf-8", newline="")
    (root / CONFIG).write_text(encoded, encoding="utf-8", newline="")
    return {
        "rows": len(result.rows),
        "pool_sha256": result.sha256,
        "counts": result.counts,
        "source_unqualified_kills_sha256": KILLS_SHA256,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--old-pool", required=True, type=Path, help="the pool as committed at 3c7132d"
    )
    parser.add_argument("--classification", type=Path, default=Path(CLASSIFICATION))
    args = parser.parse_args(argv)
    summary = apply(Path.cwd(), args.old_pool, args.classification)
    sys.stdout.write(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
