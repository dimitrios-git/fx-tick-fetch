"""The script that turns a CHANGELOG.md section into release notes
(`.github/scripts/changelog-section.py`). It is not part of the package, so a source
distribution has these tests without the script: they are skipped there."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / ".github" / "scripts" / "changelog-section.py"

TEXT = """\
# Changelog

## [Unreleased]

## [0.1.10] - 2027-02-01

### Fixed

- One thing that is
  wrapped over
  three lines.
- Another.
  - A sub-item
    with a second line.

1. The first of a numbered
   list.
2. The second.
3) The third, with a bracket.

* A starred item
  over two lines.
* Another starred one.
+ An item with a plus.

> A quote of
> two lines.

A paragraph
of two lines.

```
code stays
  as it is
```
A paragraph right under the fence
that is wrapped.

| a | b |
|---|---|
| 1 | 2 |

See the table:
| c | d |
|---|---|
| 3 | 4 |
Text right under the table
on two lines.

### [2.0.0] is a heading of level three, and no release
Text right under the heading
on two lines.

[not a link reference]: inside the section
## A heading of level two that is no release

## [0.1.1] - 2027-01-01

### Added

## [0.1.0] - 2026-12-01

First release.

[Unreleased]: https://example.invalid/compare/v0.1.10...HEAD
[0.1.10]: https://example.invalid/releases/tag/v0.1.10
"""


@pytest.fixture(scope="module")
def script() -> ModuleType:
    if not SCRIPT.is_file():
        pytest.skip("the script is not in a source distribution")
    spec = importlib.util.spec_from_file_location("changelog_section", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_section_is_printed_with_one_line_for_each_paragraph_and_item(script: ModuleType) -> None:
    assert script.section(TEXT, "0.1.10") == "\n".join(
        [
            "### Fixed",
            "",
            "- One thing that is wrapped over three lines.",
            "- Another.",
            "  - A sub-item with a second line.",
            "",
            "1. The first of a numbered list.",
            "2. The second.",
            "3) The third, with a bracket.",
            "",
            "* A starred item over two lines.",
            "* Another starred one.",
            "+ An item with a plus.",
            "",
            "> A quote of",
            "> two lines.",
            "",
            "A paragraph of two lines.",
            "",
            "```",
            "code stays",
            "  as it is",
            "```",
            "A paragraph right under the fence that is wrapped.",
            "",
            "| a | b |",
            "|---|---|",
            "| 1 | 2 |",
            "",
            "See the table:",
            "| c | d |",
            "|---|---|",
            "| 3 | 4 |",
            "Text right under the table on two lines.",
            "",
            "### [2.0.0] is a heading of level three, and no release",
            "Text right under the heading on two lines.",
            "",
            "[not a link reference]: inside the section",
            "## A heading of level two that is no release",
        ]
    )


def test_the_last_section_ends_before_the_link_references(script: ModuleType) -> None:
    assert script.section(TEXT, "0.1.0") == "First release."


def test_a_version_is_matched_whole(script: ModuleType) -> None:
    assert script.section(TEXT, "0.1") is None
    assert script.section(TEXT, "0.1.1") is None  # there, and nothing in it but a heading
    assert script.section(TEXT, "Unreleased") is None
    assert script.section(TEXT, "9.9.9") is None


def test_the_exit_code_says_whether_there_are_notes(
    script: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "CHANGELOG.md"
    path.write_text(TEXT, encoding="utf-8")
    assert script.main(["x", "0.1.0", str(path)]) == 0
    assert capsys.readouterr().out == "First release.\n"
    assert script.main(["x", "0.1.1", str(path)]) == 1
    assert "no non-empty section '## [0.1.1]'" in capsys.readouterr().err
    assert script.main(["x", "0.1.0", str(tmp_path / "missing.md")]) == 1
    assert "cannot be read" in capsys.readouterr().err
    assert script.main(["x"]) == 2
    assert "Usage:" in capsys.readouterr().err


def test_the_real_changelog_has_notes_for_the_version_of_the_package(script: ModuleType) -> None:
    from fx_tick_fetch import __version__

    changelog = SCRIPT.parent.parent.parent / "CHANGELOG.md"
    notes = script.section(changelog.read_text(encoding="utf-8"), __version__)
    assert notes
    assert notes.startswith("First release.") or "###" in notes
    # no item is left wrapped: every line that is not blank starts an item, a heading or a paragraph
    assert all(
        not line.startswith("  ") or line.lstrip().startswith("- ") for line in notes.split("\n")
    )
