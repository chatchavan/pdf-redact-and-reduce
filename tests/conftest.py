import io
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pymupdf
import pytest
from PIL import Image


def photo(w=240, h=160, seed=1, mode="RGB"):
    """A smooth but detailed picture (noise would defeat JPEG)."""
    y, x = np.mgrid[0:h, 0:w]
    rng = np.random.default_rng(seed)
    f = rng.uniform(0.02, 0.09, 6)
    a = np.stack([127 + 100 * np.sin(x * f[i] + y * f[i + 3] + i) for i in range(3)], -1).astype("uint8")
    im = Image.fromarray(a)
    return im.convert(mode) if mode != "RGB" else im


def png(im, fmt="PNG", **kw):
    b = io.BytesIO()
    im.save(b, fmt, **kw)
    return b.getvalue()


@pytest.fixture
def rich_pdf():
    """Text, lines, curves, a dashed stroke, JPEG, transparent PNG, nested form."""
    d = pymupdf.open()
    p = d.new_page(width=400, height=500)
    p.draw_rect((30, 30, 370, 120), color=(0, 0, 1), fill=(.8, .9, 1), width=3)
    p.draw_circle((200, 200), 60, color=(1, 0, 0), fill=(1, .9, .3), width=5)
    p.draw_line((10, 280), (390, 300), color=(0, .5, 0), width=4, dashes="[12 6] 0")
    p.insert_text((40, 60), "SECRET left and PUBLIC right", fontsize=16)
    p.insert_text((40, 80), "Second line of words here", fontsize=16)
    p.insert_image((40, 320, 200, 430), stream=png(photo(), "JPEG", quality=92), keep_proportion=False)
    im = photo(seed=3)
    im.putalpha(Image.fromarray(np.tile(np.linspace(0, 255, 240).astype("uint8"), (160, 1))))
    p.insert_image((220, 320, 380, 430), stream=png(im), keep_proportion=False)
    inner = pymupdf.open()
    q = inner.new_page(width=100, height=40)
    q.draw_rect((5, 5, 95, 35), fill=(.5, 0, .5))
    q.insert_text((20, 25), "nested", color=(1, 1, 1))
    p.show_pdf_page(pymupdf.Rect(150, 440, 350, 490), inner, 0)
    p.add_highlight_annot((40, 45, 120, 65))
    d.new_page(width=400, height=500).insert_text((40, 60), "Other page with SECRET left inside")
    return d.tobytes(garbage=3)
