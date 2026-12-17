"""PDF and Office files: extracted from real generated files, and unreadable ones skipped safely."""
import io

import pytest

from app import knowledge
from app.connectors import extract
from app.connectors.base import MAX_BODY_CHARS, SkipDocument, SyncStats
from app.sync import run_gdrive
from tests.test_connectors import FakeDrive, can_find, domain, user


def make_pdf(pages: list[str]) -> bytes:
    """A minimal but valid text PDF, written by hand so the test needs no PDF-writing library."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", None, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for text in pages:
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET"
        objs.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {len(objs)} 0 R "
                    "/Resources << /Font << /F1 3 0 R >> >> >>")
        kids.append(f"{len(objs)} 0 R")
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    out, offsets = b"%PDF-1.4\n", []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{body}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{o:010d} 00000 n \n" for o in offsets).encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


def make_docx() -> bytes:
    from docx import Document
    d = Document()
    d.add_heading("Vendor Security Policy", 1)
    d.add_paragraph("All vendors handling customer data need a narwhal-docx review every 12 months.")
    t = d.add_table(rows=2, cols=2)
    t.cell(0, 0).text, t.cell(0, 1).text = "Tier", "Review cadence"
    t.cell(1, 0).text, t.cell(1, 1).text = "Critical", "Quarterly"
    d.add_paragraph("Exceptions go to the security lead.")
    buf = io.BytesIO(); d.save(buf); return buf.getvalue()


def make_xlsx() -> bytes:
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active; ws.title = "Headcount"
    ws.append(["Team", "Budgeted", "Filled"]); ws.append(["narwhal-xlsx Robotics", 14, 11])
    ws2 = wb.create_sheet("Notes"); ws2["B3"] = "Hiring freeze lifts in March"
    buf = io.BytesIO(); wb.save(buf); return buf.getvalue()


def make_pptx() -> bytes:
    from pptx import Presentation
    prs = Presentation()
    s = prs.slides.add_slide(prs.slide_layouts[1])
    s.shapes.title.text = "All-hands: narwhal-pptx launch"
    s.placeholders[1].text = "Ship date moved to April"
    s.notes_slide.notes_text_frame.text = "Mention the pilot customers"
    buf = io.BytesIO(); prs.save(buf); return buf.getvalue()


def make_special_pdf(kind: str) -> bytes:
    from pypdf import PdfWriter
    w = PdfWriter(); w.add_blank_page(width=612, height=792)
    if kind == "encrypted":
        w.encrypt("s3cret-test")
    buf = io.BytesIO(); w.write(buf); return buf.getvalue()


def test_pdf_text_by_page():
    text = extract.extract(make_pdf(["Travel policy narwhal-pdf", "Second page content"]), extract.PDF)
    assert "[Page 1]\nTravel policy narwhal-pdf" in text and "[Page 2]\nSecond page content" in text


def test_docx_keeps_reading_order_and_tables():
    text = extract.extract(make_docx(), extract.DOCX)
    assert text.index("Vendor Security Policy") < text.index("narwhal-docx") < text.index("Critical | Quarterly") < text.index("Exceptions")


def test_xlsx_all_sheets():
    text = extract.extract(make_xlsx(), extract.XLSX)
    assert "[Sheet: Headcount]\nTeam | Budgeted | Filled\nnarwhal-xlsx Robotics | 14 | 11" in text
    assert "[Sheet: Notes]" in text and "Hiring freeze lifts in March" in text


def test_pptx_slides_and_notes():
    text = extract.extract(make_pptx(), extract.PPTX)
    assert "[Slide 1]" in text and "narwhal-pptx" in text and "Ship date moved to April" in text
    assert "Speaker notes: Mention the pilot customers" in text


@pytest.mark.parametrize(
    "data,mime,reason",
    [
        (make_special_pdf("encrypted"), extract.PDF, "password-protected"),
        (make_special_pdf("blank"), extract.PDF, "no extractable text"),
        (b"this is not a pdf at all", extract.PDF, "could not be read"),
        (b"PK\x03\x04 truncated zip", extract.DOCX, "could not be read"),
        (make_docx(), extract.XLSX, "could not be read"),  # mislabelled file
        (b"", extract.PPTX, "could not be read"),
    ],
)
def test_unreadable_files_are_skipped_not_fatal(data, mime, reason):
    with pytest.raises(SkipDocument, match=reason):
        extract.extract(data, mime)


def test_extraction_stops_at_the_index_limit():
    from openpyxl import Workbook
    wb = Workbook(); ws = wb.active
    for _ in range(MAX_BODY_CHARS // 1000 + 50):
        ws.append(["x" * 1000])
    buf = io.BytesIO(); wb.save(buf)
    with pytest.raises(SkipDocument, match="more text than can be indexed"):
        extract.extract(buf.getvalue(), extract.XLSX)


class BinaryDrive(FakeDrive):
    def __init__(self):
        super().__init__()
        self.blobs, self.sizes, self.downloads = {}, {}, 0

    def add_file(self, fid, name, mime, data, perms, size=None):
        self.add(fid, name, "", perms, mime=mime)
        self.blobs[fid], self.sizes[fid] = data, len(data) if size is None else size

    def list_files(self):
        for f in super().list_files():
            yield {**f, **({"size": str(self.sizes[f["id"]])} if f["id"] in self.sizes else {})}

    def read_bytes(self, f):
        self.downloads += 1
        return self.blobs[f["id"]]


@pytest.fixture()
def drive(conn):
    d = BinaryDrive()
    yield d
    for row in conn.execute("SELECT id FROM documents WHERE connector = 'gdrive'").fetchall():
        knowledge.delete_document(conn, row["id"])
    conn.execute("DELETE FROM connector_skips")
    conn.commit()


def test_drive_sync_indexes_office_files_with_their_permissions(conn, who, drive):
    everyone = [domain("acme.test", True)]
    drive.add_file("p1", "Travel policy.pdf", extract.PDF, make_pdf(["Travel policy narwhal-pdf"]), everyone)
    drive.add_file("d1", "Vendor policy.docx", extract.DOCX, make_docx(), [user("bob@acme.test")])
    drive.add_file("x1", "Headcount.xlsx", extract.XLSX, make_xlsx(), [user("carol@acme.test")])
    drive.add_file("s1", "All-hands.pptx", extract.PPTX, make_pptx(), everyone)
    drive.add_file("e1", "Locked.pdf", extract.PDF, make_special_pdf("encrypted"), everyone)
    drive.add_file("b1", "Huge.pdf", extract.PDF, b"", everyone, size=900 * 1024 * 1024)
    drive.add_file("l1", "Old budget.xls", "application/vnd.ms-excel", b"", everyone)
    stats = SyncStats()
    run_gdrive(conn, drive, stats)

    assert can_find(conn, who, "erin", "narwhal-pdf") and can_find(conn, who, "erin", "narwhal-pptx")
    assert can_find(conn, who, "bob", "narwhal-docx") and not can_find(conn, who, "erin", "narwhal-docx")
    assert can_find(conn, who, "carol", "narwhal-xlsx") and not can_find(conn, who, "bob", "narwhal-xlsx")
    assert (stats.added, stats.skipped) == (4, 3)
    notes = "\n".join(stats.notes)
    assert "Locked.pdf: password-protected" in notes and "Huge.pdf: larger than" in notes and "old .xls format" in notes
    assert drive.downloads == 5  # the oversized and legacy files were never downloaded

    again = SyncStats()
    run_gdrive(conn, drive, again)
    assert drive.downloads == 5  # nothing fetched again, including the file that failed last time
    assert again.skipped == 3 and any("Locked.pdf: password-protected" in n and "not retried" in n for n in again.notes)


def test_failed_file_is_retried_only_when_it_changes(conn, who, drive):
    from app.connectors.base import forget_failures
    everyone = [domain("acme.test", True)]
    drive.add_file("e1", "Plan.pdf", extract.PDF, make_special_pdf("encrypted"), everyone)
    run_gdrive(conn, drive, SyncStats())
    run_gdrive(conn, drive, SyncStats())
    assert drive.downloads == 1

    # The owner removes the password: the file's modified time changes, so it is fetched and indexed.
    drive.blobs["e1"] = make_pdf(["Plan narwhal-unlocked"])
    drive.files["e1"] = (*drive.files["e1"][:2], "2026-12-21T00:00:00Z", *drive.files["e1"][3:])
    stats = SyncStats()
    run_gdrive(conn, drive, stats)
    assert drive.downloads == 2 and stats.added == 1 and can_find(conn, who, "erin", "narwhal-unlocked")
    assert conn.execute("SELECT COUNT(*) AS n FROM connector_skips").fetchone()["n"] == 0

    # An admin can force a retry of unchanged failures; deleted files are forgotten automatically.
    drive.add_file("e2", "Other.pdf", extract.PDF, make_special_pdf("encrypted"), everyone)
    run_gdrive(conn, drive, SyncStats())
    assert forget_failures(conn, "gdrive") == 1
    run_gdrive(conn, drive, SyncStats())
    assert drive.downloads == 4
    del drive.files["e2"]
    run_gdrive(conn, drive, SyncStats())
    assert conn.execute("SELECT COUNT(*) AS n FROM connector_skips").fetchone()["n"] == 0


def test_file_that_becomes_unreadable_is_removed(conn, who, drive):
    drive.add_file("p1", "Travel policy.pdf", extract.PDF, make_pdf(["Travel policy narwhal-pdf"]), [domain("acme.test", True)])
    run_gdrive(conn, drive, SyncStats())
    assert can_find(conn, who, "erin", "narwhal-pdf")
    drive.blobs["p1"] = make_special_pdf("encrypted")
    drive.files["p1"] = (*drive.files["p1"][:2], "2026-12-20T00:00:00Z", *drive.files["p1"][3:])
    run_gdrive(conn, drive, SyncStats())
    assert not can_find(conn, who, "erin", "narwhal-pdf")  # old text is not left behind
