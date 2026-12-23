"""The tracked tree goes to a public repository, so it may hold no real
business names. The maintainer keeps the words to look for in the
git-ignored file private/denylist.txt (one word or phrase per line). Where
that file is absent (a public copy), there is nothing to compare with and
the big test skips.

How a word is looked for:
  - in any letter case;
  - as a whole word, where `_`, digits and punctuation end a word, so
    "sim:name", "NAME_GROUP" and "name2" all count;
  - a word of 5 or more letters also counts anywhere inside a longer word
    or a file path ("namegroup", "tests/name-cases.json").
"""

import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
DENYLIST = REPO / "private" / "denylist.txt"
LETTER = r"[^\W\d_]"
ANYWHERE_FROM_LETTERS = 5  # shorter words are also pieces of ordinary words ("han" in "tahan")


def patterns(words):
    """One regular expression for every denylist entry."""
    found = []
    for word in words:
        # The parts of a phrase may be glued or joined by anything: "toko contoh", "toko_contoh", "TokoContoh".
        body = r"[\W\d_]*".join(re.escape(part) for part in word.split())
        if sum(ch.isalpha() for ch in word) >= ANYWHERE_FROM_LETTERS:
            found.append(re.compile(body, re.IGNORECASE))
        else:
            found.append(re.compile(rf"(?<!{LETTER}){body}(?!{LETTER})", re.IGNORECASE))
    return found


def hits(words, text):
    return [match.group() for pattern in patterns(words) for match in pattern.finditer(text)]


def tracked_files():
    """Every file git tracks or would track (new files that are not ignored)."""
    out = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"], cwd=REPO,
                         capture_output=True, text=True, check=True).stdout
    return [REPO / line for line in out.splitlines() if (REPO / line).is_file()]


def test_the_check_sees_every_disguise():
    words = ["Budiman", "Ria", "Toko Rejeki"]
    for text in ("budiman antar", "sim:BUDIMAN", "Budiman_GROUP", "budiman2", "private/budimancases.json", "xbudimanx",
                 "ria-cases", "RIA_1", "sim:ria", "toko rejeki", "TokoRejeki", "toko_rejeki", "toko-rejeki.json"):
        assert hits(words, text), text
    for text in ("variasi warna", "kriteria", "rejeki toko", "budi man"):  # a short word inside another word is fine
        assert not hits(words, text), text


def test_no_tracked_file_holds_a_private_name():
    if not DENYLIST.exists():
        pytest.skip("private/denylist.txt is not in this copy")
    words = [w.strip() for w in DENYLIST.read_text(encoding="utf-8").splitlines() if w.strip()]
    found = []
    for path in tracked_files():
        name = str(path.relative_to(REPO))
        found += [f"{name}: the file name itself ({hit})" for hit in hits(words, name)]
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue  # not a text file
        for number, line in enumerate(text.splitlines(), start=1):
            found += [f"{name}:{number}: {hit}" for hit in hits(words, line)]
    assert found == []


def test_private_folder_is_ignored_by_git():
    assert "private/" in (REPO / ".gitignore").read_text(encoding="utf-8").split()
