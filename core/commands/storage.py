"""CLI handlers for storage operations."""

from core.cli_context import cli as _cli


def _cmd_backup(opts: dict[str, object]) -> int:
    from core.backup import BackupWorker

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
    missing = _cli._missing(opts, "out", "file")
    if missing:
        return _cli._result("fail", missing, _cli.EXIT_USAGE)
    if _cli._is_system_disk(drive):
        return _cli._result(
            "fail",
            "refusing to back up the system disk (the OS is running from "
            "this drive)",
            _cli.EXIT_USAGE,
        )
    out = str(opts.get("out", ""))
    confirm = str(opts.get("confirm", "")) if opts.get("confirm") else None
    if confirm and bool(opts.get("yes")):
        return _cli._result(
            "fail",
            "pass either --confirm <serial> or --yes, not both",
            _cli.EXIT_USAGE,
        )
    issue: str | None = None
    if confirm and not bool(opts.get("yes")):
        issue = _cli._require_confirm(drive, confirm)
    if issue:
        return _cli._result("fail", issue, _cli.EXIT_USAGE)
    if opts.get("check-fake"):
        denied = _cli._check_fake_drive(drive, bool(opts.get("yes")))
        if denied is not None:
            return denied
    if opts.get("dry-run"):
        _cli._eprint("DRY RUN — would backup:")
        _cli._eprint(f"  drive: {drive.get('model') or drive.get('name')} ({drive['physical_path']})")
        _cli._eprint(f"  serial: {_cli._serial_of(drive)}")
        _cli._eprint(f"  output: {out}")
        return _cli._result("ok", "dry run — no changes made", _cli.EXIT_OK)
    letters = drive.get("letters") or (
        [drive["letter"]] if drive.get("letter") else []
    )
    worker = BackupWorker(
        drive["physical_path"],
        out,
        letters=letters,
        source_identity=_cli._identity_of(drive),
    )
    ok, message = _cli._run_worker(worker)
    from core.history import append_audited_history

    append_audited_history(
        {
            "timestamp": _cli.datetime.now().astimezone().isoformat(timespec="seconds"),
            "operation": "backup",
            "success": bool(ok),
            "iso": _cli.os.path.basename(out),
            "drive_serial": _cli._serial_of(drive),
            "duration": None,
            "verified": bool(ok),
            "error": None if ok else message,
        }
    )
    if not ok:
        return _cli._result(
            "canceled" if message == "cancelled" else "fail",
            message,
            _cli.EXIT_CANCELLED if message == "cancelled" else _cli.EXIT_FAIL,
        )
    return _cli._result("ok", f"backup saved to {out}", _cli.EXIT_OK)


def _cmd_clone(opts: dict[str, object]) -> int:
    from core.clone import CloneWorker

    missing = _cli._missing(opts, "from", "serial|letter|path")
    if missing:
        return _cli._result("fail", missing, _cli.EXIT_USAGE)
    missing = _cli._missing(opts, "to", "serial|letter|path")
    if missing:
        return _cli._result("fail", missing, _cli.EXIT_USAGE)
    drives = _cli._detect_drives()
    source = _cli._resolve_drive(str(opts.get("from", "")), drives)
    target = _cli._resolve_drive(str(opts.get("to", "")), drives)
    if source is None or target is None:
        return _cli._result(
            "fail",
            "source or target drive not found — run 'flint list' to see "
            "available drives",
            _cli.EXIT_USAGE,
        )
    if source.get("physical_path") == target.get("physical_path"):
        return _cli._result("fail", "source and target are the same drive", _cli.EXIT_USAGE)
    if _cli._is_system_disk(target):
        return _cli._result(
            "fail",
            "refusing to clone to the system disk (the OS is running from this drive)",
            _cli.EXIT_USAGE,
        )
    issue = _cli._confirm_drive(
        target,
        str(opts.get("confirm", "")),
        assume_yes=bool(opts.get("yes")),
    )
    if issue:
        return _cli._result("fail", issue, _cli.EXIT_USAGE)
    if _cli._drive_capacity(target) < _cli._drive_capacity(source):
        return _cli._result("fail", "target drive is smaller than the source", _cli.EXIT_USAGE)
    if opts.get("dry-run"):
        _cli._eprint("DRY RUN — would clone:")
        _cli._eprint(f"  from: {source.get('model') or source.get('name')} ({source['physical_path']})")
        _cli._eprint(f"  to: {target.get('model') or target.get('name')} ({target['physical_path']})")
        return _cli._result("ok", "dry run — no changes made", _cli.EXIT_OK)
    worker = CloneWorker(
        source["physical_path"],
        target["physical_path"],
        source_letters=source.get("letters") or [],
        target_letters=target.get("letters") or [],
        target_identity=_cli._identity_of(target),
        source_identity=_cli._identity_of(source),
    )
    ok, message = _cli._run_worker(worker)
    from core.history import append_audited_history

    append_audited_history(
        {
            "timestamp": _cli.datetime.now().astimezone().isoformat(timespec="seconds"),
            "operation": "clone",
            "success": bool(ok),
            "source_drive_serial": _cli._serial_of(source),
            "drive_serial": _cli._serial_of(target),
            "verified": bool(ok),
            "duration": None,
            "error": None if ok else message,
        }
    )
    if not ok:
        return _cli._result(
            "canceled" if message == "cancelled" else "fail",
            message,
            _cli.EXIT_CANCELLED if message == "cancelled" else _cli.EXIT_FAIL,
        )
    return _cli._result("ok", "clone complete", _cli.EXIT_OK)

__all__ = ['_cmd_backup', '_cmd_clone']
