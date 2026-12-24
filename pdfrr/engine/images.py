"""Raster images inside a PDF: decoding to pixels and encoding new streams."""

from __future__ import annotations

import io
import struct
import zlib
from dataclasses import dataclass

import numpy as np
import pikepdf
import pymupdf
from PIL import Image
from pikepdf import Name

Image.MAX_IMAGE_PIXELS = None  # the PDF is the user's own file
DEFAULT_QUALITY = 92

# libjpeg's standard luminance quantisation table (quality 50).
_STD_LUMA_SUM = 3685


@dataclass
class Pixels:
    """`data` is H×W (gray, or a stencil where 255 = painted) or H×W×3."""
    data: np.ndarray
    stencil: bool = False
    bilevel: bool = False
    alpha: np.ndarray | None = None  # from a colour-key mask only

    @property
    def width(self) -> int:
        return self.data.shape[1]

    @property
    def height(self) -> int:
        return self.data.shape[0]


@dataclass
class Encoded:
    """Plain Python values only (names as "/Name" strings), so that results
    can be sent to the worker process; `pdf_value` turns them into PDF ones."""
    data: bytes
    keys: dict  # Filter, DecodeParms, BitsPerComponent, Width, Height (and ColorSpace)


def pdf_value(v):
    if isinstance(v, str):
        return Name(v)
    if isinstance(v, bytes):
        return pikepdf.String(v)
    if isinstance(v, dict):
        return pikepdf.Dictionary({f"/{k}": pdf_value(x) for k, x in v.items()})
    if isinstance(v, list):
        return pikepdf.Array([pdf_value(x) for x in v])
    return v


def jpeg_quality(data: bytes) -> int:
    """libjpeg quality matching the first quantisation table."""
    i = data.find(b"\xff\xdb")
    if i < 0 or len(data) < i + 5 + 64:
        return DEFAULT_QUALITY
    wide = data[i + 4] >> 4
    raw = data[i + 5: i + 5 + (128 if wide else 64)]
    total = sum(struct.unpack(">64H", raw)) if wide and len(raw) == 128 else sum(raw)
    scale = total * 100 / _STD_LUMA_SUM
    q = (200 - scale) / 2 if scale <= 100 else 5000 / max(scale, 1)
    return int(min(97, max(30, round(q))))


def filters(obj: pikepdf.Object) -> list[str]:
    f = obj.get("/Filter")
    if f is None:
        return []
    return [str(f)] if isinstance(f, pikepdf.Name) else [str(x) for x in f]


def is_bilevel(obj: pikepdf.Object) -> bool:
    return int(obj.get("/BitsPerComponent", 8)) == 1 or any(
        f in ("/CCITTFaxDecode", "/JBIG2Decode") for f in filters(obj))


def pixmap_pixels(pix: pymupdf.Pixmap, stencil: bool, bilevel: bool) -> Pixels:
    n = pix.n
    a = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.stride)[:, : pix.width * n]
    if stencil:
        return Pixels(a.reshape(pix.height, pix.width, n)[..., -1].copy(), stencil=True, bilevel=True)
    alpha = None
    if pix.alpha:
        alpha = a.reshape(pix.height, pix.width, n)[..., -1].copy()
        pix = pymupdf.Pixmap(pix, 0)
    if pix.colorspace is None or pix.colorspace.n not in (1, 3):
        pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
    n = pix.n
    a = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.stride)[:, : pix.width * n]
    data = a.reshape(pix.height, pix.width, n).copy()
    return Pixels(data[..., 0] if n == 1 else data, bilevel=bilevel and n == 1, alpha=alpha)


def decode(obj: pikepdf.Object) -> Pixels:
    """Decode an image XObject. MuPDF does the work, on a one-image PDF."""
    tmp = pikepdf.new()
    tmp.add_blank_page()
    s = pikepdf.Stream(tmp, obj.read_raw_bytes())
    for k, v in obj.items():
        if k in ("/Length", "/SMask", "/Metadata", "/OC", "/Alternates", "/OPI", "/StructParent"):
            continue
        if k == "/Mask" and not isinstance(v, pikepdf.Array):
            continue
        s[k] = tmp.copy_foreign(v) if getattr(v, "is_indirect", False) else _detached(tmp, v)
    s["/Subtype"] = Name.Image
    tmp.pages[0].Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(I=tmp.make_indirect(s)))
    buf = io.BytesIO()
    tmp.save(buf)
    doc = pymupdf.open("pdf", buf.getvalue())
    xref = next(x for x in range(1, doc.xref_length()) if doc.xref_get_key(x, "Subtype")[1] == "/Image")
    stencil = bool(obj.get("/ImageMask", False))
    return pixmap_pixels(pymupdf.Pixmap(doc, xref), stencil, is_bilevel(obj))


def _detached(pdf: pikepdf.Pdf, v):
    """Copy a direct value that may hold references into another PDF."""
    if isinstance(v, pikepdf.Array):
        return pikepdf.Array([_detached(pdf, x) for x in v])
    if isinstance(v, pikepdf.Dictionary):
        return pikepdf.Dictionary({k: _detached(pdf, x) for k, x in v.items()})
    if isinstance(v, pikepdf.Object) and v.is_indirect:
        return pdf.copy_foreign(v)
    return v


# ---- encoding --------------------------------------------------------------


def encode_jpeg(data: np.ndarray, quality: int) -> Encoded:
    im = Image.fromarray(data)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality, optimize=True, progressive=False,
            subsampling=0 if quality >= 90 else 2)
    return Encoded(buf.getvalue(), dict(
        Filter="/DCTDecode", BitsPerComponent=8, Width=im.width, Height=im.height,
        ColorSpace="/DeviceGray" if im.mode == "L" else "/DeviceRGB"))


def _png_idat(im: Image.Image) -> bytes:
    """A PNG's image data is exactly a Flate stream with predictor 15."""
    buf = io.BytesIO()
    im.save(buf, "PNG", compress_level=9)
    raw, out, i = buf.getvalue(), b"", 8
    while i < len(raw):
        size, kind = struct.unpack(">I4s", raw[i: i + 8])
        if kind == b"IDAT":
            out += raw[i + 8: i + 8 + size]
        i += 12 + size
    return out


def _flate(im: Image.Image, colours: int, bits: int, space) -> Encoded:
    return Encoded(_png_idat(im), dict(
        Filter="/FlateDecode", BitsPerComponent=bits, Width=im.width, Height=im.height, ColorSpace=space,
        DecodeParms=dict(Predictor=15, Colors=colours, BitsPerComponent=bits, Columns=im.width)))


def encode_flate(data: np.ndarray) -> Encoded:
    im = Image.fromarray(data)
    gray = im.mode == "L"
    return _flate(im, 1 if gray else 3, 8, "/DeviceGray" if gray else "/DeviceRGB")


def encode_palette(im: Image.Image, colours: int = 256) -> tuple[Encoded, np.ndarray]:
    """Up to 256 colours, no dithering. Returns the resulting pixels too."""
    pal = im.convert("RGB").quantize(colours, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    table = bytes(pal.getpalette("RGB") or b"")[: 768]
    n = len(table) // 3
    index = np.asarray(pal)
    space = ["/Indexed", "/DeviceRGB", n - 1, table]
    enc = _flate(Image.fromarray(index), 1, 8, space)
    return enc, np.frombuffer(table, np.uint8).reshape(n, 3)[index]


def encode_bilevel(data: np.ndarray, stencil: bool) -> Encoded:
    """1 bit per pixel, CCITT Group 4 or Flate, whichever is smaller.
    A stencil's painted pixels (255) become sample 0."""
    ones = data < 128 if stencil else data >= 128
    h, w = ones.shape
    packed = np.packbits(ones, axis=1).tobytes()
    out = Encoded(zlib.compress(packed, 9), dict(Filter="/FlateDecode", BitsPerComponent=1, Width=w, Height=h))
    buf = io.BytesIO()
    Image.fromarray(ones).save(buf, "TIFF", compression="group4", tiffinfo={278: h})
    buf.seek(0)
    tif = Image.open(buf)
    offsets, counts = tif.tag_v2[273], tif.tag_v2[279]
    if len(offsets) == 1:
        g4 = buf.getvalue()[offsets[0]: offsets[0] + counts[0]]
        if len(g4) < len(out.data) and tif.tag_v2.get(266, 1) == 1:
            # Pillow codes its 1 samples as black.
            out = Encoded(g4, dict(
                Filter="/CCITTFaxDecode", BitsPerComponent=1, Width=w, Height=h,
                DecodeParms=dict(K=-1, Columns=w, Rows=h, BlackIs1=True)))
    if not stencil:
        out.keys["ColorSpace"] = "/DeviceGray"
    return out


def keeps_colour_space(obj: pikepdf.Object, channels: int) -> bool:
    """True if new samples may keep the image's own (e.g. ICC) space."""
    cs = obj.get("/ColorSpace")
    if isinstance(cs, pikepdf.Array) and len(cs) > 1:
        if cs[0] == Name.ICCBased:
            return int(cs[1].get("/N", 0)) == channels
        if cs[0] == Name.CalRGB:
            return channels == 3
        if cs[0] == Name.CalGray:
            return channels == 1
    return False


def make_stream(pdf: pikepdf.Pdf, old: pikepdf.Object, enc: Encoded, stencil: bool = False) -> pikepdf.Object:
    """A new image XObject with `enc`'s samples and `old`'s other settings
    (without its mask, metadata or decode array)."""
    s = pikepdf.Stream(pdf, enc.data)
    s.Type, s.Subtype = Name.XObject, Name.Image
    for k, v in enc.keys.items():
        s[f"/{k}"] = pdf_value(v)
    if stencil:
        s.ImageMask = True
    else:
        space = enc.keys.get("ColorSpace")
        channels = {"/DeviceGray": 1, "/DeviceRGB": 3}.get(space, 0) if isinstance(space, str) else 0
        if channels and keeps_colour_space(old, channels):
            s.ColorSpace = old.ColorSpace
    for k in ("/Interpolate", "/Intent", "/OC"):
        if k in old:
            s[k] = old[k]
    return pdf.make_indirect(s)


def encode_like(obj: pikepdf.Object, px: Pixels) -> Encoded:
    """Encode edited pixels about as the original was: JPEG stays JPEG at its
    own quality, 1-bit stays 1-bit, everything else is lossless."""
    if px.stencil or px.bilevel:
        return encode_bilevel(px.data, px.stencil)
    if "/DCTDecode" in filters(obj):
        raw = obj.read_raw_bytes()
        return encode_jpeg(px.data, jpeg_quality(raw) if filters(obj) == ["/DCTDecode"] else DEFAULT_QUALITY)
    if "/JPXDecode" in filters(obj):
        return encode_jpeg(px.data, DEFAULT_QUALITY)
    return encode_flate(px.data)
