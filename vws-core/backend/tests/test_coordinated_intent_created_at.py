"""The created_at text invariant of the coordinated snapshot reader raises a domain error.

It must not be an assert: bandit B101, and an assert disappears under ``python -O``.
"""

import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from backend.execution.coordinated_intent import _created_at_text, _utc_row
from backend.execution.intent_resolution import IntentRefusal

PROJECT = Path(__file__).resolve().parents[2]


def test_created_at_text_refuses_a_non_text_value_with_the_domain_refusal() -> None:
    with pytest.raises(IntentRefusal) as raised:
        _created_at_text(b"2026-01-01T00:00:00")
    assert raised.type is IntentRefusal
    assert raised.value.code == "FIX_G_QUIESCENCE_UNVERIFIED"
    assert str(raised.value) == (
        "FIX_G_QUIESCENCE_UNVERIFIED: The local snapshot or change check is unverified."
    )


def test_created_at_text_returns_text_unchanged() -> None:
    assert _created_at_text("2026-01-01T00:00:00") == "2026-01-01T00:00:00"


def test_the_refusal_survives_python_optimization_which_removes_asserts() -> None:
    code = (
        "from backend.execution.coordinated_intent import _created_at_text\n"
        "from backend.execution.intent_resolution import IntentRefusal\n"
        "try:\n"
        "    _created_at_text(1)\n"
        "except IntentRefusal as error:\n"
        "    print(error.code)\n"
    )
    result = subprocess.run(
        [sys.executable, "-O", "-c", code],
        cwd=PROJECT,
        env={"PYTHONPATH": str(PROJECT), "PATH": ""},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "FIX_G_QUIESCENCE_UNVERIFIED"


def test_utc_row_still_restores_text_created_at_and_leaves_other_values_alone() -> None:
    connection = sqlite3.connect(":memory:")
    cursor = connection.execute("SELECT '2026-01-01T00:00:00' AS created_at, NULL AS note")
    row = _utc_row(cursor, ("2026-01-01T00:00:00", None))
    assert row["note"] is None
    assert str(row["created_at"]).startswith("2026-01-01")
    untouched = _utc_row(cursor, (None, None))
    assert untouched["created_at"] is None
    connection.close()
