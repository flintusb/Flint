"""CLI handlers for write operations."""

from typing import Any

from core.cli_context import cli as _cli


def _cmd_flash(opts: dict[str, object]) -> int:
    from core.decompress import compressed_format, decompress_image, is_compressed
    from core.writer import UsbWriter

    missing = _cli._missing(opts, "image", "file")
    if missing:
        return _cli._result("fail", missing, _cli.EXIT_USAGE)
    image = str(opts.get("image", ""))
    if not _cli.os.path.isfile(image):
        return _cli._result("fail", f"--image file not found: {image}", _cli.EXIT_USAGE)
    missing = _cli._missing(opts, "drive", "serial|letter|path")
    if missing:
        return _cli._result("fail", missing, _cli.EXIT_USAGE)
    rejected = _cli._prepare_images([image])
    if rejected is not None:
        return rejected
    compressed = is_compressed(image)
    # L13: a bypass that can never patch the image must fail here rather
    # than be accepted and silently ignored. Archives are skipped (the
    # payload is re-checked once it has been extracted).
    bypass_error = _cli._bypass_tpm_error(opts, [image])
    if bypass_error:
        return _cli._result("fail", bypass_error, _cli.EXIT_USAGE)
    drives = _cli._detect_drives()
    drive = _cli._resolve_drive(str(opts.get("drive", "")), drives)
    if drive is None:
        if _cli._JSON:
            # Keep the NDJSON contract intact: the drive list is emitted as
            # one JSON object, never as raw text lines.
            _cli._emit_json(type="drives", drives=_cli._drives_json(drives))
        else:
            _cli._eprint("drive not found; detected drives:")
            for d in drives:
                _cli._eprint(
                    f"  serial={_cli._serial_of(d)!r} "
                    f"path={d.get('physical_path')} "
                    f"letters={d.get('letters')}"
                )
        return _cli._result(
            "fail",
            "drive not found — run 'flint list' to see available drives",
            _cli.EXIT_USAGE,
        )
    if _cli._is_system_disk(drive):
        return _cli._result(
            "fail",
            "refusing to flash the system disk (the OS is running from this drive)",
            _cli.EXIT_USAGE,
        )
    issue = _cli._confirm_drive(
        drive,
        str(opts.get("confirm", "")),
        assume_yes=bool(opts.get("yes")),
    )
    if issue:
        return _cli._result("fail", issue, _cli.EXIT_USAGE)
    problem = _cli._source_on_target_error(image, drive)
    if problem:
        return _cli._result("fail", problem, _cli.EXIT_USAGE)
    if opts.get("check-fake"):
        denied = _cli._check_fake_drive(drive, bool(opts.get("yes")))
        if denied is not None:
            return denied
    if opts.get("dry-run"):
        image_size = _cli.os.path.getsize(image)
        _cli._eprint("DRY RUN — would flash:")
        _cli._eprint(f"  image: {image} ({image_size:,} bytes)")
        if compressed:
            _cli._eprint(
                f"  compressed: {compressed_format(image)} "
                "— will be decompressed to a temp file first"
            )
        _cli._eprint(f"  drive: {drive.get('model') or drive.get('name')} ({drive['physical_path']})")
        _cli._eprint(f"  serial: {_cli._serial_of(drive)}")
        _cli._eprint(f"  letters: {_cli._display_letters(drive)}")
        _cli._eprint(f"  verify: {bool(opts.get('verify')) or _cli._env_flag('FLINT_VERIFY')}")
        _cli._eprint(f"  bypass-tpm: {bool(opts.get('bypass-tpm'))}")
        _cli._eprint(f"  partition-scheme: {opts.get('partition-scheme', 'auto')}")
        _cli._eprint(f"  filesystem: {opts.get('filesystem', 'fat32')}")
        _cli._eprint(f"  write-mode: {_cli._effective_write_mode(opts, image)}")
        _cli._eprint(f"  resume: {bool(opts.get('resume'))}")
        return _cli._result("ok", "dry run — no changes made", _cli.EXIT_OK)
    verify = bool(opts.get("verify")) or _cli._env_flag("FLINT_VERIFY")
    warning_message = ""
    with _cli.ExitStack() as stack:
        # B04: an archive is never written raw — extract it to a temp file,
        # flash the extracted payload and let the context manager delete it.
        try:
            write_image = stack.enter_context(decompress_image(image))
        except Exception as exc:  # report, never raw-write it
            return _cli._result(
                "fail",
                f"could not decompress {_cli.os.path.basename(image)}: {exc}",
                _cli.EXIT_FAIL,
            )
        if write_image != image:
            _cli._eprint(
                f"decompressed {_cli.os.path.basename(image)} -> "
                f"{_cli.os.path.basename(write_image)}"
            )
            bypass_error = _cli._bypass_tpm_error(opts, [write_image])
            if bypass_error:
                return _cli._result("fail", bypass_error, _cli.EXIT_USAGE)
        write_mode = _cli._effective_write_mode(opts, write_image)
        if str(write_mode).strip().lower() in (
            "filecopy",
            "file-copy",
            "file copy",
        ):
            from core.diskpart import resolve_write_mode

            try:
                if resolve_write_mode(write_mode, write_image) != "filecopy":
                    _cli._eprint(
                        "note: hybrid image detected \u2014 writing raw (DD); "
                        "file copy was ignored to preserve the boot record"
                    )
            except Exception:
                _cli.logger.debug(
                    "could not resolve write mode for hybrid note",
                    exc_info=True,
                )
        filesystem = str(opts.get("filesystem", "fat32"))
        fat32_problem = _cli._fat32_preflight(write_image, filesystem, write_mode)
        if fat32_problem:
            return _cli._result("fail", fat32_problem, _cli.EXIT_USAGE)
        problem = _cli._payload_capacity_problem(write_image, drive)
        if problem:
            return _cli._result("fail", problem, _cli.EXIT_USAGE)
        # A-05: a compressed image is extracted to a disposable directory,
        # so the resume manifest must live beside the archive and validate
        # the archive's identity, not the temp payload path.
        manifest_path: str | None = None
        origin_path: str | None = None
        origin_size: int | None = None
        origin_sha256: str | None = None
        if compressed and bool(opts.get("resume")):
            from core.jobs import source_sha256

            manifest_path = image + ".flint_job.json"
            origin_path = image
            origin_size = _cli.os.path.getsize(image)
            origin_sha256 = source_sha256(image)
        letters = drive.get("letters") or (
            [drive["letter"]] if drive.get("letter") else []
        )
        worker = UsbWriter(
            write_image,
            drive["physical_path"],
            letters=letters,
            partition_scheme=str(opts.get("partition-scheme", "auto")),
            filesystem=filesystem,
            write_mode=write_mode,
            verify_after_write=verify,
            resume=bool(opts.get("resume")),
            bypass_tpm=bool(opts.get("bypass-tpm")),
            target_fingerprint=str(
                drive.get("serial") or drive.get("physical_path")
            ),
            target_identity=_cli._identity_of(drive),
            manifest_path=manifest_path,
            origin_path=origin_path,
            origin_size=origin_size,
            origin_sha256=origin_sha256,
        )
        started = _cli.time.monotonic()
        ok, message = _cli._run_worker(worker)
        _cli._record_flash_history(
            drive,
            image,
            started=started,
            ok=ok,
            verify=verify and not message,
        )
        if not ok:
            return _cli._result(
                "canceled" if message == "cancelled" else "fail",
                message,
                _cli.EXIT_CANCELLED if message == "cancelled" else _cli.EXIT_FAIL,
            )
        warning_message = message
    if opts.get("copy-report"):
        _cli._copy_to_clipboard(f"Flint flash: {_cli.os.path.basename(image)} -> {_cli._serial_of(drive)}")
    if warning_message:
        # The copy itself succeeded; only an optional post-copy step (TPM
        # bypass) needs attention. This is a copy-complete warning, not a
        # failed or resumable flash.
        return _cli._result("warning", warning_message, _cli.EXIT_OK)
    # L08: exactly one read-back pass. When verify was requested the writer
    # already read the drive back and reported a failure as a failed flash,
    # so a second VerifyWorker pass would only double the work.
    if not verify:
        return _cli._result("ok", "flashed", _cli.EXIT_OK)
    return _cli._result("ok", "flashed and verified", _cli.EXIT_OK)


def _cmd_bypass_tpm(opts: dict[str, object]) -> int:
    """Retry the TPM bypass patch on an already-written Windows USB drive."""
    from core.tpm_bypass import (
        TpmBypassError,
        patch_boot_wim_on_usb,
        preflight_error,
    )

    missing = _cli._missing(opts, "drive", "serial|letter|path")
    if missing:
        return _cli._result("fail", missing, _cli.EXIT_USAGE)
    problem = preflight_error()
    if problem:
        return _cli._result("fail", problem, _cli.EXIT_USAGE)
    drives = _cli._detect_drives()
    drive = _cli._resolve_drive(str(opts.get("drive", "")), drives)
    if drive is None:
        return _cli._result(
            "fail",
            "drive not found \u2014 run 'flint list' to see available drives",
            _cli.EXIT_USAGE,
        )
    if _cli._is_system_disk(drive):
        return _cli._result(
            "fail",
            "refusing to modify the system disk (the OS is running from this drive)",
            _cli.EXIT_USAGE,
        )
    raw_letters = drive.get("letters") or (
        [drive["letter"]] if drive.get("letter") else []
    )
    letters = [
        str(letter).strip().rstrip(":\\/").upper()
        for letter in raw_letters
        if str(letter).strip()
    ]
    letters = [letter for letter in letters if letter]
    if not letters:
        return _cli._result(
            "fail",
            "drive has no mounted volume letter \u2014 cannot locate "
            "sources\\boot.wim",
            _cli.EXIT_USAGE,
        )
    letter = next(
        (
            candidate
            for candidate in letters
            if _cli.os.path.isfile(
                f"{candidate}:\\sources\\boot.wim"
            )
        ),
        None,
    )
    if letter is None:
        return _cli._result(
            "fail",
            f"sources\\boot.wim not found on {letters[0]}: \u2014 "
            "this drive is not Windows Setup media",
            _cli.EXIT_FAIL,
        )
    try:
        patch_boot_wim_on_usb(letter)
    except TpmBypassError as exc:
        return _cli._result("fail", str(exc), _cli.EXIT_FAIL)
    return _cli._result(
        "ok",
        f"TPM bypass applied to sources\\boot.wim on {letter}:",
        _cli.EXIT_OK,
    )


def _cmd_wipe(opts: dict[str, object]) -> int:
    from core.wipe import WIPE_METHODS, WipeWorker

    missing = _cli._missing(opts, "drive", "serial|letter|path")
    if missing:
        return _cli._result("fail", missing, _cli.EXIT_USAGE)
    drives = _cli._detect_drives()
    drive = _cli._resolve_drive(str(opts.get("drive", "")), drives)
    if drive is None:
        return _cli._result(
            "fail",
            "drive not found — run 'flint list' to see available drives",
            _cli.EXIT_USAGE,
        )
    if _cli._is_system_disk(drive):
        return _cli._result(
            "fail",
            "refusing to wipe the system disk (the OS is running from this drive)",
            _cli.EXIT_USAGE,
        )
    # Validation first, dry-run second: a dry run must not print (or accept)
    # a method the real run would reject.  A-11: validate before the
    # destructive confirmation too, so an invalid --method never asks the
    # operator to type a serial for an operation that cannot run.
    method = str(opts.get("method", "zero")).lower()
    if method not in WIPE_METHODS:
        return _cli._result(
            "fail", f"--method must be one of {', '.join(WIPE_METHODS)}", _cli.EXIT_USAGE
        )
    issue = _cli._confirm_drive(
        drive,
        str(opts.get("confirm", "")),
        assume_yes=bool(opts.get("yes")),
    )
    if issue:
        return _cli._result("fail", issue, _cli.EXIT_USAGE)
    if opts.get("dry-run"):
        _cli._eprint("DRY RUN — would wipe:")
        _cli._eprint(f"  drive: {drive.get('model') or drive.get('name')} ({drive['physical_path']})")
        _cli._eprint(f"  serial: {_cli._serial_of(drive)}")
        _cli._eprint(f"  method: {method}")
        return _cli._result("ok", "dry run — no changes made", _cli.EXIT_OK)
    letters = drive.get("letters") or (
        [drive["letter"]] if drive.get("letter") else []
    )
    worker = WipeWorker(
        drive["physical_path"],
        letters,
        method=method,
        target_identity=_cli._identity_of(drive),
    )
    wipe_verify: tuple[bool, str] | None = None

    def _record_verify(ok: bool, detail: str) -> None:
        nonlocal wipe_verify
        wipe_verify = (ok, detail)

    worker.verified.connect(_record_verify)
    started = _cli.time.monotonic()
    ok, message = _cli._run_worker(worker)
    # A destructive CLI wipe belongs in the audit history exactly like the
    # GUI's wipe and the CLI flash/backup/clone records. Best effort: the
    # wipe already happened, a failed log write must not turn it into a
    # failure.
    try:
        from core.history import append_audited_history

        append_audited_history(
            {
                "timestamp": _cli.datetime.now()
                .astimezone()
                .isoformat(timespec="seconds"),
                "operation": "wipe",
                "success": bool(ok),
                "iso": "\u2014 wipe \u2014",
                "drive": drive.get("model") or drive.get("name") or "unknown",
                "drive_serial": _cli._serial_of(drive),
                "physical_path": drive.get("physical_path"),
                "duration": round(_cli.time.monotonic() - started, 1),
                "verified": bool(wipe_verify and wipe_verify[0]),
                "wipe_verified": wipe_verify[1] if wipe_verify else "not run",
                "error": None if ok else message,
            }
        )
    except Exception:
        _cli.logger.debug("failed to record wipe history", exc_info=True)
    if not ok:
        return _cli._result(
            "canceled" if message == "cancelled" else "fail",
            message,
            _cli.EXIT_CANCELLED if message == "cancelled" else _cli.EXIT_FAIL,
        )
    return _cli._result("ok", f"wiped ({method})", _cli.EXIT_OK)


def parse_queue_file(
    queue_file: str,
    *,
    base_dir: str | None = None,
) -> tuple[list[str], list[str]]:
    images: list[str] = []
    warnings: list[str] = []
    try:
        with open(queue_file, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                line = line.lstrip("\ufeff")
                if not line:
                    continue
                if line.startswith("#"):
                    # Full-line comment: documented as allowed, and never a
                    # path. It used to fall through to the isfile() check
                    # and emit a bogus "queue item not found" warning.
                    continue
                line = line.strip('"').strip("'")
                if not line:
                    continue
                line = line.split(" #")[0].strip()
                if not line:
                    continue
                if not _cli.os.path.isabs(line):
                    line = _cli.os.path.normpath(_cli.os.path.join(base_dir or "", line))
                if not _cli.os.path.isfile(line):
                    warnings.append(f"queue item not found: {line}")
                    continue
                images.append(line)
    except OSError as exc:
        warnings.append(f"could not read queue: {exc}")
    return images, warnings


def _cmd_queue(opts: dict[str, object]) -> int:
    """Flash every image listed in a file (one per line, # comments
    allowed) to the same drive, stopping on the first failure."""
    from core.decompress import decompress_image
    from core.writer import UsbWriter

    missing = _cli._missing(opts, "file", "file")
    if missing:
        return _cli._result("fail", missing, _cli.EXIT_USAGE)
    queue_file = str(opts.get("file", ""))
    if not _cli.os.path.isfile(queue_file):
        return _cli._result("fail", f"--file not found: {queue_file}", _cli.EXIT_USAGE)
    base_dir = _cli.os.path.dirname(_cli.os.path.abspath(queue_file))
    images, warnings = _cli.parse_queue_file(queue_file, base_dir=base_dir)
    for w in warnings:
        _cli._eprint(f"  warning: {w}")
    if not images:
        return _cli._result("fail", "queue file has no valid images", _cli.EXIT_USAGE)
    rejected = _cli._prepare_images(images)
    if rejected is not None:
        return rejected
    bypass_error = _cli._bypass_tpm_error(opts, images)
    if bypass_error:
        return _cli._result("fail", bypass_error, _cli.EXIT_USAGE)
    missing = _cli._missing(opts, "drive", "serial|letter|path")
    if missing:
        return _cli._result("fail", missing, _cli.EXIT_USAGE)
    drives = _cli._detect_drives()
    drive = _cli._resolve_drive(str(opts.get("drive", "")), drives)
    if drive is None:
        return _cli._result(
            "fail",
            "drive not found — run 'flint list' to see available drives",
            _cli.EXIT_USAGE,
        )
    # A-03: the same defense-in-depth refusal as flash/wipe/deploy. The
    # detector normally excludes the OS disk, but --yes must never turn a
    # misclassified record into a wiped system drive.
    if _cli._is_system_disk(drive):
        return _cli._result(
            "fail",
            "refusing to write the system disk (the OS is running from this drive)",
            _cli.EXIT_USAGE,
        )
    issue = _cli._confirm_drive(
        drive,
        str(opts.get("confirm", "")),
        assume_yes=bool(opts.get("yes")),
    )
    if issue:
        return _cli._result("fail", issue, _cli.EXIT_USAGE)
    for queued in images:
        problem = _cli._source_on_target_error(queued, drive)
        if problem:
            return _cli._result("fail", problem, _cli.EXIT_USAGE)
    letters = drive.get("letters") or (
        [drive["letter"]] if drive.get("letter") else []
    )
    verify = bool(opts.get("verify")) or _cli._env_flag("FLINT_VERIFY")
    bypass_tpm = bool(opts.get("bypass-tpm"))
    filesystem = str(opts.get("filesystem", "fat32"))
    partition_scheme = str(opts.get("partition-scheme", "auto"))
    if opts.get("dry-run"):
        _cli._eprint("DRY RUN — would flash queue:")
        _cli._eprint(f"  drive: {drive.get('model') or drive.get('name')} ({drive['physical_path']})")
        _cli._eprint(f"  serial: {_cli._serial_of(drive)}")
        _cli._eprint(f"  images: {len(images)}")
        for i, img in enumerate(images, 1):
            _cli._eprint(f"    {i}. {img} [{_cli._effective_write_mode(opts, img)}]")
        _cli._eprint(f"  verify: {verify}")
        _cli._eprint(f"  bypass-tpm: {bypass_tpm}")
        _cli._eprint(f"  partition-scheme: {partition_scheme}")
        _cli._eprint(f"  filesystem: {filesystem}")
        return _cli._result("ok", "dry run — no changes made", _cli.EXIT_OK)
    queue_warnings: list[str] = []
    for index, image in enumerate(images, 1):
        _cli._eprint(f"--- queue {index}/{len(images)}: {_cli.os.path.basename(image)}")
        # B04: each archive is extracted right before its own write and the
        # temp file is deleted before the next image starts.
        with _cli.ExitStack() as stack:
            try:
                write_image = stack.enter_context(decompress_image(image))
            except Exception as exc:  # never raw-write an archive
                return _cli._result(
                    "fail",
                    f"could not decompress {_cli.os.path.basename(image)}: {exc}",
                    _cli.EXIT_FAIL,
                )
            bypass_error = _cli._bypass_tpm_error(opts, [write_image])
            if bypass_error:
                return _cli._result("fail", bypass_error, _cli.EXIT_USAGE)
            write_mode = _cli._effective_write_mode(opts, write_image)
            # A-04/A-07: the authoritative checks run on the extracted
            # payload, before the writer can partition or format the drive.
            problem = _cli._payload_capacity_problem(write_image, drive)
            if problem:
                return _cli._result("fail", problem, _cli.EXIT_USAGE)
            fat32_problem = _cli._fat32_preflight(
                write_image, filesystem, write_mode
            )
            if fat32_problem:
                return _cli._result("fail", fat32_problem, _cli.EXIT_USAGE)
            worker = UsbWriter(
                write_image,
                drive["physical_path"],
                letters=letters,
                partition_scheme=partition_scheme,
                filesystem=filesystem,
                write_mode=write_mode,
                verify_after_write=verify,
                bypass_tpm=bypass_tpm,
                target_identity=_cli._identity_of(drive),
            )
            started = _cli.time.monotonic()
            ok, message = _cli._run_worker(worker)
            _cli._record_flash_history(
                drive,
                image,
                started=started,
                ok=ok,
                verify=verify and not message,
            )
        if not ok:
            return _cli._result(
                "canceled" if message == "cancelled" else "fail",
                f"queue stopped at {image} ({message})",
                _cli.EXIT_CANCELLED if message == "cancelled" else _cli.EXIT_FAIL,
            )
        if message:
            queue_warnings.append(f"{_cli.os.path.basename(image)}: {message}")
    if queue_warnings:
        return _cli._result(
            "warning",
            f"queue complete ({len(images)} images) with warnings: "
            + "; ".join(queue_warnings),
            _cli.EXIT_OK,
        )
    return _cli._result("ok", f"queue complete ({len(images)} images)", _cli.EXIT_OK)


def _cmd_flash_all(opts: dict[str, object]) -> int:
    """Fleet mode: flash every queued image to every drive that is (or
    becomes) plugged in until the time budget expires. The session uses
    the same policy as the GUI's fleet mode (core.fleet): skipped drives
    never re-flash, non-fitting drives are passed over, a failed flash
    aborts immediately, Ctrl+C between flashes cancels."""
    from core.decompress import decompress_image, is_compressed, payload_size
    from core.fleet import FleetSession, pick_candidate
    from core.writer import UsbWriter

    raw_images = opts.get("images")
    images = [str(i) for i in raw_images] if isinstance(raw_images, list) else []
    if not images:
        return _cli._result(
            "fail",
            "flash-all requires at least one --image <file>",
            _cli.EXIT_USAGE,
        )
    # B5: the same file listed twice was treated as two distinct images, so
    # the campaign assigned it two slots per stick, exhausted them on a
    # single drive and then sat on the full --timeout (3600s by default)
    # before reporting success.  Reject it while it is still a usage error.
    seen: dict[str, str] = {}
    for image in images:
        key = _cli.os.path.normcase(_cli.os.path.abspath(image))
        if key in seen:
            return _cli._result(
                "fail",
                f"duplicate --image: {image} (already given as {seen[key]})",
                _cli.EXIT_USAGE,
            )
        seen[key] = image
    for image in images:
        if not _cli.os.path.isfile(image):
            return _cli._result("fail", f"--image file not found: {image}", _cli.EXIT_USAGE)
    rejected = _cli._prepare_images(images)
    if rejected is not None:
        return rejected
    bypass_error = _cli._bypass_tpm_error(opts, images)
    if bypass_error:
        return _cli._result("fail", bypass_error, _cli.EXIT_USAGE)
    issue = _cli._arm_fleet_confirmation(
        str(opts.get("confirm", "")) if opts.get("confirm") else None,
        image_count=len(images),
        assume_yes=bool(opts.get("yes")),
    )
    if issue:
        return _cli._result("fail", issue, _cli.EXIT_USAGE)
    try:
        budget = int(str(opts.get("timeout", "3600")))
    except ValueError:
        return _cli._result("fail", "--timeout must be a number of seconds", _cli.EXIT_USAGE)
    if budget <= 0:
        return _cli._result("fail", "--timeout must be positive", _cli.EXIT_USAGE)
    try:
        parallel = int(str(opts.get("parallel", "1")))
    except ValueError:
        return _cli._result("fail", "--parallel must be a number from 1 to 8", _cli.EXIT_USAGE)
    if not 1 <= parallel <= 8:
        return _cli._result("fail", "--parallel must be a number from 1 to 8", _cli.EXIT_USAGE)

    session = FleetSession(images=images)
    fleet_warnings: list[str] = []
    skip = bool(opts.get("skip-flashed"))
    verify = bool(opts.get("verify")) or _cli._env_flag("FLINT_VERIFY")
    filesystem = str(opts.get("filesystem", "fat32"))
    partition_scheme = str(opts.get("partition-scheme", "auto"))
    if opts.get("dry-run"):
        _cli._eprint("DRY RUN — would flash fleet:")
        _cli._eprint(f"  images: {len(images)}")
        for i, img in enumerate(images, 1):
            _cli._eprint(f"    {i}. {img} [{_cli._effective_write_mode(opts, img)}]")
        _cli._eprint(f"  timeout: {budget}s")
        _cli._eprint(f"  skip-flashed: {skip}")
        _cli._eprint(f"  parallel: {parallel}")
        _cli._eprint(f"  verify: {verify}")
        _cli._eprint(f"  bypass-tpm: {bool(opts.get('bypass-tpm'))}")
        _cli._eprint(f"  partition-scheme: {partition_scheme}")
        _cli._eprint(f"  filesystem: {filesystem}")
        return _cli._result("ok", "dry run — no changes made", _cli.EXIT_OK)
    _cli._eprint(
        f"fleet armed: {len(session.images)} image(s); flashing every "
        f"fitting drive until {budget}s pass"
    )
    from core.drives import DriveDetector

    detector = DriveDetector()
    end = _cli.time.monotonic() + budget
    try:
        while _cli.time.monotonic() < end:
            drives = _cli._detect_drives(detector)
            # A-03: fleet mode must refuse the system disk even if a custom
            # or misclassified drive source hands it over. One detector
            # result is shared by every candidate in this tick; an unknown
            # identification fails closed instead of flashing on a guess.
            system_paths = detector._system_disk_paths()
            if system_paths is None:
                return _cli._result(
                    "fail",
                    "system disk could not be identified; refusing fleet mode",
                    _cli.EXIT_FAIL,
                )
            drives = [
                drive
                for drive in drives
                if not _cli._is_system_disk(drive, system_paths)
            ]
            # L11: every fleet honours --parallel, not only single-image
            # ones — one campaign job per target drive.
            if parallel > 1:
                from core.campaigns import Campaign, CampaignJob, CampaignRunner
                from core.fleet import drive_fingerprint
                from core.jobs import JobManifest, save_manifest, source_sha256
                from core.paths import APP_DIR

                candidates: list[dict[str, Any]] = []
                available = list(drives)
                while len(candidates) < parallel:
                    candidate = pick_candidate(
                        available,
                        session,
                        now=_cli.time.monotonic(),
                        skip_flashed=skip,
                    )
                    if candidate is None:
                        break
                    candidates.append(candidate)
                    fingerprint = drive_fingerprint(candidate)
                    available = [
                        drive
                        for drive in available
                        if drive_fingerprint(drive) != fingerprint
                    ]
                if candidates:
                    # L11: one job per target drive. The job flashes every
                    # queued image in order, so --parallel fans the fleet
                    # out across drives and never runs two writers on one
                    # drive. The manifest tracks the first image (the job's
                    # bookkeeping source); the rest ride along in the job.
                    image = session.images[0]
                    image_size = _cli.os.path.getsize(image)
                    payload = payload_size(image)
                    digest = source_sha256(image)
                    compressed = is_compressed(image)
                    jobs: list[CampaignJob] = []
                    for drive in candidates:
                        capacity = _cli._drive_capacity(drive)
                        # A-04: the fleet's fit check and the manifest use
                        # the extracted payload, not the archive wrapper.
                        if payload is not None and capacity < payload:
                            return _cli._result(
                                "fail",
                                f"image is larger than target "
                                f"{_cli._serial_of(drive)}",
                                _cli.EXIT_USAGE,
                            )
                        fingerprint = str(
                            drive.get("serial") or drive.get("physical_path")
                        )
                        options: dict[str, Any] = {
                            "chunk_size": 8 * 1024 * 1024,
                            "verify_after_write": verify,
                            "verify_sha256": True,
                            "bad_block_scan": False,
                        }
                        if opts.get("bypass-tpm"):
                            options["bypass_tpm"] = True
                        manifest = JobManifest(
                            source_path=image,
                            source_size=image_size,
                            source_sha256=digest,
                            payload_size=payload,
                            origin_path=image if compressed else None,
                            origin_size=image_size if compressed else None,
                            origin_sha256=digest if compressed else None,
                            target_fingerprint=fingerprint,
                            target_size=capacity,
                            options=options,
                            write_mode=str(opts.get("write-mode", "auto") or "auto"),
                            filesystem=filesystem,
                            partition_scheme=partition_scheme,
                            state="queued",
                        )
                        path = APP_DIR / "jobs" / f"{manifest.job_id}.json"
                        save_manifest(path, manifest)
                        jobs.append(CampaignJob(manifest, str(path)))

                    def run_campaign_job(
                        job: CampaignJob,
                        batch_candidates: list[dict[str, Any]] = candidates,
                        batch_images: list[str] = session.images,
                    ) -> None:
                        drive = next(
                            item
                            for item in batch_candidates
                            if str(
                                item.get("serial") or item.get("physical_path")
                            )
                            == job.manifest.target_fingerprint
                        )
                        letters = drive.get("letters") or (
                            [drive["letter"]] if drive.get("letter") else []
                        )
                        for position, image in enumerate(batch_images):
                            # B04: extract per image, delete the temp file
                            # before the next one starts.
                            with _cli.ExitStack() as job_stack:
                                try:
                                    write_image = job_stack.enter_context(
                                        decompress_image(image)
                                    )
                                except Exception as exc:
                                    raise RuntimeError(
                                        f"could not decompress "
                                        f"{_cli.os.path.basename(image)}: {exc}"
                                    ) from exc
                                problem = _cli._bypass_tpm_error(opts, [write_image])
                                if problem:
                                    raise RuntimeError(problem)
                                # A-04/A-07: the preflight above used the
                                # archive metadata; these checks use the
                                # extracted payload before the writer can
                                # partition or format the target.
                                problem = _cli._payload_capacity_problem(
                                    write_image, drive
                                )
                                if problem:
                                    raise RuntimeError(problem)
                                write_mode = _cli._effective_write_mode(
                                    opts, write_image
                                )
                                problem = _cli._fat32_preflight(
                                    write_image, filesystem, write_mode
                                )
                                if problem:
                                    raise RuntimeError(problem)
                                worker = UsbWriter(
                                    write_image,
                                    str(drive["physical_path"]),
                                    letters=letters,
                                    partition_scheme=partition_scheme,
                                    filesystem=filesystem,
                                    write_mode=write_mode,
                                    verify_after_write=verify,
                                    bypass_tpm=bool(opts.get("bypass-tpm")),
                                    target_fingerprint=(
                                        job.manifest.target_fingerprint
                                    ),
                                    # The writer unlinks the manifest on
                                    # success, so only the image the manifest
                                    # describes may own it.
                                    manifest_path=(
                                        job.manifest_path if position == 0 else ""
                                    ),
                                    cancel_event=job.cancel_event,
                                    target_identity=_cli._identity_of(drive),
                                )
                                started = _cli.time.monotonic()
                                ok, message = _cli._run_worker(worker)
                                _cli._record_flash_history(
                                    drive,
                                    image,
                                    started=started,
                                    ok=ok,
                                    verify=verify and not message,
                                )
                            if not ok:
                                raise RuntimeError(message)
                            if message:
                                job.manifest.warning = message

                    campaign = Campaign(jobs, max_workers=parallel)
                    counts = CampaignRunner(campaign, run_campaign_job).run()
                    if counts["failed"] or counts["cancelled"]:
                        # C03: record the failures on the session exactly
                        # like the GUI's fleet mode does, before returning.
                        for _ in range(counts["failed"] + counts["cancelled"]):
                            session.mark_failed()
                        return _cli._result(
                            "fail",
                            f"fleet campaign stopped: {counts['passed']} passed, "
                            f"{counts['failed']} failed, "
                            f"{counts['cancelled']} cancelled",
                            _cli.EXIT_FAIL,
                        )
                    for job in jobs:
                        if job.manifest.warning:
                            fleet_warnings.append(
                                f"{job.manifest.target_fingerprint}: "
                                f"{job.manifest.warning}"
                            )
                    for drive in candidates:
                        session.mark_flashed(drive)
                    _cli._eprint(
                        f"--- {session.done_count} drive(s) flashed, "
                        "waiting for more\u2026"
                    )
                    continue
            drive_candidate = pick_candidate(
                drives,
                session,
                now=_cli.time.monotonic(),
                skip_flashed=skip,
            )
            if drive_candidate is None:
                _cli.time.sleep(2)
                continue
            drive = drive_candidate
            name = drive.get("model") or drive.get("name") or "a drive"
            serial = _cli._serial_of(drive)
            _cli._eprint(f"--- flashing {name} (serial={serial!r})")
            letters = drive.get("letters") or (
                [drive["letter"]] if drive.get("letter") else []
            )
            for image in session.images:
                with _cli.ExitStack() as image_stack:
                    try:
                        write_image = image_stack.enter_context(
                            decompress_image(image)
                        )
                    except Exception as exc:  # never raw-write it
                        return _cli._result(
                            "fail",
                            f"could not decompress {_cli.os.path.basename(image)}: {exc}",
                            _cli.EXIT_FAIL,
                        )
                    problem = _cli._bypass_tpm_error(opts, [write_image])
                    if problem:
                        return _cli._result("fail", problem, _cli.EXIT_USAGE)
                    # A-04/A-07: authoritative payload-based checks before
                    # the writer repartitions or formats anything.
                    problem = _cli._payload_capacity_problem(write_image, drive)
                    if problem:
                        session.mark_failed()
                        return _cli._result("fail", problem, _cli.EXIT_FAIL)
                    write_mode = _cli._effective_write_mode(opts, write_image)
                    problem = _cli._fat32_preflight(
                        write_image, filesystem, write_mode
                    )
                    if problem:
                        session.mark_failed()
                        return _cli._result("fail", problem, _cli.EXIT_FAIL)
                    worker = UsbWriter(
                        write_image,
                        str(drive["physical_path"]),
                        letters=letters,
                        partition_scheme=partition_scheme,
                        filesystem=filesystem,
                        write_mode=write_mode,
                        verify_after_write=verify,
                        bypass_tpm=bool(opts.get("bypass-tpm")),
                        target_identity=_cli._identity_of(drive),
                    )
                    started = _cli.time.monotonic()
                    ok, message = _cli._run_worker(worker)
                    _cli._record_flash_history(
                        drive,
                        image,
                        started=started,
                        ok=ok,
                        verify=verify and not message,
                    )
                if not ok:
                    # C03: record the failed image on the session before
                    # the fleet stops, like the GUI's fleet mode.
                    session.mark_failed()
                    return _cli._result(
                        "canceled" if message == "cancelled" else "fail",
                        f"fleet stopped at {image} ({message})",
                        _cli.EXIT_CANCELLED if message == "cancelled" else _cli.EXIT_FAIL,
                    )
                if message:
                    fleet_warnings.append(f"{serial}: {message}")
            session.mark_flashed(drive)
            _cli._eprint(
                f"--- {session.done_count} drive(s) flashed, "
                "waiting for more\u2026"
            )
    except KeyboardInterrupt:
        return _cli._result(
            "canceled",
            f"interrupted after {session.done_count} drive(s) flashed",
            _cli.EXIT_CANCELLED,
        )
    if fleet_warnings:
        return _cli._result(
            "warning",
            f"fleet complete: {session.done_count} drive(s) flashed with "
            "warnings: " + "; ".join(fleet_warnings),
            _cli.EXIT_OK,
        )
    return _cli._result(
        "ok", f"fleet complete: {session.done_count} drive(s) flashed", _cli.EXIT_OK
    )

__all__ = ['_cmd_bypass_tpm', '_cmd_flash', '_cmd_flash_all', '_cmd_queue', '_cmd_wipe', 'parse_queue_file']
