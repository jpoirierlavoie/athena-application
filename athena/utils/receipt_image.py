"""Shrink photographed receipts for MCP image responses (sole Pillow caller).

Reads ≤ ``MAX_RECEIPT_SIZE`` in memory and returns a downscaled JPEG
(≤ :data:`OUTPUT_MAX_BYTES`) without exposing storage links or original bytes.
Pillow boundary:
  1. Caller ensures sniffed/stored type is ``image/jpeg`` or ``image/png``.
  2. ``utils/image_header`` validates baseline/progressive Huffman JPEG or PNG
     headers against :data:`MAX_SIDE` and pixel caps before decoding.
  3. ``Image.open(..., formats=("JPEG", "PNG"))`` blocks all other codecs.
  4. JPEGs decode via ``draft()``, apply EXIF orientation, resize to
     :data:`LONG_SIDE`, and re-encode (quality 80, then 60).

Pure (no Flask, no models). Refusals raise :class:`ImageRefused` with a
machine-stable ``reason`` mapped to French by callers.
"""

from __future__ import annotations

import io
from dataclasses import dataclass

from utils import image_header

#: Claude's own reading size (the long side it scales an image to).
LONG_SIDE = 1568
#: No side of an accepted photo is longer (a 50 MP camera is ~8 200 px).
MAX_SIDE = 12_000
#: Pixels: a JPEG decodes reduced (draft), a PNG whole — hence two caps. A
#: JPEG ``draft()`` cannot reduce is held to the whole-decode cap too.
JPEG_MAX_PIXELS = 50_000_000
FULL_DECODE_MAX_PIXELS = 16_000_000
#: The reduced JPEG's ceiling: base64 grows it by a third, and the answer
#: must stay under claude.ai's reported ~1 MB with its text beside it.
OUTPUT_MAX_BYTES = 700 * 1024
QUALITIES = (80, 60)

REASON_UNSUPPORTED = "image_unsupported"
REASON_TOO_LARGE = "image_too_large"
REASON_INVALID = "image_invalid"


class ImageRefused(Exception):
    """The photo cannot be handed to Claude; ``reason`` says why."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class PreparedImage:
    data: bytes            # a JPEG
    mime_type: str         # "image/jpeg"
    width: int
    height: int
    source_width: int
    source_height: int


def _fit(width: int, height: int, long_side: int) -> tuple[int, int]:
    """*width* × *height* scaled down to fit *long_side* (never up)."""
    scale = min(1.0, long_side / max(width, height))
    return max(1, round(width * scale)), max(1, round(height * scale))


def prepare_for_claude(data: bytes, mime_type: str) -> PreparedImage:
    """A reduced JPEG of the receipt photo *data* (stored as *mime_type*),
    or :class:`ImageRefused`. See the module docstring for every bound."""
    info = image_header.image_info(data, mime_type)
    if info is None:
        raise ImageRefused(REASON_UNSUPPORTED)
    pixels = info.width * info.height
    cap = (JPEG_MAX_PIXELS if info.format == image_header.JPEG
           else FULL_DECODE_MAX_PIXELS)
    if info.width > MAX_SIDE or info.height > MAX_SIDE or pixels > cap:
        raise ImageRefused(REASON_TOO_LARGE)

    # Imported here, so that only this call — never an import of the module
    # — puts Pillow's decoders to work.
    from PIL import Image, ImageOps

    try:
        with Image.open(io.BytesIO(data), formats=(info.format,)) as img:
            if img.size != (info.width, info.height):
                raise ImageRefused(REASON_INVALID)   # the header lied
            if info.format == image_header.JPEG:
                drafted = img.draft("RGB", _fit(info.width, info.height,
                                                LONG_SIDE))
                if drafted is None and pixels > FULL_DECODE_MAX_PIXELS:
                    raise ImageRefused(REASON_TOO_LARGE)
            picture = ImageOps.exif_transpose(img)
            picture.thumbnail((LONG_SIDE, LONG_SIDE))
            picture = _as_rgb(picture, Image)
            for quality in QUALITIES:
                out = io.BytesIO()
                picture.save(out, "JPEG", quality=quality, optimize=True)
                if out.tell() <= OUTPUT_MAX_BYTES:
                    return PreparedImage(
                        out.getvalue(), "image/jpeg", picture.width,
                        picture.height, info.width, info.height,
                    )
    except ImageRefused:
        raise
    except Exception as exc:   # every decoder error, the bomb guard's too
        raise ImageRefused(REASON_INVALID) from exc
    raise ImageRefused(REASON_TOO_LARGE)


def _as_rgb(picture, Image):
    """RGB for the JPEG encoder: transparency flattened onto white."""
    if picture.mode == "RGB":
        return picture
    if picture.mode in ("RGBA", "LA") or (
            picture.mode == "P" and "transparency" in picture.info):
        rgba = picture.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, (255, 255, 255))
        canvas.paste(rgba, mask=rgba.getchannel("A"))
        return canvas
    return picture.convert("RGB")
