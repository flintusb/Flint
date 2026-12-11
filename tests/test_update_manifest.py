"""RR-06: update manifests must be authenticated by a pinned publisher key.

The RSA key pair and signature below are TEST fixtures generated for this
suite only. They are never production signing keys and must never be added
to ``core.update_manifest.UPDATE_PUBLIC_KEYS``.
"""

import base64
import hashlib
import json

import pytest

from core import updates
from core.update_manifest import (
    UpdateManifest,
    UpdateManifestError,
    authorize_update,
    canonical_bytes,
    parse_manifest,
    verify_manifest,
)

# Test-only key material (see module docstring).
TEST_N = 115920229001390309482579378457531143963228861586716733743979446520763123345959242782322880964125059595578437670321363818658876543495024886066104345520733929995560544018647253158888119636103991323342652255664312105540946270707237864136228823023974032619799080669961128349396451870690467796662032384452553412293
TEST_E = 65537
OTHER_N = 150966519728121684758054633790513489843436380187655813999320035542914399255747782217837696900005288303462319829085072586819625292169404990979820055881859880934314292305070687621728274398027642256575333006128899352501956525208912764353738407984549296185283303814714963061509061760572327292712107968702428046973
OTHER_E = 65537
TEST_KEY_ID = "test-key-1"
TEST_SIGNATURE = (
    "SwTE+XWBuCT6pJnjXbWuNMbD4jIsyQ7oXCtyF+3ZcCaVBonC0KgZCMEFw2sPfBBlj0U4"
    "CDaD0pqvJz8AHw3IxkRc8e1SPa++HpmWdp80LtKpzJy+a33rGGLPf82A2e7g+9QPE+Bf"
    "d1ZYzhfGZ5e+9MRoHEIE1Qh04fGzoVIIqyg="
)

PAYLOAD = {
    "alg": "rsa-sha256",
    "asset": "flint.exe",
    "key_id": TEST_KEY_ID,
    "length": 123456,
    "sha256": "ab" * 32,
    "tag": "v9.9.9",
}
MANIFEST_BYTES = canonical_bytes(PAYLOAD)
KEYS = {TEST_KEY_ID: (TEST_N, TEST_E)}


def test_valid_signature_authorizes_update():
    manifest = authorize_update(
        MANIFEST_BYTES,
        TEST_SIGNATURE,
        current_version="2.0.0",
        keys=KEYS,
        expected_tag="v9.9.9",
    )
    assert isinstance(manifest, UpdateManifest)
    assert manifest.version == "9.9.9"
    assert manifest.sha256 == "ab" * 32


def test_invalid_signature_is_rejected():
    raw = bytearray(base64.b64decode(TEST_SIGNATURE))
    raw[0] ^= 0xFF
    bad = base64.b64encode(bytes(raw)).decode()
    with pytest.raises(UpdateManifestError, match="does not match"):
        verify_manifest(MANIFEST_BYTES, bad, KEYS)


def test_modified_manifest_is_rejected():
    modified = canonical_bytes({**PAYLOAD, "tag": "v9.9.8"})
    with pytest.raises(UpdateManifestError, match="does not match"):
        verify_manifest(modified, TEST_SIGNATURE, KEYS)


def test_wrong_public_key_is_rejected():
    with pytest.raises(UpdateManifestError, match="does not match"):
        verify_manifest(
            MANIFEST_BYTES,
            TEST_SIGNATURE,
            {TEST_KEY_ID: (OTHER_N, OTHER_E)},
        )


def test_unknown_key_id_is_rejected():
    with pytest.raises(UpdateManifestError, match="does not trust"):
        verify_manifest(MANIFEST_BYTES, TEST_SIGNATURE, {})


def test_missing_signature_is_rejected():
    with pytest.raises(UpdateManifestError, match="does not match"):
        verify_manifest(MANIFEST_BYTES, "", KEYS)


def test_unsupported_algorithm_is_rejected():
    payload = {**PAYLOAD, "alg": "ed25519"}
    with pytest.raises(UpdateManifestError, match="unsupported"):
        parse_manifest(canonical_bytes(payload))


@pytest.mark.parametrize("current", ["9.9.9", "10.0.0"])
def test_version_rollback_is_rejected(current):
    with pytest.raises(UpdateManifestError, match="rollback"):
        authorize_update(
            MANIFEST_BYTES,
            TEST_SIGNATURE,
            current_version=current,
            keys=KEYS,
        )


def test_manifest_for_a_different_release_is_rejected():
    with pytest.raises(UpdateManifestError, match="not the release"):
        authorize_update(
            MANIFEST_BYTES,
            TEST_SIGNATURE,
            current_version="2.0.0",
            keys=KEYS,
            expected_tag="v9.9.8",
        )


def test_key_rotation_selects_by_key_id():
    keys = {"retired-key": (OTHER_N, OTHER_E), TEST_KEY_ID: (TEST_N, TEST_E)}
    manifest = verify_manifest(MANIFEST_BYTES, TEST_SIGNATURE, keys)
    assert manifest.key_id == TEST_KEY_ID


@pytest.mark.parametrize(
    "data",
    [
        b"not json",
        b"[]",
        b'{"tag": "v9.9.9"}',
        # Non-canonical (pretty) encoding of an otherwise valid payload.
        json.dumps(PAYLOAD, indent=2, sort_keys=True).encode(),
    ],
)
def test_malformed_metadata_is_rejected(data):
    with pytest.raises(UpdateManifestError):
        parse_manifest(data)


@pytest.mark.parametrize(
    "payload",
    [
        {**PAYLOAD, "asset": "other.exe"},
        {**PAYLOAD, "length": 0},
        {**PAYLOAD, "sha256": "not-a-digest"},
        {**PAYLOAD, "tag": ""},
        {**PAYLOAD, "key_id": ""},
    ],
)
def test_invalid_manifest_fields_are_rejected(payload):
    with pytest.raises(UpdateManifestError):
        parse_manifest(canonical_bytes(payload))


def test_verify_artifact_checks_length_and_digest(tmp_path):
    from dataclasses import replace

    from core.update_manifest import verify_artifact

    content = b"downloaded update bytes"
    target = tmp_path / "flint-new.exe"
    target.write_bytes(content)
    manifest = UpdateManifest(
        tag="v9.9.9",
        asset="flint.exe",
        sha256=hashlib.sha256(content).hexdigest(),
        length=len(content),
        key_id=TEST_KEY_ID,
        alg="rsa-sha256",
    )
    assert verify_artifact(str(target), manifest) == manifest.sha256
    with pytest.raises(UpdateManifestError, match="expected"):
        verify_artifact(str(target), replace(manifest, length=len(content) + 1))
    with pytest.raises(UpdateManifestError, match="signed SHA-256"):
        verify_artifact(str(target), replace(manifest, sha256="cd" * 32))


def _release() -> dict:
    return {
        "tag_name": "v9.9.9",
        "assets": [
            {
                "name": "flint-update.json",
                "browser_download_url": "https://example.test/manifest",
            },
            {
                "name": "flint-update.json.sig",
                "browser_download_url": "https://example.test/signature",
            },
        ],
    }


def test_fetch_signed_manifest_verifies(monkeypatch):
    payloads = {
        "https://example.test/manifest": MANIFEST_BYTES,
        "https://example.test/signature": TEST_SIGNATURE.encode(),
    }
    monkeypatch.setattr(
        updates,
        "_fetch_bytes",
        lambda url, limit, timeout=8.0: payloads[url],
    )
    ok, message, manifest = updates.fetch_signed_manifest(
        _release(), current_version="2.0.0", keys=KEYS
    )
    assert ok is True
    assert message == ""
    assert manifest is not None and manifest.tag == "v9.9.9"


def test_fetch_signed_manifest_requires_both_assets():
    ok, message, manifest = updates.fetch_signed_manifest(
        {"tag_name": "v9.9.9", "assets": []},
        current_version="2.0.0",
        keys=KEYS,
    )
    assert ok is False
    assert manifest is None
    assert "signed update manifest" in message


def test_fetch_signed_manifest_rejects_a_bad_signature(monkeypatch):
    payloads = {
        "https://example.test/manifest": MANIFEST_BYTES,
        "https://example.test/signature": b"AAAA",
    }
    monkeypatch.setattr(
        updates,
        "_fetch_bytes",
        lambda url, limit, timeout=8.0: payloads[url],
    )
    ok, message, manifest = updates.fetch_signed_manifest(
        _release(), current_version="2.0.0", keys=KEYS
    )
    assert ok is False
    assert manifest is None
    assert "signature" in message


def test_download_and_verify_rejects_a_manifest_size_mismatch(
    tmp_path, monkeypatch
):
    class _Response:
        def __init__(self):
            self.headers = {"Content-Length": "5"}
            self._sent = False

        def read(self, _n):
            if self._sent:
                return b""
            self._sent = True
            return b"hello"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(
        updates.urllib.request,
        "urlopen",
        lambda request, timeout=None: _Response(),
    )
    dest = tmp_path / "flint-new.exe"
    ok, message = updates.download_and_verify(
        "https://example.test/flint.exe", dest, None, expected_size=6
    )
    assert ok is False
    assert "signed manifest" in message
    assert not dest.exists()
