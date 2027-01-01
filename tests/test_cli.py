"""CLI headless mode: argument parsing, validation and command dispatch
(real drives and workers are never touched; both are faked). Data and
``RESULT`` lines go to stdout, progress/notes go to stderr."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from core import cli

# The autouse ``_no_elevation`` fixture replaces ``ensure_elevated`` for every
# test.  The two A-02 tests below exercise the real implementation, so they
# put this reference back (their monkeypatch restores the stub afterwards).
_REAL_ENSURE_ELEVATED = cli.ensure_elevated


def _fake_drives(_detector: object | None = None):
    return [
        {
            "physical_path": r"\\.\PHYSICALDRIVE3",
            "serial": "ABC1234",
            "model": "USB Stick",
            "size_gb": 16,
            "letter": "E",
            "letters": ["E"],
            "bus_type": "USB",
            "name": "USB Stick",
        }
    ]


@pytest.fixture(autouse=True)
def _no_elevation(monkeypatch):
    monkeypatch.setattr(cli, "ensure_elevated", lambda argv: None)


@pytest.fixture(autouse=True)
def _safe_test_source_mapping(monkeypatch):
    """Keep ordinary CLI tests off real volume/WMI mapping.

    Tests that exercise source-on-target policy patch ``disk_relation`` explicitly.
    """
    from core import drives

    monkeypatch.setattr(
        drives,
        "disk_relation",
        lambda image_path, target_path: drives.DiskRelation.DIFFERENT_DISK,
    )


@pytest.fixture(autouse=True)
def _reset_json():
    """main() sets the module-global _JSON flag; each test starts clean."""
    cli._JSON = False
    yield
    cli._JSON = False


def test_opts_parsing():
    opts, error = cli._opts(
        ["--image", "a.iso", "--drive", "E", "--confirm", "ABC1234", "--verify"]
    )
    assert error is None
    assert opts == {
        "image": "a.iso",
        "drive": "E",
        "confirm": "ABC1234",
        "verify": True,
    }


def test_opts_missing_value():
    _, error = cli._opts(["--image"])
    assert error == "requires --image <file>"


def test_opts_unknown_option():
    _, error = cli._opts(["--explode"])
    assert error == "unknown option: --explode"


def test_main_unknown_command(capsys):
    assert cli.main(["frobnicate"]) == cli.EXIT_USAGE
    assert "unknown command: frobnicate" in capsys.readouterr().err


def test_flash_rejects_missing_image_file(tmp_path):
    rc = cli._cmd_flash({"image": str(tmp_path / "nope.iso"), "drive": "E"})
    assert rc == cli.EXIT_USAGE


def test_flash_drive_not_found(tmp_path, monkeypatch, capsys):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", list)
    rc = cli._cmd_flash({"image": str(image), "drive": "E"})
    assert rc == cli.EXIT_USAGE
    assert "drive not found" in capsys.readouterr().out


def test_flash_confirmation_must_match_serial(tmp_path, monkeypatch, capsys):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    rc = cli._cmd_flash({"image": str(image), "drive": "E", "confirm": "WRONG"})
    assert rc == cli.EXIT_USAGE
    assert "does not match the drive serial" in capsys.readouterr().out


def test_flash_happy_path(tmp_path, monkeypatch, capsys):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    monkeypatch.setattr(cli, "_run_worker", lambda worker: (True, ""))

    rc = cli._cmd_flash(
        {"image": str(image), "drive": "E", "confirm": "ABC1234"}
    )

    assert rc == cli.EXIT_OK
    assert "RESULT ok" in capsys.readouterr().out


def test_flash_failure_exit_code(tmp_path, monkeypatch, capsys):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    monkeypatch.setattr(cli, "_run_worker", lambda worker: (False, "boom"))

    rc = cli._cmd_flash(
        {"image": str(image), "drive": "E", "confirm": "ABC1234"}
    )

    assert rc == cli.EXIT_FAIL
    assert "RESULT fail: boom" in capsys.readouterr().out


def test_wipe_unknown_method_rejected(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    rc = cli._cmd_wipe(
        {
            "drive": "E",
            "confirm": "ABC1234",
            "method": "flames",
        }
    )
    assert rc == cli.EXIT_USAGE
    assert "must be one of" in capsys.readouterr().out


def test_wipe_valid_method_dispatches(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    monkeypatch.setattr(cli, "_run_worker", lambda worker: (True, ""))
    worker_used = []

    def _capture_worker(worker):
        worker_used.append(worker.method)
        worker.verified.emit(True, "zeros confirmed")
        return True, ""

    monkeypatch.setattr(cli, "_run_worker", _capture_worker)
    rc = cli._cmd_wipe(
        {"drive": "E", "confirm": "ABC1234", "method": "dod"}
    )
    assert rc == cli.EXIT_OK
    assert worker_used == ["dod"]
    from core.history import load_history

    records = [e for e in load_history() if e.get("operation") == "wipe"]
    assert records, "a destructive CLI wipe must be recorded"
    assert records[-1]["success"] is True
    assert records[-1]["verified"] is True
    assert records[-1]["wipe_verified"] == "zeros confirmed"
    assert records[-1]["drive_serial"] == "ABC1234"


def test_flash_refuses_unknown_source_disk(tmp_path, monkeypatch, capsys):
    """A local image whose disk cannot be mapped must not be assumed safe."""
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    from core import drives

    monkeypatch.setattr(
        drives, "DriveDetector", lambda: _FakeDetector(set())
    )
    monkeypatch.setattr(
        drives,
        "disk_relation",
        lambda image_path, target: drives.DiskRelation.UNKNOWN,
    )
    started: list = []
    monkeypatch.setattr(
        cli, "_run_worker", lambda worker: started.append(worker) or (True, "")
    )

    rc = cli._cmd_flash(
        {"image": str(image), "drive": "E", "confirm": "ABC1234"}
    )

    assert rc == cli.EXIT_USAGE
    assert "could not determine" in capsys.readouterr().out.lower()
    assert started == []


def test_flash_refuses_source_on_target_disk(tmp_path, monkeypatch, capsys):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    from core import drives

    monkeypatch.setattr(
        drives, "DriveDetector", lambda: _FakeDetector(set())
    )
    monkeypatch.setattr(
        drives,
        "disk_relation",
        lambda image_path, target: drives.DiskRelation.SAME_DISK,
    )
    started: list = []
    monkeypatch.setattr(
        cli, "_run_worker", lambda worker: started.append(worker) or (True, "")
    )

    rc = cli._cmd_flash(
        {"image": str(image), "drive": "E", "confirm": "ABC1234"}
    )

    assert rc == cli.EXIT_USAGE
    assert "stored on the target drive" in capsys.readouterr().out
    assert started == []


def test_queue_refuses_source_on_target_disk(
    tmp_path, monkeypatch, capsys
):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    queue_file = tmp_path / "queue.txt"
    queue_file.write_text(str(image), encoding="utf-8")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    from core import drives

    monkeypatch.setattr(
        drives, "DriveDetector", lambda: _FakeDetector(set())
    )
    monkeypatch.setattr(
        drives,
        "disk_relation",
        lambda image_path, target: drives.DiskRelation.SAME_DISK,
    )
    started: list = []
    monkeypatch.setattr(
        cli, "_run_worker", lambda worker: started.append(worker) or (True, "")
    )

    rc = cli._cmd_queue(
        {"file": str(queue_file), "drive": "E", "confirm": "ABC1234"}
    )

    assert rc == cli.EXIT_USAGE
    assert "stored on the target drive" in capsys.readouterr().out
    assert started == []


def test_backup_requires_out(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    rc = cli._cmd_backup({"drive": "E", "confirm": "ABC1234"})
    assert rc == cli.EXIT_USAGE
    assert "--out" in capsys.readouterr().out


def test_clone_rejects_same_drive(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    rc = cli._cmd_clone(
        {"from": "E", "to": r"\\.\PHYSICALDRIVE3", "confirm": "ABC1234"}
    )
    assert rc == cli.EXIT_USAGE
    assert "same drive" in capsys.readouterr().out


def test_clone_requires_target_confirmation(tmp_path, monkeypatch, capsys):
    two_drives = [dict(d) for d in _fake_drives()]
    second = dict(two_drives[0])
    second["physical_path"] = r"\\.\PHYSICALDRIVE4"
    second["serial"] = "ZZZ999"
    second["letter"] = "F"
    second["letters"] = ["F"]
    two_drives.append(second)
    monkeypatch.setattr(cli, "_detect_drives", lambda: two_drives)

    rc = cli._cmd_clone({"from": "E", "to": "F", "confirm": "NOPE"})
    assert rc == cli.EXIT_USAGE
    assert "does not match the drive serial" in capsys.readouterr().out


def test_queue_missing_file():
    assert cli._cmd_queue({"file": "does-not-exist.txt"}) == cli.EXIT_USAGE


def test_queue_empty_file(tmp_path, capsys):
    queue_file = tmp_path / "queue.txt"
    queue_file.write_text("# nothing here\n\n")
    rc = cli._cmd_queue({"file": str(queue_file)})
    assert rc == cli.EXIT_USAGE
    assert "no valid images" in capsys.readouterr().out


def test_queue_happy_path_with_quoted_paths(tmp_path, monkeypatch, capsys):
    first = tmp_path / "one.iso"
    second = tmp_path / "two.iso"
    first.write_bytes(b"1")
    second.write_bytes(b"2")
    queue_file = tmp_path / "queue.txt"
    queue_file.write_text(f'"{first}"\n"{second}"\n')
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    started: list[str] = []

    def _fake_run(worker):
        started.append(worker.iso_path)
        return True, ""

    monkeypatch.setattr(cli, "_run_worker", _fake_run)
    rc = cli._cmd_queue(
        {"file": str(queue_file), "drive": "E", "confirm": "ABC1234"}
    )
    assert rc == cli.EXIT_OK
    assert started == [str(first), str(second)]


def test_queue_happy_path_with_relative_paths(tmp_path, monkeypatch, capsys):
    img = tmp_path / "a.iso"
    img.write_bytes(b"data")
    queue_file = tmp_path / "queue.txt"
    queue_file.write_text("a.iso\n")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    started: list[str] = []

    def _fake_run(worker):
        started.append(worker.iso_path)
        return True, ""

    monkeypatch.setattr(cli, "_run_worker", _fake_run)
    rc = cli._cmd_queue(
        {"file": str(queue_file), "drive": "E", "confirm": "ABC1234"}
    )
    assert rc == cli.EXIT_OK
    assert started == [str(img)]


def test_queue_flashes_every_image_then_reports_count(
    tmp_path, monkeypatch, capsys
):
    first = tmp_path / "one.iso"
    second = tmp_path / "two.iso"
    first.write_bytes(b"1")
    second.write_bytes(b"2")
    queue_file = tmp_path / "queue.txt"
    queue_file.write_text(f"{first}\n\n# comment\n{second}\n")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    started: list[str] = []

    def _fake_run(worker):
        started.append(worker.iso_path)
        return True, ""

    monkeypatch.setattr(cli, "_run_worker", _fake_run)
    rc = cli._cmd_queue(
        {"file": str(queue_file), "drive": "E", "confirm": "ABC1234"}
    )
    assert rc == cli.EXIT_OK
    assert started == [str(first), str(second)]
    assert "queue complete (2 images)" in capsys.readouterr().out


def test_main_dispatches_flash_command(tmp_path, monkeypatch, capsys):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    monkeypatch.setattr(cli, "_run_worker", lambda worker: (True, ""))

    rc = cli.main(
        [
            "--cli",
            "flash",
            "--image",
            str(image),
            "--drive",
            "E",
            "--confirm",
            "ABC1234",
            "--verify",
        ]
    )

    assert rc == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "RESULT ok" in out


def test_help_prints_usage(capsys):
    assert cli.main(["--help"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "Usage: flint <command>" in out
    assert "list" in out
    assert "nist" in out


def test_help_command_exits_ok(capsys):
    assert cli.main(["help"]) == cli.EXIT_OK
    assert "Usage: flint <command>" in capsys.readouterr().out


def test_version_flag(capsys):
    from core.version import APP_VERSION

    assert cli.main(["--cli", "--version"]) == cli.EXIT_OK
    captured = capsys.readouterr()
    assert f"Flint  v{APP_VERSION}" in captured.err


def test_list_prints_drives_with_serials(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    rc = cli.main(["--cli", "list"])
    assert rc == cli.EXIT_OK
    captured = capsys.readouterr()
    assert "ABC1234" in captured.err
    assert "RESULT ok: 1 drive(s) listed" in captured.out


def test_list_prints_a_long_serial_in_full(monkeypatch, capsys):
    """The serial shown by `list` is exactly what --confirm validates."""
    long_serial = "4C5300012705091123456789"
    drive = {
        "physical_path": r"\\.\PHYSICALDRIVE3",
        "serial": long_serial,
        "model": "USB Stick",
        "size_gb": 16,
        "letter": "E",
        "letters": ["E"],
        "bus_type": "USB",
        "name": "USB Stick",
    }
    monkeypatch.setattr(cli, "_detect_drives", lambda _detector=None: [drive])

    assert cli.main(["list"]) == cli.EXIT_OK

    captured = capsys.readouterr()
    assert long_serial in captured.err
    assert cli._require_confirm(drive, long_serial) is None


def test_list_no_drives(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_detect_drives", list)
    assert cli.main(["--cli", "list"]) == cli.EXIT_OK
    captured = capsys.readouterr()
    assert "no removable drives" in captured.out


def test_list_does_not_relaunch_elevated(monkeypatch, capsys):
    """list needs no privileges, so it must skip the UAC relaunch."""
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    called = []

    def _ensure_elevated(argv):
        called.append(argv)
        raise AssertionError("list must not relaunch elevated")

    monkeypatch.setattr(cli, "ensure_elevated", _ensure_elevated)
    rc = cli.main(["--cli", "list"])
    assert rc == cli.EXIT_OK
    assert called == []
    capsys.readouterr()


def test_run_worker_emits_flint_progress_lines(monkeypatch, capsys):
    """The documented machine format is FLINT <pct> <speed>MB/s ETA <s>s."""
    from PyQt6.QtCore import QCoreApplication, QThread, pyqtSignal

    class _FakeWorker(QThread):
        progress = pyqtSignal(float)
        speed_mbps = pyqtSignal(float)
        written_bytes = pyqtSignal(int)
        total_bytes = pyqtSignal(int)
        done = pyqtSignal(bool, str)

        def run(self) -> None:
            self.total_bytes.emit(1_000_000_000)
            self.progress.emit(10.0)
            self.progress.emit(50.0)
            self.speed_mbps.emit(42.5)
            self.written_bytes.emit(500_000_000)
            self.progress.emit(100.0)
            self.done.emit(True, "ok")

    app = QCoreApplication([])
    worker = _FakeWorker()
    ok, message = cli._run_worker(worker)
    assert QCoreApplication.instance() is app
    assert ok and message == "ok"
    err = capsys.readouterr().err
    assert "FLINT" in err and "42.5MB/s ETA 0s" in err


def test_run_worker_collects_warning_signal(capsys):
    """L13: a copy-complete warning emitted separately from done carries
    the outcome unless done already supplied its own message."""
    from PyQt6.QtCore import QCoreApplication, QThread, pyqtSignal

    class _WarningWorker(QThread):
        progress = pyqtSignal(float)
        warning = pyqtSignal(str)
        done = pyqtSignal(bool, str)

        def __init__(self, ok: bool, message: str) -> None:
            super().__init__()
            self.ok = ok
            self.message = message

        def run(self) -> None:
            self.warning.emit("tpm-warning")
            self.msleep(5)
            self.done.emit(self.ok, self.message)

    app = QCoreApplication.instance() or QCoreApplication([])
    worker = _WarningWorker(True, "")
    assert cli._run_worker(worker) == (True, "tpm-warning")
    assert QCoreApplication.instance() is app
    worker.wait()
    worker = _WarningWorker(True, "done-message")
    assert cli._run_worker(worker) == (True, "done-message")
    worker.wait()
    worker = _WarningWorker(False, "")
    assert cli._run_worker(worker) == (False, "")
    worker.wait()
    capsys.readouterr()


def test_run_worker_waits_for_thread_cleanup(capsys):
    from PyQt6.QtCore import QCoreApplication, QThread, pyqtSignal

    class _CleanupWorker(QThread):
        progress = pyqtSignal(float)
        done = pyqtSignal(bool, str)

        def __init__(self) -> None:
            super().__init__()
            self.cleaned_up = False

        def run(self) -> None:
            self.done.emit(True, "")
            self.msleep(25)
            self.cleaned_up = True

    app = QCoreApplication.instance() or QCoreApplication([])
    assert QCoreApplication.instance() is app
    worker = _CleanupWorker()
    assert cli._run_worker(worker) == (True, "")
    assert worker.cleaned_up
    assert not worker.isRunning()
    capsys.readouterr()


def test_verify_sha256_without_image_hashes_the_whole_drive(
    monkeypatch, capsys
):
    """No --image: the whole drive is hashed, matching the GUI's pasted
    digest mode (the CLI used to refuse what the GUI allowed)."""
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    calls: list[tuple] = []

    def _fake_verify_raw(path, size, expected):
        calls.append((path, size, expected))
        return cli.EXIT_OK

    monkeypatch.setattr(cli, "_cmd_verify_raw", _fake_verify_raw)

    rc = cli.main(
        ["--cli", "verify", "--drive", "E", "--sha256", "a" * 64]
    )

    assert rc == cli.EXIT_OK
    assert calls == [(r"\\.\PHYSICALDRIVE3", None, "a" * 64)]


def test_verify_sha256_missing_image_file(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)

    rc = cli.main(
        [
            "--cli",
            "verify",
            "--drive",
            "E",
            "--sha256",
            "a" * 64,
            "--image",
            "nope.iso",
        ]
    )
    assert rc == cli.EXIT_USAGE
    assert "not found" in capsys.readouterr().out


def test_verify_sha256_derives_size_from_image(tmp_path, monkeypatch):
    image = tmp_path / "img.iso"
    image.write_bytes(os.urandom(4096))
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    calls: list[tuple] = []

    def _fake_verify_raw(path, size, expected):
        calls.append((path, size, expected))
        return cli.EXIT_OK

    monkeypatch.setattr(cli, "_cmd_verify_raw", _fake_verify_raw)
    rc = cli.main(
        [
            "--cli",
            "verify",
            "--drive",
            "E",
            "--sha256",
            "a" * 64,
            "--image",
            str(image),
        ]
    )
    assert rc == cli.EXIT_OK
    assert calls == [(r"\\.\PHYSICALDRIVE3", 4096, "a" * 64)]


# --- top-level dispatch and help -----------------------------------------


def test_no_args_prints_usage(capsys):
    assert cli.main([]) == cli.EXIT_OK
    assert "Usage: flint <command>" in capsys.readouterr().out


def test_overview_lists_every_command(capsys):
    """The bare-flint overview is the full catalog, grouped and documented."""
    assert cli.main([]) == cli.EXIT_OK
    out = capsys.readouterr().out
    for name in (
        "flash",
        "bypass-tpm",
        "queue",
        "flash-all",
        "deploy",
        "list",
        "scan",
        "verify",
        "doctor",
        "wipe",
        "backup",
        "clone",
        "report",
        "launch",
        "completions",
        "help",
    ):
        assert name in out
    assert "Get started" in out
    assert "Docs: https://flintweb.vercel.app/cli" in out


def test_summary_covers_every_command():
    """_COMMAND_SUMMARY feeds the overview and zsh completions."""
    assert set(cli._COMMAND_SUMMARY) == set(cli._COMMANDS) | {"help"}


def test_launch_help(capsys):
    assert cli.main(["help", "launch"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "flint launch" in out
    assert "desktop app" in out


def test_launch_flag_help(capsys):
    assert cli.main(["launch", "--help"]) == cli.EXIT_OK
    assert "flint launch" in capsys.readouterr().out


def test_launch_rejected_when_reaching_cli(capsys):
    """main.main intercepts 'flint launch'; the CLI fallback fails closed."""
    assert cli.main(["launch"]) == cli.EXIT_USAGE
    assert "desktop app" in capsys.readouterr().out


def test_launch_rejects_options(capsys):
    assert cli.main(["launch", "--yes"]) == cli.EXIT_USAGE
    assert "not valid for command launch" in capsys.readouterr().out


def test_launch_never_triggers_elevation(monkeypatch):
    def _boom(argv: list[str]) -> None:
        raise AssertionError("launch must not go through the UAC relaunch")

    monkeypatch.setattr(cli, "ensure_elevated", _boom)
    assert cli.main(["launch"]) == cli.EXIT_USAGE


def test_completions_offer_launch():
    for script in (
        cli._POWERSHELL_COMPLETION,
        cli._BASH_COMPLETION,
        cli._ZSH_COMPLETION,
    ):
        assert "launch" in script


def test_zsh_descriptions_match_summary():
    for name, summary in cli._COMMAND_SUMMARY.items():
        assert f"'{name}:{summary}'" in cli._ZSH_COMPLETION


def test_every_command_help_has_example():
    """Every dispatched command ships a worked Example line in its help."""
    for name in cli._COMMANDS:
        assert "Example:" in cli._COMMAND_HELP[name], name


def test_help_command_has_help_entry():
    assert "Example:" in cli._COMMAND_HELP["help"]


def test_help_for_help(capsys):
    assert cli.main(["help", "help"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "flint help [<command>]" in out
    assert "flint help flash" in out


def test_docstring_lists_every_command():
    """The module docstring invocation index must not omit commands."""
    doc = cli.__doc__ or ""
    for name in cli._COMMANDS:
        assert name in doc, name


def test_flash_has_own_help(capsys):
    assert cli.main(["flash", "--help"]) == cli.EXIT_OK
    assert "flint flash --image" in capsys.readouterr().out


def test_flash_help_short_flag(capsys):
    assert cli.main(["flash", "-h"]) == cli.EXIT_OK
    assert "flint flash --image" in capsys.readouterr().out


def test_help_for_specific_command(capsys):
    assert cli.main(["help", "flash-all"]) == cli.EXIT_OK
    assert "flash-all" in capsys.readouterr().out


def test_help_unknown_target_falls_back_to_usage(capsys):
    assert cli.main(["help", "bogus"]) == cli.EXIT_OK
    assert "Usage: flint <command>" in capsys.readouterr().out


def test_unexpected_positional_argument_rejected(capsys):
    assert cli.main(["flash", "extra"]) == cli.EXIT_USAGE
    assert "unexpected argument" in capsys.readouterr().out


# --- JSON (NDJSON) -------------------------------------------------------


def test_list_json_shape(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    assert cli.main(["list", "--json"]) == cli.EXIT_OK
    objects = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    kinds = [obj["type"] for obj in objects]
    assert "drives" in kinds and "result" in kinds
    drives = next(o for o in objects if o["type"] == "drives")["drives"]
    assert drives[0]["serial"] == "ABC1234"
    assert drives[0]["letters"] == ["E"]
    assert drives[0]["path"] == r"\\.\PHYSICALDRIVE3"


def test_flint_progress_json_env_equivalent(monkeypatch, capsys):
    monkeypatch.setenv("FLINT_PROGRESS", "json")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    assert cli.main(["list"]) == cli.EXIT_OK
    objects = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert all("type" in obj for obj in objects)
    assert any(
        obj["type"] == "result" and obj["status"] == "ok" for obj in objects
    )


def test_result_json_object(monkeypatch, capsys, tmp_path):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    monkeypatch.setattr(cli, "_run_worker", lambda worker: (False, "boom"))
    monkeypatch.setattr(cli, "_JSON", True)
    assert cli._cmd_flash(
        {"image": str(image), "drive": "E", "confirm": "ABC1234"}
    ) == cli.EXIT_FAIL
    objects = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert objects == [
        {
            "type": "result",
            "status": "fail",
            "message": "boom",
            "exit": cli.EXIT_FAIL,
        }
    ]


def test_json_result_uses_exit_field_for_status(capsys):
    assert cli.main(["backup", "--json", "--drive", "E"]) == cli.EXIT_USAGE
    objects = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert objects[-1]["type"] == "result"
    assert objects[-1]["status"] == "fail"
    assert objects[-1]["exit"] == cli.EXIT_USAGE


# --- confirmations -------------------------------------------------------


def test_flash_prompts_for_serial_when_tty(tmp_path, monkeypatch, capsys):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    monkeypatch.setattr(cli, "_run_worker", lambda worker: (True, ""))
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    monkeypatch.setattr(cli, "_prompt", lambda prompt: "ABC1234")

    assert cli._cmd_flash({"image": str(image), "drive": "E"}) == cli.EXIT_OK
    assert "RESULT ok" in capsys.readouterr().out


def test_flash_prompt_wrong_serial_rejected(tmp_path, monkeypatch, capsys):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    monkeypatch.setattr(cli, "_prompt", lambda prompt: "WRONG")

    assert cli._cmd_flash({"image": str(image), "drive": "E"}) == cli.EXIT_USAGE
    assert "does not match the drive serial" in capsys.readouterr().out


def test_flash_confirm_required_when_not_tty(tmp_path, monkeypatch):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)

    assert cli._cmd_flash({"image": str(image), "drive": "E"}) == cli.EXIT_USAGE


# --- flash-all (fleet) ---------------------------------------------------


def test_flash_all_requires_images(capsys):
    assert cli._cmd_flash_all({"confirm": "ARM"}) == cli.EXIT_USAGE
    assert "--image" in capsys.readouterr().out


def test_flash_all_requires_arm_when_not_interactive(tmp_path, monkeypatch):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    assert cli._cmd_flash_all({"images": [str(image)]}) == cli.EXIT_USAGE


def test_flash_all_rejects_other_confirm_words(tmp_path, capsys):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    assert (
        cli._cmd_flash_all({"images": [str(image)], "confirm": "yes"})
        == cli.EXIT_USAGE
    )
    assert "literal word ARM" in capsys.readouterr().out


def test_flash_all_missing_image_file(tmp_path, capsys):
    assert (
        cli._cmd_flash_all(
            {"images": [str(tmp_path / "nope.iso")], "confirm": "ARM"}
        )
        == cli.EXIT_USAGE
    )
    assert "file not found" in capsys.readouterr().out


def test_flash_all_timeout_validation(tmp_path):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    base = {"images": [str(image)], "confirm": "ARM"}
    assert cli._cmd_flash_all({**base, "timeout": "abc"}) == cli.EXIT_USAGE
    assert cli._cmd_flash_all({**base, "timeout": "0"}) == cli.EXIT_USAGE


def test_flash_all_rejects_duplicate_images(tmp_path, capsys):
    """B5: the same --image twice used to claim two slots per stick, exhaust
    them on one drive and then sit on the full --timeout (3600s default)."""
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    same_path_other_spelling = os.path.join(str(tmp_path), ".", "a.iso")
    rc = cli._cmd_flash_all(
        {
            "images": [str(image), same_path_other_spelling],
            "confirm": "ARM",
        }
    )
    assert rc == cli.EXIT_USAGE
    captured = capsys.readouterr()
    assert "duplicate --image" in captured.out + captured.err


def test_flash_all_distinct_images_are_accepted(tmp_path, capsys):
    first = tmp_path / "a.iso"
    second = tmp_path / "b.iso"
    first.write_bytes(b"data")
    second.write_bytes(b"data")
    rc = cli._cmd_flash_all(
        {"images": [str(first), str(second)], "confirm": "ARM", "dry-run": True}
    )
    assert rc == cli.EXIT_OK
    assert "duplicate" not in capsys.readouterr().out


def test_flash_all_flashes_every_image_to_every_drive(
    tmp_path, monkeypatch, capsys
):
    one = tmp_path / "one.iso"
    two = tmp_path / "two.iso"
    one.write_bytes(b"1")
    two.write_bytes(b"2")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    started: list[str] = []

    def _fake_run(worker):
        started.append(worker.iso_path)
        return True, ""

    monkeypatch.setattr(cli, "_run_worker", _fake_run)
    monkeypatch.setattr("time.sleep", lambda seconds: None)

    rc = cli.main(
        [
            "flash-all",
            "--image",
            str(one),
            "--image",
            str(two),
            "--confirm",
            "ARM",
            "--timeout",
            "1",
        ]
    )

    assert rc == cli.EXIT_OK
    assert started == [str(one), str(two)]
    assert "1 drive(s) flashed" in capsys.readouterr().out


def test_flash_all_interrupt_cancels(tmp_path, monkeypatch, capsys):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)

    def _interrupt(worker):
        raise KeyboardInterrupt()

    monkeypatch.setattr(cli, "_run_worker", _interrupt)
    monkeypatch.setattr("time.sleep", lambda seconds: None)

    rc = cli._cmd_flash_all(
        {"images": [str(image)], "confirm": "ARM", "timeout": "30"}
    )

    assert rc == cli.EXIT_CANCELLED
    assert "interrupted after 0 drive(s) flashed" in capsys.readouterr().out


def test_flash_all_parallel_uses_campaign_batches(
    tmp_path, monkeypatch, capsys
):
    image = tmp_path / "agent.iso"
    image.write_bytes(b"data")
    first = _fake_drives()[0]
    second = dict(first)
    second.update(
        physical_path=r"\\.\PHYSICALDRIVE4",
        serial="DEF5678",
        letter="F",
        letters=["F"],
    )
    monkeypatch.setattr(cli, "_detect_drives", lambda *_: [first, second])
    monkeypatch.setattr("core.paths.APP_DIR", tmp_path / "app")
    started: list[str] = []

    def _fake_run(worker):
        started.append(worker.target_fingerprint)
        return True, ""

    monkeypatch.setattr(cli, "_run_worker", _fake_run)
    monkeypatch.setattr("time.sleep", lambda seconds: None)

    rc = cli._cmd_flash_all(
        {
            "images": [str(image)],
            "confirm": "ARM",
            "timeout": "1",
            "parallel": "2",
        }
    )

    assert rc == cli.EXIT_OK
    assert sorted(started) == ["ABC1234", "DEF5678"]
    assert len(list((tmp_path / "app" / "jobs").glob("*.json"))) == 2
    assert "2 drive(s) flashed" in capsys.readouterr().out


def test_flash_all_rejects_invalid_parallelism(tmp_path, capsys):
    image = tmp_path / "agent.iso"
    image.write_bytes(b"data")

    rc = cli._cmd_flash_all(
        {
            "images": [str(image)],
            "confirm": "ARM",
            "timeout": "1",
            "parallel": "9",
        }
    )

    assert rc == cli.EXIT_USAGE
    assert "--parallel must be a number" in capsys.readouterr().out


def test_flash_all_marks_failed_image_on_session(tmp_path, monkeypatch, capsys):
    """C03: a failed flash is recorded on the session like the GUI's."""
    from core import fleet

    sessions: list[fleet.FleetSession] = []
    base = fleet.FleetSession

    class Recording(base):  # type: ignore[misc]
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            sessions.append(self)

    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(fleet, "FleetSession", Recording)
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    monkeypatch.setattr(cli, "_run_worker", lambda worker: (False, "boom"))
    monkeypatch.setattr("time.sleep", lambda seconds: None)

    rc = cli._cmd_flash_all(
        {"images": [str(image)], "confirm": "ARM", "timeout": "1"}
    )

    assert rc == cli.EXIT_FAIL
    assert len(sessions) == 1
    assert sessions[0].failed_count == 1
    assert sessions[0].done_count == 0
    assert "fleet stopped" in capsys.readouterr().out


def test_flash_all_parallel_marks_failed_campaigns(
    tmp_path, monkeypatch, capsys
):
    """C03: parallel fleets record every failed target too."""
    from core import fleet

    sessions: list[fleet.FleetSession] = []
    base = fleet.FleetSession

    class Recording(base):  # type: ignore[misc]
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            sessions.append(self)

    image = tmp_path / "agent.iso"
    image.write_bytes(b"data")
    first = _fake_drives()[0]
    second = dict(first)
    second.update(
        physical_path=r"\\.\PHYSICALDRIVE4",
        serial="DEF5678",
        letter="F",
        letters=["F"],
    )
    monkeypatch.setattr(fleet, "FleetSession", Recording)
    monkeypatch.setattr(cli, "_detect_drives", lambda *_: [first, second])
    monkeypatch.setattr("core.paths.APP_DIR", tmp_path / "app")
    monkeypatch.setattr(cli, "_run_worker", lambda worker: (False, "boom"))
    monkeypatch.setattr("time.sleep", lambda seconds: None)

    rc = cli._cmd_flash_all(
        {
            "images": [str(image)],
            "confirm": "ARM",
            "timeout": "1",
            "parallel": "2",
        }
    )

    assert rc == cli.EXIT_FAIL
    assert sessions[0].failed_count == 2
    assert sessions[0].done_count == 0
    assert "campaign stopped" in capsys.readouterr().out


def test_deploy_runs_one_image_to_multiple_targets(
    tmp_path, monkeypatch, capsys
):
    image = tmp_path / "agent.iso"
    image.write_bytes(b"image")
    first = _fake_drives()[0]
    second = dict(first)
    second.update(
        physical_path=r"\\.\PHYSICALDRIVE4",
        serial="DEF5678",
        letter="F",
        letters=["F"],
    )
    monkeypatch.setattr(cli, "_detect_drives", lambda: [first, second])
    monkeypatch.setattr("core.paths.APP_DIR", tmp_path / "app")
    started: list[tuple[str, str, str]] = []

    def _fake_run(worker):
        started.append(
            (worker.target_fingerprint, worker.filesystem, worker.partition_scheme)
        )
        return True, ""

    monkeypatch.setattr(cli, "_run_worker", _fake_run)

    rc = cli.main(
        [
            "deploy",
            "--image",
            str(image),
            "--drive",
            "ABC1234",
            "--drive",
            "DEF5678",
            "--confirm",
            "ARM",
            "--parallel",
            "2",
            "--filesystem",
            "ntfs",
            "--partition-scheme",
            "mbr",
        ]
    )

    assert rc == cli.EXIT_OK
    assert sorted(started) == [
        ("ABC1234", "ntfs", "mbr"),
        ("DEF5678", "ntfs", "mbr"),
    ]
    assert "deploy complete: 2 target(s) passed" in capsys.readouterr().out
    manifests = list((tmp_path / "app" / "jobs").glob("*.json"))
    assert len(manifests) == 2


def test_deploy_rejects_multiple_images(tmp_path, capsys):
    first = tmp_path / "one.iso"
    second = tmp_path / "two.iso"
    first.write_bytes(b"1")
    second.write_bytes(b"2")

    rc = cli._cmd_deploy(
        {
            "images": [str(first), str(second)],
            "drives": ["E"],
            "confirm": "ARM",
        }
    )

    assert rc == cli.EXIT_USAGE
    assert "exactly one --image" in capsys.readouterr().out


def test_deploy_rejects_invalid_parallelism(tmp_path, capsys):
    image = tmp_path / "one.iso"
    image.write_bytes(b"1")

    rc = cli._cmd_deploy(
        {
            "images": [str(image)],
            "drives": ["E"],
            "confirm": "ARM",
            "parallel": "9",
        }
    )

    assert rc == cli.EXIT_USAGE
    assert "--parallel must be a number" in capsys.readouterr().out


def test_deploy_status_cancel_and_retry(tmp_path, monkeypatch, capsys):
    from core import paths
    from core.jobs import JobManifest, save_manifest

    monkeypatch.setattr("core.paths.APP_DIR", tmp_path / "app")
    manifest = JobManifest(
        source_path="image.iso",
        source_size=10,
        source_sha256="a" * 64,
        target_fingerprint="serial:ONE",
        target_size=100,
        state="resumable",
    )
    path = paths.APP_DIR / "jobs" / f"{manifest.job_id}.json"
    save_manifest(path, manifest)

    assert cli.main(["deploy", "--status"]) == cli.EXIT_OK
    assert manifest.job_id in capsys.readouterr().out
    assert cli.main(["deploy", "--cancel", "--job", manifest.job_id]) == cli.EXIT_OK
    assert "cancelled" in capsys.readouterr().out
    assert cli.main(["deploy", "--retry", "--job", manifest.job_id]) == cli.EXIT_OK
    assert "queued" in capsys.readouterr().out


def test_deploy_rejects_a_job_id_that_is_a_path(capsys):
    """The job id names a file: anything but the hex id must be refused."""
    assert (
        cli.main(["deploy", "--cancel", "--job", r"..\..\settings"])
        == cli.EXIT_USAGE
    )
    assert "invalid --job id" in capsys.readouterr().out


def test_deploy_status_prunes_stale_manifests(tmp_path, monkeypatch, capsys):
    """L10: the status listing drops old terminal-state manifests first."""
    import time

    from core import paths
    from core.jobs import JobManifest, save_manifest

    monkeypatch.setattr("core.paths.APP_DIR", tmp_path / "app")
    stale = JobManifest(
        source_path="old.iso",
        source_size=10,
        source_sha256="a" * 64,
        target_fingerprint="serial:OLD",
        target_size=100,
        state="failed",
    )
    stale_path = paths.APP_DIR / "jobs" / f"{stale.job_id}.json"
    save_manifest(stale_path, stale)
    ancient = time.time() - 40 * 86400
    os.utime(stale_path, (ancient, ancient))
    live = JobManifest(
        source_path="new.iso",
        source_size=10,
        source_sha256="b" * 64,
        target_fingerprint="serial:NEW",
        target_size=100,
        state="resumable",
    )
    live_path = paths.APP_DIR / "jobs" / f"{live.job_id}.json"
    save_manifest(live_path, live)

    assert cli.main(["deploy", "--status"]) == cli.EXIT_OK

    out = capsys.readouterr().out
    assert live.job_id in out
    assert stale.job_id not in out
    assert not stale_path.exists()
    assert live_path.exists()


def test_deploy_status_survives_prune_failure(
    tmp_path, monkeypatch, capsys, caplog
):
    """A prune that blows up warns but never fails the listing."""
    from core import jobs as jobs_mod
    from core import paths
    from core.jobs import JobManifest, save_manifest

    monkeypatch.setattr("core.paths.APP_DIR", tmp_path / "app")
    manifest = JobManifest(
        source_path="image.iso",
        source_size=10,
        source_sha256="a" * 64,
        target_fingerprint="serial:ONE",
        target_size=100,
        state="resumable",
    )
    path = paths.APP_DIR / "jobs" / f"{manifest.job_id}.json"
    save_manifest(path, manifest)

    def _boom(directory):
        raise OSError("jobs directory is locked")

    monkeypatch.setattr(jobs_mod, "prune_manifests", _boom)

    assert cli.main(["deploy", "--status"]) == cli.EXIT_OK
    assert manifest.job_id in capsys.readouterr().out
    assert "could not prune" in caplog.text
    assert path.exists()


# --- verify --------------------------------------------------------------


def test_verify_rejects_bad_hex(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    assert (
        cli.main(["verify", "--drive", "E", "--sha256", "z" * 64])
        == cli.EXIT_USAGE
    )
    assert "64-hex digest" in capsys.readouterr().out


def test_verify_bad_block_scan_ok(monkeypatch, capsys):
    from core import verify as verify_mod

    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    monkeypatch.setattr(
        verify_mod,
        "verify_device",
        lambda path: {"ok": True, "bad_sectors": []},
    )
    assert cli.main(["verify", "--drive", "E"]) == cli.EXIT_OK
    assert "no bad sectors" in capsys.readouterr().out


def test_verify_bad_block_scan_fails(monkeypatch, capsys):
    from core import verify as verify_mod

    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    monkeypatch.setattr(
        verify_mod,
        "verify_device",
        lambda path: {"ok": False, "bad_sectors": [1, 2], "error": "boom"},
    )
    assert cli.main(["verify", "--drive", "E"]) == cli.EXIT_FAIL
    assert "bad sectors: 2 (boom)" in capsys.readouterr().out


# --- doctor and completions ----------------------------------------------


def test_doctor_reports_and_skips_elevation(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    called = []

    def _never(argv):
        called.append(argv)
        raise AssertionError("doctor must not relaunch elevated")

    monkeypatch.setattr(cli, "ensure_elevated", _never)
    assert cli.main(["doctor"]) == cli.EXIT_OK
    assert called == []
    captured = capsys.readouterr()
    assert "doctor report: 1 drive(s)" in captured.out
    assert "Flint Doctor" in captured.err
    assert "ABC1234" in captured.out


def test_doctor_json_shape(monkeypatch, capsys):
    from core.version import APP_VERSION

    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    assert cli.main(["doctor", "--json"]) == cli.EXIT_OK
    objects = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    report = next(o for o in objects if o["type"] == "doctor")
    assert report["version"] == APP_VERSION
    assert len(report["drives"]) == 1
    assert report["drives"][0]["serial"] == "ABC1234"
    assert any(o["type"] == "result" for o in objects)


def test_report_integrity_and_export(tmp_path, monkeypatch, capsys):
    from core import history

    history.HISTORY_PATH = tmp_path / "history.json"
    history.append_audited_history({"job_id": "one", "state": "passed"})
    output = tmp_path / "export.json"

    assert cli.main(
        ["report", "--integrity", "--out", str(output)]
    ) == cli.EXIT_OK
    assert output.exists()
    assert "history integrity: valid" in capsys.readouterr().out


def test_report_integrity_rejects_tampering(tmp_path, monkeypatch, capsys):
    from core import history

    history.HISTORY_PATH = tmp_path / "history.json"
    history.append_audited_history({"job_id": "one", "state": "passed"})
    entries = history.load_history()
    entries[0]["state"] = "failed"
    history.save_history(entries)

    assert cli.main(["report", "--integrity"]) == cli.EXIT_FAIL
    assert "history integrity failed" in capsys.readouterr().out


def test_completions_prints_powershell_script(capsys):
    assert cli.main(["completions"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "Register-ArgumentCompleter" in out
    assert "flash-all" in out


@pytest.mark.parametrize(
    "shell,script",
    [
        ("powershell", cli._POWERSHELL_COMPLETION),
        ("bash", cli._BASH_COMPLETION),
        ("zsh", cli._ZSH_COMPLETION),
    ],
)
def test_completions_stdout_is_the_script_only(shell, script, capsys):
    """Redirected stdout must be the script and nothing else (no RESULT)."""
    assert cli.main(["completions", "--shell", shell]) == cli.EXIT_OK
    captured = capsys.readouterr()
    assert captured.out == script + "\n"
    assert "RESULT" not in captured.out
    assert f"RESULT ok: {shell} completion script" in captured.err


# --- streams -------------------------------------------------------------


def test_flash_progress_lines_never_pollute_stdout(tmp_path, monkeypatch, capsys):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    monkeypatch.setattr(cli, "_run_worker", lambda worker: (True, ""))
    assert cli.main(["flash", "--image", str(image), "--drive", "E",
                     "--confirm", "ABC1234"]) == cli.EXIT_OK
    captured = capsys.readouterr()
    assert "FLINT " not in captured.out
    for line in captured.out.splitlines():
        assert "RESULT" in line


def test_main_wires_cli_logging_once(capsys, monkeypatch):
    """L21/C02: main() attaches exactly one stderr handler, at the
    settings log_level (patched here so the level is deterministic)."""
    import logging

    from core import settings as settings_mod

    flint = logging.getLogger("flint")

    def _cli_handlers():
        return [
            handler
            for handler in flint.handlers
            if getattr(handler, "_flint_cli_handler", False)
        ]

    def _purge():
        for handler in _cli_handlers():
            flint.removeHandler(handler)

    # Detach whatever a previous test's cli.main() attached so this run
    # exercises the attach path itself.
    _purge()
    real_level = str(settings_mod.get("log_level") or "WARNING")
    monkeypatch.setattr(
        settings_mod,
        "get",
        lambda key, default=None: "ERROR" if key == "log_level" else default,
    )

    assert cli.main(["help", "flash"]) == cli.EXIT_OK
    cli.main(["help", "flash"])
    capsys.readouterr()

    handlers = _cli_handlers()
    assert len(handlers) == 1
    assert handlers[0].level == logging.ERROR
    assert isinstance(handlers[0], logging.StreamHandler)

    # Restore process state for later tests: real settings level again.
    _purge()
    monkeypatch.undo()
    cli.main(["help", "flash"])
    restored = _cli_handlers()
    assert len(restored) == 1
    assert restored[0].level == getattr(logging, real_level.upper(), logging.WARNING)
    capsys.readouterr()


def test_scan_happy_path(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    from core import verify as verify_mod
    monkeypatch.setattr(
        verify_mod,
        "whole_drive_scan",
        lambda *a, **kw: {"ok": True, "bad_sectors": [], "digest": "ab", "speed_mbps": 1.0, "drive_size": 1000, "error": ""},
    )
    rc = cli.main(["--cli", "scan", "--drive", "E"])
    assert rc == cli.EXIT_OK
    assert "RESULT ok" in capsys.readouterr().out


def test_scan_reports_bad_sectors(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    from core import verify as verify_mod
    monkeypatch.setattr(
        verify_mod,
        "whole_drive_scan",
        lambda *a, **kw: {"ok": False, "bad_sectors": [{"offset": 0, "length": 4096}] * 3, "digest": "", "speed_mbps": 1.0, "drive_size": 1000, "error": ""},
    )
    rc = cli.main(["--cli", "scan", "--drive", "E"])
    assert rc == cli.EXIT_FAIL
    assert "RESULT fail" in capsys.readouterr().out


def test_scan_drive_not_found(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_detect_drives", list)
    rc = cli._cmd_scan({"drive": "NOPE"})
    assert rc == cli.EXIT_USAGE
    assert "drive not found" in capsys.readouterr().out


# --- v1.9.0: system disk guard, partition/filesystem/write-mode, --check-fake


def test_opts_parses_v1_9_flags():
    opts, error = cli._opts(
        [
            "--image", "a.iso", "--drive", "E",
            "--confirm", "ABC1234",
            "--partition-scheme", "gpt",
            "--filesystem", "ntfs",
            "--write-mode", "filecopy",
            "--check-fake",
        ]
    )
    assert error is None
    assert opts["partition-scheme"] == "gpt"
    assert opts["filesystem"] == "ntfs"
    assert opts["write-mode"] == "filecopy"
    assert opts["check-fake"] is True


def test_flash_passes_partition_and_write_options_to_worker(
    tmp_path, monkeypatch, capsys
):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    seen: dict[str, str] = {}

    def _capture(worker):
        seen["partition_scheme"] = worker.partition_scheme
        seen["filesystem"] = worker.filesystem
        seen["write_mode"] = worker.write_mode
        return True, ""

    monkeypatch.setattr(cli, "_run_worker", _capture)
    rc = cli._cmd_flash(
        {
            "image": str(image), "drive": "E", "confirm": "ABC1234",
            "partition-scheme": "gpt",
            "filesystem": "ntfs",
            "write-mode": "filecopy",
        }
    )

    assert rc == cli.EXIT_OK
    assert seen == {
        "partition_scheme": "gpt",
        "filesystem": "ntfs",
        "write_mode": "filecopy",
    }


class _FakeDetector:
    def __init__(self, system: set[str]) -> None:
        self.system = system

    def _system_disk_paths(self) -> set[str]:
        return self.system


def test_flash_refuses_system_disk(tmp_path, monkeypatch, capsys):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    from core import drives

    monkeypatch.setattr(
        drives,
        "DriveDetector",
        lambda: _FakeDetector({r"\\.\PHYSICALDRIVE3"}),
    )

    rc = cli._cmd_flash(
        {"image": str(image), "drive": "E", "confirm": "ABC1234"}
    )

    assert rc == cli.EXIT_USAGE
    assert "system disk" in capsys.readouterr().out


def test_wipe_refuses_system_disk(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    from core import drives

    monkeypatch.setattr(
        drives,
        "DriveDetector",
        lambda: _FakeDetector({r"\\.\PHYSICALDRIVE3"}),
    )

    rc = cli._cmd_wipe(
        {"drive": "E", "confirm": "ABC1234", "method": "zero"}
    )

    assert rc == cli.EXIT_USAGE
    assert "system disk" in capsys.readouterr().out


def test_flash_allows_non_system_drive(tmp_path, monkeypatch, capsys):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    monkeypatch.setattr(cli, "_run_worker", lambda worker: (True, ""))
    from core import drives

    monkeypatch.setattr(
        drives, "DriveDetector", lambda: _FakeDetector(set())
    )
    # The source-on-target guard also maps the image's volume to a disk;
    # this test is about the system-disk refusal, so keep it off the IOCTL.
    monkeypatch.setattr(
        drives,
        "disk_relation",
        lambda image, target: drives.DiskRelation.DIFFERENT_DISK,
    )

    rc = cli._cmd_flash(
        {"image": str(image), "drive": "E", "confirm": "ABC1234"}
    )

    assert rc == cli.EXIT_OK
    assert "RESULT ok" in capsys.readouterr().out


def test_check_fake_helper_records_probe(monkeypatch, capsys):
    from core import fake_detect

    calls: list[tuple[str, int]] = []
    monkeypatch.setattr(
        fake_detect,
        "probe_capacity",
        lambda path, reported: calls.append((path, reported)) or (False, "clean"),
    )

    rc = cli._check_fake_drive({"physical_path": "X", "size_gb": 64}, False)

    assert rc is None
    assert calls == [("X", 64 * 1_000_000_000)]


def test_check_fake_helper_rejects_when_suspicious(monkeypatch, capsys):
    from core import fake_detect

    monkeypatch.setattr(
        fake_detect, "probe_capacity", lambda p, r: (True, "capacity lies")
    )

    rc = cli._check_fake_drive({"physical_path": "X", "size_gb": 64}, False)

    assert rc == cli.EXIT_USAGE
    assert "fake drive detected" in capsys.readouterr().out


def test_check_fake_helper_proceeds_with_yes(monkeypatch, capsys):
    from core import fake_detect

    monkeypatch.setattr(
        fake_detect, "probe_capacity", lambda p, r: (True, "capacity lies")
    )

    rc = cli._check_fake_drive({"physical_path": "X", "size_gb": 64}, True)

    assert rc is None
    assert "proceeding anyway" in capsys.readouterr().err


def test_check_fake_helper_skips_when_no_size(monkeypatch):
    from core import fake_detect

    hit: list[tuple] = []
    monkeypatch.setattr(
        fake_detect,
        "probe_capacity",
        lambda p, r: hit.append((p, r)) or (True, "x"),
    )

    rc = cli._check_fake_drive({"physical_path": "X", "size_gb": 0}, False)

    assert rc is None
    assert hit == []


def test_check_fake_helper_surfaces_clean_probe(monkeypatch, capsys):
    from core import fake_detect

    monkeypatch.setattr(
        fake_detect, "probe_capacity", lambda p, r: (False, "clean")
    )

    rc = cli._check_fake_drive({"physical_path": "X", "size_gb": 64}, False)

    assert rc is None
    assert "clean" in capsys.readouterr().err


def test_flash_check_fake_aborts_without_yes(tmp_path, monkeypatch, capsys):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    from core import fake_detect

    monkeypatch.setattr(
        fake_detect, "probe_capacity", lambda p, r: (True, "capacity lies")
    )

    rc = cli._cmd_flash(
        {"image": str(image), "drive": "E", "confirm": "ABC1234",
         "check-fake": True}
    )

    assert rc == cli.EXIT_USAGE
    assert "fake drive detected" in capsys.readouterr().out


def test_flash_check_fake_aborts_backup_without_yes(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    from core import fake_detect

    monkeypatch.setattr(
        fake_detect, "probe_capacity", lambda p, r: (True, "capacity lies")
    )

    rc = cli._cmd_backup(
        {"drive": "E", "out": str(tmp_path / "b.img"), "check-fake": True}
    )

    assert rc == cli.EXIT_USAGE
    assert "fake drive detected" in capsys.readouterr().out


def test_flash_check_fake_proceeds_with_yes(tmp_path, monkeypatch, capsys):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    monkeypatch.setattr(cli, "_run_worker", lambda worker: (True, ""))
    from core import fake_detect

    monkeypatch.setattr(
        fake_detect, "probe_capacity", lambda p, r: (True, "capacity lies")
    )

    rc = cli._cmd_flash(
        {"image": str(image), "drive": "E",
         "check-fake": True, "yes": True}
    )

    assert rc == cli.EXIT_OK
    captured = capsys.readouterr()
    assert "proceeding anyway" in captured.err
    assert "RESULT ok" in captured.out


def test_backup_refuses_system_disk(tmp_path, monkeypatch, capsys):
    """Backing up the OS disk locks/unmounts its volumes — refuse like flash."""
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    from core import drives

    monkeypatch.setattr(
        drives,
        "DriveDetector",
        lambda: _FakeDetector({r"\\.\PHYSICALDRIVE3"}),
    )
    started: list[object] = []
    monkeypatch.setattr(
        cli, "_run_worker", lambda worker: started.append(worker) or (True, "")
    )

    rc = cli._cmd_backup({"drive": "E", "out": str(tmp_path / "b.img")})

    assert rc == cli.EXIT_USAGE
    assert "system disk" in capsys.readouterr().out
    assert started == []


def test_backup_without_confirm_runs(tmp_path, monkeypatch, capsys):
    """Regression: plain ``backup`` runs (no ``--confirm``) used to crash
    with NameError because ``issue`` was only assigned in the confirm
    branch."""
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    monkeypatch.setattr(cli, "_run_worker", lambda worker: (True, ""))
    out = tmp_path / "b.img"

    rc = cli._cmd_backup({"drive": "E", "out": str(out)})

    assert rc == cli.EXIT_OK
    assert "RESULT ok" in capsys.readouterr().out


# --- v1.10.0: scripting contract, strict per-command flags, flash --resume


def test_main_unknown_command_emits_result(capsys):
    """The one failure path that previously dropped the RESULT line now
    emits it in both text and JSON modes."""
    assert cli.main(["frobnicate"]) == cli.EXIT_USAGE
    captured = capsys.readouterr()
    assert "RESULT fail: unknown command: frobnicate" in captured.out
    assert "unknown command: frobnicate" in captured.err


def test_json_unknown_command_emits_result_object(capsys):
    assert cli.main(["--json", "frobnicate"]) == cli.EXIT_USAGE
    objects = [
        json.loads(line) for line in capsys.readouterr().out.splitlines()
    ]
    assert objects == [
        {
            "type": "result",
            "status": "fail",
            "message": "unknown command: frobnicate",
            "exit": cli.EXIT_USAGE,
        }
    ]


def test_json_version_emits_result_object(capsys):
    from core.version import APP_VERSION

    assert cli.main(["--json", "--version"]) == cli.EXIT_OK
    objects = [
        json.loads(line) for line in capsys.readouterr().out.splitlines()
    ]
    assert objects[0]["type"] == "result"
    assert objects[0]["status"] == "ok"
    assert "flint" in objects[0]["message"].lower()
    assert APP_VERSION in objects[0]["message"]


def test_json_help_emits_result_object(capsys):
    assert cli.main(["--json", "help", "flash"]) == cli.EXIT_OK
    objects = [
        json.loads(line) for line in capsys.readouterr().out.splitlines()
    ]
    assert objects[0]["type"] == "result"
    assert objects[0]["status"] == "ok"
    assert "flint flash --image" in objects[0]["message"]


def test_json_no_command_emits_result_object(capsys):
    assert cli.main(["--json"]) == cli.EXIT_OK
    objects = [
        json.loads(line) for line in capsys.readouterr().out.splitlines()
    ]
    assert objects[0]["type"] == "result"
    assert objects[0]["status"] == "ok"


def test_flash_missing_image_reports_required(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    rc = cli._cmd_flash({"drive": "E"})
    assert rc == cli.EXIT_USAGE
    assert "missing required option --image" in capsys.readouterr().out


def test_flash_missing_drive_reports_required(tmp_path, monkeypatch, capsys):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    rc = cli._cmd_flash({"image": str(image)})
    assert rc == cli.EXIT_USAGE
    assert "missing required option --drive" in capsys.readouterr().out


def test_flash_image_not_found_includes_path(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    rc = cli._cmd_flash({"image": str(tmp_path / "nope.iso"), "drive": "E"})
    assert rc == cli.EXIT_USAGE
    assert "nope.iso" in capsys.readouterr().out


def test_verify_missing_drive_reports_required(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    assert cli._cmd_verify({}) == cli.EXIT_USAGE
    assert "missing required option --drive" in capsys.readouterr().out


def test_queue_missing_file_reports_required(capsys):
    assert cli._cmd_queue({}) == cli.EXIT_USAGE
    assert "missing required option --file" in capsys.readouterr().out


def test_queue_missing_drive_reports_required(tmp_path, capsys):
    img = tmp_path / "x.iso"
    img.write_bytes(b"data")
    queue_file = tmp_path / "queue.txt"
    queue_file.write_text(f"{img}\n")
    rc = cli._cmd_queue({"file": str(queue_file)})
    assert rc == cli.EXIT_USAGE
    assert "missing required option --drive" in capsys.readouterr().out


def test_backup_missing_drive_reports_required(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    assert cli._cmd_backup({"out": "b.img"}) == cli.EXIT_USAGE
    assert "missing required option --drive" in capsys.readouterr().out


def test_flash_oversize_image_is_usage(tmp_path, monkeypatch, capsys):
    image = tmp_path / "big.iso"
    image.write_bytes(b"data")
    tiny = dict(_fake_drives()[0])
    tiny["size_gb"] = 0
    monkeypatch.setattr(cli, "_detect_drives", lambda *args: [tiny])

    rc = cli._cmd_flash(
        {"image": str(image), "drive": "E", "confirm": "ABC1234"}
    )

    assert rc == cli.EXIT_USAGE
    out = capsys.readouterr().out
    # A-04: the message names the target and both sizes.
    assert "larger than target ABC1234" in out


def test_flash_drive_not_found_listing_stays_on_stderr(
    tmp_path, monkeypatch, capsys
):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", list)
    rc = cli._cmd_flash({"image": str(image), "drive": "E"})
    assert rc == cli.EXIT_USAGE
    captured = capsys.readouterr()
    assert "RESULT fail: drive not found" in captured.out
    assert "detected drives:" not in captured.out
    assert "detected drives:" in captured.err


def test_scan_drive_not_found_listing_stays_on_stderr(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_detect_drives", list)
    rc = cli._cmd_scan({"drive": "NOPE"})
    assert rc == cli.EXIT_USAGE
    captured = capsys.readouterr()
    assert "detected drives:" not in captured.out
    assert "detected drives:" in captured.err


def test_cross_command_flag_rejected(capsys):
    """flint wipe --verify must be a usage error, not silently ignored."""
    assert cli.main(["wipe", "--verify"]) == cli.EXIT_USAGE
    out = capsys.readouterr().out
    assert "--verify is not valid for command wipe" in out


def test_write_options_validated_before_any_work(capsys):
    """B12: --filesystem/--partition-scheme/--write-mode are usage errors.

    --filesystem used to be checked only inside run_format(), i.e. after
    diskpart had already wiped the target, and the other two were silently
    coerced instead of rejected."""
    cases = [
        ("--filesystem", "ext4", "fat32, ntfs, exfat"),
        ("--partition-scheme", "mbrx", "auto, gpt, mbr"),
    ]
    for flag, value, allowed in cases:
        rc = cli.main(
            ["flash", "--image", "x.iso", "--drive", "E", flag, value]
        )
        assert rc == cli.EXIT_USAGE, flag
        captured = capsys.readouterr()
        assert f"{flag} must be one of {allowed}" in captured.out + captured.err

    assert cli._validate_write_opts("flash", {"write-mode": "dd2"}) == (
        "--write-mode must be one of auto, dd, filecopy"
    )
    # D02 spellings advertised by the help text stay accepted.
    assert cli._validate_write_opts("flash", {"write-mode": "file-copy"}) is None
    # Commands without these options are unaffected.
    assert cli._validate_write_opts("list", {"filesystem": "ext4"}) is None


def test_conflicting_confirm_and_yes_flash(tmp_path, monkeypatch, capsys):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    rc = cli._cmd_flash(
        {"image": str(image), "drive": "E", "confirm": "WRONG", "yes": True}
    )
    assert rc == cli.EXIT_USAGE
    assert "not both" in capsys.readouterr().out


def test_conflicting_confirm_and_yes_fleet(tmp_path, capsys):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    rc = cli._cmd_flash_all(
        {"images": [str(image)], "confirm": "ARM", "yes": True}
    )
    assert rc == cli.EXIT_USAGE
    assert "not both" in capsys.readouterr().out


def test_list_json_with_no_drives_emits_empty_array(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_detect_drives", list)
    assert cli.main(["list", "--json"]) == cli.EXIT_OK
    objects = [
        json.loads(line) for line in capsys.readouterr().out.splitlines()
    ]
    drives = next(o for o in objects if o["type"] == "drives")
    assert drives["drives"] == []
    assert any(o["type"] == "result" and o["status"] == "ok" for o in objects)


def test_quiet_never_prompts_and_fails_cleanly(tmp_path, monkeypatch, capsys):
    """--quiet with a TTY must not block on an invisible input() read."""
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    prompt_calls: list[str] = []
    monkeypatch.setattr(cli, "_QUIET", True)
    monkeypatch.setattr(cli, "_prompt", lambda prompt: prompt_calls.append(prompt) or "x")

    rc = cli._cmd_flash({"image": str(image), "drive": "E"})

    assert rc == cli.EXIT_USAGE
    assert prompt_calls == []
    assert "pass --confirm" in capsys.readouterr().out


def test_completions_rejects_unknown_shell(capsys):
    assert cli._cmd_completions({"shell": "fish"}) == cli.EXIT_USAGE
    assert "--shell must be one of" in capsys.readouterr().out


def test_flash_resume_flag_passes_to_worker(tmp_path, monkeypatch, capsys):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    seen: list[bool] = []

    def _capture(worker):
        seen.append(worker.resume)
        return True, ""

    monkeypatch.setattr(cli, "_run_worker", _capture)
    rc = cli._cmd_flash(
        {"image": str(image), "drive": "E", "confirm": "ABC1234", "resume": True}
    )
    assert rc == cli.EXIT_OK
    assert seen == [True]


def test_flash_help_documents_resume(capsys):
    assert cli.main(["flash", "--help"]) == cli.EXIT_OK
    assert "--resume" in capsys.readouterr().out

# --- agent C findings: B04 B05 B09 B10 B11 L05 L06 L08 L11 L13 L16
# --- L18 L19 L20 D01 D02 D09 D10 C03


def test_flash_decompresses_archive_before_writing(tmp_path, monkeypatch, capsys):
    """B04: an archive is extracted; the raw stream is never written."""
    import gzip as gzip_lib

    payload = b"image payload"
    archive = tmp_path / "disk.img.gz"
    archive.write_bytes(gzip_lib.compress(payload))
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    seen: dict[str, object] = {}

    def _fake_run(worker):
        seen["path"] = worker.iso_path
        seen["exists"] = os.path.isfile(worker.iso_path)
        with open(worker.iso_path, "rb") as handle:
            seen["bytes"] = handle.read()
        return True, ""

    monkeypatch.setattr(cli, "_run_worker", _fake_run)

    rc = cli._cmd_flash(
        {"image": str(archive), "drive": "E", "confirm": "ABC1234"}
    )

    assert rc == cli.EXIT_OK
    assert seen["path"] != str(archive)
    assert str(seen["path"]).endswith("disk.img")
    assert seen["bytes"] == payload
    assert seen["exists"] is True
    # the temp file is gone once the write finished
    assert not os.path.exists(str(seen["path"]))
    assert "decompressed disk.img.gz" in capsys.readouterr().err


def test_flash_rejects_unsupported_compression(tmp_path, monkeypatch, capsys):
    from core import decompress

    image = tmp_path / "a.7z"
    image.write_bytes(b"data")
    monkeypatch.setattr(decompress, "compressed_format", lambda path: ".7z")
    ran: list[object] = []
    monkeypatch.setattr(cli, "_run_worker", lambda worker: ran.append(1) or (True, ""))

    rc = cli._cmd_flash(
        {"image": str(image), "drive": "E", "confirm": "ABC1234"}
    )

    assert rc == cli.EXIT_USAGE
    out = capsys.readouterr().out
    assert "unsupported compression" in out
    assert "RESULT fail" in out
    assert ran == []


def test_flash_rejects_zst_without_library(tmp_path, monkeypatch, capsys):
    import sys

    image = tmp_path / "a.img.zst"
    image.write_bytes(b"data")
    monkeypatch.setitem(sys.modules, "zstandard", None)
    ran: list[object] = []
    monkeypatch.setattr(cli, "_run_worker", lambda worker: ran.append(1) or (True, ""))

    rc = cli._cmd_flash(
        {"image": str(image), "drive": "E", "confirm": "ABC1234"}
    )

    assert rc == cli.EXIT_USAGE
    assert "zstandard" in capsys.readouterr().out
    assert ran == []


def test_flash_backup_image_writes_raw(tmp_path, monkeypatch):
    """B10: restoring a backup must not fall into the file-copy path."""
    image = tmp_path / "flint-backup-20240101-010101.img"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    seen: list[str] = []

    monkeypatch.setattr(cli, "_run_worker", lambda worker: seen.append(worker.write_mode) or (True, ""))

    rc = cli._cmd_flash(
        {"image": str(image), "drive": "E", "confirm": "ABC1234"}
    )

    assert rc == cli.EXIT_OK
    assert seen == ["dd"]


def test_flash_ignores_missing_image_size_bytes_when_absent(tmp_path, monkeypatch):
    """B10: an explicitly requested mode always wins over the backup rule."""
    image = tmp_path / "restore.img"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    seen: list[str] = []

    monkeypatch.setattr(cli, "_run_worker", lambda worker: seen.append(worker.write_mode) or (True, ""))

    rc = cli._cmd_flash(
        {
            "image": str(image),
            "drive": "E",
            "confirm": "ABC1234",
            "write-mode": "filecopy",
            # Not a real ISO: skip A-07's fail-closed FAT32 inspection,
            # which has its own tests below.
            "filesystem": "ntfs",
        }
    )

    assert rc == cli.EXIT_OK
    assert seen == ["filecopy"]


def test_flash_sidecar_mismatch_blocks_flash(tmp_path, monkeypatch, capsys):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    (tmp_path / "a.iso.sha256").write_text("0" * 64 + "\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    ran: list[object] = []
    monkeypatch.setattr(cli, "_run_worker", lambda worker: ran.append(1) or (True, ""))

    rc = cli._cmd_flash(
        {"image": str(image), "drive": "E", "confirm": "ABC1234"}
    )

    assert rc == cli.EXIT_FAIL
    out = capsys.readouterr().out
    assert "does not match" in out
    assert "RESULT fail" in out
    assert ran == []


def test_flash_matching_sidecar_allows_flash(tmp_path, monkeypatch, capsys):
    import hashlib

    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    digest = hashlib.sha256(b"data").hexdigest()
    (tmp_path / "a.iso.sha256").write_text(digest + "\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    ran: list[object] = []
    monkeypatch.setattr(cli, "_run_worker", lambda worker: ran.append(1) or (True, ""))

    rc = cli._cmd_flash(
        {"image": str(image), "drive": "E", "confirm": "ABC1234"}
    )

    assert rc == cli.EXIT_OK
    assert ran == [1]
    assert "sidecar checksum OK" in capsys.readouterr().err


def test_sidecar_filename_column_selects_this_image(tmp_path, capsys):
    """E: the sidecar is validated against this image's basename."""
    import hashlib

    image = tmp_path / "ubuntu.iso"
    image.write_bytes(b"data")
    digest = hashlib.sha256(b"data").hexdigest()
    sidecar = tmp_path / "ubuntu.iso.sha256"

    sidecar.write_text(f"{digest}  other.iso\n", encoding="utf-8")
    assert cli._check_sidecar(str(image)) == cli.EXIT_USAGE
    assert "lists no SHA-256 digest for ubuntu.iso" in capsys.readouterr().out

    sidecar.write_text(f"{digest} *ubuntu.iso\n", encoding="utf-8")
    assert cli._check_sidecar(str(image)) is None

    sidecar.write_text(f"{digest}\n", encoding="utf-8")
    assert cli._check_sidecar(str(image)) is None



def test_clone_gates_on_exact_size_bytes(monkeypatch, capsys):
    """L05: rounded size_gb must not decide the clone gate."""
    source = {
        "physical_path": r"\\.\PHYSICALDRIVE3",
        "serial": "SRC1111",
        "model": "USB Stick",
        "size_gb": 16,
        "size_bytes": 15_000_000_000,
        "letter": "E",
        "letters": ["E"],
        "name": "USB Stick",
    }
    target = dict(
        source,
        physical_path=r"\\.\PHYSICALDRIVE4",
        serial="TGT1111",
        size_bytes=14_000_000_000,
        letter="F",
        letters=["F"],
    )
    monkeypatch.setattr(cli, "_detect_drives", lambda *_: [source, target])

    rc = cli._cmd_clone(
        {"from": "SRC1111", "to": "TGT1111", "confirm": "TGT1111"}
    )

    assert rc == cli.EXIT_USAGE
    assert "smaller than the source" in capsys.readouterr().out


def test_check_fake_probe_uses_size_bytes(monkeypatch):
    """L06: the probe reads at the exact capacity, not a rounded offset."""
    from core import fake_detect

    calls: list[tuple[str, int]] = []
    monkeypatch.setattr(
        fake_detect,
        "probe_capacity",
        lambda path, reported: calls.append((path, reported)) or (False, "clean"),
    )

    rc = cli._check_fake_drive(
        {"physical_path": "X", "size_gb": 64, "size_bytes": 64_000_000_012},
        False,
    )

    assert rc is None
    assert calls == [("X", 64_000_000_012)]


def test_flash_verify_reads_drive_back_exactly_once(tmp_path, monkeypatch, capsys):
    """L08: the writer's read-back is the only verification pass."""
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    runs: list[object] = []
    second_pass: list[object] = []
    monkeypatch.setattr(cli, "_run_worker", lambda worker: runs.append(worker) or (True, ""))
    monkeypatch.setattr(
        cli, "_cmd_verify_raw", lambda *a, **k: second_pass.append(a) or cli.EXIT_OK
    )

    rc = cli._cmd_flash(
        {"image": str(image), "drive": "E", "confirm": "ABC1234", "verify": True}
    )

    assert rc == cli.EXIT_OK
    assert len(runs) == 1
    assert second_pass == []
    assert "flashed and verified" in capsys.readouterr().out


def test_flash_all_parallel_serves_multi_image_fleets(
    tmp_path, monkeypatch, capsys
):
    """L11: --parallel fans out over drives even with several images."""
    import threading

    one = tmp_path / "one.iso"
    two = tmp_path / "two.iso"
    one.write_bytes(b"1")
    two.write_bytes(b"2")
    first = _fake_drives()[0]
    second = dict(
        first,
        physical_path=r"\\.\PHYSICALDRIVE4",
        serial="DEF5678",
        letter="F",
        letters=["F"],
    )
    monkeypatch.setattr(cli, "_detect_drives", lambda *_: [first, second])
    monkeypatch.setattr("core.paths.APP_DIR", tmp_path / "app")
    started: list[tuple[str, str]] = []
    lock = threading.Lock()

    def _fake_run(worker):
        with lock:
            started.append((worker.target_fingerprint, worker.iso_path))
        return True, ""

    monkeypatch.setattr(cli, "_run_worker", _fake_run)
    monkeypatch.setattr("time.sleep", lambda seconds: None)

    rc = cli._cmd_flash_all(
        {
            "images": [str(one), str(two)],
            "confirm": "ARM",
            "timeout": "1",
            "parallel": "2",
        }
    )

    assert rc == cli.EXIT_OK
    # one campaign job per drive, each flashing every image
    assert len(started) == 4
    assert {fingerprint for fingerprint, _ in started} == {"ABC1234", "DEF5678"}
    assert sorted(path for _, path in started) == sorted(
        [str(one), str(one), str(two), str(two)]
    )
    assert len(list((tmp_path / "app" / "jobs").glob("*.json"))) == 2


def test_flash_bypass_tpm_requires_filecopy(tmp_path, monkeypatch, capsys):
    """L13: a bypass that can never patch fails instead of being ignored."""
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    ran: list[object] = []
    monkeypatch.setattr(cli, "_run_worker", lambda worker: ran.append(1) or (True, ""))

    rc = cli._cmd_flash(
        {
            "image": str(image),
            "drive": "E",
            "confirm": "ABC1234",
            "bypass-tpm": True,
        }
    )

    assert rc == cli.EXIT_USAGE
    out = capsys.readouterr().out
    assert "bypass-tpm" in out
    assert "filecopy" in out
    assert ran == []


def test_flash_all_rejects_bypass_tpm_without_filecopy(tmp_path, capsys):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")

    rc = cli._cmd_flash_all(
        {"images": [str(image)], "confirm": "ARM", "bypass-tpm": True}
    )

    assert rc == cli.EXIT_USAGE
    assert "bypass-tpm" in capsys.readouterr().out


def test_deploy_rejects_bypass_tpm_without_filecopy(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("core.paths.APP_DIR", tmp_path / "app")
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")

    rc = cli._cmd_deploy(
        {
            "images": [str(image)],
            "drives": ["E"],
            "confirm": "ARM",
            "bypass-tpm": True,
        }
    )

    assert rc == cli.EXIT_USAGE
    assert "bypass-tpm" in capsys.readouterr().out


def test_queue_forwards_write_mode_and_bypass(tmp_path, monkeypatch, capsys):
    queue_file = tmp_path / "queue.txt"
    queue_file.write_text("disk.img\n", encoding="utf-8")
    disk = tmp_path / "disk.img"
    disk.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    seen: dict[str, object] = {}

    def _capture(worker):
        seen["write_mode"] = worker.write_mode
        seen["bypass_tpm"] = worker.bypass_tpm
        return True, ""

    monkeypatch.setattr(cli, "_run_worker", _capture)
    # The fixture image is not Windows Setup media and the test machine's
    # DISM WIM provider is not guaranteed; this test is only about option
    # forwarding, not the bypass preflight itself.
    monkeypatch.setattr("core.iso.has_boot_wim", lambda path: True)
    monkeypatch.setattr("core.tpm_bypass.preflight_error", lambda: None)
    # The fixture image is not an ISO; A-07's fail-closed FAT32 check is
    # covered separately. This test is only about option forwarding.
    monkeypatch.setattr(cli, "_fat32_preflight", lambda *a, **k: None)

    rc = cli._cmd_queue(
        {
            "file": str(queue_file),
            "drive": "E",
            "confirm": "ABC1234",
            "write-mode": "filecopy",
            "bypass-tpm": True,
        }
    )

    assert rc == cli.EXIT_OK
    assert seen == {"write_mode": "filecopy", "bypass_tpm": True}


def test_queue_bypass_tpm_without_filecopy_fails(tmp_path, monkeypatch, capsys):
    queue_file = tmp_path / "queue.txt"
    queue_file.write_text("disk.iso\n", encoding="utf-8")
    disk = tmp_path / "disk.iso"
    disk.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    ran: list[object] = []
    monkeypatch.setattr(cli, "_run_worker", lambda worker: ran.append(1) or (True, ""))

    rc = cli._cmd_queue(
        {"file": str(queue_file), "drive": "E", "confirm": "ABC1234", "bypass-tpm": True}
    )

    assert rc == cli.EXIT_USAGE
    assert "bypass-tpm" in capsys.readouterr().out
    assert ran == []


def test_bypass_tpm_requires_drive(capsys):
    rc = cli._cmd_bypass_tpm({})
    assert rc == cli.EXIT_USAGE
    assert "--drive" in capsys.readouterr().out


def test_bypass_tpm_elevates_but_is_not_destructive(monkeypatch, capsys):
    assert "bypass-tpm" not in cli._WRITE_OPTION_COMMANDS
    from core import drives

    called: list[list[str]] = []
    signoffs: list[int] = []
    monkeypatch.setattr(
        cli, "ensure_elevated", lambda argv: called.append(list(argv)) or None
    )
    monkeypatch.setattr(cli, "_signoff", lambda: signoffs.append(1))
    monkeypatch.setattr(cli, "_detect_drives", lambda *a, **k: _fake_drives())
    monkeypatch.setattr(drives, "DriveDetector", lambda: _FakeDetector(set()))
    monkeypatch.setattr("core.tpm_bypass.preflight_error", lambda: None)
    real_isfile = os.path.isfile
    monkeypatch.setattr(
        cli.os.path,
        "isfile",
        lambda path: path == "E:\\sources\\boot.wim" or real_isfile(path),
    )
    patched: list[str] = []
    monkeypatch.setattr(
        "core.tpm_bypass.patch_boot_wim_on_usb",
        lambda letter: patched.append(letter),
    )

    rc = cli.main(["--cli", "bypass-tpm", "--drive", "E"])

    assert rc == cli.EXIT_OK
    assert called, "bypass-tpm must request elevation"
    assert signoffs == [], "non-destructive retry must not print write sign-off"
    assert patched == ["E"]
    assert "TPM bypass applied" in capsys.readouterr().out


def test_bypass_tpm_preflight_failure_before_drive_lookup(monkeypatch, capsys):
    enumerated: list[int] = []
    monkeypatch.setattr(
        cli,
        "_detect_drives",
        lambda *a, **k: enumerated.append(1) or _fake_drives(),
    )
    monkeypatch.setattr(
        "core.tpm_bypass.preflight_error",
        lambda: "TPM bypass requires DISM with WIM mounting support",
    )

    rc = cli._cmd_bypass_tpm({"drive": "E"})

    assert rc == cli.EXIT_USAGE
    assert "DISM" in capsys.readouterr().out
    assert enumerated == []


def test_bypass_tpm_missing_boot_wim_names_normalized_letter(
    monkeypatch, capsys
):
    from core import drives

    drive = dict(_fake_drives()[0], letters=["e:\\", "f:"])
    monkeypatch.setattr(cli, "_detect_drives", lambda *a, **k: [drive])
    monkeypatch.setattr("core.tpm_bypass.preflight_error", lambda: None)
    monkeypatch.setattr(drives, "DriveDetector", lambda: _FakeDetector(set()))
    monkeypatch.setattr(cli.os.path, "isfile", lambda path: False)

    rc = cli._cmd_bypass_tpm({"drive": "ABC1234"})

    assert rc == cli.EXIT_FAIL
    out = capsys.readouterr().out
    assert "sources\\boot.wim not found on E:" in out
    assert "not Windows Setup media" in out


def test_bypass_tpm_refuses_system_disk(monkeypatch, capsys):
    from core import drives

    drive = _fake_drives()[0]
    monkeypatch.setattr(cli, "_detect_drives", lambda *a, **k: [drive])
    monkeypatch.setattr("core.tpm_bypass.preflight_error", lambda: None)
    monkeypatch.setattr(
        drives,
        "DriveDetector",
        lambda: _FakeDetector({drive["physical_path"]}),
    )

    rc = cli._cmd_bypass_tpm({"drive": "E"})

    assert rc == cli.EXIT_USAGE
    assert "system disk" in capsys.readouterr().out


def test_bypass_tpm_requires_mounted_volume_letter(monkeypatch, capsys):
    from core import drives

    drive = dict(_fake_drives()[0], letters=[], letter="")
    monkeypatch.setattr(cli, "_detect_drives", lambda *a, **k: [drive])
    monkeypatch.setattr("core.tpm_bypass.preflight_error", lambda: None)
    monkeypatch.setattr(drives, "DriveDetector", lambda: _FakeDetector(set()))

    rc = cli._cmd_bypass_tpm({"drive": "ABC1234"})

    assert rc == cli.EXIT_USAGE
    assert "no mounted volume letter" in capsys.readouterr().out


def test_bypass_tpm_patches_first_letter_with_boot_wim(
    monkeypatch, capsys
):
    from core import drives

    drive = dict(_fake_drives()[0], letters=["e:\\", "f:"])
    monkeypatch.setattr(cli, "_detect_drives", lambda *a, **k: [drive])
    monkeypatch.setattr("core.tpm_bypass.preflight_error", lambda: None)
    monkeypatch.setattr(drives, "DriveDetector", lambda: _FakeDetector(set()))
    monkeypatch.setattr(
        cli.os.path,
        "isfile",
        lambda path: path.lower() == "f:\\sources\\boot.wim",
    )
    patched: list[str] = []
    monkeypatch.setattr(
        "core.tpm_bypass.patch_boot_wim_on_usb",
        lambda letter: patched.append(letter),
    )

    rc = cli._cmd_bypass_tpm({"drive": "ABC1234"})

    assert rc == cli.EXIT_OK
    assert patched == ["F"]
    out = capsys.readouterr().out
    assert "RESULT ok" in out
    assert "TPM bypass applied to sources\\boot.wim on F:" in out


def test_bypass_tpm_patch_error_fails_with_cleanup_detail(
    monkeypatch, capsys
):
    from core import drives
    from core.tpm_bypass import TpmBypassError

    monkeypatch.setattr(cli, "_detect_drives", lambda *a, **k: _fake_drives())
    monkeypatch.setattr("core.tpm_bypass.preflight_error", lambda: None)
    monkeypatch.setattr(drives, "DriveDetector", lambda: _FakeDetector(set()))
    monkeypatch.setattr(cli.os.path, "isfile", lambda path: True)

    def fail(letter):
        raise TpmBypassError(
            "TPM bypass could not patch sources\\boot.wim on E: boom; "
            "Cleanup-WIM also failed"
        )

    monkeypatch.setattr("core.tpm_bypass.patch_boot_wim_on_usb", fail)

    rc = cli._cmd_bypass_tpm({"drive": "E"})

    assert rc == cli.EXIT_FAIL
    out = capsys.readouterr().out
    assert "TPM bypass could not patch" in out
    assert "Cleanup-WIM also failed" in out


def test_flash_copy_complete_warning_returns_warning_and_history(
    tmp_path, monkeypatch, capsys
):
    from core import drives, history

    image = tmp_path / "win.iso"
    image.write_bytes(b"data")
    drive = _fake_drives()[0]
    monkeypatch.setattr(cli, "_detect_drives", lambda *a, **k: [drive])
    monkeypatch.setattr(drives, "DriveDetector", lambda: _FakeDetector(set()))
    warning = (
        "TPM bypass could not patch sources\\boot.wim on E: boom. "
        "Only the TPM bypass is missing \u2014 the copied image is intact."
    )
    monkeypatch.setattr(cli, "_run_worker", lambda worker: (True, warning))

    rc = cli._cmd_flash(
        {
            "image": str(image),
            "drive": "E",
            "confirm": "ABC1234",
            "verify": True,
        }
    )

    assert rc == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "RESULT warning" in out
    assert warning in out
    entries = [
        entry
        for entry in history.load_history()
        if entry.get("operation") == "flash"
    ]
    assert entries and entries[-1]["success"] is True
    assert entries[-1]["verified"] is False


def test_queue_copy_complete_warning_continues_and_returns_warning(
    tmp_path, monkeypatch, capsys
):
    from core import drives

    first = tmp_path / "one.iso"
    second = tmp_path / "two.iso"
    first.write_bytes(b"1")
    second.write_bytes(b"2")
    queue_file = tmp_path / "queue.txt"
    queue_file.write_text(f"{first}\n{second}\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_detect_drives", lambda *a, **k: _fake_drives())
    monkeypatch.setattr(drives, "DriveDetector", lambda: _FakeDetector(set()))
    started: list[str] = []

    def _fake_run(worker):
        started.append(worker.iso_path)
        if len(started) == 1:
            return True, "TPM bypass could not patch sources\\boot.wim on E: boom"
        return True, ""

    monkeypatch.setattr(cli, "_run_worker", _fake_run)

    rc = cli._cmd_queue(
        {"file": str(queue_file), "drive": "E", "confirm": "ABC1234"}
    )

    assert rc == cli.EXIT_OK
    assert started == [str(first), str(second)]
    out = capsys.readouterr().out
    assert "RESULT warning" in out
    assert "queue complete (2 images) with warnings" in out
    assert "one.iso: TPM bypass could not patch" in out


def test_flash_all_serial_warning_returns_warning(
    tmp_path, monkeypatch, capsys
):
    from core import drives

    image = tmp_path / "win.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    monkeypatch.setattr(drives, "DriveDetector", lambda: _FakeDetector(set()))
    monkeypatch.setattr(
        cli,
        "_run_worker",
        lambda worker: (
            True,
            "TPM bypass could not patch sources\\boot.wim on E: boom",
        ),
    )
    monkeypatch.setattr("time.sleep", lambda seconds: None)

    rc = cli._cmd_flash_all(
        {"images": [str(image)], "confirm": "ARM", "timeout": "1"}
    )

    assert rc == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "RESULT warning" in out
    assert "fleet complete: 1 drive(s) flashed with warnings" in out
    assert "TPM bypass could not patch" in out


def test_flash_all_parallel_warning_and_manifest_bypass_option(
    tmp_path, monkeypatch, capsys
):
    from core import drives, jobs

    image = tmp_path / "win.iso"
    image.write_bytes(b"data")
    first = _fake_drives()[0]
    second = dict(
        first,
        physical_path=r"\\.\PHYSICALDRIVE4",
        serial="DEF5678",
        letter="F",
        letters=["F"],
    )
    monkeypatch.setattr(cli, "_detect_drives", lambda *_: [first, second])
    monkeypatch.setattr(drives, "DriveDetector", lambda: _FakeDetector(set()))
    monkeypatch.setattr("core.paths.APP_DIR", tmp_path / "app")
    monkeypatch.setattr("core.iso.has_boot_wim", lambda path: True)
    monkeypatch.setattr("core.tpm_bypass.preflight_error", lambda: None)
    monkeypatch.setattr(cli, "_fat32_preflight", lambda *a, **k: None)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    seen: list[tuple[str, bool]] = []

    def _fake_run(worker):
        seen.append((worker.target_fingerprint, worker.bypass_tpm))
        return (
            True,
            "TPM bypass could not patch sources\\boot.wim on X: boom",
        )

    monkeypatch.setattr(cli, "_run_worker", _fake_run)

    rc = cli._cmd_flash_all(
        {
            "images": [str(image)],
            "confirm": "ARM",
            "timeout": "1",
            "parallel": "2",
            "write-mode": "filecopy",
            "filesystem": "ntfs",
            "partition-scheme": "gpt",
            "bypass-tpm": True,
        }
    )

    assert rc == cli.EXIT_OK
    assert sorted(seen) == [("ABC1234", True), ("DEF5678", True)]
    out = capsys.readouterr().out
    assert "RESULT warning" in out
    assert "fleet complete: 2 drive(s) flashed with warnings" in out
    manifests = [
        jobs.load_manifest(path)
        for path in (tmp_path / "app" / "jobs").glob("*.json")
    ]
    assert len(manifests) == 2
    assert all(m.options.get("bypass_tpm") is True for m in manifests)
    assert all(
        (m.write_mode, m.filesystem, m.partition_scheme)
        == ("filecopy", "ntfs", "gpt")
        for m in manifests
    )
    assert all(m.state == "passed" and m.warning for m in manifests)


def test_deploy_campaign_warning_is_persisted_and_reported(
    tmp_path, monkeypatch, capsys
):
    from core import drives
    from core.jobs import load_manifest

    image = tmp_path / "win.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", lambda *_: _fake_drives())
    monkeypatch.setattr(drives, "DriveDetector", lambda: _FakeDetector(set()))
    monkeypatch.setattr("core.paths.APP_DIR", tmp_path / "app")
    warning = "TPM bypass could not patch sources\\boot.wim on E: boom"
    monkeypatch.setattr(cli, "_run_worker", lambda worker: (True, warning))

    rc = cli._cmd_deploy(
        {
            "images": [str(image)],
            "drives": ["ABC1234"],
            "confirm": "ARM",
            "write-mode": "filecopy",
            "filesystem": "ntfs",
            "partition-scheme": "gpt",
        }
    )

    assert rc == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "RESULT warning" in out
    assert "deploy complete: 1 target(s) passed with warnings" in out
    assert warning in out
    manifests = [
        load_manifest(path)
        for path in (tmp_path / "app" / "jobs").glob("*.json")
    ]
    assert len(manifests) == 1
    assert manifests[0].state == "passed"
    assert manifests[0].warning == warning
    assert manifests[0].write_mode == "filecopy"
    assert manifests[0].filesystem == "ntfs"
    assert manifests[0].partition_scheme == "gpt"


def test_deploy_run_honours_manifest_bypass_and_warning(
    tmp_path, monkeypatch, capsys
):
    from core import drives
    from core.jobs import (
        JobManifest,
        load_manifest,
        save_manifest,
        source_sha256,
    )

    image = tmp_path / "win.iso"
    image.write_bytes(b"data")
    app = tmp_path / "app"
    jobs_dir = app / "jobs"
    jobs_dir.mkdir(parents=True)
    manifest = JobManifest(
        source_path=str(image),
        source_size=image.stat().st_size,
        source_sha256=source_sha256(image),
        target_fingerprint="ABC1234",
        target_size=16_000_000_000,
        options={
            "chunk_size": 8 * 1024 * 1024,
            "verify_after_write": True,
            "verify_sha256": True,
            "bad_block_scan": False,
            "bypass_tpm": True,
        },
        write_mode="filecopy",
        filesystem="ntfs",
        partition_scheme="gpt",
        state="resumable",
    )
    path = jobs_dir / f"{manifest.job_id}.json"
    save_manifest(path, manifest)
    monkeypatch.setattr("core.paths.APP_DIR", app)
    monkeypatch.setattr(cli, "_detect_drives", lambda *_: _fake_drives())
    monkeypatch.setattr(drives, "DriveDetector", lambda: _FakeDetector(set()))
    monkeypatch.setattr("core.iso.has_boot_wim", lambda source: True)
    monkeypatch.setattr("core.tpm_bypass.preflight_error", lambda: None)
    monkeypatch.setattr(cli, "_fat32_preflight", lambda *a, **k: None)
    seen: list[tuple[bool, str, str, str]] = []
    warning = "TPM bypass could not patch sources\\boot.wim on E: boom"

    def _warning_run(worker):
        seen.append(
            (
                worker.bypass_tpm,
                worker.write_mode,
                worker.filesystem,
                worker.partition_scheme,
            )
        )
        return True, warning

    monkeypatch.setattr(cli, "_run_worker", _warning_run)

    rc = cli._cmd_deploy({"run": True, "job": manifest.job_id})

    assert rc == cli.EXIT_OK
    assert seen == [(True, "filecopy", "ntfs", "gpt")]
    out = capsys.readouterr().out
    assert "RESULT warning" in out
    assert "deployment job completed with warning" in out
    loaded = load_manifest(path)
    assert loaded.state == "passed"
    assert loaded.warning == warning

    monkeypatch.setattr(
        cli, "_run_worker", lambda worker: (True, "")
    )
    rc = cli._cmd_deploy({"run": True, "job": manifest.job_id})

    assert rc == cli.EXIT_OK
    assert "RESULT ok" in capsys.readouterr().out
    loaded = load_manifest(path)
    assert loaded.state == "passed"
    assert loaded.warning is None


def test_deploy_run_restores_write_layout_and_honours_cli_override(
    tmp_path, monkeypatch, capsys
):
    from core import drives
    from core.jobs import JobManifest, save_manifest, source_sha256

    image = tmp_path / "win.iso"
    image.write_bytes(b"data")
    app = tmp_path / "app"
    jobs_dir = app / "jobs"
    jobs_dir.mkdir(parents=True)
    manifest = JobManifest(
        source_path=str(image),
        source_size=image.stat().st_size,
        source_sha256=source_sha256(image),
        target_fingerprint="ABC1234",
        target_size=16_000_000_000,
        options={
            "chunk_size": 8 * 1024 * 1024,
            "verify_after_write": False,
            "verify_sha256": True,
            "bad_block_scan": False,
        },
        write_mode="filecopy",
        filesystem="exfat",
        partition_scheme="mbr",
        state="resumable",
    )
    save_manifest(jobs_dir / f"{manifest.job_id}.json", manifest)
    monkeypatch.setattr("core.paths.APP_DIR", app)
    monkeypatch.setattr(cli, "_detect_drives", lambda *_: _fake_drives())
    monkeypatch.setattr(drives, "DriveDetector", lambda: _FakeDetector(set()))
    monkeypatch.setattr(cli, "_fat32_preflight", lambda *a, **k: None)
    seen: list[tuple[str, str, str]] = []

    def _capture(worker):
        seen.append(
            (worker.write_mode, worker.filesystem, worker.partition_scheme)
        )
        return True, ""

    monkeypatch.setattr(cli, "_run_worker", _capture)

    rc = cli._cmd_deploy({"run": True, "job": manifest.job_id})

    assert rc == cli.EXIT_OK
    assert seen == [("filecopy", "exfat", "mbr")]
    capsys.readouterr()

    rc = cli._cmd_deploy(
        {
            "run": True,
            "job": manifest.job_id,
            "write-mode": "dd",
            "filesystem": "ntfs",
            "partition-scheme": "gpt",
        }
    )

    assert rc == cli.EXIT_OK
    assert seen[-1] == ("dd", "ntfs", "gpt")


def test_deploy_run_failure_clears_manifest_warning(
    tmp_path, monkeypatch, capsys
):
    from core import drives
    from core.jobs import (
        JobManifest,
        load_manifest,
        save_manifest,
        source_sha256,
    )

    image = tmp_path / "win.iso"
    image.write_bytes(b"data")
    app = tmp_path / "app"
    jobs_dir = app / "jobs"
    jobs_dir.mkdir(parents=True)
    manifest = JobManifest(
        source_path=str(image),
        source_size=image.stat().st_size,
        source_sha256=source_sha256(image),
        target_fingerprint="ABC1234",
        target_size=16_000_000_000,
        options={
            "chunk_size": 8 * 1024 * 1024,
            "verify_after_write": False,
            "verify_sha256": True,
            "bad_block_scan": False,
        },
        state="resumable",
        warning="stale warning",
    )
    path = jobs_dir / f"{manifest.job_id}.json"
    save_manifest(path, manifest)
    monkeypatch.setattr("core.paths.APP_DIR", app)
    monkeypatch.setattr(cli, "_detect_drives", lambda *_: _fake_drives())
    monkeypatch.setattr(drives, "DriveDetector", lambda: _FakeDetector(set()))
    monkeypatch.setattr(cli, "_run_worker", lambda worker: (False, "boom"))

    rc = cli._cmd_deploy({"run": True, "job": manifest.job_id})

    assert rc == cli.EXIT_FAIL
    loaded = load_manifest(path)
    assert loaded.state == "resumable"
    assert loaded.error == "boom"
    assert loaded.warning is None


def test_deploy_status_includes_warning_in_text_and_json(
    tmp_path, monkeypatch, capsys
):
    from core.jobs import JobManifest, save_manifest

    app = tmp_path / "app"
    jobs_dir = app / "jobs"
    jobs_dir.mkdir(parents=True)
    manifest = JobManifest(
        source_path="image.iso",
        source_size=10,
        source_sha256="a" * 64,
        target_fingerprint="serial:ONE",
        target_size=100,
        state="passed",
        warning="TPM bypass incomplete",
    )
    save_manifest(jobs_dir / f"{manifest.job_id}.json", manifest)
    monkeypatch.setattr("core.paths.APP_DIR", app)

    assert cli.main(["deploy", "--status"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert f"JOB {manifest.job_id} passed" in out
    assert "warning=TPM bypass incomplete" in out

    assert cli.main(["--json", "deploy", "--status"]) == cli.EXIT_OK
    objects = [
        json.loads(line) for line in capsys.readouterr().out.splitlines()
    ]
    payload = next(
        obj for obj in objects if obj["type"] == "deployment_jobs"
    )
    record = next(j for j in payload["jobs"] if j["job"] == manifest.job_id)
    assert record["warning"] == "TPM bypass incomplete"


def test_deploy_forwards_write_mode_to_worker(tmp_path, monkeypatch, capsys):
    image = tmp_path / "a.iso"
    image.write_bytes(b"image")
    first = _fake_drives()[0]
    second = dict(
        first,
        physical_path=r"\\.\PHYSICALDRIVE4",
        serial="DEF5678",
        letter="F",
        letters=["F"],
    )
    monkeypatch.setattr(cli, "_detect_drives", lambda *_: [first, second])
    monkeypatch.setattr("core.paths.APP_DIR", tmp_path / "app")
    seen: list[str] = []

    monkeypatch.setattr(cli, "_run_worker", lambda worker: seen.append(worker.write_mode) or (True, ""))
    # Not real Windows Setup media and DISM is not guaranteed on the test
    # machine: this test is only about write-mode forwarding.
    monkeypatch.setattr("core.iso.has_boot_wim", lambda path: True)
    monkeypatch.setattr("core.tpm_bypass.preflight_error", lambda: None)
    # Not a real ISO: A-07's fail-closed FAT32 inspection is covered by its
    # own tests. This test is only about write-mode forwarding.
    monkeypatch.setattr(cli, "_fat32_preflight", lambda *a, **k: None)

    rc = cli._cmd_deploy(
        {
            "images": [str(image)],
            "drives": ["ABC1234", "DEF5678"],
            "confirm": "ARM",
            "parallel": "1",
            "write-mode": "filecopy",
            "bypass-tpm": True,
        }
    )

    assert rc == cli.EXIT_OK
    assert seen == ["filecopy", "filecopy"]


def test_list_json_reports_size_bytes(monkeypatch, capsys):
    drives = [
        {
            "physical_path": r"\\.\PHYSICALDRIVE3",
            "serial": "ABC1234",
            "model": "USB Stick",
            "size_gb": 16,
            "size_bytes": 17_179_869_184,
            "letter": "E",
            "letters": ["E"],
            "name": "USB Stick",
        }
    ]
    monkeypatch.setattr(cli, "_detect_drives", lambda *_: drives)

    assert cli.main(["list", "--json"]) == cli.EXIT_OK

    objects = [
        json.loads(line) for line in capsys.readouterr().out.splitlines()
    ]
    payload = next(obj for obj in objects if obj["type"] == "drives")
    assert payload["drives"][0]["size_bytes"] == 17_179_869_184


def test_double_cli_flag_is_stripped(monkeypatch, capsys):
    """L18: every --cli token disappears, not just the first."""
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)

    rc = cli.main(["--cli", "--cli", "list"])

    assert rc == cli.EXIT_OK
    assert "RESULT ok" in capsys.readouterr().out


def test_version_text_mode_emits_result(capsys):
    assert cli.main(["--version"]) == cli.EXIT_OK
    assert "RESULT ok" in capsys.readouterr().out


def test_help_text_mode_emits_result(capsys):
    assert cli.main(["help", "flash"]) == cli.EXIT_OK
    assert "RESULT ok" in capsys.readouterr().out


def test_bare_argv_text_mode_emits_result(capsys):
    assert cli.main([]) == cli.EXIT_OK
    assert "RESULT ok" in capsys.readouterr().out


def test_completions_text_mode_emits_result(capsys):
    assert cli.main(["completions"]) == cli.EXIT_OK
    captured = capsys.readouterr()
    assert "Register-ArgumentCompleter" in captured.out
    # L19 keeps the RESULT line, but off the script stream.
    assert "RESULT ok" in captured.err



def test_elevation_rebuilds_from_passed_argv(monkeypatch, capsys):
    """L20: the relaunch uses argv given to main(), not the host's argv."""
    recorded: list[list[str]] = []
    monkeypatch.setattr(
        cli, "ensure_elevated", lambda argv: recorded.append(argv) or None
    )

    rc = cli.main(["wipe", "--yes"])

    assert rc == cli.EXIT_USAGE
    assert len(recorded) == 1
    assert recorded[0][-2:] == ["wipe", "--yes"]


def test_elevated_relay_has_no_operation_timeout(monkeypatch):
    """A-02: only the UAC prompt is bounded, never the destructive write."""
    seen: dict[str, object] = {}
    sentinel = object()

    def fake_popen(args, **kwargs):
        seen["args"] = args
        seen["kwargs"] = kwargs
        return sentinel

    monkeypatch.setattr(cli.subprocess, "Popen", fake_popen)
    result = cli._run_elevated_relaunch("echo ok")

    assert result is sentinel
    assert seen["args"] == [
        cli._POWERSHELL,
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        "echo ok",
    ]
    assert os.path.isabs(cli._POWERSHELL)
    assert "timeout" not in seen["kwargs"]
    assert seen["kwargs"]["stdout"] == cli.subprocess.DEVNULL


class _FakeElevationProc:
    def __init__(self) -> None:
        self.returncode: int | None = None
        self.polls = 0
        self.terminated = False

    def poll(self) -> int | None:
        self.polls += 1
        return None

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 1

    def kill(self) -> None:
        self.terminated = True
        self.returncode = 1


def test_ensure_elevated_waits_for_a_long_operation(monkeypatch):
    """The child may report started and then run far past 60 seconds."""
    proc = _FakeElevationProc()
    monkeypatch.setattr(cli, "ensure_elevated", _REAL_ENSURE_ELEVATED)
    monkeypatch.setattr(
        cli.ctypes.windll.shell32, "IsUserAnAdmin", lambda: False
    )
    monkeypatch.setattr(cli, "_run_elevated_relaunch", lambda ps: proc)
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)
    statuses = iter(
        [
            (False, None, None),
            (True, 4321, None),
            (True, 4321, 0),
        ]
    )
    monkeypatch.setattr(
        cli, "_read_elevation_status", lambda path, identity=None: next(statuses)
    )

    assert cli.ensure_elevated(["flint", "flash"]) == cli.EXIT_OK
    assert not proc.terminated


def test_ensure_elevated_prompt_timeout_reports_no_admin(monkeypatch):
    """An unanswered UAC prompt must stop the relay, not a running write."""
    proc = _FakeElevationProc()
    monkeypatch.setattr(cli, "ensure_elevated", _REAL_ENSURE_ELEVATED)
    monkeypatch.setattr(
        cli.ctypes.windll.shell32, "IsUserAnAdmin", lambda: False
    )
    monkeypatch.setattr(cli, "_run_elevated_relaunch", lambda ps: proc)
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(cli, "_ELEVATION_PROMPT_TIMEOUT_SECONDS", 0.0)
    monkeypatch.setattr(
        cli,
        "_read_elevation_status",
        lambda path, identity=None: (False, None, None),
    )

    assert cli.ensure_elevated(["flint", "flash"]) == cli.EXIT_NO_ADMIN
    assert proc.terminated


def test_ensure_elevated_waits_for_a_child_started_at_the_timeout(
    monkeypatch,
):
    """A-02: the timeout race must still wait for the reported child."""
    proc = _FakeElevationProc()
    monkeypatch.setattr(cli, "ensure_elevated", _REAL_ENSURE_ELEVATED)
    monkeypatch.setattr(
        cli.ctypes.windll.shell32, "IsUserAnAdmin", lambda: False
    )
    monkeypatch.setattr(cli, "_run_elevated_relaunch", lambda ps: proc)
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(cli, "_ELEVATION_PROMPT_TIMEOUT_SECONDS", 0.0)
    statuses = iter(
        [
            (False, None, None),
            (True, 4321, None),  # child reported in after terminate()
        ]
    )
    monkeypatch.setattr(
        cli, "_read_elevation_status", lambda path, identity=None: next(statuses)
    )
    waited: list[int | None] = []

    def _wait(worker, path, child_pid, status_identity=None):
        waited.append(child_pid)
        return 0, 0

    monkeypatch.setattr(cli, "_wait_for_elevated_child", _wait)

    assert cli.ensure_elevated(["flint", "flash"]) == cli.EXIT_OK
    assert proc.terminated
    assert waited == [4321]


def test_elevated_child_running_keeps_the_full_64bit_handle(monkeypatch):
    """P3: default c_int prototypes truncate pointer-sized process handles."""
    handle = 0x1_0000_002A
    seen: dict[str, object] = {}

    def _open_process(access, inherit, pid):
        seen["open"] = (access, inherit, pid)
        return handle

    def _wait(h, timeout):
        seen["wait"] = (h, timeout)
        return 0x102  # WAIT_TIMEOUT: the process object is not signalled

    def _close(h):
        seen["close"] = h
        return 1

    monkeypatch.setattr(
        cli.ctypes.windll.kernel32, "OpenProcess", _open_process
    )
    monkeypatch.setattr(
        cli.ctypes.windll.kernel32, "WaitForSingleObject", _wait
    )
    monkeypatch.setattr(cli.ctypes.windll.kernel32, "CloseHandle", _close)

    assert cli._elevated_child_running(4321) is True
    assert seen["open"] == (0x00100000, False, 4321)
    assert seen["wait"] == (handle, 0)
    assert seen["close"] == handle


def _argument_string_from_relay(ps: str) -> str:
    """Extract and unquote the Start-Process -ArgumentList literal."""
    marker = "-ArgumentList "
    start = ps.index(marker) + len(marker)
    assert ps[start] == "'"
    out: list[str] = []
    i = start + 1
    while i < len(ps):
        if ps[i] == "'":
            if i + 1 < len(ps) and ps[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            break
        out.append(ps[i])
        i += 1
    return "".join(out)


def _parse_windows_command_line(cmdline: str) -> list[str]:
    """Authoritative MSVCRT parsing, the same rules the child process uses."""
    import ctypes
    from ctypes import wintypes

    argc = ctypes.c_int()
    shell32 = ctypes.windll.shell32
    shell32.CommandLineToArgvW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.POINTER(ctypes.c_int),
    ]
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    argv = shell32.CommandLineToArgvW(cmdline, ctypes.byref(argc))
    try:
        return [argv[i] for i in range(argc.value)]
    finally:
        ctypes.windll.kernel32.LocalFree(argv)


@pytest.mark.parametrize(
    "args",
    [
        ["list"],
        [
            "flash",
            "--image",
            r"C:\images\ubuntu 24.04.iso",
            "--drive",
            "E:",
            "--confirm",
            "4C530001270509112345",
        ],
        ["backup", "--drive", "E:", "--out", r"C:\backups\my stick.img"],
        ["wipe", "--drive", "E:", "--confirm", 'SER"WITH"QUOTES'],
        ["flash", "--image", "C:\\\u00fcn\u00efcode\\im\u00e4ge.iso"],
        ["flash", "--image", "O'Brien.iso"],
        ["flash", "--image", "", "--drive", "E:"],
    ],
)
def test_elevated_child_receives_the_same_argument_vector(
    monkeypatch, args
):
    """Round-trip through Start-Process quoting to the child's argv parser."""
    proc = _FakeElevationProc()
    captured: list[str] = []
    monkeypatch.setattr(cli, "ensure_elevated", _REAL_ENSURE_ELEVATED)
    monkeypatch.setattr(
        cli.ctypes.windll.shell32, "IsUserAnAdmin", lambda: False
    )
    monkeypatch.setattr(
        cli, "_run_elevated_relaunch", lambda ps: captured.append(ps) or proc
    )
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(
        cli,
        "_read_elevation_status",
        lambda path, identity=None: (True, 4321, 0),
    )
    monkeypatch.setattr(
        cli, "_wait_for_elevated_child", lambda *a: (0, 0)
    )

    argv = [sys.executable, *args]
    assert cli.ensure_elevated(argv) == cli.EXIT_OK
    cmdline = _argument_string_from_relay(captured[0])
    parsed = _parse_windows_command_line(cmdline)
    assert parsed[: len(args)] == args
    relay = parsed[len(args) :]
    assert len(relay) == 12
    assert relay[0] == cli._ELEVATION_STATUS_ARG
    assert relay[2] == cli._ELEVATION_STATUS_IDENTITY_ARG
    assert relay[4] == cli._ELEVATION_STDOUT_ARG
    assert relay[6] == cli._ELEVATION_STDOUT_IDENTITY_ARG
    assert relay[8] == cli._ELEVATION_STDERR_ARG
    assert relay[10] == cli._ELEVATION_STDERR_IDENTITY_ARG
    for path_arg, identity_arg in (
        (relay[1], relay[3]),
        (relay[5], relay[7]),
        (relay[9], relay[11]),
    ):
        assert os.path.isabs(path_arg)
        assert cli._parse_file_identity(identity_arg) is not None


def test_elevated_arguments_do_not_carry_powershell_quotes(
    monkeypatch,
):
    """The previous format passed literal single quotes to the child."""
    proc = _FakeElevationProc()
    captured: list[str] = []
    monkeypatch.setattr(cli, "ensure_elevated", _REAL_ENSURE_ELEVATED)
    monkeypatch.setattr(
        cli.ctypes.windll.shell32, "IsUserAnAdmin", lambda: False
    )
    monkeypatch.setattr(
        cli, "_run_elevated_relaunch", lambda ps: captured.append(ps) or proc
    )
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(
        cli,
        "_read_elevation_status",
        lambda path, identity=None: (True, 4321, 0),
    )
    monkeypatch.setattr(
        cli, "_wait_for_elevated_child", lambda *a: (0, 0)
    )
    cli.ensure_elevated([sys.executable, "flash", "--image", "x.iso"])
    parsed = _parse_windows_command_line(
        _argument_string_from_relay(captured[0])
    )
    assert parsed[:3] == ["flash", "--image", "x.iso"]
    assert all(not arg.startswith("'") for arg in parsed)


def test_elevation_status_protocol_round_trip(tmp_path):
    """The elevated child advertises its PID and final exit code."""
    status = tmp_path / "status.txt"
    identity = cli._create_elevation_file(str(status))

    claimed = cli._elevation_status_begin(str(status), identity)
    assert claimed == str(status)
    cli._elevation_status_end(claimed, cli.EXIT_USAGE, identity)

    started, pid, rc = cli._read_elevation_status(str(status), identity)
    assert started
    assert pid == os.getpid()
    assert rc == cli.EXIT_USAGE


def test_elevation_files_reject_a_swapped_identity(tmp_path):
    """SEC-001: a file swapped after creation must never be written to."""
    target = tmp_path / "stdout.txt"
    identity = cli._create_elevation_file(str(target))
    target.write_text("redirection target", encoding="utf-8")
    victim = tmp_path / "victim.txt"
    victim.write_text("precious data", encoding="utf-8")
    victim_identity = cli._file_identity(os.lstat(victim))

    # Swapping the path for another file with a different identity is refused.
    target.unlink()
    victim.rename(target)
    assert (
        cli._open_verified_elevation_file(
            str(target), identity, truncate=True
        )
        is None
    )
    assert target.read_text(encoding="utf-8") == "precious data"
    assert victim_identity != identity
    assert cli._read_verified_elevation_text(str(target), identity) is None
    # The exact original identity still reads.
    assert (
        cli._read_verified_elevation_text(str(target), victim_identity)
        == "precious data"
    )

    # Missing identity tokens fail closed rather than writing unchecked.
    fresh = tmp_path / "fresh.txt"
    cli._create_elevation_file(str(fresh))
    assert cli._open_verified_elevation_file(str(fresh), None) is None


def test_elevation_redirect_refuses_a_swapped_file(tmp_path):
    """SEC-001: stdout redirection must not truncate a swapped victim file."""
    out = tmp_path / "stdout.txt"
    identity = cli._create_elevation_file(str(out))
    victim = tmp_path / "victim.txt"
    victim.write_text("precious data", encoding="utf-8")
    out.unlink()
    victim.rename(out)

    ok = cli._redirect_elevated_output(str(out), None, identity, None)

    assert ok is False
    assert out.read_text(encoding="utf-8") == "precious data"


def test_elevation_status_refuses_a_swapped_file(tmp_path):
    """SEC-001: a swapped status path is not truncated or trusted."""
    status = tmp_path / "status.txt"
    identity = cli._create_elevation_file(str(status))
    victim = tmp_path / "victim.txt"
    victim.write_text("started 999\nexited 0\n", encoding="utf-8")
    status.unlink()
    victim.rename(status)

    assert cli._elevation_status_begin(str(status), identity) is None
    assert (
        cli._read_elevation_status(str(status), identity)
        == (False, None, None)
    )
    assert status.read_text(encoding="utf-8") == "started 999\nexited 0\n"
    cli._elevation_status_end(str(status), cli.EXIT_FAIL, identity)
    assert status.read_text(encoding="utf-8") == "started 999\nexited 0\n"


def test_elevation_redirect_rejects_a_junction_parent(tmp_path):
    """SEC-001: a junction swapped in for the temp directory is refused."""
    if os.name != "nt":
        pytest.skip("junctions are Windows-only")
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    victim = real_dir / "stdout.txt"
    victim.write_text("precious data", encoding="utf-8")
    created = tmp_path / "flint-elev-test"
    created.mkdir()
    identity = cli._create_elevation_file(str(created / "stdout.txt"))
    (created / "stdout.txt").unlink()
    created.rmdir()
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(created), str(real_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.skip(f"could not create a junction: {result.stderr}")

    assert cli._is_link_or_reparse(os.lstat(created))
    assert (
        cli._open_verified_elevation_file(
            str(created / "stdout.txt"), identity, truncate=True
        )
        is None
    )
    assert victim.read_text(encoding="utf-8") == "precious data"


def test_main_fails_closed_on_a_bad_relay_identity(monkeypatch, tmp_path):
    """SEC-001: an invalid identity stops the child before dispatch."""
    status = tmp_path / "status.txt"
    cli._create_elevation_file(str(status))
    wrong = tmp_path / "other.txt"
    wrong_identity = cli._create_elevation_file(str(wrong))
    called: list[list[str]] = []
    monkeypatch.setattr(
        cli, "_main", lambda argv: called.append(argv) or cli.EXIT_OK
    )

    rc = cli.main(
        [
            "--version",
            cli._ELEVATION_STATUS_ARG,
            str(status),
            cli._ELEVATION_STATUS_IDENTITY_ARG,
            cli._format_file_identity(wrong_identity),
        ]
    )

    assert rc == cli.EXIT_FAIL
    assert called == []
    assert status.read_text(encoding="utf-8") == ""


def test_ensure_elevated_creates_files_with_matching_identities(
    monkeypatch, tmp_path
):
    """SEC-001: the parent's identity tokens describe the files it created."""
    proc = _FakeElevationProc()
    captured: list[str] = []
    created_paths: list[str] = []
    monkeypatch.setattr(cli, "ensure_elevated", _REAL_ENSURE_ELEVATED)
    monkeypatch.setattr(
        cli.ctypes.windll.shell32, "IsUserAnAdmin", lambda: False
    )
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)

    def _capture(ps: str) -> _FakeElevationProc:
        captured.append(ps)
        parsed = _parse_windows_command_line(_argument_string_from_relay(ps))
        relay = parsed[1:]
        for index in range(0, len(relay), 4):
            path_arg = relay[index + 1]
            identity = cli._parse_file_identity(relay[index + 3])
            assert identity is not None
            st = os.lstat(path_arg)
            assert not cli._is_link_or_reparse(st)
            assert cli._file_identity(st) == identity
            created_paths.append(path_arg)
        return proc

    monkeypatch.setattr(cli, "_run_elevated_relaunch", _capture)
    monkeypatch.setattr(
        cli,
        "_read_elevation_status",
        lambda path, identity=None: (True, 4321, 0),
    )
    monkeypatch.setattr(
        cli, "_wait_for_elevated_child", lambda *a: (0, 0)
    )

    assert cli.ensure_elevated([sys.executable, "list"]) == cli.EXIT_OK
    assert len(created_paths) == 3
    assert all(not os.path.exists(path) for path in created_paths)
    assert not os.path.exists(os.path.dirname(created_paths[0]))


def test_elevation_relay_avoids_incompatible_start_process_redirects(
    monkeypatch,
):
    """Start-Process -Verb RunAs rejects -RedirectStandard* on PS 5.1."""
    proc = _FakeElevationProc()
    captured: list[str] = []
    monkeypatch.setattr(cli, "ensure_elevated", _REAL_ENSURE_ELEVATED)
    monkeypatch.setattr(
        cli.ctypes.windll.shell32, "IsUserAnAdmin", lambda: False
    )
    monkeypatch.setattr(
        cli, "_run_elevated_relaunch", lambda ps: captured.append(ps) or proc
    )
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(
        cli,
        "_read_elevation_status",
        lambda path, identity=None: (True, 4321, 0),
    )
    monkeypatch.setattr(
        cli, "_wait_for_elevated_child", lambda *a: (0, 0)
    )

    assert cli.ensure_elevated([sys.executable, "flash"]) == cli.EXIT_OK
    ps = captured[0]
    assert "-RedirectStandardOutput" not in ps
    assert "-RedirectStandardError" not in ps
    parsed = _parse_windows_command_line(_argument_string_from_relay(ps))
    assert parsed[:1] == ["flash"]
    relay = parsed[1:]
    assert len(relay) == 12
    assert relay[0::4] == [
        cli._ELEVATION_STATUS_ARG,
        cli._ELEVATION_STDOUT_ARG,
        cli._ELEVATION_STDERR_ARG,
    ]
    assert relay[2::4] == [
        cli._ELEVATION_STATUS_IDENTITY_ARG,
        cli._ELEVATION_STDOUT_IDENTITY_ARG,
        cli._ELEVATION_STDERR_IDENTITY_ARG,
    ]
    assert all(os.path.isabs(path) for path in relay[1::4])


def test_elevated_child_redirects_its_own_output(tmp_path):
    """The child writes both streams to the paths the parent handed down."""
    out = tmp_path / "stdout.txt"
    err = tmp_path / "stderr.txt"
    status = tmp_path / "status.txt"
    out_identity = cli._create_elevation_file(str(out))
    err_identity = cli._create_elevation_file(str(err))
    status_identity = cli._create_elevation_file(str(status))
    code = (
        "import sys\n"
        "from core import cli\n"
        "sys.exit(cli.main(sys.argv[1:]))\n"
    )

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            code,
            "--version",
            cli._ELEVATION_STATUS_ARG,
            str(status),
            cli._ELEVATION_STATUS_IDENTITY_ARG,
            cli._format_file_identity(status_identity),
            cli._ELEVATION_STDOUT_ARG,
            str(out),
            cli._ELEVATION_STDOUT_IDENTITY_ARG,
            cli._format_file_identity(out_identity),
            cli._ELEVATION_STDERR_ARG,
            str(err),
            cli._ELEVATION_STDERR_IDENTITY_ARG,
            cli._format_file_identity(err_identity),
        ],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert result.stderr == ""
    text = out.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "Flint" in text
    assert "RESULT ok" in text
    started, pid, rc = cli._read_elevation_status(
        str(status), status_identity
    )
    assert started
    assert pid != os.getpid()
    assert rc == cli.EXIT_OK


def test_frozen_windowed_child_attaches_to_the_redirected_file(tmp_path):
    """A windowed child has sys.stdout=None; the wrapper must use the file.

    This is the path PyInstaller's ``console=False`` build takes: the
    descriptor is redirected by the child itself, but no text stream exists
    until :func:`_attach_text_stream` wraps it.
    """
    target = tmp_path / "stdout.txt"
    code = (
        "import os, sys\n"
        "from core import cli\n"
        "fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)\n"
        "os.dup2(fd, 1)\n"
        "os.close(fd)\n"
        "sys.stdout = None\n"
        "cli._attach_text_stream(1)\n"
        "assert sys.stdout is not None\n"
        "print('windowed child line')\n"
        "sys.stdout.flush()\n"
    )

    result = subprocess.run(
        [sys.executable, "-c", code, str(target)],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    text = target.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert text == "windowed child line\n"


def test_main_reports_status_to_the_waiting_parent(tmp_path):
    status = tmp_path / "status.txt"
    identity = cli._create_elevation_file(str(status))

    assert (
        cli.main(
            [
                "--version",
                cli._ELEVATION_STATUS_ARG,
                str(status),
                cli._ELEVATION_STATUS_IDENTITY_ARG,
                cli._format_file_identity(identity),
            ]
        )
        == cli.EXIT_OK
    )

    started, pid, rc = cli._read_elevation_status(str(status), identity)
    assert started
    assert pid == os.getpid()
    assert rc == cli.EXIT_OK


def test_relay_flags_are_not_visible_to_dispatch(monkeypatch, tmp_path):
    """The internal path flags must never reach command parsing."""
    seen: list[list[str]] = []
    monkeypatch.setattr(
        cli, "_main", lambda argv: seen.append(argv) or cli.EXIT_OK
    )
    status = tmp_path / "status.txt"
    identity = cli._create_elevation_file(str(status))

    rc = cli.main(
        [
            "flash",
            "--image",
            "x.iso",
            cli._ELEVATION_STATUS_ARG,
            str(status),
            cli._ELEVATION_STATUS_IDENTITY_ARG,
            cli._format_file_identity(identity),
        ]
    )

    assert rc == cli.EXIT_OK
    assert seen == [["flash", "--image", "x.iso"]]
    assert cli._read_elevation_status(str(status), identity)[0]


def test_flash_resume_documents_job_manifest(capsys):
    """D01: help names the manifest that actually exists."""
    assert cli.main(["flash", "--help"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert ".flint_job.json" in out
    assert ".flint_state" not in out


def test_flash_help_documents_write_mode_values(capsys):
    assert cli.main(["flash", "--help"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "auto|dd|filecopy" in out
    assert "--write-mode raw|file-copy" not in out


def test_resolve_write_mode_accepts_documented_aliases(tmp_path):
    """D02: the spellings the help used to advertise now resolve."""
    from core.diskpart import resolve_write_mode

    plain = tmp_path / "plain.iso"
    plain.write_bytes(b"data")

    assert resolve_write_mode("raw", str(plain)) == "dd"
    assert resolve_write_mode("file-copy", str(plain)) == "filecopy"
    assert resolve_write_mode("filecopy", str(plain)) == "filecopy"
    assert resolve_write_mode("auto", str(plain)) == "dd"


def test_deploy_run_elevates_while_status_does_not(
    tmp_path, monkeypatch, capsys
):
    """B05/D09: --run writes, so it leaves the privilege-free bucket."""
    monkeypatch.setattr("core.paths.APP_DIR", tmp_path / "app")
    recorded: list[str] = []
    monkeypatch.setattr(
        cli, "ensure_elevated", lambda argv: recorded.append("elevated") or None
    )

    assert cli.main(["deploy", "--status"]) == cli.EXIT_OK
    assert recorded == []

    # A well-formed id that does not exist still reaches the job lookup.
    assert cli.main(["deploy", "--run", "--job", "0" * 32]) == cli.EXIT_USAGE
    assert recorded == ["elevated"]
    assert "deployment job not found" in capsys.readouterr().out


def test_deploy_run_rejects_a_malformed_job_id(capsys):
    assert cli.main(["deploy", "--run", "--job", "nope"]) == cli.EXIT_USAGE
    assert "invalid --job id" in capsys.readouterr().out


def test_deploy_help_documents_elevation_split(capsys):
    assert cli.main(["deploy", "--help"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "no privileges" in out
    assert "elevates" in out


def test_completion_scripts_cover_every_option():
    """D10: the generated lists come from the parser's own option sets."""
    powershell = cli._POWERSHELL_COMPLETION
    bash = cli._BASH_COMPLETION
    zsh = cli._ZSH_COMPLETION
    assert cli._ALL_OPTIONS
    bash_options_line = next(
        line for line in bash.splitlines()
        if line.strip().startswith("options=")
    )
    bash_options = set(
        bash_options_line.split("=", 1)[1].strip().strip("'").split()
    )
    for option in cli._ALL_OPTIONS:
        assert f"'{option}'" in powershell, option
        assert option in bash_options, option
        assert f"'{option}[" in zsh, option

def test_dead_cli_api_removed():
    """C03: TOP_LEVEL_COMMANDS and _run_worker's label are gone."""
    import inspect

    assert not hasattr(cli, "TOP_LEVEL_COMMANDS")
    assert "label" not in inspect.signature(cli._run_worker).parameters


def test_run_worker_ctrl_c_cancels_worker(monkeypatch, capsys):
    """B09: Ctrl+C cancels the worker and waits for its finished signal."""
    from PyQt6.QtCore import QObject, pyqtSignal

    class _CancellableWorker(QObject):
        progress = pyqtSignal(float)
        done = pyqtSignal(bool, str)

        def __init__(self) -> None:
            super().__init__()
            self.cancel_calls = 0

        def start(self) -> None:  # no thread: the loop is faked below
            pass

        def cancel(self) -> None:
            self.cancel_calls += 1
            self.done.emit(False, "cancelled")

    class _InterruptingLoop:
        def exec(self) -> None:
            raise KeyboardInterrupt()

        def quit(self) -> None:
            pass

    monkeypatch.setattr(cli, "QEventLoop", _InterruptingLoop)
    # _run_worker's _ensure_app() pins a process-wide QCoreApplication;
    # restore _APP to None on teardown or every later MainWindow test
    # aborts Qt (0xC0000409) when it creates a QApplication.
    monkeypatch.setattr(cli, "_APP", None, raising=False)
    worker = _CancellableWorker()

    ok, message = cli._run_worker(worker)

    assert ok is False
    assert message == "cancelled"
    assert worker.cancel_calls == 1
    assert "interrupted - cancelling" in capsys.readouterr().err


def test_result_line_survives_ascii_codepage_pipe(monkeypatch):
    """B17: the Unicode RESULT icon must not crash an ANSI-codepage pipe."""
    import io as io_mod

    buf = io_mod.BytesIO()
    ascii_stream = io_mod.TextIOWrapper(buf, encoding="ascii", newline="")
    monkeypatch.setattr(cli.sys, "stdout", ascii_stream)
    monkeypatch.setattr(cli, "_JSON", False)
    monkeypatch.setattr(cli, "_QUIET", False)

    rc = cli._result("ok", "Flint v0.0.0-test", cli.EXIT_OK)

    ascii_stream.flush()
    assert rc == cli.EXIT_OK
    assert b"RESULT ok" in buf.getvalue()


def test_main_cli_honors_log_level_setting(monkeypatch):
    """C02: cli.main passes the settings log_level to setup_cli_logging."""
    from core import log as log_mod
    from core import settings as settings_mod

    seen: dict[str, str] = {}

    def fake_setup(name: str = "flint", level: str = "WARNING"):
        seen["level"] = level
        return log_mod.logging.getLogger(name)

    monkeypatch.setattr(log_mod, "setup_cli_logging", fake_setup)
    monkeypatch.setattr(
        settings_mod,
        "get",
        lambda key, default=None: "DEBUG" if key == "log_level" else default,
    )

    rc = cli.main(["--version"])

    assert rc == cli.EXIT_OK
    assert seen["level"] == "DEBUG"


def test_flash_records_history_for_skip_flashed(tmp_path, monkeypatch, capsys):
    """L07: CLI flashes land in audited history so --skip-flashed can
    match them next run — including a serial-less stick via its path."""
    from core import fleet, history

    image = tmp_path / "ubuntu.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(history, "HISTORY_PATH", tmp_path / "h.json")
    drive = _fake_drives()[0]
    monkeypatch.setattr(cli, "_detect_drives", lambda *a, **k: [drive])
    monkeypatch.setattr(cli, "_run_worker", lambda worker: (True, ""))

    rc = cli.main(
        ["flash", "--image", str(image), "--drive", "E", "--confirm", "ABC1234"]
    )

    assert rc == cli.EXIT_OK
    assert "RESULT ok" in capsys.readouterr().out
    entries = [
        entry
        for entry in history.load_history()
        if entry.get("operation") == "flash"
    ]
    assert entries and entries[-1]["success"] is True
    assert entries[-1]["physical_path"] == drive["physical_path"]
    # A serial-less stick with the same path is recognised; another is not.
    serial_less = {**drive, "serial": ""}
    assert fleet.was_recently_flashed(serial_less, str(image)) is True
    other = {**serial_less, "physical_path": r"\\.\PHYSICALDRIVE9"}
    assert fleet.was_recently_flashed(other, str(image)) is False


def test_scan_rejects_bad_retries_before_enumerating_drives(monkeypatch):
    """An invalid --retries is a usage error, not a silent fallback to 3."""
    enumerated: list[int] = []
    monkeypatch.setattr(
        cli, "_detect_drives", lambda *a, **k: enumerated.append(1) or []
    )

    for value in ("abc", "0", "11", "-3"):
        rc = cli._cmd_scan({"drive": "E:", "retries": value})
        assert rc == cli.EXIT_USAGE
    assert enumerated == []


def test_copy_to_clipboard_caps_a_wedged_child(monkeypatch):
    """The clipboard hop must never be able to hang `flint report`."""
    seen: dict[str, object] = {}

    def hang(*args, **kwargs):
        seen.update(kwargs)
        raise cli.subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(cli.subprocess, "run", hang)
    cli._copy_to_clipboard("report text")

    assert seen["timeout"] == 15


# --- v2.1.3 audit regressions (A-03/A-04/A-05/A-07/A-11/A-12) ---------------


def test_resolve_drive_matches_physical_path_case_insensitively():
    """A-12: a device path copied from a log in any case still resolves."""
    drives = _fake_drives()
    assert (
        cli._resolve_drive(r"\\.\physicaldrive3", drives) is drives[0]
    )


def test_is_system_disk_compares_paths_case_insensitively():
    """A-12: the system-disk refusal is not defeated by path casing."""
    drive = _fake_drives()[0]
    assert cli._is_system_disk(drive, {r"\\.\physicaldrive3"}) is True


def test_queue_refuses_system_disk(tmp_path, monkeypatch, capsys):
    """A-03: --yes must not bypass the OS-disk refusal in queue mode."""
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    queue_file = tmp_path / "queue.txt"
    queue_file.write_text(f"{image}\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    from core import drives

    monkeypatch.setattr(
        drives,
        "DriveDetector",
        lambda: _FakeDetector({r"\\.\PHYSICALDRIVE3"}),
    )
    ran: list[object] = []
    monkeypatch.setattr(
        cli, "_run_worker", lambda worker: ran.append(worker) or (True, "")
    )

    rc = cli._cmd_queue(
        {
            "file": str(queue_file),
            "drive": "E",
            "confirm": "ABC1234",
            "yes": True,
        }
    )

    assert rc == cli.EXIT_USAGE
    assert "system disk" in capsys.readouterr().out
    assert ran == []


def test_flash_all_filters_the_system_disk(tmp_path, monkeypatch, capsys):
    """A-03: a misclassified OS disk is filtered out of every fleet tick."""
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    from core import drives

    monkeypatch.setattr(
        drives,
        "DriveDetector",
        lambda: _FakeDetector({r"\\.\PHYSICALDRIVE3"}),
    )
    ran: list[object] = []
    monkeypatch.setattr(
        cli, "_run_worker", lambda worker: ran.append(worker) or (True, "")
    )
    # One tick only: the loop ends before the second iteration.
    clock = {"calls": 0}

    def _monotonic() -> float:
        clock["calls"] += 1
        return 0.0 if clock["calls"] < 6 else 100.0

    monkeypatch.setattr(cli.time, "monotonic", _monotonic)
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)

    rc = cli._cmd_flash_all(
        {
            "images": [str(image)],
            "confirm": "ARM",
            "timeout": "5",
        }
    )

    assert rc == cli.EXIT_OK
    assert "fleet complete: 0 drive(s) flashed" in capsys.readouterr().out
    assert ran == []


def test_flash_all_fails_closed_when_system_disk_is_unknown(
    tmp_path, monkeypatch, capsys
):
    """A-03: unidentified system disk means refuse, never flash on a guess."""
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    from core import drives

    monkeypatch.setattr(
        drives, "DriveDetector", lambda: _FakeDetector(None)  # type: ignore[arg-type]
    )
    ran: list[object] = []
    monkeypatch.setattr(
        cli, "_run_worker", lambda worker: ran.append(worker) or (True, "")
    )

    rc = cli._cmd_flash_all(
        {
            "images": [str(image)],
            "confirm": "ARM",
            "timeout": "5",
        }
    )

    assert rc == cli.EXIT_FAIL
    assert "system disk could not be identified" in capsys.readouterr().out
    assert ran == []


def test_queue_refuses_payload_larger_than_drive(
    tmp_path, monkeypatch, capsys
):
    """A-04: queue checks the extracted payload against exact capacity."""
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    queue_file = tmp_path / "queue.txt"
    queue_file.write_text(f"{image}\n", encoding="utf-8")
    tiny = dict(_fake_drives()[0], size_bytes=2)
    monkeypatch.setattr(cli, "_detect_drives", lambda *_: [tiny])
    ran: list[object] = []
    monkeypatch.setattr(
        cli, "_run_worker", lambda worker: ran.append(worker) or (True, "")
    )

    rc = cli._cmd_queue(
        {
            "file": str(queue_file),
            "drive": "E",
            "confirm": "ABC1234",
        }
    )

    assert rc == cli.EXIT_USAGE
    assert "larger than target ABC1234" in capsys.readouterr().out
    assert ran == []


def test_queue_refuses_compressed_payload_larger_than_drive(
    tmp_path, monkeypatch, capsys
):
    """A-04: a small archive must not hide an oversized payload."""
    import gzip

    archive = tmp_path / "big.img.gz"
    archive.write_bytes(gzip.compress(b"\x00" * 4096))
    queue_file = tmp_path / "queue.txt"
    queue_file.write_text(f"{archive}\n", encoding="utf-8")
    tiny = dict(_fake_drives()[0], size_bytes=1024)
    monkeypatch.setattr(cli, "_detect_drives", lambda *_: [tiny])
    ran: list[object] = []
    monkeypatch.setattr(
        cli, "_run_worker", lambda worker: ran.append(worker) or (True, "")
    )

    rc = cli._cmd_queue(
        {
            "file": str(queue_file),
            "drive": "E",
            "confirm": "ABC1234",
        }
    )

    assert rc == cli.EXIT_USAGE
    assert "larger than target ABC1234" in capsys.readouterr().out
    assert ran == []


def test_deploy_refuses_payload_larger_than_drive(
    tmp_path, monkeypatch, capsys
):
    """A-04: manifest creation happens only after a payload fit check."""
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    tiny = dict(_fake_drives()[0], size_bytes=2)
    monkeypatch.setattr(cli, "_detect_drives", lambda *_: [tiny])
    monkeypatch.setattr("core.paths.APP_DIR", tmp_path / "app")
    from core import drives

    monkeypatch.setattr(
        drives, "DriveDetector", lambda: _FakeDetector(set())
    )

    rc = cli._cmd_deploy(
        {
            "images": [str(image)],
            "drives": ["E"],
            "confirm": "ARM",
        }
    )

    assert rc == cli.EXIT_USAGE
    assert "larger than target ABC1234" in capsys.readouterr().out
    assert not list((tmp_path / "app" / "jobs").glob("*.json"))


def test_flash_resume_compressed_manifest_tracks_the_archive(
    tmp_path, monkeypatch
):
    """A-05: a compressed resume validates the stable archive, not the
    disposable extracted payload."""
    import gzip
    import hashlib

    archive = tmp_path / "os.img.gz"
    archive.write_bytes(gzip.compress(b"payload" * 512))
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    seen: dict[str, object] = {}

    def _capture(worker):
        seen["origin_path"] = worker.origin_path
        seen["origin_size"] = worker.origin_size
        seen["origin_sha256"] = worker.origin_sha256
        seen["manifest_path"] = worker.manifest_path
        seen["payload_path"] = worker.iso_path
        return True, ""

    monkeypatch.setattr(cli, "_run_worker", _capture)

    rc = cli._cmd_flash(
        {
            "image": str(archive),
            "drive": "E",
            "confirm": "ABC1234",
            "resume": True,
        }
    )

    assert rc == cli.EXIT_OK
    assert seen["origin_path"] == str(archive)
    assert seen["origin_size"] == archive.stat().st_size
    assert seen["origin_sha256"] == hashlib.sha256(
        archive.read_bytes()
    ).hexdigest()
    assert seen["manifest_path"] == str(archive) + ".flint_job.json"
    assert seen["payload_path"] != str(archive)


def test_deploy_run_backfills_origin_from_old_manifest(
    tmp_path, monkeypatch, capsys
):
    """A-05: an old manifest with only archive identity still resumes."""
    import gzip
    import hashlib

    from core.jobs import JobManifest, save_manifest, source_sha256

    archive = tmp_path / "os.img.gz"
    archive.write_bytes(gzip.compress(b"payload" * 512))
    app = tmp_path / "app"
    jobs_dir = app / "jobs"
    jobs_dir.mkdir(parents=True)
    manifest = JobManifest(
        source_path=str(archive),
        source_size=archive.stat().st_size,
        source_sha256=source_sha256(archive),
        target_fingerprint="ABC1234",
        target_size=16_000_000_000,
        options={
            "chunk_size": 8 * 1024 * 1024,
            "verify_after_write": False,
            "verify_sha256": True,
            "bad_block_scan": False,
        },
        state="resumable",
    )
    path = jobs_dir / f"{manifest.job_id}.json"
    save_manifest(path, manifest)
    monkeypatch.setattr("core.paths.APP_DIR", app)
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    from core import drives

    monkeypatch.setattr(
        drives, "DriveDetector", lambda: _FakeDetector(set())
    )
    monkeypatch.setattr(cli, "_fat32_preflight", lambda *a, **k: None)
    seen: dict[str, object] = {}

    def _capture(worker):
        seen["origin_path"] = worker.origin_path
        seen["origin_size"] = worker.origin_size
        seen["origin_sha256"] = worker.origin_sha256
        return True, ""

    monkeypatch.setattr(cli, "_run_worker", _capture)

    rc = cli._cmd_deploy({"run": True, "job": manifest.job_id})

    assert rc == cli.EXIT_OK
    assert seen["origin_path"] == str(archive)
    assert seen["origin_size"] == archive.stat().st_size
    assert seen["origin_sha256"] == hashlib.sha256(
        archive.read_bytes()
    ).hexdigest()
    assert "job is already" not in capsys.readouterr().out


def test_deploy_run_refuses_old_manifest_payload_too_large(
    tmp_path, monkeypatch, capsys
):
    """A-05: an old compressed manifest is checked by payload size."""
    import gzip

    from core.jobs import JobManifest, save_manifest, source_sha256

    archive = tmp_path / "os.img.gz"
    archive.write_bytes(gzip.compress(b"\x00" * 4096))
    app = tmp_path / "app"
    jobs_dir = app / "jobs"
    jobs_dir.mkdir(parents=True)
    manifest = JobManifest(
        source_path=str(archive),
        source_size=archive.stat().st_size,
        source_sha256=source_sha256(archive),
        target_fingerprint="ABC1234",
        target_size=1024,
        options={"chunk_size": 8 * 1024 * 1024},
        state="resumable",
    )
    save_manifest(jobs_dir / f"{manifest.job_id}.json", manifest)
    monkeypatch.setattr("core.paths.APP_DIR", app)
    tiny = dict(_fake_drives()[0], size_bytes=1024)
    monkeypatch.setattr(cli, "_detect_drives", lambda *_: [tiny])
    from core import drives

    monkeypatch.setattr(
        drives, "DriveDetector", lambda: _FakeDetector(set())
    )
    ran: list[object] = []
    monkeypatch.setattr(
        cli, "_run_worker", lambda worker: ran.append(worker) or (True, "")
    )

    rc = cli._cmd_deploy({"run": True, "job": manifest.job_id})

    assert rc == cli.EXIT_USAGE
    assert "larger than target ABC1234" in capsys.readouterr().out
    assert ran == []


def test_fat32_preflight_fails_closed_for_uninspectable_image(tmp_path):
    """A-07: a pure-UDF/unknown image cannot be proven safe for FAT32."""
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")

    problem = cli._fat32_preflight(str(image), "fat32", "filecopy")

    assert problem is not None
    assert "cannot be proven safe" in problem


def test_fat32_preflight_skips_non_fat32_and_raw_writes(tmp_path):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")

    assert cli._fat32_preflight(str(image), "ntfs", "filecopy") is None
    assert cli._fat32_preflight(str(image), "exfat", "filecopy") is None
    assert cli._fat32_preflight(str(image), "fat32", "dd") is None


def test_fat32_preflight_rejects_a_file_over_4gib(tmp_path, monkeypatch):
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(
        "core.iso.largest_iso_file_size", lambda path: 0x1_0000_0000
    )

    problem = cli._fat32_preflight(str(image), "fat32", "filecopy")

    assert problem is not None
    assert "over 4 GiB" in problem


def test_flash_fat32_uninspectable_image_fails_closed(
    tmp_path, monkeypatch, capsys
):
    """A-07: no partition/format work happens when FAT32 safety is unknown."""
    image = tmp_path / "a.iso"
    image.write_bytes(b"data")
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    ran: list[object] = []
    monkeypatch.setattr(
        cli, "_run_worker", lambda worker: ran.append(worker) or (True, "")
    )

    rc = cli._cmd_flash(
        {
            "image": str(image),
            "drive": "E",
            "confirm": "ABC1234",
            "write-mode": "filecopy",
        }
    )

    assert rc == cli.EXIT_USAGE
    assert "cannot be proven safe" in capsys.readouterr().out
    assert ran == []


def test_wipe_invalid_method_does_not_prompt(tmp_path, monkeypatch, capsys):
    """A-11: an impossible --method is rejected before the typed confirm."""
    monkeypatch.setattr(cli, "_detect_drives", _fake_drives)
    from core import drives

    monkeypatch.setattr(
        drives, "DriveDetector", lambda: _FakeDetector(set())
    )
    prompts: list[object] = []
    monkeypatch.setattr(
        cli,
        "_confirm_drive",
        lambda *a, **k: prompts.append(1) or "should not prompt",
    )

    rc = cli._cmd_wipe(
        {"drive": "E", "confirm": "ABC1234", "method": "bogus"}
    )

    assert rc == cli.EXIT_USAGE
    assert prompts == []
    assert "--method must be one of" in capsys.readouterr().out
