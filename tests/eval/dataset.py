"""The evaluation dataset: clean sources, per-receipt truth and its manifest.

Layout of ``tests/eval/receipts``::

    <id>.jpg|png          the clean source image
    <id>.truth.json       hand-checked truth for that image
    manifest.csv          id, country, layout, quality tags, crop type

A source whose image is not checked out is simply absent from the dataset; the
harness reports the size it actually ran on instead of pretending to a number.
"""
from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image

RECEIPTS_DIR = Path(__file__).resolve().parent / "receipts"
MANIFEST = RECEIPTS_DIR / "manifest.csv"
ROOT = RECEIPTS_DIR.parents[2]


@dataclass
class Source:
    """One clean receipt and what it is supposed to say."""

    id: str
    truth: dict
    image: Image.Image
    country: str = ""
    layout: str = ""
    quality: str = ""
    crop: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def title(self) -> str:
        return f"{self.id} ({self.country or '?'}, {self.layout or 'layout unknown'})"


def _load_manifest() -> dict[str, dict]:
    if not MANIFEST.exists():
        return {}
    with MANIFEST.open(newline="", encoding="utf-8") as handle:
        return {row["id"]: row for row in csv.DictReader(handle)}


def _truth_path(name: str) -> Path:
    return RECEIPTS_DIR / f"{name}.truth.json"


def _image_path(name: str, record: dict | None = None) -> Path | None:
    """Where this receipt's clean image lives.

    An image beside its truth file is the normal case. The real photograph also
    lives under ``tests/fixtures/receipts`` because the photo regression test
    reads it there, and the manifest's ``source`` column names that path.
    """
    for suffix in (".jpg", ".jpeg", ".png"):
        candidate = RECEIPTS_DIR / f"{name}{suffix}"
        if candidate.exists():
            return candidate
    source = (record or {}).get("source") or ""
    if source:
        for base in (ROOT, RECEIPTS_DIR.parents[1], RECEIPTS_DIR):
            candidate = base / source
            if candidate.exists():
                return candidate
    fixture = RECEIPTS_DIR.parents[1] / "fixtures" / "receipts" / name
    for suffix in (".jpg", ".jpeg", ".png"):
        candidate = fixture.with_suffix(suffix)
        if candidate.exists():
            return candidate
    return None


def load_sources(only: list[str] | None = None) -> list[Source]:
    """Every receipt that has both an image and a truth file, in manifest order."""
    manifest = _load_manifest()
    names = list(manifest) or sorted(
        path.name.removesuffix(".truth.json")
        for path in RECEIPTS_DIR.glob("*.truth.json")
    )
    sources: list[Source] = []
    for name in names:
        if only and name not in only:
            continue
        image_path = _image_path(name, manifest.get(name))
        truth_path = _truth_path(name)
        if image_path is None or not truth_path.exists():
            continue
        with Image.open(io.BytesIO(image_path.read_bytes())) as image:
            image.load()
            picture = image.convert("RGB")
        record = manifest.get(name, {})
        sources.append(Source(
            id=name,
            truth=json.loads(truth_path.read_text(encoding="utf-8")),
            image=picture,
            country=record.get("country", ""),
            layout=record.get("layout", ""),
            quality=record.get("quality", ""),
            crop=record.get("crop", ""),
        ))
    return sources


def truth_by_id(name: str) -> dict:
    return json.loads(_truth_path(name).read_text(encoding="utf-8"))


def manifest_rows() -> list[dict]:
    return list(_load_manifest().values())
