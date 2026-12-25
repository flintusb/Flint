"""Offline signing tool for Flint update manifests.

The private key is read from a file (or ``FLINT_UPDATE_SIGNING_KEY_FILE``)
and is **never printed, logged or echoed**.  Key file format, one hex value
per line, produced by the PowerShell snippet in ``docs/UPDATE_SIGNING.md``::

    n=0x...
    e=0x10001
    d=0x...

Run from the repository root, for example::

    python scripts/update_signing.py release --exe dist/flint.exe `
        --tag v2.1.12 --key-id flint-release-1 --key-file C:\\keys\\flint.key

Subcommands: ``build``, ``sign``, ``release``, ``public``, ``verify``,
``selfcheck``.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from core.update_manifest import (
    MANIFEST_ASSET_NAME,
    SHA256_DIGEST_INFO,
    SIGNATURE_ASSET_NAME,
    UPDATE_ASSET_NAME,
    UpdateManifestError,
    authorize_update,
    canonical_bytes,
    verify_artifact,
)

Key = tuple[int, int, int]  # (n, e, d); d never leaves this module


def _key_path(explicit: str | None) -> str:
    path = explicit or os.environ.get("FLINT_UPDATE_SIGNING_KEY_FILE", "")
    if not path:
        raise SystemExit(
            "no key file: pass --key-file or set "
            "FLINT_UPDATE_SIGNING_KEY_FILE"
        )
    if not os.path.isfile(path):
        raise SystemExit(f"key file not found: {path}")
    return path


def load_key(path: str, *, require_private: bool = False) -> Key:
    """Parse a key file. Error messages never include key material.

    ``d`` is optional for verification-only commands; signing requires it.
    """
    values: dict[str, int] = {}
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"could not read the key file: {exc}") from exc
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, separator, raw = line.partition("=")
        if not separator:
            continue
        field = name.strip().lower()
        if field not in ("n", "e", "d"):
            continue
        try:
            values[field] = int(raw.strip(), 0)
        except ValueError as exc:
            raise SystemExit(
                f"key file field {field!r} is not a valid integer"
            ) from exc
    required = {"n", "e"} | ({"d"} if require_private else set())
    missing = required - values.keys()
    if missing:
        raise SystemExit(
            "key file is missing: " + ", ".join(sorted(missing))
        )
    modulus, exponent = values["n"], values["e"]
    private = values.get("d", 0)
    if modulus <= 0 or exponent <= 1 or (require_private and private <= 0):
        raise SystemExit("key file contains invalid RSA values")
    # Public sanity check that d matches (n, e) without revealing d.
    if private and pow(pow(2, private, modulus), exponent, modulus) != 2:
        raise SystemExit("key file is inconsistent: d does not match n/e")
    return modulus, exponent, private


def sign_message(message: bytes, key: Key) -> bytes:
    """RSA PKCS#1 v1.5 SHA-256 signature of *message*."""
    modulus, _exponent, private = key
    size = (modulus.bit_length() + 7) // 8
    digest_info = SHA256_DIGEST_INFO + hashlib.sha256(message).digest()
    if size < len(digest_info) + 11:
        raise SystemExit("RSA key is too small to sign SHA-256")
    encoded = (
        b"\x00\x01"
        + b"\xff" * (size - len(digest_info) - 3)
        + b"\x00"
        + digest_info
    )
    signature = pow(int.from_bytes(encoded, "big"), private, modulus)
    return signature.to_bytes(size, "big")


def build_manifest(exe: str, tag: str, key_id: str) -> bytes:
    """Canonical manifest for one executable."""
    path = Path(exe)
    if not path.is_file():
        raise SystemExit(f"executable not found: {exe}")
    if path.name != UPDATE_ASSET_NAME:
        raise SystemExit(
            f"the update asset must be named {UPDATE_ASSET_NAME!r}, "
            f"not {path.name!r}"
        )
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    payload = {
        "alg": "rsa-sha256",
        "asset": UPDATE_ASSET_NAME,
        "key_id": key_id,
        "length": path.stat().st_size,
        "sha256": digest,
        "tag": tag,
    }
    return canonical_bytes(payload)


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def cmd_build(args: argparse.Namespace) -> int:
    data = build_manifest(args.exe, args.tag, args.key_id)
    out = Path(args.out)
    _write(out, data)
    print(f"manifest written: {out}")
    return 0


def cmd_sign(args: argparse.Namespace) -> int:
    key = load_key(_key_path(args.key_file), require_private=True)
    manifest = Path(args.manifest).read_bytes()
    signature = base64.b64encode(sign_message(manifest, key)).decode("ascii")
    out = Path(args.out)
    _write(out, (signature + "\n").encode("ascii"))
    print(f"signature written: {out}")
    return 0


def cmd_release(args: argparse.Namespace) -> int:
    key = load_key(_key_path(args.key_file), require_private=True)
    manifest = build_manifest(args.exe, args.tag, args.key_id)
    signature = base64.b64encode(sign_message(manifest, key)).decode("ascii")
    out_dir = Path(args.out_dir)
    manifest_path = out_dir / MANIFEST_ASSET_NAME
    signature_path = out_dir / SIGNATURE_ASSET_NAME
    _write(manifest_path, manifest)
    _write(signature_path, (signature + "\n").encode("ascii"))
    print(f"manifest written: {manifest_path}")
    print(f"signature written: {signature_path}")
    return 0


def cmd_public(args: argparse.Namespace) -> int:
    modulus, exponent, _private = load_key(_key_path(args.key_file))
    print(f'    "{args.key_id}": (')
    print(f"        {modulus},")
    print(f"        {exponent},")
    print("    ),")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    modulus, exponent, _private = load_key(_key_path(args.key_file))
    manifest_bytes = Path(args.manifest).read_bytes()
    signature = Path(args.signature).read_text(encoding="ascii")
    try:
        manifest = authorize_update(
            manifest_bytes,
            signature,
            current_version=args.current_version,
            keys={args.key_id: (modulus, exponent)},
            expected_tag=args.tag,
        )
        if args.exe:
            verify_artifact(args.exe, manifest)
    except (UpdateManifestError, OSError) as exc:
        print(f"verification failed: {exc}", file=sys.stderr)
        return 1
    print(
        f"verified {manifest.tag}: {manifest.sha256[:12]}... "
        f"({manifest.length:,} bytes)"
    )
    return 0


def cmd_selfcheck(args: argparse.Namespace) -> int:
    """Verify a signed manifest against the keys pinned in the repository.

    This is the release-time check that the CI private key and the
    committed public key belong together. It never reads a private key.
    """
    from core.update_keys import UPDATE_PUBLIC_KEYS

    if not UPDATE_PUBLIC_KEYS:
        print(
            "self-check failed: no public keys are pinned in "
            "core/update_keys.py",
            file=sys.stderr,
        )
        return 1
    manifest_bytes = Path(args.manifest).read_bytes()
    signature = Path(args.signature).read_text(encoding="ascii")
    try:
        manifest = authorize_update(
            manifest_bytes,
            signature,
            current_version="0.0.0",
            keys=UPDATE_PUBLIC_KEYS,
        )
    except (UpdateManifestError, OSError) as exc:
        print(f"self-check failed: {exc}", file=sys.stderr)
        return 1
    print(f"self-check passed: signed by pinned key {manifest.key_id}")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    build = sub.add_parser("build", help="create an unsigned manifest")
    build.add_argument("--exe", required=True)
    build.add_argument("--tag", required=True)
    build.add_argument("--key-id", required=True)
    build.add_argument("--out", required=True)
    build.set_defaults(func=cmd_build)

    sign = sub.add_parser("sign", help="sign an existing manifest")
    sign.add_argument("--manifest", required=True)
    sign.add_argument("--key-file")
    sign.add_argument("--out", required=True)
    sign.set_defaults(func=cmd_sign)

    release = sub.add_parser(
        "release", help="build and sign a manifest in one step"
    )
    release.add_argument("--exe", required=True)
    release.add_argument("--tag", required=True)
    release.add_argument("--key-id", required=True)
    release.add_argument("--key-file")
    release.add_argument("--out-dir", required=True)
    release.set_defaults(func=cmd_release)

    public = sub.add_parser(
        "public", help="print the public registry entry (never the private key)"
    )
    public.add_argument("--key-file")
    public.add_argument("--key-id", required=True)
    public.set_defaults(func=cmd_public)

    verify = sub.add_parser(
        "verify", help="verify a manifest/signature pair with a key file"
    )
    verify.add_argument("--manifest", required=True)
    verify.add_argument("--signature", required=True)
    verify.add_argument("--key-file")
    verify.add_argument("--key-id", required=True)
    verify.add_argument("--current-version", default="0.0.0")
    verify.add_argument("--tag")
    verify.add_argument("--exe")
    verify.set_defaults(func=cmd_verify)

    selfcheck = sub.add_parser(
        "selfcheck",
        help="verify a signed manifest against the pinned production keys",
    )
    selfcheck.add_argument("--manifest", required=True)
    selfcheck.add_argument("--signature", required=True)
    selfcheck.set_defaults(func=cmd_selfcheck)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
