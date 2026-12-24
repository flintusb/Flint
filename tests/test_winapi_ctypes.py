"""RR-04 regression coverage: Win32 declarations and COM vtable resolution.

The taskbar code used to index the COM object instead of its vtable.  Slot 10
then read one element past a 0x50-byte object; when the object sat at the end
of a committed page the read landed in an uncommitted page and Windows raised
0xC0000005 inside _ctypes.  These tests pin the vtable indirection, COM
lifetime, and the failure-path release/CoUninitialize balance.
"""

import ctypes
from ctypes import wintypes
from types import SimpleNamespace
from typing import Any

from core.deviceio import shell32, user32
from ui.window import MainWindow


def test_shell32_declarations_are_complete():
    s = shell32()
    assert s.ShellExecuteW.argtypes == [
        wintypes.HWND,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_int,
    ]
    # The HINSTANCE return is pointer-sized: c_int truncated it and could
    # turn a successful launch into a "<= 32" failure.
    assert s.ShellExecuteW.restype is wintypes.HINSTANCE
    assert s.ShellExecuteW.restype is not ctypes.c_int
    assert s.IsUserAnAdmin.argtypes == []
    assert s.IsUserAnAdmin.restype is wintypes.BOOL


def test_user32_declarations_are_complete():
    u = user32()
    assert u.IsWindowVisible.argtypes == [wintypes.HWND]
    assert u.ShowWindow.argtypes == [wintypes.HWND, ctypes.c_int]
    assert u.ShowWindowAsync.argtypes == [wintypes.HWND, ctypes.c_int]
    assert u.SetForegroundWindow.argtypes == [wintypes.HWND]
    assert u.MessageBoxW.argtypes == [
        wintypes.HWND,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.UINT,
    ]


def test_win32_accessors_are_cached():
    assert shell32() is shell32()
    assert user32() is user32()


def test_hwnd_calls_accept_pointer_sized_values():
    # A HWND beyond 32 bits must not be truncated by ctypes' default int
    # conversion; the call itself is harmless for a non-existent window.
    assert user32().IsWindowVisible(0x7FFF_0000_0000) == 0


def test_release_taskbar_calls_release_and_drops_pointers():
    released: list[object] = []
    fake = SimpleNamespace(
        _tb=(777, None, None),
        _tb_release=lambda ptr: released.append(ptr),
        _tb_com=False,
    )
    MainWindow._release_taskbar(fake)
    assert released == [777]
    assert fake._tb is None
    assert fake._tb_release is None


def test_release_taskbar_balances_coinitialize(monkeypatch):
    from ui import window as window_mod

    calls: list[str] = []

    class _Ole32:
        def CoUninitialize(self):
            calls.append("uninit")

    monkeypatch.setattr(window_mod.ctypes.windll, "ole32", _Ole32())
    fake = SimpleNamespace(_tb=None, _tb_release=None, _tb_com=True)
    MainWindow._release_taskbar(fake)
    assert calls == ["uninit"]
    assert fake._tb_com is False


def test_release_taskbar_is_idempotent(monkeypatch):
    from ui import window as window_mod

    calls: list[str] = []

    class _Ole32:
        def CoUninitialize(self):
            calls.append("uninit")

    monkeypatch.setattr(window_mod.ctypes.windll, "ole32", _Ole32())
    fake = SimpleNamespace(_tb=None, _tb_release=None, _tb_com=False)
    MainWindow._release_taskbar(fake)
    MainWindow._release_taskbar(fake)
    assert calls == []


def _fake_taskbar(
    calls: list[str], hrinit_result: int = 0
) -> tuple[
    ctypes.Array[ctypes.c_void_p],
    ctypes.Array[ctypes.c_void_p],
    list[Any],
]:
    """Build a COM-like object whose vtable is separate from the object.

    The object is exactly 0x50 bytes (ten pointer slots), matching the
    allocation in the RR-04 crash dump. Slot 10 is one element past the
    object, so reading it through the object would be an out-of-bounds
    read; reading it through the vtable is valid.

    The returned keepalive list holds the ctypes callback thunks.  If those
    objects are garbage-collected while the vtable still points at their
    thunks, the next call jumps into freed memory (0xc000001d / access
    violation, observed in CI on Python 3.10).
    """
    callbacks: list[Any] = []

    def callback(name: str, *argtypes: object, result: int = 0):
        def fn(*args: object) -> int:
            calls.append(name)
            return result

        cb = ctypes.WINFUNCTYPE(ctypes.HRESULT, *argtypes)(fn)
        callbacks.append(cb)
        return cb

    vtable = (ctypes.c_void_p * 12)()
    vtable[2] = ctypes.cast(
        callback("Release", ctypes.c_void_p), ctypes.c_void_p
    ).value
    vtable[3] = ctypes.cast(
        callback("HrInit", ctypes.c_void_p, result=hrinit_result),
        ctypes.c_void_p,
    ).value
    vtable[9] = ctypes.cast(
        callback(
            "SetProgressValue",
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_ulonglong,
            ctypes.c_ulonglong,
        ),
        ctypes.c_void_p,
    ).value
    vtable[10] = ctypes.cast(
        callback(
            "SetProgressState",
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_int,
        ),
        ctypes.c_void_p,
    ).value

    obj = (ctypes.c_void_p * 10)()
    obj[0] = ctypes.cast(vtable, ctypes.c_void_p).value
    return obj, vtable, callbacks


class _FakeOle32:
    def __init__(self, object_address: int) -> None:
        self.object_address = object_address
        self.calls: list[str] = []

    def CoInitialize(self, reserved: object) -> int:
        self.calls.append("CoInitialize")
        return 0

    def CoUninitialize(self) -> None:
        self.calls.append("CoUninitialize")

    def CLSIDFromString(self, text: object, out: object) -> int:
        self.calls.append("CLSIDFromString")
        return 0

    def IIDFromString(self, text: object, out: object) -> int:
        self.calls.append("IIDFromString")
        return 0

    def CoCreateInstance(
        self,
        clsid: object,
        outer: object,
        context: object,
        iid: object,
        out: Any,
    ) -> int:
        self.calls.append("CoCreateInstance")
        target = out._obj
        target.value = self.object_address
        return 0


def test_com_vtable_resolves_vtable_not_object():
    from ui import window as window_mod

    calls: list[str] = []
    obj, vtable, _callbacks = _fake_taskbar(calls)
    resolved = window_mod._com_vtable(ctypes.c_void_p(ctypes.addressof(obj)))
    assert resolved is not None
    assert resolved[2] == vtable[2]
    assert resolved[3] == vtable[3]
    assert resolved[9] == vtable[9]
    assert resolved[10] == vtable[10]


def test_com_vtable_rejects_null_object():
    from ui import window as window_mod

    obj = (ctypes.c_void_p * 10)()
    assert window_mod._com_vtable(ctypes.c_void_p(ctypes.addressof(obj))) is None


def _window_stub() -> SimpleNamespace:
    """Minimal MainWindow stand-in with the taskbar cleanup hook bound."""
    fake = SimpleNamespace(
        _tb=None,
        _tb_release=None,
        _tb_com=False,
        _tb_last_try=0.0,
        winId=lambda: 0x1234,
    )
    fake._release_taskbar = lambda: MainWindow._release_taskbar(fake)
    return fake


def test_init_taskbar_uses_vtable_and_releases(monkeypatch):
    from ui import window as window_mod

    calls: list[str] = []
    obj, _vtable, _callbacks = _fake_taskbar(calls)
    ole = _FakeOle32(ctypes.addressof(obj))
    monkeypatch.setattr(window_mod.ctypes.windll, "ole32", ole)
    fake = _window_stub()

    MainWindow._init_taskbar(fake)
    assert fake._tb is not None
    assert fake._tb_com is True
    assert calls == ["HrInit"]
    assert ole.calls == [
        "CoInitialize",
        "CLSIDFromString",
        "IIDFromString",
        "CoCreateInstance",
    ]

    MainWindow._set_taskbar_progress(fake, 42.0)
    assert calls == ["HrInit", "SetProgressState", "SetProgressValue"]

    MainWindow._release_taskbar(fake)
    assert calls == ["HrInit", "SetProgressState", "SetProgressValue", "Release"]
    assert ole.calls[-1] == "CoUninitialize"
    assert fake._tb is None
    assert fake._tb_release is None
    assert fake._tb_com is False


def test_init_taskbar_releases_when_hrinit_fails(monkeypatch):
    from ui import window as window_mod

    calls: list[str] = []
    obj, _vtable, _callbacks = _fake_taskbar(calls, hrinit_result=1)
    ole = _FakeOle32(ctypes.addressof(obj))
    monkeypatch.setattr(window_mod.ctypes.windll, "ole32", ole)
    fake = _window_stub()

    MainWindow._init_taskbar(fake)
    assert fake._tb is None
    assert calls == ["HrInit", "Release"]
    assert ole.calls[-1] == "CoUninitialize"
    assert fake._tb_com is False
