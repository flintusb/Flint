"""Transparent decompression for compressed image files (.zip, .gz, .xz, .zst)."""

import gzip
import lzma
import os
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager

_MAGIC = {
    b"PK\x03\x04": ".zip",
    b"\x1f\x8b": ".gz",
    b"\xfd7zXZ": ".xz",
    b"\x28\xb5\x2f\xfd": ".zst",
}

COMPRESSED_EXTENSIONS = {".zip", ".gz", ".xz", ".zst"}

#: Expansion multiplier applied to the compressed size when the format
#: gives no trustworthy expanded-size hint (xz, zstd, gzip without a
#: usable ISIZE footer).  **N = 10**: every real image archive expands by
#: far less than that (ISO payloads are already-compressed squashfs/hfs
#: blobs, so gzip/xz/zstd ratios on them are ~1.3–4x), while a hostile
#: archive that claims to be 10 MB cannot ask the temp drive for more
#: than 100 MB.  The bound is what keeps a tiny archive from filling
#: ``%TEMP%`` during streaming.
_EXPANSION_RATIO = 10


def _fmt_bytes(count: int) -> str:
    if count >= 1024**3:
        return f"{count / 1024**3:.1f} GiB"
    if count >= 1024**2:
        return f"{count / 1024**2:.1f} MiB"
    return f"{count:,} B"


def _gzip_isize(path: str) -> int | None:
    """Uncompressed size from the gzip ISIZE footer, or None.

    The footer holds the uncompressed size modulo 2**32, so it is only a
    hint: it wraps for inputs of 4 GiB and more.
    """
    try:
        size = os.path.getsize(path)
        if size < 18:  # minimal gzip stream: 10-byte header + 8-byte footer
            return None
        with open(path, "rb") as f:
            f.seek(size - 4)
            footer = f.read(4)
    except OSError:
        return None
    isize = int.from_bytes(footer, "little")
    return isize or None


def _xz_vli(data: bytes, pos: int) -> tuple[int | None, int]:
    """Decode one XZ variable-length integer (7 bits per byte)."""
    value = 0
    for index in range(9):
        if pos >= len(data):
            return None, pos
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << (7 * index)
        if not byte & 0x80:
            return value, pos
    return None, pos


def _xz_uncompressed_size(path: str) -> int | None:
    """Sum the uncompressed sizes declared in the XZ stream index."""
    try:
        size = os.path.getsize(path)
        if size < 24:
            return None
        with open(path, "rb") as f:
            f.seek(size - 12)
            footer = f.read(12)
            if len(footer) != 12 or footer[10:12] != b"YZ":
                return None
            # The footer's backward-size field is the index size / 4 - 1.
            index_size = (int.from_bytes(footer[4:8], "little") + 1) * 4
            index_start = size - 12 - index_size
            if index_start < 0 or index_size > 64 * 1024 * 1024:
                return None
            f.seek(index_start)
            index = f.read(index_size)
    except OSError:
        return None
    if len(index) != index_size or not index or index[0] != 0:
        return None
    count, pos = _xz_vli(index, 1)
    if count is None or count > 10_000_000:
        return None
    total = 0
    for _ in range(count):
        _unpadded, pos = _xz_vli(index, pos)
        uncompressed, pos = _xz_vli(index, pos)
        if uncompressed is None:
            return None
        total += uncompressed
    return total


_ZSTD_MAGIC = 0xFD2FB528
_ZSTD_SKIPPABLE_MASK = 0xFFFFFFF0
_ZSTD_SKIPPABLE_MAGIC = 0x184D2A50


def _zstd_uncompressed_size(path: str) -> int | None:
    """Sum the declared content sizes of a (possibly multi-frame) Zstd file.

    Pure format parsing: it never decompresses, so it works without the
    optional ``zstandard`` package.  Frames that omit their content size
    return ``None`` (the caller falls back to the compressed size).
    """
    total = 0
    try:
        with open(path, "rb") as f:
            file_size = os.path.getsize(path)
            while f.tell() < file_size:
                magic_bytes = f.read(4)
                if len(magic_bytes) != 4:
                    return None
                magic = int.from_bytes(magic_bytes, "little")
                if (magic & _ZSTD_SKIPPABLE_MASK) == _ZSTD_SKIPPABLE_MAGIC:
                    skip_bytes = f.read(4)
                    if len(skip_bytes) != 4:
                        return None
                    f.seek(int.from_bytes(skip_bytes, "little"), os.SEEK_CUR)
                    continue
                if magic != _ZSTD_MAGIC:
                    return None
                descriptor_bytes = f.read(1)
                if len(descriptor_bytes) != 1:
                    return None
                descriptor = descriptor_bytes[0]
                fcs_flag = descriptor >> 6
                single_segment = bool(descriptor & 0x20)
                checksum = bool(descriptor & 0x04)
                dict_flag = descriptor & 0x03
                if not single_segment and len(f.read(1)) != 1:
                    return None
                dict_size = {0: 0, 1: 1, 2: 2, 3: 4}[dict_flag]
                if dict_size and len(f.read(dict_size)) != dict_size:
                    return None
                if fcs_flag == 0:
                    fcs_size = 1 if single_segment else 0
                else:
                    fcs_size = {1: 2, 2: 4, 3: 8}[fcs_flag]
                if fcs_size:
                    raw = f.read(fcs_size)
                    if len(raw) != fcs_size:
                        return None
                    content_size = int.from_bytes(raw, "little")
                    if fcs_flag == 1:
                        content_size += 256
                else:
                    content_size = None
                while True:
                    block_header = f.read(3)
                    if len(block_header) != 3:
                        return None
                    header = int.from_bytes(block_header, "little")
                    last_block = header & 0x01
                    block_type = (header >> 1) & 0x03
                    block_size = header >> 3
                    if block_type == 3:
                        return None
                    # An RLE block stores one byte that expands to block_size.
                    skip = 1 if block_type == 1 else block_size
                    f.seek(skip, os.SEEK_CUR)
                    if last_block:
                        break
                if checksum:
                    f.seek(4, os.SEEK_CUR)
                if content_size is None:
                    return None
                total += content_size
    except OSError:
        return None
    return total


def _zip_uncompressed_size(path: str) -> int | None:
    """Size of the zip entry that :func:`decompress_image` will extract."""
    import zipfile

    try:
        with zipfile.ZipFile(path, "r") as zf:
            candidates = [
                info
                for info in zf.infolist()
                if not info.is_dir() and info.file_size > 0
            ]
    except (OSError, zipfile.BadZipFile):
        return None
    if not candidates:
        return None
    return max(info.file_size for info in candidates)


def payload_size(path: str) -> int | None:
    """Best-effort size of the bytes that writing *path* will produce.

    Plain images return their file size.  Compressed images use metadata
    where the format carries a trustworthy hint: the selected zip entry's
    declared size, a usable gzip ISIZE, the XZ index, or the Zstd frame
    headers.  ``None`` means the size is unknown; a destructive caller
    must re-check ``os.path.getsize(extracted)`` before writing.
    """
    fmt = compressed_format(path)
    if fmt is None:
        try:
            return os.path.getsize(path)
        except OSError:
            return None
    if fmt == ".zip":
        return _zip_uncompressed_size(path)
    if fmt == ".gz":
        try:
            compressed = os.path.getsize(path)
        except OSError:
            return None
        isize = _gzip_isize(path)
        # A wrapped (>= 4 GiB) value is smaller than the compressed input.
        if isize is not None and isize >= compressed:
            return isize
        return None
    if fmt == ".xz":
        return _xz_uncompressed_size(path)
    if fmt == ".zst":
        return _zstd_uncompressed_size(path)
    return None


def _required_expanded_size(path: str, fmt: str) -> int:
    """Bytes of temp space that expanding *path* is expected to need."""
    try:
        compressed = os.path.getsize(path)
    except OSError:
        return 0
    if fmt == ".gz":
        isize = _gzip_isize(path)
        # Trust the footer only when it is at least the input size: a
        # wrapped (>= 4 GiB) value is almost always smaller, and a valid
        # expansion never shrinks the data.
        if isize is not None and isize >= compressed:
            return isize
    return compressed * _EXPANSION_RATIO


def _ensure_temp_space(
    source: str, tmp_dir: str, fmt: str, required: int | None = None
) -> None:
    """Refuse to expand an archive that does not fit in the temp drive.

    ``required`` skips the estimate for callers that already know the
    output size exactly - a zip central directory declares each entry's
    uncompressed size, so nothing has to be guessed (10a).

    gz/xz/zst carry no declared size, so the guard is an estimate: the
    gzip footer when it is usable, otherwise ``_EXPANSION_RATIO`` times
    the compressed size.  Raises ``OSError`` with the numbers when the
    requirement exceeds the free space on the temp volume; an unmeasurable
    volume (``disk_usage`` failing) is not a blocker.
    """
    if required is None:
        required = _required_expanded_size(source, fmt)
        basis = f"{_EXPANSION_RATIO}x compressed size or the gzip size hint"
    else:
        basis = "declared entry size"
    try:
        free = int(shutil.disk_usage(tmp_dir).free)
    except (OSError, ValueError):
        return
    if required and free < required:
        raise OSError(
            f"not enough free space to expand {os.path.basename(source)}: "
            f"needs about {_fmt_bytes(required)} ({basis}), "
            f"only {_fmt_bytes(free)} free in {tmp_dir}. Free up temp "
            "space or move the image to a larger drive."
        )


def _detect_by_magic(path: str) -> str | None:
    """Detect compression format by magic bytes. Returns extension or None."""
    try:
        with open(path, "rb") as f:
            header = f.read(6)
    except OSError:
        return None
    for magic, ext in _MAGIC.items():
        if header.startswith(magic):
            return ext
    return None


def is_compressed(path: str) -> bool:
    """Return True if the file appears to be a compressed image."""
    ext = os.path.splitext(path)[1].lower()
    if ext in COMPRESSED_EXTENSIONS:
        return True
    return _detect_by_magic(path) is not None


def compressed_format(path: str) -> str | None:
    """Return the detected compression format extension, or None."""
    ext = os.path.splitext(path)[1].lower()
    if ext in COMPRESSED_EXTENSIONS:
        return ext
    return _detect_by_magic(path)


@contextmanager
def decompress_image(path: str) -> Iterator[str]:
    """Context manager that yields a file path ready for raw writing.

    For non-compressed files, yields the original path.
    For compressed files, decompresses to a temp file and cleans up on exit.

    Before anything is expanded the temp volume is checked against an
    estimate of the output size: zip uses the declared entry size (capped
    at 16 GiB), gz uses its ISIZE footer when usable and gz/xz/zst fall
    back to ``_EXPANSION_RATIO`` times the compressed size.  Insufficient
    space raises ``OSError`` instead of streaming until the drive is full.
    """
    if not is_compressed(path):
        yield path
        return

    fmt = compressed_format(path)
    if fmt is None:
        yield path
        return

    tmp_dir = tempfile.mkdtemp(prefix="flint-decompress-")
    extracted = None
    try:
        if fmt == ".zip":
            extracted = _decompress_zip(path, tmp_dir)
        elif fmt == ".gz":
            extracted = _decompress_gz(path, tmp_dir)
        elif fmt == ".xz":
            extracted = _decompress_xz(path, tmp_dir)
        elif fmt == ".zst":
            extracted = _decompress_zst(path, tmp_dir)
        else:
            yield path
            return
        yield extracted
    finally:
        # Clean up whatever the extraction left behind - including on the
        # error path, where `extracted` is still None but the helper may
        # have written a partial multi-GiB file (truncated archive, disk
        # full).  rmtree subsumes both the unlink and the rmdir.
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _decompress_zip(zip_path: str, tmp_dir: str) -> str:
    """Extract the first large file from a zip archive."""
    import zipfile

    _MAX_EXTRACTED_SIZE = 16 * 1024 * 1024 * 1024  # 16 GiB safety limit

    with zipfile.ZipFile(zip_path, "r") as zf:
        candidates = [
            info for info in zf.infolist()
            if not info.is_dir() and info.file_size > 0
        ]
        if not candidates:
            raise ValueError(f"zip archive {zip_path} contains no files")
        candidates.sort(key=lambda info: info.file_size, reverse=True)
        target = candidates[0]
        if target.file_size > _MAX_EXTRACTED_SIZE:
            raise ValueError(
                f"zip entry {target.filename!r} is "
                f"{target.file_size / (1024**3):.1f} GiB — "
                "extraction limit is 16 GiB (possible zip bomb)"
            )
        # 10a: gz/xz/zst check free space before streaming; zip used to go
        # straight to copyfileobj and only surfaced the problem as a bare
        # "No space left on device" part-way through a multi-GiB extract.
        _ensure_temp_space(
            zip_path, tmp_dir, ".zip", required=target.file_size
        )
        extracted = os.path.join(tmp_dir, os.path.basename(target.filename))
        with zf.open(target) as src, open(extracted, "wb") as dst:
            shutil.copyfileobj(src, dst)
        return extracted


def _decompress_gz(gz_path: str, tmp_dir: str) -> str:
    """Decompress a gzip file."""
    _ensure_temp_space(gz_path, tmp_dir, ".gz")
    base = os.path.splitext(os.path.basename(gz_path))[0]
    extracted = os.path.join(tmp_dir, base)
    with gzip.open(gz_path, "rb") as src, open(extracted, "wb") as dst:
        shutil.copyfileobj(src, dst)
    return extracted


def _decompress_xz(xz_path: str, tmp_dir: str) -> str:
    """Decompress an xz file."""
    _ensure_temp_space(xz_path, tmp_dir, ".xz")
    base = os.path.splitext(os.path.basename(xz_path))[0]
    extracted = os.path.join(tmp_dir, base)
    with lzma.open(xz_path, "rb") as src, open(extracted, "wb") as dst:
        shutil.copyfileobj(src, dst)
    return extracted


def _decompress_zst(zst_path: str, tmp_dir: str) -> str:
    """Decompress a zstd file using the zstandard library."""
    try:
        import zstandard as zstd
    except ImportError:
        raise OSError(
            "The 'zstandard' package is required for .zst files. "
            "Install it with: pip install zstandard"
        )
    _ensure_temp_space(zst_path, tmp_dir, ".zst")
    base = os.path.splitext(os.path.basename(zst_path))[0]
    extracted = os.path.join(tmp_dir, base)
    dctx = zstd.ZstdDecompressor()
    with open(zst_path, "rb") as src, open(extracted, "wb") as dst:
        dctx.copy_stream(src, dst)
    return extracted
