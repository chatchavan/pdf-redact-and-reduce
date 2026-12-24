"""Try the built app without a window (offscreen): it must open a PDF, find its
images, and get an answer from its worker process.

    .venv/bin/python scripts/built_app_test.py [path to .app]"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pymupdf

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from pdfrr.quiet_test import ENV_VAR  # noqa: E402

app = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "dist/PDF Redact and Reduce.app"
scratch = Path(tempfile.mkdtemp(prefix="pdfrr-test-")).resolve()
doc = pymupdf.open()
page = doc.new_page()
page.insert_text((50, 50), "hello")
pix = page.get_pixmap(dpi=100)
page.insert_image((50, 100, 300, 400), pixmap=pix)
doc.save(scratch / "in.pdf")

process = subprocess.Popen([app / "Contents/MacOS/PDF Redact and Reduce", scratch / "in.pdf"],
                           env=os.environ | {ENV_VAR: str(scratch), "QT_QPA_PLATFORM": "offscreen"})
try:
    deadline = time.monotonic() + 45
    while not (scratch / "state.json").exists():
        if process.poll() is not None:
            sys.exit(f"FAILED: the app ended with code {process.returncode}")
        if time.monotonic() > deadline:
            sys.exit("FAILED: no answer within 45 s")
        time.sleep(0.2)
    state = json.loads((scratch / "state.json").read_text())
    assert state["images"] == 1 and state["estimate"] > 0, state
    print("ok:", state)
    print("screenshot:", scratch / "window.png")
finally:
    process.terminate()  # exactly the process started above
    process.wait(10)
time.sleep(3)
left = [line for line in subprocess.run(["ps", "-axo", "ppid=,pid=,command="], capture_output=True, text=True
                                        ).stdout.splitlines()
        if str(app / "Contents/MacOS") in line and line.split()[0] == "1" and "--multiprocessing-fork" in line]
print("FAILED: worker left behind: " + "; ".join(left) if left else "ok: no process left behind")
