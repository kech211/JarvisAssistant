"""Where the business folders and the understanding-test cases are read from.

Real business data is private. It lives in the git-ignored folder `private/`
(or anywhere else, named by an environment variable). The tracked tree only
holds an invented example business, so a fresh copy of the code still runs.
One place decides this, so the simulator and the evals always agree.
"""

from __future__ import annotations

import os
from pathlib import Path

BUSINESSES_DIR_ENV = "JARVIS_BUSINESSES_DIR"
PRIVATE_CASES_GLOB = "private/cases/*-understanding-cases.json"  # the maintainer's own test file, never tracked
EXAMPLE_CASES = "evals/cases/example-cases.json"


def businesses_dir(root: Path | str) -> Path:
    """The folder named in JARVIS_BUSINESSES_DIR, else <root>/private/businesses
    when it exists, else <root>/businesses (the invented example)."""
    named = os.environ.get(BUSINESSES_DIR_ENV, "").strip()
    if named:
        return Path(named)
    private = Path(root) / "private" / "businesses"
    return private if private.is_dir() else Path(root) / "businesses"


def private_cases_file(root: Path | str) -> Path | None:
    """The maintainer's own test file under private/cases/, when it is here.
    Its name carries the business, so it is found by pattern, not by name."""
    found = sorted(Path(root).glob(PRIVATE_CASES_GLOB))
    return found[0] if found else None


def cases_file(root: Path | str) -> Path:
    """The private test file when it is here, else the invented example cases."""
    return private_cases_file(root) or Path(root) / EXAMPLE_CASES
