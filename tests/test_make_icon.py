"""A-14: the generated ICO carries the AND mask its header declares."""

import struct

from tools import make_icon


def test_bmp_data_carries_a_zero_and_mask():
    size = 16
    pixels = bytes(size * size * 4)
    data = make_icon.bmp_data(size, pixels)
    header = struct.unpack_from("<IiiHHIIiiII", data, 0)

    assert header[0] == 40
    assert header[1] == size
    # A 32 bpp ICO declares twice the height: XOR bitmap + AND mask.
    assert header[2] == size * 2
    assert header[6] == len(pixels)  # biSizeImage stays the XOR size

    mask_stride = ((size + 31) // 32) * 4
    mask = b"\x00" * (mask_stride * size)
    assert len(data) == 40 + len(pixels) + len(mask)
    assert data[40 + len(pixels):] == mask


def test_write_ico_payloads_match_their_entries(tmp_path):
    path = tmp_path / "icon.ico"
    make_icon.write_ico(str(path))
    data = path.read_bytes()

    reserved, kind, count = struct.unpack_from("<HHH", data, 0)
    assert (reserved, kind) == (0, 1)
    assert count == len(make_icon.SIZES)

    end = 6 + 16 * count
    for index, size in enumerate(make_icon.SIZES):
        entry = struct.unpack_from("<BBBBHHII", data, 6 + 16 * index)
        width, height, _colors, _reserved, _planes, bpp, length, offset = entry
        assert width == size & 0xFF
        assert height == size & 0xFF
        assert bpp == 32
        mask_stride = ((size + 31) // 32) * 4
        expected = 40 + size * size * 4 + mask_stride * size
        assert length == expected
        assert offset + length <= len(data)
        end = max(end, offset + length)

    assert end == len(data)
