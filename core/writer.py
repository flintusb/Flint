import ctypes
import importlib
import logging
import os
import time
from collections import deque
from collections.abc import Callable
from threading import Event
from typing import Any

from PyQt6.QtCore import QThread, pyqtSignal

from core import diskpart, drives, jobs, persistence
from core import iso as iso_mod
from core import verify as verify_mod
from core.deviceio import (
    ES_CONTINUOUS,
    ES_SYSTEM_REQUIRED,
    FILE_FLAG_NO_BUFFERING,
    FILE_FLAG_WRITE_THROUGH,
    _Cancelled,
    drive_size,
    flush,
    kernel32,
    lock_volumes,
    open_drive,
    seek,
    unlock_volumes,
    write_bytes_retry,
)
from core.identity import DriveIdentity, validate_handle

logger = logging.getLogger("flint")

DEFAULT_CHUNK_SIZE = 8 * 1024 * 1024

# Manifest checkpoint cadence: one durable save per 10 MiB of source bytes.
CHECKPOINT_INTERVAL = 10 * 1024 * 1024

# ``open_drive`` reports failures as "(error <winerror>)" in the message.
_SHARING_VIOLATION = "(error 32)"


class _NativeCancel(Exception):
    """Raised from the native progress callback to abort the write."""


def _load_native_writer() -> Any:
    """Return the compiled ``core._native_writer`` module, or ``None``.

    The extension is optional; every caller falls back to the pure-Python
    write path when it is not importable.
    """
    try:
        return importlib.import_module("core._native_writer")
    except ImportError:
        logger.info("native writer not built; using the Python write path")
        return None


def write_stream(
    src: str,
    device: str,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    use_native: bool = False,
    progress: Callable[[int, int], None] | None = None,
) -> int:
    """Copy ``src`` onto ``device`` in ``chunk_size``-sized buffered chunks.

    With ``use_native=True`` the optional compiled extension
    ``core._native_writer`` (CreateFile/WriteFile with FILE_FLAG_NO_BUFFERING
    and aligned buffers) is used when importable; otherwise the write falls
    back to plain buffered Python file IO. ``progress``, when given, is
    called with ``(bytes_done, bytes_total)`` after every chunk. Returns the
    number of bytes written.
    """
    if use_native:
        native_mod = _load_native_writer()
        if native_mod is not None:
            expected = os.path.getsize(src)
            written = int(
                native_mod.native_write(src, device, chunk_size, progress)
            )
            # B35: never report a short stream as a successful write, even if
            # an older build of the extension is what is on disk.
            if written < expected:
                raise OSError(
                    f"native write stopped short: {written} of {expected} bytes"
                )
            return written
    return _python_write_stream(src, device, chunk_size, progress)


def _python_write_stream(
    src: str,
    device: str,
    chunk_size: int,
    progress: Callable[[int, int], None] | None = None,
) -> int:
    total = os.path.getsize(src)
    done = 0
    with open(src, "rb") as source, open(device, "wb") as target:
        while chunk := source.read(chunk_size):
            target.write(chunk)
            done += len(chunk)
            if progress is not None:
                progress(done, total)
    return done


def is_iso_hybrid(iso_path: str) -> bool:
    """True when the image is a hybrid ISO (ISO9660 + bootable MBR).

    Hybrid images must be written raw (DD): a file-by-file copy would lose
    the boot record. Detection is a fast in-process heuristic, see
    ``core.iso.is_hybrid_iso``.
    """
    return iso_mod.is_hybrid_iso(iso_path)


class UsbWriter(QThread):
    progress = pyqtSignal(float)
    speed_mbps = pyqtSignal(float)
    written_bytes = pyqtSignal(int)
    total_bytes = pyqtSignal(int)
    eta_seconds = pyqtSignal(int)
    phase = pyqtSignal(str)
    mode = pyqtSignal(str)
    note = pyqtSignal(str)
    warning = pyqtSignal(str)
    verify_result = pyqtSignal(bool, str, dict)
    done = pyqtSignal(bool, str)

    SPEED_WINDOW = 5
    _SECTOR_SIZE = 4096

    def __init__(
        self,
        iso_path: str,
        drive_path: str,
        letters: list[str] | None = None,
        partition_scheme: str = "auto",
        target_system: str = "auto",
        filesystem: str = "fat32",
        write_mode: str = "auto",
        persistence: bool = False,
        persistence_size_mb: int = 1024,
        windows_to_go: bool = False,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        use_native: bool = False,
        verify_after_write: bool = False,
        verify_sha256: bool = True,
        bad_block_scan: bool = False,
        bad_block_retries: int = 3,
        resume: bool = False,
        bypass_tpm: bool = False,
        target_fingerprint: str | None = None,
        manifest_path: str | None = None,
        origin_path: str | None = None,
        origin_size: int | None = None,
        origin_sha256: str | None = None,
        cancel_event: Event | None = None,
        target_identity: DriveIdentity | None = None,
    ) -> None:
        super().__init__()
        self.iso_path = iso_path
        self.drive_path = drive_path
        self.letters = letters or []
        self.partition_scheme = partition_scheme
        self.target_system = target_system
        self.filesystem = filesystem
        self.write_mode = write_mode
        self.persistence = persistence
        self.persistence_size_mb = persistence_size_mb
        self.windows_to_go = windows_to_go
        self.chunk_size = (
            chunk_size if chunk_size >= self._SECTOR_SIZE else DEFAULT_CHUNK_SIZE
        )
        self.chunk_size -= self.chunk_size % self._SECTOR_SIZE
        self.use_native = use_native
        self.verify_after_write = verify_after_write
        self.verify_sha256 = verify_sha256
        self.bad_block_scan = bad_block_scan
        self.bad_block_retries = max(0, int(bad_block_retries))
        self.resume = resume
        self.bypass_tpm = bypass_tpm
        self.target_fingerprint = target_fingerprint or drive_path
        self.manifest_path = manifest_path or (self.iso_path + ".flint_job.json")
        # A-05: for a compressed source, ``iso_path`` is the extracted
        # payload in a disposable temp directory.  Resume identity must be
        # keyed to the stable archive instead.
        self.origin_path = origin_path
        self.origin_size = origin_size
        self.origin_sha256 = origin_sha256
        self.cancel_event = cancel_event
        # What the user confirmed. Checked against the opened handle right
        # before I/O so a swapped drive in the same slot is refused.
        self.target_identity = target_identity
        self._canceled = False
        self._finished = False

    def cancel(self) -> None:
        self._canceled = True

    def _emit_done(self, ok: bool, message: str) -> None:
        """L04: exactly one ``done`` per run.

        ``_run_inner``/``_run_native``/``_verify_after_write`` report for
        themselves, so ``run``'s tail and its catch-all must not fire a
        second signal after one of them already did.
        """
        if self._finished:
            return
        self._finished = True
        self.done.emit(ok, message)

    def _cancel_requested(self) -> bool:
        return self._canceled or (
            self.cancel_event is not None and self.cancel_event.is_set()
        )

    def _open_drive(self) -> int:
        # B03: with no mounted letters there are no volumes to FSCTL-lock, so
        # the open handle itself must be the lock (dwShareMode = 0).  When
        # letters exist the volume locks taken by run() do the locking and the
        # handle stays shareable, exactly as before.
        exclusive = not self.letters
        try:
            handle = int(
                open_drive(
                    self.drive_path,
                    write=True,
                    flags=FILE_FLAG_NO_BUFFERING | FILE_FLAG_WRITE_THROUGH,
                    exclusive=exclusive,
                )
            )
        except OSError as exc:
            if _SHARING_VIOLATION in str(exc):
                raise OSError(
                    f"could not open {self.drive_path}: the drive is in use "
                    "by another program (sharing violation). Close any "
                    "windows or tools using it (Explorer, disk utilities, "
                    "antivirus) and try again."
                ) from exc
            raise
        try:
            self._validate_target(handle)
        except Exception:
            kernel32().CloseHandle(handle)
            raise
        return handle

    def _validate_target(self, handle: int) -> None:
        """Refuse a handle that is not the drive the user confirmed.

        Runs on the already-open handle, immediately before I/O, so a
        drive swapped into the same ``\\\\.\\PHYSICALDRIVEn`` slot after the
        selection was made cannot receive the write.
        """
        validate_handle(handle, self.target_identity, operation="write")

    def _source_on_target_problem(self) -> str | None:
        """Refuse an image that may live on the drive this write will erase.

        File-copy mode runs ``diskpart clean`` before the image is read, so
        a source on the target would be destroyed first.  An *unknown*
        mapping for a local source is treated like a possible match: "could
        not check" is not "different".  Network sources are genuinely
        elsewhere and are allowed.
        """
        try:
            relation = drives.disk_relation(self.iso_path, self.drive_path)
            if relation is drives.DiskRelation.SAME_DISK:
                return (
                    "the source image is stored on the target drive and "
                    "would be erased before it could be read; copy the "
                    "image to another location first"
                )
            if relation is drives.DiskRelation.UNKNOWN:
                return (
                    "could not determine which physical drive holds the "
                    "source image, so the target cannot be proven safe to "
                    "erase; move the image to a local drive or a network "
                    "share and retry"
                )
        except Exception:
            logger.exception("source/target check failed")
            return (
                "could not determine which physical drive holds the "
                "source image, so the target cannot be proven safe to "
                "erase; move the image to a local drive or a network "
                "share and retry"
            )
        return None

    def _validate_before_partition(self) -> None:
        """Identity check before diskpart wipes the target's partition table.

        File-copy mode cannot keep the raw handle open while diskpart runs,
        so the drive is validated through a short read-only handle right
        before partitioning. A swap in the remaining window is not
        detectable this way; the post-partition copy still verifies the
        payload and the drive's own errors surface normally.
        """
        if self.target_identity is None:
            return
        handle = int(open_drive(self.drive_path, write=False))
        try:
            self._validate_target(handle)
        finally:
            kernel32().CloseHandle(handle)

    def _drive_size(self, handle: int) -> int:
        return drive_size(handle)

    def _seek_drive(self, handle: int, offset: int) -> None:
        seek(handle, offset)

    def _write_chunk(self, handle: int, data: bytes) -> None:
        write_bytes_retry(
            handle, data, max_retries=3, is_cancelled=self._cancel_requested
        )

    def _write_buffered_tail(
        self, handle: int, offset: int, tail: bytes
    ) -> int:
        """Close the unbuffered aligned handle, reopen the same device
        buffered, validate identity again, and write the tail in a full
        sector.  The sector is zero-padded only inside the 4096-byte
        sector and is never written past the exact raw capacity.
        """
        kernel32().CloseHandle(handle)
        tail_handle = int(
            open_drive(
                self.drive_path,
                write=True,
                flags=0,
                exclusive=not self.letters,
            )
        )
        try:
            self._validate_target(tail_handle)
            capacity = self._drive_size(tail_handle)
            sector_end = offset + self._SECTOR_SIZE
            if sector_end > capacity:
                raise OSError(
                    "buffered tail sector would exceed the target capacity"
                )
            tail_sector = tail + b"\x00" * (
                self._SECTOR_SIZE - len(tail)
            )
            seek(tail_handle, offset)
            write_bytes_retry(
                tail_handle,
                tail_sector,
                max_retries=3,
                is_cancelled=self._cancel_requested,
            )
            flush(tail_handle)
        except Exception:
            kernel32().CloseHandle(tail_handle)
            raise
        return tail_handle

    def _read_tail(self, offset: int, size: int) -> bytes:
        with open(self.iso_path, "rb") as source:
            source.seek(offset)
            data = source.read(size)
        if len(data) != size:
            raise OSError("source ended before the final tail")
        return data

    def _flush(self, handle: int) -> None:
        flush(handle)

    def _lock_volumes(self) -> list[int]:
        return [int(h) for h in lock_volumes(self.letters)]

    def _unlock_volumes(self, held: list[int]) -> None:
        unlock_volumes([ctypes.c_void_p(h) for h in held])

    def run(self) -> None:
        k32 = kernel32()
        k32.SetThreadExecutionState(
            ES_CONTINUOUS
            | ES_SYSTEM_REQUIRED
        )
        try:
            problem = self._source_on_target_problem()
            if problem:
                self._emit_done(False, problem)
                return
            mode = diskpart.resolve_write_mode(
                self.write_mode, self.iso_path
            )
            self.mode.emit(mode)
            if mode == "filecopy":
                self._run_filecopy()
                if self._finished:
                    return
                if self._cancel_requested():
                    self._emit_done(False, "cancelled")
                    return
                if self.verify_after_write and (
                    self.verify_sha256 or self.bad_block_scan
                ):
                    # Filecopy mode writes a filesystem, not a raw image —
                    # byte-comparing against the ISO is meaningless.
                    self._verify_after_write(skip_source_iso=True)
                if self._finished:
                    return
                self._emit_done(True, "")
                return
            self.phase.emit("Locking drive")
            volumes = self._lock_volumes()
            try:
                self.phase.emit("Writing")
                self._run_inner()
                if self._finished:
                    return
                if self._cancel_requested():
                    # The cancel landed after _run_inner's own final check
                    # (the native path has none at all). Returning silently
                    # here left the UI waiting on a `done` that never came.
                    self._emit_done(False, "cancelled")
                    return
                if self.verify_after_write and (
                    self.verify_sha256 or self.bad_block_scan
                ):
                    self._verify_after_write()
                if self._finished:
                    return
                self._emit_done(True, "")
            finally:
                self._unlock_volumes(volumes)
        except Exception as exc:
            logger.exception("UsbWriter.run failed")
            self._emit_done(False, str(exc) or type(exc).__name__)
        finally:
            kernel32().SetThreadExecutionState(ES_CONTINUOUS)

    def _run_filecopy(self) -> None:
        """Repartition the drive, format it, then copy ISO contents."""
        # L10: a fleet manifest may already exist when the write mode later
        # resolves to filecopy; load it (best effort) so success removes it
        # and every failure path records a resumable error instead of leaving
        # it stuck in "writing".
        manifest = self._load_filecopy_manifest()
        try:
            if self._cancel_requested():
                self._finish_cancelled(manifest)
                return
            if self.bypass_tpm:
                # Refuse before diskpart wipes the partition table: a
                # non-Windows image or a machine without DISM's WIM provider
                # can never complete the patch, and must fail while the
                # target is still untouched.
                problem = self._tpm_bypass_preflight_error()
                if problem:
                    raise OSError(problem)
            self._validate_before_partition()
            self.phase.emit("Preparing partition")
            letter = diskpart.prepare_partition(
                diskpart.drive_number_from_path(self.drive_path),
                self.partition_scheme,
                self.filesystem,
                self.target_system,
            )
            self.progress.emit(10.0)
            if self._cancel_requested():
                self._finish_cancelled(manifest)
                return
            if self.windows_to_go:
                self.phase.emit("Applying Windows image")
                diskpart.apply_windows_image(
                    self.iso_path,
                    letter,
                    is_cancelled=self._cancel_requested,
                )
            else:
                self.phase.emit("Copying files")
                diskpart.copy_iso_files(
                    self.iso_path,
                    letter,
                    is_cancelled=self._cancel_requested,
                )
            if self._cancel_requested():
                self._finish_cancelled(manifest)
                return
            if self.persistence and not self.windows_to_go:
                self.phase.emit("Creating persistence")
                paths = iso_mod.list_iso_paths(self.iso_path)
                ok, message = persistence.create_persistence(
                    f"{letter}:\\", self.persistence_size_mb, paths
                )
                self.note.emit(message)
                if not ok:
                    # L12: an unformatted casper-rw is not a usable flash —
                    # the job must fail instead of reporting success.
                    self._fail_filecopy(
                        manifest, f"persistence setup failed: {message}"
                    )
                    return
                logger.info("persistence: %s", message)
            if self._cancel_requested():
                self._finish_cancelled(manifest)
                return
            if self.bypass_tpm:
                self.phase.emit("Patching TPM bypass")
                from core.tpm_bypass import (
                    TpmBypassError,
                    patch_boot_wim_on_usb,
                )

                try:
                    patch_boot_wim_on_usb(letter)
                except Exception as exc:
                    warning = str(exc) or type(exc).__name__
                    if not isinstance(exc, TpmBypassError):
                        warning = (
                            "TPM bypass could not patch "
                            f"sources\\boot.wim on {letter}: {warning}. "
                            "Only the TPM bypass is missing \u2014 the "
                            "copied image is intact and does not need to "
                            "be rewritten. Retry the patch with "
                            f"`flint bypass-tpm --drive {letter}:`."
                        )
                    logger.warning("TPM bypass after copy: %s", warning)
                    self._finish_filecopy_warning(warning)
                    return
                self.note.emit(
                    "TPM / Secure Boot / RAM checks bypassed in boot.wim"
                )
            if self._cancel_requested():
                self._finish_cancelled(manifest)
                return
            self._discard_filecopy_manifest()
            self.progress.emit(100.0)
        except _Cancelled:
            # L22: cancel arrived while robocopy/dism was running — the
            # child tool was killed; report "cancelled", not a tool error.
            logger.info("file copy cancelled; child tool killed")
            self._finish_cancelled(manifest)
        except Exception as exc:
            # A tool failure (diskpart/robocopy/dism) must persist the
            # manifest before run() reports it; run() emits the single
            # done(False, ...) for the raised exception.
            self._save_filecopy_manifest(
                manifest, str(exc) or "file copy failed"
            )
            raise

    def _tpm_bypass_preflight_error(self) -> str | None:
        """Problem that prevents ``--bypass-tpm`` from working, if any."""
        from core import tpm_bypass

        if not iso_mod.has_boot_wim(self.iso_path):
            name = os.path.basename(self.iso_path)
            return (
                "TPM bypass needs Windows Setup media, but "
                f"{name} has no sources\\boot.wim"
            )
        return tpm_bypass.preflight_error()

    def _load_filecopy_manifest(self) -> jobs.JobManifest | None:
        """Best-effort load of a pre-existing manifest; corrupt files are
        ignored (their cleanup belongs to the jobs pruner)."""
        if not self.manifest_path or not os.path.isfile(self.manifest_path):
            return None
        try:
            return jobs.load_manifest(self.manifest_path)
        except Exception:
            logger.warning(
                "UsbWriter: ignoring unreadable manifest %s",
                self.manifest_path,
                exc_info=True,
            )
            return None

    def _save_filecopy_manifest(
        self, manifest: jobs.JobManifest | None, error: str
    ) -> None:
        if manifest is None:
            return
        manifest.state = "resumable"
        manifest.error = error
        manifest.warning = None
        try:
            jobs.save_manifest(self.manifest_path, manifest)
        except OSError:
            logger.exception(
                "UsbWriter: failed to save resumable file-copy manifest"
            )

    def _discard_filecopy_manifest(self) -> None:
        """Remove the manifest once the file copy fully succeeded (mirrors
        the raw/DD path, which deletes it after the final checkpoint)."""
        if not self.manifest_path:
            return
        try:
            os.unlink(self.manifest_path)
        except OSError:
            pass

    def _fail_filecopy(self, manifest: jobs.JobManifest | None, message: str) -> None:
        self._save_filecopy_manifest(manifest, message)
        self._finished = True
        self.done.emit(False, message)

    def _finish_filecopy_warning(self, message: str) -> None:
        """Finish a copy that succeeded but could not complete its patch.

        The drive has the full image on it and is bootable; only the
        optional TPM bypass is missing. There is nothing to resume, so the
        manifest is discarded and the write completes with a warning
        instead of being reported as a failed flash.
        """
        self._discard_filecopy_manifest()
        self.progress.emit(100.0)
        self.warning.emit(message)
        self._emit_done(True, message)

    def _finish_cancelled(
        self, manifest: jobs.JobManifest | None = None
    ) -> None:
        self._save_filecopy_manifest(manifest, "write cancelled")
        self._finished = True
        self.done.emit(False, "cancelled")

    def _run_inner(self) -> None:
        handle = None
        try:
            total = os.path.getsize(self.iso_path)
            if total <= 0:
                raise ValueError("ISO file is empty")
            handle = self._open_drive()
            target_capacity = self._drive_size(handle)
            if target_capacity < total:
                self._finished = True
                self.done.emit(
                    False,
                    f"drive is too small for this image "
                    f"(needs {total:,} bytes, drive has {target_capacity:,})",
                )
                return
        except Exception as exc:
            logger.exception("UsbWriter._run_inner: setup failed")
            self._finished = True
            self.done.emit(False, str(exc))
            return
        finally:
            if handle is not None and self._finished:
                # Pre-flight failures return before the write loop; release
                # the drive handle here so Windows does not keep it busy.
                kernel32().CloseHandle(handle)
                handle = None

        if handle is None:
            raise RuntimeError("UsbWriter: drive handle lost after pre-flight")

        self.total_bytes.emit(total)

        if self.use_native and not self.resume:
            native_mod = _load_native_writer()
            if native_mod is not None:
                is_device_path = self.drive_path.upper().startswith("\\\\.\\")
                if is_device_path:
                    # RR-02: keep the identity-validated handle open and hand
                    # it to the extension. Reopening the device by path (the
                    # old flow) would re-introduce the drive-swap window that
                    # the handle check just closed.
                    if getattr(native_mod, "HANDLE_API", 0):
                        try:
                            remainder = total % self._SECTOR_SIZE
                            prefix = total - remainder if remainder else total
                            self._run_native(
                                native_mod,
                                prefix,
                                handle,
                                byte_limit=prefix if remainder else None,
                            )
                            if remainder and not self._cancel_requested():
                                handle = self._write_buffered_tail(
                                    handle,
                                    prefix,
                                    self._read_tail(prefix, remainder),
                                )
                                kernel32().CloseHandle(handle)
                            else:
                                kernel32().CloseHandle(handle)
                        finally:
                            # The branch is completed here, including the
                            # buffered tail if present.
                            handle = None
                        return
                    logger.warning(
                        "native writer has no handle API; using the "
                        "validated Python write path"
                    )
                else:
                    # Regular files (tests/utility use) carry no device
                    # identity worth preserving; keep the historical
                    # path-based native write.
                    kernel32().CloseHandle(handle)
                    handle = None
                    self._run_native(native_mod, total)
                    return

        source_written = 0
        manifest: jobs.JobManifest | None = None
        durations: deque[float] = deque(maxlen=self.SPEED_WINDOW)
        sizes: deque[int] = deque(maxlen=self.SPEED_WINDOW)
        try:
            with open(self.iso_path, "rb") as source:
                if self.resume:
                    source_digest = jobs.source_sha256(self.iso_path)
                    options = {
                        "chunk_size": self.chunk_size,
                        "verify_after_write": self.verify_after_write,
                        "verify_sha256": self.verify_sha256,
                        "bad_block_scan": self.bad_block_scan,
                    }
                    if self.bypass_tpm:
                        options["bypass_tpm"] = True
                    if os.path.isfile(self.manifest_path):
                        manifest = jobs.load_manifest(self.manifest_path)
                        if self.origin_sha256 is not None:
                            # The extracted length is authoritative even
                            # when the archive's metadata only estimated it.
                            manifest.payload_size = total
                            if manifest.origin_sha256 is None:
                                manifest.origin_path = self.origin_path
                                manifest.origin_size = self.origin_size
                                manifest.origin_sha256 = self.origin_sha256
                        if (
                            manifest.checkpoint_bytes == 0
                            and manifest.target_size != target_capacity
                        ):
                            # The detector reports capacity rounded to whole
                            # GB (size_gb) or as a volume size rather than the
                            # raw disk; with nothing written yet the exact
                            # IOCTL capacity is authoritative. Identity checks
                            # (source, fingerprint, options) still run below.
                            logger.info(
                                "UsbWriter: adopting exact drive size %d "
                                "(manifest recorded %d)",
                                target_capacity,
                                manifest.target_size,
                            )
                            manifest.target_size = target_capacity
                        manifest.validate_resume(
                            source_path=self.iso_path,
                            source_size=total,
                            source_sha256=source_digest,
                            target_fingerprint=self.target_fingerprint,
                            target_size=target_capacity,
                            options=options,
                            origin_path=self.origin_path,
                            origin_size=self.origin_size,
                            origin_sha256=self.origin_sha256,
                        )
                    else:
                        if self.resume:
                            raise ValueError(
                                "cannot resume: no saved job manifest was "
                                f"found at {self.manifest_path}"
                            )
                        manifest = jobs.JobManifest(
                            source_path=self.iso_path,
                            source_size=total,
                            source_sha256=source_digest,
                            target_fingerprint=self.target_fingerprint,
                            target_size=target_capacity,
                            options=options,
                            write_mode=self.write_mode,
                            filesystem=self.filesystem,
                            partition_scheme=self.partition_scheme,
                            state="writing",
                            payload_size=total,
                            origin_path=self.origin_path,
                            origin_size=self.origin_size,
                            origin_sha256=self.origin_sha256,
                        )
                        jobs.save_manifest(self.manifest_path, manifest)
                    saved = manifest.checkpoint_bytes
                    if 0 < saved < total:
                        # Align DOWN to the sector boundary for
                        # FILE_FLAG_NO_BUFFERING: a multiple of _SECTOR_SIZE
                        # is what the next read/write needs. The old
                        # `aligned <= 0 -> aligned = saved` fallback
                        # re-introduced an unaligned seek for checkpoints
                        # below one sector (0 < saved < 4096) - SetFilePointerEx
                        # accepts it, the subsequent I/O does not. Aligning
                        # down to 0 simply replays the first sector.
                        aligned = saved - (saved % self._SECTOR_SIZE)
                        # L02: drive and source must seek to the SAME offset,
                        # otherwise an unaligned checkpoint silently shifts
                        # the rest of the image.
                        self._seek_drive(handle, aligned)
                        source.seek(aligned)
                        source_written = aligned
                        self.note.emit(f"Resuming from byte {aligned:,}")
                    elif saved == total:
                        raise ValueError("cannot resume: job is already complete")

                # L03: gate checkpoints on an explicit threshold — one
                # durable save per CHECKPOINT_INTERVAL of source bytes —
                # instead of the fuzzy `source_written % interval <
                # chunk_size` modulo, which fired whenever the residue
                # landed inside one chunk (~80% of chunks at 8 MiB default).
                next_checkpoint = source_written + CHECKPOINT_INTERVAL
                while chunk := source.read(self.chunk_size):
                    if self._cancel_requested():
                        break
                    source_chunk_len = len(chunk)
                    chunk_start = time.perf_counter()
                    is_final = source_written + source_chunk_len == total
                    is_device = self.drive_path.upper().startswith("\\\\.\\")
                    if (
                        is_device
                        and is_final
                        and source_chunk_len % self._SECTOR_SIZE != 0
                    ):
                        tail_len = source_chunk_len % self._SECTOR_SIZE
                        prefix_len = source_chunk_len - tail_len
                        if prefix_len:
                            self._write_chunk(handle, chunk[:prefix_len])
                        handle = self._write_buffered_tail(
                            handle,
                            source_written + prefix_len,
                            chunk[prefix_len:],
                        )
                    else:
                        # FILE_FLAG_NO_BUFFERING requires sector-aligned writes.
                        # Preserve padded writes for aligned/raw and regular
                        # file targets; regular files are trimmed elsewhere.
                        if source_chunk_len % self._SECTOR_SIZE != 0:
                            pad = (
                                self._SECTOR_SIZE
                                - source_chunk_len % self._SECTOR_SIZE
                            )
                            chunk = chunk + b"\x00" * pad
                        self._write_chunk(handle, chunk)
                    durations.append(time.perf_counter() - chunk_start)
                    sizes.append(len(chunk))
                    source_written += source_chunk_len
                    if manifest is not None and source_written >= next_checkpoint:
                        manifest.checkpoint_bytes = source_written
                        jobs.save_manifest(self.manifest_path, manifest)
                        while next_checkpoint <= source_written:
                            next_checkpoint += CHECKPOINT_INTERVAL

                    window_bytes = sum(sizes)
                    window_time = sum(durations)
                    if window_time > 0 and window_bytes > 0:
                        bytes_per_sec = window_bytes / window_time
                        speed = bytes_per_sec / 1_000_000
                        remaining = (total - source_written) / bytes_per_sec
                    else:
                        speed = 0.0
                        remaining = 0.0

                    self.progress.emit(min(source_written / total * 100.0, 100.0))
                    self.speed_mbps.emit(speed)
                    self.written_bytes.emit(source_written)
                    self.eta_seconds.emit(int(remaining))
            if not self._cancel_requested():
                self.phase.emit("Flushing")
                self._flush(handle)
                if manifest is not None:
                    manifest.checkpoint_bytes = total
                    manifest.state = "written"
                    jobs.save_manifest(self.manifest_path, manifest)
                    try:
                        os.unlink(self.manifest_path)
                    except OSError:
                        pass
            elif manifest is not None:
                manifest.state = "resumable"
                manifest.error = "write cancelled"
                jobs.save_manifest(self.manifest_path, manifest)
        except _Cancelled:
            # B06: cancel fired inside write_bytes_retry's retry loop; the
            # bare _Cancelled is neither OSError nor ValueError, so it needs an
            # explicit handler (run()'s catch-all would otherwise report an
            # empty failure and leave the manifest stuck at state="writing").
            logger.info("UsbWriter._run_inner: write cancelled mid-retry")
            if manifest is not None and manifest.state != "written":
                manifest.state = "resumable"
                manifest.error = "write cancelled"
                try:
                    jobs.save_manifest(self.manifest_path, manifest)
                except OSError:
                    logger.exception("failed to save cancelled job manifest")
            self._finished = True
            self.done.emit(False, "cancelled")
            return
        except (OSError, ValueError) as exc:
            logger.exception("UsbWriter._run_inner: write failed")
            if manifest is not None and manifest.state != "written":
                manifest.state = "resumable"
                manifest.error = str(exc)
                try:
                    jobs.save_manifest(self.manifest_path, manifest)
                except OSError:
                    logger.exception("failed to save resumable job manifest")
            self._finished = True
            self.done.emit(False, str(exc))
            return
        finally:
            if handle is not None:
                kernel32().CloseHandle(handle)

        if self._cancel_requested():
            self._finished = True
            self.done.emit(False, "cancelled")
            return

    def _run_native(
        self,
        native_mod: Any,
        total: int,
        device_handle: int | None = None,
        byte_limit: int | None = None,
    ) -> None:
        """Raw write through the compiled native extension.

        The extension reads the source itself. For a physical device the
        already-open, identity-validated *device_handle* is passed through
        (RR-02) so the bytes go to exactly the device that was checked; for
        regular files the historical path-based open is kept. Progress is
        reported from the per-chunk callback.
        """
        written = 0
        durations: deque[float] = deque(maxlen=self.SPEED_WINDOW)
        sizes: deque[int] = deque(maxlen=self.SPEED_WINDOW)
        last_done = 0
        last_time: float | None = None

        def on_progress(done: int, size: int) -> None:
            nonlocal written, last_done, last_time
            if self._cancel_requested():
                raise _NativeCancel("cancelled")
            now = time.perf_counter()
            if last_time is not None:
                durations.append(now - last_time)
                sizes.append(done - last_done)
            last_done = done
            last_time = now
            written = done
            window_bytes = sum(sizes)
            window_time = sum(durations)
            if window_time > 0 and window_bytes > 0:
                bytes_per_sec = window_bytes / window_time
                speed = bytes_per_sec / 1_000_000
                remaining = (total - done) / bytes_per_sec
            else:
                speed = 0.0
                remaining = 0.0
            self.progress.emit(done / total * 100.0)
            self.speed_mbps.emit(speed)
            self.written_bytes.emit(done)
            self.eta_seconds.emit(int(remaining))

        self.phase.emit("Writing (native)")
        try:
            if device_handle is not None:
                native_kwargs = {"device_handle": device_handle}
                if byte_limit is not None:
                    native_kwargs["byte_limit"] = byte_limit
                written = native_mod.native_write(
                    self.iso_path,
                    self.drive_path,
                    self.chunk_size,
                    on_progress,
                    **native_kwargs,
                )
            else:
                written = native_mod.native_write(
                    self.iso_path, self.drive_path, self.chunk_size, on_progress
                )
            # B35: a short stream is a failed write, never a 100% one.  The
            # extension checks this too, but a stale .pyd may not.
            if written < total:
                raise OSError(
                    f"native write stopped short: {written} of {total} bytes"
                )
        except _NativeCancel:
            self._finished = True
            self.done.emit(False, "cancelled")
            return
        except OSError as exc:
            logger.exception("UsbWriter._run_native: IO error")
            self._finished = True
            self.done.emit(False, str(exc))
            return
        self.written_bytes.emit(written)
        self.progress.emit(100.0)
        self.speed_mbps.emit(0.0)
        self.eta_seconds.emit(0)

    def _verify_after_write(self, skip_source_iso: bool = False) -> None:
        """Read the drive back and compare it against the source image.

        Byte-compares when ``verify_sha256`` is set (mismatch offsets are
        reported); the read-back SHA-256 is always computed and unreadable
        sectors are reported when ``bad_block_scan`` is set. Progress is
        reported through the regular progress signals.
        """
        t_start = time.perf_counter()
        last_done = 0
        last_time = t_start

        def on_progress(done: int, total: int) -> None:
            nonlocal last_done, last_time
            self.progress.emit(done / total * 100.0)
            self.written_bytes.emit(done)
            self.total_bytes.emit(total)
            now = time.perf_counter()
            dt = now - last_time
            if dt >= 0.5:
                dd = done - last_done
                speed = dd / dt / 1_000_000 if dt > 0 else 0.0
                self.speed_mbps.emit(speed)
                if speed > 0:
                    remaining = (total - done) / speed / 1_000_000
                    self.eta_seconds.emit(int(remaining))
                last_done = done
                last_time = now

        self.phase.emit("Verifying")
        result = verify_mod.verify_device(
            self.drive_path,
            source_iso=None if skip_source_iso else (self.iso_path if self.verify_sha256 else None),
            chunk_size=self.chunk_size,
            retries=self.bad_block_retries,
            progress=on_progress,
            is_cancelled=self._cancel_requested,
            scan_full_drive=self.bad_block_scan,
        )
        if result["error"] == "cancelled" or self._cancel_requested():
            # The write itself completed; only the verification was
            # cancelled. Report it as cancelled so the UI does not present
            # a false success and does not write a "verified" history entry.
            self._finished = True
            self.verify_result.emit(False, "cancelled", result)
            self.done.emit(False, "cancelled")
            return
        message = self._verify_message(result)
        self.verify_result.emit(result["ok"], message, result)
        if not result["ok"]:
            # A failed verification is a failed flash. Consumers that only
            # listen to ``done`` must never see a (True, "") success
            # after the write-back check reported problems.
            self._finished = True
            self.done.emit(False, message)

    def _verify_message(self, result: dict[str, Any]) -> str:
        mismatches = len(result["mismatches"])
        bad = len(result["bad_sectors"])
        speed = result["speed_mbps"]
        if not result["ok"]:
            detail_parts = []
            if mismatches:
                detail_parts.append(f"{mismatches} mismatched region(s)")
            if bad:
                detail_parts.append(f"{bad} unreadable sector(s)")
            if not detail_parts:
                detail_parts.append(result["error"] or "verification failed")
            return (
                "verification failed: "
                + ", ".join(detail_parts)
                + f" (read-back at {speed:.1f} MB/s)"
            )
        return f"SHA-256 match, read-back at {speed:.1f} MB/s"
