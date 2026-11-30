"""Failures the diagnostic round reproduced, kept as regressions.

Each case is a shape that a real till or a real photo produced: a description
column read apart from its price column, a summary label split from its amount,
a total with one damaged letter, a lost decimal point. The parser must read them
the way the paper prints them, and must never turn a bill's arithmetic into a
purchase.
"""
from __future__ import annotations

from datetime import date

from modules.receipt_processing.receipt_processor import parse_receipt

WHOLE_FOODS = """WHOLE FOODS MARKET
DATE 11/22/26
ORG BABY CARROTS 3.29 B
JALAPENO HUMMUS 2.59 B
SWEETFIRE BEETS 4.99 B
YOGI DETOX TEA 3.00 B
SUBTOTAL 13.87
TAX 0.29
TOTAL 14.16
XXXXXXXXXXXX 1234 VISA 14.16
TAX SUMMARY
TOTAL TAX 0.29"""


def names(parsed: dict) -> dict[str, float]:
    return {item["ocr_product_name"]: item["ocr_total_price"] for item in parsed["items"]}


def test_intact_receipt_is_unchanged():
    parsed = parse_receipt(WHOLE_FOODS)
    assert names(parsed) == {
        "ORG BABY CARROTS": 3.29,
        "JALAPENO HUMMUS": 2.59,
        "SWEETFIRE BEETS": 4.99,
        "YOGI DETOX TEA": 3.00,
    }
    assert (parsed["store_name"], parsed["purchase_date"]) == (
        "WHOLE FOODS MARKET", date(2026, 11, 22),
    )
    assert (parsed["subtotal"], parsed["tax_total"], parsed["receipt_total"]) == (
        13.87, 0.29, 14.16,
    )
    assert parsed["validation"]["ok"] is True


def test_names_block_then_prices_block_pair_in_order():
    """A tilted photo prints the description column, then the price column."""
    parsed = parse_receipt(
        "ORG BABY CARROTS\nJALAPENO HUMMUS\n3.29 B\n2.59 B\n"
        "SUBTOTAL 5.88\nTAX 0.12\nTOTAL 6.00"
    )
    assert names(parsed) == {"ORG BABY CARROTS": 3.29, "JALAPENO HUMMUS": 2.59}
    assert parsed["unreadable_lines"] == []
    assert parsed["validation"]["ok"] is True


def test_summary_label_split_from_its_amount():
    parsed = parse_receipt(
        "ORG BABY CARROTS 3.29 B\nJALAPENO HUMMUS 2.59 B\n"
        "SUBTOTAL\n5.88\nTAX\n0.12\nTOTAL\n6.00"
    )
    assert (parsed["subtotal"], parsed["tax_total"], parsed["receipt_total"]) == (
        5.88, 0.12, 6.00,
    )
    assert parsed["validation"]["ok"] is True


def test_one_damaged_letter_does_not_make_the_total_a_product():
    parsed = parse_receipt("ORG BABY CARROTS 3.29 B\nJALAPENO HUMMUS 2.59 B\nTOTRL 5.88")
    assert "TOTRL" not in names(parsed)
    assert parsed["receipt_total"] == 5.88
    assert len(parsed["items"]) == 2


def test_lost_decimal_point_drops_the_subtotal_instead_of_saving_it():
    """13.87 read as 1387 is a hundred times the bill, not a subtotal."""
    parsed = parse_receipt(
        "WHOLE FOODS MARKET\nORG BABY CARROTS 3.29 B\n"
        "SUBTOTAL 1387\nTAX 0.29\nTOTAL 14.16"
    )
    assert parsed["subtotal"] is None
    assert parsed["sections"]["subtotal"]["status"] == "unreadable"
    assert "subtotal" in parsed["review_fields"]
    assert parsed["receipt_total"] == 14.16


def test_tax_larger_than_the_total_is_dropped():
    parsed = parse_receipt(
        "WHOLE FOODS MARKET\nORG BABY CARROTS 3.29 B\n"
        "SUBTOTAL 3.29\nTOTAL TAX 020\nTOTAL 14.16"
    )
    assert parsed["tax_total"] is None
    assert parsed["receipt_total"] == 14.16


def test_store_is_not_a_product_printed_above_its_price():
    parsed = parse_receipt(
        "WHOLE FOODS MARKET\nDATE 11/22/26\nORG BABY CARROTS\n"
        "JALAPENO HUMMUS 2.59 B\nSUBTOTAL 2.59\nTAX 0.05\nTOTAL 2.64"
    )
    assert parsed["store_name"] == "WHOLE FOODS MARKET"
    assert "ORG BABY CARROTS" not in names(parsed)


def test_a_crop_that_loses_the_total_is_reported_not_guessed():
    parsed = parse_receipt(
        "WHOLE FOODS MARKET\nDATE 11/22/26\nORG BABY CARROTS 3.29 B\n"
        "JALAPENO HUMMUS 2.59 B\nSUBTOTAL 5.88"
    )
    assert parsed["receipt_total"] is None
    assert "total" in parsed["missing"]
    assert parsed["validation"]["needs_confirmation"] is True


def test_a_price_mark_is_not_part_of_a_product_name():
    parsed = parse_receipt(
        "WHOLE FOODS MARKET\nORG BABY CARROTS $3.29\nJALAPENO HUMMUS $2.59\n"
        "SUBTOTAL $5.88\nTAX $0.12\nTOTAL $6.00"
    )
    assert names(parsed) == {"ORG BABY CARROTS": 3.29, "JALAPENO HUMMUS": 2.59}
    assert parsed["currency"] == "USD"


def test_a_damaged_letter_is_not_a_zero_gram_pack():
    parsed = parse_receipt(
        "WHOLE FOODS MARKET\nORG BABY CARROTS 0G 3.29\nJALAPENO HUMMUS 2.59\n"
        "SUBTOTAL 5.88\nTOTAL 5.88"
    )
    carrot = parsed["items"][0]
    assert (carrot["package_size"], carrot["package_unit"]) == (None, None)


def test_a_joined_row_is_marked_for_a_look():
    parsed = parse_receipt(
        "WHOLE FOODS MARKET\nORG BABY CARROTS 3.29\nWITH JALAPENO HUMMUS\n"
        "SUBTOTAL 3.29\nTOTAL 3.29"
    )
    item = parsed["items"][0]
    assert item["ocr_product_name"] == "ORG BABY CARROTS WITH JALAPENO HUMMUS"
    assert item["needs_review"] is True
    assert item["ocr_name_confidence"] < 55


def test_two_products_are_never_glued_into_one_row():
    parsed = parse_receipt(
        "WHOLE FOODS MARKET\nORG BABY CARROTS 3.29\nSWEETFIRE BEETS\n"
        "YOGL DETOX TEA\n4.99\nSUBTOTAL 8.28\nTOTAL 8.28"
    )
    assert all("SWEETFIRE BEETS" not in name for name in names(parsed))


def test_a_shop_name_split_in_two_is_one_shop():
    parsed = parse_receipt(
        "WHOLE\nFOODS\n1550 N KINGSBURY ST\nORG BABY CARROTS 3.29\n"
        "SUBTOTAL 3.29\nTOTAL 3.29"
    )
    assert parsed["store_name"] == "WHOLE FOODS"


# --------------------------------------------------------------------------- #
# The real photo this round was diagnosed from
# --------------------------------------------------------------------------- #

# Transcribed from a Whole Foods Market photo. The date sits in a blurred band
# at the top of that photo, which is why it is null below: leaving it blank for
# the shopper to fill is the correct reading, not writing in today's date.
WHOLE_FOODS_PHOTO = """WHOLE FOODS MARKET
America's Healthiest Grocery Store
Food/Beverage
GRMNY OG BABY CARROTS 3.29 F
WFM JALAPENO HUMMUS 2.59 F
LVBTS SWEETPE BEETS 4.99 F
YOGI DETOX TEA 3.00 T
1 @ 2 for $6.00
Subtotal: 13.87
Total Savings: 0.00
Net Sales: 13.87
Tax/fee: 0.29
Total: 14.16
Sold Items: 4
Paid: VISA 14.16
Tax/Fee Summary
KING COUNT 3.10 0.09
WASHINGTON 6.50 0.20
Tax/fee Total: 0.29
Purchase $ 14.16"""

# Ground truth for that photo, checked against the paper by hand.
WHOLE_FOODS_GROUND_TRUTH = {
    "store_name": "WHOLE FOODS MARKET",
    "purchase_date": None,
    "subtotal": 13.87,
    "discount_total": 0.0,
    "tax_total": 0.29,
    "receipt_total": 14.16,
    "items": {
        "GRMNY OG BABY CARROTS": 3.29,
        "WFM JALAPENO HUMMUS": 2.59,
        "LVBTS SWEETPE BEETS": 4.99,
        "YOGI DETOX TEA": 3.00,
    },
}


def test_a_real_whole_foods_photo_reads_what_the_paper_prints():
    parsed = parse_receipt(WHOLE_FOODS_PHOTO)
    truth = WHOLE_FOODS_GROUND_TRUTH
    assert parsed["store_name"] == truth["store_name"]
    assert parsed["purchase_date"] is truth["purchase_date"]
    assert names(parsed) == truth["items"]
    assert parsed["subtotal"] == truth["subtotal"]
    assert parsed["tax_total"] == truth["tax_total"]
    assert parsed["discount_total"] == truth["discount_total"]
    assert parsed["receipt_total"] == truth["receipt_total"]
    assert parsed["total_strength"] == "explicit"
    assert parsed["validation"]["ok"] is True


def test_the_tax_line_and_the_tax_total_are_one_figure():
    """Whole Foods prints both "Tax/fee" and "Tax/fee Total"; not 0.58."""
    assert parse_receipt(WHOLE_FOODS_PHOTO)["tax_total"] == 0.29


def test_an_offer_restated_under_an_item_is_not_a_product():
    parsed = parse_receipt(WHOLE_FOODS_PHOTO)
    assert "2 FOR" not in names(parsed)
    assert len(parsed["items"]) == 4
    assert parsed["items_total"] == 13.87


def test_a_printed_zero_discount_is_a_reading_not_a_gap():
    parsed = parse_receipt(WHOLE_FOODS_PHOTO)
    assert parsed["discount_total"] == 0.0
    assert "discount" not in parsed["review_fields"]


def test_a_number_too_large_to_total_the_lines_is_not_the_total():
    """The exact shape that produced 90.23: the subtotal line lost, one item
    line lost, and a stray number next to the word TOTAL. Ask, do not guess."""
    parsed = parse_receipt(
        "FOODS\nFood/Beverage\n"
        "GRMNY OG BABY CARROTS 3.29 F\nWFM JALAPENO HUMMUS 2.59 F\n"
        "LVBTS SWEETPE BEETS 4.99 F\nYOGI DETOX TEA 3.00 T\n"
        "1 @ 2 for $6.00\nTotal Savings: 0.00\nNet Sales: 13.87\n"
        "Tax/fee: 0.29\nTotal: 90.23\nSold Items: 4\n"
        "Paid: VISA 14.16\nTax/Fee Summary\nKING COUNT 3.10 0.09\n"
        "Tax/fee Total: 0.29\nPurchase $ 14.16"
    )
    assert parsed["receipt_total"] is None
    assert parsed["total_strength"] == "none"
    assert parsed["sections"]["total"]["status"] == "unreadable"
    assert "total" in parsed["review_fields"]
    assert parsed["validation"]["needs_confirmation"] is True
    # The rest of the bill is still read, so only the total has to be asked for.
    assert parsed["subtotal"] == 13.87
    assert parsed["tax_total"] == 0.29
