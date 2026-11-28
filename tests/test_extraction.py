"""Extraction and validation on text alone: no OCR needed.

The Whole Foods case is the regression this file exists for: four products,
subtotal 13.87, tax 0.29, total 14.16. The old parser took 0.29 as the total.
"""
from modules.receipt_processing.receipt_processor import (
    OcrLine,
    merge_ocr_lines,
    parse_receipt,
    parse_receipt_lines,
)

WHOLE_FOODS = """WHOLE FOODS MARKET
Date: 11/22/2026
ORG BANANAS 2.99
WHOLE MILK 1 GAL 4.99
SOURDOUGH BREAD 3.49
ROTISSERIE CHICKEN 2.40
SUBTOTAL 13.87
TAX 0.29
TOTAL 14.16
CASH 20.00
CHANGE 5.84
"""


def test_tax_is_never_mistaken_for_the_receipt_total():
    parsed = parse_receipt(WHOLE_FOODS)
    assert parsed["receipt_total"] == 14.16
    assert parsed["tax_total"] == 0.29
    assert parsed["subtotal"] == 13.87
    assert parsed["receipt_total"] != parsed["tax_total"]


def test_the_whole_foods_lines_reconcile():
    parsed = parse_receipt(WHOLE_FOODS)
    assert len(parsed["items"]) == 4
    assert parsed["items_total"] == 13.87
    assert parsed["line_item_gap"] == 0
    assert parsed["validation"]["ok"] is True
    assert parsed["validation"]["needs_confirmation"] is False


def test_total_tax_line_is_tax_not_total():
    parsed = parse_receipt("Shop\nTOTAL TAX 0.29\nTOTAL 14.16\n")
    assert parsed["receipt_total"] == 14.16
    assert parsed["tax_total"] == 0.29


def test_subtotal_is_not_the_total():
    parsed = parse_receipt("Shop\nMilk 12.00\nSUBTOTAL 12.00\nTOTAL 12.96\n")
    assert parsed["subtotal"] == 12.00
    assert parsed["receipt_total"] == 12.96


def test_payment_lines_are_not_products_or_totals():
    parsed = parse_receipt(
        "Shop\nMilk 34.00\nTOTAL 34.00\nCASH 50.00\nCHANGE 16.00\n"
    )
    assert [item["ocr_product_name"] for item in parsed["items"]] == ["Milk"]
    assert parsed["receipt_total"] == 34.0


def test_discount_below_subtotal_is_still_the_total():
    parsed = parse_receipt(
        "Shop\nMilk 100.00\nBread 50.00\nSUBTOTAL 150.00\nDISCOUNT 20.00\nTOTAL 130.00\n"
    )
    assert parsed["discount_total"] == 20.0
    assert parsed["receipt_total"] == 130.0
    assert parsed["line_item_gap"] == 0


def test_tax_class_letter_after_the_price_is_ignored():
    parsed = parse_receipt("Shop\nBREAD 2.49 T\nTOTAL 2.49\n")
    assert parsed["items"][0]["ocr_product_name"] == "BREAD"
    assert parsed["items"][0]["ocr_total_price"] == 2.49


def test_decimal_comma_with_tax_letter_is_read_as_money():
    parsed = parse_receipt("HOFER\nMILCH 1,49 B\nTOTAL 1,49\n")
    assert parsed["items"][0]["ocr_total_price"] == 1.49


def test_pack_size_without_a_price_is_not_an_item():
    parsed = parse_receipt("Shop\nCOKE 1 L\n")
    assert parsed["items"] == []


def test_barcode_line_without_letters_is_not_a_product():
    parsed = parse_receipt("Shop\n4006381333931 2.49\n")
    assert parsed["items"] == []


def test_quantity_and_unit_price_are_extracted():
    parsed = parse_receipt("Shop\nBREAD 2 @ 60.00 120.00\nTOTAL 120.00\n")
    item = parsed["items"][0]
    assert item["quantity"] == 2
    assert item["unit_price"] == 60.0
    assert item["ocr_total_price"] == 120.0


def test_missing_total_is_reported_not_invented():
    parsed = parse_receipt("Shop\n22/11/2026\nMilk 34.00\nBread 40.00\n")
    assert parsed["receipt_total"] is None
    assert parsed["sections"]["total"]["status"] == "absent"
    assert "total" in parsed["missing"]
    assert parsed["validation"]["needs_confirmation"] is True


def test_unreadable_is_not_the_same_as_absent():
    parsed = parse_receipt("Shop\n22/11/2026\nMilk 34.00\nBread 40.00\nTOTAL\n")
    assert parsed["receipt_total"] is None
    assert parsed["sections"]["total"]["status"] == "unreadable"


def test_arithmetic_mismatch_asks_for_confirmation():
    parsed = parse_receipt("Shop\nMilk 34.00\nBread 40.00\nTOTAL 94.00\n")
    assert parsed["receipt_total"] == 94.0
    assert parsed["validation"]["needs_confirmation"] is True
    flagged = {check["id"] for check in parsed["validation"]["checks"]
               if check["status"] != "ok"}
    assert "lines_add_up" in flagged


def test_confidence_is_reported_per_field_in_words():
    parsed = parse_receipt(WHOLE_FOODS)
    assert set(parsed["confidence"]) == {"name", "price", "total", "overall"}
    for field in parsed["confidence"].values():
        assert field["level"] in {"high", "medium", "low", "unmeasured"}
        assert "%" not in field["reason"]


def test_merge_drops_lines_seen_in_both_photos():
    top = [OcrLine("AMUL MILK 34.00"), OcrLine("BREAD 40.00")]
    bottom = [OcrLine("BREAD 40.00"), OcrLine("TOTAL 74.00")]
    merged = merge_ocr_lines([top, bottom])
    assert [line.text for line in merged] == ["AMUL MILK 34.00", "BREAD 40.00", "TOTAL 74.00"]


def test_merge_prefers_the_less_cropped_reading_of_a_line():
    merged = merge_ocr_lines([
        [OcrLine("AMUL TONED MILK 500 ML 34.00")],
        [OcrLine("AMUL TONED MILK 500 34.00")],
    ])
    assert len(merged) == 1
    assert merged[0].text == "AMUL TONED MILK 500 ML 34.00"


def test_two_overlapping_photos_give_one_set_of_items():
    top = [OcrLine("Shop"), OcrLine("Milk 34.00"), OcrLine("Bread 40.00")]
    bottom = [OcrLine("Bread 40.00"), OcrLine("TOTAL 74.00")]
    parsed = parse_receipt_lines(merge_ocr_lines([top, bottom]))
    assert [item["ocr_product_name"] for item in parsed["items"]] == ["Milk", "Bread"]
    assert parsed["receipt_total"] == 74.0
    assert parsed["validation"]["ok"] is True
