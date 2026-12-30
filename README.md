# PDF Redact and Reduce

A macOS app with two modes for one PDF at a time:
- **Redact & Crop** deletes marked content, or everything outside a crop frame, from the file. It does not just cover it.
- **Reduce Size** lowers the quality of the images you choose, with the original and the result side by side.

## Use
Drop a PDF on the window, or press ⌘O.

### Redact & Crop
| Tool | Key | Does |
|---|---|---|
| Text | T | click a word, or drag over text |
| Area | R | drag a rectangle over anything |
| Image | I | click an image |
| Crop | C | drag the part of the page to keep |
| Select | V | click a mark to change, move, resize or delete it (⌫) |

- **Marker:** what a mark leaves behind (black, white or coloured box, or nothing) and an optional label. New marks use the current settings, which are remembered. With a mark selected, the settings change that mark only.
- **Copy the text under a mark:** right-click the mark → **Copy Text**. Greyed out when there is no text under it, e.g. on an image.
- **Find text** (⌘F): type, press Return, then **Mark all**.
- **Crop** applies to the current page. To use the same frame on more pages, select them in the strip on the left (⌘- or ⇧-click) and press **Apply to … selected pages**.
- **Show the result on this page** runs the real removal on the page.

### Reduce Size
Click an image on the page or in the list (⌘-click for several, or **Select large**) and move the slider. It sets JPEG quality and resolution together. Diagrams with few colours are stored losslessly packed with 256 colours when that is smaller. If a setting brings no gain, the original image stays.

### Save
- **Remove hidden data:** metadata, attachments, scripts. **Remove invisible text:** e.g. the recognised text behind a scan, which can then no longer be searched. Both switch on with the first mark or crop.
- **Clean up without loss:** drops unused objects and merges duplicates.
- **Save a copy** writes `<name> (redacted).pdf`, `(cropped)` or `(reduced)` beside the original. **Overwrite the original** asks first.

After redacting or cropping, the finished file is read again and searched for leftovers in the removed areas. If any are found, the app says so before writing. It also tells you when redacted text still appears elsewhere in the document.

## Limits
- The gap keeps its width, so the length of a redacted word can be guessed. The embedded font may also show which letters the document used. Mark generously, or use a label.
- Letters are removed whole when a mark touches them. A line that crosses a mark's edge is cut exactly there and becomes a filled shape.
- An annotation or form field that a mark touches is removed entirely. Links are trimmed by a crop.
- Text in images cannot be searched or selected; use Area.
- Encrypted PDFs are saved without encryption. Editing breaks digital signatures.

## Build and run
Needs [uv](https://docs.astral.sh/uv/).

```bash
uv sync
.venv/bin/python main.py [file.pdf]
.venv/bin/python -m pytest -q
```

Double-click `Ω build PDF Redact and Reduce.command` to build `dist/PDF Redact and Reduce.app` (about 240 MB), then drag it to `/Applications`.

## License

Copyright (C) 2026 Chat Wacharamanotham. Licensed under the [GNU AGPL-3.0](LICENSE), or (at your option) any later version. The app uses [PyMuPDF](https://github.com/pymupdf/PyMuPDF), which is also AGPL-3.0.
