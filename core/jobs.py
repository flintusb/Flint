"""Durable deployment job manifests and resume validation."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger("flint")

JOB_SCHEMA_VERSION = 1

# L10: only terminal states are garbage; anything still in flight is kept.
# J1: ``passed`` (a finished deployment job) and ``cancelled`` are terminal
# too - they were missing, so campaign runs (CampaignRunner._publish writes
# ``passed`` after the writer has already unlinked the manifest on success)
# and cancelled CLI jobs accumulated files that prune_manifests never
# reclaimed. ``resumable`` stays: it is still retryable.
PRUNEABLE_STATES = frozenset({"written", "failed", "passed", "cancelled"})


@dataclass
class JobManifest:
    """Persisted identity and progress for one deployment target."""

    source_path: str
    source_size: int
    source_sha256: str
    target_fingerprint: str
    target_size: int
    options: dict[str, Any] = field(default_factory=dict)
    job_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    state: str = "queued"
    checkpoint_bytes: int = 0
    error: str | None = None
    # Copy-complete outcome that still needs attention (e.g. post-copy TPM
    # bypass patch failure): the job passed, but the operator must retry the
    # patch with `flint bypass-tpm --drive <letter>:`.
    warning: str | None = None
    # Write-layout choices persisted so ``deploy --run --job`` recreates the
    # same writer setup without the operator having to repeat the flags.
    # Older manifests omit these keys and fall back to the defaults.
    write_mode: str = "auto"
    filesystem: str = "fat32"
    partition_scheme: str = "auto"
    # A-05: when the job was created from a compressed archive, source_*
    # may describe the archive while the writer checkpoints the extracted
    # payload.  payload_size is the authoritative written length; origin_*
    # records the archive whose extraction it came from.  Older manifests
    # leave these unset and keep the original one-identity behaviour.
    payload_size: int | None = None
    origin_path: str | None = None
    origin_size: int | None = None
    origin_sha256: str | None = None
    schema_version: int = JOB_SCHEMA_VERSION

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> JobManifest:
        if data.get("schema_version") != JOB_SCHEMA_VERSION:
            raise ValueError("unsupported deployment job schema")
        required = {
            "source_path",
            "source_size",
            "source_sha256",
            "target_fingerprint",
            "target_size",
        }
        if not required.issubset(data):
            raise ValueError("deployment job manifest is missing identity fields")
        # Unknown keys (e.g. older manifests carrying verification_bytes) are
        # ignored, so removing a field never breaks loading an old file.
        payload_size = data.get("payload_size")
        origin_size = data.get("origin_size")
        return cls(
            source_path=str(data["source_path"]),
            source_size=int(data["source_size"]),
            source_sha256=str(data["source_sha256"]),
            target_fingerprint=str(data["target_fingerprint"]),
            target_size=int(data["target_size"]),
            options=dict(data.get("options") or {}),
            job_id=str(data.get("job_id") or uuid.uuid4().hex),
            state=str(data.get("state") or "queued"),
            checkpoint_bytes=int(data.get("checkpoint_bytes") or 0),
            error=data.get("error"),
            warning=(
                str(data["warning"]) if data.get("warning") else None
            ),
            write_mode=str(data.get("write_mode") or "auto"),
            filesystem=str(data.get("filesystem") or "fat32"),
            partition_scheme=str(data.get("partition_scheme") or "auto"),
            payload_size=int(payload_size) if payload_size is not None else None,
            origin_path=(
                str(data["origin_path"]) if data.get("origin_path") else None
            ),
            origin_size=int(origin_size) if origin_size is not None else None,
            origin_sha256=(
                str(data["origin_sha256"])
                if data.get("origin_sha256")
                else None
            ),
            schema_version=JOB_SCHEMA_VERSION,
        )

    def validate_resume(
        self,
        *,
        source_path: str,
        source_size: int,
        source_sha256: str,
        target_fingerprint: str,
        target_size: int,
        options: dict[str, Any],
        check_target_size: bool = True,
        origin_path: str | None = None,
        origin_size: int | None = None,
        origin_sha256: str | None = None,
    ) -> None:
        """Raise ``ValueError`` unless the requested target is identical.

        ``source_*`` describes the bytes being written now.  When both the
        manifest and the caller know the original archive (``origin_*``),
        that identity is compared instead of the payload path: extraction
        puts the payload in a fresh temp directory, so its path cannot be
        stable across attempts.  A recorded ``payload_size`` is still
        checked against the extracted payload.

        ``check_target_size=False`` skips the capacity comparison. The
        detection layer reports capacity in whole GB (``size_gb``), so a
        freshly-scanned value can differ from the exact IOCTL size by up
        to 1 GB; callers that hold only a detection-rounded value must
        opt out rather than fail a resume that is otherwise identical.
        """
        checks: list[tuple[Any, Any, str]]
        if origin_sha256 is not None and self.origin_sha256 is not None:
            checks = [
                (
                    os.path.abspath(origin_path or ""),
                    os.path.abspath(self.origin_path or ""),
                    "source path",
                ),
                (origin_size, self.origin_size, "source size"),
                (origin_sha256, self.origin_sha256, "source hash"),
            ]
            if (
                self.payload_size is not None
                and source_size != self.payload_size
            ):
                raise ValueError("cannot resume: source size changed")
        else:
            checks = [
                (
                    os.path.abspath(source_path),
                    os.path.abspath(self.source_path),
                    "source path",
                ),
                (source_size, self.source_size, "source size"),
                (source_sha256, self.source_sha256, "source hash"),
            ]
        checks.append(
            (target_fingerprint, self.target_fingerprint, "target identity")
        )
        if check_target_size:
            checks.append((target_size, self.target_size, "target size"))
        checks.append((options, self.options, "write options"))
        for actual, expected, label in checks:
            if actual != expected:
                raise ValueError(f"cannot resume: {label} changed")
        limit = (
            self.payload_size
            if self.payload_size is not None
            else self.source_size
        )
        if not 0 <= self.checkpoint_bytes <= limit:
            raise ValueError("cannot resume: checkpoint is outside the source image")


def source_sha256(path: str | Path, chunk_size: int = 1024 * 1024) -> str:
    """Return the SHA-256 digest of a source image."""
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        while chunk := source.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def save_manifest(path: str | Path, manifest: JobManifest) -> None:
    """Atomically persist a manifest beside its destination path."""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(asdict(manifest), indent=2, sort_keys=True) + "\n"
    fd, temporary = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, destination)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def load_manifest(path: str | Path) -> JobManifest:
    """Load and validate a persisted manifest."""
    with open(path, "r", encoding="utf-8") as source:
        data = json.load(source)
    if not isinstance(data, dict):
        raise TypeError("deployment job manifest must be an object")
    return JobManifest.from_dict(data)


def prune_manifests(directory: str | Path, *, max_age_days: int = 30) -> int:
    """Delete stale, terminal-state manifests from *directory* (L10).

    A manifest is removed only when **both** hold:

    * its ``state`` is terminal - ``written``, ``failed``, ``passed`` or
      ``cancelled`` (in-flight states - ``writing``/``resumable``/
      ``queued`` - are never touched), and
    * its file mtime is at least ``max_age_days`` old.

    Files that cannot be parsed (or are not manifest objects) are skipped
    with a warning rather than deleted, because their state is unknown.
    Returns the number of manifests deleted; a missing directory returns 0.
    """
    root = Path(directory)
    if not root.is_dir():
        return 0
    cutoff = time.time() - max_age_days * 86400
    removed = 0
    for path in sorted(root.glob("*.json")):
        if not path.is_file():
            continue
        try:
            if path.stat().st_mtime > cutoff:
                continue
        except OSError:
            logger.warning("jobs: cannot stat manifest %s; skipping", path.name)
            continue
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            logger.warning(
                "jobs: unreadable manifest %s; leaving it in place", path.name
            )
            continue
        if not isinstance(data, dict) or "state" not in data:
            logger.warning(
                "jobs: %s is not a manifest object; leaving it in place",
                path.name,
            )
            continue
        state = str(data.get("state") or "")
        if state not in PRUNEABLE_STATES:
            continue
        try:
            path.unlink()
        except OSError:
            logger.warning("jobs: could not delete manifest %s", path.name)
            continue
        removed += 1
        logger.info(
            "jobs: pruned stale manifest %s (state=%s, age>=%sd)",
            path.name,
            state,
            max_age_days,
        )
    if removed:
        logger.info("jobs: pruned %d manifest(s) from %s", removed, root)
    return removed