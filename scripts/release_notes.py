"""Print the CHANGELOG.md section for a release tag.

Usage:
    python scripts/release_notes.py vX.Y.Z
"""

import sys
from pathlib import Path

CHANGELOG_PATH = Path(__file__).parent.parent / "CHANGELOG.md"


def get_release_notes(tag: str) -> str:
    lines: list[str] = []
    found = False

    with open(CHANGELOG_PATH, encoding="utf-8") as f:
        for line in f.read().splitlines():
            if line.startswith("# "):
                if found:
                    break
                found = line == f"# {tag}"
                continue
            if found:
                lines.append(line)

    if not found:
        raise ValueError(f"No `# {tag}` section in {CHANGELOG_PATH.name}")

    notes = "\n".join(lines).strip()
    if not notes:
        raise ValueError(f"Empty `# {tag}` section in {CHANGELOG_PATH.name}")

    return notes


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    print(get_release_notes(sys.argv[1]))
