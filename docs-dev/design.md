# Design

## Decisions (agreed 2026-12-24)
- One stand-alone app, two modes, one save. Python + PySide6 like the sibling apps.
- Marks behave like a marker pen: the current settings apply to new marks; a selected mark can be changed on its own.
- Crop applies to the current page, or to pages selected in the strip.
- Shapes that cross an edge are cut exactly there. Partly removed images lose the pixels themselves, and are cropped to what is left.
- One quality slider per image (or selection). Side-by-side preview with sizes.
- Save a copy or overwrite: radio buttons.

## Saving (`build.py`)
1. Put the re-encoded images in.
2. Redact and crop: `Cutter` per page, then MuPDF for text it could not read, then annotations, page boxes and the marks' boxes. Accessibility text of edited pages and matching bookmark titles are cleaned as well.
3. Remove hidden data and invisible text, if chosen.
4. Lossless clean-up. Unreachable objects are dropped in any case after an edit.
5. `verify` reads the finished file: letters, drawings, image pixels and annotations in the removed areas. Problems are shown before anything is written.
6. Write to a temporary file beside the target, then swap.

## Regions
A mark is a list of boxes in PDF user space. A crop is the four boxes around the frame, reaching far beyond the page, so content hidden outside the page goes too.

## Cutting (`cut.py`)
- **Letters:** each string is split into codes; those whose box (descender to cap height) meets a region are replaced by a gap of the same width.
- **Fills and clips:** flattened (0.01 pt) and subtracted with pyclipper. Untouched paths stay byte for byte.
- **Strokes:** turned into their outline, cut, and painted as a fill in the stroke colour and opacity.
- **Images:** pixels touching a region are erased, soft masks alike, and the image is cropped to the rest. JPEG stays JPEG at the original's quality; 1-bit stays 1-bit.
- **Forms, soft masks, single-tile patterns:** copied and cut inside. Repeated tiles are textures and stay.
- **Shadings:** clipped, not cut (the data is a colour gradient).

## Quality slider (`reduce.py`)
`q` from 5 to 99 gives JPEG quality `22 + 0.7 q` and at most `600 + 3800 (q/100)^1.5` pixels along a full page's long side, judged where the image is shown largest. Points are no guide: Keynote slides are 1920 pt wide. For images that were lossless, a 256-colour version is used if it is about as small and close enough.

The size shown before saving is an estimate (within about 5 % on the two sample decks): the rest of the file after clean-up, plus the images' new sizes. Removed content is not counted.
