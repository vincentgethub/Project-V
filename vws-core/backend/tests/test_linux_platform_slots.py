"""LP-20..LP-25: real slots and runtime.lock on every platform; barriers are pipes, never sleeps."""

import subprocess
import sys
from pathlib import Path

import pytest

from backend.ops.platform_primitives import backend_for, prepare_runtime_dir
from backend.ops.process import ProcessBusyError
from backend.ops.quiescence import BrokerCoordination, QuiescenceError
from backend.tests.platform_expect import fresh_flag_state as fresh_flag_state
from backend.tests.platform_expect import held_lock_bytes, unowned_mutex_handle
from backend.tests.test_broker_flag_os import child

HOLD = (
    "from pathlib import Path; import sys; import os; "
    "from backend.ops.platform_primitives import backend_for; "
    "lease=backend_for(sys.platform).slots(Path(sys.argv[1])).acquire({slot!r}); "
    "print('HELD' if lease else 'BUSY',flush=True); {tail}"
)
WAIT = "sys.stdin.readline()"
CRASH = "os._exit(1)"


def hold(directory: Path, slot: str, tail: str = WAIT) -> subprocess.Popen[str]:
    return child(HOLD.format(slot=slot, tail=tail), directory)


def first_line(process: subprocess.Popen[str]) -> str:
    assert process.stdout is not None
    return process.stdout.readline().strip()


def release(process: subprocess.Popen[str]) -> None:
    output, errors = process.communicate("exit\n")
    assert process.returncode == 0 and not output and not errors


def prepared(project: Path) -> BrokerCoordination:
    coordination = BrokerCoordination(project)
    coordination.initialize()
    return coordination


def test_LP20_second_process_gets_held_immediately_without_waiting(tmp_path: Path) -> None:
    slots = backend_for(sys.platform).slots(prepared(tmp_path).directory)
    process = hold(prepared(tmp_path).directory, "slot-3")
    assert first_line(process) == "HELD"
    assert slots.acquire("slot-3") is None
    release(process)
    freed = slots.acquire("slot-3")
    assert freed is not None and freed.held
    freed.release()


def test_LP21_other_slots_stay_independent(tmp_path: Path) -> None:
    directory = prepared(tmp_path).directory
    process = hold(directory, "slot-3")
    assert first_line(process) == "HELD"
    other = backend_for(sys.platform).slots(directory).acquire("slot-4")
    assert other is not None and other.held
    other.release()
    release(process)


def test_LP22_crash_without_cleanup_releases_the_slot_on_first_try(tmp_path: Path) -> None:
    directory = prepared(tmp_path).directory
    slots = backend_for(sys.platform).slots(directory)
    if sys.platform == "win32":
        # A named mutex outlives a crashed owner only while another handle keeps the object alive;
        # then it is granted as abandoned and never accepted as proof. The handle below is never
        # owned by the test and is not tracked by the production lease bookkeeping.
        close_probe = unowned_mutex_handle("Local\\ProjectV-broker-slot-5")
        try:
            survivor = hold(directory, "slot-5", CRASH)
            assert first_line(survivor) == "HELD"
            assert survivor.wait(timeout=30) == 1
            with pytest.raises(QuiescenceError, match=r"^Abandoned broker mutex is unverified$"):
                slots.acquire("slot-5")
            again = slots.acquire("slot-5")
            assert again is not None
            again.release()
        finally:
            close_probe()
    # No surviving handle: the kernel object is gone with its owner (Windows) or the flock is
    # released (Linux), so the very first acquisition succeeds.
    process = hold(directory, "slot-5", CRASH)
    assert first_line(process) == "HELD"
    assert process.wait(timeout=30) == 1
    lease = slots.acquire("slot-5")
    assert lease is not None
    lease.release()


def test_LP23_resolver_needs_all_eight_slots_and_leaks_none_when_one_is_held(
    tmp_path: Path,
) -> None:
    coordination = prepared(tmp_path)
    process = hold(coordination.directory, "slot-2")
    assert first_line(process) == "HELD"
    with pytest.raises(QuiescenceError, match=r"^Broker actor slot is occupied$"):
        with coordination.resolver():
            raise AssertionError("resolver must not proceed with a held slot")
    slots = backend_for(sys.platform).slots(coordination.directory)
    for index in (0, 1, 3, 4, 5, 6, 7):
        lease = slots.acquire(f"slot-{index}")
        assert lease is not None, f"slot-{index} leaked by the refused resolver"
        lease.release()
    assert slots.acquire("slot-2") is None
    release(process)


def test_LP24_same_process_second_open_file_description_is_refused(tmp_path: Path) -> None:
    """Pinned: flock locks belong to the open file description, so a second open is HELD."""
    directory = prepared(tmp_path).directory
    first = backend_for(sys.platform).slots(directory).acquire("slot-1")
    assert first is not None
    assert backend_for(sys.platform).slots(directory).acquire("slot-1") is None
    first.release()
    again = backend_for(sys.platform).slots(directory).acquire("slot-1")
    assert again is not None
    again.release()


LOCK_HOLD = (
    "from pathlib import Path; import sys; "
    "from backend.ops.platform_primitives import backend_for; "
    "lock=backend_for(sys.platform).runtime_lock(Path(sys.argv[1])); lock.__enter__(); "
    "print('LOCKED',flush=True); sys.stdin.readline()"
)


def lock_directory(tmp_path: Path) -> Path:
    """Linux holds runtime.lock in the private runtime directory; Windows has no such directory."""
    if sys.platform == "win32":
        return tmp_path
    return prepare_runtime_dir({"XDG_RUNTIME_DIR": str(tmp_path)})


def test_LP25_runtime_lock_is_nonblocking_and_reports_the_existing_busy_refusal(
    tmp_path: Path,
) -> None:
    runtime = lock_directory(tmp_path)
    process = child(LOCK_HOLD, runtime)
    assert first_line(process) == "LOCKED"
    contender = backend_for(sys.platform).runtime_lock(runtime)
    with pytest.raises(ProcessBusyError, match=r"^Another Project V process holds the host lock$"):
        contender.__enter__()
    release(process)
    with backend_for(sys.platform).runtime_lock(runtime) as lock:
        assert held_lock_bytes(lock) == b"0"
