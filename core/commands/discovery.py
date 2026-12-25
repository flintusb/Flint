"""CLI handlers for discovery operations."""

from core.cli_context import cli as _cli


def _cmd_list(opts: dict[str, object]) -> int:
    """Print every detected drive with the serial that --confirm expects.

    Needs no privileges, so scripts can discover serials first and then
    run destructive commands with the exact value."""
    drives = _cli._detect_drives()
    if not drives:
        if _cli._JSON:
            _cli._emit_json(type="drives", drives=[])
        return _cli._result(
            "ok",
            "no removable drives detected; run 'flint doctor' for diagnostics",
            _cli.EXIT_OK,
        )
    if _cli._JSON:
        _cli._emit_json(type="drives", drives=_cli._drives_json(drives))
    else:
        rows: list[tuple[str, str, str, str, str, str]] = []
        for index, drive in enumerate(drives, 1):
            name = str(
                drive.get("name")
                or drive.get("model")
                or "unknown device"
            )[:20]
            serial = _cli._serial_of(drive)
            size = f"{drive.get('size_gb', 0)}GB"
            letters = _cli._display_letters(drive)
            path = str(drive.get("physical_path") or "")
            rows.append(
                (str(index), name, serial, size, letters, path)
            )

        headers = ("#", "NAME", "SERIAL", "SIZE", "LETTERS")
        widths = [
            max(len(headers[column]), *(len(row[column]) for row in rows))
            for column in range(len(headers))
        ]
        widths[1] = min(widths[1], 20)
        # The serial is deliberately never truncated: it is the value
        # --confirm validates, so a shortened one would be rejected.

        title = f"Drives ({len(drives)})"
        inner_width = (
            sum(widths) + 2 * (len(headers) - 1)
        )
        top_bar = "\u2500" * (inner_width - len(title) - 1)
        _cli._eprint(f"\u250c\u2500 {title} {top_bar}\u2510")

        header_line = "  ".join(
            f"{headers[i]:<{widths[i]}}" for i in range(len(headers))
        )
        _cli._eprint(f"\u2502 {header_line}\u2502")

        for row in rows:
            idx, name, serial, size, letters, _path = row
            name_column = _cli._colorize("36", f"{name:<{widths[1]}}")
            line = (
                f"{idx:<{widths[0]}}  "
                f"{name_column}  "
                f"{serial:<{widths[2]}}  "
                f"{size:<{widths[3]}}  "
                f"{letters:<{widths[4]}}"
            )
            # Pad to inner_width accounting for ANSI escape codes in name
            visible_len = len(idx) + 2 + len(name) + 2 + len(serial) + 2 + len(size) + 2 + len(letters)
            pad = inner_width - visible_len
            _cli._eprint(f"\u2502 {line}{' ' * max(pad, 0)}\u2502")

        bottom_bar = "\u2500" * inner_width
        _cli._eprint(f"\u2514{bottom_bar}\u2518")
    return _cli._result("ok", f"{len(drives)} drive(s) listed", _cli.EXIT_OK)


def _cmd_verify_raw(path: str, size: int | None, expected: str) -> int:
    from core.verify import VerifyWorker

    worker = VerifyWorker(path, expected, size)
    ok, message = _cli._run_worker(worker)
    if not ok:
        # Same mapping as flash/wipe/backup/clone: a user cancel is exit 2
        # ("canceled"), everything else is a failure (exit 1).
        return _cli._result(
            "canceled" if message == "cancelled" else "fail",
            message,
            _cli.EXIT_CANCELLED if message == "cancelled" else _cli.EXIT_FAIL,
        )
    return _cli._result("ok", "verification passed", _cli.EXIT_OK)


def _cmd_verify(opts: dict[str, object]) -> int:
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
    expected = str(opts.get("sha256", ""))
    if expected:
        if len(expected) != 64 or any(
            c not in "0123456789abcdefABCDEF" for c in expected
        ):
            return _cli._result("fail", "--sha256 must be a 64-hex digest", _cli.EXIT_USAGE)
        image = str(opts.get("image", ""))
        if image:
            if not _cli.os.path.isfile(image):
                return _cli._result("fail", "--image file not found", _cli.EXIT_USAGE)
            size = _cli.os.path.getsize(image)
        else:
            # No image: hash the whole drive, exactly like the GUI's
            # pasted-digest mode.
            size = None
    else:
        # No digest: read-only bad-block scan of the whole drive.
        from core.verify import verify_device

        _cli._eprint("scanning drive...")
        result = verify_device(drive["physical_path"])
        if not result.get("ok"):
            return _cli._result(
                "fail",
                f"bad sectors: {len(result['bad_sectors'])} ({result['error']})",
                _cli.EXIT_FAIL,
            )
        return _cli._result("ok", "no bad sectors", _cli.EXIT_OK)
    return _cli._cmd_verify_raw(
        drive["physical_path"], size, expected.lower()
    )


def _cmd_doctor(opts: dict[str, object]) -> int:
    import platform

    from core.version import APP_VERSION
    from core.writer import _load_native_writer

    drives = _cli._detect_drives()
    try:
        admin = bool(_cli.ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        admin = False
    native_available = _load_native_writer() is not None
    native = "✓ present" if native_available else "✗ missing"
    info: dict[str, object] = {
        "version": APP_VERSION,
        "runtime": "frozen exe" if getattr(_cli.sys, "frozen", False) else "python",
        "python": platform.python_version(),
        "os": platform.platform(),
        "arch": platform.machine(),
        "admin": "✓ yes" if admin else "✗ no",
        "native_writer": native,
        "drives": len(drives),
    }
    if _cli._JSON:
        _cli._emit_json(
            type="doctor",
            version=info["version"],
            runtime=info["runtime"],
            python=info["python"],
            os=info["os"],
            arch=info["arch"],
            admin=info["admin"],
            native_writer=info["native_writer"],
            drives=_cli._drives_json(drives),
        )
    else:
        title = "Flint Doctor"
        key_width = max(len(key) for key in info)
        rows = [
            f"  {key:<{key_width}}  {value}  "
            for key, value in info.items()
        ]
        width = max(
            max(len(row) for row in rows),
            len(title) + 4,
        )
        _cli._eprint(
            f"┌─ {title} "
            f"{'─' * (width - len(title) - 3)}┐"
        )
        for row in rows:
            _cli._eprint(f"│{row:<{width}}│")
        _cli._eprint(f"└{'─' * width}┘")
        for index, drive in enumerate(drives, 1):
            _cli._print(
                f"DRIVE {index} {drive.get('name') or drive.get('model')} "
                f"serial={_cli._serial_of(drive)!r} "
                f"size={drive.get('size_gb', 0)}GB "
                f"letters={','.join(drive.get('letters') or [])}"
            )
    return _cli._result(
        "ok",
        f"doctor report: {len(drives)} drive(s), native writer {native}",
        _cli.EXIT_OK,
    )


def _cmd_report(opts: dict[str, object]) -> int:
    from core.history import (
        export_history,
        export_history_csv,
        export_history_markdown,
        load_history,
        verify_history_integrity,
    )

    if opts.get("integrity"):
        valid, segment, index = verify_history_integrity()
        if not valid:
            if segment and segment != "active":
                message = (
                    f"history integrity failed at {segment} record {index}"
                )
            else:
                message = f"history integrity failed at record {index}"
            if _cli._JSON:
                _cli._emit_json(
                    type="report",
                    integrity=False,
                    segment=segment,
                    record=index,
                )
            return _cli._result("fail", message, _cli.EXIT_FAIL)
        count = len(load_history())
        if _cli._JSON:
            _cli._emit_json(type="report", integrity=True, records=count)
        else:
            _cli._print(f"history integrity: valid ({count} record(s))")

    output = str(opts.get("out", "")).strip()
    if output:
        format_name = str(opts.get("format", "json")).lower()
        exporters = {
            "json": export_history,
            "csv": export_history_csv,
            "markdown": export_history_markdown,
        }
        exporter = exporters.get(format_name)
        if exporter is None:
            return _cli._result("fail", "--format must be json, csv, or markdown", _cli.EXIT_USAGE)
        if not exporter(output):
            return _cli._result("fail", f"could not export history to {output}", _cli.EXIT_FAIL)
        if _cli._JSON:
            _cli._emit_json(type="report_export", path=output)
        else:
            _cli._print(f"history exported: {output}")
    elif not opts.get("integrity"):
        entries = load_history()
        if _cli._JSON:
            _cli._emit_json(type="report", records=entries)
        else:
            _cli._print(_cli.json.dumps(entries, indent=2))
    return _cli._result("ok", "report complete", _cli.EXIT_OK)


def _cmd_scan(opts: dict[str, object]) -> int:
    from core.verify import whole_drive_scan

    missing = _cli._missing(opts, "drive", "serial|letter|path")
    if missing:
        return _cli._result("fail", missing, _cli.EXIT_USAGE)
    # Validate --retries before enumerating drives: an unparsable value used
    # to be silently coerced to 3 and an out-of-range one clamped to 10, so a
    # typo produced a scan the caller never asked for.
    retries_raw = str(opts.get("retries", "3")).strip()
    try:
        retries = int(retries_raw)
    except ValueError:
        return _cli._result("fail", "--retries must be a number from 1 to 10", _cli.EXIT_USAGE)
    if not 1 <= retries <= 10:
        return _cli._result("fail", "--retries must be a number from 1 to 10", _cli.EXIT_USAGE)
    drives = _cli._detect_drives()
    drive = _cli._resolve_drive(str(opts.get("drive", "")), drives)
    if drive is None:
        if _cli._JSON:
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
    _cli._eprint(
        f"scanning "
        f"{drive.get('name') or drive.get('model') or drive['physical_path']}..."
    )
    started_at = _cli.time.monotonic()
    verbose = bool(opts.get("verbose"))

    def on_progress(done: int, total: int) -> None:
        if total > 0:
            elapsed_seconds = max(_cli.time.monotonic() - started_at, 1e-6)
            speed_mbps = done / 1_000_000 / elapsed_seconds
            remaining_bytes = max(total - done, 0)
            eta_seconds = (
                int(remaining_bytes / 1_000_000 / speed_mbps)
                if speed_mbps > 0
                else 0
            )
            if _cli._JSON:
                _cli._emit_json(
                    type="progress",
                    pct=round(done / total * 100, 1),
                    speed=round(speed_mbps, 1),
                    eta=eta_seconds,
                    written=done,
                    total=total,
                )
            else:
                bar = _cli._block_bar(done / total * 100)
                _cli._eprint(
                    f"FLINT {bar} {done / total * 100:.1f}% "
                    f"{speed_mbps:.1f}MB/s ETA {eta_seconds}s"
                )

    result = whole_drive_scan(
        drive["physical_path"],
        retries=retries,
        progress=on_progress,
    )
    if verbose and not result["ok"] and result["bad_sectors"]:
        _cli._eprint(f"\nBad sectors found ({len(result['bad_sectors'])}):")
        for bs in result["bad_sectors"][:50]:
            _cli._eprint(f"  offset: {bs['offset']:,} (length: {bs['length']})")
        if len(result["bad_sectors"]) > 50:
            _cli._eprint(f"  ... and {len(result['bad_sectors']) - 50} more")
    if _cli._JSON:
        _cli._emit_json(
            type="scan",
            ok=result["ok"],
            bad_sectors=result["bad_sectors"],
            drive_size=result["drive_size"],
            speed_mbps=round(result["speed_mbps"], 1),
            error=result["error"],
        )
    if result["ok"]:
        return _cli._result(
            "ok",
            (
                "no bad sectors "
                f"({result['drive_size']} bytes, "
                f"{result['speed_mbps']:.1f} MB/s)"
            ),
            _cli.EXIT_OK,
        )
    return _cli._result(
        "fail",
        (
            f"{len(result['bad_sectors'])} bad sector(s) "
            f"({result['error']})"
        ),
        _cli.EXIT_FAIL,
    )

__all__ = ['_cmd_doctor', '_cmd_list', '_cmd_report', '_cmd_scan', '_cmd_verify', '_cmd_verify_raw']
