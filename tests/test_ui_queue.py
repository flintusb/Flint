"""Flash queue UI: list management, queue state machine and guards
(destructive flows are faked so no drive or modal dialog is touched)."""

import pytest


@pytest.fixture(scope="module")
def qapp():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _no_modal_dialogs(monkeypatch):
    from ui import dialogs as d

    monkeypatch.setattr(d, "completion", lambda *a, **k: None)
    monkeypatch.setattr(d, "confirm", lambda *a, **k: True)
    monkeypatch.setattr(d, "inform", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _open_system_disk_guard(monkeypatch):
    """B02: state-machine tests never probe the real system disk."""
    from core.drives import DriveDetector

    monkeypatch.setattr(
        DriveDetector, "_system_disk_paths", lambda self: set()
    )


def _make_window(qapp, tmp_path):
    import core.settings as s

    s.set_many(onboarding_seen=True, theme="dark")
    from ui.window import MainWindow

    w = MainWindow()
    if w._poller.receivers(w._poller.drives_ready):
        w._poller.drives_ready.disconnect()
    w._poller.requestInterruption()
    return w


FAKE = {
    "physical_path": r"\\.\PHYSICALDRIVE7",
    "serial": "S9D4F2",
    "model": "USB Stick 64GB",
    "size_gb": 64,
    "letter": "E",
    "letters": ["E"],
    "bus_type": "USB",
    "name": "USB Stick 64GB",
}


def test_queue_add_remove_clear(qapp, tmp_path):
    w = _make_window(qapp, tmp_path)
    try:
        a, b = str(tmp_path / "a.iso"), str(tmp_path / "b.iso")
        w._queue_list.addItem(a)
        w._queue_list.addItem(b)
        assert w._queue_images() == [a, b]
        w._queue_list.setCurrentRow(0)
        w._on_queue_remove_clicked()
        assert w._queue_images() == [b]
        w._on_queue_clear_clicked()
        assert w._queue_images() == []
    finally:
        w._shutdown()


def test_flash_queue_requires_drive(qapp, tmp_path):
    w = _make_window(qapp, tmp_path)
    try:
        w._queue_list.addItem(str(tmp_path / "a.iso"))
        w._on_flash_queue_clicked()
        assert not w._queue_active
    finally:
        w._shutdown()


def test_flash_queue_requires_images(qapp, tmp_path):
    w = _make_window(qapp, tmp_path)
    try:
        w._current_drive = FAKE
        w._on_flash_queue_clicked()
        assert not w._queue_active
    finally:
        w._shutdown()


def test_queue_advances_and_completes(qapp, tmp_path):
    w = _make_window(qapp, tmp_path)
    w._current_drive = FAKE
    w._begin_write = lambda *a, **k: None  # type: ignore[method-assign]
    try:
        a, b = str(tmp_path / "a.iso"), str(tmp_path / "b.iso")
        w._queue_items = [a, b]
        w._queue_list.addItem(a)
        w._queue_list.addItem(b)
        w._queue_active = True
        w._queue_index = 0
        w._queue_last_succeeded = True
        w._maybe_start_next_queue_item()
        assert w._queue_index == 1
        assert w._queue_list.item(0).text().startswith("done")
        assert w._queue_list.item(1).text().startswith("flashing")
        assert w._queue_active
        w._queue_last_succeeded = True
        w._maybe_start_next_queue_item()
        assert not w._queue_active
        assert w._queue_list.item(1).text().startswith("done")
    finally:
        w._shutdown()


def test_queue_stops_on_failure(qapp, tmp_path):
    w = _make_window(qapp, tmp_path)
    w._current_drive = FAKE
    try:
        a, b = str(tmp_path / "a.iso"), str(tmp_path / "b.iso")
        w._queue_items = [a, b]
        w._queue_list.addItem(a)
        w._queue_list.addItem(b)
        for i in range(w._queue_list.count()):
            w._mark_queue_item(i, "pending")
        w._queue_active = True
        w._queue_index = 0
        w._queue_last_succeeded = False
        w._maybe_start_next_queue_item()
        assert not w._queue_active
        assert w._queue_index == 1
        assert w._queue_list.item(0).text().startswith("failed")
        assert w._queue_list.item(1).text().startswith("pending")
    finally:
        w._shutdown()


def test_queue_busy_blocks_other_actions(qapp, tmp_path):
    w = _make_window(qapp, tmp_path)
    w._current_drive = FAKE
    try:
        assert not w._busy()
        w._queue_active = True
        assert w._busy()
    finally:
        w._shutdown()


def test_fleet_stop_button_survives_control_disable(qapp, tmp_path):
    w = _make_window(qapp, tmp_path)
    try:
        w._set_controls_enabled(False)
        assert not w._flash_btn.isEnabled()
        assert not w._queue_add_btn.isEnabled()
        assert w._fleet_stop_btn.isEnabled()
        w._set_controls_enabled(True)
        assert w._fleet_stop_btn.isEnabled()
    finally:
        w._shutdown()


def test_refuse_if_system_disk_guard(qapp, tmp_path, monkeypatch):
    from ui import window as window_mod

    w = _make_window(qapp, tmp_path)
    drive = dict(FAKE)
    try:
        monkeypatch.setattr(
            window_mod.DriveDetector, "_system_disk_paths", lambda self: None
        )
        assert w._refuse_if_system_disk(drive) is True
        assert "Could not verify system disk status" in w._progress._error.text()

        monkeypatch.setattr(
            window_mod.DriveDetector,
            "_system_disk_paths",
            lambda self: {FAKE["physical_path"]},
        )
        assert w._refuse_if_system_disk(drive) is True
        assert w._progress._error.text() == "Refusing to operate on the system disk"

        monkeypatch.setattr(
            window_mod.DriveDetector,
            "_system_disk_paths",
            lambda self: {r"\\.\PHYSICALDRIVE0"},
        )
        assert w._refuse_if_system_disk(drive) is False
        assert w._refuse_if_system_disk(None) is False
    finally:
        w._shutdown()


def test_flash_start_refused_by_system_disk_guard(qapp, tmp_path, monkeypatch):
    from ui import window as window_mod

    w = _make_window(qapp, tmp_path)
    prompts: list[dict] = []
    try:
        w._current_drive = dict(FAKE)
        monkeypatch.setattr(
            window_mod.DriveDetector,
            "_system_disk_paths",
            lambda self: {FAKE["physical_path"]},
        )
        monkeypatch.setattr(
            "ui.window.dialogs.confirm",
            lambda parent, **kw: prompts.append(kw) or True,
        )
        w._on_flash_clicked()
        assert not prompts, "a refused start must never reach the confirm"
        assert not w._writing
        assert "system disk" in w._progress._error.text().lower()
    finally:
        w._shutdown()


def test_backup_start_refused_by_system_disk_guard(qapp, tmp_path, monkeypatch):
    from ui import window as window_mod

    w = _make_window(qapp, tmp_path)
    prompts: list[dict] = []
    workers: list[object] = []
    try:
        drive = dict(FAKE)
        w._drives = [drive]
        w._current_drive = drive
        monkeypatch.setattr(
            window_mod.DriveDetector,
            "_system_disk_paths",
            lambda self: {FAKE["physical_path"]},
        )
        monkeypatch.setattr(
            "ui.window.dialogs.confirm",
            lambda parent, **kw: prompts.append(kw) or True,
        )
        monkeypatch.setattr(
            window_mod,
            "BackupWorker",
            lambda *args, **kwargs: workers.append(args) or object(),
        )
        w._on_backup_clicked()
        assert not prompts, "a refused start must never reach the confirm"
        assert not workers, "a refused backup must never start a worker"
        assert w._backup_worker is None
        assert "system disk" in w._progress._error.text().lower()
    finally:
        w._shutdown()


def test_drives_ready_keeps_list_on_transient_error(qapp, tmp_path):
    from types import SimpleNamespace

    w = _make_window(qapp, tmp_path)
    drive = dict(FAKE)
    try:
        w._drives = [drive]
        w._current_drive = drive
        w._detector = SimpleNamespace(last_error="scan failed")
        w._on_drives_ready([])
        assert w._drives == [drive]
        assert w._current_drive == drive
    finally:
        w._shutdown()


def test_drives_ready_clears_on_empty_without_error(qapp, tmp_path):
    from types import SimpleNamespace

    w = _make_window(qapp, tmp_path)
    drive = dict(FAKE)
    other = dict(FAKE, physical_path=r"\\.\PHYSICALDRIVE8", serial="OTHER")
    try:
        w._drives = [drive]
        w._current_drive = drive
        w._detector = SimpleNamespace(last_error=None)
        w._on_drives_ready([])
        assert w._drives == []
        assert w._current_drive is None

        w._drives = [drive]
        w._current_drive = drive
        w._on_drives_ready([other])
        assert w._drives == [other]
        assert w._current_drive is None
    finally:
        w._shutdown()


def test_drive_detection_error_does_not_claim_no_drive_was_found(
    qapp, tmp_path
):
    from types import SimpleNamespace

    w = _make_window(qapp, tmp_path)
    try:
        w._drives = []
        w._current_drive = None
        w._detector = SimpleNamespace(last_error="device query failed")
        w._is_elevated = lambda: True

        w._update_drive_ui()

        assert w._drive_name.text() == "Drive detection failed"
        assert w._drive_sub.text() == "Check Windows device access"
        assert "could not enumerate" in w._target_detail.text()
        assert "plug in" not in w._target_detail.text()
        assert "detection failed" in w._subtitle.text().lower()
        assert "unavailable" in w._verify_target.text().lower()
    finally:
        w._shutdown()


def test_fleet_tick_passes_skip_flashed_setting(qapp, tmp_path, monkeypatch):
    from ui import window as window_mod

    w = _make_window(qapp, tmp_path)
    try:
        w._queue_list.addItem(str(tmp_path / "a.iso"))
        monkeypatch.setattr(
            "ui.window.dialogs.input_text", lambda *a, **k: ("ARM", True)
        )
        captured: list[bool] = []

        def _fake_pick(drives, session, now=None, skip_flashed=False):
            captured.append(bool(skip_flashed))

        monkeypatch.setattr(window_mod.fleet, "pick_candidate", _fake_pick)
        w._fleet_toggle.setChecked(True)
        assert captured and captured[-1] is False
        w._fleet_skip_flashed.setChecked(True)
        w._fleet_tick()
        assert captured[-1] is True
    finally:
        w._shutdown()

def test_queue_persists_across_restart(qapp, tmp_path):
    """U09(c): the queue survives a restart; missing files are dropped."""
    w = _make_window(qapp, tmp_path)
    try:
        keep = tmp_path / "keep.iso"
        keep.write_bytes(b"x")
        gone = str(tmp_path / "gone.iso")  # never created on disk
        w._queue_list.addItem(str(keep))
        w._queue_list.addItem(gone)
        w._persist_queue()

        from core import paths as core_paths

        queue_file = core_paths.APP_DIR / "queue.json"
        assert queue_file.is_file()

        w._queue_list.clear()
        w._restore_queue()
        assert w._queue_images() == [str(keep)]
    finally:
        w._shutdown()


# --- A-06/A-07: queue items use the same writer plan as direct flash --------


def _expert_settings(monkeypatch):
    """Make ``_writer_plan`` see Expert mode without touching settings."""
    from ui import window as window_mod

    original_get = window_mod.settings.get

    def _get(key, default=None):
        if key == "expert_mode":
            return True
        return original_get(key, default)

    monkeypatch.setattr(window_mod.settings, "get", _get)


def test_queue_writer_plan_forwards_every_expert_option(
    qapp, tmp_path, monkeypatch
):
    """A-06: persistence, WTG, TPM bypass and FAT32 reach queue writes."""
    w = _make_window(qapp, tmp_path)
    try:
        _expert_settings(monkeypatch)
        w._bad_block_retries_value = lambda: 3  # type: ignore[method-assign]
        w._persistence_toggle.setChecked(True)
        w._mode_combo.setCurrentIndex(w._mode_combo.findData("filecopy"))
        w._filesystem_combo.setCurrentIndex(
            w._filesystem_combo.findData("ntfs")
        )
        w._persistence_size.setText("2048")
        w._persistence_unit.setCurrentIndex(
            w._persistence_unit.findData("mb")
        )
        image = tmp_path / "linux.iso"
        image.write_bytes(b"data")
        w._queue_items = [str(image)]
        w._queue_list.addItem(str(image))
        w._queue_active = True
        w._queue_index = 0
        w._queue_flags = (True, False, False)
        w._queue_flags_image = str(image)
        captured: dict[str, object] = {}

        def _begin(iso, drive_path, letters, kwargs, drive):
            captured["iso"] = iso
            captured["kwargs"] = dict(kwargs)

        w._begin_write = _begin  # type: ignore[method-assign]

        w._continue_queue_item(0, dict(FAKE))

        kwargs = captured["kwargs"]
        assert isinstance(kwargs, dict)
        assert kwargs["persistence"] is True
        assert kwargs["persistence_size_mb"] == 2048
        assert kwargs["windows_to_go"] is False
        assert kwargs["bypass_tpm"] is False
        assert kwargs["filesystem"] == "ntfs"
        assert kwargs["write_mode"] == "filecopy"

        plan, problem = w._writer_plan(
            str(image),
            is_linux=True,
            is_windows=False,
            is_hybrid=False,
        )
        assert problem is None
        assert plan is not None
        assert kwargs == plan.kwargs
    finally:
        w._shutdown()


def test_writer_plan_fat32_fails_closed_for_an_inspectable_image(
    qapp, tmp_path, monkeypatch
):
    """A-07: the GUI refuses an unverifiable FAT32 file copy before writing."""
    from ui import window as window_mod

    w = _make_window(qapp, tmp_path)
    try:
        _expert_settings(monkeypatch)
        w._filesystem_combo.setCurrentIndex(
            w._filesystem_combo.findData("fat32")
        )
        w._mode_combo.setCurrentIndex(w._mode_combo.findData("filecopy"))
        image = tmp_path / "linux.iso"
        image.write_bytes(b"data")

        monkeypatch.setattr(
            window_mod.iso_mod, "largest_iso_file_size", lambda path: None
        )
        plan, problem = w._writer_plan(
            str(image),
            is_linux=True,
            is_windows=False,
            is_hybrid=False,
        )
        assert plan is None
        assert problem is not None
        assert "cannot be proven safe" in problem

        monkeypatch.setattr(
            window_mod.iso_mod,
            "largest_iso_file_size",
            lambda path: 0x1_0000_0000,
        )
        plan, problem = w._writer_plan(
            str(image),
            is_linux=True,
            is_windows=False,
            is_hybrid=False,
        )
        assert plan is None
        assert problem is not None
        assert "over 4 GiB" in problem
    finally:
        w._shutdown()


def test_inline_queue_detection_only_defers_large_images(
    qapp, tmp_path, monkeypatch
):
    """A-06: small fixtures stay synchronous; large ISOs probe off-thread."""
    from ui import window as window_mod

    w = _make_window(qapp, tmp_path)
    try:
        monkeypatch.setattr(
            window_mod.iso_mod, "detect_linux_iso", lambda path: True
        )
        monkeypatch.setattr(
            window_mod.iso_mod, "detect_windows_iso", lambda path: False
        )
        monkeypatch.setattr(
            window_mod.iso_mod, "is_hybrid_iso", lambda path: False
        )
        small = tmp_path / "small.iso"
        small.write_bytes(b"data")
        assert w._inline_queue_flags(str(small)) == (True, False, False)

        large = tmp_path / "large.iso"
        with open(large, "wb") as handle:
            handle.truncate(9 * 1024 * 1024)
        assert w._inline_queue_flags(str(large)) is None
    finally:
        w._shutdown()
