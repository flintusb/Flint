"""Discoverability affordances: backup/clone, restore, verify names, CLI.

These pin the user-facing labels and entry points that used to be reachable
only through unlabeled or hidden controls.
"""

from __future__ import annotations

from typing import Any

import pytest

from ui.operations import OperationKind


@pytest.fixture(scope="module")
def qapp():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _no_modal_dialogs(monkeypatch):
    from ui import dialogs as d

    monkeypatch.setattr(d, "confirm", lambda *a, **k: True)
    monkeypatch.setattr(d, "completion", lambda *a, **k: None)
    monkeypatch.setattr(d, "inform", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _open_system_disk_guard(monkeypatch):
    from core.drives import DriveDetector

    monkeypatch.setattr(DriveDetector, "_system_disk_paths", lambda self: set())


DRIVE: dict[str, Any] = {
    "serial": "SER-A",
    "physical_path": r"\\.\PHYSICALDRIVE9",
    "size_gb": 1.0,
    "letter": "Z:",
    "letters": ["Z:"],
    "model": "Stick A",
    "name": "Stick A",
}


def _make_window(qapp):
    import core.settings as s

    s.set_many(onboarding_seen=True, theme="dark")
    from ui.window import MainWindow

    w = MainWindow()
    if w._poller.receivers(w._poller.drives_ready):
        w._poller.drives_ready.disconnect()
    w._poller.requestInterruption()
    return w


def test_visible_backup_and_clone_actions(qapp):
    from ui.window import _MSG_NO_DRIVE

    w = _make_window(qapp)
    try:
        assert w._backup_btn.text() == "Back up this drive"
        assert w._clone_btn.text() == "Clone to another drive"
        assert "nothing on the drive is changed" in w._backup_btn.toolTip()
        assert "erases the target" in w._clone_btn.toolTip()
        # The target card and the two actions are actually in the layout.
        assert w._target_card.parentWidget() is not None
        assert w._backup_btn.parentWidget() is not None
        assert w._clone_btn.parentWidget() is not None

        # No drive yet: disabled.
        w._current_drive = None
        w._update_controls_state()
        assert not w._backup_btn.isEnabled()
        assert not w._clone_btn.isEnabled()

        # A selected drive enables both until a write starts.
        w._current_drive = dict(DRIVE)
        w._update_controls_state()
        assert w._backup_btn.isEnabled()
        assert w._clone_btn.isEnabled()
        w._begin_operation(
            "write",
            OperationKind.WRITE,
            device=DRIVE["physical_path"],
            label="Flash image",
        )
        w._update_controls_state()
        assert not w._backup_btn.isEnabled()
        assert not w._clone_btn.isEnabled()
        w._finish_operation("write")
        w._update_controls_state()
        assert w._backup_btn.isEnabled()

        # Both buttons are wired to the real handlers.
        w._current_drive = None
        w._backup_btn.setEnabled(True)
        w._backup_btn.click()
        assert w._progress.message == _MSG_NO_DRIVE
        w._progress.set_ready()
        w._clone_btn.setEnabled(True)
        w._clone_btn.click()
        assert w._progress.message == _MSG_NO_DRIVE
    finally:
        w._shutdown()


def test_backup_completion_names_restore(qapp, monkeypatch):
    from ui import dialogs as dialogs_mod

    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        dialogs_mod,
        "completion",
        lambda _parent, **kwargs: calls.append(kwargs) or "close",
    )
    w = _make_window(qapp)
    try:
        w._backup_out = "backup.img"
        w._backup_drive = {
            "model": "Stick A",
            "name": "Stick A",
            "serial": "SER-A",
            "physical_path": DRIVE["physical_path"],
            "size_gb": 1.0,
        }
        w._on_drive_operation_finished(True, "")
        assert calls[-1]["kind"] == "success"
        assert calls[-1]["title"] == "Backup complete"
        message = calls[-1]["message"]
        assert "restore" in message.lower()
        assert "Flash drive" in message
    finally:
        w._shutdown()


def test_verification_terminology_is_distinct(qapp):
    from PyQt6.QtWidgets import QLabel

    w = _make_window(qapp)
    try:
        labels = [lbl.text() for lbl in w.findChildren(QLabel)]
        assert "CHECK A DRIVE" in labels
        assert "WRITE-CHECK OPTIONS" in labels
        assert "Verify after write" in labels
        w._on_nav_clicked(1)
        assert w._topbar_title.text() == "Check a drive"
        assert w._bottombar.isHidden()
    finally:
        w._shutdown()


def test_queue_toggle_mentions_fleet_mode(qapp):
    w = _make_window(qapp)
    try:
        assert "fleet" in w._queue_toggle_btn.text().lower()
        assert "fleet" in w._queue_toggle_btn.toolTip().lower()
        w._toggle_queue()
        assert "fleet" in w._queue_toggle_btn.text().lower()
        w._update_queue_badge()
        assert "fleet" in w._queue_toggle_btn.text().lower()
    finally:
        w._shutdown()


def test_command_line_menu_entry_shows_overview(qapp, monkeypatch):
    from core import cli
    from ui import dialogs as dialogs_mod

    overview = cli.command_overview()
    assert "Usage: flint <command>" in overview
    assert "Write an image to a drive" in overview
    assert "flint <command> --help" in overview
    assert "\x1b[" not in overview

    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        dialogs_mod, "inform", lambda _parent, **kwargs: calls.append(kwargs)
    )
    w = _make_window(qapp)
    try:
        menu = w._build_dots_menu()
        actions = {action.text(): action for action in menu.actions()}
        assert "Command line\u2026" in actions
        actions["Command line\u2026"].trigger()
        assert len(calls) == 1
        assert calls[0]["title"] == "Flint command line"
        assert "Usage: flint <command>" in calls[0]["message"]
        assert "Write an image to a drive" in calls[0]["message"]
    finally:
        w._shutdown()
