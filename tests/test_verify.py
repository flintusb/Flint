"""Verification tests: streaming SHA-256, byte-compare mismatch detection
with offsets, bad-sector detection with read retries, cancellation, and the
post-write verification UI options.

All device tests use plain temporary files (CreateFile/ReadFile work on
files too), so no real hardware is needed.
"""

import hashlib
import random

import pytest

from core import verify


def _blob(size: int, seed: int = 0) -> bytes:
    data = bytearray(size)
    for i in range(0, size, 64):
        data[i : i + 64] = bytes((seed + i // 64) % 256 for _ in range(64))
    return bytes(data)


def _write_pair(tmp_path, size, seed=0):
    """Create (iso_path, device_path) where the device matches the ISO."""
    payload = _blob(size, seed)
    iso = tmp_path / "iso.bin"
    iso.write_bytes(payload)
    device = tmp_path / "device.bin"
    device.write_bytes(payload)
    return iso, device, payload


# ------------------------------------------------------------- sha-256 ------


def test_compute_sha256_matches_hashlib(tmp_path):
    iso, _, payload = _write_pair(tmp_path, 1_000_000, seed=1)
    ok, digest = verify.compute_sha256(str(iso), chunk_size=64 * 1024)
    assert ok
    assert digest == hashlib.sha256(payload).hexdigest()


def test_compute_sha256_missing_file():
    ok, message = verify.compute_sha256(r"C:\flint_no_such_file.bin")
    assert not ok
    assert "could not open" in message


def test_compute_sha256_progress(tmp_path):
    iso, _, payload = _write_pair(tmp_path, 300_000, seed=2)
    calls: list[tuple[int, int]] = []
    ok, _ = verify.compute_sha256(
        str(iso),
        chunk_size=64 * 1024,
        progress=lambda d, t: calls.append((d, t)),
    )
    assert ok
    assert calls[-1] == (len(payload), len(payload))
    assert [d for d, _ in calls] == sorted(d for d, _ in calls)


# ------------------------------------------------------- verify_device ------


def test_verify_identical_device(tmp_path):
    iso, device, payload = _write_pair(tmp_path, 2_000_000, seed=3)
    result = verify.verify_device(
        str(device), source_iso=str(iso), chunk_size=64 * 1024
    )
    assert result["ok"] is True
    assert result["mismatches"] == []
    assert result["bad_sectors"] == []
    assert result["digest"] == hashlib.sha256(payload).hexdigest()
    assert result["speed_mbps"] > 0
    assert result["error"] == ""


def test_verify_detects_single_corruption_at_known_offset(tmp_path):
    iso, device, payload = _write_pair(tmp_path, 1_000_000, seed=4)
    corrupted = bytearray(payload)
    corrupted[500_000] ^= 0xFF
    device.write_bytes(corrupted)

    result = verify.verify_device(
        str(device), source_iso=str(iso), chunk_size=128 * 1024
    )

    assert result["ok"] is False
    assert len(result["mismatches"]) == 1
    offset, length, sample_offset, expected, actual = result["mismatches"][0]
    assert offset <= 500_000 < offset + length
    # The snapshot window starts at the first differing byte.
    assert offset + sample_offset == 500_000
    assert expected != actual
    assert expected == payload[
        offset + sample_offset : offset + sample_offset + len(expected)
    ]
    assert actual == bytes(corrupted)[
        offset + sample_offset : offset + sample_offset + len(actual)
    ]


def test_verify_detects_multiple_corruptions(tmp_path):
    iso, device, payload = _write_pair(tmp_path, 1_000_000, seed=5)
    corrupted = bytearray(payload)
    for pos in (10_000, 400_000, 900_000):
        corrupted[pos] ^= 0x55
    device.write_bytes(corrupted)

    result = verify.verify_device(
        str(device), source_iso=str(iso), chunk_size=64 * 1024
    )

    assert result["ok"] is False
    assert len(result["mismatches"]) == 3
    offsets = [m[0] for m in result["mismatches"]]
    assert offsets == sorted(set(offsets))
    for offset, length, sample_offset, expected, actual in result[
        "mismatches"
    ]:
        assert expected != actual
        assert expected == payload[
            offset
            + sample_offset : offset + sample_offset + len(expected)
        ]


def test_verify_device_smaller_than_iso(tmp_path):
    iso, _, _ = _write_pair(tmp_path, 500_000, seed=6)
    device = tmp_path / "small.bin"
    device.write_bytes(_blob(100_000, seed=7))

    result = verify.verify_device(str(device), source_iso=str(iso))

    assert result["ok"] is False
    assert "smaller" in result["error"]


def test_verify_expected_digest(tmp_path):
    _, device, payload = _write_pair(tmp_path, 200_000, seed=8)
    good = hashlib.sha256(payload).hexdigest()
    result = verify.verify_device(
        str(device), expected_sha256=good, chunk_size=64 * 1024
    )
    assert result["ok"] is True
    wrong = hashlib.sha256(b"nope").hexdigest()
    result = verify.verify_device(
        str(device), expected_sha256=wrong, chunk_size=64 * 1024
    )
    assert result["ok"] is False
    assert result["mismatches"] == []


def test_verify_progress_reports_total(tmp_path):
    iso, device, payload = _write_pair(tmp_path, 250_000, seed=9)
    calls: list[tuple[int, int]] = []
    verify.verify_device(
        str(device),
        source_iso=str(iso),
        chunk_size=64 * 1024,
        progress=lambda d, t: calls.append((d, t)),
    )
    assert calls[-1] == (len(payload), len(payload))
    assert all(t == len(payload) for _, t in calls)


# ------------------------------------------------- bad sectors & retries ----

def _patch_readfile(monkeypatch, fake):
    """Replace kernel32.ReadFile (retry loop runs inside read_bytes_retry)."""
    import ctypes
    kernel32 = ctypes.windll.kernel32
    real_read = kernel32.ReadFile

    def flaky_read(handle, buffer, count, byref_read, overlapped):
        if fake(byref_read):
            return 0  # simulated failure
        return real_read(handle, buffer, count, byref_read, overlapped)

    monkeypatch.setattr(kernel32, "ReadFile", flaky_read)
    return real_read


def test_verify_recovers_after_retries(tmp_path, monkeypatch):
    iso, device, payload = _write_pair(tmp_path, 300_000, seed=10)
    calls = {"n": 0}

    def fail_first_two(byref_read):
        calls["n"] += 1
        return calls["n"] <= 2

    _patch_readfile(monkeypatch, fail_first_two)
    result = verify.verify_device(
        str(device),
        source_iso=str(iso),
        chunk_size=64 * 1024,
        retries=3,
    )

    assert result["ok"] is True
    assert result["bad_sectors"] == []
    assert result["digest"] == hashlib.sha256(payload).hexdigest()
    # two failed attempts + one successful retry on the first chunk, then
    # one call per remaining chunk
    chunks = (len(payload) + 64 * 1024 - 1) // (64 * 1024)
    assert calls["n"] == 2 + chunks


def test_verify_reports_persistent_bad_sector(tmp_path, monkeypatch):
    iso, device, _ = _write_pair(tmp_path, 300_000, seed=11)
    calls = {"n": 0}

    def fail_second_chunk(byref_read):
        """Chunk 2 (calls 2-5 with retries=3) can never be read."""
        calls["n"] += 1
        return 2 <= calls["n"] <= 5

    _patch_readfile(monkeypatch, fail_second_chunk)
    result = verify.verify_device(
        str(device),
        source_iso=str(iso),
        chunk_size=64 * 1024,
        retries=3,
    )

    assert result["ok"] is False
    assert result["bad_sectors"] == [64 * 1024]
    assert result["mismatches"] == []


def test_verify_skips_bad_chunk_and_keeps_comparing_the_tail(tmp_path, monkeypatch):
    """M5 regression: when a chunk can never be read, both the device and
    the source file must advance past it so the tail is still read, hashed
    and compared. The old code left the device stuck at the bad chunk,
    re-reading it as if it were the tail (desync).

    The payload is deliberately non-periodic: the old periodic test blob
    (a repeated 64-byte pattern) hid this because every 64 KiB chunk
    happened to look identical.
    """
    rng = random.Random(42)
    payload = rng.randbytes(300_000)
    iso = tmp_path / "iso.bin"
    iso.write_bytes(payload)
    device = tmp_path / "device.bin"
    device.write_bytes(payload)
    calls = {"n": 0}

    def fail_second_chunk(byref_read):
        calls["n"] += 1
        return 2 <= calls["n"] <= 5

    _patch_readfile(monkeypatch, fail_second_chunk)
    progress: list[tuple[int, int]] = []
    result = verify.verify_device(
        str(device),
        source_iso=str(iso),
        chunk_size=64 * 1024,
        retries=3,
        progress=lambda d, t: progress.append((d, t)),
    )

    # Exactly one bad sector: chunk 2 was skipped, everything after it was
    # still read from the right offset.
    assert result["bad_sectors"] == [64 * 1024]
    assert result["mismatches"] == []
    # The scan ran to the very end of the image (tail was not dropped).
    assert progress[-1] == (300_000, 300_000)
    # The digest covers the real bytes read back plus zero-padded bad
    # sectors, so the hash is complete even when some chunks are unreadable.
    expected_digest = hashlib.sha256(
        payload[:64 * 1024] + b"\x00" * 64 * 1024 + payload[128 * 1024:]
    )
    assert result["digest"] == expected_digest.hexdigest()


def test_verify_worker_run_never_dies_silently(qapp, monkeypatch):
    """H1 regression: an unexpected exception inside VerifyWorker.run must
    be reported through done() so the UI never stays locked."""
    results: list[tuple[bool, str]] = []

    def boom(drive_path, size, expected_sha256, progress=None, is_cancelled=None):
        raise RuntimeError("simulated verify crash")

    monkeypatch.setattr(verify, "hash_drive", boom)
    worker = verify.VerifyWorker(r"\\.\PHYSICALDRIVE9", "digest", 1000)
    worker.done.connect(lambda ok, msg: results.append((ok, msg)))

    worker.run()

    assert results == [(False, "simulated verify crash")]


def test_verify_zero_retries_means_single_attempt(tmp_path, monkeypatch):
    iso, device, _ = _write_pair(tmp_path, 100_000, seed=12)
    calls = {"n": 0}

    def always_fail(byref_read):
        calls["n"] += 1
        return True

    _patch_readfile(monkeypatch, always_fail)
    result = verify.verify_device(
        str(device),
        source_iso=str(iso),
        chunk_size=64 * 1024,
        retries=0,
    )

    assert result["ok"] is False
    assert result["bad_sectors"] != []
    assert calls["n"] == len(result["bad_sectors"])


def test_verify_cancel(tmp_path, monkeypatch):
    _, device, _ = _write_pair(tmp_path, 300_000, seed=13)
    calls = {"n": 0}
    real = verify.read_bytes_retry

    def counting(handle, count, retries=3, is_cancelled=None):
        calls["n"] += 1
        return real(handle, count, retries=retries, is_cancelled=is_cancelled)

    monkeypatch.setattr(verify, "read_bytes_retry", counting)
    result = verify.verify_device(
        str(device),
        chunk_size=64 * 1024,
        is_cancelled=lambda: calls["n"] > 1,
    )

    assert result["ok"] is False
    assert result["error"] == "cancelled"


def test_scan_bad_sectors_clean_device(tmp_path):
    _, device, _ = _write_pair(tmp_path, 150_000, seed=14)
    result = verify.scan_bad_sectors(str(device), chunk_size=64 * 1024)
    assert result["ok"] is True
    assert result["bad_sectors"] == []
    assert result["speed_mbps"] > 0


def test_scan_bad_sectors_reports_failures(tmp_path, monkeypatch):
    _, device, _ = _write_pair(tmp_path, 150_000, seed=15)

    def always_fail(handle, count, retries=3, is_cancelled=None):
        return None

    monkeypatch.setattr(verify, "read_bytes_retry", always_fail)
    result = verify.scan_bad_sectors(str(device), chunk_size=64 * 1024)
    assert result["ok"] is False
    assert result["bad_sectors"] != []


# ---------------------------------------------------------------- UI --------


@pytest.fixture(scope="module")
def qapp():
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    return app


@pytest.fixture(autouse=True)
def _isolated_settings(tmp_path):
    import core.settings as s

    original = s.SETTINGS_PATH
    s.SETTINGS_PATH = tmp_path / "s.json"
    s._CACHE = None
    yield
    s._CACHE = None
    s.SETTINGS_PATH = original


def _make_window(qapp, tmp_path):
    import core.settings as s

    s.set_many(onboarding_seen=True, expert_mode=False, theme="dark")
    from ui.window import MainWindow

    w = MainWindow()
    if w._poller.receivers(w._poller.drives_ready):
        w._poller.drives_ready.disconnect()
    w._poller.requestInterruption()
    return w


def test_verify_options_gated_by_verify_toggle(qapp, tmp_path):
    import core.settings as s

    w = _make_window(qapp, tmp_path)
    try:
        w._verify_toggle.setChecked(False)
        assert not w._verify_sha_toggle.isEnabled()
        assert not w._bad_block_toggle.isEnabled()
        w._verify_toggle.setChecked(True)
        assert w._verify_sha_toggle.isEnabled()
        assert w._bad_block_toggle.isEnabled()
        assert not w._bad_retries_input.isEnabled()
        w._bad_block_toggle.setChecked(True)
        assert w._bad_retries_input.isEnabled()
        w._bad_block_toggle.setChecked(False)
        assert not w._bad_retries_input.isEnabled()
        assert s.get("verify_sha256") is True
        assert s.get("bad_block_scan") is False
    finally:
        w._shutdown()


def test_verify_options_persist_and_parse_retries(qapp, tmp_path):
    import core.settings as s

    w = _make_window(qapp, tmp_path)
    try:
        w._verify_toggle.setChecked(True)
        w._verify_sha_toggle.setChecked(False)
        w._bad_block_toggle.setChecked(True)
        w._bad_retries_input.setText("7")
        w._on_verify_options_changed()
        assert s.get("verify_sha256") is False
        assert s.get("bad_block_scan") is True
        assert s.get("bad_block_retries") == 7
        w._bad_retries_input.setText("99")
        assert w._bad_block_retries_value() == 10
        w._bad_retries_input.setText("banana")
        assert w._bad_block_retries_value() == 3
    finally:
        w._shutdown()


def test_verify_options_defaults_off_when_verify_unchecked(qapp, tmp_path):
    import core.settings as s

    s.set_many(verify_after_write=False)
    w = _make_window(qapp, tmp_path)
    try:
        assert not w._verify_toggle.isChecked()
        assert w._verify_sha_toggle.isChecked()  # default compare mode
    finally:
        w._shutdown()


def test_whole_drive_scan_clean(tmp_path):
    _, device, _ = _write_pair(tmp_path, 200_000, seed=50)
    result = verify.whole_drive_scan(str(device), chunk_size=64 * 1024)
    assert result["ok"] is True
    assert result["bad_sectors"] == []
    assert result["drive_size"] > 0
    assert result["digest"] != ""


def test_whole_drive_scan_reports_bad_sectors(tmp_path, monkeypatch):
    _, device, _ = _write_pair(tmp_path, 200_000, seed=51)

    def always_fail(handle, count, retries=3, is_cancelled=None):
        return None

    monkeypatch.setattr(verify, "read_bytes_retry", always_fail)
    result = verify.whole_drive_scan(str(device), chunk_size=64 * 1024)
    assert result["ok"] is False
    assert len(result["bad_sectors"]) > 0
    assert all("offset" in s and "length" in s for s in result["bad_sectors"])


def test_whole_drive_scan_clamps_bad_tail_to_remaining_capacity(monkeypatch):
    monkeypatch.setattr(
        verify,
        "verify_device",
        lambda *args, **kwargs: {
            "ok": False,
            "bad_sectors": [12_288],
            "digest": "",
            "speed_mbps": 0.0,
            "drive_size": 20_480,
            "error": "",
        },
    )

    result = verify.whole_drive_scan("unused", chunk_size=12_288)

    assert result["bad_sectors"] == [{"offset": 12_288, "length": 8_192}]
    assert verify.drive_health_summary(result).startswith("60.0000% healthy")


def test_verify_device_scan_full_drive(tmp_path):
    _, device, payload = _write_pair(tmp_path, 300_000, seed=52)
    result = verify.verify_device(
        str(device),
        chunk_size=64 * 1024,
        scan_full_drive=True,
    )
    assert result["ok"] is True
    assert result["drive_size"] > 0
    assert result["digest"] == hashlib.sha256(payload).hexdigest()


def test_drive_health_summary_handles_both_bad_sector_shapes():
    """verify_device reports raw offsets, whole_drive_scan dicts; both must
    produce a percentage in [0, 100] (a raw-offset list used to yield a
    negative "healthy" figure)."""
    assert verify.drive_health_summary(
        {"drive_size": 1_000_000, "bad_sectors": []}
    ) == "100% healthy"

    as_dicts = verify.drive_health_summary(
        {
            "drive_size": 1_000_000,
            "bad_sectors": [{"offset": 0, "length": 4096}],
        }
    )
    assert as_dicts.startswith("99.5904% healthy")

    as_offsets = verify.drive_health_summary(
        {"drive_size": 1_000_000, "bad_sectors": [0, 4096]}
    )
    assert as_offsets.startswith("99.1808% healthy")

    # More unreadable bytes than the drive holds must not go negative.
    overshoot = verify.drive_health_summary(
        {"drive_size": 100, "bad_sectors": [0, 4096]}
    )
    assert overshoot.startswith("0.0000% healthy")

    # A dict without a length still describes one bad sector.
    assert verify.drive_health_summary(
        {"drive_size": 1_000_000, "bad_sectors": [{"offset": 0}]}
    ).startswith("99.5904% healthy")


def test_verify_device_scan_full_drive_with_source(tmp_path):
    payload = _blob(300_000, seed=53)
    iso = tmp_path / "iso.bin"
    iso.write_bytes(payload[:200_000])
    device = tmp_path / "device.bin"
    device.write_bytes(payload)
    result = verify.verify_device(
        str(device),
        source_iso=str(iso),
        chunk_size=64 * 1024,
        scan_full_drive=True,
    )
    assert result["ok"] is True
    assert result["drive_size"] == len(payload)
    assert result["digest"] == hashlib.sha256(payload).hexdigest()


# --- sector padding of the final read (real hardware: error 87) -----------


def _strict_device_read(monkeypatch):
    """read_bytes_retry that rejects non-sector-aligned lengths, like a raw
    device (observed on USB hardware: a 123-byte tail read fails with 87)."""
    requested: list[int] = []
    real_read = verify.read_bytes_retry

    def strict_read(handle, count, retries=3, is_cancelled=None):
        requested.append(count)
        if count % 4096:
            raise OSError("read failed: 87")
        return real_read(
            handle, count, retries=retries, is_cancelled=is_cancelled
        )

    monkeypatch.setattr(verify, "read_bytes_retry", strict_read)
    return requested


def test_verify_device_pads_the_final_partial_read(tmp_path, monkeypatch):
    """A non-sector-aligned image must still verify: the final read is padded
    and trimmed instead of failing as one unreadable sector."""
    payload = random.randbytes(64 * 1024 + 123)
    image = tmp_path / "image.iso"
    image.write_bytes(payload)
    device = tmp_path / "device.bin"
    device.write_bytes(payload + b"\x00" * 8192)
    requested = _strict_device_read(monkeypatch)

    result = verify.verify_device(
        str(device), source_iso=str(image), chunk_size=8 * 1024 * 1024
    )

    assert result["ok"] is True
    assert result["bad_sectors"] == []
    assert result["mismatches"] == []
    assert result["digest"] == hashlib.sha256(payload).hexdigest()
    assert requested and all(count % 4096 == 0 for count in requested)


def test_hash_drive_pads_the_final_partial_read(tmp_path, monkeypatch):
    payload = random.randbytes(32 * 1024 + 7)
    drive = tmp_path / "drive.bin"
    drive.write_bytes(payload + b"\x00" * 8192)
    requested = _strict_device_read(monkeypatch)

    ok, digest = verify.hash_drive(str(drive), len(payload))

    assert ok is True
    assert digest == hashlib.sha256(payload).hexdigest()
    assert requested and all(count % 4096 == 0 for count in requested)
