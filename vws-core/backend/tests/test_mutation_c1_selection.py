"""OPS-06 R1: the S2 kill-evidence chunks select the abandoned-attempt fence tests; the normal 135 children do not change."""

import json
from pathlib import Path

from scripts import mutation_c1 as c1
from scripts.mutation_inventory import ADDITIONS, BASE_SELECTION, build_manifest, load_shards

ROOT = Path(__file__).resolve().parents[2]
FENCE = "backend/tests/test_attempt_fence.py"
LEDGER = "backend/tests/test_executor_transport_ledger.py"


def test_C1_R1_the_attempt_fence_tests_are_added_to_every_chunk_selection_and_exist() -> None:
    assert c1.C1_ADDITIONAL_TESTS == (LEDGER, FENCE)
    chunks = json.loads((ROOT / c1.CHUNKS_PATH).read_text(encoding="utf-8"))["chunks"]
    assert len(chunks) == 20
    for chunk in chunks:
        assert tuple(chunk["additional_tests"][:2]) == (LEDGER, FENCE)
        assert chunk["additional_tests"].count(FENCE) == 1
        assert chunk["additional_tests"].count(LEDGER) == 1
        assert all((ROOT / path).is_file() for path in chunk["additional_tests"])


def test_C1_R1_the_chunk_manifest_passes_the_new_tests_to_the_native_selection() -> None:
    manifest = build_manifest(ROOT, "c1-1")
    assert manifest["additional_tests"][:2] == [LEDGER, FENCE]
    assert manifest["base_selection"] == list(BASE_SELECTION)


def test_C1_R1_the_135_normal_children_and_the_base_selection_are_unchanged() -> None:
    shards = load_shards(ROOT / "config/mutation-shards.json")
    assert len(shards) == 135 and len(BASE_SELECTION) == 17 and FENCE not in BASE_SELECTION
    assert all(
        FENCE not in shard.additional_tests and LEDGER not in shard.additional_tests
        for shard in shards
    )
    assert all(FENCE not in tests and LEDGER not in tests for tests in ADDITIONS.values())


def test_C1_R1_the_caps_are_unchanged() -> None:
    assert (c1.MAX_CHUNK, c1.LIMIT_MINUTES) == (50, 100.0)
    assert not hasattr(
        c1, "MINUTES_PER_ID"
    )  # replaced by the measured-overhead model, see test_mutation_c1_model.py
