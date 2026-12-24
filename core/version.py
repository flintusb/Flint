"""Single source of truth for the Flint version.

Keep in sync with ``version_info.txt`` (PyInstaller metadata) and
``setup.py`` when bumping.
"""

import itertools

APP_VERSION = "2.1.10"


def compare_version(current: str, latest: str) -> int:
    """Version comparison: -1 (newer), 0 (same), 1 (older).

    Strips a leading ``v`` and compares numeric dot segments only;
    ``1.0.1rc1`` compares as ``1.0.1``.  Both sides are zero-padded to the
    same width so ``2.1`` and ``2.1.0`` compare equal.
    """

    def _segments(version: str) -> tuple[int, ...]:
        cleaned = version.strip().lstrip("vV")
        parts: list[int] = []
        for raw in cleaned.split("."):
            digits = "".join(itertools.takewhile(str.isdigit, raw))
            parts.append(int(digits) if digits else 0)
        return tuple(parts)

    current_segments = _segments(current)
    latest_segments = _segments(latest)
    width = max(len(current_segments), len(latest_segments))
    current_segments += (0,) * (width - len(current_segments))
    latest_segments += (0,) * (width - len(latest_segments))
    if latest_segments > current_segments:
        return -1
    if latest_segments < current_segments:
        return 1
    return 0