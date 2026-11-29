"""SEC-42 on Windows: an 8.3 short-name spelling of a plain local directory is the only accepted difference.

A path whose resolved form differs is still refused unless its long form (which follows no link)
equals the resolved form AND no component is a symlink, junction or other reparse point.
"""

import ctypes
import subprocess
import sys
from pathlib import Path

import pytest

from backend.core.errors import DataIntegrityError
from backend.ops import anchors
from backend.ops.anchors import controlled_path, short_name_only

REPARSE_POINT = 0x400
REFUSAL = r"^SEC-42: anchor destination must use a direct local path$"


def plain(_path: Path) -> int:
    return 0


def test_a_short_spelling_whose_long_form_is_the_resolved_path_and_has_no_links_is_accepted(
    tmp_path: Path,
) -> None:
    parent = tmp_path / "RUNNER~1" / "Temp"
    resolved = tmp_path / "runneradmin" / "Temp"
    assert short_name_only(parent, resolved, lambda _path: resolved, plain) is True


def test_a_long_form_that_differs_from_the_resolved_path_is_refused(tmp_path: Path) -> None:
    parent = tmp_path / "RUNNER~1"
    resolved = tmp_path / "runneradmin"
    elsewhere = tmp_path / "somewhere-else"
    assert short_name_only(parent, resolved, lambda _path: elsewhere, plain) is False


def test_a_reparse_point_in_any_component_is_refused_and_the_drive_root_is_not_queried(
    tmp_path: Path,
) -> None:
    parent = tmp_path / "junction" / "Temp"
    resolved = tmp_path / "target" / "Temp"
    queried: list[Path] = []

    def attributes(path: Path) -> int:
        queried.append(path)
        return REPARSE_POINT if path == tmp_path / "junction" else 0

    assert short_name_only(parent, resolved, lambda _path: resolved, attributes) is False
    assert Path(parent.anchor) not in queried
    assert parent in queried


def test_a_dot_dot_component_is_refused_even_when_the_long_form_matches(tmp_path: Path) -> None:
    parent = tmp_path / "a" / ".." / "b"
    resolved = tmp_path / "b"
    assert short_name_only(parent, resolved, lambda _path: resolved, plain) is False


def test_the_short_name_branch_is_unreachable_off_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    calls: list[str] = []

    def approving_long_name(path: Path) -> Path:
        calls.append("long")
        return path.resolve(strict=True)

    def approving_attributes(_path: Path) -> int:
        calls.append("attributes")
        return 0

    monkeypatch.setattr(anchors, "_windows_long_name", approving_long_name)
    monkeypatch.setattr(anchors, "_windows_attributes", approving_attributes)
    if sys.platform == "win32":
        # The real Windows helpers run: a symlinked parent is refused by the strict rule itself.
        monkeypatch.undo()
        with pytest.raises(DataIntegrityError, match=REFUSAL):
            controlled_path(link / "anchors.json")
        return
    with pytest.raises(DataIntegrityError, match=REFUSAL):
        controlled_path(link / "anchors.json")
    assert calls == []


def test_a_symlinked_parent_is_still_refused(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(DataIntegrityError, match=REFUSAL):
        controlled_path(link / "anchors.json")
    with pytest.raises(DataIntegrityError, match=REFUSAL):
        controlled_path(link / "nested" / "anchors.json")


def test_a_junction_in_the_path_is_still_refused_on_windows(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    junction = tmp_path / "junction"
    if sys.platform != "win32":
        # No junctions exist here; the strict rule itself is exercised with a simulated reparse point.
        parent = junction / "Temp"
        assert (
            short_name_only(parent, real / "Temp", lambda _path: real / "Temp", _reparse) is False
        )
        return
    made = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(real)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert made.returncode == 0, made.stdout + made.stderr
    with pytest.raises(DataIntegrityError, match=REFUSAL):
        controlled_path(junction / "anchors.json")


def _reparse(_path: Path) -> int:
    return REPARSE_POINT


def test_the_8_3_short_spelling_of_a_plain_directory_is_accepted_on_windows(tmp_path: Path) -> None:
    target = tmp_path / "a-directory-with-a-long-name"
    target.mkdir()
    if sys.platform != "win32":
        assert controlled_path(target / "anchors.json") == target / "anchors.json"
        return
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.GetShortPathNameW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
    api.GetShortPathNameW.restype = ctypes.c_uint32
    buffer = ctypes.create_unicode_buffer(32768)
    assert api.GetShortPathNameW(str(target), buffer, 32768) > 0
    short = Path(buffer.value)
    accepted = controlled_path(short / "anchors.json")
    assert accepted == short / "anchors.json"


def symlinked_parent(tmp_path: Path) -> Path:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    return link


def test_an_oserror_from_the_long_name_lookup_ends_in_the_same_sec_42_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = symlinked_parent(tmp_path)
    resolved = link.resolve(strict=True)

    def failing_long_name(_path: Path) -> Path:
        raise OSError(2, "GetLongPathNameW failed")

    with monkeypatch.context() as patched:
        patched.setattr(sys, "platform", "win32")
        patched.setattr(anchors, "_windows_attributes", lambda _path: 0)
        # Control: with a lookup that agrees, the strict branch is reached and accepts.
        patched.setattr(anchors, "_windows_long_name", lambda _path: resolved)
        assert controlled_path(link / "anchors.json") == link / "anchors.json"
        patched.setattr(anchors, "_windows_long_name", failing_long_name)
        with pytest.raises(DataIntegrityError, match=REFUSAL) as raised:
            controlled_path(link / "anchors.json")
    assert raised.value.__cause__ is None


def test_an_oserror_from_lstat_ends_in_the_same_sec_42_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = symlinked_parent(tmp_path)
    resolved = link.resolve(strict=True)

    def failing_attributes(_path: Path) -> int:
        raise OSError(5, "lstat failed")

    with monkeypatch.context() as patched:
        patched.setattr(sys, "platform", "win32")
        patched.setattr(anchors, "_windows_long_name", lambda _path: resolved)
        patched.setattr(anchors, "_windows_attributes", lambda _path: 0)
        assert controlled_path(link / "anchors.json") == link / "anchors.json"
        patched.setattr(anchors, "_windows_attributes", failing_attributes)
        with pytest.raises(DataIntegrityError, match=REFUSAL) as raised:
            controlled_path(link / "anchors.json")
    assert raised.value.__cause__ is None
