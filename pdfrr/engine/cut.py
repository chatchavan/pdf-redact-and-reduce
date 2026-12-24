"""Cuts regions out of a page's content stream: drawings are cut exactly at
the region's edge, image pixels are erased or cropped away, forms, tiling
patterns and soft masks are handled recursively, and letters are taken out of
their strings without moving the others. Text in fonts whose widths cannot be
read stays (textlayer.py then removes it with MuPDF), except inside patterns
and soft masks, which MuPDF does not reach: there it is dropped.

With no regions and an `on_image` callback the same walk lists the images.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field, replace

import numpy as np
import pathops
import pikepdf
import pyclipper
from PIL import Image, ImageDraw, ImageFilter
from pikepdf import Dictionary, Name

from pdfrr.engine import fonts, images
from pdfrr.engine.geometry import FAR, IDENTITY, Box, Matrix, apply, bounds, det, inverse, mul

MARK_TAG = "/RedactReduceMark"  # wraps the boxes this app draws
HAIRLINE = 0.25  # pt: outline width given to zero-width strokes
MAX_DEPTH = 24
UNITS = 10_000  # clipper works on integers: this many per point
TOLERANCE = 0.01  # pt: how far a cut curve may be from the original
Shape = list  # of polygons, each a list of (x, y) in UNITS
_PATH_OPS = {"m", "l", "c", "v", "y", "h", "re"}
_PAINT = {  # operator: (fill, stroke, close, even-odd)
    "f": (1, 0, 0, 0), "F": (1, 0, 0, 0), "f*": (1, 0, 0, 1), "S": (0, 1, 0, 0), "s": (0, 1, 1, 0),
    "B": (1, 1, 0, 0), "B*": (1, 1, 0, 1), "b": (1, 1, 1, 0), "b*": (1, 1, 1, 1), "n": (0, 0, 0, 0),
}
_STROKE_TO_FILL = {"CS": "cs", "SC": "sc", "SCN": "scn", "G": "g", "RG": "rg", "K": "k"}
_USES = {"Do": "/XObject", "gs": "/ExtGState", "sh": "/Shading"}


@dataclass
class State:
    ctm: Matrix
    clip: Box
    width: float = 1.0
    cap: int = 0
    join: int = 0
    miter: float = 10.0
    dash: tuple[tuple[float, ...], float] = ((), 0.0)
    fill: list = field(default_factory=list)  # colour-setting instructions
    stroke: list = field(default_factory=list)
    fill_alpha: float = 1.0
    stroke_alpha: float = 1.0
    # A picture-pattern colour not written yet: written only if something is
    # painted with the uncut picture, so that otherwise it can be dropped.
    pending: list = field(default_factory=list)
    font: object = None
    size: float = 0.0
    char_space: float = 0.0
    word_space: float = 0.0
    stretch: float = 1.0
    leading: float = 0.0
    rise: float = 0.0
    render_mode: int = 0


@dataclass
class ImageUse:
    objgen: tuple[int, int]
    box: Box  # whole image, in user space
    visible: Box  # limited by the clips in force (may be empty)


@dataclass
class Stats:
    paths_cut: int = 0
    paths_removed: int = 0
    images_removed: int = 0
    images_changed: int = 0
    letters_removed: int = 0
    text_dropped: int = 0  # whole strings, in fonts that could not be read

    @property
    def total(self) -> int:
        return sum(vars(self).values())


def _num(v: float) -> str:
    s = f"{v:.7g}"
    if "e" in s:
        s = f"{v:.12f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def _cm(m: Matrix) -> bytes:
    return (" ".join(_num(v) for v in m) + " cm").encode()


class _Out:
    """Collects untouched instructions and raw bytes in order."""

    def __init__(self) -> None:
        self.parts: list[bytes] = []
        self._batch: list = []

    def keep(self, ins) -> None:
        self._batch.append(ins)

    def raw(self, data: bytes) -> None:
        self.flush()
        self.parts.append(data)

    def flush(self) -> None:
        if self._batch:
            self.parts.append(pikepdf.unparse_content_stream(self._batch))
            self._batch = []

    def data(self) -> bytes:
        self.flush()
        return b"\n".join(self.parts)


class Cutter:
    def __init__(self, pdf: pikepdf.Pdf, regions: list[Box],
                 on_image: Callable[[ImageUse], None] | None = None, drop_invisible: bool = False) -> None:
        self.pdf = pdf
        self.regions = [r for r in regions if not r.empty]
        self.on_image = on_image
        self.drop_invisible = drop_invisible  # text in rendering mode 3, e.g. a scan's OCR layer
        self.stats = Stats()
        self._names = 0
        self._fonts: dict = {}
        self._own_colour = False  # the last fill used a cut pattern, or vanished

    # ---- page and nested streams ------------------------------------------

    def page(self, page: pikepdf.Page, box: Box) -> bool:
        """Rewrite the page. Returns whether anything changed."""
        res = inherited(page.obj, "/Resources") or Dictionary()
        ops = pikepdf.parse_content_stream(page)
        data, new_res, changed = self._stream(ops, res, IDENTITY, box, 0, False)
        if changed:
            page.obj.Contents = self.pdf.make_stream(data)
            page.obj.Resources = new_res
        return changed

    def form(self, form: pikepdf.Object, parent_res, ctm: Matrix, clip: Box, depth: int, drop_text: bool):
        """The form (or tiling pattern) without the regions, or itself."""
        res = form.get("/Resources", parent_res)
        ops = pikepdf.parse_content_stream(form)
        data, new_res, changed = self._stream(ops, res, ctm, clip, depth + 1, drop_text)
        if not changed:
            return form
        new = pikepdf.Stream(self.pdf, data)
        for k, v in form.items():
            if k not in ("/Length", "/Filter", "/DecodeParms", "/Resources", "/PieceInfo", "/Metadata", "/Ref"):
                new[k] = v
        new.Resources = new_res
        return self.pdf.make_indirect(new)

    def _new_name(self, res: Dictionary, kind: str, obj) -> Name:
        if kind not in res:
            res[kind] = Dictionary()
        while True:
            self._names += 1
            name = f"/RR{self._names}"
            if name not in res[kind]:
                res[kind][name] = obj
                return Name(name)

    def _hits(self, b: Box) -> bool:
        return any(r.meets(b) for r in self.regions)

    def _covers(self, b: Box) -> bool:
        return any(r.contains(b) for r in self.regions)

    def _stream(self, ops, res, ctm0: Matrix, clip0: Box, depth: int, drop_text: bool):
        res = _copy_resources(res)
        out = _Out()
        st = State(ctm0, clip0)
        stack: list[State] = []
        path: list = []
        pending_clip: str | None = None
        changed = False
        in_mark = 0
        tm = tlm = IDENTITY  # text matrix, text line matrix

        def lookup(kind: str, name):
            return res.get(kind, Dictionary()).get(str(name))

        def settle() -> None:
            for i in st.pending:
                out.keep(i)
            st.pending = []

        for ins in ops:
            op = str(ins.operator)
            args = ins.operands
            if in_mark:  # our own boxes: leave them alone
                in_mark += (op in ("BMC", "BDC")) - (op == "EMC")
                out.keep(ins)
                continue
            if op == "BMC" and args and str(args[0]) == MARK_TAG:
                in_mark = 1
                out.keep(ins)
                continue

            if op in _PATH_OPS:
                path.append(ins)
                continue
            if op in ("W", "W*"):
                pending_clip = op
                path.append(ins)
                continue
            if op in _PAINT:
                self._own_colour = False
                edited = self._paint(op, path, pending_clip, st, res, ctm0, depth)
                if st.pending and _PAINT[op][0] and not self._own_colour:
                    settle()
                if edited is None:
                    for p in path:
                        out.keep(p)
                    out.keep(ins)
                else:
                    changed = True
                    out.raw(edited)
                path, pending_clip = [], None
                continue

            if st.pending and op in ("Do", "Tj", "TJ", "'", '"', "INLINE IMAGE"):
                settle()  # these may paint with the current colour

            if op == "q":
                stack.append(replace(st))
            elif op == "Q":
                if stack:
                    st = stack.pop()
            elif op == "cm":
                st.ctm = mul(tuple(float(a) for a in args), st.ctm)  # type: ignore[arg-type]
            elif op == "w":
                st.width = float(args[0])
            elif op == "J":
                st.cap = int(args[0])
            elif op == "j":
                st.join = int(args[0])
            elif op == "M":
                st.miter = float(args[0])
            elif op == "d":
                st.dash = (tuple(float(x) for x in args[0]), float(args[1]))
            elif op in ("cs", "g", "rg", "k"):
                st.fill, st.pending = [ins], []
            elif op in ("CS", "G", "RG", "K"):
                st.stroke = [ins]
            elif op in ("sc", "scn"):
                st.fill = _colour_base(st.fill) + [ins]
                st.pending = []
                pattern = self._pattern(st, res)
                if pattern is not None and self.regions:
                    st.pending = [ins]
                    continue
                if pattern is not None and self.on_image and depth < MAX_DEPTH:
                    self.form(pattern, res, mul(_matrix(pattern), ctm0), st.clip, depth, False)
            elif op in ("SC", "SCN"):
                st.stroke = _colour_base(st.stroke) + [ins]
            elif op == "gs":
                gs = lookup("/ExtGState", args[0])
                if gs is not None:
                    new = self._ext_gstate(gs, st, res, depth)
                    if new is not None:
                        name = self._new_name(res, "/ExtGState", new)
                        out.raw(f"{name} gs".encode())
                        changed = True
                        continue
            elif op == "sh":
                if self.regions:
                    out.raw(b"q " + self._keep_clip(st.ctm))
                    out.keep(ins)
                    out.raw(b"Q")
                    if self._hits(st.clip):
                        changed = True
                    continue
            elif op == "Do":
                obj = lookup("/XObject", args[0])
                kind = str(obj.get("/Subtype")) if obj is not None else ""
                if kind == "/Image":
                    edited = self._image(obj, st, res)
                    if edited is not None:
                        changed = True
                        out.raw(edited)
                        continue
                elif kind == "/Form" and depth < MAX_DEPTH:
                    new, gone = self._do_form(obj, st, res, depth, drop_text)
                    if gone:
                        changed = True
                        continue
                    if new is not obj:
                        name = self._new_name(res, "/XObject", new)
                        out.raw(f"{name} Do".encode())
                        changed = True
                        continue
            elif op == "INLINE IMAGE":
                if self.regions and self._hits(bounds([apply(st.ctm, p) for p in _UNIT])):
                    obj = self._inline_to_xobject(args[0], res)
                    edited = self._image(obj, st, res)
                    if edited is not None:
                        changed = True
                        out.raw(edited)
                        continue
            elif op in ("BDC", "DP") and self.regions and len(args) > 1:
                clean = _without_replacement_text(args[1], res)
                if clean is not None:
                    ins = pikepdf.ContentStreamInstruction([args[0], clean], ins.operator)
                    changed = True
            elif op == "BT":
                tm = tlm = IDENTITY
            elif op == "Tf":
                st.font, st.size = lookup("/Font", args[0]), float(args[1])
            elif op == "Tc":
                st.char_space = float(args[0])
            elif op == "Tw":
                st.word_space = float(args[0])
            elif op == "Tz":
                st.stretch = float(args[0]) / 100
            elif op == "TL":
                st.leading = float(args[0])
            elif op == "Tr":
                st.render_mode = int(args[0])
            elif op == "Ts":
                st.rise = float(args[0])
            elif op in ("Td", "TD"):
                if op == "TD":
                    st.leading = -float(args[1])
                tm = tlm = mul((1, 0, 0, 1, float(args[0]), float(args[1])), tlm)
            elif op == "Tm":
                tm = tlm = tuple(float(a) for a in args)  # type: ignore[assignment]
            elif op == "T*":
                tm = tlm = mul((1, 0, 0, 1, 0, -st.leading), tlm)
            elif op in ("Tj", "TJ", "'", '"') and (
                    self.regions or (self.drop_invisible and st.render_mode == 3)):
                lead = b""
                if op in ("'", '"'):
                    tm = tlm = mul((1, 0, 0, 1, 0, -st.leading), tlm)
                    lead = b"T* "
                    if op == '"':
                        st.word_space, st.char_space = float(args[0]), float(args[1])
                        lead = f"{_num(st.word_space)} Tw {_num(st.char_space)} Tc T* ".encode()
                parts = list(args[-1]) if op == "TJ" else [args[-1]]
                tm, edited = self._text(parts, st, tm, drop_text)
                if edited is not None:
                    changed = True
                    out.raw(lead + edited)
                    continue
            out.keep(ins)

        for p in path:  # a path without a paint operator (malformed)
            out.keep(p)
        if not changed:
            return b"", res, False
        # An unbalanced stream must not leak its state into what is appended.
        data = out.data() + b"\nQ" * len(stack)
        _prune(res, data)
        return data, res, True

    # ---- text ----------------------------------------------------------------

    def _text(self, parts: list, st: State, tm: Matrix, drop: bool) -> tuple[Matrix, bytes | None]:
        """Take the letters in the regions out of a TJ array. Returns the
        text matrix after it, and the new operator if anything changed."""
        m = fonts.metrics(st.font, self._fonts)
        everything = self.drop_invisible and st.render_mode == 3
        drop = drop or everything
        if m is None or not st.size:
            if drop and any(isinstance(p, pikepdf.String) for p in parts):
                self.stats.text_dropped += 1
                return tm, b""
            return tm, None
        glyph = mul((st.size * st.stretch, 0, 0, st.size, 0, st.rise), mul(tm, st.ctm))
        # Where the pen is, in units of the font size along the baseline.
        x = 0.0
        out: list[str] = []
        run, gap, removed = b"", 0.0, 0

        def flush() -> None:
            nonlocal run, gap
            if run:
                out.append(f"<{run.hex()}>")
            run = b""

        for p in parts:
            if not isinstance(p, pikepdf.String):
                k = float(p)
                x -= k / 1000
                flush()
                gap += k
                continue
            for code in m.codes(bytes(p)):
                w = m.width(code)
                step = w + (st.char_space + (st.word_space if code == b" " else 0)) / st.size
                if everything or self._letter_hit(glyph, x, w, m):
                    removed += 1
                    flush()
                    gap -= step * 1000
                else:
                    if gap:
                        out.append(_num(gap))
                        gap = 0.0
                    run += code
                x += step
        flush()
        if gap:
            out.append(_num(gap))
        after = mul((1, 0, 0, 1, x * st.size * st.stretch, 0), tm)
        if not removed:
            return after, None
        self.stats.letters_removed += removed
        return after, ("[" + " ".join(out) + "] TJ").encode()

    def _letter_hit(self, glyph: Matrix, x: float, w: float, m: fonts.Metrics) -> bool:
        box = letter_box([apply(glyph, q) for q in (
            (x, -m.descent), (x + w, -m.descent), (x + w, m.ascent), (x, m.ascent))])
        return any(r.meets(box) for r in self.regions)

    # ---- drawings ----------------------------------------------------------

    def _paint(self, op: str, path: list, clip_op: str | None, st: State, res, base: Matrix, depth: int):
        if not self.regions and not clip_op:
            return None
        fill, stroke, close, even_odd = _PAINT[op]
        self._own_colour = False
        pts_box, segs = _segments(path)
        if pts_box is None:
            return None
        user_box = pts_box.transformed(st.ctm)
        if user_box.width == 0 and user_box.height == 0:
            if clip_op:
                st.clip = user_box
            return None  # paints nothing
        scale = math.sqrt(abs(det(st.ctm))) or 1.0
        old_clip = st.clip
        if clip_op:
            st.clip = st.clip.clipped(user_box)
        if not self.regions:
            return None
        reach = 0.0
        if stroke:
            grow = max(abs(st.ctm[0]) + abs(st.ctm[2]), abs(st.ctm[1]) + abs(st.ctm[3]))
            reach = max(st.width * grow, HAIRLINE) / 2 * (max(st.miter, 1.5) if st.join == 0 else 1.5)
        pattern = fill and self._pattern(st, res)
        if not self._hits(user_box.grown(reach)):
            return None

        inv = inverse(st.ctm)
        parts: list[bytes] = []
        touched = False
        if inv is None:
            self.stats.paths_removed += 1
            return b"0 0 0 0 re W n" if clip_op else b""
        if fill:
            shape = _flatten(_to_path(segs, IDENTITY), st.ctm, bool(even_odd))
            cut = self._difference(shape)
            if cut is not None:
                touched = True
                self._own_colour = not cut
                if cut:
                    colour = b""
                    if pattern:
                        colour = self._cut_pattern(pattern, st, res, base, user_box.clipped(old_clip), depth)
                        self._own_colour = bool(colour)
                    parts.append(b"q " + colour + _emit(cut, inv) + b" f Q" if colour else _emit(cut, inv) + b" f")
            elif pattern:
                colour = self._cut_pattern(pattern, st, res, base, user_box.clipped(old_clip), depth)
                if colour:
                    touched = self._own_colour = True
                    parts.append(b"q " + colour + _emit(shape, inv) + b" f Q")
            if not touched:
                parts.append(_emit(shape, inv) + b" f")
        if stroke:
            shape = self._outline(segs, st, scale, bool(close))
            cut = self._difference(shape)
            if cut is None:
                if not touched and not clip_op:
                    return None  # only the generous reach met a region
                cut = shape
            else:
                touched = True
            if cut:
                parts.append(b"q " + self._stroke_as_fill(st, res) + _emit(cut, inv) + b" f Q")
        if clip_op:
            shape = _flatten(_to_path(segs, IDENTITY), st.ctm, clip_op == "W*")
            cut = self._difference(shape)
            if cut is None:
                cut = shape
            else:
                touched = True
            parts.append((_emit(cut, inv) if cut else b"0 0 0 0 re") + b" W n")
        if not touched:
            return None
        if fill or stroke:
            if len(parts) > (1 if clip_op else 0):
                self.stats.paths_cut += 1
            else:
                self.stats.paths_removed += 1
        return b"\n".join(parts)

    def _difference(self, shape: Shape) -> Shape | None:
        """`shape` minus the regions; None if that changes nothing; an empty
        list if nothing is left."""
        box = _shape_box(shape)
        if box is None or not self._hits(box):
            return None
        if self._covers(box):
            return []
        near = [r.clipped(box.grown(10)) for r in self.regions]
        near = [_to_int(r.corners()) for r in near if not r.empty]
        if not near:
            return None

        def clip(kind) -> list:
            pc = pyclipper.Pyclipper()
            pc.StrictlySimple = True
            pc.AddPaths(shape, pyclipper.PT_SUBJECT, True)
            pc.AddPaths(near, pyclipper.PT_CLIP, True)
            return pc.Execute(kind, pyclipper.PFT_NONZERO, pyclipper.PFT_NONZERO)

        try:
            if not any(abs(pyclipper.Area(p)) > 1e-4 * UNITS ** 2 for p in clip(pyclipper.CT_INTERSECTION)):
                return None
            return clip(pyclipper.CT_DIFFERENCE)
        except pyclipper.ClipperException:  # degenerate (no area): nothing visible is lost
            return []

    @staticmethod
    def _outline(segs, st: State, scale: float, close: bool) -> Shape:
        """The stroke's outline in user space. It is computed in the path's
        own space (scaled to about page size, for precision), so that uneven
        scaling distorts the pen as PDF prescribes."""
        up: Matrix = (scale, 0, 0, scale, 0, 0)
        p = _to_path(segs, up)
        if close:
            p.close()
        width = max(st.width * scale, HAIRLINE)
        dash, phase = st.dash
        arr = [d * scale for d in dash]
        if len(arr) % 2:
            arr = arr * 2
        if arr and sum(arr) <= 0:
            arr = []
        cap = (pathops.LineCap.BUTT_CAP, pathops.LineCap.ROUND_CAP, pathops.LineCap.SQUARE_CAP)[st.cap % 3]
        join = (pathops.LineJoin.MITER_JOIN, pathops.LineJoin.ROUND_JOIN, pathops.LineJoin.BEVEL_JOIN)[st.join % 3]
        p.stroke(width, cap, join, st.miter, arr or None, phase * scale)
        p.convertConicsToQuads()
        return _flatten(p, mul((1 / scale, 0, 0, 1 / scale, 0, 0), st.ctm))

    def _stroke_as_fill(self, st: State, res) -> bytes:
        out = b""
        if st.stroke:
            out = pikepdf.unparse_content_stream([
                pikepdf.ContentStreamInstruction(i.operands, pikepdf.Operator(_STROKE_TO_FILL[str(i.operator)]))
                for i in st.stroke]) + b"\n"
        else:
            out = b"0 g\n"
        if abs(st.stroke_alpha - st.fill_alpha) > 1e-6:
            name = self._new_name(res, "/ExtGState", Dictionary(Type=Name.ExtGState, ca=st.stroke_alpha))
            out += f"{name} gs\n".encode()
        return out

    def _keep_clip(self, ctm: Matrix) -> bytes:
        """Clip to everything except the regions."""
        inv = inverse(ctm)
        if inv is None:
            return b""
        keep = self._difference([_to_int(Box(-FAR, -FAR, FAR, FAR).corners())])
        return (_emit(keep, inv) if keep else b"0 0 0 0 re") + b" W n"

    # ---- patterns, soft masks, forms ----------------------------------------

    @staticmethod
    def _pattern(st: State, res):
        """The tiling pattern used as fill colour, if any."""
        if not st.fill or str(st.fill[-1].operator) != "scn" or not st.fill[-1].operands:
            return None
        name = st.fill[-1].operands[-1]
        if not isinstance(name, pikepdf.Name):
            return None
        pat = res.get("/Pattern", Dictionary()).get(str(name))
        return pat if pat is not None and int(pat.get("/PatternType", 0)) == 1 else None

    def _cut_pattern(self, pat, st: State, res, base: Matrix, area: Box, depth: int) -> bytes:
        """If only one tile is visible (a picture used as fill), cut inside
        the tile too. A repeated tile is a texture and stays."""
        m = mul(tuple(float(v) for v in pat.get("/Matrix", IDENTITY)), base)  # type: ignore[arg-type]
        inv = inverse(m)
        if inv is None or area.empty or depth >= MAX_DEPTH:
            return b""
        local = area.transformed(inv)
        cell = Box.of(pat.BBox)
        dx, dy = abs(float(pat.XStep)) or cell.width, abs(float(pat.YStep)) or cell.height
        eps_x, eps_y = dx * 1e-3, dy * 1e-3
        i0, i1 = math.floor((local.x0 - cell.x0 + eps_x) / dx), math.floor((local.x1 - cell.x0 - eps_x) / dx)
        j0, j1 = math.floor((local.y0 - cell.y0 + eps_y) / dy), math.floor((local.y1 - cell.y0 - eps_y) / dy)
        if i0 != i1 or j0 != j1:
            return b""
        ctm = mul((1, 0, 0, 1, i0 * dx, j0 * dy), m)
        new = self.form(pat, res, ctm, area, depth, True)
        if new is pat:
            return b""
        name = self._new_name(res, "/Pattern", new)
        ins = st.fill[-1]
        head = [i for i in st.fill if str(i.operator) == "cs"]
        colour = pikepdf.ContentStreamInstruction([*ins.operands[:-1], name], ins.operator)
        return pikepdf.unparse_content_stream([*head, colour]) + b"\n"

    def _ext_gstate(self, gs, st: State, res, depth: int):
        for key, attr in (("/LW", "width"), ("/ML", "miter"), ("/ca", "fill_alpha"), ("/CA", "stroke_alpha")):
            if key in gs:
                setattr(st, attr, float(gs[key]))
        if "/LC" in gs:
            st.cap = int(gs.LC)
        if "/LJ" in gs:
            st.join = int(gs.LJ)
        if "/D" in gs:
            st.dash = (tuple(float(x) for x in gs.D[0]), float(gs.D[1]))
        mask = gs.get("/SMask")
        if not (self.regions or self.on_image) or not isinstance(mask, pikepdf.Dictionary) or "/G" not in mask or depth >= MAX_DEPTH:
            return None
        ctm = mul(_matrix(mask.G), st.ctm)
        box = Box.of(mask.G.BBox).transformed(ctm) if "/BBox" in mask.G else st.clip
        if self.regions and not self._hits(box):
            return None
        new_g = self.form(mask.G, res, ctm, box, depth, True)
        if new_g is mask.G:
            return None
        new_mask = Dictionary({k: v for k, v in mask.items()})
        new_mask.G = new_g
        new = Dictionary({k: v for k, v in gs.items()})
        new.SMask = new_mask
        return new

    def _do_form(self, form, st: State, res, depth: int, drop_text: bool):
        ctm = mul(_matrix(form), st.ctm)
        clip = st.clip
        if "/BBox" in form:
            box = Box.of(form.BBox).transformed(ctm)
            if self._covers(box):
                self.stats.paths_removed += 1
                return form, True
            clip = clip.clipped(box)
        return self.form(form, res, ctm, clip, depth, drop_text), False

    # ---- images --------------------------------------------------------------

    def _image(self, obj, st: State, res) -> bytes | None:
        quad = bounds([apply(st.ctm, p) for p in _UNIT])
        if self.on_image is not None:
            self.on_image(ImageUse(obj.objgen, quad, quad.clipped(st.clip)))
        if not self._hits(quad):
            return None
        inv = inverse(st.ctm)
        if inv is None or self._covers(quad):
            self.stats.images_removed += 1
            return b""
        w, h = int(obj.Width), int(obj.Height)
        gone = self._pixels_gone(w, h, quad, inv)
        if not gone.any():
            return None
        if gone.all():
            self.stats.images_removed += 1
            return b""
        self.stats.images_changed += 1
        rows, cols = np.flatnonzero(~gone.all(axis=1)), np.flatnonzero(~gone.all(axis=0))
        # What is left, as fractions of the image (x to the right, y down).
        fx0, fx1 = cols[0] / w, (cols[-1] + 1) / w
        fy0, fy1 = rows[0] / h, (rows[-1] + 1) / h
        new = self._cut_samples(obj, gone, (fx0, fy0, fx1, fy1))
        for key in ("/SMask", "/Mask"):
            m = obj.get(key)
            if isinstance(m, pikepdf.Stream):
                mg = gone
                if (int(m.Width), int(m.Height)) != (w, h):
                    mg = self._pixels_gone(int(m.Width), int(m.Height), quad, inv)
                new[key] = self._cut_samples(m, mg, (fx0, fy0, fx1, fy1), mask=True)
        cm = _cm((fx1 - fx0, 0, 0, fy1 - fy0, fx0, 1 - fy1))
        name = self._new_name(res, "/XObject", new)
        return b"q " + cm + f" {name} Do Q".encode()

    def _pixels_gone(self, w: int, h: int, quad: Box, inv: Matrix) -> np.ndarray:
        """Pixels that touch a region, as an H×W mask."""
        gone = np.zeros((h, w), bool)
        around = quad.grown(max(quad.width, quad.height) * 0.01 + 1)
        upright = (abs(inv[1]) + abs(inv[2]) < 1e-9 * (abs(inv[0]) + abs(inv[3]))
                   or abs(inv[0]) + abs(inv[3]) < 1e-9 * (abs(inv[1]) + abs(inv[2])))
        for r in self.regions:
            r = r.clipped(around)
            if r.empty:
                continue
            pts = [(x * w, (1 - y) * h) for x, y in (apply(inv, p) for p in r.corners())]
            if upright:
                b = bounds(pts)
                # 1/50 px of slack, so a region that ends on a pixel's edge spares the next one
                x0, x1 = max(0, math.floor(b.x0 + 0.02)), min(w, math.ceil(b.x1 - 0.02))
                y0, y1 = max(0, math.floor(b.y0 + 0.02)), min(h, math.ceil(b.y1 - 0.02))
                if x1 > x0 and y1 > y0:
                    gone[y0:y1, x0:x1] = True
            else:
                im = Image.new("L", (w, h))
                ImageDraw.Draw(im).polygon(pts, fill=255)
                gone |= np.asarray(im.filter(ImageFilter.MaxFilter(3))) > 0
        return gone

    def _cut_samples(self, obj, gone: np.ndarray, frac, mask: bool = False):
        px = images.decode(obj)
        gh, gw = gone.shape
        if (px.height, px.width) != (gh, gw):  # JPX may disagree with its dictionary
            gone = np.asarray(Image.fromarray(gone).resize((px.width, px.height), Image.Resampling.BOX))
        data = px.data
        # Stencils: unpainted. Soft masks: transparent. Pictures: white.
        # An explicit /Mask is a stencil whose painted (0) samples show the image.
        data[gone] = 0 if (px.stencil or mask) else 255
        if px.alpha is not None:
            px.alpha[gone] = 0
        x0, y0 = math.floor(frac[0] * px.width + 1e-6), math.floor(frac[1] * px.height + 1e-6)
        x1, y1 = math.ceil(frac[2] * px.width - 1e-6), math.ceil(frac[3] * px.height - 1e-6)
        px.data = data[y0:y1, x0:x1]
        enc = images.encode_flate(px.data) if mask and not px.stencil else images.encode_like(obj, px)
        new = images.make_stream(self.pdf, obj, enc, px.stencil)
        if mask and not px.stencil:
            new.ColorSpace = Name.DeviceGray
            if "/Matte" in obj:
                new.Matte = obj.Matte
        if px.alpha is not None:
            a = images.encode_flate(px.alpha[y0:y1, x0:x1])
            new.SMask = images.make_stream(self.pdf, pikepdf.Dictionary(), a)
        return new

    def _inline_to_xobject(self, inline, res):
        s = pikepdf.Stream(self.pdf, inline.read_raw_bytes())
        raw = inline.obj
        for k, v in raw.items():
            full = _INLINE_KEYS.get(str(k), str(k))
            if full == "/ColorSpace" and isinstance(v, pikepdf.Name):
                short = _INLINE_NAMES.get(str(v))
                v = Name(short) if short else res.get("/ColorSpace", Dictionary()).get(str(v), v)
            elif full == "/ColorSpace" and isinstance(v, pikepdf.Array):
                v = pikepdf.Array([Name(_INLINE_NAMES.get(str(x), str(x))) if isinstance(x, pikepdf.Name) else x
                                   for x in v])
            elif full == "/Filter":
                fs = [v] if isinstance(v, pikepdf.Name) else list(v)
                v = pikepdf.Array([Name(_INLINE_NAMES.get(str(x), str(x))) for x in fs])
            s[full] = v
        s.Subtype = Name.Image
        return self.pdf.make_indirect(s)


def letter_box(corners) -> Box:
    """The box to test a letter by: a little inside its own, since
    neighbouring letters may overlap slightly."""
    b = bounds(corners)
    mx, my = min(b.width * 0.08, 0.5), min(b.height * 0.04, 0.5)
    x0, y0 = b.x0 + mx, b.y0 + my
    return Box(x0, y0, max(b.x1 - mx, x0 + 1e-3), max(b.y1 - my, y0 + 1e-3))


# ---- helpers -----------------------------------------------------------------

_UNIT = [(0, 0), (1, 0), (1, 1), (0, 1)]
_INLINE_KEYS = {
    "/BPC": "/BitsPerComponent", "/CS": "/ColorSpace", "/D": "/Decode", "/DP": "/DecodeParms", "/F": "/Filter",
    "/H": "/Height", "/IM": "/ImageMask", "/I": "/Interpolate", "/W": "/Width", "/L": "/Length",
}
_INLINE_NAMES = {
    "/G": "/DeviceGray", "/RGB": "/DeviceRGB", "/CMYK": "/DeviceCMYK", "/I": "/Indexed",
    "/AHx": "/ASCIIHexDecode", "/A85": "/ASCII85Decode", "/LZW": "/LZWDecode", "/Fl": "/FlateDecode",
    "/RL": "/RunLengthDecode", "/CCF": "/CCITTFaxDecode", "/DCT": "/DCTDecode",
    "/DeviceGray": "/DeviceGray", "/DeviceRGB": "/DeviceRGB", "/DeviceCMYK": "/DeviceCMYK",
}


def _colour_base(colour: list) -> list:
    """What set the colour space: cs/CS, or a device operator such as k,
    after which sc sets a colour in that same space."""
    return [i for i in colour[:1] if str(i.operator) not in ("sc", "scn", "SC", "SCN")]


def inherited(obj, key: str):
    """A page attribute, looked up through the page tree."""
    for _ in range(64):
        if key in obj:
            return obj[key]
        if "/Parent" not in obj:
            return None
        obj = obj["/Parent"]
    return None


def _matrix(form) -> Matrix:
    return tuple(float(v) for v in form.get("/Matrix", IDENTITY))  # type: ignore[return-value]


def _copy_resources(res) -> Dictionary:
    out = Dictionary()
    for k, v in (res or Dictionary()).items():
        out[k] = Dictionary({a: b for a, b in v.items()}) if isinstance(v, pikepdf.Dictionary) else v
    return out


def _prune(res, data: bytes) -> None:
    """Drop resources the new stream no longer names: a cut image's original
    must not stay reachable."""
    used: dict[str, set[str]] = {k: set() for k in ("/XObject", "/ExtGState", "/Shading", "/Pattern", "/Properties")}
    tmp = pikepdf.new()
    for ins in pikepdf.parse_content_stream(tmp.make_stream(data)):
        op = str(ins.operator)
        if op in _USES:
            used[_USES[op]].add(str(ins.operands[0]))
        elif op in ("scn", "SCN") and ins.operands and isinstance(ins.operands[-1], pikepdf.Name):
            used["/Pattern"].add(str(ins.operands[-1]))
        elif op in ("BDC", "DP") and isinstance(ins.operands[1], pikepdf.Name):
            used["/Properties"].add(str(ins.operands[1]))
    for kind, names in used.items():
        if kind in res:
            for name in list(res[kind].keys()):
                if name not in names:
                    del res[kind][name]


def _without_replacement_text(props, res):
    """Marked-content properties without the text they duplicate, or None."""
    if isinstance(props, pikepdf.Name):
        props = res.get("/Properties", Dictionary()).get(str(props))
    if not isinstance(props, pikepdf.Dictionary):
        return None
    if not any(k in props for k in ("/ActualText", "/Alt", "/E")):
        return None
    return Dictionary({k: v for k, v in props.items() if k not in ("/ActualText", "/Alt", "/E")
                       and not getattr(v, "is_indirect", False)})


def _segments(path: list):
    """[(op, points)] with v/y/re written as c/m/l/h, and their bounding box."""
    segs: list[tuple[str, list[tuple[float, float]]]] = []
    cur = (0.0, 0.0)
    pts: list[tuple[float, float]] = []
    a: list[float] = []
    stack: list[float] = []
    # Reading the text form is several times faster than reading operands.
    for token in pikepdf.unparse_content_stream(path).split() if path else ():
        if token[-1:].isdigit() or token[-1:] == b".":
            stack.append(float(token))
            continue
        op, a, stack = token.decode(), stack, []
        if op in ("W", "W*"):
            continue
        if op == "h":
            segs.append(("h", []))
            continue
        if op == "re":
            x, y, w, h = a
            new = [("m", [(x, y)]), ("l", [(x + w, y)]), ("l", [(x + w, y + h)]), ("l", [(x, y + h)]), ("h", [])]
            cur = (x, y)
        else:
            p = list(zip(a[::2], a[1::2]))
            if op == "v":
                op, p = "c", [cur, *p]
            elif op == "y":
                op, p = "c", [p[0], p[1], p[1]]
            new = [(op, p)]
            cur = p[-1]
        segs += new
        pts += [q for _, ps in new for q in ps]
    return (bounds(pts) if pts else None), segs


def _to_path(segs, m: Matrix) -> pathops.Path:
    p = pathops.Path()
    started = False
    for op, pts in segs:
        q = [apply(m, x) for x in pts]
        if op == "m":
            p.moveTo(*q[0])
            started = True
        elif op == "h":
            if started:
                p.close()
        elif not started:  # malformed: a segment without a start
            p.moveTo(*q[-1])
            started = True
        elif op == "l":
            p.lineTo(*q[0])
        else:
            p.cubicTo(*q[0], *q[1], *q[2])
    return p


def _to_int(pts) -> list[tuple[int, int]]:
    return [(round(x * UNITS), round(y * UNITS)) for x, y in pts]


def _flatten(p: pathops.Path, m: Matrix, even_odd: bool = False) -> Shape:
    """The path as polygons in user space, mapped by `m`, that are to be
    filled by the non-zero rule."""
    out: Shape = []
    pts: list[tuple[float, float]] = []

    def finish() -> None:
        poly = _to_int(pts)
        if len(poly) > 2:
            out.append(poly)

    for verb, raw in p:
        q = [apply(m, x) for x in raw]
        if verb == pathops.PathVerb.MOVE:
            finish()
            pts = q
        elif verb == pathops.PathVerb.LINE:
            pts.append(q[0])
        elif verb in (pathops.PathVerb.QUAD, pathops.PathVerb.CUBIC):
            pts += _curve([pts[-1], *q])
    finish()
    if even_odd and out:
        pc = pyclipper.Pyclipper()
        try:
            pc.AddPaths(out, pyclipper.PT_SUBJECT, True)
            out = pc.Execute(pyclipper.CT_UNION, pyclipper.PFT_EVENODD, pyclipper.PFT_EVENODD)
        except pyclipper.ClipperException:
            return []
    return out


def _curve(c) -> list[tuple[float, float]]:
    """Points along a Bézier curve, at most TOLERANCE away from it."""
    n = len(c) - 1
    bend = max(math.hypot(c[i][0] - 2 * c[i + 1][0] + c[i + 2][0], c[i][1] - 2 * c[i + 1][1] + c[i + 2][1])
               for i in range(n - 1))
    steps = min(200, max(1, math.ceil(math.sqrt(n * (n - 1) / 8 * bend / TOLERANCE))))
    out = []
    for k in range(1, steps + 1):
        t = k / steps
        level = list(c)
        while len(level) > 1:
            level = [(a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t) for a, b in zip(level, level[1:])]
        out.append(level[0])
    return out


def _shape_box(shape: Shape) -> Box | None:
    pts = [q for poly in shape for q in poly]
    if not pts:
        return None
    b = bounds(pts)
    return Box(b.x0 / UNITS, b.y0 / UNITS, b.x1 / UNITS, b.y1 / UNITS)


def _emit(shape: Shape, m: Matrix) -> bytes:
    """Path construction operators, with the points mapped by `m`."""
    out: list[str] = []
    for poly in shape:
        for i, (x, y) in enumerate(poly):
            px, py = apply(m, (x / UNITS, y / UNITS))
            out.append(f"{_num(px)} {_num(py)} {'l' if i else 'm'}")
        out.append("h")
    return " ".join(out).encode() or b"0 0 0 0 re"
