"""Update controller worker lifecycle (L37 / T4 / T6).

The update workflow owns three workers (release check, manifest fetch,
download).  Every completion handler must retire the worker before clearing
its slot: the signal is emitted as the last statement of run(), so dropping
the last reference there can destroy a QThread while run() is still on the
stack.  Closing the window must cancel and join them; cancelling a download
must not be reported as a failure.

No real network request is made: the worker classes are replaced with
signal-only fakes or lightweight thread doubles.
"""

from __future__ import annotations

import os
import time
from typing import Any, ClassVar

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtCore import QObject, pyqtSignal

from core.version import APP_VERSION


@pytest.fixture(scope="module")
def qapp():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


class _FakeCheckWorker(QObject):
    finished_check = pyqtSignal(bool, str, object)
    instances: ClassVar[list[_FakeCheckWorker]] = []

    def __init__(self) -> None:
        super().__init__()
        self.started = False
        self.running = False
        self.instances.append(self)

    def start(self) -> None:
        self.started = True
        self.running = True

    def isRunning(self) -> bool:
        return self.running


class _FakeManifestWorker(QObject):
    finished_manifest = pyqtSignal(bool, str, object)
    instances: ClassVar[list[_FakeManifestWorker]] = []

    def __init__(self, release: dict[str, Any], version: str) -> None:
        super().__init__()
        self.release = release
        self.version = version
        self.started = False
        self.instances.append(self)

    def start(self) -> None:
        self.started = True


class _FakeDownloadWorker(QObject):
    progress = pyqtSignal(int, int)
    finished_download = pyqtSignal(bool, str)
    instances: ClassVar[list[_FakeDownloadWorker]] = []

    def __init__(
        self,
        url: str,
        dest: str,
        expected_sha256: str | None,
        expected_size: int | None = None,
    ) -> None:
        super().__init__()
        self.url = url
        self.dest = dest
        self.expected_sha256 = expected_sha256
        self.expected_size = expected_size
        self.cancelled = False
        self.started = False
        self.running = False
        self.instances.append(self)

    def start(self) -> None:
        self.started = True
        self.running = True

    def cancel(self) -> None:
        self.cancelled = True

    def isRunning(self) -> bool:
        return self.running


@pytest.fixture(autouse=True)
def _seed_settings(_isolated_settings_store):
    from core import settings

    settings.set_many(onboarding_seen=True, theme="dark")
    yield
    _FakeCheckWorker.instances = []
    _FakeManifestWorker.instances = []
    _FakeDownloadWorker.instances = []


def _make_controller(*, busy: bool = False):
    from ui.updates_controller import UpdateController

    calls: dict[str, Any] = {
        "completion": [],
        "retired": [],
        "cancel_enabled": [],
        "taskbar": [],
        "friendly": [],
    }

    class _Progress:
        def __init__(self) -> None:
            self.message = ""
            self.title = ""
            self.phase = ""

        def reset(self) -> None:
            pass

        def set_phase(self, value: str) -> None:
            self.phase = value

        def set_progress(self, value: float) -> None:
            pass

        def set_done(self) -> None:
            pass

        def set_title(self, value: str) -> None:
            self.title = value

        def set_warning(self, value: str) -> None:
            self.message = value

        def set_error(self, value: str) -> None:
            self.message = value

    def completion(*args: Any, **kwargs: Any) -> str | None:
        calls["completion"].append(kwargs)
        return None

    controller = UpdateController(
        None,
        completion=completion,
        progress=_Progress(),
        set_taskbar_progress=lambda pct: calls["taskbar"].append(pct),
        set_cancel_enabled=lambda enabled: calls["cancel_enabled"].append(
            enabled
        ),
        retire=lambda worker: calls["retired"].append(worker),
        is_busy=lambda: busy,
        friendly_error=lambda msg: f"friendly: {msg}",
        app_version=APP_VERSION,
    )
    return controller, calls


def test_auto_update_check_done_retires_its_worker(monkeypatch):
    import ui.updates_controller as uc

    monkeypatch.setattr(uc, "UpdateCheckWorker", _FakeCheckWorker)
    monkeypatch.setattr(uc.dialogs, "inform", lambda *a, **k: None)
    controller, calls = _make_controller()
    controller._checker = _FakeCheckWorker()
    worker = controller._checker

    controller._on_check_done(False, "boom", None, worker)

    assert controller._checker is None
    assert controller.busy() is False
    assert worker in calls["retired"], (
        "the handler must retire the worker, not drop the reference"
    )


def test_auto_update_check_failure_is_silent(monkeypatch):
    import ui.updates_controller as uc

    monkeypatch.setattr(uc, "UpdateCheckWorker", _FakeCheckWorker)
    informed: list[dict[str, Any]] = []
    monkeypatch.setattr(
        uc.dialogs,
        "inform",
        lambda parent, **kw: informed.append(kw),
    )
    controller, _calls = _make_controller()
    controller.check(manual=False)
    worker = _FakeCheckWorker.instances[0]
    controller._checker = worker

    worker.finished_check.emit(False, "offline", None)

    assert controller._checker is None
    assert informed == [], "the quiet 7-day check must not pop up on failure"


def test_auto_check_done_without_a_worker_still_clears_it(qapp):
    controller, _calls = _make_controller()
    controller._checker = _FakeCheckWorker()
    controller._check_is_auto = True

    controller._on_check_done(True, "", None)

    assert controller._checker is None


def test_maybe_auto_check_hands_the_worker_to_its_handler(
    qapp, _make_window, monkeypatch
):
    import ui.updates_controller as uc

    monkeypatch.setattr(uc, "UpdateCheckWorker", _FakeCheckWorker)
    window = _make_window()
    try:
        assert window._updates.checking() is False

        window._maybe_auto_check_updates()
        assert len(_FakeCheckWorker.instances) == 1
        worker = _FakeCheckWorker.instances[0]
        assert worker.started is True
        assert window._updates.checking() is True

        worker.finished_check.emit(False, "offline", None)

        assert window._updates.checking() is False
        assert worker in window._retired_workers, (
            "the connection must pass the worker through, not just the "
            "payload"
        )
    finally:
        window._shutdown()


def test_auto_check_skips_when_busy_or_recently_checked(monkeypatch):
    import ui.updates_controller as uc
    from core import settings

    monkeypatch.setattr(uc, "UpdateCheckWorker", _FakeCheckWorker)
    busy_controller, _ = _make_controller(busy=True)
    busy_controller.check(manual=False)
    assert busy_controller.checking() is False
    assert _FakeCheckWorker.instances == []

    settings.set_many(last_update_check=time.time())
    idle_controller, _ = _make_controller(busy=False)
    idle_controller.check(manual=False)
    assert idle_controller.checking() is False
    assert _FakeCheckWorker.instances == []


def test_manual_check_starts_and_guards_duplicate_check(monkeypatch):
    import ui.updates_controller as uc

    monkeypatch.setattr(uc, "UpdateCheckWorker", _FakeCheckWorker)
    controller, _ = _make_controller()
    assert controller.busy() is False

    controller.check(manual=True)
    assert len(_FakeCheckWorker.instances) == 1
    assert controller.checking() is True
    assert controller.busy() is True

    controller.check(manual=True)
    assert len(_FakeCheckWorker.instances) == 1


def test_download_cancel_requests_the_update_download_stop(
    qapp, _make_window, monkeypatch
):
    import ui.updates_controller as uc

    monkeypatch.setattr(uc, "UpdateDownloadWorker", _FakeDownloadWorker)
    window = _make_window()
    try:
        worker = _FakeDownloadWorker("url", "dest", "abc")
        window._updates._downloader = worker
        window._cancel_btn.setEnabled(True)

        assert window._on_cancel_clicked() is True

        assert worker.cancelled is True
        assert not window._cancel_btn.isEnabled()
    finally:
        window._updates._downloader = None
        window._shutdown()


def test_a_cancelled_update_download_is_not_reported_as_a_failure(
    qapp, _make_window, monkeypatch
):
    import ui.updates_controller as uc

    monkeypatch.setattr(uc, "UpdateDownloadWorker", _FakeDownloadWorker)
    window = _make_window()
    shown: list[dict[str, Any]] = []
    monkeypatch.setattr(
        window, "_completion", lambda *a, **k: shown.append(k) or None
    )
    try:
        worker = _FakeDownloadWorker("url", "dest", "abc")
        window._updates._downloader = worker
        window._cancel_btn.setEnabled(True)

        window._updates._on_download_done(False, "cancelled", worker)

        assert window._updates._downloader is None
        assert window._progress.message == "Update download cancelled"
        assert not window._cancel_btn.isEnabled()
        assert shown == [], (
            "a cancelled download must not show an error dialog"
        )
    finally:
        window._updates._downloader = None
        window._shutdown()


def test_manifest_fetch_failure_retires_fetcher_and_does_not_download(
    monkeypatch,
):
    import ui.updates_controller as uc

    monkeypatch.setattr(uc, "ManifestFetchWorker", _FakeManifestWorker)
    monkeypatch.setattr(uc, "UpdateDownloadWorker", _FakeDownloadWorker)
    controller, calls = _make_controller()
    controller.start_download(
        "https://example.invalid/flint.exe", "C:\\temp\\flint.exe", {}
    )
    fetcher = _FakeManifestWorker.instances[0]
    assert fetcher.started is True
    controller._on_manifest_fetched(False, "bad signature", None)

    assert controller._manifest_fetcher is None
    assert fetcher in calls["retired"]
    assert _FakeDownloadWorker.instances == []
    assert calls["completion"][-1]["title"] == "Update verification failed"


def test_start_download_ignores_concurrent_download_or_fetch(monkeypatch):
    import ui.updates_controller as uc

    monkeypatch.setattr(uc, "ManifestFetchWorker", _FakeManifestWorker)
    controller, _ = _make_controller()
    controller.start_download("u", "d", {})
    controller.start_download("u2", "d2", {})
    assert len(_FakeManifestWorker.instances) == 1
    assert controller._pending_url == "u"


def test_window_shutdown_cancels_and_retires_update_workers(
    qapp, _make_window
):
    class _ShutdownWorker:
        def __init__(self) -> None:
            self.running = True
            self.cancelled = False
            self.deleted = False

        def isRunning(self) -> bool:
            return self.running

        def cancel(self) -> None:
            self.cancelled = True
            self.running = False

        def wait(self, timeout: int = 0) -> bool:
            return not self.running

        def deleteLater(self) -> None:
            self.deleted = True

    window = _make_window()
    worker = _ShutdownWorker()
    window._updates._downloader = worker
    window._shutdown()

    assert worker.cancelled is True
    assert worker.deleted is True
    assert window._updates.live_workers() == (None, None, None)
