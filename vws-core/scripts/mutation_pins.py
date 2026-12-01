"""OPS-06: the pin file `config/mutation-pins.json` (writer and check).

The file records, from the fingerprint map and the frozen config files, every value a reviewer used to read as a typed
literal: map sha256 and counts, the file sha256 of each pinned input, the kills hash and the mutmut version. It is written
only by this tool (`--write`), compared with `--check`, and the `--baseline` option adds the mandatory independent proof
(fresh inventory == map total; MATCHED + GONE == 15457 and MATCHED + NEW == total through generate_map).
Nothing is written without --write; the real pin file is produced in a separate reviewed step.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from importlib.metadata import version
from pathlib import Path
from typing import Any

from scripts.mutation_fingerprints import MAP_PATH, generate_map, read_map, require
from scripts.mutation_inventory import map_total
from scripts.mutation_pilot_pool import KILLS_SHA256

PINS_PATH = "config/mutation-pins.json"
OLD_TOTAL = 15457  # baseline 5dc9af8: a frozen commit, intentionally a constant
PINNED_FILES = (
    "config/mutation-added-ids.json",
    "config/mutation-added-placement.json",
    "config/mutation-new-functions.json",
    "config/mutation-c1-extra-ids.json",
    "config/mutation-c1-chunks.json",
    "config/mutation-shards.json",
    "config/mutation-pilot.json",
    "config/mutation-pilot-exception-pool.csv",
    "config/mutation-pilot-pool-classification.csv",
)
UNCHANGED_FILES = (
    "config/mutation-parent-jobs.json",
    "config/mutation-child-counts.json",
    "config/mutation-unapproved-proposals.json",
    "scripts/check_mutations.py",
)
KILLS_PIN_TEST = "backend/tests/test_mutation_pilot_pool.py"


def sha(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def build_pins(root: Path) -> dict[str, Any]:
    require(version("mutmut") == "3.8.0", "mutmut version is not the pinned 3.8.0")
    rows = read_map(root)
    matched = sum(bool(row["old_id"] and row["new_id"]) for row in rows)
    new = sum(bool(row["new_id"] and not row["old_id"]) for row in rows)
    gone = sum(bool(row["old_id"] and not row["new_id"]) for row in rows)
    renumbered = sum(
        bool(row["old_id"] and row["new_id"] and row["old_id"] != row["new_id"]) for row in rows
    )
    total = map_total(root)
    require(matched + new == total and matched + gone == OLD_TOTAL, "map identities")
    config = json.loads((root / "config/mutation-pilot.json").read_text(encoding="utf-8"))
    require(config["source_unqualified_kills_sha256"] == KILLS_SHA256, "kills hash changed")
    test_text = (root / KILLS_PIN_TEST).read_text(encoding="utf-8")
    found = re.findall(r'KILLS_PIN = "(sha256:[0-9a-f]{64})"', test_text)
    require(found == [KILLS_SHA256], "KILLS_PIN in the committed test differs from KILLS_SHA256")
    for name in (*PINNED_FILES, *UNCHANGED_FILES):
        require((root / name).is_file(), "pinned file is missing: " + name)
    return {
        "schema_version": 1,
        "mutmut_version": "3.8.0",
        "old_total": OLD_TOTAL,
        "map_total": total,
        "map": {
            "path": MAP_PATH,
            "sha256": sha(root / MAP_PATH),
            "matched": matched,
            "new": new,
            "gone": gone,
            "renumbered": renumbered,
        },
        "kills_sha256": KILLS_SHA256,
        "files": {name: sha(root / name) for name in PINNED_FILES},
        "unchanged_files": {name: sha(root / name) for name in UNCHANGED_FILES},
    }


def encode(pins: dict[str, Any]) -> bytes:
    return (json.dumps(pins, indent=2, ensure_ascii=True) + "\n").encode("utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--baseline", type=Path, help="5dc9af8 tree: adds the fresh == map proof")
    args = parser.parse_args(argv)
    root = Path.cwd()
    try:
        if args.baseline is not None:
            content, proof = generate_map(root, args.baseline)
            require(proof["fresh_total"] == map_total(root), "fresh inventory differs from the map")
            require(
                (root / MAP_PATH).read_bytes() == content,
                "committed map differs from the fresh one",
            )
        pins = encode(build_pins(root))
        if args.check:
            require((root / PINS_PATH).read_bytes() == pins, "committed pin file differs")
        elif args.write:
            (root / PINS_PATH).write_bytes(pins)
        sys.stdout.write(pins.decode("utf-8"))
        return 0
    except Exception as error:
        print("Pin file FAIL:", type(error).__name__, error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
