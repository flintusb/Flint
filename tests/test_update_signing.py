"""Tests for the offline update-manifest signing tool.

No private key is stored in the repository. The signature fixture below was
produced once with an ephemeral TEST-ONLY key; only the public half (n, e)
and a precomputed signature are kept, so verification paths are covered
locally. The full sign -> verify flow with an ephemeral key runs in
``.github/workflows/test-signing.yml``.
"""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "update_signing.py"

# TEST-ONLY public key. It is never trusted by the application (its key id
# is not in core/update_keys.py) and its private half was discarded.
_TEST_N = (
    "0x8e41441e0acb89cb46a04d0491bbe9047af18c71ded0482006d34c8283f5ce0f"
    "4e96e854f1aea79fe2c41ae8cdaf48cdea307ed869d5f54c2a7a32318e9b13a929"
    "cfdaa0f9e16f370fbcd26f30334314ffa9b7814c84b880227e21a5cd092d229d"
    "2df01bdd08fd3faada790363e8f52b00086d52b6fc7d6ee814e5c1cbcb9a6b"
)
_TEST_E = "0x10001"
_ARTIFACT = b"not a real executable - signing pipeline fixture"
_MANIFEST = (
    b'{"alg":"rsa-sha256","asset":"flint.exe","key_id":"test-only",'
    b'"length":48,"sha256":'
    b'"cf5231ae4635e60a9468c029899067487454e867decdea0028fb481d8c2703df",'
    b'"tag":"v9.9.9"}'
)
_SIGNATURE = (
    "Upf87Z+nGM1FOTX+cccqawxtIDxFS8jJs8GDRv9DLEsrtB+wVjEyFyGDiW/+Jb3A13nLs"
    "D+ikNWs21kYtRRREJVZGTNTOPEccz3vvCwOrSmrht4MDKnYVcuJ8dlp9BnHhmOP7Z/EJuT"
    "HRgJwvU2ETB1JzhXVd+DKeAZBdPSz/v0="
)


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )


def _public_key_file(tmp_path) -> Path:
    path = tmp_path / "test-only-public.key"
    path.write_text(f"n={_TEST_N}\ne={_TEST_E}\n", encoding="utf-8")
    return path


def _signed_pair(tmp_path) -> tuple[Path, Path]:
    manifest = tmp_path / "flint-update.json"
    manifest.write_bytes(_MANIFEST)
    signature = tmp_path / "flint-update.json.sig"
    signature.write_text(_SIGNATURE + "\n", encoding="ascii")
    return manifest, signature


def _verify(tmp_path, *extra: str) -> subprocess.CompletedProcess:
    manifest, signature = _signed_pair(tmp_path)
    return _run(
        "verify",
        "--manifest",
        str(manifest),
        "--signature",
        str(signature),
        "--key-file",
        str(_public_key_file(tmp_path)),
        "--key-id",
        "test-only",
        "--current-version",
        "1.0.0",
        *extra,
    )


def test_build_manifest_matches_the_artifact(tmp_path):
    exe = tmp_path / "flint.exe"
    exe.write_bytes(_ARTIFACT)
    out = tmp_path / "manifest.json"
    result = _run(
        "build",
        "--exe",
        str(exe),
        "--tag",
        "v9.9.9",
        "--key-id",
        "test-only",
        "--out",
        str(out),
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(out.read_bytes())
    assert payload["alg"] == "rsa-sha256"
    assert payload["asset"] == "flint.exe"
    assert payload["key_id"] == "test-only"
    assert payload["length"] == len(_ARTIFACT)
    assert payload["sha256"] == hashlib.sha256(_ARTIFACT).hexdigest()
    assert payload["tag"] == "v9.9.9"
    assert out.read_bytes() == _MANIFEST


def test_signature_verifies(tmp_path):
    exe = tmp_path / "flint.exe"
    exe.write_bytes(_ARTIFACT)
    result = _verify(tmp_path, "--tag", "v9.9.9", "--exe", str(exe))
    assert result.returncode == 0, result.stderr
    assert "verified v9.9.9" in result.stdout


def test_verify_rejects_tampered_manifest(tmp_path):
    manifest, signature = _signed_pair(tmp_path)
    manifest.write_bytes(_MANIFEST.replace(b"v9.9.9", b"v9.9.8"))
    result = _run(
        "verify",
        "--manifest",
        str(manifest),
        "--signature",
        str(signature),
        "--key-file",
        str(_public_key_file(tmp_path)),
        "--key-id",
        "test-only",
        "--current-version",
        "1.0.0",
    )
    assert result.returncode == 1
    assert "signature" in result.stderr


def test_verify_rejects_unsigned_manifest(tmp_path):
    manifest, _signature = _signed_pair(tmp_path)
    empty = tmp_path / "empty.sig"
    empty.write_text("")
    result = _run(
        "verify",
        "--manifest",
        str(manifest),
        "--signature",
        str(empty),
        "--key-file",
        str(_public_key_file(tmp_path)),
        "--key-id",
        "test-only",
        "--current-version",
        "1.0.0",
    )
    assert result.returncode == 1


def test_verify_rejects_rollback(tmp_path):
    result = _verify(tmp_path, "--current-version", "99.0.0")
    assert result.returncode == 1
    assert "rollback" in result.stderr


def test_verify_rejects_tag_mismatch(tmp_path):
    result = _verify(tmp_path, "--tag", "v1.2.3")
    assert result.returncode == 1


def test_verify_rejects_artifact_digest_mismatch(tmp_path):
    exe = tmp_path / "flint.exe"
    exe.write_bytes(b"tampered artifact")
    result = _verify(tmp_path, "--exe", str(exe))
    assert result.returncode == 1


def test_public_prints_only_the_registry_entry(tmp_path):
    result = _run(
        "public",
        "--key-file",
        str(_public_key_file(tmp_path)),
        "--key-id",
        "test-only",
    )
    assert result.returncode == 0, result.stderr
    assert '"test-only"' in result.stdout
    assert str(int(_TEST_N, 16)) in result.stdout
    assert "65537" in result.stdout


def test_selfcheck_never_trusts_the_test_key(tmp_path):
    """The production registry must not accept the disposable test signature."""
    manifest, signature = _signed_pair(tmp_path)
    result = _run(
        "selfcheck",
        "--manifest",
        str(manifest),
        "--signature",
        str(signature),
    )
    assert result.returncode == 1
    assert "self-check failed" in result.stderr


def test_signing_requires_a_private_key(tmp_path):
    manifest = tmp_path / "flint-update.json"
    manifest.write_bytes(_MANIFEST)
    result = _run(
        "sign",
        "--manifest",
        str(manifest),
        "--key-file",
        str(_public_key_file(tmp_path)),
        "--out",
        str(tmp_path / "out.sig"),
    )
    assert result.returncode != 0
    assert "missing" in result.stderr.lower()
    assert not (tmp_path / "out.sig").exists()
