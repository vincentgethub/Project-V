"""OPS-06: subdivide original source owners without moving mutation identities."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from scripts.mutation_fingerprints import BASE_COMMIT, BASE_COMMIT_URL, read_map, require
from scripts.mutation_inventory import expected_total

PARENTS_PATH = "config/mutation-parent-jobs.json"
COUNTS_PATH = "config/mutation-child-counts.json"
SPLIT_PATH = "config/mutation-shards.json"
ADDED_PATH = "config/mutation-added-ids.json"
COMMIT_URL = r"https://github\.com/vincentgethub/Project-V/commit/[0-9a-f]{40}"
# SHA-256 (sha256: form, like the other repository pins) of ADDED_PATH: the Boss-approved NEW IDs whose source function has several
# original owners. Any other NEW ID in such a function still fails closed.
ADDED_SHA256 = "sha256:008052bbd31b31f8043b1b4f3897b798b00bcb7a90536edb22d37e1e8ecd07f5"
ADDED_PLACEMENT_PATH = "config/mutation-added-placement.json"
# SHA-256 of ADDED_PLACEMENT_PATH: explicit child placement of the approved shared-owner IDs (same
# manifest form as the new-function manifest). The owner rule above is unchanged; only placement is.
ADDED_PLACEMENT_SHA256 = "sha256:432e72081adce5d67809c75a10bdb233f4a8dd0d931127487558ca75748845f0"
NEW_FUNCTIONS_PATH = "config/mutation-new-functions.json"
# SHA-256 of NEW_FUNCTIONS_PATH: owner, reason, provenance commit and explicit child placement for every
# NEW ID whose source function did not exist at the baseline (no original owner). Set by the regeneration.
NEW_FUNCTIONS_SHA256 = "sha256:34d1bf20cdefc2b0ff2f457d01180b46f171074f3e7b918d757253035128b9cc"


def source_parents(root: Path) -> list[dict[str, Any]]:
    data = json.loads((root / PARENTS_PATH).read_text(encoding="utf-8"))
    rows: list[dict[str, Any]] = data["shards"]
    require(data["expected_total"] == 15457 and len(rows) == 63, "original parent inventory")
    keys = [key for row in rows for key in row["ids"]]
    require(len(keys) == len(set(keys)) == 15457, "original parent ownership")
    require(len({row["shard"] for row in rows}) == 63, "original parent names")
    return rows


def child_counts(root: Path) -> dict[str, int]:
    data = json.loads((root / COUNTS_PATH).read_text(encoding="utf-8"))
    counts: dict[str, int] = data["children"]
    require(
        data["schema_version"] == 1 and data["parent_commit_url"].rsplit("/", 1)[1] == BASE_COMMIT,
        "split baseline",
    )
    require(set(counts) == {row["shard"] for row in source_parents(root)}, "split parent names")
    require(
        all(type(value) is int and value > 0 for value in counts.values())
        and sum(counts.values()) == 135,
        "135 child counts",
    )
    return counts


def approved_additions(root: Path) -> frozenset[str]:
    raw = (root / ADDED_PATH).read_bytes()
    require(
        "sha256:" + hashlib.sha256(raw).hexdigest() == ADDED_SHA256, "approved added-ID list hash"
    )
    data = json.loads(raw)
    ids: list[str] = data["ids"]
    require(
        data["schema_version"] == 1
        and data["base_commit_url"] == BASE_COMMIT_URL
        and all(isinstance(key, str) and "__mutmut_" in key for key in ids)
        and ids == sorted(set(ids)),
        "approved added-ID list format",
    )
    return frozenset(ids)


def source_function(key: str) -> str:
    return key.rsplit("__mutmut_", 1)[0]


def owner_order(owner: str) -> tuple[str, int]:
    prefix, _, number = owner.rpartition("-")
    require(number.isdigit(), "owner name")
    return prefix, int(number)


def new_owner(key: str, candidates: set[str], approved: frozenset[str]) -> str:
    """Owner of a NEW ID: its function's only original owner; with several owners the ID
    must be on the approved list and goes to the lowest-numbered owner. No owner fails closed."""
    require(bool(candidates), "NEW mutation source-function owner")
    if len(candidates) == 1:
        return next(iter(candidates))
    require(key in approved, "NEW mutation source-function owner")
    return min(candidates, key=owner_order)


def new_function_owner(key: str, placed: dict[str, tuple[str, str]]) -> str:
    """Owner of an ownerless NEW ID: only the hash-pinned new-function manifest can name one."""
    require(key in placed, "NEW mutation source-function owner")
    return placed[key][0]


def require_manifest_equals(placed: set[str], ownerless: set[str]) -> None:
    require(placed == ownerless, "new-function manifest differs from ownerless NEW IDs")


def read_manifest(
    root: Path, path: str, pin: str, label: str, owner_from_entry: bool
) -> dict[str, tuple[str, str]]:
    """ID -> (owner parent, child) from a hash-pinned manifest; every field is validated, fail closed.

    The owner is the entry's owner (new functions) or the parent of the named child (added IDs).
    A child must belong to its owner and its owner must cover the ID's source file.
    """
    raw = (root / path).read_bytes()
    require("sha256:" + hashlib.sha256(raw).hexdigest() == pin, label + " hash")
    data = json.loads(raw)
    require(
        data["schema_version"] == 1 and data["base_commit_url"] == BASE_COMMIT_URL,
        label + " format",
    )
    counts = child_counts(root)
    covered = {row["shard"]: set(row["paths"]) for row in source_parents(root)}
    entries: list[dict[str, Any]] = data["entries"]
    names = [entry["source_function"] for entry in entries]
    require(names == sorted(set(names)), label + " entry order")
    placed: dict[str, tuple[str, str]] = {}
    for entry in entries:
        function = entry["source_function"]
        require(
            isinstance(entry["reason"], str)
            and bool(entry["reason"].strip())
            and re.fullmatch(COMMIT_URL, str(entry["commit_url"])) is not None,
            label + " reason or commit",
        )
        source_file = function.split(".x", 1)[0].replace(".", "/") + ".py"
        for chunk in entry["placement"]:
            child = chunk["child"]
            owner = entry["owner"] if owner_from_entry else child.rsplit("-", 1)[0]
            require(owner in counts, label + " owner")
            valid = {owner + "-" + str(index) for index in range(1, counts[owner] + 1)}
            require(child in valid, label + " child is not the owner's")
            require(source_file in covered[owner], label + " owner does not cover the source file")
            ids: list[str] = chunk["ids"]
            require(
                bool(ids)
                and ids == sorted(set(ids))
                and all(source_function(key) == function for key in ids),
                label + " ids",
            )
            for key in ids:
                require(key not in placed, label + " placed twice")
                placed[key] = (owner, child)
    return placed


def new_function_placement(root: Path) -> dict[str, tuple[str, str]]:
    return read_manifest(
        root, NEW_FUNCTIONS_PATH, NEW_FUNCTIONS_SHA256, "new-function manifest", True
    )


def added_id_placement(root: Path) -> dict[str, tuple[str, str]]:
    return read_manifest(
        root, ADDED_PLACEMENT_PATH, ADDED_PLACEMENT_SHA256, "added-ID placement manifest", False
    )


def require_stripe_exclusion(excluded: set[str], named: set[str]) -> None:
    """The IDs kept out of the stripe must be exactly the IDs the manifests place, no more, no fewer."""
    require(excluded == named, "stripe exclusion differs from manifest set")


def owned_mutants(root: Path) -> dict[str, list[tuple[str, int, str]]]:
    parents = source_parents(root)
    owners = {key: parent["shard"] for parent in parents for key in parent["ids"]}
    functions: dict[str, set[str]] = defaultdict(set)
    for key, owner in owners.items():
        functions[source_function(key)].add(owner)
    mapping = read_map(root)
    require(
        {row["old_id"] for row in mapping if row["old_id"]} == set(owners), "map original owners"
    )
    approved = approved_additions(root)
    placed = new_function_placement(root)
    added = added_id_placement(root)
    require(set(added) == set(approved), "approved added-ID list differs from placement manifest")
    shared: set[str] = set()
    ownerless: set[str] = set()
    result: dict[str, list[tuple[str, int, str]]] = defaultdict(list)
    for appearance, row in enumerate(mapping):
        if not row["new_id"]:
            continue
        if row["old_id"]:
            owner = owners[row["old_id"]]
        else:
            candidates = functions[source_function(row["new_id"])]
            if candidates:
                owner = new_owner(row["new_id"], candidates, approved)  # rule: must be approved
                if len(candidates) > 1:
                    owner = added[row["new_id"]][0]  # placement: the manifest's explicit owner
            else:
                ownerless.add(row["new_id"])
                owner = new_function_owner(row["new_id"], placed)
            if len(candidates) > 1:
                shared.add(row["new_id"])
        result[owner].append((row["fingerprint"], appearance, row["new_id"]))
    require(shared == approved, "approved added-ID list differs from shared-owner NEW IDs")
    require_manifest_equals(set(placed), ownerless)
    return dict(result)


def build_split(root: Path) -> dict[str, Any]:
    parents = source_parents(root)
    counts = child_counts(root)
    owned = owned_mutants(root)
    explicit = {**new_function_placement(root), **added_id_placement(root)}
    require(
        len(explicit) == len(new_function_placement(root)) + len(added_id_placement(root)),
        "manifest ID placed by both manifests",
    )
    children: list[dict[str, Any]] = []
    for parent in parents:
        owner = parent["shard"]
        # Stripe everything except the manifest IDs; the exclusion is checked below to equal them exactly.
        values = sorted(row for row in owned[owner] if row[2] not in explicit)
        size = counts[owner]
        require(len(values) >= size, "nonempty child jobs")
        groups = [[row[2] for row in values[index::size]] for index in range(size)]
        require_stripe_exclusion(
            {row[2] for row in owned[owner]} - {row[2] for row in values},
            {key for key, (named, _) in explicit.items() if named == owner},
        )
        # A manifest ID goes to the child the manifest names; it never re-stripes existing IDs.
        for key in sorted(key for key, (named, _) in explicit.items() if named == owner):
            groups[int(explicit[key][1].rsplit("-", 1)[1]) - 1].append(key)
        for index in range(size):
            ids = sorted(groups[index])
            children.append(
                {
                    "shard": owner + "-" + str(index + 1),
                    "parent": parent["parent"],
                    "source_job": owner,
                    "count": len(ids),
                    "paths": parent["paths"],
                    "additional_tests": parent["additional_tests"],
                    "ids": ids,
                }
            )
    require(len(children) == 135 and all(row["ids"] for row in children), "135 nonempty jobs")
    keys = [key for row in children for key in row["ids"]]
    total = expected_total(root)
    require(len(keys) == len(set(keys)) == total, "current exactly-once inventory")
    return {
        "schema_version": 2,
        "generator_version": "3.8.0",
        "expected_total": total,
        "shards": children,
    }


def prove_child_ownership(root: Path, data: dict[str, Any]) -> dict[str, Any]:
    expected = build_split(root)
    require(data == expected, "child partition differs from deterministic fingerprint split")
    owned = owned_mutants(root)
    mapping = read_map(root)
    fingerprint_by_id = {row["new_id"]: row["fingerprint"] for row in mapping if row["new_id"]}
    rows = []
    for parent in source_parents(root):
        owner = parent["shard"]
        children = [row for row in data["shards"] if row["source_job"] == owner]
        actual = [key for child in children for key in child["ids"]]
        required = [row[2] for row in owned[owner]]
        require(
            len(actual) == len(set(actual)) and set(actual) == set(required), "parent child union"
        )
        require(
            Counter(fingerprint_by_id[key] for key in actual)
            == Counter(row[0] for row in owned[owner]),
            "parent fingerprint multiplicity",
        )
        rows.append(
            {
                "parent": owner,
                "cohort": parent["parent"],
                "children": len(children),
                "assigned": len(actual),
            }
        )
    return {
        "parents": rows,
        "jobs": 135,
        "assigned": expected_total(root),
        "matched_owner_moves": 0,
        "missing": 0,
        "duplicates": 0,
    }


def encoded_split(root: Path) -> bytes:
    return (json.dumps(build_split(root), ensure_ascii=True, indent=2) + "\n").encode("utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    root = Path.cwd()
    try:
        content = encoded_split(root)
        if args.check:
            require((root / SPLIT_PATH).read_bytes() == content, "committed child split differs")
        else:
            (root / SPLIT_PATH).write_bytes(content)
        proof = prove_child_ownership(root, json.loads(content))
        print(
            f"Child partition proof PASS: 63 parents; 135 nonempty children; {expected_total(root)} IDs exactly once; matched owner moves:",
            proof["matched_owner_moves"],
        )
        return 0
    except Exception:
        print(
            "Child partition proof FAIL: ownership, count or deterministic regeneration mismatch."
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
