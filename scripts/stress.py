"""Redact and crop random areas of real PDFs, and check the result:
nothing may be left inside, nothing may change outside.

    .venv/bin/python scripts/stress.py file.pdf … [--pages N] [--save DIR]

Prints the pages that differ; reads the originals, never writes to them."""

from __future__ import annotations

import argparse
import io
import random
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np
import pikepdf
import pymupdf
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from pdfrr.engine import redact, textlayer  # noqa: E402
from pdfrr.engine.geometry import Box  # noqa: E402

DPI = 72


def render(doc, pno):
    p = doc[pno].get_pixmap(dpi=DPI, alpha=False)
    return np.frombuffer(p.samples, np.uint8).reshape(p.height, p.width, 3).astype(int)


def check(path: Path, pages: int, save: Path | None) -> None:
    rng = random.Random(str(path.name))
    src = pymupdf.open(path)
    if src.needs_pass:
        return print("skipped (password):", path.name)
    for pno in sorted(rng.sample(range(len(src)), min(pages, len(src)))):
        if src[pno].rotation:
            continue
        one = pymupdf.open()
        one.insert_pdf(src, from_page=pno, to_page=pno)
        one.xref_set_key(one.page_xref(0), "Annots", "null")
        data = one.tobytes(garbage=1)
        pdf = pikepdf.open(io.BytesIO(data))
        box = redact.page_box(pdf.pages[0])
        w, h = box.width, box.height
        x, y = box.x0 + w * rng.uniform(.1, .5), box.y0 + h * rng.uniform(.1, .5)
        # Whole pixels from the page's corner, so that both renderings line up.
        x, y = box.x0 + round(x - box.x0), box.y1 - round(box.y1 - y)
        area = Box(x, y, x + round(w * rng.uniform(.1, .4)), y + round(h * rng.uniform(.1, .4)))
        for kind, edits in (("mark", redact.Edits([redact.Mark(0, (area,), redact.Style(None))])),
                            ("crop", redact.Edits(crops={0: area}))):
            t = time.time()
            try:
                out, rep = redact.apply(data, edits)
                redact.verify(out, edits, rep)
            except Exception as e:  # noqa: BLE001
                print(f"ERROR {path.name} p{pno + 1} {kind}: {type(e).__name__} {e}")
                continue
            took = time.time() - t
            # Letters go whole, so paint over every letter an edge touches.
            cs = textlayer.chars(textlayer.neutral_page(pymupdf.open("pdf", data), 0))
            letters = [c.box for c in cs if textlayer.touched(c, edits.regions(0))]
            a, b = render(pymupdf.open("pdf", data), 0), render(pymupdf.open("pdf", out), 0)
            s = DPI / 72
            if kind == "crop":
                X, Y = round((area.x0 - box.x0) * s), round((box.y1 - area.y1) * s)
                a = a[Y:Y + b.shape[0], X:X + b.shape[1]]
                b = b[:a.shape[0], :a.shape[1]]
                a, b = a[2:-2, 2:-2], b[2:-2, 2:-2]
                ox, oy, skip = X + 2, Y + 2, letters
            else:
                ox, oy, skip = 0, 0, [*letters, area]
            ok = np.ones(a.shape[:2], bool)
            for r in skip:
                g = r.grown(3 / s + r.height * .3 if r is not area else 3)
                ok[max(0, int((box.y1 - g.y1) * s) - oy):max(0, int((box.y1 - g.y0) * s) + 1 - oy),
                   max(0, int((g.x0 - box.x0) * s) - ox):max(0, int((g.x1 - box.x0) * s) + 1 - ox)] = False
            diff = (np.abs(a - b).max(-1) > 90) & ok
            bad = diff.mean()
            flag = "DIFF " if bad > 0.003 else ""
            if flag or rep.problems or took > 5:
                print(f"{flag}{path.name[:50]} p{pno + 1} {kind} {bad:.4f} {took:.1f}s {rep.problems}")
                if save and flag:
                    Image.fromarray(np.hstack([a, b, np.repeat(diff[..., None] * 255, 3, 2)]).astype("uint8")).save(
                        save / f"{path.stem[:30]}-{pno + 1}-{kind}.png")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+", type=Path)
    ap.add_argument("--pages", type=int, default=6)
    ap.add_argument("--save", type=Path)
    a = ap.parse_args()
    with ProcessPoolExecutor(6) as pool:
        jobs = {pool.submit(check, f, a.pages, a.save): f for f in a.files}
        for job in as_completed(jobs):
            if job.exception():
                print("ERROR", jobs[job].name, job.exception())
