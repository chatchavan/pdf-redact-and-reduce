"""The page in Redact & Crop: marks, the crop frame, and the tools that make them."""

from __future__ import annotations

from enum import Enum

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QGuiApplication, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QMenu

from pdfrr.document import Document
from pdfrr.engine.geometry import Box, apply
from pdfrr.engine.redact import Mark, Style, ink_on, label_size
from pdfrr.engine.textlayer import Char, line_boxes, text_in
from pdfrr.ui.page_view import ACCENT, CLICK_SLOP, PageView

RED = QColor(215, 35, 35)
HANDLE = 5  # px, half size
MIN_SIDE = 2.0  # pt


class Tool(Enum):
    TEXT = "text"
    AREA = "area"
    IMAGE = "image"
    CROP = "crop"
    SELECT = "select"


class MarkView(PageView):
    marks_added = Signal(list)
    mark_changed = Signal(int, object)  # index, new Mark
    mark_selected = Signal(int)  # -1: none
    crop_changed = Signal(object)  # Box or None

    def __init__(self) -> None:
        super().__init__()
        self.setMouseTracking(True)
        self.doc: Document | None = None
        self.pno = 0
        self.tool = Tool.TEXT
        self.style_now = Style()
        self.selected = -1
        self.hits: list[tuple[int, tuple[Box, ...]]] = []
        self.interactive = True  # False while the result is shown
        self._m = self._inv = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
        self._start: QPointF | None = None
        self._start_px = QPointF()
        self._drag: QRectF | None = None  # new area or crop
        self._text: list[Char] = []  # text being selected
        self._grab: tuple[str, QRectF] | None = None  # handle name and the rectangle at the start
        self._pan: QPointF | None = None
        self._hover: QRectF | None = None

    # ---- content ----

    def show_document(self, doc: Document | None, pno: int) -> None:
        self.doc, self.pno = doc, pno
        self._cancel()
        if doc is not None:
            self._m, self._inv = doc.to_view(pno), doc.to_user(pno)

    def set_tool(self, tool: Tool) -> None:
        self.tool = tool
        self._cancel()
        self.viewport().setCursor({
            Tool.TEXT: Qt.CursorShape.IBeamCursor, Tool.AREA: Qt.CursorShape.CrossCursor,
            Tool.CROP: Qt.CursorShape.CrossCursor, Tool.IMAGE: Qt.CursorShape.PointingHandCursor,
        }.get(tool, Qt.CursorShape.ArrowCursor))
        self.viewport().update()

    def _cancel(self) -> None:
        self._start = self._drag = self._grab = self._pan = self._hover = None
        self._text = []
        self.viewport().update()

    # ---- coordinates ----

    def _rect(self, b: Box) -> QRectF:
        v = b.transformed(self._m)
        return QRectF(v.x0, v.y0, v.width, v.height)

    def _box(self, r: QRectF) -> Box:
        r = r.normalized()
        return Box(r.left(), r.top(), r.right(), r.bottom()).transformed(self._inv)

    def _user(self, p: QPointF) -> tuple[float, float]:
        return apply(self._inv, (p.x(), p.y()))

    # ---- drawing ----

    def drawForeground(self, painter: QPainter, exposed: QRectF) -> None:  # noqa: N802 - Qt override
        if self.doc is None or not self.interactive:
            return
        painter.save()
        for pno, boxes in self.hits:
            if pno == self.pno:
                for b in boxes:
                    painter.fillRect(self._rect(b), QColor(255, 210, 0, 110))
        for i, m in enumerate(self.doc.state.marks):
            if m.page == self.pno:
                self._draw_mark(painter, m, i == self.selected)
        if self._text:
            for b in line_boxes(self._text):
                painter.fillRect(self._rect(b), QColor(0, 110, 230, 90))
        if self._hover is not None:
            painter.setPen(self._pen(ACCENT, 2, Qt.PenStyle.DashLine))
            painter.drawRect(self._hover)
        crop = self.doc.crop(self.pno)
        frame = self._drag if self.tool is Tool.CROP and self._drag is not None else (self._rect(crop) if crop else None)
        if frame is not None:
            shade = QPainterPath()
            shade.addRect(self.sceneRect())
            shade.addRect(frame.normalized())
            painter.fillPath(shade, QColor(0, 0, 0, 120))
            painter.setPen(self._pen(ACCENT, 2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(frame)
            if self.tool is Tool.CROP:
                self._draw_handles(painter, frame, ACCENT)
        if self.tool is not Tool.CROP and self._drag is not None:
            painter.setPen(self._pen(RED, 1.5))
            painter.setBrush(self._brush(self.style_now))
            painter.drawRect(self._drag)
        painter.restore()

    @staticmethod
    def _pen(colour: QColor, width: float, style=Qt.PenStyle.SolidLine) -> QPen:
        pen = QPen(colour, width, style)
        pen.setCosmetic(True)
        return pen

    @staticmethod
    def _brush(style: Style) -> QBrush:
        """See-through, so that you can check what a mark covers."""
        if style.fill is None:
            return QBrush(QColor(215, 35, 35, 120), Qt.BrushStyle.BDiagPattern)
        c = QColor.fromRgbF(*style.fill)
        c.setAlpha(125)
        return QBrush(c)

    def _draw_mark(self, painter: QPainter, m: Mark, selected: bool) -> None:
        painter.setBrush(self._brush(m.style))
        painter.setPen(self._pen(ACCENT if selected else RED, 2.5 if selected else 1.2))
        for b in m.boxes:
            painter.drawRect(self._rect(b))
        if m.style.label:
            r = self._rect(max(m.boxes, key=lambda b: b.width * b.height))
            font = QFont("Helvetica")
            font.setBold(True)
            font.setPixelSize(100)  # scaled below: a font size in points would be rounded
            size = label_size(m.style.label, r.width(), r.height())
            painter.save()
            painter.translate(r.center())
            painter.scale(size / 100, size / 100)
            painter.setFont(font)
            painter.setPen(QColor.fromRgbF(*ink_on(m.style.fill)))
            painter.drawText(QRectF(-5000, -100, 10000, 200), Qt.AlignmentFlag.AlignCenter, m.style.label)
            painter.restore()
        if selected and self._resizable(m):
            self._draw_handles(painter, self._rect(m.boxes[0]), ACCENT)

    def _draw_handles(self, painter: QPainter, r: QRectF, colour: QColor) -> None:
        painter.setPen(self._pen(colour, 1.5))
        painter.setBrush(QColor("white"))
        h = HANDLE / self.zoom
        for p in self._handles(r).values():
            painter.drawRect(QRectF(p.x() - h, p.y() - h, 2 * h, 2 * h))

    @staticmethod
    def _handles(r: QRectF) -> dict[str, QPointF]:
        c = r.center()
        return {"tl": r.topLeft(), "t": QPointF(c.x(), r.top()), "tr": r.topRight(), "r": QPointF(r.right(), c.y()),
                "br": r.bottomRight(), "b": QPointF(c.x(), r.bottom()), "bl": r.bottomLeft(),
                "l": QPointF(r.left(), c.y())}

    @staticmethod
    def _resizable(m: Mark) -> bool:
        return m.kind in ("area", "image") and len(m.boxes) == 1

    def _handle_at(self, r: QRectF, p: QPointF) -> str | None:
        reach = (HANDLE + 4) / self.zoom
        for name, h in self._handles(r).items():
            if abs(h.x() - p.x()) <= reach and abs(h.y() - p.y()) <= reach:
                return name
        return "move" if r.contains(p) else None

    # ---- mouse ----

    def _mark_at(self, p: QPointF) -> int:
        assert self.doc is not None
        for i in reversed(range(len(self.doc.state.marks))):
            m = self.doc.state.marks[i]
            if m.page == self.pno and any(self._rect(b).contains(p) for b in m.boxes):
                return i
        return -1

    def _image_at(self, p: QPointF) -> QRectF | None:
        assert self.doc is not None
        page = self.sceneRect()
        rects = [self._rect(u.visible).intersected(page) for u in self.doc.images(self.pno)]
        hits = [r for r in rects if r.contains(p)]
        return min(hits, key=lambda r: r.width() * r.height(), default=None)

    def _char_near(self, p: QPointF, strict: bool) -> int:
        """The letter under the pointer, or the nearest one."""
        assert self.doc is not None
        x, y = self._user(p)
        best, at = 1e18, -1
        for i, c in enumerate(self.doc.chars(self.pno)):
            b = c.box
            dx, dy = max(b.x0 - x, 0, x - b.x1), max(b.y0 - y, 0, y - b.y1)
            d = dx + 4 * dy if c.upright else 4 * dx + dy  # prefer the same line
            if d < best:
                best, at = d, i
        return at if at >= 0 and (not strict or best < 3) else -1

    def _word(self, i: int) -> list[Char]:
        assert self.doc is not None
        cs = self.doc.chars(self.pno)

        def part(k: int) -> bool:
            return 0 <= k < len(cs) and cs[k].line == cs[i].line and (cs[k].c.isalnum() or cs[k].c in "_'’-@.")

        if not part(i):
            return [cs[i]] if not cs[i].c.isspace() else []
        a = b = i
        while part(a - 1):
            a -= 1
        while part(b + 1):
            b += 1
        while b > a and cs[b].c in ".'’-":  # punctuation after the word
            b -= 1
        return cs[a: b + 1]

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt override
        if self.doc is None or not self.interactive:
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return
        self._start_px = event.position()
        p = self._start = self.mapToScene(event.position().toPoint())
        self._hover = None
        if self.tool is Tool.CROP:
            crop = self.doc.crop(self.pno)
            handle = self._handle_at(self._rect(crop), p) if crop else None
            if crop and handle:
                self._grab = (handle, self._rect(crop))
                self._drag = self._rect(crop)
        elif self.tool is Tool.SELECT:
            if self.selected >= 0:
                m = self.doc.state.marks[self.selected]
                if m.page == self.pno and self._resizable(m):
                    handle = self._handle_at(self._rect(m.boxes[0]), p)
                    if handle and (handle != "move" or self._mark_at(p) == self.selected):
                        self._grab = (handle, self._rect(m.boxes[0]))
                        return
            i = self._mark_at(p)
            self.select(i)
            if i < 0:
                self._pan = event.position()
            elif self._resizable(self.doc.state.marks[i]):
                self._grab = ("move", self._rect(self.doc.state.marks[i].boxes[0]))

    def _moved(self, p: QPointF) -> QRectF:
        """The grabbed rectangle for the pointer at `p`, kept on the page."""
        assert self._grab is not None and self._start is not None
        name, r = self._grab
        d = p - self._start
        page = self.sceneRect()
        if name == "move":
            d.setX(max(page.left() - r.left(), min(d.x(), page.right() - r.right())))
            d.setY(max(page.top() - r.top(), min(d.y(), page.bottom() - r.bottom())))
            return r.translated(d)
        out = QRectF(r)
        if "l" in name:
            out.setLeft(min(r.left() + d.x(), r.right() - MIN_SIDE))
        if "r" in name:
            out.setRight(max(r.right() + d.x(), r.left() + MIN_SIDE))
        if "t" in name:
            out.setTop(min(r.top() + d.y(), r.bottom() - MIN_SIDE))
        if "b" in name:
            out.setBottom(max(r.bottom() + d.y(), r.top() + MIN_SIDE))
        return out.intersected(page)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt override
        if self.doc is None or not self.interactive:
            return
        p = self.mapToScene(event.position().toPoint())
        if self._start is None:
            if self.tool is Tool.IMAGE:
                self._hover = self._image_at(p)
                self.viewport().update()
            return
        if self._pan is not None:
            d = event.position() - self._pan
            self._pan = event.position()
            self.horizontalScrollBar().setValue(round(self.horizontalScrollBar().value() - d.x()))
            self.verticalScrollBar().setValue(round(self.verticalScrollBar().value() - d.y()))
            return
        if (event.position() - self._start_px).manhattanLength() <= CLICK_SLOP and self._drag is None:
            return
        if self._grab is not None:
            self._drag = self._moved(p)
        elif self.tool in (Tool.AREA, Tool.CROP):
            self._drag = QRectF(self._start, p).normalized().intersected(self.sceneRect())
        elif self.tool is Tool.TEXT:
            a, b = self._char_near(self._start, False), self._char_near(p, False)
            self._text = self.doc.chars(self.pno)[min(a, b): max(a, b) + 1] if a >= 0 else []
        self.viewport().update()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt override
        if self.doc is None or self._start is None or event.button() != Qt.MouseButton.LeftButton:
            return
        p = self.mapToScene(event.position().toPoint())
        clicked = (event.position() - self._start_px).manhattanLength() <= CLICK_SLOP
        drag, grab, text, panned = self._drag, self._grab, self._text, self._pan is not None
        self._cancel()
        if panned:
            return
        big = drag is not None and drag.width() >= MIN_SIDE and drag.height() >= MIN_SIDE
        if self.tool is Tool.CROP:
            if big and not clicked:
                self.crop_changed.emit(self._box(drag))
        elif self.tool is Tool.SELECT:
            if grab is not None and big and not clicked:
                m = self.doc.state.marks[self.selected]
                self.mark_changed.emit(self.selected, Mark(m.page, (self._box(drag),), m.style, "area"))
        elif self.tool is Tool.AREA:
            if big and not clicked:
                self._add([self._box(drag)], "area")
            elif clicked:
                self.select(self._mark_at(p))
        elif self.tool is Tool.IMAGE:
            r = self._image_at(p)
            if clicked and r is not None:
                self._add([self._box(r)], "image")
        elif self.tool is Tool.TEXT:
            if clicked:
                if self._mark_at(p) >= 0:
                    self.select(self._mark_at(p))
                    return
                i = self._char_near(p, True)
                text = self._word(i) if i >= 0 else []
            if any(not c.c.isspace() for c in text):
                self._add(line_boxes(text), "text")

    def contextMenuEvent(self, event) -> None:  # noqa: N802 - Qt override
        if self.doc is None or not self.interactive or self._start is not None:
            return
        i = self._mark_at(self.mapToScene(event.pos()))
        if i >= 0:
            self._mark_menu(self.doc.state.marks[i]).popup(event.globalPos())

    def _mark_menu(self, m: Mark) -> QMenu:
        assert self.doc is not None
        text = text_in(self.doc.chars(m.page), list(m.boxes)).strip()
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        copy = menu.addAction("Copy Text")
        copy.setEnabled(bool(text))
        copy.triggered.connect(lambda: QGuiApplication.clipboard().setText(text))
        return menu

    def _add(self, boxes: list[Box], kind: str) -> None:
        self.marks_added.emit([Mark(self.pno, tuple(boxes), self.style_now, kind)])

    def select(self, i: int) -> None:
        if i != self.selected:
            self.selected = i
            self.mark_selected.emit(i)
            self.viewport().update()
