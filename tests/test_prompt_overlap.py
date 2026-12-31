"""Prompt examples must not share wording with a test case.

A model that has seen a test chat inside its own prompt is being shown the
answer. So no 4 words in a row of any test chat message may appear in a
prompt file (or in the design and readme examples). A sequence that turns up
in more than 3 cases of a file is everyday chat ("ya pak besok aku") and is
ignored. Case files that are not in this copy are skipped silently.
"""

import json
import re
from collections import defaultdict

import pytest

from tests.conftest import REPO

WORDS_IN_A_ROW = 4
COMMON_IF_IN_MORE_CASES_THAN = 3
CASE_FILES = [REPO / "evals" / "cases" / "example-cases.json", REPO / "evals" / "cases" / "example-expense-cases.json",
              REPO / "evals" / "cases" / "example-router-cases.json",
              *sorted((REPO / "private" / "cases").glob("*.json"))]
PROMPT_FILES = sorted((REPO / "prompts").rglob("*.md"))
DOC_FILES = [REPO / "DESIGN.md", REPO / "README.md"]


def words(text):
    """Lower case, punctuation gone: "Ak belikan, nanti!" -> ak belikan nanti."""
    return re.findall(r"[^\W_]+", str(text).casefold())


def runs(text):
    w = words(text)
    return {" ".join(w[n:n + WORDS_IN_A_ROW]) for n in range(len(w) - WORDS_IN_A_ROW + 1)}


def chat_runs(case_file):
    """Every 4-word run of the chat messages of one case file that is
    particular to at most 3 of its cases."""
    cases = json.loads(case_file.read_text(encoding="utf-8")).get("cases") or []
    seen_in = defaultdict(set)
    for number, case in enumerate(cases):
        for entry in case.get("chat") or []:
            for key in ("text", "transcript"):
                for run in runs(entry.get(key) or ""):
                    seen_in[run].add(number)
    return {run for run, where in seen_in.items() if len(where) <= COMMON_IF_IN_MORE_CASES_THAN}


def collisions(files):
    found = []
    for case_file in CASE_FILES:
        if not case_file.exists():
            continue
        particular = chat_runs(case_file)
        for path in files:
            for run in sorted(runs(path.read_text(encoding="utf-8")) & particular):
                found.append(f"{path.relative_to(REPO)} shares \"{run}\" with a chat in {case_file.name}")
    return found


def test_no_prompt_file_shares_four_words_in_a_row_with_a_test_chat():
    assert PROMPT_FILES
    assert collisions(PROMPT_FILES) == []


def test_design_and_readme_examples_share_no_four_words_with_a_test_chat():
    assert collisions(DOC_FILES) == []


def test_the_check_itself_sees_a_shared_run(tmp_path):
    assert runs("Ak belikan, nanti ya!") == {"ak belikan nanti ya"}
    assert "ak belikan nanti ya" in runs("x: ak  BELIKAN nanti-ya dong")
