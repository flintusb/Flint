"""Shared drive helpers and destructive-write pre-flight checks.

The CLI and the GUI used to carry near-identical copies of these checks.
Keeping the policy here means a capacity, FAT32 or source-on-target guard
can never diverge between the two front ends.  Messages stay in each
front end's own wording (``style="cli"`` or ``style="gui"``) so existing
scripts and dialog copy do not change.
"""

from __future__ import annotations

import logging
import os
from typing import Any

logger = logging.getLogger("flint")


def drive_capacity(drive: dict[str, Any]) -> int:
    """Exact drive capacity in bytes.

    Prefers the detector's raw ``size_bytes`` (no rounding); falls back to
    the rounded ``size_gb * 1e9`` for drive records that predate it.
    """
    size = drive.get("size_bytes")
    if isinstance(size, (int, float)) and size > 0:
        return int(size)
    return int((drive.get("size_gb") or 0) * 1_000_000_000)


def serial_of(drive: dict[str, Any]) -> str:
    """Human-readable drive identifier (serial, then model/name)."""
    return str(drive.get("serial") or drive.get("name") or "")


def serial_tail(drive: dict[str, Any], length: int = 4) -> str | None:
    """Last *length* characters of the serial, or the serial itself."""
    serial = str(drive.get("serial") or "").strip()
    if len(serial) >= length:
        return serial[-length:]
    return serial or None


def drive_letters(drive: dict[str, Any]) -> list[str]:
    """Drive letters from a record, tolerating legacy ``letter`` key."""
    letters = drive.get("letters") or (
        [drive["letter"]] if drive.get("letter") else []
    )
    return [str(letter) for letter in letters]


def display_letters(drive: dict[str, Any], separator: str = ",") -> str:
    """Format drive letters as ``E:,F:`` (or ``E:, F:``), ``-`` if none."""
    letters = []
    for letter in drive_letters(drive):
        value = letter.rstrip("\\")
        if len(value) == 1 and value.isalpha():
            value += ":"
        letters.append(value)
    return separator.join(letters) or "-"


def payload_capacity_problem(
    payload: str, drive: dict[str, Any]
) -> str | None:
    """Refuse a payload that cannot fit, using its extracted size."""
    from core.deviceio import sector_aligned

    try:
        size = os.path.getsize(payload)
    except OSError as exc:
        return f"could not read {os.path.basename(payload)}: {exc}"
    capacity = drive_capacity(drive)
    # Raw writes pad the last chunk to a whole sector, so the drive must
    # hold the padded length, not just the bare image.
    required = sector_aligned(size)
    if required > capacity:
        padding = (
            f", {required:,} bytes with final sector padding"
            if required != size
            else ""
        )
        return (
            f"image is larger than target {serial_of(drive)} "
            f"({size:,} bytes{padding} vs {capacity:,} bytes)"
        )
    return None


def fat32_preflight(
    image: str,
    filesystem: str,
    write_mode: str,
    *,
    style: str = "cli",
) -> str | None:
    """Fail before formatting when FAT32 cannot hold the payload.

    Returns an error message, or ``None`` when the write may proceed.  A
    pure-UDF image has no readable ISO9660 tree, so its largest file size
    is unknown; in that case fail closed rather than partition the drive
    and discover the >4 GiB file halfway through the copy.
    """
    if (filesystem or "").strip().lower() != "fat32":
        return None
    from core.diskpart import resolve_write_mode
    from core.iso import largest_iso_file_size

    try:
        effective = resolve_write_mode(write_mode, image)
    except Exception:
        logger.debug(
            "could not resolve write mode for FAT32 preflight",
            exc_info=True,
        )
        if style != "gui":
            return None
        # Preserve the GUI's existing fail-closed behaviour: if the mode
        # cannot be resolved, still inspect the image rather than skipping
        # the FAT32 guard.
        effective = str(write_mode)
    if effective == "dd":
        return None
    largest = largest_iso_file_size(image)
    if largest is None:
        if style == "gui":
            return (
                "Could not inspect the image's file sizes \u2014 a FAT32 "
                "copy cannot be proven safe. Pick NTFS or exFAT in Expert "
                "mode, or write raw (DD)."
            )
        return (
            "could not inspect the image's file sizes (no readable "
            "ISO9660 tree), so a FAT32 copy cannot be proven safe. "
            "Pick NTFS or exFAT in --filesystem, or write raw (DD)."
        )
    if largest > 0xFFFFFFFF:
        if style == "gui":
            return (
                "The image contains a file over 4 GiB \u2014 FAT32 "
                "cannot store it. Pick NTFS or exFAT in Expert mode, "
                "or write raw (DD)."
            )
        return (
            "the image contains a file over 4 GiB \u2014 FAT32 cannot store "
            "it. Pick NTFS or exFAT in --filesystem, or write raw (DD)."
        )
    return None


def source_on_target_error(
    image: str,
    drive: dict[str, Any],
    *,
    style: str = "cli",
) -> str | None:
    """Why *image* may not be written to *drive*, or None when it is safe.

    Same policy as the writer and GUI: a proven same-disk source is
    refused, and so is a local source whose disk cannot be determined
    ("could not check" is not "different"); network sources are allowed.
    """
    from core.drives import DiskRelation, disk_relation

    relation = disk_relation(image, str(drive.get("physical_path") or ""))
    if relation is DiskRelation.SAME_DISK:
        if style == "gui":
            return (
                "The image is stored on the target drive \u2014 copy it "
                "elsewhere first: the drive is about to be erased."
            )
        return (
            "the image is stored on the target drive \u2014 copy it "
            "elsewhere first (the drive is about to be erased)"
        )
    if relation is DiskRelation.UNKNOWN:
        if style == "gui":
            return (
                "Could not determine which drive holds the image \u2014 "
                "refusing to erase the target. Move the image to a local "
                "drive or a network share and retry."
            )
        return (
            "could not determine which drive holds the image \u2014 refusing "
            "to erase the target; move it to a local drive or a network "
            "share and retry"
        )
    return None
