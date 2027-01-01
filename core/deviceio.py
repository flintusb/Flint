"""Low-level Win32 helpers for raw disk I/O.

Single source of truth for ctypes kernel32 wiring, constants, and
device primitives used by the write, verify, wipe, backup, benchmark,
and bootcheck modules.
"""

import ctypes
import time
from collections.abc import Callable
from ctypes import wintypes
from typing import Any

_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

IOCTL_DISK_GET_LENGTH_INFO = 0x0007405C
IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS = 0x00560000
FSCTL_DISMOUNT_VOLUME = 0x00090020
FSCTL_LOCK_VOLUME = 0x00090018
FSCTL_UNLOCK_VOLUME = 0x0009001C

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x1
FILE_SHARE_WRITE = 0x2
OPEN_EXISTING = 3

FILE_FLAG_NO_BUFFERING = 0x20000000
FILE_FLAG_WRITE_THROUGH = 0x80000000

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002

# ERROR_IO_DEVICE, ERROR_NOT_READY, ERROR_GEN_FAILURE, ERROR_ACCESS_DENIED,
# ERROR_DEVICE_NOT_CONNECTED, ERROR_INVALID_FUNCTION (a USB storage stack
# can return "incorrect function" once while it settles after a volume
# dismount; live raw writes recovered on the next attempt).
TRANSIENT_ERRORS = frozenset({1117, 21, 31, 5, 1167, 1})

SECTOR_SIZE = 4096


def sector_aligned(size: int, sector: int = SECTOR_SIZE) -> int:
    """Round *size* up to a whole sector.

    Raw writes to a ``FILE_FLAG_NO_BUFFERING`` handle must be a multiple of
    the sector size, so the final chunk of an image is zero-padded. Every
    capacity pre-flight has to use this padded length: comparing the bare
    image size accepts a drive up to one sector too small and then fails on
    the very last write.
    """
    if size <= 0:
        return 0
    return (size + sector - 1) // sector * sector


class _Cancelled(Exception):
    """Raised by ``read_bytes_retry`` when the cancel callback fires."""


def _configure_kernel32() -> Any:
    """Configure ctypes argtypes/restype once at import time."""
    k32 = ctypes.windll.kernel32
    k32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_void_p,
    ]
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_ulong
    k32.DeviceIoControl.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.c_void_p,
    ]
    k32.DeviceIoControl.restype = ctypes.c_ulong
    k32.ReadFile.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.c_void_p,
    ]
    k32.ReadFile.restype = ctypes.c_ulong
    k32.WriteFile.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.c_void_p,
    ]
    k32.WriteFile.restype = ctypes.c_ulong
    k32.FlushFileBuffers.argtypes = [ctypes.c_void_p]
    k32.FlushFileBuffers.restype = ctypes.c_ulong
    k32.SetFilePointerEx.argtypes = [
        ctypes.c_void_p,
        ctypes.c_longlong,
        ctypes.POINTER(ctypes.c_longlong),
        ctypes.c_ulong,
    ]
    k32.SetFilePointerEx.restype = ctypes.c_ulong
    k32.SetThreadExecutionState.argtypes = [ctypes.c_ulong]
    k32.SetThreadExecutionState.restype = ctypes.c_ulong
    k32.GetLastError.restype = ctypes.c_ulong
    return k32


_K32 = _configure_kernel32()


def kernel32() -> Any:
    return _K32


_SHELL32: Any = None
_USER32: Any = None


def shell32() -> Any:
    """Configured shell32: correct HINSTANCE/B0OL types for every call.

    Without ``restype``, ``ShellExecuteW``'s HINSTANCE was truncated to a
    signed C int, so a successful launch could look like an error (<= 32).
    Configured once, like kernel32().
    """
    global _SHELL32
    if _SHELL32 is None:
        s = ctypes.windll.shell32
        s.IsUserAnAdmin.argtypes = []
        s.IsUserAnAdmin.restype = wintypes.BOOL
        s.ShellExecuteW.argtypes = [
            wintypes.HWND,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            ctypes.c_int,
        ]
        s.ShellExecuteW.restype = wintypes.HINSTANCE
        _SHELL32 = s
    return _SHELL32


def user32() -> Any:
    """Configured user32 for the HWND calls the UI makes directly."""
    global _USER32
    if _USER32 is None:
        u = ctypes.windll.user32
        u.IsWindowVisible.argtypes = [wintypes.HWND]
        u.IsWindowVisible.restype = wintypes.BOOL
        u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u.ShowWindow.restype = wintypes.BOOL
        u.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
        u.ShowWindowAsync.restype = wintypes.BOOL
        u.SetForegroundWindow.argtypes = [wintypes.HWND]
        u.SetForegroundWindow.restype = wintypes.BOOL
        u.MessageBoxW.argtypes = [
            wintypes.HWND,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.UINT,
        ]
        u.MessageBoxW.restype = ctypes.c_int
        _USER32 = u
    return _USER32


def open_drive(path: str, *, write: bool, flags: int = 0, exclusive: bool = False) -> Any:
    """Open a raw disk (or volume) handle; raise OSError when it fails.

    Parameters
    ----------
    path:
        Device path such as ``\\\\.\\E:`` or ``\\\\.\\PHYSICALDRIVE0``.
    write:
        Open for write access (``GENERIC_WRITE``).
    flags:
        Additional ``CreateFileW`` flags.  Pass
        ``FILE_FLAG_NO_BUFFERING | FILE_FLAG_WRITE_THROUGH`` for direct
        sector-aligned I/O.
    exclusive:
        Request full sharing denial (``dwShareMode = 0``).  Callers writing
        to a drive with no mounted volumes (no letters to FSCTL-lock) must
        pass ``exclusive=True`` so the open handle itself acts as the lock;
        nothing else can open the device until the handle is closed.
    """
    k32 = kernel32()
    access = GENERIC_READ | (GENERIC_WRITE if write else 0)
    handle = k32.CreateFileW(
        path,
        access,
        0 if exclusive else FILE_SHARE_READ,
        None,
        OPEN_EXISTING,
        flags,
        None,
    )
    if not handle or handle == _INVALID_HANDLE_VALUE:
        err = k32.GetLastError()
        if write and err == 5:  # ERROR_ACCESS_DENIED
            raise OSError(
                f"access denied: {path} -- run Flint as "
                "administrator to write to raw drives"
            )
        raise OSError(
            f"could not open {path} for {'write' if write else 'read'} (error {err})"
        )
    return handle


def drive_size(handle: Any) -> int:
    """Return the drive capacity in bytes; raise OSError on failure."""
    k32 = kernel32()
    length = ctypes.c_ulonglong()
    returned = ctypes.c_ulong()
    ok = k32.DeviceIoControl(
        handle,
        IOCTL_DISK_GET_LENGTH_INFO,
        None,
        0,
        ctypes.byref(length),
        ctypes.sizeof(length),
        ctypes.byref(returned),
        None,
    )
    if not ok or length.value <= 0:
        raise OSError("could not determine drive size")
    return length.value


def _ioctl(handle: Any, code: int) -> bool:
    returned = ctypes.c_ulong()
    return bool(
        kernel32().DeviceIoControl(
            handle,
            code,
            None,
            0,
            None,
            0,
            ctypes.byref(returned),
            None,
        )
    )


def seek(handle: Any, offset: int) -> None:
    """Position *handle* at *offset*; raise OSError on failure."""
    position = ctypes.c_longlong()
    if not kernel32().SetFilePointerEx(
        handle, ctypes.c_longlong(offset), ctypes.byref(position), 0
    ):
        raise OSError(f"failed to seek to byte {offset:,}")


def seek_retry(handle: Any, offset: int, retries: int = 3) -> bool:
    """Seek to *offset*, retrying on transient errors.

    Returns ``True`` on success, ``False`` if all attempts fail. A retry delay
    is only used between attempts; the final failed attempt does not sleep.
    """
    for attempt in range(retries + 1):
        position = ctypes.c_longlong()
        if kernel32().SetFilePointerEx(
            handle, ctypes.c_longlong(offset), ctypes.byref(position), 0
        ):
            return True
        if attempt < retries:
            time.sleep(0.05)
    return False


def lock_volumes(letters: list[str]) -> list[Any]:
    """Dismount and lock every volume on a drive so its filesystem does not
    fight a raw read/write. Returns the held handles (unlock first).

    Raises OSError if any volume cannot be opened or locked.
    """
    held: list[Any] = []
    for letter in letters:
        handle = kernel32().CreateFileW(
            f"\\\\.\\{letter}:",
            GENERIC_READ | GENERIC_WRITE,
            0,
            None,
            OPEN_EXISTING,
            0,
            None,
        )
        if not handle or handle == _INVALID_HANDLE_VALUE:
            unlock_volumes(held)
            raise OSError(
                f"Volume {letter}: could not be opened for locking."
            )
        _ioctl(handle, FSCTL_DISMOUNT_VOLUME)
        locked = False
        for _ in range(5):
            if _ioctl(handle, FSCTL_LOCK_VOLUME):
                locked = True
                break
            time.sleep(0.2)
        if not locked:
            kernel32().CloseHandle(handle)
            unlock_volumes(held)
            raise OSError(
                f"Volume {letter}: is in use by another program. "
                "Close it and try again."
            )
        held.append(handle)
    return held


def unlock_volumes(held: list[Any]) -> None:
    k32 = kernel32()
    for handle in held:
        _ioctl(handle, FSCTL_UNLOCK_VOLUME)
        k32.CloseHandle(handle)


def read_bytes(handle: Any, count: int) -> bytes:
    """Read exactly up to ``count`` bytes; returns b"" at end of device,
    raises OSError on a failed read."""
    k32 = kernel32()
    buffer = ctypes.create_string_buffer(count)
    read = ctypes.c_ulong()
    if not k32.ReadFile(handle, buffer, count, ctypes.byref(read), None):
        raise OSError(f"read failed: {k32.GetLastError()}")
    return buffer.raw[: read.value]


def read_bytes_retry(
    handle: Any,
    count: int,
    retries: int = 3,
    is_cancelled: Callable[[], bool] | None = None,
) -> bytes | None:
    """Read up to *count* bytes, retrying on transient errors.

    Returns the bytes read (possibly fewer than *count* at end-of-device),
    ``None`` when every attempt fails, or raises ``_Cancelled`` when the
    cancel callback fires.
    """
    k32 = kernel32()
    for attempt in range(retries + 1):
        if is_cancelled is not None and is_cancelled():
            raise _Cancelled()
        buffer = ctypes.create_string_buffer(count)
        read = ctypes.c_ulong()
        if k32.ReadFile(handle, buffer, count, ctypes.byref(read), None):
            return buffer.raw[: read.value]
        if attempt < retries:
            time.sleep(0.05)
    return None


def _aligned_allocation(
    size: int, alignment: int = SECTOR_SIZE
) -> tuple[Any, Any]:
    """Allocate *size* bytes and return ``(owner, pointer)`` aligned.

    ``ctypes`` buffers are only aligned for the C types they model (8/16
    bytes in practice), which does **not** satisfy ``FILE_FLAG_NO_BUFFERING``:
    Windows requires the buffer address to be a multiple of the volume
    sector size. ``alignment`` defaults to 4096, which covers both 512-byte
    and 4 KiB logical sectors. ``owner`` must stay alive while ``pointer``
    is in use; the allocation is released by normal Python lifetime.
    """
    if size < 0:
        raise ValueError("size must not be negative")
    raw = ctypes.create_string_buffer(size + alignment)
    address = ctypes.addressof(raw)
    aligned = address + (-address) % alignment
    return raw, ctypes.c_void_p(aligned)


def _aligned_buffer(
    data: bytes, alignment: int = SECTOR_SIZE
) -> tuple[Any, Any]:
    """Copy *data* into sector-aligned memory; return ``(owner, pointer)``."""
    owner, pointer = _aligned_allocation(len(data), alignment)
    if data:
        ctypes.memmove(pointer, data, len(data))
    return owner, pointer


def write_bytes_retry(
    handle: Any,
    data: bytes,
    max_retries: int = 3,
    error_suffix: str = "",
    is_cancelled: Callable[[], bool] | None = None,
) -> None:
    """Write *data* with automatic retries for transient errors and short writes.

    A short write leaves the file pointer advanced by however many bytes did
    land, so every retry resumes at the first unwritten byte.  Resending the
    whole buffer instead would duplicate the prefix that is already on the
    drive and still never write the tail at the right offset.

    The bytes are staged in sector-aligned memory before every attempt: for a
    ``FILE_FLAG_NO_BUFFERING`` handle Windows requires the buffer address to
    be sector-aligned, and a plain ``create_string_buffer`` does not guarantee
    that.  Length and offset alignment remain the caller's responsibility
    (the writer pads its final chunk to a whole sector).
    """
    k32 = kernel32()
    last_err = 0
    offset = 0
    ok = False
    for attempt in range(max_retries + 1):
        if is_cancelled is not None and is_cancelled():
            raise _Cancelled()
        remaining = data[offset:]
        # ``_owner`` keeps the allocation alive across the synchronous call.
        _owner, buffer = _aligned_buffer(remaining)
        written = ctypes.c_ulong()
        ok = k32.WriteFile(
            handle,
            buffer,
            len(remaining),
            ctypes.byref(written),
            None,
        )
        if ok:
            offset += written.value
            if offset >= len(data):
                return
            last_err = 0  # short write, no Win32 error
        else:
            last_err = k32.GetLastError()
        if attempt < max_retries and (
            last_err in TRANSIENT_ERRORS or (ok and offset < len(data))
        ):
            time.sleep(0.5 * (2 ** attempt))
            continue
        break
    if last_err in TRANSIENT_ERRORS:
        raise OSError(
            f"write failed: {last_err} (USB device became unresponsive "
            f"after {max_retries} retries{error_suffix})"
        )
    if not ok:
        raise OSError(f"write failed: {last_err}")
    raise OSError("short write on drive")


def flush(handle: Any) -> None:
    """Flush write cache to physical media; raise OSError on failure."""
    if not kernel32().FlushFileBuffers(handle):
        raise OSError("flush failed: data may not have reached the drive")
