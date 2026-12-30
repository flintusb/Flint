"""Drive identity validation for destructive raw-device operations.

The checks run on the already-open handle, so a drive swapped into the
same ``\\\\.\\PHYSICALDRIVEn`` slot between selection and I/O is refused.
All handles here are fakes: nothing touches real storage.
"""

import ctypes

import pytest

import core.backup as backup_mod
import core.clone as clone_mod
import core.identity as identity_mod
import core.wipe as wipe_mod
import core.writer as writer_mod
from core.identity import (
    DriveIdentity,
    DriveIdentityError,
    matches_drive,
    physical_drive_number,
    validate_handle,
)

EXPECTED = DriveIdentity(
    physical_path=r"\\.\PHYSICALDRIVE3",
    serial="4C530001270509112345",
    size_bytes=32_000_000_000,
    letters=("E",),
    model="SanDisk Ultra",
)


class _FakeKernel32:
    def __init__(self) -> None:
        self.closed: list[object] = []

    def CloseHandle(self, handle: object) -> None:
        self.closed.append(handle)


def _same_handle(serial: str = EXPECTED.serial, size: int = 32_000_000_000):
    return DriveIdentity(
        physical_path=r"\\.\PHYSICALDRIVE3",
        serial=serial,
        size_bytes=size,
    )


def _patch_handle(monkeypatch, identity):
    monkeypatch.setattr(
        identity_mod, "handle_identity", lambda handle: identity
    )


# ---------------------------------------------------------------------------
# Pure matching helpers
# ---------------------------------------------------------------------------


def test_physical_drive_number_parses_slot():
    assert physical_drive_number(r"\\.\PHYSICALDRIVE3") == 3
    assert physical_drive_number(r"\\.\physicaldrive12") == 12
    assert physical_drive_number(r"\\.\E:") is None
    assert physical_drive_number("C:\\image.iso") is None


def test_matches_drive_when_unchanged():
    assert (
        matches_drive(
            EXPECTED,
            {
                "physical_path": r"\\.\PHYSICALDRIVE3",
                "serial": EXPECTED.serial,
                "size_bytes": EXPECTED.size_bytes,
            },
        )
        is None
    )


def test_matches_drive_is_case_insensitive_for_path_and_serial():
    assert (
        matches_drive(
            EXPECTED,
            {
                "physical_path": r"\\.\physicaldrive3",
                "serial": EXPECTED.serial.lower(),
                "size_bytes": EXPECTED.size_bytes,
            },
        )
        is None
    )


def test_matches_drive_detects_serial_change():
    problem = matches_drive(
        EXPECTED,
        {
            "physical_path": EXPECTED.physical_path,
            "serial": "SOMETHING-ELSE",
            "size_bytes": EXPECTED.size_bytes,
        },
    )
    assert problem is not None and "serial changed" in problem


def test_matches_drive_detects_capacity_change():
    problem = matches_drive(
        EXPECTED,
        {
            "physical_path": EXPECTED.physical_path,
            "serial": EXPECTED.serial,
            "size_bytes": EXPECTED.size_bytes // 2,
        },
    )
    assert problem is not None and "capacity changed" in problem


def test_matches_drive_detects_disappeared_drive():
    problem = matches_drive(
        EXPECTED,
        {
            "physical_path": r"\\.\PHYSICALDRIVE4",
            "serial": EXPECTED.serial,
            "size_bytes": EXPECTED.size_bytes,
        },
    )
    assert problem is not None and "expected" in problem


def test_matches_drive_rejects_missing_serial_when_one_was_confirmed():
    problem = matches_drive(
        EXPECTED,
        {
            "physical_path": EXPECTED.physical_path,
            "serial": "",
            "size_bytes": EXPECTED.size_bytes,
        },
    )
    assert problem is not None and "serial" in problem


def test_matches_drive_rejects_missing_capacity_when_one_was_confirmed():
    problem = matches_drive(
        EXPECTED,
        {
            "physical_path": EXPECTED.physical_path,
            "serial": EXPECTED.serial,
            "size_bytes": 0,
        },
    )
    assert problem is not None and "capacity" in problem


# ---------------------------------------------------------------------------
# Handle-based validation
# ---------------------------------------------------------------------------


def test_validate_handle_accepts_the_confirmed_device(monkeypatch):
    _patch_handle(monkeypatch, _same_handle())
    validate_handle(4242, EXPECTED)  # does not raise


def test_validate_handle_rejects_same_slot_different_device(monkeypatch):
    _patch_handle(monkeypatch, _same_handle(serial="OTHER-STICK"))
    with pytest.raises(DriveIdentityError, match="serial changed"):
        validate_handle(4242, EXPECTED)


def test_validate_handle_rejects_capacity_change(monkeypatch):
    _patch_handle(monkeypatch, _same_handle(size=8_000_000_000))
    with pytest.raises(DriveIdentityError, match="capacity changed"):
        validate_handle(4242, EXPECTED)


def test_validate_handle_rejects_identity_lookup_failure(monkeypatch):
    _patch_handle(monkeypatch, None)
    with pytest.raises(DriveIdentityError, match="could not confirm"):
        validate_handle(4242, EXPECTED)


def test_validate_handle_rejects_unknown_expected_capacity(monkeypatch):
    _patch_handle(monkeypatch, _same_handle())
    unknown = DriveIdentity(
        physical_path=EXPECTED.physical_path, serial=EXPECTED.serial
    )
    with pytest.raises(DriveIdentityError, match="no recorded capacity"):
        validate_handle(4242, unknown)


def test_validate_handle_rejects_serial_that_disappeared(monkeypatch):
    _patch_handle(monkeypatch, _same_handle(serial=""))
    with pytest.raises(DriveIdentityError, match="serial"):
        validate_handle(4242, EXPECTED)


def test_validate_handle_allows_serial_less_hardware(monkeypatch):
    _patch_handle(monkeypatch, _same_handle(serial=""))
    serial_less = DriveIdentity(
        physical_path=EXPECTED.physical_path,
        serial="",
        size_bytes=EXPECTED.size_bytes,
    )
    validate_handle(4242, serial_less)  # path + capacity policy, documented


def test_validate_handle_skips_non_physical_targets(monkeypatch):
    def _boom(handle):
        raise AssertionError("must not query a regular file handle")

    monkeypatch.setattr(identity_mod, "handle_identity", _boom)
    validate_handle(4242, DriveIdentity(physical_path=r"C:\backup.img"))


def test_validate_handle_skips_when_no_identity_was_confirmed(monkeypatch):
    def _boom(handle):
        raise AssertionError("must not query without an expected identity")

    monkeypatch.setattr(identity_mod, "handle_identity", _boom)
    validate_handle(4242, None)


# ---------------------------------------------------------------------------
# Every raw-operation worker refuses a swapped target
# ---------------------------------------------------------------------------


def test_writer_refuses_a_swapped_handle(monkeypatch, tmp_path):
    image = tmp_path / "image.iso"
    image.write_bytes(b"payload")
    worker = writer_mod.UsbWriter(
        str(image),
        EXPECTED.physical_path,
        target_identity=EXPECTED,
    )
    monkeypatch.setattr(writer_mod, "open_drive", lambda *a, **k: 4242)
    fake = _FakeKernel32()
    monkeypatch.setattr(writer_mod, "kernel32", lambda: fake)
    _patch_handle(monkeypatch, _same_handle(serial="SWAPPED"))
    with pytest.raises(DriveIdentityError):
        worker._open_drive()
    assert fake.closed == [4242]


def test_wipe_refuses_a_swapped_handle(monkeypatch):
    worker = wipe_mod.WipeWorker(
        EXPECTED.physical_path,
        target_identity=EXPECTED,
        verify=False,
    )
    monkeypatch.setattr(wipe_mod, "open_drive", lambda *a, **k: 5151)
    fake = _FakeKernel32()
    monkeypatch.setattr(wipe_mod, "kernel32", lambda: fake)
    _patch_handle(monkeypatch, _same_handle(size=16_000_000_000))
    with pytest.raises(DriveIdentityError):
        worker._open_drive()
    assert fake.closed == [5151]


def test_clone_refuses_a_swapped_target(monkeypatch):
    worker = clone_mod.CloneWorker(
        r"\\.\PHYSICALDRIVE4",
        EXPECTED.physical_path,
        target_identity=EXPECTED,
    )
    monkeypatch.setattr(clone_mod, "open_drive", lambda *a, **k: 6161)
    fake = _FakeKernel32()
    monkeypatch.setattr(clone_mod, "kernel32", lambda: fake)
    _patch_handle(monkeypatch, _same_handle(serial="SWAPPED"))
    with pytest.raises(DriveIdentityError):
        worker._open_target()
    assert fake.closed == [6161]


def test_clone_refuses_a_swapped_source(monkeypatch):
    worker = clone_mod.CloneWorker(
        EXPECTED.physical_path,
        r"\\.\PHYSICALDRIVE4",
        source_identity=EXPECTED,
    )
    monkeypatch.setattr(clone_mod, "open_drive", lambda *a, **k: 6262)
    fake = _FakeKernel32()
    monkeypatch.setattr(clone_mod, "kernel32", lambda: fake)
    _patch_handle(monkeypatch, _same_handle(serial="SWAPPED"))
    with pytest.raises(DriveIdentityError):
        worker._open_source()
    assert fake.closed == [6262]


def test_backup_refuses_a_swapped_source(monkeypatch, tmp_path):
    worker = backup_mod.BackupWorker(
        EXPECTED.physical_path,
        str(tmp_path / "backup.img"),
        source_identity=EXPECTED,
    )
    monkeypatch.setattr(backup_mod, "open_drive", lambda *a, **k: 7171)
    fake = _FakeKernel32()
    monkeypatch.setattr(backup_mod, "kernel32", lambda: fake)
    _patch_handle(monkeypatch, _same_handle(serial="SWAPPED"))
    with pytest.raises(DriveIdentityError):
        worker._open_drive()
    assert fake.closed == [7171]


# ---------------------------------------------------------------------------
# File-copy mode validates before diskpart wipes anything
# ---------------------------------------------------------------------------


def _filecopy_worker(tmp_path) -> "writer_mod.UsbWriter":
    image = tmp_path / "image.iso"
    image.write_bytes(b"payload")
    return writer_mod.UsbWriter(
        str(image),
        EXPECTED.physical_path,
        write_mode="filecopy",
        target_identity=EXPECTED,
    )


def test_filecopy_validates_before_partitioning(monkeypatch, tmp_path):
    worker = _filecopy_worker(tmp_path)
    calls: list[str] = []
    monkeypatch.setattr(
        worker, "_validate_before_partition", lambda: calls.append("validate")
    )
    monkeypatch.setattr(
        writer_mod.diskpart,
        "prepare_partition",
        lambda *a, **k: calls.append("partition") or "E",
    )
    monkeypatch.setattr(
        writer_mod.diskpart,
        "copy_iso_files",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("stop here")),
    )
    with pytest.raises(RuntimeError, match="stop here"):
        worker._run_filecopy()
    assert calls == ["validate", "partition"]


def test_filecopy_does_not_partition_when_identity_fails(monkeypatch, tmp_path):
    worker = _filecopy_worker(tmp_path)
    partitioned: list[bool] = []

    def _refuse() -> None:
        raise DriveIdentityError("swapped")

    monkeypatch.setattr(worker, "_validate_before_partition", _refuse)
    monkeypatch.setattr(
        writer_mod.diskpart,
        "prepare_partition",
        lambda *a, **k: partitioned.append(True) or "E",
    )
    with pytest.raises(DriveIdentityError, match="swapped"):
        worker._run_filecopy()
    assert partitioned == []


def test_validate_before_partition_opens_read_only_and_closes(monkeypatch, tmp_path):
    worker = _filecopy_worker(tmp_path)
    opened: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        writer_mod,
        "open_drive",
        lambda path, write: opened.append((path, write)) or 8181,
    )
    fake = _FakeKernel32()
    monkeypatch.setattr(writer_mod, "kernel32", lambda: fake)
    validated: list[int] = []
    monkeypatch.setattr(worker, "_validate_target", validated.append)
    worker._validate_before_partition()
    assert opened == [(EXPECTED.physical_path, False)]
    assert validated == [8181]
    assert fake.closed == [8181]


def test_validate_before_partition_is_a_noop_without_identity(monkeypatch, tmp_path):
    worker = writer_mod.UsbWriter(
        str(tmp_path / "image.iso"), EXPECTED.physical_path
    )
    monkeypatch.setattr(
        writer_mod,
        "open_drive",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not open")),
    )
    worker._validate_before_partition()


# ---------------------------------------------------------------------------
# Metadata-only physical-path identity query (drive detection)
# ---------------------------------------------------------------------------


class _PathKernel32:
    def __init__(self, *, handle=0x55, error=0):
        self.handle = handle
        self.error = error
        self.created: list[tuple] = []
        self.closed: list[object] = []

    def CreateFileW(self, *args):
        self.created.append(args)
        return self.handle

    def GetLastError(self):
        return self.error

    def CloseHandle(self, handle):
        self.closed.append(handle)


def test_disk_identity_opens_metadata_only_and_closes(monkeypatch):
    fake_k32 = _PathKernel32(handle=0x55)
    monkeypatch.setattr(identity_mod, "kernel32", lambda: fake_k32)
    seen: list[object] = []
    result = DriveIdentity(
        physical_path=r"\\.\PHYSICALDRIVE2",
        serial="AA08000000012551",
        size_bytes=8_039_432_192,
    )

    def fake_handle_identity(handle):
        seen.append(handle)
        return result

    monkeypatch.setattr(identity_mod, "handle_identity", fake_handle_identity)

    assert identity_mod.disk_identity(r"\\.\PHYSICALDRIVE2") is result
    assert seen == [0x55]
    assert fake_k32.closed == [0x55]
    path, access, share, _security, disposition, flags, _template = (
        fake_k32.created[0]
    )
    assert path == r"\\.\PHYSICALDRIVE2"
    # Metadata-only access works without elevation and cannot lock/read data.
    assert access == identity_mod.FILE_READ_ATTRIBUTES
    assert share == (
        identity_mod.FILE_SHARE_READ | identity_mod.FILE_SHARE_WRITE
    )
    assert disposition == identity_mod.OPEN_EXISTING
    assert flags == 0


def test_disk_identity_open_failure_reports_winerror(monkeypatch):
    fake_k32 = _PathKernel32(handle=ctypes.c_void_p(-1).value, error=5)
    monkeypatch.setattr(identity_mod, "kernel32", lambda: fake_k32)

    with pytest.raises(OSError, match=r"error 5"):
        identity_mod.disk_identity(r"\\.\PHYSICALDRIVE2")

    assert fake_k32.closed == []


def test_disk_identity_non_disk_handle_raises_and_closes(monkeypatch):
    fake_k32 = _PathKernel32(handle=0x55)
    monkeypatch.setattr(identity_mod, "kernel32", lambda: fake_k32)
    monkeypatch.setattr(identity_mod, "handle_identity", lambda handle: None)

    with pytest.raises(OSError, match="did not report a disk device number"):
        identity_mod.disk_identity(r"\\.\PHYSICALDRIVE2")

    assert fake_k32.closed == [0x55]


class _CapacityKernel32:
    def __init__(self, *, geometry_size=None):
        self.geometry_size = geometry_size
        self.codes: list[int] = []

    def DeviceIoControl(
        self, handle, code, inbuf, inlen, outbuf, outlen, returned, overlapped
    ):
        self.codes.append(code)
        if code == identity_mod.IOCTL_STORAGE_GET_DEVICE_NUMBER:
            number = outbuf._obj
            number.DeviceType = 7
            number.DeviceNumber = 2
            number.PartitionNumber = 0
            returned._obj.value = ctypes.sizeof(number)
            return 1
        if (
            code == identity_mod.IOCTL_DISK_GET_DRIVE_GEOMETRY_EX
            and self.geometry_size
        ):
            geometry = outbuf._obj
            geometry.DiskSize = self.geometry_size
            returned._obj.value = ctypes.sizeof(geometry)
            return 1
        return 0


def test_handle_query_falls_back_to_geometry_capacity(monkeypatch):
    """IOCTL_DISK_GET_LENGTH_INFO fails on a metadata-only handle; the
    geometry IOCTL still reports the exact disk capacity."""
    fake_k32 = _CapacityKernel32(geometry_size=8_039_432_192)
    monkeypatch.setattr(identity_mod, "kernel32", lambda: fake_k32)

    def no_length_info(handle):
        raise OSError("could not determine drive size")

    monkeypatch.setattr(identity_mod, "drive_size", no_length_info)

    assert identity_mod._handle_query(0x55) == (
        2,
        "",
        8_039_432_192,
    )
    assert identity_mod.IOCTL_DISK_GET_DRIVE_GEOMETRY_EX in fake_k32.codes


def test_handle_query_prefers_drive_size_when_available(monkeypatch):
    fake_k32 = _CapacityKernel32(geometry_size=8_039_432_192)
    monkeypatch.setattr(identity_mod, "kernel32", lambda: fake_k32)
    monkeypatch.setattr(identity_mod, "drive_size", lambda handle: 123_456)

    assert identity_mod._handle_query(0x55) == (2, "", 123_456)
    assert identity_mod.IOCTL_DISK_GET_DRIVE_GEOMETRY_EX not in fake_k32.codes
