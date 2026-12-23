"""Loads the documents of ONE business. A Knowledge object is tied to that
business's folder when it is made and has no way to read another folder.
"""

from __future__ import annotations

from pathlib import Path

from jarvis.context import Business


class Knowledge:
    def __init__(self, business: Business):
        self._folder = business.folder.resolve()

    def read(self, relative: str) -> str | None:
        """Text of a file inside this business's folder, or None.

        Paths that climb out of the folder ("../other/...") give None.
        """
        path = (self._folder / relative).resolve()
        if not path.is_relative_to(self._folder) or not path.is_file():
            return None
        return path.read_text(encoding="utf-8").strip()

    def persona(self) -> str:
        return self.read("persona.md") or ""

    def documents(self) -> list[tuple[str, str]]:
        """(file name, text) for every knowledge document, in a fixed order
        so the system prompt stays byte-for-byte the same and can be cached."""
        folder = self._folder / "knowledge"
        if not folder.is_dir():
            return []
        # Each file goes through read(), so a link that points into another
        # business's folder is left out instead of followed.
        found = [(p.name, self.read(f"knowledge/{p.name}")) for p in sorted(folder.glob("*.md"))]
        return [(name, text) for name, text in found if text is not None]
