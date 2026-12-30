# PDF Redact and Reduce

## Goal
A macOS app that (1) redacts and crops PDFs so that the content is really gone, and (2) shrinks PDFs by re-encoding chosen images with a side-by-side preview. The main use of redaction is confidential data, so leaks matter more than looks. It may later be merged with `../pdf-compositor` and `../pdf-background-remover`: keep `pdfrr/engine/` free of Qt.

## Stack
Python 3.14 with uv, PySide6, pikepdf (content streams), PyMuPDF (rendering, text positions, image decoding), pyclipper (cutting shapes), skia-pathops (stroke outlines only), Pillow (encoding). Design and reasons: `docs-dev/design.md`.

## Map
- `pdfrr/engine/cut.py`: walks and rewrites content streams. Also lists images when given no regions.
- `redact.py`: marks, crops, annotations, `verify`. `textlayer.py`: finding text. `fonts.py`: glyph widths.
- `images.py`: decode/encode. `reduce.py`: inventory, quality, preview, size estimate. `build.py`: the whole save pipeline.
- `pdfrr/document.py`: open file, undo state. `pdfrr/worker.py`: second process for slow work. `pdfrr/ui/`: Qt.

## Commands
- Run: `.venv/bin/python main.py [file.pdf]`
- Tests: `.venv/bin/python -m pytest -q` (offscreen)
- After any change to `cut.py`, `fonts.py` or `images.py`: `.venv/bin/python scripts/stress.py <real PDFs>`. It redacts random areas and compares pixels. `DIFF` lines on scans' crops are half-pixel shifts; look at the rest with `--save DIR`.
- Build: `QUIET=1 "./Ω build PDF Redact and Reduce.command"`, then `.venv/bin/python scripts/built_app_test.py` (offscreen).
- Manual checks (done by the user): `docs-dev/to-test.md`. Add steps there for new UI.
- Never take the user's focus when testing: don't start the app with `open` or `main.py` on screen.

## Things that bit
- **MuPDF's `apply_redactions` moves text:** it drops the first removed glyph's advance, so the rest of the line shifts left (PyMuPDF 2.0 and 2.3). It also takes the neighbouring line, because it tests full line boxes. So `cut.py` removes letters itself, and MuPDF is only the fallback for fonts whose widths can't be read.
- **Skia path operations fail on long polylines** (whole lines vanished). Use pyclipper for boolean operations.
- **`sc` after `k` stays in CMYK:** the colour space comes from the last device operator, not only from `cs`.
- **Originals stay reachable:** after cutting an image or picture pattern, unused resource names must be pruned (`_prune`), and a pattern's `scn` is written only when it is really used (`State.pending`).
- **Pillow's Group 4 data** needs `BlackIs1 true`.
- **Swapped images in a preview:** MuPDF hands out the same page object while one is alive; release the old page first.
- **Worker process:** survives if the app is killed, unless it watches its parent (`_end_with_parent`). Results sent to it must be plain Python, not pikepdf objects.

## Conventions
- Design documents go in `docs-dev/`. Commit locally after each work package; don't push unless asked.

## Wrap-up
- /wrap auto: push
