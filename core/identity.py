"""Drive identity verification for destructive raw-device operations.

A physical drive path such as ``\\\\.\\PHYSICALDRIVE3`` names a *slot*, not
a device: unplug one stick and plug another in and the same path can point
at different hardware.  The confirmed target is therefore carried as a
:class:`DriveIdentity` and checked twice:

1. :func:`matches_drive` compares it with a freshly enumerated drive
   record before an operation is queued (the existing drive-list recheck).
2. :func:`validate_handle` queries the *opened handle itself* for its
   device number, capacity and serial immediately before I/O starts.  A
   handle pins the device object it was opened on, so this closes the
   window between "the drive was resolved by path" and "bytes are written".

Regular files (test fixtures, backup images) are not physical drives and
are deliberately left alone: the checks only apply to
``\\\\.\\PHYSICALDRIVEn`` targets.
"""

from __future__ import annotations

import ctypes
import logging
import re
from dataclasses import dataclass
from typing import Any

from core.deviceio import (
    FILE_SHARE_READ,
    FILE_SHARE_WRITE,
    OPEN_EXISTING,
    drive_size,
    kernel32,
)

logger = logging.getLogger("flint")

IOCTL_STORAGE_GET_DEVICE_NUMBER = 0x2D1080
IOCTL_STORAGE_QUERY_PROPERTY = 0x2D1400
IOCTL_DISK_GET_DRIVE_GEOMETRY_EX = 0x000700A0
FILE_READ_ATTRIBUTES = 0x80
_STORAGE_DEVICE_PROPERTY = 0
_PROPERTY_STANDARD_QUERY = 0
_DESCRIPTOR_BUFFER = 1024
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

_PHYSICAL_DRIVE_RE = re.compile(
    r"^\\\\\.\\PHYSICALDRIVE(\d+)$", re.IGNORECASE
)


class _StorageDeviceNumber(ctypes.Structure):
    _fields_ = [
        ("DeviceType", ctypes.c_ulong),
        ("DeviceNumber", ctypes.c_ulong),
        ("PartitionNumber", ctypes.c_ulong),
    ]


class _StoragePropertyQuery(ctypes.Structure):
    _fields_ = [
        ("PropertyId", ctypes.c_ulong),
        ("QueryType", ctypes.c_ulong),
        ("AdditionalParameters", ctypes.c_ubyte * 1),
    ]


class _StorageDeviceDescriptor(ctypes.Structure):
    _fields_ = [
        ("Version", ctypes.c_ulong),
        ("Size", ctypes.c_ulong),
        ("DeviceType", ctypes.c_ubyte),
        ("DeviceTypeModifier", ctypes.c_ubyte),
        ("RemovableMedia", ctypes.c_ubyte),
        ("CommandQueueing", ctypes.c_ubyte),
        ("VendorIdOffset", ctypes.c_ulong),
        ("ProductIdOffset", ctypes.c_ulong),
        ("ProductRevisionOffset", ctypes.c_ulong),
        ("SerialNumberOffset", ctypes.c_ulong),
        ("BusType", ctypes.c_ulong),
        ("RawPropertiesLength", ctypes.c_ulong),
        ("RawDeviceProperties", ctypes.c_ubyte * 1),
    ]


class _DiskGeometry(ctypes.Structure):
    _fields_ = [
        ("Cylinders", ctypes.c_longlong),
        ("MediaType", ctypes.c_ulong),
        ("TracksPerCylinder", ctypes.c_ulong),
        ("SectorsPerTrack", ctypes.c_ulong),
        ("BytesPerSector", ctypes.c_ulong),
    ]


class _DiskGeometryEx(ctypes.Structure):
    _fields_ = [
        ("Geometry", _DiskGeometry),
        ("DiskSize", ctypes.c_longlong),
    ]


class DriveIdentityError(OSError):
    """The target could not be confirmed as the drive the user selected."""


def normalize_serial(serial: Any) -> str:
    """Case-fold and strip the padding the drivers put around serials."""
    text = str(serial or "").strip().strip("\x00").strip()
    return text.casefold()


def physical_drive_number(path: str) -> int | None:
    """Disk number encoded in a ``\\\\.\\PHYSICALDRIVEn`` path, or None."""
    match = _PHYSICAL_DRIVE_RE.match(str(path or ""))
    return int(match.group(1)) if match else None


@dataclass(frozen=True)
class DriveIdentity:
    """What the user confirmed: a slot, a serial, a capacity and metadata."""

    physical_path: str
    serial: str = ""
    size_bytes: int = 0
    letters: tuple[str, ...] = ()
    model: str = ""

    @classmethod
    def from_drive(cls, drive: dict[str, Any] | None) -> DriveIdentity | None:
        """Build from a detector record; None when there is no record."""
        if not drive:
            return None
        letters = drive.get("letters") or (
            [drive["letter"]] if drive.get("letter") else []
        )
        size = drive.get("size_bytes")
        try:
            size_bytes = int(size) if size else 0
        except (TypeError, ValueError):
            size_bytes = 0
        return cls(
            physical_path=str(drive.get("physical_path") or ""),
            serial=str(drive.get("serial") or ""),
            size_bytes=size_bytes,
            letters=tuple(str(letter) for letter in letters),
            model=str(drive.get("model") or drive.get("name") or ""),
        )

    @property
    def is_physical_drive(self) -> bool:
        return physical_drive_number(self.physical_path) is not None

    def describe(self) -> str:
        name = self.model or "drive"
        size = (
            f"{self.size_bytes / 1_000_000_000:.1f} GB"
            if self.size_bytes
            else "capacity unknown"
        )
        serial = self.serial or "no serial"
        return f"{name} ({self.physical_path}, {size}, serial {serial})"


def matches_drive(
    expected: DriveIdentity,
    current: dict[str, Any],
) -> str | None:
    """Compare a confirmed identity with a fresh detector record.

    Returns ``None`` when the record still describes the same device, or an
    actionable problem string.  An empty serial is never treated as a
    match: when the confirmed identity had one, the fresh record must too.
    """
    current_path = str(current.get("physical_path") or "")
    if current_path.casefold() != expected.physical_path.casefold():
        return (
            f"expected {expected.physical_path}, found "
            f"{current_path or 'nothing'}"
        )
    current_identity = DriveIdentity.from_drive(current)
    if current_identity is None:  # pragma: no cover - current is non-empty
        return "drive record disappeared"
    if expected.serial:
        if not current_identity.serial:
            return (
                "the drive's serial number is no longer readable; it "
                "cannot be confirmed as the selected device"
            )
        if normalize_serial(expected.serial) != normalize_serial(
            current_identity.serial
        ):
            return (
                f"serial changed ({expected.serial} -> "
                f"{current_identity.serial})"
            )
    if expected.size_bytes and current_identity.size_bytes:
        if expected.size_bytes != current_identity.size_bytes:
            return (
                f"capacity changed ({expected.size_bytes:,} -> "
                f"{current_identity.size_bytes:,} bytes)"
            )
    elif expected.size_bytes and not current_identity.size_bytes:
        return "the drive's capacity is no longer readable"
    return None


def _handle_query(handle: Any) -> tuple[int | None, str, int]:
    """Return ``(device_number, serial, capacity)`` for an open handle.

    ``device_number`` is None when the handle is not a disk device (a
    regular file, for example), which is the signal that identity checks
    do not apply.
    """
    k32 = kernel32()
    number = _StorageDeviceNumber()
    returned = ctypes.c_ulong()
    ok = k32.DeviceIoControl(
        handle,
        IOCTL_STORAGE_GET_DEVICE_NUMBER,
        None,
        0,
        ctypes.byref(number),
        ctypes.sizeof(number),
        ctypes.byref(returned),
        None,
    )
    if not ok:
        return None, "", 0

    serial = ""
    query = _StoragePropertyQuery()
    query.PropertyId = _STORAGE_DEVICE_PROPERTY
    query.QueryType = _PROPERTY_STANDARD_QUERY
    buffer = ctypes.create_string_buffer(_DESCRIPTOR_BUFFER)
    ok = k32.DeviceIoControl(
        handle,
        IOCTL_STORAGE_QUERY_PROPERTY,
        ctypes.byref(query),
        ctypes.sizeof(query),
        buffer,
        _DESCRIPTOR_BUFFER,
        ctypes.byref(returned),
        None,
    )
    if ok and returned.value >= 28:
        descriptor = ctypes.cast(
            buffer, ctypes.POINTER(_StorageDeviceDescriptor)
        ).contents
        offset = int(descriptor.SerialNumberOffset)
        if 0 < offset < returned.value:
            raw = buffer.raw[offset:returned.value]
            serial = raw.split(b"\x00", 1)[0].decode(
                "ascii", errors="replace"
            ).strip()

    try:
        capacity = drive_size(handle)
    except OSError:
        capacity = _geometry_capacity(handle)
    return int(number.DeviceNumber), serial, capacity


def _geometry_capacity(handle: Any) -> int:
    """Disk capacity via IOCTL_DISK_GET_DRIVE_GEOMETRY_EX, or 0.

    ``IOCTL_DISK_GET_LENGTH_INFO`` needs read access and fails on a
    metadata-only handle (``FILE_READ_ATTRIBUTES``), but the geometry
    query works there, so drive detection can read the exact disk capacity
    without elevation.
    """
    geometry = _DiskGeometryEx()
    returned = ctypes.c_ulong()
    ok = kernel32().DeviceIoControl(
        handle,
        IOCTL_DISK_GET_DRIVE_GEOMETRY_EX,
        None,
        0,
        ctypes.byref(geometry),
        ctypes.sizeof(geometry),
        ctypes.byref(returned),
        None,
    )
    if ok and geometry.DiskSize > 0:
        return int(geometry.DiskSize)
    return 0


def handle_identity(handle: Any) -> DriveIdentity | None:
    """Identity reported by an open handle, or None for a non-disk handle."""
    number, serial, capacity = _handle_query(handle)
    if number is None:
        return None
    return DriveIdentity(
        physical_path=f"\\\\.\\PHYSICALDRIVE{number}",
        serial=serial,
        size_bytes=capacity,
    )


def disk_identity(path: str) -> DriveIdentity:
    """Query device number, serial and capacity for a physical-drive path.

    Opens *path* with metadata-only access (``FILE_READ_ATTRIBUTES``) and
    shared read/write, so the query works without elevation and never locks
    or modifies the media.  Raises :class:`OSError` when the device cannot
    be opened or does not report a disk device number.
    """
    k32 = kernel32()
    handle = k32.CreateFileW(
        path,
        FILE_READ_ATTRIBUTES,
        FILE_SHARE_READ | FILE_SHARE_WRITE,
        None,
        OPEN_EXISTING,
        0,
        None,
    )
    if not handle or handle == _INVALID_HANDLE_VALUE:
        error = k32.GetLastError()
        raise OSError(
            f"could not open {path} for identity query (error {error})"
        )
    try:
        identity = handle_identity(handle)
    finally:
        k32.CloseHandle(handle)
    if identity is None:
        raise OSError(f"{path} did not report a disk device number")
    return identity


def validate_handle(
    handle: Any,
    expected: DriveIdentity | None,
    *,
    operation: str = "write",
) -> None:
    """Refuse when *handle* is not the confirmed drive.

    Called with the raw handle already open and immediately before any
    bytes are written.  ``expected is None`` (a library caller that did not
    pass an identity) or a non-physical expected path skips the check; the
    application always passes the confirmed identity for real drives.

    Raises :class:`DriveIdentityError` with an actionable message.
    """
    if expected is None or not expected.is_physical_drive:
        return
    actual = handle_identity(handle)
    if actual is None:
        raise DriveIdentityError(
            f"refusing to {operation}: could not confirm the identity of "
            f"{expected.physical_path}. Re-plug the drive, refresh the drive "
            "list and select it again."
        )
    problems: list[str] = []
    expected_number = physical_drive_number(expected.physical_path)
    actual_number = physical_drive_number(actual.physical_path)
    if expected_number != actual_number:
        problems.append(
            f"device path changed ({expected.physical_path} -> "
            f"{actual.physical_path})"
        )
    if expected.size_bytes <= 0:
        problems.append("the selected drive has no recorded capacity")
    elif actual.size_bytes <= 0:
        problems.append("the drive's capacity could not be read")
    elif expected.size_bytes != actual.size_bytes:
        problems.append(
            f"capacity changed ({expected.size_bytes:,} -> "
            f"{actual.size_bytes:,} bytes)"
        )
    expected_serial = normalize_serial(expected.serial)
    actual_serial = normalize_serial(actual.serial)
    if not expected_serial:
        # Serial-less hardware: path + capacity is the strongest identity
        # available.  This is a documented limit, not an implicit bypass.
        if actual_serial:
            logger.info(
                "target %s reports serial %r although the selected record "
                "had none; continuing on path + capacity",
                expected.physical_path,
                actual.serial,
            )
    elif not actual_serial:
        problems.append(
            "the drive no longer reports its serial number"
        )
    elif expected_serial != actual_serial:
        problems.append(
            f"serial changed ({expected.serial} -> {actual.serial})"
        )
    if problems:
        raise DriveIdentityError(
            f"refusing to {operation}: the selected drive is not the one "
            f"connected now ({'; '.join(problems)}). Unplug and re-plug the "
            "intended drive, refresh the drive list and select it again."
        )
