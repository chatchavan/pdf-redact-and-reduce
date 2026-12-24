"""Runs slow engine work in a second process: MuPDF must not be used from two
threads at once, and the window should stay responsive."""

from __future__ import annotations

import multiprocessing
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ProcessPoolExecutor

from PySide6.QtCore import QObject, QTimer

from pdfrr.engine import build

INLINE = False  # tests: run at once, in this process


def _end_with_parent() -> None:
    """If the app is killed, its worker must not stay behind."""
    parent = os.getppid()

    def watch() -> None:
        while os.getppid() == parent:
            time.sleep(1)
        os._exit(0)

    threading.Thread(target=watch, daemon=True).start()


def do_build(job: build.Job):
    return build.build(job)


def do_lossless(data: bytes) -> bytes:
    return build.lossless(data)


class Worker(QObject):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._pool: ProcessPoolExecutor | None = None
        self._waiting: list[tuple[Future, Callable, Callable]] = []
        self._timer = QTimer(self, interval=40)
        self._timer.timeout.connect(self._poll)

    def run(self, func: Callable, arg, done: Callable, failed: Callable) -> None:
        if INLINE:
            try:
                result = func(arg)
            except Exception as exc:  # noqa: BLE001 - reported to the user
                failed(exc)
            else:
                done(result)
            return
        if self._pool is None:
            self._pool = ProcessPoolExecutor(
                1, mp_context=multiprocessing.get_context("spawn"), initializer=_end_with_parent)
        try:
            future = self._pool.submit(func, arg)
        except Exception as exc:  # noqa: BLE001 - e.g. the process was killed
            self._pool = None
            failed(exc)
            return
        self._waiting.append((future, done, failed))
        self._timer.start()

    def _poll(self) -> None:
        for entry in [w for w in self._waiting if w[0].done()]:
            self._waiting.remove(entry)
            future, done, failed = entry
            exc = future.exception()
            if exc is None:
                done(future.result())
            else:
                self._pool = None  # a broken pool cannot be used again
                failed(exc)
        if not self._waiting:
            self._timer.stop()

    def stop(self) -> None:
        self._timer.stop()
        self._waiting.clear()
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = None
