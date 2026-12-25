"""Fleet flashing: write the queued images to every drive that is plugged in.

A fleet session is never persisted: arming is an explicit, per-run action
that survives only while the app is open and expires after an hour without
any activity, so an unattended machine cannot silently keep flashing
drives forever.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

IDLE_EXPIRY_SECONDS = 60 * 60
BYTES_PER_GB = 1_000_000_000
# A record older than this no longer suppresses a drive: fleet mode is for
# a working session, and a stick flashed months ago is legitimately back in
# the rotation (plenty of time for its contents to have been wiped or for
# the image to have been rebuilt).
SKIP_FLASHED_WINDOW_DAYS = 90


@dataclass
class FleetSession:
    """One armed session: the images to write and what has been done."""

    images: list[str]
    arm_ts: float = field(default_factory=time.monotonic)
    last_activity: float = field(default_factory=time.monotonic)
    done_serials: set[str] = field(default_factory=set)
    done_count: int = 0
    failed_count: int = 0

    def image_sizes(self) -> dict[str, int]:
        """Best-known payload size for every queued image.

        A compressed image must be measured by its extracted payload, not
        its archive size, or a stick can be selected that cannot hold the
        write.  Formats with no usable size hint fall back to the archive
        size here; every destructive caller re-checks the extracted file
        before it starts writing.
        """
        from core.decompress import payload_size

        sizes: dict[str, int] = {}
        for path in self.images:
            if not os.path.isfile(path):
                continue
            size = payload_size(path)
            if size is None:
                try:
                    size = os.path.getsize(path)
                except OSError:
                    continue
            sizes[path] = size
        return sizes

    def fits_on_drive(self, image: str, drive: dict[str, Any]) -> bool:
        """The drive's reported capacity must hold the whole image.

        Uses raw ``size_bytes`` when available (no rounding error);
        falls back to ``size_gb * 1e9`` for older drive records.
        """
        size = self.image_sizes().get(image)
        if size is None:
            return False
        # Prefer raw byte count (no rounding).
        capacity = drive.get("size_bytes")
        if isinstance(capacity, (int, float)) and capacity > 0:
            return size <= capacity
        # Fallback to rounded gigabytes.
        capacity_gb = drive.get("size_gb")
        if not isinstance(capacity_gb, (int, float)):
            return False
        return size <= capacity_gb * BYTES_PER_GB

    def mark_flashed(self, drive: dict[str, Any]) -> None:
        fp = drive_fingerprint(drive)
        if fp is not None:
            self.done_serials.add(fp)
        self.done_count += 1
        self.last_activity = time.monotonic()

    def mark_failed(self) -> None:
        self.failed_count += 1
        self.last_activity = time.monotonic()

    def expired(self, now: float | None = None) -> bool:
        """Idle expiry: armed but nothing happened for an hour."""
        return (now if now is not None else time.monotonic()) - self.last_activity > IDLE_EXPIRY_SECONDS


def drive_fingerprint(drive: dict[str, Any]) -> str | None:
    """Stable per-stick identity for a session.

    The serial is preferred; physical paths are stable enough for a
    session when the stick reports no serial at all.
    """
    serial = drive.get("serial")
    if serial:
        return str(serial)
    path = drive.get("physical_path")
    return str(path) if path else None


def was_recently_flashed(
    drive: dict[str, Any],
    image_path: str,
    *,
    window_hours: int | None = None,
) -> bool:
    """Check if this stick was successfully flashed with this image lately.

    Identity comes from ``drive_fingerprint``: the serial when the stick
    reports one, and the physical device path when it does not (matching
    the ``physical_path`` recorded for the same stick).  A record only
    counts inside ``SKIP_FLASHED_WINDOW_DAYS``.
    """
    from core.history import load_history

    fp = drive_fingerprint(drive)
    if not fp:
        return False

    serial = str(drive.get("serial") or "")
    path = str(drive.get("physical_path") or "")

    if window_hours is None:
        window_hours = SKIP_FLASHED_WINDOW_DAYS * 24

    normalized_image_path = os.path.normcase(os.path.abspath(image_path))
    cutoff = datetime.now().astimezone() - timedelta(hours=window_hours)

    try:
        for entry in load_history():
            if not entry.get("success"):
                continue
            entry_image_path = entry.get("iso_path")
            if not entry_image_path or os.path.normcase(
                os.path.abspath(str(entry_image_path))
            ) != normalized_image_path:
                continue
            if serial:
                if (entry.get("drive_serial") or "") != serial:
                    continue
            else:
                # Serial-less stick: match the recorded device path, the
                # same fallback drive_fingerprint uses.  Records without
                # a path (older entries) simply do not match.
                entry_path = str(
                    entry.get("physical_path") or entry.get("drive_path") or ""
                )
                if not path or not entry_path:
                    continue
                if entry_path.casefold() != path.casefold():
                    continue
            ts_str = entry.get("timestamp", "")
            if not ts_str:
                continue
            try:
                ts = datetime.fromisoformat(ts_str)
            except (ValueError, TypeError):
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=cutoff.tzinfo)
            if ts >= cutoff:
                return True
    except (TypeError, ValueError, KeyError, OSError):
        pass

    return False


def pick_candidate(
    drives: list[dict[str, Any]],
    session: FleetSession,
    now: float | None = None,
    skip_flashed: bool = False,
) -> dict[str, Any] | None:
    """First drive that has not been flashed yet and fits every image."""
    if session.expired(now):
        return None
    sizes = session.image_sizes()
    if not sizes or len(sizes) != len(session.images):
        return None
    for drive in drives:
        fp = drive_fingerprint(drive)
        if fp is not None and fp in session.done_serials:
            continue
        if all(
            session.fits_on_drive(image, drive) for image in session.images
        ):
            if skip_flashed and any(
                was_recently_flashed(drive, image)
                for image in session.images
            ):
                continue
            return drive
    return None