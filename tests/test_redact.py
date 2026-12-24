import io

import numpy as np
import pikepdf
import pymupdf
import pytest

from conftest import photo, png
from pdfrr.engine import redact, textlayer
from pdfrr.engine.geometry import Box
from pdfrr.engine.redact import Edits, Mark, Style

BLANK = Style(fill=None)


def render(data, pno=0, clip=None, dpi=144):
    pix = pymupdf.open("pdf", data)[pno].get_pixmap(dpi=dpi, alpha=False, clip=clip)
    return np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3).astype(int)


def flip(h, x0, y0, x1, y1):
    """Top-left page coordinates to user space."""
    return Box(x0, h - y1, x1, h - y0)


def run(data, edits):
    out, report = redact.apply(data, edits)
    redact.verify(out, edits, report)
    assert report.problems == []
    return out, report


@pytest.mark.parametrize("area", [(0, 0, 150, 500), (100, 150, 230, 380), (180, 100, 300, 470), (30, 270, 90, 340)])
def test_blank_area_is_empty_and_rest_unchanged(rich_pdf, area):
    out, _ = run(rich_pdf, Edits([Mark(0, (flip(500, *area),), BLANK)]))
    a, b = render(rich_pdf), render(out)
    x0, y0, x1, y1 = (v * 2 for v in area)
    inside = b[max(0, y0 + 3):y1 - 3, max(0, x0 + 3):x1 - 3]
    assert (inside < 215).mean() < 0.002  # JPEG ringing aside
    # Text goes by whole letters and the highlight entirely: compare below them.
    keep = np.ones(a.shape[:2], bool)
    keep[max(0, y0 - 4):y1 + 4, max(0, x0 - 4):x1 + 4] = False
    keep[:2 * 90] = False
    diff = np.abs(a - b).max(-1)
    assert (diff[keep] > 40).mean() < 0.002
    pdf = pikepdf.open(io.BytesIO(out))
    assert len(pdf.pages) == 2


def test_only_marked_letters_go(rich_pdf):
    doc = pymupdf.open("pdf", rich_pdf)
    cs = textlayer.chars(textlayer.neutral_page(doc, 0))
    (boxes,) = textlayer.search(cs, "secret LEFT")
    out, report = run(rich_pdf, Edits([Mark(0, tuple(boxes))]))
    text = pymupdf.open("pdf", out)[0].get_text()
    assert "SECRET" not in text and "left" not in text
    assert "and PUBLIC right" in text and "Second line of words here" in text
    assert report.letters == 10
    assert any("still appears on page 2" in n for n in report.notes)
    x = render(out)
    b = boxes[0]
    assert x[int((500 - (b.y0 + b.y1) / 2) * 2), int(b.x0 + b.x1)].max() == 0  # the black box


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_crop_removes_everything_outside(rich_pdf, rotation):
    d = pymupdf.open("pdf", rich_pdf)
    d[0].set_rotation(rotation)
    data = d.tobytes()
    crop = Box(100, 100, 300, 350)
    out, _ = run(data, Edits(crops={0: crop}))
    p = pymupdf.open("pdf", out)[0]
    assert p.rotation == rotation
    assert {round(p.rect.width), round(p.rect.height)} == {200, 250}
    d[0].set_cropbox(pymupdf.Rect(100, 150, 300, 400))
    a, b = render(d.tobytes()), render(out)
    assert a.shape == b.shape
    diff = np.abs(a - b).max(-1)[4:-4, 4:-4]
    assert (diff > 40).mean() < 0.004
    # Open the box wide again: nothing may be hiding out there.
    q = pikepdf.open(io.BytesIO(out))
    q.pages[0].obj.MediaBox = q.pages[0].obj.CropBox = pikepdf.Array([0, 0, 400, 500])
    q.pages[0].obj.Rotate = 0
    buf = io.BytesIO()
    q.save(buf)
    wide = render(buf.getvalue())
    wide[150 * 2 - 2:400 * 2 + 2, 100 * 2 - 2:300 * 2 + 2] = 255
    assert (wide < 250).sum() == 0


def test_crop_really_crops_image_data(rich_pdf):
    # The JPEG covers x 40..200; keep 120..: half of its 240 px.
    out, report = run(rich_pdf, Edits(crops={0: Box(120, 0, 400, 500)}))
    sizes = [(i[2], i[3]) for i in pymupdf.open("pdf", out)[0].get_images()]
    assert (120, 160) in sizes and (240, 160) in sizes
    assert report.images_changed == 1


def test_shared_image_on_other_page_is_untouched():
    d = pymupdf.open()
    data = png(photo(), "JPEG")
    for _ in range(2):
        d.new_page(width=300, height=200).insert_image((0, 0, 300, 200), stream=data)
    src = d.tobytes(garbage=3)
    out, _ = run(src, Edits([Mark(0, (Box(50, 50, 100, 100),), BLANK)]))
    assert np.array_equal(render(src, 1), render(out, 1))


@pytest.mark.parametrize("kind", ["1bit", "stencil", "palette", "gray", "cmyk"])
def test_image_kinds(kind):
    d = pymupdf.open()
    p = d.new_page(width=240, height=160)
    im = {"1bit": lambda: photo().convert("1"), "palette": lambda: photo().quantize(16),
          "gray": lambda: photo(mode="L"), "cmyk": lambda: photo().convert("CMYK"),
          "stencil": lambda: photo().convert("1")}[kind]()
    p.insert_image((0, 0, 240, 160), stream=png(im, "TIFF" if kind == "cmyk" else "PNG"))
    src = d.tobytes()
    if kind == "stencil":
        q = pikepdf.open(io.BytesIO(src))
        for o in q.objects:
            if isinstance(o, pikepdf.Stream) and o.get("/Subtype") == "/Image":
                o.write(np.packbits(np.asarray(im), axis=1).tobytes())
                for k in ("/ColorSpace", "/Decode", "/DecodeParms"):
                    if k in o:
                        del o[k]
                o.ImageMask, o.BitsPerComponent = True, 1
        b = io.BytesIO()
        q.save(b)
        src = b.getvalue()
    out, _ = run(src, Edits([Mark(0, (Box(60, 40, 120, 100),), BLANK)]))
    a, b = render(src, dpi=72), render(out, dpi=72)
    assert b[62:118, 62:118].min() > 240
    diff = np.abs(a - b).max(-1)
    diff[58:122, 58:122] = 0
    assert (diff > (60 if kind == "cmyk" else 12)).mean() < 0.01


def test_one_bit_encoding_keeps_polarity():
    from pdfrr.engine import images
    big = np.zeros((600, 800), np.uint8)
    big[100:300, 50:700] = 255
    noisy = (np.random.default_rng(0).random((60, 80)) > .5).astype("uint8") * 255
    used = set()
    for a in (big, noisy):
        for stencil in (False, True):
            q = pikepdf.new()
            enc = images.encode_bilevel(a, stencil)
            used.add(str(enc.keys["Filter"]))
            s = images.make_stream(q, pikepdf.Dictionary(), enc, stencil)
            assert np.array_equal(images.decode(s).data, a)
    assert used == {"/CCITTFaxDecode", "/FlateDecode"}


def test_colour_set_after_device_operator():
    """`0 0 0 1 K` then `1 0 0 0 SC` is still CMYK."""
    q = pikepdf.new()
    q.add_blank_page(page_size=(200, 100))
    q.pages[0].Contents = q.make_stream(b"0 0 0 1 K 1 0 0 0 SC 20 w 0 50 m 200 50 l S")
    b = io.BytesIO()
    q.save(b)
    out, _ = run(b.getvalue(), Edits([Mark(0, (Box(0, 0, 50, 100),), BLANK)]))
    a, c = render(b.getvalue()), render(out)
    assert np.abs(a[:, 110:] - c[:, 110:]).max() < 5


def test_rotated_image():
    d = pymupdf.open()
    d.new_page(width=300, height=300)
    xref = d[0].insert_image((0, 0, 100, 100), stream=png(photo(), "JPEG", quality=95), keep_proportion=False)
    name = d[0].get_images()[0][7]
    d.update_stream(d[0].get_contents()[0], f"q 140 80 -60 120 110 40 cm /{name} Do Q".encode())
    src = d.tobytes()
    assert xref
    out, _ = run(src, Edits([Mark(0, (Box(120, 100, 170, 160),), BLANK)]))
    a, b = render(src, dpi=72), render(out, dpi=72)
    assert b[142:198, 122:168].min() > 200
    diff = np.abs(a - b).max(-1)
    diff[136:204, 116:174] = 0
    assert (diff > 40).mean() < 0.005


def test_picture_used_as_pattern_fill():
    q = pikepdf.new()
    q.add_blank_page(page_size=(200, 200))
    im = pikepdf.Stream(q, photo(100, 100).tobytes())
    im.Type, im.Subtype, im.Width, im.Height = pikepdf.Name.XObject, pikepdf.Name.Image, 100, 100
    im.ColorSpace, im.BitsPerComponent = pikepdf.Name.DeviceRGB, 8
    pat = pikepdf.Stream(q, b"100 0 0 100 0 0 cm /I Do")
    pat.PatternType, pat.PaintType, pat.TilingType = 1, 1, 1
    pat.BBox, pat.XStep, pat.YStep = pikepdf.Array([0, 0, 100, 100]), 100, 100
    pat.Matrix = pikepdf.Array([1.5, 0, 0, 1.5, 20, 20])
    pat.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(I=q.make_indirect(im)))
    q.pages[0].Resources = pikepdf.Dictionary(Pattern=pikepdf.Dictionary(P=q.make_indirect(pat)))
    q.pages[0].Contents = q.make_stream(b"/Pattern cs /P scn 20 20 150 150 re f")
    b = io.BytesIO()
    q.save(b)
    out, report = run(b.getvalue(), Edits([Mark(0, (Box(10, 10, 95, 200),), BLANK)]))
    assert report.images_changed == 1
    res = pikepdf.open(io.BytesIO(pymupdf.open("pdf", out).tobytes(garbage=4)))
    ims = [o for o in res.objects if isinstance(o, pikepdf.Stream) and o.get("/Subtype") == "/Image"]
    assert [int(o.Width) for o in ims] == [50]  # the original is gone from the file
    a, c = render(b.getvalue()), render(out)
    assert np.abs(a[:, 196:] - c[:, 196:]).max() < 40
    assert c[:, :188].min() == 255


def test_form_field_value_is_removed():
    d = pymupdf.open()
    p = d.new_page()
    for n, y in (("a", 100), ("b", 200)):
        w = pymupdf.Widget()
        w.field_name, w.field_type, w.field_value = n, pymupdf.PDF_WIDGET_TYPE_TEXT, f"value-{n}"
        w.rect = pymupdf.Rect(100, y, 300, y + 20)
        p.add_widget(w)
    out, report = run(d.tobytes(), Edits([Mark(0, (flip(p.rect.height, 90, 90, 310, 130),))]))
    assert report.annotations == 1
    assert [w.field_value for w in pymupdf.open("pdf", out)[0].widgets()] == ["value-b"]
    assert b"value-a" not in pymupdf.open("pdf", out).tobytes(expand=255, garbage=4)


def test_label_and_bookmark(rich_pdf):
    d = pymupdf.open("pdf", rich_pdf)
    d.set_toc([[1, "SECRET left", 1], [1, "Fine", 2]])
    cs = textlayer.chars(textlayer.neutral_page(pymupdf.open("pdf", rich_pdf), 0))
    (boxes,) = textlayer.search(cs, "SECRET left")
    out, _ = run(d.tobytes(), Edits([Mark(0, tuple(boxes), Style((1, 1, 0), "name (x)"))]))
    r = pymupdf.open("pdf", out)
    assert [t[1] for t in r.get_toc()] == ["[redacted]", "Fine"]
    assert "name (x)" in r[0].get_text()


def test_verify_notices_leftovers(rich_pdf):
    edits = Edits([Mark(0, (flip(500, 30, 40, 390, 430),))])
    report = redact.Report()
    redact.verify(rich_pdf, edits, report)
    text = " ".join(report.problems)
    assert "letters" in text and "drawing" in text and "image" in text and "annotation" in text


@pytest.mark.parametrize("spacing", ["", "2 Tc 5 Tw 80 Tz ", "3 Ts "])
def test_other_letters_do_not_move(spacing):
    d = pymupdf.open()
    p = d.new_page()
    p.insert_text((50, 100), "start WiWi and end", fontsize=12)
    x = p.get_contents()[0]
    d.update_stream(x, d.xref_stream(x).replace(b"BT", b"BT " + spacing.encode()))
    src = d.tobytes()
    find = lambda data: textlayer.chars(textlayer.neutral_page(pymupdf.open("pdf", data), 0))
    before = find(src)
    (boxes,) = textlayer.search(before, "WiWi")
    out, _ = run(src, Edits([Mark(0, tuple(boxes), BLANK)]))
    after = find(out)
    gone = {round(c.box.x0, 1) for c in before if c.c in "Wi"}
    a = [(c.c, round(c.box.x0, 1)) for c in before if round(c.box.x0, 1) not in gone and c.c.strip()]
    assert a == [(c.c, round(c.box.x0, 1)) for c in after if c.c.strip()]
