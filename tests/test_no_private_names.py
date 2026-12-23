"""The tracked tree goes to a public repository, so it may hold no real
business names. The maintainer keeps the words to look for in the
git-ignored file private/denylist.txt (one word or phrase per line). Where
that file is absent (a public copy), there is nothing to compare with and
the test skips.
"""

import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
DENYLIST = REPO / "private" / "denylist.txt"


def tracked_files():
    """Every file git tracks or would track (new files that are not ignored)."""
    out = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"], cwd=REPO,
                         capture_output=True, text=True, check=True).stdout
    return [REPO / line for line in out.splitlines() if (REPO / line).is_file()]


def test_no_tracked_file_holds_a_private_name():
    if not DENYLIST.exists():
        pytest.skip("private/denylist.txt is not in this copy")
    words = [w.strip() for w in DENYLIST.read_text(encoding="utf-8").splitlines() if w.strip()]
    # Whole words only, exact letter case: a short name is also a piece of ordinary words.
    pattern = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(w) for w in words) + r")(?!\w)")
    found = []
    for path in tracked_files():
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue  # not a text file
        for number, line in enumerate(text.splitlines(), start=1):
            for hit in pattern.findall(line):
                found.append(f"{path.relative_to(REPO)}:{number}: {hit}")
        if pattern.search(str(path.relative_to(REPO))):
            found.append(f"{path.relative_to(REPO)}: the file name itself")
    assert found == []


def test_private_folder_is_ignored_by_git():
    assert "private/" in (REPO / ".gitignore").read_text(encoding="utf-8").split()
