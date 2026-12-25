"""Tests for the shared CLI/GUI drive helpers and pre-flight policy."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest


def test_drive_capacity_prefers_exact_size_then_rounded_fallback():
    from core.preflight import drive_capacity

    assert drive_capacity({"size_bytes": 8_039_432_192, "size_gb": 8}) == (
        8_039_432_192
    )
    assert drive_capacity({"size_gb": 16}) == 16_000_000_000
    assert drive_capacity({}) == 0
    # Non-positive size_bytes falls back to the rounded field.
    assert drive_capacity({"size_bytes": 0, "size_gb": 2}) == (
        2_000_000_000
    )


def test_serial_and_letter_helpers():
    from core.preflight import (
        display_letters,
        drive_letters,
        serial_of,
        serial_tail,
    )

    drive: dict[str, Any] = {
        "serial": "AA08000000012551",
        "name": "HP",
        "letters": ["E", "F:\\"],
    }
    assert serial_of(drive) == "AA08000000012551"
    assert serial_of({"name": "HP"}) == "HP"
    assert serial_of({}) == ""
    assert serial_tail(drive) == "2551"
    assert serial_tail({"serial": "ab"}) == "ab"
    assert serial_tail({}) is None
    assert drive_letters(drive) == ["E", "F:\\"]
    assert drive_letters({"letter": "E"}) == ["E"]
    assert drive_letters({}) == []
    assert display_letters(drive) == "E:,F:"
    assert display_letters(drive, ", ") == "E:, F:"
    assert display_letters({}) == "-"


def test_payload_capacity_problem_accepts_bare_fit_at_exact_capacity(
    tmp_path, monkeypatch
):
    from core import preflight

    monkeypatch.setattr(preflight, "drive_capacity", lambda drive: 4096)
    image = tmp_path / "small.img"
    image.write_bytes(b"x" * 123)
    drive = {"serial": "SERIAL"}
    # 123 bytes fits a 123-byte capacity even though it needs 4096 padded bytes.
    assert preflight.payload_capacity_problem(str(image), drive) is None

    monkeypatch.setattr(preflight, "drive_capacity", lambda drive: 122)
    problem = preflight.payload_capacity_problem(str(image), drive)
    assert problem is not None
    assert "123 bytes" in problem
    assert "122 bytes" in problem
    assert "padding" not in problem
    assert "SERIAL" in problem


def test_payload_capacity_problem_reports_unreadable_payload(tmp_path):
    from core.preflight import payload_capacity_problem

    problem = payload_capacity_problem(
        str(tmp_path / "missing.img"), {"serial": "S"}
    )
    assert problem is not None
    assert problem.startswith("could not read missing.img:")


def test_fat32_preflight_skips_non_fat32_and_raw_writes(tmp_path):
    from core.preflight import fat32_preflight

    image = tmp_path / "x.iso"
    image.write_bytes(b"")
    assert fat32_preflight(str(image), "ntfs", "filecopy") is None
    assert fat32_preflight(str(image), "exfat", "filecopy") is None
    assert fat32_preflight(str(image), "fat32", "dd") is None


def test_fat32_preflight_fails_closed_for_uninspectable_image(tmp_path):
    from core.preflight import fat32_preflight

    image = tmp_path / "x.iso"
    image.write_bytes(b"")
    cli_problem = fat32_preflight(str(image), "fat32", "filecopy")
    assert cli_problem is not None
    assert "no readable ISO9660 tree" in cli_problem
    gui_problem = fat32_preflight(
        str(image), "fat32", "filecopy", style="gui"
    )
    assert gui_problem is not None
    assert "Expert mode" in gui_problem


def test_fat32_preflight_rejects_a_file_over_4gib(tmp_path, monkeypatch):
    from core import iso, preflight

    image = tmp_path / "x.iso"
    image.write_bytes(b"")
    monkeypatch.setattr(
        iso, "largest_iso_file_size", lambda path: 0x1_0000_0000
    )
    cli_problem = preflight.fat32_preflight(str(image), "fat32", "filecopy")
    assert cli_problem is not None
    assert "over 4 GiB" in cli_problem
    gui_problem = preflight.fat32_preflight(
        str(image), "fat32", "filecopy", style="gui"
    )
    assert gui_problem is not None
    assert "Expert mode" in gui_problem


def test_fat32_preflight_gui_fails_closed_when_mode_resolution_raises(
    tmp_path, monkeypatch
):
    from core import diskpart, preflight

    image = tmp_path / "x.iso"
    image.write_bytes(b"")

    def boom(mode, path):
        raise RuntimeError("corrupt header")

    monkeypatch.setattr(diskpart, "resolve_write_mode", boom)
    # CLI keeps its historical behaviour (skip when mode cannot resolve),
    # while the GUI still inspects the image and fails closed.
    assert preflight.fat32_preflight(str(image), "fat32", "auto") is None
    gui_problem = preflight.fat32_preflight(
        str(image), "fat32", "auto", style="gui"
    )
    assert gui_problem is not None
    assert "cannot be proven safe" in gui_problem


@pytest.mark.parametrize(
    ("relation_name", "expected_cli", "expected_gui"),
    [
        ("SAME_DISK", "stored on the target drive", "stored on the target drive"),
        ("UNKNOWN", "could not determine", "Could not determine"),
        ("DIFFERENT_DISK", None, None),
    ],
)
def test_source_on_target_error_matches_policy_and_wording(
    monkeypatch, relation_name, expected_cli, expected_gui
):
    from core import drives, preflight

    monkeypatch.setattr(
        drives,
        "disk_relation",
        lambda image, target: getattr(drives.DiskRelation, relation_name),
    )
    image = str(Path(os.getcwd()) / "x.iso")
    drive = {"physical_path": r"\\.\PHYSICALDRIVE2"}

    cli_problem = preflight.source_on_target_error(image, drive)
    gui_problem = preflight.source_on_target_error(image, drive, style="gui")
    if expected_cli is None:
        assert cli_problem is None
        assert gui_problem is None
    else:
        assert cli_problem is not None and expected_cli in cli_problem
        assert gui_problem is not None and expected_gui in gui_problem
        # Messages are deliberately worded per front end.
        if relation_name == "SAME_DISK":
            assert cli_problem.endswith("(the drive is about to be erased)")
            assert gui_problem.endswith("the drive is about to be erased.")
        else:
            assert gui_problem.endswith("share and retry.")
