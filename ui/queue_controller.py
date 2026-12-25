"""Queue and fleet run state owned by one main window."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from PyQt6.QtCore import QObject


@dataclass(frozen=True)
class QueueAdvance:
    """Result of advancing the current queue item after a write."""

    index: int
    succeeded: bool
    next_index: int
    total: int
    successes: int
    finished: bool


@dataclass(frozen=True)
class FleetAdvance:
    """Snapshot of fleet state after a per-image completion."""

    session: Any
    drive: dict[str, Any] | None
    image_index: int
    image_count: int


class QueueController(QObject):
    """Owns queue/fleet state and all queue preflight worker references."""

    _WORKER_FIELDS = ("probe_worker", "hash_worker", "sidecar_worker")

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        retire: Callable[[Any], None],
    ) -> None:
        super().__init__(parent)
        self._retire = retire
        self.items: list[str] = []
        self.index = 0
        self.active = False
        self.successes = 0
        self.last_succeeded = False
        self.fleet: Any | None = None
        self.fleet_busy = False
        self.fleet_image_index = 0
        self.fleet_drive: dict[str, Any] | None = None
        self.sidecar_worker: Any | None = None
        self.sidecar_index = 0
        self.sidecar_image = ""
        self.sidecar_drive: dict[str, Any] | None = None
        self.hash_worker: Any | None = None
        self.hash_index = 0
        self.hash_image = ""
        self.hash_drive: dict[str, Any] | None = None
        self.hash_stamp: tuple[int, int, int, int] | None = None
        self.probe_worker: Any | None = None
        self.probe_index = 0
        self.probe_image = ""
        self.probe_drive: dict[str, Any] | None = None
        self.flags: tuple[bool, bool, bool] | None = None
        self.flags_image = ""

    def begin(self, images: list[str]) -> None:
        """Start a new queue sequence."""
        self.items = list(images)
        self.index = 0
        self.successes = 0
        self.last_succeeded = False
        self.active = True

    def stop(self) -> None:
        """Stop queue progression without changing its displayed items."""
        self.active = False

    def advance(self) -> QueueAdvance | None:
        """Record the current write result and advance or finish the queue."""
        if not self.active:
            return None
        index = self.index
        succeeded = self.last_succeeded
        self.index += 1
        if succeeded:
            self.successes += 1
        finished = not succeeded or self.index >= len(self.items)
        if finished:
            self.active = False
        return QueueAdvance(
            index=index,
            succeeded=succeeded,
            next_index=self.index,
            total=len(self.items),
            successes=self.successes,
            finished=finished,
        )

    def arm_fleet(self, session: Any) -> None:
        """Adopt a newly confirmed fleet session."""
        self.fleet = session
        self.fleet_busy = False
        self.fleet_image_index = 0
        self.fleet_drive = None

    def disarm_fleet(self) -> None:
        """Clear the fleet session and its per-drive progress."""
        self.fleet = None
        self.fleet_busy = False
        self.fleet_image_index = 0
        self.fleet_drive = None

    def start_fleet_drive(self, drive: dict[str, Any]) -> None:
        """Begin the image sequence for a selected fleet target."""
        self.fleet_drive = drive
        self.fleet_image_index = 0
        self.fleet_busy = True

    def finish_fleet_image(self, succeeded: bool) -> FleetAdvance:
        """Record one fleet-image completion and return its next-step state."""
        session = self.fleet
        drive = self.fleet_drive
        self.fleet_busy = False
        if succeeded:
            self.fleet_image_index += 1
        count = len(session.images) if session is not None else 0
        return FleetAdvance(
            session=session,
            drive=drive,
            image_index=self.fleet_image_index,
            image_count=count,
        )

    def continue_fleet_drive(self) -> None:
        """Mark the next image on the current target as in flight."""
        self.fleet_busy = True

    def finish_fleet_drive(self) -> None:
        """Clear per-drive progress after its entire sequence completes."""
        self.fleet_drive = None
        self.fleet_image_index = 0

    def take_worker(self, field: str) -> Any | None:
        """Release and retire a completed queue preflight worker."""
        if field not in self._WORKER_FIELDS:
            raise ValueError(f"unknown queue worker field: {field}")
        worker = getattr(self, field)
        setattr(self, field, None)
        if worker is not None:
            self._retire(worker)
        return worker

    def live_workers(self) -> tuple[Any, ...]:
        """Workers that shutdown must cancel, join, and retire."""
        return tuple(
            worker
            for worker in (
                self.probe_worker,
                self.hash_worker,
                self.sidecar_worker,
            )
            if worker is not None
        )

    def detach_workers(self) -> None:
        """Release worker references once shutdown has joined them."""
        for field in self._WORKER_FIELDS:
            setattr(self, field, None)
        self.probe_image = ""
        self.probe_drive = None
        self.hash_image = ""
        self.hash_drive = None
        self.hash_stamp = None
        self.sidecar_image = ""
        self.sidecar_drive = None
