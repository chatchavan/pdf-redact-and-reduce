"""Puts everything together: reduced images, redactions and crops, removal of
hidden data, lossless clean-up, and a check of the finished file."""

from __future__ import annotations

import io
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import pikepdf
import pymupdf
from pikepdf import Name

from pdfrr.engine import redact, reduce
from pdfrr.engine.cut import Cutter


@dataclass
class Options:
    hidden_data: bool = False  # metadata, attachments, scripts
    invisible_text: bool = False  # e.g. the OCR layer of a scan
    lossless: bool = True


@dataclass
class Job:
    source: bytes  # decrypted
    edits: redact.Edits = field(default_factory=redact.Edits)
    results: dict[tuple[int, int], reduce.Result] = field(default_factory=dict)
    options: Options = field(default_factory=Options)


def decrypted(data: bytes, password: str = "") -> bytes:
    """The file without encryption (unchanged if it has none).
    Raises pikepdf.PasswordError if the password is wrong."""
    with pikepdf.open(io.BytesIO(data), password=password) as pdf:
        if not pdf.is_encrypted:
            return data
        out = io.BytesIO()
        pdf.save(out, encryption=False)
        return out.getvalue()


def build(job: Job) -> tuple[bytes, redact.Report]:
    data = job.source
    changes = {k: r for k, r in job.results.items() if r.image is not None or r.mask is not None}
    if changes:
        pdf = pikepdf.open(io.BytesIO(data))
        reduce.apply(pdf, changes)
        data = _saved(pdf)
    data, report = redact.apply(data, job.edits)
    if job.options.hidden_data or job.options.invisible_text:
        pdf = pikepdf.open(io.BytesIO(data))
        if job.options.hidden_data:
            remove_hidden(pdf)
        if job.options.invisible_text:
            for page in pdf.pages:
                Cutter(pdf, [], drop_invisible=True).page(page, redact.page_box(page))
        data = _saved(pdf)
    if job.options.lossless:
        data = lossless(data)
    elif not changes and not job.edits:
        pass
    else:
        data = _saved(pikepdf.open(io.BytesIO(data)))  # leaves unreachable objects behind
    if job.edits:
        redact.verify(data, job.edits, report)
    with pymupdf.open("pdf", job.source) as a, pymupdf.open("pdf", data) as b:
        if len(a) != len(b):
            report.problems.append(f"The result has {len(b)} pages instead of {len(a)}.")
    return data, report


def _saved(pdf: pikepdf.Pdf) -> bytes:
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


def lossless(data: bytes) -> bytes:
    """Drop unused objects, merge duplicates, compress what is not compressed."""
    doc = pymupdf.open("pdf", data)
    small = doc.tobytes(garbage=4, deflate=True, deflate_images=True, deflate_fonts=True, use_objstms=1)
    doc.close()
    pdf = pikepdf.open(io.BytesIO(small))
    out = io.BytesIO()
    pdf.save(out, object_stream_mode=pikepdf.ObjectStreamMode.generate, recompress_flate=True)
    return min((data, small, out.getvalue()), key=len) if not _has_orphans(data) else min(
        (small, out.getvalue()), key=len)


def _has_orphans(data: bytes) -> bool:
    """Earlier revisions or unused objects: then the input itself is no
    candidate for "smallest", as it would keep them."""
    return data.count(b"%%EOF") > 1 or data.count(b"startxref") > 1


def remove_hidden(pdf: pikepdf.Pdf) -> None:
    root = pdf.Root
    for k in ("/Metadata", "/PieceInfo", "/AF", "/Collection", "/AA", "/SpiderInfo"):
        if k in root:
            del root[k]
    if "/Info" in pdf.trailer:
        del pdf.trailer["/Info"]
    names = root.get("/Names")
    if names is not None:
        for k in ("/EmbeddedFiles", "/JavaScript"):
            if k in names:
                del names[k]
    if _is_script(root.get("/OpenAction")):
        del root["/OpenAction"]
    for page in pdf.pages:
        obj = page.obj
        for k in ("/PieceInfo", "/Metadata", "/Thumb", "/LastModified", "/AA", "/AF"):
            if k in obj:
                del obj[k]
        if "/Annots" in obj:
            keep = [a for a in obj.Annots
                    if isinstance(a, pikepdf.Dictionary) and a.get("/Subtype") != Name.FileAttachment]
            for a in keep:
                if _is_script(a.get("/A")):
                    del a["/A"]
                if "/AA" in a:
                    del a["/AA"]
            obj.Annots = pikepdf.Array(keep)
    for o in pdf.objects:  # XMP and editing data of images, forms and fonts
        if isinstance(o, (pikepdf.Dictionary, pikepdf.Stream)):
            for k in ("/Metadata", "/PieceInfo"):
                if k in o:
                    del o[k]


def _is_script(action) -> bool:
    return isinstance(action, pikepdf.Dictionary) and action.get("/S") == Name.JavaScript


def write(data: bytes, dest: Path) -> None:
    """Write next to the target, then swap in: never a half-written file."""
    fd, tmp = tempfile.mkstemp(prefix=".pdfrr-", suffix=".pdf", dir=dest.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, dest.stat().st_mode & 0o777 if dest.exists() else 0o644)
        os.replace(tmp, dest)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def copy_name(source: Path, job: Job) -> Path:
    words = (["redacted"] if job.edits.marks else []) + (["cropped"] if job.edits.crops else [])
    if not words:
        words = ["reduced"]
    return source.with_name(f"{source.stem} ({', '.join(words)}).pdf")
