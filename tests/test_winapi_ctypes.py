"""RR-04 hardening: Win32 declarations and COM lifetime for the GUI.

These pin the corrected ctypes signatures and the taskbar COM release path.
They do not claim to have found the intermittent native crash's root cause.
"""

import ctypes
from ctypes import wintypes
from types import SimpleNamespace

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
