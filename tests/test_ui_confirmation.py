"""Typed confirmation for destructive GUI operations.

Flashing is confirmed once with the full target identity. Wipe and clone
keep the stronger typed-serial challenge. The expected serial is never
rendered in that prompt: the user has to read it from the drive card,
the picker or the preceding confirmation and type the whole value back.
"""

import inspect

import pytest

from ui.window import MainWindow

SERIAL = "4C530001270509112345"
DRIVE = {
    "model": "SanDisk Ultra",
    "name": "USB Drive E:",
    "serial": SERIAL,
    "size_gb": 32,
    "letters": ["E"],
    "physical_path": r"\\.\PHYSICALDRIVE3",
}


def _answer(monkeypatch, text: str, ok: bool = True) -> dict:
    captured: dict = {}

    def fake_input_text(parent, *, title, message, placeholder=""):
        captured.update(
            title=title, message=message, placeholder=placeholder
        )
        return text, ok

    monkeypatch.setattr("ui.window.dialogs.input_text", fake_input_text)
    return captured


def _confirm(drive=DRIVE, iso_path=None) -> bool:
    # The method only uses dialogs.input_text and static helpers, so a plain
    # object is a faithful stand-in and avoids constructing the whole window.
    return MainWindow._require_typed_confirmation(object(), drive, iso_path)


class _ConfirmTextStub:
    """The two helpers `_confirm_text` needs, without a full window."""

    def _drive_content_summary(self, drive):
        return None


def test_confirmation_text_shows_the_full_serial():
    text = MainWindow._confirm_text(_ConfirmTextStub(), DRIVE, None)
    assert SERIAL in text


def test_correct_full_serial_is_accepted(monkeypatch):
    _answer(monkeypatch, SERIAL)
    assert _confirm() is True


def test_full_serial_match_is_case_insensitive(monkeypatch):
    _answer(monkeypatch, SERIAL.lower())
    assert _confirm() is True


def test_incorrect_serial_is_rejected(monkeypatch):
    _answer(monkeypatch, "DEADBEEFDEADBEEFDEAD")
    assert _confirm() is False


def test_partial_serial_is_rejected(monkeypatch):
    _answer(monkeypatch, SERIAL[-4:])
    assert _confirm() is False


def test_blank_serial_is_rejected(monkeypatch):
    _answer(monkeypatch, "   ")
    assert _confirm() is False


def test_cancelled_prompt_prevents_operation(monkeypatch):
    _answer(monkeypatch, SERIAL, ok=False)
    assert _confirm() is False


def test_expected_serial_never_appears_in_the_prompt(monkeypatch):
    captured = _answer(monkeypatch, SERIAL)
    assert _confirm(iso_path=r"C:\images\ubuntu.iso") is True
    assert SERIAL not in captured["message"]
    assert SERIAL not in captured["placeholder"]
    assert SERIAL[-4:] not in captured["message"]


def test_prompt_identifies_the_selected_drive(monkeypatch):
    captured = _answer(monkeypatch, SERIAL)
    _confirm()
    message = captured["message"]
    assert "SanDisk Ultra" in message
    assert "E:" in message
    assert r"\\.\PHYSICALDRIVE3" in message


def test_no_drive_is_rejected(monkeypatch):
    called: list[bool] = []

    def fake_input_text(*args, **kwargs):
        called.append(True)
        return SERIAL, True

    monkeypatch.setattr("ui.window.dialogs.input_text", fake_input_text)
    assert MainWindow._require_typed_confirmation(object(), None) is False
    assert called == []


def test_serial_less_drive_requires_the_model_name(monkeypatch):
    drive = {**DRIVE, "serial": ""}
    _answer(monkeypatch, "SanDisk Ultra")
    assert _confirm(drive) is True
    _answer(monkeypatch, "some other drive")
    assert _confirm(drive) is False


@pytest.mark.parametrize(
    "handler",
    [
        "_on_wipe_clicked",
        "_on_clone_clicked",
    ],
)
def test_wipe_and_clone_use_the_typed_confirmation(handler):
    source = inspect.getsource(getattr(MainWindow, handler))
    assert "_require_typed_confirmation(" in source


@pytest.mark.parametrize(
    "handler",
    [
        "_on_flash_clicked",
        "_on_flash_queue_clicked",
    ],
)
def test_flash_handlers_use_one_confirmation_not_a_typed_prompt(handler):
    source = inspect.getsource(getattr(MainWindow, handler))
    assert "dialogs.confirm(" in source
    assert "_recheck_drive(" in source
    assert "_require_typed_confirmation(" not in source
