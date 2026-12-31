"""Write lifecycle state and worker ownership for one main window."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from PyQt6.QtCore import QObject


@dataclass(frozen=True)
class HashCompletion:
    """State handed back to the window when a write-preflight hash ends."""

    cancelled: bool
    payload: tuple[Any, ...] | None
    stamp: tuple[int, int, int, int] | None


class WriteController(QObject):
    """Owns the active writer, hash worker, and write lifecycle state."""

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        retire: Callable[[Any], None],
    ) -> None:
        super().__init__(parent)
        self._retire = retire
        self.writer: Any | None = None
        self.hash_worker: Any | None = None
        self.hash_payload: tuple[Any, ...] | None = None
        self.write_hash_stamp: tuple[int, int, int, int] | None = None
        self.writing = False
        self.started = 0.0
        self.duration = 0.0
        self.was_filecopy = False
        self.verify_handled = False
        self.verification_in_writer = False
        self.last_verify_message = ""
        self.last_verify_digest = ""
        self.retry_payload: tuple[Any, ...] | None = None
        self.active_image = ""
        self.note: str | None = None
        self.warning: str | None = None

    def prepare_write(
        self,
        *,
        started: float,
        payload: tuple[Any, ...],
        verification: bool,
        image: str,
    ) -> None:
        """Reset per-write state before either hashing or writing begins."""
        self.writing = True
        self.started = started
        self.duration = 0.0
        self.verify_handled = False
        self.last_verify_message = ""
        self.last_verify_digest = ""
        self.verification_in_writer = verification
        self.retry_payload = payload
        self.active_image = image
        self.was_filecopy = False
        self.note = None
        self.warning = None

    def attach_writer(self, worker: Any) -> None:
        """Keep the live writer owned until its completion signal is handled."""
        self.writer = worker

    def finish_writer(self, worker: Any, finished_at: float) -> bool:
        """Retire a completed writer, returning false for a stale signal."""
        if worker is not self.writer:
            self._retire(worker)
            return False
        if self.duration == 0.0:
            self.duration = finished_at - self.started
        self.writer = None
        self._retire(worker)
        return True

    def attach_hash(
        self,
        worker: Any,
        payload: tuple[Any, ...],
        stamp: tuple[int, int, int, int] | None,
    ) -> None:
        """Own a hash worker and the write data to resume with."""
        self.hash_worker = worker
        self.hash_payload = payload
        self.write_hash_stamp = stamp

    def finish_hash(self, worker: Any) -> HashCompletion | None:
        """Take the result state and retire the completed hash worker."""
        if worker is not self.hash_worker:
            return None
        interruption_requested = getattr(
            worker, "isInterruptionRequested", None
        )
        cancelled = bool(interruption_requested()) if callable(
            interruption_requested
        ) else False
        payload = self.hash_payload
        stamp = self.write_hash_stamp
        self.hash_worker = None
        self.hash_payload = None
        self.write_hash_stamp = None
        self._retire(worker)
        return HashCompletion(cancelled, payload, stamp)

    def live_workers(self) -> tuple[Any, ...]:
        """Workers that shutdown must cancel, join, and retire."""
        return tuple(
            worker for worker in (self.writer, self.hash_worker)
            if worker is not None
        )

    def detach_workers(self) -> None:
        """Release worker references once shutdown has joined them."""
        self.writer = None
        self.hash_worker = None
        self.hash_payload = None
        self.write_hash_stamp = None
