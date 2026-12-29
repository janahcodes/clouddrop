"""Take the hidden details out of a photo before anyone else can download it.

A phone can write the exact place, the time and the camera inside the photo file.
Guests at an event share a picture, not where they live, so CloudDrop keeps the
picture and the way it is turned, and drops the rest. The picture itself is
copied byte for byte: nothing is compressed again.

  JPEG, PNG, WebP   place, time, camera, captions and editing notes are left out
  HEIC, AVIF        the place is overwritten with zeros (their layout stores
                    positions of other parts, so nothing can be cut out safely)
"""

import re
import struct
import zlib

ROTATION, GPS = 0x0112, 0x8825
# After the picture data of a JPEG, the next real marker is an FF byte that is not
# followed by 00 (an escaped FF), D0-D7 (restart points) or another FF.
NEXT_MARKER = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]")
TIFF_START = re.compile(rb"II\*\x00\x08\x00\x00\x00|MM\x00\*\x00\x00\x00\x08")
XMP = re.compile(rb"<x:xmpmeta.*?</x:xmpmeta>", re.DOTALL)
TYPE_SIZE = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8}


def clean_photo(data: bytes) -> bytes:
    """The same picture without its hidden details. Other files come back unchanged."""
    try:
        if data.startswith(b"\xff\xd8\xff"):
            return _clean_jpeg(data)
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return _clean_png(data)
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return _clean_webp(data)
    except (ValueError, struct.error, IndexError):
        return blank_place(data)      # a damaged photo: still try to remove the place
    if data[4:8] == b"ftyp":
        return blank_place(data)
    return data


def _entries(tiff: bytes, offset: int, order: str):
    """(position, tag, type, count) for each entry of one table of photo details."""
    (n,) = struct.unpack_from(order + "H", tiff, offset)
    for i in range(n):
        at = offset + 2 + 12 * i
        yield (at, *struct.unpack_from(order + "HHI", tiff, at))


def _order(tiff: bytes) -> str:
    return "<" if tiff[:2] == b"II" else ">"


def only_rotation(tiff: bytes) -> bytes:
    """A tiny details block that says which way up the photo goes, or b"" if it is upright."""
    order = _order(tiff)
    try:
        (first,) = struct.unpack_from(order + "I", tiff, 4)
        for at, tag, _, _ in _entries(tiff, first, order):
            if tag == ROTATION:
                (turn,) = struct.unpack_from(order + "H", tiff, at + 8)
                if 2 <= turn <= 8:
                    return b"II*\0" + struct.pack("<IHHHIHHI", 8, 1, ROTATION, 3, 1, turn, 0, 0)
    except struct.error:
        pass
    return b""


def _clean_jpeg(data: bytes) -> bytes:
    out, at = [b"\xff\xd8"], 2
    while at < len(data):
        if data[at] != 0xFF:
            raise ValueError("not a marker")
        marker = data[at + 1]
        if marker == 0xFF:            # padding
            at += 1
            continue
        if marker == 0xD9:            # end of the picture; phones may add clips or extra photos after it
            out.append(b"\xff\xd9")
            return b"".join(out)
        (length,) = struct.unpack_from(">H", data, at + 2)
        end = at + 2 + length
        if length < 2 or end > len(data):
            raise ValueError("bad length")
        body = data[at + 4 : end]
        if marker == 0xE1 and body.startswith(b"Exif\0\0"):
            turn = only_rotation(body[6:])
            if turn:
                out.append(b"\xff\xe1" + struct.pack(">H", len(turn) + 8) + b"Exif\0\0" + turn)
        elif (
            marker in (0xE0, 0xEE)                                  # basic JPEG and colour information
            or (marker == 0xE2 and body.startswith(b"ICC_PROFILE"))
            or not (0xE0 <= marker <= 0xEF or marker == 0xFE)       # everything needed to draw it
        ):
            out.append(data[at:end])
        at = end
        if marker == 0xDA:            # the picture data follows, up to the next real marker
            found = NEXT_MARKER.search(data, at)
            stop = found.start() if found else len(data)
            out.append(data[at:stop])
            at = stop
    return b"".join(out)


def _clean_png(data: bytes) -> bytes:
    out, at = [data[:8]], 8
    while at < len(data):
        (length,) = struct.unpack_from(">I", data, at)
        kind, end = data[at + 4 : at + 8], at + 12 + length
        if end > len(data):
            raise ValueError("bad length")
        if kind == b"eXIf":
            turn = only_rotation(data[at + 8 : at + 8 + length])
            if turn:
                part = b"eXIf" + turn
                out.append(struct.pack(">I", len(turn)) + part + struct.pack(">I", zlib.crc32(part)))
        elif kind not in (b"tEXt", b"zTXt", b"iTXt", b"tIME"):
            out.append(data[at:end])
        at = end
        if kind == b"IEND":
            break
    return b"".join(out)


def _clean_webp(data: bytes) -> bytes:
    out, at, header, turned = [], 12, None, False
    while at + 8 <= len(data):
        kind, (length,) = data[at : at + 4], struct.unpack_from("<I", data, at + 4)
        end = at + 8 + length + (length & 1)
        if at + 8 + length > len(data):
            raise ValueError("bad length")
        body = data[at + 8 : at + 8 + length]
        if kind == b"EXIF":
            turn = only_rotation(body.removeprefix(b"Exif\0\0"))
            if turn:
                turned = True
                out.append(b"EXIF" + struct.pack("<I", len(turn)) + turn)
        elif kind != b"XMP ":
            if kind == b"VP8X":
                header = len(out)
            out.append(data[at:end])
        at = end
    if header is not None:            # the header says which extras to expect
        part = bytearray(out[header])
        part[8] = (part[8] & ~0x0C) | (0x08 if turned else 0)
        out[header] = bytes(part)
    body = b"WEBP" + b"".join(out)
    return b"RIFF" + struct.pack("<I", len(body)) + body


def blank_place(data: bytes) -> bytes:
    """Overwrite the place with zeros, keeping every byte where it was."""
    new = bytearray(data)
    for start in TIFF_START.finditer(data):
        base = start.start()
        tiff, order = memoryview(data)[base:], _order(data[base : base + 2])
        try:
            for at, tag, _, _ in _entries(tiff, 8, order):
                if tag != GPS:
                    continue
                (table,) = struct.unpack_from(order + "I", tiff, at + 8)
                for entry, _, kind, count in _entries(tiff, table, order):
                    size = TYPE_SIZE.get(kind, 1) * count
                    if size > 4:
                        (where,) = struct.unpack_from(order + "I", tiff, entry + 8)
                        _zero(new, base + where, size)
                    _zero(new, base + entry, 12)
                _zero(new, base + table, 2)          # the table now says: no entries
        except struct.error:
            continue
    for note in XMP.finditer(data):
        if b"GPS" in note.group():
            new[note.start() : note.end()] = b" " * len(note.group())
    return bytes(new)


def _zero(buffer: bytearray, start: int, size: int) -> None:
    end = min(start + size, len(buffer))
    if start < end:
        buffer[start:end] = bytes(end - start)
