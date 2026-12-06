"""Verify that a PyInstaller build actually contains the native writer.

``core.writer`` imports the optional ``core._native_writer`` extension
dynamically.  PyInstaller cannot see that import in its static module graph,
so the extension can silently drop out of a frozen build and only surface as
a quiet fallback to the pure-Python writer.  This script checks the generated
``Analysis-00.toc`` / ``PKG-00.toc`` tables and fails the build when a
compiled extension exists but is absent from the bundle.
"""

from __future__ import annotations

import argparse
import glob
import os
import re
import sys

# Match the ABI-tagged file name setuptools produces, e.g.
# ``_native_writer.cp311-win_amd64.pyd`` or ``_native_writer.cpython-311.so``.
_NATIVE_RE = re.compile(
    r"_native_writer[^'\"\s]*\.(?:pyd|so)", re.IGNORECASE
)
DEFAULT_TOCS = (
    "build/flint/Analysis-00.toc",
    "build/flint/PKG-00.toc",
)


def native_writer_in_toc(text: str) -> bool:
    """True when *text* references a packaged native-writer binary."""
    return _NATIVE_RE.search(text) is not None


def built_extensions(core_dir: str = "core") -> list[str]:
    """Return the compiled native-writer extensions in *core_dir*."""
    return sorted(
        glob.glob(os.path.join(core_dir, "_native_writer*.pyd"))
        + glob.glob(os.path.join(core_dir, "_native_writer*.so"))
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Fail when a compiled native writer is missing from the "
            "PyInstaller analysis tables."
        )
    )
    parser.add_argument(
        "toc",
        nargs="*",
        default=list(DEFAULT_TOCS),
        help="TOC files to inspect (default: %(default)s)",
    )
    parser.add_argument(
        "--core",
        default="core",
        help="directory containing the native-writer extension (default: core)",
    )
    args = parser.parse_args(argv)

    extensions = built_extensions(args.core)
    if not extensions:
        # Source checkouts without a compiler are supported: there is
        # nothing to package and the pure-Python writer is the fallback.
        print("native writer extension was not built; skipping TOC check")
        return 0

    print("built native writer: " + ", ".join(extensions))
    missing: list[str] = []
    for path in args.toc:
        if not os.path.isfile(path):
            missing.append(f"{path} (missing)")
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError as exc:
            missing.append(f"{path} ({exc})")
            continue
        if not native_writer_in_toc(text):
            missing.append(path)

    if missing:
        print(
            "ERROR: the native writer is missing from the PyInstaller TOC:",
            file=sys.stderr,
        )
        for path in missing:
            print(f"  {path}", file=sys.stderr)
        print(
            "Check the hidden import/glob in flint.spec and rebuild.",
            file=sys.stderr,
        )
        return 1

    print("native writer present in " + ", ".join(args.toc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
