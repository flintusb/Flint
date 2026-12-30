"""Drive-detection tests: the letter-to-PHYSICALDRIVE mapping must fail
closed (never hand out a volume handle for a destructive write), the
psutil fallback must skip drives it cannot map and must exclude the OS
disk (B02), detection must fail closed when the OS disk cannot be
identified (B01), SystemDrive must be sanitized (B15), and the psutil
path must merge a stick's partitions (L15b) and publish the disk size
from the IOCTL rather than a volume size (L15a).

The IOCTL path is exercised with fake kernel32 functions so no real
hardware or volume is touched.
"""

import ctypes
import gc
import logging
import sys
import threading
import types

import pytest

from core import drives


def _patch_kernel32(monkeypatch, *, open_ok=True, n_extents=1, ioctl_ok=True,
                    disk_number=3):
    """Monkeypatch kernel32 with plain closure functions.

    The code under test assigns ``.argtypes`` / ``.restype`` onto the
    kernel32 attributes it finds; bound methods have no ``__dict__``, so the
    fakes must be plain functions.
    """
    opened_paths: list[str] = []
    closed: list = []

    def create_file_w(path, access, share, sec, disp, flags, template):
        opened_paths.append(path)
        if not open_ok:
            return ctypes.c_void_p(0)
        return ctypes.c_void_p(0x1234)

    def device_io_control(handle, code, inbuf, inlen, outbuf, outlen,
                          returned, overlapped):
        if not ioctl_ok:
            return 0
        # ``outbuf`` is the byref() CArgObject; unwrap the real struct.
        struct = outbuf._obj
        struct.NumberOfDiskExtents = n_extents
        if n_extents >= 1:
            struct.DiskExtents[0].DiskNumber = disk_number
        returned._obj.value = 16
        return 1

    def close_handle(handle):
        closed.append(handle)
        return 1

    kernel32 = ctypes.windll.kernel32
    monkeypatch.setattr(kernel32, "CreateFileW", create_file_w)
    monkeypatch.setattr(kernel32, "DeviceIoControl", device_io_control)
    monkeypatch.setattr(kernel32, "CloseHandle", close_handle)
    return type(
        "Fake", (), {"opened_paths": opened_paths, "closed": closed}
    )()


# ------------------------------------------------------------- psutil helpers ---

_D0 = r"\\.\PHYSICALDRIVE0"
_D1 = r"\\.\PHYSICALDRIVE1"


class _FakeWin32File:
    DRIVE_REMOVABLE = 2

    @staticmethod
    def GetDriveType(device):
        return 2


def _set_partitions(monkeypatch, *letters: str) -> None:
    parts = [
        types.SimpleNamespace(device=f"{letter}:\\", mountpoint=f"{letter}:\\")
        for letter in letters
    ]
    monkeypatch.setattr(
        drives.psutil, "disk_partitions", lambda all=False: parts
    )


def _set_letter_map(monkeypatch, mapping: dict[str, str | None]) -> None:
    """Patch the letter→physical mapping; unmapped letters map to None."""
    monkeypatch.setattr(
        drives.DriveDetector,
        "_physical_drive_for_letter",
        staticmethod(lambda letter: mapping.get(letter)),
    )


def _patch_disk_identity(
    monkeypatch,
    *,
    size: int = 0,
    serial: str = "",
    fail: bool = False,
    reported_path: str | None = None,
):
    """Stub the physical-handle identity query so no real disk is opened."""
    calls: list[str] = []

    def fake(path: str):
        calls.append(path)
        if fail:
            raise OSError("access denied")
        return drives.DriveIdentity(
            physical_path=reported_path or path,
            serial=serial,
            size_bytes=size,
        )

    monkeypatch.setattr(drives, "disk_identity", fake)
    return calls


def _set_system_drive(monkeypatch, value: str) -> None:
    monkeypatch.setenv("SystemDrive", value)


# -------------------------------------------------- letter -> physical disk --


def test_physical_drive_single_extent(monkeypatch):
    fake = _patch_kernel32(monkeypatch, n_extents=1, disk_number=3)
    path = drives.DriveDetector._physical_drive_for_letter("E")
    assert path == r"\\.\PHYSICALDRIVE3"
    assert fake.opened_paths == [r"\\.\E:"]
    assert len(fake.closed) == 1


def test_physical_drive_multiple_extents_is_rejected(monkeypatch):
    fake = _patch_kernel32(monkeypatch, n_extents=2)
    # A volume spanning several disks has no single physical drive.
    assert drives.DriveDetector._physical_drive_for_letter("E") is None
    assert len(fake.closed) == 1


def test_physical_drive_ioctl_failure_is_rejected(monkeypatch):
    fake = _patch_kernel32(monkeypatch, ioctl_ok=False)
    assert drives.DriveDetector._physical_drive_for_letter("E") is None
    assert len(fake.closed) == 1


def test_physical_drive_open_failure(monkeypatch):
    fake = _patch_kernel32(monkeypatch, open_ok=False)
    assert drives.DriveDetector._physical_drive_for_letter("E") is None
    assert fake.closed == []


# ------------------------------------------------- psutil fallback path -----


def test_psutil_fallback_skips_unmapped_drive(monkeypatch):
    """F5-01 regression: when the letter cannot be mapped to a physical
    drive the psutil fallback must skip it entirely — never hand out a
    volume path (\\\\.\\E:) that would corrupt one partition."""
    _set_system_drive(monkeypatch, "C:")
    _set_partitions(monkeypatch, "E")
    monkeypatch.setitem(sys.modules, "win32file", _FakeWin32File)
    # C: maps fine (so system-disk identification succeeds) while E: has
    # no physical mapping and must be skipped.
    _set_letter_map(monkeypatch, {"C": _D0})
    _patch_disk_identity(monkeypatch, size=32_000_000_000, serial="SER-E")

    result = drives.DriveDetector()._list_with_psutil()

    assert result == []


def test_psutil_fallback_uses_physical_path_and_serial(monkeypatch):
    _set_system_drive(monkeypatch, "C:")
    _set_partitions(monkeypatch, "E")
    monkeypatch.setitem(sys.modules, "win32file", _FakeWin32File)
    _set_letter_map(monkeypatch, {"C": _D0, "E": _D1})
    calls = _patch_disk_identity(
        monkeypatch, size=8_039_432_192, serial="AA08000000012551"
    )

    result = drives.DriveDetector()._list_with_psutil()

    assert len(result) == 1
    assert result[0]["letter"] == "E"
    assert result[0]["physical_path"] == _D1
    assert not result[0]["physical_path"].startswith(r"\\.\E:")
    assert result[0]["size_bytes"] == 8_039_432_192
    assert result[0]["size_gb"] == 8
    assert result[0]["serial"] == "AA08000000012551"
    assert calls == [_D1]


def test_psutil_path_excludes_system_physical_disk(monkeypatch):
    """B02 regression: the psutil fallback must apply the same system-disk
    exclusion as the WMI path — a removable-volume OS boot disk (Windows
    To Go) on E: must never be listed as flashable."""
    _set_system_drive(monkeypatch, "C:")
    _set_partitions(monkeypatch, "E", "F")
    monkeypatch.setitem(sys.modules, "win32file", _FakeWin32File)
    _set_letter_map(
        monkeypatch, {"C": _D0, "E": _D0, "F": _D1}  # E: lives on the OS disk
    )
    calls = _patch_disk_identity(monkeypatch, size=16_000_000_000, serial="SER-F")

    result = drives.DriveDetector()._list_with_psutil()

    assert [d["letter"] for d in result] == ["F"]
    assert result[0]["physical_path"] == _D1
    # The excluded disk is skipped before its identity is ever queried.
    assert calls == [_D1]


def test_psutil_merges_partitions_of_one_physical_stick(monkeypatch):
    """L15(b): a two-partition stick must produce ONE record whose letters
    are the union (first letter stays primary), sized/serialed from the disk."""
    _set_system_drive(monkeypatch, "C:")
    _set_partitions(monkeypatch, "E", "F")
    monkeypatch.setitem(sys.modules, "win32file", _FakeWin32File)
    _set_letter_map(monkeypatch, {"C": _D0, "E": _D1, "F": _D1})
    calls = _patch_disk_identity(
        monkeypatch, size=32_000_000_000, serial="SER-STICK"
    )

    result = drives.DriveDetector()._list_with_psutil()

    assert len(result) == 1
    record = result[0]
    assert record["physical_path"] == _D1
    assert record["letter"] == "E"
    assert record["letters"] == ["E", "F"]
    assert record["name"] == "Drive E:"
    assert record["serial"] == "SER-STICK"
    assert record["size_bytes"] == 32_000_000_000
    assert record["size_gb"] == 32
    # One metadata identity query per physical disk, not per partition.
    assert calls == [_D1]


def test_psutil_size_and_serial_come_from_disk_identity(monkeypatch):
    """L15(a): size_bytes and serial must come from the physical-handle
    identity query, never from the volume size."""
    _set_system_drive(monkeypatch, "C:")
    _set_partitions(monkeypatch, "E")
    monkeypatch.setitem(sys.modules, "win32file", _FakeWin32File)
    _set_letter_map(monkeypatch, {"C": _D0, "E": _D1})
    calls = _patch_disk_identity(
        monkeypatch, size=64_000_000_000, serial="SN-EXACT"
    )

    result = drives.DriveDetector()._list_with_psutil()

    assert result[0]["size_bytes"] == 64_000_000_000
    assert result[0]["size_gb"] == 64
    assert result[0]["serial"] == "SN-EXACT"
    assert calls == [_D1]


def test_psutil_identity_failure_skips_drive(monkeypatch, caplog):
    """L15: a failed identity query must not silently publish the volume
    size or an empty serial — the unqueryable drive is skipped (fail closed)."""
    _set_system_drive(monkeypatch, "C:")
    _set_partitions(monkeypatch, "E")
    monkeypatch.setitem(sys.modules, "win32file", _FakeWin32File)
    _set_letter_map(monkeypatch, {"C": _D0, "E": _D1})
    calls = _patch_disk_identity(monkeypatch, fail=True)

    with caplog.at_level(logging.WARNING, logger="flint"):
        result = drives.DriveDetector()._list_with_psutil()

    assert result == []
    assert calls == [_D1]
    assert "exact disk identity/capacity unavailable" in caplog.text


def test_psutil_zero_capacity_skips_drive(monkeypatch, caplog):
    _set_system_drive(monkeypatch, "C:")
    _set_partitions(monkeypatch, "E")
    monkeypatch.setitem(sys.modules, "win32file", _FakeWin32File)
    _set_letter_map(monkeypatch, {"C": _D0, "E": _D1})
    _patch_disk_identity(monkeypatch, size=0, serial="SER-1")

    with caplog.at_level(logging.WARNING, logger="flint"):
        result = drives.DriveDetector()._list_with_psutil()

    assert result == []
    assert "exact disk identity/capacity unavailable" in caplog.text


def test_psutil_identity_mismatch_skips_drive(monkeypatch, caplog):
    """A handle that reports a different disk number is not trusted."""
    _set_system_drive(monkeypatch, "C:")
    _set_partitions(monkeypatch, "E")
    monkeypatch.setitem(sys.modules, "win32file", _FakeWin32File)
    _set_letter_map(monkeypatch, {"C": _D0, "E": _D1})
    _patch_disk_identity(
        monkeypatch,
        size=32_000_000_000,
        serial="SER-WRONG",
        reported_path=r"\\.\PHYSICALDRIVE9",
    )

    with caplog.at_level(logging.DEBUG, logger="flint"):
        result = drives.DriveDetector()._list_with_psutil()

    assert result == []
    assert "disk identity mismatch" in caplog.text


def test_psutil_failed_probe_skips_all_partitions_of_drive(monkeypatch):
    _set_system_drive(monkeypatch, "C:")
    _set_partitions(monkeypatch, "E", "F")
    monkeypatch.setitem(sys.modules, "win32file", _FakeWin32File)
    _set_letter_map(monkeypatch, {"C": _D0, "E": _D1, "F": _D1})
    calls = _patch_disk_identity(monkeypatch, fail=True)

    assert drives.DriveDetector()._list_with_psutil() == []
    assert calls == [_D1]


# --------------------------------------------- system-disk identification ----


def test_system_disk_mapping_failure_fails_closed(monkeypatch):
    """B01 (P0): when the SystemDrive letter cannot be mapped to a physical
    disk, detection must fail closed — no enumeration at all, last_error
    set, and `_system_disk_paths()` reporting None (never set())."""
    _set_system_drive(monkeypatch, "C:")
    _set_letter_map(monkeypatch, {})  # every letter fails to map

    wmi_calls: list[str] = []
    monkeypatch.setattr(
        drives.wmi, "WMI", lambda: wmi_calls.append("WMI()")
    )

    det = drives.DriveDetector()
    result = det.list_removable_drives()

    assert result == []
    assert det.last_error is not None
    assert "system disk" in det.last_error.lower()
    assert wmi_calls == []  # never enumerated drives at all
    # Contract: None = system disk could NOT be determined (cached as such).
    assert det._system_disk_paths() is None

    # A raising mapping (IOCTL crash) is treated the same way.
    def boom(letter):
        raise OSError("ioctl exploded")

    monkeypatch.setattr(
        drives.DriveDetector, "_physical_drive_for_letter", staticmethod(boom)
    )
    det2 = drives.DriveDetector()
    assert det2.list_removable_drives() == []
    assert det2.last_error is not None
    assert "system disk" in det2.last_error.lower()


def test_system_disk_paths_cached_within_scan(monkeypatch):
    """The None/set result must be cached per scan (one mapping round-trip),
    and the cache reset at the top of each list_removable_drives() call."""
    _set_system_drive(monkeypatch, "D:")
    calls: list[str] = []
    # B15 extras (pagefile/boot volumes) have their own test; stub them
    # out here so the call-count assertions see only the OS-disk mapping.
    monkeypatch.setattr(
        drives.DriveDetector, "_other_system_disk_paths", lambda self: set()
    )

    def fake_map(letter):
        calls.append(letter)
        return _D0

    monkeypatch.setattr(
        drives.DriveDetector,
        "_physical_drive_for_letter",
        staticmethod(fake_map),
    )

    det = drives.DriveDetector()
    assert det._system_disk_paths() == {_D0}
    assert det._system_disk_paths() == {_D0}
    assert calls == ["D"]  # resolved once, then served from cache

    # The cache is reset at the top of every list_removable_drives() call,
    # so the next scan resolves exactly once more (empty scans are fine).
    monkeypatch.setitem(sys.modules, "win32file", _FakeWin32File)
    _set_partitions(monkeypatch)
    monkeypatch.setattr(
        drives.wmi,
        "WMI",
        lambda: types.SimpleNamespace(Win32_DiskDrive=list),
    )
    assert det.list_removable_drives() == []
    assert det.last_error is None
    assert det._system_disk_paths() == {_D0}
    assert calls == ["D", "D"]


def test_enumeration_helpers_refuse_without_system_disk(monkeypatch):
    """Defense in depth: both enumeration paths raise (fail closed) when
    called directly while the system disk is undetermined."""
    _set_system_drive(monkeypatch, "C:")
    _set_letter_map(monkeypatch, {})  # every letter fails to map

    det = drives.DriveDetector()
    with pytest.raises(RuntimeError, match="system disk"):
        det._list_with_wmi()
    with pytest.raises(RuntimeError, match="system disk"):
        det._list_with_psutil()


def test_system_drive_env_sanitized(monkeypatch, caplog):
    """B15: SystemDrive is validated — only a stripped 'X:' value is
    trusted; anything else falls back to C: and is logged."""
    monkeypatch.setenv("SystemDrive", "banana;")
    with caplog.at_level(logging.WARNING, logger="flint"):
        assert drives.DriveDetector._system_drive_letter() == "C"
    assert "SystemDrive" in caplog.text

    monkeypatch.setenv("SystemDrive", "  D:  ")
    assert drives.DriveDetector._system_drive_letter() == "D"

    # The sanitized letter is what actually gets mapped.
    seen: list[str] = []
    monkeypatch.setattr(
        drives.DriveDetector, "_other_system_disk_paths", lambda self: set()
    )
    monkeypatch.setattr(
        drives.DriveDetector,
        "_physical_drive_for_letter",
        staticmethod(lambda letter: seen.append(letter) or _D0),
    )
    monkeypatch.setenv("SystemDrive", "3:")
    det = drives.DriveDetector()
    assert det._system_disk_paths() == {_D0}
    assert seen == ["C"]


def test_other_system_disks_include_pagefile_and_boot_volumes(monkeypatch):
    """B15: disks hosting the pagefile or a boot/system volume join the
    exclusion, and the extra lookups are cached for the process."""
    monkeypatch.setattr(drives, "_OTHER_SYSTEM_CACHE", None)

    def _map(letter: str) -> str | None:
        return {
            "C": r"\\.\PHYSICALDRIVE0",
            "E": r"\\.\PHYSICALDRIVE2",
        }.get(letter.upper())

    monkeypatch.setattr(
        drives.DriveDetector, "_physical_drive_for_letter", staticmethod(_map)
    )

    class _Key:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _Reg:
        HKEY_LOCAL_MACHINE = 0

        @staticmethod
        def OpenKey(_root, _path):
            return _Key()

        @staticmethod
        def QueryValueEx(_key, _name):
            return (["E:\\pagefile.sys 0 0"], 7)

    monkeypatch.setattr(drives, "winreg", _Reg)

    wmi_calls = {"n": 0}

    class _FakeWMI:
        @staticmethod
        def Win32_Volume():
            wmi_calls["n"] += 1
            return [
                types.SimpleNamespace(
                    DriveLetter="E:", BootVolume=True, SystemVolume=False
                ),
                types.SimpleNamespace(
                    DriveLetter="C:", BootVolume=False, SystemVolume=True
                ),
                types.SimpleNamespace(
                    DriveLetter="F:", BootVolume=False, SystemVolume=False
                ),
            ]

    monkeypatch.setattr(drives.wmi, "WMI", lambda: _FakeWMI)

    det = drives.DriveDetector()
    assert det._other_system_disk_paths() == {
        r"\\.\PHYSICALDRIVE0",
        r"\\.\PHYSICALDRIVE2",
    }
    # Second call served from the process cache — no new WMI query.
    det._other_system_disk_paths()
    assert wmi_calls["n"] == 1

    # The extras join the main exclusion (OS disk C: -> PHYSICALDRIVE0).
    _set_system_drive(monkeypatch, "C:")
    assert det._system_disk_paths() == {
        r"\\.\PHYSICALDRIVE0",
        r"\\.\PHYSICALDRIVE2",
    }


def test_run_wmi_collects_cyclic_com_trash_on_calling_thread(monkeypatch):
    events: list[tuple[str, int]] = []
    com_calls: list[str] = []

    class _ComWrapper:
        def __init__(self) -> None:
            self.cycle = self

        def __del__(self) -> None:
            events.append(("del", threading.get_ident()))

    monkeypatch.setattr(
        drives.pythoncom, "CoInitialize", lambda: com_calls.append("init")
    )
    monkeypatch.setattr(
        drives.pythoncom, "CoUninitialize", lambda: com_calls.append("uninit")
    )

    def query() -> list[dict[str, bool]]:
        _trash = _ComWrapper()
        return [{"ok": True}]

    assert drives._run_wmi(query) == [{"ok": True}]
    assert events == [("del", threading.get_ident())]
    assert com_calls == ["init", "uninit"]
    assert gc.isenabled()


def test_run_wmi_cleans_up_and_reraises_without_inner_traceback(monkeypatch):
    events: list[tuple[str, int]] = []

    class _ComWrapper:
        def __init__(self) -> None:
            self.cycle = self

        def __del__(self) -> None:
            events.append(("del", threading.get_ident()))

    class _QueryFailure(RuntimeError):
        pass

    monkeypatch.setattr(drives.pythoncom, "CoInitialize", lambda: None)
    monkeypatch.setattr(drives.pythoncom, "CoUninitialize", lambda: None)

    def query() -> list[dict[str, bool]]:
        _trash = _ComWrapper()
        raise _QueryFailure("wmi query failed")

    with pytest.raises(_QueryFailure, match="wmi query failed") as excinfo:
        drives._run_wmi(query)
    assert events == [("del", threading.get_ident())]
    assert excinfo.value.__context__ is None
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__traceback__ is not None
    assert gc.isenabled()


def test_run_wmi_finalizes_trash_on_the_thread_that_created_it(monkeypatch):
    events: list[tuple[str, int]] = []
    worker_ident: list[int] = []

    class _ComWrapper:
        def __init__(self) -> None:
            self.cycle = self

        def __del__(self) -> None:
            events.append(("del", threading.get_ident()))

    monkeypatch.setattr(drives.pythoncom, "CoInitialize", lambda: None)
    monkeypatch.setattr(drives.pythoncom, "CoUninitialize", lambda: None)

    def worker() -> None:
        worker_ident.append(threading.get_ident())

        def query() -> list[dict[str, bool]]:
            _trash = _ComWrapper()
            return [{"ok": True}]

        drives._run_wmi(query)

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()

    assert worker_ident and worker_ident[0] != threading.get_ident()
    assert events == [("del", worker_ident[0])]
    # A later collection on the main thread has no COM trash left to run.
    gc.collect()
    assert events == [("del", worker_ident[0])]


# ------------------------------------------------------- WMI detector path ----


def test_wmi_detector_emits_exact_size_bytes(monkeypatch):
    """Fleet flash regression: the WMI path must publish the raw byte count
    so capacity gates and manifests never depend on GB-rounded values."""
    disk = types.SimpleNamespace(
        DeviceID=r"\\.\PHYSICALDRIVE1",
        MediaType="Removable Media",
        InterfaceType="USB",
        Size="8004636160",
        Caption="Fake Stick",
        Model="Fake Stick",
        SerialNumber="SN-FAKE-1",
    )
    conn = types.SimpleNamespace(Win32_DiskDrive=lambda: [disk])
    monkeypatch.setattr(drives.wmi, "WMI", lambda: conn)

    det = drives.DriveDetector()
    monkeypatch.setattr(det, "_system_disk_paths", lambda: set())
    monkeypatch.setattr(det, "_drive_letters", lambda d: ["E"])
    calls = _patch_disk_identity(
        monkeypatch, size=8_039_432_192, serial="HANDLE-SERIAL"
    )

    result = det._list_with_wmi()

    assert len(result) == 1
    assert result[0]["size_bytes"] == 8_039_432_192
    assert result[0]["size_gb"] == 8
    assert result[0]["physical_path"] == r"\\.\PHYSICALDRIVE1"
    # WMI already reported the serial; the handle only fills gaps.
    assert result[0]["serial"] == "SN-FAKE-1"
    assert calls == [r"\\.\PHYSICALDRIVE1"]


def test_wmi_detector_fills_missing_serial_from_handle(monkeypatch):
    disk = types.SimpleNamespace(
        DeviceID=r"\\.\PHYSICALDRIVE1",
        MediaType="Removable Media",
        InterfaceType="USB",
        Size="8004636160",
        Caption="Fake Stick",
        Model="Fake Stick",
        SerialNumber="",
    )
    conn = types.SimpleNamespace(Win32_DiskDrive=lambda: [disk])
    monkeypatch.setattr(drives.wmi, "WMI", lambda: conn)

    det = drives.DriveDetector()
    monkeypatch.setattr(det, "_system_disk_paths", lambda: set())
    monkeypatch.setattr(det, "_drive_letters", lambda d: ["E"])
    _patch_disk_identity(monkeypatch, size=8_039_432_192, serial="HANDLE-SERIAL")

    result = det._list_with_wmi()

    assert len(result) == 1
    assert result[0]["serial"] == "HANDLE-SERIAL"
    assert result[0]["size_bytes"] == 8_039_432_192


def test_wmi_detector_falls_back_to_wmi_size(monkeypatch):
    disk = types.SimpleNamespace(
        DeviceID=r"\\.\PHYSICALDRIVE1",
        MediaType="Removable Media",
        InterfaceType="USB",
        Size="8004636160",
        Caption="Fake Stick",
        Model="Fake Stick",
        SerialNumber="SN-FAKE-1",
    )
    conn = types.SimpleNamespace(Win32_DiskDrive=lambda: [disk])
    monkeypatch.setattr(drives.wmi, "WMI", lambda: conn)

    det = drives.DriveDetector()
    monkeypatch.setattr(det, "_system_disk_paths", lambda: set())
    monkeypatch.setattr(det, "_drive_letters", lambda d: ["E"])
    _patch_disk_identity(monkeypatch, fail=True)

    result = det._list_with_wmi()

    assert len(result) == 1
    # WMI's Size is a whole-disk size, so it is a valid fallback when the
    # metadata handle query fails (unlike the psutil path's old volume size).
    assert result[0]["size_bytes"] == 8_004_636_160
    assert result[0]["size_gb"] == 8
    assert result[0]["serial"] == "SN-FAKE-1"


def test_wmi_detector_does_not_probe_filtered_disks(monkeypatch):
    system_disk = types.SimpleNamespace(
        DeviceID=r"\\.\PHYSICALDRIVE0",
        MediaType="Fixed hard disk media",
        InterfaceType="SCSI",
        Size="100",
        Caption="System",
        Model="System",
        SerialNumber="SYS",
    )
    fixed_disk = types.SimpleNamespace(
        DeviceID=r"\\.\PHYSICALDRIVE1",
        MediaType="Fixed hard disk media",
        InterfaceType="SCSI",
        Size="200",
        Caption="Fixed",
        Model="Fixed",
        SerialNumber="FIXED",
    )
    conn = types.SimpleNamespace(
        Win32_DiskDrive=lambda: [system_disk, fixed_disk]
    )
    monkeypatch.setattr(drives.wmi, "WMI", lambda: conn)

    det = drives.DriveDetector()
    monkeypatch.setattr(det, "_system_disk_paths", lambda: {r"\\.\PHYSICALDRIVE0"})
    calls = _patch_disk_identity(monkeypatch, size=1, serial="X")

    assert det._list_with_wmi() == []
    assert calls == []


def test_drive_poller_keeps_interruption_requested_before_start():
    scans = []
    poller = drives.DrivePoller(
        types.SimpleNamespace(list_removable_drives=lambda: scans.append([])),
        60_000,
    )

    poller.requestInterruption()
    poller.start()

    assert poller.wait(1000)
    assert scans == []


def test_drive_poller_interruption_wakes_waiting_thread():
    scanned = threading.Event()

    def scan():
        scanned.set()
        return []

    poller = drives.DrivePoller(
        types.SimpleNamespace(list_removable_drives=scan),
        60_000,
    )

    poller.start()
    assert scanned.wait(5)
    poller.requestInterruption()

    assert poller.wait(1000)


# --- source image stored on the target drive (data-loss guard) -------------

# --- source image stored on the target drive (data-loss guard) -------------

_TARGET = r"\\.\PHYSICALDRIVE2"


def _set_extents(monkeypatch, extents):
    """Patch the volume-extent lookup (None = mapping failed)."""
    from core import drives

    calls: list[str] = []

    def _lookup(letter):
        calls.append(letter)
        if isinstance(extents, Exception):
            raise extents
        return extents

    monkeypatch.setattr(
        drives.DriveDetector, "_disk_extents_for_letter", staticmethod(_lookup)
    )
    monkeypatch.setattr(
        drives, "_disk_stack_is_virtual_or_spaces", lambda extents: False
    )
    # Deterministic "local drive" classification; the remote case is
    # overridden per test.
    monkeypatch.setattr(drives, "_drive_is_remote", lambda letter: False)
    return calls


def test_disk_relation_same_disk(monkeypatch):
    from core import drives

    _set_extents(monkeypatch, [_TARGET])

    assert (
        drives.disk_relation(r"D:\x.iso", _TARGET)
        is drives.DiskRelation.SAME_DISK
    )


def test_disk_relation_different_disk(monkeypatch):
    from core import drives

    _set_extents(monkeypatch, [r"\\.\PHYSICALDRIVE3"])

    assert (
        drives.disk_relation(r"D:\x.iso", _TARGET)
        is drives.DiskRelation.DIFFERENT_DISK
    )


def test_disk_relation_unknown_local_mapping(monkeypatch):
    """An unmappable *local* volume is UNKNOWN, never "different"."""
    from core import drives

    _set_extents(monkeypatch, None)

    assert (
        drives.disk_relation(r"D:\x.iso", _TARGET)
        is drives.DiskRelation.UNKNOWN
    )


def test_disk_relation_virtual_backing_is_unknown(monkeypatch):
    from core import drives

    _set_extents(monkeypatch, [_TARGET])
    monkeypatch.setattr(
        drives, "_disk_stack_is_virtual_or_spaces", lambda extents: True
    )

    assert (
        drives.disk_relation(r"D:\x.iso", _TARGET)
        is drives.DiskRelation.UNKNOWN
    )


def test_disk_relation_virtual_mapping_query_failure_is_unknown(monkeypatch):
    from core import drives

    _set_extents(monkeypatch, [_TARGET])
    monkeypatch.setattr(
        drives, "_disk_stack_is_virtual_or_spaces", lambda extents: None
    )

    assert (
        drives.disk_relation(r"D:\x.iso", _TARGET)
        is drives.DiskRelation.UNKNOWN
    )


def test_disk_relation_mapping_permission_failure_is_unknown(monkeypatch):
    from core import drives

    _set_extents(monkeypatch, OSError("access denied"))

    assert (
        drives.disk_relation(r"D:\x.iso", _TARGET)
        is drives.DiskRelation.UNKNOWN
    )


def test_disk_relation_unc_source_is_allowed(monkeypatch):
    """Network shares are genuinely elsewhere: do not block every image."""
    from core import drives

    calls = _set_extents(monkeypatch, [_TARGET])

    assert (
        drives.disk_relation(r"\\server\share\x.iso", _TARGET)
        is drives.DiskRelation.DIFFERENT_DISK
    )
    assert calls == [], "a UNC path needs no local volume mapping"


def test_disk_relation_mapped_network_drive_is_allowed(monkeypatch):
    from core import drives

    calls = _set_extents(monkeypatch, [_TARGET])
    monkeypatch.setattr(drives, "_drive_is_remote", lambda letter: True)

    assert (
        drives.disk_relation(r"Z:\x.iso", _TARGET)
        is drives.DiskRelation.DIFFERENT_DISK
    )
    assert calls == [], "a mapped network drive must not be mapped to a disk"


def test_disk_relation_extended_unc_path_is_allowed(monkeypatch):
    from core import drives

    _set_extents(monkeypatch, [_TARGET])

    assert (
        drives.disk_relation(r"\\?\UNC\server\share\x.iso", _TARGET)
        is drives.DiskRelation.DIFFERENT_DISK
    )


def test_disk_relation_extended_local_path_is_mapped(monkeypatch):
    from core import drives

    seen = _set_extents(monkeypatch, [_TARGET])

    assert (
        drives.disk_relation(r"\\?\D:\x.iso", _TARGET)
        is drives.DiskRelation.SAME_DISK
    )
    assert seen == ["D"]


def test_disk_relation_multiple_extents_overlap(monkeypatch):
    """A volume spanning disks counts as same-disk if ANY extent matches."""
    from core import drives

    _set_extents(
        monkeypatch,
        [r"\\.\PHYSICALDRIVE1", _TARGET, r"\\.\PHYSICALDRIVE5"],
    )

    assert (
        drives.disk_relation(r"D:\x.iso", _TARGET)
        is drives.DiskRelation.SAME_DISK
    )


def test_disk_relation_non_physical_target_is_not_applicable(monkeypatch):
    from core import drives

    calls = _set_extents(monkeypatch, [_TARGET])

    assert (
        drives.disk_relation(r"D:\x.iso", r"C:\temp\fake-drive.bin")
        is drives.DiskRelation.DIFFERENT_DISK
    )
    assert calls == []
