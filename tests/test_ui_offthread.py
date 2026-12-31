"""U12/U14: per-item hashing and sidecar checks run on workers, never
on the GUI thread, and the fast paths stay synchronous."""

import hashlib
import os
import threading
import time
from typing import ClassVar

import pytest
from PyQt6.QtWidgets import QApplication


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _isolated_settings(tmp_path):
    import core.settings as s

    original = s.SETTINGS_PATH
    s.SETTINGS_PATH = tmp_path / "s.json"
    s._CACHE = None
    yield
    s._CACHE = None
    s.SETTINGS_PATH = original


@pytest.fixture(autouse=True)
def _no_modal_dialogs(monkeypatch):
    from ui import dialogs

    monkeypatch.setattr(dialogs, "confirm", lambda *a, **k: True)
    monkeypatch.setattr(dialogs, "completion", lambda *a, **k: None)
    monkeypatch.setattr(dialogs, "inform", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _open_system_disk_guard(monkeypatch):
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


def _wait_until(predicate, timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def _drive():
    return {
        "serial": "SER123",
        "physical_path": "\\\\.\\PHYSICALDRIVE9",
        "size_gb": 1.0,
        "letter": "Z:",
        "letters": ["Z:"],
        "model": "Stick SER123",
        "name": "Stick SER123",
    }


class _Sig:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)


class _FakeWriter:
    """Records construction; never touches a real drive."""

    instances: ClassVar[list] = []

    def __init__(self, iso, drive_path, letters=None, **kwargs):
        self.iso = iso
        self.drive_path = drive_path
        self.letters = letters
        self.kwargs = kwargs
        self.started = False
        for name in (
            "mode",
            "note",
            "progress",
            "speed_mbps",
            "written_bytes",
            "total_bytes",
            "eta_seconds",
            "phase",
            "verify_result",
            "warning",
            "done",
        ):
            setattr(self, name, _Sig())
        _FakeWriter.instances.append(self)

    def start(self):
        self.started = True

    def isRunning(self):
        return False

    def cancel(self):
        pass

    def deleteLater(self):
        pass


def test_fleet_manifest_hash_runs_off_the_gui_thread(
    qapp, tmp_path, monkeypatch
):
    from ui import window as window_mod

    w = _make_window(qapp, tmp_path)
    _FakeWriter.instances.clear()
    monkeypatch.setattr(window_mod, "UsbWriter", _FakeWriter)
    monkeypatch.setattr(window_mod.paths, "APP_DIR", tmp_path / "app")
    data = os.urandom(64 * 1024)
    image = tmp_path / "os.img"
    image.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    try:
        w._fleet_busy = True
        w._iso_sha256_cache.pop(str(image), None)
        # U12: the manifest digest used to be computed right here,
        # freezing the GUI for seconds on a large image.
        w._begin_write(
            str(image),
            "\\\\.\\PHYSICALDRIVE9",
            ["Z:"],
            {"write_mode": "auto", "verify_after_write": False},
            _drive(),
        )
        # First pass: hashing queued to a worker, nothing written yet.
        assert _FakeWriter.instances == []
        assert w._hash_worker is not None
        assert w._writing
        assert not w._writer
        assert _wait_until(lambda: w._writer is not None)
        assert len(_FakeWriter.instances) == 1
        assert _FakeWriter.instances[0].started
        assert w._iso_sha256_cache[str(image)] == digest
        manifests = list((tmp_path / "app" / "jobs").glob("*.json"))
        assert len(manifests) == 1
        manifest = window_mod.jobs.load_manifest(manifests[0])
        assert manifest.source_sha256 == digest
        assert manifest.source_size == len(data)
        assert manifest.source_path == str(image)
        assert manifest.state == "writing"
    finally:
        w._shutdown()


def test_queue_item_defers_while_sidecar_check_runs(
    qapp, tmp_path, monkeypatch
):
    from ui import window as window_mod

    w = _make_window(qapp, tmp_path)
    begun: list[str] = []
    monkeypatch.setattr(
        window_mod.MainWindow,
        "_begin_write",
        lambda self, iso, *a, **k: begun.append(iso),
    )
    image = tmp_path / "os.img"
    image.write_bytes(os.urandom(4096))
    digest = hashlib.sha256(image.read_bytes()).hexdigest()
    (tmp_path / "os.img.sha256").write_text(digest + "  os.img\n")
    try:
        w._current_drive = _drive()
        w._queue_active = True
        w._queue_items = [str(image)]
        w._queue_list.addItem(str(image))
        # F4: the image digest is hashed on a worker first, then the
        # sidecar is checked against it before the write starts.
        w._start_queue_item(0)
        assert begun == []
        assert w._queue_hash_worker is not None
        assert _wait_until(lambda: begun != [])
        assert begun == [str(image)]
        assert w._sidecar_worker is None
    finally:
        w._shutdown()


def test_queue_item_with_mismatched_sidecar_is_blocked(
    qapp, tmp_path, monkeypatch
):
    from ui import window as window_mod

    w = _make_window(qapp, tmp_path)
    begun: list[str] = []
    fails: list[str] = []
    monkeypatch.setattr(
        window_mod.MainWindow,
        "_begin_write",
        lambda self, iso, *a, **k: begun.append(iso),
    )
    monkeypatch.setattr(
        window_mod.MainWindow,
        "_fail_queue",
        lambda self, reason: fails.append(reason),
    )
    image = tmp_path / "os.img"
    image.write_bytes(os.urandom(4096))
    (tmp_path / "os.img.sha256").write_text("b" * 64 + "  os.img\n")
    try:
        w._current_drive = _drive()
        w._queue_active = True
        w._queue_items = [str(image)]
        w._queue_list.addItem(str(image))
        w._start_queue_item(0)
        assert begun == []
        assert _wait_until(lambda: fails != [])
        assert "checksum problem" in fails[0]
        assert begun == []
    finally:
        w._shutdown()


def test_queue_item_with_matching_sidecar_starts(
    qapp, tmp_path, monkeypatch
):
    from ui import window as window_mod

    w = _make_window(qapp, tmp_path)
    begun: list[str] = []
    monkeypatch.setattr(
        window_mod.MainWindow,
        "_begin_write",
        lambda self, iso, *a, **k: begun.append(iso),
    )
    image = tmp_path / "os.img"
    image.write_bytes(os.urandom(4096))
    digest = hashlib.sha256(image.read_bytes()).hexdigest()
    (tmp_path / "os.img.sha256").write_text(digest + "  os.img\n")
    try:
        w._current_drive = _drive()
        w._queue_active = True
        w._queue_items = [str(image)]
        w._queue_list.addItem(str(image))
        w._start_queue_item(0)
        assert _wait_until(lambda: begun != [])
        assert begun == [str(image)]
    finally:
        w._shutdown()


def test_sidecar_worker_reports_cancelled_when_interrupted(
    qapp, monkeypatch
):
    import core.checksum as checksum_mod
    from ui.widgets import SidecarCheckWorker

    started = threading.Event()
    release = threading.Event()

    def slow_check(image, digest, sidecar_dir=None):
        started.set()
        release.wait(5)
        return "ok", "detail"

    monkeypatch.setattr(checksum_mod, "check_sidecar", slow_check)
    worker = SidecarCheckWorker("img.iso", "a" * 64)
    results: list[tuple] = []
    worker.checked.connect(lambda *args: results.append(args))
    worker.start()
    try:
        assert started.wait(5)
        worker.cancel()
        release.set()
        assert worker.wait(5000)
        # The signal crossed threads, so pump the event loop to deliver it.
        assert _wait_until(lambda: bool(results))
        # A cancelled check must still report, or the queue never advances.
        assert results[0][1] == "cancelled"
    finally:
        release.set()
        worker.wait(5000)


def test_cancel_during_sidecar_check_resets_queue(
    qapp, tmp_path, monkeypatch
):
    w = _make_window(qapp, tmp_path)
    try:
        enabled: list[bool] = []
        w._queue_active = True
        w._writing = True
        w._queue_sidecar_image = "img.iso"
        w._queue_hash_image = "img.iso"
        w._sidecar_worker = object()
        monkeypatch.setattr(w, "_retire", lambda worker: None)
        monkeypatch.setattr(
            w, "_set_controls_enabled", lambda value: enabled.append(value)
        )
        monkeypatch.setattr(w, "_set_taskbar_progress", lambda *a, **k: None)
        monkeypatch.setattr(w, "_update_controls_state", lambda: None)
        begun: list[str] = []
        monkeypatch.setattr(
            w, "_begin_write", lambda *a, **k: begun.append("write")
        )
        w._on_queue_sidecar_checked("img.iso", "cancelled", "")
        assert w._queue_active is False
        assert w._writing is False
        assert w._queue_sidecar_image == ""
        assert w._queue_hash_image == ""
        assert enabled == [True]
        assert begun == []
    finally:
        w._shutdown()


def test_cancel_during_sidecar_hash_disarms_fleet(
    qapp, tmp_path, monkeypatch
):
    w = _make_window(qapp, tmp_path)

    class _InterruptedWorker:
        def isInterruptionRequested(self):
            return True

    try:
        disarmed: list[str | None] = []
        w._queue_hash_worker = _InterruptedWorker()
        w._queue_hash_image = "img.iso"
        w._queue_hash_drive = {}
        w._queue_hash_stamp = (1, 2, 3, 4)
        w._fleet_busy = True
        monkeypatch.setattr(w, "_retire", lambda worker: None)
        monkeypatch.setattr(
            w,
            "_disarm_fleet",
            lambda reason=None: disarmed.append(reason),
        )
        w._on_queue_sidecar_hash_done("img.iso", False, "")
        assert disarmed == ["Fleet mode stopped"]
        assert w._queue_hash_image == ""
        assert w._queue_hash_drive is None
    finally:
        w._fleet_busy = False
        w._shutdown()


def test_late_sidecar_completion_after_cancel_is_ignored(
    qapp, tmp_path, monkeypatch
):
    w = _make_window(qapp, tmp_path)
    try:
        w._queue_active = True
        w._sidecar_worker = object()
        monkeypatch.setattr(w, "_retire", lambda worker: None)
        monkeypatch.setattr(w, "_set_taskbar_progress", lambda *a, **k: None)
        monkeypatch.setattr(w, "_update_controls_state", lambda: None)
        begun: list[str] = []
        monkeypatch.setattr(
            w, "_begin_write", lambda *a, **k: begun.append("write")
        )
        w._cancel_queue_operation()
        w._on_queue_sidecar_checked("img.iso", "ok", "")
        assert begun == []
    finally:
        w._sidecar_worker = None
        w._shutdown()


def test_fleet_blocks_on_mismatched_sidecar(qapp, tmp_path, monkeypatch):
    from core.fleet import FleetSession
    from ui import window as window_mod

    w = _make_window(qapp, tmp_path)
    begun: list[str] = []
    disarmed: list[str | None] = []
    monkeypatch.setattr(
        window_mod.MainWindow,
        "_begin_write",
        lambda self, iso, *a, **k: begun.append(iso),
    )
    monkeypatch.setattr(
        window_mod.MainWindow,
        "_disarm_fleet",
        lambda self, reason=None: disarmed.append(reason),
    )
    image = tmp_path / "os.img"
    image.write_bytes(os.urandom(4096))
    (tmp_path / "os.img.sha256").write_text("c" * 64 + "  os.img\n")
    try:
        drive = _drive()
        w._fleet = FleetSession(images=[str(image)])
        w._fleet_busy = True
        w._queue_items = [str(image)]
        w._start_queue_item(0, drive)
        assert begun == []
        assert _wait_until(lambda: disarmed != [])
        assert disarmed[0] is not None
        assert "checksum problem" in disarmed[0]
        assert begun == []
    finally:
        w._shutdown()


def test_cached_digest_is_invalidated_when_the_image_changes(
    qapp, tmp_path, monkeypatch
):
    w = _make_window(qapp, tmp_path)
    image = tmp_path / "os.img"
    image.write_bytes(b"first")
    try:
        w._remember_digest(str(image), "a" * 64)
        assert w._fresh_digest(str(image)) == "a" * 64
        image.write_bytes(b"second version, different size")
        assert w._fresh_digest(str(image)) is None
        # The stale entry is dropped, not merely hidden.
        assert str(image) not in w._iso_sha256_cache
    finally:
        w._shutdown()


def test_same_size_replacement_with_preserved_timestamp_is_detected(
    qapp, tmp_path
):
    w = _make_window(qapp, tmp_path)
    image = tmp_path / "os.img"
    image.write_bytes(b"first")
    old = os.stat(image)
    try:
        w._remember_digest(str(image), "b" * 64)
        replacement = tmp_path / "replacement"
        replacement.write_bytes(b"secon")  # same five bytes
        os.replace(replacement, image)
        os.utime(image, ns=(old.st_atime_ns, old.st_mtime_ns))
        # Same size and mtime must not inherit the old validation: the
        # file identity (volume + file index) changed.
        assert w._fresh_digest(str(image)) is None
    finally:
        w._shutdown()


def test_digest_is_not_cached_when_the_file_changed_during_hashing(
    qapp, tmp_path
):
    w = _make_window(qapp, tmp_path)
    image = tmp_path / "os.img"
    image.write_bytes(b"first")
    try:
        stamp = w._file_stamp(str(image))
        image.write_bytes(b"changed after hashing started")
        w._remember_digest(str(image), "c" * 64, stamp=stamp)
        assert w._fresh_digest(str(image)) is None
        assert str(image) not in w._iso_sha256_cache
    finally:
        w._shutdown()


class _HashWorker:
    def isInterruptionRequested(self):
        return False


def test_queue_hash_refuses_an_image_changed_mid_hash(
    qapp, tmp_path, monkeypatch
):
    w = _make_window(qapp, tmp_path)
    image = tmp_path / "os.img"
    image.write_bytes(b"first")
    try:
        checked: list[str] = []
        failures: list[str] = []
        w._queue_active = True
        w._queue_hash_worker = _HashWorker()
        w._queue_hash_image = str(image)
        w._queue_hash_drive = _drive()
        w._queue_hash_stamp = w._file_stamp(str(image))
        monkeypatch.setattr(w, "_retire", lambda worker: None)
        monkeypatch.setattr(
            w, "_start_queue_sidecar_check", lambda *a: checked.append("check")
        )
        monkeypatch.setattr(w, "_fail_queue", lambda reason: failures.append(reason))
        image.write_bytes(b"changed")
        w._on_queue_sidecar_hash_done(str(image), True, "d" * 64)
        assert failures and "changed" in failures[0]
        assert checked == []
    finally:
        w._shutdown()


def test_write_hash_refuses_an_image_changed_mid_hash(
    qapp, tmp_path, monkeypatch
):
    w = _make_window(qapp, tmp_path)
    image = tmp_path / "os.img"
    image.write_bytes(b"first")
    try:
        begun: list[str] = []
        w._hash_worker = _HashWorker()
        w._hash_payload = ("payload",)
        w._write_hash_stamp = w._file_stamp(str(image))
        monkeypatch.setattr(w, "_retire", lambda worker: None)
        monkeypatch.setattr(w, "_reset_after_hash", lambda: None)
        monkeypatch.setattr(w, "_begin_write", lambda *a: begun.append("write"))
        image.write_bytes(b"changed")
        w._on_write_hash_done(str(image), True, "e" * 64)
        assert begun == []
        assert "changed" in w._progress.message
    finally:
        w._shutdown()


def test_queue_item_without_sidecar_starts_synchronously(
    qapp, tmp_path, monkeypatch
):
    from ui import window as window_mod

    w = _make_window(qapp, tmp_path)
    begun: list[str] = []
    monkeypatch.setattr(
        window_mod.MainWindow,
        "_begin_write",
        lambda self, iso, *a, **k: begun.append(iso),
    )
    image = tmp_path / "os.img"
    image.write_bytes(os.urandom(4096))
    try:
        w._current_drive = _drive()
        w._queue_active = True
        w._queue_items = [str(image)]
        w._queue_list.addItem(str(image))
        # No sidecar -> the stat-only fast path stays synchronous
        # (tests/test_fleet_ui.py depends on this).
        w._start_queue_item(0)
        assert begun == [str(image)]
        assert w._sidecar_worker is None
    finally:
        w._shutdown()


def test_queue_item_with_unreadable_sidecar_fails_off_thread(
    qapp, tmp_path, monkeypatch
):
    from ui import window as window_mod

    w = _make_window(qapp, tmp_path)
    begun: list[str] = []
    fails: list[str] = []
    monkeypatch.setattr(
        window_mod.MainWindow,
        "_begin_write",
        lambda self, iso, *a, **k: begun.append(iso),
    )
    monkeypatch.setattr(
        window_mod.MainWindow,
        "_fail_queue",
        lambda self, reason: fails.append(reason),
    )
    image = tmp_path / "os.img"
    image.write_bytes(os.urandom(4096))
    (tmp_path / "os.img.sha256").write_text("not a digest at all\n")
    try:
        w._current_drive = _drive()
        w._queue_active = True
        w._queue_items = [str(image)]
        w._queue_list.addItem(str(image))
        w._start_queue_item(0)
        assert begun == []
        assert _wait_until(lambda: fails != [])
        assert "checksum problem" in fails[0]
        assert begun == []
    finally:
        w._shutdown()
