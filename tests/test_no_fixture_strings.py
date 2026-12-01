"""Production code must not know any test receipt.

A parser that recognises a shop's name, a product or a total reads the test
fixture, not the paper. Chain lists and label packs are data files, not logic,
so only code is scanned here.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# The demo seed and the drawn sample receipts *are* data: they exist so a new
# account has a basket, not so the parser can recognise a shop. The rule this
# file enforces is about recognition logic, so those two are left out.
DATA_MODULES = {
    ROOT / "modules" / "data_management" / "seed.py",
    ROOT / "modules" / "receipt_processing" / "sample_receipts.py",
}

PRODUCTION = [ROOT / "app.py", *list((ROOT / "modules").rglob("*.py")),
              *list((ROOT / "ui").rglob("*.py")), *list((ROOT / "config").rglob("*.py"))]

# Names, shops and totals that only exist in the test receipts.
FORBIDDEN = [
    "BABY CARROTS", "JALAPENO HUMMUS", "SWEETFIRE", "SWEETPE", "DETOX TEA",
    "SOURDOUGH LOAF", "FREE RANGE EGGS", "OAT MILK", "AASHIRVAAD", "AMUL TONED",
    "TOOR DAL", "FORTUNE SUNFLOWER", "TATA SALT", "SURF EXCEL", "BRITANNIA",
    "WHOLE FOODS", "GREEN GROCER", "NILGIRIS", "MORE SUPERMARKET", "SHREE GANESH",
    "13.87", "14.16", "1850.00", "1881.00",
]


def test_no_production_file_contains_a_fixture_string():
    offenders = []
    for path in PRODUCTION:
        if not path.exists() or "data" in path.parts or path in DATA_MODULES:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore").upper()
        for needle in FORBIDDEN:
            if needle in text:
                offenders.append(f"{path.relative_to(ROOT)}: {needle}")
    assert not offenders, (
        "production code recognises test-receipt content:\n" + "\n".join(offenders)
    )


def test_the_label_packs_are_data_not_code():
    """Label packs and chain lists live beside the parser as JSON."""
    config = ROOT / "config"
    assert (config / "labels" / "en_us.json").exists()
    assert (config / "labels" / "en_in.json").exists()
    assert (config / "chains.json").exists()
