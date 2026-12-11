import ctypes
import hashlib
import logging
import os
import time
from collections import deque

from PyQt6.QtCore import QThread, pyqtSignal

from core.deviceio import (
    ES_CONTINUOUS,
    ES_SYSTEM_REQUIRED,
    _Cancelled,
    drive_size,
    flush,
    kernel32,
    lock_volumes,
    open_drive,
    read_bytes,
    seek,
    unlock_volumes,
    write_bytes_retry,
)
from core.identity import DriveIdentity, validate_handle

logger = logging.getLogger("flint")

# Wipe methods and their pass patterns (in order):
#   zero   - single pass of zeros (fast; basic erasure)
#   random - single pass of random data (NIST SP 800-88 clear equivalent)
#   nist   - alias for "random"
#   dod    - DoD 5220.22-M style: zeros, then ones, then random data
WIPE_METHODS = ("zero", "random", "nist", "dod")


def _wipe_patterns(method: str) -> list[str]:
    if method == "zero":
        return ["zero"]
    if method in ("random", "nist"):
        return ["random"]
    if method == "dod":
        return ["zero", "ones", "random"]
    raise ValueError(f"unknown wipe method: {method!r}")


class WipeWorker(QThread):
    """Overwrite an entire raw drive with a configurable pass pattern, with
    progress, rolling speed and cancellation support."""

    progress = pyqtSignal(float)
    speed_mbps = pyqtSignal(float)
    written_bytes = pyqtSignal(int)
    total_bytes = pyqtSignal(int)
    eta_seconds = pyqtSignal(int)
    phase = pyqtSignal(str)
    verified = pyqtSignal(bool, str)
    done = pyqtSignal(bool, str)

    CHUNK_SIZE = 4 * 1024 * 1024
    SPEED_WINDOW = 5

    def __init__(
        self,
        drive_path: str,
        letters: list[str] | None = None,
        method: str = "zero",
        verify: bool = True,
        target_identity: DriveIdentity | None = None,
    ) -> None:
        super().__init__()
        self.drive_path = drive_path
        self.letters = letters or []
        self.method = method
        self.verify = verify
        self.target_identity = target_identity
        # Per-run seed so the random pass is unrecoverable without it, yet
        # reproducible so the verification pass can read the drive back and
        # confirm the exact pattern that was written.
        self._seed = os.urandom(16)
        # Validate eagerly so a typo never silently defaults to zero-fill.
        _wipe_patterns(method)
        self._canceled = False
        # L04: exactly one "done" per run (see backup.clone/writer).
        self._finished = False

    def cancel(self) -> None:
        self._canceled = True

    def _emit_finished(self, ok: bool, message: str) -> None:
        # L04: run()'s outer except used to re-emit after _run_inner had
        # already reported (e.g. when _unlock_volumes raised afterwards).
        if self._finished:
            return
        self._finished = True
        self.done.emit(ok, message)

    def _open_drive(self) -> int:
        # R5/B03: a letterless stick has no volumes to FSCTL-lock, so the
        # open handle has to be the lock itself - exactly what the writer,
        # backup and clone workers already do. Without it two processes can
        # hold \\.\PHYSICALDRIVEn for writing at the same time.
        handle = int(
            open_drive(self.drive_path, write=True, exclusive=not self.letters)
        )
        try:
            validate_handle(handle, self.target_identity, operation="wipe")
        except Exception:
            kernel32().CloseHandle(handle)
            raise
        return handle

    def _drive_size(self, handle: int) -> int:
        return drive_size(ctypes.c_void_p(handle))

    def _lock_volumes(self) -> list[int]:
        return [int(h) for h in lock_volumes(self.letters)]

    def _unlock_volumes(self, held: list[int]) -> None:
        unlock_volumes([ctypes.c_void_p(h) for h in held])

    def _write_chunk(self, handle: int, data: bytes) -> None:
        write_bytes_retry(
            handle, data, max_retries=3, is_cancelled=lambda: self._canceled
        )

    def _seek_start(self, handle: int) -> None:
        seek(ctypes.c_void_p(handle), 0)

    def _read_chunk(self, handle: int, size: int) -> bytes:
        return read_bytes(ctypes.c_void_p(handle), size)

    def _pass_chunk(self, pattern: str, size: int, offset: int) -> bytes:
        if pattern == "zero":
            return b"\x00" * size
        if pattern == "ones":
            return b"\xff" * size
        return self._derive(offset, size)

    def _derive(self, offset: int, size: int) -> bytes:
        """Reproducible pseudo-random bytes for [offset, offset+size).

        A counter-mode stream over SHA-256 keyed by the per-run seed, so
        exactly the same bytes can be regenerated during verification.
        """
        out = bytearray()
        block = 32
        counter = offset // block
        over = offset % block
        while len(out) < over + size:
            key = self._seed + counter.to_bytes(8, "big")
            counter += 1
            out.extend(hashlib.sha256(key).digest())
        return bytes(out[over : over + size])

    def run(self) -> None:
        k32 = kernel32()
        k32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        try:
            self.phase.emit("Locking drive")
            volumes = self._lock_volumes()
            try:
                self._run_inner()
            finally:
                self._unlock_volumes(volumes)
        except Exception as exc:
            logger.exception("WipeWorker.run failed")
            self._emit_finished(False, str(exc))
        finally:
            kernel32().SetThreadExecutionState(ES_CONTINUOUS)

    def _run_inner(self) -> None:
        handle = self._open_drive()
        self._verify_passed = True
        try:
            total = self._drive_size(handle)
            if total <= 0:
                raise OSError("unable to determine drive size")
            patterns = _wipe_patterns(self.method)
        except Exception as exc:
            self._emit_finished(False, str(exc))
            kernel32().CloseHandle(handle)
            return

        passes = len(patterns)
        verify_total = total if self.verify else 0
        grand_total = total * passes + verify_total
        self.total_bytes.emit(grand_total)
        processed = 0
        durations: deque[float] = deque(maxlen=self.SPEED_WINDOW)
        sizes: deque[int] = deque(maxlen=self.SPEED_WINDOW)
        try:
            for pass_index, pattern in enumerate(patterns, 1):
                if self._canceled:
                    break
                if pass_index > 1:
                    self._seek_start(handle)
                self.phase.emit(
                    f"Wiping pass {pass_index}/{passes}"
                    if passes > 1
                    else "Wiping"
                )
                done = 0
                while done < total:
                    if self._canceled:
                        break
                    chunk = self._pass_chunk(
                        pattern, min(self.CHUNK_SIZE, total - done), done
                    )
                    chunk_start = time.perf_counter()
                    self._write_chunk(handle, chunk)
                    durations.append(time.perf_counter() - chunk_start)
                    sizes.append(len(chunk))
                    done += len(chunk)
                    processed += len(chunk)
                    self._emit_metrics(
                        processed, grand_total, durations, sizes
                    )
            if not self._canceled:
                self.phase.emit("Flushing")
                flush(ctypes.c_void_p(handle))
            if not self._canceled and self.verify:
                self._verify_pass(
                    handle,
                    total,
                    patterns[-1],
                    processed,
                    grand_total,
                    durations,
                    sizes,
                )
            elif not self._canceled:
                self.verified.emit(True, "skipped")
        except _Cancelled:
            # B06: the cancel callback fired inside write_bytes_retry's retry
            # loop.  _Cancelled is not an OSError, so without this handler it
            # escapes to run() and reports an empty failure message instead
            # of the "cancelled" sentinel the CLI/UI expect.
            logger.info("WipeWorker._run_inner: wipe cancelled mid-retry")
            self._emit_finished(False, "cancelled")
            return
        except OSError as exc:
            self._emit_finished(False, str(exc))
            return
        finally:
            kernel32().CloseHandle(handle)

        if self._canceled:
            self._emit_finished(False, "cancelled")
            return
        if not self._verify_passed:
            return  # _verify_pass already emitted the failure
        self._emit_finished(True, "")

    def _verify_pass(
        self,
        handle: int,
        total: int,
        final_pattern: str,
        base_processed: int,
        grand_total: int,
        durations: deque[float],
        sizes: deque[int],
    ) -> None:
        """Read the drive back and confirm the final pass's pattern."""
        durations.clear()
        sizes.clear()
        self._seek_start(handle)
        self.phase.emit("Verifying wipe")
        done = 0
        try:
            while done < total:
                if self._canceled:
                    return
                size = min(self.CHUNK_SIZE, total - done)
                chunk_start = time.perf_counter()
                data = self._read_chunk(handle, size)
                durations.append(time.perf_counter() - chunk_start)
                sizes.append(size)
                if data != self._pass_chunk(final_pattern, size, done):
                    self._verify_passed = False
                    self.verified.emit(
                        False, f"data mismatch at offset {done}"
                    )
                    self._emit_finished(
                        False,
                        "verification failed: "
                        f"data mismatch at offset {done}",
                    )
                    return
                done += size
                self._emit_metrics(
                    base_processed + done, grand_total, durations, sizes
                )
        except OSError as exc:
            self._verify_passed = False
            self.verified.emit(False, "read error: " + str(exc))
            self._emit_finished(False, str(exc))
            return
        self.verified.emit(
            True,
            {
                "zero": "zeros confirmed",
                "ones": "ones confirmed",
                "random": "random pattern confirmed",
            }[final_pattern],
        )

    def _emit_metrics(
        self,
        processed: int,
        grand_total: int,
        durations: deque[float],
        sizes: deque[int],
    ) -> None:
        window_bytes = sum(sizes)
        window_time = sum(durations)
        if window_time > 0 and window_bytes > 0:
            bytes_per_sec = window_bytes / window_time
            speed = bytes_per_sec / 1_000_000
            remaining = (grand_total - processed) / bytes_per_sec
        else:
            speed = 0.0
            remaining = 0.0

        self.progress.emit(
            processed / grand_total * 100.0 if grand_total else 0.0
        )
        self.speed_mbps.emit(speed)
        self.written_bytes.emit(processed)
        self.eta_seconds.emit(int(remaining))
