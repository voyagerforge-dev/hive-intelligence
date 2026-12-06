"""Small EMF and WMF pictures, written record by record. Invented content only."""
from __future__ import annotations

import struct

# The picture is 1000 by 500 device pixels, on a screen of 4 pixels to the millimetre.
WIDTH, HEIGHT = 1000, 500
_PER_MM = 4


def record(kind: int, body: bytes) -> bytes:
    body += bytes(-len(body) % 4)
    return struct.pack("<II", kind, 8 + len(body)) + body


def emf(*records: bytes) -> bytes:
    end = record(14, struct.pack("<III", 0, 16, 20))
    frame = (0, 0, WIDTH * 100 // _PER_MM, HEIGHT * 100 // _PER_MM)
    header = struct.pack("<4i4iIIIIHHIIIiiii", 0, 0, WIDTH, HEIGHT, *frame, 0x464D4520, 0x10000,
                         0, len(records) + 2, 1, 0, 0, 0, 0, 1600, 1200, 400, 300)
    return record(1, header) + b"".join(records) + end


def window(width: int, height: int) -> bytes:
    """Logical coordinates of `width` by `height` shown on the whole picture."""
    return (record(17, struct.pack("<I", 8)) + record(9, struct.pack("<ii", width, height))
            + record(11, struct.pack("<ii", WIDTH, HEIGHT)))


def font(number: int, height: int, escapement: int = 0) -> bytes:
    logical = struct.pack("<iiii", -height, 0, escapement, escapement) + bytes(76)
    return record(82, struct.pack("<I", number) + logical) + record(37, struct.pack("<I", number))


def world(m11: float, m22: float, dx: float, dy: float) -> bytes:
    return record(35, struct.pack("<6f", m11, 0.0, 0.0, m22, dx, dy))


def text(x: int, y: int, words: str, advance: int = 10, options: int = 0) -> bytes:
    """EMR_EXTTEXTOUTW with one advance for each character."""
    encoded = words.encode("utf-16-le")
    at_text = 8 + 68
    at_dx = at_text + len(encoded) + (-len(encoded) % 4)
    body = struct.pack("<4iIffii III4iI".replace(" ", ""), 0, 0, 0, 0, 1, 1.0, 1.0, x, y,
                       len(words), at_text, options, 0, 0, 0, 0, at_dx)
    body += encoded + bytes(-len(encoded) % 4) + struct.pack(f"<{len(words)}i",
                                                             *[advance] * len(words))
    return record(84, body)


def emf_plus_text(words: str, x: float, y: float) -> bytes:
    """A GDI+ DrawString inside an EMF comment."""
    encoded = words.encode("utf-16-le")
    data = struct.pack("<III4f", 0, 0, len(words), x, y, 100.0, 20.0) + encoded
    data += bytes(-len(data) % 4)
    inner = b"EMF+" + struct.pack("<HHII", 0x401C, 0, 12 + len(data), len(data)) + data
    return record(70, struct.pack("<I", len(inner)) + inner)


def wmf_record(function: int, body: bytes) -> bytes:
    body += bytes(len(body) % 2)
    return struct.pack("<IH", 3 + len(body) // 2, function) + body


def wmf(*records: bytes) -> bytes:
    placeable = struct.pack("<IHhhhhHIH", 0x9AC6CDD7, 0, 0, 0, WIDTH, HEIGHT, 96, 0, 0)
    body = b"".join(records) + wmf_record(0, b"")
    header = struct.pack("<HHHIHIH", 1, 9, 0x300, (18 + len(body)) // 2, 4, 100, 0)
    return placeable + header + body


def wmf_font(height: int) -> bytes:
    return (wmf_record(0x02FB, struct.pack("<hhhhh", -height, 0, 0, 0, 400) + bytes(40))
            + wmf_record(0x012D, struct.pack("<H", 0)))


def wmf_text(x: int, y: int, words: str) -> bytes:
    encoded = words.encode("cp1252")
    return wmf_record(0x0521, struct.pack("<H", len(encoded)) + encoded + bytes(len(encoded) % 2)
                      + struct.pack("<hh", y, x))


def wmf_ext_text(x: int, y: int, words: str, advance: int = 10) -> bytes:
    encoded = words.encode("cp1252")
    return wmf_record(0x0A32, struct.pack("<hhHH", y, x, len(encoded), 0) + encoded
                      + bytes(len(encoded) % 2)
                      + struct.pack(f"<{len(encoded)}h", *[advance] * len(encoded)))
