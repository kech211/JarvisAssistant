"""Loads the documents of ONE business. A Knowledge object is tied to that
business's folder when it is made and has no way to read another folder.

Reading never raises: bytes that are not UTF-8 are shown as "�", and a file
that cannot be read at all is skipped and remembered in `unreadable`, so the
pipeline can leave a note for the owner's page.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from jarvis.context import Business


class Knowledge:
    def __init__(self, business: Business):
        self._folder = business.folder.resolve()
        self.unreadable: list[str] = []  # files that were there but could not be read

    def read(self, relative: str) -> str | None:
        """Text of a file inside this business's folder, or None.

        Paths that climb out of the folder ("../other/...") give None.
        """
        try:
            path = (self._folder / relative).resolve()
            if not path.is_relative_to(self._folder) or not path.is_file():
                return None
            return path.read_text(encoding="utf-8", errors="replace").strip()
        except (OSError, ValueError):  # no permission, a broken disk, an odd file name
            if relative not in self.unreadable:
                self.unreadable.append(relative)
            return None

    def persona(self) -> str:
        return self.read("persona.md") or ""

    def documents(self, wanted: Callable[[str], bool] | None = None) -> list[tuple[str, str]]:
        """(file name, text) for the knowledge documents, in a fixed order
        so the system prompt stays byte-for-byte the same and can be cached.
        `wanted` picks documents by file name (None: all of them)."""
        folder = self._folder / "knowledge"
        try:
            names = sorted(p.name for p in folder.glob("*.md")) if folder.is_dir() else []
        except OSError:
            self.unreadable.append("knowledge/")
            return []
        # Each file goes through read(), so a link that points into another
        # business's folder is left out instead of followed.
        found = [(name, self.read(f"knowledge/{name}")) for name in names if wanted is None or wanted(name)]
        return [(name, text) for name, text in found if text is not None]
