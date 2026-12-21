"""Selective redaction of previously missed PDF fields."""

import pymupdf as fitz
import pytest
from test_redact_pdf import raw_pdf_contains, run


def test_default_attachment_description_does_not_keep_the_old_filename(tmp_path):
    original = tmp_path / "in.pdf"
    cleaned = tmp_path / "out.pdf"
    with fitz.open() as doc:
        doc.new_page()
        doc.embfile_add("KeepPrivate.txt", b"unrelated payload")
        doc.save(str(original))
    result, error = run(original, ["KeepPrivate"], cleaned)
    assert error is None
    assert result["hidden_field_matches"] == {"attachment names": 1}
    with fitz.open(str(cleaned)) as doc:
        assert len(doc.embfile_names()) == 1
        assert doc.embfile_get(0) == b"unrelated payload"
    assert not raw_pdf_contains(cleaned, "KeepPrivate")


@pytest.mark.parametrize(
    ("field", "count_key"),
    [
        ("url", "links"),
        ("title", "annotation fields"),
        ("subject", "annotation fields"),
        ("attachment", "attachment names"),
    ],
)
def test_hidden_field_only_redaction_preserves_unrelated_pdf_data(tmp_path, field, count_key):
    original = tmp_path / "in.pdf"
    cleaned = tmp_path / "out.pdf"
    term = "Private witness"
    encoded = "Private%20witness"
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((72, 80), "Visible label stays exactly as it was.")
        page.insert_link(
            {
                "kind": fitz.LINK_URI,
                "from": fitz.Rect(72, 90, 165, 109),
                "uri": "https://example.com/public",
            }
        )
        if field == "url":
            page.insert_link(
                {
                    "kind": fitz.LINK_URI,
                    "from": fitz.Rect(72, 120, 165, 139),
                    "uri": "https://example.com/?name=" + encoded,
                }
            )
        annot = page.add_text_annot((72, 170), "Unrelated note body")
        annot.set_info(
            title=term if field == "title" else "Unrelated author",
            subject=term if field == "subject" else "Unrelated subject",
        )
        doc.set_metadata({"title": "Unrelated title"})
        doc.set_toc([[1, "Unrelated bookmark", 1]])
        doc.embfile_add(
            "attachment-1.txt", b"unrelated payload", filename="safe.txt", desc="safe description"
        )
        if field == "attachment":
            doc.embfile_add(
                term + ".txt",
                b"retained payload",
                filename=term + ".txt",
                ufilename=term + ".txt",
                desc="unchanged description",
            )
        doc.save(str(original))
    before = original.read_bytes()
    result, error = run(original, [term], cleaned)
    assert error is None
    assert result == {"matches": 0, "pages": 1, "hidden_field_matches": {count_key: 1}}
    with fitz.open(str(cleaned)) as doc:
        assert doc.metadata["title"] == "Unrelated title"
        assert doc.get_toc() == [[1, "Unrelated bookmark", 1]]
        assert doc[0].get_text().strip() == "Visible label stays exactly as it was."
        assert [link["uri"] for link in doc[0].get_links() if link.get("uri")] == [
            "https://example.com/public"
        ]
        page = doc[0]
        annot = next(page.annots())
        assert annot.info["content"] == "Unrelated note body"
        assert annot.info.get("title", "") == ("" if field == "title" else "Unrelated author")
        assert annot.info.get("subject", "") == ("" if field == "subject" else "Unrelated subject")
        assert doc.embfile_get("attachment-1.txt") == b"unrelated payload"
        if field == "attachment":
            other = next(name for name in doc.embfile_names() if name != "attachment-1.txt")
            assert term.lower() not in other.lower()
            assert doc.embfile_get(other) == b"retained payload"
            info = doc.embfile_info(other)
            assert info["description"] == "unchanged description"
            assert all(term.lower() not in str(value).lower() for value in info.values())
    assert not raw_pdf_contains(cleaned, term)
    assert not raw_pdf_contains(cleaned, encoded)
    assert original.read_bytes() == before
