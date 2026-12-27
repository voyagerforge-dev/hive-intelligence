"""An uploaded picture as the RGB image every model reads."""

from __future__ import annotations

import io

from PIL import Image, UnidentifiedImageError


class BadPicture(ValueError):
    pass


def decode(data: bytes) -> Image.Image:
    """The picture on white: a transparent PNG or GIF read as RGB alone turns its clear
    background black, which CLIP and the OCR read as part of the picture."""
    try:
        with Image.open(io.BytesIO(data)) as opened:
            opened.seek(0)
            image = opened.convert("RGBA")
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as error:
        raise BadPicture(f"not a picture this service reads: {error}") from error
    white = Image.new("RGBA", image.size, (255, 255, 255, 255))
    return Image.alpha_composite(white, image).convert("RGB")
