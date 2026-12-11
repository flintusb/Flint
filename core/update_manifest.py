"""Publisher-authenticated update manifests.

A checksum fetched from the same server as the executable only proves the
download is internally consistent - whoever can replace one can replace
both.  Flint therefore authorizes an update only when the release
publishes a manifest signed by a pinned Flint release key, and the
downloaded executable matches the digest and length in that manifest.

Manifest (canonical JSON, UTF-8, sorted keys, no whitespace)::

    {"alg":"rsa-sha256","asset":"flint.exe","key_id":"...",
     "length":43166170,"sha256":"<64 hex>","tag":"v2.1.8"}

Signature asset: base64 of an RSA PKCS#1 v1.5 SHA-256 signature over the
canonical manifest bytes.

The client ships only public keys.  ``UPDATE_PUBLIC_KEYS`` is empty until
real release signing infrastructure exists: with no key, updates are
refused (fail closed) instead of falling back to an unauthenticated
download.  A test key must never be added to that map - key rotation is a
release that adds the new ``key_id``; revocation is a release that removes
the old one.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

SUPPORTED_ALGORITHMS = frozenset({"rsa-sha256"})
UPDATE_ASSET_NAME = "flint.exe"
MANIFEST_ASSET_NAME = "flint-update.json"
SIGNATURE_ASSET_NAME = "flint-update.json.sig"

#: Pinned release public keys: ``key_id -> (modulus, exponent)``.
#: Deliberately empty until release signing infrastructure is provisioned.
UPDATE_PUBLIC_KEYS: dict[str, tuple[int, int]] = {}

#: DER prefix of DigestInfo(sha256) for PKCS#1 v1.5 signature blocks.
_SHA256_DIGEST_INFO = bytes.fromhex(
    "3031300d060960864801650304020105000420"
)


class UpdateManifestError(Exception):
    """The update manifest is missing, malformed or not trusted."""


@dataclass(frozen=True)
class UpdateManifest:
    """The authenticated description of one downloadable update."""

    tag: str
    asset: str
    sha256: str
    length: int
    key_id: str
    alg: str

    @property
    def version(self) -> str:
        return self.tag.strip().lstrip("vV")

    def to_dict(self) -> dict[str, Any]:
        return {
            "alg": self.alg,
            "asset": self.asset,
            "key_id": self.key_id,
            "length": self.length,
            "sha256": self.sha256,
            "tag": self.tag,
        }


def canonical_bytes(payload: Mapping[str, Any]) -> bytes:
    """Deterministic manifest encoding: sorted keys, no whitespace."""
    return json.dumps(
        dict(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("ascii")


def _valid_sha256(value: str) -> bool:
    return len(value) == 64 and all(
        char in "0123456789abcdef" for char in value
    )


def parse_manifest(data: bytes) -> tuple[UpdateManifest, bytes]:
    """Parse and structurally validate a manifest; return it plus its bytes.

    The input must already be canonical: accepting a re-encoded variant
    would let two different byte strings verify as the same manifest.
    """
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpdateManifestError(f"manifest is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise UpdateManifestError("manifest is not a JSON object")
    try:
        manifest = UpdateManifest(
            tag=str(payload["tag"]),
            asset=str(payload["asset"]),
            sha256=str(payload["sha256"]).lower(),
            length=int(payload["length"]),
            key_id=str(payload["key_id"]),
            alg=str(payload["alg"]).lower(),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise UpdateManifestError(
            "manifest is missing required fields"
        ) from exc
    if not manifest.tag.strip():
        raise UpdateManifestError("manifest has no release tag")
    if manifest.alg not in SUPPORTED_ALGORITHMS:
        raise UpdateManifestError(
            f"unsupported manifest algorithm: {manifest.alg}"
        )
    if manifest.asset != UPDATE_ASSET_NAME:
        raise UpdateManifestError(
            f"manifest describes {manifest.asset!r}, not "
            f"{UPDATE_ASSET_NAME!r}"
        )
    if manifest.length <= 0:
        raise UpdateManifestError("manifest has an invalid artifact length")
    if not _valid_sha256(manifest.sha256):
        raise UpdateManifestError("manifest has an invalid SHA-256 digest")
    if not manifest.key_id:
        raise UpdateManifestError("manifest has no signing key id")
    canonical = canonical_bytes(manifest.to_dict())
    if canonical != data:
        raise UpdateManifestError("manifest is not in canonical form")
    return manifest, canonical


def rsa_pkcs1v15_sha256_verify(
    message: bytes,
    signature: bytes,
    modulus: int,
    exponent: int,
) -> bool:
    """Verify an RSA PKCS#1 v1.5 SHA-256 signature with a public key.

    Only public data is involved: the full expected encoded block is
    compared, so no padding-parsing weakness (Bleichenbacher-style) is
    exposed.
    """
    if modulus <= 0 or exponent <= 0:
        return False
    size = (modulus.bit_length() + 7) // 8
    if len(signature) != size:
        return False
    value = int.from_bytes(signature, "big")
    if value >= modulus:
        return False
    encoded = pow(value, exponent, modulus).to_bytes(size, "big")
    digest_info = _SHA256_DIGEST_INFO + hashlib.sha256(message).digest()
    if size < len(digest_info) + 11:
        return False
    expected = (
        b"\x00\x01"
        + b"\xff" * (size - len(digest_info) - 3)
        + b"\x00"
        + digest_info
    )
    return hmac.compare_digest(encoded, expected)


def verify_manifest(
    data: bytes,
    signature_b64: str,
    keys: Mapping[str, tuple[int, int]] | None = None,
) -> UpdateManifest:
    """Verify a manifest's structure and signature against the pinned keys."""
    manifest, canonical = parse_manifest(data)
    keyring = UPDATE_PUBLIC_KEYS if keys is None else keys
    key = keyring.get(manifest.key_id)
    if key is None:
        raise UpdateManifestError(
            "the update manifest is signed by a key this build does not "
            f"trust ({manifest.key_id or 'unknown'})"
        )
    try:
        signature = base64.b64decode(
            signature_b64.strip(), validate=True
        )
    except (binascii.Error, ValueError) as exc:
        raise UpdateManifestError(
            "the update signature is not valid base64"
        ) from exc
    if not rsa_pkcs1v15_sha256_verify(
        canonical, signature, key[0], key[1]
    ):
        raise UpdateManifestError(
            "the update signature does not match the manifest"
        )
    return manifest


def authorize_update(
    data: bytes,
    signature_b64: str,
    *,
    current_version: str,
    keys: Mapping[str, tuple[int, int]] | None = None,
    expected_tag: str | None = None,
) -> UpdateManifest:
    """Full gate: signature, release binding and rollback protection.

    Raises :class:`UpdateManifestError` on any problem.  Callers must not
    download or execute an artifact unless this returns a manifest.
    """
    manifest = verify_manifest(data, signature_b64, keys)
    if expected_tag is not None:
        wanted = expected_tag.strip().lstrip("vV")
        if manifest.version != wanted:
            raise UpdateManifestError(
                f"the signed manifest is for {manifest.tag}, not the "
                f"release that was checked ({expected_tag})"
            )
    from core.updates import compare_version

    if compare_version(current_version, manifest.version) != -1:
        raise UpdateManifestError(
            f"refusing a rollback to {manifest.tag} "
            f"(current version is {current_version})"
        )
    return manifest


def verify_artifact(path: str, manifest: UpdateManifest) -> str:
    """Check a downloaded file against the signed length and digest."""
    digest = hashlib.sha256()
    size = 0
    try:
        with open(path, "rb") as source:
            while chunk := source.read(4 * 1024 * 1024):
                digest.update(chunk)
                size += len(chunk)
    except OSError as exc:
        raise UpdateManifestError(
            f"could not read the downloaded update: {exc}"
        ) from exc
    if size != manifest.length:
        raise UpdateManifestError(
            f"downloaded update is {size:,} bytes, expected "
            f"{manifest.length:,}"
        )
    actual = digest.hexdigest()
    if actual != manifest.sha256:
        raise UpdateManifestError(
            "downloaded update does not match the signed SHA-256"
        )
    return actual
