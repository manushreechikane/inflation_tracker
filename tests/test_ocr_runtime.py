"""The OCR runtime is observable, and the same bytes give the same reading.

A receipt read that changes between two runs of the same bytes cannot be
debugged, and a read whose engine nobody can name cannot be compared. Both are
checked here. Pinning the language data is opt-in because bundling
``tessdata_best`` measurably regressed six photo tests (see ocr_runtime.py).
"""
from __future__ import annotations

import json
import shutil

import pytest

from config import settings
from modules.receipt_processing import ocr_runtime
from modules.receipt_processing.receipt_processor import parse_receipt_images
from tests.receipt_fixtures import render_layout

requires_tesseract = pytest.mark.skipif(
    shutil.which("tesseract") is None and not settings.TESSERACT_CMD,
    reason="Tesseract is not installed",
)


def _canonical(parsed: dict) -> str:
    """A comparable dump of everything a reading claims about the paper."""
    payload = {
        "store": parsed.get("store_name"),
        "date": str(parsed.get("purchase_date")) if parsed.get("purchase_date") else None,
        "currency": parsed.get("currency"),
        "subtotal": parsed.get("subtotal"),
        "tax": parsed.get("tax_total"),
        "discount": parsed.get("discount_total"),
        "total": parsed.get("receipt_total"),
        "strength": parsed.get("total_strength"),
        "items": [
            {
                "name": item.get("ocr_product_name"),
                "price": item.get("ocr_total_price"),
                "qty": item.get("quantity"),
            }
            for item in parsed.get("items") or []
        ],
        "roles": parsed.get("line_roles"),
        "ok": (parsed.get("validation") or {}).get("ok"),
    }
    return json.dumps(payload, sort_keys=True, ensure_ascii=False)


def test_an_explicit_data_directory_pins_the_engine_and_the_data(tmp_path, monkeypatch):
    (tmp_path / "eng.traineddata").write_bytes(b"stub")
    monkeypatch.setattr(settings, "TESSDATA_DIR", str(tmp_path))
    config = ocr_runtime.format_config(4)
    assert "--oem 1" in config
    assert "--psm 4" in config
    assert str(tmp_path) in config


def test_without_pinned_data_the_host_engine_is_left_alone(monkeypatch):
    monkeypatch.setattr(settings, "TESSDATA_DIR", "")
    monkeypatch.setattr(ocr_runtime, "BUNDLED_TESSDATA", ocr_runtime.Path("/nonexistent"))
    config = ocr_runtime.format_config(6)
    assert config == "--psm 6"


@requires_tesseract
def test_the_environment_is_reported_without_secrets():
    report = ocr_runtime.environment()
    assert report["tesseract"]
    assert report["opencv"]
    assert report["pytesseract"]
    assert "traineddata" in report
    assert "BLS_API_KEY" not in json.dumps(report)


@requires_tesseract
def test_the_language_data_in_use_is_identified():
    info = ocr_runtime.traineddata_info()
    # Either a real traineddata with a digest, or an honest "not found".
    assert info["bytes"] == 0 or (info["sha256"] and info["bytes"] > 1000)


@requires_tesseract
def test_the_same_bytes_read_the_same_way_twice():
    blob = render_layout("whole-foods")
    first = parse_receipt_images([("same.png", blob)])
    second = parse_receipt_images([("same.png", blob)])
    assert _canonical(first) == _canonical(second)


@requires_tesseract
def test_the_debug_snapshot_describes_the_input_and_every_variant():
    blob = render_layout("discount-summary")
    snapshot = ocr_runtime.debug_snapshot("discount.png", blob)
    assert snapshot["sha256"] and snapshot["bytes"] == len(blob)
    assert snapshot["environment"]["tesseract"]
    assert snapshot["variants"], "each prepared variant is described"
    for variant in snapshot["variants"]:
        assert "raw_text" in variant and "roles" in variant
