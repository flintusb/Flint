"""Window policy derived from the operation registry (UX-001).

Navigation, closing and destructive starts used to share one ``_busy()``
boolean.  These tests pin the category-based policy at the window boundary.
"""

from __future__ import annotations

from typing import Any, ClassVar

import pytest

from ui.operations import OperationKind, OperationState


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


DRIVE_A: dict[str, Any] = {
    "serial": "SER-A",
    "physical_path": r"\\.\PHYSICALDRIVE9",
    "size_gb": 1.0,
    "letter": "Z:",
    "letters": ["Z:"],
    "model": "Stick A",
    "name": "Stick A",
}

DRIVE_B: dict[str, Any] = {
    "serial": "SER-B",
    "physical_path": r"\\.\PHYSICALDRIVE8",
    "size_gb": 1.0,
    "letter": "Y:",
    "letters": ["Y:"],
    "model": "Stick B",
    "name": "Stick B",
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


class _FakeAction:
    def __init__(self, text: str) -> None:
        self.text = text
        self.enabled = True
        self.checked = False
        self.tooltip = ""

    def setEnabled(self, value: bool) -> None:
        self.enabled = value

    def setCheckable(self, value: bool) -> None:
        self.checkable = value

    def setChecked(self, value: bool) -> None:
        self.checked = value

    def setToolTip(self, value: str) -> None:
        self.tooltip = value

    class _Signal:
        def connect(self, _slot) -> None:
            pass

    triggered: ClassVar[_Signal] = _Signal()


class _FakeMenu:
    opened: ClassVar[list[str]] = []

    def __init__(self, *_args: Any) -> None:
        self.actions: list[_FakeAction] = []

    def addAction(self, text: str) -> _FakeAction:
        action = _FakeAction(text)
        self.actions.append(action)
        return action

    def addSeparator(self) -> None:
        pass

    def exec(self, *_args: Any) -> None:
        _FakeMenu.opened.append("exec")


class _RunningWorker:
    def isRunning(self) -> bool:
        return True


class _FakeVerifier:
    def __init__(self, drive_path: str) -> None:
        self._drive_path = drive_path
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True

    def isRunning(self) -> bool:
        return False

    def deleteLater(self) -> None:
        pass


def test_navigation_and_drive_picker_allowed_during_background_work(
    qapp, monkeypatch
):
    from ui import window as window_mod
    from ui.window import _MSG_BUSY

    w = _make_window(qapp)
    try:
        w._updates._begin_operation(
            "check", OperationKind.UPDATE_CHECK, "Update check"
        )
        w._begin_operation(
            "page_verify",
            OperationKind.VERIFY,
            device=DRIVE_A["physical_path"],
            label="Check a drive",
        )
        w._begin_operation(
            "analysis", OperationKind.ANALYZE, label="Hash image"
        )
        assert w._busy() is True
        assert w._write_in_progress() is False

        # Navigation stays live while background work runs.
        w._on_nav_clicked(1)
        assert w._pages.currentIndex() == 2
        w._on_nav_clicked(0)
        assert w._pages.currentIndex() == 0

        # The overflow menu and drive picker are navigation too.
        opened: list[int] = []
        monkeypatch.setattr(
            w, "_build_dots_menu", lambda: opened.append(1) or _FakeMenu()
        )
        w._show_dots_menu()
        assert opened == [1]

        monkeypatch.setattr(window_mod, "QMenu", _FakeMenu)
        _FakeMenu.opened.clear()
        w._drives = [dict(DRIVE_A)]
        w._show_drive_picker()
        assert _FakeMenu.opened == ["exec"]
        assert w._progress.message != _MSG_BUSY
    finally:
        w._shutdown()


def test_destructive_start_blocked_on_same_device_as_page_verify(
    qapp, tmp_path
):
    from ui.window import _MSG_BUSY

    w = _make_window(qapp)
    try:
        image = tmp_path / "boot.iso"
        image.write_bytes(b"mbr")
        w._iso_zone._path = str(image)
        w._current_drive = dict(DRIVE_A)
        w._begin_operation(
            "page_verify",
            OperationKind.VERIFY,
            device=DRIVE_A["physical_path"],
            label="Check a drive",
        )
        refusal = w._destructive_start_refusal(DRIVE_A["physical_path"])
        assert refusal == "The target drive is busy with another operation"

        # Flash and wipe handlers refuse before any dialog or plan.
        w._on_flash_clicked()
        assert w._progress.message == _MSG_BUSY
        w._progress.set_ready()
        w._on_wipe_clicked()
        assert w._progress.message == _MSG_BUSY

        # Another device is not blocked by the read-only op.
        assert w._destructive_start_refusal(DRIVE_B["physical_path"]) is None
        w._current_drive = dict(DRIVE_B)
        w._update_controls_state()
        assert w._flash_btn.isEnabled() is True
        assert w._wipe_btn.isEnabled() is True
    finally:
        w._shutdown()


def test_local_analysis_blocks_destructive_start_and_controls(qapp):
    from ui.window import _MSG_BUSY

    w = _make_window(qapp)
    try:
        w._current_drive = dict(DRIVE_B)
        w._begin_operation(
            "analysis", OperationKind.HASH, label="Hash image"
        )
        assert w._destructive_start_refusal(DRIVE_B["physical_path"]) == (
            "An image check is still running"
        )
        w._update_controls_state()
        assert w._flash_btn.isEnabled() is False
        assert w._flash_btn.toolTip() == _MSG_BUSY
        assert w._wipe_btn.isEnabled() is False
        assert w._wipe_menu_btn.isEnabled() is False

        # Legacy zone hashing is treated the same way.
        w._finish_operation("analysis")
        assert w._destructive_control_busy() is False
        w._hash_worker = _RunningWorker()
        assert w._local_analysis_active() is True
        assert w._destructive_start_refusal(DRIVE_B["physical_path"]) == (
            "An image check is still running"
        )
    finally:
        w._hash_worker = None
        w._shutdown()


def test_close_proceeds_and_cleans_up_background_work(qapp, monkeypatch):
    from PyQt6.QtWidgets import QApplication

    class _FakeApp:
        def quit(self) -> None:
            pass

        def processEvents(self) -> None:
            pass

    w = _make_window(qapp)
    w._tray = None
    try:
        w._updates._begin_operation(
            "check", OperationKind.UPDATE_CHECK, "Update check"
        )
        w._begin_operation(
            "page_verify",
            OperationKind.VERIFY,
            device=DRIVE_A["physical_path"],
            label="Check a drive",
        )
        assert w._busy() is True
        assert w._write_in_progress() is False
        monkeypatch.setattr(QApplication, "instance", lambda: _FakeApp())
        w.show()
        w.close()
        assert not w.isVisible()
        assert w._operations.active_count() == 0
        assert w._operations.busy() is False
        assert w._operation_slots == {}
    finally:
        w.hide()
        w._shutdown()


def test_close_still_refused_during_registry_write(qapp, monkeypatch):
    from ui import dialogs as dialogs_mod

    warned: list[dict[str, Any]] = []
    monkeypatch.setattr(
        dialogs_mod, "inform", lambda parent, **kw: warned.append(kw)
    )
    w = _make_window(qapp)
    w._tray = None
    try:
        w._begin_operation(
            "write",
            OperationKind.WRITE,
            device=DRIVE_A["physical_path"],
            label="Flash image",
        )
        assert w._write_in_progress() is True
        w.show()
        w.close()
        assert w.isVisible()
        assert warned, "busy close must explain itself without a tray"
        # The refused close must not cancel or finish the write.
        assert "write" in w._operation_slots
        op_id = w._operation_slots["write"]
        assert w._operations.state(op_id) is OperationState.RUNNING
    finally:
        w.hide()
        w._shutdown()


def test_cancel_requests_all_ops_and_shutdown_finishes_them(qapp):
    w = _make_window(qapp)
    try:
        w._begin_operation(
            "page_verify",
            OperationKind.VERIFY,
            device=DRIVE_A["physical_path"],
            label="Check a drive",
        )
        w._begin_operation(
            "write",
            OperationKind.WRITE,
            device=DRIVE_B["physical_path"],
            label="Flash image",
        )
        w._updates._begin_operation(
            "check", OperationKind.UPDATE_CHECK, "Update check"
        )
        verify_op = w._operation_slots["page_verify"]
        write_op = w._operation_slots["write"]
        check_op = w._updates._op_slots["check"]

        assert w._on_cancel_clicked() is True
        for op_id in (verify_op, write_op, check_op):
            assert w._operations.state(op_id) is OperationState.CANCELLING
        assert w._cancel_btn.isEnabled() is False

        w._finish_operation("write")
        assert w._operations.state(write_op) is OperationState.FINISHED
        assert "write" not in w._operation_slots

        w._shutdown()
        assert w._operations.active_count() == 0
        assert w._operation_slots == {}
    finally:
        w._shutdown()


def test_page_verify_finish_does_not_resume_poller_during_write(
    qapp, monkeypatch
):
    w = _make_window(qapp)
    resumes: list[int] = []
    monkeypatch.setattr(w._poller, "resume", lambda: resumes.append(1))
    try:
        w._begin_operation(
            "page_verify",
            OperationKind.VERIFY,
            device=DRIVE_A["physical_path"],
            label="Check a drive",
        )
        verifier = _FakeVerifier(DRIVE_A["physical_path"])
        w._page_verifier = verifier
        w._writing = True
        w._on_page_verify_finished(True, "All good")
        assert resumes == []
        assert "page_verify" not in w._operation_slots

        w._writing = False
        w._begin_operation(
            "page_verify",
            OperationKind.VERIFY,
            device=DRIVE_A["physical_path"],
            label="Check a drive",
        )
        verifier = _FakeVerifier(DRIVE_A["physical_path"])
        w._page_verifier = verifier
        w._on_page_verify_finished(True, "All good")
        assert resumes == [1]
        assert "page_verify" not in w._operation_slots
    finally:
        w._writing = False
        w._shutdown()
