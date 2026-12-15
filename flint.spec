# -*- mode: python ; coding: utf-8 -*-

import glob
import os

block_cipher = None

hidden = [
    "wmi",
    "win32api",
    "win32con",
    "win32file",
    "win32timezone",
    "pythoncom",
    "pywintypes",
    "psutil",
    # core.decompress imports zstandard lazily for .zst images.  Keep it
    # explicit so a frozen build cannot silently drop the advertised format.
    "zstandard",
]
# Include the native writer only if it was compiled.  setuptools emits an
# ABI-tagged filename (for example _native_writer.cp311-win_amd64.pyd), so a
# fixed "_native_writer.pyd" check would silently miss every real build.  The
# module is imported dynamically in core/writer.py, which means PyInstaller
# cannot discover it through static analysis; adding it to hiddenimports makes
# modulegraph resolve the actual tagged file and copy it into the bundle.
_native_writer = sorted(
    glob.glob(os.path.join("core", "_native_writer*.pyd"))
    + glob.glob(os.path.join("core", "_native_writer*.so"))
)
if _native_writer:
    hidden.append("core._native_writer")

a = Analysis(
    ["main.py"],
    pathex=[],
    binaries=[],
    datas=[("ui/reference.html", "ui"), ("ui/flint.ico", "ui")],
    hiddenimports=hidden,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter"],
    noarchive=False,
)

# Fail the build if a compiled extension exists but PyInstaller did not pull it
# into the bundle.  This turns a silent "native writer not available" at
# runtime into an actionable build failure.
if _native_writer:
    _bundled_native = [
        entry
        for entry in a.binaries
        if "native_writer" in str(entry[0]).lower()
        or "native_writer" in str(entry[1]).lower()
    ]
    if not _bundled_native:
        raise SystemExit(
            "native writer was built but is missing from the PyInstaller "
            "analysis; check the hidden import in flint.spec"
        )

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="flint",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon="ui/flint.ico",
    uac_admin=True,
    uac_uiaccess=False,
    version="version_info.txt",
)
