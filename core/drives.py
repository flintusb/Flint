import gc
import logging
import os
import threading
import winreg
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from enum import Enum
from typing import Any, TypeVar

import psutil
import pythoncom
import wmi
from PyQt6.QtCore import QThread, pyqtSignal

from core.identity import DriveIdentity, disk_identity

logger = logging.getLogger("flint")

# B15: pagefile/boot-volume configuration does not change while the app
# runs, so the extra system-disk lookups are resolved once per process.
_OTHER_SYSTEM_CACHE: set[str] | None = None

#: Upper bound for the volume-extents buffer (spanned volumes can overlap
#: more than one disk; 16 is far beyond any realistic layout).
_MAX_VOLUME_EXTENTS = 16

_T = TypeVar("_T")
_WMI_LOCK = threading.Lock()


def _run_wmi(operation: Callable[[], _T]) -> _T:
    """Run a WMI query and release its COM wrappers on this thread.

    ``wmi`` / ``win32com`` wrap every query in cyclic reference graphs of
    COM dispatch objects (``_wmi_namespace``, ``_wmi_class``, ``CDispatch``).
    Those objects belong to the apartment of the thread that created them:
    if Python's cyclic GC finalizes them on another thread -- or after the
    creating thread called CoUninitialize -- pywin32 raises
    CO_E_NOTINITIALIZED (0x800401f0) or crashes with an access violation.
    CI hit both on Python 3.10 when a poller thread or a campaign worker
    triggered GC during a WMI query.

    Serialize WMI access, pause automatic GC for the duration of the query,
    then collect the cycles in this thread while its COM apartment is still
    initialized.  Exceptions are detached from their traceback so the frame
    holding the COM locals cannot outlive the collection.
    """
    with _WMI_LOCK:
        pythoncom.CoInitialize()
        gc_was_enabled = gc.isenabled()
        if gc_was_enabled:
            gc.disable()
        outcome: list[_T] = []
        failure: BaseException | None = None
        try:
            try:
                outcome.append(operation())
            except BaseException as exc:
                failure = exc.with_traceback(None)
                failure.__context__ = None
                failure.__cause__ = None
            # The operation's frame is gone here (or detached above), so any
            # cyclic COM wrappers it created are unreachable. Collect them
            # now, on the thread that owns the COM apartment.
            gc.collect()
        finally:
            if gc_was_enabled:
                gc.enable()
            pythoncom.CoUninitialize()
        if failure is not None:
            raise failure from None
        return outcome[0]


class DrivePoller(QThread):
    """Poll drive enumeration off the GUI thread. Emits drives_ready with
    each completed scan; loop with a small sleep until stop() is called."""

    drives_ready = pyqtSignal(list)

    def __init__(self, detector: "DriveDetector", interval_ms: int = 2000) -> None:
        super().__init__()
        self._detector = detector
        self._interval_ms = interval_ms
        self._scan_requested = False
        self._suspended = False
        self._stop_requested = threading.Event()
        self._wake_event = threading.Event()

    def request_scan(self) -> None:
        self._scan_requested = True
        self._wake_event.set()

    def suspend(self) -> None:
        """Pause polling while a drive is being written/verified/wiped.

        WMI enumeration during an active write is wasted work and can
        contend with the raw-device traffic; results are dropped by the UI
        while busy anyway.
        """
        self._suspended = True
        self._wake_event.set()

    def resume(self) -> None:
        self._suspended = False
        self._wake_event.set()

    def requestInterruption(self) -> None:
        self._stop_requested.set()
        self._wake_event.set()
        super().requestInterruption()

    def _wait_for_next_scan(self) -> None:
        self._wake_event.wait(self._interval_ms / 1000)
        self._wake_event.clear()

    def run(self) -> None:
        if self._stop_requested.is_set():
            return
        try:
            pythoncom.CoInitialize()
        except Exception:
            logger.exception("DrivePoller: CoInitialize failed")
            return
        try:
            while (
                not self._stop_requested.is_set()
                and not self.isInterruptionRequested()
            ):
                if self._suspended:
                    self._wait_for_next_scan()
                    continue
                self._scan_requested = False
                try:
                    drives = self._detector.list_removable_drives()
                except Exception:
                    logger.exception("DrivePoller failed to list drives")
                    drives = []
                self.drives_ready.emit(drives)
                if self._scan_requested:
                    self._scan_requested = False
                    continue
                self._wait_for_next_scan()
        finally:
            pythoncom.CoUninitialize()


class DriveDetector:
    def __init__(self) -> None:
        self.last_error: str | None = None
        self._system_disk_cache: set[str] | None = None
        # ``None`` means "not resolved yet" for the cache and "could not be
        # identified" for the result, so a resolved-failure needs its own flag.
        self._system_disk_resolved = False

    @staticmethod
    def format_size(num_bytes: float) -> str:
        gb = num_bytes / 1_000_000_000
        if gb >= 1:
            return f"{round(gb)} GB"
        mb = num_bytes / 1_000_000
        if mb >= 1:
            return f"{round(mb)} MB"
        return f"{num_bytes} B"

    @staticmethod
    def _is_removable(disk: Any) -> bool:
        media_type = getattr(disk, "MediaType", None) or ""
        if "removable" in media_type.lower():
            return True
        interface = getattr(disk, "InterfaceType", None) or ""
        return interface.upper() == "USB"

    def _drive_letters(self, disk: Any) -> list[str]:
        letters: list[str] = []
        try:
            for partition in disk.associators("Win32_DiskDriveToDiskPartition"):
                for logical in partition.associators(
                    "Win32_LogicalDiskToPartition"
                ):
                    caption = getattr(logical, "Caption", "")
                    if caption and caption[1:2] == ":":
                        letters.append(caption[0])
        except Exception:
            logger.exception("_drive_letters failed")
        return letters

    def _map_physical_paths(self, letters: list[str]) -> dict[str, str | None]:
        """Map drive letters to ``\\\\.\\PHYSICALDRIVEn`` paths in parallel."""
        result: dict[str, str | None] = {}
        if not letters:
            return result
        with ThreadPoolExecutor(max_workers=min(len(letters), 8)) as pool:
            futures = {
                pool.submit(self._physical_drive_for_letter, letter): letter
                for letter in letters
            }
            for future in as_completed(futures):
                letter = futures[future]
                try:
                    result[letter] = future.result()
                except Exception:
                    logger.exception("_map_physical_paths failed for %s", letter)
                    result[letter] = None
        return result

    def list_removable_drives(self) -> list[dict[str, Any]]:
        self._system_disk_cache = None
        self._system_disk_resolved = False
        # B01: if the OS disk cannot be identified, exclusion is impossible —
        # fail closed and never enumerate drives at all.
        unknown = "system disk could not be identified; refusing to list drives"
        try:
            system_disks = self._system_disk_paths()
        except Exception:
            logger.exception("system-disk identification failed")
            self.last_error = unknown
            return []
        if system_disks is None:
            self.last_error = unknown
            return []
        wmi_error: Exception | None = None
        try:
            drives = self._list_with_wmi()
            if drives:
                self.last_error = None
                return drives
        except Exception as exc:
            wmi_error = exc
        try:
            drives = self._list_with_psutil()
            if drives:
                self.last_error = None
                return drives
        except Exception as exc:
            wmi_error = exc
        if wmi_error is not None:
            self.last_error = repr(wmi_error)
        else:
            self.last_error = None
        return []

    @staticmethod
    def _system_drive_letter() -> str:
        """Sanitized ``SystemDrive`` letter (single char, e.g. ``"C"``).

        B15: the environment value is never trusted verbatim — only a
        stripped ``X:`` pattern is accepted; anything else falls back to
        ``C:`` with a warning so a malformed value cannot redirect the
        OS-disk exclusion onto the wrong disk.
        """
        raw = (os.environ.get("SystemDrive") or "").strip()
        if len(raw) == 2 and raw[1] == ":" and raw[0].isalpha():
            return raw[0]
        logger.warning(
            "SystemDrive=%r is not a valid 'X:' drive; falling back to C:",
            raw,
        )
        return "C"

    def _other_system_disk_paths(self) -> set[str]:
        """B15: disks hosting *other* system-managed volumes.

        The OS-disk lookup covers the ``SystemDrive`` volume only, but
        Windows can also own volumes on other disks — the pagefile
        (registry ``PagingFiles``) and any volume flagged ``BootVolume`` /
        ``SystemVolume`` by WMI. Flashing one of those would corrupt the
        running system, so their disks join the exclusion.

        Best effort by design: a failed lookup only *narrows* the
        exclusion (the ``SystemDrive`` disk is still covered). Only the
        core identification failure returns ``None`` (B01). Result is
        cached for the process lifetime.
        """
        global _OTHER_SYSTEM_CACHE
        if _OTHER_SYSTEM_CACHE is not None:
            return set(_OTHER_SYSTEM_CACHE)
        found: set[str] = set()
        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SYSTEM\CurrentControlSet\Control\Session Manager"
                r"\Memory Management",
            ) as key:
                paging, _ = winreg.QueryValueEx(key, "PagingFiles")
            for entry in paging or []:
                spec = str(entry)
                if len(spec) >= 2 and spec[1] == ":" and spec[0].isalpha():
                    path = self._physical_drive_for_letter(spec[0].upper())
                    if path:
                        found.add(path)
        except OSError:
            # No registry value (pagefile managed automatically) is normal.
            pass
        def _query_boot_volumes() -> set[str]:
            volumes: set[str] = set()
            conn = wmi.WMI()
            for vol in conn.Win32_Volume():
                if not (
                    getattr(vol, "BootVolume", False)
                    or getattr(vol, "SystemVolume", False)
                ):
                    continue
                letter = str(getattr(vol, "DriveLetter", "") or "")
                if len(letter) >= 2 and letter[1] == ":":
                    path = self._physical_drive_for_letter(letter[0])
                    if path:
                        volumes.add(path)
            return volumes

        try:
            found.update(_run_wmi(_query_boot_volumes))
        except Exception:
            logger.debug("boot/system volume lookup failed", exc_info=True)
        _OTHER_SYSTEM_CACHE = set(found)
        return set(found)

    def _system_disk_paths(self) -> set[str] | None:
        """DeviceIDs of the disks hosting the OS drive (never flashable).

        A USB boot drive or a machine whose system disk also reports
        "removable" must never appear in the target list: flashing it would
        erase the running OS. Disks hosting other system-managed volumes
        (pagefile, boot/system volumes) are included too (B15).

        Returns ``None`` when the system disk could NOT be identified (the
        ``SystemDrive`` letter could not be mapped to a physical disk).
        Callers must treat ``None`` as a detection failure and refuse to
        list drives — never fall back to an empty exclusion set (B01).

        Result is cached per ``list_removable_drives`` call to avoid
        redundant IOCTL round-trips.
        """
        if self._system_disk_resolved:
            return self._system_disk_cache
        letter = self._system_drive_letter()
        physical = self._physical_drive_for_letter(letter)
        if physical:
            disks = {physical}
            disks.update(self._other_system_disk_paths())
            self._system_disk_cache = disks
        else:
            logger.error(
                "could not map SystemDrive letter %s to a physical disk; "
                "OS-disk exclusion unavailable",
                letter,
            )
            self._system_disk_cache = None
        self._system_disk_resolved = True
        return self._system_disk_cache

    def _list_with_wmi(self) -> list[dict[str, Any]]:
        system_disks = self._system_disk_paths()
        if system_disks is None:
            raise RuntimeError(
                "system disk could not be identified; refusing to enumerate"
            )

        def _query_drives() -> list[dict[str, Any]]:
            conn = wmi.WMI()
            result: list[dict[str, Any]] = []
            for disk in conn.Win32_DiskDrive():
                if not self._is_removable(disk):
                    continue
                device_id = getattr(disk, "DeviceID", "") or ""
                if device_id in system_disks:
                    logger.info(
                        "skipping system disk %s in drive listing", device_id
                    )
                    continue
                letters = self._drive_letters(disk)
                size = getattr(disk, "Size", None)
                size_bytes = int(size) if size else 0
                result.append(
                    {
                        "name": getattr(disk, "Caption", "") or "",
                        "letter": letters[0] if letters else "",
                        "letters": letters,
                        "size_bytes": size_bytes,
                        "size_gb": (
                            round(size_bytes / 1_000_000_000)
                            if size_bytes
                            else 0
                        ),
                        "bus_type": getattr(disk, "InterfaceType", "") or "USB",
                        "model": getattr(disk, "Model", "") or "",
                        "serial": getattr(disk, "SerialNumber", "") or "",
                        "physical_path": getattr(disk, "DeviceID", "") or "",
                    }
                )
            return result

        records = _run_wmi(_query_drives)
        for record in records:
            physical_path = str(record.get("physical_path") or "")
            if not physical_path:
                continue
            identity = self._probe_disk_identity(physical_path)
            if identity is not None:
                if identity.size_bytes > 0:
                    record["size_bytes"] = identity.size_bytes
                    record["size_gb"] = round(
                        identity.size_bytes / 1_000_000_000
                    )
                if not record.get("serial") and identity.serial:
                    record["serial"] = identity.serial
            # WMI's Win32_DiskDrive.Size is already a whole-disk size, so
            # keeping it when the handle query fails is a valid fallback.
            # (This is not a volume size like the psutil path used to use.)
        return records

    @staticmethod
    def _disk_extents_for_letter(letter: str) -> list[str] | None:
        """Every physical drive backing volume *letter*, or None if unknown.

        Unlike :meth:`_physical_drive_for_letter` this keeps all extents: a
        volume that spans several disks overlaps all of them, and a
        destructive caller must consider any overlap.  ``None`` means the
        mapping failed (never "no disks"); an empty list means the IOCTL
        succeeded but reported no extents.
        """
        import ctypes

        from core.deviceio import IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS, kernel32

        k32 = kernel32()

        class _DiskExtent(ctypes.Structure):
            _fields_ = [
                ("DiskNumber", ctypes.c_ulong),
                ("StartingOffset", ctypes.c_longlong),
                ("ExtentLength", ctypes.c_longlong),
            ]

        class _VolumeDiskExtents(ctypes.Structure):
            _fields_ = [
                ("NumberOfDiskExtents", ctypes.c_ulong),
                ("DiskExtents", _DiskExtent * _MAX_VOLUME_EXTENTS),
            ]

        handle = k32.CreateFileW(
            f"\\\\.\\{letter}:",
            0x80,  # FILE_READ_ATTRIBUTES - enough for the extents IOCTL
            0x1 | 0x2,  # FILE_SHARE_READ | FILE_SHARE_WRITE
            None,
            3,  # OPEN_EXISTING
            0,
            None,
        )
        if not handle or handle == ctypes.c_void_p(-1).value:
            return None
        try:
            extents = _VolumeDiskExtents()
            returned = ctypes.c_ulong()
            ok = k32.DeviceIoControl(
                handle,
                IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS,
                None,
                0,
                ctypes.byref(extents),
                ctypes.sizeof(extents),
                ctypes.byref(returned),
                None,
            )
            if not ok:
                return None
            count = min(
                int(extents.NumberOfDiskExtents), _MAX_VOLUME_EXTENTS
            )
            return [
                f"\\\\.\\PHYSICALDRIVE{extents.DiskExtents[index].DiskNumber}"
                for index in range(count)
            ]
        finally:
            k32.CloseHandle(handle)

    @staticmethod
    def _physical_drive_for_letter(letter: str) -> str | None:
        """Map a drive letter to its ``\\\\.\\PHYSICALDRIVEn`` path.

        Uses IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS. Returns None when the
        volume spans multiple disks or the query fails — callers must skip
        such drives (fail closed) rather than write to a volume handle.
        """
        extents = DriveDetector._disk_extents_for_letter(letter)
        if extents is None or len(extents) != 1:
            return None
        return extents[0]

    def _probe_disk_identity(
        self, physical_path: str
    ) -> DriveIdentity | None:
        """Serial and exact capacity from the physical disk handle.

        Reuses the same handle-based identity query as the writer's
        pre-flight validation, opened metadata-only so it works without
        elevation. Returns None when the disk cannot be queried or the
        handle reports a different device number than *physical_path*.
        """
        try:
            identity = disk_identity(physical_path)
        except OSError as exc:
            logger.debug(
                "disk identity query failed for %s: %s", physical_path, exc
            )
            return None
        if identity.physical_path.casefold() != physical_path.casefold():
            logger.debug(
                "disk identity mismatch for %s: handle reported %s",
                physical_path,
                identity.physical_path,
            )
            return None
        return identity

    def _list_with_psutil(self) -> list[dict[str, Any]]:
        import win32file

        system_disks = self._system_disk_paths()
        if system_disks is None:
            raise RuntimeError(
                "system disk could not be identified; refusing to enumerate"
            )

        removable: list[str] = []
        for part in psutil.disk_partitions(all=False):
            letter = self._drive_letter_from_path(part.device)
            if letter is None:
                continue
            try:
                is_removable = (
                    win32file.GetDriveType(part.device)
                    == win32file.DRIVE_REMOVABLE
                )
            except Exception:
                logger.exception("win32file.GetDriveType failed")
                is_removable = False
            if not is_removable:
                continue
            removable.append(letter)

        if not removable:
            return []

        path_map = self._map_physical_paths(removable)

        by_path: dict[str, dict[str, Any]] = {}
        skipped: set[str] = set()
        for letter in removable:
            physical = path_map.get(letter)
            if physical is None:
                logger.warning(
                    "psutil fallback: skipping %s: no physical-drive mapping",
                    letter,
                )
                continue
            # B02: same system-disk exclusion (and log line) as the WMI path —
            # a removable-volume OS boot drive must never be listed.
            if physical in system_disks:
                logger.info(
                    "skipping system disk %s in drive listing", physical
                )
                continue
            record = by_path.get(physical)
            if record is not None:
                # L15(b): one record per physical stick — union the letters
                # (first letter stays the primary) and keep the first
                # non-empty name/serial/model.
                if letter not in record["letters"]:
                    record["letters"].append(letter)
                for key, value in (
                    ("name", f"Drive {letter}:"),
                    ("serial", ""),
                    ("model", f"USB Drive {letter}:"),
                ):
                    if not record[key] and value:
                        record[key] = value
                continue
            if physical in skipped:
                continue
            # L15: the volume size under-reports multi-partition sticks and
            # the old fallback published it silently. Use the physical-handle
            # identity query for serial + exact capacity; if it fails, fail
            # closed (skip the drive) instead of substituting a volume size.
            identity = self._probe_disk_identity(physical)
            if identity is None or identity.size_bytes <= 0:
                skipped.add(physical)
                logger.warning(
                    "psutil fallback: skipping %s: exact disk identity/"
                    "capacity unavailable for %s",
                    letter,
                    physical,
                )
                continue
            size_bytes = identity.size_bytes
            by_path[physical] = {
                "name": f"Drive {letter}:",
                "letter": letter,
                "size_bytes": size_bytes,
                "size_gb": round(size_bytes / 1_000_000_000),
                "bus_type": "USB",
                "model": f"USB Drive {letter}:",
                "serial": identity.serial,
                "letters": [letter],
                "physical_path": physical,
            }
        return list(by_path.values())

    @staticmethod
    def _drive_letter_from_path(path: str) -> str | None:
        if len(path) >= 2 and path[1] == ":":
            return path[0]
        return None


class DiskRelation(Enum):
    """Where a source image lives relative to a target physical drive."""

    SAME_DISK = "same_disk"
    DIFFERENT_DISK = "different_disk"
    UNKNOWN = "unknown"


def _source_drive_letter(path: str) -> tuple[str | None, DiskRelation | None]:
    """Classify *path*'s volume.

    Returns ``(letter, None)`` when a local drive letter was identified,
    ``(None, DIFFERENT_DISK)`` for a clearly non-local path (UNC, or a
    ``\\\\?\\UNC\\`` extended path), and ``(None, UNKNOWN)`` when the volume
    cannot be classified safely.
    """
    text = str(path or "")
    if text.startswith("\\\\?\\"):
        stripped = text[4:]
        if stripped.upper().startswith("UNC\\"):
            return None, DiskRelation.DIFFERENT_DISK
        if len(stripped) >= 2 and stripped[1] == ":" and stripped[0].isalpha():
            return stripped[0].upper(), None
        # \\?\Volume{...} and other extended forms: local but unmappable.
        return None, DiskRelation.UNKNOWN
    try:
        drive = os.path.splitdrive(os.path.abspath(text))[0]
    except (OSError, ValueError):
        return None, DiskRelation.UNKNOWN
    if len(drive) >= 2 and drive[1] == ":" and drive[0].isalpha():
        return drive[0].upper(), None
    if drive.startswith("\\\\"):
        # UNC path - genuinely non-local.
        return None, DiskRelation.DIFFERENT_DISK
    return None, DiskRelation.UNKNOWN


def _drive_is_remote(letter: str) -> bool | None:
    """True for a network-mapped drive, False for a local one, None unknown."""
    try:
        import win32file

        kind = win32file.GetDriveType(f"{letter}:\\")
    except Exception:
        return None
    if kind == win32file.DRIVE_REMOTE:
        return True
    if kind in (
        win32file.DRIVE_FIXED,
        win32file.DRIVE_REMOVABLE,
        win32file.DRIVE_RAMDISK,
    ):
        return False
    return None


def _disk_stack_is_virtual_or_spaces(extents: list[str]) -> bool | None:
    """Whether source extents are backed by virtual or Storage Spaces disks.

    ``True`` means the backing stack is virtual and cannot be safely mapped
    to host physical disks. ``False`` means the extents were proven ordinary
    physical disks. ``None`` means the WMI mapping could not be completed.
    """
    if not extents:
        return None

    def _query() -> bool | None:
        conn = wmi.WMI()
        disks = conn.Win32_DiskDrive()
        wanted = {extent.casefold() for extent in extents}
        matched = False
        for disk in disks:
            device_id = str(getattr(disk, "DeviceID", "") or "")
            if device_id.casefold() not in wanted:
                continue
            matched = True
            bus_type = getattr(disk, "BusType", None)
            if isinstance(bus_type, (int, str)):
                try:
                    bus_number = int(bus_type)
                except (TypeError, ValueError):
                    bus_number = -1
                if bus_number in (15, 17, 22):
                    return True
            text = " ".join(
                str(getattr(disk, field, "") or "")
                for field in ("Model", "Caption", "PNPDeviceID", "InterfaceType")
            ).casefold()
            if any(
                marker in text
                for marker in (
                    "virtual",
                    "storage spaces",
                    "microsoft storage",
                    "vhd",
                )
            ):
                return True
        return False if matched else None

    try:
        return _run_wmi(_query)
    except Exception:
        logger.exception("failed to identify virtual or Storage Spaces backing")
        return None


def disk_relation(image_path: str, target_path: str) -> DiskRelation:
    """Where *image_path* lives relative to the target physical drive.

    ``SAME_DISK`` means a destructive write must be refused. ``UNKNOWN``
    means the source is local but its disk could not be established -
    destructive callers must be conservative, because "could not check" is
    not "different". A UNC path or a mapped network drive is
    ``DIFFERENT_DISK``: it cannot be on the local target, and refusing it
    would block every network-hosted image. A target that is not a
    physical-drive path is also ``DIFFERENT_DISK`` (no raw-disk erase can
    reach the source's disk).
    """
    if not image_path or not target_path:
        return DiskRelation.UNKNOWN
    target = str(target_path).strip()
    if not target.upper().startswith("\\\\.\\PHYSICALDRIVE"):
        return DiskRelation.DIFFERENT_DISK
    letter, verdict = _source_drive_letter(image_path)
    if verdict is not None:
        return verdict
    assert letter is not None
    if _drive_is_remote(letter) is True:
        return DiskRelation.DIFFERENT_DISK
    try:
        extents = DriveDetector._disk_extents_for_letter(letter)
    except Exception:
        return DiskRelation.UNKNOWN
    if extents is None:
        return DiskRelation.UNKNOWN
    try:
        virtual_backing = _disk_stack_is_virtual_or_spaces(extents)
    except Exception:
        return DiskRelation.UNKNOWN
    if virtual_backing is not False:
        return DiskRelation.UNKNOWN
    target_key = target.casefold()
    if any(extent.casefold() == target_key for extent in extents):
        return DiskRelation.SAME_DISK
    return DiskRelation.DIFFERENT_DISK
