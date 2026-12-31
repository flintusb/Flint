"""Shared, stateful CLI output formatting and stream handling."""

import json
import sys
from collections.abc import Callable
from typing import Any


class Output:
    """Manage CLI output mode and preserve the established stream contract."""

    def __init__(self, *, json_mode: bool = False, quiet: bool = False) -> None:
        self.json_mode = json_mode
        self.quiet = quiet

    def configure(self, *, json_mode: bool, quiet: bool) -> None:
        self.json_mode = json_mode
        self.quiet = quiet

    def colorize(self, code: str, text: str) -> str:
        """Wrap text in an ANSI colour when stdout is an interactive terminal."""
        if self.json_mode:
            return text
        try:
            if sys.stdout is None or not sys.stdout.isatty():
                return text
        except (AttributeError, OSError):
            return text
        return f"\033[{code}m{text}\033[0m"

    @staticmethod
    def encode_fallback(stream: Any, line: str) -> str:
        """Re-encode a line for a stream that rejected its original encoding."""
        enc = getattr(stream, "encoding", None) or "ascii"
        try:
            return line.encode(enc, errors="replace").decode(enc)
        except Exception:
            return line.encode("ascii", errors="replace").decode("ascii")

    @classmethod
    def write(cls, line: str) -> None:
        """Write data lines to stdout, replacing unencodable glyphs if needed."""
        try:
            print(line, flush=True)
        except UnicodeEncodeError:
            try:
                print(cls.encode_fallback(sys.stdout, line), flush=True)
            except OSError:
                pass
        except OSError:
            pass

    def write_error(self, line: str) -> None:
        """Write informational lines to stderr unless quiet mode is active."""
        if self.quiet:
            return
        try:
            print(line, file=sys.stderr, flush=True)
        except UnicodeEncodeError:
            try:
                print(
                    self.encode_fallback(sys.stderr, line),
                    file=sys.stderr,
                    flush=True,
                )
            except OSError:
                pass
        except OSError:
            pass

    def emit_json(self, **fields: object) -> None:
        self.write(json.dumps(fields, separators=(",", ":")))

    @staticmethod
    def block_bar(pct: float, width: int = 16) -> str:
        """Render a block-character progress bar."""
        fill = int(pct / 100 * width)
        return "\u2593" * fill + "\u2591" * (width - fill)

    def signoff(self) -> None:
        """Print the branded sign-off after a successful destructive command."""
        if not self.json_mode:
            self.write_error("\n  \u2b21 Flint out.")

    def result(
        self,
        status: str,
        message: str,
        exit_code: int,
        *,
        to_stderr: bool = False,
        print_line: Callable[[str], None] | None = None,
        emit_json: Callable[..., None] | None = None,
        colorize: Callable[[str, str], str] | None = None,
    ) -> int:
        """Emit the final machine-readable line and return the exit code."""
        print_line = print_line or self.write
        emit_json = emit_json or self.emit_json
        colorize = colorize or self.colorize
        if self.json_mode:
            emit_json(type="result", status=status, message=message, exit=exit_code)
        else:
            icons = {
                "ok": ("\u2713", "32"),
                "fail": ("\u2717", "31"),
                "warning": ("\u26a0", "33"),
                "canceled": ("\u26a0", "33"),
                "cancelled": ("\u26a0", "33"),
            }
            icon, colour = icons.get(status, ("", "33"))
            prefix = f"{icon} " if icon else ""
            line = colorize(colour, f"{prefix}RESULT {status}: {message}")
            if to_stderr:
                try:
                    print(line, file=sys.stderr, flush=True)
                except OSError:
                    pass
            else:
                print_line(line)
        return exit_code
__all__ = ["Output"]
