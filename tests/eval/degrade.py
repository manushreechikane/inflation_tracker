"""Synthetic degradations of a clean receipt, for the evaluation harness.

Each function is deterministic for a given seed, so two runs of the harness see
exactly the same pixels. The families are the ones a phone photo actually
produces: a smaller file, soft focus, a shadow, a tilt, a page shot at an angle,
rough JPEG compression, a crumpled fold, and a crop that loses an edge.
"""
from __future__ import annotations

import io

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFilter


def _seed(name: str, kind: str) -> int:
    digest = 0
    for character in f"{name}:{kind}":
        digest = (digest * 131 + ord(character)) % (2**32)
    return digest


def _resize_to_width(image: Image.Image, width: int) -> Image.Image:
    if image.width <= width:
        return image
    height = round(image.height * width / image.width)
    return image.resize((width, height), Image.LANCZOS)


def clean(image: Image.Image, name: str) -> Image.Image:
    return image.copy()


def downscale_300(image: Image.Image, name: str) -> Image.Image:
    return _resize_to_width(image, 300)


def downscale_400(image: Image.Image, name: str) -> Image.Image:
    return _resize_to_width(image, 400)


def downscale_800(image: Image.Image, name: str) -> Image.Image:
    return _resize_to_width(image, 800)


def blur(image: Image.Image, name: str) -> Image.Image:
    return image.filter(ImageFilter.GaussianBlur(1.4))


def shadow(image: Image.Image, name: str) -> Image.Image:
    array = np.asarray(image, dtype=np.float32)
    width, height = image.size
    ramp = np.linspace(1.0, 0.48, width, dtype=np.float32)[None, :, None]
    shaded = np.clip(array * ramp, 0, 255).astype(np.uint8)
    picture = Image.fromarray(shaded)
    draw = ImageDraw.Draw(picture)
    draw.line(
        [(0, int(height * 0.45)), (width, int(height * 0.52))],
        fill=(78, 78, 78), width=3,
    )
    return picture


def rotate_plus5(image: Image.Image, name: str) -> Image.Image:
    return image.rotate(-5.0, expand=True, fillcolor="white", resample=Image.BICUBIC)


def rotate_minus5(image: Image.Image, name: str) -> Image.Image:
    return image.rotate(5.0, expand=True, fillcolor="white", resample=Image.BICUBIC)


def perspective(image: Image.Image, name: str) -> Image.Image:
    array = np.asarray(image)
    height, width = array.shape[:2]
    source = np.float32([[0, 0], [width, 0], [width, height], [0, height]])
    target = np.float32([
        [width * 0.06, height * 0.03], [width * 0.97, 0.0],
        [width * 0.94, height * 0.97], [width * 0.02, height * 0.99],
    ])
    matrix = cv2.getPerspectiveTransform(source, target)
    warped = cv2.warpPerspective(array, matrix, (width, height), borderValue=(255, 255, 255))
    return Image.fromarray(warped)


def jpeg_quality_30(image: Image.Image, name: str) -> Image.Image:
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=30)
    buffer.seek(0)
    with Image.open(buffer) as decoded:
        return decoded.convert("RGB")


def elastic(image: Image.Image, name: str) -> Image.Image:
    """A smooth ripple, like a receipt lying on a crumpled bag."""
    rng = np.random.default_rng(_seed(name, "elastic"))
    array = np.asarray(image)
    height, width = array.shape[:2]
    xs, ys = np.meshgrid(np.arange(width), np.arange(height))
    amplitude = max(2.0, width / 90.0)
    wave_x = amplitude * np.sin(ys / 23.0 + rng.uniform(0, 6.28)) * np.sin(xs / 61.0)
    wave_y = amplitude * np.sin(xs / 29.0 + rng.uniform(0, 6.28)) * np.sin(ys / 47.0)
    warped = cv2.remap(
        array,
        (xs + wave_x).astype(np.float32),
        (ys + wave_y).astype(np.float32),
        interpolation=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_REPLICATE,
    )
    return Image.fromarray(warped)


def crop_top_30(image: Image.Image, name: str) -> Image.Image:
    return image.crop((0, int(image.height * 0.30), image.width, image.height))


def crop_bottom_30(image: Image.Image, name: str) -> Image.Image:
    return image.crop((0, 0, image.width, int(image.height * 0.70)))


DEGRADATIONS = {
    "clean": clean,
    "downscale_300": downscale_300,
    "downscale_400": downscale_400,
    "downscale_800": downscale_800,
    "blur": blur,
    "shadow": shadow,
    "rotate_plus5": rotate_plus5,
    "rotate_minus5": rotate_minus5,
    "perspective": perspective,
    "jpeg30": jpeg_quality_30,
    "elastic": elastic,
    "crop_top_30": crop_top_30,
    "crop_bottom_30": crop_bottom_30,
}

# Conditions where the truth itself changes because the paper is cut off.
TRUNCATED = {"crop_top_30", "crop_bottom_30"}


def apply(kind: str, image: Image.Image, name: str) -> Image.Image:
    return DEGRADATIONS[kind](image, name)


def encoded(image: Image.Image, quality: int = 85) -> bytes:
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, format="JPEG", quality=quality)
    return buffer.getvalue()
