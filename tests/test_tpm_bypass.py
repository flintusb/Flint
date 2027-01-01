"""Tests for core.tpm_bypass — Windows 11 TPM bypass."""

from __future__ import annotations

import os
import stat
from unittest.mock import MagicMock, patch

import pytest

from core import tpm_bypass


def test_patch_boot_wim_raises_when_missing(tmp_path: object) -> None:
    with pytest.raises(OSError, match="boot.wim not found"):
        tpm_bypass.patch_boot_wim_on_usb("Z")


def test_make_writable_clears_readonly_attribute(tmp_path) -> None:
    """ISO copies mark boot.wim read-only; DISM cannot mount it rw until
    the bit is cleared."""
    wim = tmp_path / "boot.wim"
    wim.write_bytes(b"wim")
    wim.chmod(stat.S_IREAD)
    assert not os.access(wim, os.W_OK)

    tpm_bypass._make_writable(str(wim))

    assert os.access(wim, os.W_OK)
    assert os.stat(wim).st_mode & stat.S_IWRITE


@patch("core.tpm_bypass._unmount")
@patch("core.tpm_bypass._inject_registry")
@patch("core.tpm_bypass._mount")
@patch("core.tpm_bypass._make_writable")
@patch("core.tpm_bypass.os.path.isfile", return_value=True)
def test_patch_boot_wim_clears_readonly_before_mount(
    mock_isfile: MagicMock,
    mock_writable: MagicMock,
    mock_mount: MagicMock,
    mock_inject: MagicMock,
    mock_unmount: MagicMock,
) -> None:
    tpm_bypass.patch_boot_wim_on_usb("E")

    mock_writable.assert_called_once_with("E:\\sources\\boot.wim")


@patch("core.tpm_bypass._unmount")
@patch("core.tpm_bypass._inject_registry")
@patch("core.tpm_bypass._mount")
@patch("core.tpm_bypass.os.path.isfile", return_value=True)
def test_patch_boot_wim_calls_dism_and_reg(
    mock_isfile: MagicMock,
    mock_mount: MagicMock,
    mock_inject: MagicMock,
    mock_unmount: MagicMock,
    tmp_path: MagicMock,
) -> None:
    tpm_bypass.patch_boot_wim_on_usb("E")

    mock_mount.assert_called_once()
    mock_inject.assert_called_once()
    mock_unmount.assert_called_once()
    # Verify the mount was called with the correct boot.wim path
    call_args = mock_mount.call_args[0]
    assert call_args[0] == "E:\\sources\\boot.wim"


@patch("core.tpm_bypass.subprocess.run")
def test_mount_calls_dism(mock_run: MagicMock) -> None:
    mock_run.return_value = MagicMock(returncode=0)
    tpm_bypass._mount("D:\\sources\\boot.wim", "C:\\mount")
    call_args = mock_run.call_args[0][0]
    assert "dism.exe" in call_args[0]
    assert "/Mount-Wim" in call_args
    assert "/Index:2" in call_args


@patch("core.tpm_bypass.subprocess.run")
def test_unmount_calls_dism(mock_run: MagicMock) -> None:
    mock_run.return_value = MagicMock(returncode=0)
    tpm_bypass._unmount("C:\\mount")
    call_args = mock_run.call_args[0][0]
    assert "/Unmount-Image" in call_args
    assert "/Commit" in call_args


@patch("core.tpm_bypass.subprocess.run")
def test_inject_registry_loads_hive_and_adds_keys(
    mock_run: MagicMock,
    tmp_path: MagicMock,
) -> None:
    mount_dir = str(tmp_path)
    win_config = os.path.join(
        mount_dir, "Windows", "System32", "config"
    )
    os.makedirs(win_config)
    with open(os.path.join(win_config, "SYSTEM"), "wb") as f:
        f.write(b"\x00" * 16)

    mock_run.return_value = MagicMock(returncode=0)
    tpm_bypass._inject_registry(mount_dir)

    calls = mock_run.call_args_list
    assert len(calls) == 5

    load_call = calls[0][0][0]
    assert "reg.exe" in load_call[0]
    assert "load" in load_call

    for i, name in enumerate(
        ("BypassTPMCheck", "BypassSecureBootCheck", "BypassRAMCheck"),
        start=1,
    ):
        add_call = calls[i][0][0]
        assert "add" in add_call
        assert name in add_call

    unload_call = calls[4][0][0]
    assert "unload" in unload_call


@patch("core.tpm_bypass.subprocess.run")
def test_inject_registry_raises_on_missing_hive(
    mock_run: MagicMock,
    tmp_path: MagicMock,
) -> None:
    mount_dir = str(tmp_path)
    os.makedirs(os.path.join(mount_dir, "Windows", "System32", "config"))
    mock_run.return_value = MagicMock(returncode=0)

    with pytest.raises(OSError, match="SYSTEM hive not found"):
        tpm_bypass._inject_registry(mount_dir)


# ---------------------------------------------------------------------------
# failure surfaces: the copy succeeded, the patch did not; retries stay clean
# ---------------------------------------------------------------------------


def _hive_tree(tmp_path) -> str:
    mount_dir = str(tmp_path)
    win_config = os.path.join(mount_dir, "Windows", "System32", "config")
    os.makedirs(win_config, exist_ok=True)
    with open(os.path.join(win_config, "SYSTEM"), "wb") as f:
        f.write(b"\x00" * 16)
    return mount_dir


def _runner(calls, fail_on):
    """subprocess.run stand-in that records argv and fails on one step."""

    def run(argv, **kwargs):
        argv = list(argv)
        calls.append(argv)
        if fail_on in argv:
            raise tpm_bypass.subprocess.CalledProcessError(
                1, argv, stderr="access is denied"
            )
        return MagicMock(returncode=0)

    return run


@patch("core.tpm_bypass.subprocess.run")
def test_inject_registry_unloads_hive_when_add_fails(
    mock_run: MagicMock,
    tmp_path: MagicMock,
) -> None:
    mount_dir = _hive_tree(tmp_path)
    calls: list[list[str]] = []
    mock_run.side_effect = _runner(calls, "add")

    with pytest.raises(tpm_bypass.TpmBypassError) as excinfo:
        tpm_bypass._inject_registry(mount_dir)

    assert excinfo.value.cleanup_ok is True
    assert "could not patch" in str(excinfo.value)
    # The hive is still unloaded even though the reg add failed.
    assert any(c[1] == "unload" for c in calls)
    assert calls[-1][1] == "unload"


@patch("core.tpm_bypass.subprocess.run")
def test_inject_registry_reports_hive_that_stays_loaded(
    mock_run: MagicMock,
    tmp_path: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mount_dir = _hive_tree(tmp_path)
    monkeypatch.setattr(tpm_bypass, "_UNLOAD_RETRY_DELAY", 0)
    calls: list[list[str]] = []
    mock_run.side_effect = _runner(calls, "unload")

    with pytest.raises(tpm_bypass.TpmBypassError) as excinfo:
        tpm_bypass._inject_registry(mount_dir)

    assert excinfo.value.cleanup_ok is False
    assert "could not be unloaded" in str(excinfo.value)
    assert "reg unload HKLM\\OFFLINE" in str(excinfo.value)
    # The unload is retried rather than attempted once and abandoned.
    unload_calls = [c for c in calls if c[1] == "unload"]
    assert len(unload_calls) == tpm_bypass._UNLOAD_RETRIES


@patch("core.tpm_bypass.os.path.isfile", return_value=True)
@patch("core.tpm_bypass._mount")
def test_patch_boot_wim_mount_failure_says_copy_completed(
    mock_mount: MagicMock,
    mock_isfile: MagicMock,
) -> None:
    mock_mount.side_effect = tpm_bypass.subprocess.CalledProcessError(
        1, ["dism.exe"], stderr="not a valid wim"
    )

    with pytest.raises(tpm_bypass.TpmBypassError) as excinfo:
        tpm_bypass.patch_boot_wim_on_usb("E")

    message = str(excinfo.value)
    assert "TPM bypass could not patch" in message
    assert "copied image is intact" in message
    assert "flint bypass-tpm --drive E:" in message
    # The old wording reported a completed copy as failed.
    assert "after the image was copied" not in message
    assert "reported as failed" not in message
    assert "re-running the flash" not in message


@patch("core.tpm_bypass.os.path.isfile", return_value=True)
@patch("core.tpm_bypass._unmount")
@patch("core.tpm_bypass._inject_registry")
@patch("core.tpm_bypass._mount")
def test_patch_boot_wim_unmounts_when_inject_fails(
    mock_mount: MagicMock,
    mock_inject: MagicMock,
    mock_unmount: MagicMock,
    mock_isfile: MagicMock,
) -> None:
    mock_inject.side_effect = tpm_bypass.TpmBypassError("labconfig denied")

    with pytest.raises(tpm_bypass.TpmBypassError) as excinfo:
        tpm_bypass.patch_boot_wim_on_usb("E")

    mock_unmount.assert_called_once()
    message = str(excinfo.value)
    assert "labconfig denied" in message
    assert "copied image is intact" in message
    assert "flint bypass-tpm --drive E:" in message
    assert excinfo.value.cleanup_ok is True


@patch("core.tpm_bypass.os.path.isfile", return_value=True)
@patch("core.tpm_bypass._cleanup_wim")
@patch("core.tpm_bypass._unmount")
@patch("core.tpm_bypass._inject_registry")
@patch("core.tpm_bypass._mount")
def test_patch_boot_wim_keeps_cause_when_unmount_fails(
    mock_mount: MagicMock,
    mock_inject: MagicMock,
    mock_unmount: MagicMock,
    mock_cleanup: MagicMock,
    mock_isfile: MagicMock,
) -> None:
    mock_inject.side_effect = tpm_bypass.TpmBypassError("labconfig denied")
    mock_unmount.side_effect = tpm_bypass.subprocess.CalledProcessError(
        1, ["dism.exe", "/Unmount-Image"], stderr="the image is in use"
    )
    mock_cleanup.return_value = tpm_bypass.subprocess.CalledProcessError(
        1, ["dism.exe", "/Cleanup-WIM"], stderr="still mounted"
    )

    with pytest.raises(tpm_bypass.TpmBypassError) as excinfo:
        tpm_bypass.patch_boot_wim_on_usb("E")

    message = str(excinfo.value)
    assert "labconfig denied" in message
    assert "could not unmount" in message
    assert "Cleanup-WIM" in message
    assert "also failed" in message
    assert "flint bypass-tpm --drive E:" in message
    assert excinfo.value.cleanup_ok is False
    mock_cleanup.assert_called_once_with()


@patch("core.tpm_bypass.os.path.isfile", return_value=True)
@patch("core.tpm_bypass._cleanup_wim", return_value=None)
@patch("core.tpm_bypass._unmount")
@patch("core.tpm_bypass._inject_registry")
@patch("core.tpm_bypass._mount")
def test_patch_boot_wim_cleanup_releases_stuck_mount(
    mock_mount: MagicMock,
    mock_inject: MagicMock,
    mock_unmount: MagicMock,
    mock_cleanup: MagicMock,
    mock_isfile: MagicMock,
) -> None:
    mock_unmount.side_effect = tpm_bypass.subprocess.CalledProcessError(
        1, ["dism.exe", "/Unmount-Image"], stderr="the image is in use"
    )

    with pytest.raises(tpm_bypass.TpmBypassError) as excinfo:
        tpm_bypass.patch_boot_wim_on_usb("E")

    message = str(excinfo.value)
    assert "could not unmount" in message
    assert "Cleanup-WIM` released the leftover mount" in message
    assert excinfo.value.cleanup_ok is True
    assert "flint bypass-tpm --drive E:" in message
    mock_cleanup.assert_called_once_with()


@patch("core.tpm_bypass.os.path.isfile", return_value=True)
@patch("core.tpm_bypass._unmount")
@patch("core.tpm_bypass._inject_registry")
@patch("core.tpm_bypass._mount")
def test_patch_boot_wim_flags_leftover_hive_for_retry(
    mock_mount: MagicMock,
    mock_inject: MagicMock,
    mock_unmount: MagicMock,
    mock_isfile: MagicMock,
) -> None:
    mock_inject.side_effect = tpm_bypass.TpmBypassError(
        "HKLM\\OFFLINE could not be unloaded", cleanup_ok=False
    )

    with pytest.raises(tpm_bypass.TpmBypassError) as excinfo:
        tpm_bypass.patch_boot_wim_on_usb("E")

    assert excinfo.value.cleanup_ok is False
    assert "reg unload HKLM\\OFFLINE" in str(excinfo.value)


@patch("core.tpm_bypass.subprocess.run")
def test_unload_hive_retries_then_gives_up(
    mock_run: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tpm_bypass, "_UNLOAD_RETRY_DELAY", 0)
    mock_run.side_effect = tpm_bypass.subprocess.CalledProcessError(
        1, ["reg.exe"], stderr="in use"
    )

    error = tpm_bypass._unload_hive("HKLM\\OFFLINE")

    assert isinstance(error, tpm_bypass.subprocess.CalledProcessError)
    assert mock_run.call_count == tpm_bypass._UNLOAD_RETRIES


# ---------------------------------------------------------------------------
# preflight: fail before the target is touched when DISM/WIM tools are absent
# ---------------------------------------------------------------------------


def test_prerequisite_files_cover_dism_and_wim_components() -> None:
    names = {name for name, _ in tpm_bypass._prerequisite_files()}
    assert names == {
        "dism.exe",
        "reg.exe",
        "wimgapi.dll",
        "wimserv.exe",
        r"drivers\wimmount.sys",
        r"drivers\wof.sys",
    }


def test_missing_prerequisites_reports_absent_components(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    present = {
        os.path.join(tpm_bypass._SYSTEM32, "dism.exe"),
        os.path.join(tpm_bypass._SYSTEM32, "reg.exe"),
    }
    monkeypatch.setattr(
        tpm_bypass.os.path,
        "isfile",
        lambda path: path in present,
    )

    missing = tpm_bypass.missing_prerequisites()
    assert "dism.exe" not in missing
    assert "reg.exe" not in missing
    assert "wimgapi.dll" in missing
    assert "wimserv.exe" in missing
    assert r"drivers\wimmount.sys" in missing
    assert r"drivers\wof.sys" in missing

    problem = tpm_bypass.preflight_error()
    assert problem is not None
    assert "wimgapi.dll" in problem
    assert "DISM" in problem


def test_preflight_error_is_none_when_all_prerequisites_exist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tpm_bypass.os.path, "isfile", lambda path: True)
    assert tpm_bypass.missing_prerequisites() == []
    assert tpm_bypass.preflight_error() is None


# ---------------------------------------------------------------------------
# unmount retry with exponential backoff, then Cleanup-WIM
# ---------------------------------------------------------------------------


@patch("core.tpm_bypass.subprocess.run")
def test_unmount_retries_with_backoff_then_succeeds(
    mock_run: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(tpm_bypass.time, "sleep", sleeps.append)
    failure = tpm_bypass.subprocess.CalledProcessError(
        1, ["dism.exe", "/Unmount-Image"], stderr="in use"
    )
    mock_run.side_effect = [failure, failure, MagicMock(returncode=0)]

    tpm_bypass._unmount("C:\\mount")

    assert mock_run.call_count == tpm_bypass._UNMOUNT_RETRIES
    assert sleeps == [
        tpm_bypass._UNMOUNT_RETRY_DELAY,
        tpm_bypass._UNMOUNT_RETRY_DELAY * 2,
    ]


@patch("core.tpm_bypass.subprocess.run")
def test_unmount_retries_then_raises_last_failure(
    mock_run: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(tpm_bypass.time, "sleep", sleeps.append)
    failure = tpm_bypass.subprocess.CalledProcessError(
        1, ["dism.exe", "/Unmount-Image"], stderr="in use"
    )
    mock_run.side_effect = failure

    with pytest.raises(tpm_bypass.subprocess.CalledProcessError) as excinfo:
        tpm_bypass._unmount("C:\\mount")

    assert excinfo.value is failure
    assert mock_run.call_count == tpm_bypass._UNMOUNT_RETRIES
    assert sleeps == [
        tpm_bypass._UNMOUNT_RETRY_DELAY,
        tpm_bypass._UNMOUNT_RETRY_DELAY * 2,
    ]


@patch("core.tpm_bypass.subprocess.run")
def test_cleanup_wim_runs_dism_and_reports_success(
    mock_run: MagicMock,
) -> None:
    mock_run.return_value = MagicMock(returncode=0)

    assert tpm_bypass._cleanup_wim() is None
    argv = mock_run.call_args[0][0]
    assert argv == [tpm_bypass._DISM, "/Cleanup-WIM"]


@patch("core.tpm_bypass.subprocess.run")
def test_cleanup_wim_returns_failure_instead_of_raising(
    mock_run: MagicMock,
) -> None:
    failure = tpm_bypass.subprocess.CalledProcessError(
        1, ["dism.exe", "/Cleanup-WIM"], stderr="still mounted"
    )
    mock_run.side_effect = failure

    assert tpm_bypass._cleanup_wim() is failure


@patch("core.tpm_bypass._cleanup_wim")
@patch("core.tpm_bypass._unmount")
@patch("core.tpm_bypass._inject_registry")
@patch("core.tpm_bypass._mount")
def test_apply_patch_folds_cleanup_failure_into_cleanup_ok(
    mock_mount: MagicMock,
    mock_inject: MagicMock,
    mock_unmount: MagicMock,
    mock_cleanup: MagicMock,
) -> None:
    mock_unmount.side_effect = tpm_bypass.subprocess.CalledProcessError(
        1, ["dism.exe", "/Unmount-Image"], stderr="in use"
    )
    mock_cleanup.return_value = tpm_bypass.subprocess.CalledProcessError(
        1, ["dism.exe", "/Cleanup-WIM"], stderr="stuck"
    )

    error = tpm_bypass._apply_patch("E:\\sources\\boot.wim", "C:\\mount")

    assert error is not None
    assert error.cleanup_ok is False
    assert "Cleanup-WIM" in str(error)
    mock_inject.assert_called_once()
    mock_cleanup.assert_called_once_with()
