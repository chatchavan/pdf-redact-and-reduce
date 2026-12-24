"""Lists a PDF's images and re-encodes chosen ones at a lower quality.

One quality value (5–99) sets both the JPEG quality and the resolution. The
resolution is relative to how large the image is shown: slides may be 1920 pt
wide, so points say little, but "pixels across a full page" does."""

from __future__ import annotations

import io
from dataclasses import dataclass, field

import numpy as np
import pikepdf
import pymupdf
from PIL import Image
from pikepdf import Name

from pdfrr.engine import images
from pdfrr.engine.cut import Cutter, ImageUse
from pdfrr.engine.geometry import Box
from pdfrr.engine.redact import page_box

ORIGINAL = 100  # slider value that leaves an image alone
MIN_QUALITY = 5
MIN_GAIN = 0.97  # a result must be at most this share of the original


@dataclass
class ImageItem:
    objgen: tuple[int, int]
    width: int
    height: int
    size: int  # bytes in the file, soft mask included
    kind: str
    uses: list[tuple[int, Box]] = field(default_factory=list)  # page, visible part
    density: float = 0.0  # pixels along a full page's long side, where shown largest
    fixed: str = ""  # why it cannot be reduced, if so

    @property
    def xref(self) -> int:
        return self.objgen[0]

    @property
    def pages(self) -> list[int]:
        return sorted({p for p, _ in self.uses})


@dataclass
class Result:
    size: int
    width: int
    height: int
    image: images.Encoded | None  # None: the original stays (no gain)
    mask: images.Encoded | None = None
    how: str = ""


def jpeg_level(quality: int) -> int:
    return round(22 + 0.70 * quality)


def page_pixels(quality: int) -> float:
    """Pixels allowed along a full page's long side: A4 at 50 is ~165 dpi."""
    return 600 + 3800 * (quality / 100) ** 1.5


def raw_size(obj) -> int:
    n = len(obj.read_raw_bytes())
    m = obj.get("/SMask")
    return n + (len(m.read_raw_bytes()) if isinstance(m, pikepdf.Stream) else 0)


def _kind(obj) -> str:
    f = images.filters(obj)
    if images.is_bilevel(obj):
        return "1-bit"
    return "JPEG" if "/DCTDecode" in f else "JPEG 2000" if "/JPXDecode" in f else "Lossless"


def page_images(pdf: pikepdf.Pdf, pno: int) -> list[ImageUse]:
    """Every image drawn on the page, bottom to top, as far as visible."""
    found: list[ImageUse] = []
    page = pdf.pages[pno]
    try:
        Cutter(pdf, [], found.append).page(page, page_box(page))
    except (pikepdf.PdfError, ValueError, TypeError, KeyError, AttributeError):
        pass  # a page that cannot be read lists what was found so far
    return found


def add_page(pdf: pikepdf.Pdf, pno: int, items: dict[tuple[int, int], ImageItem]) -> None:
    """Add one page's images to the inventory."""
    box = page_box(pdf.pages[pno])
    long_side = max(box.width, box.height)
    for use in page_images(pdf, pno):
        if use.objgen == (0, 0):
            continue
        item = items.get(use.objgen)
        if item is None:
            obj = pdf.get_object(use.objgen)
            item = ImageItem(use.objgen, int(obj.Width), int(obj.Height), raw_size(obj), _kind(obj))
            smask = obj.get("/SMask")
            if isinstance(obj.get("/Mask"), pikepdf.Array):
                item.fixed = "colour-key transparency"
            elif isinstance(smask, pikepdf.Stream) and "/Matte" in smask:
                item.fixed = "pre-blended transparency"
            elif min(item.width, item.height) < 8:
                item.fixed = "tiny"
            items[use.objgen] = item
        if not use.visible.empty:
            item.uses.append((pno, use.visible))
        shown = max(use.box.width, use.box.height, 1e-3)
        density = max(item.width, item.height) / shown * long_side
        item.density = min(item.density or density, density)


def inventory(pdf: pikepdf.Pdf) -> dict[tuple[int, int], ImageItem]:
    items: dict[tuple[int, int], ImageItem] = {}
    for pno in range(len(pdf.pages)):
        add_page(pdf, pno, items)
    return items


# ---- re-encoding -------------------------------------------------------------


@dataclass
class Source:
    """Decoded pixels, kept while the user moves the slider."""
    item: ImageItem
    pixels: images.Pixels
    mask: np.ndarray | None
    mask_size: int
    jpeg: int | None  # quality of the original, if a JPEG


def load(pdf: pikepdf.Pdf, item: ImageItem) -> Source:
    obj = pdf.get_object(item.objgen)
    smask = obj.get("/SMask")
    has_mask = isinstance(smask, pikepdf.Stream)
    jpeg = images.jpeg_quality(obj.read_raw_bytes()) if images.filters(obj) == ["/DCTDecode"] else None
    mask = images.decode(smask).data if has_mask else None
    if mask is not None and mask.ndim == 3:
        mask = mask[..., 0]
    return Source(item, images.decode(obj), mask, len(smask.read_raw_bytes()) if has_mask else 0, jpeg)


def reduce(src: Source, quality: int) -> Result:
    item = src.item
    same = Result(item.size, item.width, item.height, None, how="unchanged")
    if quality >= ORIGINAL or item.fixed:
        return same
    px = src.pixels
    if px.stencil or px.bilevel:
        enc, how = images.encode_bilevel(px.data, px.stencil), "1-bit, packed without loss"
    else:
        scale = min(1.0, page_pixels(quality) / max(item.density, 1))
        if scale > 0.92:
            scale = 1.0  # not worth the blur
        im = Image.fromarray(px.data)
        if scale < 1:
            im = im.resize((max(1, round(im.width * scale)), max(1, round(im.height * scale))),
                           Image.Resampling.LANCZOS)
        level = jpeg_level(quality)
        if src.jpeg is not None:
            level = min(level, src.jpeg)
        enc, how = images.encode_jpeg(np.asarray(im), level), "JPEG"
        if src.jpeg is None:  # diagrams and screenshots: few colours, sharp edges
            flat, approx = images.encode_palette(im)
            error = np.abs(approx.astype(np.int16) - np.asarray(im.convert("RGB"))).mean()
            if len(flat.data) <= 1.15 * len(enc.data) and error < 1.5 + (100 - quality) * 0.03:
                enc, how = flat, "256 colours"
    mask = None
    mask_size = src.mask_size
    if src.mask is not None and not (px.stencil or px.bilevel):
        mask = _reduce_mask(src.mask, enc.keys["Width"] / item.width, quality)
        if len(mask.data) >= src.mask_size:
            mask = None
        else:
            mask_size = len(mask.data)
    if len(enc.data) >= item.size - src.mask_size:  # the picture itself does not shrink
        enc = None
    total = (len(enc.data) if enc else item.size - src.mask_size) + mask_size
    if total > item.size * MIN_GAIN:
        return same
    w, h = (enc.keys["Width"], enc.keys["Height"]) if enc else (item.width, item.height)
    return Result(total, w, h, enc, mask, how if enc else "transparency only")


def _reduce_mask(mask: np.ndarray, scale: float, quality: int) -> images.Encoded:
    im = Image.fromarray(mask)
    if scale < 1:
        im = im.resize((max(1, round(im.width * scale)), max(1, round(im.height * scale))), Image.Resampling.BOX)
    a = np.asarray(im)
    flat, jpeg = images.encode_flate(a), images.encode_jpeg(a, max(75, jpeg_level(quality)))
    # JPEG speckles hard edges: only for soft shadows, where it saves a lot.
    return jpeg if len(jpeg.data) < 0.5 * len(flat.data) else flat


# ---- putting results into a document --------------------------------------------


def apply(pdf: pikepdf.Pdf, results: dict[tuple[int, int], Result]) -> None:
    for objgen, r in results.items():
        obj = pdf.get_object(objgen)
        if r.mask is not None:
            obj.SMask = images.make_stream(pdf, pikepdf.Dictionary(), r.mask)
        if r.image is None:
            continue
        new = images.make_stream(pdf, obj, r.image, bool(obj.get("/ImageMask", False)))
        keep = {k: new[k] for k in new.keys() if k not in ("/Length", "/Filter", "/DecodeParms")}
        obj.write(new.read_raw_bytes(), filter=new.Filter, decode_parms=new.get("/DecodeParms"))
        for k in ("/Decode", "/Metadata", "/ColorSpace"):
            if k in obj:
                del obj[k]
        for k, v in keep.items():
            obj[k] = v


class Preview:
    """A second copy of the document whose images can be swapped in place."""

    def __init__(self, data: bytes) -> None:
        self.doc = pymupdf.open("pdf", data)
        self._original: dict[int, tuple[str, bytes]] = {}

    def show(self, item: ImageItem, r: Result | None) -> None:
        x = item.xref
        if r is None or (r.image is None and r.mask is None):
            if x in self._original:
                obj, raw = self._original.pop(x)
                self._write(x, obj, raw)
            return
        if x not in self._original:
            self._original[x] = (self.doc.xref_object(x), self.doc.xref_stream_raw(x))
        obj, raw = self._original[x]
        self._write(x, obj, raw)
        if r.image is not None:
            space = self.doc.xref_get_key(x, "ColorSpace")[1]
            keep_space = self._keeps_space(space, r.image)
            self._encoded(x, r.image, space if keep_space else None)
            self.doc.xref_set_key(x, "Decode", "null")
        if r.mask is not None:
            m = self.doc.get_new_xref()
            self.doc.update_object(m, "<</Type/XObject/Subtype/Image>>")
            self._encoded(m, r.mask, None)
            self.doc.xref_set_key(x, "SMask", f"{m} 0 R")
        pymupdf.TOOLS.store_shrink(100)

    def _keeps_space(self, space: str, enc: images.Encoded) -> bool:
        ref = self.doc.xref_object(int(space.split()[0])) if space.endswith(" R") and space[0].isdigit() else space
        if "ICCBased" not in ref or enc.keys.get("ColorSpace") not in ("/DeviceRGB", "/DeviceGray"):
            return False
        profile = int(ref.split("ICCBased")[1].split()[0])
        n = self.doc.xref_get_key(profile, "N")[1]
        return n == ("3" if enc.keys["ColorSpace"] == "/DeviceRGB" else "1")

    def _encoded(self, x: int, enc: images.Encoded, space: str | None) -> None:
        self.doc.update_stream(x, enc.data, new=True, compress=False)
        self.doc.xref_set_key(x, "DecodeParms", "null")
        for k, v in enc.keys.items():
            text = images.pdf_value(v).unparse().decode("latin-1") if isinstance(v, (dict, list)) else str(v)
            text = text.lower() if isinstance(v, bool) else text
            self.doc.xref_set_key(x, k, space if k == "ColorSpace" and space else text)

    def _write(self, x: int, obj: str, raw: bytes) -> None:
        self.doc.update_stream(x, raw, new=True, compress=False)
        self.doc.update_object(x, obj)
        pymupdf.TOOLS.store_shrink(100)


@dataclass
class Estimate:
    """Predicts the saved size without building the file at every change."""
    images_before: int  # as stored in the original
    images_after: int  # after the lossless clean-up alone
    other: int  # everything else, cleaned up

    @staticmethod
    def of(items: dict, cleaned: bytes) -> Estimate:
        pdf = pikepdf.open(io.BytesIO(cleaned))
        after = sum(len(o.read_raw_bytes()) for o in pdf.objects
                    if isinstance(o, pikepdf.Stream) and o.get("/Subtype") == Name.Image)
        return Estimate(sum(i.size for i in items.values()), after, len(cleaned) - after)

    def size(self, items: dict, results: dict) -> int:
        changed = {k: r for k, r in results.items() if r.image or r.mask}
        same = sum(i.size for k, i in items.items() if k not in changed)
        share = min(1.0, self.images_after / self.images_before) if self.images_before else 1.0
        return round(self.other + same * share + sum(r.size for r in changed.values()))
