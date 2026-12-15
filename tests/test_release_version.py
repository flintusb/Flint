"""Keep the hardcoded release version locations in sync.

``core/version.py`` is the source of truth, but the Windows resource metadata
and the README are edited by hand. A release must never ship with mismatched
versions, so fail the normal test gate instead of relying on a manual check.
"""

from pathlib import Path

from core.version import APP_VERSION

ROOT = Path(__file__).resolve().parents[1]


def test_version_info_matches_app_version():
    text = (ROOT / "version_info.txt").read_text(encoding="utf-8")
    numeric = ", ".join(APP_VERSION.split(".")) + ", 0"

    assert f"filevers=({numeric})" in text
    assert f"prodvers=({numeric})" in text
    assert text.count(f'"{APP_VERSION}"') == 2


def test_readme_current_release_matches_app_version():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"**Current release: {APP_VERSION}**" in readme
