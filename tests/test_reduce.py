import io

import numpy as np
import pikepdf
import pymupdf
import pytest
from PIL import Image, ImageDraw

from conftest import photo, png
from pdfrr.engine import build, reduce
from pdfrr.engine.geometry import Box
from pdfrr.engine.redact import Edits, Mark
from test_redact import render


@pytest.fixture
def pictures():
    d = pymupdf.open()
    p = d.new_page(width=600, height=400)
    p.insert_image((0, 0, 300, 200), stream=png(photo(2400, 1600), "JPEG", quality=95))
    im = photo(1200, 800, seed=5)
    im.putalpha(Image.fromarray(np.tile(np.linspace(0, 255, 1200).astype("uint8"), (800, 1))))
    p.insert_image((300, 0, 600, 200), stream=png(im))
    chart = Image.new("RGB", (1500, 1000), "white")
    dr = ImageDraw.Draw(chart)
    for i in range(12):
        dr.rectangle((100 + i * 110, 900 - i * 60, 180 + i * 110, 900), fill=(20 * i, 90, 200 - 10 * i))
        dr.text((100 + i * 110, 920), f"bar {i}", fill="black")
    p.insert_image((0, 200, 300, 400), stream=png(chart, compress_level=1))
    p.insert_image((300, 200, 600, 400), stream=png(photo(1200, 800).convert("1")))
    d.new_page(width=600, height=400)
    d[1].insert_image((0, 0, 600, 400), stream=png(photo(1200, 800, seed=9)))
    return d.tobytes()


def by_kind(items):
    return {(i.kind, i.pages[0], i.uses[0][1].x0 > 200): i for i in items.values()}


def test_inventory(pictures):
    items = reduce.inventory(pikepdf.open(io.BytesIO(pictures)))
    assert len(items) == 5
    jpeg = next(i for i in items.values() if i.kind == "JPEG")
    assert (jpeg.width, jpeg.pages) == (2400, [0])
    assert jpeg.density == pytest.approx(4800, rel=.01)
    assert sum(i.kind == "1-bit" for i in items.values()) == 1


@pytest.mark.parametrize("quality", [15, 60, 90])
def test_reduced_images_look_alike_and_are_smaller(pictures, quality):
    pdf = pikepdf.open(io.BytesIO(pictures))
    items = reduce.inventory(pdf)
    results = {k: reduce.reduce(reduce.load(pdf, i), quality) for k, i in items.items()}
    preview = reduce.Preview(pictures)
    for k, r in results.items():
        assert r.size <= items[k].size
        preview.show(items[k], r)
    out, report = build.build(build.Job(pictures, results=results))
    assert not report.problems
    assert len(out) < len(pictures) * 0.7
    for pno in (0, 1):
        a, b = render(pictures, pno, dpi=72), render(out, pno, dpi=72)
        assert np.abs(a - b).mean() < 6
        pix = preview.doc[pno].get_pixmap(dpi=72, alpha=False)
        c = np.frombuffer(pix.samples, np.uint8).reshape(a.shape).astype(int)
        assert np.abs(b - c).mean() < 0.5  # the preview is what gets saved
    for i in items.values():
        preview.show(i, None)
    pix = preview.doc[0].get_pixmap(dpi=72, alpha=False)
    assert np.array_equal(np.frombuffer(pix.samples, np.uint8).reshape(400, 600, 3), render(pictures, 0, dpi=72))


def test_original_quality_changes_nothing(pictures):
    pdf = pikepdf.open(io.BytesIO(pictures))
    item = next(iter(reduce.inventory(pdf).values()))
    r = reduce.reduce(reduce.load(pdf, item), reduce.ORIGINAL)
    assert r.image is None and r.size == item.size


def test_lossless_drops_unused_objects(pictures):
    q = pikepdf.open(io.BytesIO(pictures))
    b = io.BytesIO()
    q.save(b)
    junk = pymupdf.open("pdf", b.getvalue())
    x = junk.get_new_xref()
    junk.update_object(x, "<<>>")
    junk.update_stream(x, np.random.default_rng(0).bytes(300_000), new=True)
    data = junk.tobytes()
    out = build.lossless(data)
    assert len(out) < len(data) - 290_000
    assert np.array_equal(render(data), render(out))


def test_hidden_data_and_invisible_text():
    d = pymupdf.open()
    p = d.new_page()
    p.insert_text((50, 100), "visible")
    p.insert_text((50, 150), "invisible", render_mode=3)
    d.set_metadata({"author": "Jane Private"})
    d.embfile_add("notes.txt", b"attached secret")
    d.xref_set_key(d.pdf_catalog(), "OpenAction", "<</S/JavaScript/JS(app.alert)>>")
    out, _ = build.build(build.Job(d.tobytes(), options=build.Options(True, True)))
    r = pymupdf.open("pdf", out)
    plain = r.tobytes(expand=255)
    assert r[0].get_text().split() == ["visible"]
    assert not r.metadata["author"] and r.embfile_count() == 0
    for s in (b"Jane", b"attached secret", b"app.alert"):
        assert s not in plain
    out, _ = build.build(build.Job(d.tobytes(), options=build.Options(True, False)))
    assert "invisible" in pymupdf.open("pdf", out)[0].get_text()


def test_everything_together(pictures, tmp_path):
    pdf = pikepdf.open(io.BytesIO(pictures))
    items = reduce.inventory(pdf)
    results = {k: reduce.reduce(reduce.load(pdf, i), 40) for k, i in items.items()}
    edits = Edits([Mark(0, (Box(100, 250, 200, 350),))], {1: Box(100, 100, 400, 300)})
    job = build.Job(pictures, edits, results, build.Options(True, True))
    out, report = build.build(job)
    assert report.problems == []
    dest = build.copy_name(tmp_path / "a.pdf", job)
    assert dest.name == "a (redacted, cropped).pdf"
    build.write(out, dest)
    assert dest.read_bytes() == out and len(list(tmp_path.iterdir())) == 1


def test_encrypted(pictures):
    q = pikepdf.open(io.BytesIO(pictures))
    b = io.BytesIO()
    q.save(b, encryption=pikepdf.Encryption(owner="o", user="pw"))
    with pytest.raises(pikepdf.PasswordError):
        build.decrypted(b.getvalue())
    assert not pymupdf.open("pdf", build.decrypted(b.getvalue(), "pw")).needs_pass
