"""The right-hand panels: marker and crop settings, image quality, saving."""

from __future__ import annotations

from PySide6.QtCore import QSettings, QSize, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QSlider,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from pdfrr.engine import reduce
from pdfrr.engine.redact import Style
from pdfrr.ui.mark_view import Tool
from pdfrr.ui.sf_symbols import themed_sf_symbol_icon

TOOLS = [
    (Tool.TEXT, "Text", "T", "text.cursor", "Click a word or drag over text to mark it"),
    (Tool.AREA, "Area", "R", "rectangle.dashed", "Drag a rectangle over anything"),
    (Tool.IMAGE, "Image", "I", "photo", "Click an image to mark all of it"),
    (Tool.CROP, "Crop", "C", "crop", "Drag the part of the page to keep"),
    (Tool.SELECT, "Select", "V", "cursorarrow", "Click a mark to change, move or delete it"),
]
FILLS = [("Black box", (0.0, 0.0, 0.0)), ("White box", (1.0, 1.0, 1.0)), ("Coloured box…", "pick"),
         ("Nothing (leave a gap)", None)]


def megabytes(n: float) -> str:
    if n < 1000:
        return f"{n:.0f} B"
    return f"{n / 1e6:.1f} MB" if n >= 1e6 else f"{n / 1e3:.0f} KB"


def small(text: str = "") -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    label.setStyleSheet("color: gray; font-size: 11px;")
    return label


class RedactPanel(QWidget):
    tool_changed = Signal(object)
    style_edited = Signal(object)
    search_requested = Signal(str)
    mark_hits = Signal()
    crop_to_selected = Signal()
    remove_crop = Signal()
    clear_page = Signal()
    clear_all = Signal()
    show_result = Signal(bool)

    def __init__(self, settings: QSettings) -> None:
        super().__init__()
        self._settings = settings
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)

        row = QHBoxLayout()
        row.setSpacing(2)
        self.tools = QButtonGroup(self)
        for n, (tool, name, key, icon, tip) in enumerate(TOOLS):
            b = QToolButton()
            b.setText(name)
            b.setToolTip(f"{tip} ({key})")
            b.setCheckable(True)
            b.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
            b.setIcon(themed_sf_symbol_icon(icon, 36) or QIcon())
            b.setIconSize(QSize(20, 20))
            b.setMinimumWidth(56)
            self.tools.addButton(b, n)
            row.addWidget(b)
        self.tools.button(0).setChecked(True)
        self.tools.idToggled.connect(lambda n, on: self._tool(n) if on else None)
        root.addLayout(row)
        self.hint = small(TOOLS[0][4])
        root.addWidget(self.hint)

        self.marker = QGroupBox("Marker")
        form = QFormLayout(self.marker)
        self.fill = QComboBox()
        for name, _ in FILLS:
            self.fill.addItem(name)
        self.label = QLineEdit()
        self.label.setPlaceholderText("optional, e.g. [name]")
        self.label.setMaxLength(60)
        self.scope = small()
        form.addRow("Leaves", self.fill)
        form.addRow("Label", self.label)
        form.addRow(self.scope)
        root.addWidget(self.marker)
        self.fill.activated.connect(self._fill_picked)
        self.label.textEdited.connect(lambda _: self._edited())

        find = QGroupBox("Find text")
        fl = QVBoxLayout(find)
        self.query = QLineEdit()
        self.query.setPlaceholderText("Name, ID, …")
        self.query.setClearButtonEnabled(True)
        self.mark_all = QPushButton("Mark all")
        self.found = small()
        line = QHBoxLayout()
        line.addWidget(self.query, 1)
        line.addWidget(self.mark_all)
        fl.addLayout(line)
        fl.addWidget(self.found)
        root.addWidget(find)
        self.query.returnPressed.connect(lambda: self.search_requested.emit(self.query.text()))
        self.query.textChanged.connect(lambda t: self.search_requested.emit("") if not t else None)
        self.mark_all.clicked.connect(self.mark_hits)

        crop = QGroupBox("Crop")
        cl = QVBoxLayout(crop)
        self.crop_info = small()
        self.copy_crop = QPushButton()
        self.drop_crop = QPushButton("Remove crop")
        cl.addWidget(self.crop_info)
        cl.addWidget(self.copy_crop)
        cl.addWidget(self.drop_crop)
        root.addWidget(crop)
        self.copy_crop.clicked.connect(self.crop_to_selected)
        self.drop_crop.clicked.connect(self.remove_crop)

        self.count = small()
        root.addWidget(self.count)
        line = QHBoxLayout()
        self.clear_page_btn, self.clear_all_btn = QPushButton("Clear page"), QPushButton("Clear all")
        line.addWidget(self.clear_page_btn)
        line.addWidget(self.clear_all_btn)
        root.addLayout(line)
        self.clear_page_btn.clicked.connect(self.clear_page)
        self.clear_all_btn.clicked.connect(self.clear_all)
        self.result = QCheckBox("Show the result on this page")
        self.result.toggled.connect(self.show_result)
        root.addWidget(self.result)
        root.addStretch(1)

        self.custom = QColor(settings.value("marker/custom", "#ffd400"))
        saved = settings.value("marker/fill", "0,0,0")
        fill = None if saved == "none" else tuple(float(x) for x in str(saved).split(","))
        self.default = Style(fill, str(settings.value("marker/label", "")))  # type: ignore[arg-type]
        self.show_style(self.default, None)

    def _tool(self, n: int) -> None:
        self.hint.setText(TOOLS[n][4])
        self.tool_changed.emit(TOOLS[n][0])

    def pick_tool(self, tool: Tool) -> None:
        self.tools.button([t[0] for t in TOOLS].index(tool)).setChecked(True)

    # ---- marker settings ----

    def show_style(self, style: Style, kind: str | None) -> None:
        """`kind` of the selected mark, or None: settings for new marks."""
        self._fill = style.fill
        index = next((i for i, (_, f) in enumerate(FILLS) if f == style.fill), 2)
        self.fill.setCurrentIndex(index)
        if index == 2 and style.fill is not None:
            self.custom = QColor.fromRgbF(*style.fill)
        swatch = QPixmap(14, 14)
        swatch.fill(self.custom)
        self.fill.setItemIcon(2, QIcon(swatch))
        if self.label.text() != style.label:
            self.label.setText(style.label)
        self.marker.setTitle("Selected mark" if kind else "Marker")
        self.scope.setText("Changes this mark only." if kind else
                           "New marks look like this. To change an existing one, click it with Select.")

    def _fill_picked(self, index: int) -> None:
        value = FILLS[index][1]
        if value == "pick":
            c = QColorDialog.getColor(self.custom, self, "Colour of the box")
            if not c.isValid():
                self.show_style(Style(self._fill, self.label.text()), self._kind())
                return
            value = (round(c.redF(), 4), round(c.greenF(), 4), round(c.blueF(), 4))
        self._fill = value
        self._edited()

    def _kind(self) -> str | None:
        return "mark" if self.marker.title() == "Selected mark" else None

    def _edited(self) -> None:
        style = Style(self._fill, self.label.text())
        if self._kind() is None:
            self.default = style
            self._settings.setValue("marker/fill", "none" if style.fill is None else ",".join(map(str, style.fill)))
            self._settings.setValue("marker/label", style.label)
        self.show_style(style, self._kind())
        self.style_edited.emit(style)


class _Row(QTreeWidgetItem):
    def __lt__(self, other) -> bool:
        c = self.treeWidget().sortColumn()
        a, b = self.data(c, Qt.ItemDataRole.UserRole), other.data(c, Qt.ItemDataRole.UserRole)
        return a < b if a is not None and b is not None else super().__lt__(other)


class ReducePanel(QWidget):
    selection_changed = Signal()
    quality_changed = Signal(int, bool)  # value, continues the same drag
    activated = Signal(object)  # image to show

    def __init__(self) -> None:
        super().__init__()
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Page", "Pixels", "Type", "Size", "New"])
        self.tree.setRootIsDecorated(False)
        self.tree.setUniformRowHeights(True)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.setSortingEnabled(True)
        self.tree.sortByColumn(3, Qt.SortOrder.DescendingOrder)
        self.tree.header().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.tree.header().setStretchLastSection(True)
        self.tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.tree.itemSelectionChanged.connect(self.selection_changed)
        self.tree.itemClicked.connect(lambda row, _: self.activated.emit(row.data(0, Qt.ItemDataRole.UserRole + 1)))
        root.addWidget(self.tree, 1)
        line = QHBoxLayout()
        self.all_btn, self.big_btn = QPushButton("Select all"), QPushButton("Select large")
        self.big_btn.setToolTip("The largest images that together make up 80 % of all image data")
        line.addWidget(self.all_btn)
        line.addWidget(self.big_btn)
        root.addLayout(line)
        self.all_btn.clicked.connect(self.tree.selectAll)
        self.big_btn.clicked.connect(self._select_large)

        box = QGroupBox("Quality of the selected images")
        bl = QVBoxLayout(box)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(reduce.MIN_QUALITY, reduce.ORIGINAL)
        self.slider.setPageStep(10)
        self.value = QLabel()
        self.value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.value.setMinimumWidth(56)
        line = QHBoxLayout()
        line.addWidget(self.slider, 1)
        line.addWidget(self.value)
        bl.addLayout(line)
        self.detail = small()
        self.detail.setMinimumHeight(44)
        self.detail.setAlignment(Qt.AlignmentFlag.AlignTop)
        bl.addWidget(self.detail)
        self.reset = QPushButton("Back to original")
        bl.addWidget(self.reset)
        root.addWidget(box)
        self._dragging = False
        self.slider.valueChanged.connect(self._moved)
        self.slider.sliderReleased.connect(lambda: setattr(self, "_dragging", False))
        self.reset.clicked.connect(lambda: self.slider.setValue(reduce.ORIGINAL))
        self.rows: dict[tuple[int, int], _Row] = {}
        self.set_quality(None)

    def _moved(self, v: int) -> None:
        self._label(v)
        self.quality_changed.emit(v, self._dragging)
        self._dragging = self.slider.isSliderDown()

    def _label(self, v: int) -> None:
        self.value.setText("Original" if v >= reduce.ORIGINAL else str(v))

    def set_quality(self, q: int | None) -> None:
        """None: nothing selected."""
        self.slider.blockSignals(True)
        self.slider.setValue(reduce.ORIGINAL if q is None else q)
        self.slider.blockSignals(False)
        self._label(self.slider.value())
        for w in (self.slider, self.reset):
            w.setEnabled(q is not None)

    def set_items(self, items: dict) -> None:
        self.tree.blockSignals(True)
        self.tree.setSortingEnabled(False)
        self.tree.clear()
        self.rows = {}
        for key, i in items.items():
            pages = [p + 1 for p in i.pages]
            row = _Row(["hidden" if not pages else str(pages[0]) + (f" +{len(pages) - 1}" if len(pages) > 1 else ""),
                        f"{i.width}×{i.height}", i.kind, megabytes(i.size), ""])
            tips = [f"Pages {', '.join(map(str, pages))}" if pages else "In the file, but not visible on any page"]
            if i.fixed:
                tips.append(f"Cannot be reduced: {i.fixed}")
                for c in range(5):
                    row.setForeground(c, QColor("gray"))
            for c, v in enumerate((pages[0] if pages else 10 ** 6, i.width * i.height, i.kind, i.size, i.size)):
                row.setData(c, Qt.ItemDataRole.UserRole, v)
                row.setToolTip(c, "\n".join(tips))
                if c in (3, 4):
                    row.setTextAlignment(c, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            row.setData(0, Qt.ItemDataRole.UserRole + 1, key)
            self.rows[key] = row
        self.tree.addTopLevelItems(list(self.rows.values()))
        self.tree.setSortingEnabled(True)
        self.tree.blockSignals(False)

    def show_result(self, key, item, result, quality: int) -> None:
        row = self.rows.get(key)
        if row is None:
            return
        size = result.size if result else item.size
        gain = result is not None and size < item.size
        row.setText(4, megabytes(size) if gain else "no gain" if quality < reduce.ORIGINAL else "")
        row.setData(4, Qt.ItemDataRole.UserRole, size)

    def selected(self) -> list:
        return [r.data(0, Qt.ItemDataRole.UserRole + 1) for r in self.tree.selectedItems()]

    def select(self, keys, scroll: bool = True) -> None:
        self.tree.blockSignals(True)
        self.tree.clearSelection()
        for k in keys:
            if k in self.rows:
                self.rows[k].setSelected(True)
                if scroll:
                    self.tree.scrollToItem(self.rows[k])
        self.tree.blockSignals(False)
        self.selection_changed.emit()

    def _select_large(self) -> None:
        sizes = sorted(((r.data(3, Qt.ItemDataRole.UserRole), k) for k, r in self.rows.items()), reverse=True)
        total, so_far, pick = sum(s for s, _ in sizes), 0, []
        for s, k in sizes:
            if so_far >= 0.8 * total:
                break
            pick.append(k)
            so_far += s
        self.select(pick, scroll=False)


class SavePanel(QGroupBox):
    save_requested = Signal()
    changed = Signal()

    def __init__(self) -> None:
        super().__init__("Save")
        root = QVBoxLayout(self)
        self.hidden = QCheckBox("Remove hidden data")
        self.hidden.setToolTip("Metadata (author, dates, …), attachments, scripts and editing data")
        self.invisible = QCheckBox("Remove invisible text")
        self.invisible.setToolTip("For example the recognised text behind a scan: "
                                  "without it, the scan can no longer be searched.\n"
                                  "Text under your marks is always removed.")
        self.lossless = QCheckBox("Clean up without loss")
        self.lossless.setToolTip("Drops unused objects, merges duplicates and compresses the rest better")
        self.lossless.setChecked(True)
        for c in (self.hidden, self.invisible, self.lossless):
            root.addWidget(c)
            c.toggled.connect(self.changed)
        self.copy = QRadioButton("Save a copy")
        self.over = QRadioButton("Overwrite the original")
        self.copy.setChecked(True)
        root.addWidget(self.copy)
        root.addWidget(self.over)
        self.copy.toggled.connect(self.changed)
        self.target = small()
        root.addWidget(self.target)
        self.size = QLabel()
        self.size.setStyleSheet("font-weight: 600;")
        root.addWidget(self.size)
        self.button = QPushButton("Save copy")
        self.button.setDefault(True)
        root.addWidget(self.button)
        self.button.clicked.connect(self.save_requested)
        self._by_hand = False
        for c in (self.hidden, self.invisible):
            c.clicked.connect(self._touched)

    def _touched(self) -> None:
        self._by_hand = True

    def start(self) -> None:
        """A new document."""
        self._by_hand = False
        self.suggest(False)
        self.copy.setChecked(True)

    def suggest(self, redacting: bool) -> None:
        """On by default as soon as something is redacted or cropped, unless
        the user has decided otherwise."""
        if not self._by_hand:
            self.hidden.setChecked(redacting)
            self.invisible.setChecked(redacting)
