"""Vision-model receipt reading: the primary reader when the owner enables it.

Tesseract reads a poor phone photo badly: it fuses a printed tax flag into the
price, drops a row whose amount is on the next line, and cannot tell a
restated tax from a second one. A vision model reads the layout rather than
the pixels, so it is offered as the primary reader, with the Tesseract
pipeline kept unchanged as the fallback and as a cross-check.

Nothing here invents a value. A field the model cannot see is null, a response
that does not match the schema is rejected outright, and every number is
reconciled in ``vision_reconcile`` before the app shows it.
"""
from __future__ import annotations

import base64
import io
import json
import time
from typing import Callable

import requests
from PIL import Image, ImageOps

MAX_LONG_SIDE = 1600
JPEG_QUALITY = 90
DEFAULT_TIMEOUT = 30
ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
MONEY_TOLERANCE = 0.02

PROMPT = """You are a receipt transcription engine. Read the attached grocery receipt
photo and return ONLY JSON matching the schema. Rules: (1) Transcribe exactly
what is printed; do not correct, expand abbreviations, or guess. (2) If a
field is not visible or not legible, use null. Never invent or compute values
that are not printed. (3) An item is a purchased product only. Subtotal, tax,
savings, totals, payment, tax summaries, item counts, barcodes and store info
are not items. (4) If an item's price is on the following detail line (for
example '1 @ 2 for $6.00   $3.00 T'), attach the amount at the far right of
that line to the item above it and put the detail text in `detail`. (5) Keep
printed tax flags (T, F, B...) in `tax_flag`. (6) Discounts are negative.
(7) Give a date only if fully legible and unambiguous; otherwise null, with
the printed text in `date_text`. (8) Set `legibility` to clear, partial or
poor for each item. Set receipt_cropped.top/bottom true if parts of the
receipt are cut off. (9) Never output card numbers or personal data."""


class VisionError(Exception):
    """A vision response that cannot be used."""


class VisionSchemaError(VisionError):
    """The model returned JSON that does not follow the schema."""


def _money(name: str) -> dict:
    return {"type": "NUMBER", "nullable": True, "description": name}


def _text(name: str) -> dict:
    return {"type": "STRING", "nullable": True, "description": name}


_ITEM_PROPERTIES = {
    "name": {"type": "STRING", "description": "printed description, verbatim"},
    "quantity": {"type": "NUMBER", "nullable": True},
    "unit_price": _money("printed unit price"),
    "line_price": _money("amount charged for this line"),
    "tax_flag": _text("printed tax flag, e.g. T or F"),
    "detail": _text("offer or detail line printed under the item"),
    "legibility": {"type": "STRING", "enum": ["clear", "partial", "poor"]},
}

_TAX_PROPERTIES = {
    "name": {"type": "STRING"},
    "rate": {"type": "NUMBER", "nullable": True},
    "taxable": _money("taxable amount"),
    "tax": _money("tax charged"),
}

SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "store_name": _text("shop name as printed"),
        "date": _text("YYYY-MM-DD only when fully legible, else null"),
        "date_text": _text("the date as printed, even when ambiguous"),
        "currency": _text("ISO 4217 code when printed or unambiguous"),
        "items": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": _ITEM_PROPERTIES,
                "required": ["name", "quantity", "unit_price", "line_price",
                             "tax_flag", "detail", "legibility"],
                "propertyOrdering": list(_ITEM_PROPERTIES),
            },
        },
        "subtotal": _money("printed subtotal"),
        "discount_total": _money("printed discount, negative"),
        "tax_total": _money("printed tax total"),
        "receipt_total": _money("printed final total"),
        "item_count_printed": {"type": "INTEGER", "nullable": True},
        "payment": {
            "type": "OBJECT",
            "properties": {"method": _text("cash, card, UPI, ..."),
                           "amount": _money("amount paid")},
            "required": ["method", "amount"],
            "propertyOrdering": ["method", "amount"],
        },
        "tax_breakdown": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": _TAX_PROPERTIES,
                "required": ["name", "rate", "taxable", "tax"],
                "propertyOrdering": list(_TAX_PROPERTIES),
            },
        },
        "receipt_cropped": {
            "type": "OBJECT",
            "properties": {"top": {"type": "BOOLEAN"}, "bottom": {"type": "BOOLEAN"}},
            "required": ["top", "bottom"],
            "propertyOrdering": ["top", "bottom"],
        },
    },
    "required": [
        "store_name", "date", "date_text", "currency", "items", "subtotal",
        "discount_total", "tax_total", "receipt_total", "item_count_printed",
        "payment", "tax_breakdown", "receipt_cropped",
    ],
    "propertyOrdering": [
        "store_name", "date", "date_text", "currency", "items", "subtotal",
        "discount_total", "tax_total", "receipt_total", "item_count_printed",
        "payment", "tax_breakdown", "receipt_cropped",
    ],
}


# --------------------------------------------------------------------------- #
# The image that is sent
# --------------------------------------------------------------------------- #

def prepare_image(data: bytes) -> bytes:
    """Fix EXIF rotation, strip all metadata, cap the long side, re-encode.

    A phone photo carries the camera model, often GPS, and sometimes a
    thumbnail of the scene. None of that goes to a third party, and shrinking
    a large photo keeps the upload quick without inventing pixels: it is never
    upscaled.
    """
    with Image.open(io.BytesIO(data)) as opened:
        opened.load()
        upright = ImageOps.exif_transpose(opened).convert("RGB")
    # Re-encoding through a fresh image object drops EXIF, ICC and XMP.
    clean = Image.frombytes("RGB", upright.size, upright.tobytes())
    width, height = clean.size
    long_side = max(width, height)
    if long_side > MAX_LONG_SIDE:
        scale = MAX_LONG_SIDE / float(long_side)
        clean = clean.resize(
            (max(1, round(width * scale)), max(1, round(height * scale))),
            Image.LANCZOS,
        )
    buffer = io.BytesIO()
    clean.save(buffer, format="JPEG", quality=JPEG_QUALITY)
    return buffer.getvalue()


# --------------------------------------------------------------------------- #
# Strict validation of what came back
# --------------------------------------------------------------------------- #

def _number(value, field: str, *, allow_negative: bool = False) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise VisionSchemaError(f"{field} must be a number or null")
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        raise VisionSchemaError(f"{field} is not a finite number")
    if number < 0 and not allow_negative:
        raise VisionSchemaError(f"{field} cannot be negative")
    return round(number, 2)


def _string(value, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise VisionSchemaError(f"{field} must be a string or null")
    return value.strip() or None


def _object(value, field: str, keys: list[str]) -> dict:
    if not isinstance(value, dict):
        raise VisionSchemaError(f"{field} must be an object")
    missing = [key for key in keys if key not in value]
    if missing:
        raise VisionSchemaError(f"{field} is missing {', '.join(missing)}")
    extra = [key for key in value if key not in keys]
    if extra:
        raise VisionSchemaError(f"{field} has unexpected {', '.join(extra)}")
    return value


def _items(value) -> list[dict]:
    if not isinstance(value, list):
        raise VisionSchemaError("items must be a list")
    cleaned = []
    for index, raw in enumerate(value):
        item = _object(raw, f"items[{index}]", list(_ITEM_PROPERTIES))
        name = _string(item["name"], f"items[{index}].name")
        if not name:
            raise VisionSchemaError(f"items[{index}] has no name")
        legibility = item["legibility"]
        if legibility not in {"clear", "partial", "poor"}:
            raise VisionSchemaError(f"items[{index}].legibility is invalid")
        cleaned.append({
            "name": name,
            "quantity": _number(item["quantity"], "quantity"),
            "unit_price": _number(item["unit_price"], "unit_price"),
            "line_price": _number(item["line_price"], "line_price", allow_negative=True),
            "tax_flag": _string(item["tax_flag"], "tax_flag"),
            "detail": _string(item["detail"], "detail"),
            "legibility": legibility,
        })
    return cleaned


def _tax_breakdown(value) -> list[dict]:
    if not isinstance(value, list):
        raise VisionSchemaError("tax_breakdown must be a list")
    cleaned = []
    for index, raw in enumerate(value):
        row = _object(raw, f"tax_breakdown[{index}]", list(_TAX_PROPERTIES))
        cleaned.append({
            "name": _string(row["name"], "name") or "",
            "rate": _number(row["rate"], "rate"),
            "taxable": _number(row["taxable"], "taxable"),
            "tax": _number(row["tax"], "tax", allow_negative=True),
        })
    return cleaned


def _date(value) -> str | None:
    text = _string(value, "date")
    if text is None:
        return None
    from datetime import date as _date_type

    try:
        year, month, day = (int(part) for part in text.split("-"))
        _date_type(year, month, day)
    except (ValueError, TypeError):
        raise VisionSchemaError("date must be YYYY-MM-DD or null") from None
    return text


def validate_payload(payload) -> dict:
    """Turn a model response into the exact shape the rest of the app expects.

    Raises ``VisionSchemaError`` for anything that does not conform: a string
    where a number belongs, an unknown top-level key, an impossible date. A
    rejected response makes the caller fall back rather than guess.
    """
    if not isinstance(payload, dict):
        raise VisionSchemaError("the response is not a JSON object")
    expected = list(SCHEMA["properties"])
    missing = [key for key in expected if key not in payload]
    if missing:
        raise VisionSchemaError("missing " + ", ".join(missing))
    extra = [key for key in payload if key not in expected]
    if extra:
        raise VisionSchemaError("unexpected " + ", ".join(extra))

    payment = _object(payload["payment"], "payment", ["method", "amount"])
    cropped = _object(payload["receipt_cropped"], "receipt_cropped", ["top", "bottom"])
    for key in ("top", "bottom"):
        if not isinstance(cropped[key], bool):
            raise VisionSchemaError(f"receipt_cropped.{key} must be true or false")

    count = payload["item_count_printed"]
    if count is not None:
        if isinstance(count, bool) or not isinstance(count, int):
            raise VisionSchemaError("item_count_printed must be an integer or null")
        if count < 0:
            raise VisionSchemaError("item_count_printed cannot be negative")

    return {
        "store_name": _string(payload["store_name"], "store_name"),
        "date": _date(payload["date"]),
        "date_text": _string(payload["date_text"], "date_text"),
        "currency": _string(payload["currency"], "currency"),
        "items": _items(payload["items"]),
        "subtotal": _number(payload["subtotal"], "subtotal"),
        "discount_total": _number(payload["discount_total"], "discount_total",
                                  allow_negative=True),
        "tax_total": _number(payload["tax_total"], "tax_total"),
        "receipt_total": _number(payload["receipt_total"], "receipt_total"),
        "item_count_printed": count,
        "payment": {
            "method": _string(payment["method"], "payment.method"),
            "amount": _number(payment["amount"], "payment.amount"),
        },
        "tax_breakdown": _tax_breakdown(payload["tax_breakdown"]),
        "receipt_cropped": {"top": cropped["top"], "bottom": cropped["bottom"]},
    }


# --------------------------------------------------------------------------- #
# The readers
# --------------------------------------------------------------------------- #

class VisionReader:
    """A source of receipt readings. ``read`` returns None when unavailable."""

    name = "vision"

    def read(self, image_bytes: bytes) -> dict | None:  # pragma: no cover - base
        raise NotImplementedError

    def enabled(self) -> bool:
        return True


class GeminiReader(VisionReader):
    """Gemini's JSON-mode endpoint, asked for a strict response schema."""

    name = "gemini"

    def __init__(
        self,
        model: str,
        api_key: str,
        timeout: float = DEFAULT_TIMEOUT,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not model or not api_key:
            raise ValueError("a model and an API key are both required")
        self.model = model
        self.api_key = api_key
        self.timeout = timeout
        self.session = session or requests.Session()
        self._sleep = sleep

    def _body(self, jpeg: bytes) -> dict:
        return {
            "contents": [{
                "role": "user",
                "parts": [
                    {"text": PROMPT},
                    {"inline_data": {
                        "mime_type": "image/jpeg",
                        "data": base64.b64encode(jpeg).decode("ascii"),
                    }},
                ],
            }],
            "generationConfig": {
                "temperature": 0,
                "responseMimeType": "application/json",
                "responseSchema": SCHEMA,
            },
        }

    @staticmethod
    def _text_from_response(payload: dict) -> str | None:
        try:
            candidates = payload["candidates"]
            parts = candidates[0]["content"]["parts"]
        except (KeyError, IndexError, TypeError):
            return None
        texts = [part.get("text") for part in parts if isinstance(part, dict)]
        joined = "".join(text for text in texts if text)
        return joined or None

    def read(self, image_bytes: bytes) -> dict | None:
        """Read one image. Returns None on any failure; never raises.

        One retry only, and only for a rate limit or a server fault: those can
        pass. A schema violation will not, so it is not retried.
        """
        try:
            jpeg = prepare_image(image_bytes)
        except Exception:
            return None
        url = ENDPOINT.format(model=self.model)
        timeout = min(float(self.timeout), DEFAULT_TIMEOUT)
        for attempt in (0, 1):
            try:
                response = self.session.post(
                    url,
                    json=self._body(jpeg),
                    headers={
                        "x-goog-api-key": self.api_key,
                        "content-type": "application/json",
                    },
                    timeout=timeout,
                )
            except requests.RequestException:
                if attempt == 0:
                    self._sleep(1.0)
                    continue
                return None
            if response.status_code in {429, 500, 502, 503, 504} and attempt == 0:
                self._sleep(2.0)
                continue
            if response.status_code != 200:
                return None
            try:
                envelope = response.json()
            except ValueError:
                return None
            text = self._text_from_response(envelope)
            if not text:
                return None
            try:
                return validate_payload(json.loads(text))
            except (json.JSONDecodeError, VisionSchemaError):
                return None
        return None


def reader_from_secrets(secrets) -> VisionReader | None:
    """Build the configured reader, or None when the owner has not enabled it.

    The model name is configuration, never a constant in the code: which model
    a deployment may call is the owner's decision.
    """
    try:
        model = str(secrets.get("GEMINI_MODEL") or "").strip()
        api_key = str(secrets.get("GEMINI_API_KEY") or "").strip()
    except Exception:
        return None
    if not model or not api_key:
        return None
    try:
        return GeminiReader(model=model, api_key=api_key)
    except ValueError:
        return None


def reader_from_streamlit() -> VisionReader | None:
    """``reader_from_secrets`` against the app's own secrets; safe without them."""
    try:
        import streamlit as st

        return reader_from_secrets(st.secrets)
    except Exception:
        return None


def is_configured() -> bool:
    return reader_from_streamlit() is not None
