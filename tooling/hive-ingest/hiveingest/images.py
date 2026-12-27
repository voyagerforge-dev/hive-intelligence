"""What the bytes of a picture are: its pixels, and a copy that a session can open.

Only raster formats are decoded. A metafile (EMF, WMF) is only recognised here: its records are
read by `diagram.metafile`.
"""
from __future__ import annotations

import hashlib
import io
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from PIL import Image

_RASTER = ("PNG", "JPEG", "GIF", "BMP", "TIFF", "WEBP")
# What the reading tool of a session opens as it is.
_OPENED = {"PNG": "png", "JPEG": "jpg", "GIF": "gif", "WEBP": "webp"}
# A larger picture is not decoded: it would take gigabytes.
_PIXELS = 80_000_000


@dataclass(frozen=True)
class Pixels:
    digest: str
    width: int
    height: int


@contextmanager
def _opened(data: bytes) -> Iterator[Image.Image]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with Image.open(io.BytesIO(data), formats=_RASTER) as picture:
            if picture.width * picture.height > _PIXELS:
                raise ValueError("the picture is too large to decode")
            yield picture


def size(data: bytes) -> tuple[str, int, int] | None:
    """(format, width, height) of a raster picture, or None."""
    try:
        with _opened(data) as picture:
            return str(picture.format).lower(), picture.width, picture.height
    except Exception:  # noqa: BLE001 - the decoders raise many types on hostile bytes
        return None


def pixels(data: bytes) -> Pixels | None:
    """The identity of what a raster picture shows, whatever file holds it, or None."""
    try:
        with _opened(data) as picture:
            plain = picture.convert("RGBA")
            return Pixels(hashlib.sha256(plain.tobytes()).hexdigest(), *plain.size)
    except Exception:  # noqa: BLE001
        return None


def metafile_format(data: bytes) -> str | None:
    """`emf` or `wmf` when the bytes start as that metafile does."""
    if data[:4] == b"\x01\x00\x00\x00" and data[40:44] == b" EMF":
        return "emf"
    if data[:4] == b"\xd7\xcd\xc6\x9a" or data[:4] == b"\x01\x00\x09\x00":
        return "wmf"
    return None


def blank(data: bytes) -> bool:
    """Whether a raster picture shows one colour only, or cannot be decoded."""
    try:
        with _opened(data) as picture:
            # With transparency: a drawing may differ from its background in that only.
            return picture.convert("RGBA").getcolors(1) is not None
    except Exception:  # noqa: BLE001
        return True


def dhash(data: bytes) -> str | None:
    """Deterministic 64-bit combined horizontal/vertical difference hash of a raster picture,
    returned as 16 lowercase hex digits, or None for blank or unreadable bytes."""
    try:
        with _opened(data) as picture:
            if picture.mode in ("RGBA", "LA") or (
                picture.mode == "P" and "transparency" in picture.info
            ):
                rgba = picture.convert("RGBA")
                backdrop = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                gray = Image.alpha_composite(backdrop, rgba).convert("L")
            else:
                gray = picture.convert("L")
            lo, hi = gray.getextrema()
            if lo == hi:
                return None
            # 32 horizontal gradient bits (9x4) + 32 vertical gradient bits (4x9) = 64 bits.
            # Combining both axes avoids collisions on purely horizontal or vertical gradients.
            horiz = list(gray.resize((9, 4), Image.Resampling.LANCZOS).getdata())
            vert = list(gray.resize((4, 9), Image.Resampling.LANCZOS).getdata())
            bits = 0
            for y in range(4):
                row = y * 9
                for x in range(8):
                    bits = (bits << 1) | int(horiz[row + x] > horiz[row + x + 1])
            for y in range(8):
                row = y * 4
                for x in range(4):
                    bits = (bits << 1) | int(vert[row + x] > vert[row + 4 + x])
            return f"{bits:016x}"
    except Exception:  # noqa: BLE001
        return None


def openable(data: bytes) -> tuple[bytes, str] | None:
    """(bytes, extension) of a raster picture as a session can open it, or None."""
    try:
        with _opened(data) as picture:
            kind = str(picture.format)
            if kind in _OPENED:
                return data, _OPENED[kind]
            out = io.BytesIO()
            picture.convert("RGBA").save(out, format="PNG")
            return out.getvalue(), "png"
    except Exception:  # noqa: BLE001
        return None


def for_reader(data: bytes) -> tuple[bytes, str]:
    """(bytes, format) of a raster picture as Docling takes a picture file."""
    with _opened(data) as picture:
        kind = str(picture.format)
        if kind in ("PNG", "JPEG", "TIFF", "BMP", "WEBP"):
            return data, kind.lower()
        out = io.BytesIO()
        picture.convert("RGBA").save(out, format="PNG")
        return out.getvalue(), "png"


def for_picture_api(data: bytes) -> tuple[bytes, str]:
    """Validate raster bytes and return an opaque RGB PNG (transparent PNG/GIF composited onto
    white) suitable for local CLIP and PaddleOCR-VL picture endpoints."""
    with _opened(data) as picture:
        has_alpha = (
            picture.mode in ("RGBA", "LA", "PA")
            or (picture.mode == "P" and "transparency" in picture.info)
            or "A" in picture.getbands()
        )
        if has_alpha:
            rgba = picture.convert("RGBA")
            backdrop = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            rgb = Image.alpha_composite(backdrop, rgba).convert("RGB")
        else:
            rgb = picture.convert("RGB")
        out = io.BytesIO()
        rgb.save(out, format="PNG")
        return out.getvalue(), "png"
