"""The main window: page strip, the two modes, and saving."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pikepdf
import pymupdf
from PySide6.QtCore import QRectF, QSettings, QSize, Qt, QTimer
from PySide6.QtGui import QAction, QGuiApplication, QIcon, QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from pdfrr import worker
from pdfrr.document import Document
from pdfrr.engine import build, reduce
from pdfrr.engine.redact import Mark
from pdfrr.ui.mark_view import MarkView, Tool
from pdfrr.ui.page_view import ZOOM_STEP, ImageView, to_qpixmap
from pdfrr.ui.panels import TOOLS, RedactPanel, ReducePanel, SavePanel, megabytes
from pdfrr.ui.sf_symbols import themed_sf_symbol_icon

APP_NAME = "PDF Redact and Reduce"
THUMB = 110
REDACT, REDUCE = 0, 1


class MainWindow(QMainWindow):
    def __init__(self, settings: QSettings | None = None) -> None:
        super().__init__()
        self.settings = settings or QSettings("ch.chatchavan", "pdf-redact-and-reduce")
        self.setWindowTitle(APP_NAME)
        self.resize(1440, 920)
        self.setAcceptDrops(True)
        self.doc: Document | None = None
        self.pno = 0
        self.saving = False
        self.worker = worker.Worker(self)
        self._hits: list = []
        self._result_page: pymupdf.Document | None = None
        self._unfitted: set[int] = {REDACT, REDUCE}

        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(8, 8, 8, 8)
        root.addLayout(self._build_toolbar())
        body = QHBoxLayout()
        body.addWidget(self._build_strip())
        body.addWidget(self._build_center(), 1)
        body.addWidget(self._build_side())
        root.addLayout(body, 1)
        self.setCentralWidget(central)
        self.progress = QProgressBar()
        self.progress.setMaximumWidth(180)
        self.progress.hide()
        self.statusBar().addPermanentWidget(self.progress)

        # Slow work in small steps while the user is idle.
        self._thumb_timer = QTimer(self, interval=0)
        self._thumb_timer.timeout.connect(self._next_thumbnail)
        self._scan_timer = QTimer(self, interval=0)
        self._scan_timer.timeout.connect(self._next_scan)
        self._image_timer = QTimer(self, interval=0)
        self._image_timer.timeout.connect(self._next_image)
        self._slider_rest = QTimer(self, singleShot=True, interval=90)
        self._slider_rest.timeout.connect(self._image_timer.start)

        self._build_actions()
        self._set_loaded(False)

    # ---- layout ------------------------------------------------------------

    def _button(self, symbol: str, text: str, tip: str, slot) -> QPushButton:
        icon = themed_sf_symbol_icon(symbol, 32)
        b = QPushButton() if icon else QPushButton(text)
        if icon:
            b.setIcon(icon)
        b.setToolTip(tip)
        b.setAccessibleName(tip)
        b.clicked.connect(slot)
        return b

    def _build_toolbar(self) -> QHBoxLayout:
        bar = QHBoxLayout()
        self.open_btn = QPushButton("Open…")
        self.open_btn.clicked.connect(self._open_dialog)
        self.file_label = QLabel()
        self.file_label.setStyleSheet("font-weight: 600;")
        bar.addWidget(self.open_btn)
        bar.addWidget(self.file_label, 1)
        self.modes = QButtonGroup(self)
        for n, name in enumerate(("Redact && Crop", "Reduce Size")):
            b = QPushButton(name)
            b.setCheckable(True)
            b.setChecked(n == 0)
            self.modes.addButton(b, n)
            bar.addWidget(b)
        self.modes.idToggled.connect(lambda n, on: self._set_mode(n) if on else None)
        bar.addStretch(1)
        self.undo_btn = self._button("arrow.uturn.backward", "Undo", "Undo", lambda: self._undo(False))
        self.redo_btn = self._button("arrow.uturn.forward", "Redo", "Redo", lambda: self._undo(True))
        self.prev_btn = self._button("chevron.left", "◀", "Previous page", lambda: self._go(self.pno - 1))
        self.next_btn = self._button("chevron.right", "▶", "Next page", lambda: self._go(self.pno + 1))
        self.page_label = QLabel()
        self.page_label.setMinimumWidth(70)
        self.page_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        out = self._button("minus.magnifyingglass", "−", "Zoom out", lambda: self._view().set_zoom(
            self._view().zoom / ZOOM_STEP))
        into = self._button("plus.magnifyingglass", "+", "Zoom in", lambda: self._view().set_zoom(
            self._view().zoom * ZOOM_STEP))
        fit = QPushButton("Fit")
        fit.clicked.connect(lambda: self._view().zoom_to_fit())
        self.zoom_label = QLabel()
        self.zoom_label.setMinimumWidth(44)
        for w in (self.undo_btn, self.redo_btn, 16, self.prev_btn, self.page_label, self.next_btn, 16,
                  out, fit, into, self.zoom_label):
            bar.addSpacing(w) if isinstance(w, int) else bar.addWidget(w)
        self._need_doc = [*self.modes.buttons(), out, into, fit]
        return bar

    def _build_strip(self) -> QListWidget:
        self.strip = QListWidget()
        self.strip.setViewMode(QListView.ViewMode.IconMode)
        self.strip.setFlow(QListView.Flow.TopToBottom)
        self.strip.setWrapping(False)
        self.strip.setMovement(QListView.Movement.Static)
        self.strip.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.strip.setIconSize(QSize(THUMB, THUMB))
        self.strip.setSpacing(4)
        self.strip.setFixedWidth(THUMB + 44)
        self.strip.setToolTip("⌘-click or ⇧-click to select several pages for cropping")
        self.strip.currentRowChanged.connect(self._go)
        self.strip.itemSelectionChanged.connect(self._update_counts)
        return self.strip

    def _build_center(self) -> QStackedWidget:
        self.center = QStackedWidget()
        self.drop_hint = QLabel("Drop a PDF here\n\nor press ⌘O")
        self.drop_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.drop_hint.setStyleSheet(
            "color: gray; font-size: 18px; border: 2px dashed gray; border-radius: 12px; margin: 40px;")
        self.marks = MarkView()
        self.before, self.after = ImageView(), ImageView()
        self.compare = QSplitter()
        self.compare_titles = []
        for title, view in (("Original", self.before), ("Reduced", self.after)):
            box = QWidget()
            bl = QVBoxLayout(box)
            bl.setContentsMargins(0, 0, 0, 0)
            label = QLabel(title)
            label.setStyleSheet("font-weight: 600;")
            self.compare_titles.append(label)
            bl.addWidget(label)
            bl.addWidget(view, 1)
            self.compare.addWidget(box)
            self.compare.setStretchFactor(self.compare.count() - 1, 1)
            view.image_clicked.connect(self._image_clicked)
        for w in (self.marks, self.compare, self.drop_hint):
            self.center.addWidget(w)
        for a, b in ((self.before, self.after), (self.after, self.before)):
            a.zoom_changed.connect(b.set_zoom)
            for bar_a, bar_b in ((a.horizontalScrollBar(), b.horizontalScrollBar()),
                                 (a.verticalScrollBar(), b.verticalScrollBar())):
                bar_a.valueChanged.connect(bar_b.setValue)
        for v in (self.marks, self.before):
            v.zoom_changed.connect(lambda z: self.zoom_label.setText(f"{z * 100:.0f}%"))
        self.marks.marks_added.connect(self._add_marks)
        self.marks.mark_changed.connect(self._mark_changed)
        self.marks.mark_selected.connect(self._mark_selected)
        self.marks.crop_changed.connect(lambda b: self._change(lambda d: d.set_crops({self.pno: b})))
        return self.center

    def _build_side(self) -> QWidget:
        side = QWidget()
        side.setFixedWidth(380)
        lay = QVBoxLayout(side)
        lay.setContentsMargins(0, 0, 0, 0)
        self.redact_panel = RedactPanel(self.settings)
        self.reduce_panel = ReducePanel()
        self.save_panel = SavePanel()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(self.redact_panel)
        self.panels = QStackedWidget()
        self.panels.addWidget(scroll)
        self.panels.addWidget(self.reduce_panel)
        lay.addWidget(self.panels, 1)
        lay.addWidget(self.save_panel)

        r = self.redact_panel
        r.tool_changed.connect(self._tool_changed)
        r.style_edited.connect(self._style_edited)
        r.search_requested.connect(self._search)
        r.mark_hits.connect(self._mark_hits)
        r.crop_to_selected.connect(self._copy_crop)
        r.remove_crop.connect(lambda: self._change(lambda d: d.set_crops(dict.fromkeys(self._selected_pages()))))
        r.clear_page.connect(lambda: self._change(lambda d: d.remove_marks(lambda _, m: m.page != self.pno)))
        r.clear_all.connect(lambda: self._change(lambda d: d.remove_marks(lambda *_: False)))
        r.show_result.connect(lambda _: self._refresh_marks())
        self.marks.style_now = r.default
        self.reduce_panel.selection_changed.connect(self._images_selected)
        self.reduce_panel.quality_changed.connect(self._quality_changed)
        self.reduce_panel.activated.connect(self._go_to_image)
        self.save_panel.save_requested.connect(self._save)
        self.save_panel.changed.connect(self._update_save)
        return side

    def _build_actions(self) -> None:
        def add(menu, name, key, slot) -> QAction:
            a = QAction(name, self)
            if key is not None:
                a.setShortcut(key)
            a.triggered.connect(slot)
            menu.addAction(a)
            return a

        keys = QKeySequence.StandardKey
        file, edit, view = (self.menuBar().addMenu(n) for n in ("File", "Edit", "View"))
        add(file, "Open…", keys.Open, self._open_dialog)
        self.save_action = add(file, "Save", keys.Save, self._save)
        add(file, "Close Window", keys.Close, self.close)
        self.undo_action = add(edit, "Undo", keys.Undo, lambda: self._undo(False))
        self.redo_action = add(edit, "Redo", keys.Redo, lambda: self._undo(True))
        self.delete_action = add(edit, "Delete Mark", None, self._delete_mark)
        self.delete_action.setShortcuts([QKeySequence(Qt.Key.Key_Backspace), QKeySequence(Qt.Key.Key_Delete)])
        add(edit, "Find…", keys.Find, self._focus_find)
        add(view, "Zoom In", keys.ZoomIn, lambda: self._view().set_zoom(self._view().zoom * ZOOM_STEP))
        add(view, "Zoom Out", keys.ZoomOut, lambda: self._view().set_zoom(self._view().zoom / ZOOM_STEP))
        add(view, "Fit Page", "Ctrl+0", lambda: self._view().zoom_to_fit())
        add(view, "Previous Page", "Ctrl+Left", lambda: self._go(self.pno - 1))
        add(view, "Next Page", "Ctrl+Right", lambda: self._go(self.pno + 1))
        # Single letters: text fields take them first while they have the focus.
        self.tool_actions = [
            add(view, f"{name} Tool", key, lambda _=False, t=tool: self.redact_panel.pick_tool(t))
            for tool, name, key, _, _ in TOOLS]

    # ---- state ---------------------------------------------------------------

    def _view(self):
        return self.marks if self.mode == REDACT else self.before

    @property
    def mode(self) -> int:
        return self.modes.checkedId()

    def _set_loaded(self, on: bool) -> None:
        self.center.setCurrentIndex(self.mode if on else 2)
        for w in (*self._need_doc, self.panels, self.save_panel, self.strip):
            w.setEnabled(on)
        self._update_all()

    def _set_mode(self, mode: int) -> None:
        if self.doc is None:
            return
        self.center.setCurrentIndex(mode)
        self.panels.setCurrentIndex(mode)
        for a in self.tool_actions:
            a.setEnabled(mode == REDACT)
        self._show_page()

    def _update_all(self) -> None:
        d = self.doc
        for w, on in ((self.undo_btn, d and d.can_undo), (self.redo_btn, d and d.can_redo),
                      (self.undo_action, d and d.can_undo), (self.redo_action, d and d.can_redo),
                      (self.prev_btn, d and self.pno > 0), (self.next_btn, d and self.pno < d.page_count - 1),
                      (self.save_action, d is not None)):
            w.setEnabled(bool(on) and not self.saving)
        self.setWindowModified(bool(d and d.dirty))
        if d is None:
            return
        self.page_label.setText(f"{self.pno + 1} / {d.page_count}")
        self.save_panel.suggest(bool(d.state.marks or d.state.crops))
        self._update_counts()
        self._update_save()

    def _update_counts(self) -> None:
        d = self.doc
        if d is None:
            return
        here = sum(m.page == self.pno for m in d.state.marks)
        crops = dict(d.state.crops)
        r = self.redact_panel
        r.count.setText(f"Marks: {here} on this page, {len(d.state.marks)} in total")
        r.clear_page_btn.setEnabled(here > 0)
        r.clear_all_btn.setEnabled(bool(d.state.marks))
        pages = self._selected_pages()
        others = [p for p in pages if p != self.pno]
        r.copy_crop.setText(f"Apply to {len(others)} other selected page{'s' * (len(others) != 1)}" if others
                            else "Apply to other selected pages")
        r.copy_crop.setEnabled(self.pno in crops and bool(others))
        r.drop_crop.setEnabled(any(p in crops for p in pages))
        r.drop_crop.setText("Remove crop" if len(pages) < 2 else f"Remove crop from {len(pages)} selected pages")
        b = crops.get(self.pno)
        r.crop_info.setText(
            (f"This page: {b.width / 72 * 25.4:.0f} × {b.height / 72 * 25.4:.0f} mm kept. " if b else
             "This page is not cropped. ")
            + (f"{len(crops)} page{'s' * (len(crops) != 1)} cropped. " if crops else "")
            + "Everything outside the frame is deleted when you save.")
        per_page: dict[int, int] = {}
        for m in d.state.marks:
            per_page[m.page] = per_page.get(m.page, 0) + 1
        for p in range(self.strip.count()):
            text = str(p + 1)
            if p in per_page:
                text += f" · {per_page[p]} mark{'s' * (per_page[p] != 1)}"
            if p in crops:
                text += " · cropped"
            if self.strip.item(p).text() != text:
                self.strip.item(p).setText(text)

    def _update_save(self) -> None:
        d, s = self.doc, self.save_panel
        if d is None:
            return
        dest = self._dest()
        s.target.setText(f"→ {dest.name}")
        s.button.setText("Saving…" if self.saving else "Save copy" if s.copy.isChecked() else "Overwrite original…")
        s.button.setEnabled(not self.saving)
        size = d.estimated_size(s.lossless.isChecked())
        now = megabytes(d.file_size)
        s.size.setText(f"{now} → about {megabytes(size)} (−{max(0, 1 - size / d.file_size) * 100:.0f} %)"
                       if size is not None else f"{now} → calculating…")

    def _selected_pages(self) -> list[int]:
        rows = sorted(i.row() for i in self.strip.selectedIndexes())
        return rows if self.pno in rows else [self.pno]

    def _change(self, action) -> None:
        """Every change of the marks goes through here."""
        if self.doc is None or self.saving:
            return
        action(self.doc)
        if self.marks.selected >= len(self.doc.state.marks):
            self.marks.select(-1)
        self._refresh_marks()
        self._update_all()

    def _undo(self, redo: bool) -> None:
        if self.doc is None or self.saving:
            return
        self.marks.select(-1)
        self.doc.redo() if redo else self.doc.undo()
        self._refresh_marks()
        self._images_selected()
        self._image_timer.start()
        self._update_all()

    # ---- files ---------------------------------------------------------------

    def dragEnterEvent(self, event) -> None:  # noqa: N802 - Qt override
        if any(u.toLocalFile().lower().endswith(".pdf") for u in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802 - Qt override
        for url in event.mimeData().urls():
            if url.toLocalFile().lower().endswith(".pdf"):
                self.open_file(url.toLocalFile())
                break

    def _open_dialog(self) -> None:
        folder = str(self.settings.value("folder", ""))
        path, _ = QFileDialog.getOpenFileName(self, "Open PDF", folder, "PDF files (*.pdf)")
        if path:
            self.open_file(path)

    def _may_discard(self) -> bool:
        if self.saving:
            return False
        if self.doc is None or not self.doc.dirty:
            return True
        return QMessageBox.question(
            self, "Unsaved changes", f"Discard the unsaved changes to “{self.doc.path.name}”?",
            QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel) == QMessageBox.StandardButton.Discard

    def open_file(self, path: str) -> None:
        if not self._may_discard():
            return
        doc = self._load(Path(path))
        if doc is None:
            return
        self._stop_timers()
        self.doc, self.pno = doc, 0
        self._hits = self.marks.hits = []
        self.marks.select(-1)
        self.redact_panel.query.clear()
        self.redact_panel.found.setText("")
        self.redact_panel.mark_all.setEnabled(False)
        self.redact_panel.result.setChecked(False)
        self.save_panel.start()
        self.settings.setValue("folder", str(Path(path).parent))
        self.file_label.setText(Path(path).name)
        self.setWindowTitle(f"{Path(path).name}[*] – {APP_NAME}")
        self.strip.blockSignals(True)
        self.strip.clear()
        blank = QIcon()
        for p in range(doc.page_count):
            item = QListWidgetItem(blank, str(p + 1))
            item.setTextAlignment(Qt.AlignmentFlag.AlignHCenter)
            r = doc.view[p].rect
            s = THUMB / max(r.width, r.height, 1)
            item.setSizeHint(QSize(THUMB + 16, round(r.height * s) + 24))
            self.strip.addItem(item)
        self.strip.setCurrentRow(0)
        self.strip.blockSignals(False)
        self.reduce_panel.set_items({})
        self._unfitted = {REDACT, REDUCE}
        self._set_loaded(True)
        self._show_page()
        self._next_thumb = self._next_scan_page = 0
        self._thumb_timer.start()
        self._scan_timer.start()
        if doc.was_encrypted:
            self.statusBar().showMessage("This PDF is encrypted. The saved file will not be.", 10000)

    def _load(self, path: Path) -> Document | None:
        password, prompt = "", f"“{path.name}” is protected. Password:"
        while True:
            try:
                return Document(path, password)
            except pikepdf.PasswordError:
                password, ok = QInputDialog.getText(self, "Password", prompt, QLineEdit.EchoMode.Password)
                prompt = "That password is wrong. Try again:"
                if not ok:
                    return None
            except Exception as exc:  # noqa: BLE001 - show any open failure to the user
                QMessageBox.warning(self, "Cannot open", f"{path}\n\n{exc}")
                return None

    def _stop_timers(self) -> None:
        for t in (self._thumb_timer, self._scan_timer, self._image_timer, self._slider_rest):
            t.stop()
        self.progress.hide()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt override
        if not self._may_discard():
            event.ignore()
            return
        self._stop_timers()
        self.worker.stop()
        event.accept()

    # ---- idle work -------------------------------------------------------------

    def _next_thumbnail(self) -> None:
        d = self.doc
        if d is None or self._next_thumb >= d.page_count:
            self._thumb_timer.stop()
            return
        page = d.view[self._next_thumb]
        s = THUMB / max(page.rect.width, page.rect.height, 1) * self.devicePixelRatioF()
        pix = to_qpixmap(page.get_pixmap(matrix=pymupdf.Matrix(s, s), alpha=False, colorspace=pymupdf.csRGB))
        pix.setDevicePixelRatio(self.devicePixelRatioF())
        self.strip.item(self._next_thumb).setIcon(QIcon(pix))
        self._next_thumb += 1

    def _next_scan(self) -> None:
        """Look for images, one page at a time, then measure the clean-up."""
        d = self.doc
        if d is None:
            self._scan_timer.stop()
            return
        if self._next_scan_page < d.page_count:
            reduce.add_page(d.pdf, self._next_scan_page, d.items)
            self._next_scan_page += 1
            self.statusBar().showMessage(f"Looking for images: page {self._next_scan_page} of {d.page_count}")
            return
        self._scan_timer.stop()
        self.statusBar().clearMessage()
        self.reduce_panel.set_items(d.items)
        self._refresh_outlines()

        def measured(data: bytes) -> None:
            if self.doc is d:
                d.estimate = reduce.Estimate.of(d.items, data)
                self._update_save()

        self.worker.run(worker.do_lossless, d.data, measured, lambda _: None)

    def _next_image(self) -> None:
        d = self.doc
        stale = d.stale() if d else []
        if d is None or not stale:
            self._image_timer.stop()
            self.progress.hide()
            return
        if not self.progress.isVisible() or self.progress.maximum() < len(stale):
            self.progress.setRange(0, len(stale))
        self.progress.setVisible(self.progress.maximum() > 3)
        # What the user is looking at first.
        key = min(stale, key=lambda k: self.pno not in d.items[k].pages)
        try:
            d.refresh_image(key)
        except Exception as exc:  # noqa: BLE001 - one unreadable image must not stop the rest
            d.items[key].fixed = "cannot be read"
            d.refresh_image(key)
            self.statusBar().showMessage(f"An image could not be read and stays as it is ({exc}).", 8000)
        self.reduce_panel.show_result(key, d.items[key], d.results.get(key), d.quality(key))
        self.progress.setValue(self.progress.maximum() - len(stale) + 1)
        if len(stale) == 1:
            self.reduce_panel.tree.viewport().update()
        if self.pno in d.items[key].pages and self.mode == REDUCE and not any(
                self.pno in d.items[k].pages for k in stale if k != key):
            self.after.release_page()  # MuPDF would hand out the same page, with the old images
            self.after.set_page(d.preview.doc[self.pno])
        self._restyle_outlines()
        self._describe_selection()
        self._update_save()

    # ---- pages -------------------------------------------------------------------

    def _go(self, pno: int) -> None:
        if self.doc is None or not 0 <= pno < self.doc.page_count or pno == self.pno:
            return
        self.pno = pno
        self.marks.select(-1)
        if self.strip.currentRow() != pno:
            self.strip.blockSignals(True)
            self.strip.setCurrentRow(pno)
            self.strip.blockSignals(False)
        self._show_page()
        self._update_all()

    def _show_page(self) -> None:
        if self.doc is None:
            return
        if self.mode == REDACT:
            self._refresh_marks()
        else:
            self.before.set_page(self.doc.view[self.pno])
            self.after.set_page(self.doc.preview.doc[self.pno])
            self._refresh_outlines()
        self._view().zoom_changed.emit(self._view().zoom)
        if self.mode in self._unfitted:
            self._unfitted.discard(self.mode)
            QTimer.singleShot(0, self._view().zoom_to_fit)

    def _refresh_marks(self) -> None:
        d = self.doc
        if d is None or self.mode != REDACT:
            return
        view = self.marks
        shows_result = self.redact_panel.result.isChecked()
        view.interactive = not shows_result
        if shows_result:
            QGuiApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            try:
                self._result_page = pymupdf.open("pdf", d.page_result(self.pno))
            except Exception as exc:  # noqa: BLE001 - shown to the user
                self.statusBar().showMessage(f"Cannot show the result: {exc}", 8000)
                view.interactive = True
            finally:
                QGuiApplication.restoreOverrideCursor()
        if view.interactive:
            view.show_document(d, self.pno)
            if view._page is not d.view[self.pno] or self._result_page is not None:
                view.set_page(d.view[self.pno])
            self._result_page = None
        elif self._result_page is not None:
            view.set_page(self._result_page[0])
        view.viewport().update()

    # ---- redact and crop -------------------------------------------------------------

    def _tool_changed(self, tool: Tool) -> None:
        self.redact_panel.result.setChecked(False)
        if tool is not Tool.SELECT:
            self.marks.select(-1)
        self.marks.set_tool(tool)

    def _add_marks(self, marks: list[Mark]) -> None:
        self._change(lambda d: d.add_marks(marks))

    def _mark_changed(self, i: int, mark: Mark) -> None:
        self._change(lambda d: d.replace_mark(i, mark))

    def _mark_selected(self, i: int) -> None:
        r = self.redact_panel
        if self.doc is not None and i >= 0:
            if self.marks.tool is not Tool.SELECT:
                r.pick_tool(Tool.SELECT)
                self.marks.selected = i
            r.show_style(self.doc.state.marks[i].style, "mark")
        else:
            r.show_style(r.default, None)

    def _style_edited(self, style) -> None:
        i = self.marks.selected
        if i >= 0 and self.doc is not None:
            self._change(lambda d: d.replace_mark(i, replace(d.state.marks[i], style=style)))
        else:
            self.marks.style_now = style

    def _delete_mark(self) -> None:
        i = self.marks.selected
        if i >= 0 and self.mode == REDACT:
            self.marks.select(-1)
            self._change(lambda d: d.remove_marks(lambda k, _: k != i))

    def _focus_find(self) -> None:
        if self.doc is not None:
            self.modes.button(REDACT).setChecked(True)
            self.redact_panel.query.setFocus()
            self.redact_panel.query.selectAll()

    def _search(self, text: str) -> None:
        d = self.doc
        if d is None:
            return
        QGuiApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            self._hits = self.marks.hits = d.search(text) if text.strip() else []
        finally:
            QGuiApplication.restoreOverrideCursor()
        pages = sorted({p for p, _ in self._hits})
        r = self.redact_panel
        r.mark_all.setEnabled(bool(self._hits))
        if not text.strip():
            r.found.setText("")
        elif not self._hits:
            r.found.setText("Not found. Text that is part of an image cannot be searched.")
        else:
            r.found.setText(f"{len(self._hits)} on page{'s' * (len(pages) != 1)} "
                            + ", ".join(str(p + 1) for p in pages[:12]) + ("…" if len(pages) > 12 else ""))
            if self.pno not in pages:
                self._go(next((p for p in pages if p > self.pno), pages[0]))
        self.marks.viewport().update()

    def _mark_hits(self) -> None:
        style = self.redact_panel.default
        self._add_marks([Mark(p, b, style, "search") for p, b in self._hits])
        self.redact_panel.query.clear()

    def _copy_crop(self) -> None:
        d = self.doc
        crop = d.crop(self.pno) if d else None
        if d is None or crop is None:
            return
        new, skipped = {}, []
        for p in self._selected_pages():
            part = crop.clipped(d.page_box(p))
            if part.width < 2 or part.height < 2:
                skipped.append(p + 1)
            else:
                new[p] = part
        self._change(lambda d: d.set_crops(new))
        if skipped:
            self.statusBar().showMessage(
                f"The frame lies outside page {', '.join(map(str, skipped))}: not cropped.", 8000)

    # ---- reduce ------------------------------------------------------------------------

    def _refresh_outlines(self) -> None:
        d = self.doc
        if d is None or self.mode != REDUCE:
            return
        m = d.to_view(self.pno)
        page = self.before.sceneRect()
        entries = []
        for key, item in d.items.items():
            for p, box in item.uses:
                if p == self.pno:
                    v = box.transformed(m)
                    r = QRectF(v.x0, v.y0, v.width, v.height).intersected(page)
                    if r.width() > 1 and r.height() > 1:
                        entries.append((key, r, f"{item.width} × {item.height} px, {item.kind}, "
                                                f"{megabytes(item.size)}"))
        self.before.set_outlines(entries)
        self.after.set_outlines(entries)
        self._restyle_outlines()

    def _restyle_outlines(self) -> None:
        if self.doc is None:
            return
        chosen = set(self.reduce_panel.selected())
        reduced = set(self.doc.results)
        self.before.restyle(chosen, reduced)
        self.after.restyle(chosen, reduced)

    def _image_clicked(self, key, add: bool) -> None:
        chosen = self.reduce_panel.selected()
        if key is None:
            chosen = chosen if add else []
        elif add:
            chosen = [k for k in chosen if k != key] if key in chosen else [*chosen, key]
        else:
            chosen = [key]
        self.reduce_panel.select(chosen)

    def _go_to_image(self, key) -> None:
        item = self.doc.items.get(key) if self.doc else None
        if item is not None and item.pages and self.pno not in item.pages:
            self._go(item.pages[0])

    def _images_selected(self) -> None:
        d = self.doc
        chosen = self.reduce_panel.selected()
        qualities = {d.quality(k) for k in chosen} if d else set()
        self.reduce_panel.set_quality(max(qualities) if qualities else None)
        self._restyle_outlines()
        self._describe_selection()

    def _quality_changed(self, q: int, same_drag: bool) -> None:
        d = self.doc
        keys = [k for k in self.reduce_panel.selected() if d and not d.items[k].fixed]
        if d is None or not keys or self.saving:
            return
        d.set_qualities(dict.fromkeys(keys, q), merge=same_drag)
        self._slider_rest.start()
        self._update_all()

    def _describe_selection(self) -> None:
        d = self.doc
        chosen = self.reduce_panel.selected()
        text = "Click an image on the page or in the list."
        if d is not None and chosen:
            old = sum(d.items[k].size for k in chosen)
            new = sum(d.results[k].size if k in d.results else d.items[k].size for k in chosen)
            text = f"{len(chosen)} images: " if len(chosen) > 1 else ""
            text += f"{megabytes(old)} → {megabytes(new)}" if new < old else megabytes(old)
            if len(chosen) == 1:
                item, r = d.items[chosen[0]], d.results.get(chosen[0])
                if item.fixed:
                    text += f"\nCannot be reduced: {item.fixed}."
                elif r is None:
                    text += f"\n{item.width} × {item.height} px, {item.kind}"
                elif r.size >= item.size:
                    text += "\nNo gain at this quality: the original stays."
                else:
                    text += f"\n{item.width} × {item.height} → {r.width} × {r.height} px, {r.how}"
        self.reduce_panel.detail.setText(text)

    # ---- saving ---------------------------------------------------------------------------

    def _options(self) -> build.Options:
        s = self.save_panel
        return build.Options(s.hidden.isChecked(), s.invisible.isChecked(), s.lossless.isChecked())

    def _dest(self) -> Path:
        assert self.doc is not None
        if self.save_panel.over.isChecked():
            return self.doc.path
        return build.copy_name(self.doc.path, self.doc.job(self._options()))

    def _confirm_target(self, dest: Path) -> bool:
        assert self.doc is not None
        buttons = QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Cancel
        if dest == self.doc.path:
            text = (f"“{dest.name}” will be replaced by the edited version. "
                    "What you removed or reduced cannot be brought back.")
            if self.doc.changed_on_disk():
                text += "\n\nThe file has changed since you opened it. Those changes will be lost too."
            title = "Overwrite the original?"
        elif dest.exists():
            title, text = "Replace the file?", f"“{dest.name}” already exists. Replace it?"
        else:
            return True
        return QMessageBox.warning(self, title, text, buttons, QMessageBox.StandardButton.Cancel
                                   ) == QMessageBox.StandardButton.Save

    def _save(self) -> None:
        d = self.doc
        if d is None or self.saving:
            return
        while d.stale():  # finish what the slider asked for
            self._next_image()
        dest = self._dest()
        if not self._confirm_target(dest):
            return
        self.saving = True
        self.progress.setRange(0, 0)
        self.progress.show()
        self.statusBar().showMessage(f"Saving {dest.name}…")
        self._update_all()
        state = d.state
        self.worker.run(worker.do_build, d.job(self._options()),
                        lambda r: self._built(d, dest, state, *r), self._save_failed)

    def _finish_saving(self) -> None:
        self.saving = False
        self.progress.hide()
        self.progress.setRange(0, 1)
        self.statusBar().clearMessage()
        self._update_all()

    def _save_failed(self, exc) -> None:
        self._finish_saving()
        QMessageBox.warning(self, "Not saved", f"The file could not be written.\n\n{exc}")

    def _built(self, d: Document, dest: Path, state, data: bytes, report) -> None:
        if report.problems:
            answer = QMessageBox.critical(
                self, "Not everything was removed",
                "The check of the finished file found:\n\n• " + "\n• ".join(report.problems[:10])
                + "\n\nDo not share it as redacted. Save it anyway?",
                QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel)
            if answer != QMessageBox.StandardButton.Save:
                self._finish_saving()
                self.statusBar().showMessage("Not saved.", 8000)
                return
        try:
            build.write(data, dest)
        except OSError as exc:
            self._save_failed(exc)
            return
        d.saved_state = state
        self._finish_saving()
        text = f"Saved {dest.name}: {megabytes(d.file_size)} → {megabytes(len(data))}."
        if state.marks or state.crops:
            text += " Checked: nothing is left in the removed areas." if not report.problems else ""
        if dest == d.path:
            pno = self.pno
            self.open_file(str(dest))
            self._go(pno)
        self.statusBar().showMessage(text)
        if report.notes:
            QMessageBox.information(self, "Saved", text + "\n\nPlease note:\n• " + "\n• ".join(report.notes))


