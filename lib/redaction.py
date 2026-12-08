"""Search and redact PDFs and images, including scanned pages handled by OCR."""

import os
import unicodedata
from pathlib import Path

# ─── Redaction logic ───────────────────────────────────────────────────────────
import pymupdf as fitz
from PIL import Image, ImageDraw

from . import pii, tesseract
from .logging_setup import logger

SUPPORTED_EXTS = {".pdf", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp"}

OCR_DPI = 300  # resolution scanned PDF pages are rendered at for OCR
OCR_TIMEOUT = 300  # seconds before Tesseract is abandoned on one page or image

# Embedded images smaller than this on either side (in stored pixels) are not
# OCR'd: icons, bullets and separators carry no searchable text, and each
# image costs an OCR pass, so the cost should stay proportional to the search.
MIN_EMBEDDED_IMAGE_DIMENSION = 40


class RedactionError(Exception):
    """A file that cannot be redacted. Reported as an error, never as a skip."""


# Shown to the user in the results list; technical details go to the server log
MSG_PROTECTED = "This PDF is password-protected. Remove the password and try again."
MSG_UNREADABLE_PDF = "This file couldn't be opened. It may be damaged or not a real PDF."
MSG_UNREADABLE_IMAGE = "This image couldn't be opened. It may be damaged."
MSG_NEEDS_TESSERACT = "Reading text in scanned pages and images needs Tesseract. Install it with: brew install tesseract"
MSG_OCR_TIMEOUT = "Reading the text in this file took too long, so it was stopped."
MSG_CRASHED = "This file couldn't be processed. It may be damaged."
MSG_OVERLAP = (
    "Page {page}: a selected term sits too close to neighboring text to remove without "
    "damaging it, so nothing was saved for this file. Any earlier output was left as it was."
)
MSG_UNEXPECTED = "Something went wrong with this file. Details are in the server log."


def _fit_box_to_ink(gray, box, text):
    """Correct an OCR word box against the glyphs actually drawn on the image.

    Tesseract's word boxes are estimates and can leave out a character: with a
    repeated narrow glyph ("11530") it placed the first "1" on top of the second,
    and the redaction left the first digit visible. Count the glyphs (runs of
    dark columns) inside the box; if there are fewer than the characters
    Tesseract read, take in the nearest glyphs just outside it (at most about
    half an em away, and at most two). Then add a small margin for anti-aliased edges. Erring
    toward a little extra black is the safe direction for redaction.
    Returns (x, y, w, h) in image pixels.
    """
    x, y, w, h = (round(v) for v in box)
    if h > w and len("".join(text.split())) > 1:
        # Vertical text (for example a page rotated 90°): measure along the
        # word's own direction by working on the image flipped on its diagonal
        from PIL import Image

        fx, fy, fw, fh = _fit_box_to_ink(
            gray.transpose(Image.Transpose.TRANSPOSE), (y, x, h, w), text
        )
        return (fy, fx, fh, fw)
    # How far a missing glyph may sit outside the box: about half an em (letters in
    # a word are closer than that), and capitals/digits are about 0.7 em tall
    reach = max(2, int(0.7 * h))
    slack = max(1, int(0.25 * h))  # Tesseract's top/bottom are estimates too
    # Look a full glyph beyond the gap allowance, so a glyph near the edge is measured whole
    left, right = max(0, x - reach - h), min(gray.width, x + w + reach + h)
    top, bottom = max(0, y - slack), min(gray.height, y + h + slack)
    margin = max(1, round(0.08 * h))
    if right > left and bottom > top:
        width, rows = right - left, bottom - top
        pixels = list(gray.crop((left, top, right, bottom)).getdata())
        background = sorted(pixels)[len(pixels) // 2]
        limit = min(160, background - 60)
        dark = [any(pixels[r * width + c] < limit for r in range(rows)) for c in range(width)]
        runs, start = [], None
        for c, is_dark in enumerate([*dark, False]):
            if is_dark and start is None:
                start = c
            elif not is_dark and start is not None:
                runs.append((left + start, left + c - 1))
                start = None
        x0, x1 = x, x + w
        inside = [r for r in runs if r[1] >= x0 and r[0] < x1]
        before = [r for r in runs if r[1] < x0]  # nearest is last
        after = [r for r in runs if r[0] >= x1]  # nearest is first
        # At most 2 glyphs: enough for a misplaced character, and touching letters
        # (which look like fewer glyphs) can't make the box spread along the line
        missing = min(2, len("".join(text.split())) - len(inside))
        while missing > 0:
            options = []
            if before and x0 - before[-1][1] <= reach:
                options.append((x0 - before[-1][1], "before"))
            if after and after[0][0] - x1 <= reach:
                options.append((after[0][0] - x1, "after"))
            if not options:
                break
            if min(options)[1] == "before":
                x0 = before.pop()[0]
            else:
                x1 = after.pop(0)[1] + 1
            missing -= 1
        # Cover the full extent of the glyphs now inside the box, never shrinking it
        for r0, r1 in [r for r in runs if r[1] >= x0 and r[0] < x1]:
            x0, x1 = min(x0, r0), max(x1, r1 + 1)
        ink_rows = [
            r
            for r in range(rows)
            if any(
                pixels[r * width + c] < limit
                for c in range(max(0, x0 - left), min(width, x1 - left))
            )
        ]
        y0, y1 = y, y + h
        if ink_rows:
            y0, y1 = min(y0, top + ink_rows[0]), max(y1, top + ink_rows[-1] + 1)
        x, y, w, h = x0, y0, x1 - x0, y1 - y0
    return (x - margin, y - margin, w + 2 * margin, h + 2 * margin)


def _ink_limit(gray):
    """Gray level below which a pixel counts as ink (same rule as _fit_box_to_ink)."""
    hist = gray.histogram()
    half, seen, background = gray.width * gray.height / 2, 0, 255
    for level, count in enumerate(hist):
        seen += count
        if seen >= half:
            background = level
            break
    return min(160, background - 60)


def _covers_neighbor_ink(gray, limit, box, others):
    """True if the fitted box lies over ink that belongs to another OCR line.

    others are the original OCR boxes (x, y, w, h) of words on other lines. Where
    the fitted box overlaps one of them and the pixels there are dark, painting
    the box would blank that neighbor's text.
    """
    bx, by, bw, bh = box
    for ox, oy, ow, oh in others:
        x0, y0 = max(bx, ox, 0), max(by, oy, 0)
        x1, y1 = min(bx + bw, ox + ow, gray.width), min(by + bh, oy + oh, gray.height)
        if x1 > x0 and y1 > y0 and gray.crop((x0, y0, x1, y1)).getextrema()[0] < limit:
            return True
    return False


def _ocr_matches(img, terms: list[str], cancel_event, pii_kinds=(), page=1):
    """OCR a PIL image and find every term and PII occurrence.

    Words are joined per OCR line, so multi-word terms ("Alice Smith") match
    across word boxes. Returns (matches, pii_counts): each match is
    (label, [(x, y, w, h), ...]) where label is ('term', term_no) or
    ('pii', kind), and pii_counts maps kind to the number of detected values.
    Returns None if cancelled. Raises RedactionError (naming page) if a fitted box
    would cover the ink of a neighboring line, so nothing is saved for the file.
    """
    import pytesseract

    tesseract_path = tesseract._find_tesseract()
    if tesseract_path:
        pytesseract.pytesseract.tesseract_cmd = tesseract_path
    try:
        data = pytesseract.image_to_data(
            img, output_type=pytesseract.Output.DICT, timeout=OCR_TIMEOUT
        )
    except pytesseract.TesseractNotFoundError as e:
        logger.error("Tesseract not found: %s", e)
        raise RedactionError(MSG_NEEDS_TESSERACT) from e
    except RuntimeError as e:
        if "timeout" in str(e).lower():
            logger.warning("OCR gave up after %ds", OCR_TIMEOUT)
            raise RedactionError(MSG_OCR_TIMEOUT) from e
        raise
    n = len(data["text"])
    lines = {}
    for i in range(n):
        if data["text"][i].strip():
            key = tuple(data.get(k, [0] * n)[i] for k in ("block_num", "par_num", "line_num"))
            lines.setdefault(key, []).append(i)
    found = []
    pii_counts = {}
    fitted, grayscale = {}, []

    def word_box(i):
        """The word's box, corrected against the drawn glyphs (computed once per word)."""
        if i not in fitted:
            box = (data["left"][i], data["top"][i], data["width"][i], data["height"][i])
            if box[2] <= 0 or box[3] <= 0:
                fitted[i] = None
            else:
                if not grayscale:
                    grayscale.append(img.convert("L"))
                fitted[i] = _fit_box_to_ink(grayscale[0], box, data["text"][i])
        return fitted[i]

    def check_no_neighbor_ink(line_key, indexes):
        """Fail closed if a match's fitted boxes would blank another line's ink."""
        if not grayscale:
            grayscale.append(img.convert("L"))
        gray = grayscale[0]
        if "limit" not in ink:
            ink["limit"] = _ink_limit(gray)
        others = [
            (data["left"][j], data["top"][j], data["width"][j], data["height"][j])
            for key, members in lines.items()
            if key != line_key
            for j in members
            if data["width"][j] > 0 and data["height"][j] > 0
        ]
        for i in indexes:
            if fitted[i] and _covers_neighbor_ink(gray, ink["limit"], fitted[i], others):
                logger.warning("Page %d: selected text overlaps neighboring text", page)
                raise RedactionError(MSG_OVERLAP.format(page=page))

    ink = {}
    for line_key, word_indexes in lines.items():
        if cancel_event.is_set():
            return None
        line, spans = "", []
        for i in word_indexes:
            if line:
                line += " "
            start = len(line)
            line += data["text"][i].strip()
            spans.append((start, len(line), i))
        lower = line.lower()
        covered = set()
        for term_no, term in enumerate(terms, 1):
            needle = term.lower()
            pos = lower.find(needle)
            while pos != -1:
                stop = pos + len(needle)
                hit = [i for s, e, i in spans if s < stop and e > pos]
                boxes = [b for b in (word_box(i) for i in hit) if b]
                if boxes:
                    check_no_neighbor_ink(line_key, hit)
                    found.append((("term", term_no), boxes))
                    covered.add((pos, stop))
                pos = lower.find(needle, stop)
        for match in pii.find_pii(line, pii_kinds):
            if (match.start, match.end) in covered:
                continue  # the user already listed this exact value
            hit = [i for s, e, i in spans if s < match.end and e > match.start]
            boxes = [b for b in (word_box(i) for i in hit) if b]
            if boxes:
                check_no_neighbor_ink(line_key, hit)
                found.append((("pii", match.kind), boxes))
                pii_counts[match.kind] = pii_counts.get(match.kind, 0) + 1
    return found, pii_counts


FIT_SCALE = 4  # render scale for measuring a match's ink rows
FIT_MARGIN = 0.5  # points of cover kept above and below the ink rows


def _page_chars(page, clip=None):
    """(bbox, baseline y) of every non-space character on the page or in clip."""
    return [
        (fitz.Rect(c["bbox"]), c["origin"][1])
        for block in page.get_text("rawdict", clip=clip)["blocks"]
        for line in block.get("lines", ())
        for span in line["spans"]
        for c in span["chars"]
        if c["c"].strip()
    ]


def _needle_chars(chars, rect):
    """The characters of the matched line inside rect, and their baseline.

    search_for's rect holds one line's characters. A neighbor's characters can
    also have their centers inside it when lines are leaded tightly, so group
    the candidates by baseline and take the largest group, preferring the
    baseline where a line box puts it.
    """
    inside = [
        (b, y)
        for b, y in chars
        if rect.x0 <= (b.x0 + b.x1) / 2 <= rect.x1 and rect.y0 <= (b.y0 + b.y1) / 2 <= rect.y1
    ]
    if not inside:
        return [], None
    groups = {}
    for b, y in inside:
        groups.setdefault(round(y * 2) / 2, []).append(b)
    expected = rect.y0 + 0.78 * rect.height
    baseline = max(groups, key=lambda y: (len(groups[y]), -abs(y - expected)))
    return groups[baseline], baseline


def _fit_rect_vertically(page, rect, chars):
    """Shrink a search_for line box to the ink rows of the text inside it.

    search_for returns the whole line box (ascent to descent). When lines are
    leaded tighter than that box, the neighboring line's character boxes overlap
    it and apply_redactions would delete those characters too. Only the top and
    bottom move, never the x-range (already the needle's exact extent), and the
    box never grows. The ink band is the run of ink rows around the needle's
    baseline (small gaps such as the dot of an "i" are bridged), so a neighbor's
    descenders inside the line box are left out; neighbor ink that touches the
    band is covered by it and caught by _check_no_collateral. If no ink is
    found the rect is returned unchanged.
    """
    rect = fitz.Rect(rect)
    _, baseline = _needle_chars(chars, rect)
    pix = page.get_pixmap(
        matrix=fitz.Matrix(FIT_SCALE, FIT_SCALE), clip=rect, colorspace=fitz.csGRAY, alpha=False
    )
    if baseline is None or pix.width == 0 or pix.height == 0:
        return rect
    samples = pix.samples
    background = sorted(samples)[len(samples) // 2]
    limit = min(160, background - 60)
    ink = [
        r for r in range(pix.height) if min(samples[r * pix.width : (r + 1) * pix.width]) < limit
    ]
    if not ink:
        return rect
    base_row = round((baseline - rect.y0) * FIT_SCALE)
    gap = max(1, round(0.1 * rect.height * FIT_SCALE))
    bands, start, last = [], ink[0], ink[0]
    for r in ink[1:]:
        if r - last > gap:
            bands.append((start, last))
            start = r
        last = r
    bands.append((start, last))

    def distance(band):
        if band[0] <= base_row <= band[1]:
            return 0
        return min(abs(band[0] - base_row), abs(band[1] - base_row))

    first, final = min(bands, key=distance)
    top = max(rect.y0, rect.y0 + first / FIT_SCALE - FIT_MARGIN)
    bottom = min(rect.y1, rect.y0 + (final + 1) / FIT_SCALE + FIT_MARGIN)
    return fitz.Rect(rect.x0, top, rect.x1, bottom)


def _removal_strip(chars, rect):
    """The part of a redaction box that is sent to apply_redactions to delete text.

    apply_redactions deletes every character whose full line box (ascent to
    descent, taller than the ink) touches the rect, by any amount. On tightly
    set text the neighboring line's boxes reach a point or two into this line,
    so even an ink-fitted box deletes them. A thin strip through the middle of
    the needle's own line boxes still touches every needle character but stays
    clear of those edges. The visible black box is drawn separately at full size.
    Returns None when there is no text to cut (OCR text), so the full rect is used.
    """
    needle, baseline = _needle_chars(chars, rect)
    if not needle:
        return None
    top = min(b.y0 for b in needle)
    bottom = max(b.y1 for b in needle)
    height = bottom - top
    middle = baseline - 0.28 * height
    half = max(0.08 * height, 0.25)
    strip = fitz.Rect(rect.x0, middle - half, rect.x1, middle + half)
    # Every needle character must still be touched, or its text would survive
    for box in needle:
        hit = box & strip
        if hit.is_empty or hit.width <= 0 or hit.height <= 0:
            return None
    return strip


def _check_no_collateral(chars, matched, cuts, pno):
    """Fail closed if removing the cut strips would also delete unselected text.

    apply_redactions deletes every character whose box touches a cut rect.
    The characters of each matched line are the selection; any other
    character touching a cut is collateral.
    """
    selected = set()
    for rect in matched:
        selected.update(tuple(b) for b in _needle_chars(chars, rect)[0])
    for box, _ in chars:
        if tuple(box) in selected:
            continue
        for cut in cuts:
            hit = box & cut
            if hit.width > 0.01 and hit.height > 0.01:
                logger.warning("Page %d: selected text overlaps neighboring text", pno + 1)
                raise RedactionError(MSG_OVERLAP.format(page=pno + 1))


def _hidden_matches(doc, terms: list[str], pii_kinds=()):
    """Count terms and PII found in properties, XMP metadata and bookmarks.

    Returns (term_matches, pii_counts). Metadata is cleared from every saved
    copy anyway; detecting PII here also triggers a cleaned copy when that is
    the only place it appears.
    """
    hidden = [v for v in doc.metadata.values() if v]
    hidden.append(doc.get_xml_metadata() or "")
    hidden.extend(entry[1] for entry in doc.get_toc())
    matches = sum(h.lower().count(term.lower()) for h in hidden for term in terms)
    pii_counts = {}
    for text in hidden:
        for match in pii.find_pii(text, pii_kinds):
            pii_counts[match.kind] = pii_counts.get(match.kind, 0) + 1
    return matches, pii_counts


def _annot_widget_matches(doc, terms: list[str], pii_kinds=()):
    """Terms and PII found in annotation contents and text field values.

    Returns (matches, pii_counts, annots, widgets): annots holds the
    (page, annot) pairs whose content matches, widgets the (page, widget)
    pairs for text fields whose value matches. Only text widgets are
    collected: other field types have no free-text value to clear.
    """
    matches = 0
    pii_counts = {}
    annots = []
    widgets = []
    for page in doc:
        for annot in page.annots():
            content = annot.info.get("content") or ""
            if not content:
                continue
            count = sum(content.lower().count(term.lower()) for term in terms)
            found_pii = list(pii.find_pii(content, pii_kinds))
            if count or found_pii:
                matches += count
                for match in found_pii:
                    pii_counts[match.kind] = pii_counts.get(match.kind, 0) + 1
                annots.append((page, annot))
        for widget in page.widgets():
            if widget.field_type != fitz.PDF_WIDGET_TYPE_TEXT:
                continue
            value = widget.field_value or ""
            if not value:
                continue
            count = sum(value.lower().count(term.lower()) for term in terms)
            found_pii = list(pii.find_pii(value, pii_kinds))
            if count or found_pii:
                matches += count
                for match in found_pii:
                    pii_counts[match.kind] = pii_counts.get(match.kind, 0) + 1
                widgets.append((page, widget))
    return matches, pii_counts, annots, widgets


def _clear_annot_widget_matches(doc, annots, widgets):
    """Delete matched annotations and clear matched text field values.

    Deleting a matched annotation is cleaner than editing its content, since
    a blacked-out sticky note still reveals where a note was. The widget
    setter ignores empty values, so the value is first set to a single space
    (which regenerates a blank appearance) and the stored value and the
    appearance are then dropped from the widget object. PyMuPDF 2.2 keeps
    the field's value on a parent field node instead of the widget itself,
    so the parent's /V is cleared too; without that the cleared field reads
    back as a single space instead of empty.
    """
    for page, annot in annots:
        page.delete_annot(annot)
    for _page, widget in widgets:
        widget.field_value = " "
        widget.update()
        doc.xref_set_key(widget.xref, "V", "null")
        doc.xref_set_key(widget.xref, "AP", "null")
        parent = doc.xref_get_key(widget.xref, "Parent")
        if parent[0] == "xref":
            doc.xref_set_key(int(parent[1].split()[0]), "V", "null")


def _attachment_matches(doc, terms: list[str], pii_kinds=()):
    """Count terms and PII found in embedded file attachments.

    Returns (term_matches, pii_counts, matched_names): matched_names lists
    every attachment holding at least one term or PII value. Attachment
    bytes decode as UTF-8 with undecodable bytes replaced, so binary
    attachments stay searchable as text.
    """
    matches = 0
    pii_counts = {}
    matched_names = []
    for name in doc.embfile_names():
        text = doc.embfile_get(name).decode("utf-8", errors="replace")
        found = sum(text.lower().count(term.lower()) for term in terms)
        pii_here = {}
        for match in pii.find_pii(text, pii_kinds):
            pii_here[match.kind] = pii_here.get(match.kind, 0) + 1
        if found or pii_here:
            matched_names.append(name)
        matches += found
        for kind, count in pii_here.items():
            pii_counts[kind] = pii_counts.get(kind, 0) + count
    return matches, pii_counts, matched_names


UNREADABLE_TEXT_SHARE = (
    0.02  # above this share of unmapped characters, a page's text layer is gibberish
)


def _text_layer_unreadable(text):
    """True if extracted text is mostly not real characters.

    Some PDFs embed fonts without a character map: the page shows normal text,
    but extraction returns control codes, so searching (and PII detection) can
    never match, and Preview can't select the text. Such pages must be OCR'd
    like scans, or the file is reported "no matches" with everything visible.
    """
    chars = [c for c in text if not c.isspace()]
    if not chars:
        return False
    bad = sum(
        1 for c in chars if c == "\ufffd" or unicodedata.category(c) in ("Cc", "Co", "Cn", "Cs")
    )
    return bad / len(chars) > UNREADABLE_TEXT_SHARE


def _page_needs_ocr(page, text=None):
    """Whether a page's words can only be found by reading its rendered image:
    no text layer (a scan, or text turned into outlines) or an unreadable one.
    Blank pages (nothing drawn at all) are skipped. Shared by the survey and the
    redaction so they always agree."""
    if text is None:
        text = page.get_text()
    if text.strip():
        return _text_layer_unreadable(text)
    return bool(page.get_images() or page.get_drawings())


def _open_pdf(path):
    doc = fitz.open(str(path))
    if doc.needs_pass:
        doc.close()
        raise RedactionError(MSG_PROTECTED)
    return doc


def _embedded_image_matches(doc, page, terms: list[str], cancel_event, label: str, pii_kinds=()):
    """OCR the embedded images on a page that already has a text layer.

    A term or PII value visible only inside an embedded image (a scanned
    signature, a stamp, a pasted screenshot of text) survives the text-layer
    search, so each image above the size threshold gets its own OCR pass and
    matches are mapped back to page coordinates through the image placement
    transform. Returns (rects, matches, images_ocr, pii_counts) with rects in
    page coordinates, or None if cancelled. Every rect returned here comes
    from an embedded image, so the caller can tell them apart from text
    matches. Each distinct image is OCR'd once however many times it is
    placed; every placement gets the matches mapped through its own
    transform. Images below the size threshold are skipped without an OCR
    pass, and an image that cannot be extracted is logged and skipped.
    """
    import io

    placements = page.get_image_info(xrefs=True)
    if not placements:
        return [], 0, 0, {}
    by_xref = {}
    for info in placements:
        by_xref.setdefault(info["xref"], []).append(info)
    todo = {
        xref: infos
        for xref, infos in by_xref.items()
        if any(
            info["width"] >= MIN_EMBEDDED_IMAGE_DIMENSION
            and info["height"] >= MIN_EMBEDDED_IMAGE_DIMENSION
            for info in infos
        )
    }
    if not todo:
        return [], 0, 0, {}
    try:
        import pytesseract  # noqa: F401
    except ImportError:
        logger.error(
            "%s is a text page with embedded images and needs OCR, but pytesseract is not installed",
            label,
        )
        raise RedactionError(MSG_NEEDS_TESSERACT) from None
    rects, matches, images_ocr = [], 0, 0
    pii_counts = {}
    for xref, infos in todo.items():
        if cancel_event.is_set():
            return None
        try:
            raw = doc.extract_image(xref)
        except Exception as e:
            logger.warning("Cannot extract embedded image %d on %s: %s", xref, label, e)
            continue
        img = Image.open(io.BytesIO(raw["image"]))
        if img.mode in ("RGBA", "LA", "PA"):
            background = Image.new("RGB", img.size, "white")
            background.paste(img, mask=img.split()[-1])
            img = background
        elif img.mode != "RGB":
            img = img.convert("RGB")
        ocr_result = _ocr_matches(img, terms, cancel_event, pii_kinds, page=page.number + 1)
        if ocr_result is None:
            return None
        found, page_pii = ocr_result
        images_ocr += 1
        if not found:
            continue
        iw, ih = img.size
        for info in infos:
            # Placement transform maps the unit square to the placed image in
            # unrotated page coordinates, so rotated placements map correctly.
            matrix = fitz.Matrix(*info["transform"])
            for match_label, boxes in found:
                if match_label[0] == "term":
                    logger.debug(
                        "%s: term #%d matched OCR text in an embedded image (%d word box(es))",
                        label,
                        match_label[1],
                        len(boxes),
                    )
                else:
                    logger.debug(
                        "%s: %s matched OCR text in an embedded image (%d word box(es))",
                        label,
                        pii.LABELS[match_label[1]],
                        len(boxes),
                    )
                for x, y, w, h in boxes:
                    p0 = fitz.Point(x / iw, y / ih) * matrix
                    p1 = fitz.Point((x + w) / iw, (y + h) / ih) * matrix
                    rects.append(tuple(fitz.Rect(p0, p1)))
        # The term is visible once per placement, so each placement counts
        # as its own match even though the image was OCR'd once.
        matches += len(found) * len(infos)
        for kind, count in page_pii.items():
            pii_counts[kind] = pii_counts.get(kind, 0) + count * len(infos)
    return rects, matches, images_ocr, pii_counts


def _analyze_pages(doc, page_numbers, terms: list[str], cancel_event, label: str, pii_kinds=()):
    """Find everything to redact on the given pages, without changing the document.

    Pages whose words can't be found in the text layer (scans, outlined text,
    unreadable text layers; see _page_needs_ocr) are OCR'd whole. Pages with
    a readable text layer get their embedded images OCR'd instead (see
    _embedded_image_matches). Returns ({page_number: [(x0, y0, x1, y1), ...]},
    {page_number: [(x0, y0, x1, y1), ...]} for the rects that came from
    embedded images, matches, ocr_pages, images_ocr, pii_counts) with rects in
    page coordinates, or None if cancelled.
    """
    rects_by_page, image_rects_by_page, matches, ocr_pages, images_ocr = {}, {}, 0, 0, 0
    pii_counts = {}
    for pno in page_numbers:
        if cancel_event.is_set():
            return None
        page = doc[pno]
        rects = []
        digital = []
        textpage = page.get_textpage()  # extract the text once, search it for every term
        page_text = textpage.extractText()
        # Detected values join the term list as literal needles, so the existing
        # search/redaction path applies to them unchanged.
        pii_needles = {}
        for match in pii.find_pii(page_text, pii_kinds):
            raw = page_text[match.start : match.end]
            pii_needles.setdefault(raw, set()).add(match.kind)
        needles = list(terms)
        seen = set(terms)
        for raw in pii_needles:
            if raw not in seen:
                needles.append(raw)
                seen.add(raw)
        for term_no, term in enumerate(needles, 1):
            found = page.search_for(term, textpage=textpage)
            if not found:
                continue
            if term_no <= len(terms):
                # Terms are sensitive: log the term's position in the list, never its text
                logger.debug(
                    "%s page %d: term #%d found %d time(s)", label, pno + 1, term_no, len(found)
                )
            for kind in pii_needles.get(term, ()):
                logger.debug(
                    "%s page %d: detected %s (%d occurrence(s))",
                    label,
                    pno + 1,
                    pii.LABELS[kind],
                    len(found),
                )
                pii_counts[kind] = pii_counts.get(kind, 0) + len(found)
            digital.extend(fitz.Rect(r) for r in found)
            matches += len(found)
        if digital:
            chars = _page_chars(page)
            fitted = [_fit_rect_vertically(page, r, chars) for r in digital]
            cuts = [_removal_strip(chars, f) or f for f in fitted]
            _check_no_collateral(chars, digital, cuts, pno)
            rects.extend(tuple(r) for r in fitted)
        needs_ocr = _page_needs_ocr(page, page_text)
        if needs_ocr:
            try:
                import pytesseract  # noqa: F401
            except ImportError:
                logger.error(
                    "%s page %d is scanned and needs OCR, but pytesseract is not installed",
                    label,
                    pno + 1,
                )
                raise RedactionError(MSG_NEEDS_TESSERACT) from None
            ocr_pages += 1
            logger.debug(
                "%s page %d has %s; running OCR",
                label,
                pno + 1,
                "an unreadable text layer" if page_text.strip() else "no text layer",
            )
            pix = page.get_pixmap(dpi=OCR_DPI)
            ocr_result = _ocr_matches(
                Image.frombytes("RGB", (pix.width, pix.height), pix.samples),
                terms,
                cancel_event,
                pii_kinds,
                page=pno + 1,
            )
            if ocr_result is None:
                return None
            found, page_pii = ocr_result
            # Pixmap pixels -> page points, then undo any page rotation
            to_page = fitz.Matrix(72 / OCR_DPI, 72 / OCR_DPI) * page.derotation_matrix
            for match_label, boxes in found:
                if match_label[0] == "term":
                    logger.debug(
                        "%s page %d: term #%d matched OCR text (%d word box(es))",
                        label,
                        pno + 1,
                        match_label[1],
                        len(boxes),
                    )
                else:
                    logger.debug(
                        "%s page %d: %s matched OCR text (%d word box(es))",
                        label,
                        pno + 1,
                        pii.LABELS[match_label[1]],
                        len(boxes),
                    )
                rects.extend(tuple(fitz.Rect(x, y, x + w, y + h) * to_page) for x, y, w, h in boxes)
            matches += len(found)
            for kind, count in page_pii.items():
                pii_counts[kind] = pii_counts.get(kind, 0) + count
        else:
            embedded = _embedded_image_matches(doc, page, terms, cancel_event, label, pii_kinds)
            if embedded is None:
                return None
            image_rects, image_matches, page_images_ocr, image_pii = embedded
            if image_rects:
                image_rects_by_page[pno] = [tuple(r) for r in image_rects]
                rects.extend(image_rects)
            matches += image_matches
            images_ocr += page_images_ocr
            for kind, count in image_pii.items():
                pii_counts[kind] = pii_counts.get(kind, 0) + count
        if rects:
            rects_by_page[pno] = rects
    return rects_by_page, image_rects_by_page, matches, ocr_pages, images_ocr, pii_counts


def _write_redacted_pdf(
    doc,
    rects_by_page,
    terms: list[str],
    output_path: Path,
    label: str,
    matches: int,
    ocr_pages: int,
    pii_counts=None,
    pii_kinds=(),
    images_ocr=0,
    image_rects_by_page=None,
):
    """Apply the redactions and save. If nothing matched anywhere, write nothing."""
    for pno, rects in rects_by_page.items():
        page = doc[pno]
        full = [fitz.Rect(r) for r in rects]
        chars = [] if _page_needs_ocr(page) else _page_chars(page)
        # Rects from embedded images take the full rect as their cut: the
        # match is in the image pixels, not the text layer, so narrowing the
        # cut to a text strip would leave the image text visible.
        image_set = {tuple(r) for r in (image_rects_by_page or {}).get(pno, [])}
        cuts = []
        for r in full:
            if tuple(r) in image_set or not chars:
                cuts.append(r)
            else:
                cuts.append(_removal_strip(chars, r) or r)
        for cut in cuts:
            page.add_redact_annot(cut, fill=False)
        # Remove the text and blank the image pixels under each cut, not just cover them
        page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_PIXELS)
        # Then draw the full black boxes without deleting any more text
        for r in full:
            page.add_redact_annot(r, fill=(0, 0, 0))
        page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_PIXELS, text=fitz.PDF_REDACT_TEXT_NONE)
    metadata_matches, metadata_pii = _hidden_matches(doc, terms, pii_kinds)
    annot_matches, annot_pii, annots, widgets = _annot_widget_matches(doc, terms, pii_kinds)
    counts = dict(pii_counts or {})
    for kind, count in metadata_pii.items():
        counts[kind] = counts.get(kind, 0) + count
    attachment_matches, attachment_pii, removed_attachments = _attachment_matches(
        doc, terms, pii_kinds
    )
    for kind, count in attachment_pii.items():
        counts[kind] = counts.get(kind, 0) + count
    for kind, count in annot_pii.items():
        counts[kind] = counts.get(kind, 0) + count
    result = {"matches": matches, "pages": len(doc)}
    if ocr_pages:
        result["ocr_pages"] = ocr_pages
    if images_ocr:
        result["images_ocr"] = images_ocr
    if metadata_matches:
        result["metadata_matches"] = metadata_matches
    if annot_matches:
        result["annotation_matches"] = annot_matches
    if attachment_matches:
        result["attachment_matches"] = attachment_matches
    if removed_attachments:
        result["removed_attachments"] = removed_attachments
    if counts:
        result["pii"] = counts
    if (
        matches == 0
        and metadata_matches == 0
        and annot_matches == 0
        and attachment_matches == 0
        and not counts
    ):
        return {**result, "skipped": True}
    # Properties, XMP metadata and bookmarks can repeat sensitive text: clear them
    bookmarks = len(doc.get_toc())
    doc.set_metadata({})
    doc.del_xml_metadata()
    doc.set_toc([])
    logger.debug("%s: cleared document metadata and %d bookmark(s)", label, bookmarks)
    _clear_annot_widget_matches(doc, annots, widgets)
    # A matching attachment is removed whole: redacting inside it is out of scope
    for name in removed_attachments:
        doc.embfile_del(name)
        logger.debug("%s: removed matching attachment %s", label, name)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    # garbage=3 drops objects no longer referenced (old images, metadata) so
    # redacted content cannot be recovered from the file
    tmp = _temp_output_path(output_path)
    try:
        doc.save(str(tmp), garbage=3, deflate=True)
        os.replace(tmp, output_path)
    finally:
        tmp.unlink(missing_ok=True)
    return result


def _redact_pdf(input_path: Path, terms: list[str], output_path: Path, cancel_event, pii_kinds=()):
    """Redact matches into output_path. If nothing matches, write nothing."""
    logger.debug(
        "Searching PDF %s for %d term(s) and %d PII type(s)", input_path, len(terms), len(pii_kinds)
    )
    try:
        doc = _open_pdf(input_path)
    except RedactionError as e:
        return None, str(e)
    try:
        analysis = _analyze_pages(
            doc, range(len(doc)), terms, cancel_event, input_path.name, pii_kinds
        )
        if analysis is None:
            logger.info("Cancelled while searching %s", input_path)
            return None, "cancelled"
        rects_by_page, image_rects_by_page, matches, ocr_pages, images_ocr, pii_counts = analysis
        return _write_redacted_pdf(
            doc,
            rects_by_page,
            terms,
            output_path,
            input_path.name,
            matches,
            ocr_pages,
            pii_counts,
            pii_kinds,
            images_ocr,
            image_rects_by_page,
        ), None
    except RedactionError as e:
        return None, str(e)
    finally:
        doc.close()


def _redact_image(
    input_path: Path, terms: list[str], output_path: Path, cancel_event, pii_kinds=()
):
    """Redact OCR matches into output_path. If nothing matches, write nothing."""
    try:
        import pytesseract  # noqa: F401
    except ImportError:
        logger.error("Cannot redact %s: pytesseract not installed", input_path)
        return None, MSG_NEEDS_TESSERACT
    logger.debug("Running OCR on image %s", input_path)
    try:
        img = Image.open(str(input_path))
        # Convert to RGB for drawing
        if img.mode != "RGB":
            img = img.convert("RGB")
    except (OSError, Image.DecompressionBombError) as e:
        logger.warning("Cannot open image %s: %s", input_path, e)
        return None, MSG_UNREADABLE_IMAGE
    try:
        ocr_result = _ocr_matches(img, terms, cancel_event, pii_kinds)
    except RedactionError as e:
        return None, str(e)
    if ocr_result is None:
        logger.info("Cancelled while searching %s", input_path)
        return None, "cancelled"
    found, pii_counts = ocr_result
    draw = ImageDraw.Draw(img)
    for match_label, boxes in found:
        for x, y, w, h in boxes:
            if match_label[0] == "term":
                logger.debug(
                    "%s: term #%d matched OCR text at (%d, %d, %d, %d)",
                    input_path.name,
                    match_label[1],
                    x,
                    y,
                    w,
                    h,
                )
            else:
                logger.debug(
                    "%s: %s matched OCR text at (%d, %d, %d, %d)",
                    input_path.name,
                    pii.LABELS[match_label[1]],
                    x,
                    y,
                    w,
                    h,
                )
            draw.rectangle([x, y, x + w, y + h], fill=(0, 0, 0))
    if not found:
        return {"matches": 0, "skipped": True}, None
    result = {"matches": len(found)}
    if pii_counts:
        result["pii"] = pii_counts
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _temp_output_path(output_path)
    try:
        img.save(str(tmp), format=Image.registered_extensions()[output_path.suffix.lower()])
        os.replace(tmp, output_path)
    finally:
        tmp.unlink(missing_ok=True)
    return result, None


def _temp_output_path(output_path: Path) -> Path:
    """Where output is written first: a failed run never touches a usable result."""
    return output_path.with_name(f".{output_path.name}.tmp")


def _remove_previous_output(output_path: Path) -> bool:
    """Drop output from a previous run when nothing matched this time, so the
    output dir reflects the current terms. Errors never come here: a failed or
    aborted run keeps the previous output."""
    if output_path.exists():
        output_path.unlink()
        return True
    return False


def _describe_pii_counts(counts):
    """Counts and type names only: detected values never reach the log."""
    return ", ".join(f"{n} {pii.LABELS[kind]}{'' if n == 1 else 's'}" for kind, n in counts.items())


def _drop_stale_output(output_path: Path, result, err) -> bool:
    """Remove the previous output only when this run matched nothing."""
    if not err and result and result.get("skipped"):
        return _remove_previous_output(output_path)
    return False


def _file_info(input_path, output_path, result, err, had_previous_output):
    """Log a file's outcome and build its entry for the results list."""
    skipped = bool(result and result.get("skipped"))
    if err:
        logger.warning("Not redacted %s: %s", input_path, err)
    elif skipped:
        logger.info(
            "Skipped %s: nothing matched; file left untouched, no output written%s",
            input_path,
            " (removed stale output from a previous run)" if had_previous_output else "",
        )
    else:
        extra = ""
        if result.get("metadata_matches"):
            extra += f", {result['metadata_matches']} in metadata/bookmarks"
        if result.get("annotation_matches"):
            extra += f", {result['annotation_matches']} in annotations/form fields"
        if result.get("removed_attachments"):
            extra += f", removed attachment(s): {', '.join(result['removed_attachments'])}"
        if result.get("ocr_pages"):
            extra += f", {result['ocr_pages']} scanned page(s) OCR'd"
        if result.get("images_ocr"):
            extra += f", {result['images_ocr']} embedded image(s) OCR'd"
        if result.get("pii"):
            extra += f", {_describe_pii_counts(result['pii'])}"
        logger.info(
            "Redacted %s -> %s (%d match(es)%s)", input_path, output_path, result["matches"], extra
        )
    info = {
        "path": None if (err or skipped) else str(output_path),
        "input": str(input_path),
        "result": result,
        "error": err,
    }
    if err == MSG_NEEDS_TESSERACT:
        info["needs_tesseract"] = True  # lets the UI explain the cause in its summary
    return info


def _redact_file(input_path: Path, output_path: Path, terms: list[str], cancel_event, pii_kinds=()):
    logger.info("Redacting %s", input_path)
    suffix = input_path.suffix.lower()
    if suffix == ".pdf":
        result, err = _redact_pdf(input_path, terms, output_path, cancel_event, pii_kinds)
    elif suffix in {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp"}:
        result, err = _redact_image(input_path, terms, output_path, cancel_event, pii_kinds)
    else:
        result, err = None, "This file type isn't supported."
    had_previous_output = _drop_stale_output(output_path, result, err)
    return _file_info(input_path, output_path, result, err, had_previous_output)
