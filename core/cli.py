"""Headless / scriptable mode.

Modern invocation (no ``--cli`` prefix needed — it is accepted as a
compat alias)::

    flint list
    flint flash  --image <file> --drive <serial|letter|path> --confirm <serial> [--verify] [--resume]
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

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_CANCELLED = 2
EXIT_USAGE = 3
EXIT_NO_ADMIN = 4

_VALUE_OPTS = {
    "image",
    "drive",
    "out",
    "file",
    "method",
    "confirm",
    "from",
    "to",
    "sha256",
    "timeout",
    "retries",
    "shell",
    "partition-scheme",
    "filesystem",
    "write-mode",
    "parallel",
    "job",
    "format",
}
_FLAG_OPTS = {
    "verify",
    "json",
    "help",
    "skip-flashed",
    "yes",
    "quiet",
    "dry-run",
    "copy-report",
    "verbose",
    "resume",
    "bypass-tpm",
    "check-fake",
    "integrity",
    "status",
    "cancel",
    "retry",
    "run",
}

_METHODS = ("zero", "random", "nist", "dod")

# D10: the completion scripts are generated from these two sets so a flag
# added here can never be missing from the PowerShell/bash/zsh lists.
_OPTION_HELP: dict[str, str] = {
    "image": "ISO/IMG/DD image file",
    "drive": "target drive serial, letter, or path",
    "out": "output file",
    "file": "queue file listing images",
    "method": "erasure pattern (zero|random|nist|dod)",
    "confirm": "serial of the target drive",
    "from": "source drive serial or letter",
    "to": "target drive serial or letter",
    "sha256": "expected SHA-256 digest",
    "timeout": "timeout in seconds",
    "retries": "retries per failed read",
    "shell": "completion shell (powershell|bash|zsh)",
    "partition-scheme": "partition table type (gpt|mbr)",
    "filesystem": "filesystem (fat32|ntfs|exfat)",
    "write-mode": "write mode (auto|dd|filecopy)",
    "parallel": "concurrent targets (1-8)",
    "job": "deployment job id",
    "format": "export format (json|csv|markdown)",
    "verify": "read back and compare digests",
    "json": "NDJSON machine-readable output",
    "help": "show help",
    "skip-flashed": "skip drives already flashed",
    "yes": "bypass confirmation",
    "quiet": "suppress progress messages",
    "dry-run": "preview without performing",
    "copy-report": "copy flash report to clipboard",
    "verbose": "extra detail",
    "resume": "resume an interrupted write",
    "bypass-tpm": "patch boot.wim to skip Windows 11 TPM",
    "check-fake": "probe for counterfeit capacity",
    "integrity": "verify audited history records",
    "status": "list persisted deployment jobs",
    "cancel": "cancel a queued deployment job",
    "retry": "return a failed job to queued state",
    "run": "execute a persisted deployment job",
    "version": "show version",
    "cli": "legacy compat prefix",
}
_ALL_OPTIONS: list[str] = sorted(
    f"--{name}"
    for name in _VALUE_OPTS | _FLAG_OPTS | {"version", "cli"}
)


def _zsh_option_lines() -> str:
    """One zsh ``_arguments`` entry per option, value-taking ones first-class."""
    lines = []
    for name in (n[2:] for n in _ALL_OPTIONS):
        desc = _OPTION_HELP.get(name, name)
        if name in ("image", "out", "file"):
            lines.append(f"        '--{name}[{desc}]':file:_files'")
        elif name in _VALUE_OPTS:
            lines.append(f"        '--{name}[{desc}]:'")
        else:
            lines.append(f"        '--{name}[{desc}]'")
    return "\n".join(lines)


_JSON = False
_QUIET = False
logger = logging.getLogger("flint")


def _colorize(code: str, text: str) -> str:
    """Wrap text in an ANSI colour when stdout is an interactive terminal."""
    if _JSON:
        return text
    try:
        if sys.stdout is None or not sys.stdout.isatty():
            return text
    except (AttributeError, OSError):
        return text
    return f"\033[{code}m{text}\033[0m"


def _encode_fallback(stream: Any, line: str) -> str:
    """Re-encode *line* for a stream that rejected it (B17).

    Redirected consoles are ANSI-codepage pipes (cp1252 on most Windows
    boxes), where the Unicode RESULT icons/box drawing cannot encode.
    Round-tripping through the stream's own codec with ``errors="replace"``
    guarantees a printable line for any encoding.
    """
    enc = getattr(stream, "encoding", None) or "ascii"
    try:
        return line.encode(enc, errors="replace").decode(enc)
    except Exception:
        return line.encode("ascii", errors="replace").decode("ascii")


def _print(line: str) -> None:
    """Data line: stdout (RESULT, DRIVE, help, JSON)."""
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        # B17: a RESULT line must never crash the CLI just because the
        # consumer's pipe uses a legacy codepage.
        try:
            print(_encode_fallback(sys.stdout, line), flush=True)
        except OSError:
            pass
    except OSError:
        pass


def _eprint(line: str) -> None:
    """Informational line: stderr (progress, notes, usage errors)."""
    if _QUIET:
        return
    try:
        print(line, file=sys.stderr, flush=True)
    except UnicodeEncodeError:
        try:
            print(_encode_fallback(sys.stderr, line), file=sys.stderr, flush=True)
        except OSError:
            pass
    except OSError:
        pass


def _emit_json(**fields: object) -> None:
    _print(json.dumps(fields, separators=(",", ":")))


_WINERROR_HINTS: dict[int, str] = {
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


def _result(
    status: str, message: str, exit_code: int, *, to_stderr: bool = False
) -> int:
    """Emit the final machine-readable line and return the exit code.

    ``to_stderr`` routes the text-mode line away from stdout, for the one
    command whose whole stdout payload is a document (``completions``)."""
    if _JSON:
        _emit_json(type="result", status=status, message=message, exit=exit_code)
    else:
        icons = {
            "ok": ("✓", "32"),
            "fail": ("✗", "31"),
            "canceled": ("⚠", "33"),
            "cancelled": ("⚠", "33"),
        }
        icon, colour = icons.get(status, ("", "33"))
        prefix = f"{icon} " if icon else ""
        line = _colorize(colour, f"{prefix}RESULT {status}: {message}")
        if to_stderr:
            try:
                print(line, file=sys.stderr, flush=True)
            except OSError:
                pass
        else:
            _print(line)
    return exit_code


def _env_flag(name: str) -> bool:
    value = os.environ.get(name, "").strip().lower()
    return value in ("1", "true", "yes", "on")


def _missing(opts: dict[str, object], name: str, syntax: str) -> str | None:
    """Return a missing-required-option message when *name* was not supplied.

    Distinguishes a required flag being absent from the flag being given a
    value that does not exist (which the caller reports separately)."""
    if str(opts.get(name, "")).strip():
        return None
    return f"missing required option --{name} <{syntax}>"


def _block_bar(pct: float, width: int = 16) -> str:
    """Render a block-character progress bar: ▓▓▓▓▓░░░░░."""
    fill = int(pct / 100 * width)
    return "\u2593" * fill + "\u2591" * (width - fill)


def _signoff() -> None:
    """Print a short branded sign-off after successful destructive commands."""
    if _JSON:
        return
    _eprint("\n  \u2b21 Flint out.")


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


def _interactive() -> bool:
    try:
        return bool(sys.stdin is not None and sys.stdin.isatty())
    except Exception:
        return False


def _prompt(prompt: str) -> str | None:
    """Read one line from the interactive terminal; None on failure."""
    if not _interactive():
        return None
    try:
        _eprint(prompt)
        line = input()
    except EOFError:
        return None
    except OSError:
        return None
    return line


# ---------------------------------------------------------------------------
# Option parsing and help
# ---------------------------------------------------------------------------


def _opts(argv: list[str]) -> tuple[dict[str, object], str | None]:
    """Parse ``--name value`` pairs; return ``(opts, error)``."""
    opts: dict[str, object] = {}
    i = 0
    missing_value_errors = {
        "image": "requires --image <file>",
        "drive": "requires --drive <serial|letter|path>",
        "out": "requires --out <file>",
        "file": "requires --file <file>",
        "method": "requires --method <zero|random|nist|dod>",
        "confirm": "requires --confirm <serial>",
        "from": "requires --from <serial|letter|path>",
        "to": "requires --to <serial|letter|path>",
        "sha256": "requires --sha256 <hex>",
        "timeout": "requires --timeout <seconds>",
        "retries": "requires --retries <1-10>",
    }
    while i < len(argv):
        arg = argv[i]
        if not arg.startswith("--"):
            return {}, f"unexpected argument: {arg}"
        name = arg[2:]
        if name in _VALUE_OPTS:
            if i + 1 >= len(argv):
                return {}, missing_value_errors.get(
                    name, f"missing value for --{name}"
                )
            opts[name] = argv[i + 1]
            i += 2
        elif name in _FLAG_OPTS or name == "cli":
            opts[name] = True
            i += 1
        else:
            return {}, f"unknown option: --{name}"
    return opts, None


_COMMAND_HELP: dict[str, str] = {
    "list": (
        "flint list\n"
        "  Print every detected drive with the serial that --confirm expects.\n"
        "  Needs no privileges; drive discovery can be the very first step of\n"
        "  a script (serials are printed exactly as they must be confirmed).\n"
        "  Options: --json\n"
        "  Example: flint list\n"
    ),
    "flash": (
        "flint flash --image <file> --drive <serial|letter|path>\n"
        "           [--confirm <serial> | --yes] [--verify] [--bypass-tpm]\n"
        "           [--partition-scheme gpt|mbr] [--filesystem fat32|ntfs|exfat]\n"
        "           [--write-mode auto|dd|filecopy] [--quiet]\n"
        "  Write an image to a drive, erasing everything on it. The image\n"
        "  is written raw (no filesystem) and verified by default when\n"
        "  FLINT_VERIFY=1 or --verify is given.\n"
        "  --image  <file>        the ISO/IMG/DD image to write\n"
        "  --drive  <serial|letter|path>\n"
        "                         target drive (see 'flint list')\n"
        "  --confirm <serial>     full serial of the target drive; when run\n"
        "                         interactively it can be omitted and is\n"
        "                         prompted for instead\n"
        "  --yes                  bypass drive confirmation without prompting\n"
        "  --verify               read back the drive and compare digests\n"
        "  --bypass-tpm           patch boot.wim to skip Windows 11 TPM,\n"
        "                         Secure Boot and RAM checks (file-copy mode)\n"
        "  --partition-scheme gpt|mbr\n"
        "                         partition table type (default: auto)\n"
        "  --filesystem fat32|ntfs|exfat\n"
        "                         filesystem for file-copy mode (default: fat32)\n"
        "  --write-mode auto|dd|filecopy\n"
        "                         auto picks per image; dd writes raw byte-for-byte\n"
        "                         and filecopy repartitions and copies files. The\n"
        "                         aliases 'raw' (for dd) and 'file-copy' (for\n"
        "                         filecopy) are accepted too (default: auto)\n"
        "  --check-fake           probe the drive for counterfeit capacity\n"
        "                         before flashing (non-destructive, ~1 s)\n"
        "  --resume               continue an interrupted write from the last\n"
        "                         saved offset (reads '<image>.flint_job.json');\n"
        "                         only meaningful for raw writes to the same drive\n"
        "  --quiet                suppress progress and informational messages\n"
        "  Example: flint flash --image C:\\images\\ubuntu-24.04.iso --drive E: --confirm 4C530001270509112345\n"
    ),
    "verify": (
        "flint verify --drive <serial|letter|path>\n"
        "             [--sha256 <hex> --image <file>]\n"
        "  Verify a drive. Without --sha256 it is a read-only bad-block scan\n"
        "  of the whole drive. With --sha256 and --image only the image's\n"
        "  byte range is compared; without --image the whole drive is hashed.\n"
        "  Example: flint verify --drive E: --sha256 0a4b8c… --image C:\\images\\ubuntu-24.04.iso\n"
    ),
    "wipe": (
        "flint wipe --drive <serial|letter|path>\n"
        "          [--confirm <serial> | --yes] [--method zero|random|nist|dod]\n"
        "          [--quiet]\n"
        "  Erase a drive, destroy all data on it.\n"
        "  --method zero|random|nist|dod   erasure pattern (default zero)\n"
        "  --yes                          bypass drive confirmation without prompting\n"
        "  --quiet                        suppress progress and informational messages\n"
        "  Example: flint wipe --drive E: --confirm 4C530001270509112345 --method nist\n"
    ),
    "backup": (
        "flint backup --drive <serial|letter|path> --out <file>\n"
        "             [--confirm <serial>] [--yes] [--quiet]\n"
        "  Copy a drive byte-for-byte into an image file. Read-only, so\n"
        "  confirmation is optional.\n"
        "  --yes                  continue without optional serial validation\n"
        "  --quiet                suppress progress and informational messages\n"
        "  Example: flint backup --drive E: --out C:\\backups\\stick.img\n"
    ),
    "clone": (
        "flint clone --from <serial|letter|path> --to <serial|letter|path>\n"
        "            [--confirm <serial of --to> | --yes] [--quiet]\n"
        "  Copy one drive to another byte-for-byte. Only the target needs\n"
        "  confirmation; it must be at least as large as the source.\n"
        "  --yes                  bypass target confirmation without prompting\n"
        "  --quiet                suppress progress and informational messages\n"
        "  Example: flint clone --from E: --to F: --confirm 4C530001270509112346\n"
    ),
    "queue": (
        "flint queue --file <list.txt> --drive <serial|letter|path>\n"
        "            [--confirm <serial> | --yes] [--verify] [--bypass-tpm]\n"
        "            [--write-mode auto|dd|filecopy] [--quiet]\n"
        "  Flash every image listed in a file (one per line; # comments\n"
        "  allowed) to the same drive, stopping on the first failure.\n"
        "  --yes                  bypass drive confirmation without prompting\n"
        "  --verify               read back and compare digests\n"
        "  --write-mode auto|dd|filecopy\n"
        "                         write mode for every image (default: auto)\n"
        "  --bypass-tpm           patch boot.wim (needs file-copy mode)\n"
        "  --quiet                suppress progress and informational messages\n"
        "  Example: flint queue --file jobs.txt --drive E: --confirm 4C530001270509112345\n"
    ),
    "flash-all": (
        "flint flash-all --image <file> [--image <file> ...]\n"
        "                [--confirm ARM | --yes] [--timeout <seconds>]\n"
        "                [--skip-flashed] [--parallel <1-8>] [--quiet]\n"
        "  Fleet mode for scripts: flash every queued image to every drive\n"
        "  that is (or becomes) plugged in, one drive after another, until\n"
        "  the budget expires. A drive is skipped if any image does not fit;\n"
        "  a drive is flashed only once per run; a failed flash aborts the\n"
        "  fleet immediately.\n"
        "  --confirm ARM          arm the fleet; must be the literal word ARM\n"
        "                         (prompted for when run interactively)\n"
        "  --yes                  arm fleet mode without prompting\n"
        "  --timeout <seconds>    total budget; stop watching after this\n"
        "                         (default 3600); interrupt earlier with Ctrl+C\n"
        "  --skip-flashed         skip drives already flashed with the same image\n"
        "  --parallel <1-8>      concurrent target drives (default 1);\n"
        "                         every queued image is flashed per drive\n"
        "  --write-mode auto|dd|filecopy\n"
        "                         write mode for every image (default: auto)\n"
        "  --bypass-tpm           patch boot.wim (needs file-copy mode)\n"
        "  --quiet                suppress progress and informational messages\n"
        "  Example: flint flash-all --image C:\\images\\agent.iso --confirm ARM\n"
    ),
    "deploy": (
        "flint deploy --image <file> --drive <serial|letter|path> [--drive ...]\n"
        "             [--confirm ARM | --yes] [--parallel <1-8>]\n"
        "             [--write-mode auto|dd|filecopy] [--bypass-tpm]\n"
        "  Deploy one image to explicit target drives concurrently.\n"
        "  Each target is tracked independently and failures do not erase\n"
        "  the result of other targets. Default concurrency is 2.\n"
        "  --status               list persisted deployment jobs (no privileges)\n"
        "  --cancel --job <id>    cancel a queued/resumable job\n"
        "  --retry --job <id>     return a failed job to queued state\n"
        "  --run --job <id>       execute or resume a persisted job (writes,\n"
        "                         so it elevates like 'flint flash'; the other\n"
        "                         job sub-commands need no privileges)\n"
        "  Example: flint deploy --image C:\\images\\ubuntu-24.04.iso --drive E: --drive F: --confirm ARM --verify\n"
        "           flint deploy --status\n"
    ),
    "doctor": (
        "flint doctor\n"
        "  Print a diagnostic report: version, runtime, Python, OS,\n"
        "  architecture, elevation, native-writer availability and the live\n"
        "  drive list.\n"
        "  Options: --json\n"
        "  Example: flint doctor\n"
    ),
    "report": (
        "flint report [--out <file>] [--format json|csv|markdown] [--integrity]\n"
        "  Export local operation history or verify its hash-chain integrity.\n"
        "  --out <file>  copy the history JSON to a destination path\n"
        "  --format json|csv|markdown\n"
        "                export format for --out (default json)\n"
        "  --integrity   fail if an audited record was changed or reordered\n"
        "  Example: flint report --integrity\n"
        "           flint report --out C:\\reports\\flint-history.csv --format csv\n"
    ),
    "completions": (
        "flint completions [--shell powershell|bash|zsh]\n"
        "  Print a shell completion script. Default is PowerShell.\n"
        "  --shell bash     generate bash completion script\n"
        "  --shell zsh      generate zsh completion script\n"
        "  --shell powershell  generate PowerShell completion script (default)\n"
        "  PowerShell: flint completions | Out-File -Append $PROFILE\n"
        "  Bash: flint completions --shell bash | sudo tee /etc/bash_completion.d/flint\n"
        "  Zsh: flint completions --shell zsh > /usr/local/share/zsh/site-functions/_flint\n"
        "  Example: flint completions | Out-File -Append $PROFILE\n"
    ),
    "scan": (
        "flint scan --drive <serial|letter|path> [--retries <1-10>] [--verbose] [--quiet]\n"
        "  Read every sector on a drive to find unreadable media.\n"
        "  Read-only; does not modify the drive. No image needed.\n"
        "  --retries <1-10>   retries per failed read (default 3)\n"
        "  --verbose          print up to 50 bad-sector offsets on failure\n"
        "  --quiet            suppress progress and informational messages\n"
        "  Example: flint scan --drive E: --retries 5 --verbose\n"
    ),
    "launch": (
        "flint launch\n"
        "  Open the Flint desktop app. Takes no options; if the app is\n"
        "  already running its window is brought to the front. Elevation\n"
        "  is requested by the app itself when needed. 'flintw' and\n"
        "  double-clicking flint.exe open the same app.\n"
        "  Example: flint launch\n"
    ),
    "help": (
        "flint help [<command>]\n"
        "  Show the command overview, or detailed help for one command.\n"
        "  'flint <command> --help' and 'flint <command> -h' are equivalent\n"
        "  ways to ask for the same text.\n"
        "  Example: flint help flash\n"
    ),
}

# One-line descriptions for the overview screen and the zsh completion
# script — a single source so the two can never drift apart.
_COMMAND_SUMMARY: dict[str, str] = {
    "list": "List removable drives with the serial --confirm expects",
    "flash": "Write an image to a drive, erasing everything on it",
    "verify": "Verify a drive against a SHA-256 checksum or scan for bad blocks",
    "wipe": "Erase a drive (zero, random, nist, or DoD passes)",
    "backup": "Copy a drive byte-for-byte into an image file",
    "clone": "Copy one drive to another byte-for-byte",
    "queue": "Flash every image listed in a file, one after another",
    "flash-all": "Fleet mode \u2014 flash every queued image to every drive",
    "deploy": "Deploy one image to explicit target drives concurrently",
    "doctor": "Print a diagnostic report of this machine",
    "report": "Export or verify the local operation history",
    "completions": "Print a shell completion script",
    "scan": "Read every sector of a drive to find unreadable media",
    "launch": "Open the Flint desktop app",
    "help": "Show help for a command",
}

# Grouping for the overview screen only (the dispatcher stays flat).
_OVERVIEW_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Write images", ("flash", "queue", "flash-all", "deploy")),
    ("Inspect drives & media", ("list", "scan", "verify", "doctor")),
    ("Maintain drives", ("wipe", "backup", "clone", "report")),
    ("App & shell", ("launch", "completions", "help")),
)


def _usage(*, plain: bool = False) -> str:
    """Render the command overview shown for a bare ``flint`` and for help.

    ``plain`` omits ANSI colour, for callers such as the GUI dialog that
    show the text outside a terminal.
    """
    from core.version import APP_VERSION

    def heading(text: str) -> str:
        return text if plain else _colorize("90", text)

    width = max(len(name) for name in _COMMAND_SUMMARY) + 2
    lines = [
        f"  \u2b21 Flint v{APP_VERSION}",
        "  Write. Verify. Trust.",
        "",
        "Usage: flint <command> [options]",
        "",
    ]
    for title, names in _OVERVIEW_GROUPS:
        lines.append(heading(title))
        for name in names:
            lines.append(f"  {name:<{width}}  {_COMMAND_SUMMARY[name]}")
        lines.append("")
    hints = (
        ("flint list", "Show the drives attached to this machine"),
        ("flint <command> --help", "Detailed help for any command"),
        ("flint launch", "Open the desktop app"),
    )
    hint_width = max(len(cmd) for cmd, _ in hints) + 2
    lines.append(heading("Get started"))
    for cmd, hint in hints:
        lines.append(f"  {cmd:<{hint_width}}  {hint}")
    lines.extend(
        [
            "",
            "Docs: https://flintweb.vercel.app/cli",
            "",
            "Run 'flint <command> --help' or 'flint help <command>' for details.",
            "Run 'flint --version' for the version.",
        ]
    )
    return "\n".join(lines)


def command_overview() -> str:
    """Plain-text command overview for callers without a terminal (GUI)."""
    return _usage(plain=True)


def _command_help(name: str) -> str:
    return _COMMAND_HELP.get(name, _usage())


# ---------------------------------------------------------------------------
# Elevation
# ---------------------------------------------------------------------------


#: Budget for the UAC prompt only.  The operation itself deliberately has
#: **no** wall-clock timeout: killing the relay after 60 s used to leave the
#: elevated child writing to the drive while the parent reported failure.
_ELEVATION_PROMPT_TIMEOUT_SECONDS = 60.0
_ELEVATION_POLL_SECONDS = 0.1
#: The elevated child writes "started <pid>" / "exited <rc>" here so the
#: parent can distinguish an unanswered UAC prompt from a long-running write.
_ELEVATION_STATUS_ARG = "--elevation-status"
#: ``Start-Process -Verb RunAs`` cannot be combined with
#: ``-RedirectStandardOutput``/``-RedirectStandardError`` (mutually
#: exclusive parameter sets on Windows PowerShell 5.1).  The paths also
#: travel as arguments because the elevation broker is not required to
#: preserve this process's environment block.
_ELEVATION_STDOUT_ARG = "--elevation-stdout"
_ELEVATION_STDERR_ARG = "--elevation-stderr"
_ELEVATION_PATH_ARGS = {
    _ELEVATION_STATUS_ARG: "status",
    _ELEVATION_STDOUT_ARG: "stdout",
    _ELEVATION_STDERR_ARG: "stderr",
}
#: SEC-001: each relay path is created by the parent and its file identity
#: (st_dev, st_ino) travels with the path. The elevated child verifies the
#: opened handle's identity and refuses reparse points, so a same-user process
#: cannot swap the redirect files for a junction or another file between the
#: parent's mkdtemp and the child's open.
_ELEVATION_STATUS_IDENTITY_ARG = "--elevation-status-identity"
_ELEVATION_STDOUT_IDENTITY_ARG = "--elevation-stdout-identity"
_ELEVATION_STDERR_IDENTITY_ARG = "--elevation-stderr-identity"
_ELEVATION_IDENTITY_ARGS = {
    _ELEVATION_STATUS_IDENTITY_ARG: "status",
    _ELEVATION_STDOUT_IDENTITY_ARG: "stdout",
    _ELEVATION_STDERR_IDENTITY_ARG: "stderr",
}
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(
    stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400
)
_FileIdentity = tuple[int, int]


def _file_identity(st: os.stat_result) -> _FileIdentity:
    """Return a stable file identity for a stat result."""
    return int(st.st_dev), int(st.st_ino)


def _format_file_identity(identity: _FileIdentity) -> str:
    return f"{identity[0]}:{identity[1]}"


def _parse_file_identity(value: str) -> _FileIdentity | None:
    dev, sep, ino = value.partition(":")
    if not sep:
        return None
    try:
        return int(dev), int(ino)
    except ValueError:
        return None


def _is_link_or_reparse(st: os.stat_result) -> bool:
    """True for symlinks, junctions or any other Windows reparse point."""
    if stat.S_ISLNK(st.st_mode):
        return True
    if getattr(st, "st_reparse_tag", 0):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)


def _create_elevation_file(path: str) -> _FileIdentity:
    """Create an empty relay file exclusively and return its identity."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(path, flags, 0o600)
    try:
        st = os.fstat(fd)
    finally:
        os.close(fd)
    return _file_identity(st)


def _open_verified_elevation_file(
    path: str,
    identity: _FileIdentity | None,
    *,
    append: bool = False,
    truncate: bool = False,
) -> int | None:
    """Open a relay file only when it is the exact file the parent created.

    The check happens on the opened handle (``fstat``), not on the path, so
    a reparse point or file swap racing the open cannot redirect the write.
    """
    if identity is None:
        logger.warning("elevation path %s has no identity token", path)
        return None
    try:
        parent_st = os.lstat(os.path.dirname(path) or ".")
        link_st = os.lstat(path)
    except OSError:
        logger.warning("elevation file %s is missing", path)
        return None
    if _is_link_or_reparse(parent_st) or _is_link_or_reparse(link_st):
        logger.warning("refusing reparse point at elevation path %s", path)
        return None
    flags = os.O_WRONLY
    if append:
        flags |= os.O_APPEND
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        logger.warning("could not open elevation file %s: %s", path, exc)
        return None
    try:
        st = os.fstat(fd)
        if _is_link_or_reparse(st) or _file_identity(st) != identity:
            logger.warning(
                "elevation file %s does not match the expected identity",
                path,
            )
            os.close(fd)
            return None
        if not stat.S_ISREG(st.st_mode):
            logger.warning("elevation file %s is not a regular file", path)
            os.close(fd)
            return None
        if truncate:
            os.ftruncate(fd, 0)
    except OSError as exc:
        logger.warning("could not verify elevation file %s: %s", path, exc)
        try:
            os.close(fd)
        except OSError:
            pass
        return None
    return fd


def _read_verified_elevation_text(
    path: str, identity: _FileIdentity | None
) -> str | None:
    """Read a relay file after confirming its identity."""
    if identity is None:
        return None
    try:
        parent_st = os.lstat(os.path.dirname(path) or ".")
        link_st = os.lstat(path)
    except OSError:
        return None
    if _is_link_or_reparse(parent_st) or _is_link_or_reparse(link_st):
        return None
    flags = os.O_RDONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if _is_link_or_reparse(st) or _file_identity(st) != identity:
            return None
        with os.fdopen(
            fd, "r", encoding="utf-8", errors="replace", closefd=False
        ) as handle:
            return handle.read()
    except OSError:
        return None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _remove_elevation_dir(
    path: str, identity: _FileIdentity | None
) -> None:
    """Remove our temp dir only if it is still the directory we created."""
    try:
        st = os.lstat(path)
    except OSError:
        return
    if _is_link_or_reparse(st):
        logger.warning("elevation temp directory became a reparse point")
        return
    if identity is not None and _file_identity(st) != identity:
        logger.warning("elevation temp directory changed; leaving it in place")
        return
    shutil.rmtree(path, ignore_errors=True)
#: Resolve Windows PowerShell by full path: a bare ``powershell`` is
#: searched in the current directory and PATH before System32, so a planted
#: executable next to flint could run instead of the relay.
_POWERSHELL = os.path.join(
    os.environ.get("SystemRoot", r"C:\Windows"),
    "System32",
    "WindowsPowerShell",
    "v1.0",
    "powershell.exe",
)


def _ps_quote(value: str) -> str:
    """Quote *value* as a PowerShell single-quoted string literal."""
    return "'" + value.replace("'", "''") + "'"


def _run_elevated_relaunch(ps: str) -> subprocess.Popen[str]:
    """Start the PowerShell UAC relay without a whole-operation timeout."""
    return subprocess.Popen(
        [_POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", ps],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )


def _attach_text_stream(stream: int) -> None:
    """Give a windowed child a writable text stream on *stream*.

    The frozen build is windowed, so ``sys.stdout``/``sys.stderr`` can be
    ``None`` even after the descriptor is redirected.  Attach wrappers in
    that case; otherwise :func:`_ensure_cli_stdio` would replace them with
    ``CONOUT$`` (or leave ``print`` with no stream at all).
    """
    current = sys.stdout if stream == 1 else sys.stderr
    if current is not None:
        try:
            current.fileno()
            return
        except (OSError, ValueError):
            pass
    try:
        wrapper = open(  # noqa: SIM115
            stream,
            "w",
            encoding="utf-8",
            errors="replace",
            closefd=False,
        )
    except OSError:
        return
    if stream == 1:
        sys.stdout = wrapper
    else:
        sys.stderr = wrapper


def _redirect_elevated_output(
    stdout_path: str | None,
    stderr_path: str | None,
    stdout_identity: _FileIdentity | None = None,
    stderr_identity: _FileIdentity | None = None,
) -> bool:
    """Point this elevated child's stdout/stderr at the parent's files.

    ``Start-Process -Verb RunAs`` rejects the ``-RedirectStandard*``
    parameters on Windows PowerShell 5.1 ("Parameter set cannot be
    resolved"), so the parent passes the paths as arguments and the child
    performs the redirection itself.  Every file must match the identity the
    parent created; returns False if any target is rejected.
    """
    targets: list[tuple[str, int, _FileIdentity | None]] = []
    if stdout_path:
        targets.append((stdout_path, 1, stdout_identity))
    if stderr_path:
        targets.append((stderr_path, 2, stderr_identity))
    if not targets:
        return True
    for stream_obj in (sys.stdout, sys.stderr):
        try:
            if stream_obj is not None:
                stream_obj.flush()
        except (OSError, ValueError):
            pass
    ok = True
    for path, stream, identity in targets:
        fd = _open_verified_elevation_file(
            path, identity, truncate=True
        )
        if fd is None:
            ok = False
            continue
        try:
            os.dup2(fd, stream)
            if hasattr(os, "setmode"):
                # Keep the CRT from translating the already-CRLF text again.
                os.setmode(stream, os.O_BINARY)
            _attach_text_stream(stream)
        except OSError:
            logger.warning("could not redirect elevation stream %d", stream)
            ok = False
        finally:
            if fd != stream:
                os.close(fd)
    return ok


def _consume_elevation_args(
    argv: list[str],
) -> tuple[dict[str, str], dict[str, _FileIdentity]]:
    """Strip the relay's internal flags from *argv* and return their values.

    The flags are only ever added by :func:`ensure_elevated`.  Removing them
    here keeps them out of command parsing, help output and any child that
    copies ``sys.argv``.
    """
    paths: dict[str, str] = {}
    identities: dict[str, _FileIdentity] = {}
    cleaned: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        key = _ELEVATION_PATH_ARGS.get(token)
        if key is not None and index + 1 < len(argv):
            paths[key] = argv[index + 1]
            index += 2
            continue
        identity_key = _ELEVATION_IDENTITY_ARGS.get(token)
        if identity_key is not None and index + 1 < len(argv):
            parsed = _parse_file_identity(argv[index + 1])
            if parsed is not None:
                identities[identity_key] = parsed
            index += 2
            continue
        cleaned.append(token)
        index += 1
    argv[:] = cleaned
    return paths, identities


def _elevation_status_begin(
    status_path: str | None = None,
    status_identity: _FileIdentity | None = None,
) -> str | None:
    """Publish this process's PID to the parent relay, when asked to.

    The parent passes ``--elevation-status`` to the elevated child.  The
    path is consumed by :func:`main` before command dispatch, so it can
    never be mistaken for a command argument or leak into a grandchild.
    """
    path = status_path
    if not path:
        return None
    fd = _open_verified_elevation_file(
        path, status_identity, truncate=True
    )
    if fd is None:
        return None
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(f"started {os.getpid()}\n")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError:
        logger.warning("could not write elevation status to %s", path)
        return None
    return path


def _elevation_status_end(
    path: str | None,
    rc: int,
    status_identity: _FileIdentity | None = None,
) -> None:
    """Record the child's exit code for the waiting parent."""
    if not path:
        return
    fd = _open_verified_elevation_file(
        path, status_identity, append=True
    )
    if fd is None:
        logger.warning("could not append elevation status to %s", path)
        return
    try:
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(f"exited {rc}\n")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError:
        logger.warning("could not append elevation status to %s", path)


def _read_elevation_status(
    path: str, identity: _FileIdentity | None = None
) -> tuple[bool, int | None, int | None]:
    """Return ``(started, child_pid, child_rc)`` from the status file."""
    started = False
    child_pid: int | None = None
    child_rc: int | None = None
    text = _read_verified_elevation_text(path, identity)
    if text is None:
        return started, child_pid, child_rc
    for line in text.splitlines():
        key, _, value = line.strip().partition(" ")
        if key == "started":
            try:
                child_pid = int(value)
            except ValueError:
                continue
            started = True
        elif key == "exited":
            try:
                child_rc = int(value)
            except ValueError:
                continue
    return started, child_pid, child_rc


def _stop_elevation_relay(proc: subprocess.Popen[str]) -> None:
    """End a relay whose UAC prompt was never answered."""
    try:
        proc.terminate()
    except OSError:
        pass
    try:
        proc.wait(timeout=5)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _elevated_child_running(pid: int) -> bool:
    """True while *pid* is still alive (Windows only; used after relay loss)."""
    if os.name != "nt":
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        # Handles are pointer-sized. Without argtypes every call below
        # truncates them to a C int, so a 64-bit handle can be closed under
        # the wrong value while the real one leaks.
        kernel32.OpenProcess.argtypes = [
            ctypes.c_uint32,  # dwDesiredAccess
            ctypes.c_int,  # bInheritHandle
            ctypes.c_uint32,  # dwProcessId
        ]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return False
        try:
            # WAIT_TIMEOUT means the process object is not signalled yet.
            return bool(kernel32.WaitForSingleObject(handle, 0) == 0x102)
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return False


def _wait_for_elevated_child(
    proc: subprocess.Popen[str],
    status_path: str,
    child_pid: int | None,
    status_identity: _FileIdentity | None = None,
) -> tuple[int | None, int | None]:
    """Wait for the relay and, if it died first, the child it launched.

    The relay normally lives for the whole operation (``Start-Process
    -Wait``), so ``proc.wait()`` has no timeout.  If the relay was stopped
    while the child was already starting, keep waiting on the child's PID
    and its status file before returning: temp redirect files may only be
    removed once nothing can still be writing.
    """
    relay_rc = proc.wait()
    _started, pid, child_rc = _read_elevation_status(
        status_path, status_identity
    )
    child_pid = child_pid if child_pid is not None else pid
    if child_rc is None and child_pid is not None:
        while _elevated_child_running(child_pid):
            _started, _pid, child_rc = _read_elevation_status(
                status_path, status_identity
            )
            if child_rc is not None:
                break
            time.sleep(_ELEVATION_POLL_SECONDS)
        if child_rc is None:
            _started, _pid, child_rc = _read_elevation_status(
                status_path, status_identity
            )
    return relay_rc, child_rc


def ensure_elevated(argv: list[str]) -> int | None:
    """Return None when already elevated (or elevation is unavailable),
    otherwise relaunch elevated and return the child's exit code.

    The child's own exit codes pass through unchanged (1 fail, 2 cancelled,
    3 usage) and its stdout/stderr are relayed verbatim, so scripts keep
    the documented contract and always receive a RESULT line. Only a
    declined or denied UAC prompt itself maps to EXIT_NO_ADMIN.

    Only the UAC prompt is bounded (60 s).  Once the child reports that it
    started, the parent waits for it however long the flash/wipe takes and
    cleans up the redirect directory only after both processes have exited.
    """
    try:
        if ctypes.windll.shell32.IsUserAnAdmin():
            return None
    except Exception:
        return None
    _eprint("administrator privileges required - relaunching elevated...")
    # When argv[0] is a real .exe (pip launcher or frozen binary), launch
    # it directly; otherwise wrap in python.exe (dev mode).
    if argv[0].lower().endswith(".exe") and os.path.isfile(argv[0]):
        exe = argv[0]
        args_list = list(argv[1:])
    else:
        exe = sys.executable
        args_list = list(argv)
    tmp: str | None = None
    tmp_identity: _FileIdentity | None = None
    try:
        tmp = tempfile.mkdtemp(prefix="flint-elev-")
        tmp_stat = os.lstat(tmp)
        if _is_link_or_reparse(tmp_stat):
            raise OSError("elevation temp directory is a reparse point")
        tmp_identity = _file_identity(tmp_stat)
        out_file = os.path.join(tmp, "stdout.txt")
        err_file = os.path.join(tmp, "stderr.txt")
        status_file = os.path.join(tmp, "status.txt")
        out_identity = _create_elevation_file(out_file)
        err_identity = _create_elevation_file(err_file)
        status_identity = _create_elevation_file(status_file)
        # Re-check before handing the paths to the elevated child.  The child
        # verifies each opened handle again; this catches a swap early.
        dir_check = os.lstat(tmp)
        if (
            _is_link_or_reparse(dir_check)
            or _file_identity(dir_check) != tmp_identity
        ):
            raise OSError("elevation temp directory changed")
        for path, identity in (
            (out_file, out_identity),
            (err_file, err_identity),
            (status_file, status_identity),
        ):
            file_check = os.lstat(path)
            if (
                _is_link_or_reparse(file_check)
                or _file_identity(file_check) != identity
            ):
                raise OSError("elevation redirect file changed")
    except OSError as exc:
        _eprint(f"could not prepare elevation redirect files: {exc}")
        if tmp is not None:
            _remove_elevation_dir(tmp, tmp_identity)
        return EXIT_NO_ADMIN
    assert tmp is not None
    # Paths travel as ordinary arguments: -Verb RunAs cannot redirect the
    # child's handles, and the elevation broker is not required to preserve
    # this process's environment block.  Each path is paired with the file
    # identity the parent created (SEC-001).
    child_args = list(args_list)
    for path_flag, identity_flag, path, identity in (
        (
            _ELEVATION_STATUS_ARG,
            _ELEVATION_STATUS_IDENTITY_ARG,
            status_file,
            status_identity,
        ),
        (
            _ELEVATION_STDOUT_ARG,
            _ELEVATION_STDOUT_IDENTITY_ARG,
            out_file,
            out_identity,
        ),
        (
            _ELEVATION_STDERR_ARG,
            _ELEVATION_STDERR_IDENTITY_ARG,
            err_file,
            err_identity,
        ),
    ):
        child_args.extend(
            [
                path_flag,
                path,
                identity_flag,
                _format_file_identity(identity),
            ]
        )
    # Build the child's command line with the Windows (MSVCRT) quoting rules
    # and hand it to Start-Process as ONE verbatim string. Wrapping every
    # argument in PowerShell single quotes used to pass the quote characters
    # through to the child, where only double quotes are special: `flint
    # flash` arrived as `"'flash'"` and paths with spaces split apart.
    ps_args = subprocess.list2cmdline([str(arg) for arg in child_args])
    stdout_text = ""
    stderr_text = ""
    try:
        ps = (
            "$ErrorActionPreference = 'Stop'; "
            "try { "
            f"$p = Start-Process -FilePath {_ps_quote(exe)} "
            f"-ArgumentList {_ps_quote(ps_args)} "
            f"-Verb RunAs -Wait -PassThru; "
            "exit $p.ExitCode "
            "} catch { exit 255 }"
        )
        try:
            proc = _run_elevated_relaunch(ps)
        except OSError as exc:
            _eprint(f"could not relaunch elevated: {exc}")
            return EXIT_NO_ADMIN

        deadline = time.monotonic() + _ELEVATION_PROMPT_TIMEOUT_SECONDS
        started = False
        child_pid: int | None = None
        relay_exited = False
        while True:
            started, child_pid, _child_rc = _read_elevation_status(
                status_file, status_identity
            )
            if started:
                break
            if proc.poll() is not None:
                # The relay exited: UAC was declined, or the launch failed
                # before a child could report in. Re-read once in case the
                # child wrote its status just before the relay exited.
                started, child_pid, _child_rc = _read_elevation_status(
                    status_file, status_identity
                )
                relay_exited = True
                break
            if time.monotonic() >= deadline:
                # The prompt was never accepted: no child can be writing.
                # Stop the relay, then re-check for the narrow race where
                # the child started at the same instant.
                _stop_elevation_relay(proc)
                started, child_pid, _child_rc = _read_elevation_status(
                    status_file, status_identity
                )
                relay_exited = True
                break
            time.sleep(_ELEVATION_POLL_SECONDS)

        if not started:
            if relay_exited and proc.returncode not in (None, 255):
                _eprint(
                    f"elevation relaunch failed (exit {proc.returncode})"
                )
            else:
                _eprint(
                    "elevation prompt timed out or was not accepted "
                    "(UAC denied)"
                )
            return EXIT_NO_ADMIN

        # Wait for the child even when the relay already exited.  The
        # prompt-timeout path stops the relay, but the child may have
        # reported ``started`` at the same instant: returning now would
        # delete the redirect directory while the write is still running.
        relay_rc, child_rc = _wait_for_elevated_child(
            proc, status_file, child_pid, status_identity
        )
        # Prefer the child's own exit code; the relay mirrors it, but the
        # status file survives a relay crash.
        rc = child_rc if child_rc is not None else relay_rc
    finally:
        stdout_text = (
            _read_verified_elevation_text(out_file, out_identity) or ""
        )
        stderr_text = (
            _read_verified_elevation_text(err_file, err_identity) or ""
        )
        # Safe now: the child has exited (or never started).
        _remove_elevation_dir(tmp, tmp_identity)
    if stdout_text:
        _print(stdout_text.rstrip("\r\n"))
    if stderr_text:
        _eprint(stderr_text.rstrip("\r\n"))
    if rc == 255:
        _eprint("elevation denied (UAC prompt not accepted)")
        return EXIT_NO_ADMIN
    if rc in (EXIT_OK, EXIT_FAIL, EXIT_CANCELLED, EXIT_USAGE):
        return int(rc)
    _eprint(f"elevation relaunch failed (exit {rc})")
    return EXIT_NO_ADMIN


# ---------------------------------------------------------------------------
# Drive helpers
# ---------------------------------------------------------------------------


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
        logger.warning(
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

    reported = _drive_capacity(drive)
    if reported <= 0:
        return None
    _eprint("probing drive for counterfeit capacity...")
    suspicious, msg = probe_capacity(drive["physical_path"], reported)
    if not suspicious:
        _eprint(f"  {msg}")
        return None
    _eprint(f"WARNING: {msg}")
    if assume_yes:
        _eprint("proceeding anyway (--yes was given)")
        return None
    return _result("fail", f"fake drive detected — {msg}", EXIT_USAGE)


def _source_on_target_error(image: str, drive: dict[str, Any]) -> str | None:
    """Why *image* may not be written to *drive*, or None when it is safe."""
    from core.preflight import source_on_target_error

    return source_on_target_error(image, drive)


def _serial_of(drive: dict[str, Any]) -> str:
    from core.preflight import serial_of

    return serial_of(drive)


def _identity_of(drive: dict[str, Any]) -> Any:
    """Confirmed target identity passed to the raw-device workers."""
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
                iso_name=os.path.basename(image),
                drive_model=str(
                    drive.get("model") or drive.get("name") or "unknown"
                ),
                duration_seconds=time.monotonic() - started,
                verified=bool(ok and verify),
                success=bool(ok),
                drive_serial=str(drive.get("serial") or "") or None,
                operation="flash",
                drive_path=str(drive.get("physical_path") or "") or None,
            )
        )
    except Exception:
        logger.debug("failed to record flash history", exc_info=True)


def _require_confirm(
    drive: dict[str, Any], confirmed: str | None
) -> str | None:
    if not confirmed:
        return "this command destroys a drive: pass --confirm <full serial>"
    serial = _serial_of(drive).casefold()
    if not serial:
        return "drive has no serial to confirm against"
    if confirmed.casefold() != serial:
        return (
            f"--confirm {confirmed!r} does not match the drive serial "
            f"{_serial_of(drive)!r}"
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
        return _require_confirm(drive, confirmed)
    if _interactive() and not _QUIET:
        serial = _serial_of(drive)
        name = drive.get("model") or drive.get("name") or "unknown device"
        size = drive.get("size_gb", 0)
        letters = _display_letters(drive)
        _eprint(
            f"Drive: {name} "
            f"(serial={serial}, {size}GB, letters={letters})"
        )
        _eprint("This will ERASE this drive and every existing file on it.")
        typed = _prompt(f"Type the full serial '{serial}' to continue:")
        if typed is None:
            return "cancelled (no input)"
        return _require_confirm(drive, typed.strip())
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
    if _interactive() and not _QUIET:
        _eprint(
            f"Fleet: {image_count} image(s); all fitting drives will be erased."
        )
        _eprint(
            "This will ERASE every fitting drive and every existing file on it."
        )
        typed = _prompt("Type ARM to arm fleet mode:")
        if typed is None:
            return "cancelled (no input)"
        if typed.strip().casefold() != "arm":
            return "arming cancelled: input was not ARM"
        return None
    return "this destroys every fitting drive: pass --confirm ARM to arm"


# ---------------------------------------------------------------------------
# Worker running
# ---------------------------------------------------------------------------

_CANCEL_GRACE_SECONDS = 30.0
_APP: QCoreApplication | None = None


def _ensure_app() -> QCoreApplication:
    """Return the process-wide ``QCoreApplication``, creating it on demand.

    Every ``QEventLoop`` needs an application object; commands dispatched
    through ``main()`` get one there, but helpers are also called directly
    (tests, embedded use), so the guarantee lives at the point of use."""
    global _APP
    app = QCoreApplication.instance()
    if app is None:
        _APP = QCoreApplication([])
        app = _APP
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
    _eprint("interrupted - cancelling, waiting for the worker to stop...")
    deadline = time.monotonic() + _CANCEL_GRACE_SECONDS
    while "ok" not in outcome and time.monotonic() < deadline:
        try:
            QCoreApplication.processEvents()
        except Exception:  # keep draining until the deadline
            pass
        time.sleep(0.05)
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
    _ensure_app()
    loop = QEventLoop()
    outcome: dict[str, object] = {}
    state: dict[str, float] = {
        "pct": 0.0,
        "speed": 0.0,
        "written": 0.0,
        "total": 0.0,
    }
    stated_at = time.monotonic()
    last_print = {"t": 0.0}

    def _emit() -> None:
        elapsed = max(time.monotonic() - stated_at, 1e-6)
        speed = state["speed"]
        eta = 0
        if speed <= 0 and state["total"] > 0 and state["written"] > 0:
            speed = state["written"] / 1_000_000 / elapsed
            remaining = state["total"] - state["written"]
            eta = int(remaining / 1_000_000 / speed) if speed > 0 else 0
        if _JSON:
            _emit_json(
                type="progress",
                pct=round(state["pct"], 1),
                speed=round(speed, 1),
                eta=eta,
                written=int(state["written"]),
                total=int(state["total"]),
            )
        else:
            bar = _block_bar(state["pct"])
            _eprint(f"FLINT {bar} {state['pct']:.1f}% {speed:.1f}MB/s ETA {eta}s")
        last_print["t"] = time.monotonic()

    def on_progress(pct: float) -> None:
        if pct >= 100.0 or (
            pct > state["pct"]
            and time.monotonic() - last_print["t"] >= 0.25
        ):
            state["pct"] = pct
            _emit()

    def on_speed(mbps: float) -> None:
        state["speed"] = mbps

    def on_written(n: int) -> None:
        state["written"] = float(n)

    def on_total(n: int) -> None:
        state["total"] = float(n)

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
    worker.done.connect(on_done)
    worker.start()
    try:
        loop.exec()
    except KeyboardInterrupt:
        _drain_after_cancel(worker, loop, outcome)
    return bool(outcome.get("ok", False)), str(outcome.get("message", ""))


def _iso_digest(image: str) -> tuple[str | None, str | None]:
    from core.verify import compute_sha256

    _eprint(f"hashing {image}...")
    ok, result = compute_sha256(image)
    if not ok:
        return None, result
    # Informational only: stderr keeps stdout a pure data stream, which
    # --json mode depends on.
    _eprint(f"SHA256 {result}")
    return result, None


# ---------------------------------------------------------------------------
# Image preparation: sidecar trust, decompression, write mode
# ---------------------------------------------------------------------------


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
    name = os.path.basename(image)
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
    name = os.path.basename(image).lower()
    if name.startswith("flint-backup-"):
        return True
    return os.path.splitext(name)[1] == ".img"


def _effective_write_mode(opts: dict[str, object], image: str) -> str:
    """Write mode actually used for *image*.

    ``auto`` (the default) normally falls through to
    ``diskpart.resolve_write_mode``'s detection inside the writer; a
    Flint backup is a raw disk image, so ``auto`` resolves to ``dd`` for
    it instead of letting auto-detection pick file-copy. An explicitly
    requested mode is always honoured.
    """
    mode = str(opts.get("write-mode", "auto") or "auto").strip()
    if mode.lower() in ("", "auto") and _is_backup_image(image):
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

    for image in images:
        if is_compressed(image):
            # The container says nothing about the payload's format; the
            # check runs again on the extracted file before it is written.
            continue
        try:
            effective = resolve_write_mode(
                _effective_write_mode(opts, image), image
            )
        except Exception:
            logger.debug(
                "could not resolve write mode for %s", image, exc_info=True
            )
            continue
        if effective == "filecopy":
            continue
        return (
            "--bypass-tpm only takes effect in file-copy mode, but "
            f"{os.path.basename(image)} would be written as "
            f"'{effective}' — pass --write-mode filecopy (hybrid images "
            "and backup images always write raw)"
        )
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
    ok, expected = sidecar_digest(sidecar, os.path.basename(image))
    if not ok:
        return _result("fail", f"sidecar check failed: {expected}", EXIT_USAGE)
    digest, hash_error = _iso_digest(image)
    if digest is None:
        return _result(
            "fail", hash_error or "image hashing failed", EXIT_FAIL
        )
    if digest.lower() != expected.lower():
        return _result(
            "fail",
            f"{os.path.basename(image)} does not match {sidecar.name} "
            f"(sha256 {digest[:12]}\u2026 != {expected[:12]}\u2026)",
            EXIT_FAIL,
        )
    _eprint(f"sidecar checksum OK ({sidecar.name})")
    return None


def _prepare_images(images: list[str]) -> int | None:
    """Fail fast when any image in *images* cannot be written.

    Reports an unsupported archive (B04) or a failing ``<image>.sha256``
    sidecar (B11) for the first offender, before anything is touched.
    """
    for image in images:
        error = _unsupported_compression(image)
        if error:
            return _result("fail", error, EXIT_USAGE)
        rejected = _check_sidecar(image)
        if rejected is not None:
            return rejected
    return None


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _drives_json(drives: list[dict[str, Any]]) -> list[dict[str, object]]:
    return [
        {
            "index": index,
            "name": drive.get("name") or drive.get("model") or "unknown device",
            "serial": _serial_of(drive),
            "size_gb": drive.get("size_gb", 0),
            "size_bytes": _drive_capacity(drive),
            "letters": drive.get("letters")
            or ([drive["letter"]] if drive.get("letter") else []),
            "path": drive.get("physical_path"),
        }
        for index, drive in enumerate(drives, 1)
    ]


def _cmd_list(opts: dict[str, object]) -> int:
    """Print every detected drive with the serial that --confirm expects.

    Needs no privileges, so scripts can discover serials first and then
    run destructive commands with the exact value."""
    drives = _detect_drives()
    if not drives:
        if _JSON:
            _emit_json(type="drives", drives=[])
        return _result(
            "ok",
            "no removable drives detected; run 'flint doctor' for diagnostics",
            EXIT_OK,
        )
    if _JSON:
        _emit_json(type="drives", drives=_drives_json(drives))
    else:
        rows: list[tuple[str, str, str, str, str, str]] = []
        for index, drive in enumerate(drives, 1):
            name = str(
                drive.get("name")
                or drive.get("model")
                or "unknown device"
            )[:20]
            serial = _serial_of(drive)
            size = f"{drive.get('size_gb', 0)}GB"
            letters = _display_letters(drive)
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
        _eprint(f"\u250c\u2500 {title} {top_bar}\u2510")

        header_line = "  ".join(
            f"{headers[i]:<{widths[i]}}" for i in range(len(headers))
        )
        _eprint(f"\u2502 {header_line}\u2502")

        for row in rows:
            idx, name, serial, size, letters, _path = row
            name_column = _colorize("36", f"{name:<{widths[1]}}")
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
            _eprint(f"\u2502 {line}{' ' * max(pad, 0)}\u2502")

        bottom_bar = "\u2500" * inner_width
        _eprint(f"\u2514{bottom_bar}\u2518")
    return _result("ok", f"{len(drives)} drive(s) listed", EXIT_OK)


def _copy_to_clipboard(text: str) -> None:
    """Copy text to the Windows clipboard via PowerShell.

    Capped at 15 s: PowerShell startup plus ``Set-Clipboard``. Without the
    cap a wedged child hung `flint report` forever after the report itself
    had already been printed.
    """
    try:
        subprocess.run(
            [_POWERSHELL, "-NoProfile", "-Command", f"Set-Clipboard -Value '{text.replace(chr(39), chr(39)*2)}'"],
            capture_output=True,
            check=False,
            timeout=15,
        )
        _eprint("report copied to clipboard")
    except (OSError, subprocess.TimeoutExpired):
        pass


def _cmd_flash(opts: dict[str, object]) -> int:
    from core.decompress import compressed_format, decompress_image, is_compressed
    from core.writer import UsbWriter

    missing = _missing(opts, "image", "file")
    if missing:
        return _result("fail", missing, EXIT_USAGE)
    image = str(opts.get("image", ""))
    if not os.path.isfile(image):
        return _result("fail", f"--image file not found: {image}", EXIT_USAGE)
    missing = _missing(opts, "drive", "serial|letter|path")
    if missing:
        return _result("fail", missing, EXIT_USAGE)
    rejected = _prepare_images([image])
    if rejected is not None:
        return rejected
    compressed = is_compressed(image)
    # L13: a bypass that can never patch the image must fail here rather
    # than be accepted and silently ignored. Archives are skipped (the
    # payload is re-checked once it has been extracted).
    bypass_error = _bypass_tpm_error(opts, [image])
    if bypass_error:
        return _result("fail", bypass_error, EXIT_USAGE)
    drives = _detect_drives()
    drive = _resolve_drive(str(opts.get("drive", "")), drives)
    if drive is None:
        if _JSON:
            # Keep the NDJSON contract intact: the drive list is emitted as
            # one JSON object, never as raw text lines.
            _emit_json(type="drives", drives=_drives_json(drives))
        else:
            _eprint("drive not found; detected drives:")
            for d in drives:
                _eprint(
                    f"  serial={_serial_of(d)!r} "
                    f"path={d.get('physical_path')} "
                    f"letters={d.get('letters')}"
                )
        return _result(
            "fail",
            "drive not found — run 'flint list' to see available drives",
            EXIT_USAGE,
        )
    if _is_system_disk(drive):
        return _result(
            "fail",
            "refusing to flash the system disk (the OS is running from this drive)",
            EXIT_USAGE,
        )
    problem = _source_on_target_error(image, drive)
    if problem:
        return _result("fail", problem, EXIT_USAGE)
    if opts.get("check-fake"):
        denied = _check_fake_drive(drive, bool(opts.get("yes")))
        if denied is not None:
            return denied
    issue = _confirm_drive(
        drive,
        str(opts.get("confirm", "")),
        assume_yes=bool(opts.get("yes")),
    )
    if issue:
        return _result("fail", issue, EXIT_USAGE)
    if opts.get("dry-run"):
        image_size = os.path.getsize(image)
        _eprint("DRY RUN — would flash:")
        _eprint(f"  image: {image} ({image_size:,} bytes)")
        if compressed:
            _eprint(
                f"  compressed: {compressed_format(image)} "
                "— will be decompressed to a temp file first"
            )
        _eprint(f"  drive: {drive.get('model') or drive.get('name')} ({drive['physical_path']})")
        _eprint(f"  serial: {_serial_of(drive)}")
        _eprint(f"  letters: {_display_letters(drive)}")
        _eprint(f"  verify: {bool(opts.get('verify')) or _env_flag('FLINT_VERIFY')}")
        _eprint(f"  bypass-tpm: {bool(opts.get('bypass-tpm'))}")
        _eprint(f"  partition-scheme: {opts.get('partition-scheme', 'auto')}")
        _eprint(f"  filesystem: {opts.get('filesystem', 'fat32')}")
        _eprint(f"  write-mode: {_effective_write_mode(opts, image)}")
        _eprint(f"  resume: {bool(opts.get('resume'))}")
        return _result("ok", "dry run — no changes made", EXIT_OK)
    verify = bool(opts.get("verify")) or _env_flag("FLINT_VERIFY")
    with ExitStack() as stack:
        # B04: an archive is never written raw — extract it to a temp file,
        # flash the extracted payload and let the context manager delete it.
        try:
            write_image = stack.enter_context(decompress_image(image))
        except Exception as exc:  # report, never raw-write it
            return _result(
                "fail",
                f"could not decompress {os.path.basename(image)}: {exc}",
                EXIT_FAIL,
            )
        if write_image != image:
            _eprint(
                f"decompressed {os.path.basename(image)} -> "
                f"{os.path.basename(write_image)}"
            )
            bypass_error = _bypass_tpm_error(opts, [write_image])
            if bypass_error:
                return _result("fail", bypass_error, EXIT_USAGE)
        write_mode = _effective_write_mode(opts, write_image)
        if str(write_mode).strip().lower() in (
            "filecopy",
            "file-copy",
            "file copy",
        ):
            from core.diskpart import resolve_write_mode

            try:
                if resolve_write_mode(write_mode, write_image) != "filecopy":
                    _eprint(
                        "note: hybrid image detected \u2014 writing raw (DD); "
                        "file copy was ignored to preserve the boot record"
                    )
            except Exception:
                logger.debug(
                    "could not resolve write mode for hybrid note",
                    exc_info=True,
                )
        filesystem = str(opts.get("filesystem", "fat32"))
        fat32_problem = _fat32_preflight(write_image, filesystem, write_mode)
        if fat32_problem:
            return _result("fail", fat32_problem, EXIT_USAGE)
        problem = _payload_capacity_problem(write_image, drive)
        if problem:
            return _result("fail", problem, EXIT_USAGE)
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
            origin_size = os.path.getsize(image)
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
            target_identity=_identity_of(drive),
            manifest_path=manifest_path,
            origin_path=origin_path,
            origin_size=origin_size,
            origin_sha256=origin_sha256,
        )
        started = time.monotonic()
        ok, message = _run_worker(worker)
        _record_flash_history(
            drive, image, started=started, ok=ok, verify=verify
        )
        if not ok:
            return _result(
                "canceled" if message == "cancelled" else "fail",
                message,
                EXIT_CANCELLED if message == "cancelled" else EXIT_FAIL,
            )
    if opts.get("copy-report"):
        _copy_to_clipboard(f"Flint flash: {os.path.basename(image)} -> {_serial_of(drive)}")
    # L08: exactly one read-back pass. When verify was requested the writer
    # already read the drive back and reported a failure as a failed flash,
    # so a second VerifyWorker pass would only double the work.
    if not verify:
        return _result("ok", "flashed", EXIT_OK)
    return _result("ok", "flashed and verified", EXIT_OK)


def _cmd_verify_raw(path: str, size: int | None, expected: str) -> int:
    from core.verify import VerifyWorker

    worker = VerifyWorker(path, expected, size)
    ok, message = _run_worker(worker)
    if not ok:
        # Same mapping as flash/wipe/backup/clone: a user cancel is exit 2
        # ("canceled"), everything else is a failure (exit 1).
        return _result(
            "canceled" if message == "cancelled" else "fail",
            message,
            EXIT_CANCELLED if message == "cancelled" else EXIT_FAIL,
        )
    return _result("ok", "verification passed", EXIT_OK)


def _cmd_verify(opts: dict[str, object]) -> int:
    missing = _missing(opts, "drive", "serial|letter|path")
    if missing:
        return _result("fail", missing, EXIT_USAGE)
    drives = _detect_drives()
    drive = _resolve_drive(str(opts.get("drive", "")), drives)
    if drive is None:
        return _result(
            "fail",
            "drive not found — run 'flint list' to see available drives",
            EXIT_USAGE,
        )
    expected = str(opts.get("sha256", ""))
    if expected:
        if len(expected) != 64 or any(
            c not in "0123456789abcdefABCDEF" for c in expected
        ):
            return _result("fail", "--sha256 must be a 64-hex digest", EXIT_USAGE)
        image = str(opts.get("image", ""))
        if image:
            if not os.path.isfile(image):
                return _result("fail", "--image file not found", EXIT_USAGE)
            size = os.path.getsize(image)
        else:
            # No image: hash the whole drive, exactly like the GUI's
            # pasted-digest mode.
            size = None
    else:
        # No digest: read-only bad-block scan of the whole drive.
        from core.verify import verify_device

        _eprint("scanning drive...")
        result = verify_device(drive["physical_path"])
        if not result.get("ok"):
            return _result(
                "fail",
                f"bad sectors: {len(result['bad_sectors'])} ({result['error']})",
                EXIT_FAIL,
            )
        return _result("ok", "no bad sectors", EXIT_OK)
    return _cmd_verify_raw(
        drive["physical_path"], size, expected.lower()
    )


def _cmd_wipe(opts: dict[str, object]) -> int:
    from core.wipe import WIPE_METHODS, WipeWorker

    missing = _missing(opts, "drive", "serial|letter|path")
    if missing:
        return _result("fail", missing, EXIT_USAGE)
    drives = _detect_drives()
    drive = _resolve_drive(str(opts.get("drive", "")), drives)
    if drive is None:
        return _result(
            "fail",
            "drive not found — run 'flint list' to see available drives",
            EXIT_USAGE,
        )
    if _is_system_disk(drive):
        return _result(
            "fail",
            "refusing to wipe the system disk (the OS is running from this drive)",
            EXIT_USAGE,
        )
    # Validation first, dry-run second: a dry run must not print (or accept)
    # a method the real run would reject.  A-11: validate before the
    # destructive confirmation too, so an invalid --method never asks the
    # operator to type a serial for an operation that cannot run.
    method = str(opts.get("method", "zero")).lower()
    if method not in WIPE_METHODS:
        return _result(
            "fail", f"--method must be one of {', '.join(WIPE_METHODS)}", EXIT_USAGE
        )
    issue = _confirm_drive(
        drive,
        str(opts.get("confirm", "")),
        assume_yes=bool(opts.get("yes")),
    )
    if issue:
        return _result("fail", issue, EXIT_USAGE)
    if opts.get("dry-run"):
        _eprint("DRY RUN — would wipe:")
        _eprint(f"  drive: {drive.get('model') or drive.get('name')} ({drive['physical_path']})")
        _eprint(f"  serial: {_serial_of(drive)}")
        _eprint(f"  method: {method}")
        return _result("ok", "dry run — no changes made", EXIT_OK)
    letters = drive.get("letters") or (
        [drive["letter"]] if drive.get("letter") else []
    )
    worker = WipeWorker(
        drive["physical_path"],
        letters,
        method=method,
        target_identity=_identity_of(drive),
    )
    wipe_verify: tuple[bool, str] | None = None

    def _record_verify(ok: bool, detail: str) -> None:
        nonlocal wipe_verify
        wipe_verify = (ok, detail)

    worker.verified.connect(_record_verify)
    started = time.monotonic()
    ok, message = _run_worker(worker)
    # A destructive CLI wipe belongs in the audit history exactly like the
    # GUI's wipe and the CLI flash/backup/clone records. Best effort: the
    # wipe already happened, a failed log write must not turn it into a
    # failure.
    try:
        from core.history import append_audited_history

        append_audited_history(
            {
                "timestamp": datetime.now()
                .astimezone()
                .isoformat(timespec="seconds"),
                "operation": "wipe",
                "success": bool(ok),
                "iso": "\u2014 wipe \u2014",
                "drive": drive.get("model") or drive.get("name") or "unknown",
                "drive_serial": _serial_of(drive),
                "physical_path": drive.get("physical_path"),
                "duration": round(time.monotonic() - started, 1),
                "verified": bool(wipe_verify and wipe_verify[0]),
                "wipe_verified": wipe_verify[1] if wipe_verify else "not run",
                "error": None if ok else message,
            }
        )
    except Exception:
        logger.debug("failed to record wipe history", exc_info=True)
    if not ok:
        return _result(
            "canceled" if message == "cancelled" else "fail",
            message,
            EXIT_CANCELLED if message == "cancelled" else EXIT_FAIL,
        )
    return _result("ok", f"wiped ({method})", EXIT_OK)


def _cmd_backup(opts: dict[str, object]) -> int:
    from core.backup import BackupWorker

    missing = _missing(opts, "drive", "serial|letter|path")
    if missing:
        return _result("fail", missing, EXIT_USAGE)
    drives = _detect_drives()
    drive = _resolve_drive(str(opts.get("drive", "")), drives)
    if drive is None:
        return _result(
            "fail",
            "drive not found — run 'flint list' to see available drives",
            EXIT_USAGE,
        )
    missing = _missing(opts, "out", "file")
    if missing:
        return _result("fail", missing, EXIT_USAGE)
    out = str(opts.get("out", ""))
    confirm = str(opts.get("confirm", "")) if opts.get("confirm") else None
    if confirm and bool(opts.get("yes")):
        return _result(
            "fail",
            "pass either --confirm <serial> or --yes, not both",
            EXIT_USAGE,
        )
    issue: str | None = None
    if confirm and not bool(opts.get("yes")):
        issue = _require_confirm(drive, confirm)
    if issue:
        return _result("fail", issue, EXIT_USAGE)
    if opts.get("check-fake"):
        denied = _check_fake_drive(drive, bool(opts.get("yes")))
        if denied is not None:
            return denied
    if opts.get("dry-run"):
        _eprint("DRY RUN — would backup:")
        _eprint(f"  drive: {drive.get('model') or drive.get('name')} ({drive['physical_path']})")
        _eprint(f"  serial: {_serial_of(drive)}")
        _eprint(f"  output: {out}")
        return _result("ok", "dry run — no changes made", EXIT_OK)
    letters = drive.get("letters") or (
        [drive["letter"]] if drive.get("letter") else []
    )
    worker = BackupWorker(
        drive["physical_path"],
        out,
        letters=letters,
        source_identity=_identity_of(drive),
    )
    ok, message = _run_worker(worker)
    from core.history import append_audited_history

    append_audited_history(
        {
            "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
            "operation": "backup",
            "success": bool(ok),
            "iso": os.path.basename(out),
            "drive_serial": _serial_of(drive),
            "duration": None,
            "verified": bool(ok),
            "error": None if ok else message,
        }
    )
    if not ok:
        return _result(
            "canceled" if message == "cancelled" else "fail",
            message,
            EXIT_CANCELLED if message == "cancelled" else EXIT_FAIL,
        )
    return _result("ok", f"backup saved to {out}", EXIT_OK)


def _cmd_clone(opts: dict[str, object]) -> int:
    from core.clone import CloneWorker

    missing = _missing(opts, "from", "serial|letter|path")
    if missing:
        return _result("fail", missing, EXIT_USAGE)
    missing = _missing(opts, "to", "serial|letter|path")
    if missing:
        return _result("fail", missing, EXIT_USAGE)
    drives = _detect_drives()
    source = _resolve_drive(str(opts.get("from", "")), drives)
    target = _resolve_drive(str(opts.get("to", "")), drives)
    if source is None or target is None:
        return _result(
            "fail",
            "source or target drive not found — run 'flint list' to see "
            "available drives",
            EXIT_USAGE,
        )
    if source.get("physical_path") == target.get("physical_path"):
        return _result("fail", "source and target are the same drive", EXIT_USAGE)
    if _is_system_disk(target):
        return _result(
            "fail",
            "refusing to clone to the system disk (the OS is running from this drive)",
            EXIT_USAGE,
        )
    issue = _confirm_drive(
        target,
        str(opts.get("confirm", "")),
        assume_yes=bool(opts.get("yes")),
    )
    if issue:
        return _result("fail", issue, EXIT_USAGE)
    if _drive_capacity(target) < _drive_capacity(source):
        return _result("fail", "target drive is smaller than the source", EXIT_USAGE)
    if opts.get("dry-run"):
        _eprint("DRY RUN — would clone:")
        _eprint(f"  from: {source.get('model') or source.get('name')} ({source['physical_path']})")
        _eprint(f"  to: {target.get('model') or target.get('name')} ({target['physical_path']})")
        return _result("ok", "dry run — no changes made", EXIT_OK)
    worker = CloneWorker(
        source["physical_path"],
        target["physical_path"],
        source_letters=source.get("letters") or [],
        target_letters=target.get("letters") or [],
        target_identity=_identity_of(target),
    )
    ok, message = _run_worker(worker)
    from core.history import append_audited_history

    append_audited_history(
        {
            "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
            "operation": "clone",
            "success": bool(ok),
            "source_drive_serial": _serial_of(source),
            "drive_serial": _serial_of(target),
            "verified": bool(ok),
            "duration": None,
            "error": None if ok else message,
        }
    )
    if not ok:
        return _result(
            "canceled" if message == "cancelled" else "fail",
            message,
            EXIT_CANCELLED if message == "cancelled" else EXIT_FAIL,
        )
    return _result("ok", "clone complete", EXIT_OK)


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
                if not os.path.isabs(line):
                    line = os.path.normpath(os.path.join(base_dir or "", line))
                if not os.path.isfile(line):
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

    missing = _missing(opts, "file", "file")
    if missing:
        return _result("fail", missing, EXIT_USAGE)
    queue_file = str(opts.get("file", ""))
    if not os.path.isfile(queue_file):
        return _result("fail", f"--file not found: {queue_file}", EXIT_USAGE)
    base_dir = os.path.dirname(os.path.abspath(queue_file))
    images, warnings = parse_queue_file(queue_file, base_dir=base_dir)
    for w in warnings:
        _eprint(f"  warning: {w}")
    if not images:
        return _result("fail", "queue file has no valid images", EXIT_USAGE)
    rejected = _prepare_images(images)
    if rejected is not None:
        return rejected
    bypass_error = _bypass_tpm_error(opts, images)
    if bypass_error:
        return _result("fail", bypass_error, EXIT_USAGE)
    missing = _missing(opts, "drive", "serial|letter|path")
    if missing:
        return _result("fail", missing, EXIT_USAGE)
    drives = _detect_drives()
    drive = _resolve_drive(str(opts.get("drive", "")), drives)
    if drive is None:
        return _result(
            "fail",
            "drive not found — run 'flint list' to see available drives",
            EXIT_USAGE,
        )
    # A-03: the same defense-in-depth refusal as flash/wipe/deploy. The
    # detector normally excludes the OS disk, but --yes must never turn a
    # misclassified record into a wiped system drive.
    if _is_system_disk(drive):
        return _result(
            "fail",
            "refusing to write the system disk (the OS is running from this drive)",
            EXIT_USAGE,
        )
    issue = _confirm_drive(
        drive,
        str(opts.get("confirm", "")),
        assume_yes=bool(opts.get("yes")),
    )
    if issue:
        return _result("fail", issue, EXIT_USAGE)
    for queued in images:
        problem = _source_on_target_error(queued, drive)
        if problem:
            return _result("fail", problem, EXIT_USAGE)
    letters = drive.get("letters") or (
        [drive["letter"]] if drive.get("letter") else []
    )
    verify = bool(opts.get("verify")) or _env_flag("FLINT_VERIFY")
    bypass_tpm = bool(opts.get("bypass-tpm"))
    filesystem = str(opts.get("filesystem", "fat32"))
    partition_scheme = str(opts.get("partition-scheme", "auto"))
    if opts.get("dry-run"):
        _eprint("DRY RUN — would flash queue:")
        _eprint(f"  drive: {drive.get('model') or drive.get('name')} ({drive['physical_path']})")
        _eprint(f"  serial: {_serial_of(drive)}")
        _eprint(f"  images: {len(images)}")
        for i, img in enumerate(images, 1):
            _eprint(f"    {i}. {img} [{_effective_write_mode(opts, img)}]")
        _eprint(f"  verify: {verify}")
        _eprint(f"  bypass-tpm: {bypass_tpm}")
        _eprint(f"  partition-scheme: {partition_scheme}")
        _eprint(f"  filesystem: {filesystem}")
        return _result("ok", "dry run — no changes made", EXIT_OK)
    for index, image in enumerate(images, 1):
        _eprint(f"--- queue {index}/{len(images)}: {os.path.basename(image)}")
        # B04: each archive is extracted right before its own write and the
        # temp file is deleted before the next image starts.
        with ExitStack() as stack:
            try:
                write_image = stack.enter_context(decompress_image(image))
            except Exception as exc:  # never raw-write an archive
                return _result(
                    "fail",
                    f"could not decompress {os.path.basename(image)}: {exc}",
                    EXIT_FAIL,
                )
            bypass_error = _bypass_tpm_error(opts, [write_image])
            if bypass_error:
                return _result("fail", bypass_error, EXIT_USAGE)
            write_mode = _effective_write_mode(opts, write_image)
            # A-04/A-07: the authoritative checks run on the extracted
            # payload, before the writer can partition or format the drive.
            problem = _payload_capacity_problem(write_image, drive)
            if problem:
                return _result("fail", problem, EXIT_USAGE)
            fat32_problem = _fat32_preflight(
                write_image, filesystem, write_mode
            )
            if fat32_problem:
                return _result("fail", fat32_problem, EXIT_USAGE)
            worker = UsbWriter(
                write_image,
                drive["physical_path"],
                letters=letters,
                partition_scheme=partition_scheme,
                filesystem=filesystem,
                write_mode=write_mode,
                verify_after_write=verify,
                bypass_tpm=bypass_tpm,
                target_identity=_identity_of(drive),
            )
            started = time.monotonic()
            ok, message = _run_worker(worker)
            _record_flash_history(
                drive, image, started=started, ok=ok, verify=verify
            )
        if not ok:
            return _result(
                "canceled" if message == "cancelled" else "fail",
                f"queue stopped at {image} ({message})",
                EXIT_CANCELLED if message == "cancelled" else EXIT_FAIL,
            )
    return _result("ok", f"queue complete ({len(images)} images)", EXIT_OK)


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
        return _result(
            "fail",
            "flash-all requires at least one --image <file>",
            EXIT_USAGE,
        )
    # B5: the same file listed twice was treated as two distinct images, so
    # the campaign assigned it two slots per stick, exhausted them on a
    # single drive and then sat on the full --timeout (3600s by default)
    # before reporting success.  Reject it while it is still a usage error.
    seen: dict[str, str] = {}
    for image in images:
        key = os.path.normcase(os.path.abspath(image))
        if key in seen:
            return _result(
                "fail",
                f"duplicate --image: {image} (already given as {seen[key]})",
                EXIT_USAGE,
            )
        seen[key] = image
    for image in images:
        if not os.path.isfile(image):
            return _result("fail", f"--image file not found: {image}", EXIT_USAGE)
    rejected = _prepare_images(images)
    if rejected is not None:
        return rejected
    bypass_error = _bypass_tpm_error(opts, images)
    if bypass_error:
        return _result("fail", bypass_error, EXIT_USAGE)
    issue = _arm_fleet_confirmation(
        str(opts.get("confirm", "")) if opts.get("confirm") else None,
        image_count=len(images),
        assume_yes=bool(opts.get("yes")),
    )
    if issue:
        return _result("fail", issue, EXIT_USAGE)
    try:
        budget = int(str(opts.get("timeout", "3600")))
    except ValueError:
        return _result("fail", "--timeout must be a number of seconds", EXIT_USAGE)
    if budget <= 0:
        return _result("fail", "--timeout must be positive", EXIT_USAGE)
    try:
        parallel = int(str(opts.get("parallel", "1")))
    except ValueError:
        return _result("fail", "--parallel must be a number from 1 to 8", EXIT_USAGE)
    if not 1 <= parallel <= 8:
        return _result("fail", "--parallel must be a number from 1 to 8", EXIT_USAGE)

    session = FleetSession(images=images)
    skip = bool(opts.get("skip-flashed"))
    verify = bool(opts.get("verify")) or _env_flag("FLINT_VERIFY")
    filesystem = str(opts.get("filesystem", "fat32"))
    partition_scheme = str(opts.get("partition-scheme", "auto"))
    if opts.get("dry-run"):
        _eprint("DRY RUN — would flash fleet:")
        _eprint(f"  images: {len(images)}")
        for i, img in enumerate(images, 1):
            _eprint(f"    {i}. {img} [{_effective_write_mode(opts, img)}]")
        _eprint(f"  timeout: {budget}s")
        _eprint(f"  skip-flashed: {skip}")
        _eprint(f"  parallel: {parallel}")
        _eprint(f"  verify: {verify}")
        _eprint(f"  bypass-tpm: {bool(opts.get('bypass-tpm'))}")
        _eprint(f"  partition-scheme: {partition_scheme}")
        _eprint(f"  filesystem: {filesystem}")
        return _result("ok", "dry run — no changes made", EXIT_OK)
    _eprint(
        f"fleet armed: {len(session.images)} image(s); flashing every "
        f"fitting drive until {budget}s pass"
    )
    from core.drives import DriveDetector

    detector = DriveDetector()
    end = time.monotonic() + budget
    try:
        while time.monotonic() < end:
            drives = _detect_drives(detector)
            # A-03: fleet mode must refuse the system disk even if a custom
            # or misclassified drive source hands it over. One detector
            # result is shared by every candidate in this tick; an unknown
            # identification fails closed instead of flashing on a guess.
            system_paths = detector._system_disk_paths()
            if system_paths is None:
                return _result(
                    "fail",
                    "system disk could not be identified; refusing fleet mode",
                    EXIT_FAIL,
                )
            drives = [
                drive
                for drive in drives
                if not _is_system_disk(drive, system_paths)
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
                        now=time.monotonic(),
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
                    image_size = os.path.getsize(image)
                    payload = payload_size(image)
                    digest = source_sha256(image)
                    compressed = is_compressed(image)
                    jobs: list[CampaignJob] = []
                    for drive in candidates:
                        capacity = _drive_capacity(drive)
                        # A-04: the fleet's fit check and the manifest use
                        # the extracted payload, not the archive wrapper.
                        if payload is not None and capacity < payload:
                            return _result(
                                "fail",
                                f"image is larger than target "
                                f"{_serial_of(drive)}",
                                EXIT_USAGE,
                            )
                        fingerprint = str(
                            drive.get("serial") or drive.get("physical_path")
                        )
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
                            options={
                                "chunk_size": 8 * 1024 * 1024,
                                "verify_after_write": verify,
                                "verify_sha256": True,
                                "bad_block_scan": False,
                            },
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
                            with ExitStack() as job_stack:
                                try:
                                    write_image = job_stack.enter_context(
                                        decompress_image(image)
                                    )
                                except Exception as exc:
                                    raise RuntimeError(
                                        f"could not decompress "
                                        f"{os.path.basename(image)}: {exc}"
                                    ) from exc
                                problem = _bypass_tpm_error(opts, [write_image])
                                if problem:
                                    raise RuntimeError(problem)
                                # A-04/A-07: the preflight above used the
                                # archive metadata; these checks use the
                                # extracted payload before the writer can
                                # partition or format the target.
                                problem = _payload_capacity_problem(
                                    write_image, drive
                                )
                                if problem:
                                    raise RuntimeError(problem)
                                write_mode = _effective_write_mode(
                                    opts, write_image
                                )
                                problem = _fat32_preflight(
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
                                    target_identity=_identity_of(drive),
                                )
                                started = time.monotonic()
                                ok, message = _run_worker(worker)
                                _record_flash_history(
                                    drive,
                                    image,
                                    started=started,
                                    ok=ok,
                                    verify=verify,
                                )
                            if not ok:
                                raise RuntimeError(message)

                    campaign = Campaign(jobs, max_workers=parallel)
                    counts = CampaignRunner(campaign, run_campaign_job).run()
                    if counts["failed"] or counts["cancelled"]:
                        # C03: record the failures on the session exactly
                        # like the GUI's fleet mode does, before returning.
                        for _ in range(counts["failed"] + counts["cancelled"]):
                            session.mark_failed()
                        return _result(
                            "fail",
                            f"fleet campaign stopped: {counts['passed']} passed, "
                            f"{counts['failed']} failed, "
                            f"{counts['cancelled']} cancelled",
                            EXIT_FAIL,
                        )
                    for drive in candidates:
                        session.mark_flashed(drive)
                    _eprint(
                        f"--- {session.done_count} drive(s) flashed, "
                        "waiting for more\u2026"
                    )
                    continue
            drive_candidate = pick_candidate(
                drives,
                session,
                now=time.monotonic(),
                skip_flashed=skip,
            )
            if drive_candidate is None:
                time.sleep(2)
                continue
            drive = drive_candidate
            name = drive.get("model") or drive.get("name") or "a drive"
            serial = _serial_of(drive)
            _eprint(f"--- flashing {name} (serial={serial!r})")
            letters = drive.get("letters") or (
                [drive["letter"]] if drive.get("letter") else []
            )
            for image in session.images:
                with ExitStack() as image_stack:
                    try:
                        write_image = image_stack.enter_context(
                            decompress_image(image)
                        )
                    except Exception as exc:  # never raw-write it
                        return _result(
                            "fail",
                            f"could not decompress {os.path.basename(image)}: {exc}",
                            EXIT_FAIL,
                        )
                    problem = _bypass_tpm_error(opts, [write_image])
                    if problem:
                        return _result("fail", problem, EXIT_USAGE)
                    # A-04/A-07: authoritative payload-based checks before
                    # the writer repartitions or formats anything.
                    problem = _payload_capacity_problem(write_image, drive)
                    if problem:
                        session.mark_failed()
                        return _result("fail", problem, EXIT_FAIL)
                    write_mode = _effective_write_mode(opts, write_image)
                    problem = _fat32_preflight(
                        write_image, filesystem, write_mode
                    )
                    if problem:
                        session.mark_failed()
                        return _result("fail", problem, EXIT_FAIL)
                    worker = UsbWriter(
                        write_image,
                        str(drive["physical_path"]),
                        letters=letters,
                        partition_scheme=partition_scheme,
                        filesystem=filesystem,
                        write_mode=write_mode,
                        verify_after_write=verify,
                        bypass_tpm=bool(opts.get("bypass-tpm")),
                        target_identity=_identity_of(drive),
                    )
                    started = time.monotonic()
                    ok, message = _run_worker(worker)
                    _record_flash_history(
                        drive, image, started=started, ok=ok, verify=verify
                    )
                if not ok:
                    # C03: record the failed image on the session before
                    # the fleet stops, like the GUI's fleet mode.
                    session.mark_failed()
                    return _result(
                        "canceled" if message == "cancelled" else "fail",
                        f"fleet stopped at {image} ({message})",
                        EXIT_CANCELLED if message == "cancelled" else EXIT_FAIL,
                    )
            session.mark_flashed(drive)
            _eprint(
                f"--- {session.done_count} drive(s) flashed, "
                "waiting for more\u2026"
            )
    except KeyboardInterrupt:
        return _result(
            "canceled",
            f"interrupted after {session.done_count} drive(s) flashed",
            EXIT_CANCELLED,
        )
    return _result(
        "ok", f"fleet complete: {session.done_count} drive(s) flashed", EXIT_OK
    )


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
            logger.warning("deploy status: could not prune manifests: %s", exc)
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
                }
            )
        if _JSON:
            _emit_json(type="deployment_jobs", jobs=records)
        else:
            for record in records:
                _print(
                    f"JOB {record['job']} {record['state']} "
                    f"target={record['target']} checkpoint={record['checkpoint']}"
                )
        return _result("ok", f"{len(records)} deployment job(s)", EXIT_OK)

    if opts.get("cancel") or opts.get("retry") or opts.get("run"):
        job_id = str(opts.get("job", "")).strip()
        if not job_id:
            return _result(
                "fail", "--job is required for --cancel/--retry/--run", EXIT_USAGE
            )
        if not re.fullmatch(r"[0-9a-f]{32}", job_id):
            # The id becomes a file name: anything else (path separators,
            # dots) could read or rewrite a manifest outside jobs/.
            return _result(
                "fail",
                "invalid --job id (expected the 32-character hex id shown "
                "by 'flint deploy --status')",
                EXIT_USAGE,
            )
        path = jobs_dir / f"{job_id}.json"
        try:
            manifest = load_manifest(path)
        except (OSError, TypeError, ValueError):
            return _result("fail", f"deployment job not found: {job_id}", EXIT_USAGE)
        if opts.get("cancel"):
            if manifest.state in {"passed", "failed", "cancelled"}:
                return _result("fail", f"job is already {manifest.state}", EXIT_USAGE)
            manifest.state = "cancelled"
            manifest.error = "cancelled by operator"
            save_manifest(path, manifest)
            return _result("ok", f"deployment job cancelled: {job_id}", EXIT_OK)
        if opts.get("run"):
            source = manifest.source_path
            if not os.path.isfile(source):
                return _result("fail", "job source image is missing", EXIT_USAGE)
            # B05: this path performs a destructive raw write, so it is
            # validated (and elevated, see main()) exactly like `flash`.
            rejected = _prepare_images([source])
            if rejected is not None:
                return rejected
            bypass_error = _bypass_tpm_error(opts, [source])
            if bypass_error:
                return _result("fail", bypass_error, EXIT_USAGE)
            drives = _detect_drives()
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
                return _result("fail", "job target drive is not connected", EXIT_USAGE)
            if _is_system_disk(drive):
                return _result("fail", "refusing to run on the system disk", EXIT_USAGE)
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
                if expected is not None and expected > _drive_capacity(drive):
                    manifest.state = "failed"
                    manifest.error = "image is larger than target"
                    save_manifest(path, manifest)
                    return _result(
                        "fail",
                        f"image is larger than target {_serial_of(drive)}",
                        EXIT_USAGE,
                    )
            with ExitStack() as run_stack:
                try:
                    write_image = run_stack.enter_context(
                        decompress_image(source)
                    )
                except Exception as exc:  # never raw-write it
                    return _result(
                        "fail",
                        f"could not decompress {os.path.basename(source)}: {exc}",
                        EXIT_FAIL,
                    )
                bypass_error = _bypass_tpm_error(opts, [write_image])
                if bypass_error:
                    return _result("fail", bypass_error, EXIT_USAGE)
                # A-04/A-07: authoritative payload checks before any write.
                problem = _payload_capacity_problem(write_image, drive)
                if problem:
                    manifest.state = "failed"
                    manifest.error = problem
                    save_manifest(path, manifest)
                    return _result("fail", problem, EXIT_USAGE)
                write_mode = _effective_write_mode(opts, write_image)
                filesystem = str(opts.get("filesystem", "fat32"))
                partition_scheme = str(opts.get("partition-scheme", "auto"))
                problem = _fat32_preflight(write_image, filesystem, write_mode)
                if problem:
                    manifest.state = "failed"
                    manifest.error = problem
                    save_manifest(path, manifest)
                    return _result("fail", problem, EXIT_USAGE)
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
                    resume=True,
                    target_fingerprint=manifest.target_fingerprint,
                    manifest_path=str(path),
                    origin_path=origin_path,
                    origin_size=origin_size,
                    origin_sha256=origin_sha256,
                    target_identity=_identity_of(drive),
                )
                manifest.state = "writing"
                manifest.error = None
                save_manifest(path, manifest)
                started = time.monotonic()
                ok, message = _run_worker(worker)
                _record_flash_history(
                    drive,
                    source,
                    started=started,
                    ok=ok,
                    verify=bool(options.get("verify_after_write", False)),
                )
            if ok:
                manifest.state = "passed"
                manifest.error = None
            else:
                manifest.state = "resumable" if message != "cancelled" else "cancelled"
                manifest.error = message
            save_manifest(path, manifest)
            return _result(
                "ok" if ok else ("canceled" if message == "cancelled" else "fail"),
                f"deployment job {'completed' if ok else 'failed'}: {job_id}"
                if ok
                else message,
                EXIT_OK if ok else (EXIT_CANCELLED if message == "cancelled" else EXIT_FAIL),
            )
        if manifest.state not in {"failed", "cancelled", "resumable"}:
            return _result("fail", f"job is not retryable: {manifest.state}", EXIT_USAGE)
        manifest.state = "queued"
        manifest.error = None
        save_manifest(path, manifest)
        return _result("ok", f"deployment job queued: {job_id}", EXIT_OK)

    raw_images = opts.get("images")
    raw_drives = opts.get("drives")
    images = [str(item) for item in raw_images] if isinstance(raw_images, list) else []
    drive_specs = [str(item) for item in raw_drives] if isinstance(raw_drives, list) else []
    if not images:
        return _result("fail", "deploy requires at least one --image <file>", EXIT_USAGE)
    if len(images) != 1:
        return _result(
            "fail",
            "deploy accepts exactly one --image; use queue for multiple images",
            EXIT_USAGE,
        )
    if not drive_specs:
        return _result("fail", "deploy requires at least one --drive <serial|letter|path>", EXIT_USAGE)
    for image in images:
        if not os.path.isfile(image):
            return _result("fail", f"--image file not found: {image}", EXIT_USAGE)
    rejected = _prepare_images(images)
    if rejected is not None:
        return rejected
    bypass_error = _bypass_tpm_error(opts, images)
    if bypass_error:
        return _result("fail", bypass_error, EXIT_USAGE)
    issue = _arm_fleet_confirmation(
        str(opts.get("confirm", "")) if opts.get("confirm") else None,
        image_count=len(images),
        assume_yes=bool(opts.get("yes")),
    )
    if issue:
        return _result("fail", issue, EXIT_USAGE)
    try:
        parallel = int(str(opts.get("parallel", "2")))
    except ValueError:
        return _result("fail", "--parallel must be a number from 1 to 8", EXIT_USAGE)
    if not 1 <= parallel <= 8:
        return _result("fail", "--parallel must be a number from 1 to 8", EXIT_USAGE)

    drives = _detect_drives()
    selected: list[dict[str, Any]] = []
    for spec in drive_specs:
        drive = _resolve_drive(spec, drives)
        if drive is None:
            return _result("fail", f"drive not found: {spec}", EXIT_USAGE)
        if _is_system_disk(drive):
            return _result("fail", "refusing to deploy to the system disk", EXIT_USAGE)
        if any(d.get("physical_path") == drive.get("physical_path") for d in selected):
            return _result("fail", f"duplicate target drive: {spec}", EXIT_USAGE)
        selected.append(drive)

    verify = bool(opts.get("verify")) or _env_flag("FLINT_VERIFY")
    filesystem = str(opts.get("filesystem", "fat32"))
    partition_scheme = str(opts.get("partition-scheme", "auto"))
    if opts.get("dry-run"):
        _eprint("DRY RUN - would deploy:")
        _eprint(f"  images: {len(images)}")
        _eprint(f"  drives: {len(selected)}")
        _eprint(f"  parallel: {parallel}")
        _eprint(f"  verify: {verify}")
        _eprint(f"  write-mode: {_effective_write_mode(opts, images[0])}")
        _eprint(f"  partition-scheme: {partition_scheme}")
        _eprint(f"  filesystem: {filesystem}")
        _eprint(f"  bypass-tpm: {bool(opts.get('bypass-tpm'))}")
        return _result("ok", "dry run - no changes made", EXIT_OK)

    from core.decompress import decompress_image, is_compressed, payload_size
    from core.paths import APP_DIR
    from core.writer import DEFAULT_CHUNK_SIZE, UsbWriter

    image = images[0]
    image_size = os.path.getsize(image)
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
    jobs: list[CampaignJob] = []
    for drive in selected:
        capacity = _drive_capacity(drive)
        if capacity < fit_size:
            return _result("fail", f"image is larger than target {_serial_of(drive)}", EXIT_USAGE)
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
        with ExitStack() as job_stack:
            try:
                write_image = job_stack.enter_context(decompress_image(image))
            except Exception as exc:  # never raw-write an archive
                raise RuntimeError(
                    f"could not decompress {os.path.basename(image)}: {exc}"
                ) from exc
            problem = _bypass_tpm_error(opts, [write_image])
            if problem:
                raise RuntimeError(problem)
            # A-04/A-07: re-check against the extracted payload before the
            # writer can partition/format the target.
            problem = _payload_capacity_problem(write_image, drive)
            if problem:
                raise RuntimeError(problem)
            write_mode = _effective_write_mode(opts, write_image)
            problem = _fat32_preflight(write_image, filesystem, write_mode)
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
                target_fingerprint=job.manifest.target_fingerprint,
                manifest_path=job.manifest_path,
                cancel_event=job.cancel_event,
                target_identity=_identity_of(drive),
            )
            started = time.monotonic()
            ok, message = _run_worker(worker)
            _record_flash_history(
                drive, image, started=started, ok=ok, verify=verify
            )
        if not ok:
            raise RuntimeError(message)

    def publish(job: CampaignJob) -> None:
        if _JSON:
            _emit_json(
                type="campaign_job",
                campaign=campaign.campaign_id,
                job=job.manifest.job_id,
                target=job.manifest.target_fingerprint,
                state=job.manifest.state,
                error=job.manifest.error,
            )
        else:
            _eprint(
                f"deploy {job.manifest.target_fingerprint}: {job.manifest.state}"
            )

    campaign = Campaign(jobs, max_workers=parallel)
    _eprint(
        f"deploy campaign {campaign.campaign_id}: {len(jobs)} target(s), "
        f"parallel={parallel}"
    )
    counts = CampaignRunner(campaign, run_job, on_state=publish).run()
    if counts["failed"] or counts["cancelled"]:
        return _result(
            "fail",
            f"deploy complete: {counts['passed']} passed, "
            f"{counts['failed']} failed, {counts['cancelled']} cancelled",
            EXIT_FAIL,
        )
    return _result("ok", f"deploy complete: {counts['passed']} target(s) passed", EXIT_OK)


def _cmd_doctor(opts: dict[str, object]) -> int:
    import platform

    from core.version import APP_VERSION
    from core.writer import _load_native_writer

    drives = _detect_drives()
    try:
        admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        admin = False
    native_available = _load_native_writer() is not None
    native = "✓ present" if native_available else "✗ missing"
    info: dict[str, object] = {
        "version": APP_VERSION,
        "runtime": "frozen exe" if getattr(sys, "frozen", False) else "python",
        "python": platform.python_version(),
        "os": platform.platform(),
        "arch": platform.machine(),
        "admin": "✓ yes" if admin else "✗ no",
        "native_writer": native,
        "drives": len(drives),
    }
    if _JSON:
        _emit_json(
            type="doctor",
            version=info["version"],
            runtime=info["runtime"],
            python=info["python"],
            os=info["os"],
            arch=info["arch"],
            admin=info["admin"],
            native_writer=info["native_writer"],
            drives=_drives_json(drives),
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
        _eprint(
            f"┌─ {title} "
            f"{'─' * (width - len(title) - 3)}┐"
        )
        for row in rows:
            _eprint(f"│{row:<{width}}│")
        _eprint(f"└{'─' * width}┘")
        for index, drive in enumerate(drives, 1):
            _print(
                f"DRIVE {index} {drive.get('name') or drive.get('model')} "
                f"serial={_serial_of(drive)!r} "
                f"size={drive.get('size_gb', 0)}GB "
                f"letters={','.join(drive.get('letters') or [])}"
            )
    return _result(
        "ok",
        f"doctor report: {len(drives)} drive(s), native writer {native}",
        EXIT_OK,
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
            if _JSON:
                _emit_json(
                    type="report",
                    integrity=False,
                    segment=segment,
                    record=index,
                )
            return _result("fail", message, EXIT_FAIL)
        count = len(load_history())
        if _JSON:
            _emit_json(type="report", integrity=True, records=count)
        else:
            _print(f"history integrity: valid ({count} record(s))")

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
            return _result("fail", "--format must be json, csv, or markdown", EXIT_USAGE)
        if not exporter(output):
            return _result("fail", f"could not export history to {output}", EXIT_FAIL)
        if _JSON:
            _emit_json(type="report_export", path=output)
        else:
            _print(f"history exported: {output}")
    elif not opts.get("integrity"):
        entries = load_history()
        if _JSON:
            _emit_json(type="report", records=entries)
        else:
            _print(json.dumps(entries, indent=2))
    return _result("ok", "report complete", EXIT_OK)


_POWERSHELL_COMPLETION = """# flint PowerShell completion
# Save to $PROFILE:  flint completions | Out-File -Append $PROFILE
Register-ArgumentCompleter -CommandName flint -Native -ScriptBlock {
    param($wordToComplete, $commandAst, $cursorPosition)
    $commands = @('list','flash','verify','wipe','backup','clone','queue','flash-all','deploy','doctor','report','completions','scan','launch','help','--version')
    $options  = @(__PS_OPTIONS__)
    try {
        $raw = & flint list --json 2>$null
        $drives = @()
        foreach ($line in $raw) {
            $obj = $line | ConvertFrom-Json
            if ($obj.type -eq 'drives') { $drives = $obj.drives }
        }
    } catch { $drives = @() }
    $serialCandidates = @()
    $modelCandidates  = @()
    foreach ($d in $drives) {
        $serialCandidates += $d.serial
        foreach ($l in $d.letters) { $serialCandidates += $l }
    }
    $tokens = $commandAst.CommandElements | ForEach-Object { $_.ToString() } | Select-Object -Skip 1
    if ($tokens.Count -lt 2) {
        ($commands + $options) |
            Where-Object { $_ -like "$wordToComplete*" } |
            ForEach-Object {
                [System.Management.Automation.CompletionResult]::new($_, $_, 'ParameterName', $_)
            }
    } elseif ($tokens[-1] -match '^--') {
        $options |
            Where-Object { $_ -like "$wordToComplete*" } |
            ForEach-Object {
                [System.Management.Automation.CompletionResult]::new($_, $_, 'ParameterName', $_)
            }
    } else {
        ($serialCandidates + $modelCandidates) |
            Where-Object { $_ -like "$wordToComplete*" } |
            Sort-Object -Unique |
            ForEach-Object {
                [System.Management.Automation.CompletionResult]::new($_, $_, 'ParameterValue', $_)
            }
    }
}
"""
_POWERSHELL_COMPLETION = _POWERSHELL_COMPLETION.replace(
    "__PS_OPTIONS__", ",".join(f"'{opt}'" for opt in _ALL_OPTIONS)
)

_BASH_COMPLETION = """# flint bash completion
# Save to /etc/bash_completion.d/flint or source from ~/.bashrc
_flint_completions() {
    local cur prev commands options
    COMPREPLY=()
    cur="${COMP_WORDS[COMP_CWORD]}"
    prev="${COMP_WORDS[COMP_CWORD-1]}"
    commands='list flash verify wipe backup clone queue flash-all deploy doctor report completions scan launch help'
    options='__BASH_OPTIONS__'

    if [[ ${cur} == -* ]]; then
        COMPREPLY=( $(compgen -W "${options}" -- ${cur}) )
    elif [[ ${COMP_CWORD} -eq 1 ]]; then
        COMPREPLY=( $(compgen -W "${commands}" -- ${cur}) )
    elif [[ ${prev} == --image || ${prev} == --out || ${prev} == --file ]]; then
        COMPREPLY=( $(compgen -f -- ${cur}) )
    elif [[ ${prev} == --drive || ${prev} == --from || ${prev} == --to ]]; then
        local drives
        drives=$(flint list --json 2>/dev/null | grep -o '"serial":"[^"]*"' | cut -d'"' -f4)
        COMPREPLY=( $(compgen -W "${drives}" -- ${cur}) )
    fi
    return 0
}
complete -F _flint_completions flint
"""
_BASH_COMPLETION = _BASH_COMPLETION.replace(
    "__BASH_OPTIONS__", " ".join(_ALL_OPTIONS)
)

_ZSH_COMPLETION = """# flint zsh completion
# Save to a directory in $fpath (e.g. /usr/local/share/zsh/site-functions/_flint)
#compdef flint

_flint() {
    local -a commands options
    commands=(
__ZSH_COMMANDS__
    )
    options=(
__ZSH_OPTIONS__
    )

    _arguments -C \
        '1:command:->command' \
        '*::arg:->args'

    case $state in
        command)
            _describe 'command' commands
            ;;
        args)
            _describe 'option' options
            ;;
    esac
}

_flint "$@"
"""
# Generated from the overview source so zsh descriptions can never drift.
_ZSH_COMPLETION = _ZSH_COMPLETION.replace(
    "__ZSH_COMMANDS__",
    "\n".join(
        f"        '{name}:{_COMMAND_SUMMARY[name]}'"
        for name in _COMMAND_SUMMARY
    ),
)
_ZSH_COMPLETION = _ZSH_COMPLETION.replace("__ZSH_OPTIONS__", _zsh_option_lines())


def _cmd_scan(opts: dict[str, object]) -> int:
    from core.verify import whole_drive_scan

    missing = _missing(opts, "drive", "serial|letter|path")
    if missing:
        return _result("fail", missing, EXIT_USAGE)
    # Validate --retries before enumerating drives: an unparsable value used
    # to be silently coerced to 3 and an out-of-range one clamped to 10, so a
    # typo produced a scan the caller never asked for.
    retries_raw = str(opts.get("retries", "3")).strip()
    try:
        retries = int(retries_raw)
    except ValueError:
        return _result("fail", "--retries must be a number from 1 to 10", EXIT_USAGE)
    if not 1 <= retries <= 10:
        return _result("fail", "--retries must be a number from 1 to 10", EXIT_USAGE)
    drives = _detect_drives()
    drive = _resolve_drive(str(opts.get("drive", "")), drives)
    if drive is None:
        if _JSON:
            _emit_json(type="drives", drives=_drives_json(drives))
        else:
            _eprint("drive not found; detected drives:")
            for d in drives:
                _eprint(
                    f"  serial={_serial_of(d)!r} "
                    f"path={d.get('physical_path')} "
                    f"letters={d.get('letters')}"
                )
        return _result(
            "fail",
            "drive not found — run 'flint list' to see available drives",
            EXIT_USAGE,
        )
    _eprint(
        f"scanning "
        f"{drive.get('name') or drive.get('model') or drive['physical_path']}..."
    )
    started_at = time.monotonic()
    verbose = bool(opts.get("verbose"))

    def on_progress(done: int, total: int) -> None:
        if total > 0:
            elapsed_seconds = max(time.monotonic() - started_at, 1e-6)
            speed_mbps = done / 1_000_000 / elapsed_seconds
            remaining_bytes = max(total - done, 0)
            eta_seconds = (
                int(remaining_bytes / 1_000_000 / speed_mbps)
                if speed_mbps > 0
                else 0
            )
            if _JSON:
                _emit_json(
                    type="progress",
                    pct=round(done / total * 100, 1),
                    speed=round(speed_mbps, 1),
                    eta=eta_seconds,
                    written=done,
                    total=total,
                )
            else:
                bar = _block_bar(done / total * 100)
                _eprint(
                    f"FLINT {bar} {done / total * 100:.1f}% "
                    f"{speed_mbps:.1f}MB/s ETA {eta_seconds}s"
                )

    result = whole_drive_scan(
        drive["physical_path"],
        retries=retries,
        progress=on_progress,
    )
    if verbose and not result["ok"] and result["bad_sectors"]:
        _eprint(f"\nBad sectors found ({len(result['bad_sectors'])}):")
        for bs in result["bad_sectors"][:50]:
            _eprint(f"  offset: {bs['offset']:,} (length: {bs['length']})")
        if len(result["bad_sectors"]) > 50:
            _eprint(f"  ... and {len(result['bad_sectors']) - 50} more")
    if _JSON:
        _emit_json(
            type="scan",
            ok=result["ok"],
            bad_sectors=result["bad_sectors"],
            drive_size=result["drive_size"],
            speed_mbps=round(result["speed_mbps"], 1),
            error=result["error"],
        )
    if result["ok"]:
        return _result(
            "ok",
            (
                "no bad sectors "
                f"({result['drive_size']} bytes, "
                f"{result['speed_mbps']:.1f} MB/s)"
            ),
            EXIT_OK,
        )
    return _result(
        "fail",
        (
            f"{len(result['bad_sectors'])} bad sector(s) "
            f"({result['error']})"
        ),
        EXIT_FAIL,
    )


def _cmd_completions(opts: dict[str, object]) -> int:
    shell = str(opts.get("shell", "powershell")).lower()
    if shell not in ("powershell", "bash", "zsh"):
        return _result(
            "fail",
            "--shell must be one of powershell, bash, zsh",
            EXIT_USAGE,
        )
    if shell == "bash":
        script = _BASH_COMPLETION
    elif shell == "zsh":
        script = _ZSH_COMPLETION
    else:
        script = _POWERSHELL_COMPLETION
    if _JSON:
        return _result("ok", script, EXIT_OK)
    _print(script)
    # L19: every command ends with a RESULT line, text mode included —
    # here it goes to stderr, because stdout is a shell script meant to be
    # redirected verbatim (flint completions bash > flint.sh).
    return _result(
        "ok", f"{shell} completion script", EXIT_OK, to_stderr=True
    )


def _cmd_launch(opts: dict[str, object]) -> int:
    """Reject an embedded ``launch`` — the real one never reaches the CLI.

    ``flint launch`` is intercepted by the process entry point
    (``main.main``) before the CLI parser runs, because opening the GUI
    must never import ``ui/*`` from ``core/*``. This handler exists only
    so ``launch`` is a known command for help, completions and option
    validation; reaching it means the caller bypassed the launcher
    (an embedder or a test calling ``cli.main(["launch"])`` directly).
    """
    return _result(
        "fail",
        "'flint launch' opens the desktop app; run it from a terminal, not embedded",
        EXIT_USAGE,
    )


_COMMANDS = {
    "list": _cmd_list,
    "flash": _cmd_flash,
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

# The parser accepts every option for every command; each command then
# validates that the options it was given are the ones it honors. A flag
# that belongs to another command ("flint wipe --verify") is a usage error
# instead of being silently ignored.
_COMMAND_OPTS: dict[str, frozenset[str]] = {
    "list": frozenset({"quiet"}),
    "flash": frozenset(
        {
            "image",
            "drive",
            "confirm",
            "yes",
            "verify",
            "bypass-tpm",
            "partition-scheme",
            "filesystem",
            "write-mode",
            "check-fake",
            "dry-run",
            "copy-report",
            "resume",
            "quiet",
        }
    ),
    "verify": frozenset({"drive", "sha256", "image", "quiet"}),
    "wipe": frozenset({"drive", "confirm", "yes", "method", "dry-run", "quiet"}),
    "backup": frozenset(
        {"drive", "out", "confirm", "yes", "check-fake", "dry-run", "quiet"}
    ),
    "clone": frozenset({"from", "to", "confirm", "yes", "dry-run", "quiet"}),
    "queue": frozenset(
        {
            "file",
            "drive",
            "confirm",
            "yes",
            "verify",
            "bypass-tpm",
            "write-mode",
            "partition-scheme",
            "filesystem",
            "dry-run",
            "quiet",
        }
    ),
    "flash-all": frozenset(
        {
            "image",
            "confirm",
            "yes",
            "timeout",
            "parallel",
            "skip-flashed",
            "verify",
            "bypass-tpm",
            "write-mode",
            "partition-scheme",
            "filesystem",
            "dry-run",
            "quiet",
        }
    ),
    "deploy": frozenset(
        {
            "image",
            "drive",
            "confirm",
            "yes",
            "parallel",
            "job",
            "status",
            "cancel",
            "retry",
            "run",
            "verify",
            "bypass-tpm",
            "write-mode",
            "partition-scheme",
            "filesystem",
            "dry-run",
            "quiet",
        }
    ),
    "doctor": frozenset({"quiet"}),
    "report": frozenset({"out", "format", "integrity", "quiet"}),
    "completions": frozenset({"shell", "quiet"}),
    "scan": frozenset({"drive", "retries", "verbose", "quiet"}),
    "launch": frozenset(),
}


def _validate_command_opts(command: str, opts: dict[str, object]) -> str | None:
    """Return an error when *opts* contains a flag the command does not use."""
    allowed = _COMMAND_OPTS.get(command, frozenset())
    for name in opts:
        if name not in allowed:
            return f"option --{name} is not valid for command {command}"
    return None


# Commands whose write options can still change what lands on the drive.
_WRITE_OPTION_COMMANDS = frozenset({"flash", "queue", "flash-all", "deploy"})

# Spellings resolve_write_mode() accepts alongside its canonical tokens.
_WRITE_MODE_ALIASES = {
    "raw": "dd",
    "file-copy": "filecopy",
    "file copy": "filecopy",
}


def _validate_write_opts(command: str, opts: dict[str, object]) -> str | None:
    """Reject bad write options before elevation or any disk work.

    B12: --filesystem was validated only inside run_format(), i.e. after
    diskpart had already wiped the partition table, and --partition-scheme /
    --write-mode were never validated at all: an unknown value was silently
    coerced by resolve_partition_scheme()/resolve_write_mode() instead of
    being reported as a usage error.
    """
    if command not in _WRITE_OPTION_COMMANDS:
        return None
    from core.diskpart import FILESYSTEMS, SCHEMES, WRITE_MODES

    checks = (
        ("partition-scheme", SCHEMES),
        ("filesystem", FILESYSTEMS),
        ("write-mode", WRITE_MODES),
    )
    for name, allowed in checks:
        if name not in opts:
            continue
        value = str(opts[name] if opts[name] is not None else "").strip().lower()
        if name == "write-mode":
            value = _WRITE_MODE_ALIASES.get(value, value)
        if value not in allowed:
            return f"--{name} must be one of {', '.join(allowed)}"
    return None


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
