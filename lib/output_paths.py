"""Plan DocuCloak output names without exposing matched terms in relative paths."""

import re
import unicodedata
from collections import defaultdict
from pathlib import Path


def _key(name):
    return unicodedata.normalize("NFC", name).casefold()


def plan_outputs(files, input_root, output_root, terms):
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
        return (
            pattern is not None and pattern.search(unicodedata.normalize("NFC", text)) is not None
        )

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

    def allocate(parent, stem, extension=""):
        target = folders[parent]
        masked = (
            pattern.sub("_", unicodedata.normalize("NFC", stem)) if contains_term(stem) else stem
        )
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
        outputs[file] = allocate(rel.parent, original_file_stem(rel), rel.suffix)
    return outputs
