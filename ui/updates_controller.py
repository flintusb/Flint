"""GUI update workflow: check, signed-manifest fetch, download and verify.

Extracted from ``MainWindow`` so the worker lifecycle, cancellation and
shutdown rules live in one cohesive object instead of inside the window's
6k-line class.  The controller owns every update worker and never drops the
last reference to a running ``QThread``: completion handlers always retire
the worker through the host callback before clearing their slot.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from PyQt6.QtCore import QObject, QUrl
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import QWidget

from core import settings
from core.update_keys import UPDATE_PUBLIC_KEYS
from core.update_manifest import (
    UpdateManifest,
    UpdateManifestError,
    verify_artifact,
)
from core.updates import (
    ManifestFetchWorker,
    UpdateCheckWorker,
    UpdateDownloadWorker,
    compare_version,
    default_download_path,
    release_executable,
    release_manifest_assets,
    should_auto_check,
    version_from_tag,
)
from core.version import APP_VERSION
from ui import dialogs
from ui.operations import OperationKind, OperationRegistry


def _worker_running(worker: Any) -> bool:
    if worker is None:
        return False
    check = getattr(worker, "isRunning", None)
    if callable(check):
        return bool(check())
    # Signal-only fakes in tests may omit isRunning; a held reference still
    # means the operation has not reported completion.
    return True


class UpdateController(QObject):
    """Owns the update check/fetch/download workers for one window."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        completion: Callable[..., str | None],
        progress: Any,
        set_taskbar_progress: Callable[[float | None], None],
        set_cancel_enabled: Callable[[bool], None],
        retire: Callable[[Any], None],
        is_busy: Callable[[], bool],
        friendly_error: Callable[[str], str],
        app_version: str = APP_VERSION,
        operations: OperationRegistry | None = None,
    ) -> None:
        super().__init__(parent)
        self._parent = cast(QWidget, parent)
        self._completion = completion
        self._progress = progress
        self._set_taskbar_progress = set_taskbar_progress
        self._set_cancel_enabled = set_cancel_enabled
        self._retire = retire
        self._is_busy = is_busy
        self._friendly_error = friendly_error
        self._app_version = app_version
        self._operations = operations
        self._op_slots: dict[str, int] = {}
        self._checker: Any | None = None
        self._manifest_fetcher: Any | None = None
        self._downloader: Any | None = None
        self._check_is_auto = False
        self._pending_url = ""
        self._pending_dest = ""
        self._pending_path = ""
        self._pending_manifest: UpdateManifest | None = None
        self._pending_verified = False

    # -- state queries ---------------------------------------------------

    def checking(self) -> bool:
        """True while a release check is in flight."""
        return self._checker is not None

    def busy(self) -> bool:
        """True while any update worker (check/fetch/download) runs."""
        return (
            _worker_running(self._checker)
            or _worker_running(self._manifest_fetcher)
            or _worker_running(self._downloader)
        )

    def live_workers(self) -> tuple[Any, ...]:
        """Workers shutdown must cancel/join/retire."""
        return (
            self._checker,
            self._manifest_fetcher,
            self._downloader,
        )

    def detach_workers(self) -> None:
        """Drop references after shutdown has taken ownership of them."""
        self._checker = None
        self._manifest_fetcher = None
        self._downloader = None
        for slot in list(self._op_slots):
            self._finish_operation(slot)

    def _begin_operation(
        self, slot: str, kind: OperationKind, label: str
    ) -> None:
        if self._operations is None or slot in self._op_slots:
            return
        op, _reason = self._operations.try_start(
            kind, owner=f"update:{slot}", label=label
        )
        if op is None:
            return
        self._operations.mark_running(op.op_id)
        self._op_slots[slot] = op.op_id

    def _finish_operation(self, slot: str) -> None:
        op_id = self._op_slots.pop(slot, None)
        if self._operations is not None and op_id is not None:
            self._operations.finish(op_id)

    def _cancel_operation(self, slot: str) -> None:
        op_id = self._op_slots.get(slot)
        if self._operations is not None and op_id is not None:
            self._operations.request_cancel(op_id)

    # -- public operations ----------------------------------------------

    def check(self, manual: bool = True) -> None:
        """Start an update check (manual) or the quiet 7-day check."""
        if self._checker is not None:
            return
        if not manual:
            if self._is_busy():
                return
            last = settings.get("last_update_check")
            try:
                last_f = float(last) if last is not None else None
            except (TypeError, ValueError):
                last_f = None
            if not should_auto_check(last_f):
                return
            settings.set_many(last_update_check=time.time())
        self._check_is_auto = not manual
        worker = UpdateCheckWorker()
        self._checker = worker
        self._begin_operation("check", OperationKind.UPDATE_CHECK, "Update check")
        worker.finished_check.connect(
            lambda ok, msg, rel, w=worker: self._on_check_done(
                ok, msg, rel, w
            )
        )
        worker.start()

    def cancel(self) -> None:
        """Cancel an in-flight download (the cancel button's action)."""
        if self._downloader is not None:
            self._cancel_operation("download")
            self._downloader.cancel()

    def start_download(
        self, url: str, dest: str, release: dict[str, Any]
    ) -> None:
        """Start fetching the signed manifest before downloading."""
        if (
            self._downloader is not None
            or self._manifest_fetcher is not None
        ):
            return
        self._pending_url = url
        self._pending_dest = dest
        worker = ManifestFetchWorker(release, self._app_version)
        self._manifest_fetcher = worker
        self._begin_operation(
            "download", OperationKind.UPDATE_DOWNLOAD, "Update download"
        )
        worker.finished_manifest.connect(self._on_manifest_fetched)
        worker.start()

    # -- check completion ------------------------------------------------

    def _on_check_done(
        self,
        ok: bool,
        message: str,
        release: object,
        worker: Any | None = None,
    ) -> None:
        # T4: retire instead of dropping the last reference - the signal is
        # emitted as the last statement of run(), so letting the QThread be
        # garbage-collected here can destroy it while run() is still on the
        # stack.
        if worker is not None:
            self._retire(worker)
        was_auto = self._check_is_auto
        self._checker = None
        self._finish_operation("check")
        if not ok:
            if was_auto:
                return
            dialogs.inform(
                self._parent,
                kind="warning",
                title="Update check failed",
                message=message or "Could not check for updates.",
            )
            return
        data = release if isinstance(release, dict) else {}
        tag = str(data.get("tag_name") or "")
        latest = version_from_tag(tag)
        if compare_version(self._app_version, latest) != -1:
            if was_auto:
                return
            dialogs.inform(
                self._parent,
                kind="success",
                title="Flint is up to date",
                message=(
                    f"You're running the latest version "
                    f"({self._app_version})."
                ),
            )
            return
        asset = release_executable(data)
        if asset is None:
            dialogs.inform(
                self._parent,
                kind="warning",
                title="Update available",
                message=(
                    f"Flint {latest} is available (you have "
                    f"{self._app_version}), but no flint.exe asset was "
                    "found on the release page."
                ),
            )
            return
        downloadable = asset.get("browser_download_url") or ""
        if not UPDATE_PUBLIC_KEYS:
            dialogs.inform(
                self._parent,
                kind="warning",
                title="Update available",
                message=(
                    f"Flint {latest} is available (you have "
                    f"{self._app_version}), but this build has no release "
                    "signing key configured, so it cannot verify an "
                    "update.\n\n"
                    "Download it from the release page and verify the "
                    "published SHA-256 manually."
                ),
            )
            return
        if release_manifest_assets(data) is None:
            dialogs.inform(
                self._parent,
                kind="warning",
                title="Update available",
                message=(
                    f"Flint {latest} is available (you have "
                    f"{self._app_version}), but the release publishes no "
                    "signed update manifest, so Flint will not download it "
                    "automatically.\n\n"
                    "Download it from the release page and verify the "
                    "published SHA-256 manually."
                ),
            )
            return
        result = self._completion(
            self._parent,
            kind="warning",
            title="Update available",
            message=(
                f"Flint {latest} is available (you have "
                f"{self._app_version}).\n\n"
                "The new version will be downloaded and verified against "
                "the release's signed manifest before you can run it."
            ),
            buttons=[
                ("Download", "primary", "download"),
                ("Later", "ghost", "close"),
            ],
        )
        if result == "download" and downloadable:
            self.start_download(
                downloadable, default_download_path(latest), data
            )

    # -- manifest fetch --------------------------------------------------

    def _on_manifest_fetched(
        self, ok: bool, message: str, manifest: object
    ) -> None:
        fetcher = self._manifest_fetcher
        self._manifest_fetcher = None
        if fetcher is not None:
            self._retire(fetcher)
        if not ok or not isinstance(manifest, UpdateManifest):
            self._finish_operation("download")
            self._completion(
                self._parent,
                kind="error",
                title="Update verification failed",
                message=(
                    (message or "The update manifest could not be verified.")
                    + "\n\nThe update was not downloaded."
                ),
                buttons=[("Close", "primary", "close")],
            )
            return
        self._begin_download(
            self._pending_url,
            self._pending_dest,
            manifest,
        )

    def _begin_download(
        self,
        url: str,
        dest: str,
        manifest: UpdateManifest,
    ) -> None:
        if self._downloader is not None:
            return
        worker = UpdateDownloadWorker(
            url, dest, manifest.sha256, expected_size=manifest.length
        )
        self._downloader = worker
        self._pending_path = dest
        self._pending_manifest = manifest
        # The digest and length came from a signature-verified manifest, so
        # this download is authenticated.
        self._pending_verified = True
        worker.progress.connect(self._on_download_progress)
        worker.finished_download.connect(
            lambda ok, res, w=worker: self._on_download_done(ok, res, w)
        )
        worker.start()
        self._set_cancel_enabled(True)
        self._progress.reset()
        self._progress.set_phase("Downloading update\u2026")

    def _on_download_progress(self, done: int, total: int) -> None:
        pct = done / total * 100.0 if total > 0 else 0.0
        self._progress.set_progress(pct)
        self._set_taskbar_progress(pct)

    def _on_download_done(
        self,
        ok: bool,
        result: str,
        worker: Any | None = None,
    ) -> None:
        if worker is not None:
            self._retire(worker)
        self._downloader = None
        self._finish_operation("download")
        self._set_cancel_enabled(False)
        self._set_taskbar_progress(None)
        if not ok:
            if result == "cancelled":
                # A user-requested cancel is not a download failure.
                self._progress.set_warning("Update download cancelled")
                return
            self._progress.set_error(
                self._friendly_error(result or "Update download failed")
            )
            self._completion(
                self._parent,
                kind="error",
                title="Update download failed",
                message=result or "The update could not be downloaded.",
                buttons=[("Close", "primary", "close")],
            )
            return
        self._progress.set_done()
        self._progress.set_title("Update ready")
        manifest = self._pending_manifest
        if manifest is not None:
            try:
                # Defence in depth: the worker already checked these values,
                # but the file is re-verified against the signed manifest
                # before the user is told it is safe to run.
                verify_artifact(self._pending_path, manifest)
            except UpdateManifestError as exc:
                self._progress.set_error(str(exc))
                self._completion(
                    self._parent,
                    kind="error",
                    title="Update verification failed",
                    message=f"{exc}\n\nDo not run the downloaded file.",
                    buttons=[("Close", "primary", "close")],
                )
                return
        if self._pending_verified:
            verified = (
                "The new Flint was downloaded and verified against the "
                "signed release manifest."
            )
        else:
            verified = (
                "The new Flint was downloaded but could NOT be verified - "
                "do not run it."
            )
        choice = self._completion(
            self._parent,
            kind="success",
            title="Update downloaded",
            message=(
                f"{verified}\n\n"
                "Close Flint and run the new executable to update."
            ),
            buttons=[
                ("Show file", "primary", "reveal"),
                ("Close", "ghost", "close"),
            ],
        )
        if choice == "reveal":
            parent = Path(self._pending_path).parent
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(parent)))
