"""CLI handlers for deploy operations."""

from typing import Any

from core.cli_context import cli as _cli


def _cmd_deploy(opts: dict[str, object]) -> int:
    """Deploy the selected images to explicit drives as one campaign."""
    from core.campaigns import Campaign, CampaignJob, CampaignRunner
    from core.jobs import (
        JobManifest,
        load_manifest,
        prune_manifests,
        save_manifest,
        source_sha256,
    )
    from core.paths import APP_DIR

    jobs_dir = APP_DIR / "jobs"
    if opts.get("status"):
        # L10: stale terminal-state manifests are dropped first so the
        # report only lists jobs that still matter. Only the read-only
        # status listing prunes — a running deploy never touches manifests.
        try:
            prune_manifests(jobs_dir)
        except OSError as exc:
            _cli.logger.warning("deploy status: could not prune manifests: %s", exc)
        manifest_paths = (
            sorted(jobs_dir.glob("*.json")) if jobs_dir.is_dir() else []
        )
        records = []
        for path in manifest_paths:
            try:
                manifest = load_manifest(path)
            except (OSError, TypeError, ValueError):
                continue
            records.append(
                {
                    "job": manifest.job_id,
                    "target": manifest.target_fingerprint,
                    "source": manifest.source_path,
                    "state": manifest.state,
                    "checkpoint": manifest.checkpoint_bytes,
                    "error": manifest.error,
                    "warning": manifest.warning,
                }
            )
        if _cli._JSON:
            _cli._emit_json(type="deployment_jobs", jobs=records)
        else:
            for record in records:
                line = (
                    f"JOB {record['job']} {record['state']} "
                    f"target={record['target']} checkpoint={record['checkpoint']}"
                )
                if record["warning"]:
                    line += f" warning={record['warning']}"
                _cli._print(line)
        return _cli._result("ok", f"{len(records)} deployment job(s)", _cli.EXIT_OK)

    if opts.get("cancel") or opts.get("retry") or opts.get("run"):
        job_id = str(opts.get("job", "")).strip()
        if not job_id:
            return _cli._result(
                "fail", "--job is required for --cancel/--retry/--run", _cli.EXIT_USAGE
            )
        if not _cli.re.fullmatch(r"[0-9a-f]{32}", job_id):
            # The id becomes a file name: anything else (path separators,
            # dots) could read or rewrite a manifest outside jobs/.
            return _cli._result(
                "fail",
                "invalid --job id (expected the 32-character hex id shown "
                "by 'flint deploy --status')",
                _cli.EXIT_USAGE,
            )
        path = jobs_dir / f"{job_id}.json"
        try:
            manifest = load_manifest(path)
        except (OSError, TypeError, ValueError):
            return _cli._result("fail", f"deployment job not found: {job_id}", _cli.EXIT_USAGE)
        if opts.get("cancel"):
            if manifest.state in {"passed", "failed", "cancelled"}:
                return _cli._result("fail", f"job is already {manifest.state}", _cli.EXIT_USAGE)
            manifest.state = "cancelled"
            manifest.error = "cancelled by operator"
            save_manifest(path, manifest)
            return _cli._result("ok", f"deployment job cancelled: {job_id}", _cli.EXIT_OK)
        if opts.get("run"):
            source = manifest.source_path
            if not _cli.os.path.isfile(source):
                return _cli._result("fail", "job source image is missing", _cli.EXIT_USAGE)
            # B05: this path performs a destructive raw write, so it is
            # validated (and elevated, see main()) exactly like `flash`.
            rejected = _cli._prepare_images([source])
            if rejected is not None:
                return rejected
            bypass_tpm = bool(
                manifest.options.get("bypass_tpm") or opts.get("bypass-tpm")
            )
            # A persisted job remembers the write layout it was created
            # with; explicit CLI flags still override it on a re-run.
            run_opts = dict(opts)
            if not run_opts.get("write-mode"):
                run_opts["write-mode"] = manifest.write_mode
            if not run_opts.get("filesystem"):
                run_opts["filesystem"] = manifest.filesystem
            if not run_opts.get("partition-scheme"):
                run_opts["partition-scheme"] = manifest.partition_scheme
            bypass_opts = (
                {**run_opts, "bypass-tpm": True} if bypass_tpm else run_opts
            )
            bypass_error = _cli._bypass_tpm_error(bypass_opts, [source])
            if bypass_error:
                return _cli._result("fail", bypass_error, _cli.EXIT_USAGE)
            drives = _cli._detect_drives()
            drive = next(
                (
                    item
                    for item in drives
                    if str(item.get("serial") or item.get("physical_path"))
                    == manifest.target_fingerprint
                ),
                None,
            )
            if drive is None:
                return _cli._result("fail", "job target drive is not connected", _cli.EXIT_USAGE)
            if _cli._is_system_disk(drive):
                return _cli._result("fail", "refusing to run on the system disk", _cli.EXIT_USAGE)
            from core.decompress import decompress_image, is_compressed, payload_size
            from core.writer import UsbWriter

            letters = drive.get("letters") or (
                [drive["letter"]] if drive.get("letter") else []
            )
            options = dict(manifest.options)
            # A-05: an older manifest records only the archive identity.
            # Derive the stable origin from it so the writer can validate
            # the archive instead of the disposable extracted payload.
            origin_path: str | None = None
            origin_size: int | None = None
            origin_sha256: str | None = None
            if is_compressed(source):
                origin_path = manifest.origin_path or manifest.source_path
                origin_size = (
                    manifest.origin_size
                    if manifest.origin_size is not None
                    else manifest.source_size
                )
                origin_sha256 = (
                    manifest.origin_sha256 or manifest.source_sha256
                )
                expected = (
                    manifest.payload_size
                    if manifest.payload_size is not None
                    else payload_size(source)
                )
                if expected is not None and expected > _cli._drive_capacity(drive):
                    manifest.state = "failed"
                    manifest.error = "image is larger than target"
                    save_manifest(path, manifest)
                    return _cli._result(
                        "fail",
                        f"image is larger than target {_cli._serial_of(drive)}",
                        _cli.EXIT_USAGE,
                    )
            with _cli.ExitStack() as run_stack:
                try:
                    write_image = run_stack.enter_context(
                        decompress_image(source)
                    )
                except Exception as exc:  # never raw-write it
                    return _cli._result(
                        "fail",
                        f"could not decompress {_cli.os.path.basename(source)}: {exc}",
                        _cli.EXIT_FAIL,
                    )
                bypass_error = _cli._bypass_tpm_error(
                    bypass_opts, [write_image]
                )
                if bypass_error:
                    return _cli._result("fail", bypass_error, _cli.EXIT_USAGE)
                # A-04/A-07: authoritative payload checks before any write.
                problem = _cli._payload_capacity_problem(write_image, drive)
                if problem:
                    manifest.state = "failed"
                    manifest.error = problem
                    save_manifest(path, manifest)
                    return _cli._result("fail", problem, _cli.EXIT_USAGE)
                write_mode = _cli._effective_write_mode(run_opts, write_image)
                filesystem = str(run_opts.get("filesystem", "fat32"))
                partition_scheme = str(run_opts.get("partition-scheme", "auto"))
                problem = _cli._fat32_preflight(write_image, filesystem, write_mode)
                if problem:
                    manifest.state = "failed"
                    manifest.error = problem
                    save_manifest(path, manifest)
                    return _cli._result("fail", problem, _cli.EXIT_USAGE)
                worker = UsbWriter(
                    write_image,
                    str(drive["physical_path"]),
                    letters=letters,
                    partition_scheme=partition_scheme,
                    filesystem=filesystem,
                    chunk_size=int(options.get("chunk_size", 8 * 1024 * 1024)),
                    verify_after_write=bool(options.get("verify_after_write", False)),
                    verify_sha256=bool(options.get("verify_sha256", True)),
                    bad_block_scan=bool(options.get("bad_block_scan", False)),
                    write_mode=write_mode,
                    bypass_tpm=bypass_tpm,
                    resume=True,
                    target_fingerprint=manifest.target_fingerprint,
                    manifest_path=str(path),
                    origin_path=origin_path,
                    origin_size=origin_size,
                    origin_sha256=origin_sha256,
                    target_identity=_cli._identity_of(drive),
                )
                manifest.state = "writing"
                manifest.error = None
                manifest.warning = None
                save_manifest(path, manifest)
                started = _cli.time.monotonic()
                ok, message = _cli._run_worker(worker)
                _cli._record_flash_history(
                    drive,
                    source,
                    started=started,
                    ok=ok,
                    verify=bool(options.get("verify_after_write", False))
                    and not message,
                )
            if ok:
                manifest.state = "passed"
                manifest.error = None
                manifest.warning = message or None
            else:
                manifest.state = "resumable" if message != "cancelled" else "cancelled"
                manifest.error = message
                manifest.warning = None
            save_manifest(path, manifest)
            if ok and message:
                return _cli._result(
                    "warning",
                    f"deployment job completed with warning: {job_id} "
                    f"\u2014 {message}",
                    _cli.EXIT_OK,
                )
            return _cli._result(
                "ok" if ok else ("canceled" if message == "cancelled" else "fail"),
                f"deployment job {'completed' if ok else 'failed'}: {job_id}"
                if ok
                else message,
                _cli.EXIT_OK if ok else (_cli.EXIT_CANCELLED if message == "cancelled" else _cli.EXIT_FAIL),
            )
        if manifest.state not in {"failed", "cancelled", "resumable"}:
            return _cli._result("fail", f"job is not retryable: {manifest.state}", _cli.EXIT_USAGE)
        manifest.state = "queued"
        manifest.error = None
        manifest.warning = None
        save_manifest(path, manifest)
        return _cli._result("ok", f"deployment job queued: {job_id}", _cli.EXIT_OK)

    raw_images = opts.get("images")
    raw_drives = opts.get("drives")
    images = [str(item) for item in raw_images] if isinstance(raw_images, list) else []
    drive_specs = [str(item) for item in raw_drives] if isinstance(raw_drives, list) else []
    if not images:
        return _cli._result("fail", "deploy requires at least one --image <file>", _cli.EXIT_USAGE)
    if len(images) != 1:
        return _cli._result(
            "fail",
            "deploy accepts exactly one --image; use queue for multiple images",
            _cli.EXIT_USAGE,
        )
    if not drive_specs:
        return _cli._result("fail", "deploy requires at least one --drive <serial|letter|path>", _cli.EXIT_USAGE)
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
        parallel = int(str(opts.get("parallel", "2")))
    except ValueError:
        return _cli._result("fail", "--parallel must be a number from 1 to 8", _cli.EXIT_USAGE)
    if not 1 <= parallel <= 8:
        return _cli._result("fail", "--parallel must be a number from 1 to 8", _cli.EXIT_USAGE)

    drives = _cli._detect_drives()
    selected: list[dict[str, Any]] = []
    for spec in drive_specs:
        drive = _cli._resolve_drive(spec, drives)
        if drive is None:
            return _cli._result("fail", f"drive not found: {spec}", _cli.EXIT_USAGE)
        if _cli._is_system_disk(drive):
            return _cli._result("fail", "refusing to deploy to the system disk", _cli.EXIT_USAGE)
        if any(d.get("physical_path") == drive.get("physical_path") for d in selected):
            return _cli._result("fail", f"duplicate target drive: {spec}", _cli.EXIT_USAGE)
        selected.append(drive)

    verify = bool(opts.get("verify")) or _cli._env_flag("FLINT_VERIFY")
    filesystem = str(opts.get("filesystem", "fat32"))
    partition_scheme = str(opts.get("partition-scheme", "auto"))
    if opts.get("dry-run"):
        _cli._eprint("DRY RUN - would deploy:")
        _cli._eprint(f"  images: {len(images)}")
        _cli._eprint(f"  drives: {len(selected)}")
        _cli._eprint(f"  parallel: {parallel}")
        _cli._eprint(f"  verify: {verify}")
        _cli._eprint(f"  write-mode: {_cli._effective_write_mode(opts, images[0])}")
        _cli._eprint(f"  partition-scheme: {partition_scheme}")
        _cli._eprint(f"  filesystem: {filesystem}")
        _cli._eprint(f"  bypass-tpm: {bool(opts.get('bypass-tpm'))}")
        return _cli._result("ok", "dry run - no changes made", _cli.EXIT_OK)

    from core.decompress import decompress_image, is_compressed, payload_size
    from core.paths import APP_DIR
    from core.writer import DEFAULT_CHUNK_SIZE, UsbWriter

    image = images[0]
    image_size = _cli.os.path.getsize(image)
    image_digest = source_sha256(image)
    payload = payload_size(image)
    compressed = is_compressed(image)
    # A-04: preflight on the payload when the format can report it; the
    # extracted size is re-checked authoritatively inside run_job.
    fit_size = payload if payload is not None else image_size
    options = {
        "chunk_size": DEFAULT_CHUNK_SIZE,
        "verify_after_write": verify,
        "verify_sha256": True,
        "bad_block_scan": False,
    }
    if opts.get("bypass-tpm"):
        options["bypass_tpm"] = True
    jobs: list[CampaignJob] = []
    for drive in selected:
        capacity = _cli._drive_capacity(drive)
        if capacity < fit_size:
            return _cli._result("fail", f"image is larger than target {_cli._serial_of(drive)}", _cli.EXIT_USAGE)
        fingerprint = str(drive.get("serial") or drive.get("physical_path"))
        manifest = JobManifest(
            source_path=image,
            source_size=image_size,
            source_sha256=image_digest,
            payload_size=payload,
            origin_path=image if compressed else None,
            origin_size=image_size if compressed else None,
            origin_sha256=image_digest if compressed else None,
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

    def run_job(job: CampaignJob) -> None:
        drive = next(
            item for item in selected
            if str(item.get("serial") or item.get("physical_path"))
            == job.manifest.target_fingerprint
        )
        letters = drive.get("letters") or ([drive["letter"]] if drive.get("letter") else [])
        # B04/L13: extract the image inside the job (the temp file lives
        # exactly as long as the write) and honour --write-mode / the
        # bypass-tpm pre-flight here as well.
        with _cli.ExitStack() as job_stack:
            try:
                write_image = job_stack.enter_context(decompress_image(image))
            except Exception as exc:  # never raw-write an archive
                raise RuntimeError(
                    f"could not decompress {_cli.os.path.basename(image)}: {exc}"
                ) from exc
            job_bypass = bool(
                opts.get("bypass-tpm")
                or job.manifest.options.get("bypass_tpm")
            )
            job_bypass_opts = (
                {**opts, "bypass-tpm": True} if job_bypass else opts
            )
            problem = _cli._bypass_tpm_error(job_bypass_opts, [write_image])
            if problem:
                raise RuntimeError(problem)
            # A-04/A-07: re-check against the extracted payload before the
            # writer can partition/format the target.
            problem = _cli._payload_capacity_problem(write_image, drive)
            if problem:
                raise RuntimeError(problem)
            write_mode = _cli._effective_write_mode(opts, write_image)
            problem = _cli._fat32_preflight(write_image, filesystem, write_mode)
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
                bypass_tpm=job_bypass,
                target_fingerprint=job.manifest.target_fingerprint,
                manifest_path=job.manifest_path,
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

    def publish(job: CampaignJob) -> None:
        if _cli._JSON:
            _cli._emit_json(
                type="campaign_job",
                campaign=campaign.campaign_id,
                job=job.manifest.job_id,
                target=job.manifest.target_fingerprint,
                state=job.manifest.state,
                error=job.manifest.error,
            )
        else:
            _cli._eprint(
                f"deploy {job.manifest.target_fingerprint}: {job.manifest.state}"
            )

    campaign = Campaign(jobs, max_workers=parallel)
    _cli._eprint(
        f"deploy campaign {campaign.campaign_id}: {len(jobs)} target(s), "
        f"parallel={parallel}"
    )
    counts = CampaignRunner(campaign, run_job, on_state=publish).run()
    if counts["failed"] or counts["cancelled"]:
        return _cli._result(
            "fail",
            f"deploy complete: {counts['passed']} passed, "
            f"{counts['failed']} failed, {counts['cancelled']} cancelled",
            _cli.EXIT_FAIL,
        )
    warnings = [
        f"{job.manifest.target_fingerprint}: {job.manifest.warning}"
        for job in jobs
        if job.manifest.warning
    ]
    if warnings:
        return _cli._result(
            "warning",
            f"deploy complete: {counts['passed']} target(s) passed with "
            "warnings: " + "; ".join(warnings),
            _cli.EXIT_OK,
        )
    return _cli._result("ok", f"deploy complete: {counts['passed']} target(s) passed", _cli.EXIT_OK)

__all__ = ['_cmd_deploy']
