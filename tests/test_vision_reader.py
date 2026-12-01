"""The vision reader: request shape, strict parsing, and reconciliation.

No test here touches the network. A ``VisionReader`` that returns the paper's
ground truth proves the happy path; every corrupted reading proves that a
model's mistake is named and never saved as fact.
"""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
import requests
from PIL import Image

from modules.receipt_processing.receipt_processor import parse_receipt_images
from modules.receipt_processing.vision_reader import (
    GeminiReader,
    VisionSchemaError,
    prepare_image,
    reader_from_secrets,
    validate_payload,
)
from modules.receipt_processing.vision_reconcile import reconcile, to_parsed

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "receipts"
PHOTO = FIXTURES / "whole_foods_01.jpg"
TRUTH_FILE = FIXTURES / "whole_foods_01.expected.json"


def truth_payload() -> dict:
    """The ground truth, in the vision schema."""
    truth = json.loads(TRUTH_FILE.read_text())
    items = []
    for item in truth["items"]:
        items.append({
            "name": item["name"],
            "quantity": 1,
            "unit_price": item["price"],
            "line_price": item["price"],
            "tax_flag": item["tax_class"],
            "detail": "1 @ 2 for $6.00" if item["tax_class"] == "T" else None,
            "legibility": "clear",
        })
    return {
        "store_name": truth["store_name"],
        "date": None,
        "date_text": None,
        "currency": "USD",
        "items": items,
        "subtotal": truth["subtotal"],
        "discount_total": truth["discount_total"],
        "tax_total": truth["tax_total"],
        "receipt_total": truth["receipt_total"],
        "item_count_printed": truth["sold_items"],
        "payment": {"method": "VISA", "amount": truth["payment_total"]},
        "tax_breakdown": [
            {"name": row["label"], "rate": None,
             "taxable": 3.10 if index == 0 else 6.50, "tax": row["amount"]}
            for index, row in enumerate(truth["tax_breakdown"])
        ],
        "receipt_cropped": {"top": False, "bottom": False},
    }


class StubReader:
    """A reader that returns a fixed response, like a model that answered."""

    name = "stub"

    def __init__(self, payload):
        self.payload = payload
        self.calls = 0

    def read(self, image_bytes: bytes):
        self.calls += 1
        return self.payload


class FailingReader:
    name = "failing"

    def read(self, image_bytes: bytes):
        raise TimeoutError("the model did not answer")


class FakeResponse:
    def __init__(self, status_code: int, body: dict | None = None, text: str | None = None):
        self.status_code = status_code
        self._body = body
        self._text = text

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"url": url, "json": json, "headers": headers,
                           "timeout": timeout})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def envelope(payload) -> dict:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return {"candidates": [{"content": {"parts": [{"text": text}]}}]}


def _read_photo(payload) -> dict:
    return parse_receipt_images(
        [(PHOTO.name, PHOTO.read_bytes())], vision_reader=StubReader(payload)
    )


def _read_clean(payload) -> dict:
    """Read the clean rendered layout, whose on-device reading reconciles."""
    from tests.receipt_fixtures import render_layout

    return parse_receipt_images(
        [("whole-foods.png", render_layout("whole-foods"))],
        vision_reader=StubReader(payload),
    )


# --------------------------------------------------------------------------- #
# The happy path
# --------------------------------------------------------------------------- #

@pytest.mark.skipif(not PHOTO.exists(), reason="photo fixture not present")
def test_a_truthful_reading_matches_the_paper_exactly():
    truth = json.loads(TRUTH_FILE.read_text())
    parsed = _read_photo(truth_payload())

    assert parsed["source"] == "vision"
    assert parsed["store_name"] == truth["store_name"]
    assert parsed["purchase_date"] is None  # blurred band: blank, never today
    assert parsed["subtotal"] == truth["subtotal"]
    assert parsed["discount_total"] == truth["discount_total"]
    assert parsed["tax_total"] == truth["tax_total"]
    assert parsed["receipt_total"] == truth["receipt_total"]
    assert len(parsed["items"]) == truth["sold_items"]
    assert {item["ocr_product_name"]: item["ocr_total_price"]
            for item in parsed["items"]} == {
        item["name"]: item["price"] for item in truth["items"]
    }
    assert parsed["validation"]["ok"] is True
    assert parsed["validation"]["needs_confirmation"] is False
    assert parsed["review_fields"] == []
    assert all(item["source"] == "vision" for item in parsed["items"])


@pytest.mark.skipif(not PHOTO.exists(), reason="photo fixture not present")
def test_the_on_device_reading_is_kept_as_a_cross_check():
    parsed = _read_photo(truth_payload())
    assert "on_device_reading" in parsed
    assert "items" in parsed["on_device_reading"]


# --------------------------------------------------------------------------- #
# Corruption: every mistake is named, none is saved as fact
# --------------------------------------------------------------------------- #

def _corrupt(**changes) -> dict:
    payload = truth_payload()
    payload.update(changes)
    return payload


def _corrupted_total():
    return _corrupt(receipt_total=90.23)


def _missing_item():
    payload = truth_payload()
    payload["items"] = payload["items"][:3]
    return payload


def _swapped_prices():
    payload = truth_payload()
    payload["items"][0]["line_price"] = 4.99
    payload["items"][2]["line_price"] = 3.29
    return payload


def _phantom_item():
    payload = truth_payload()
    payload["items"].append({
        "name": "2 FOR", "quantity": 1, "unit_price": 3.00,
        "line_price": 3.00, "tax_flag": "T", "detail": None, "legibility": "clear",
    })
    return payload


@pytest.mark.skipif(not PHOTO.exists(), reason="photo fixture not present")
@pytest.mark.parametrize("build, expected_check", [
    (_corrupted_total, "totals_reconcile"),
    (_missing_item, "item_count_matches"),
    (_phantom_item, "items_to_subtotal"),
])
def test_a_corrupted_reading_is_flagged_never_ok(build, expected_check):
    payload = build()
    parsed = _read_photo(payload)
    checks = {check["id"]: check for check in parsed["validation"]["checks"]}
    assert expected_check in checks
    assert checks[expected_check]["status"] == "warn"
    assert parsed["validation"]["ok"] is False
    assert parsed["validation"]["needs_confirmation"] is True
    # Nothing is repaired: the value stays what the model said.
    if build is _corrupted_total:
        assert parsed["receipt_total"] == 90.23
    if build is _missing_item:
        assert len(parsed["items"]) == 3
    if build is _phantom_item:
        assert len(parsed["items"]) == 5


@pytest.mark.skipif(not PHOTO.exists(), reason="photo fixture not present")
def test_swapped_prices_are_caught_by_the_on_device_cross_check():
    """Both readers see all four lines, but the AI puts two prices on the wrong
    names. The arithmetic still balances, so only the cross-check can catch it."""
    parsed = _read_clean(_swapped_prices())
    checks = {check["id"]: check for check in parsed["validation"]["checks"]}
    assert "prices_agree_with_on_device" in checks
    assert checks["prices_agree_with_on_device"]["status"] == "warn"
    assert parsed["validation"]["ok"] is False
    # The swap is reported, not corrected.
    assert {item["ocr_product_name"]: item["ocr_total_price"]
            for item in parsed["items"]}["GRMNY OG BABY CARROTS"] == 4.99


def test_a_poorly_legible_row_is_marked_for_review():
    payload = truth_payload()
    payload["items"][0]["legibility"] = "poor"
    parsed = to_parsed(payload)
    assert parsed["items"][0]["needs_review"] is True
    assert parsed["validation"]["ok"] is False


def test_a_cut_off_receipt_says_which_edge_is_missing():
    payload = truth_payload()
    payload["receipt_cropped"] = {"top": True, "bottom": True}
    payload["store_name"] = None
    payload["date"] = None
    payload["receipt_total"] = None
    payload["payment"] = {"method": None, "amount": None}
    parsed = to_parsed(payload)
    assert parsed["crop"]["top"] is True
    assert "store" in parsed["missing"]
    assert "total" in parsed["missing"]
    assert parsed["receipt_total"] is None


# --------------------------------------------------------------------------- #
# The reader protocol: disabled, failing, malformed, retried
# --------------------------------------------------------------------------- #

def test_no_key_or_no_model_means_the_reader_is_disabled():
    assert reader_from_secrets({}) is None
    assert reader_from_secrets({"GEMINI_MODEL": "some-model"}) is None
    assert reader_from_secrets({"GEMINI_API_KEY": "key"}) is None
    reader = reader_from_secrets({"GEMINI_MODEL": "chosen-model", "GEMINI_API_KEY": "k"})
    assert isinstance(reader, GeminiReader)
    # The model is configuration, not a constant in the code.
    assert reader.model == "chosen-model"


@pytest.mark.skipif(not PHOTO.exists(), reason="photo fixture not present")
def test_a_failing_reader_falls_back_to_the_on_device_pipeline():
    parsed = parse_receipt_images(
        [(PHOTO.name, PHOTO.read_bytes())], vision_reader=FailingReader()
    )
    assert "vision" not in parsed
    assert any("AI reader failed" in note for note in parsed["photo_notes"])


def test_a_non_json_answer_is_rejected_and_falls_back():
    reader = GeminiReader(
        model="m", api_key="k",
        session=FakeSession([FakeResponse(200, envelope("I cannot read this"))]),
    )
    assert reader.read(render_blob()) is None


def test_a_schema_violation_is_rejected():
    payload = truth_payload()
    payload["subtotal"] = "13.87"  # a string is not a number
    with pytest.raises(VisionSchemaError):
        validate_payload(payload)
    payload = truth_payload()
    payload["unexpected"] = True
    with pytest.raises(VisionSchemaError):
        validate_payload(payload)
    payload = truth_payload()
    del payload["tax_breakdown"]
    with pytest.raises(VisionSchemaError):
        validate_payload(payload)


def test_a_rate_limit_is_retried_once_and_then_used():
    slept = []
    session = FakeSession([
        FakeResponse(429),
        FakeResponse(200, envelope(truth_payload())),
    ])
    reader = GeminiReader(model="m", api_key="k", session=session,
                          sleep=slept.append)
    result = reader.read(render_blob())
    assert result["receipt_total"] == 14.16
    assert len(session.calls) == 2
    assert slept == [2.0]


def test_a_timeout_returns_none_after_one_retry():
    slept = []
    session = FakeSession([requests.Timeout(), requests.Timeout()])
    reader = GeminiReader(model="m", api_key="k", session=session,
                          sleep=slept.append)
    assert reader.read(render_blob()) is None
    assert len(session.calls) == 2
    assert slept == [1.0]


def test_the_request_asks_for_json_and_never_puts_the_key_in_the_url():
    session = FakeSession([FakeResponse(200, envelope(truth_payload()))])
    reader = GeminiReader(model="some-model", api_key="secret-key", session=session)
    assert reader.read(render_blob()) is not None
    call = session.calls[0]
    assert "secret-key" not in call["url"]
    assert call["headers"]["x-goog-api-key"] == "secret-key"
    config = call["json"]["generationConfig"]
    assert config["responseMimeType"] == "application/json"
    assert config["responseSchema"]["properties"]["items"]["type"] == "ARRAY"
    assert call["timeout"] <= 30


def test_a_huge_photo_is_shrunk_and_has_no_metadata():
    image = Image.new("RGB", (1000, 3000), "white")
    exif = Image.Exif()
    exif[0x0112] = 6              # rotate 90°
    exif[0x013B] = "someone"      # artist
    exif[0x010F] = "a phone"      # make
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", exif=exif)
    prepared = prepare_image(buffer.getvalue())
    with Image.open(io.BytesIO(prepared)) as clean:
        assert clean.format == "JPEG"
        assert max(clean.size) == 1600
        # Orientation 6 means the tall photo is shown landscape.
        assert clean.size == (1600, 533)
        assert not dict(clean.getexif())


def test_a_small_photo_is_never_upscaled():
    image = Image.new("RGB", (400, 1026), "white")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    with Image.open(io.BytesIO(prepare_image(buffer.getvalue()))) as clean:
        assert clean.size == (400, 1026)


def render_blob() -> bytes:
    image = Image.new("RGB", (400, 600), "white")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def test_reconciling_a_payload_without_tesseract_still_checks_the_arithmetic():
    payload = truth_payload()
    assert reconcile(payload)["ok"] is True
    broken = truth_payload()
    broken["receipt_total"] = 15.00
    result = reconcile(broken)
    assert result["ok"] is False
    assert "total" in result["review_fields"]
