"""Per-platform expectations for the LP tests: no markers, every test runs on every platform."""

import ctypes
import os
import sys
from collections.abc import Callable, Iterator

import pytest

from backend.ops import panic_flag
from backend.ops.private_dir import RuntimeDirError
from backend.ops.process import ProcessLock


def posix_uid() -> int:
    if sys.platform == "win32":
        raise AssertionError("POSIX-only helper")
    return os.getuid()


def held_lock_bytes(lock: ProcessLock) -> bytes:
    """Read the lock file through the HOLDER's own descriptor.

    A second handle cannot read a byte that msvcrt.locking holds (mandatory on Windows), while the
    holder always can; on POSIX the same call reads the same byte. No platform branch.
    """
    if lock.fd is None:
        raise AssertionError("the process lock is not held")
    os.lseek(lock.fd, 0, os.SEEK_SET)
    return os.read(lock.fd, 1)


def unowned_mutex_handle(name: str) -> Callable[[], None]:
    """Windows only: open (never own) a named mutex so it outlives a crashed owner; returns the closer.

    A named mutex is destroyed with its last handle, so an owner crash is only observed as
    WAIT_ABANDONED while some other handle keeps the object alive. This handle is test-side only
    and is not tracked by the production lease bookkeeping.
    """
    if sys.platform != "win32":
        raise AssertionError("Windows-only helper")
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    api.CreateMutexW.restype = ctypes.c_void_p
    api.CloseHandle.argtypes = [ctypes.c_void_p]
    api.CloseHandle.restype = ctypes.c_int
    handle = api.CreateMutexW(None, False, name)
    if not handle:
        raise AssertionError("could not open the probe mutex handle")

    def close() -> None:
        if not api.CloseHandle(handle):
            raise AssertionError("could not close the probe mutex handle")

    return close


def windows_refuses(call: Callable[[], object], message: str) -> bool:
    """On win32 a Linux-only entry point refuses by name; the Linux assertions then end."""
    if sys.platform != "win32":
        return False
    with pytest.raises(RuntimeDirError, match=message):
        call()
    return True


@pytest.fixture(autouse=True)
def fresh_flag_state() -> Iterator[None]:
    """Test-only teardown of the process-retained flag (production never resets it).

    The Linux marker descriptor and the Windows named event are retained for the life of the
    process by design; without this every in-process real-flag test would see its predecessor's
    signal on Windows, where the event is process-wide rather than per temporary directory.
    """
    yield
    for retained in panic_flag._retained_files.values():
        retained.close()
    panic_flag._retained_files.clear()
    if sys.platform == "win32":
        api = panic_flag._kernel()
        for handle in panic_flag._retained_windows.values():
            api.CloseHandle(handle)
        panic_flag._retained_windows.clear()
