"""Headless / scriptable mode.

Modern invocation (no ``--cli`` prefix needed — it is accepted as a
compat alias)::

    flint list
    flint flash  --image <file> --drive <serial|letter|path> --confirm <serial> [--verify] [--resume]
    flint bypass-tpm --drive <serial|letter|path>
    flint verify --drive <serial|letter|path> [--sha256 <hex> --image <file>]
    flint wipe   --drive <serial|letter|path> --confirm <serial> [--method zero|random|nist|dod]
    flint backup --drive <serial|letter|path> --out <file> [--confirm <serial>]
    flint clone  --from <serial|letter|path> --to <serial|letter|path> --confirm <serial of --to>
    flint queue  --file <list.txt> --drive <serial|letter|path> --confirm <serial>
    flint flash-all --image <file> [--image <file> ...] --confirm ARM [--timeout <seconds>]
    flint deploy --image <file> --drive <serial|letter|path> [--drive ...] --confirm ARM
    flint scan   --drive <serial|letter|path> [--retries <1-10>]
    flint report [--out <file>] [--format json|csv|markdown] [--integrity]
    flint doctor
    flint completions
    flint launch
    flint help [<command>]

A bare ``flint`` (no arguments) prints a command overview. The desktop
app is reached with ``flint launch``, with ``flintw``, or by
double-clicking ``flint.exe`` — never by accident from a terminal.

Add ``--json`` anywhere for NDJSON output (:envvar:`FLINT_PROGRESS=json`
is equivalent); add ``--quiet`` to suppress progress and informational
messages. :envvar:`FLINT_VERIFY=1` makes ``flash`` verify by default.

Streams: data and the final ``RESULT`` line go to **stdout**; progress
``FLINT <pct> <speed>MB/s ETA <s>s`` lines and informational notes go
to **stderr**, so scripts can capture stdout as pure data without
``2>&1`` noise. ``completions`` is the exception: its whole stdout is a
shell script, so its ``RESULT`` line goes to **stderr**.

Every command needing elevation is relaunched via UAC automatically when
run unelevated. The privilege-free bucket is ``list``, ``doctor``,
``report``, ``completions``, ``help`` and the read-only ``deploy
--status | --cancel | --retry`` job sub-commands — ``deploy --run``
performs a raw disk write, so it elevates exactly like ``flash``.

Compressed images (``.zip`` / ``.gz`` / ``.xz``, plus ``.zst`` when the
``zstandard`` package is installed) are extracted to a temporary file
before writing: an archive is never written raw. When a
``<image>.sha256`` sidecar sits next to the image it must parse and
match the image digest, otherwise the flash fails before the drive is
touched.

Destructive commands validate against the live drive list and require
typing the full serial of the destroyed drive (``--confirm``); when run
interactively and no ``--confirm`` is passed, the serial is prompted for
instead. Pass ``--yes`` to bypass confirmation for non-interactive
scripts.

Exit codes: 0 ok, 1 failure, 2 cancelled, 3 usage/validation, 4
elevation denied.
"""


import ctypes
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from datetime import datetime
from typing import Any

from PyQt6.QtCore import QCoreApplication, QEventLoop

from core.cli_output import Output

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_CANCELLED = 2
EXIT_USAGE = 3
EXIT_NO_ADMIN = 4

_JSON = False
_QUIET = False
logger = logging.getLogger("flint")
output = Output()


def _sync_output() -> None:
    output.configure(json_mode=_JSON, quiet=_QUIET)


def _colorize(code: str, text: str) -> str:
    _sync_output()
    return output.colorize(code, text)


def _encode_fallback(stream: Any, line: str) -> str:
    return Output.encode_fallback(stream, line)


def _print(line: str) -> None:
    _sync_output()
    output.write(line)


def _eprint(line: str) -> None:
    _sync_output()
    output.write_error(line)


def _emit_json(**fields: object) -> None:
    _sync_output()
    output.emit_json(**fields)


def _result(
    status: str, message: str, exit_code: int, *, to_stderr: bool = False
) -> int:
    _sync_output()
    return output.result(
        status,
        message,
        exit_code,
        to_stderr=to_stderr,
        print_line=_print,
        emit_json=_emit_json,
        colorize=_colorize,
    )


def _block_bar(pct: float, width: int = 16) -> str:
    return Output.block_bar(pct, width)


def _signoff() -> None:
    _sync_output()
    output.signoff()

_WINERROR_HINTS = {
    5: "try running as administrator",
    21: "drive not responding \u2014 check cable and port",
    31: "device hardware failure \u2014 try another USB port",
    1167: "drive was disconnected during operation",
}


def _winerror_hint(exc: BaseException) -> str:
    """Map common Windows error codes to actionable hints."""
    code = getattr(exc, "winerror", None)
    if code is None:
        return ""
    return _WINERROR_HINTS.get(code, "")

def _ensure_cli_stdio() -> None:
    """Give the packaged (windowed) build real stdio for CLI mode.

    PyInstaller builds flint with ``console=False``, so the GUI never
    flashes a console. CLI invocations launched from PowerShell or
    Explorer then have no stdout handle at all and ``print`` raises
    OSError under Python 3.14's stricter stdio handling. When the std
    handles are not real files or pipes (cmd-style redirection), attach
    to the parent console instead so CLI output is visible. In dev there
    is a real console and nothing happens.
    """
    if not getattr(sys, "frozen", False):
        return
    try:
        import msvcrt

        for stream in (sys.stdout, sys.stderr):
            fd = stream.fileno()
            handle = msvcrt.get_osfhandle(fd)
            if handle != -1 and ctypes.windll.kernel32.GetFileType(handle) in (
                1,
                3,
            ):
                return
    except Exception:
        pass
    try:
        # ATTACH_PARENT_PROCESS: reuse the console of the process that
        # launched us, then reopen the standard streams onto it.
        if ctypes.windll.kernel32.AttachConsole(0xFFFFFFFF):
            # These streams must outlive the function; they become
            # sys.stdout/stderr/stdin for the rest of the process.
            sys.stdout = open(  # noqa: SIM115
                "CONOUT$", "w", encoding="utf-8", errors="replace"
            )
            sys.stderr = open(  # noqa: SIM115
                "CONOUT$", "w", encoding="utf-8", errors="replace"
            )
            sys.stdin = open(  # noqa: SIM115
                "CONIN$", "r", encoding="utf-8", errors="replace"
            )
    except Exception:
        pass

from core.commands.common import (
    _APP,
    _CANCEL_GRACE_SECONDS,
    _arm_fleet_confirmation,
    _bypass_tpm_error,
    _check_fake_drive,
    _check_sidecar,
    _confirm_drive,
    _copy_to_clipboard,
    _detect_drives,
    _display_letters,
    _drain_after_cancel,
    _drive_capacity,
    _drive_letters,
    _drives_json,
    _effective_write_mode,
    _ensure_app,
    _env_flag,
    _fat32_preflight,
    _identity_of,
    _interactive,
    _is_backup_image,
    _is_system_disk,
    _iso_digest,
    _missing,
    _payload_capacity_problem,
    _prepare_images,
    _prompt,
    _record_flash_history,
    _require_confirm,
    _resolve_drive,
    _run_worker,
    _serial_of,
    _source_on_target_error,
    _unsupported_compression,
)
from core.commands.completions import (
    _BASH_COMPLETION,
    _POWERSHELL_COMPLETION,
    _ZSH_COMPLETION,
    _cmd_completions,
    _cmd_launch,
)
from core.commands.deploy import _cmd_deploy
from core.commands.discovery import (
    _cmd_doctor,
    _cmd_list,
    _cmd_report,
    _cmd_scan,
    _cmd_verify,
    _cmd_verify_raw,
)
from core.commands.parser import (
    _ALL_OPTIONS,
    _COMMAND_HELP,
    _COMMAND_OPTS,
    _COMMAND_SUMMARY,
    _FLAG_OPTS,
    _METHODS,
    _OPTION_HELP,
    _OVERVIEW_GROUPS,
    _VALUE_OPTS,
    _WRITE_MODE_ALIASES,
    _WRITE_OPTION_COMMANDS,
    _command_help,
    _opts,
    _usage,
    _validate_command_opts,
    _validate_write_opts,
    _zsh_option_lines,
    command_overview,
)
from core.commands.storage import _cmd_backup, _cmd_clone
from core.commands.write import (
    _cmd_bypass_tpm,
    _cmd_flash,
    _cmd_flash_all,
    _cmd_queue,
    _cmd_wipe,
    parse_queue_file,
)
from core.elevation import (
    _ELEVATION_IDENTITY_ARGS,
    _ELEVATION_PATH_ARGS,
    _ELEVATION_POLL_SECONDS,
    _ELEVATION_PROMPT_TIMEOUT_SECONDS,
    _ELEVATION_STATUS_ARG,
    _ELEVATION_STATUS_IDENTITY_ARG,
    _ELEVATION_STDERR_ARG,
    _ELEVATION_STDERR_IDENTITY_ARG,
    _ELEVATION_STDOUT_ARG,
    _ELEVATION_STDOUT_IDENTITY_ARG,
    _FILE_ATTRIBUTE_REPARSE_POINT,
    _POWERSHELL,
    _attach_text_stream,
    _consume_elevation_args,
    _create_elevation_file,
    _elevated_child_running,
    _elevation_status_begin,
    _elevation_status_end,
    _file_identity,
    _FileIdentity,
    _format_file_identity,
    _is_link_or_reparse,
    _open_verified_elevation_file,
    _parse_file_identity,
    _ps_quote,
    _read_elevation_status,
    _read_verified_elevation_text,
    _redirect_elevated_output,
    _remove_elevation_dir,
    _run_elevated_relaunch,
    _stop_elevation_relay,
    _wait_for_elevated_child,
    ensure_elevated,
)

_COMMANDS = {
    "list": _cmd_list,
    "flash": _cmd_flash,
    "bypass-tpm": _cmd_bypass_tpm,
    "verify": _cmd_verify,
    "wipe": _cmd_wipe,
    "backup": _cmd_backup,
    "clone": _cmd_clone,
    "queue": _cmd_queue,
    "flash-all": _cmd_flash_all,
    "deploy": _cmd_deploy,
    "doctor": _cmd_doctor,
    "report": _cmd_report,
    "completions": _cmd_completions,
    "scan": _cmd_scan,
    "launch": _cmd_launch,
}

def _main(argv: list[str] | None = None) -> int:
    _ensure_cli_stdio()
    global _JSON, _QUIET
    # L21: one stderr handler for every core logger, configured here and
    # nowhere else (main.py's setup_logging covers the GUI path only).
    # Runs after _ensure_cli_stdio so the handler binds the real stderr.
    # C02: honor the user's log_level setting (previously CLI-only
    # WARNING); a missing/corrupt setting falls back to WARNING inside
    # setup_cli_logging.
    from core.log import setup_cli_logging

    try:
        from core import settings as _settings

        cli_level = str(_settings.get("log_level") or "WARNING")
    except Exception:
        cli_level = "WARNING"
    setup_cli_logging(level=cli_level)
    # L20: remember the caller's own argument list. Dispatch and the UAC
    # relaunch must use the same arguments — an embedded cli.main([...])
    # must never re-launch the host process's real sys.argv.
    original = list(sys.argv[1:] if argv is None else argv)
    argv = list(original)

    # Reset invocation-specific flags so repeated main() calls in tests or
    # embedded use do not inherit the previous invocation's output mode.
    _JSON = (
        os.environ.get("FLINT_PROGRESS", "").strip().lower() == "json"
        or "--json" in argv
    )
    _QUIET = "--quiet" in argv
    _sync_output()

    # L18: strip every --cli token, not just the first one, so a doubled
    # "flint --cli --cli list" does not fail strict validation.
    if "--cli" in argv:
        argv = [arg for arg in argv if arg != "--cli"]
    if "--json" in argv:
        argv = [arg for arg in argv if arg != "--json"]
    if argv == ["--version"]:
        # Only a bare top-level --version prints the version. Anywhere else
        # it is an unknown option, so `flint flash ... --version` can never
        # silently turn a destructive command into an exit-0 no-op.
        from core.version import APP_VERSION

        # L19: the banner is informational; the RESULT line (both modes)
        # is what makes the exit-0 outcome visible to scripts.
        if _JSON:
            return _result("ok", f"Flint v{APP_VERSION}", EXIT_OK)
        title = f"\u2b21 Flint  v{APP_VERSION}"
        tagline = "Write. Verify. Trust."
        w = max(len(title), len(tagline)) + 2
        bar = "\u2500" * w
        _eprint(f"\u250c{bar}\u2510")
        _eprint(f"\u2502 {title:<{w}}\u2502")
        _eprint(f"\u2502 {tagline:<{w}}\u2502")
        _eprint(f"\u2514{bar}\u2518")
        return _result("ok", f"Flint v{APP_VERSION}", EXIT_OK)
    if not argv:
        # The overview itself carries the banner; stderr stays clean so
        # piping stdout into a file does not duplicate it.
        if _JSON:
            return _result("ok", "no command given", EXIT_OK)
        _print(_usage())
        return _result("ok", "no command given", EXIT_OK)
    first = argv[0]
    if first in ("help", "--help", "-h"):
        text = (
            _command_help(argv[1])
            if len(argv) >= 2 and (argv[1] in _COMMANDS or argv[1] == "help")
            else _usage()
        )
        if _JSON:
            return _result("ok", text, EXIT_OK)
        _print(text)
        return _result("ok", "help", EXIT_OK)
    command = first
    if command not in _COMMANDS:
        _eprint(f"unknown command: {command}")
        _result("fail", f"unknown command: {command}", EXIT_USAGE)
        _eprint(_usage())
        return EXIT_USAGE
    rest = argv[1:]
    if "--help" in rest or "-h" in rest:
        text = _command_help(command)
        if _JSON:
            return _result("ok", text, EXIT_OK)
        _print(text)
        return _result("ok", "help", EXIT_OK)

    opts, error = _opts(rest)
    if error:
        _result("fail", error, EXIT_USAGE)
        _eprint(_usage())
        return EXIT_USAGE

    invalid = _validate_command_opts(command, opts)
    if invalid:
        _result("fail", invalid, EXIT_USAGE)
        _eprint(_usage())
        return EXIT_USAGE

    bad_write_opt = _validate_write_opts(command, opts)
    if bad_write_opt:
        _result("fail", bad_write_opt, EXIT_USAGE)
        _eprint(_usage())
        return EXIT_USAGE

    # D09/B05: only the genuinely read-only paths skip the UAC relaunch.
    # ``deploy --run`` performs a destructive raw write, so it leaves this
    # bucket and elevates (and gets its QCoreApplication) like ``flash``.
    deploy_read_only = command == "deploy" and not opts.get("run") and any(
        opts.get(name) for name in ("status", "cancel", "retry")
    )
    # ``launch`` is included so an embedded call never triggers a UAC
    # relaunch: the real 'flint launch' is intercepted by main.main and
    # handles elevation inside the GUI itself.
    if command in ("list", "doctor", "report", "completions", "launch") or deploy_read_only:
        # No privileges needed: skip the UAC relaunch.
        return _COMMANDS[command](opts)

    if command in ("flash-all", "deploy"):
        images = [
            rest[i + 1]
            for i in range(len(rest) - 1)
            if rest[i] == "--image"
        ]
        opts["images"] = images
        if command == "deploy":
            opts["drives"] = [
                rest[i + 1]
                for i in range(len(rest) - 1)
                if rest[i] == "--drive"
            ]

    # L20: rebuild the relaunch from the arguments this invocation was
    # given (not from sys.argv). When running from a pip console-script
    # launcher or frozen .exe, sys.argv[0] is the launcher exe itself —
    # pass it directly.
    program = sys.argv[0]
    if program.lower().endswith(".exe") and os.path.isfile(program):
        launch_argv = [program, *original]
    else:
        launch_argv = [sys.executable, program, *original]
    elevated = ensure_elevated(launch_argv)
    if elevated is not None:
        return elevated

    _app = QCoreApplication.instance() or QCoreApplication([])
    _DESTRUCTIVE = {"flash", "wipe", "clone", "backup", "queue", "flash-all", "deploy"}
    try:
        rc = _COMMANDS[command](opts)
        if rc == EXIT_OK and command in _DESTRUCTIVE:
            _signoff()
        return rc
    except KeyboardInterrupt:
        return _result("canceled", "interrupted by user", EXIT_CANCELLED)
    except Exception as exc:  # never die silently in scripts
        hint = _winerror_hint(exc)
        message = f"internal error: {exc}" + (f" \u2014 {hint}" if hint else "")
        return _result("fail", message, EXIT_FAIL)

def main(argv: list[str] | None = None) -> int:
    """Entry point that also feeds the UAC relay's completion protocol.

    The elevated child reports ``started <pid>`` before doing any work and
    ``exited <rc>`` when it finishes.  That lets the parent bound only the
    UAC prompt while still waiting indefinitely for a long write.

    The relay's internal path flags are consumed before dispatch so they
    never appear in help, parsing or a grandchild's ``sys.argv``.
    """
    explicit_argv = argv is not None
    args = list(sys.argv[1:] if argv is None else argv)
    relay_paths, relay_identities = _consume_elevation_args(args)
    if not explicit_argv:
        sys.argv = [sys.argv[0], *args]
    stdout_identity = relay_identities.get("stdout")
    stderr_identity = relay_identities.get("stderr")
    status_identity = relay_identities.get("status")
    if not _redirect_elevated_output(
        relay_paths.get("stdout"),
        relay_paths.get("stderr"),
        stdout_identity,
        stderr_identity,
    ):
        # Fail closed: tampered relay files must not let a privileged child
        # run unobserved or write through a swapped path.
        return EXIT_FAIL
    status_path: str | None = None
    if relay_paths.get("status"):
        status_path = _elevation_status_begin(
            relay_paths.get("status"), status_identity
        )
        if status_path is None:
            return EXIT_FAIL
    try:
        rc = _main(args)
    except BaseException:
        _elevation_status_end(status_path, EXIT_FAIL, status_identity)
        raise
    _elevation_status_end(status_path, rc, status_identity)
    return rc


__all__ = [
    "_ALL_OPTIONS",
    "_APP",
    "_BASH_COMPLETION",
    "_CANCEL_GRACE_SECONDS",
    "_COMMANDS",
    "_COMMAND_HELP",
    "_COMMAND_OPTS",
    "_COMMAND_SUMMARY",
    "_ELEVATION_IDENTITY_ARGS",
    "_ELEVATION_PATH_ARGS",
    "_ELEVATION_POLL_SECONDS",
    "_ELEVATION_PROMPT_TIMEOUT_SECONDS",
    "_ELEVATION_STATUS_ARG",
    "_ELEVATION_STATUS_IDENTITY_ARG",
    "_ELEVATION_STDERR_ARG",
    "_ELEVATION_STDERR_IDENTITY_ARG",
    "_ELEVATION_STDOUT_ARG",
    "_ELEVATION_STDOUT_IDENTITY_ARG",
    "_FILE_ATTRIBUTE_REPARSE_POINT",
    "_FLAG_OPTS",
    "_JSON",
    "_METHODS",
    "_OPTION_HELP",
    "_OVERVIEW_GROUPS",
    "_POWERSHELL",
    "_POWERSHELL_COMPLETION",
    "_QUIET",
    "_VALUE_OPTS",
    "_WINERROR_HINTS",
    "_WRITE_MODE_ALIASES",
    "_WRITE_OPTION_COMMANDS",
    "_ZSH_COMPLETION",
    "Any",
    "ExitStack",
    "Output",
    "QCoreApplication",
    "QEventLoop",
    "_FileIdentity",
    "_arm_fleet_confirmation",
    "_attach_text_stream",
    "_block_bar",
    "_bypass_tpm_error",
    "_check_fake_drive",
    "_check_sidecar",
    "_cmd_backup",
    "_cmd_bypass_tpm",
    "_cmd_clone",
    "_cmd_completions",
    "_cmd_deploy",
    "_cmd_doctor",
    "_cmd_flash",
    "_cmd_flash_all",
    "_cmd_launch",
    "_cmd_list",
    "_cmd_queue",
    "_cmd_report",
    "_cmd_scan",
    "_cmd_verify",
    "_cmd_verify_raw",
    "_cmd_wipe",
    "_colorize",
    "_command_help",
    "_confirm_drive",
    "_consume_elevation_args",
    "_copy_to_clipboard",
    "_create_elevation_file",
    "_detect_drives",
    "_display_letters",
    "_drain_after_cancel",
    "_drive_capacity",
    "_drive_letters",
    "_drives_json",
    "_effective_write_mode",
    "_elevated_child_running",
    "_elevation_status_begin",
    "_elevation_status_end",
    "_emit_json",
    "_encode_fallback",
    "_ensure_app",
    "_ensure_cli_stdio",
    "_env_flag",
    "_eprint",
    "_fat32_preflight",
    "_file_identity",
    "_format_file_identity",
    "_identity_of",
    "_interactive",
    "_is_backup_image",
    "_is_link_or_reparse",
    "_is_system_disk",
    "_iso_digest",
    "_main",
    "_missing",
    "_open_verified_elevation_file",
    "_opts",
    "_parse_file_identity",
    "_payload_capacity_problem",
    "_prepare_images",
    "_print",
    "_prompt",
    "_ps_quote",
    "_read_elevation_status",
    "_read_verified_elevation_text",
    "_record_flash_history",
    "_redirect_elevated_output",
    "_remove_elevation_dir",
    "_require_confirm",
    "_resolve_drive",
    "_result",
    "_run_elevated_relaunch",
    "_run_worker",
    "_serial_of",
    "_signoff",
    "_source_on_target_error",
    "_stop_elevation_relay",
    "_sync_output",
    "_unsupported_compression",
    "_usage",
    "_validate_command_opts",
    "_validate_write_opts",
    "_wait_for_elevated_child",
    "_winerror_hint",
    "_zsh_option_lines",
    "command_overview",
    "ctypes",
    "datetime",
    "ensure_elevated",
    "json",
    "logger",
    "logging",
    "main",
    "os",
    "output",
    "parse_queue_file",
    "re",
    "shutil",
    "stat",
    "subprocess",
    "sys",
    "tempfile",
    "time",
]
