"""Turn downloaded files into plain text for indexing.

These files come from many authors, so they are treated as untrusted input:
size is capped before download, extraction stops once the indexable limit is
passed (which also defuses decompression bombs), and any parse failure becomes
a skipped document rather than a failed sync. Nothing here executes macros,
formulas or embedded content.
"""
from __future__ import annotations

import io

from .base import MAX_BODY_CHARS, SkipDocument

PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
LEGACY = {
    "application/msword": "old .doc format",
    "application/vnd.ms-excel": "old .xls format",
    "application/vnd.ms-powerpoint": "old .ppt format",
}
SUPPORTED = {PDF, DOCX, XLSX, PPTX}


class _Collector:
    """Accumulates text and stops the extraction once it is clearly too big to index."""

    def __init__(self) -> None:
        self.parts: list[str] = []
        self.size = 0

    def add(self, text: str | None) -> None:
        if not text:
            return
        text = text.strip()
        if not text:
            return
        self.parts.append(text)
        self.size += len(text) + 2
        if self.size > MAX_BODY_CHARS:
            raise _TooBig

    def text(self) -> str:
        return "\n\n".join(self.parts)


class _TooBig(Exception):
    pass


def _pdf(data: bytes, out: _Collector) -> None:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted and not reader.decrypt(""):  # empty password = restrictions only
        raise SkipDocument("password-protected PDF")
    for number, page in enumerate(reader.pages, 1):
        text = (page.extract_text() or "").strip()
        if text:
            out.add(f"[Page {number}]\n{text}")
    if not out.parts:
        raise SkipDocument("PDF has no extractable text (probably a scan)")


def _docx(data: bytes, out: _Collector) -> None:
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = Document(io.BytesIO(data))
    for block in doc.iter_inner_content():  # paragraphs and tables in reading order
        if isinstance(block, Paragraph):
            out.add(block.text)
        elif isinstance(block, Table):
            for row in block.rows:
                cells = list(dict.fromkeys(c.text.strip() for c in row.cells))  # merged cells repeat
                out.add(" | ".join(c for c in cells if c))


def _xlsx(data: bytes, out: _Collector) -> None:
    from openpyxl import load_workbook

    # read_only streams rows; data_only returns the last calculated value instead of the formula.
    book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        for sheet in book.worksheets:
            rows = []
            for row in sheet.iter_rows(values_only=True):
                cells = ["" if v is None else str(v) for v in row]
                while cells and not cells[-1]:
                    cells.pop()
                if cells:
                    rows.append(" | ".join(cells))
                    out.size += len(rows[-1]) + 1
                    if out.size > MAX_BODY_CHARS:
                        raise _TooBig
            if rows:
                out.parts.append(f"[Sheet: {sheet.title}]\n" + "\n".join(rows))
    finally:
        book.close()


def _pptx(data: bytes, out: _Collector) -> None:
    from pptx import Presentation

    def shape_text(shape) -> list[str]:
        texts = []
        if getattr(shape, "shapes", None) is not None:  # group
            for inner in shape.shapes:
                texts += shape_text(inner)
        if getattr(shape, "has_text_frame", False) and shape.text_frame.text.strip():
            texts.append(shape.text_frame.text.strip())
        if getattr(shape, "has_table", False):
            for row in shape.table.rows:
                texts.append(" | ".join(c.text.strip() for c in row.cells))
        return texts

    for number, slide in enumerate(Presentation(io.BytesIO(data)).slides, 1):
        texts = []
        for shape in slide.shapes:
            texts += shape_text(shape)
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                texts.append(f"Speaker notes: {notes}")
        if texts:
            out.add(f"[Slide {number}]\n" + "\n".join(texts))


_EXTRACTORS = {PDF: _pdf, DOCX: _docx, XLSX: _xlsx, PPTX: _pptx}


def extract(data: bytes, mime: str) -> str:
    """Return the text of a PDF/Word/Excel/PowerPoint file, or raise SkipDocument."""
    out = _Collector()
    try:
        _EXTRACTORS[mime](data, out)
    except _TooBig:
        raise SkipDocument(f"more text than can be indexed (over {MAX_BODY_CHARS:,} characters)")
    except SkipDocument:
        raise
    except Exception as exc:  # corrupt, truncated, mislabelled or hostile file
        raise SkipDocument(f"could not be read ({type(exc).__name__})") from exc
    return out.text()
