"""Photo preparation before OCR.

A phone photo of a receipt is rarely a clean scan: it is rotated, shot at an
angle, lit unevenly, folded and soft. Every step here degrades to the previous
image when a technique does not apply, and records what it did, so the UI can
tell the user what was corrected and what the photo simply does not contain.

OpenCV is optional. Without it orientation correction and resizing still run
and the rest is skipped.
"""
from __future__ import annotations

import io
import math
from dataclasses import dataclass, field

import numpy as np
from PIL import Image, ImageOps

try:  # OpenCV is strongly preferred but must never be a hard requirement.
    import cv2
except Exception:  # pragma: no cover - exercised only when cv2 is absent
    cv2 = None


# A receipt photo needs enough pixels per character for Tesseract. Below this
# the glyphs collapse; above it OCR gets slow without getting more accurate.
MIN_LONG_SIDE = 1600
MAX_LONG_SIDE = 2600
# Do not straighten a quadrilateral smaller than this share of the frame: it is
# usually a printed box or a shadow, not the receipt itself.
MIN_BOUNDARY_AREA = 0.25


@dataclass
class Prepared:
    """The image Tesseract should see, plus an account of what was done."""

    image: Image.Image
    variants: list[tuple[str, Image.Image]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    boundary: dict = field(default_factory=dict)
    crop: dict = field(default_factory=dict)

    @property
    def meta(self) -> dict:
        return {
            "notes": list(self.notes),
            "boundary": dict(self.boundary),
            "crop": dict(self.crop),
            "size": list(self.image.size),
        }


def open_image(data: bytes) -> tuple[Image.Image, list[str]]:
    """Decode an upload, honouring the EXIF orientation phones write."""
    notes: list[str] = []
    with Image.open(io.BytesIO(data)) as image:
        image.load()
        try:
            orientation = image.getexif().get(0x0112, 1)
        except Exception:  # pragma: no cover - exotic EXIF
            orientation = 1
        upright = ImageOps.exif_transpose(image)
        if orientation not in (1, None):
            notes.append("rotated upright from the camera's EXIF tag")
        return upright.convert("RGB"), notes


def _order_quad(points: np.ndarray) -> np.ndarray:
    """Clockwise order: top-left, top-right, bottom-right, bottom-left."""
    ordered = np.zeros((4, 2), dtype="float32")
    total = points.sum(axis=1)
    ordered[0] = points[np.argmin(total)]
    ordered[2] = points[np.argmax(total)]
    difference = np.diff(points, axis=1).ravel()
    ordered[1] = points[np.argmin(difference)]
    ordered[3] = points[np.argmax(difference)]
    return ordered


def find_receipt_quad(gray: np.ndarray) -> np.ndarray | None:
    """Largest four-sided contour that could be a receipt in the frame."""
    if cv2 is None:
        return None
    height, width = gray.shape[:2]
    scale = 1000.0 / max(height, width)
    if scale < 1:
        small = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    else:
        small = gray
    blur = cv2.GaussianBlur(small, (5, 5), 0)
    edges = cv2.Canny(blur, 50, 150)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))
    closed = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, kernel, iterations=2)

    contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    frame_area = float(small.shape[0] * small.shape[1])
    for contour in sorted(contours, key=cv2.contourArea, reverse=True)[:6]:
        area = cv2.contourArea(contour)
        if area < MIN_BOUNDARY_AREA * frame_area:
            break
        perimeter = cv2.arcLength(contour, True)
        approx = cv2.approxPolyDP(contour, 0.02 * perimeter, True)
        if len(approx) != 4 or not cv2.isContourConvex(approx):
            continue
        quad = _order_quad(approx.reshape(4, 2).astype("float32"))
        # Reject a quad that is essentially the whole frame: tilting it would
        # only clip real content.
        if area / frame_area > 0.985:
            continue
        return quad / scale if scale < 1 else quad
    return None


def warp_quad(gray: np.ndarray, quad: np.ndarray) -> np.ndarray:
    """Flatten a photographed receipt into a rectangle."""
    if cv2 is None:
        return gray
    (top_left, top_right, bottom_right, bottom_left) = quad
    width = int(max(
        np.linalg.norm(bottom_right - bottom_left),
        np.linalg.norm(top_right - top_left),
    ))
    height = int(max(
        np.linalg.norm(top_right - bottom_right),
        np.linalg.norm(top_left - bottom_left),
    ))
    if width < 80 or height < 80:
        return gray
    destination = np.array(
        [[0, 0], [width - 1, 0], [width - 1, height - 1], [0, height - 1]],
        dtype="float32",
    )
    matrix = cv2.getPerspectiveTransform(quad.astype("float32"), destination)
    return cv2.warpPerspective(
        gray, matrix, (width, height), flags=cv2.INTER_CUBIC, borderValue=255
    )


def estimate_skew(gray: np.ndarray) -> float:
    """Median angle of near-horizontal edges, capped to a sane range."""
    if cv2 is None:
        return 0.0
    edges = cv2.Canny(gray, 50, 150)
    min_length = max(60, gray.shape[1] // 4)
    lines = cv2.HoughLinesP(
        edges, 1, np.pi / 180, threshold=80,
        minLineLength=min_length, maxLineGap=20,
    )
    if lines is None:
        return 0.0
    angles = []
    for x1, y1, x2, y2 in np.asarray(lines).reshape(-1, 4):
        angle = math.degrees(math.atan2(y2 - y1, x2 - x1))
        if abs(angle) <= 15:
            angles.append(angle)
    if not angles:
        return 0.0
    return round(float(np.median(angles)), 2)


def rotate(gray: np.ndarray, angle: float) -> np.ndarray:
    if cv2 is None or abs(angle) < 0.4:
        return gray
    height, width = gray.shape[:2]
    matrix = cv2.getRotationMatrix2D((width / 2, height / 2), angle, 1.0)
    return cv2.warpAffine(
        gray, matrix, (width, height),
        flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE,
    )


def normalise_lighting(gray: np.ndarray) -> np.ndarray:
    """Divide out a blurred background: evens out shadows and phone flash."""
    if cv2 is None:
        return gray
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (35, 35))
    background = cv2.morphologyEx(gray, cv2.MORPH_CLOSE, kernel)
    background = cv2.GaussianBlur(background, (0, 0), 15)
    background = np.where(background == 0, 1, background).astype(np.uint8)
    return cv2.divide(gray, background, scale=255)


def enlarge(image: Image.Image, factor: float) -> Image.Image:
    """A bigger copy, for when the prepared size was not enough to read."""
    width, height = image.size
    return image.resize(
        (round(width * factor), round(height * factor)), Image.LANCZOS
    )


def _resize(gray: np.ndarray) -> tuple[np.ndarray, str | None]:
    if cv2 is None:
        return gray, None
    long_side = max(gray.shape[:2])
    if long_side > MAX_LONG_SIDE:
        factor = MAX_LONG_SIDE / float(long_side)
        return cv2.resize(gray, None, fx=factor, fy=factor, interpolation=cv2.INTER_AREA), \
            f"downscaled to {MAX_LONG_SIDE} px on the long side"
    if long_side < MIN_LONG_SIDE:
        factor = min(2.0, MIN_LONG_SIDE / float(long_side))
        return cv2.resize(gray, None, fx=factor, fy=factor, interpolation=cv2.INTER_CUBIC), \
            f"upscaled {factor:.1f}× so the print is large enough to read"
    return gray, None


def _enhance(gray: np.ndarray) -> np.ndarray:
    """Denoise, sharpen soft edges, then even out contrast.

    The unsharp step matters for phone photos: a slightly out-of-focus price
    keeps its decimal point often enough to change 178.00 into 17800 without
    it.
    """
    if cv2 is None:
        return gray
    denoised = cv2.fastNlMeansDenoising(gray, None, 6, 7, 21)
    soft = cv2.GaussianBlur(denoised, (0, 0), 2.0)
    sharpened = cv2.addWeighted(denoised, 1.5, soft, -0.5, 0)
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    return clahe.apply(sharpened)


def _variants(enhanced: np.ndarray) -> list[tuple[str, Image.Image]]:
    """Two binarisations plus the grey image, cheapest-first."""
    if cv2 is None:
        return [("grey", Image.fromarray(enhanced))]
    block = 31 if min(enhanced.shape[:2]) > 40 else 15
    adaptive = cv2.adaptiveThreshold(
        enhanced, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, block, 10
    )
    adaptive = cv2.medianBlur(adaptive, 3)
    _, otsu = cv2.threshold(enhanced, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    return [
        ("adaptive", Image.fromarray(adaptive)),
        ("otsu", Image.fromarray(otsu)),
        ("grey", Image.fromarray(enhanced)),
    ]


def _crop_flags(quad: np.ndarray | None, shape: tuple[int, int]) -> dict:
    """Which sides of the frame the receipt runs off, if it can be told."""
    flags = {"top": False, "bottom": False, "left": False, "right": False, "known": False}
    if quad is None:
        return flags
    height, width = shape[:2]
    margin = 0.02 * max(height, width)
    xs, ys = quad[:, 0], quad[:, 1]
    flags.update({
        "top": bool(ys.min() <= margin),
        "bottom": bool(ys.max() >= height - margin),
        "left": bool(xs.min() <= margin),
        "right": bool(xs.max() >= width - margin),
        "known": True,
    })
    return flags


def prepare(image: Image.Image) -> Prepared:
    """Correct a receipt photo and return the images Tesseract should try."""
    notes: list[str] = []
    rgb = image.convert("RGB")
    gray = np.array(rgb.convert("L"))

    if cv2 is None:
        prepared = Prepared(image=rgb, variants=[("grey", rgb)], notes=notes)
        prepared.crop = {"top": False, "bottom": False, "left": False,
                         "right": False, "known": False}
        return prepared

    quad = find_receipt_quad(gray)
    crop = _crop_flags(quad, gray.shape)
    if quad is not None:
        flat = warp_quad(gray, quad)
        if flat.shape != gray.shape:
            notes.append("straightened the receipt's perspective into a rectangle")
            gray = flat
            crop = _crop_flags(
                np.array([[0, 0], [flat.shape[1] - 1, 0],
                          [flat.shape[1] - 1, flat.shape[0] - 1],
                          [0, flat.shape[0] - 1]], dtype="float32"),
                flat.shape,
            )
    else:
        notes.append("receipt edges not separated from the background")

    gray, resize_note = _resize(gray)
    if resize_note:
        notes.append(resize_note)

    angle = estimate_skew(gray)
    if abs(angle) >= 0.4:
        # Rotating the wrong way doubles a tilt instead of removing it, so only
        # keep the correction when the paper actually comes out more level.
        candidate = rotate(gray, angle)
        residual = estimate_skew(candidate)
        if abs(residual) < abs(angle) - 0.2:
            gray = candidate
            notes.append(f"deskewed by {angle:+.1f}°")
        else:
            notes.append(
                f"left the {angle:+.1f}° tilt in place: straightening it made "
                "the print less level"
            )

    gray = normalise_lighting(gray)
    notes.append("flattened shadows and uneven light")
    gray = _enhance(gray)

    prepared = Prepared(
        image=Image.fromarray(gray),
        variants=_variants(gray),
        notes=notes,
        boundary={"found": quad is not None},
        crop=crop,
    )
    return prepared
