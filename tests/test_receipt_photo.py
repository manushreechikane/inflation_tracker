"""The real photo, through the real pipeline, against the printed paper.

Kept apart from the typed-transcription cases in ``test_failure_modes.py``:
those prove the parser's rules on text, this proves that the pixels survive
preprocessing and Tesseract well enough for the parser to meet the paper. A
transcription can never catch a preprocessing fault, so a green run of the
typed tests says nothing about this file.

The fixture is a photograph, not a rendering, so it is not in the repo's
generated set: ``whole_foods_01.jpg`` (400x1026) with its hand-checked ground
truth beside it in ``whole_foods_01.expected.json``. When the JPEG is not
checked out the test skips with that path in the reason rather than passing.
"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest

from config import settings
from modules.receipt_processing.receipt_processor import parse_receipt_images

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "receipts"
IMAGE = FIXTURE_DIR / "whole_foods_01.jpg"
EXPECTED = FIXTURE_DIR / "whole_foods_01.expected.json"

TESSERACT_AVAILABLE = bool(settings.TESSERACT_CMD) or shutil.which("tesseract") is not None

pytestmark = [
    pytest.mark.skipif(
        not IMAGE.exists(),
        reason=f"photo fixture not present: {IMAGE.relative_to(IMAGE.parents[2])}",
    ),
    pytest.mark.skipif(not TESSERACT_AVAILABLE, reason="Tesseract is not installed"),
]


def _truth() -> dict:
    return json.loads(EXPECTED.read_text())


def _normalise(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _read() -> dict:
    return parse_receipt_images([(IMAGE.name, IMAGE.read_bytes())])


def test_the_photo_reads_the_paper_it_shows():
    parsed = _read()
    truth = _truth()

    assert parsed["store_name"] == truth["store_name"]
    # The date band is blurred out on the paper, so blank is the correct
    # reading: it is asked for, never filled with the day of the scan.
    assert parsed["purchase_date"] is None
    assert parsed["sections"]["date"]["status"] == "absent"

    assert len(parsed["items"]) == truth["sold_items"]
    assert (parsed["subtotal"], parsed["tax_total"], parsed["discount_total"],
            parsed["receipt_total"]) == (
        truth["subtotal"], truth["tax_total"], truth["discount_total"],
        truth["receipt_total"],
    )
    assert parsed["total_strength"] == "explicit"
    assert parsed["validation"]["ok"] is True


def test_the_photo_reads_all_four_product_prices():
    parsed = _read()
    truth = _truth()
    read = sorted(item["ocr_total_price"] for item in parsed["items"])
    printed = sorted(item["price"] for item in truth["items"])
    assert read == printed, f"prices read {read}, printed on the paper {printed}"
    assert parsed["items_total"] == truth["subtotal"]


def test_the_photo_reads_the_product_names_not_the_promo_and_tax_lines():
    """The receipt prints an offer under the tea and a tax breakdown below the
    total; neither is a product, and the two tax lines are one figure."""
    parsed = _read()
    truth = _truth()
    names_read = [_normalise(item["ocr_product_name"]) for item in parsed["items"]]
    for expected in truth["items"]:
        wanted = _normalise(expected["name"])
        assert any(
            wanted == read
            or wanted in read
            or read in wanted
            or len(set(wanted.split()) & set(read.split())) >= 2
            for read in names_read
        ), f"{expected['name']!r} was not read; names read: {names_read}"
    assert not any("for" == name or name.startswith("2 for") for name in names_read)
    assert not any("sales" in name for name in names_read)


def test_the_photo_is_not_saved_with_a_made_up_total_or_date():
    parsed = _read()
    assert "total" not in parsed["review_fields"]
    assert parsed["review_fields"] == ["date"]
