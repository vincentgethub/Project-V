"""OPS-06 C1: the measured-overhead chunk model (fixed overhead per chunk, per-file pass times, per-function mutant time)."""

import json
from pathlib import Path

import pytest

from backend.core.errors import DataIntegrityError
from scripts import mutation_c1 as c1

ROOT = Path(__file__).resolve().parents[2]
FENCE = "backend/tests/test_attempt_fence.py"
LEDGER = "backend/tests/test_executor_transport_ledger.py"
BOTH = (LEDGER, FENCE)


def key(function: str, number: int) -> str:
    return f"backend.execution.alpaca_executor.xǁAlpacaExecutorǁ{function}__mutmut_{number}"


def test_C1_model_the_constants_are_the_measured_ones_and_the_flat_per_id_model_is_gone() -> None:
    assert (c1.SETUP_MINUTES, c1.HOME_PASS_MINUTES, c1.EXTRA_PASSES) == (3.0, 42.3, 2)
    assert c1.TEST_PASS_MINUTES == {LEDGER: 0.55, FENCE: 9.05}
    assert (c1.WORKER_FACTOR, c1.MIN_ID_MINUTES) == (1.0, 0.5)
    assert (c1.MAX_CHUNK, c1.LIMIT_MINUTES) == (50, 100.0)
    assert c1.MUTANT_SECONDS["_journaled_stop_repair"] == 685
    assert c1.MUTANT_SECONDS["_confirm_abandoned_submit"] == 263
    assert not hasattr(c1, "MINUTES_PER_ID")


def test_C1_model_the_fixed_overhead_counts_two_passes_of_each_c1_file_the_chunk_selects() -> None:
    assert c1.fixed_overhead(BOTH) == 64.5  # 3 + 42.3 + 2 x (0.55 + 9.05)
    assert c1.fixed_overhead((FENCE,)) == 63.4  # 3 + 42.3 + 2 x 9.05
    assert c1.fixed_overhead((LEDGER,)) == 46.4  # 3 + 42.3 + 2 x 0.55
    assert c1.fixed_overhead(()) == 45.3


def test_C1_model_a_mutant_costs_the_worker_factor_times_its_function_time_with_a_floor() -> None:
    assert c1.id_minutes(key("_journaled_stop_repair", 1)) == 11.417  # 1.0 x 685 / 60
    assert c1.id_minutes(key("_outcome", 19)) == 9.483  # 1.0 x 569 / 60
    assert c1.id_minutes(key("__init__", 141)) == 0.5  # floor
    assert c1.id_minutes(key("_record_transport", 3)) == 0.5  # floor
    assert c1.chunk_minutes(BOTH, [key("_outcome", 1), key("__init__", 1)]) == 74.483


def test_C1_model_an_unmeasured_function_is_refused() -> None:
    with pytest.raises(DataIntegrityError) as caught:
        c1.id_minutes(key("_brand_new", 1))
    assert type(caught.value) is DataIntegrityError
    assert str(caught.value) == "OPS-06: C1 function without a measured mutant time: _brand_new"


def test_C1_model_a_test_file_without_a_pass_time_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(c1, "TEST_PASS_MINUTES", {LEDGER: 0.55})
    with pytest.raises(DataIntegrityError) as caught:
        c1.fixed_overhead(BOTH)
    assert type(caught.value) is DataIntegrityError
    assert str(caught.value) == "OPS-06: C1 test file without a measured pass time"


def test_C1_model_slow_mutants_are_split_by_worst_case_minutes_into_the_fewest_smallest_chunks() -> (
    None
):
    keys = [key("_journaled_stop_repair", n) for n in range(1, 14)]
    sizes = [len(chunk) for chunk in c1.split(keys, BOTH)]
    assert sizes == [
        3,
        3,
        3,
        3,
        1,
    ]  # 4 do not fit in one chunk (133.0 min for 6); 13 need 5 chunks at full weight
    assert [i for chunk in c1.split(keys, BOTH) for i in chunk] == keys
    assert all(c1.chunk_minutes(BOTH, chunk) <= 100.0 for chunk in c1.split(keys, BOTH))


def test_C1_model_max_chunk_still_caps_cheap_mutants() -> None:
    keys = [key("_record_transport", n) for n in range(1, 121)]
    assert [len(chunk) for chunk in c1.split(keys, BOTH)] == [40, 40, 40]
    assert c1.chunk_minutes(BOTH, keys[:50]) == 89.5 and c1.MAX_CHUNK == 50


def test_C1_model_an_id_that_alone_exceeds_the_limit_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(c1.MUTANT_SECONDS, "_outcome", 9000)
    with pytest.raises(DataIntegrityError) as caught:
        c1.split([key("_outcome", 1)], BOTH)
    assert type(caught.value) is DataIntegrityError
    assert str(caught.value) == "OPS-06: a single C1 ID exceeds the chunk limit"


def test_C1_model_the_committed_plan_is_within_the_limit_covers_the_target_and_records_the_model() -> (
    None
):
    plan = json.loads((ROOT / c1.CHUNKS_PATH).read_text(encoding="utf-8"))
    chunks = plan["chunks"]
    assert plan["model"]["mutant_seconds"] == c1.MUTANT_SECONDS
    assert plan["model"]["test_pass_minutes"] == c1.TEST_PASS_MINUTES
    assert "minutes_per_id" not in plan and plan["limit_minutes"] == 100.0
    assert [chunk["chunk"] for chunk in chunks] == [f"c1-{n}" for n in range(1, len(chunks) + 1)]
    ids = [i for chunk in chunks for i in chunk["ids"]]
    assert len(ids) == len(set(ids)) == plan["target"] == 292
    for chunk in chunks:
        tests = tuple(chunk["additional_tests"])
        assert chunk["count"] == len(chunk["ids"]) <= c1.MAX_CHUNK
        assert chunk["overhead_minutes"] == round(c1.fixed_overhead(tests), 1)
        assert (
            chunk["projected_minutes"] == round(c1.chunk_minutes(tests, chunk["ids"]), 1) <= 100.0
        )
    assert {c1.function_name(i) for i in ids} <= set(c1.MUTANT_SECONDS)
