"""Pinned Flint update-signing public keys.

**This file contains public keys only.** The matching private keys live
offline or in a protected GitHub Actions secret; they are never committed,
packaged or printed. See ``docs/UPDATE_SIGNING.md`` for the full procedure.

Each entry maps a ``key_id`` (the value that appears in the signed
manifest) to an RSA public key ``(modulus, exponent)``.

An empty registry is intentional and safe: the updater refuses every
update until a release key is provisioned (fail closed). Key rotation is a
release that adds the new ``key_id``; revocation is a release that removes
the old one.
"""

from __future__ import annotations

UPDATE_PUBLIC_KEYS: dict[str, tuple[int, int]] = {}
