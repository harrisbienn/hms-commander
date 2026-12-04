"""Atomic directory publication at the worker's final filesystem boundary."""

import ctypes
import errno
import os
from types import SimpleNamespace

import pytest

from hms_commander import _directory_publication as publication


def _windows_error(stage, destination, code):
    error = PermissionError(errno.EACCES, "access denied", stage, None, destination)
    error.winerror = code
    return error


@pytest.fixture
def staged(tmp_path):
    stage = tmp_path / ".ready"
    stage.mkdir()
    (stage / "payload").write_bytes(b"verified")
    return stage, tmp_path / "published"


@pytest.fixture
def clock(monkeypatch):
    waits = []
    monkeypatch.setattr(
        publication,
        "time",
        SimpleNamespace(monotonic=lambda: sum(waits), sleep=waits.append),
    )
    return waits


@pytest.mark.parametrize("code", [5, 32, 33])
def test_transient_windows_lock_promotes_same_stage(monkeypatch, staged, clock, code):
    stage, destination = staged
    rename = publication._rename_new_directory
    observed = []

    def blocked_once(source, target):
        observed.append((source, target, (source / "payload").read_bytes()))
        if len(observed) == 1:
            raise _windows_error(source, target, code)
        rename(source, target)

    monkeypatch.setattr(publication, "_rename_new_directory", blocked_once)
    publication.publish_directory(stage, destination)
    assert observed == [(stage, destination, b"verified")] * 2
    assert clock == [publication._RETRY_DELAYS[0]]
    assert not stage.exists()
    assert (destination / "payload").read_bytes() == b"verified"


def test_persistent_denial_reports_original_paths_and_stops(monkeypatch, staged, clock):
    stage, destination = staged
    attempts = []

    def denied(source, target):
        attempts.append((source, target))
        raise _windows_error(source, target, 5)

    monkeypatch.setattr(publication, "_rename_new_directory", denied)
    with pytest.raises(PermissionError, match="failed after 7 attempts") as caught:
        publication.publish_directory(stage, destination)
    assert caught.value.winerror == 5
    assert caught.value.filename == stage and caught.value.filename2 == destination
    assert attempts == [(stage, destination)] * 7
    assert sum(clock) == 5.0
    assert not destination.exists()
    assert (stage / "payload").read_bytes() == b"verified"


def test_overslept_deadline_stops_before_another_rename(monkeypatch, staged, clock):
    stage, destination = staged
    monkeypatch.setattr(publication.time, "sleep", lambda _: clock.append(60))

    def denied(source, target):
        raise _windows_error(source, target, 32)

    monkeypatch.setattr(publication, "_rename_new_directory", denied)
    with pytest.raises(PermissionError, match="failed after 1 attempt"):
        publication.publish_directory(stage, destination)
    assert clock == [60]
    assert not destination.exists()


@pytest.mark.parametrize("kind", ["empty_directory", "populated_directory", "file"])
def test_concurrent_destination_wins_without_replacement(
    monkeypatch, staged, clock, kind
):
    stage, destination = staged
    rename = publication._rename_new_directory

    def competing_writer(source, target):
        if kind == "file":
            target.write_bytes(b"winner")
        else:
            target.mkdir()
            if kind == "populated_directory":
                (target / "owner").write_bytes(b"winner")
        rename(source, target)

    monkeypatch.setattr(publication, "_rename_new_directory", competing_writer)
    with pytest.raises(FileExistsError):
        publication.publish_directory(stage, destination)
    assert not clock
    assert (stage / "payload").read_bytes() == b"verified"
    if kind == "file":
        assert destination.read_bytes() == b"winner"
    elif kind == "empty_directory":
        assert list(destination.iterdir()) == []
    else:
        assert (destination / "owner").read_bytes() == b"winner"


@pytest.mark.parametrize("code", [None, 112])
def test_unrelated_os_error_propagates_immediately(monkeypatch, staged, clock, code):
    stage, destination = staged
    error = OSError(errno.EXDEV, "unrelated failure", stage, None, destination)
    error.winerror = code

    def fail(source, target):
        raise error

    monkeypatch.setattr(publication, "_rename_new_directory", fail)
    with pytest.raises(OSError) as caught:
        publication.publish_directory(stage, destination)
    assert caught.value is error
    assert not clock
    assert not destination.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows file-handle sharing semantics")
@pytest.mark.parametrize("lock_duration", ["first_attempt", "through_exhaustion"])
def test_real_exclusive_child_handle(monkeypatch, staged, clock, lock_duration):
    from ctypes import wintypes

    stage, destination = staged
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel.CreateFileW
    create_file.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    create_file.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    # GENERIC_READ, no sharing, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL.
    handle = create_file(str(stage / "payload"), 0x80000000, 0, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())

    def after_rename_failure(delay):
        nonlocal handle
        assert not destination.exists()
        if lock_duration == "first_attempt":
            assert kernel.CloseHandle(handle)
            handle = None
        clock.append(delay)

    monkeypatch.setattr(publication.time, "sleep", after_rename_failure)
    try:
        if lock_duration == "first_attempt":
            publication.publish_directory(stage, destination)
        else:
            with pytest.raises(
                PermissionError, match="failed after 7 attempts"
            ) as caught:
                publication.publish_directory(stage, destination)
            assert caught.value.winerror in (5, 32, 33)
            assert caught.value.filename == str(stage)
            assert caught.value.filename2 == str(destination)
    finally:
        if handle is not None:
            assert kernel.CloseHandle(handle)
    if lock_duration == "first_attempt":
        assert clock == [publication._RETRY_DELAYS[0]]
        assert not stage.exists()
        assert (destination / "payload").read_bytes() == b"verified"
    else:
        assert clock == list(publication._RETRY_DELAYS)
        assert not destination.exists()
        assert (stage / "payload").read_bytes() == b"verified"
