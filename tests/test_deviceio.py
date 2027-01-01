"""Short-write retry behaviour of core.deviceio.write_bytes_retry.

The old implementation resent the whole buffer after a short write, which
duplicated the bytes that had already landed because the file pointer had
advanced.  These tests model that cursor: every accepted byte moves it.
"""

import ctypes

import pytest

from core import deviceio


class _FakeKernel:
    """WriteFile that models an advancing file-pointer cursor."""

    def __init__(
        self,
        capacity: int = 1 << 20,
        transient_failures: int = 0,
        transient_error: int = 1117,
    ):
        self.target = bytearray()
        self.cursor = 0
        self.capacity = capacity  # most bytes accepted per call
        self.calls: list[int] = []  # requested size per call
        self.buffer_alignments: list[int] = []  # buffer address mod 4096
        self.error = 0
        self.transient_left = transient_failures
        self.transient_error = transient_error

    def WriteFile(self, handle, buf, size, written_ptr, overlapped):
        self.calls.append(size)
        address = (
            buf.value
            if isinstance(buf, ctypes.c_void_p)
            else ctypes.addressof(buf)
        )
        self.buffer_alignments.append(address % 4096)
        if self.transient_left > 0:
            self.transient_left -= 1
            self.error = self.transient_error
            return 0
        self.error = 0
        data = ctypes.string_at(address, size)
        accepted = min(size, self.capacity)
        if len(self.target) < self.cursor + accepted:
            self.target.extend(b"\x00" * (self.cursor + accepted - len(self.target)))
        self.target[self.cursor : self.cursor + accepted] = data[:accepted]
        self.cursor += accepted
        written_ptr._obj.value = accepted
        return 1

    def GetLastError(self):
        return self.error


def _write(monkeypatch, fake, payload: bytes, **kwargs) -> None:
    monkeypatch.setattr(deviceio, "kernel32", lambda: fake)
    monkeypatch.setattr(deviceio.time, "sleep", lambda _s: None)
    deviceio.write_bytes_retry(ctypes.c_void_p(1), payload, **kwargs)


def test_short_write_resumes_at_unwritten_byte(monkeypatch):
    fake = _FakeKernel(capacity=4)  # every call lands at most 4 bytes
    payload = bytes(range(16))

    _write(monkeypatch, fake, payload, max_retries=10)

    assert bytes(fake.target) == payload, "prefix duplicated or tail lost"
    assert fake.cursor == len(payload)
    assert fake.calls == [16, 12, 8, 4], "each retry must resume at the offset"


def test_transient_error_retries_full_buffer_without_loss(monkeypatch):
    fake = _FakeKernel(transient_failures=2)
    payload = b"flint-payload"

    _write(monkeypatch, fake, payload, max_retries=5)

    assert bytes(fake.target) == payload
    assert fake.calls == [13, 13, 13]


def test_invalid_function_is_retried_as_transient(monkeypatch):
    """ERROR_INVALID_FUNCTION (1) can surface once while the USB stack
    settles after a volume dismount; a retry must recover the write."""
    fake = _FakeKernel(transient_failures=1, transient_error=1)
    payload = b"after-dismount"

    _write(monkeypatch, fake, payload, max_retries=3)

    assert bytes(fake.target) == payload
    assert fake.calls == [len(payload), len(payload)]


def test_short_write_gives_up_with_oserror(monkeypatch):
    fake = _FakeKernel(capacity=0)  # device accepts nothing

    try:
        _write(monkeypatch, fake, b"0123456789", max_retries=2)
    except OSError as exc:
        assert "short write" in str(exc)
    else:
        raise AssertionError("expected OSError after exhausting retries")


class _SeekKernel:
    def __init__(self, results):
        self.results = list(results)
        self.calls = 0
        self.sleep_calls = []

    def SetFilePointerEx(self, handle, offset, position, method):
        self.calls += 1
        return self.results.pop(0)


def test_seek_retry_succeeds_on_first_try(monkeypatch):
    fake = _SeekKernel([True])
    monkeypatch.setattr(deviceio, "kernel32", lambda: fake)
    sleep_calls = []
    monkeypatch.setattr(deviceio.time, "sleep", sleep_calls.append)

    assert deviceio.seek_retry(ctypes.c_void_p(1), 4096, retries=3) is True
    assert fake.calls == 1
    assert sleep_calls == []


def test_seek_retry_stops_sleeping_after_final_attempt(monkeypatch):
    fake = _SeekKernel([False, False, False, False])
    monkeypatch.setattr(deviceio, "kernel32", lambda: fake)
    sleep_calls = []
    monkeypatch.setattr(deviceio.time, "sleep", sleep_calls.append)

    assert deviceio.seek_retry(ctypes.c_void_p(1), 4096, retries=3) is False
    assert fake.calls == 4
    assert sleep_calls == [0.05, 0.05, 0.05]


def test_read_bytes_retry_sleeps_only_between_attempts(monkeypatch):
    class FakeRead:
        def __init__(self):
            self.calls = 0

        def ReadFile(self, handle, buffer, count, read_ptr, overlapped):
            self.calls += 1
            return 0

    fake = FakeRead()
    monkeypatch.setattr(deviceio, "kernel32", lambda: fake)
    sleep_calls = []
    monkeypatch.setattr(deviceio.time, "sleep", sleep_calls.append)

    assert deviceio.read_bytes_retry(ctypes.c_void_p(1), 512, retries=2) is None
    assert fake.calls == 3
    assert sleep_calls == [0.05, 0.05]


def test_sector_aligned_rounds_up_to_whole_sectors():
    """Capacity pre-flights need the padded length of the final raw chunk."""
    assert deviceio.sector_aligned(0) == 0
    assert deviceio.sector_aligned(-5) == 0
    assert deviceio.sector_aligned(1) == 4096
    assert deviceio.sector_aligned(4096) == 4096
    assert deviceio.sector_aligned(4097) == 8192
    assert deviceio.sector_aligned(100_000) == 102_400
    assert deviceio.sector_aligned(4097, sector=512) == 4608


# --- buffer alignment for FILE_FLAG_NO_BUFFERING ---------------------------


def test_aligned_buffer_is_sector_aligned_and_preserves_data():
    for payload in (
        b"",
        b"x",
        b"y" * 511,
        b"z" * 4096,
        bytes(range(256)) * 33,
    ):
        owner, pointer = deviceio._aligned_buffer(payload)
        assert pointer.value % 4096 == 0
        assert ctypes.string_at(pointer, len(payload)) == payload
        assert owner is not None  # owner keeps the memory alive


def test_aligned_allocation_supports_custom_alignment():
    _owner, pointer = deviceio._aligned_allocation(1000, alignment=512)
    assert pointer.value % 512 == 0
    with pytest.raises(ValueError):
        deviceio._aligned_allocation(-1)


def test_write_bytes_retry_uses_aligned_buffers(monkeypatch):
    """Every WriteFile buffer address must be a multiple of the sector size,
    whatever the chunk size (ctypes buffers are not guaranteed aligned)."""
    fake = _FakeKernel()
    monkeypatch.setattr(deviceio, "kernel32", lambda: fake)

    for size in (1, 511, 4096, 4097, 1024 * 1024):
        fake.buffer_alignments.clear()
        deviceio.write_bytes_retry(ctypes.c_void_p(1), b"q" * size)
        assert fake.buffer_alignments
        assert set(fake.buffer_alignments) == {0}


def test_write_bytes_retry_keeps_buffers_aligned_across_retries(monkeypatch):
    fake = _FakeKernel(capacity=4, transient_failures=1)
    monkeypatch.setattr(deviceio, "kernel32", lambda: fake)
    monkeypatch.setattr(deviceio.time, "sleep", lambda _s: None)

    deviceio.write_bytes_retry(ctypes.c_void_p(1), b"0123456789")

    assert len(fake.buffer_alignments) > 1, "expected a transient retry"
    assert set(fake.buffer_alignments) == {0}
    assert bytes(fake.target) == b"0123456789"
