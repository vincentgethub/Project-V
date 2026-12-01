"""OPS-06: writers for the frozen pin inputs that depend on the fingerprint map.

Every writer derives its output from two fingerprint maps (the committed/old one and the regenerated/new one) and the
frozen parent ownership; nothing is typed by hand. Writers only RETURN bytes. The command line prints the new sha256 and
counts and writes a file only with --write; a regeneration of the real pins is a separate, reviewed step. Fail closed:
an ID that cannot be translated exactly (ambiguous, other function) or a derived ID with no placement raises.

  python -m scripts.mutation_remap <added-ids|added-placement|new-functions|classification|pool|extra-ids> --new-map PATH [--write]
  python -m scripts.mutation_remap c1-selection   (prints the proposed C1 selection; writes nothing)
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from scripts.mutation_c1 import C1_ADDITIONAL_TESTS, EXTRA_PATH
from scripts.mutation_children import (
    ADDED_PATH,
    ADDED_PLACEMENT_PATH,
    NEW_FUNCTIONS_PATH,
    source_function,
    source_parents,
)
from scripts.mutation_fingerprints import FIELDS, MAP_PATH, require
from scripts.mutation_pilot import CONFIG, POOL
from scripts.mutation_pilot_pool import (
    CLASSIFICATION,
    KILLS_NOTE,
    KILLS_SHA256,
    function_of,
    regenerate,
    sha256_of,
)

ClassRow = dict[str, str]
REASONS = {
    "RENUMBERED_EXACT": "exact unique fingerprint, same function, only the number moved",
    "GONE": "fingerprint no longer exists in the current inventory",
    "MULTI_ID": "fingerprint now sits on several current IDs; the exception is lost",
}
ACTIONS = {"RENUMBERED_EXACT": "REMAP", "GONE": "REMOVE", "MULTI_ID": "LOSE_EXCEPTION"}
CLASS_FIELDS = (
    "pool_id",
    "fingerprint",
    "bucket",
    "action",
    "reason",
    "new_ids",
    "new_id_count",
    "new_ids_already_in_298_NEW",
)


def parse_map(text: str) -> list[dict[str, str]]:
    reader = csv.DictReader(io.StringIO(text, newline=""))
    require(tuple(reader.fieldnames or ()) == FIELDS, "map columns")
    rows = list(reader)
    new = [row["new_id"] for row in rows if row["new_id"]]
    require(bool(new) and len(new) == len(set(new)), "map new IDs")
    return rows


def read_map_file(path: Path) -> list[dict[str, str]]:
    require(path.is_file(), "map file is missing")
    return parse_map(path.read_text(encoding="utf-8"))


def id_fingerprints(rows: list[dict[str, str]]) -> dict[str, str]:
    """Current ID -> fingerprint of a map."""
    return {row["new_id"]: row["fingerprint"] for row in rows if row["new_id"]}


def new_ids(rows: list[dict[str, str]]) -> set[str]:
    """IDs that have no baseline identity (the map's NEW rows)."""
    return {row["new_id"] for row in rows if row["new_id"] and not row["old_id"]}


def holders(fingerprints: dict[str, str]) -> dict[str, list[str]]:
    result: dict[str, list[str]] = defaultdict(list)
    for key, fingerprint in fingerprints.items():
        result[fingerprint].append(key)
    return {fingerprint: sorted(keys) for fingerprint, keys in result.items()}


def translate_id(
    key: str,
    old_fp: dict[str, str],
    new_fp: dict[str, str],
    new_holders: dict[str, list[str]],
) -> tuple[str, str | None]:
    """('SAME'|'MOVED', id) or ('VANISHED'|'AMBIGUOUS', None); never guesses."""
    require(key in old_fp, "ID is not in the old map")
    fingerprint = old_fp[key]
    if new_fp.get(key) == fingerprint:
        return "SAME", key
    found = new_holders.get(fingerprint, [])
    if not found:
        return "VANISHED", None
    if len(found) == 1 and function_of(found[0]) == function_of(key):
        return "MOVED", found[0]
    return "AMBIGUOUS", None


# ---- JSON encoding exactly as the committed pin files are written ----


def encode_json(data: dict[str, Any]) -> bytes:
    return (json.dumps(data, indent=2, ensure_ascii=True) + "\n").encode("utf-8")


def with_sha(content: bytes) -> str:
    return "sha256:" + hashlib.sha256(content).hexdigest()


# ---- added-ids / new-function IDs: derived from the map and the frozen parent ownership ----


def owner_candidates(root: Path) -> dict[str, set[str]]:
    result: dict[str, set[str]] = defaultdict(set)
    for parent in source_parents(root):
        for key in parent["ids"]:
            result[source_function(key)].add(parent["shard"])
    return result


def derive_added_ids(root: Path, rows: list[dict[str, str]]) -> list[str]:
    """NEW IDs whose function has several baseline owners (the 'approved shared-owner' set)."""
    candidates = owner_candidates(root)
    return sorted(
        key for key in new_ids(rows) if len(candidates.get(source_function(key), set())) > 1
    )


def derive_new_function_ids(root: Path, rows: list[dict[str, str]]) -> list[str]:
    """NEW IDs whose function has no baseline owner."""
    candidates = owner_candidates(root)
    return sorted(key for key in new_ids(rows) if not candidates.get(source_function(key)))


def write_added_ids(root: Path, rows: list[dict[str, str]]) -> bytes:
    existing = json.loads((root / ADDED_PATH).read_text(encoding="utf-8"))
    data = {k: v for k, v in existing.items() if k != "ids"}
    data["ids"] = derive_added_ids(root, rows)
    return encode_json(data)


# ---- placement manifests: carry the reviewed placement over by fingerprint, fail closed on any gap ----


def translate_manifest(
    existing: dict[str, Any],
    old_fp: dict[str, str],
    new_fp: dict[str, str],
    wanted: list[str],
) -> tuple[dict[str, Any], dict[str, list[str]]]:
    new_holders = holders(new_fp)
    report: dict[str, list[str]] = {"vanished": [], "ambiguous": [], "unplaced": [], "stale": []}
    entries: list[dict[str, Any]] = []
    placed: set[str] = set()
    for entry in existing["entries"]:
        chunks: list[dict[str, Any]] = []
        for chunk in entry["placement"]:
            mapped: list[str] = []
            for key in chunk["ids"]:
                kind, target = translate_id(key, old_fp, new_fp, new_holders)
                if target is None:
                    report["vanished" if kind == "VANISHED" else "ambiguous"].append(key)
                else:
                    mapped.append(target)
            if mapped:
                chunks.append({**chunk, "ids": sorted(set(mapped))})
                placed.update(mapped)
        if chunks:
            entries.append(
                {**entry, "source_function": entry["source_function"], "placement": chunks}
            )
    report["unplaced"] = sorted(set(wanted) - placed)
    report["stale"] = sorted(placed - set(wanted))
    entries.sort(key=lambda entry: str(entry["source_function"]))
    return {**existing, "entries": entries}, report


def write_manifest(
    root: Path,
    path: str,
    old_rows: list[dict[str, str]],
    new_rows: list[dict[str, str]],
    wanted: list[str],
) -> bytes:
    existing = json.loads((root / path).read_text(encoding="utf-8"))
    data, report = translate_manifest(
        existing, id_fingerprints(old_rows), id_fingerprints(new_rows), wanted
    )
    require(not report["ambiguous"], "placement ID translation is ambiguous")
    require(
        not report["unplaced"],
        "derived IDs without a reviewed placement: " + str(report["unplaced"][:3]),
    )
    require(not report["stale"], "placed IDs that are not derived any more")
    return encode_json(data)


def write_added_placement(
    root: Path, old_rows: list[dict[str, str]], new_rows: list[dict[str, str]]
) -> bytes:
    return write_manifest(
        root, ADDED_PLACEMENT_PATH, old_rows, new_rows, derive_added_ids(root, new_rows)
    )


def write_new_functions(
    root: Path, old_rows: list[dict[str, str]], new_rows: list[dict[str, str]]
) -> bytes:
    return write_manifest(
        root, NEW_FUNCTIONS_PATH, old_rows, new_rows, derive_new_function_ids(root, new_rows)
    )


# ---- pilot pool: classification (derived), pool translation, extra IDs ----


def pool_rows(text: str) -> list[tuple[str, str]]:
    rows = list(csv.DictReader(io.StringIO(text, newline="")))
    return [(row["id"], row["fingerprint"]) for row in rows]


def derive_classification(
    pool: list[tuple[str, str]], new_fp: dict[str, str], new_new: set[str]
) -> list[ClassRow]:
    new_holders = holders(new_fp)
    result: list[ClassRow] = []
    for pid, fingerprint in sorted(pool):
        if new_fp.get(pid) == fingerprint:
            continue
        found = new_holders.get(fingerprint, [])
        if not found:
            bucket = "GONE"
        elif len(found) == 1:
            require(function_of(found[0]) == function_of(pid), "pool row moved to another function")
            bucket = "RENUMBERED_EXACT"
        else:
            bucket = "MULTI_ID"
        result.append(
            {
                "pool_id": pid,
                "fingerprint": fingerprint,
                "bucket": bucket,
                "action": ACTIONS[bucket],
                "reason": REASONS[bucket],
                "new_ids": "|".join(found),
                "new_id_count": str(len(found)),
                "new_ids_already_in_298_NEW": str(sum(key in new_new for key in found)),
            }
        )
    return result


def encode_classification(rows: list[ClassRow]) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=CLASS_FIELDS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue().encode("utf-8")


def derive_extra_ids(classification: list[ClassRow], new_new: set[str]) -> list[str]:
    """Current IDs of the rows that lost their exception and are not already NEW."""
    ids: set[str] = set()
    for row in classification:
        if row["bucket"] == "MULTI_ID":
            ids.update(key for key in row["new_ids"].split("|") if key)
    return sorted(ids - new_new)


def write_extra_ids(
    root: Path, classification: list[ClassRow], new_rows: list[dict[str, str]]
) -> bytes:
    existing = json.loads((root / EXTRA_PATH).read_text(encoding="utf-8"))
    data = {k: v for k, v in existing.items() if k != "ids"}
    data["ids"] = derive_extra_ids(classification, new_ids(new_rows))
    return encode_json(data)


def write_pool(root: Path, new_rows: list[dict[str, str]]) -> dict[str, bytes]:
    """New pool CSV, pilot config and classification, translated from the CURRENT pool; the kills hash stays untouched."""
    config_raw = (root / CONFIG).read_text(encoding="utf-8")
    config: dict[str, Any] = json.loads(config_raw)
    require(
        config.get("source_unqualified_kills_sha256") == KILLS_SHA256,
        "kills hash is not the original and is never recomputed",
    )
    old_text = (root / POOL).read_text(encoding="utf-8")
    pool = pool_rows(old_text)
    new_fp = id_fingerprints(new_rows)
    classification = derive_classification(pool, new_fp, new_ids(new_rows))
    result = regenerate(
        old_text,
        classification,
        new_fp,
        old_sha256=sha256_of(old_text),
        old_rows=len(pool),
    )
    updated: dict[str, Any] = {}
    for name, value in config.items():
        if name in {"source_unqualified_kills_note", "pool_rows"}:
            continue
        updated[name] = value
        if name == "pool_sha256":
            updated[name] = result.sha256
            updated["pool_rows"] = len(result.rows)
        if name == "source_unqualified_kills_sha256":
            updated["source_unqualified_kills_note"] = KILLS_NOTE
    require(updated["source_unqualified_kills_sha256"] == KILLS_SHA256, "kills hash changed")
    return {
        POOL: result.text.encode("utf-8"),
        CONFIG: (json.dumps(updated, indent=2) + "\n").encode("utf-8"),
        CLASSIFICATION: encode_classification(classification),
    }


# ---- command line ----


SURVIVOR_TESTS = "backend/tests/test_survivor_behaviors.py"


def c1_selection(root: Path) -> tuple[str, ...]:
    """The C1 test selection with the survivor behavior tests listed first (they are cheap and kill first).

    The committed constants and the tests that pin them are NOT changed by this writer; adopting the result is the
    reviewed remap step (it moves C1_ADDITIONAL_TESTS and needs a measured TEST_PASS_MINUTES entry for the new file).
    Fails closed when the file is absent.
    """
    require((root / SURVIVOR_TESTS).is_file(), "survivor behavior tests are missing")
    base = tuple(path for path in C1_ADDITIONAL_TESTS if path != SURVIVOR_TESTS)
    return (SURVIVOR_TESTS, *base)


def write_c1_selection(root: Path) -> bytes:
    data = {
        "c1_additional_tests": list(c1_selection(root)),
        "needs_measured_pass_minutes": [SURVIVOR_TESTS],
    }
    return encode_json(data)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "what",
        choices=(
            "added-ids",
            "added-placement",
            "new-functions",
            "classification",
            "pool",
            "extra-ids",
            "c1-selection",
        ),
    )
    parser.add_argument("--new-map", type=Path, help="the regenerated fingerprint map")
    parser.add_argument(
        "--write", action="store_true", help="write the file(s); default is a dry run"
    )
    args = parser.parse_args(argv)
    root = Path.cwd()
    try:
        outputs: dict[str, bytes]
        if args.what == "c1-selection":
            print(write_c1_selection(root).decode("utf-8"), end="")
            return 0
        require(args.new_map is not None, "--new-map is required")
        new_rows = read_map_file(args.new_map)
        old_rows = read_map_file(root / MAP_PATH)
        if args.what == "added-ids":
            outputs = {ADDED_PATH: write_added_ids(root, new_rows)}
        elif args.what == "added-placement":
            outputs = {ADDED_PLACEMENT_PATH: write_added_placement(root, old_rows, new_rows)}
        elif args.what == "new-functions":
            outputs = {NEW_FUNCTIONS_PATH: write_new_functions(root, old_rows, new_rows)}
        elif args.what in {"classification", "pool"}:
            outputs = write_pool(root, new_rows)
            if args.what == "classification":
                outputs = {CLASSIFICATION: outputs[CLASSIFICATION]}
        else:
            text = (root / CLASSIFICATION).read_text(encoding="utf-8")
            classification = list(csv.DictReader(io.StringIO(text, newline="")))
            outputs = {EXTRA_PATH: write_extra_ids(root, classification, new_rows)}
        for path, content in outputs.items():
            same = (root / path).is_file() and (root / path).read_bytes() == content
            print(
                f"{path}: {'IDENTICAL' if same else 'DIFFERS'} {with_sha(content)} ({len(content)} bytes)"
            )
            if args.write:
                (root / path).write_bytes(content)
        return 0
    except Exception as error:
        print("Remap writer FAIL:", type(error).__name__, error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
