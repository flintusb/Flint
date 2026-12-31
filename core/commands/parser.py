"""Option parsing, help text, and command-specific validation."""

from core.cli_context import cli as _cli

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
    "bypass-tpm": (
        "flint bypass-tpm --drive <serial|letter|path>\n"
        "  Retry the Windows 11 TPM / Secure Boot / RAM bypass patch on\n"
        "  sources\\boot.wim of an already-written Windows Setup USB drive.\n"
        "  Non-destructive: it does not repartition or rewrite the drive, and\n"
        "  is only needed when a file-copy flash reported the bypass as\n"
        "  incomplete. Requires elevation (DISM WIM mounting).\n"
        "  Example: flint bypass-tpm --drive E:\n"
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

_COMMAND_SUMMARY: dict[str, str] = {
    "list": "List removable drives with the serial --confirm expects",
    "flash": "Write an image to a drive, erasing everything on it",
    "bypass-tpm": "Retry the TPM bypass patch on a written Windows USB drive",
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

_OVERVIEW_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Write images", ("flash", "queue", "flash-all", "deploy", "bypass-tpm")),
    ("Inspect drives & media", ("list", "scan", "verify", "doctor")),
    ("Maintain drives", ("wipe", "backup", "clone", "report")),
    ("App & shell", ("launch", "completions", "help")),
)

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
    "bypass-tpm": frozenset({"drive", "quiet"}),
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

_WRITE_OPTION_COMMANDS = frozenset({"flash", "queue", "flash-all", "deploy"})

_WRITE_MODE_ALIASES = {
    "raw": "dd",
    "file-copy": "filecopy",
    "file copy": "filecopy",
}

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
        if name in _cli._VALUE_OPTS:
            if i + 1 >= len(argv):
                return {}, missing_value_errors.get(
                    name, f"missing value for --{name}"
                )
            opts[name] = argv[i + 1]
            i += 2
        elif name in _cli._FLAG_OPTS or name == "cli":
            opts[name] = True
            i += 1
        else:
            return {}, f"unknown option: --{name}"
    return opts, None


def _usage(*, plain: bool = False) -> str:
    """Render the command overview shown for a bare ``flint`` and for help.

    ``plain`` omits ANSI colour, for callers such as the GUI dialog that
    show the text outside a terminal.
    """
    from core.version import APP_VERSION

    def heading(text: str) -> str:
        return text if plain else _cli._colorize("90", text)

    width = max(len(name) for name in _cli._COMMAND_SUMMARY) + 2
    lines = [
        f"  \u2b21 Flint v{APP_VERSION}",
        "  Write. Verify. Trust.",
        "",
        "Usage: flint <command> [options]",
        "",
    ]
    for title, names in _cli._OVERVIEW_GROUPS:
        lines.append(heading(title))
        for name in names:
            lines.append(f"  {name:<{width}}  {_cli._COMMAND_SUMMARY[name]}")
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
    return _cli._usage(plain=True)


def _command_help(name: str) -> str:
    return _cli._COMMAND_HELP.get(name, _cli._usage())


def _validate_command_opts(command: str, opts: dict[str, object]) -> str | None:
    """Return an error when *opts* contains a flag the command does not use."""
    allowed = _cli._COMMAND_OPTS.get(command, frozenset())
    for name in opts:
        if name not in allowed:
            return f"option --{name} is not valid for command {command}"
    return None


def _validate_write_opts(command: str, opts: dict[str, object]) -> str | None:
    """Reject bad write options before elevation or any disk work.

    B12: --filesystem was validated only inside run_format(), i.e. after
    diskpart had already wiped the partition table, and --partition-scheme /
    --write-mode were never validated at all: an unknown value was silently
    coerced by resolve_partition_scheme()/resolve_write_mode() instead of
    being reported as a usage error.
    """
    if command not in _cli._WRITE_OPTION_COMMANDS:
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
            value = _cli._WRITE_MODE_ALIASES.get(value, value)
        if value not in allowed:
            return f"--{name} must be one of {', '.join(allowed)}"
    return None

__all__ = ['_ALL_OPTIONS', '_COMMAND_HELP', '_COMMAND_OPTS', '_COMMAND_SUMMARY', '_FLAG_OPTS', '_METHODS', '_OPTION_HELP', '_OVERVIEW_GROUPS', '_VALUE_OPTS', '_WRITE_MODE_ALIASES', '_WRITE_OPTION_COMMANDS', '_command_help', '_opts', '_usage', '_validate_command_opts', '_validate_write_opts', '_zsh_option_lines', 'command_overview']
