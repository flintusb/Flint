import logging
import os
import shutil
import threading
import winreg
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

import psutil
import pythoncom
import wmi
from PyQt6.QtCore import QThread, pyqtSignal

logger = logging.getLogger("flint")

# B15: pagefile/boot-volume configuration does not change while the app
# runs, so the extra system-disk lookups are resolved once per process.
_OTHER_SYSTEM_CACHE: set[str] | None = None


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
        try:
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
                        found.add(path)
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
                    "size_gb": round(size_bytes / 1_000_000_000) if size_bytes else 0,
                    "bus_type": getattr(disk, "InterfaceType", "") or "USB",
                    "model": getattr(disk, "Model", "") or "",
                    "serial": getattr(disk, "SerialNumber", "") or "",
                    "physical_path": getattr(disk, "DeviceID", "") or "",
                }
            )
        return result

    @staticmethod
    def _physical_drive_for_letter(letter: str) -> str | None:
        """Map a drive letter to its ``\\\\.\\PHYSICALDRIVEn`` path.

        Uses IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS. Returns None when the
        volume spans multiple disks or the query fails — callers must skip
        such drives (fail closed) rather than write to a volume handle.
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
                ("DiskExtents", _DiskExtent * 1),
            ]

        handle = k32.CreateFileW(
            f"\\\\.\\{letter}:",
            0x80,  # FILE_READ_ATTRIBUTES — this IOCTL needs no read access;
            # GENERIC_READ is denied unelevated and would break OS-disk
            # identification for every non-admin run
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
            if ok and extents.NumberOfDiskExtents == 1:
                return f"\\\\.\\PHYSICALDRIVE{extents.DiskExtents[0].DiskNumber}"
            return None
        finally:
            k32.CloseHandle(handle)

    def _disk_size_bytes(self, physical_path: str, volume_total: int) -> int:
        """Exact disk size in bytes, falling back to the volume size.

        L15: the psutil path only knows a *volume* size, which under-reports
        multi-partition sticks; query the whole disk with
        IOCTL_DISK_GET_LENGTH_INFO (read-only open) so both enumeration
        paths publish the same disk size.  Only an OSError from the
        IOCTL falls back to ``shutil.disk_usage(...).total``.
        """
        from core.deviceio import drive_size, kernel32, open_drive

        handle: Any = None
        try:
            handle = open_drive(physical_path, write=False)
            return drive_size(handle)
        except OSError:
            logger.warning(
                "exact disk size unavailable for %s; using volume size",
                physical_path,
            )
            return volume_total
        finally:
            if handle is not None:
                kernel32().CloseHandle(handle)

    def _list_with_psutil(self) -> list[dict[str, Any]]:
        import win32file

        system_disks = self._system_disk_paths()
        if system_disks is None:
            raise RuntimeError(
                "system disk could not be identified; refusing to enumerate"
            )

        removable: list[tuple[str, str, int]] = []  # (letter, mountpoint, volume size)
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
            try:
                size_bytes = shutil.disk_usage(part.mountpoint).total
            except Exception:
                logger.exception("shutil.disk_usage failed for %s", part.mountpoint)
                size_bytes = 0
            removable.append((letter, part.mountpoint, size_bytes))

        if not removable:
            return []

        letters = [letter for letter, _, _ in removable]
        path_map = self._map_physical_paths(letters)

        by_path: dict[str, dict[str, Any]] = {}
        for letter, _mountpoint, volume_size in removable:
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
            size_bytes = self._disk_size_bytes(physical, volume_size)
            by_path[physical] = {
                "name": f"Drive {letter}:",
                "letter": letter,
                "size_bytes": size_bytes,
                "size_gb": round(size_bytes / 1_000_000_000) if size_bytes else 0,
                "bus_type": "USB",
                "model": f"USB Drive {letter}:",
                "serial": "",
                "letters": [letter],
                "physical_path": physical,
            }
        return list(by_path.values())

    @staticmethod
    def _drive_letter_from_path(path: str) -> str | None:
        if len(path) >= 2 and path[1] == ":":
            return path[0]
        return None


def physical_drive_for_path(path: str) -> str | None:
    """Physical drive holding the volume that contains *path*, or None.

    Only local drive-letter paths can be resolved; UNC/network paths and
    unmappable volumes return None (callers must treat that as "unknown",
    never as "safe"). Uses the same fail-closed extent mapping as the drive
    list: a volume spanning several disks is not attributed to one of them.
    """
    try:
        drive = os.path.splitdrive(os.path.abspath(path))[0]
    except (OSError, ValueError):
        return None
    if len(drive) < 2 or drive[1] != ":" or not drive[0].isalpha():
        return None
    return DriveDetector._physical_drive_for_letter(drive[0].upper())


def image_on_target_disk(image_path: str, target_path: str) -> bool:
    """True when *image_path* lives on the physical drive *target_path*.

    A destructive write must never erase the image it is about to read.
    Unknown source locations return False: refusing every write whose
    source is on a network share would be worse than the hazard it avoids
    (the write itself is still guarded by locks and identity checks).
    """
    if not image_path or not target_path:
        return False
    source_disk = physical_drive_for_path(image_path)
    return bool(
        source_disk
        and source_disk.casefold() == str(target_path).casefold()
    )
