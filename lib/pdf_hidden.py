"""Remove matching hidden PDF fields without deleting unrelated data."""

from pathlib import PurePosixPath
from urllib.parse import unquote

from pymupdf import mupdf as pdf

from . import pii
from .errors import RedactionError


def _safe_attachment_name(suffix, used, scan):
    for index in range(1, 10_001):
        for stem in ("attachment", "file", "item", "_"):
            name = f"{stem}-{index}{suffix}"
            if name not in used and not scan(name, count=False):
                used.add(name)
                return name
    raise RedactionError("No safe name for the matching PDF attachment.")


def _name_entries(tree, depth=0):
    if depth > 32:
        raise RedactionError("Could not safely read the PDF attachment names.")
    names = pdf.pdf_dict_gets(tree, "Names")
    length = pdf.pdf_array_len(names)
    if length % 2:
        raise RedactionError("Could not safely read the PDF attachment names.")
    for i in range(0, length, 2):
        name = pdf.pdf_array_get(names, i)
        if not pdf.pdf_is_string(name):
            raise RedactionError("Could not safely read the PDF attachment names.")
        yield pdf.pdf_to_text_string(name), pdf.pdf_array_get(names, i + 1)
    kids = pdf.pdf_dict_gets(tree, "Kids")
    for i in range(pdf.pdf_array_len(kids)):
        yield from _name_entries(pdf.pdf_array_get(kids, i), depth + 1)


def _name_sort_key(name):
    # Match MuPDF's text-string encoding: printable ASCII or UTF-16BE with BOM.
    if all(0x20 <= ord(ch) <= 0x7E for ch in name):
        return name.encode("ascii")
    return b"\xfe\xff" + name.encode("utf-16-be")


def _redact_attachment_names(document, scan):
    root = pdf.pdf_dict_gets(pdf.pdf_trailer(document), "Root")
    tree = pdf.pdf_dict_gets(pdf.pdf_dict_gets(root, "Names"), "EmbeddedFiles")
    entries = list(_name_entries(tree))
    used = {name for name, _ in entries}
    used.update(
        pdf.pdf_to_text_string(pdf.pdf_dict_gets(spec, field))
        for _name, spec in entries
        for field in ("F", "UF")
    )
    renamed = []
    changed_keys = False
    for name, spec in entries:
        fields = {key: pdf.pdf_to_text_string(pdf.pdf_dict_gets(spec, key)) for key in ("F", "UF")}
        # Often the name-tree key and the two filename fields repeat the same
        # string. Count that one logical name once, but clear each copy of it.
        matches = {text: scan(text) for text in set([name, *fields.values()]) if text}
        new_name = name
        replacements = {}
        for text, matched in matches.items():
            if matched:
                suffix = PurePosixPath(text).suffix
                replacements[text] = _safe_attachment_name(
                    "" if scan(suffix, count=False) else suffix, used, scan
                )
        if name in replacements:
            new_name = replacements[name]
            changed_keys = True
        for key, text in fields.items():
            if text in replacements:
                pdf.pdf_dict_put_text_string(spec, pdf.pdf_new_name(key), replacements[text])
        if replacements:
            description = pdf.pdf_to_text_string(pdf.pdf_dict_gets(spec, "Desc"))
            if description in replacements:
                # Readers may repeat the display filename as the description.
                pdf.pdf_dict_put_text_string(
                    spec, pdf.pdf_new_name("Desc"), replacements[description]
                )
            elif scan(description, count=False):
                raise RedactionError(
                    "A matching attachment description could not be safely preserved."
                )
        renamed.append((new_name, spec))
    if changed_keys:
        # Record the same Filespec objects under the sanitized keys, keeping
        # payloads, descriptions, dates, and associated-file references intact.
        array = pdf.pdf_dict_put_array(tree, pdf.pdf_new_name("Names"), len(renamed) * 2)
        for name, spec in sorted(renamed, key=lambda entry: _name_sort_key(entry[0])):
            pdf.pdf_array_push(array, pdf.pdf_new_text_string(name))
            pdf.pdf_array_push(array, spec)
        pdf.pdf_dict_dels(tree, "Kids")
        pdf.pdf_dict_dels(tree, "Limits")


def redact_extra_fields(doc, terms, pii_kinds):
    """Return counts only; keep matched text out of the results."""
    counts = {"links": 0, "annotation fields": 0, "attachment names": 0}
    pii_counts = {}
    section = "links"

    def scan(text, *, count=True):
        folded = text.lower()
        term_count = sum(folded.count(term.lower()) for term in terms)
        hits = pii.find_pii(text, pii_kinds)
        if count:
            counts[section] += term_count
            for hit in hits:
                pii_counts[hit.kind] = pii_counts.get(hit.kind, 0) + 1
        return bool(term_count or hits)

    document = pdf.pdf_document_from_fz_document(doc.this)
    for page in doc:
        section = "links"
        for link in page.get_links():
            if not link.get("uri"):
                continue
            # Decode URL escaping so spaces and other escaped characters are
            # searched like text. Also check the literal URL if decoding did not match.
            uri = link["uri"]
            decoded = unquote(uri)
            if scan(decoded) or (decoded != uri and scan(uri)):
                if link["xref"] <= 0:
                    raise RedactionError("Could not safely clear a matching link URL.")
                obj = pdf.pdf_load_object(document, link["xref"])
                action = pdf.pdf_dict_gets(obj, "A")
                if not pdf.pdf_dict_gets(action, "URI").m_internal:
                    raise RedactionError("Could not safely clear a matching link URL.")
                if pdf.pdf_dict_gets(action, "Next").m_internal:
                    raise RedactionError(
                        "Could not safely separate a matching URL from linked actions."
                    )
                pdf.pdf_dict_dels(obj, "A")
        section = "annotation fields"
        for annot in page.annots():
            for field, key in (("title", "T"), ("subject", "Subj")):
                text = annot.info.get(field) or ""
                if text and scan(text):
                    doc.xref_set_key(annot.xref, key, "null")
    section = "attachment names"
    _redact_attachment_names(document, scan)
    return {field: count for field, count in counts.items() if count}, pii_counts
