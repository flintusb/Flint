"""History rotation, archive integrity and recovery tests."""

import json
import threading
from pathlib import Path

import core.history as h


def _append_chain(count: int, prefix: str = "job") -> list[dict]:
    records = []
    for index in range(count):
        records.append(
            h.append_audited_history(
                {
                    "timestamp": f"2026-01-01T00:00:{index:02d}+00:00",
                    "job_id": f"{prefix}-{index}",
                    "state": "passed",
                }
            )
        )
    return records


def _archive_files() -> list[Path]:
    directory = h._archive_dir()
    if not directory.is_dir():
        return []
    return sorted(directory.glob("segment-*.json"))


def _rewrite_segment(path: Path, transform) -> None:
    payload = json.loads(path.read_text(encoding="utf-8"))
    transform(payload)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    h._invalidate_history_cache()


def _rewrite_active(entries: list[dict]) -> None:
    h.HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    h.HISTORY_PATH.write_text(
        json.dumps(
            {
                "schema_version": h.SCHEMA_VERSION,
                "entries": entries,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    h._invalidate_history_cache()


def test_rotation_moves_oldest_records_into_chained_archive(monkeypatch):
    monkeypatch.setattr(h, "_max_history_entries", lambda: 4)
    records = _append_chain(5)

    archives = _archive_files()
    assert len(archives) == 1
    assert archives[0].name == "segment-000001-000002.json"
    payload = json.loads(archives[0].read_text(encoding="utf-8"))
    assert payload["segment_id"] == "segment-000001-000002"
    assert payload["count"] == 2
    assert payload["first_timestamp"] == records[0]["timestamp"]
    assert payload["last_timestamp"] == records[1]["timestamp"]
    assert payload["head_sha256"] is None
    assert payload["tail_sha256"] == records[1]["integrity_sha256"]
    assert payload["records"] == records[:2]

    active = h.load_active_history()
    assert active == records[2:]
    assert len(h.load_history()) == 5
    assert h.load_history() == records
    assert h.load_history(include_archive=False) == records[2:]
    assert h.verify_history_integrity() == (True, None, None)


def test_rotation_continues_chain_across_multiple_segments(monkeypatch):
    monkeypatch.setattr(h, "_max_history_entries", lambda: 4)
    records = _append_chain(7)

    index = h.history_segment_index()
    assert [(s["first_index"], s["last_index"], s["count"]) for s in index] == [
        (1, 2, 2),
        (3, 4, 2),
    ]
    first = json.loads(
        (h._archive_dir() / "segment-000001-000002.json").read_text(
            encoding="utf-8"
        )
    )
    second = json.loads(
        (h._archive_dir() / "segment-000003-000004.json").read_text(
            encoding="utf-8"
        )
    )
    assert second["head_sha256"] == first["tail_sha256"]
    assert second["head_sha256"] == records[1]["integrity_sha256"]
    assert h.load_history_segment("segment-000003-000004") == records[2:4]
    assert h.load_history_segment(second["segment_id"] + ".json") == records[2:4]
    assert h.load_history() == records
    assert h.verify_history_integrity() == (True, None, None)


def test_segment_index_does_not_parse_archives(monkeypatch):
    monkeypatch.setattr(h, "_max_history_entries", lambda: 4)
    _append_chain(5)
    monkeypatch.setattr(
        h,
        "_read_segment_payload",
        lambda path: (_ for _ in ()).throw(
            AssertionError("segment index must not parse archive JSON")
        ),
    )

    index = h.history_segment_index()
    assert len(index) == 1
    assert index[0]["count"] == 2
    assert index[0]["segment_id"] == "segment-000001-000002"


def test_crash_between_archive_rename_and_active_rewrite_is_duplicate_safe(
    monkeypatch,
):
    monkeypatch.setattr(h, "_max_history_entries", lambda: 4)
    records = _append_chain(5)
    archived = h.load_history_segment("segment-000001-000002")
    active_after_rotation = h.load_active_history()
    # Simulate the old active file still holding the full pre-rotation list
    # after the archive was renamed into place.
    _rewrite_active([*archived, *active_after_rotation])

    assert h.load_history() == records
    assert h.verify_history_integrity() == (True, None, None)

    sixth = h.append_audited_history({"job_id": "job-5", "state": "passed"})
    active = h.load_active_history()
    assert active[0]["job_id"] == "job-2", "the next save must re-seal active"
    assert active[-1] == sixth
    assert h.load_history() == [*records, sixth]
    assert h.verify_history_integrity() == (True, None, None)


def test_interrupted_archive_temp_file_is_ignored(monkeypatch):
    monkeypatch.setattr(h, "_max_history_entries", lambda: 4)
    _append_chain(5)
    archive_dir = h._archive_dir()
    stale = archive_dir / ".segment-000003-000004.json.dead.tmp"
    stale.write_text("{ half written", encoding="utf-8")

    assert h.verify_history_integrity() == (True, None, None)
    assert len(h.load_history()) == 5
    assert len(h.history_segment_index()) == 1


def test_tampered_archive_record_is_reported_at_exact_segment_and_index(
    monkeypatch,
):
    monkeypatch.setattr(h, "_max_history_entries", lambda: 4)
    _append_chain(5)
    archive = _archive_files()[0]
    _rewrite_segment(
        archive, lambda payload: payload["records"][1].update(state="failed")
    )

    valid, segment, index = h.verify_history_integrity()
    assert valid is False
    assert segment == "segment-000001-000002"
    assert index == 1


def test_tampered_segment_metadata_fails_verification(monkeypatch):
    monkeypatch.setattr(h, "_max_history_entries", lambda: 4)
    _append_chain(5)
    archive = _archive_files()[0]
    _rewrite_segment(archive, lambda payload: payload.update(tail_sha256="0" * 64))

    valid, segment, _index = h.verify_history_integrity()
    assert valid is False
    assert segment == "segment-000001-000002"


def test_reordered_archives_fail_verification(monkeypatch):
    monkeypatch.setattr(h, "_max_history_entries", lambda: 4)
    _append_chain(7)
    first, second = _archive_files()
    temp = first.with_name("swap.tmp")
    first.rename(temp)
    second.rename(first)
    temp.rename(second)
    h._invalidate_history_cache()

    valid, segment, _index = h.verify_history_integrity()
    assert valid is False
    assert segment == "segment-000001-000002"


def test_deleted_archive_fails_verification(monkeypatch):
    monkeypatch.setattr(h, "_max_history_entries", lambda: 4)
    _append_chain(7)
    first = _archive_files()[0]
    first.unlink()
    h._invalidate_history_cache()

    valid, segment, index = h.verify_history_integrity()
    assert valid is False
    assert segment == "segment-000003-000004"
    assert index == 0


def test_deleted_only_archive_fails_via_active_chain_boundary(monkeypatch):
    monkeypatch.setattr(h, "_max_history_entries", lambda: 4)
    _append_chain(5)
    _archive_files()[0].unlink()
    h._invalidate_history_cache()

    valid, segment, index = h.verify_history_integrity()
    assert valid is False
    assert (segment, index) == ("active", 0)


def test_corrupt_archive_is_reported_and_never_discarded(monkeypatch, caplog):
    monkeypatch.setattr(h, "_max_history_entries", lambda: 4)
    _append_chain(5)
    archive = _archive_files()[0]
    archive.write_bytes(b"\xff\xfe not json")
    h._invalidate_history_cache()

    valid, segment, index = h.verify_history_integrity()
    assert valid is False
    assert (segment, index) == ("segment-000001-000002", 0)
    assert archive.read_bytes() == b"\xff\xfe not json"
    # Loading remains non-crashing and keeps the active segment visible.
    assert len(h.load_active_history()) == 3
    assert h.load_history_segment(archive.stem) is None


def test_legacy_single_file_loads_and_rotates_without_loss(monkeypatch):
    legacy = [
        {"timestamp": "2026-01-01T00:00:00+00:00", "iso": "old.iso"},
        {"timestamp": "2026-01-02T00:00:00+00:00", "iso": "new.iso"},
    ]
    _rewrite_active(legacy)
    assert h.load_history() == legacy
    assert h.verify_history_integrity() == (True, None, None)

    monkeypatch.setattr(h, "_max_history_entries", lambda: 4)
    records = _append_chain(3)
    full = h.load_history()
    assert len(full) == 5
    assert all(entry in full for entry in legacy)
    assert [e["job_id"] for e in records] == ["job-0", "job-1", "job-2"]
    assert h.verify_history_integrity() == (True, None, None)


def test_concurrent_appends_during_rotation_keep_every_record(monkeypatch):
    monkeypatch.setattr(h, "_max_history_entries", lambda: 4)
    count = 12
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        try:
            h.append_audited_history(
                {"job_id": f"concurrent-{index}", "state": "passed"}
            )
        except BaseException as exc:  # pragma: no cover - failure detail
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(index,))
        for index in range(count)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    entries = h.load_history()
    assert len(entries) == count
    assert {e["job_id"] for e in entries} == {
        f"concurrent-{index}" for index in range(count)
    }
    assert h.verify_history_integrity() == (True, None, None)
    assert len(h.history_segment_index()) >= 1


def test_export_import_roundtrip_includes_archives(monkeypatch, tmp_path):
    monkeypatch.setattr(h, "_max_history_entries", lambda: 4)
    records = _append_chain(7)
    export_path = tmp_path / "full-history.json"

    assert h.export_history(export_path)
    exported = json.loads(export_path.read_text(encoding="utf-8"))
    assert exported["entries"] == records

    h.clear_history()
    assert h.load_history() == []
    assert h.history_segment_index() == []

    ok, count = h.import_history(export_path)
    assert ok is True
    assert count == 7
    assert h.load_history() == records
    assert h.verify_history_integrity() == (True, None, None)


def test_active_only_verification_checks_internal_links(monkeypatch):
    monkeypatch.setattr(h, "_max_history_entries", lambda: 4)
    _append_chain(5)
    assert h.verify_history_integrity(include_archive=False) == (
        True,
        None,
        None,
    )

    entries = h.load_active_history()
    entries[0]["state"] = "failed"
    _rewrite_active(entries)
    valid, segment, index = h.verify_history_integrity(include_archive=False)
    assert (valid, segment, index) == (False, "active", 0)


def test_corrupt_active_store_fails_verification_without_quarantine(tmp_path):
    path = tmp_path / "history.json"
    path.write_text("{ truncated", encoding="utf-8")
    original = h.HISTORY_PATH
    h.HISTORY_PATH = path
    try:
        assert h.verify_history_integrity() == (False, "active", 0)
        assert path.read_text(encoding="utf-8") == "{ truncated"
    finally:
        h.HISTORY_PATH = original
        h._invalidate_history_cache()
