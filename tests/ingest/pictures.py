"""Real small pictures, drawn on the spot. Invented content only."""
from __future__ import annotations

import io

from PIL import Image, ImageDraw


def image(colour: tuple[int, int, int] = (200, 30, 30), size: tuple[int, int] = (120, 80),
          fmt: str = "PNG") -> bytes:
    out = io.BytesIO()
    picture = Image.new("RGB", size, colour)
    # A corner of another colour, so that two pictures of one colour and size can still differ.
    picture.putpixel((0, 0), (colour[2], colour[0], colour[1]))
    picture.save(out, format=fmt)
    return out.getvalue()


def transparent(outline: bool, size: tuple[int, int] = (600, 300)) -> bytes:
    """A wholly transparent background, with or without a black rectangle drawn on it."""
    out = io.BytesIO()
    picture = Image.new("RGBA", size, (0, 0, 0, 0))
    if outline:
        ImageDraw.Draw(picture).rectangle((20, 20, size[0] - 20, size[1] - 20),
                                          outline=(0, 0, 0, 255))
    picture.save(out, format="PNG")
    return out.getvalue()


RED, GREEN, BLUE = image((200, 30, 30)), image((30, 200, 30)), image((30, 30, 200))
