"""Receipts drawn for the layout tests.

Each fixture is a till layout, not a photo: the tests feed these through the
same OCR -> parse path as an upload so the parser meets the shapes real shops
print - right-aligned price columns, tax class letters, a tax summary table, a
payment block and a footer survey prompt.

The fixtures are deliberately not in the app's demo set: they describe
different shops and different paper. Nothing in the parser knows their names or
their totals.
"""
from __future__ import annotations

import io
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

_FONTS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
    "/usr/share/fonts/TTF/DejaVuSansMono.ttf",
    "C:/Windows/Fonts/consola.ttf",
    "C:/Windows/Fonts/cour.ttf",
]


def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for candidate in _FONTS:
        if Path(candidate).exists():
            try:
                return ImageFont.truetype(candidate, size)
            except OSError:  # pragma: no cover - corrupt font file
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # pragma: no cover - Pillow < 10.1
        return ImageFont.load_default()


@dataclass
class Row:
    """One printed line: text placed at explicit x positions."""

    cells: list[tuple[int, str]]
    size: int = 23
    gap: int = 12
    bold: bool = False


@dataclass
class Layout:
    rows: list[Row] = field(default_factory=list)
    width: int = 640
    margin: int = 30


def render(layout: Layout) -> bytes:
    """Draw the layout on warm receipt paper and return PNG bytes."""
    rows = layout.rows
    heights = [row.size + row.gap for row in rows]
    height = 60 + sum(heights)
    image = Image.new("RGB", (layout.width, height), (252, 251, 247))
    draw = ImageDraw.Draw(image)
    y = 26
    for row in rows:
        for x, text in row.cells:
            font = _font(row.size)
            draw.text((x, y), text, fill=(28, 28, 30), font=font)
            if row.bold:
                draw.text((x + 1, y), text, fill=(28, 28, 30), font=font)
        y += row.size + row.gap
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _left(text: str, size: int = 23) -> Row:
    return Row([(30, text)], size=size)


def _pair(left: str, right: str, size: int = 23, x: int = 30, right_x: int = 470) -> Row:
    return Row([(x, left), (right_x, right)], size=size)


def _columns(left: str, middle: str, right: str, size: int = 21) -> Row:
    return Row([(30, left), (330, middle), (480, right)], size=size)


def whole_foods() -> Layout:
    """A US supermarket receipt: prices in a right column, tax class letters,
    a four line tax summary and a card payment block."""
    return Layout(
        width=640,
        rows=[
            _left("WHOLE FOODS MARKET", size=27),
            _left("1550 N KINGSBURY ST", size=19),
            _left("CHICAGO IL 60642", size=19),
            _left("(312) 587-0648", size=19),
            _left("STORE #10245", size=19),
            Row([(30, "DATE 11/22/26"), (330, "TIME 10:42 AM")], size=19),
            Row([(30, "MEMBER 4055 1182 9931"), (330, "TERM 004")], size=19),
            Row([], size=10),
            _pair("ORG BABY CARROTS", "3.29 B"),
            _pair("JALAPENO HUMMUS", "2.59 B"),
            _pair("SWEETFIRE BEETS", "4.99 B"),
            _pair("YOGI DETOX TEA", "3.00 B"),
            Row([], size=10),
            _pair("ITEMS SOLD", "4", size=21, right_x=480),
            _pair("SUBTOTAL", "13.87", size=22),
            _pair("TAX", "0.29", size=22),
            _pair("TOTAL", "14.16", size=24, right_x=470),
            _pair("XXXXXXXXXXXX1234", "VISA 14.16", size=21),
            _pair("CHANGE DUE", "0.00", size=21),
            Row([], size=8),
            _left("TAX SUMMARY", size=20),
            _columns("TAX", "TAXABLE", "TAX"),
            _columns("B", "13.87", "0.29"),
            _pair("TOTAL TAX", "0.29", size=20, right_x=480),
            Row([], size=12),
            _left("THANK YOU FOR SHOPPING", size=19),
            _left("TELL US HOW WE DID", size=19),
            _left("WWW.WHOLEFOODSMARKET.COM/SURVEY", size=17),
            _left("AUTH 004512", size=18),
        ],
    )


def discount_and_tax_summary() -> Layout:
    """Discounts printed under the items, a multi rate tax summary, cash paid."""
    return Layout(
        width=620,
        rows=[
            _left("GREEN GROCER", size=26),
            _left("22/11/2026 18:12", size=19),
            _pair("SOURDOUGH LOAF", "4.50"),
            _pair("MEMBER SAVINGS", "-0.75"),
            _pair("FREE RANGE EGGS 6", "3.20"),
            _pair("OAT MILK 1 L", "2.10"),
            _pair("COUPON 10%", "-0.32"),
            Row([], size=10),
            _pair("SUBTOTAL", "9.80"),
            _pair("DISCOUNT", "1.07", size=21),
            _pair("CGST 5%", "0.24", size=21),
            _pair("SGST 5%", "0.24", size=21),
            _pair("TOTAL", "9.21", size=24, right_x=460),
            _pair("CASH", "10.00", size=21, right_x=480),
            _pair("CHANGE", "0.79", size=21, right_x=480),
            Row([], size=8),
            _left("TAX SUMMARY", size=20),
            _columns("RATE", "TAXABLE", "TAX"),
            _columns("5%", "8.73", "0.48"),
            _pair("TOTAL TAX", "0.48", size=20, right_x=480),
            Row([], size=10),
            _left("THANK YOU", size=19),
        ],
    )


def multi_column() -> Layout:
    """An item code column, a description column and a price column, plus a
    wrapped description: the shape that used to split names from prices."""
    return Layout(
        width=700,
        rows=[
            _left("NILGIRIS FRESH", size=26),
            _left("DATE 20/11/2026", size=19),
            Row([(30, "CODE"), (150, "DESCRIPTION"), (500, "AMOUNT")], size=19),
            Row([(30, "100234"), (150, "AASHIRVAAD ATTA 5 KG"), (540, "499.00")], size=21),
            Row([(30, "100235"), (150, "AMUL TONED MILK"), (540, "34.00")], size=21),
            Row([(150, "500 ML")], size=21),
            Row([(30, "100236"), (150, "TOOR DAL 1 KG"), (540, "178.00")], size=21),
            Row([], size=10),
            Row([(150, "SUBTOTAL"), (540, "711.00")], size=22),
            Row([(150, "TOTAL"), (540, "711.00")], size=23),
            Row([(150, "UPI"), (540, "711.00")], size=21),
            Row([], size=8),
            _left("THANK YOU, VISIT AGAIN", size=19),
        ],
    )


LAYOUTS = {
    "whole-foods": whole_foods,
    "discount-summary": discount_and_tax_summary,
    "multi-column": multi_column,
}


def render_layout(name: str) -> bytes:
    return render(LAYOUTS[name]())


def expected(name: str) -> dict:
    """What the fixture actually prints. Used by the accuracy report."""
    return EXPECTED[name]


EXPECTED = {
    "whole-foods": {
        "store": "WHOLE FOODS MARKET",
        "date": (2026, 11, 22),
        "items": {
            "ORG BABY CARROTS": 3.29,
            "JALAPENO HUMMUS": 2.59,
            "SWEETFIRE BEETS": 4.99,
            "YOGI DETOX TEA": 3.00,
        },
        "subtotal": 13.87,
        "tax": 0.29,
        "discount": None,
        "total": 14.16,
    },
    "discount-summary": {
        "store": "GREEN GROCER",
        "date": (2026, 11, 22),
        "items": {
            "SOURDOUGH LOAF": 4.50,
            "FREE RANGE EGGS 6": 3.20,
            "OAT MILK 1 L": 2.10,
        },
        "subtotal": 9.80,
        "tax": 0.48,
        "discount": 1.07,
        "total": 9.21,
    },
    "multi-column": {
        "store": "NILGIRIS FRESH",
        "date": (2026, 11, 20),
        "items": {
            "AASHIRVAAD ATTA 5 KG": 499.00,
            "AMUL TONED MILK 500 ML": 34.00,
            "TOOR DAL 1 KG": 178.00,
        },
        "subtotal": 711.00,
        "tax": None,
        "discount": None,
        "total": 711.00,
    },
}
