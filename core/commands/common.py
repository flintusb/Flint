"""Shared helpers used by CLI command handlers."""

from typing import Any

from PyQt6.QtCore import QCoreApplication, QEventLoop

from core.cli_context import cli as _cli

_CANCEL_GRACE_SECONDS = 30.0

_APP: QCoreApplication | None = None

def _env_flag(name: str) -> bool:
    value = _cli.os.environ.get(name, "").strip().lower()
    return value in ("1", "true", "yes", "on")


def _missing(opts: dict[str, object], name: str, syntax: str) -> str | None:
    """Return a missing-required-option message when *name* was not supplied.

    Distinguishes a required flag being absent from the flag being given a
    value that does not exist (which the caller reports separately)."""
    if str(opts.get(name, "")).strip():
        return None
    return f"missing required option --{name} <{syntax}>"


def _interactive() -> bool:
    try:
        return bool(_cli.sys.stdin is not None and _cli.sys.stdin.isatty())
    except Exception:
        return False


def _prompt(prompt: str) -> str | None:
    """Read one line from the interactive terminal; None on failure."""
    if not _cli._interactive():
        return None
    try:
        _cli._eprint(prompt)
        line = input()
    except EOFError:
        return None
    except OSError:
        return None
    return line


def _detect_drives(detector: Any = None) -> list[dict[str, Any]]:
    if detector is None:
        from core.drives import DriveDetector

        detector = DriveDetector()
    return detector.list_removable_drives()  # type: ignore[no-any-return]


def _resolve_drive(
    spec: str, drives: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Match a drive by physical path, serial, or volume letter."""
    if not drives:
        return None
    lowered = spec.casefold()
    for drive in drives:
        # A-12: device paths are case-insensitive on Windows, exactly like
        # the serial and letter comparisons below.  A path copied from a
        # log in a different case must still resolve.
        if lowered == str(drive.get("physical_path") or "").casefold():
            return drive
        serial = (drive.get("serial") or "").casefold()
        if serial and serial == lowered:
            return drive
        letters = drive.get("letters") or (
            [drive["letter"]] if drive.get("letter") else []
        )
        if any(letter.casefold() == lowered.strip(":") for letter in letters):
            return drive
    return None


def _is_system_disk(
    drive: dict[str, Any], system_paths: set[str] | None = None
) -> bool:
    """Return True if *drive* hosts the running OS partition.

    *system_paths* lets a bulk caller (the fleet loop) reuse one detector's
    cached result instead of serialising a full identification per drive.
    ``None`` still means "identification failed", which fails closed.
    """
    if system_paths is None:
        from core.drives import DriveDetector

        system_paths = DriveDetector()._system_disk_paths()
    if system_paths is None:
        # Identification failed upstream. This is a guard for DESTRUCTIVE
        # operations: unknown must fail closed (treat as system disk and
        # refuse), exactly like DriveDetector's own B01 contract. A drive
        # that got here with an unresolvable system disk comes from
        # somewhere unusual — never raw-write it on a guess.
        _cli.logger.warning(
            "system disk unknown while checking %s; refusing destructive "
            "operation",
            drive.get("physical_path"),
        )
        return True
    lookup = {str(path).casefold() for path in system_paths}
    return str(drive.get("physical_path") or "").casefold() in lookup


def _drive_capacity(drive: dict[str, Any]) -> int:
    """Exact drive capacity in bytes (shared with the GUI)."""
    from core.preflight import drive_capacity

    return drive_capacity(drive)


def _payload_capacity_problem(
    payload: str, drive: dict[str, Any]
) -> str | None:
    """A-04: refuse a payload that cannot fit, using its extracted size."""
    from core.preflight import payload_capacity_problem

    return payload_capacity_problem(payload, drive)


def _fat32_preflight(
    image: str, filesystem: str, write_mode: str
) -> str | None:
    """A-07: fail before formatting when FAT32 cannot hold the payload."""
    from core.preflight import fat32_preflight

    return fat32_preflight(image, filesystem, write_mode)


def _check_fake_drive(drive: dict[str, Any], assume_yes: bool) -> int | None:
    """Non-destructively probe *drive* for counterfeit capacity.

    Returns an exit code when the drive appears fake and the user has not
    consented with ``--yes``; returns ``None`` to allow the operation.
    """
    from core.fake_detect import probe_capacity

    reported = _cli._drive_capacity(drive)
    if reported <= 0:
        return None
    _cli._eprint("probing drive for counterfeit capacity...")
    suspicious, msg = probe_capacity(drive["physical_path"], reported)
    if not suspicious:
        _cli._eprint(f"  {msg}")
        return None
    _cli._eprint(f"WARNING: {msg}")
    if assume_yes:
        _cli._eprint("proceeding anyway (--yes was given)")
        return None
    return _cli._result("fail", f"fake drive detected — {msg}", _cli.EXIT_USAGE)


def _source_on_target_error(image: str, drive: dict[str, Any]) -> str | None:
    """Why *image* may not be written to *drive*, or None when it is safe."""
    from core.preflight import source_on_target_error

    return source_on_target_error(image, drive)


def _serial_of(drive: dict[str, Any]) -> str:
    from core.preflight import serial_of

    return serial_of(drive)


def _identity_of(drive: dict[str, Any]) -> Any:
    """Confirmed drive identity passed to raw-device workers."""
    from core.identity import DriveIdentity

    return DriveIdentity.from_drive(drive)


def _drive_letters(drive: dict[str, Any]) -> list[str]:
    from core.preflight import drive_letters

    return drive_letters(drive)


def _display_letters(drive: dict[str, Any]) -> str:
    from core.preflight import display_letters

    return display_letters(drive)


def _record_flash_history(
    drive: dict[str, Any],
    image: str,
    *,
    started: float,
    ok: bool,
    verify: bool,
) -> None:
    """L07: append every CLI flash to audited history.

    Without this, `--skip-flashed` / the GUI's skip toggle could never see
    a stick flashed from the CLI (serial *and* physical-path matching both
    read history).  History is best-effort: a write that already happened
    must not fail because a log write did.
    """
    try:
        from core.history import append_audited_history, flash_report

        append_audited_history(
            flash_report(
                iso_name=_cli.os.path.basename(image),
                drive_model=str(
                    drive.get("model") or drive.get("name") or "unknown"
                ),
                duration_seconds=_cli.time.monotonic() - started,
                verified=bool(ok and verify),
                success=bool(ok),
                drive_serial=str(drive.get("serial") or "") or None,
                operation="flash",
                drive_path=str(drive.get("physical_path") or "") or None,
                iso_path=image,
            )
        )
    except Exception:
        _cli.logger.debug("failed to record flash history", exc_info=True)


def _require_confirm(
    drive: dict[str, Any], confirmed: str | None
) -> str | None:
    if not confirmed:
        return "this command destroys a drive: pass --confirm <full serial>"
    serial = _cli._serial_of(drive).casefold()
    if not serial:
        return "drive has no serial to confirm against"
    if confirmed.casefold() != serial:
        return (
            f"--confirm {confirmed!r} does not match the drive serial "
            f"{_cli._serial_of(drive)!r}"
        )
    return None


def _confirm_drive(
    drive: dict[str, Any],
    confirmed: str | None,
    *,
    assume_yes: bool = False,
) -> str | None:
    """Resolve destruction confirmation.

    ``--yes`` bypasses confirmation entirely. Otherwise ``--confirm`` wins;
    when missing and the terminal is interactive, prompt for the full serial.
    ``--quiet`` never prompts: it falls back to the non-interactive error so
    scripts cannot hang on an invisible ``input()`` read.
    """
    if confirmed and assume_yes:
        return "pass either --confirm <serial> or --yes, not both"
    if assume_yes:
        return None
    if confirmed:
        return _cli._require_confirm(drive, confirmed)
    if _cli._interactive() and not _cli._QUIET:
        serial = _cli._serial_of(drive)
        name = drive.get("model") or drive.get("name") or "unknown device"
        size = drive.get("size_gb", 0)
        letters = _cli._display_letters(drive)
        _cli._eprint(
            f"Drive: {name} "
            f"(serial={serial}, {size}GB, letters={letters})"
        )
        _cli._eprint("This will ERASE this drive and every existing file on it.")
        typed = _cli._prompt(f"Type the full serial '{serial}' to continue:")
        if typed is None:
            return "cancelled (no input)"
        return _cli._require_confirm(drive, typed.strip())
    return "this command destroys a drive: pass --confirm <full serial>"


def _arm_fleet_confirmation(
    confirmed: str | None,
    *,
    image_count: int,
    assume_yes: bool = False,
) -> str | None:
    """Fleet arming: --yes bypasses confirmation; otherwise ARM is required."""
    if confirmed and assume_yes:
        return "pass either --confirm ARM or --yes, not both"
    if assume_yes:
        return None
    if confirmed:
        if confirmed.strip().casefold() != "arm":
            return "--confirm must be the literal word ARM"
        return None
    if _cli._interactive() and not _cli._QUIET:
        _cli._eprint(
            f"Fleet: {image_count} image(s); all fitting drives will be erased."
        )
        _cli._eprint(
            "This will ERASE every fitting drive and every existing file on it."
        )
        typed = _cli._prompt("Type ARM to arm fleet mode:")
        if typed is None:
            return "cancelled (no input)"
        if typed.strip().casefold() != "arm":
            return "arming cancelled: input was not ARM"
        return None
    return "this destroys every fitting drive: pass --confirm ARM to arm"


def _ensure_app() -> QCoreApplication:
    """Return the process-wide ``QCoreApplication``, creating it on demand.

    Every ``QEventLoop`` needs an application object; commands dispatched
    through ``main()`` get one there, but helpers are also called directly
    (tests, embedded use), so the guarantee lives at the point of use."""
    app = _cli.QCoreApplication.instance()
    if app is None:
        _cli._APP = _cli.QCoreApplication([])
        app = _cli._APP
    return app


def _drain_after_cancel(
    worker: Any, loop: QEventLoop, outcome: dict[str, object]
) -> None:
    """Ctrl+C path: cancel the worker, then keep servicing its signals.

    The worker thread is asked to stop and its ``done`` emission is
    waited for (bounded by ``_CANCEL_GRACE_SECONDS``) so the caller can
    report a normal cancellation instead of abandoning a live thread.
    """
    cancel = getattr(worker, "cancel", None)
    if callable(cancel):
        try:
            cancel()
        except Exception:  # cancellation must not mask Ctrl+C
            pass
    _cli._eprint("interrupted - cancelling, waiting for the worker to stop...")
    deadline = _cli.time.monotonic() + _cli._CANCEL_GRACE_SECONDS
    while "ok" not in outcome and _cli.time.monotonic() < deadline:
        try:
            _cli.QCoreApplication.processEvents()
        except Exception:  # keep draining until the deadline
            pass
        _cli.time.sleep(0.05)
    if "ok" not in outcome:
        outcome["ok"] = False
        outcome["message"] = "cancelled"


def _run_worker(worker: Any) -> tuple[bool, str]:
    """Run a QThread worker to completion, streaming progress.

    Emits ``FLINT <pct> <speed>MB/s ETA <s>s`` on every worker signal and
    at 100% (or one NDJSON progress object per update with ``--json``);
    speed/ETA come from the worker's own signals when it provides them
    (writer/wipe/backup/clone), or are derived from reported bytes, or
    are reported as 0 / remaining-seconds when unavailable (verify).

    Ctrl+C during ``loop.exec()`` cancels the worker and waits (bounded)
    for it to report ``done`` instead of abandoning a running thread.
    """
    _cli._ensure_app()
    loop = _cli.QEventLoop()
    outcome: dict[str, object] = {}
    state: dict[str, float] = {
        "pct": 0.0,
        "speed": 0.0,
        "written": 0.0,
        "total": 0.0,
    }
    stated_at = _cli.time.monotonic()
    last_print = {"t": 0.0}

    def _emit() -> None:
        elapsed = max(_cli.time.monotonic() - stated_at, 1e-6)
        speed = state["speed"]
        eta = 0
        if speed <= 0 and state["total"] > 0 and state["written"] > 0:
            speed = state["written"] / 1_000_000 / elapsed
            remaining = state["total"] - state["written"]
            eta = int(remaining / 1_000_000 / speed) if speed > 0 else 0
        if _cli._JSON:
            _cli._emit_json(
                type="progress",
                pct=round(state["pct"], 1),
                speed=round(speed, 1),
                eta=eta,
                written=int(state["written"]),
                total=int(state["total"]),
            )
        else:
            bar = _cli._block_bar(state["pct"])
            _cli._eprint(f"FLINT {bar} {state['pct']:.1f}% {speed:.1f}MB/s ETA {eta}s")
        last_print["t"] = _cli.time.monotonic()

    def on_progress(pct: float) -> None:
        if pct >= 100.0 or (
            pct > state["pct"]
            and _cli.time.monotonic() - last_print["t"] >= 0.25
        ):
            state["pct"] = pct
            _emit()

    def on_speed(mbps: float) -> None:
        state["speed"] = mbps

    def on_written(n: int) -> None:
        state["written"] = float(n)

    def on_total(n: int) -> None:
        state["total"] = float(n)

    def on_warning(message: str) -> None:
        # Copy-complete warnings (e.g. post-copy TPM bypass failure) are
        # success outcomes carrying a diagnostic; remember them in case a
        # worker emits its warning separately from `done`.
        outcome["warning"] = message

    def on_done(ok: bool, message: str) -> None:
        outcome["ok"] = ok
        outcome["message"] = message
        loop.quit()

    worker.progress.connect(on_progress)
    speed_signal = getattr(worker, "speed_mbps", None)
    if speed_signal is not None:
        speed_signal.connect(on_speed)
    written_signal = getattr(worker, "written_bytes", None)
    if written_signal is not None:
        written_signal.connect(on_written)
    total_signal = getattr(worker, "total_bytes", None)
    if total_signal is not None:
        total_signal.connect(on_total)
    warning_signal = getattr(worker, "warning", None)
    if warning_signal is not None:
        warning_signal.connect(on_warning)
    worker.done.connect(on_done)
    worker.start()
    try:
        loop.exec()
    except KeyboardInterrupt:
        _cli._drain_after_cancel(worker, loop, outcome)
    wait = getattr(worker, "wait", None)
    if callable(wait):
        wait()
    ok = bool(outcome.get("ok", False))
    message = str(outcome.get("message", ""))
    if ok and not message and outcome.get("warning"):
        message = str(outcome["warning"])
    return ok, message


def _iso_digest(image: str) -> tuple[str | None, str | None]:
    from core.verify import compute_sha256

    _cli._eprint(f"hashing {image}...")
    ok, result = compute_sha256(image)
    if not ok:
        return None, result
    # Informational only: stderr keeps stdout a pure data stream, which
    # --json mode depends on.
    _cli._eprint(f"SHA256 {result}")
    return result, None


def _unsupported_compression(image: str) -> str | None:
    """Return a clear error when *image* is an archive we cannot extract.

    A compressed image must never be written raw, so an unsupported
    archive fails here — before any drive is selected, confirmed or
    touched — rather than being flashed byte-for-byte.
    """
    from core.decompress import COMPRESSED_EXTENSIONS, compressed_format

    fmt = compressed_format(image)
    if fmt is None:
        return None
    name = _cli.os.path.basename(image)
    if fmt not in COMPRESSED_EXTENSIONS:
        return (
            f"unsupported compression format {fmt} for {name} — "
            "supported archives are .zip, .gz, .xz and .zst"
        )
    if fmt == ".zst":
        try:
            import zstandard  # noqa: F401
        except ImportError:
            return (
                f"{name} is a .zst archive but the 'zstandard' package is "
                "not installed — run 'pip install zstandard' first "
                "(compressed images are never written raw)"
            )
    return None


def _is_backup_image(image: str) -> bool:
    """True when *image* is a Flint backup artifact (a raw disk image).

    ``core.backup`` produces a single ``.img`` file; the GUI names it
    ``flint-backup-%Y%m%d-%H%M%S.img``. Both markers select raw writing
    below, so a restore can never fall into the file-copy path.
    """
    name = _cli.os.path.basename(image).lower()
    if name.startswith("flint-backup-"):
        return True
    return _cli.os.path.splitext(name)[1] == ".img"


def _effective_write_mode(opts: dict[str, object], image: str) -> str:
    """Write mode actually used for *image*.

    ``auto`` (the default) normally falls through to
    ``diskpart.resolve_write_mode``'s detection inside the writer; a
    Flint backup is a raw disk image, so ``auto`` resolves to ``dd`` for
    it instead of letting auto-detection pick file-copy. An explicitly
    requested mode is always honoured.
    """
    mode = str(opts.get("write-mode", "auto") or "auto").strip()
    if mode.lower() in ("", "auto") and _cli._is_backup_image(image):
        return "dd"
    return mode


def _bypass_tpm_error(opts: dict[str, object], images: list[str]) -> str | None:
    """Fail fast when ``--bypass-tpm`` cannot take effect.

    ``patch_boot_wim_on_usb`` is only reachable from the file-copy write
    path, so requesting the bypass for an image that would be written raw
    (hybrid image, ``--write-mode dd``, backup image, ...) is a usage
    error instead of a silent no-op.
    """
    if not opts.get("bypass-tpm"):
        return None
    from core.decompress import is_compressed
    from core.diskpart import resolve_write_mode
    from core.iso import has_boot_wim
    from core.tpm_bypass import preflight_error

    for image in images:
        if is_compressed(image):
            # The container says nothing about the payload's format; the
            # check runs again on the extracted file before it is written.
            continue
        try:
            effective = resolve_write_mode(
                _cli._effective_write_mode(opts, image), image
            )
        except Exception:
            _cli.logger.debug(
                "could not resolve write mode for %s", image, exc_info=True
            )
            continue
        if effective != "filecopy":
            return (
                "--bypass-tpm only takes effect in file-copy mode, but "
                f"{_cli.os.path.basename(image)} would be written as "
                f"'{effective}' — pass --write-mode filecopy (hybrid images "
                "and backup images always write raw)"
            )
        if not has_boot_wim(image):
            return (
                f"{_cli.os.path.basename(image)} has no sources\\boot.wim — "
                "--bypass-tpm only works on Windows Setup media"
            )
    problem = preflight_error()
    if problem:
        return problem
    return None


def _check_sidecar(image: str) -> int | None:
    """Enforce a ``<image>.sha256`` sidecar before flashing.

    Absent sidecar → no check. Present sidecar → it must parse *and*
    match the image digest; unreadable/unparsable or mismatched sidecars
    abort with a RESULT line before the drive is touched.
    """
    from core.checksum import find_sidecar, sidecar_digest

    sidecar = find_sidecar(image)
    if sidecar is None:
        return None
    # E: pass the image name so a sidecar listing several files cannot
    # hand this image another file's digest.
    ok, expected = sidecar_digest(sidecar, _cli.os.path.basename(image))
    if not ok:
        return _cli._result("fail", f"sidecar check failed: {expected}", _cli.EXIT_USAGE)
    digest, hash_error = _cli._iso_digest(image)
    if digest is None:
        return _cli._result(
            "fail", hash_error or "image hashing failed", _cli.EXIT_FAIL
        )
    if digest.lower() != expected.lower():
        return _cli._result(
            "fail",
            f"{_cli.os.path.basename(image)} does not match {sidecar.name} "
            f"(sha256 {digest[:12]}\u2026 != {expected[:12]}\u2026)",
            _cli.EXIT_FAIL,
        )
    _cli._eprint(f"sidecar checksum OK ({sidecar.name})")
    return None


def _prepare_images(images: list[str]) -> int | None:
    """Fail fast when any image in *images* cannot be written.

    Reports an unsupported archive (B04) or a failing ``<image>.sha256``
    sidecar (B11) for the first offender, before anything is touched.
    """
    for image in images:
        error = _cli._unsupported_compression(image)
        if error:
            return _cli._result("fail", error, _cli.EXIT_USAGE)
        rejected = _cli._check_sidecar(image)
        if rejected is not None:
            return rejected
    return None


def _drives_json(drives: list[dict[str, Any]]) -> list[dict[str, object]]:
    return [
        {
            "index": index,
            "name": drive.get("name") or drive.get("model") or "unknown device",
            "serial": _cli._serial_of(drive),
            "size_gb": drive.get("size_gb", 0),
            "size_bytes": _cli._drive_capacity(drive),
            "letters": drive.get("letters")
            or ([drive["letter"]] if drive.get("letter") else []),
            "path": drive.get("physical_path"),
        }
        for index, drive in enumerate(drives, 1)
    ]


def _copy_to_clipboard(text: str) -> None:
    """Copy text to the Windows clipboard via PowerShell.

    Capped at 15 s: PowerShell startup plus ``Set-Clipboard``. Without the
    cap a wedged child hung `flint report` forever after the report itself
    had already been printed.
    """
    try:
        _cli.subprocess.run(
            [_cli._POWERSHELL, "-NoProfile", "-Command", f"Set-Clipboard -Value '{text.replace(chr(39), chr(39)*2)}'"],
            capture_output=True,
            check=False,
            timeout=15,
        )
        _cli._eprint("report copied to clipboard")
    except (OSError, _cli.subprocess.TimeoutExpired):
        pass

__all__ = ['_APP', '_CANCEL_GRACE_SECONDS', '_arm_fleet_confirmation', '_bypass_tpm_error', '_check_fake_drive', '_check_sidecar', '_confirm_drive', '_copy_to_clipboard', '_detect_drives', '_display_letters', '_drain_after_cancel', '_drive_capacity', '_drive_letters', '_drives_json', '_effective_write_mode', '_ensure_app', '_env_flag', '_fat32_preflight', '_identity_of', '_interactive', '_is_backup_image', '_is_system_disk', '_iso_digest', '_missing', '_payload_capacity_problem', '_prepare_images', '_prompt', '_record_flash_history', '_require_confirm', '_resolve_drive', '_run_worker', '_serial_of', '_source_on_target_error', '_unsupported_compression']
