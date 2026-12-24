"""Applies redaction marks and crops: text, drawings, images, annotations,
form fields and page boxes; then draws the marks' boxes."""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field

import pikepdf
import pymupdf
from pikepdf import Dictionary, Name

from pdfrr.engine import images, textlayer
from pdfrr.engine.cut import MARK_TAG, Cutter, inherited
from pdfrr.engine.geometry import Box, outside


@dataclass(frozen=True)
class Style:
    """What a redaction leaves behind. `fill` None = blank (nothing drawn)."""
    fill: tuple[float, float, float] | None = (0.0, 0.0, 0.0)
    label: str = ""


@dataclass(frozen=True)
class Mark:
    page: int
    boxes: tuple[Box, ...]  # user space; one per line for text
    style: Style = Style()
    kind: str = "area"  # area, text, image or search: only for display


@dataclass
class Edits:
    marks: list[Mark] = field(default_factory=list)
    crops: dict[int, Box] = field(default_factory=dict)

    def pages(self) -> list[int]:
        return sorted({m.page for m in self.marks} | set(self.crops))

    def regions(self, pno: int) -> list[Box]:
        out = [b for m in self.marks if m.page == pno for b in m.boxes]
        if pno in self.crops:
            out += outside(self.crops[pno])
        return out

    def __bool__(self) -> bool:
        return bool(self.marks or self.crops)


@dataclass
class Report:
    removed_text: dict[int, str] = field(default_factory=dict)
    letters: int = 0
    paths: int = 0
    images_removed: int = 0
    images_changed: int = 0
    annotations: int = 0
    problems: list[str] = field(default_factory=list)  # content that survived: do not trust the file
    notes: list[str] = field(default_factory=list)


def page_box(page: pikepdf.Page) -> Box:
    """The visible page: CropBox within MediaBox."""
    media = Box.of(inherited(page.obj, "/MediaBox") or [0, 0, 612, 792])
    crop = inherited(page.obj, "/CropBox")
    if crop is None:
        return media
    both = Box.of(crop).clipped(media)
    return media if both.empty else both


def apply(source: bytes, edits: Edits) -> tuple[bytes, Report]:
    """`source` must not be encrypted."""
    report = Report()
    if not edits:
        return source, report
    # A scratch copy to read text from: reading makes its pages "neutral".
    reader = pymupdf.open("pdf", source)
    foreign = 0
    for pno in edits.pages():
        foreign += len(list(reader[pno].annots(types=[pymupdf.PDF_ANNOT_REDACT]) or ()))
        text = textlayer.text_in(textlayer.chars(textlayer.neutral_page(reader, pno)), edits.regions(pno))
        if text:
            report.removed_text[pno] = text
            report.letters += sum(not c.isspace() for c in text)
    reader.close()
    if foreign:
        report.notes.append(f"{foreign} redaction mark{'s' * (foreign != 1)} from another program had not been "
                            "applied; what they cover is still there unless you marked it here too.")

    pdf = pikepdf.open(io.BytesIO(source))
    for pno in edits.pages():
        cutter = Cutter(pdf, edits.regions(pno))
        cutter.page(pdf.pages[pno], page_box(pdf.pages[pno]))
        s = cutter.stats
        report.paths += s.paths_cut + s.paths_removed
        report.images_removed += s.images_removed
        report.images_changed += s.images_changed
    pdf = _remove_stubborn_text(pdf, edits)
    for pno in edits.pages():
        _finish_page(pdf, pdf.pages[pno], pno, edits, report)
    touched = {pdf.pages[p].obj.objgen for p in edits.pages()}
    _clean_structure(pdf, touched)
    _clean_outline(pdf, report)
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue(), report


def _plain(v):
    if v is None:
        return None
    return [float(x) for x in v] if isinstance(v, pikepdf.Array) else (int(v) if float(v) == int(v) else float(v))


def _remove_stubborn_text(pdf: pikepdf.Pdf, edits: Edits) -> pikepdf.Pdf:
    """Text in fonts the Cutter cannot read: MuPDF removes it."""
    buf = io.BytesIO()
    pdf.save(buf)
    reader = pymupdf.open("pdf", buf.getvalue())
    left = [p for p in edits.pages()
            if textlayer.text_in(textlayer.chars(textlayer.neutral_page(reader, p)), edits.regions(p))]
    if not left:
        return pdf
    keys = ("/MediaBox", "/CropBox", "/Rotate", "/UserUnit")
    kept = {p: {k: _plain(inherited(pdf.pages[p].obj, k)) for k in keys} for p in left}
    annots = {p: pdf.pages[p].obj.get("/Annots") is not None for p in left}
    doc = pymupdf.open("pdf", buf.getvalue())
    for pno in left:
        textlayer.remove(doc, pno, edits.regions(pno))
    new = pikepdf.open(io.BytesIO(doc.tobytes(garbage=1)))
    for pno in left:
        obj = new.pages[pno].obj
        for k, v in kept[pno].items():
            if v is not None:
                obj[k] = pikepdf.Array(v) if isinstance(v, list) else v
            elif k in obj:
                del obj[k]
        if not annots[pno] and "/Annots" in obj:
            del obj["/Annots"]
    return new


def _finish_page(pdf, page: pikepdf.Page, pno: int, edits: Edits, report: Report) -> None:
    report.annotations += _remove_annotations(pdf, page, edits, pno)
    for k in ("/Thumb", "/PieceInfo", "/Metadata", "/LastModified"):  # may hold a copy of the page
        if k in page.obj:
            del page.obj[k]
    if pno in edits.crops:
        b = edits.crops[pno].clipped(page_box(page))
        page.obj.MediaBox = pikepdf.Array([round(v, 3) for v in b.as_tuple()])
        page.obj.CropBox = page.obj.MediaBox
        for k in ("/TrimBox", "/BleedBox", "/ArtBox"):
            if k in page.obj:
                del page.obj[k]
    _draw_marks(pdf, page, [m for m in edits.marks if m.page == pno])


# ---- the boxes ---------------------------------------------------------------


def _draw_marks(pdf, page: pikepdf.Page, marks: list[Mark]) -> None:
    out: list[bytes] = []
    label = False
    rotate = int(inherited(page.obj, "/Rotate") or 0) % 360
    for m in marks:
        if m.style.fill is None and not m.style.label:
            continue
        out.append(f"{MARK_TAG} BMC q".encode())
        if m.style.fill is not None:
            out.append(("%.4g %.4g %.4g rg" % m.style.fill).encode())
            out += [("%.3f %.3f %.3f %.3f re f" % (b.x0, b.y0, b.width, b.height)).encode() for b in m.boxes]
        if m.style.label:
            label = True
            out.append(_label(max(m.boxes, key=lambda b: b.width * b.height), m.style, rotate))
        out.append(b"Q EMC")
    if not out:
        return
    res = inherited(page.obj, "/Resources") or Dictionary()
    res = Dictionary({k: v for k, v in res.items()})
    if label:
        fonts = Dictionary({k: v for k, v in res.get("/Font", Dictionary()).items()})
        fonts["/RRLabel"] = pdf.make_indirect(Dictionary(
            Type=Name.Font, Subtype=Name.Type1, BaseFont=Name("/Helvetica-Bold"), Encoding=Name.WinAnsiEncoding))
        res.Font = fonts
    page.obj.Resources = res
    page.contents_add(pdf.make_stream(b"q"), prepend=True)
    page.contents_add(pdf.make_stream(b"Q\n" + b"\n".join(out)))


def ink_on(fill: tuple[float, float, float] | None) -> tuple[float, float, float]:
    if fill is None:
        return 0.0, 0.0, 0.0
    light = 0.299 * fill[0] + 0.587 * fill[1] + 0.114 * fill[2]
    return (0.0, 0.0, 0.0) if light > 0.5 else (1.0, 1.0, 1.0)


def label_size(label: str, w: float, h: float) -> float:
    unit = pymupdf.get_text_length(label, "hebo", 1) or 1
    return max(1.0, min(h * 0.72, w * 0.94 / unit, 24.0))


def _label(b: Box, style: Style, rotate: int) -> bytes:
    text = style.label.encode("cp1252", "replace")
    turned = rotate in (90, 270)
    size = label_size(style.label, b.height if turned else b.width, b.width if turned else b.height)
    length = pymupdf.get_text_length(style.label, "hebo", size)
    cos, sin = {0: (1, 0), 90: (0, 1), 180: (-1, 0), 270: (0, -1)}[rotate]
    cx, cy = (b.x0 + b.x1) / 2, (b.y0 + b.y1) / 2
    dx, dy = -length / 2, -size * 0.35
    x, y = cx + dx * cos - dy * sin, cy + dx * sin + dy * cos
    safe = re.sub(rb"([\\()])", rb"\\\1", text)
    return (b"%.4g %.4g %.4g rg " % ink_on(style.fill)
            + b"BT /RRLabel %.3f Tf %d %d %d %d %.3f %.3f Tm (" % (size, cos, sin, -sin, cos, x, y) + safe + b") Tj ET")


# ---- annotations and form fields -----------------------------------------------


def _remove_annotations(pdf, page: pikepdf.Page, edits: Edits, pno: int) -> int:
    """Links that cross a crop's edge are clipped. Any other annotation a
    region touches goes entirely, with its pop-up and its field value."""
    annots = page.obj.get("/Annots")
    if not annots:
        return 0
    marks = [b for m in edits.marks if m.page == pno for b in m.boxes]
    crop = edits.crops.get(pno)
    keep, gone = [], set()
    for a in annots:
        if not isinstance(a, pikepdf.Dictionary) or "/Rect" not in a:
            continue
        r = Box.of(a.Rect)
        probe = r if not r.empty else r.grown(0.01)
        inner = Box(probe.x0 + min(.5, probe.width / 4), probe.y0 + min(.5, probe.height / 4),
                    probe.x1 - min(.5, probe.width / 4), probe.y1 - min(.5, probe.height / 4))
        hit = any(b.meets(inner) for b in marks)
        if crop is not None and not hit and not crop.contains(probe, 0.5):
            if a.get("/Subtype") == Name.Link and crop.meets(inner):
                a.Rect = pikepdf.Array(list(r.clipped(crop).as_tuple()))
                if "/QuadPoints" in a:
                    del a["/QuadPoints"]
            else:
                hit = True
        if hit and a.get("/Subtype") != Name.Popup:
            gone.add(a.objgen)
            _drop_field(pdf, a)
        else:
            keep.append(a)

    def orphan(a) -> bool:
        return any(k in a and a[k].is_indirect and a[k].objgen in gone for k in ("/Parent", "/IRT"))

    left = [a for a in keep if a.get("/Subtype") == Name.Widget or not orphan(a)]
    n = len([a for a in annots if isinstance(a, pikepdf.Dictionary) and a.get("/Subtype") != Name.Popup]) - len(
        [a for a in left if a.get("/Subtype") != Name.Popup])
    if left:
        page.obj.Annots = pikepdf.Array(left)
    else:
        del page.obj["/Annots"]
    return n


def _drop_field(pdf, widget) -> None:
    """Remove a widget's form field: its value would stay in the file."""
    if widget.get("/Subtype") != Name.Widget or "/AcroForm" not in pdf.Root:
        return
    child, parent = widget, widget.get("/Parent")
    while parent is not None:
        kids = [k for k in parent.get("/Kids", []) if k.objgen != child.objgen]
        parent.Kids = pikepdf.Array(kids)
        for k in ("/V", "/DV", "/RV"):
            if k in parent and "/T" not in child:
                del parent[k]
        if kids:
            return
        child, parent = parent, parent.get("/Parent")
    form = pdf.Root.AcroForm
    if "/Fields" in form:
        form.Fields = pikepdf.Array([f for f in form.Fields if f.objgen != child.objgen])
    if "/XFA" in form:  # a second copy of all values
        del form["/XFA"]


# ---- document-level copies of the text -------------------------------------------


def _clean_structure(pdf, touched: set) -> None:
    """The accessibility tree may repeat the text of a page (ActualText, Alt,
    titles): strip it from elements that belong to edited pages."""
    root = pdf.Root.get("/StructTreeRoot")
    if root is None:
        return
    seen: set = set()

    def walk(first) -> None:
        stack = [(first, None)]
        while stack:
            e, pg = stack.pop()
            if isinstance(e, pikepdf.Array):
                stack += [(x, pg) for x in e]
                continue
            if not isinstance(e, pikepdf.Dictionary):
                continue
            if e.is_indirect:
                if e.objgen in seen:
                    continue
                seen.add(e.objgen)
            pg = e.Pg.objgen if "/Pg" in e else pg
            if pg is None or pg in touched:
                for k in ("/ActualText", "/Alt", "/E", "/T"):
                    if k in e and "/S" in e:
                        del e[k]
            if "/K" in e:
                stack.append((e.K, pg))

    walk(root.get("/K"))


def _words(report: Report) -> list[str]:
    """Removed lines worth looking for elsewhere."""
    out = {" ".join(line.split()) for t in report.removed_text.values() for line in t.splitlines()}
    return sorted((w for w in out if len(w) >= 4), key=len, reverse=True)


def _clean_outline(pdf, report: Report) -> None:
    lines = [w.casefold() for w in _words(report)]
    if not lines or "/Outlines" not in pdf.Root:
        return
    n = 0
    with pdf.open_outline() as outline:
        todo = list(outline.root)
        while todo:
            item = todo.pop()
            todo += item.children
            title = " ".join(item.title.split()).casefold()
            if any(w in title or (len(title) >= 4 and title in w) for w in lines):
                item.title = "[redacted]"
                n += 1
    if n:
        report.notes.append(f"{n} bookmark title{'s' * (n != 1)} with removed text replaced by “[redacted]”.")


# ---- checking the result -----------------------------------------------------------


def verify(result: bytes, edits: Edits, report: Report) -> None:
    """Read the finished file again and look for anything left in the regions."""
    pdf = pikepdf.open(io.BytesIO(result))
    for pno in edits.pages():
        page = pdf.pages[pno]
        _strip_own_marks(pdf, page)
    buf = io.BytesIO()
    pdf.save(buf)
    doc = pymupdf.open("pdf", buf.getvalue())
    for pno in edits.pages():
        full = edits.regions(pno)
        regions = [s for s in (Box(b.x0 + .05, b.y0 + .05, b.x1 - .05, b.y1 - .05) for b in full) if not s.empty]
        where = f"Page {pno + 1}"
        left = "".join(textlayer.text_in(textlayer.chars(textlayer.neutral_page(doc, pno)), regions).split())
        if left:
            report.problems.append(f"{where}: {len(left)} letters are still in a removed area.")
        probe = _Probe(pdf, regions)
        probe.page(pdf.pages[pno], page_box(pdf.pages[pno]))
        if probe.stats.paths_cut + probe.stats.paths_removed:
            report.problems.append(f"{where}: part of a drawing is still in a removed area.")
        if probe.stats.images_removed or probe.dirty:
            report.problems.append(f"{where}: image content is still in a removed area.")
        for a in pdf.pages[pno].obj.get("/Annots", []):
            r = Box.of(a.Rect)
            if any(b.meets(Box(r.x0 + 1, r.y0 + 1, r.x1 - 1, r.y1 - 1)) for b in full) and r.width > 2 < r.height:
                report.problems.append(f"{where}: an annotation is still in a removed area.")
                break
    _look_elsewhere(doc, edits, report)


class _Probe(Cutter):
    """A dry run on the result: erased pixels must be one flat colour."""
    dirty = False

    def _cut_samples(self, obj, gone, frac, mask=False):
        px = images.decode(obj)
        if (px.height, px.width) == gone.shape and not mask:
            # one pixel in from the edge: JPEG blurs across it
            inner = gone.copy()
            inner[1:] &= gone[:-1]
            inner[:-1] &= gone[1:]
            inner[:, 1:] &= gone[:, :-1]
            inner[:, :-1] &= gone[:, 1:]
            values = px.data[inner]
            want = 0 if px.stencil else 255
            # JPEG ringing reaches up to 16 px into the erased area; judge by the share of odd pixels
            if values.size and (abs(values.astype(int) - want) > 48).mean() > 0.02:
                self.dirty = True
        return super()._cut_samples(obj, gone, frac, mask)


def _strip_own_marks(pdf, page) -> None:
    out, depth = [], 0
    for ins in pikepdf.parse_content_stream(page):
        op = str(ins.operator)
        if depth:
            depth += (op in ("BMC", "BDC")) - (op == "EMC")
        elif op == "BMC" and str(ins.operands[0]) == MARK_TAG:
            depth = 1
        else:
            out.append(ins)
    page.obj.Contents = pdf.make_stream(pikepdf.unparse_content_stream(out))


def _look_elsewhere(doc, edits: Edits, report: Report) -> None:
    """Redacted (not cropped) words that still stand elsewhere in the file."""
    if not edits.marks:
        return
    words = [w for w in _words(report) if len(w) <= 80]
    crops_only = {p for p in edits.pages() if not any(m.page == p for m in edits.marks)}
    words = [w for w in words if any(w in " ".join(t.split()) for p, t in report.removed_text.items()
                                     if p not in crops_only)][:50]
    if not words:
        return
    hits: dict[str, list[int]] = {}
    for pno in range(len(doc)):
        cs = textlayer.chars(textlayer.neutral_page(doc, pno))
        for w in words:
            if textlayer.search(cs, w):
                hits.setdefault(w, []).append(pno + 1)
    for w, pages in list(hits.items())[:5]:
        listed = ", ".join(map(str, pages[:8])) + ("…" if len(pages) > 8 else "")
        report.notes.append(f"“{w[:40]}” still appears on page {listed} (not marked there).")


