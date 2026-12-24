"""Quiet test mode for the built app. Set PDF_REDACT_REDUCE_QUIET_TEST to a
scratch folder: the app then never takes the focus, and keeps its settings and
a screenshot there. Used by scripts/quiet_app_test.py."""

from __future__ import annotations

import json
import os
from pathlib import Path

ENV_VAR = "PDF_REDACT_REDUCE_QUIET_TEST"


def scratch_dir() -> Path | None:
    value = os.environ.get(ENV_VAR)
    return Path(value) if value else None


def report(window, directory: Path) -> None:
    """Once the open PDF has been measured by the worker process."""
    from PySide6.QtCore import QTimer

    def check() -> None:
        d = window.doc
        if d is None or d.estimate is None:
            return
        timer.stop()
        window.grab().save(str(directory / "window.png"))
        state = {"pid": os.getpid(), "source": str(d.path), "images": len(d.items),
                 "estimate": d.estimated_size(True), "active": window.isActiveWindow()}
        part = directory / "state.json.part"
        part.write_text(json.dumps(state))
        part.replace(directory / "state.json")

    timer = QTimer(window, interval=200)
    timer.timeout.connect(check)
    timer.start()
