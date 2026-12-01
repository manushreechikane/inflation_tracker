"""The OCR runtime: one engine, bundled language data, and a fingerprint.

Tesseract's output depends on which traineddata the host happens to have
installed and on which OCR engine mode is selected, so both are reported here
and a deployment can pin them with ``TESSDATA_DIR``.

Measurement before making this the default: bundling ``tessdata_best`` with
``--oem 1`` fused a printed tax flag into the price on six photo tests
(``"2.59 B"`` read as ``"2.598"``) and slowed the suite from 95 s to 233 s.
The data is therefore opt-in: ``TESSDATA_DIR`` selects it, the host's own data
is used otherwise, and every reading says which one it used.

``environment()`` and ``debug_snapshot()`` exist so a surprising reading can be
traced to the engine that produced it instead of guessed at.
"""
from __future__ import annotations

import hashlib
import os
import platform
from pathlib import Path

import numpy as np
import pytesseract

from config import settings

try:  # OpenCV is optional everywhere else; here it is only reported on.
    import cv2
except Exception:  # pragma: no cover - reported as absent
    cv2 = None

BUNDLED_TESSDATA = Path(__file__).resolve().parent / "data"
TRAINEDDATA_NAME = "eng.traineddata"
# Where distribution packages normally put the language data.
COMMON_DATA_DIRS = (
    Path("/usr/share/tesseract-ocr/5/tessdata"),
    Path("/usr/share/tesseract-ocr/4.00/tessdata"),
    Path("/usr/share/tessdata"),
    Path("/usr/local/share/tessdata"),
)


def traineddata_dir() -> Path | None:
    """The directory Tesseract should read language data from.

    An explicit ``TESSDATA_DIR`` wins; a copy bundled beside the parser is used
    next; otherwise the host's own installation is left alone.
    """
    if settings.TESSDATA_DIR:
        candidate = Path(settings.TESSDATA_DIR)
        if candidate.exists():
            return candidate
    if (BUNDLED_TESSDATA / TRAINEDDATA_NAME).exists():
        return BUNDLED_TESSDATA
    return None


def _host_data_dir() -> Path | None:
    """Best effort: the data directory the host's Tesseract actually uses."""
    for candidate in COMMON_DATA_DIRS:
        if (candidate / TRAINEDDATA_NAME).exists():
            return candidate
    prefix = os.environ.get("TESSDATA_PREFIX")
    if prefix and (Path(prefix) / TRAINEDDATA_NAME).exists():
        return Path(prefix)
    return None


def format_config(psm: int = 6) -> str:
    """The Tesseract command line every read uses.

    The engine mode is only pinned when we also pin the data: ``--oem 1``
    against a host's legacy data would select a model that may not exist there.
    """
    parts = [f"--psm {psm}"]
    directory = traineddata_dir()
    if directory is not None:
        parts.extend(["--oem 1", f'--tessdata-dir "{directory}"'])
    return " ".join(parts)


def configure() -> None:
    """Point pytesseract at the configured binary, once per process."""
    if settings.TESSERACT_CMD:
        pytesseract.pytesseract.tesseract_cmd = settings.TESSERACT_CMD


def traineddata_info() -> dict:
    """Size and digest of the language data in use, and where it came from."""
    configured = traineddata_dir()
    directory = configured or _host_data_dir()
    used_host = configured is None
    if directory is None:
        return {"path": None, "bytes": 0, "sha256": None,
                "bundled": False, "host": True}
    path = directory / TRAINEDDATA_NAME
    if not path.exists():
        return {"path": str(directory), "bytes": 0, "sha256": None,
                "bundled": False, "host": used_host}
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return {
        "path": str(path),
        "bytes": path.stat().st_size,
        "sha256": digest,
        "bundled": directory == BUNDLED_TESSDATA,
        "host": used_host,
    }


def environment() -> dict:
    """Everything that can change a reading, reported once."""
    configure()
    try:
        version = str(pytesseract.get_tesseract_version()).splitlines()[0]
    except Exception as exc:  # pragma: no cover - depends on the host binary
        version = f"unavailable ({exc.__class__.__name__})"
    try:
        languages = sorted(pytesseract.get_languages(config=format_config(6)))
    except Exception:  # pragma: no cover - depends on the host binary
        languages = []
    data = traineddata_info()
    return {
        "tesseract": version,
        "languages": languages,
        "traineddata": data,
        "engine_mode": "LSTM (--oem 1)" if traineddata_dir() else "host default",
        "psm_default": 6,
        "opencv": cv2.__version__ if cv2 is not None else None,
        "pytesseract": pytesseract.__version__,
        "numpy": np.__version__,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "tesseract_cmd": pytesseract.pytesseract.tesseract_cmd,
    }


def debug_snapshot(file_name: str, data: bytes) -> dict:
    """A reading's insides: input fingerprint, every variant, and its lines.

    Only called when ``DEBUG_OCR`` is on. It deliberately re-reads the image so
    the report describes the same bytes the user uploaded, including the
    variants the pipeline did not choose.
    """
    from modules.receipt_processing import imaging
    from modules.receipt_processing.receipt_processor import (
        _read_lines,
        classify_line,
        parse_receipt_lines,
    )

    configure()
    image, orientation_notes = imaging.open_image(data)
    prepared = imaging.prepare(image)
    variants = []
    for name, picture in prepared.variants:
        try:
            lines = _read_lines(picture, format_config(6))
        except Exception as exc:  # pragma: no cover - OCR failure is reported
            variants.append({"variant": name, "error": repr(exc), "lines": []})
            continue
        parsed = parse_receipt_lines(lines)
        variants.append({
            "variant": name,
            "size": list(picture.size),
            "lines": len(lines),
            "raw_text": "\n".join(line.text for line in lines),
            "roles": [
                {"text": line.text, "role": classify_line(line.text)}
                for line in lines
            ],
            "items": [
                {"name": item["ocr_product_name"], "price": item["ocr_total_price"]}
                for item in parsed.get("items", [])
            ],
            "total": parsed.get("receipt_total"),
        })
    return {
        "file": file_name,
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "environment": environment(),
        "notes": orientation_notes + list(prepared.notes),
        "prepared_size": list(prepared.image.size),
        "variants": variants,
    }
