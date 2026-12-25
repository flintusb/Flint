"""History store: append-only records split across an active file and archives.

The active store is ``history.json`` (schema 2).  When it grows past the
configured limit (``max_history_entries``), the oldest records are sealed into
complete archive segments under ``history-archive/segment-<first>-<last>.json``
and removed from the active file.  No record is discarded: rotation preserves
the whole trail and the hash chain across every segment boundary.

Each archive carries::

    {
      "segment_id": "segment-000001-000050",
      "first_timestamp": "...",
      "last_timestamp": "...",
      "count": 50,
      "head_sha256": <chain tail before this segment, or null>,
      "tail_sha256": <chain tail after this segment, or null>,
      "records": [...]
    }

``tail_sha256`` is the chain value after the segment: the last audited digest
in it, or ``head_sha256`` unchanged when the segment contains no audited
records.  That makes the boundary check between any two segments (and between
the last segment and the active file) a simple equality test.

Writes are atomic: a segment lands with a temporary file + fsync + rename
before the active file is rewritten, all under the existing inter-process
lock.  A crash between the two steps leaves the archived records both in the
archive and at the front of the still-unmodified active file; readers collapse
that prefix duplicate and the next save re-seals the active file.

Cache contract (U13): repeated ``load_history()`` calls do not re-parse the
files while they are unchanged.  The cache is keyed by the active path/stamp
plus an archive-directory fingerprint (the path is part of the key because
tests and relocated installs reassign ``HISTORY_PATH``) and is invalidated by
every write.  The cache is a plain module global, not a lock: history is read
and written from the GUI thread / CLI main thread only, and cross-thread
writes are serialised by ``_STORE_LOCK`` plus the file lock.
"""

import hashlib
import json
import logging
import re
import shutil
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from core import writeback
from core.paths import (
    APP_DIR,
    atomic_write_text,
    file_lock,
    quarantine_corrupt,
    read_json_or_quarantine,
)

logger = logging.getLogger("flint")

HISTORY_PATH = APP_DIR / "history.json"
_HISTORY_LOCK_PATH = HISTORY_PATH.with_suffix(".lock")
SCHEMA_VERSION = 2
SEGMENT_SCHEMA_VERSION = 1
_MAX_HISTORY_ENTRIES = 10_000
_ARCHIVE_DIR_NAME = "history-archive"
_SEGMENT_RE = re.compile(r"^segment-(\d+)-(\d+)$")
_SEGMENT_REQUIRED_KEYS = {
    "segment_id",
    "first_timestamp",
    "last_timestamp",
    "count",
    "head_sha256",
    "tail_sha256",
    "records",
}

_HistoryKey = tuple[Any, ...] | None
_FileKey = tuple[str, int, int] | None
_history_cache: tuple[_HistoryKey, list[dict[str, Any]]] | None = None
_active_history_cache: tuple[_FileKey, list[dict[str, Any]]] | None = None

# Same-process writers (e.g. a background writeback thread plus a CLI-like
# caller in a test) are serialised here in addition to the inter-process lock.
_STORE_LOCK = threading.RLock()

# U15: entries for an async save that has not landed on disk yet, as
# ``(sequence, entries)``.  Readers see the pending list instead of the
# file, so a save is immediately visible even though the fsync runs on
# the background worker.  The sequence lets an older job avoid clearing
# a newer pending list.  ``_pending_active`` is the active-only projection
# the history page uses; it is paired by the same sequence.
_pending_entries: tuple[int, list[dict[str, Any]]] | None = None
_pending_active: tuple[int, list[dict[str, Any]]] | None = None
_pending_seq = 0
_pending_lock = threading.Lock()


def _set_pending(
    entries: list[dict[str, Any]],
    active_entries: list[dict[str, Any]] | None = None,
) -> int:
    global _pending_entries, _pending_active, _pending_seq
    with _pending_lock:
        _pending_seq += 1
        seq = _pending_seq
        _pending_entries = (seq, list(entries))
        _pending_active = (
            seq,
            list(active_entries if active_entries is not None else entries),
        )
    return seq


def _clear_pending(seq: int) -> None:
    global _pending_entries, _pending_active
    with _pending_lock:
        if _pending_entries is not None and _pending_entries[0] == seq:
            _pending_entries = None
        if _pending_active is not None and _pending_active[0] == seq:
            _pending_active = None


# ---------------------------------------------------------------------------
# Paths, cache keys and archive listing
# ---------------------------------------------------------------------------


def _archive_dir(path: Path | None = None) -> Path:
    base = path if path is not None else HISTORY_PATH
    return base.parent / _ARCHIVE_DIR_NAME


def _archive_json_files(path: Path | None = None) -> list[Path]:
    directory = _archive_dir(path)
    try:
        if not directory.is_dir():
            return []
        files = [
            child
            for child in directory.iterdir()
            if child.is_file()
            and child.name.startswith("segment-")
            and child.name.endswith(".json")
        ]
    except OSError:
        logger.exception("could not list history archive directory %s", directory)
        return []
    return sorted(files, key=lambda item: item.name)


def _list_segment_files(
    path: Path | None = None,
) -> list[tuple[int, int, Path]]:
    """Return ``(first_index, last_index, path)`` oldest-to-newest."""
    segments: list[tuple[int, int, Path]] = []
    for archive in _archive_json_files(path):
        match = _SEGMENT_RE.match(archive.stem)
        if match is None:
            continue
        first = int(match.group(1))
        last = int(match.group(2))
        segments.append((first, last, archive))
    segments.sort(key=lambda item: (item[0], item[1], item[2].name))
    return segments


def _malformed_segment_files(path: Path | None = None) -> list[Path]:
    return [
        archive
        for archive in _archive_json_files(path)
        if _SEGMENT_RE.match(archive.stem) is None
    ]


def history_segment_index() -> list[dict[str, Any]]:
    """Counts/ranges for archived segments without parsing archive JSON.

    Returned oldest-to-newest.  The UI uses this to show a lazy "load older"
    control and its remaining record count; each segment's records are read
    only when the user asks for them.
    """
    index: list[dict[str, Any]] = []
    for first, last, archive in _list_segment_files():
        count = last - first + 1 if last >= first else 0
        index.append(
            {
                "segment_id": archive.stem,
                "first_index": first,
                "last_index": last,
                "count": count,
                "path": str(archive),
            }
        )
    return index


# Friendly alias for callers that prefer the noun-first name.
list_history_segments = history_segment_index


def load_history_segment(segment: str | Path) -> list[dict[str, Any]] | None:
    """Load the records from one archived segment, or ``None`` if unreadable.

    Accepts a segment id, a filename, or an explicit path.  The archive file is
    read without modifying it; a damaged archive is reported as ``None``.
    """
    if isinstance(segment, Path):
        path = segment
    else:
        raw = str(segment)
        candidate = Path(raw)
        if candidate.is_file():
            path = candidate
        else:
            directory = _archive_dir()
            bare = directory / raw
            with_suffix = directory / f"{raw}.json"
            if bare.is_file():
                path = bare
            elif with_suffix.is_file():
                path = with_suffix
            else:
                return None
    payload, error = _read_segment_payload(path)
    if payload is None:
        logger.error("history: cannot load segment %s (%s)", path, error)
        return None
    return list(payload["records"])


def _history_file_key(path: Path) -> _FileKey:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (str(path), stat.st_mtime_ns, stat.st_size)


def _archive_fingerprint(path: Path | None = None) -> tuple[Any, ...]:
    directory = _archive_dir(path)
    entries: list[tuple[str, int | None, int | None]] = []
    for archive in _archive_json_files(path):
        try:
            stat = archive.stat()
            entries.append((archive.name, stat.st_mtime_ns, stat.st_size))
        except OSError:
            entries.append((archive.name, None, None))
    return (str(directory), tuple(entries))


def _history_key(path: Path) -> _HistoryKey:
    """Cheap freshness probe; ``None`` means "no file yet"."""
    return (
        str(path),
        _history_file_key(path),
        _archive_fingerprint(path),
    )


def _invalidate_history_cache() -> None:
    global _history_cache, _active_history_cache
    _history_cache = None
    _active_history_cache = None


# ---------------------------------------------------------------------------
# Segment parsing / validation helpers
# ---------------------------------------------------------------------------


def _read_segment_payload(
    path: Path,
) -> tuple[dict[str, Any] | None, str | None]:
    """Parse one archive without moving/altering it on damage."""
    if not path.is_file():
        return None, "missing"
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        logger.error("history: cannot read segment %s (%s)", path, exc)
        return None, str(exc)
    if not isinstance(data, dict):
        logger.error("history: segment %s is not an object", path)
        return None, "not an object"
    records = data.get("records")
    if not isinstance(records, list):
        logger.error("history: segment %s has no records list", path)
        return None, "missing records list"
    if not all(isinstance(record, dict) for record in records):
        logger.error("history: segment %s contains non-object records", path)
        return None, "non-object record"
    return data, None


def _verify_segment_payload(
    path: Path,
    first_index: int,
    last_index: int,
    previous: str | None,
) -> tuple[bool, int, list[dict[str, Any]] | None, str | None]:
    """Validate one segment's metadata, range and internal hash chain.

    Returns ``(ok, failing_record_index, records, chain_tail_after_segment)``.
    ``failing_record_index`` is relative to this segment.
    """
    payload, error = _read_segment_payload(path)
    if payload is None:
        logger.error("history: segment %s is unreadable (%s)", path, error)
        return False, 0, None, None
    if not _SEGMENT_REQUIRED_KEYS.issubset(payload.keys()):
        logger.error("history: segment %s is missing metadata", path)
        return False, 0, None, None
    records = payload["records"]
    assert isinstance(records, list)
    if payload.get("segment_id") != path.stem:
        logger.error("history: segment id mismatch in %s", path)
        return False, 0, None, None
    if payload.get("count") != len(records):
        logger.error("history: segment count mismatch in %s", path)
        return False, 0, None, None
    if not records or last_index - first_index + 1 != len(records):
        logger.error("history: segment range mismatch in %s", path)
        return False, 0, None, None
    first_timestamp = records[0].get("timestamp")
    last_timestamp = records[-1].get("timestamp")
    if payload.get("first_timestamp") != first_timestamp:
        return False, 0, None, None
    if payload.get("last_timestamp") != last_timestamp:
        return False, len(records) - 1, None, None
    head = payload.get("head_sha256")
    if head is not None and not isinstance(head, str):
        return False, 0, None, None
    if head != previous:
        logger.error(
            "history: segment %s does not connect to the previous chain",
            path,
        )
        return False, 0, None, None
    current = previous
    for index, record in enumerate(records):
        digest = record.get("integrity_sha256")
        if not digest:
            continue
        if record.get("integrity_prev") != current:
            return False, index, None, None
        if digest != history_entry_digest(record):
            return False, index, None, None
        current = str(digest)
    tail = payload.get("tail_sha256")
    if tail is not None and not isinstance(tail, str):
        return False, len(records) - 1, None, None
    if tail != current:
        return False, len(records) - 1, None, None
    return True, 0, records, current


def _load_archived_records() -> tuple[list[dict[str, Any]], bool]:
    """Read every readable archive segment, oldest-to-newest."""
    archived: list[dict[str, Any]] = []
    ok = True
    for _first, _last, archive in _list_segment_files():
        payload, error = _read_segment_payload(archive)
        if payload is None:
            ok = False
            logger.error("history: skipping unreadable segment %s (%s)", archive, error)
            continue
        archived.extend(payload["records"])
    return archived, ok


def _load_archived_tail(
    limit: int,
    segments: list[tuple[int, int, Path]] | None = None,
) -> list[dict[str, Any]] | None:
    """Return as much of the archive tail as needed to cover ``limit``.

    Returns ``None`` if a segment needed for the suffix is unreadable, so
    callers do not guess at an overlap they cannot prove.
    """
    if limit <= 0:
        return []
    all_segments = segments if segments is not None else _list_segment_files()
    chunks: list[list[dict[str, Any]]] = []
    total = 0
    for _first, _last, archive in reversed(all_segments):
        payload, _error = _read_segment_payload(archive)
        if payload is None:
            return None
        records = payload["records"]
        chunks.append(records)
        total += len(records)
        if total >= limit:
            break
    tail: list[dict[str, Any]] = []
    for chunk in reversed(chunks):
        tail.extend(chunk)
    return tail


def _strip_archived_prefix(
    entries: list[dict[str, Any]],
    archived: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Collapse a crash-state duplicate at the archive/active boundary.

    After a crash between the archive rename and the active rewrite, the active
    file still begins with the records now sealed at the end of the archive
    trail.  Remove the longest matching prefix of ``entries`` that equals the
    suffix of ``archived``.  Exact record equality keeps real duplicate-looking
    audit records intact unless the archive/active overlap is genuine.
    """
    if not entries or not archived:
        return list(entries)
    max_overlap = min(len(entries), len(archived))
    for size in range(max_overlap, 0, -1):
        offset = len(archived) - size
        if archived[offset] != entries[0]:
            continue
        if all(archived[offset + i] == entries[i] for i in range(size)):
            return list(entries[size:])
    return list(entries)


# ---------------------------------------------------------------------------
# Active-store reading and caching
# ---------------------------------------------------------------------------


def _read_history(path: Path) -> tuple[list[dict[str, Any]], bool]:
    """Parse the active store; return ``(entries, safe_to_write_over)``.

    ``safe_to_write_over`` is ``False`` only when the file exists, could
    not be parsed, *and* could not be moved aside - publishing a fresh
    store on top of it would destroy the only copy (H1). A missing file is
    ``( [], True )``: nothing stored yet.
    """
    data, corrupt = read_json_or_quarantine(path)
    if corrupt:
        return [], not path.is_file()
    if data is None:
        return [], True
    if isinstance(data, dict) and isinstance(data.get("entries"), list):
        return [
            entry for entry in data["entries"] if isinstance(entry, dict)
        ], True
    if isinstance(data, list):
        return [entry for entry in data if isinstance(entry, dict)], True
    # Valid JSON, wrong shape - just as unreadable as a truncated file.
    logger.error("history: %s has an unexpected shape", path)
    quarantine_corrupt(path)
    return [], not path.is_file()


def _read_active_for_verify() -> list[dict[str, Any]] | None:
    """Parse the active store for verification without quarantining it."""
    if not HISTORY_PATH.is_file():
        return []
    try:
        with open(HISTORY_PATH, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        logger.error("history: cannot verify %s (%s)", HISTORY_PATH, exc)
        return None
    if isinstance(data, dict):
        entries = data.get("entries")
        if not isinstance(entries, list):
            return None
    elif isinstance(data, list):
        entries = data
    else:
        return None
    return [entry for entry in entries if isinstance(entry, dict)]


def load_history(include_archive: bool = True) -> list[dict[str, Any]]:
    """Return the stored entries, re-parsing only when the store changed.

    By default this returns the complete trail, archives oldest-to-newest
    followed by the active segment, with any crash-state overlap removed.
    ``include_archive=False`` is the fast path for the history page: it loads
    only the active ``history.json`` and never parses archived segments.

    The returned list is a fresh copy so callers may append/reorder it
    freely (e.g. before ``save_history``); the cached list itself is never
    handed out.  Entry dicts are shared, so callers must not mutate them
    in place without saving afterwards.

    While an async save is pending (U15), the pending entries are returned -
    they are newer than anything on disk.
    """
    if not include_archive:
        return load_active_history()
    global _history_cache
    pending = _pending_entries
    if pending is not None:
        return list(pending[1])
    key = _history_key(HISTORY_PATH)
    cached = _history_cache
    if cached is not None and cached[0] == key:
        return list(cached[1])
    archived, archives_ok = _load_archived_records()
    entries, writable = _read_history(HISTORY_PATH)
    if not writable:
        # H1: a failed read must never be cached.  The file key still
        # matches, so caching "empty" here would hide the damage from
        # every later call and make verify_history_integrity() pass
        # vacuously.
        _invalidate_history_cache()
        return []
    if archived:
        entries = _strip_archived_prefix(entries, archived)
    full = [*archived, *entries]
    if not archives_ok:
        # Do not cache a partial view while a damaged archive is on disk;
        # verification must keep reporting the damage.
        _history_cache = None
        _active_history_cache = None
        return full
    _history_cache = (key, full)
    return list(full)


def load_active_history() -> list[dict[str, Any]]:
    """Return only the active (non-archived) segment's entries.

    This is the history page's initial load path: it never parses archive
    files, so a long audit trail stays fast to open.
    """
    global _active_history_cache
    pending = _pending_entries
    if pending is not None:
        active = _pending_active
        if active is not None and active[0] == pending[0]:
            return list(active[1])
        return list(pending[1])
    key = _history_file_key(HISTORY_PATH)
    cached = _active_history_cache
    if cached is not None and cached[0] == key:
        return list(cached[1])
    entries, writable = _read_history(HISTORY_PATH)
    if not writable:
        _invalidate_history_cache()
        return []
    _active_history_cache = (key, entries)
    return list(entries)


# ---------------------------------------------------------------------------
# Limits and rotation
# ---------------------------------------------------------------------------


def _max_history_entries() -> int:
    from core.settings import get

    try:
        configured = int(get("max_history_entries") or _MAX_HISTORY_ENTRIES)
    except (TypeError, ValueError):
        configured = _MAX_HISTORY_ENTRIES
    return max(1, configured)


def _last_audited_digest(entries: list[dict[str, Any]]) -> str | None:
    for entry in reversed(entries):
        digest = entry.get("integrity_sha256")
        if digest:
            return str(digest)
    return None


def _chain_tail(records: list[dict[str, Any]], initial: str | None) -> str | None:
    current = initial
    for record in records:
        digest = record.get("integrity_sha256")
        if digest:
            current = str(digest)
    return current


def _head_before_records(
    records: list[dict[str, Any]], fallback: str | None
) -> str | None:
    for record in records:
        if record.get("integrity_sha256"):
            previous = record.get("integrity_prev")
            return str(previous) if previous is not None else None
    return fallback


def _existing_archive_tail(
    segments: list[tuple[int, int, Path]],
) -> str | None:
    if not segments:
        return None
    payload, _error = _read_segment_payload(segments[-1][2])
    if payload is None:
        return None
    tail = payload.get("tail_sha256")
    return str(tail) if isinstance(tail, str) else None


def _remove_segment_files() -> bool:
    removed = True
    for archive in _archive_json_files():
        try:
            archive.unlink()
        except FileNotFoundError:
            continue
        except OSError:
            logger.exception("history: could not remove segment %s", archive)
            removed = False
    return removed


def _write_segment_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise OSError(f"history segment already exists: {path}")
    # atomic_write_text writes a private temp file, fsyncs it and renames it
    # into place; the final segment name never exists half-written.
    atomic_write_text(path, json.dumps(payload, indent=2))


def _save_history_unlocked(entries: list[dict[str, Any]]) -> bool:
    """Write active history, rotating overflow into archives.

    Caller must already hold the file lock.  Returns ``False`` when the
    destination is unreadable and could not be quarantined; callers must then
    keep their in-memory state instead of reporting a successful save (H1).
    """
    if HISTORY_PATH.is_file() and not _read_history(HISTORY_PATH)[1]:
        logger.error(
            "history: refusing to overwrite unreadable %s", HISTORY_PATH
        )
        return False
    work = list(entries)
    segments = _list_segment_files()
    if segments:
        archived_tail = _load_archived_tail(len(work), segments)
        if archived_tail is None:
            logger.error(
                "history: archive contains an unreadable segment; "
                "refusing to rewrite active history"
            )
            return False
        # Re-seal an interrupted rotation before deciding whether to rotate
        # again: active may still repeat records already sealed in archives.
        work = _strip_archived_prefix(work, archived_tail)

    max_entries = _max_history_entries()
    batch = max(1, max_entries // 2)
    next_index = max(
        (last for _first, last, _path in segments), default=0
    ) + 1
    fallback_tail = _existing_archive_tail(segments)
    while len(work) > max_entries:
        chunk = work[:batch]
        if not chunk:
            break
        first_index = next_index
        last_index = first_index + len(chunk) - 1
        segment_id = f"segment-{first_index:06d}-{last_index:06d}"
        head = _head_before_records(chunk, fallback_tail)
        tail = _chain_tail(chunk, head)
        payload = {
            "schema_version": SEGMENT_SCHEMA_VERSION,
            "segment_id": segment_id,
            "first_timestamp": chunk[0].get("timestamp"),
            "last_timestamp": chunk[-1].get("timestamp"),
            "count": len(chunk),
            "head_sha256": head,
            "tail_sha256": tail,
            "records": chunk,
        }
        _write_segment_atomic(
            _archive_dir() / f"{segment_id}.json", payload
        )
        work = work[batch:]
        next_index = last_index + 1
        fallback_tail = tail

    active_payload = {
        "schema_version": SCHEMA_VERSION,
        "updated": datetime.now().astimezone().isoformat(timespec="seconds"),
        "entries": work,
    }
    # H2: a fixed .tmp name is shared with every other Flint process, so
    # two writers could publish a torn document. atomic_write_text gives
    # each writer its own temporary file.
    atomic_write_text(HISTORY_PATH, json.dumps(active_payload, indent=2))
    # The files on disk changed: drop the read caches so the next
    # ``load_history`` reflects what was just written.
    _invalidate_history_cache()
    return True


def _save_history_replacement_unlocked(entries: list[dict[str, Any]]) -> bool:
    """Replace the complete trail (clear/import), removing old archives."""
    if HISTORY_PATH.is_file() and not _read_history(HISTORY_PATH)[1]:
        logger.error(
            "history: refusing to overwrite unreadable %s", HISTORY_PATH
        )
        return False
    if not _remove_segment_files():
        logger.error("history: could not clear archived segments")
        return False
    return _save_history_unlocked(entries)


def save_history(entries: list[dict[str, Any]]) -> None:
    """Persist history entries atomically, protected by a file lock.

    This replaces the entire trail (active file and archives).  With
    ``writeback`` enabled (GUI, U15) the entries become visible to readers
    immediately and the fsync runs on the background worker.
    """
    snapshot = list(entries)
    if writeback.enabled():
        seq = _set_pending(snapshot, snapshot)
        writeback.submit(
            lambda: _persist_entries(snapshot, seq, replace=True)
        )
        return
    _persist_entries(snapshot, replace=True)


def _persist_entries(
    entries: list[dict[str, Any]],
    seq: int | None = None,
    *,
    replace: bool = False,
) -> None:
    """Write ``entries`` under the file lock; clear pending on success.

    When ``seq`` is given the caller was async: the pending list is only
    dropped once the entries are actually on disk, so a failed write
    keeps serving the in-memory state to readers.
    """
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        with _STORE_LOCK, file_lock(_HISTORY_LOCK_PATH):
            if replace:
                saved = _save_history_replacement_unlocked(entries)
            else:
                saved = _save_history_unlocked(entries)
        if seq is not None and saved:
            # H1: only drop the overlay once the bytes really landed. A
            # refused save (unreadable destination) leaves readers on the
            # in-memory state instead of silently reverting them to disk.
            _clear_pending(seq)
    except OSError:
        # A history write must never crash a flash flow or block close:
        # log and continue with the in-memory entry.
        logger.exception("failed to persist history")


def append_history(entry: dict[str, Any]) -> None:
    """Append a single entry to history, protected by a file lock."""
    if writeback.enabled():
        # U15: merge on this thread (cheap - no fsync), durable write
        # off-thread.  The worker re-reads the file so a concurrent CLI
        # save is never overwritten by a stale list.
        full = load_history()
        full.append(entry)
        active = load_active_history()
        active.append(entry)
        seq = _set_pending(full, active)
        writeback.submit(lambda: _append_on_worker(entry, seq))
        return
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        with _STORE_LOCK, file_lock(_HISTORY_LOCK_PATH):
            entries, writable = _read_history(HISTORY_PATH)
            if not writable:
                logger.error(
                    "history: append skipped, %s is unreadable", HISTORY_PATH
                )
                return
            entries.append(entry)
            _save_history_unlocked(entries)
    except OSError:
        logger.exception("failed to append history")


def _append_on_worker(entry: dict[str, Any], seq: int) -> None:
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        with _STORE_LOCK, file_lock(_HISTORY_LOCK_PATH):
            # Bypass the pending overlay: disk is the merge base here.
            entries, writable = _read_history(HISTORY_PATH)
            if not writable:
                logger.error(
                    "history: append skipped, %s is unreadable", HISTORY_PATH
                )
                return
            entries.append(entry)
            saved = _save_history_unlocked(entries)
        if saved:
            _clear_pending(seq)
    except OSError:
        logger.exception("failed to append history")


# ---------------------------------------------------------------------------
# Hash chain
# ---------------------------------------------------------------------------


def _integrity_payload(entry: dict[str, Any]) -> str:
    payload = {
        key: value
        for key, value in entry.items()
        if key not in {"integrity_prev", "integrity_sha256"}
    }
    return json.dumps(
        payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True
    )


def history_entry_digest(entry: dict[str, Any]) -> str:
    """Return the deterministic digest used for an audited history entry."""
    return hashlib.sha256(_integrity_payload(entry).encode("utf-8")).hexdigest()


def _make_record_with_previous(
    entry: dict[str, Any], previous: str | None
) -> dict[str, Any]:
    record = dict(entry)
    if previous is not None:
        record["integrity_prev"] = previous
    record["integrity_sha256"] = history_entry_digest(record)
    return record


def _make_record(
    entry: dict[str, Any], entries: list[dict[str, Any]]
) -> dict[str, Any]:
    """Hash-chained copy of ``entry`` given the current ``entries`` tail."""
    previous = _last_audited_digest(entries)
    return _make_record_with_previous(entry, previous)


def append_audited_history(entry: dict[str, Any]) -> dict[str, Any]:
    """Append a hash-chained operation record and return the stored record."""
    if writeback.enabled():
        # U15: chain and expose the record here (callers get it back
        # immediately), fsync off-thread.  The chain is computed against
        # the overlay view; a concurrent cross-process append inside the
        # few-millisecond window would need two writers at once (CLI +
        # GUI flashing together) - accepted, and noted for the register.
        full = load_history()
        record = _make_record(entry, full)
        active = load_active_history()
        active.append(record)
        seq = _set_pending([*full, record], active)
        writeback.submit(lambda: _append_record_on_worker(record, seq))
        return record
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        with _STORE_LOCK, file_lock(_HISTORY_LOCK_PATH):
            entries, writable = _read_history(HISTORY_PATH)
            if not writable:
                logger.error(
                    "history: audited append skipped, %s is unreadable",
                    HISTORY_PATH,
                )
                return entry
            previous = _last_audited_digest(entries)
            if previous is None:
                previous = _existing_archive_tail(_list_segment_files())
            record = _make_record_with_previous(entry, previous)
            entries.append(record)
            if not _save_history_unlocked(entries):
                return entry
            return record
    except OSError:
        logger.exception("failed to append audited history")
        return entry


def _append_record_on_worker(record: dict[str, Any], seq: int) -> None:
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        with _STORE_LOCK, file_lock(_HISTORY_LOCK_PATH):
            entries, writable = _read_history(HISTORY_PATH)
            if not writable:
                logger.error(
                    "history: append skipped, %s is unreadable", HISTORY_PATH
                )
                return
            entries.append(record)
            saved = _save_history_unlocked(entries)
        if saved:
            _clear_pending(seq)
    except OSError:
        logger.exception("failed to append audited history")


def verify_history_integrity(
    include_archive: bool = True,
) -> tuple[bool, str | None, int | None]:
    """Verify the audited hash chain across archives and the active file.

    Returns ``(valid, segment, record_index)``.  On success this is
    ``(True, None, None)``.  On failure ``segment`` is the archive segment id
    (``"segment-000001-000050"``) or ``"active"`` and ``record_index`` is the
    failing record's index within that segment.  Structural problems in an
    archive (corrupt JSON, missing metadata, bad range) report index ``0``.

    Segments are walked oldest-to-newest enforcing ``integrity_prev`` against
    the previous segment's ``tail_sha256``; the active file continues from the
    final archive tail.  A crash-state duplicate prefix in the active file is
    collapsed before the active records are checked, matching the loader.
    """
    active_entries = _read_active_for_verify()
    if active_entries is None:
        return False, "active", 0
    previous: str | None = None
    archived_records: list[dict[str, Any]] = []
    segments = _list_segment_files() if include_archive else []
    if include_archive:
        malformed = _malformed_segment_files()
        if malformed:
            return False, malformed[0].stem, 0
        expected_index = 1
        for first_index, last_index, archive in segments:
            segment_id = archive.stem
            if first_index != expected_index:
                logger.error(
                    "history: segment %s starts at %d, expected %d",
                    segment_id,
                    first_index,
                    expected_index,
                )
                return False, segment_id, 0
            ok, index, records, tail = _verify_segment_payload(
                archive, first_index, last_index, previous
            )
            if not ok or records is None:
                return False, segment_id, index
            archived_records.extend(records)
            previous = tail
            expected_index = last_index + 1
        if archived_records:
            active_entries = _strip_archived_prefix(
                active_entries, archived_records
            )
    else:
        # Without archives the active file stands alone; seed the chain from
        # its own first declared prev so its internal links are still checked.
        first_audited = next(
            (
                entry
                for entry in active_entries
                if entry.get("integrity_sha256")
            ),
            None,
        )
        if first_audited is not None:
            declared = first_audited.get("integrity_prev")
            previous = str(declared) if declared is not None else None
    for index, entry in enumerate(active_entries):
        digest = entry.get("integrity_sha256")
        if not digest:
            continue
        if entry.get("integrity_prev") != previous:
            return False, "active", index
        if digest != history_entry_digest(entry):
            return False, "active", index
        previous = str(digest)
    return True, None, None


# ---------------------------------------------------------------------------
# Clear / export / import
# ---------------------------------------------------------------------------


def clear_history() -> None:
    save_history([])


def export_history(target_path: str | Path) -> bool:
    """Export the complete trail (archives + active) as one schema-2 file."""
    writeback.flush(5.0)  # land pending async saves first (U15)
    try:
        if not HISTORY_PATH.is_file() and not _list_segment_files():
            return False
        entries = load_history()
        target = Path(target_path)
        if not target.parent.exists():
            return False
        payload = {
            "schema_version": SCHEMA_VERSION,
            "updated": datetime.now().astimezone().isoformat(
                timespec="seconds"
            ),
            "entries": entries,
        }
        atomic_write_text(target, json.dumps(payload, indent=2))
        return True
    except OSError:
        return False


def export_history_csv(target_path: str | Path) -> bool:
    """Export flash history as a CSV file."""
    import csv

    try:
        entries = load_history()
        if not entries:
            return False
        # C2: entries are not uniform - an audited record carries
        # integrity_prev/integrity_sha256 that a plain flash record does
        # not, and a wipe has no iso. DictWriter raises ValueError on any
        # field outside fieldnames, so take the union (as the Markdown
        # export already does) instead of only the first record's keys.
        fieldnames = list(dict.fromkeys(key for e in entries for key in e))
        with open(target_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(
                f, fieldnames=fieldnames, extrasaction="ignore"
            )
            writer.writeheader()
            writer.writerows(entries)
        return True
    except (OSError, csv.Error, ValueError):
        return False


def export_history_markdown(target_path: str | Path) -> bool:
    """Export operation history as a readable Markdown audit table."""
    try:
        entries = load_history()
        keys = sorted({key for entry in entries for key in entry})
        if not keys:
            return False

        def cell(value: Any) -> str:
            return (
                str(value if value is not None else "")
                .replace("|", "\\|")
                .replace("\n", " ")
            )

        lines = [
            "# Flint Operation History",
            "",
            "| " + " | ".join(keys) + " |",
        ]
        lines.append("| " + " | ".join("---" for _ in keys) + " |")
        for entry in entries:
            lines.append(
                "| "
                + " | ".join(cell(entry.get(key)) for key in keys)
                + " |"
            )
        Path(target_path).write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )
        return True
    except OSError:
        return False


def import_history(source_path: str | Path) -> tuple[bool, int]:
    writeback.flush(5.0)  # land pending async saves first (U15)
    try:
        with open(source_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            entries = data.get("entries")
            if not isinstance(entries, list):
                return False, 0
        elif isinstance(data, list):
            entries = data
        else:
            return False, 0
        # Guard against hand-edited imports: non-dict entries would crash
        # rendering, so drop them rather than import the whole file.
        entries = [e for e in entries if isinstance(e, dict)]
        # Back up existing history before replacing.
        if HISTORY_PATH.is_file():
            backup = HISTORY_PATH.with_suffix(".json.import-backup")
            try:
                shutil.copy2(HISTORY_PATH, backup)
            except OSError:
                pass
        save_history(entries)
        return True, len(entries)
    except (OSError, UnicodeDecodeError, ValueError):
        # UnicodeDecodeError/JSONDecodeError are both ValueErrors; without
        # them a source file in the wrong encoding escaped as an unhandled
        # traceback instead of reporting a failed import (H4).
        return False, 0


def flash_report(
    iso_name: str,
    drive_model: str,
    duration_seconds: float,
    verified: bool,
    success: bool,
    iso_sha256: str | None = None,
    written_sha256: str | None = None,
    drive_serial: str | None = None,
    bootable: str | None = None,
    boot_status: str | None = None,
    avg_mbps: float | None = None,
    wipe_verified: str | None = None,
    *,
    operation: str = "flash",
    drive_path: str | None = None,
    iso_path: str | None = None,
) -> dict[str, Any]:
    """Build a history record.

    ``operation`` lets the caller label the record (``"flash"``, ``"wipe"``,
    ``"backup"``...) instead of post-assigning ``report["operation"]`` after
    the dict is built. ``drive_path`` records the physical device path so
    a stick that reports no serial can still be recognised later
    (see ``core.fleet.was_recently_flashed``). ``iso_path`` stores the full
    source path so same-named images from different directories do not
    collide in fleet skip history.
    """
    return {
        "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
        "operation": operation,
        "iso": iso_name,
        "iso_path": iso_path,
        "drive": drive_model,
        "drive_serial": drive_serial,
        "physical_path": drive_path,
        "duration": round(duration_seconds, 1),
        "avg_mbps": round(avg_mbps, 1) if avg_mbps is not None else None,
        "verified": bool(verified),
        "success": bool(success),
        "bootable": bootable,
        "boot_status": boot_status,
        "iso_sha256": iso_sha256,
        "written_sha256": written_sha256,
        "wipe_verified": wipe_verified,
    }
