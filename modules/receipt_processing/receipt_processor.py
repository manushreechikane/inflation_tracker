"""Receipt file handling, OCR, extraction and financial validation.

The pipeline is deliberately staged so a bad photo still produces something a
person can correct:

    image -> imaging.prepare()  (orientation, perspective, light, noise)
          -> Tesseract word boxes -> lines (rebuilt from geometry)
          -> parse_receipt_lines() (roles, amounts, totals, confidence)
          -> validation (does the arithmetic reconcile?)

Parsing is heuristic: there is no universal receipt format. Nothing here
invents a value that was not read; a missing field stays missing and is
reported as missing.
"""
from __future__ import annotations

import hashlib
import io
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

import pytesseract
from PIL import Image

from config import settings
from config.constants import (
    ALLOWED_EXTENSIONS,
    CATEGORY_KEYWORDS,
    COUNT_UNITS,
    MASS_UNITS,
    RECEIPT_KEYWORDS,
    VOLUME_UNITS,
)
from modules.receipt_processing import imaging


# --------------------------------------------------------------------------- #
# OCR
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class OcrLine:
    """One visual line of text.

    ``words`` keeps Tesseract's geometry and per-word confidence so later
    stages can tell a confident price from a guess, and so a name and a price
    printed in separate columns can be put back together.
    """

    text: str
    confidence: float | None = None
    words: tuple = ()
    top: float = 0.0
    bottom: float = 0.0


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _configure_tesseract() -> None:
    if settings.TESSERACT_CMD:
        pytesseract.pytesseract.tesseract_cmd = settings.TESSERACT_CMD


def _lines_from_variant(image: Image.Image) -> list[OcrLine]:
    """Rebuild lines from word boxes instead of trusting Tesseract's blocks.

    ``--psm 6`` keeps the page as one column, but Tesseract's own line grouping
    still splits a receipt into a name block and a price block when the printed
    gap is wide. Clustering words by their vertical centre puts a product and
    its price back on the same line.
    """
    _configure_tesseract()
    data = pytesseract.image_to_data(
        image, config="--psm 6", output_type=pytesseract.Output.DICT
    )
    words = []
    for index, word in enumerate(data.get("text", [])):
        word = (word or "").strip()
        if not word:
            continue
        try:
            confidence = float(data["conf"][index])
        except (TypeError, ValueError):
            confidence = -1.0
        words.append({
            "text": word,
            "conf": confidence,
            "left": float(data["left"][index]),
            "top": float(data["top"][index]),
            "width": float(data["width"][index]),
            "height": float(data["height"][index]),
        })
    if not words:
        return []

    heights = sorted(w["height"] for w in words if w["height"] > 0)
    median_height = heights[len(heights) // 2] if heights else 12.0
    tolerance = max(6.0, median_height * 0.6)

    rows: list[dict] = []
    for word in sorted(words, key=lambda w: w["top"] + w["height"] / 2):
        centre = word["top"] + word["height"] / 2
        for row in rows:
            if abs(row["centre"] - centre) <= tolerance:
                row["words"].append(word)
                row["centre"] = (row["centre"] * row["count"] + centre) / (row["count"] + 1)
                row["count"] += 1
                break
        else:
            rows.append({"centre": centre, "words": [word], "count": 1})

    lines: list[OcrLine] = []
    for row in rows:
        ordered = sorted(row["words"], key=lambda w: w["left"])
        text = re.sub(r"\s+", " ", " ".join(w["text"] for w in ordered)).strip()
        if not text:
            continue
        scores = [w["conf"] for w in ordered if w["conf"] > 0]
        lines.append(OcrLine(
            text=text,
            confidence=round(sum(scores) / len(scores), 1) if scores else None,
            words=tuple(
                (w["text"], w["conf"], w["left"], w["top"], w["width"], w["height"])
                for w in ordered
            ),
            top=min(w["top"] for w in ordered),
            bottom=max(w["top"] + w["height"] for w in ordered),
        ))
    lines.sort(key=lambda line: line.top)
    return lines


def _good_enough(parsed: dict) -> bool:
    """A read worth stopping at: nothing important is missing or doubtful."""
    return (
        parsed.get("receipt_total") is not None
        and parsed.get("purchase_date") is not None
        and len(parsed.get("items", [])) >= 3
        and not any(item.get("needs_review") for item in parsed.get("items", []))
        and (parsed.get("confidence", {}).get("total", {}).get("level") != "low")
    )


def _parse_score(parsed: dict) -> int:
    """How much useful structure a reading produced. Used to pick a variant."""
    score = 3 * len(parsed.get("items", []))
    score += 4 if parsed.get("receipt_total") is not None else 0
    score += 2 if parsed.get("subtotal") is not None else 0
    score += 1 if parsed.get("purchase_date") else 0
    score += 1 if parsed.get("store_name") else 0
    low = sum(
        1 for item in parsed.get("items", [])
        if item.get("ocr_price_confidence") is not None
        and item["ocr_price_confidence"] < 60
    )
    return score - 2 * low


def _ocr_page(image: Image.Image) -> tuple[list[OcrLine], imaging.Prepared]:
    """Try the prepared image variants, keep whichever reads best."""
    prepared = imaging.prepare(image)
    best_lines: list[OcrLine] = []
    best_score = -10_000
    for variant in prepared.variants:
        # Variants are ordered cheapest-first; a clean read stops the search,
        # a doubtful one is retried on the next binarisation.
        _, picture = variant
        lines = _lines_from_variant(picture)
        if not lines:
            continue
        parsed = parse_receipt_lines(lines)
        score = _parse_score(parsed)
        if score > best_score:
            best_lines, best_score = lines, score
        if _good_enough(parsed):
            break
    return best_lines, prepared


def ocr_document_from_bytes(file_name: str, data: bytes) -> dict:
    """OCR one upload and return its lines together with what was corrected."""
    suffix = Path(file_name).suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        raise ValueError("Supported formats: JPG, PNG, and PDF")
    if suffix == ".pdf":
        try:
            from pdf2image import convert_from_bytes

            pages = convert_from_bytes(
                data, poppler_path=settings.POPPLER_PATH or None, dpi=220
            )
        except Exception as exc:  # pragma: no cover - depends on Poppler
            raise RuntimeError(f"Could not open PDF: {exc}") from exc
        lines: list[OcrLine] = []
        notes: list[str] = []
        for page in pages:
            page_lines, prepared = _ocr_page(page)
            lines.extend(page_lines)
            notes.extend(prepared.notes)
        meta = {
            "notes": notes,
            "boundary": {"found": False},
            "crop": {"top": False, "bottom": False, "left": False,
                     "right": False, "known": False},
            "pages": len(pages),
        }
        return {"name": file_name, "lines": lines, "meta": meta, "pages": len(pages)}

    image, orientation_notes = imaging.open_image(data)
    lines, prepared = _ocr_page(image)
    meta = prepared.meta
    meta["notes"] = orientation_notes + meta["notes"]
    return {"name": file_name, "lines": lines, "meta": meta, "pages": 1}


def ocr_lines_from_bytes(file_name: str, data: bytes) -> list[OcrLine]:
    """OCR an upload without writing it to disk (used by the public demo)."""
    return ocr_document_from_bytes(file_name, data)["lines"]


def ocr_lines_from_path(path: Path) -> list[OcrLine]:
    return ocr_lines_from_bytes(path.name, path.read_bytes())


def extract_text(file_path: Path) -> str:
    """Backwards-compatible: plain text for a file on disk."""
    return "\n".join(line.text for line in ocr_lines_from_path(file_path))


def extract_text_from_upload(file_name: str, data: bytes) -> str:
    """Backwards-compatible: plain text for an upload held in memory."""
    return "\n".join(line.text for line in ocr_lines_from_bytes(file_name, data))


def save_upload(file_name: str, data: bytes) -> tuple[Path, str]:
    suffix = Path(file_name).suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        raise ValueError("Supported formats: JPG, PNG, and PDF")

    file_hash = sha256_bytes(data)
    destination = settings.RECEIPTS_DIR / f"{file_hash}{suffix}"
    destination.write_bytes(data)
    return destination, file_hash


# --------------------------------------------------------------------------- #
# Numbers
# --------------------------------------------------------------------------- #

# A number token that may carry Indian or Western thousands separators.
_NUMBER = re.compile(r"(?<![\d.,])(\d[\d,]*(?:\.\d{1,2})?)(?![\d.,])")
# A number that ends the line, optionally followed by a currency mark or a
# closing bracket. This is how a receipt prints a line amount.
_END_AMOUNT = re.compile(
    r"(?:₹|rs\.?|inr|\$)?\s*(\d[\d,]*(?:\.\d{1,2})?)\s*"
    r"(?:₹|rs\.?|inr|\$|/-)?\s*[)*#]?\s*$",
    re.I,
)
# Some tills print an amount followed by a tax class letter: "BREAD 2.49 T".
_TAX_CLASS_END = re.compile(
    r"(\d[\d,]*(?:[.,]\d{1,2}))\s+[A-Za-z]{1,2}\s*[)*#]?\s*$"
)

_SHORT_TAIL = 3


def to_float(token: str) -> float | None:
    """Parse '1,299.00', '1,29,999', '65,50' and '65.00' into a float."""
    cleaned = token.strip().replace(" ", "").replace("₹", "").replace("$", "")
    cleaned = re.sub(r"(?i)(rs\.?|inr)", "", cleaned)
    if not cleaned:
        return None

    if "," in cleaned:
        whole, _, fraction = cleaned.partition(".")
        groups = whole.split(",")
        if len(groups) >= 3:
            # 1,29,999.50 -> Indian grouping, commas are thousands separators
            cleaned = "".join(groups) + (f".{fraction}" if fraction else "")
        elif len(groups) == 2 and len(groups[1]) == 3 and 1 <= len(groups[0]) <= 3:
            # 1,299.00 -> Western thousands separator
            cleaned = "".join(groups) + (f".{fraction}" if fraction else "")
        elif len(groups) == 2 and 1 <= len(groups[1]) <= 2:
            # 65,50 -> decimal comma
            cleaned = f"{groups[0]}.{groups[1]}"
        else:
            cleaned = cleaned.replace(",", "")
    try:
        return float(cleaned)
    except ValueError:
        return None


def amounts(line: str) -> list[float]:
    values = []
    for match in _NUMBER.finditer(line):
        value = to_float(match.group(1))
        if value is not None:
            values.append(value)
    return values


def end_amount(line: str) -> float | None:
    span = amount_span(line)
    return span[2] if span else None


def amount_span(text: str) -> tuple[int, int, float] | None:
    """Where the printed amount sits on a line, and what it is worth.

    Returns ``(start, end, value)``. A number that could be a pack size
    ("COKE 1 L") or a count is not accepted as a price.
    """
    match = _END_AMOUNT.search(text)
    if match:
        value = to_float(match.group(1))
        if value is not None:
            return match.start(1), match.end(1), value
    match = _TAX_CLASS_END.search(text)
    if match:
        value = to_float(match.group(1))
        if value is not None:
            return match.start(1), match.end(1), value
    # Amount followed by a very short marker ("2.49 A", "2.49 *"). Only money
    # with a decimal part is trusted here, otherwise "MILK 1 L" would become ₹1.
    for match in reversed(list(_NUMBER.finditer(text))):
        tail = text[match.end():].strip()
        if len(tail) <= _SHORT_TAIL and not any(character.isdigit() for character in tail):
            token = match.group(1)
            if "." in token or "," in token:
                value = to_float(token)
                if value is not None:
                    return match.start(1), match.end(1), value
    return None


def _money_values(text: str) -> list[float]:
    """Numbers on a line that are money, not item counts or percentages."""
    values = []
    for match in _NUMBER.finditer(text):
        tail = text[match.end():].lstrip()
        if tail.startswith("%"):
            continue
        if re.match(r"(?i)(items?|qty|count|pcs|nos|units?)\b", tail):
            continue
        value = to_float(match.group(1))
        if value is not None:
            values.append(value)
    return values


# --------------------------------------------------------------------------- #
# Dates
# --------------------------------------------------------------------------- #

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        candidate = date(year, month, day)
    except ValueError:
        return None
    if not (2000 <= candidate.year <= 2100):
        return None
    return candidate


def parse_date(text: str) -> date | None:
    """Day-first by default (Indian receipts); also handles ISO and month names."""
    # 2026-11-22 / 2026/11/22
    match = re.search(r"\b(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})\b", text)
    if match:
        found = _safe_date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        if found:
            return found
    # 22/11/2026 or 22-11-26
    match = re.search(r"\b(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})\b", text)
    if match:
        day, month, year = (int(part) for part in match.groups())
        year = year + 2000 if year < 100 else year
        found = _safe_date(year, month, day) or _safe_date(year, day, month)
        if found:
            return found
    # 22 Nov 2026 / Nov 22, 2026
    match = re.search(r"\b(\d{1,2})\s+([A-Za-z]{3,9})\.?\s+(20\d{2})\b", text)
    if match:
        month = _MONTHS.get(match.group(2).lower())
        if month:
            found = _safe_date(int(match.group(3)), month, int(match.group(1)))
            if found:
                return found
    match = re.search(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(20\d{2})\b", text)
    if match:
        month = _MONTHS.get(match.group(1).lower())
        if month:
            found = _safe_date(int(match.group(3)), month, int(match.group(2)))
            if found:
                return found
    return None


# --------------------------------------------------------------------------- #
# Product names, quantities and pack sizes
# --------------------------------------------------------------------------- #

_PACK = re.compile(
    r"(\d+(?:\.\d+)?)\s*(kg|kgs|kilogram|kilo|gm|gms|gram|grams|g|ml|millilitre|"
    r"milliliter|cc|ltr|litres|liters|litre|liter|lt|l|pcs|pc|pieces|piece|nos|"
    r"pack|pkt|packet|dozen)\b",
    re.I,
)

_LEADING_QTY = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(?:x|\*|@|nos\.?)\s+", re.I)
_QTY_AT_END = re.compile(r"\s+(\d+)\s*(?:x|\*)\s*$", re.I)
_UNIT_PRICE = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?)\s*[@x]\s*(\d[\d,]*(?:[.,]\d{1,2})?)\s*$", re.I
)


def parse_pack(name: str) -> tuple[float | None, str | None]:
    """Return (size, base_unit) normalised to grams / millilitres / count."""
    matches = list(_PACK.finditer(name))
    if not matches:
        return None, None
    match = matches[-1]
    size = float(match.group(1))
    unit = match.group(2).lower()
    if unit in MASS_UNITS:
        return round(size * MASS_UNITS[unit], 3), "g"
    if unit in VOLUME_UNITS:
        return round(size * VOLUME_UNITS[unit], 3), "ml"
    if unit in COUNT_UNITS:
        return round(size * COUNT_UNITS[unit], 3), "pcs"
    return None, None


def parse_quantity(name: str) -> tuple[float, str]:
    """Pull a leading or trailing multiplier out of a product name."""
    match = _LEADING_QTY.match(name)
    if match:
        return float(match.group(1)), name[match.end():].strip()
    match = _QTY_AT_END.search(name)
    if match:
        return float(match.group(1)), name[: match.start()].strip()
    return 1.0, name


def clean_name(name: str) -> str:
    cleaned = re.sub(r"\s+", " ", name).strip(" .-*:|\\t")
    # Trailing unit price left over from "Milk 2 @ 65.00" style lines.
    cleaned = re.sub(r"\s+\d+(?:[.,]\d+)?\s*@\s*$", "", cleaned)
    cleaned = re.sub(r"\s+\d+(?:[.,]\d{1,2})\s*$", "", cleaned)
    return cleaned.strip(" .-*:|\\t")


def guess_category(name: str) -> str:
    lowered = name.lower()
    for category, keywords in CATEGORY_KEYWORDS.items():
        if any(keyword in lowered for keyword in keywords):
            return category
    return "Other"


def _looks_like_metadata(line: str) -> bool:
    lowered = line.lower()
    return any(keyword in lowered for keyword in RECEIPT_KEYWORDS)


# --------------------------------------------------------------------------- #
# Line roles: item, subtotal, tax, discount, total, tender, metadata
# --------------------------------------------------------------------------- #

_GRAND_TOTAL = re.compile(
    r"\b(grand\s*total|total\s*(due|amount|payable|to\s*pay)?|amount\s*(due|payable)|"
    r"balance\s*(due|payable)|net\s*(amount|payable)|bill\s*(total|amount)|to\s*pay)",
    re.I,
)
_STRONG_TOTAL = re.compile(
    r"(grand\s*total|total\s*due|total\s*amount|amount\s*due|amount\s*payable|"
    r"balance\s*due|net\s*(amount|payable)|bill\s*total|to\s*pay)",
    re.I,
)
_TAX = re.compile(
    r"\b(tax|gst|cgst|sgst|igst|vat|sales\s*tax|service\s*tax|cess|levy|surcharge)\b",
    re.I,
)
_SUBTOTAL = re.compile(
    r"\b(sub\s*-?\s*total|subtotal|total\s*before|items?\s*total|merchandise|net\s*total)\b",
    re.I,
)
_DISCOUNT = re.compile(
    r"\b(discount|discounts|saving|savings|coupon|voucher|promo|offer|member\s*price|"
    r"reduced|markdown|less)\b",
    re.I,
)
_TENDER = re.compile(
    r"\b(cash|card|credit|debit|visa|mastercard|amex|upi|paid|payment|tender|tendered|"
    r"change|rounding|round\s*off|return|refund)\b",
    re.I,
)
_META_LINE = re.compile(
    r"\b(invoice|bill\s*(no|number)|gstin|hsn|sku|barcode|phone|mobile|tel|telephone|"
    r"date|time|cashier|operator|counter|terminal|auth|approval|ref|reference|"
    r"survey|feedback|points|rewards?|thank|welcome|visit\s*again|store\s*#|"
    r"www\.|http|order|table)\b",
    re.I,
)
_DATE_LIKE = re.compile(r"\b\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}\b|\b20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}\b")


def classify_line(text: str) -> str:
    """Give a line a role. Money lines are never treated as products."""
    if not _money_values(text):
        return "text"
    lowered = text.lower()
    if _SUBTOTAL.search(lowered):
        return "subtotal"
    if _TAX.search(lowered) and not _STRONG_TOTAL.search(lowered):
        # "TOTAL TAX 0.29" is tax, not the receipt total.
        return "tax"
    if _DISCOUNT.search(lowered) and not _STRONG_TOTAL.search(lowered):
        return "discount"
    if _GRAND_TOTAL.search(lowered):
        return "total"
    if _TENDER.search(lowered):
        return "tender"
    if _looks_like_metadata(text):
        return "meta"
    return "item"


# --------------------------------------------------------------------------- #
# Receipt parsing
# --------------------------------------------------------------------------- #

def _choose_total(
    lines: list[OcrLine], subtotal: float | None, tax: float, discount: float,
    items_total: float,
) -> tuple[float | None, str | None, str]:
    """Pick the final payable amount and say how reliable that pick is.

    A tax line can never win: it is classified separately. Among real total
    lines the strongest keyword wins, then the arithmetic cross-check, then the
    bottom-most candidate.
    """
    candidates = []
    for index, line in enumerate(lines):
        if classify_line(line.text) != "total":
            continue
        values = [value for value in _money_values(line.text) if value > 0]
        if not values:
            continue
        value = max(values)
        lowered = line.text.lower()
        score = 0
        if _STRONG_TOTAL.search(lowered):
            score += 4
        if re.match(r"\s*total\b", lowered):
            score += 2
        if _TAX.search(lowered):
            score -= 6
        if "sub" in lowered:
            score -= 6
        # What the lines above say this receipt should come to. A discount
        # legitimately puts the total below the subtotal, so compare against
        # the payable amount, never the subtotal alone.
        base = subtotal if subtotal is not None else (items_total or None)
        expected = round(base - discount + tax, 2) if base else None
        if expected is not None:
            if abs(value - expected) <= max(0.05, round(expected * 0.005, 2)):
                score += 3
            elif value + 0.01 < expected * 0.98:
                score -= 4
        candidates.append((score, index, value, line.text))

    if not candidates:
        return None, None, "none"

    best = max(candidates, key=lambda candidate: (candidate[0], candidate[1]))
    score, _, value, text = best
    if score >= 5:
        strength = "explicit"
    elif score >= 2:
        strength = "likely"
    else:
        strength = "weak"
    return value, text, strength


def _parse_items(lines: list[OcrLine]) -> tuple[list[dict], list[dict]]:
    """Turn product lines into rows, and list lines that looked like money but
    could not be read as a product."""
    items: list[dict] = []
    unreadable: list[dict] = []
    for line in lines:
        text = line.text
        role = classify_line(text)
        if role != "item":
            if (
                role in {"meta", "text"}
                and amount_span(text) is not None
                and not _DATE_LIKE.search(text)
                and not _META_LINE.search(text)
            ):
                unreadable.append({
                    "line": text,
                    "confidence": line.confidence,
                    "reason": "money on the line but no product name could be read",
                })
            continue
        span = amount_span(text)
        if span is None:
            continue
        start, end, amount = span
        if amount is None or amount <= 0 or amount > 1_000_000:
            continue

        raw_name = text[:start].strip()
        letters = sum(character.isalpha() for character in raw_name)
        visible = sum(not character.isspace() for character in raw_name)
        if letters < 2 or visible == 0 or letters / visible < 0.4:
            continue
        if _META_LINE.search(raw_name) or _DATE_LIKE.search(raw_name):
            continue
        if re.search(r"\d{6,}", raw_name) and letters < 8:
            continue  # barcode / item code rather than a name

        quantity, raw_name = parse_quantity(raw_name)
        unit_price = None
        match = _UNIT_PRICE.search(raw_name)
        if match:
            quantity = float(match.group(1)) or 1.0
            unit_price = to_float(match.group(2))
            raw_name = raw_name[: match.start()].strip()
        name = clean_name(raw_name)
        if len(name) < 2 or sum(character.isalpha() for character in name) < 2:
            continue
        if quantity <= 0:
            quantity = 1.0

        package_size, package_unit = parse_pack(name)
        line_unit = unit_price if unit_price is not None else round(amount / quantity, 2)
        name_confidence = _confidence_between(line, 0, start)
        price_confidence = _confidence_between(line, start, end)
        items.append({
            "ocr_product_name": name,
            "ocr_total_price": round(amount, 2),
            "quantity": quantity,
            "unit_price": line_unit,
            "package_size": package_size,
            "package_unit": package_unit,
            "category": guess_category(name),
            "ocr_line_text": text,
            "ocr_confidence": line.confidence,
            "ocr_name_confidence": name_confidence,
            "ocr_price_confidence": price_confidence,
            "needs_review": (
                (price_confidence is not None and price_confidence < 55)
                or (name_confidence is not None and name_confidence < 55)
            ),
        })
    return items, unreadable


def _confidence_between(line: OcrLine, start: int, end: int) -> float | None:
    """Mean word confidence over a character span of the line."""
    if not line.words:
        return line.confidence
    offset = 0
    scores = []
    for word in line.words:
        text, confidence = word[0], word[1]
        word_start, word_end = offset, offset + len(text)
        if word_end > start and word_start < end and confidence > 0:
            scores.append(confidence)
        offset = word_end + 1
    if scores:
        return round(sum(scores) / len(scores), 1)
    return line.confidence


def _financial_lines(lines: list[OcrLine], items_total: float) -> dict:
    """Read subtotal, tax, discount and total lines separately."""
    subtotal = None
    subtotal_text = None
    tax_total = 0.0
    tax_seen = False
    discount_total = 0.0
    discount_seen = False
    tax_texts: list[str] = []

    for line in lines:
        role = classify_line(line.text)
        values = _money_values(line.text)
        if role == "subtotal" and values:
            subtotal = max(values)
            subtotal_text = line.text
        elif role == "tax":
            tax_seen = True
            if "%" not in line.text and values:
                tax_total += max(values)
                tax_texts.append(line.text)
        elif role == "discount":
            discount_seen = True
            if values:
                discount_total += max(values)

    total, total_text, strength = _choose_total(
        lines, subtotal, round(tax_total, 2), round(discount_total, 2), items_total
    )
    return {
        "subtotal": round(subtotal, 2) if subtotal is not None else None,
        "subtotal_text": subtotal_text,
        "tax_total": round(tax_total, 2) if tax_seen else None,
        "tax_texts": tax_texts,
        "discount_total": round(discount_total, 2) if discount_seen else None,
        "receipt_total": round(total, 2) if total is not None else None,
        "total_text": total_text,
        "total_strength": strength,
    }


def _sections(
    lines: list[OcrLine], parsed: dict, meta: dict | None
) -> tuple[dict, list[str], list[str]]:
    """Which parts of a receipt are readable, unclear, or simply not in frame.

    ``absent`` means the photo does not contain that part; ``unreadable`` means
    something is there but could not be read. The two are never conflated.
    """
    texts = [line.text for line in lines]
    crop = (meta or {}).get("crop", {}) or {}
    sections: dict[str, dict] = {}

    def record(name: str, found: bool, keyword_seen: bool, crop_side: str | None,
               absent_detail: str, unclear_detail: str) -> None:
        if found:
            sections[name] = {"status": "ok", "detail": ""}
        elif keyword_seen:
            sections[name] = {"status": "unreadable", "detail": unclear_detail}
        else:
            detail = absent_detail
            if crop_side and crop.get(crop_side):
                detail = f"{absent_detail}; that edge of the receipt is outside the frame"
            sections[name] = {"status": "absent", "detail": detail}

    record(
        "store", bool(parsed.get("store_name")),
        bool(texts), "top",
        "no shop name was printed in view", "text at the top could not be read as a shop name",
    )
    record(
        "date", parsed.get("purchase_date") is not None,
        any(_DATE_LIKE.search(text) or "date" in text.lower() for text in texts), "top",
        "no purchase date was printed in view", "a date is printed but could not be read",
    )
    record(
        "items", bool(parsed.get("items")),
        bool(parsed.get("unreadable_lines")) or any(_money_values(text) for text in texts),
        None,
        "no product lines were found", "money lines were found but no product name was legible",
    )
    record(
        "subtotal", parsed.get("subtotal") is not None,
        any(_SUBTOTAL.search(text) for text in texts), "bottom",
        "no subtotal line in view", "a subtotal is printed but no amount could be read",
    )
    record(
        "tax", parsed.get("tax_total") is not None,
        any(_TAX.search(text) for text in texts), "bottom",
        "no tax line in view", "a tax line is printed but no amount could be read",
    )
    record(
        "total", parsed.get("receipt_total") is not None,
        any(_GRAND_TOTAL.search(text) for text in texts), "bottom",
        "no total line in view", "a total is printed but no amount could be read",
    )

    critical = ("store", "date", "items", "total")
    missing = [name for name in critical if sections[name]["status"] == "absent"]
    unclear = [name for name, state in sections.items() if state["status"] == "unreadable"]
    return sections, missing, unclear


def _validate(parsed: dict) -> dict:
    """Check the money against itself. Nothing here changes a value."""
    checks: list[dict] = []
    items_total = float(parsed["items_total"])
    subtotal = parsed.get("subtotal")
    tax = float(parsed.get("tax_total") or 0.0)
    discount = float(parsed.get("discount_total") or 0.0)
    total = parsed.get("receipt_total")

    def add(identifier: str, status: str, detail: str) -> None:
        checks.append({"id": identifier, "status": status, "detail": detail})

    if total is None:
        add("total_found", "fail", "no final total could be read from the receipt")
    else:
        add("total_found", "ok", f"final total read as {total:.2f}")

    if subtotal is not None:
        difference = round(items_total - float(subtotal), 2)
        tolerance = max(0.05, round(float(subtotal) * 0.01, 2))
        if abs(difference) <= tolerance:
            add("items_vs_subtotal", "ok",
                f"items add up to the printed subtotal ({items_total:.2f})")
        else:
            add("items_vs_subtotal", "warn",
                f"items add up to {items_total:.2f} but the printed subtotal is "
                f"{float(subtotal):.2f} ({difference:+.2f}) — a line may be missing or unread")
    elif items_total:
        # Plenty of tills print only a total. The lines are still checked
        # against that total below, so this is not a warning in itself.
        add("items_vs_subtotal", "ok", "no subtotal printed; the total is checked against the lines")

    if total is not None:
        base = float(subtotal) if subtotal is not None else items_total
        expected = round(base + tax - discount, 2)
        difference = round(float(total) - expected, 2)
        tolerance = max(0.05, round(abs(float(total)) * 0.01, 2))
        if abs(difference) <= tolerance:
            add("total_arithmetic", "ok",
                f"subtotal {base:.2f} + tax {tax:.2f} − discount {discount:.2f} "
                f"= the printed total {float(total):.2f}")
        else:
            add("total_arithmetic", "warn",
                f"total {float(total):.2f} does not equal subtotal {base:.2f} + tax "
                f"{tax:.2f} − discount {discount:.2f} ({difference:+.2f})")

    prices = [item["ocr_total_price"] for item in parsed.get("items", [])]
    if not prices:
        add("items_found", "fail", "no product line with a price could be read")
    elif any(price <= 0 for price in prices):
        add("items_found", "warn", "at least one line has no usable price")
    else:
        add("items_found", "ok", f"{len(prices)} product lines with prices")

    seen: dict[tuple[str, float], int] = {}
    for item in parsed.get("items", []):
        key = (item["ocr_product_name"].lower(), item["ocr_total_price"])
        seen[key] = seen.get(key, 0) + 1
    repeated = [name for (name, _), count in seen.items() if count > 1]
    if repeated:
        add("duplicates", "warn",
            "the same line appears twice (" + ", ".join(sorted(repeated)[:3]) +
            ") — if two photos overlap, remove one")

    gap = parsed.get("line_item_gap")
    if gap is not None and total is not None and abs(gap) > max(0.05, round(abs(float(total)) * 0.01, 2)):
        add("lines_add_up", "warn",
            f"items, discount and tax do not reach the total; {gap:+.2f} is unaccounted for")
    elif gap is not None and total is not None:
        add("lines_add_up", "ok", "items, discount and tax reconcile with the total")

    failing = [check for check in checks if check["status"] == "fail"]
    warning = [check for check in checks if check["status"] == "warn"]
    return {
        "checks": checks,
        "ok": not failing and not warning,
        "flags": [check["detail"] for check in checks if check["status"] != "ok"],
        "needs_confirmation": bool(failing) or any(
            check["id"] in {"items_vs_subtotal", "total_arithmetic"} and check["status"] == "warn"
            for check in checks
        ),
    }


def _level(score: float | None, high: float = 82.0, medium: float = 55.0) -> str:
    if score is None:
        return "low"
    if score >= high:
        return "high"
    if score >= medium:
        return "medium"
    return "low"


def _confidence(parsed: dict) -> dict:
    """Separate readings for names, prices, the total and the whole photo.

    Levels, not a percentage: an average OCR score says nothing about whether
    a particular price is right.
    """
    items = parsed.get("items", [])
    name_scores = [item["ocr_name_confidence"] for item in items
                   if item.get("ocr_name_confidence") is not None]
    price_scores = [item["ocr_price_confidence"] for item in items
                    if item.get("ocr_price_confidence") is not None]

    name_average = sum(name_scores) / len(name_scores) if name_scores else None
    price_average = sum(price_scores) / len(price_scores) if price_scores else None
    if not items:
        name = {"level": "low", "reason": "no product name was read"}
        price = {"level": "low", "reason": "no line price was read"}
    elif name_average is None:
        name = {"level": "unmeasured", "reason": "plain text input, no OCR confidence available"}
        price = {"level": "unmeasured", "reason": "plain text input, no OCR confidence available"}
    else:
        doubtful_names = sum(1 for score in name_scores if score < 82)
        name = {
            "level": _level(name_average),
            "reason": (
                f"{len(name_scores) - doubtful_names} of {len(name_scores)} product names "
                "were read without doubt"
                + (f"; {doubtful_names} read with less certainty" if doubtful_names else "")
            ),
        }
        doubtful_prices = sum(1 for score in price_scores if score < 82)
        price = {
            "level": _level(price_average),
            "reason": (
                f"{len(price_scores) - doubtful_prices} of {len(price_scores)} prices were "
                "read without doubt"
                + (f"; {doubtful_prices} read with less certainty" if doubtful_prices else "")
            ),
        }

    strength = parsed.get("total_strength", "none")
    total_value = parsed.get("receipt_total")
    arithmetic_ok = next(
        (check["status"] == "ok" for check in parsed["validation"]["checks"]
         if check["id"] == "total_arithmetic"), False,
    )
    if total_value is None:
        total = {"level": "low", "reason": "the final total was not read anywhere on the receipt"}
    elif strength == "explicit" and arithmetic_ok:
        total = {"level": "high", "reason": "an explicit total line, and the arithmetic agrees"}
    elif strength == "explicit":
        total = {"level": "medium", "reason": "an explicit total line, but the arithmetic does not reconcile"}
    elif strength == "likely":
        total = {"level": "medium", "reason": "a total line was read, without an explicit 'grand total'"}
    else:
        total = {"level": "low", "reason": "the total was inferred from a weak total line"}

    low_rows = sum(1 for item in items if item.get("needs_review"))
    if total["level"] == "low" or not items:
        overall_level = "low"
        overall_reason = "critical fields are missing"
    elif total["level"] == "high" and not low_rows and parsed["validation"]["ok"]:
        overall_level = "high"
        overall_reason = "every line was read clearly and the money reconciles"
    elif low_rows:
        overall_level = "medium"
        overall_reason = f"{low_rows} line(s) need a look before saving"
    elif not parsed["validation"]["ok"]:
        overall_level = "medium"
        overall_reason = "the totals could not be fully reconciled"
    else:
        overall_level = "medium"
        overall_reason = "a usable read, but not every field is beyond doubt"

    overall = {"level": overall_level, "reason": overall_reason}
    return {"name": name, "price": price, "total": total, "overall": overall}


def parse_receipt_lines(lines: list[OcrLine], meta: dict | None = None) -> dict:
    """Parse structured fields out of OCR lines.

    Every field is optional. Missing values stay ``None`` and are reported in
    ``sections`` / ``missing`` so the UI can ask for another photo instead of
    guessing.
    """
    clean_lines = [line for line in lines if line.text.strip()]
    texts = [line.text for line in clean_lines]

    purchase_date = None
    for text in texts[:25]:
        found = parse_date(text)
        if found:
            purchase_date = found
            break

    store_name = None
    for text in texts[:8]:
        letters = sum(character.isalpha() for character in text)
        visible = sum(not character.isspace() for character in text)
        if letters < 4 or visible == 0 or letters / visible < 0.5:
            continue
        if _looks_like_metadata(text) or _DATE_LIKE.search(text):
            continue
        if len(text) > 60 or _money_values(text):
            continue  # a line with a price is a purchase, not the shop's name
        store_name = text.strip()
        break

    items, unreadable_lines = _parse_items(clean_lines)
    items_total = round(sum(item["ocr_total_price"] for item in items), 2)
    financials = _financial_lines(clean_lines, items_total)
    discount_total = financials["discount_total"]
    tax_total = financials["tax_total"]
    receipt_total = financials["receipt_total"]

    confidence_values = [
        item["ocr_confidence"] for item in items if item["ocr_confidence"] is not None
    ]
    parsed = {
        "purchase_date": purchase_date,
        "receipt_total": receipt_total,
        "total_text": financials["total_text"],
        "total_strength": financials["total_strength"],
        "subtotal": financials["subtotal"],
        "subtotal_text": financials["subtotal_text"],
        "tax_total": tax_total,
        "tax_texts": financials["tax_texts"],
        "store_name": store_name,
        "items": items,
        "items_total": items_total,
        "discount_total": discount_total,
        "line_item_gap": (
            round(receipt_total - (items_total - (discount_total or 0.0) + (tax_total or 0.0)), 2)
            if receipt_total is not None else None
        ),
        "ocr_confidence": (
            round(sum(confidence_values) / len(confidence_values), 1)
            if confidence_values else None
        ),
        "unreadable_lines": unreadable_lines,
        "raw_text": "\n".join(texts),
        "photo_notes": list((meta or {}).get("notes", [])),
        "crop": dict((meta or {}).get("crop", {})),
    }
    sections, missing, unclear = _sections(clean_lines, parsed, meta)
    parsed["sections"] = sections
    parsed["missing"] = missing
    parsed["unclear"] = unclear
    parsed["validation"] = _validate(parsed)
    parsed["confidence"] = _confidence(parsed)

    # Which heading on the review form deserves a second look. Missing or
    # unreconciled fields are listed by name so the UI can mark them.
    review_fields: list[str] = []
    for check in parsed["validation"]["checks"]:
        if check["status"] == "ok":
            continue
        if check["id"] in {"items_vs_subtotal"}:
            review_fields.extend(["items", "subtotal"])
        elif check["id"] in {"total_arithmetic", "total_found", "lines_add_up"}:
            review_fields.append("total")
        elif check["id"] == "duplicates":
            review_fields.append("items")
    for section in missing + unclear:
        if section in {"store", "date", "items", "subtotal", "tax", "total"}:
            review_fields.append(section)
    parsed["review_fields"] = sorted(set(review_fields))
    return parsed


def parse_receipt(raw_text: str) -> dict:
    """Parse plain OCR text (no confidence available)."""
    lines = [OcrLine(line, None) for line in raw_text.splitlines() if line.strip()]
    return parse_receipt_lines(lines)


# --------------------------------------------------------------------------- #
# Several photos of the same receipt
# --------------------------------------------------------------------------- #

def _normalised(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", text.lower())).strip()


def _line_key(line: OcrLine) -> tuple[str, float | None]:
    span = amount_span(line.text)
    return _normalised(line.text), round(span[2], 2) if span else None


def _tokens(text: str) -> set[str]:
    return {token for token in _normalised(text).split() if len(token) > 2}


def merge_ocr_lines(groups: list[list[OcrLine]]) -> list[OcrLine]:
    """Join overlapping photos of one receipt without repeating a line.

    A line already read from an earlier photo is dropped. When the same price
    is printed but the text differs slightly (two crops of one receipt), the
    longer name wins: a cropped photo often cuts characters off.
    """
    merged: list[OcrLine] = []
    seen: set[tuple[str, float | None]] = set()
    for group in groups:
        local: set[tuple[str, float | None]] = set()
        for line in group:
            key = _line_key(line)
            if key in seen:
                continue
            duplicate_index = None
            if key[1] is not None:
                for index, existing in enumerate(merged):
                    existing_key = _line_key(existing)
                    if existing_key[1] != key[1]:
                        continue
                    first, second = _tokens(existing.text), _tokens(line.text)
                    if first and second and len(first & second) / max(len(first), len(second)) >= 0.6:
                        duplicate_index = index
                        break
            if duplicate_index is not None:
                existing = merged[duplicate_index]
                if len(line.text) > len(existing.text):
                    merged[duplicate_index] = line
                continue
            local.add(key)
            merged.append(line)
        seen |= local
    return merged


def parse_receipt_images(files: list[tuple[str, bytes]]) -> dict:
    """Read one or more photos of the same receipt and parse the union."""
    if not files:
        return parse_receipt_lines([])

    documents = [ocr_document_from_bytes(name, blob) for name, blob in files]
    merged = merge_ocr_lines([document["lines"] for document in documents])

    notes: list[str] = []
    seen_notes: set[str] = set()
    crop = {"top": False, "bottom": False, "left": False, "right": False, "known": False}
    for document in documents:
        for note in document["meta"].get("notes", []):
            if note not in seen_notes:
                seen_notes.add(note)
                notes.append(note)
        for side, value in (document["meta"].get("crop") or {}).items():
            if side == "known":
                crop["known"] = crop["known"] or bool(value)
            else:
                crop[side] = crop[side] or bool(value)

    meta = {"notes": notes, "crop": crop, "sources": len(documents)}
    parsed = parse_receipt_lines(merged, meta=meta)
    parsed["sources"] = [
        {
            "name": document["name"],
            "lines": len(document["lines"]),
            "pages": document.get("pages", 1),
            "notes": document["meta"].get("notes", []),
        }
        for document in documents
    ]
    parsed["photo_notes"] = notes
    parsed["photo_count"] = len(documents)
    return parsed


# --------------------------------------------------------------------------- #
# Small helpers kept for callers
# --------------------------------------------------------------------------- #

def uncertain_items(parsed: dict, threshold: float = 65.0) -> list[dict]:
    """Item rows Tesseract was not confident about."""
    return [
        item for item in parsed.get("items", [])
        if item.get("ocr_confidence") is not None and item["ocr_confidence"] < threshold
    ]


def receipt_date_or_today(parsed: dict) -> date:
    return parsed.get("purchase_date") or date.today()


def same_day(value) -> date:  # pragma: no cover - tiny helper for callers
    if isinstance(value, datetime):
        return value.date()
    return value
