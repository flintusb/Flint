"""Comprehensive unit tests for core.diskpart.

Partitioning, formatting, ISO mounting, robocopy and DISM all run through
``subprocess``, so every child process is faked here: no diskpart, format,
PowerShell, robocopy or dism ever starts and no real drive is touched.

Coverage map:
- pure helpers: option resolution, script generation, drive-number parsing,
  PowerShell quoting and pre-flight validation
- ``_run`` / ``_run_cancellable`` / ``_popen_cancellable`` error and cancel
  semantics (timeout -> OSError, non-zero -> OSError, cancel -> _Cancelled)
- ``prepare_partition`` ordering (diskpart -> letter -> format), temp script
  contents and abort behaviour
- ``mount_iso`` / ``dismount_iso`` / ``copy_tree`` / ``copy_iso_files``,
  including the guaranteed dismount in ``finally``
- ``apply_windows_image`` (dism then bcdboot), image discovery order and
  cancel forwarding
- the Windows-only guard on every public entry point
"""

import os

import pytest

from core import diskpart
from core.deviceio import _Cancelled


class _FakeResult:
    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


@pytest.fixture()
def run_calls(monkeypatch):
    """Record every subprocess.run argv and answer like a healthy tool."""
    calls = []

    def fake_run(*args, **kwargs):
        argv = list(args[0])
        calls.append(argv)
        if argv[0] == "robocopy":
            return _FakeResult()
        if "Mount-DiskImage" in argv[-1]:
            return _FakeResult(stdout="D\n")
        return _FakeResult(stdout="E\n")

    monkeypatch.setattr(diskpart.subprocess, "run", fake_run)
    return calls


# ---------------------------------------------------------------------------
# constants
# ---------------------------------------------------------------------------

def test_public_option_lists_match_documentation():
    assert diskpart.SCHEMES == ("auto", "gpt", "mbr")
    assert diskpart.TARGET_SYSTEMS == ("auto", "uefi", "legacy")
    assert diskpart.FILESYSTEMS == ("fat32", "ntfs", "exfat")
    assert diskpart.WRITE_MODES == ("auto", "dd", "filecopy")


def test_system32_tool_paths_are_absolute():
    for tool in (
        diskpart._DISKPART,
        diskpart._FORMAT,
        diskpart._POWERSHELL,
        diskpart._DISM,
        diskpart._BCD_BOOT,
    ):
        assert os.path.isabs(tool)
        assert tool.lower().endswith(".exe") or tool.lower().endswith(".com")


def test_run_timeout_is_bounded_and_positive():
    """A wedged child must never block forever (L22 companion)."""
    assert isinstance(diskpart._RUN_TIMEOUT_SECONDS, float)
    assert 0 < diskpart._RUN_TIMEOUT_SECONDS <= 600


# ---------------------------------------------------------------------------
# option resolution
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "scheme,target,expected",
    [
        ("auto", "auto", "gpt"),
        ("auto", "uefi", "gpt"),
        ("auto", "legacy", "mbr"),
        ("AUTO", "LEGACY", "mbr"),
        ("gpt", "legacy", "gpt"),
        ("mbr", "uefi", "mbr"),
        ("MBR", "auto", "mbr"),
        (None, None, "gpt"),
    ],
)
def test_resolve_partition_scheme(scheme, target, expected):
    assert diskpart.resolve_partition_scheme(scheme, target) == expected


def test_resolve_partition_scheme_defaults_to_gpt_for_unknown_input():
    """An unrecognised scheme is treated as auto, never as mbr."""
    assert diskpart.resolve_partition_scheme("weird", "auto") == "gpt"
    assert diskpart.resolve_partition_scheme("weird", "legacy") == "mbr"


@pytest.mark.parametrize(
    "hybrid,linux,mode,expected",
    [
        (False, False, "auto", "dd"),
        (False, False, "dd", "dd"),
        (False, False, "filecopy", "filecopy"),
        (False, False, "raw", "dd"),
        (False, False, "RAW", "dd"),
        (False, False, " file-copy ", "filecopy"),
        (False, False, "file copy", "filecopy"),
        (False, False, "FILE COPY", "filecopy"),
        (False, False, "nonsense", "dd"),
        (False, False, None, "dd"),
        (False, True, "auto", "filecopy"),
        (False, True, "dd", "dd"),
        (False, True, None, "filecopy"),
        (True, False, "auto", "dd"),
        (True, True, "filecopy", "dd"),
        (True, True, "file copy", "dd"),
    ],
)
def test_resolve_write_mode_matrix(monkeypatch, hybrid, linux, mode, expected):
    """Hybrid images must win over every spelling/auto choice (raw only)."""
    monkeypatch.setattr(diskpart, "is_hybrid_iso", lambda _p: hybrid)
    monkeypatch.setattr(diskpart, "detect_linux_iso", lambda _p: linux)
    assert diskpart.resolve_write_mode(mode, "image.iso") == expected


def test_resolve_write_mode_defaults_to_dd_for_missing_file(tmp_path):
    missing = str(tmp_path / "absent.iso")
    assert diskpart.resolve_write_mode("auto", missing) == "dd"


# ---------------------------------------------------------------------------
# diskpart script generation
# ---------------------------------------------------------------------------

def test_build_diskpart_script_gpt_exact():
    assert diskpart.build_diskpart_script(3, "gpt") == (
        "select disk 3\n"
        "clean\n"
        "convert gpt\n"
        "create partition primary\n"
        "assign\n"
    )


def test_build_diskpart_script_mbr_marks_partition_active():
    assert diskpart.build_diskpart_script(2, "mbr") == (
        "select disk 2\n"
        "clean\n"
        "convert mbr\n"
        "create partition primary\n"
        "active\n"
        "assign\n"
    )


def test_build_diskpart_script_never_activates_gpt():
    script = diskpart.build_diskpart_script(1, "gpt")
    assert "\nactive\n" not in script


def test_build_diskpart_script_orders_clean_before_convert_before_create():
    lines = diskpart.build_diskpart_script(5, "gpt").splitlines()
    assert lines.index("clean") < lines.index("convert gpt")
    assert lines.index("convert gpt") < lines.index("create partition primary")
    assert lines[-1] == "assign"


def test_build_diskpart_script_ends_with_one_newline():
    script = diskpart.build_diskpart_script(1, "gpt")
    assert script.endswith("\n")
    assert not script.endswith("\n\n")


def test_build_diskpart_script_honours_target_system_for_auto():
    assert "convert mbr" in diskpart.build_diskpart_script(1, "auto", "legacy")
    assert "convert gpt" in diskpart.build_diskpart_script(1, "auto", "uefi")


@pytest.mark.parametrize("number", [0, 3, 12, "7"])
def test_build_diskpart_script_interpolates_drive_number(number):
    assert f"select disk {int(number)}\n" in diskpart.build_diskpart_script(
        number, "gpt"
    )


# ---------------------------------------------------------------------------
# drive number parsing
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "path,expected",
    [
        (r"\\.\PHYSICALDRIVE0", 0),
        (r"\\.\PHYSICALDRIVE3", 3),
        (r"\\.\PHYSICALDRIVE12", 12),
        (r"\\.\physicaldrive4", 4),
        (r"\\.\PhysicalDrive9", 9),
    ],
)
def test_drive_number_from_path_accepts_physical_drives(path, expected):
    assert diskpart.drive_number_from_path(path) == expected


@pytest.mark.parametrize(
    "path",
    [
        r"C:\some\file.bin",
        r"\\.\PHYSICALDRIVE",
        r"\\.\PHYSICALDRIVEX",
        r"\\.\PHYSICALDRIVE3x",
        r"\\.\HARDDISK3",
        "",
    ],
)
def test_drive_number_from_path_rejects_everything_else(path):
    with pytest.raises(ValueError, match="cannot resolve drive number"):
        diskpart.drive_number_from_path(path)


def test_drive_number_from_path_rejects_none():
    with pytest.raises(ValueError):
        diskpart.drive_number_from_path(None)


# ---------------------------------------------------------------------------
# PowerShell quoting
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "text,expected",
    [
        ("plain", "'plain'"),
        ("", "''"),
        (r"C:\isos\windows.iso", r"'C:\isos\windows.iso'"),
        (r"C:\O'Brien\win.iso", r"'C:\O''Brien\win.iso'"),
        ("it's 'quoted'", "'it''s ''quoted'''"),
    ],
)
def test_ps_quote_escapes_single_quotes(text, expected):
    assert diskpart._ps_quote(text) == expected


def test_ps_quote_accepts_non_string_paths(tmp_path):
    quoted = diskpart._ps_quote(tmp_path / "image.iso")
    assert quoted.startswith("'") and quoted.endswith("'")


# ---------------------------------------------------------------------------
# _run semantics
# ---------------------------------------------------------------------------

def test_run_returns_the_child_result(monkeypatch):
    sentinel = _FakeResult(stdout="ok")
    monkeypatch.setattr(diskpart.subprocess, "run", lambda *a, **k: sentinel)
    assert diskpart._run(["cmd"]) is sentinel


def test_run_uses_captured_text_and_never_checks(monkeypatch):
    seen = {}

    def fake(*args, **kwargs):
        seen.update(kwargs)
        return _FakeResult()

    monkeypatch.setattr(diskpart.subprocess, "run", fake)
    diskpart._run(["cmd", "arg"])

    assert seen["capture_output"] is True
    assert seen["text"] is True
    assert seen["check"] is False
    assert seen["timeout"] == diskpart._RUN_TIMEOUT_SECONDS


def test_run_nonzero_raises_with_joined_argv_and_stderr(monkeypatch):
    monkeypatch.setattr(
        diskpart.subprocess,
        "run",
        lambda *a, **k: _FakeResult(stderr=" denied ", returncode=5),
    )
    with pytest.raises(OSError) as excinfo:
        diskpart._run(["diskpart.exe", "/s", "script.txt"])
    message = str(excinfo.value)
    assert "diskpart.exe /s script.txt failed" in message
    assert message.endswith(": denied")


def test_run_falls_back_to_stdout_when_stderr_is_empty(monkeypatch):
    monkeypatch.setattr(
        diskpart.subprocess,
        "run",
        lambda *a, **k: _FakeResult(stdout="stdout detail", returncode=1),
    )
    with pytest.raises(OSError, match="stdout detail"):
        diskpart._run(["cmd"])


def test_run_omits_detail_separator_when_child_says_nothing(monkeypatch):
    monkeypatch.setattr(
        diskpart.subprocess,
        "run",
        lambda *a, **k: _FakeResult(stderr="  \n", stdout="", returncode=2),
    )
    with pytest.raises(OSError) as excinfo:
        diskpart._run(["cmd"])
    assert str(excinfo.value) == "cmd failed"


def test_run_translates_timeout_into_oserror(monkeypatch):
    def hang(*args, **kwargs):
        raise diskpart.subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(diskpart.subprocess, "run", hang)
    with pytest.raises(OSError) as excinfo:
        diskpart._run([diskpart._DISKPART, "/s", "script.txt"])
    message = str(excinfo.value)
    assert "timed out after 300s" in message
    assert message.startswith(diskpart._DISKPART)


# ---------------------------------------------------------------------------
# _run_cancellable / _popen_cancellable semantics
# ---------------------------------------------------------------------------

def test_run_cancellable_without_callback_is_plain_run(monkeypatch):
    sentinel = _FakeResult()
    monkeypatch.setattr(diskpart, "_run", lambda args: sentinel)
    assert diskpart._run_cancellable(["cmd"], None) is sentinel


def test_run_cancellable_uses_popen_when_cancel_is_watchable(monkeypatch):
    seen = {}
    sentinel = _FakeResult()

    def fake_popen(args, is_cancelled=None, **kwargs):
        seen["args"] = list(args)
        seen["is_cancelled"] = is_cancelled
        return sentinel

    monkeypatch.setattr(diskpart, "_popen_cancellable", fake_popen)
    cancel = lambda: False
    assert diskpart._run_cancellable(["robocopy"], cancel) is sentinel
    assert seen["args"] == ["robocopy"]
    assert seen["is_cancelled"] is cancel


def test_run_cancellable_raises_on_nonzero_exit(monkeypatch):
    monkeypatch.setattr(
        diskpart,
        "_popen_cancellable",
        lambda *a, **k: _FakeResult(stderr="boom", returncode=3),
    )
    with pytest.raises(OSError, match="robocopy failed: boom"):
        diskpart._run_cancellable(["robocopy"], lambda: False)


def test_popen_cancellable_returns_child_output(monkeypatch):
    class _Proc:
        returncode = 0

        def __init__(self, out, err):
            out.write(b"copied\r\n")
            err.write(b"warned\r\n")

        def poll(self):
            return 0

    monkeypatch.setattr(
        diskpart.subprocess,
        "Popen",
        lambda args, stdout=None, stderr=None: _Proc(stdout, stderr),
    )
    result = diskpart._popen_cancellable(["robocopy"], None, poll_seconds=0)
    assert result.returncode == 0
    assert result.stdout == "copied\r\n"
    assert result.stderr == "warned\r\n"
    assert result.args == ["robocopy"]


def test_popen_cancellable_passes_arguments_through(monkeypatch):
    seen = {}

    class _Proc:
        returncode = 0

        def poll(self):
            return 0

    def fake_popen(args, **kwargs):
        seen["args"] = list(args)
        seen["kwargs"] = kwargs
        return _Proc()

    monkeypatch.setattr(diskpart.subprocess, "Popen", fake_popen)
    diskpart._popen_cancellable(["dism.exe", "/Apply-Image"], None, poll_seconds=0)

    assert seen["args"] == ["dism.exe", "/Apply-Image"]
    assert seen["kwargs"]["stdout"] is not None
    assert seen["kwargs"]["stderr"] is not None


def test_popen_cancellable_terminates_before_raising_cancelled(monkeypatch):
    events = []

    class _Proc:
        returncode = None

        def poll(self):
            return None

        def terminate(self):
            events.append("terminate")

        def wait(self, timeout=None):
            events.append("wait")
            return 0

        def kill(self):
            events.append("kill")

    monkeypatch.setattr(
        diskpart.subprocess, "Popen", lambda *a, **k: _Proc()
    )
    with pytest.raises(_Cancelled):
        diskpart._popen_cancellable(["robocopy"], lambda: True, poll_seconds=0)
    assert events == ["terminate", "wait"]


# ---------------------------------------------------------------------------
# run_format
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "filesystem,expected",
    [
        ("fat32", "/FS:FAT32"),
        ("ntfs", "/FS:NTFS"),
        ("exfat", "/FS:EXFAT"),
        ("NTFS", "/FS:NTFS"),
        ("ExFat", "/FS:EXFAT"),
    ],
)
def test_run_format_builds_quick_forced_format(
    run_calls, filesystem, expected
):
    diskpart.run_format("E", filesystem)
    argv = run_calls[0]
    assert argv[0].endswith("format.com")
    assert argv[1] == "E:"
    assert argv[2] == expected
    assert "/Q" in argv and "/Y" in argv


def test_run_format_defaults_to_fat32(run_calls):
    diskpart.run_format("E", "")
    assert "/FS:FAT32" in run_calls[0]


@pytest.mark.parametrize("filesystem", ["ext4", "zfs", "FAT", " "])
def test_run_format_rejects_unknown_filesystem(run_calls, filesystem):
    with pytest.raises(ValueError, match="unsupported filesystem"):
        diskpart.run_format("E", filesystem)
    assert run_calls == [], "no formatter may run for a bad filesystem"


def test_run_format_passes_the_letter_as_a_root(run_calls):
    diskpart.run_format("F", "exfat")
    assert run_calls[0][1] == "F:"


# ---------------------------------------------------------------------------
# resolve_drive_letter
# ---------------------------------------------------------------------------

def test_resolve_drive_letter_queries_the_disk_partitions(run_calls):
    assert diskpart.resolve_drive_letter(3) == "E"
    argv = run_calls[0]
    assert argv[0].endswith("powershell.exe")
    assert "-NoProfile" in argv and "-NonInteractive" in argv
    assert "Get-Partition -DiskNumber 3" in argv[-1]
    assert "Get-Volume" in argv[-1]


@pytest.mark.parametrize("stdout,expected", [("E\n", "E"), ("  F  ", "F"), ("G\r\n", "G")])
def test_resolve_drive_letter_strips_and_takes_first_character(
    monkeypatch, stdout, expected
):
    monkeypatch.setattr(
        diskpart.subprocess, "run", lambda *a, **k: _FakeResult(stdout=stdout)
    )
    assert diskpart.resolve_drive_letter(1) == expected


@pytest.mark.parametrize("stdout", ["", "   \n", None])
def test_resolve_drive_letter_fails_loudly_when_unassigned(monkeypatch, stdout):
    monkeypatch.setattr(
        diskpart.subprocess, "run", lambda *a, **k: _FakeResult(stdout=stdout)
    )
    with pytest.raises(OSError, match="drive letter"):
        diskpart.resolve_drive_letter(1)


# ---------------------------------------------------------------------------
# validate_write_options
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "scheme,filesystem,target",
    [
        ("auto", "fat32", "auto"),
        ("gpt", "ntfs", "uefi"),
        ("mbr", "exfat", "legacy"),
        ("GPT", "NTFS", "UEFI"),
        ("", "", ""),
        (None, None, None),
    ],
)
def test_validate_write_options_accepts_supported_combinations(
    scheme, filesystem, target
):
    diskpart.validate_write_options(scheme, filesystem, target)


@pytest.mark.parametrize(
    "scheme,filesystem,target,needle",
    [
        ("mbrx", "fat32", "auto", "partition scheme"),
        ("auto", "ext4", "auto", "filesystem"),
        ("auto", "fat32", "amiga", "target system"),
    ],
)
def test_validate_write_options_names_the_bad_option(
    scheme, filesystem, target, needle
):
    with pytest.raises(ValueError, match=needle):
        diskpart.validate_write_options(scheme, filesystem, target)


# ---------------------------------------------------------------------------
# prepare_partition
# ---------------------------------------------------------------------------

def test_prepare_partition_full_sequence(run_calls):
    letter = diskpart.prepare_partition(3, "gpt", "ntfs", "uefi")

    assert letter == "E"
    assert [os.path.basename(argv[0]) for argv in run_calls] == [
        "diskpart.exe",
        "powershell.exe",
        "format.com",
    ]
    assert run_calls[0][1] == "/s"
    assert "Get-Partition -DiskNumber 3" in run_calls[1][-1]
    assert run_calls[2][1] == "E:"
    assert run_calls[2][2] == "/FS:NTFS"


def test_prepare_partition_writes_the_script_to_temp(run_calls):
    diskpart.prepare_partition(3, "gpt", "fat32")
    script_path = run_calls[0][2]
    try:
        assert os.path.basename(script_path).startswith("flint-diskpart-")
        assert script_path.endswith(".txt")
        with open(script_path, encoding="utf-8") as handle:
            assert handle.read() == diskpart.build_diskpart_script(3, "gpt")
    finally:
        os.remove(script_path)


def test_prepare_partition_honours_legacy_target_system(run_calls):
    diskpart.prepare_partition(1, "auto", "fat32", "legacy")
    with open(run_calls[0][2], encoding="utf-8") as handle:
        script = handle.read()
    assert "convert mbr" in script and "active" in script


@pytest.mark.parametrize(
    "scheme,filesystem,target,needle",
    [
        ("mbrx", "fat32", "auto", "partition scheme"),
        ("auto", "ext4", "auto", "filesystem"),
        ("auto", "fat32", "amiga", "target system"),
    ],
)
def test_prepare_partition_validates_before_touching_the_disk(
    run_calls, scheme, filesystem, target, needle
):
    with pytest.raises(ValueError, match=needle):
        diskpart.prepare_partition(1, scheme, filesystem, target)
    assert run_calls == [], "diskpart must not run for an invalid option"


def test_prepare_partition_aborts_when_diskpart_fails(monkeypatch):
    calls = []

    def fake_run(*args, **kwargs):
        argv = list(args[0])
        calls.append(argv)
        if argv[0].endswith("diskpart.exe"):
            return _FakeResult(stderr="access denied", returncode=5)
        return _FakeResult(stdout="E\n")

    monkeypatch.setattr(diskpart.subprocess, "run", fake_run)
    with pytest.raises(OSError, match="diskpart"):
        diskpart.prepare_partition(1, "gpt", "fat32")
    assert len(calls) == 1, "format must not run after a failed clean"


@pytest.mark.parametrize(
    "scheme,error_stdout,expected_script",
    [
        (
            "gpt",
            (
                "DiskPart succeeded in cleaning the disk.\n"
                "The disk you specified is not MBR formatted.\n"
                "Please select an empty MBR disk to convert."
            ),
            "select disk 2\ncreate partition primary\nassign\n",
        ),
        (
            "mbr",
            (
                "DiskPart succeeded in cleaning the disk.\n"
                "The disk you specified is not GPT formatted.\n"
                "Please select an empty GPT disk to convert."
            ),
            "select disk 2\ncreate partition primary\nactive\nassign\n",
        ),
    ],
)
def test_prepare_partition_retries_without_convert_when_already_target_style(
    monkeypatch, scheme, error_stdout, expected_script
):
    diskpart_scripts = []
    calls = []

    def fake_run(*args, **kwargs):
        argv = list(args[0])
        calls.append(argv)
        if argv[0].endswith("diskpart.exe"):
            with open(argv[2], encoding="utf-8") as handle:
                diskpart_scripts.append(handle.read())
            if len(diskpart_scripts) == 1:
                return _FakeResult(stdout=error_stdout, returncode=1)
            return _FakeResult()
        if argv[0].endswith("powershell.exe"):
            return _FakeResult(stdout="E\n")
        return _FakeResult()

    monkeypatch.setattr(diskpart.subprocess, "run", fake_run)
    letter = diskpart.prepare_partition(2, scheme, "fat32")
    assert letter == "E"
    assert len(diskpart_scripts) == 2
    assert f"convert {scheme}" in diskpart_scripts[0]
    assert diskpart_scripts[1] == expected_script
    expected_style = "GPT" if scheme == "gpt" else "MBR"
    assert [os.path.basename(argv[0]) for argv in calls] == [
        "diskpart.exe",
        "powershell.exe",
        "diskpart.exe",
        "powershell.exe",
        "format.com",
    ]
    assert f"-PartitionStyle {expected_style}" in calls[1][-1]


def test_prepare_partition_assigns_letter_via_ps_when_no_volume_specified(
    monkeypatch,
):
    calls = []
    diskpart_count = 0

    def fake_run(*args, **kwargs):
        nonlocal diskpart_count
        argv = list(args[0])
        calls.append(argv)
        if argv[0].endswith("diskpart.exe"):
            diskpart_count += 1
            if diskpart_count == 1:
                return _FakeResult(
                    stdout="The disk you specified is not MBR formatted.",
                    returncode=1,
                )
            return _FakeResult(
                stdout=(
                    "DiskPart succeeded in creating the specified partition.\n"
                    "There is no volume specified."
                ),
                returncode=1,
            )
        if argv[0].endswith("powershell.exe"):
            return _FakeResult(stdout="E\n")
        return _FakeResult()

    monkeypatch.setattr(diskpart.subprocess, "run", fake_run)
    letter = diskpart.prepare_partition(2, "gpt", "fat32")
    assert letter == "E"
    assert [os.path.basename(argv[0]) for argv in calls] == [
        "diskpart.exe",
        "powershell.exe",
        "diskpart.exe",
        "powershell.exe",
        "powershell.exe",
        "format.com",
    ]
    assert "Add-PartitionAccessPath" in calls[3][-1]


def test_prepare_partition_aborts_when_no_letter_is_assigned(monkeypatch):
    calls = []

    def fake_run(*args, **kwargs):
        argv = list(args[0])
        calls.append(argv)
        return _FakeResult()  # every tool "succeeds" but prints no letter

    monkeypatch.setattr(diskpart.subprocess, "run", fake_run)
    with pytest.raises(OSError, match="drive letter"):
        diskpart.prepare_partition(1, "gpt", "fat32")
    assert [os.path.basename(argv[0]) for argv in calls] == [
        "diskpart.exe",
        "powershell.exe",
    ]
    assert not any(argv[0].endswith("format.com") for argv in calls)


# ---------------------------------------------------------------------------
# mount_iso / dismount_iso
# ---------------------------------------------------------------------------

def test_mount_iso_returns_the_mounted_letter(run_calls):
    assert diskpart.mount_iso(r"C:\isos\win.iso") == "D"
    argv = run_calls[0]
    assert "Mount-DiskImage" in argv[-1]
    assert "Get-Volume" in argv[-1]
    assert "'C:\\isos\\win.iso'" in argv[-1]


def test_mount_iso_quotes_awkward_paths(run_calls):
    diskpart.mount_iso(r"C:\O'Brien\my image.iso")
    assert "'C:\\O''Brien\\my image.iso'" in run_calls[0][-1]


@pytest.mark.parametrize("stdout", ["", "  \n"])
def test_mount_iso_fails_when_windows_assigns_no_letter(
    monkeypatch, stdout
):
    monkeypatch.setattr(
        diskpart.subprocess, "run", lambda *a, **k: _FakeResult(stdout=stdout)
    )
    with pytest.raises(OSError, match="could not mount the ISO"):
        diskpart.mount_iso("image.iso")


def test_dismount_iso_quotes_the_same_path(run_calls):
    diskpart.dismount_iso(r"C:\isos\win.iso")
    argv = run_calls[0]
    assert "Dismount-DiskImage" in argv[-1]
    assert "'C:\\isos\\win.iso'" in argv[-1]


def test_dismount_iso_surfaces_failures(monkeypatch):
    monkeypatch.setattr(
        diskpart.subprocess,
        "run",
        lambda *a, **k: _FakeResult(stderr="not mounted", returncode=1),
    )
    with pytest.raises(OSError, match="not mounted"):
        diskpart.dismount_iso("image.iso")


# ---------------------------------------------------------------------------
# copy_tree
# ---------------------------------------------------------------------------

def test_copy_tree_builds_robocopy_arguments(run_calls):
    diskpart.copy_tree("D", "E")
    argv = run_calls[0]
    assert argv[0] == "robocopy"
    assert argv[1] == "D:\\"
    assert argv[2] == "E:\\"
    assert argv[3] == "/E"
    for flag in ("/NFL", "/NDL", "/NJH", "/NJS", "/R:1", "/W:1"):
        assert flag in argv


@pytest.mark.parametrize("code", [0, 1, 2, 3, 4, 5, 6, 7])
def test_copy_tree_accepts_robocopy_success_codes(monkeypatch, code):
    monkeypatch.setattr(
        diskpart.subprocess,
        "run",
        lambda *a, **k: _FakeResult(returncode=code),
    )
    diskpart.copy_tree("D", "E")


@pytest.mark.parametrize("code", [8, 9, 16])
def test_copy_tree_rejects_robocopy_error_codes(monkeypatch, code):
    monkeypatch.setattr(
        diskpart.subprocess,
        "run",
        lambda *a, **k: _FakeResult(stderr="mismatched files", returncode=code),
    )
    with pytest.raises(OSError, match="robocopy failed copying files"):
        diskpart.copy_tree("D", "E")


def test_copy_tree_error_without_detail_is_still_readable(monkeypatch):
    monkeypatch.setattr(
        diskpart.subprocess,
        "run",
        lambda *a, **k: _FakeResult(returncode=8),
    )
    with pytest.raises(OSError) as excinfo:
        diskpart.copy_tree("D", "E")
    assert str(excinfo.value) == "robocopy failed copying files onto the drive"


def test_copy_tree_uses_the_cancellable_runner_when_watching_cancel(monkeypatch):
    seen = {}

    def fake_popen(args, is_cancelled=None, **kwargs):
        seen["args"] = list(args)
        seen["is_cancelled"] = is_cancelled
        return _FakeResult()

    monkeypatch.setattr(diskpart, "_popen_cancellable", fake_popen)
    cancel = lambda: False
    diskpart.copy_tree("D", "E", is_cancelled=cancel)

    assert seen["is_cancelled"] is cancel
    assert seen["args"][0] == "robocopy"


def test_copy_tree_propagates_cancellation(monkeypatch):
    def cancelled(*args, **kwargs):
        raise _Cancelled()

    monkeypatch.setattr(diskpart, "_popen_cancellable", cancelled)
    with pytest.raises(_Cancelled):
        diskpart.copy_tree("D", "E", is_cancelled=lambda: True)


# ---------------------------------------------------------------------------
# copy_iso_files
# ---------------------------------------------------------------------------

def test_copy_iso_files_mounts_then_unmounts(monkeypatch):
    events = []
    monkeypatch.setattr(
        diskpart, "mount_iso", lambda path: events.append(("mount", path)) or "D"
    )
    monkeypatch.setattr(
        diskpart,
        "copy_tree",
        lambda src, dst, **kw: events.append(("copy", src, dst)),
    )
    monkeypatch.setattr(
        diskpart, "dismount_iso", lambda path: events.append(("dismount", path))
    )

    diskpart.copy_iso_files(r"C:\isos\ubuntu.iso", "E")

    assert events == [
        ("mount", r"C:\isos\ubuntu.iso"),
        ("copy", "D", "E"),
        ("dismount", r"C:\isos\ubuntu.iso"),
    ]


def test_copy_iso_files_unmounts_after_a_failed_copy(monkeypatch):
    events = []
    monkeypatch.setattr(diskpart, "mount_iso", lambda _p: "D")
    monkeypatch.setattr(diskpart, "dismount_iso", lambda _p: events.append("off"))

    def fail_copy(*args, **kwargs):
        raise OSError("robocopy failed copying files onto the drive")

    monkeypatch.setattr(diskpart, "copy_tree", fail_copy)

    with pytest.raises(OSError, match="robocopy"):
        diskpart.copy_iso_files("image.iso", "E")
    assert events == ["off"]


def test_copy_iso_files_unmounts_after_cancel(monkeypatch):
    events = []
    monkeypatch.setattr(diskpart, "mount_iso", lambda _p: "D")
    monkeypatch.setattr(diskpart, "dismount_iso", lambda _p: events.append("off"))

    def cancel_copy(*args, **kwargs):
        raise _Cancelled()

    monkeypatch.setattr(diskpart, "copy_tree", cancel_copy)

    with pytest.raises(_Cancelled):
        diskpart.copy_iso_files("image.iso", "E", is_cancelled=lambda: True)
    assert events == ["off"]


def test_copy_iso_files_forwards_the_cancel_callback(monkeypatch):
    seen = {}
    monkeypatch.setattr(diskpart, "mount_iso", lambda _p: "D")
    monkeypatch.setattr(diskpart, "dismount_iso", lambda _p: None)
    monkeypatch.setattr(
        diskpart,
        "copy_tree",
        lambda src, dst, **kw: seen.update(kw, src=src, dst=dst),
    )

    cancel = lambda: False
    diskpart.copy_iso_files("image.iso", "E", is_cancelled=cancel)

    assert seen["is_cancelled"] is cancel
    assert seen["src"] == "D" and seen["dst"] == "E"


# ---------------------------------------------------------------------------
# _find_windows_image
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "present,expected",
    [
        ({"install.wim", "install.esd", "install.swm"}, "install.wim"),
        ({"install.esd", "install.swm"}, "install.esd"),
        ({"install.swm"}, "install.swm"),
        (set(), None),
        ({"boot.wim"}, None),
    ],
)
def test_find_windows_image_prefers_wim_then_esd_then_swm(
    monkeypatch, present, expected
):
    def fake_isfile(path):
        return os.path.basename(path).lower() in present

    monkeypatch.setattr(diskpart.os.path, "isfile", fake_isfile)
    found = diskpart._find_windows_image("D")
    if expected is None:
        assert found is None
    else:
        assert found.lower().endswith(expected)
        assert "D:" in found
        assert os.path.basename(os.path.dirname(found)).lower() == "sources"


# ---------------------------------------------------------------------------
# apply_windows_image
# ---------------------------------------------------------------------------

def test_apply_windows_image_applies_then_installs_boot_files(
    run_calls, monkeypatch
):
    monkeypatch.setattr(
        diskpart,
        "_find_windows_image",
        lambda letter: f"{letter}:\\sources\\install.wim",
    )

    diskpart.apply_windows_image(r"C:\isos\win.iso", "E")

    assert "Mount-DiskImage" in run_calls[0][-1]  # mount first
    dism = run_calls[1]
    assert dism[0].endswith("dism.exe")
    assert dism[1] == "/Apply-Image"
    assert dism[2] == "/ImageFile:D:\\sources\\install.wim"
    assert dism[3] == "/Index:1"
    assert dism[4] == "/ApplyDir:E:\\"
    bcdboot = run_calls[2]
    assert bcdboot[0].endswith("bcdboot.exe")
    assert bcdboot[1] == "E:\\Windows"
    assert bcdboot[2:] == ["/f", "ALL"]
    assert "Dismount-DiskImage" in run_calls[-1][-1]


def test_apply_windows_image_forwards_cancel_to_dism(monkeypatch):
    events = []
    monkeypatch.setattr(
        diskpart, "mount_iso", lambda _p: events.append("mount") or "D"
    )
    monkeypatch.setattr(
        diskpart, "dismount_iso", lambda _p: events.append("dismount")
    )
    monkeypatch.setattr(
        diskpart, "_find_windows_image", lambda _l: "D:\\sources\\install.wim"
    )

    def fake_cancellable(args, is_cancelled=None, **kwargs):
        events.append(("dism", is_cancelled))

    monkeypatch.setattr(diskpart, "_run_cancellable", fake_cancellable)
    monkeypatch.setattr(
        diskpart, "_run", lambda args: events.append(("bcdboot", list(args)))
    )

    cancel = lambda: True
    diskpart.apply_windows_image("win.iso", "E", is_cancelled=cancel)

    assert events[0] == "mount"
    assert events[1] == ("dism", cancel)
    assert events[2][0] == "bcdboot"
    assert events[3] == "dismount"


def test_apply_windows_image_fails_when_the_image_has_no_install_image(
    monkeypatch,
):
    events = []
    monkeypatch.setattr(diskpart, "mount_iso", lambda _p: "D")
    monkeypatch.setattr(
        diskpart, "dismount_iso", lambda _p: events.append("dismount")
    )
    monkeypatch.setattr(diskpart, "_find_windows_image", lambda _l: None)

    with pytest.raises(OSError, match="install.wim"):
        diskpart.apply_windows_image("win.iso", "E")
    assert events == ["dismount"], "the ISO must always be unmounted"


def test_apply_windows_image_unmounts_when_dism_fails(monkeypatch):
    events = []
    monkeypatch.setattr(diskpart, "mount_iso", lambda _p: "D")
    monkeypatch.setattr(
        diskpart, "dismount_iso", lambda _p: events.append("dismount")
    )
    monkeypatch.setattr(
        diskpart, "_find_windows_image", lambda _l: "D:\\sources\\install.wim"
    )

    def fail_dism(*args, **kwargs):
        events.append("dism")
        raise OSError("dism.exe failed: 0x80070057")

    monkeypatch.setattr(diskpart, "_run_cancellable", fail_dism)
    monkeypatch.setattr(
        diskpart, "_run", lambda args: events.append("bcdboot")
    )

    with pytest.raises(OSError, match="0x80070057"):
        diskpart.apply_windows_image("win.iso", "E")
    assert events == ["dism", "dismount"], "bcdboot must not run"


def test_apply_windows_image_skips_bcdboot_after_a_failed_apply(monkeypatch):
    """bcdboot needs the applied image; it must never run on a bare disk."""
    called = []
    monkeypatch.setattr(diskpart, "mount_iso", lambda _p: "D")
    monkeypatch.setattr(diskpart, "dismount_iso", lambda _p: None)
    monkeypatch.setattr(
        diskpart, "_find_windows_image", lambda _l: "D:\\sources\\install.wim"
    )
    monkeypatch.setattr(
        diskpart,
        "_run_cancellable",
        lambda *a, **k: (_ for _ in ()).throw(OSError("dism failed")),
    )
    monkeypatch.setattr(diskpart, "_run", lambda args: called.append(args))

    with pytest.raises(OSError):
        diskpart.apply_windows_image("win.iso", "E")
    assert called == []


# ---------------------------------------------------------------------------
# Windows-only guard
# ---------------------------------------------------------------------------

def test_every_entry_point_refuses_to_run_off_windows(monkeypatch):
    monkeypatch.setattr(os, "name", "posix")
    calls = [
        lambda: diskpart.run_format("E", "fat32"),
        lambda: diskpart.resolve_drive_letter(1),
        lambda: diskpart.prepare_partition(1, "gpt", "fat32"),
        lambda: diskpart.mount_iso("image.iso"),
        lambda: diskpart.dismount_iso("image.iso"),
        lambda: diskpart.copy_tree("D", "E"),
        lambda: diskpart.copy_iso_files("image.iso", "E"),
        lambda: diskpart.apply_windows_image("image.iso", "E"),
    ]
    for call in calls:
        with pytest.raises(NotImplementedError, match="Windows"):
            call()


def test_option_validation_still_runs_off_windows():
    """Validation is pure, so it must not need Windows to report a typo."""
    with pytest.raises(ValueError, match="filesystem"):
        diskpart.validate_write_options("gpt", "ext4", "auto")
