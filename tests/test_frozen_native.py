"""A-01: frozen builds must actually contain the native writer."""

from pathlib import Path

from tools import verify_frozen_native as verify


def _build_fake_core(tmp_path: Path) -> Path:
    core = tmp_path / "core"
    core.mkdir()
    (core / "_native_writer.cp311-win_amd64.pyd").write_bytes(b"not a real pyd")
    return core


def test_toc_regex_finds_abi_tagged_extension():
    toc = (
        "('core._native_writer', "
        "'C:\\\\build\\\\core\\\\_native_writer.cp311-win_amd64.pyd', "
        "'EXTENSION')"
    )
    assert verify.native_writer_in_toc(toc)
    assert verify.native_writer_in_toc(
        "('/x/_native_writer.cpython-311-x86_64-linux-gnu.so', ...)"
    )


def test_toc_regex_ignores_unrelated_modules():
    toc = "('core.writer', 'C:\\\\Flint\\\\core\\\\writer.py', 'PYMODULE')"
    assert not verify.native_writer_in_toc(toc)


def test_main_skips_when_extension_was_not_built(tmp_path):
    toc = tmp_path / "Analysis-00.toc"
    toc.write_text("[]", encoding="utf-8")

    assert verify.main(["--core", str(tmp_path / "missing"), str(toc)]) == 0


def test_main_fails_when_built_extension_is_absent(tmp_path, capsys):
    core = _build_fake_core(tmp_path)
    toc = tmp_path / "Analysis-00.toc"
    toc.write_text("[]", encoding="utf-8")

    assert verify.main(["--core", str(core), str(toc)]) == 1
    assert "missing" in capsys.readouterr().err


def test_main_passes_when_built_extension_is_packaged(tmp_path, capsys):
    core = _build_fake_core(tmp_path)
    toc = tmp_path / "Analysis-00.toc"
    toc.write_text(
        "('core._native_writer', "
        "'C:\\\\build\\\\_native_writer.cp311-win_amd64.pyd', 'EXTENSION')",
        encoding="utf-8",
    )

    assert verify.main(["--core", str(core), str(toc)]) == 0
    assert "native writer present" in capsys.readouterr().out
