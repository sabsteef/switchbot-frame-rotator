"""Turning an uploaded photo into the image the frame shows, with the user's edits."""

from __future__ import annotations

import io
import math
from typing import Literal

from PIL import Image, ImageEnhance, ImageOps
from pydantic import BaseModel, Field

MAX_ORIGINAL_SIDE = 3200  # keep enough detail to re-crop, not the full 48 MP
ORIGINAL_QUALITY = 92
THUMB_SIDE = 480
PREVIEW_SIDE = 900
JPEG_STEPS = (92, 88, 84, 80, 75, 70, 65, 60, 50, 40)

# Clockwise, as shown in the app.
_ROTATE = {90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180, 270: Image.Transpose.ROTATE_90}


class Edits(BaseModel):
    rotate: Literal[0, 90, 180, 270] = 0
    brightness: int = Field(0, ge=-60, le=60)  # percent
    contrast: int = Field(0, ge=-60, le=60)
    saturation: int = Field(0, ge=-100, le=100)
    bw: bool = False
    fit: Literal["fill", "fit"] | None = None  # None = FIT_MODE from .env
    focus_x: float = Field(0.5, ge=0, le=1)  # crop position when filling: 0 = left edge, 1 = right edge
    focus_y: float = Field(0.5, ge=0, le=1)  # 0 = top, 1 = bottom
    zoom: float = Field(1.0, ge=1, le=4)  # 1 = largest crop that fits; 2 = half as wide
    angle: float = Field(0.0, ge=-15, le=15)  # fine rotation in degrees, clockwise, to straighten


def open_upload(raw: bytes) -> Image.Image:
    """Decode an upload (JPEG/PNG/HEIC...), upright and RGB, at most MAX_ORIGINAL_SIDE.

    Shrink first, then turn and convert: a 48 MP photo is ~145 MB per full-size copy,
    and the container has 1 GB (HEIC cannot decode smaller).
    """
    try:
        im = Image.open(io.BytesIO(raw))
        orientation = im.getexif().get(0x0112)
        scale = MAX_ORIGINAL_SIDE / max(im.size)
        if scale < 1:  # JPEG only: decode at 1/2, 1/4 or 1/8 size, still at least the target
            im.draft("RGB", (int(im.width * scale), int(im.height * scale)))
        if im.mode not in ("RGB", "L", "RGBA", "CMYK"):
            im = im.convert("RGB")
        im.thumbnail((MAX_ORIGINAL_SIDE, MAX_ORIGINAL_SIDE), Image.LANCZOS)
        im = ImageOps.exif_transpose(im) if orientation else im
        return im.convert("RGB")
    except Exception as err:  # Pillow raises many types for bad input
        raise ValueError("Geen geldige afbeelding") from err


def to_jpeg(im: Image.Image, quality: int = ORIGINAL_QUALITY) -> bytes:
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def _factor(percent: int) -> float:
    return 1 + percent / 100


def crop_box(width: int, height: int, ratio: float, edits: Edits) -> tuple[int, int, int, int]:
    """The part of a (rotated) photo that fills a panel of aspect `ratio` (w/h).

    Same rule as the app's drag frame: the largest box of that ratio, shrunk by zoom,
    placed by focus (0 = against the left/top edge, 1 = against the right/bottom edge).
    """
    if width / height > ratio:
        crop_w, crop_h = height * ratio, float(height)
    else:
        crop_w, crop_h = float(width), width / ratio
    crop_w, crop_h = crop_w / edits.zoom, crop_h / edits.zoom
    left = (width - crop_w) * edits.focus_x
    top = (height - crop_h) * edits.focus_y
    return round(left), round(top), round(left + crop_w), round(top + crop_h)


def inscribed_size(width: float, height: float, degrees: float) -> tuple[float, float]:
    """Largest upright rectangle inside a width x height image turned by `degrees`.

    Cropping to it removes the empty corners that turning an image leaves.
    """
    a = math.radians(abs(degrees))
    if a == 0:
        return width, height
    sin_a, cos_a = math.sin(a), math.cos(a)
    long_side, short_side = max(width, height), min(width, height)
    if short_side <= 2 * sin_a * cos_a * long_side:
        x = short_side / 2
        return (x / sin_a, x / cos_a) if width >= height else (x / cos_a, x / sin_a)
    cos_2a = cos_a * cos_a - sin_a * sin_a
    return (width * cos_a - height * sin_a) / cos_2a, (height * cos_a - width * sin_a) / cos_2a


def _rotated(im: Image.Image, edits: Edits) -> Image.Image:
    out = im.transpose(_ROTATE[edits.rotate]) if edits.rotate else im
    if not edits.angle:
        return out
    turned = out.rotate(-edits.angle, Image.BICUBIC, expand=True)  # Pillow turns anticlockwise
    keep_w, keep_h = inscribed_size(out.width, out.height, edits.angle)
    left, top = (turned.width - keep_w) / 2, (turned.height - keep_h) / 2
    # One pixel extra inwards so no blended edge pixel survives.
    return turned.crop((math.ceil(left) + 1, math.ceil(top) + 1,
                        math.floor(left + keep_w) - 1, math.floor(top + keep_h) - 1))


def render(im: Image.Image, edits: Edits, size: tuple[int, int], default_fit: str) -> Image.Image:
    """Apply edits and fit the photo to `size` (the frame's panel or a preview of it)."""
    out = _rotated(im, edits)
    if (edits.fit or default_fit) == "fit":
        out = ImageOps.pad(out, size, Image.LANCZOS, color="white")
    else:
        box = crop_box(out.width, out.height, size[0] / size[1], edits)
        out = out.resize(size, Image.LANCZOS, box=box)
    return _tone(out, edits)


def render_whole(im: Image.Image, edits: Edits, max_side: int) -> Image.Image:
    """The whole rotated photo with colour edits, uncropped: what the app's drag frame sits on."""
    out = _rotated(im, edits).copy()
    out.thumbnail((max_side, max_side), Image.LANCZOS)
    return _tone(out, edits)


def _tone(out: Image.Image, edits: Edits) -> Image.Image:
    if edits.brightness:
        out = ImageEnhance.Brightness(out).enhance(_factor(edits.brightness))
    if edits.contrast:
        out = ImageEnhance.Contrast(out).enhance(_factor(edits.contrast))
    if edits.bw:
        out = ImageOps.grayscale(out).convert("RGB")
    elif edits.saturation:
        out = ImageEnhance.Color(out).enhance(_factor(edits.saturation))
    return out


def frame_jpeg(im: Image.Image, max_bytes: int) -> bytes:
    """Smallest-loss JPEG under max_bytes (SwitchBot refuses uploads above ~650 KB)."""
    for q in JPEG_STEPS:
        data = to_jpeg(im, q)
        if len(data) <= max_bytes:
            return data
    raise ValueError("Kan beeld niet klein genoeg maken")


def thumbnail(im: Image.Image) -> bytes:
    small = im.copy()
    small.thumbnail((THUMB_SIDE, THUMB_SIDE))
    return to_jpeg(small, 80)


def preview_size(size: tuple[int, int]) -> tuple[int, int]:
    scale = PREVIEW_SIDE / max(size)
    return round(size[0] * scale), round(size[1] * scale)
