from __future__ import annotations

import multiprocessing
import sys


def main() -> int:
    multiprocessing.freeze_support()  # the built app starts its worker process through here
    from PySide6.QtCore import QEvent, QSettings, Qt
    from PySide6.QtWidgets import QApplication

    from pdfrr import quiet_test
    from pdfrr.ui.main_window import APP_NAME, MainWindow

    class App(QApplication):
        """Opens PDFs handed over by macOS (Dock icon, Open With)."""
        window: MainWindow | None = None
        pending: str | None = None

        def event(self, e: QEvent) -> bool:
            if e.type() == QEvent.Type.FileOpen and e.file():
                if self.window is None:
                    self.pending = e.file()
                else:
                    self.window.open_file(e.file())
                return True
            return super().event(e)

    app = App(sys.argv)
    app.setApplicationName(APP_NAME)
    quiet = quiet_test.scratch_dir()
    if quiet is None:
        window = MainWindow()
    else:
        window = MainWindow(QSettings(str(quiet / "settings.ini"), QSettings.Format.IniFormat))
        window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        window.setWindowFlag(Qt.WindowType.WindowDoesNotAcceptFocus)
    window.show()
    app.window = window
    path = app.pending or next((a for a in app.arguments()[1:] if not a.startswith("-")), None)
    if path:
        window.open_file(path)
    if quiet is not None:
        quiet_test.report(window, quiet)
    return app.exec()
