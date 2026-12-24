"""Finding and removing text, in PDF user space.

Pages are first put into a neutral form (no rotation, one huge MediaBox), so
that MuPDF's page coordinates are a plain flip of user space and text outside
the visible page is found too."""

from __future__ import annotations

from dataclasses import dataclass

import pymupdf

from pdfrr.engine.cut import letter_box
from pdfrr.engine.fonts import vertical_extent
from pdfrr.engine.geometry import Box, bounds

OFFSET = 20_000
_FLAGS = (pymupdf.TEXT_PRESERVE_WHITESPACE | pymupdf.TEXT_PRESERVE_LIGATURES
          | pymupdf.TEXT_CID_FOR_UNKNOWN_UNICODE)


@dataclass(frozen=True)
class Char:
    c: str
    box: Box  # tight: about cap height to descender, not the full line height
    line: int
    upright: bool
    mid: tuple[float, float]


def neutral_page(doc: pymupdf.Document, pno: int) -> pymupdf.Page:
    xref = doc.page_xref(pno)
    big = f"[{-OFFSET} {-OFFSET} {OFFSET} {OFFSET}]"
    if doc.xref_get_key(xref, "MediaBox")[1].replace(".0", "") != big:
        doc.xref_set_key(xref, "MediaBox", big)
        doc.xref_set_key(xref, "CropBox", big)
        doc.xref_set_key(xref, "Rotate", "0")
        doc.xref_set_key(xref, "UserUnit", "1")
    return doc[pno]


def _user(x: float, y: float) -> tuple[float, float]:
    return x - OFFSET, OFFSET - y


def to_page(b: Box) -> pymupdf.Rect:
    return pymupdf.Rect(b.x0 + OFFSET, OFFSET - b.y1, b.x1 + OFFSET, OFFSET - b.y0)


def chars(page: pymupdf.Page) -> list[Char]:
    """All characters of a neutral page, in reading order."""
    out: list[Char] = []
    n = 0
    for block in page.get_text("rawdict", flags=_FLAGS, clip=pymupdf.INFINITE_RECT())["blocks"]:
        for line in block.get("lines", ()):
            dx, dy = line["dir"]
            for span in line["spans"]:
                size = span["size"]
                up, down = (size * v for v in vertical_extent(span["ascender"], span["descender"]))
                full = size * (span["ascender"] - span["descender"])
                for ch in span["chars"]:
                    x0, y0, x1, y1 = ch["bbox"]
                    ox, oy = ch["origin"]
                    # The advance, from a bounding box that includes the height.
                    if abs(dx) >= abs(dy):
                        w = (x1 - x0 - full * abs(dy)) / abs(dx)
                    else:
                        w = (y1 - y0 - full * abs(dx)) / abs(dy)
                    w = max(w, 0.0)
                    # Page space has y down: "up" from the baseline is (dy, -dx).
                    pts = [_user(ox + a * dx + h * dy, oy + a * dy - h * dx)
                           for a, h in ((0, -down), (w, -down), (w, up), (0, up))]
                    box = bounds(pts)
                    mid = ((box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2)
                    out.append(Char(ch["c"], box, n, abs(dy) < 1e-3, mid))
            n += 1
    return out


def touched(c: Char, regions: list[Box]) -> bool:
    """Whether a region reaches into the letter."""
    inner = letter_box(c.box.corners())
    return any(r.meets(inner) for r in regions)


def text_in(all_chars: list[Char], regions: list[Box]) -> str:
    return as_text([c for c in all_chars if touched(c, regions)])


def as_text(cs: list[Char]) -> str:
    out, line = "", None
    for c in cs:
        if line is not None and c.line != line:
            out += "\n"
        out, line = out + c.c, c.line
    return out


def _runs(all_chars: list[Char], regions: list[Box]) -> list[list[Char]]:
    runs: list[list[Char]] = []
    prev = -2
    for i, c in enumerate(all_chars):
        if not touched(c, regions):
            continue
        if runs and prev == i - 1 and c.upright and runs[-1][-1].line == c.line:
            runs[-1].append(c)
        else:
            runs.append([c])
        prev = i
    return runs


def remove(doc: pymupdf.Document, pno: int, regions: list[Box]) -> str:
    """Delete the letters the regions touch from a page (made neutral), with
    MuPDF. Returns the removed text. Only for text the Cutter cannot handle:
    MuPDF closes part of the gap, which moves the rest of the line.

    MuPDF removes every glyph whose full line box a redaction touches, which
    would also take the neighbouring line. So thin strips through the middle
    of exactly the affected letters are used; if anything survives, the
    regions themselves follow."""
    page = neutral_page(doc, pno)
    # Redaction annotations of other programs must not be applied along.
    for a in list(page.annots(types=[pymupdf.PDF_ANNOT_REDACT]) or ()):
        page.delete_annot(a)
    found = chars(page)
    removed = text_in(found, regions)
    if not removed:
        return ""
    for run in _runs(found, regions):
        xs, ys = [c.mid[0] for c in run], [c.mid[1] for c in run]
        page.add_redact_annot(to_page(Box(min(xs) - 0.05, min(ys) - 0.05, max(xs) + 0.05, max(ys) + 0.05)),
                              fill=False, cross_out=False)
    _apply(page)
    page = doc.reload_page(page)
    for _ in range(2):
        left = [c for c in chars(page) if touched(c, regions)]
        if not left:
            break
        for c in left:
            page.add_redact_annot(to_page(c.box), fill=False, cross_out=False)
        _apply(page)
        page = doc.reload_page(page)
    return removed


def _apply(page: pymupdf.Page) -> None:
    page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE, graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                          text=pymupdf.PDF_REDACT_TEXT_REMOVE)


def search(all_chars: list[Char], needle: str) -> list[list[Box]]:
    """Every occurrence, ignoring case, white space differences and line-end
    hyphens. One list of boxes (one per line) per match."""
    want = "".join(needle.split()).casefold()
    if not want:
        return []
    flat, index = "", []
    for i, c in enumerate(all_chars):
        if c.c.isspace():
            continue
        if c.c in "-\u00ad" and i + 1 < len(all_chars) and _ends_line(all_chars, i) and "-" not in want:
            continue
        low = c.c.casefold()
        flat += low
        index += [i] * len(low)
    out, at = [], flat.find(want)
    while at >= 0:
        first, last = index[at], index[at + len(want) - 1]
        out.append(line_boxes(all_chars[first: last + 1]))
        at = flat.find(want, at + len(want))
    return out


def _ends_line(cs: list[Char], i: int) -> bool:
    j = i + 1
    while j < len(cs) and cs[j].line == cs[i].line:
        if not cs[j].c.isspace():
            return False
        j += 1
    return True


def line_boxes(cs: list[Char]) -> list[Box]:
    """One box per line of text."""
    lines: dict[int, list[Char]] = {}
    for c in cs:
        lines.setdefault(c.line, []).append(c)
    out = []
    for group in lines.values():
        solid = [c for c in group if not c.c.isspace()] or group
        out.append(bounds([p for c in solid for p in c.box.corners()]))
    return out
