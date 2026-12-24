"""The open PDF and everything the user has changed, without any UI."""

from __future__ import annotations

import io
from dataclasses import dataclass, replace
from pathlib import Path

import pikepdf
import pymupdf

from pdfrr.engine import build, redact, reduce, textlayer
from pdfrr.engine.geometry import Box, Matrix, inverse
from pdfrr.engine.redact import Edits, Mark


@dataclass(frozen=True)
class State:
    """One undo step."""
    marks: tuple[Mark, ...] = ()
    crops: tuple[tuple[int, Box], ...] = ()
    qualities: tuple[tuple[tuple[int, int], int], ...] = ()

    def edits(self) -> Edits:
        return Edits(list(self.marks), dict(self.crops))


class Document:
    def __init__(self, path: Path, password: str = "") -> None:
        self.path = path
        raw = path.read_bytes()
        self.file_size = len(raw)
        self.data = build.decrypted(raw, password)
        self.was_encrypted = self.data is not raw
        self.view = pymupdf.open("pdf", self.data)
        self.pdf = pikepdf.open(io.BytesIO(self.data))
        self._reader = pymupdf.open("pdf", self.data)  # its pages get "neutral", see textlayer
        self._chars: dict[int, list[textlayer.Char]] = {}
        self._images: dict[int, list] = {}
        self.preview = reduce.Preview(self.data)
        self.items: dict[tuple[int, int], reduce.ImageItem] = {}
        self.sources: dict[tuple[int, int], reduce.Source] = {}
        self.results: dict[tuple[int, int], reduce.Result] = {}
        self._done: dict[tuple[int, int], int] = {}  # quality each result was made for
        self.estimate: reduce.Estimate | None = None
        self.state = State()
        self.saved_state = State()
        self._undo: list[State] = []
        self._redo: list[State] = []
        self._disk = self._stamp()

    def _stamp(self):
        s = self.path.stat()
        return s.st_mtime_ns, s.st_size

    def changed_on_disk(self) -> bool:
        try:
            return self._stamp() != self._disk
        except OSError:
            return True

    @property
    def page_count(self) -> int:
        return len(self.view)

    @property
    def dirty(self) -> bool:
        return self.state != self.saved_state

    # ---- geometry ----

    def page_box(self, pno: int) -> Box:
        return redact.page_box(self.pdf.pages[pno])

    def to_view(self, pno: int) -> Matrix:
        """User space to the rendered page's points (top-left origin):
        flip about the CropBox, then /Rotate."""
        b = self.page_box(pno)
        m = pymupdf.Matrix(1, 0, 0, -1, -b.x0, b.y1) * self.view[pno].rotation_matrix
        return tuple(m)  # type: ignore[return-value]

    def to_user(self, pno: int) -> Matrix:
        m = inverse(self.to_view(pno))
        assert m is not None
        return m

    # ---- content ----

    def chars(self, pno: int) -> list[textlayer.Char]:
        if pno not in self._chars:
            found = textlayer.chars(textlayer.neutral_page(self._reader, pno))
            box = self.page_box(pno)
            self._chars[pno] = [c for c in found if c.box.meets(box)]
        return self._chars[pno]

    def images(self, pno: int) -> list:
        if pno not in self._images:
            self._images[pno] = [u for u in reduce.page_images(self.pdf, pno) if not u.visible.empty]
        return self._images[pno]

    def search(self, needle: str) -> list[tuple[int, tuple[Box, ...]]]:
        return [(p, tuple(b)) for p in range(self.page_count) for b in textlayer.search(self.chars(p), needle)]

    # ---- changes ----

    def set_state(self, state: State) -> None:
        if state == self.state:
            return
        self._undo.append(self.state)
        self._redo.clear()
        self.state = state

    def add_marks(self, marks: list[Mark]) -> None:
        new = [m for m in marks if m not in self.state.marks]
        self.set_state(replace(self.state, marks=self.state.marks + tuple(new)))

    def replace_mark(self, i: int, mark: Mark) -> None:
        m = self.state.marks
        self.set_state(replace(self.state, marks=m[:i] + (mark,) + m[i + 1:]))

    def remove_marks(self, keep) -> None:
        self.set_state(replace(self.state, marks=tuple(m for i, m in enumerate(self.state.marks) if keep(i, m))))

    def set_crops(self, crops: dict[int, Box | None]) -> None:
        new = dict(self.state.crops) | crops
        self.set_state(replace(self.state, crops=tuple(sorted((p, b) for p, b in new.items() if b is not None))))

    def crop(self, pno: int) -> Box | None:
        return dict(self.state.crops).get(pno)

    def set_qualities(self, qualities: dict[tuple[int, int], int], merge: bool = False) -> None:
        """`merge`: continue the previous step (while the slider moves)."""
        new = dict(self.state.qualities) | qualities
        state = replace(self.state, qualities=tuple(sorted(
            (k, q) for k, q in new.items() if q < reduce.ORIGINAL)))
        if merge and self._undo:
            self.state = state
            self._redo.clear()
        else:
            self.set_state(state)

    def quality(self, key) -> int:
        return dict(self.state.qualities).get(key, reduce.ORIGINAL)

    @property
    def can_undo(self) -> bool:
        return bool(self._undo)

    @property
    def can_redo(self) -> bool:
        return bool(self._redo)

    def undo(self) -> None:
        if self._undo:
            self._redo.append(self.state)
            self.state = self._undo.pop()

    def redo(self) -> None:
        if self._redo:
            self._undo.append(self.state)
            self.state = self._redo.pop()

    # ---- images ----

    def stale(self) -> list[tuple[int, int]]:
        """Images whose result does not match their quality value yet."""
        wanted = dict(self.state.qualities)
        return [k for k in self.items if self._done.get(k, reduce.ORIGINAL) != wanted.get(k, reduce.ORIGINAL)]

    def refresh_image(self, key) -> None:
        q = self.quality(key)
        if q >= reduce.ORIGINAL:
            self.results.pop(key, None)
            self.preview.show(self.items[key], None)
        else:
            if key not in self.sources:
                while len(self.sources) >= 6:  # decoded pixels are large
                    self.sources.pop(next(iter(self.sources)))
                self.sources[key] = reduce.load(self.pdf, self.items[key])
            self.results[key] = reduce.reduce(self.sources[key], q)
            self.preview.show(self.items[key], self.results[key])
        self._done[key] = q

    def estimated_size(self, lossless: bool) -> int | None:
        if not lossless:
            return self.file_size - sum(self.items[k].size - r.size for k, r in self.results.items())
        return self.estimate.size(self.items, self.results) if self.estimate else None

    # ---- output ----

    def job(self, options: build.Options) -> build.Job:
        return build.Job(self.data, self.state.edits(), dict(self.results), options)

    def page_result(self, pno: int) -> bytes:
        """This page alone, with its marks and crop applied."""
        one = pikepdf.new()
        one.pages.append(self.pdf.pages[pno])
        buf = io.BytesIO()
        one.save(buf)
        marks = [replace(m, page=0) for m in self.state.marks if m.page == pno]
        crop = self.crop(pno)
        return redact.apply(buf.getvalue(), Edits(marks, {0: crop} if crop else {}))[0]

