"""Tests for the release notes script and the changelog it reads."""

from __future__ import annotations

import re
import runpy
from pathlib import Path

import pytest

_ROOT = Path(__file__).parents[1]
_OLD = "# What's New\n\nIntro.\n\n## v0.1.0 (2026-04-16)\n\n### New Features\n\n- First\n"


def _script(name: str) -> dict:
    return runpy.run_path(str(_ROOT / "scripts" / f"{name}.py"))


def test_release_notes_are_the_section_body():
    notes = _script("release_notes")["release_notes"]
    changelog = _OLD.replace(
        "## v0.1.0", "## v0.2.0 (2026-12-11)\n\nSummary.\n\n- Second\n\n## v0.1.0"
    )
    assert notes(changelog, "v0.2.0") == "Summary.\n\n- Second\n"
    assert notes(changelog, "v0.1.0") == "### New Features\n\n- First\n"
    with pytest.raises(ValueError, match=r"no v0\.3\.0 section"):
        notes(changelog, "v0.3.0")


def test_every_release_in_the_changelog_has_notes():
    text = (_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    versions = re.findall(r"^## (v\d+\.\d+\.\d+) \(\d{4}-\d{2}-\d{2}\)$", text, flags=re.MULTILINE)
    assert "v0.4.0" in versions
    assert all(_script("release_notes")["release_notes"](text, v).strip() for v in versions)


def test_release_notes_put_each_paragraph_and_item_on_one_line():
    notes = _script("release_notes")["release_notes"]
    changelog = _OLD.replace(
        "## v0.1.0",
        "## v0.2.0 (2026-12-11)\n\nA summary that\nwraps.\n\n### Bug Fixes\n\n"
        "- An entry that\n  wraps ([#1](u)).\n- Another.\n\n## v0.1.0",
    )
    assert notes(changelog, "v0.2.0") == (
        "A summary that wraps.\n\n### Bug Fixes\n\n- An entry that wraps ([#1](u)).\n- Another.\n"
    )
