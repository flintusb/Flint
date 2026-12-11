"""RR-02: the native writer must use the identity-validated handle.

Reopening the physical device by path after validation would re-introduce
the drive-swap window. These tests pin the handle continuity, the fallback
when the extension lacks the handle API, and the ownership contract.
"""

import os

import pytest

import core.writer as writer_mod
from core.identity import DriveIdentity, DriveIdentityError
from core.writer import UsbWriter

IDENTITY = DriveIdentity(
    physical_path=r"\\.\PHYSICALDRIVE9",
    serial="SER123",
    size_bytes=1_000_000_000,
)


class _FakeKernel32:
    def __init__(self) -> None:
        self.closed: list[object] = []

    def CloseHandle(self, handle: object) -> None:
        self.closed.append(handle)


class _Native:
    HANDLE_API = 1

    def __init__(self, fail: bool = False) -> None:
        self.calls: list[object] = []
        self.fail = fail

    def native_write(
        self, path, device, chunk, progress, device_handle=None
    ):
        self.calls.append(device_handle)
        if self.fail:
            raise OSError("native boom")
        return os.path.getsize(path)


class _OldNative:
    def native_write(self, *args, **kwargs):
        raise AssertionError("an old extension must not reopen the device")


def _writer(tmp_path, **kwargs):
    image = tmp_path / "image.iso"
    image.write_bytes(os.urandom(8192))
    return UsbWriter(
        str(image),
        r"\\.\PHYSICALDRIVE9",
        letters=["Z"],
        **kwargs,
    )


def test_native_write_uses_the_validated_handle(tmp_path, monkeypatch):
    worker = _writer(tmp_path, use_native=True)
    native = _Native()
    k32 = _FakeKernel32()
    done: list[tuple[bool, str]] = []
    worker.done.connect(lambda ok, msg: done.append((ok, msg)))
    monkeypatch.setattr(worker, "_open_drive", lambda: 4242)
    monkeypatch.setattr(worker, "_drive_size", lambda handle: 10**12)
    monkeypatch.setattr(writer_mod, "_load_native_writer", lambda: native)
    monkeypatch.setattr(writer_mod, "kernel32", lambda: k32)

    worker._run_inner()

    assert native.calls == [4242]
    assert k32.closed == [4242]
    assert not done


def test_native_failure_still_closes_the_validated_handle(
    tmp_path, monkeypatch
):
    worker = _writer(tmp_path, use_native=True)
    native = _Native(fail=True)
    k32 = _FakeKernel32()
    done: list[tuple[bool, str]] = []
    worker.done.connect(lambda ok, msg: done.append((ok, msg)))
    monkeypatch.setattr(worker, "_open_drive", lambda: 4242)
    monkeypatch.setattr(worker, "_drive_size", lambda handle: 10**12)
    monkeypatch.setattr(writer_mod, "_load_native_writer", lambda: native)
    monkeypatch.setattr(writer_mod, "kernel32", lambda: k32)

    worker._run_inner()

    assert native.calls == [4242]
    assert k32.closed == [4242]
    assert done and done[-1][0] is False
    assert "native boom" in done[-1][1]


def test_old_extension_falls_back_to_the_validated_python_path(
    tmp_path, monkeypatch
):
    worker = _writer(tmp_path, use_native=True)
    k32 = _FakeKernel32()
    written: list[int] = []
    done: list[tuple[bool, str]] = []
    worker.done.connect(lambda ok, msg: done.append((ok, msg)))
    monkeypatch.setattr(worker, "_open_drive", lambda: 4242)
    monkeypatch.setattr(worker, "_drive_size", lambda handle: 10**12)
    monkeypatch.setattr(worker, "_write_chunk", lambda h, data: written.append(len(data)))
    monkeypatch.setattr(worker, "_flush", lambda h: None)
    monkeypatch.setattr(writer_mod, "_load_native_writer", lambda: _OldNative())
    monkeypatch.setattr(writer_mod, "kernel32", lambda: k32)

    worker._run_inner()

    assert written == [8192]
    assert k32.closed == [4242]
    assert not done


def test_identity_validation_failure_prevents_native_write(
    tmp_path, monkeypatch
):
    worker = _writer(
        tmp_path, use_native=True, target_identity=IDENTITY
    )
    native = _Native()
    done: list[tuple[bool, str]] = []
    worker.done.connect(lambda ok, msg: done.append((ok, msg)))

    def refuse() -> int:
        raise DriveIdentityError("drive swapped")

    monkeypatch.setattr(worker, "_open_drive", refuse)
    monkeypatch.setattr(writer_mod, "_load_native_writer", lambda: native)

    worker._run_inner()

    assert native.calls == []
    assert done and done[-1][0] is False
    assert "drive swapped" in done[-1][1]


def test_native_handle_api_never_closes_the_callers_handle(tmp_path):
    native = pytest.importorskip("core._native_writer")
    if not getattr(native, "HANDLE_API", 0):
        pytest.skip("native extension predates the handle API")
    payload = os.urandom(5000)
    source = tmp_path / "source.bin"
    source.write_bytes(payload)
    target = tmp_path / "target.bin"
    fd = os.open(target, os.O_RDWR | os.O_CREAT, 0o600)
    handle = None
    try:
        import msvcrt

        handle = msvcrt.get_osfhandle(fd)
        written = native.native_write(
            str(source),
            r"\\.\unused-device-path",
            4096,
            None,
            device_handle=handle,
        )
        # The caller still owns the handle after the call.
        os.fstat(fd)
        assert written == len(payload)
    finally:
        os.close(fd)
    os.truncate(target, len(payload))
    assert target.read_bytes() == payload
