"""Whole layouts, not just text: sections, columns, coupons and payments.

The first fixture is the Whole Foods receipt this file exists for: a header
full of numbers, four products with tax class letters, a subtotal, a tax, a
card payment and a tax summary that restates the tax. The others are different
shops: coupons printed between products, a code/description/amount table with a
wrapped description, and crops that lose parts of the paper.

Nothing here is special-cased in the parser; the tests only describe the paper.
"""
import io
import shutil
from datetime import date

import cv2
import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFilter

from modules.receipt_processing.receipt_processor import (
    OcrLine,
    classify_line,
    parse_receipt,
    parse_receipt_images,
    parse_receipt_lines,
    segment_lines,
)
from tests.receipt_fixtures import EXPECTED, render_layout

requires_tesseract = pytest.mark.skipif(
    shutil.which("tesseract") is None and not shutil.which("tesseract.exe"),
    reason="Tesseract is not installed",
)

WHOLE_FOODS_TEXT = """WHOLE FOODS MARKET
1550 N KINGSBURY ST
CHICAGO IL 60642
(312) 587-0648
STORE #10245
DATE 11/22/26 TIME 10:42 AM
MEMBER 4055 1182 9931 TERM 004
ORG BABY CARROTS 3.29 B
JALAPENO HUMMUS 2.59 B
SWEETFIRE BEETS 4.99 B
YOGI DETOX TEA 3.00 B
ITEMS SOLD 4
SUBTOTAL 13.87
TAX 0.29
TOTAL 14.16
XXXXXXXXXXXX1234 VISA 14.16
CHANGE DUE 0.00
TAX SUMMARY
B 13.87 0.29
TOTAL TAX 0.29
THANK YOU FOR SHOPPING
"""


# --------------------------------------------------------------------------- #
# The Whole Foods receipt
# --------------------------------------------------------------------------- #

def test_the_header_is_never_read_as_purchases():
    parsed = parse_receipt(WHOLE_FOODS_TEXT)
    assert [item["ocr_product_name"] for item in parsed["items"]] == [
        "ORG BABY CARROTS", "JALAPENO HUMMUS", "SWEETFIRE BEETS", "YOGI DETOX TEA",
    ]
    assert [item["ocr_total_price"] for item in parsed["items"]] == [3.29, 2.59, 4.99, 3.00]


def test_subtotal_tax_and_total_are_three_separate_figures():
    parsed = parse_receipt(WHOLE_FOODS_TEXT)
    assert parsed["subtotal"] == 13.87
    assert parsed["tax_total"] == 0.29
    assert parsed["receipt_total"] == 14.16


def test_a_tax_summary_does_not_add_a_second_tax():
    parsed = parse_receipt(WHOLE_FOODS_TEXT)
    # "TAX 0.29" and "TOTAL TAX 0.29" are the same money, said twice.
    assert parsed["tax_total"] == 0.29
    assert parsed["validation"]["ok"] is True
    assert parsed["line_item_gap"] == 0


def test_the_lines_and_the_bill_reconcile():
    parsed = parse_receipt(WHOLE_FOODS_TEXT)
    assert parsed["items_total"] == 13.87
    assert parsed["validation"]["needs_confirmation"] is False
    assert parsed["confidence"]["total"]["level"] == "high"


def test_every_kind_of_line_gets_its_own_role():
    parsed = parse_receipt(WHOLE_FOODS_TEXT)
    roles = {entry["text"]: entry["role"] for entry in parsed["line_roles"]}
    assert roles["ORG BABY CARROTS 3.29 B"] == "item"
    assert roles["SUBTOTAL 13.87"] == "subtotal"
    assert roles["TAX 0.29"] == "tax"
    assert roles["TOTAL 14.16"] == "total"
    assert roles["XXXXXXXXXXXX1234 VISA 14.16"] == "tender"
    assert roles["TAX SUMMARY"] == "tax_summary"
    assert roles["TOTAL TAX 0.29"] == "tax_total"
    assert roles["ITEMS SOLD 4"] == "count"
    assert roles["STORE #10245"] == "meta"
    assert roles["1550 N KINGSBURY ST"] == "text"


def test_store_and_date_come_from_the_header_only():
    parsed = parse_receipt(WHOLE_FOODS_TEXT)
    assert parsed["store_name"] == "WHOLE FOODS MARKET"
    assert parsed["purchase_date"] == date(2026, 11, 22)
    assert parsed["sections"]["payment"]["status"] == "ok"
    assert parsed["sections"]["tax summary"]["status"] == "ok"


def test_the_receipt_is_cut_into_sections_at_the_right_lines():
    lines = [OcrLine(text) for text in WHOLE_FOODS_TEXT.splitlines() if text.strip()]
    regions = segment_lines(lines)
    header = [lines[index].text for index in regions["header"]]
    assert header[0] == "WHOLE FOODS MARKET"
    assert not any("CARROTS" in text for text in header)
    region_texts = [lines[index].text for index in regions["items"]]
    assert region_texts[0].startswith("ORG BABY CARROTS")
    assert any(text.startswith("YOGI DETOX TEA") for text in region_texts)
    assert not any(text.startswith("SUBTOTAL") for text in region_texts)
    assert lines[regions["summary"][0]].text.startswith("SUBTOTAL")


# --------------------------------------------------------------------------- #
# Other shops, other paper
# --------------------------------------------------------------------------- #

def test_a_coupon_between_products_is_not_a_product_and_is_counted_once():
    text = """CORNER SHOP
MILK 2.00
COUPON -0.25
BREAD 3.00
SUBTOTAL 5.00
DISCOUNT 0.25
TOTAL 4.75
"""
    parsed = parse_receipt(text)
    assert [item["ocr_product_name"] for item in parsed["items"]] == ["MILK", "BREAD"]
    assert parsed["discount_total"] == 0.25
    assert parsed["receipt_total"] == 4.75
    assert parsed["validation"]["ok"] is True


def test_item_tax_rates_are_summed_but_a_tax_restatement_is_not():
    text = """SHOP
RICE 10.00
CGST 5% 0.25
SGST 5% 0.25
TOTAL TAX 0.50
TOTAL 10.50
"""
    parsed = parse_receipt(text)
    assert parsed["tax_total"] == 0.50
    assert parsed["receipt_total"] == 10.50
    assert [item["ocr_product_name"] for item in parsed["items"]] == ["RICE"]


def test_a_price_printed_below_its_name_is_paired_with_it():
    lines = [
        OcrLine("CORNER SHOP"),
        OcrLine("SOURDOUGH LOAF"),
        OcrLine("4.50"),
        OcrLine("OAT MILK"),
        OcrLine("2.10"),
        OcrLine("TOTAL 6.60"),
    ]
    parsed = parse_receipt_lines(lines)
    assert [(item["ocr_product_name"], item["ocr_total_price"]) for item in parsed["items"]] == [
        ("SOURDOUGH LOAF", 4.50), ("OAT MILK", 2.10),
    ]
    assert parsed["receipt_total"] == 6.60


def test_a_table_row_of_money_is_not_a_product():
    text = """SHOP
MILK 2.00
TAX SUMMARY
RATE TAXABLE TAX
5% 2.00 0.10
TOTAL 2.10
"""
    parsed = parse_receipt(text)
    assert [item["ocr_product_name"] for item in parsed["items"]] == ["MILK"]
    roles = {entry["text"]: entry["role"] for entry in parsed["line_roles"]}
    assert roles["5% 2.00 0.10"] == "tax_summary"


def test_a_subtotal_printed_after_discounts_still_reconciles():
    text = """SHOP
MILK 5.00
BREAD 5.00
DISCOUNT 1.00
SUBTOTAL 9.00
TAX 0.72
TOTAL 9.72
"""
    parsed = parse_receipt(text)
    assert parsed["items_total"] == 10.0
    assert parsed["subtotal"] == 9.0
    assert parsed["validation"]["ok"] is True


def test_an_unreadable_total_asks_for_a_correction_instead_of_guessing():
    text = WHOLE_FOODS_TEXT.replace("TOTAL 14.16", "TOTAL")
    parsed = parse_receipt(text)
    assert parsed["receipt_total"] is None
    assert parsed["sections"]["total"]["status"] == "unreadable"
    assert parsed["validation"]["needs_confirmation"] is True


def test_a_missing_tax_summary_is_reported_as_absent_not_unclear():
    text = """SHOP
MILK 2.00
TOTAL 2.00
"""
    parsed = parse_receipt(text)
    assert parsed["sections"]["tax summary"]["status"] == "absent"
    assert parsed["sections"]["payment"]["status"] == "absent"
    assert parsed["receipt_total"] == 2.0


# --------------------------------------------------------------------------- #
# Photographs of those layouts
# --------------------------------------------------------------------------- #

@pytest.fixture(scope="module")
def whole_foods_photo() -> Image.Image:
    return Image.open(io.BytesIO(render_layout("whole-foods"))).convert("RGB")


def _photo(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=78)
    return buffer.getvalue()


def _read(image: Image.Image) -> dict:
    return parse_receipt_images([("whole-foods.jpg", _photo(image))])


@requires_tesseract
def test_the_whole_foods_photo_reads_every_product_and_the_total(whole_foods_photo):
    parsed = _read(whole_foods_photo)
    expected = EXPECTED["whole-foods"]
    assert parsed["store_name"] == expected["store"]
    assert parsed["purchase_date"] == date(*expected["date"])
    assert {item["ocr_product_name"]: item["ocr_total_price"] for item in parsed["items"]} == expected["items"]
    assert parsed["subtotal"] == expected["subtotal"]
    assert parsed["tax_total"] == expected["tax"]
    assert parsed["receipt_total"] == expected["total"]
    assert parsed["validation"]["ok"] is True


@requires_tesseract
def test_no_address_phone_number_or_store_number_becomes_a_product(whole_foods_photo):
    parsed = _read(whole_foods_photo)
    names = [item["ocr_product_name"].lower() for item in parsed["items"]]
    for junk in ("chicago", "store", "member", "king sbury", "items sold"):
        assert not any(junk in name for name in names), junk


@requires_tesseract
def test_a_soft_focus_photo_keeps_the_arithmetic(whole_foods_photo):
    parsed = _read(whole_foods_photo.filter(ImageFilter.GaussianBlur(1.3)))
    assert parsed["receipt_total"] == 14.16
    assert parsed["tax_total"] == 0.29
    assert len(parsed["items"]) == 4


@requires_tesseract
def test_a_tilted_photo_of_this_layout_is_still_read(whole_foods_photo):
    tilted = whole_foods_photo.rotate(-6.0, expand=True, fillcolor="white", resample=Image.BICUBIC)
    parsed = _read(tilted)
    assert len(parsed["items"]) == 4
    assert parsed["receipt_total"] == 14.16


@requires_tesseract
def test_a_shadow_across_the_paper_does_not_add_lines(whole_foods_photo):
    array = np.array(whole_foods_photo).astype(np.float32)
    width, height = whole_foods_photo.size
    array = array * np.linspace(1.0, 0.5, width)[None, :, None]
    dark = Image.fromarray(np.clip(array, 0, 255).astype(np.uint8))
    ImageDraw.Draw(dark).line([(0, int(height * 0.45)), (width, int(height * 0.5))],
                              fill=(70, 70, 70), width=3)
    parsed = _read(dark)
    assert parsed["receipt_total"] == 14.16
    assert all("carrot" in item["ocr_product_name"].lower()
               or "hummus" in item["ocr_product_name"].lower()
               or "beet" in item["ocr_product_name"].lower()
               or "tea" in item["ocr_product_name"].lower()
               for item in parsed["items"])


@requires_tesseract
def test_a_photo_shot_at_an_angle_is_flattened(whole_foods_photo):
    width, height = whole_foods_photo.size
    source = np.float32([[0, 0], [width, 0], [width, height], [0, height]])
    target = np.float32([
        [width * 0.07, height * 0.03], [width * 0.97, 0],
        [width * 0.93, height * 0.96], [width * 0.03, height * 0.99],
    ])
    warped = Image.fromarray(cv2.warpPerspective(
        np.array(whole_foods_photo), cv2.getPerspectiveTransform(source, target),
        (width, height), borderValue=(255, 255, 255),
    ))
    parsed = _read(warped)
    assert parsed["receipt_total"] == 14.16
    assert len(parsed["items"]) == 4


@requires_tesseract
def test_a_photo_cut_above_the_total_reports_it_missing(whole_foods_photo):
    width, height = whole_foods_photo.size
    cropped = whole_foods_photo.crop((0, 0, width, int(height * 0.5)))
    parsed = _read(cropped)
    assert parsed["receipt_total"] is None
    assert "total" in parsed["missing"] or "total" in parsed["unclear"]
    assert parsed["validation"]["needs_confirmation"] is True
    assert len(parsed["items"]) >= 2


@requires_tesseract
def test_a_photo_cut_below_the_header_does_not_invent_a_shop(whole_foods_photo):
    width, height = whole_foods_photo.size
    cropped = whole_foods_photo.crop((0, int(height * 0.13), width, height))
    parsed = _read(cropped)
    assert parsed["store_name"] in (None, "")
    assert "store" in parsed["missing"]
    assert parsed["receipt_total"] == 14.16


@requires_tesseract
def test_two_crops_of_this_layout_merge_without_repeating_a_line(whole_foods_photo):
    width, height = whole_foods_photo.size
    top = whole_foods_photo.crop((0, 0, width, int(height * 0.55)))
    bottom = whole_foods_photo.crop((0, int(height * 0.45), width, height))
    parsed = parse_receipt_images([("top.jpg", _photo(top)), ("bottom.jpg", _photo(bottom))])
    assert parsed["photo_count"] == 2
    assert len(parsed["items"]) == 4
    assert parsed["receipt_total"] == 14.16
    names = [item["ocr_product_name"].lower() for item in parsed["items"]]
    assert len(names) == len(set(names))


@requires_tesseract
def test_a_discounted_layout_with_a_tax_summary_reads_cleanly():
    parsed = parse_receipt_images([("discount.png", render_layout("discount-summary"))])
    expected = EXPECTED["discount-summary"]
    assert parsed["subtotal"] == expected["subtotal"]
    assert parsed["discount_total"] == expected["discount"]
    assert parsed["tax_total"] == expected["tax"]
    assert parsed["receipt_total"] == expected["total"]
    assert len(parsed["items"]) == 3
    assert parsed["validation"]["ok"] is True


@requires_tesseract
def test_a_code_and_description_table_keeps_names_with_their_prices():
    parsed = parse_receipt_images([("columns.png", render_layout("multi-column"))])
    expected = EXPECTED["multi-column"]
    names = [item["ocr_product_name"] for item in parsed["items"]]
    assert len(names) == 3
    assert all(not name[:1].isdigit() for name in names), names
    assert any("500 ML" in name for name in names), names
    assert parsed["subtotal"] == expected["subtotal"]
    assert parsed["receipt_total"] == expected["total"]
    assert parsed["validation"]["ok"] is True


# --------------------------------------------------------------------------- #
# The classifier on its own
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("text, role", [
    ("ORG BABY CARROTS 3.29 B", "item"),
    ("SUBTOTAL 13.87", "subtotal"),
    ("TAX 0.29", "tax"),
    ("TOTAL TAX 0.29", "tax_total"),
    ("TOTAL 14.16", "total"),
    ("AMOUNT DUE 14.16", "total"),
    ("BALANCE DUE 14.16", "total"),
    ("VISA 14.16", "tender"),
    ("CHANGE DUE 0.00", "tender"),
    ("TAX SUMMARY", "tax_summary"),
    ("B 13.87 0.29", "tax_summary"),
    ("ITEMS SOLD 4", "count"),
    ("STORE #10245", "meta"),
    ("1550 N KINGSBURY ST", "text"),
    ("CHICAGO IL 60642", "text"),
])
def test_line_roles(text, role):
    assert classify_line(text) == role
