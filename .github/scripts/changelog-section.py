"""Print the CHANGELOG.md section of one release; exit 1 if it is missing or empty.

Usage: python3 -I .github/scripts/changelog-section.py X.Y.Z [CHANGELOG.md]

The section runs from the `## [X.Y.Z]` heading to the next `## [` heading, or to the end of
the file without the link references (`[X.Y.Z]: https://...`) that close it. A section with
nothing but headings counts as empty.

The text is printed with each paragraph and each list item on one line: a release page
breaks the line wherever the text does, and the changelog is wrapped at 100 columns.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

_HEADING = re.compile(r"^## \[([^\]]+)\]")
_LINK = re.compile(r"^\[[^\]]+\]: \S+$")
#: a line that starts something new and so is never joined to the line before it
_STARTS = re.compile(r"^\s*(?:[-*+] |\d+[.)] |#|```|~~~|>|\|)")


def unwrap(lines: list[str]) -> list[str]:
    """The lines with every continuation line joined to the one it continues."""
    out: list[str] = []
    fenced = False
    for line in lines:
        fence = line.lstrip().startswith(("```", "~~~"))
        joins = (
            not fenced
            and not fence
            and bool(out)
            and bool(out[-1].strip())
            and bool(line.strip())
            and not out[-1].lstrip().startswith(("#", "```", "~~~", "|"))
            and not _STARTS.match(line)
        )
        if joins:
            out[-1] = f"{out[-1].rstrip()} {line.strip()}"
        else:
            out.append(line)
        if fence:
            fenced = not fenced
    return out


def section(text: str, version: str) -> str | None:
    lines = text.splitlines()
    start = next(
        (i for i, line in enumerate(lines) if (m := _HEADING.match(line)) and m[1] == version),
        None,
    )
    if start is None:
        return None
    body: list[str] = []
    for line in lines[start + 1 :]:
        if _HEADING.match(line):
            break
        body.append(line)
    while body and (not body[-1].strip() or _LINK.match(body[-1])):
        body.pop()
    if not any(line.strip() and not line.startswith("#") for line in body):
        return None
    return "\n".join(unwrap(body)).strip()


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3):
        print(__doc__, file=sys.stderr)
        return 2
    path = Path(argv[2] if len(argv) == 3 else "CHANGELOG.md")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        print(f"{path}: cannot be read ({e.strerror})", file=sys.stderr)
        return 1
    found = section(text, argv[1])
    if not found:
        print(f"{path}: no non-empty section '## [{argv[1]}]'", file=sys.stderr)
        return 1
    print(found)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
