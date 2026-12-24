"""Glyph advances, needed to take single letters out of a text string
without moving the rest. `metrics` returns None for fonts it cannot read
exactly; their text is left to MuPDF (see textlayer.remove)."""

from __future__ import annotations

from dataclasses import dataclass, field

import pikepdf
import pymupdf

# Normal letters are judged by a box from descender to cap height. Fonts of
# oversized symbols (e.g. TeX's cmex) hang far below the line: use their own.
ASCENT, DESCENT = 0.80, 0.24
_STD = {"Helvetica": "helv", "Times": "tiro", "Courier": "cour", "Arial": "helv", "TimesNewRoman": "tiro"}
_BOLD = {"helv": ("helv", "hebo", "heit", "hebi"), "tiro": ("tiro", "tibo", "tiit", "tibi"),
         "cour": ("cour", "cobo", "coit", "cobi")}


@dataclass
class Metrics:
    bytes_per_code: int = 1
    widths: dict[int, float] = field(default_factory=dict)  # text space, per unit of font size
    default: float = 0.0
    ascent: float = ASCENT
    descent: float = DESCENT  # positive, below the baseline

    def codes(self, data: bytes) -> list[bytes]:
        n = self.bytes_per_code
        return [data[i: i + n] for i in range(0, len(data), n)]

    def width(self, code: bytes) -> float:
        return self.widths.get(int.from_bytes(code, "big"), self.default)


def vertical_extent(ascent: float, descent: float) -> tuple[float, float]:
    """(ascent, descent) to judge letters by, from the font's own values
    (descent negative)."""
    if descent < -0.7 or 0 < ascent < 0.3:
        return max(ascent, ASCENT), max(-descent, DESCENT)
    return ASCENT, DESCENT


def metrics(font, cache: dict) -> Metrics | None:
    if font is None:
        return None
    key = font.objgen
    if key == (0, 0):
        return _build(font)
    if key not in cache:
        cache[key] = _build(font)
    return cache[key]


def _build(font) -> Metrics | None:
    try:
        return _composite(font) if font.get("/Subtype") == "/Type0" else _simple(font)
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, pikepdf.PdfError):
        return None


def _composite(font) -> Metrics | None:
    if font.get("/Encoding") != "/Identity-H":
        return None
    cid = font.DescendantFonts[0]
    m = Metrics(bytes_per_code=2, default=float(cid.get("/DW", 1000)) / 1000)
    items = list(cid.get("/W", []))
    i = 0
    while i < len(items):
        start = int(items[i])
        if isinstance(items[i + 1], pikepdf.Array):
            for k, w in enumerate(items[i + 1]):
                m.widths[start + k] = float(w) / 1000
            i += 2
        else:
            for c in range(start, int(items[i + 1]) + 1):
                m.widths[c] = float(items[i + 2]) / 1000
            i += 3
    _extent(m, cid.get("/FontDescriptor"))
    return m


def _simple(font) -> Metrics | None:
    m = Metrics()
    scale = 0.001
    if font.get("/Subtype") == "/Type3":
        fm = [float(v) for v in font.FontMatrix]
        if fm[1] or fm[2]:
            return None
        scale = fm[0]
        ys = [float(v) * fm[3] for v in (font.FontBBox[1], font.FontBBox[3])]
        m.ascent, m.descent = max(ASCENT, *ys), max(DESCENT, *(-y for y in ys))
    if "/Widths" not in font:
        return _standard(font)
    first = int(font.get("/FirstChar", 0))
    for i, w in enumerate(font.Widths):
        m.widths[first + i] = float(w) * scale
    descriptor = font.get("/FontDescriptor")
    if descriptor is not None:
        m.default = float(descriptor.get("/MissingWidth", 0)) * scale
        _extent(m, descriptor)
    return m


def _extent(m: Metrics, descriptor) -> None:
    if descriptor is not None:
        m.ascent, m.descent = vertical_extent(
            float(descriptor.get("/Ascent", 0)) / 1000, float(descriptor.get("/Descent", 0)) / 1000)


def _standard(font) -> Metrics | None:
    """One of the 14 standard fonts, used without widths."""
    name = str(font.get("/BaseFont", "")).lstrip("/").split("+")[-1]
    family = next((v for k, v in _STD.items() if name.replace(" ", "").startswith(k)), None)
    if family is None:
        return None
    style = name.lower()
    pick = ("bold" in style) + 2 * ("italic" in style or "oblique" in style)
    face = pymupdf.Font(_BOLD[family][pick])
    enc = font.get("/Encoding")
    differences = None
    if isinstance(enc, pikepdf.Dictionary):
        differences, enc = enc.get("/Differences"), enc.get("/BaseEncoding")
    codec = "mac_roman" if enc == "/MacRomanEncoding" else "cp1252"
    m = Metrics()
    for code in range(32, 256):
        m.widths[code] = face.glyph_advance(ord(bytes([code]).decode(codec, "replace")))
    code = 0
    for d in differences or []:
        if isinstance(d, pikepdf.Name):
            m.widths[code] = face.glyph_advance(pymupdf.glyph_name_to_unicode(str(d)[1:]))
            code += 1
        else:
            code = int(d)
    return m
