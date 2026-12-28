"""Plan DocuCloak output names without exposing matched terms or detected values."""

import re
import unicodedata
from collections import defaultdict
from pathlib import Path

from . import pii


def _key(name):
    return unicodedata.normalize("NFC", name).casefold()


def _mask_pii(text, pii_kinds):
    text = unicodedata.normalize("NFC", text)
    for match in reversed(pii.find_pii(text, pii_kinds)):
        text = text[: match.start] + "_" + text[match.end :]
    return text


def plan_outputs(files, input_root, output_root, terms, pii_kinds=()):
    pattern = (
        re.compile(
            "|".join(
                re.escape(unicodedata.normalize("NFC", term))
                for term in sorted(terms, key=len, reverse=True)
            ),
            re.I,
        )
        if terms
        else None
    )
    rel_paths = {file: file.relative_to(input_root) for file in files}
    regular = defaultdict(set)
    folders = {Path(): output_root}
    used = defaultdict(set)

    def contains_term(text):
        normalized = unicodedata.normalize("NFC", text)
        if pattern is not None and pattern.search(normalized):
            return True
        return bool(pii.find_pii(normalized, pii_kinds))

    def original_file_stem(relative):
        return relative.stem + "_redacted"

    # Reserve unchanged names before sanitized names are allocated so a masked
    # name cannot take a sibling's existing, unrelated name.
    for rel in rel_paths.values():
        for directory in rel.parents:
            if directory.name and not contains_term(directory.name):
                regular[directory.parent].add(_key(directory.name))
        stem = original_file_stem(rel)
        if not contains_term(stem):
            regular[rel.parent].add(_key(stem + rel.suffix))

    def allocate(parent, name_stem, extension="", suffix=""):
        target = folders[parent]
        stem = name_stem + suffix
        # Detectors see the name as it was, before "_redacted" is added
        masked = (
            _mask_pii(name_stem, pii_kinds) + suffix
            if pii.find_pii(unicodedata.normalize("NFC", name_stem), pii_kinds)
            else stem
        )
        if pattern is not None and pattern.search(unicodedata.normalize("NFC", masked)):
            masked = pattern.sub("_", unicodedata.normalize("NFC", masked))
        changed = masked != stem
        if contains_term(masked) or masked in ("", ".", ".."):
            masked = next(
                (
                    name
                    for name in ("redacted", "output", "file", "item", "_", "-")
                    if not contains_term(name)
                ),
                None,
            )
            if masked is None:
                raise ValueError("No safe output name is available")
            changed = True
        for index in range(10_000):
            trial = f"{masked}_{index + 1}" if index else masked
            if contains_term(trial):
                continue
            name = trial + extension
            key = _key(name)
            path = target / name
            if key in used[parent] or path.is_symlink():
                continue
            if (changed or index) and (key in regular[parent] or path.exists()):
                continue
            used[parent].add(key)
            return path
        raise ValueError("No unique safe output name is available")

    outputs = {}
    for file, rel in sorted(rel_paths.items(), key=lambda pair: pair[1].as_posix()):
        for directory in reversed(rel.parents):
            if directory not in folders:
                folders[directory] = allocate(directory.parent, directory.name)
        outputs[file] = allocate(rel.parent, rel.stem, rel.suffix, "_redacted")
    return outputs
