"""_redact_pdf: PyMuPDF search + redaction annotations."""

import shutil
import sys
import threading

import pymupdf as fitz
import pytest
from conftest import SAMPLE_LINES, make_pdf, pdf_text

from lib import errors, ocr, pii, redaction
from lib.redaction import _redact_pdf


def run(src, terms, out, cancel=None):
    return _redact_pdf(src, terms, out, cancel or threading.Event())


def test_removes_matched_text_and_keeps_the_rest(sample_pdf, tmp_path):
    out = tmp_path / "out.pdf"
    result, err = run(sample_pdf, ["Alice Smith", "SSN: 123-45-6789"], out)
    assert err is None
    assert result == {"matches": 2, "pages": 1}
    text = pdf_text(out)
    assert "Alice" not in text and "123-45-6789" not in text
    assert "John Doe" in text and "Phone" in text
    assert "Alice Smith" in pdf_text(sample_pdf), "input must not be modified"


def test_text_is_removed_not_just_covered(sample_pdf, tmp_path):
    out = tmp_path / "out.pdf"
    run(sample_pdf, ["John Doe"], out)
    doc = fitz.open(str(out))
    words = [w[4] for w in doc[0].get_text("words")]
    doc.close()
    assert "John" not in words and "Doe" not in words


def test_draws_black_box_over_match(sample_pdf, tmp_path):
    out = tmp_path / "out.pdf"
    src = fitz.open(str(sample_pdf))
    rect = src[0].search_for("John Doe")[0]
    src.close()
    run(sample_pdf, ["John Doe"], out)
    doc = fitz.open(str(out))
    try:
        boxes = black_fill_rects(doc[0])
    finally:
        doc.close()
    # The box is fitted vertically to the ink, so it sits inside the line box but
    # covers the match's full width and its vertical center
    center = fitz.Point((rect.x0 + rect.x1) / 2, (rect.y0 + rect.y1) / 2)
    box = next(b for b in boxes if center in fitz.Rect(b))
    assert box.x0 <= rect.x0 + 0.5 and box.x1 >= rect.x1 - 0.5
    assert_pixels_dark(out, box)


def test_search_is_case_insensitive(sample_pdf, tmp_path):
    out = tmp_path / "out.pdf"
    result, _ = run(sample_pdf, ["alice smith"], out)
    assert result["matches"] == 1
    assert "Alice" not in pdf_text(out)


def test_substring_match(sample_pdf, tmp_path):
    out = tmp_path / "out.pdf"
    result, _ = run(sample_pdf, ["secret"], out)
    assert result["matches"] == 1
    assert "secret123" not in pdf_text(out)


def test_counts_every_occurrence_across_pages(tmp_path):
    src = make_pdf(
        tmp_path / "multi.pdf", [["token one", "token two"], ["nothing"], ["token three"]]
    )
    out = tmp_path / "out.pdf"
    result, err = run(src, ["token"], out)
    assert err is None
    assert result == {"matches": 3, "pages": 3}
    assert "token" not in pdf_text(out)


def test_no_matches_skips_file_and_writes_nothing(sample_pdf, tmp_path):
    before = (sample_pdf.read_bytes(), sample_pdf.stat().st_mtime_ns)
    out = tmp_path / "out.pdf"
    result, err = run(sample_pdf, ["not present anywhere"], out)
    assert (result, err) == ({"matches": 0, "pages": 1, "skipped": True}, None)
    assert not out.exists()
    assert (sample_pdf.read_bytes(), sample_pdf.stat().st_mtime_ns) == before


def test_empty_terms_list_is_skipped(sample_pdf, tmp_path):
    out = tmp_path / "out.pdf"
    result, err = run(sample_pdf, [], out)
    assert (result, err) == ({"matches": 0, "pages": 1, "skipped": True}, None)
    assert not out.exists()


def test_cancelled_before_start_writes_nothing(sample_pdf, tmp_path):
    out = tmp_path / "out.pdf"
    cancel = threading.Event()
    cancel.set()
    assert run(sample_pdf, SAMPLE_LINES, out, cancel) == (None, "cancelled")
    assert not out.exists()


def test_rerun_with_changed_terms_uses_new_terms(sample_pdf, tmp_path):
    out = tmp_path / "out.pdf"
    run(sample_pdf, ["Alice Smith"], out)
    assert "Alice" not in pdf_text(out)
    run(sample_pdf, ["John Doe"], out)
    text = pdf_text(out)
    assert "Alice Smith" in text and "John" not in text


# ─── Hidden content: metadata, bookmarks, leftover objects ────────────────────


def raw_pdf_contains(path, needle):
    """True if needle appears in any object or decompressed stream of the file,
    either as plain text or hex-encoded (how PDF content streams often store text)."""
    forms = [needle, needle.encode().hex(), needle.encode().hex().upper()]
    doc = fitz.open(str(path))
    try:
        for xref in range(1, doc.xref_length()):
            blob = doc.xref_object(xref, compressed=False) or ""
            if doc.xref_is_stream(xref):
                blob += (doc.xref_stream(xref) or b"").decode("latin-1")
            if any(f in blob for f in forms):
                return True
        return False
    finally:
        doc.close()


def pdf_with_hidden_term(path, page_lines):
    make_pdf(path, [page_lines])
    doc = fitz.open(str(path))
    doc.set_metadata(
        {"title": "Alice Smith statement", "author": "Alice Smith", "keywords": "nothing"}
    )
    doc.set_xml_metadata('<x:xmpmeta xmlns:x="adobe:ns:meta/"><dc>Alice Smith</dc></x:xmpmeta>')
    doc.set_toc([[1, "Alice Smith account", 1], [1, "Summary", 1]])
    doc.saveIncr()
    doc.close()
    return path


def test_metadata_xmp_and_bookmarks_are_cleared(tmp_path):
    src = pdf_with_hidden_term(tmp_path / "m.pdf", ["Statement for Alice Smith", "Balance 42"])
    assert raw_pdf_contains(src, "Alice Smith"), "sanity check: the input does contain it"
    out = tmp_path / "out.pdf"
    result, err = run(src, ["Alice Smith"], out)
    assert err is None
    assert result == {"matches": 1, "pages": 1, "metadata_matches": 4}
    doc = fitz.open(str(out))
    assert not any(v for k, v in doc.metadata.items() if k != "format")
    assert not doc.get_xml_metadata()
    assert doc.get_toc() == []
    doc.close()
    assert "Balance 42" in pdf_text(out)
    assert not raw_pdf_contains(out, "Alice")


def test_term_only_in_metadata_still_produces_cleaned_copy(tmp_path):
    src = pdf_with_hidden_term(tmp_path / "m.pdf", ["Nothing sensitive on the page"])
    out = tmp_path / "out.pdf"
    result, err = run(src, ["alice smith"], out)  # matching is case-insensitive here too
    assert err is None and result == {"matches": 0, "pages": 1, "metadata_matches": 4}
    assert out.exists() and not raw_pdf_contains(out, "Alice")


def test_skipped_file_keeps_its_metadata_untouched(tmp_path):
    src = pdf_with_hidden_term(tmp_path / "m.pdf", ["Nothing here"])
    before = src.read_bytes()
    result, _ = run(src, ["not anywhere"], tmp_path / "out.pdf")
    assert result["skipped"] and src.read_bytes() == before


# ─── Hidden content: annotations and form field values (issue #21) ─────────────


def pdf_with_annot_and_field(path, page_lines, annot_text=None, field_value=None):
    """A PDF with a sticky-note annotation and a text form field on page 1."""
    make_pdf(path, [page_lines])
    doc = fitz.open(str(path))
    page = doc[0]
    if annot_text is not None:
        page.add_text_annot((72, 200), annot_text, icon="Note")
    if field_value is not None:
        widget = fitz.Widget()
        widget.field_name = "full_name"
        widget.field_type = fitz.PDF_WIDGET_TYPE_TEXT
        widget.field_value = field_value
        widget.rect = fitz.Rect(72, 250, 300, 270)
        widget.text_fontsize = 12
        page.add_widget(widget)
    doc.saveIncr()
    doc.close()
    return path


# ─── Embedded file attachments ───────────────────────────────────────────────


def pdf_with_attachment(path, page_lines, attachments):
    """A PDF with embedded files: attachments maps name to bytes."""
    make_pdf(path, [page_lines])
    doc = fitz.open(str(path))
    for name, data in attachments.items():
        doc.embfile_add(name, data)
    doc.saveIncr()
    doc.close()
    return path


def test_annotation_and_field_matches_produce_cleaned_copy(tmp_path):
    src = pdf_with_annot_and_field(
        tmp_path / "a.pdf",
        ["Nothing sensitive on the page"],
        annot_text="Alice Smith",
        field_value="Alice Smith",
    )
    assert raw_pdf_contains(src, "Alice Smith"), "sanity check: the input does contain it"
    out = tmp_path / "out.pdf"
    result, err = run(src, ["Alice Smith"], out)
    assert err is None
    # matches is 1 because the field value also appears as page text through
    # its appearance; annotation_matches counts the annot and the field value
    assert result == {"matches": 1, "pages": 1, "annotation_matches": 2}
    doc = fitz.open(str(out))
    assert [a.info.get("content") for a in doc[0].annots()] == []
    assert [(w.field_name, w.field_value) for w in doc[0].widgets()] == [("full_name", "")]
    doc.close()
    assert "Alice" not in pdf_text(out)
    assert not raw_pdf_contains(out, "Alice Smith")


def test_unmatched_annotation_and_field_are_kept(tmp_path):
    src = pdf_with_annot_and_field(
        tmp_path / "a.pdf",
        ["Nothing sensitive on the page"],
        annot_text="Just a reminder",
        field_value="John Doe",
    )
    before = src.read_bytes()
    out = tmp_path / "out.pdf"
    result, err = run(src, ["not anywhere"], out)
    assert err is None and result["skipped"]
    assert not out.exists()
    assert src.read_bytes() == before
    doc = fitz.open(str(src))
    assert [a.info.get("content") for a in doc[0].annots()] == ["Just a reminder"]
    assert [(w.field_name, w.field_value) for w in doc[0].widgets()] == [("full_name", "John Doe")]
    doc.close()


def test_only_the_matching_annotation_is_deleted(tmp_path):
    src = pdf_with_annot_and_field(
        tmp_path / "a.pdf", ["Nothing sensitive on the page"], annot_text="Alice Smith"
    )
    doc = fitz.open(str(src))
    doc[0].add_text_annot((72, 300), "Just a reminder", icon="Note")
    doc.saveIncr()
    doc.close()
    out = tmp_path / "out.pdf"
    result, err = run(src, ["Alice Smith"], out)
    assert err is None and result == {"matches": 0, "pages": 1, "annotation_matches": 1}
    doc = fitz.open(str(out))
    assert [a.info.get("content") for a in doc[0].annots()] == ["Just a reminder"]
    doc.close()
    assert not raw_pdf_contains(out, "Alice Smith")


def test_pii_in_annotation_triggers_cleaned_copy(tmp_path):
    src = pdf_with_annot_and_field(
        tmp_path / "a.pdf",
        ["Nothing sensitive on the page"],
        annot_text="Customer SSN 123-45-6789",
    )
    out = tmp_path / "out.pdf"
    result, err = _redact_pdf(src, [], out, threading.Event(), (pii.SSN,))
    assert err is None
    # Like metadata_matches, annotation_matches counts terms only; the PII
    # hit is recorded in pii, and the annotation is still deleted
    assert result == {"matches": 0, "pages": 1, "pii": {pii.SSN: 1}}
    doc = fitz.open(str(out))
    assert [a.info.get("content") for a in doc[0].annots()] == []
    doc.close()
    assert not raw_pdf_contains(out, "123-45-6789")


def test_term_only_in_attachment_is_removed_and_copy_produced(tmp_path):
    src = pdf_with_attachment(
        tmp_path / "a.pdf",
        ["Nothing sensitive on the page"],
        {
            "notes.txt": b"Meeting notes for Alice Smith",
            "clean.txt": b"Nothing sensitive here",
        },
    )
    out = tmp_path / "out.pdf"
    result, err = run(src, ["alice smith"], out)
    assert err is None
    assert result == {
        "matches": 0,
        "pages": 1,
        "attachment_matches": 1,
        "removed_attachments": ["notes.txt"],
    }
    assert out.exists()
    doc = fitz.open(str(out))
    assert doc.embfile_names() == ["clean.txt"]
    doc.close()
    assert not raw_pdf_contains(out, "Alice")
    doc = fitz.open(str(src))
    assert doc.embfile_names() == ["notes.txt", "clean.txt"]
    doc.close()


def test_matching_attachment_removed_alongside_page_match(tmp_path):
    src = pdf_with_attachment(
        tmp_path / "a.pdf",
        ["Statement for Alice Smith"],
        {"notes.txt": b"Alice Smith again"},
    )
    out = tmp_path / "out.pdf"
    result, err = run(src, ["Alice Smith"], out)
    assert err is None
    assert result == {
        "matches": 1,
        "pages": 1,
        "attachment_matches": 1,
        "removed_attachments": ["notes.txt"],
    }
    assert "Alice" not in pdf_text(out)
    assert not raw_pdf_contains(out, "Alice")


def test_attachment_with_no_match_is_kept(tmp_path):
    src = pdf_with_attachment(
        tmp_path / "a.pdf",
        ["Nothing sensitive on the page"],
        {"notes.txt": b"Nothing sensitive here"},
    )
    out = tmp_path / "out.pdf"
    result, err = run(src, ["not anywhere"], out)
    assert (result, err) == ({"matches": 0, "pages": 1, "skipped": True}, None)
    assert not out.exists()
    doc = fitz.open(str(src))
    assert doc.embfile_names() == ["notes.txt"]
    doc.close()


def test_binary_attachment_bytes_are_searched(tmp_path):
    src = pdf_with_attachment(
        tmp_path / "a.pdf",
        ["Nothing sensitive on the page"],
        {"data.bin": b"\x00\x01\x02Alice Smith\xff\xfe"},
    )
    out = tmp_path / "out.pdf"
    result, err = run(src, ["alice smith"], out)
    assert err is None
    assert result["removed_attachments"] == ["data.bin"]
    assert not raw_pdf_contains(out, "Alice")


def test_pii_only_in_attachment_triggers_cleaned_copy(tmp_path):
    src = pdf_with_attachment(
        tmp_path / "a.pdf",
        ["Nothing sensitive on the page"],
        {"notes.txt": b"Call 555-123-4567 for details"},
    )
    out = tmp_path / "out.pdf"
    result, err = _redact_pdf(src, [], out, threading.Event(), (pii.PHONE,))
    assert err is None
    assert result == {
        "matches": 0,
        "pages": 1,
        "removed_attachments": ["notes.txt"],
        "pii": {pii.PHONE: 1},
    }
    assert out.exists()
    assert not raw_pdf_contains(out, "555-123-4567")


def test_removed_attachment_is_named_in_result_summary(tmp_path, caplog):
    import logging

    from lib.redaction import _redact_file

    src = pdf_with_attachment(
        tmp_path / "a.pdf",
        ["Nothing sensitive on the page"],
        {"notes.txt": b"Meeting notes for Alice Smith"},
    )
    out = tmp_path / "a_redacted.pdf"
    with caplog.at_level(logging.INFO, logger="docucloak"):
        info = _redact_file(src, out, ["Alice Smith"], threading.Event())
    assert info["error"] is None and info["path"] == str(out)
    assert "removed attachment(s): notes.txt" in caplog.text


def test_redacted_text_cannot_be_recovered_from_file(sample_pdf, tmp_path):
    out = tmp_path / "out.pdf"
    run(sample_pdf, ["123-45-6789", "John Doe"], out)
    assert raw_pdf_contains(sample_pdf, "123-45-6789"), "sanity check: the input does contain it"
    assert not raw_pdf_contains(out, "123-45-6789")
    assert not raw_pdf_contains(out, "John Doe")


# ─── Scanned pages (no text layer) are OCR'd ───────────────────────────────────


def scanned_pdf(path, lines, rotate=0):
    """A PDF whose page is only an image of the text, like a scanner produces."""
    path.parent.mkdir(parents=True, exist_ok=True)
    src = fitz.open()
    page = src.new_page()
    for i, line in enumerate(lines):
        page.insert_text((72, 100 + 40 * i), line, fontsize=18)
    pix = page.get_pixmap(dpi=200)
    doc = fitz.open()
    scan = doc.new_page(width=page.rect.width, height=page.rect.height)
    scan.insert_image(scan.rect, pixmap=pix)
    if rotate:
        scan.set_rotation(rotate)
    doc.save(str(path))
    return path


def dark_fraction(path, rect, page_no=0):
    doc = fitz.open(str(path))
    pix = doc[page_no].get_pixmap(clip=rect, dpi=72)
    doc.close()
    s = pix.samples
    return sum(1 for i in range(0, len(s), pix.n) if s[i] < 40) / (pix.width * pix.height)


@pytest.fixture
def fake_page_ocr(monkeypatch):
    """Stub OCR returning one word box, given in OCR pixel coordinates."""
    import pytesseract

    calls = []

    def fake(img, output_type=None, **kw):
        calls.append(img.size)
        scale = ocr.OCR_DPI / 72
        x, y, w, h = (100 * scale, 200 * scale, 150 * scale, 30 * scale)
        return {
            "text": ["Alice", "Smith", "Balance"],
            "left": [x, x + w + 10, x],
            "top": [y, y, y + 100],
            "width": [w, w, w],
            "height": [h, h, h],
            "block_num": [1, 1, 1],
            "par_num": [1, 1, 1],
            "line_num": [1, 1, 2],
        }

    monkeypatch.setattr(pytesseract, "image_to_data", fake)
    return calls


def test_scanned_page_is_ocrd_and_box_lands_on_the_words(tmp_path, fake_page_ocr):
    src = scanned_pdf(tmp_path / "scan.pdf", ["x"])
    out = tmp_path / "out.pdf"
    result, err = run(src, ["Alice Smith"], out)
    assert err is None and result == {"matches": 1, "pages": 1, "ocr_pages": 1}
    assert len(fake_page_ocr) == 1
    assert dark_fraction(out, fitz.Rect(105, 205, 245, 225)) > 0.9  # "Alice"
    assert dark_fraction(out, fitz.Rect(265, 205, 405, 225)) > 0.9  # "Smith"
    assert dark_fraction(out, fitz.Rect(105, 305, 245, 325)) < 0.1  # "Balance" untouched


def test_pages_with_text_are_not_ocrd(sample_pdf, tmp_path, fake_page_ocr):
    run(sample_pdf, ["John Doe"], tmp_path / "out.pdf")
    assert fake_page_ocr == []


def test_blank_page_without_images_is_not_ocrd(tmp_path, fake_page_ocr):
    make_pdf(tmp_path / "blank.pdf", [[]])
    result, _ = run(tmp_path / "blank.pdf", ["Alice"], tmp_path / "out.pdf")
    assert fake_page_ocr == [] and result["skipped"]


def test_scanned_page_without_pytesseract_is_an_error_not_a_skip(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "pytesseract", None)
    src = scanned_pdf(tmp_path / "scan.pdf", ["Alice Smith"])
    out = tmp_path / "out.pdf"
    result, err = run(src, ["Alice Smith"], out)
    assert result is None and err == errors.MSG_NEEDS_TESSERACT
    assert not out.exists()


def test_cancel_during_ocr(tmp_path, monkeypatch):
    import pytesseract

    cancel = threading.Event()
    monkeypatch.setattr(
        pytesseract,
        "image_to_data",
        lambda img, output_type=None, **kw: (
            cancel.set(),
            {"text": ["a"], "left": [0], "top": [0], "width": [1], "height": [1]},
        )[1],
    )
    out = tmp_path / "out.pdf"
    assert run(scanned_pdf(tmp_path / "s.pdf", ["x"]), ["a"], out, cancel) == (None, "cancelled")
    assert not out.exists()


needs_tesseract = pytest.mark.skipif(
    not shutil.which("tesseract"), reason="tesseract binary not installed"
)


def ocr_pdf(path):
    import pytesseract
    from PIL import Image

    doc = fitz.open(str(path))
    pix = doc[0].get_pixmap(dpi=300)
    doc.close()
    return pytesseract.image_to_string(Image.frombytes("RGB", (pix.width, pix.height), pix.samples))


@needs_tesseract
@pytest.mark.parametrize("rotate", [0, 90])
def test_real_ocr_redacts_scanned_pdf(tmp_path, rotate):
    lines = ["Statement for Alice Smith", "SSN 123-45-6789", "Balance due 42.00"]
    src = scanned_pdf(tmp_path / "scan.pdf", lines, rotate=rotate)
    assert "Alice Smith" in ocr_pdf(src), "sanity check: OCR reads the input"
    out = tmp_path / "out.pdf"
    result, err = run(src, ["Alice Smith", "123-45-6789"], out)
    assert err is None and result["matches"] == 2 and result["ocr_pages"] == 1
    text = ocr_pdf(out)
    assert "Alice" not in text and "Smith" not in text and "6789" not in text
    assert "Balance due" in text


@needs_tesseract
def test_real_ocr_scanned_image_pixels_are_removed_not_covered(tmp_path):
    """The black box must not just sit on top: the embedded image itself is changed."""
    import io

    import pytesseract
    from PIL import Image

    src = scanned_pdf(tmp_path / "scan.pdf", ["Statement for Alice Smith", "Balance due 42.00"])
    out = tmp_path / "out.pdf"
    run(src, ["Alice Smith"], out)
    doc = fitz.open(str(out))
    images = [doc.extract_image(xref)["image"] for xref, *_ in doc[0].get_images(full=True)]
    doc.close()
    assert images
    for data in images:
        text = pytesseract.image_to_string(Image.open(io.BytesIO(data)))
        assert "Alice" not in text and "Smith" not in text


# ─── Embedded images on text pages are OCR'd (issue #26) ─────────────────────
# _page_needs_ocr is False for a page with a readable text layer, so an image
# embedded in it (a scanned signature, a stamp, a pasted screenshot of text)
# was never searched. Embedded images above the size threshold now get their
# own OCR pass, with matches mapped back through the placement transform.


def word_image(word, width=400, height=100):
    """PNG bytes of a word drawn as pixels, like a pasted screenshot of text."""
    import io

    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGB", (width, height), "white")
    ImageDraw.Draw(img).text((20, 25), word, fill="black", font=ImageFont.load_default(size=40))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def text_page_with_images(path, lines, images):
    """A PDF with a text layer plus embedded images: (rect, png bytes) each."""
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    y = 72
    for line in lines:
        page.insert_text((72, y), line, fontsize=12)
        y += 30
    for rect, data in images:
        page.insert_image(fitz.Rect(*rect), stream=data)
    doc.save(str(path))
    doc.close()
    return path


@pytest.fixture
def fake_embedded_ocr(monkeypatch):
    """Stub OCR returning one word box, in the embedded image's pixel coordinates."""
    import pytesseract

    calls = []

    def fake(img, output_type=None, **kw):
        calls.append(img.size)
        return {
            "text": ["SECRET"],
            "left": [20],
            "top": [20],
            "width": [240],
            "height": [40],
            "block_num": [1],
            "par_num": [1],
            "line_num": [1],
        }

    monkeypatch.setattr(pytesseract, "image_to_data", fake)
    return calls


def test_term_only_in_embedded_image_is_redacted(tmp_path, fake_embedded_ocr):
    src = text_page_with_images(
        tmp_path / "in.pdf",
        ["Regular text on this page"],
        [((72, 150, 472, 250), word_image("SECRET"))],
    )
    out = tmp_path / "out.pdf"
    result, err = run(src, ["SECRET"], out)
    assert err is None and result == {"matches": 1, "pages": 1, "images_ocr": 1}
    assert fake_embedded_ocr == [(400, 100)]
    # The black box covers the word's box mapped through the placement rect
    assert dark_fraction(out, fitz.Rect(110, 175, 300, 205)) > 0.9
    assert dark_fraction(out, fitz.Rect(340, 170, 460, 205)) < 0.1
    assert "Regular text on this page" in pdf_text(out)


def test_tiny_embedded_image_is_skipped(tmp_path, fake_embedded_ocr):
    src = text_page_with_images(
        tmp_path / "in.pdf",
        ["Regular text on this page"],
        [((72, 300, 82, 310), word_image("SECRET", width=10, height=10))],
    )
    out = tmp_path / "out.pdf"
    result, err = run(src, ["SECRET"], out)
    assert err is None and result == {"matches": 0, "pages": 1, "skipped": True}
    assert fake_embedded_ocr == [], "no OCR pass for an icon-sized image"
    assert not out.exists()


def test_each_embedded_image_is_ocrd_and_counted(tmp_path, fake_embedded_ocr):
    src = text_page_with_images(
        tmp_path / "in.pdf",
        ["Regular text on this page"],
        [
            ((72, 150, 472, 250), word_image("SECRET")),
            ((72, 300, 372, 400), word_image("SECRET", width=300, height=80)),
        ],
    )
    out = tmp_path / "out.pdf"
    result, err = run(src, ["SECRET"], out)
    assert err is None
    assert result == {"matches": 2, "pages": 1, "images_ocr": 2}
    assert len(fake_embedded_ocr) == 2
    assert dark_fraction(out, fitz.Rect(110, 175, 300, 205)) > 0.9
    assert dark_fraction(out, fitz.Rect(110, 325, 300, 355)) > 0.9


def test_same_image_placed_twice_is_ocrd_once(tmp_path, fake_embedded_ocr):
    data = word_image("SECRET")
    src = text_page_with_images(
        tmp_path / "in.pdf",
        ["Regular text on this page"],
        [((72, 150, 472, 250), data), ((72, 300, 472, 400), data)],
    )
    out = tmp_path / "out.pdf"
    result, err = run(src, ["SECRET"], out)
    assert err is None
    assert result == {"matches": 2, "pages": 1, "images_ocr": 1}
    assert len(fake_embedded_ocr) == 1, "one OCR pass however many placements"
    assert dark_fraction(out, fitz.Rect(110, 175, 300, 205)) > 0.9
    assert dark_fraction(out, fitz.Rect(110, 325, 300, 355)) > 0.9


def test_text_page_without_embedded_images_reports_nothing_ocrd(
    sample_pdf, tmp_path, fake_embedded_ocr
):
    out = tmp_path / "out.pdf"
    result, err = run(sample_pdf, ["John Doe"], out)
    assert err is None and result == {"matches": 1, "pages": 1}
    assert fake_embedded_ocr == []


@needs_tesseract
def test_real_ocr_redacts_embedded_image(tmp_path):
    src = text_page_with_images(
        tmp_path / "in.pdf",
        ["Regular text on this page", "Balance due 42.00"],
        [((72, 150, 472, 250), word_image("SECRET"))],
    )
    assert "SECRET" in ocr_pdf(src), "sanity check: OCR reads the embedded image"
    out = tmp_path / "out.pdf"
    result, err = run(src, ["SECRET"], out)
    assert err is None and result == {"matches": 1, "pages": 1, "images_ocr": 1}
    text = ocr_pdf(out)
    assert "SECRET" not in text
    assert "Regular text" in text and "Balance due" in text


@needs_tesseract
def test_real_ocr_finds_pii_in_embedded_image(tmp_path):
    from lib import pii

    src = text_page_with_images(
        tmp_path / "in.pdf",
        ["Regular text on this page"],
        [((72, 150, 472, 250), word_image("123-45-6789"))],
    )
    out = tmp_path / "out.pdf"
    result, err = _redact_pdf(src, [], out, threading.Event(), pii_kinds=(pii.SSN,))
    assert err is None and result["images_ocr"] == 1 and result["matches"] >= 1
    assert "6789" not in ocr_pdf(out)


# ─── Unreadable text layers (fonts without a character map) ────────────────────
# Real case: a statement whose fonts were embedded without a character map. The
# page shows normal text, but extraction returns control codes, so search found
# nothing and the file was reported "no matches" with every term still visible.


def unreadable_text_pdf(path, lines):
    """Text drawn with a real font whose character map (ToUnicode) is removed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    page = doc.new_page()
    page.insert_font(fontname="F0", fontbuffer=fitz.Font("cjk").buffer)
    for i, line in enumerate(lines):
        page.insert_text((72, 100 + 40 * i), line, fontname="F0", fontsize=18)
    for xref in range(1, doc.xref_length()):
        if doc.xref_get_key(xref, "ToUnicode")[0] != "null":
            doc.xref_set_key(xref, "ToUnicode", "null")
    doc.save(str(path))
    return path


@pytest.mark.parametrize(
    "text, unreadable",
    [
        ("Statement for Alice Smith, balance 42.00", False),
        ("", False),
        ("   \n\t ", False),
        ("\x01\x02\x03\x04 abc", True),  # mostly control codes
        ("��� ok", True),  # replacement characters
        ("a" * 99 + "\x01", False),  # 1% is tolerated
        ("Résumé — naïve café 東京 ­", False),  # accents, CJK, soft hyphen are real text
    ],
)
def test_text_layer_unreadable(text, unreadable):
    assert redaction._text_layer_unreadable(text) is unreadable


def test_which_pages_need_ocr(tmp_path):
    good = fitz.open(str(make_pdf(tmp_path / "good.pdf", [["Alice Smith"]])))[0]
    assert redaction._page_needs_ocr(good) is False
    garbled = fitz.open(str(unreadable_text_pdf(tmp_path / "bad.pdf", ["Alice Smith"])))[0]
    assert redaction._page_needs_ocr(garbled) is True
    scan = fitz.open(str(scanned_pdf(tmp_path / "scan.pdf", ["Alice Smith"])))[0]
    assert redaction._page_needs_ocr(scan) is True
    doc = fitz.open()
    blank = doc.new_page()
    assert redaction._page_needs_ocr(blank) is False, "nothing drawn: no OCR needed"
    outlines = doc.new_page()
    outlines.draw_rect(
        fitz.Rect(72, 72, 300, 100), fill=(0, 0, 0)
    )  # e.g. text converted to outlines
    assert redaction._page_needs_ocr(outlines) is True


def test_unreadable_text_pdf_is_surveyed_as_needing_ocr(tmp_path):
    from lib import scheduler

    sv = scheduler._survey_file(unreadable_text_pdf(tmp_path / "bad.pdf", ["Alice Smith"]), 5)
    assert sv["kind"] == "scanned PDF" and sv["scan_pages"] == [0]


def test_unreadable_text_page_is_ocrd(tmp_path, fake_page_ocr):
    src = unreadable_text_pdf(tmp_path / "bad.pdf", ["x"])
    out = tmp_path / "out.pdf"
    result, err = run(src, ["Alice Smith"], out)
    assert err is None and result == {"matches": 1, "pages": 1, "ocr_pages": 1}
    assert len(fake_page_ocr) == 1
    assert dark_fraction(out, fitz.Rect(105, 205, 245, 225)) > 0.9


@needs_tesseract
def test_real_ocr_redacts_text_with_no_character_map(tmp_path):
    src = unreadable_text_pdf(
        tmp_path / "bad.pdf", ["Statement for Alice Smith", "Account 123-45-6789 balance due"]
    )
    assert not fitz.open(str(src))[0].search_for("Alice Smith"), (
        "sanity check: text search is blind here"
    )
    assert "Alice Smith" in ocr_pdf(src), "sanity check: the words are visible"
    out = tmp_path / "out.pdf"
    result, err = run(src, ["Alice Smith", "123-45-6789"], out)
    assert err is None and result["matches"] == 2 and result["ocr_pages"] == 1
    text = ocr_pdf(out)
    assert "Alice" not in text and "6789" not in text
    assert "balance due" in text


@needs_tesseract
def test_real_ocr_finds_pii_in_text_with_no_character_map(tmp_path):
    """PII detection reads the text layer too, so unreadable pages need OCR for it as well."""
    from lib import pii

    src = unreadable_text_pdf(
        tmp_path / "bad.pdf", ["Customer SSN 123-45-6789", "Balance due 42.00"]
    )
    out = tmp_path / "out.pdf"
    result, err = _redact_pdf(src, [], out, threading.Event(), pii_kinds=(pii.SSN,))
    assert err is None and result["ocr_pages"] == 1 and result["matches"] >= 1
    text = ocr_pdf(out)
    assert "6789" not in text and "Balance due" in text


# ─── Tightly leaded lines (issue #24) ───
# search_for returns the needle's full line box. When lines are leaded tighter
# than that box, the neighboring line's character boxes overlap it, and
# apply_redactions deletes those characters too. The redaction rect is fitted
# vertically to the needle's ink; the removal test guards against shrinking
# boxes too far, and genuine ink overlap fails closed.


def make_tight_pdf(path, lines, fontsize=14, pitch=16.6, x=36, y0=50):
    """Create a one-page PDF whose lines are leaded tighter than the line box."""
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    y = y0
    for line in lines:
        page.insert_text((x, y), line, fontsize=fontsize)
        y += pitch
    doc.save(str(path))
    doc.close()
    return path


def word_rects(path, text):
    """Boxes of the words of text (their characters' own boxes, not the line box)."""
    doc = fitz.open(str(path))
    try:
        wanted = set(text.split())
        return [fitz.Rect(w[:4]) for w in doc[0].get_text("words") if w[4] in wanted]
    finally:
        doc.close()


def line_rect(path, needle):
    """Line box of the line containing needle in the given document."""
    doc = fitz.open(str(path))
    try:
        return fitz.Rect(doc[0].search_for(needle)[0])
    finally:
        doc.close()


def black_fill_rects(page):
    rects = []
    for drawing in page.get_drawings():
        fill = drawing.get("fill")
        if fill and max(fill) < 0.1 and drawing["rect"].width > 3:
            rects.append(drawing["rect"])
    return rects


def fill_over(path, rect):
    """The black fill that sits over the middle of rect (a match's line box)."""
    doc = fitz.open(str(path))
    try:
        boxes = black_fill_rects(doc[0])
    finally:
        doc.close()
    center = fitz.Point((rect.x0 + rect.x1) / 2, (rect.y0 + rect.y1) / 2)
    return next(fitz.Rect(b) for b in boxes if center in fitz.Rect(b))


def assert_pixels_dark(path, clip):
    # Sample the interior: the drawn box's outer pixel rows anti-alias at 72dpi.
    # Rect + tuple adds coordinates, so build the inset rect explicitly
    # (RUF005's suggested unpacking would produce a plain tuple instead).
    interior = fitz.Rect(clip.x0 + 1.5, clip.y0 + 1.5, clip.x1 - 1.5, clip.y1 - 1.5)
    doc = fitz.open(str(path))
    try:
        pix = doc[0].get_pixmap(clip=interior)
    finally:
        doc.close()
    samples = pix.samples
    dark = sum(1 for i in range(0, len(samples), pix.n) if samples[i] < 40)
    assert dark / (pix.width * pix.height) > 0.9


def test_tight_leading_keeps_heading_below(tmp_path):
    src = make_tight_pdf(tmp_path / "in.pdf", ["Policy Number: 0000-00-0000", "Coverage Period:"])
    heading = word_rects(src, "Coverage Period:")
    out = tmp_path / "out.pdf"
    run(src, ["0000-00-0000"], out)
    text = pdf_text(out)
    assert "0000-00-0000" not in text
    assert "Coverage Period:" in text
    doc = fitz.open(str(out))
    try:
        boxes = black_fill_rects(doc[0])
    finally:
        doc.close()
    assert not any(fitz.Rect(b).intersects(h) for b in boxes for h in heading), (
        "fill must not overlap the heading"
    )


def test_tight_leading_keeps_line_above_phone_pii(tmp_path):
    line_above = "Your rate depends on driving history and vehicle usage."
    src = make_tight_pdf(
        tmp_path / "in.pdf",
        [line_above, "Questions? Call 555-123-4567 for a review."],
    )
    above = word_rects(src, "driving history")
    out = tmp_path / "out.pdf"
    result, err = _redact_pdf(src, [], out, threading.Event(), (pii.PHONE,))
    assert err is None
    assert result["matches"] == 1
    text = pdf_text(out)
    assert "555-123-4567" not in text
    assert line_above in text
    doc = fitz.open(str(out))
    try:
        boxes = black_fill_rects(doc[0])
    finally:
        doc.close()
    assert not any(fitz.Rect(b).intersects(a) for b in boxes for a in above), (
        "fill must not overlap the line above"
    )


def test_tight_leading_descender_needle_keeps_neighbor_line(tmp_path):
    """Descenders reach below the next line's character boxes. Only a thin strip of
    the needle's own boxes is cut, so the next line's characters survive."""
    src = make_tight_pdf(tmp_path / "in.pdf", ["gypsy-5500", "Coverage Period:"])
    out = tmp_path / "out.pdf"
    result, err = run(src, ["gypsy-5500"], out)
    assert err is None
    assert result["matches"] == 1
    text = pdf_text(out)
    assert "gypsy-5500" not in text
    assert "Coverage Period:" in text


def test_tight_body_text_keeps_every_neighbor_character(tmp_path):
    """Normal small body text leaded just above the font size (issue #29): the
    neighboring lines' character boxes reach into the needle's line, but removing
    the needle must neither fail nor delete a character that was not selected."""
    lines = [
        "Policy Number: 0000-00-0000",
        "Coverage Period: 01/01/2027 to 07/01/2027",
        "Insured vehicle and the listed drivers",
    ]
    src = make_tight_pdf(tmp_path / "in.pdf", lines, fontsize=10, pitch=11.5)
    before = pdf_text(src)
    out = tmp_path / "out.pdf"
    for needle in ("0000-00-0000", "Coverage", "the", "Insured"):
        if out.exists():
            out.unlink()
        _, err = run(src, [needle], out)
        assert err is None, needle
        after = pdf_text(out)
        assert needle not in after
        kept = before.replace(needle, "")
        assert sorted(after.replace("\n", "").replace(" ", "")) == sorted(
            kept.replace("\n", "").replace(" ", "")
        ), needle


def test_tight_leading_still_removes_selected_text(tmp_path):
    """The #24 fix must not shrink boxes so far that selected ink survives.

    Removal proof, not just cover proof: dark pixels only show the box hides
    the spot; the needle must also be gone from the text layer, the decoded
    content streams, annotations and metadata, so no source content survives
    underneath. The fixture uses WinAnsi-encoded ASCII, so the needle appears
    as plain bytes in a decoded stream if any text operator kept it.
    """
    src = make_tight_pdf(tmp_path / "in.pdf", ["Policy Number: 0000-00-0000", "Coverage Period:"])
    needle = line_rect(src, "0000-00-0000")
    out = tmp_path / "out.pdf"
    run(src, ["0000-00-0000"], out)
    assert "0000-00-0000" not in pdf_text(out)
    doc = fitz.open(str(out))
    try:
        words = [w[4] for w in doc[0].get_text("words")]
        for page in doc:
            for xref in page.get_contents():
                assert b"0000-00-0000" not in doc.xref_stream(xref), (
                    "needle survives in a decoded content stream"
                )
            assert page.first_annot is None, "redaction annotations must be consumed"
            assert page.first_widget is None
        assert doc.xref_xml_metadata() == 0, "XMP metadata must be dropped"
        info_fields = {k: v for k, v in doc.metadata.items() if k != "format"}
        assert not any(info_fields.values()), "document info metadata must be cleared"
    finally:
        doc.close()
    assert "0000-00-0000" not in words
    assert_pixels_dark(
        out, fill_over(out, needle)
    )  # covers the spot; the checks above prove removal


def test_overlapping_ink_fails_closed_and_writes_nothing(tmp_path):
    """Lines leaded so tight that neighbor ink sits in the needle's rows."""
    src = make_tight_pdf(tmp_path / "in.pdf", ["Policy 0000-00-0000", "Coverage Period:"], pitch=9)
    out = tmp_path / "out.pdf"
    result, err = run(src, ["0000-00-0000"], out)
    assert result is None
    assert err is not None and "Page 1" in err and "0000" not in err
    assert not out.exists()
    assert not list(tmp_path.glob(".*.tmp"))


def test_failed_run_keeps_previous_output(tmp_path):
    from lib.redaction import _redact_file

    src = make_tight_pdf(tmp_path / "in.pdf", ["Policy 0000-00-0000", "Coverage Period:"], pitch=9)
    out = tmp_path / "in_redacted.pdf"
    out.write_bytes(b"previous good output")
    info = _redact_file(src, out, ["0000-00-0000"], threading.Event())
    assert info["error"] and info["path"] is None
    assert out.read_bytes() == b"previous good output"


def test_no_match_still_removes_previous_output(tmp_path):
    from lib.redaction import _redact_file

    src = make_tight_pdf(tmp_path / "in.pdf", ["Policy 0000-00-0000", "Coverage Period:"])
    out = tmp_path / "in_redacted.pdf"
    out.write_bytes(b"stale")
    info = _redact_file(src, out, ["not in the file"], threading.Event())
    assert info["result"]["skipped"] is True
    assert not out.exists()
