"""Learning who is who from the code words ("halo lab <name> @Jarvis").

Two helpers around the ids in local/ (never in the repository):

- notes kept while `discover` listens, so a restart during learning loses
  nobody who was already heard;
- adding ONE person later, while Jarvis runs, to local/ids.json. Only a
  name that has no id at all can be learned this way, and only by a sender
  who is nobody yet: a name that is taken cannot be taken over.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

CODE = "halo lab"
PROGRESS_FILE = "learning.json"


def claimed_name(text: str, names: dict[str, str]) -> str | None:
    """The member name written after the code words, or None. `names` maps
    lower-case names to their spelling in business.json."""
    words = text.lower().strip()
    if not words.startswith(CODE):
        return None
    rest = words[len(CODE):].split()
    return names.get(rest[0]) if rest else None


def _write(path: Path, data: dict) -> None:
    """All or nothing: a file that is being written is never the one read."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = path.with_name(path.name + ".new")
    with open(fresh, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=1)
        handle.flush()
        os.fsync(handle.fileno())
    fresh.replace(path)


def save_progress(root: Path, business: str, group_name: str, groups: set[str], jarvis_ids: set[str],
                  members: dict[str, set[str]]) -> None:
    _write(Path(root) / "local" / PROGRESS_FILE, {
        "business": business, "group_name": group_name, "groups": sorted(groups), "jarvis": sorted(jarvis_ids),
        "members": {name: sorted(ids) for name, ids in members.items()}})


def load_progress(root: Path, business: str, group_name: str) -> tuple[set[str], set[str], dict[str, set[str]]]:
    """(groups, Jarvis's ids, members) heard before a restart. Notes for
    another business or group, or a file that cannot be read, count as none."""
    try:
        data = json.loads((Path(root) / "local" / PROGRESS_FILE).read_text(encoding="utf-8"))
        if data["business"] != business or data["group_name"] != group_name:
            raise ValueError
        return (set(map(str, data["groups"])), set(map(str, data["jarvis"])),
                {str(name): set(map(str, ids)) for name, ids in data["members"].items()})
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return set(), set(), {}


def clear_progress(root: Path) -> None:
    (Path(root) / "local" / PROGRESS_FILE).unlink(missing_ok=True)


def add_member_id(root: Path, business: str, name: str, sender_id: str) -> bool:
    """Write one learned person into local/ids.json. False, and nothing
    written, when that name has an id there already."""
    path = Path(root) / "local" / "ids.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    members = data.setdefault(business, {}).setdefault("members", {})
    if members.get(name):
        return False
    members[name] = [sender_id]
    _write(path, data)
    return True
