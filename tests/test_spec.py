"""The spec's ids (Specification.md): each is defined once, and every citation resolves."""

import re
from collections import Counter
from pathlib import Path

SPECS = Path(__file__).resolve().parent.parent / "docs" / "superpowers" / "specs"
DEFINITION = re.compile(r"^\*\*([A-Z]+-\d+)\.\*\*", re.MULTILINE)
CITATION = re.compile(r"\b(?:PKG|REPO|CFG|COL|MET|EVT|RUN)-\d+\b")


def test_every_id_is_unique_and_cited_ids_exist():
    files = sorted(SPECS.glob("*.md"))
    assert files, "no spec files found"
    defined = Counter(
        found for path in files for found in DEFINITION.findall(path.read_text())
    )
    duplicated = sorted(name for name, count in defined.items() if count > 1)
    assert not duplicated, f"ids defined twice: {duplicated}"
    cited = {found for path in files for found in CITATION.findall(path.read_text())}
    assert not cited - defined.keys(), (
        f"cited but never defined: {sorted(cited - defined.keys())}"
    )
