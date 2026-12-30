import io

import numpy as np
import pikepdf
import pymupdf
import pytest
from PySide6.QtCore import QPoint, QPointF, QSettings, Qt
from PySide6.QtGui import QContextMenuEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox

from conftest import photo, png
from pdfrr import worker
from pdfrr.engine.geometry import Box
from pdfrr.engine.redact import Style
from pdfrr.ui import main_window
from pdfrr.ui.mark_view import Tool

B = QMessageBox.StandardButton


@pytest.fixture(scope="session")
def app():
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def answers(monkeypatch):
    """Scripted replies to message boxes; an unexpected box fails the test."""
    asked, replies = [], []
    for kind in ("question", "warning", "critical", "information"):
        def box(_parent, title, text, *_a, kind=kind):
            asked.append((kind, title, text))
            return replies.pop(0) if kind != "information" else B.Ok
        monkeypatch.setattr(QMessageBox, kind, box)
    return asked, replies


@pytest.fixture
def window(app, tmp_path, monkeypatch, answers):
    monkeypatch.setattr(worker, "INLINE", True)
    w = main_window.MainWindow(QSettings(str(tmp_path / "s.ini"), QSettings.Format.IniFormat))
    w.show()
    yield w
    if w.doc:
        w.doc.saved_state = w.doc.state
    w.close()


def settle(w):
    for _ in range(400):
        QApplication.processEvents()
        if not any(t.isActive() for t in (w._thumb_timer, w._scan_timer, w._image_timer, w._slider_rest)):
            return
        QTest.qWait(2)
    raise AssertionError("still busy")


def load(w, data, tmp_path, name="doc.pdf"):
    path = tmp_path / name
    path.write_bytes(data)
    w.open_file(str(path))
    settle(w)
    return path


def at(view, x, y):
    return view.mapFromScene(QPointF(x, y))


def drag(view, a, b):
    vp = view.viewport()
    p, q = at(view, *a), at(view, *b)
    QTest.mousePress(vp, Qt.MouseButton.LeftButton, pos=p)
    for i in range(1, 6):
        QTest.mouseMove(vp, p + QPoint(round((q.x() - p.x()) * i / 5), round((q.y() - p.y()) * i / 5)))
    QTest.mouseRelease(vp, Qt.MouseButton.LeftButton, pos=q)


def click(view, x, y, mod=Qt.KeyboardModifier.NoModifier):
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, mod, at(view, x, y))


def test_mark_and_save(window, rich_pdf, tmp_path):
    path = load(window, rich_pdf, tmp_path)
    v = window.marks
    click(v, 60, 55)  # the word SECRET
    drag(v, (100, 75), (150, 76))  # part of "Second line of words here"
    window.redact_panel.fill.setCurrentIndex(3)
    window.redact_panel._fill_picked(3)
    window.redact_panel.pick_tool(Tool.AREA)
    drag(v, (150, 250), (300, 380))
    window.redact_panel.pick_tool(Tool.IMAGE)
    click(v, 60, 400)
    marks = window.doc.state.marks
    assert [m.kind for m in marks] == ["text", "text", "area", "image"]
    assert marks[0].style.fill == (0, 0, 0) and marks[2].style.fill is None
    b = marks[3].boxes[0]
    assert (round(b.x0), round(b.x1)) == (40, 200)
    s = window.save_panel
    assert s.hidden.isChecked() and s.invisible.isChecked()
    s.button.click()
    out = path.with_name("doc (redacted).pdf")
    text = pymupdf.open(out)[0].get_text()
    assert "SECRET" not in text and "PUBLIC" in text
    assert path.read_bytes() == rich_pdf
    assert "Checked" in window.statusBar().currentMessage()
    assert not window.doc.dirty


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_click_hits_the_word_on_rotated_pages(window, rich_pdf, tmp_path, rotation):
    d = pymupdf.open("pdf", rich_pdf)
    d[0].set_cropbox(pymupdf.Rect(20, 30, 390, 480))
    d[0].set_rotation(rotation)
    load(window, d.tobytes(), tmp_path)
    doc = window.doc
    c = next(c for c in doc.chars(0) if c.c == "P")
    from pdfrr.engine.geometry import apply
    x, y = apply(doc.to_view(0), c.mid)
    click(window.marks, x, y)
    from pdfrr.engine import textlayer
    (m,) = doc.state.marks
    assert textlayer.text_in(doc.chars(0), list(m.boxes)) == "PUBLIC"
    # and the letter really is there on screen
    pix = doc.view[0].get_pixmap(matrix=pymupdf.Matrix(4, 4), alpha=False)
    a = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.stride)
    assert a[int(y * 4) - 16:int(y * 4) + 16, (int(x * 4) - 16) * 3:(int(x * 4) + 16) * 3].min() < 60


def test_select_restyle_move_delete_undo(window, rich_pdf, tmp_path):
    load(window, rich_pdf, tmp_path)
    v, r = window.marks, window.redact_panel
    r.pick_tool(Tool.AREA)
    drag(v, (50, 150), (100, 200))
    click(v, 75, 175)  # clicking a mark selects it
    assert v.selected == 0 and v.tool is Tool.SELECT and r.marker.title() == "Selected mark"
    r.label.setText("X")
    r.label.textEdited.emit("X")
    assert window.doc.state.marks[0].style == Style((0, 0, 0), "X") and r.default.label == ""
    before = window.doc.state.marks[0].boxes[0]
    drag(v, (75, 175), (95, 185))
    after = window.doc.state.marks[0].boxes[0]
    assert after.x0 - before.x0 == pytest.approx(20, abs=1.5) and after.width == pytest.approx(before.width, abs=.01)
    drag(v, (v._rect(after).right(), v._rect(after).bottom()), (200, 260))
    assert window.doc.state.marks[0].boxes[0].width > after.width + 50
    window._delete_mark()
    assert not window.doc.state.marks
    window._undo(False)
    assert len(window.doc.state.marks) == 1


def test_right_click_copies_text(window, rich_pdf, tmp_path):
    load(window, rich_pdf, tmp_path)
    v, r = window.marks, window.redact_panel

    def right_click(x, y):
        p = at(v, x, y)
        QApplication.sendEvent(v.viewport(), QContextMenuEvent(
            QContextMenuEvent.Reason.Mouse, p, v.viewport().mapToGlobal(p)))
        menu = QApplication.activePopupWidget()
        if menu is None:
            return None
        assert isinstance(menu, QMenu)
        (action,) = menu.actions()
        result = action.text() if action.isEnabled() else "disabled"
        action.trigger()
        menu.close()  # deletes it
        QApplication.processEvents()
        return result

    drag(v, (45, 55), (150, 76))  # across two lines
    r.pick_tool(Tool.AREA)
    drag(v, (300, 150), (350, 200))  # no text
    state, clip = window.doc.state, QApplication.clipboard()
    clip.setText("old")
    assert right_click(325, 175) == "disabled" and right_click(200, 480) is None
    assert clip.text() == "old"
    assert right_click(60, 55) == "Copy Text"
    first, second = clip.text().split("\n")
    assert first.endswith("SECRET left and PUBLIC right"[1:]) and second.startswith("Second line")
    assert window.doc.state == state and v.tool is Tool.AREA and v.selected == -1
    r.result.setChecked(True)
    assert right_click(60, 55) is None


def test_search_and_mark_all(window, rich_pdf, tmp_path):
    load(window, rich_pdf, tmp_path)
    r = window.redact_panel
    r.query.setText("secret")
    r.query.returnPressed.emit()
    assert r.found.text() == "2 on pages 1, 2"
    r.mark_all.click()
    assert [m.page for m in window.doc.state.marks] == [0, 1]
    assert window.strip.item(1).text() == "2 · 1 mark"


def test_crop_current_and_selected(window, rich_pdf, tmp_path):
    path = load(window, rich_pdf, tmp_path)
    window.redact_panel.pick_tool(Tool.CROP)
    drag(window.marks, (50, 60), (300, 400))
    assert set(dict(window.doc.state.crops)) == {0}
    window.strip.item(1).setSelected(True)
    window.redact_panel.copy_crop.click()
    assert set(dict(window.doc.state.crops)) == {0, 1}
    window.redact_panel.result.setChecked(True)
    assert window.marks.sceneRect().width() == pytest.approx(250, abs=2)
    window.redact_panel.result.setChecked(False)
    assert window.marks.sceneRect().width() == 400
    window._save()
    r = pymupdf.open(path.with_name("doc (cropped).pdf"))
    assert all(p.rect.width == pytest.approx(250, abs=2) for p in r)


def test_reduce_flow(window, tmp_path):
    d = pymupdf.open()
    for s in (1, 2):
        p = d.new_page(width=600, height=400)
        p.insert_image((0, 0, 290, 200), stream=png(photo(1200, 800, s)))
        p.insert_image((300, 0, 590, 200), stream=png(photo(900, 600, s + 5)))
    path = load(window, d.tobytes(), tmp_path)
    window.modes.button(1).setChecked(True)
    settle(window)
    assert len(window.doc.items) == 4 and window.doc.estimate is not None
    click(window.before, 100, 100)
    assert len(window.reduce_panel.selected()) == 1
    click(window.after, 400, 100, Qt.KeyboardModifier.ControlModifier)
    assert len(window.reduce_panel.selected()) == 2
    old = window.after._picture.pixmap().toImage()
    window.reduce_panel.slider.setValue(5)
    settle(window)
    assert window.after._picture.pixmap().toImage() != old
    assert window.before._picture.pixmap().toImage() == old
    assert len(window.doc.results) == 2
    window.reduce_panel.tree.selectAll()
    window.reduce_panel.slider.setValue(30)
    settle(window)
    assert len(window.doc.results) == 4
    guess = window.doc.estimated_size(True)
    window._save()
    real = path.with_name("doc (reduced).pdf").stat().st_size
    assert abs(guess - real) < 0.15 * real + 2000
    window._undo(False)
    settle(window)
    assert len(window.doc.results) == 2
    window._undo(False)
    settle(window)
    assert not window.doc.results


def test_overwrite_asks_and_reloads(window, rich_pdf, tmp_path, answers):
    asked, replies = answers
    path = load(window, rich_pdf, tmp_path)
    click(window.marks, 60, 55)
    window.save_panel.over.setChecked(True)
    replies.append(B.Cancel)
    window._save()
    assert path.read_bytes() == rich_pdf
    replies.append(B.Save)
    window._save()
    settle(window)
    assert "SECRET" not in pymupdf.open(path)[0].get_text()
    assert asked[-1][1] in ("Overwrite the original?", "Saved")
    assert not window.doc.state.marks and window.save_panel.copy.isChecked()


def test_failed_check_is_not_saved(window, rich_pdf, tmp_path, answers, monkeypatch):
    asked, replies = answers
    path = load(window, rich_pdf, tmp_path)
    click(window.marks, 60, 55)

    def leaky(job):
        data, report = main_window.build.build(job)
        report.problems.append("Page 1: 3 letters are still in a removed area.")
        return data, report

    monkeypatch.setattr(worker, "do_build", leaky)
    replies.append(B.Cancel)
    window._save()
    assert asked[-1][1] == "Not everything was removed"
    assert not path.with_name("doc (redacted).pdf").exists() and window.doc.dirty


def test_worker_process(window, rich_pdf, tmp_path, monkeypatch):
    """The real second process, with everything a job can hold."""
    monkeypatch.setattr(worker, "INLINE", False)
    path = load(window, rich_pdf, tmp_path)
    window.modes.button(1).setChecked(True)
    window.reduce_panel.tree.selectAll()
    window.reduce_panel.slider.setValue(20)
    settle(window)
    window.modes.button(0).setChecked(True)
    window._add_marks([main_window.Mark(0, (Box(0, 0, 100, 100),))])
    window._save()
    assert window.saving
    for _ in range(600):
        QTest.qWait(25)
        if not window.saving:
            break
    assert path.with_name("doc (redacted).pdf").exists()


def test_password(window, rich_pdf, tmp_path, monkeypatch):
    q = pikepdf.open(io.BytesIO(rich_pdf))
    b = io.BytesIO()
    q.save(b, encryption=pikepdf.Encryption(owner="o", user="pw"))
    tries = iter([("nope", True), ("pw", True)])
    monkeypatch.setattr(main_window.QInputDialog, "getText", lambda *a, **k: next(tries))
    load(window, b.getvalue(), tmp_path)
    assert window.doc.page_count == 2 and window.doc.was_encrypted
