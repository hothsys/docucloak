"""OCR helpers: run Tesseract and correct its word boxes against the drawn glyphs."""

from . import pii, tesseract
from .errors import MSG_NEEDS_TESSERACT, MSG_OCR_TIMEOUT, MSG_OVERLAP, RedactionError
from .logging_setup import logger

OCR_DPI = 300  # resolution scanned PDF pages are rendered at for OCR
OCR_TIMEOUT = 300  # seconds before Tesseract is abandoned on one page or image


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
