"""_redact_image: OCR via pytesseract, black rectangles via PIL.

Most tests stub pytesseract.image_to_data so they run without the Tesseract
binary; test_real_ocr_* only runs when `tesseract` is on PATH.
"""

import shutil
import sys
import threading

import pytesseract
import pytest
from PIL import Image, ImageDraw, ImageFont

from lib import errors
from lib.redaction import _redact_image

BLACK = (0, 0, 0)
WHITE = (255, 255, 255)


def ocr_data(*words):
    """words: (text, left, top, width, height)"""
    return {
        "text": [w[0] for w in words],
        "left": [w[1] for w in words],
        "top": [w[2] for w in words],
        "width": [w[3] for w in words],
        "height": [w[4] for w in words],
    }


@pytest.fixture
def fake_ocr(monkeypatch):
    holder = {"data": ocr_data()}
    monkeypatch.setattr(
        pytesseract, "image_to_data", lambda img, output_type=None, **kw: holder["data"]
    )
    return holder


@pytest.fixture
def white_png(tmp_path):
    p = tmp_path / "in.png"
    Image.new("RGB", (300, 100), WHITE).save(p)
    return p


def run(src, terms, out, cancel=None):
    return _redact_image(src, terms, out, cancel or threading.Event())


def center(box):
    x, y, w, h = box
    return (x + w // 2, y + h // 2)


def test_blacks_out_matching_word_only(fake_ocr, white_png, tmp_path):
    secret, public = (10, 10, 60, 20), (100, 10, 60, 20)
    fake_ocr["data"] = ocr_data(("secret", *secret), ("public", *public))
    out = tmp_path / "out.png"
    result, err = run(white_png, ["secret"], out)
    assert (result, err) == ({"matches": 1}, None)
    img = Image.open(out)
    assert img.getpixel(center(secret)) == BLACK
    assert img.getpixel(center(public)) == WHITE


def test_match_is_case_insensitive_substring(fake_ocr, white_png, tmp_path):
    fake_ocr["data"] = ocr_data(("PASSWORD:SECRET123", 10, 10, 100, 20))
    result, _ = run(white_png, ["secret"], tmp_path / "out.png")
    assert result["matches"] == 1


def test_each_matching_term_counts(fake_ocr, white_png, tmp_path):
    fake_ocr["data"] = ocr_data(("alpha-beta", 10, 10, 100, 20))
    result, _ = run(white_png, ["alpha", "beta", "gamma"], tmp_path / "out.png")
    assert result["matches"] == 2


def test_skips_blank_text_and_degenerate_boxes(fake_ocr, white_png, tmp_path):
    fake_ocr["data"] = ocr_data(
        ("", 0, 0, 50, 50),
        ("   ", 0, 0, 50, 50),
        ("secret", 10, 10, 0, 20),
        ("secret", 10, 10, 20, 0),
    )
    result, err = run(white_png, ["secret"], tmp_path / "out.png")
    assert (result, err) == ({"matches": 0, "skipped": True}, None)


def test_no_match_writes_nothing_and_leaves_input_untouched(fake_ocr, white_png, tmp_path):
    fake_ocr["data"] = ocr_data(("public", 10, 10, 60, 20))
    before = (white_png.read_bytes(), white_png.stat().st_mtime_ns)
    out = tmp_path / "out.png"
    assert run(white_png, ["secret"], out) == ({"matches": 0, "skipped": True}, None)
    assert not out.exists()
    assert (white_png.read_bytes(), white_png.stat().st_mtime_ns) == before


def test_multiword_term_spanning_ocr_words_is_redacted(fake_ocr, white_png, tmp_path):
    # Tesseract returns one entry per word, so "Alice Smith" never equals any
    # single OCR token. A multi-word term like this (or "SSN: 123-45-6789") is
    # silently left visible in images today.
    alice, smith = (10, 10, 50, 20), (70, 10, 50, 20)
    fake_ocr["data"] = ocr_data(("Alice", *alice), ("Smith", *smith))
    out = tmp_path / "out.png"
    run(white_png, ["Alice Smith"], out)
    img = Image.open(out)
    assert img.getpixel(center(alice)) == BLACK
    assert img.getpixel(center(smith)) == BLACK


def lines_ocr(*lines):
    """OCR data with block/paragraph/line numbers; each line is a list of (text, x)."""
    data = {
        k: []
        for k in ("text", "left", "top", "width", "height", "block_num", "par_num", "line_num")
    }
    for line_no, words in enumerate(lines, 1):
        for text, x in words:
            for k, v in zip(data, (text, x, line_no * 30, 40, 20, 1, 1, line_no), strict=False):
                data[k].append(v)
    return data


def test_multiword_term_matches_only_within_one_line(fake_ocr, white_png, tmp_path):
    fake_ocr["data"] = lines_ocr([("Dear", 0), ("Alice", 50)], [("Smith", 0), ("Jones", 50)])
    result, _ = run(white_png, ["Alice Smith"], tmp_path / "out.png")
    assert result == {"matches": 0, "skipped": True}, "words on different lines are not one phrase"


def test_ocr_counts_each_occurrence_and_is_case_insensitive(fake_ocr, white_png, tmp_path):
    fake_ocr["data"] = lines_ocr(
        [("ALICE", 0), ("smith", 50), ("and", 100), ("Alice", 150), ("Smith", 200)]
    )
    result, _ = run(white_png, ["alice SMITH"], tmp_path / "out.png")
    assert result == {"matches": 2}


def test_ocr_matches_term_split_across_punctuated_words(fake_ocr, white_png, tmp_path):
    fake_ocr["data"] = lines_ocr([("SSN:", 0), ("123-45-6789,", 50), ("ok", 150)])
    out = tmp_path / "out.png"
    result, _ = run(white_png, ["SSN: 123-45-6789"], out)
    assert result == {"matches": 1}
    img = Image.open(out)
    assert img.getpixel((20, 40)) == BLACK and img.getpixel((70, 40)) == BLACK
    assert img.getpixel((170, 40)) == WHITE


@pytest.mark.parametrize("mode", ["RGBA", "L", "P", "1"])
def test_non_rgb_inputs_are_converted(fake_ocr, tmp_path, mode):
    src = tmp_path / "in.png"
    Image.new("RGB", (100, 50), WHITE).convert(mode).save(src)
    fake_ocr["data"] = ocr_data(("secret", 10, 10, 30, 20))
    out = tmp_path / "out.png"
    result, err = run(src, ["secret"], out)
    assert err is None and result["matches"] == 1
    img = Image.open(out)
    assert img.mode == "RGB"
    assert img.getpixel((20, 20)) == BLACK


@pytest.mark.parametrize("ext", [".jpg", ".png", ".bmp", ".tif"])
def test_output_keeps_requested_format(fake_ocr, tmp_path, ext):
    src = tmp_path / f"in{ext}"
    Image.new("RGB", (40, 40), WHITE).save(src)
    fake_ocr["data"] = ocr_data(("x", 5, 5, 10, 10))
    out = tmp_path / f"out{ext}"
    run(src, ["x"], out)
    assert Image.open(out).format == Image.open(src).format


def test_cancel_mid_scan_writes_nothing(fake_ocr, white_png, tmp_path):
    fake_ocr["data"] = ocr_data(("secret", 10, 10, 30, 20))
    cancel = threading.Event()
    cancel.set()
    out = tmp_path / "out.png"
    assert run(white_png, ["secret"], out, cancel) == (None, "cancelled")
    assert not out.exists()


def test_missing_pytesseract_returns_error(monkeypatch, white_png, tmp_path):
    monkeypatch.setitem(sys.modules, "pytesseract", None)
    out = tmp_path / "out.png"
    assert run(white_png, ["secret"], out) == (None, errors.MSG_NEEDS_TESSERACT)
    assert not out.exists()


def test_missing_tesseract_binary_is_a_friendly_error(monkeypatch, white_png, tmp_path):
    def raise_not_found(*a, **k):
        raise pytesseract.TesseractNotFoundError()

    monkeypatch.setattr(pytesseract, "image_to_data", raise_not_found)
    out = tmp_path / "out.png"
    assert run(white_png, ["secret"], out) == (None, errors.MSG_NEEDS_TESSERACT)
    assert not out.exists()


def test_unreadable_image_is_a_friendly_error(fake_ocr, tmp_path):
    bad = tmp_path / "broken.jpg"
    bad.write_bytes(b"not an image")
    assert run(bad, ["secret"], tmp_path / "out.jpg") == (None, errors.MSG_UNREADABLE_IMAGE)


@pytest.mark.skipif(not shutil.which("tesseract"), reason="tesseract binary not installed")
def test_real_ocr_redacts_rendered_word(tmp_path):
    src = tmp_path / "in.png"
    img = Image.new("RGB", (600, 120), WHITE)
    ImageDraw.Draw(img).text(
        (20, 30), "CONFIDENTIAL public", fill=BLACK, font=ImageFont.load_default(size=48)
    )
    img.save(src)
    out = tmp_path / "out.png"
    result, err = run(src, ["confidential"], out)
    assert err is None and result["matches"] >= 1
    data = pytesseract.image_to_data(Image.open(out), output_type=pytesseract.Output.DICT)
    words = " ".join(data["text"]).lower()
    assert "confidential" not in words and "public" in words


def _ink_line(draw, x, y, w, h):
    """Stand-in for a line of text: solid dark glyph blocks with gaps, h px tall."""
    for gx in range(x, x + w, 8):
        draw.rectangle([gx, y, gx + 5, y + h - 1], fill=BLACK)


def _two_line_png(path, gap):
    """Line 1 (the secret) and line 2 below it, `gap` px of white between them."""
    img = Image.new("RGB", (300, 120), WHITE)
    draw = ImageDraw.Draw(img)
    _ink_line(draw, 10, 10, 60, 20)
    _ink_line(draw, 10, 30 + gap, 120, 20)
    img.save(path)
    return 30 + gap


def test_tight_neighbor_line_fails_closed_and_keeps_earlier_output(fake_ocr, tmp_path):
    # Fixture for #29: the next line's ink starts 2 px under the secret's box, inside
    # the ink-fitted box, so painting it would blank the neighbor.
    src = tmp_path / "tight.png"
    second_top = _two_line_png(src, gap=2)
    fake_ocr["data"] = {
        **ocr_data(("secret", 10, 10, 60, 20), ("neighbor", 10, second_top, 120, 20)),
        "block_num": [1, 1],
        "par_num": [1, 1],
        "line_num": [1, 2],
    }
    out = tmp_path / "out.png"
    out.write_bytes(b"earlier output")
    result, err = run(src, ["secret"], out)
    assert result is None
    assert err.startswith("Page 1: a selected term sits too close")
    assert out.read_bytes() == b"earlier output"


def test_spaced_neighbor_line_is_redacted_and_left_intact(fake_ocr, tmp_path):
    src = tmp_path / "spaced.png"
    second_top = _two_line_png(src, gap=20)
    fake_ocr["data"] = {
        **ocr_data(("secret", 10, 10, 60, 20), ("neighbor", 10, second_top, 120, 20)),
        "block_num": [1, 1],
        "par_num": [1, 1],
        "line_num": [1, 2],
    }
    out = tmp_path / "out.png"
    result, err = run(src, ["secret"], out)
    assert (result, err) == ({"matches": 1}, None)
    img = Image.open(out)
    assert img.getpixel((12, second_top + 5)) == BLACK  # neighbor ink still there
    assert img.getpixel((12, second_top - 10)) == WHITE  # gap not painted


@pytest.fixture
def two_page_tiff(tmp_path):
    first, second = Image.new("RGB", (100, 50), "white"), Image.new("RGB", (100, 50), "yellow")
    path = tmp_path / "two.tiff"
    first.save(path, save_all=True, append_images=[second])
    return path


def test_tiff_searches_a_later_page_and_preserves_both_in_order(
    monkeypatch, two_page_tiff, tmp_path
):
    box = (10, 10, 20, 20)
    seen = []

    def recognize(frame, **_):
        seen.append(frame.getpixel((0, 0)))
        return ocr_data(("marked", *box)) if seen[-1] == (255, 255, 0) else ocr_data()

    monkeypatch.setattr(pytesseract, "image_to_data", recognize)
    out = tmp_path / "output.tiff"
    assert run(two_page_tiff, ["marked"], out) == ({"matches": 1}, None)
    assert seen == [WHITE, (255, 255, 0)]
    with Image.open(out) as saved:
        assert saved.n_frames == 2
        assert saved.getpixel(center(box)) == WHITE
        saved.seek(1)
        assert saved.getpixel((0, 0)) == (255, 255, 0)
        assert saved.getpixel(center(box)) == BLACK


def test_tiff_no_match_writes_nothing(fake_ocr, two_page_tiff, tmp_path):
    out = tmp_path / "output.tiff"
    assert run(two_page_tiff, ["marked"], out) == ({"matches": 0, "skipped": True}, None)
    assert not out.exists()


def test_tiff_matches_and_pii_counts_sum_over_frames(monkeypatch, two_page_tiff, tmp_path):
    from lib import ocr

    monkeypatch.setattr(
        ocr, "_ocr_matches", lambda *_: ([(("term", 0), [(10, 10, 20, 20)])], {"email": 2})
    )
    out = tmp_path / "output.tiff"
    assert run(two_page_tiff, ["marked"], out) == ({"matches": 2, "pii": {"email": 4}}, None)


@pytest.mark.parametrize("stop", ["error", "cancel"])
def test_tiff_preserves_old_output_if_second_frame_fails(
    monkeypatch, two_page_tiff, tmp_path, stop
):
    from lib import ocr

    seen = []
    cancelled = threading.Event()

    def recognize(*_):
        seen.append(True)
        if len(seen) == 1:
            return [(("term", 0), [(10, 10, 20, 20)])], {}
        if stop == "error":
            raise errors.RedactionError("OCR did not process page two")
        cancelled.set()
        return None

    monkeypatch.setattr(ocr, "_ocr_matches", recognize)
    out = tmp_path / "output.tiff"
    out.write_bytes(b"previous output")
    expected = "OCR did not process page two" if stop == "error" else "cancelled"
    assert run(two_page_tiff, ["marked"], out, cancelled) == (None, expected)
    assert seen == [True, True]
    assert out.read_bytes() == b"previous output"
    assert not (tmp_path / ".output.tiff.tmp").exists()


def test_tiff_refuses_a_format_that_would_drop_frames(fake_ocr, two_page_tiff, tmp_path):
    out = tmp_path / "output.png"
    result, err = run(two_page_tiff, ["marked"], out)
    assert result is None and "preserve all 2 frames in PNG" in err
    assert not out.exists()


def test_tiff_accounts_for_decoded_size_across_frames(
    monkeypatch, fake_ocr, two_page_tiff, tmp_path
):
    from lib import redaction

    monkeypatch.setattr(redaction, "MAX_MULTIPAGE_PIXELS", 7_500)
    fake_ocr["data"] = ocr_data(("marked", 10, 10, 20, 20))
    out = tmp_path / "output.tiff"
    out.write_bytes(b"previous output")
    assert run(two_page_tiff, ["marked"], out) == (
        None,
        "Multi-page TIFF exceeds the supported decoded image size",
    )
    assert out.read_bytes() == b"previous output"


def test_tiff_verifies_frame_count_before_replacing_old_output(
    monkeypatch, fake_ocr, two_page_tiff, tmp_path
):
    original_save = Image.Image.save

    def short_write(self, path, format=None, **kwargs):
        # Stand in for a backend that silently emits only the first page.
        kwargs.pop("save_all", None)
        kwargs.pop("append_images", None)
        return original_save(self, path, format=format, **kwargs)

    monkeypatch.setattr(Image.Image, "save", short_write)
    fake_ocr["data"] = ocr_data(("marked", 10, 10, 20, 20))
    out = tmp_path / "output.tiff"
    out.write_bytes(b"previous output")
    assert run(two_page_tiff, ["marked"], out) == (
        None,
        "Image writer did not preserve the full frame count",
    )
    assert out.read_bytes() == b"previous output"
    assert not (tmp_path / ".output.tiff.tmp").exists()


@pytest.mark.parametrize(
    ("orientation", "display_size"), [(6, (40, 80)), (1, (80, 40)), (None, (80, 40))]
)
def test_ocr_draw_and_saved_photo_agree_on_display_orientation(
    monkeypatch, tmp_path, orientation, display_size
):
    source = tmp_path / "input.jpg"
    photo = Image.new("RGB", (80, 40), WHITE)
    exif = Image.Exif()
    if orientation is not None:
        exif[0x0112] = orientation
    photo.save(source, exif=exif)
    observed = []

    def recognize(frame, **_):
        observed.append(frame.size)
        if frame.size == display_size:
            return ocr_data(("marker", 10, 10, 16, 16))
        return ocr_data()

    monkeypatch.setattr(pytesseract, "image_to_data", recognize)
    output = tmp_path / "output.jpg"
    assert run(source, ["marker"], output) == ({"matches": 1}, None)
    assert observed == [display_size]
    with Image.open(output) as saved:
        assert saved.size == display_size
        assert saved.getexif().get(0x0112) in (None, 1)
        assert max(saved.getpixel((18, 18))) < 15
        assert min(saved.getpixel((3, 3))) > 220
