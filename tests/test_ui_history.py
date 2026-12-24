"""History page lazy loading and filtering tests."""

import pytest
from PyQt6.QtCore import Qt


@pytest.fixture(scope="module")
def qapp():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _window_settings():
    from core import settings

    settings.set_many(onboarding_seen=True, theme="dark")
    yield


def _make_window():
    from ui.window import MainWindow

    window = MainWindow()
    if window._poller.receivers(window._poller.drives_ready):
        window._poller.drives_ready.disconnect()
    window._poller.requestInterruption()
    return window


def _seed_history(monkeypatch, count: int = 7) -> list[dict]:
    import core.history as h

    monkeypatch.setattr(h, "_max_history_entries", lambda: 4)
    records = []
    for index in range(count):
        records.append(
            h.append_audited_history(
                {
                    "timestamp": f"2026-01-01T00:00:{index:02d}+00:00",
                    "operation": "flash",
                    "iso": f"image-{index}.iso",
                    "drive": f"Drive-{index}",
                    "success": index % 2 == 0,
                    "verified": index % 2 == 0,
                }
            )
        )
    return records


def test_history_page_loads_active_segment_then_pages_older(
    qapp, monkeypatch
):
    records = _seed_history(monkeypatch)
    window = _make_window()
    try:
        window._reload_history()

        assert window._history_list.count() == 3
        shown = [
            window._history_list.item(i).data(Qt.ItemDataRole.UserRole)
            for i in range(window._history_list.count())
        ]
        assert [entry["iso"] for entry in shown] == [
            "image-6.iso",
            "image-5.iso",
            "image-4.iso",
        ]
        assert not window._history_more_btn.isHidden()
        assert window._history_more_btn.text() == "Load older (4)"
        visible_jsons = {
            entry["iso"] for entry in shown
        }
        assert "image-0.iso" not in visible_jsons

        window._on_history_load_older()
        assert window._history_list.count() == 5
        assert window._history_more_btn.text() == "Load older (2)"
        loaded_isos = {
            window._history_list.item(i)
            .data(Qt.ItemDataRole.UserRole)["iso"]
            for i in range(window._history_list.count())
        }
        assert {"image-2.iso", "image-3.iso"} <= loaded_isos

        window._on_history_load_older()
        assert window._history_list.count() == len(records)
        assert window._history_more_btn.isHidden()
        all_isos = {
            window._history_list.item(i)
            .data(Qt.ItemDataRole.UserRole)["iso"]
            for i in range(window._history_list.count())
        }
        assert all_isos == {record["iso"] for record in records}
    finally:
        window._shutdown()


def test_history_filter_narrows_loaded_entries_and_reports_no_match(
    qapp, monkeypatch
):
    _seed_history(monkeypatch)
    window = _make_window()
    try:
        window._reload_history()
        window._history_filter.setText("Drive-5")
        assert window._history_list.count() == 1
        entry = window._history_list.item(0).data(
            Qt.ItemDataRole.UserRole
        )
        assert entry["iso"] == "image-5.iso"

        window._history_filter.setText("image-3")
        assert window._history_list.count() == 0
        assert not window._history_empty.isHidden()
        assert "No history entries match" in window._history_empty.text()

        window._on_history_load_older()
        # Loading older records keeps the active filter in effect.
        assert window._history_list.count() == 1
        assert window._history_list.item(0).data(
            Qt.ItemDataRole.UserRole
        )["iso"] == "image-3.iso"

        window._history_filter.clear()
        assert window._history_list.count() == 5
    finally:
        window._shutdown()


def test_history_load_older_failure_is_reported_without_crashing(
    qapp, monkeypatch
):
    _seed_history(monkeypatch)
    window = _make_window()
    informed: list[dict] = []
    monkeypatch.setattr(
        "ui.window.dialogs.inform",
        lambda parent, **kwargs: informed.append(kwargs),
    )
    try:
        window._reload_history()
        from core import history

        newest_archive = (
            history._archive_dir() / "segment-000003-000004.json"
        )
        newest_archive.write_bytes(b"not json")
        history._invalidate_history_cache()

        window._on_history_load_older()
        assert informed and informed[-1]["title"] == "History"
        assert window._history_list.count() == 3
    finally:
        window._shutdown()
