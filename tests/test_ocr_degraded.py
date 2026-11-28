"""OCR on photographs that behave like phone photos.

Each case degrades a rendered sample receipt the way a real photo does: soft
focus, tilt, uneven light, a fold, a page shot at an angle, or a crop that
loses the total. The test asserts what must survive and, for crops, that
nothing is invented.

Skipped where Tesseract is not installed.
"""
import io
import shutil

import cv2
import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFilter

from modules.receipt_processing.receipt_processor import parse_receipt_images
from modules.receipt_processing.sample_receipts import render_sample

requires_tesseract = pytest.mark.skipif(
    shutil.which("tesseract") is None and not shutil.which("tesseract.exe"),
    reason="Tesseract is not installed",
)

pytestmark = requires_tesseract


@pytest.fixture(scope="module")
def receipt() -> Image.Image:
    return Image.open(io.BytesIO(render_sample("monthly-shop"))).convert("RGB")


def _photo(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=80)
    return buffer.getvalue()


def _read(image: Image.Image) -> dict:
    return parse_receipt_images([("photo.jpg", _photo(image))])


def test_a_complete_photo_is_read_in_full(receipt):
    parsed = _read(receipt)
    assert parsed["purchase_date"] is not None
    assert parsed["store_name"] == "More Supermarket"
    assert len(parsed["items"]) == 7
    assert parsed["subtotal"] == 1881.0
    assert parsed["receipt_total"] == 1850.0
    assert parsed["missing"] == []


def test_a_soft_focus_photo_still_reads_the_prices_and_total(receipt):
    parsed = _read(receipt.filter(ImageFilter.GaussianBlur(1.6)))
    assert parsed["receipt_total"] == 1850.0
    assert parsed["items_total"] == 1881.0
    assert parsed["purchase_date"] is not None


def test_a_tilted_photo_is_deskewed(receipt):
    tilted = receipt.rotate(-5.0, expand=True, fillcolor="white", resample=Image.BICUBIC)
    parsed = _read(tilted)
    assert parsed["receipt_total"] == 1850.0
    assert len(parsed["items"]) == 7


def test_a_shadow_and_a_fold_do_not_break_the_lines(receipt):
    array = np.array(receipt).astype(np.float32)
    width, height = receipt.size
    array = array * np.linspace(1.0, 0.45, width)[None, :, None]
    folded = Image.fromarray(np.clip(array, 0, 255).astype(np.uint8))
    ImageDraw.Draw(folded).line(
        [(0, int(height * 0.42)), (width, int(height * 0.48))], fill=(80, 80, 80), width=3
    )
    parsed = _read(folded)
    assert parsed["receipt_total"] == 1850.0
    assert len(parsed["items"]) >= 6


def test_a_photo_shot_at_an_angle_is_flattened(receipt):
    array = np.array(receipt)
    width, height = receipt.size
    source = np.float32([[0, 0], [width, 0], [width, height], [0, height]])
    target = np.float32([
        [width * 0.06, height * 0.03], [width * 0.97, 0],
        [width * 0.94, height * 0.97], [width * 0.02, height * 0.99],
    ])
    matrix = cv2.getPerspectiveTransform(source, target)
    warped = Image.fromarray(
        cv2.warpPerspective(array, matrix, (width, height), borderValue=(255, 255, 255))
    )
    parsed = _read(warped)
    assert parsed["receipt_total"] == 1850.0
    assert parsed["items_total"] == 1881.0


def test_a_cropped_bottom_reports_the_total_as_missing(receipt):
    width, height = receipt.size
    cropped = receipt.crop((0, 0, width, int(height * 0.66)))
    parsed = _read(cropped)
    assert parsed["receipt_total"] is None
    assert parsed["items_total"] > 0
    assert "total" in parsed["missing"] or "total" in parsed["unclear"]
    assert parsed["validation"]["needs_confirmation"] is True
    assert all(item["ocr_total_price"] > 0 for item in parsed["items"])


def test_a_cropped_top_does_not_invent_a_date_or_a_shop(receipt):
    width, height = receipt.size
    cropped = receipt.crop((0, int(height * 0.14), width, height))
    parsed = _read(cropped)
    assert parsed["purchase_date"] is None
    assert parsed["store_name"] in (None, "")
    assert "date" in parsed["missing"]
    assert parsed["receipt_total"] == 1850.0


def test_two_crops_of_one_receipt_merge_without_duplicates(receipt):
    width, height = receipt.size
    top = receipt.crop((0, 0, width, int(height * 0.63)))
    bottom = receipt.crop((0, int(height * 0.55), width, height))
    parsed = parse_receipt_images([
        ("top.jpg", _photo(top)),
        ("bottom.jpg", _photo(bottom)),
    ])
    assert parsed["photo_count"] == 2
    assert parsed["receipt_total"] == 1850.0
    assert len(parsed["items"]) == 7
    names = [item["ocr_product_name"] for item in parsed["items"]]
    assert len(names) == len(set(names))
    duplicates = [check for check in parsed["validation"]["checks"]
                  if check["id"] == "duplicates"]
    assert not duplicates
