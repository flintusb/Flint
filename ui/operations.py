"""Operation registry and busy-state policy for the GUI.

The window used to flatten every worker into a single ``_op_busy()``
boolean: an update check, an image hash and a raw write were all treated as
equally modal.  This module keeps the actual operations in one registry and
derives the policy predicates from the operation *kind* instead.

Categories and intended policy
-----------------------------

======================== ============================================== ============================== ============================
Category                 Examples                                       Blocks new destructive starts  Blocks navigation / close
======================== ============================================== ============================== ============================
Destructive storage      flash, wipe, clone, backup, queue/fleet write  Yes (globally, one at a time)  Yes (close refused)
Read-only drive access   verify page, bad-block scan, probe             Yes (same device only)         No
Local analysis           image hash, ISO detection, sidecar check       Yes (result feeds a start)     No
Network / update         update check, manifest fetch, download         No                             No
Discovery                drive polling                                  No                             No
======================== ============================================== ============================== ============================

State machine
-------------

Every operation moves through the exact transition table below.  A new
operation starts in ``STARTING`` (the conceptual ``IDLE -> STARTING`` edge);
``FINISHED`` is terminal.  ``CANCELLING`` is still active for conflict and
busy purposes until the worker actually finishes.

======================================== ==========================================
From state                               Allowed next states
======================================== ==========================================
IDLE                                     STARTING
STARTING                                 RUNNING, CANCELLING, FINISHED
RUNNING                                  CANCELLING, FINISHED
CANCELLING                               FINISHED
FINISHED                                 (terminal)
======================================== ==========================================

``finish()`` and ``request_cancel()`` are idempotent once ``FINISHED`` /
``CANCELLING`` respectively is reached; an explicit ``transition()`` to an
illegal state raises :class:`OperationTransitionError` so the table is
enforced in tests rather than only documented here.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import Enum
from typing import Any


class OperationCategory(str, Enum):
    """Coarse policy buckets."""

    DESTRUCTIVE = "destructive"
    READ_ONLY_DEVICE = "read_only_device"
    LOCAL_ANALYSIS = "local_analysis"
    NETWORK = "network"
    DISCOVERY = "discovery"


class OperationKind(str, Enum):
    """Concrete in-flight operation kinds."""

    WRITE = "write"
    WIPE = "wipe"
    CLONE = "clone"
    BACKUP = "backup"
    VERIFY = "verify"
    SCAN = "scan"
    PROBE = "probe"
    ANALYZE = "analyze"
    HASH = "hash"
    SIDECAR = "sidecar"
    UPDATE_CHECK = "update_check"
    UPDATE_DOWNLOAD = "update_download"
    DISCOVERY = "discovery"


class OperationState(str, Enum):
    """Lifecycle state of one operation."""

    IDLE = "idle"
    STARTING = "starting"
    RUNNING = "running"
    CANCELLING = "cancelling"
    FINISHED = "finished"


_KIND_CATEGORY: dict[OperationKind, OperationCategory] = {
    OperationKind.WRITE: OperationCategory.DESTRUCTIVE,
    OperationKind.WIPE: OperationCategory.DESTRUCTIVE,
    OperationKind.CLONE: OperationCategory.DESTRUCTIVE,
    OperationKind.BACKUP: OperationCategory.DESTRUCTIVE,
    OperationKind.VERIFY: OperationCategory.READ_ONLY_DEVICE,
    OperationKind.SCAN: OperationCategory.READ_ONLY_DEVICE,
    OperationKind.PROBE: OperationCategory.READ_ONLY_DEVICE,
    OperationKind.ANALYZE: OperationCategory.LOCAL_ANALYSIS,
    OperationKind.HASH: OperationCategory.LOCAL_ANALYSIS,
    OperationKind.SIDECAR: OperationCategory.LOCAL_ANALYSIS,
    OperationKind.UPDATE_CHECK: OperationCategory.NETWORK,
    OperationKind.UPDATE_DOWNLOAD: OperationCategory.NETWORK,
    OperationKind.DISCOVERY: OperationCategory.DISCOVERY,
}

ALLOWED_TRANSITIONS: dict[OperationState, frozenset[OperationState]] = {
    OperationState.IDLE: frozenset({OperationState.STARTING}),
    OperationState.STARTING: frozenset(
        {
            OperationState.RUNNING,
            OperationState.CANCELLING,
            OperationState.FINISHED,
        }
    ),
    OperationState.RUNNING: frozenset(
        {OperationState.CANCELLING, OperationState.FINISHED}
    ),
    OperationState.CANCELLING: frozenset({OperationState.FINISHED}),
    OperationState.FINISHED: frozenset(),
}

_TERMINAL_OR_IDLE = frozenset({OperationState.IDLE, OperationState.FINISHED})


def category_of(kind: OperationKind) -> OperationCategory:
    """Return the policy category for *kind*."""
    return _KIND_CATEGORY[kind]


def normalize_device(device: str | None) -> str | None:
    """Normalise a device path for comparisons (case-insensitive)."""
    if device is None:
        return None
    cleaned = str(device).strip()
    if not cleaned:
        return None
    return cleaned.casefold()


class OperationConflictError(RuntimeError):
    """Raised when an operation cannot start because of active work."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class OperationTransitionError(ValueError):
    """Raised when an illegal state transition is attempted."""

    def __init__(
        self, current: OperationState, target: OperationState
    ) -> None:
        super().__init__(
            f"operation cannot transition from {current.value} to "
            f"{target.value}"
        )
        self.current = current
        self.target = target


@dataclass
class Operation:
    """One registered operation."""

    op_id: int
    kind: OperationKind
    state: OperationState
    device: str | None = None
    cancel: Callable[[], None] | None = None
    owner: Any = None
    label: str = ""
    started_at: float = 0.0

    @property
    def category(self) -> OperationCategory:
        return category_of(self.kind)

    @property
    def active(self) -> bool:
        return self.state not in _TERMINAL_OR_IDLE


class OperationRegistry:
    """Track active operations and derive the busy-state predicates."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._operations: dict[int, Operation] = {}
        self._next_id = 1

    # -- queries ---------------------------------------------------------

    def get(self, op_id: int) -> Operation | None:
        return self._operations.get(op_id)

    def state(self, op_id: int) -> OperationState:
        op = self._require(op_id)
        return op.state

    def active_operations(self) -> list[Operation]:
        return [op for op in self._operations.values() if op.active]

    def active_count(self) -> int:
        return sum(1 for op in self._operations.values() if op.active)

    def busy(self) -> bool:
        return any(op.active for op in self._operations.values())

    def _active_in_categories(
        self, categories: Iterable[OperationCategory]
    ) -> list[Operation]:
        wanted = frozenset(categories)
        return [
            op
            for op in self._operations.values()
            if op.active and op.category in wanted
        ]

    def write_in_progress(self) -> bool:
        return bool(
            self._active_in_categories([OperationCategory.DESTRUCTIVE])
        )

    def read_only_device_active(self) -> bool:
        return bool(
            self._active_in_categories([OperationCategory.READ_ONLY_DEVICE])
        )

    def local_analysis_active(self) -> bool:
        return bool(
            self._active_in_categories([OperationCategory.LOCAL_ANALYSIS])
        )

    def network_active(self) -> bool:
        return bool(self._active_in_categories([OperationCategory.NETWORK]))

    def background_work(self) -> bool:
        return bool(
            self._active_in_categories(
                [
                    OperationCategory.READ_ONLY_DEVICE,
                    OperationCategory.LOCAL_ANALYSIS,
                    OperationCategory.NETWORK,
                    OperationCategory.DISCOVERY,
                ]
            )
        )

    def device_busy(self, device: str | None) -> bool:
        normalized = normalize_device(device)
        if normalized is None:
            return False
        return any(
            op.active and op.device == normalized
            for op in self._operations.values()
        )

    def blocks_navigation(self) -> bool:
        """Only destructive storage work can be harmed by navigation."""
        return self.write_in_progress()

    def close_requires_confirmation(self) -> bool:
        """Closing is refused while destructive work runs; background work
        is cancelled and joined by shutdown without a prompt."""
        return self.write_in_progress()

    # -- conflict policy -------------------------------------------------

    def can_start(
        self, kind: OperationKind, device: str | None = None
    ) -> tuple[bool, str | None]:
        """Whether *kind* on *device* may start right now."""
        category = category_of(kind)
        normalized = normalize_device(device)
        active = self.active_operations()

        if category is OperationCategory.DESTRUCTIVE:
            if any(
                op.category is OperationCategory.DESTRUCTIVE for op in active
            ):
                return (
                    False,
                    "Another storage write operation is already in progress",
                )
            if any(
                op.category is OperationCategory.LOCAL_ANALYSIS
                for op in active
            ):
                return False, "An image check is still running"
            if normalized is not None and any(
                op.device == normalized for op in active
            ):
                return (
                    False,
                    "The target drive is busy with another operation",
                )
            return True, None

        if category is OperationCategory.READ_ONLY_DEVICE:
            if any(
                op.category is OperationCategory.DESTRUCTIVE for op in active
            ):
                return (
                    False,
                    "Another storage operation is already in progress",
                )
            if normalized is not None and any(
                op.device == normalized for op in active
            ):
                return (
                    False,
                    "The target drive is busy with another operation",
                )
            return True, None

        if category is OperationCategory.LOCAL_ANALYSIS:
            if any(
                op.category is OperationCategory.DESTRUCTIVE for op in active
            ):
                return (
                    False,
                    "Another storage operation is already in progress",
                )
            return True, None

        # Network/update work and discovery never block anything.
        return True, None

    # -- lifecycle -------------------------------------------------------

    def start(
        self,
        kind: OperationKind,
        *,
        device: str | None = None,
        cancel: Callable[[], None] | None = None,
        owner: Any = None,
        label: str = "",
    ) -> Operation:
        """Register a new operation in ``STARTING`` (``IDLE -> STARTING``)."""
        allowed, reason = self.can_start(kind, device)
        if not allowed:
            raise OperationConflictError(reason or "operation conflict")
        op_id = self._next_id
        self._next_id += 1
        op = Operation(
            op_id=op_id,
            kind=kind,
            state=OperationState.STARTING,
            device=normalize_device(device),
            cancel=cancel,
            owner=owner,
            label=label,
            started_at=self._clock(),
        )
        self._operations[op_id] = op
        return op

    def try_start(
        self,
        kind: OperationKind,
        *,
        device: str | None = None,
        cancel: Callable[[], None] | None = None,
        owner: Any = None,
        label: str = "",
    ) -> tuple[Operation | None, str | None]:
        """Start an operation, returning ``(None, reason)`` on conflict."""
        allowed, reason = self.can_start(kind, device)
        if not allowed:
            return None, reason
        return self.start(
            kind,
            device=device,
            cancel=cancel,
            owner=owner,
            label=label,
        ), None

    def transition(
        self, op_id: int, target: OperationState
    ) -> Operation:
        """Move an operation to *target*, enforcing the transition table."""
        op = self._require(op_id)
        if target not in ALLOWED_TRANSITIONS[op.state]:
            raise OperationTransitionError(op.state, target)
        op.state = target
        return op

    def mark_running(self, op_id: int) -> Operation:
        return self.transition(op_id, OperationState.RUNNING)

    def request_cancel(self, op_id: int) -> bool:
        """Transition to ``CANCELLING`` and invoke the cancel callback once.

        Returns ``True`` when this call actually requested the cancel; an
        already-cancelling or finished operation is left alone.
        """
        op = self._require(op_id)
        if op.state in (
            OperationState.CANCELLING,
            OperationState.FINISHED,
        ):
            return False
        self.transition(op_id, OperationState.CANCELLING)
        callback = op.cancel
        if callback is not None:
            callback()
        return True

    def cancel_all(self) -> list[int]:
        """Request cancellation for every active operation."""
        cancelled: list[int] = []
        for op in list(self.active_operations()):
            if self.request_cancel(op.op_id):
                cancelled.append(op.op_id)
        return cancelled

    def finish(self, op_id: int) -> Operation:
        """Transition to ``FINISHED`` (no-op if already finished)."""
        op = self._require(op_id)
        if op.state is OperationState.FINISHED:
            return op
        return self.transition(op_id, OperationState.FINISHED)

    def finish_all(self) -> None:
        for op in list(self.active_operations()):
            self.finish(op.op_id)

    def shutdown(self) -> None:
        """Cancel every active operation and mark it finished."""
        self.cancel_all()
        self.finish_all()

    def clear(self) -> None:
        """Forget all operations (active and finished)."""
        self._operations.clear()

    def _require(self, op_id: int) -> Operation:
        op = self._operations.get(op_id)
        if op is None:
            raise KeyError(op_id)
        return op
