"""A zoomable page. Scene coordinates are the page's points, top-left origin."""

from __future__ import annotations

import pymupdf
from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QGraphicsPixmapItem, QGraphicsRectItem, QGraphicsScene, QGraphicsView

ZOOM_STEP = 1.25
MAX_PIXELS = 6000  # along the long side, when zoomed in
CLICK_SLOP = 4
ACCENT = QColor(0, 110, 230)


def to_qpixmap(pix: pymupdf.Pixmap) -> QPixmap:
    return QPixmap.fromImage(QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888).copy())


class PageView(QGraphicsView):
    zoom_changed = Signal(float)

    def __init__(self) -> None:
        super().__init__()
        self.setScene(QGraphicsScene(self))
        self.setRenderHints(QPainter.RenderHint.SmoothPixmapTransform | QPainter.RenderHint.Antialiasing)
        self.setBackgroundBrush(QColor(128, 128, 128, 60))
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self._picture = QGraphicsPixmapItem()
        self._picture.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        self.scene().addItem(self._picture)
        self._zoom = 1.0
        self._page: pymupdf.Page | None = None
        self._rendered = 0.0
        self._sharpen = QTimer(self, singleShot=True, interval=180)
        self._sharpen.timeout.connect(self._render_if_needed)

    # ---- content ----

    def set_page(self, page: pymupdf.Page) -> None:
        self._page = page
        self.scene().setSceneRect(QRectF(0, 0, page.rect.width, page.rect.height))
        self.render_page()

    def release_page(self) -> None:
        self._page = None

    def _wanted_scale(self) -> float:
        assert self._page is not None
        long_side = max(self._page.rect.width, self._page.rect.height, 1)
        return min(max(self._zoom * self.devicePixelRatioF(), 1.0), MAX_PIXELS / long_side)

    def render_page(self) -> None:
        if self._page is None:
            return
        s = self._wanted_scale()
        pix = self._page.get_pixmap(matrix=pymupdf.Matrix(s, s), alpha=False, colorspace=pymupdf.csRGB)
        self._picture.setPixmap(to_qpixmap(pix))
        self._picture.setScale(self._page.rect.width / max(1, pix.width))
        self._rendered = s

    def _render_if_needed(self) -> None:
        if self._page is not None and not 0.8 <= self._rendered / self._wanted_scale() <= 1.6:
            self.render_page()

    # ---- zoom ----

    @property
    def zoom(self) -> float:
        return self._zoom

    def zoom_to_fit(self) -> None:
        r, v = self.sceneRect(), self.viewport().size()
        if r.width() and r.height():
            self.set_zoom(min((v.width() - 8) / r.width(), (v.height() - 8) / r.height()))

    def set_zoom(self, zoom: float) -> None:
        zoom = max(0.05, min(zoom, 16.0))
        if abs(zoom - self._zoom) < 1e-6 and abs(self.transform().m11() - zoom) < 1e-6:
            return
        self._zoom = zoom
        self.resetTransform()
        self.scale(zoom, zoom)
        self._sharpen.start()
        self.zoom_changed.emit(zoom)

    def _zoom_at(self, factor: float, pos: QPointF) -> None:
        before = self.mapToScene(pos.toPoint())
        self.set_zoom(self._zoom * factor)
        moved = self.mapFromScene(before) - pos.toPoint()
        self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() + moved.x())
        self.verticalScrollBar().setValue(self.verticalScrollBar().value() + moved.y())

    def viewportEvent(self, event) -> bool:  # noqa: N802 - Qt override
        if (event.type() == QEvent.Type.NativeGesture
                and event.gestureType() == Qt.NativeGestureType.ZoomNativeGesture):
            self._zoom_at(1 + event.value(), event.position())
            return True
        return super().viewportEvent(event)

    def wheelEvent(self, event) -> None:  # noqa: N802 - Qt override
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:  # ⌘ on macOS
            self._zoom_at(1.0015 ** event.angleDelta().y(), event.position())
        else:
            super().wheelEvent(event)


class ImageOutline(QGraphicsRectItem):
    def __init__(self, key, rect: QRectF, tip: str) -> None:
        super().__init__(rect)
        self.key = key
        self.selected = self.reduced = False
        self.hover = False
        self.setToolTip(tip)
        self.setAcceptHoverEvents(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.restyle()

    def restyle(self) -> None:
        if self.selected:
            pen = QPen(ACCENT, 3)
        elif self.hover:
            pen = QPen(ACCENT, 2, Qt.PenStyle.DashLine)
        elif self.reduced:
            pen = QPen(QColor(30, 150, 60), 1.5, Qt.PenStyle.DashLine)
        else:
            pen = QPen(QColor(110, 110, 110, 150), 1, Qt.PenStyle.DotLine)
        pen.setCosmetic(True)
        self.setPen(pen)

    def hoverEnterEvent(self, event) -> None:  # noqa: N802 - Qt override
        self.hover = True
        self.restyle()

    def hoverLeaveEvent(self, event) -> None:  # noqa: N802 - Qt override
        self.hover = False
        self.restyle()


class ImageView(PageView):
    """Before/After: images are outlined and can be clicked."""

    image_clicked = Signal(object, bool)  # key (None: beside every image), add to selection

    def __init__(self) -> None:
        super().__init__()
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.outlines: list[ImageOutline] = []
        self._press: QPointF | None = None

    def set_outlines(self, entries) -> None:
        for o in self.outlines:
            self.scene().removeItem(o)
        self.outlines = [ImageOutline(*e) for e in entries]
        # Small images on top, so that a full-page background does not cover them.
        for z, o in enumerate(sorted(self.outlines, key=lambda o: -o.rect().width() * o.rect().height())):
            o.setZValue(z + 1)
            self.scene().addItem(o)

    def restyle(self, selected: set, reduced: set) -> None:
        for o in self.outlines:
            o.selected, o.reduced = o.key in selected, o.key in reduced
            o.restyle()

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._press = event.position()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().mouseReleaseEvent(event)
        if self._press is None or event.button() != Qt.MouseButton.LeftButton:
            return
        if (event.position() - self._press).manhattanLength() <= CLICK_SLOP:
            at = self.mapToScene(event.position().toPoint())
            hits = sorted((o for o in self.outlines if o.rect().contains(at)), key=lambda o: -o.zValue())
            add = bool(event.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier))
            self.image_clicked.emit(hits[0].key if hits else None, add)
        self._press = None
