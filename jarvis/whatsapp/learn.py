"""Learning who is who from the code words ("halo lab <name> @Jarvis").

Helpers around the ids in local/ (never in the repository):

- notes kept while `discover` listens, so a restart during learning loses
  nobody who was already heard;
- adding ONE person later, while Jarvis runs, to local/ids.json. Only a
  name that has no id at all can be learned this way, and only by a sender
  who is nobody yet: a name that is taken cannot be taken over;
- at start, finding a member in the group's member list by the phone
  number in the business file, so that person need not write anything.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Any, Iterable

CODE = "halo lab"
PROGRESS_FILE = "learning.json"


def claimed_name(text: str, names: dict[str, str]) -> str | None:
    """The member name written after the code words, or None. `names` maps
    lower-case names to their spelling in business.json."""
    words = text.lower().strip()
    if not words.startswith(CODE + " "):
        return None
    rest = words[len(CODE):].split()
    return names.get(rest[0].strip(".,!?:;")) if rest else None


def _write(path: Path, data: dict) -> None:
    """All or nothing: a file that is being written is never the one read."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = path.with_name(path.name + ".new")
    with open(fresh, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=1)
        handle.flush()
        os.fsync(handle.fileno())
    if path.exists():
        shutil.copymode(path, fresh)  # other programs that read it keep their access
    fresh.replace(path)


def save_progress(root: Path, business: str, group_name: str, groups: set[str], jarvis_ids: set[str],
                  members: dict[str, set[str]], now: float | None = None) -> None:
    _write(Path(root) / "local" / PROGRESS_FILE, {
        "saved_at": time.time() if now is None else now, "business": business, "group_name": group_name, "groups": sorted(groups), "jarvis": sorted(jarvis_ids),
        "members": {name: sorted(ids) for name, ids in members.items()}})


MAX_AGE = 24 * 3600  # notes older than a day belong to an earlier attempt, not to this one


def load_progress(root: Path, business: str, group_name: str,
                  now: float | None = None) -> tuple[set[str], set[str], dict[str, set[str]]]:
    """(groups, Jarvis's ids, members) heard before a restart. Notes for
    another business or group, notes older than a day, notes that name more
    than one group, or a file that cannot be read, count as none."""
    try:
        data = json.loads((Path(root) / "local" / PROGRESS_FILE).read_text(encoding="utf-8"))
        age = (time.time() if now is None else now) - float(data["saved_at"])
        lists = [data["groups"], data["jarvis"], *data["members"].values()]
        if (data["business"] != business or data["group_name"] != group_name or not 0 <= age <= MAX_AGE
                or len(data["groups"]) != 1 or not all(isinstance(x, list) for x in lists)):
            raise ValueError
        return (set(map(str, data["groups"])), set(map(str, data["jarvis"])),
                {str(name): set(map(str, ids)) for name, ids in data["members"].items() if ids})
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return set(), set(), {}


def clear_progress(root: Path) -> None:
    (Path(root) / "local" / PROGRESS_FILE).unlink(missing_ok=True)


def guessed_names(root: Path, business: str) -> set[str]:
    """Names whose ids were worked out by elimination, not said by the
    person. Such a name can still be claimed with the code words."""
    try:
        data = json.loads((Path(root) / "local" / "ids.json").read_text(encoding="utf-8"))
        return {str(n) for n in data.get(business, {}).get("guessed", [])}
    except (OSError, ValueError, AttributeError, TypeError):
        return set()


def add_member_id(root: Path, business: str, name: str, sender_id: str | list[str], guessed: bool = False) -> bool:
    """Write one learned person (one id, or the forms of their id) into
    local/ids.json. False, and nothing written, when that name has an id
    there already, unless that id was only a guess: what the person says
    with the code words replaces a guess. `guessed` marks this write as one."""
    path = Path(root) / "local" / "ids.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    entry = data.setdefault(business, {})
    members, guesses = entry.setdefault("members", {}), [str(n) for n in entry.get("guessed", [])]
    if members.get(name) and (guessed or name not in guesses):
        return False
    members[name] = [sender_id] if isinstance(sender_id, str) else sorted(sender_id)
    guesses = sorted({*guesses, name} if guessed else set(guesses) - {name})
    entry.pop("guessed", None)
    if guesses:
        entry["guessed"] = guesses
    _write(path, data)
    return True


def write_result(root: Path, session: str, business: str, group_name: str, groups: set[str], jarvis_ids: set[str],
                 members: dict[str, set[str]]) -> None:
    """The two files `discover` ends with. ids.json first: whatsapp.json is
    what says "learning is done", so it must never exist without the ids."""
    local = Path(root) / "local"
    _write(local / "ids.json", {business: {
        "groups": {group_name: sorted(groups)}, "jarvis": sorted(jarvis_ids),
        "members": {name: sorted(ids) for name, ids in members.items()}}})
    _write(local / "whatsapp.json", {"session": session, "listen_groups": sorted(groups), "dry_run": True})
    clear_progress(root)


# --- the one member nobody introduced ---------------------------------------
ID_FIELDS = ("id", "pn", "lid", "jid", "phoneNumber")


def _local(wa_id: str) -> str:
    return wa_id.split("@")[0].split(":")[0]


def _forms(person: Any) -> list[str]:
    """Every id WAHA shows for one entry of a group's member list ("...@lid",
    "628...@c.us"); none when the entry cannot be read."""
    if not isinstance(person, dict):
        return []
    return sorted({v for v in (person.get(k) for k in ID_FIELDS) if isinstance(v, str) and "@" in v})


def real_ids(ids: Iterable[str]) -> list[str]:
    """Only real WhatsApp ids ("...@lid", "...@c.us"). A business file may
    also carry stand-in ids for the simulator ("sim:name"): those say
    nothing about who somebody is on WhatsApp and never count."""
    return [i for i in ids if isinstance(i, str) and "@" in i]


def by_elimination(business: Any, participants: Any, names: Iterable[str]) -> tuple[tuple[str, list[str]] | None, str]:
    """When exactly ONE person in the group has no name yet and exactly ONE
    asked-for name has no id yet, they belong together. Returns
    ((name, ids), counts) or (None, counts); `counts` is safe for a log.

    `participants` is WAHA's member list. One person can show under two ids
    (a "@lid" and a phone form): a person counts as known when any form
    matches, and the unnamed one keeps every form. Nothing is guessed unless
    the list adds up exactly: Jarvis and every person who has ids are each
    found once, and one more person is there. An entry that cannot be read,
    or a known person who is not found (their id may be stored in another
    form), means the list cannot be trusted."""
    wanted = {str(n).strip().lower() for n in names}
    open_names = [m.name for m in business.members if not real_ids(m.ids) and m.name.lower() in wanted]
    people, readable = [], isinstance(participants, list)
    for person in participants if readable else []:
        if isinstance(person, dict) and person.get("role") == "left":
            continue
        forms = _forms(person)
        if not forms:
            readable = False
        people.append(forms)
    def found(ids: Iterable[str]) -> int:
        own = {_local(i) for i in ids}
        return sum(1 for forms in people if any(_local(f) in own for f in forms))
    with_ids = [m for m in business.members if real_ids(m.ids)]
    jarvis_ids = real_ids(business.jarvis_ids)
    jarvis_found = found(jarvis_ids) if jarvis_ids else 0
    known_found = [found(real_ids(m.ids)) for m in with_ids]
    known = {_local(i) for i in jarvis_ids} | {_local(i) for m in with_ids for i in real_ids(m.ids)}
    unnamed = [forms for forms in people if not any(_local(f) in known for f in forms)]
    adds_up = (readable and jarvis_found == 1 and all(n == 1 for n in known_found)
               and len(people) == len(with_ids) + 2)
    counts = (f"{len(people)} in the group, {len(unnamed)} without a name, {len(open_names)} names without an id,"
              f" {sum(1 for n in known_found if n == 1)} of {len(with_ids)} known people found,"
              f" Jarvis {'found' if jarvis_found == 1 else 'NOT found'}"
              + ("" if readable else ", the list could not be read fully"))
    if len(open_names) == 1 and len(unnamed) == 1 and adds_up:
        return (open_names[0], unnamed[0]), counts
    return None, counts


def label_unnamed(root: Path, businesses_dir: Any, groups: Iterable[str], waha: Any, names: Iterable[str]) -> None:
    """At start: give the one group member nobody introduced the one name
    that is still open. Anything unclear, or any trouble, changes nothing;
    starting never waits for this or fails because of it."""
    from jarvis.context import Registry

    names = [str(n) for n in names if str(n).strip()]
    if not names:
        return  # nobody was asked for
    try:
        for group in groups:
            found = Registry.load(Path(root), businesses_dir).resolve(group, "")
            if found is None:
                continue
            wanted = {n.strip().lower() for n in names}
            roster = {m.name.lower() for m in found.business.members}
            if wanted - roster:
                print(f"JARVIS_SETUP_NAMES has {len(wanted - roster)} name(s) this business does not know:"
                      " nobody is labelled.", flush=True)
                continue
            if not any(not real_ids(m.ids) and m.name.lower() in wanted for m in found.business.members):
                # Everybody asked for has a WhatsApp id: nothing to ask WAHA.
                print("Everybody named in JARVIS_SETUP_NAMES has a WhatsApp id: nobody is left to label.", flush=True)
                continue
            match, counts = by_elimination(found.business, waha.group_participants(group), names)
            if match is None:
                print(f"Nobody was labelled without an introduction: {counts}.", flush=True)
            elif add_member_id(Path(root), found.business.key, match[0], match[1], guessed=True):
                print(f"{match[0]} is known now without an introduction: the only member of the group who had"
                      f" no name ({counts}). If that is wrong, the real {match[0]} writes"
                      f" '{CODE} {match[0]} @Jarvis' once and takes the name over.", flush=True)
    except Exception as err:  # WAHA trouble, an odd answer, a full disk
        print(f"Nobody was labelled without an introduction ({type(err).__name__}).", flush=True)


# --- members found by the phone number in the business file -----------------
MIN_PHONE_DIGITS = 8  # shorter than this is not a mobile number, and could match an id by accident


def phone_digits(written: Any) -> str | None:
    """A phone number as WhatsApp writes it inside an id: digits only, with
    the country code. "0812-0000-0001", "+62 812 0000 0001" and "81200000001"
    are all 6281200000001. A number written with "+" or "00" keeps its own
    country code; without one it is taken as Indonesian (62). Anything that
    is not plainly a phone number is None and matches nobody."""
    if isinstance(written, bool) or not isinstance(written, (str, int)):
        return None
    text = str(written).strip()
    abroad = text.startswith("+")
    digits = text.translate({ord(ch): None for ch in "+ -.()"})
    if not digits.isascii() or not digits.isdigit():
        return None
    if digits.startswith("00"):
        digits, abroad = digits[2:], True
    if not abroad and digits.startswith("0"):
        digits = "62" + digits[1:]
    elif not abroad and digits.startswith("8"):
        digits = "62" + digits
    return digits if len(digits) >= MIN_PHONE_DIGITS else None


def _phones(member: Any) -> set[str]:
    return {digits for digits in map(phone_digits, getattr(member, "phones", ())) if digits}


def waiting_for_phone(business: Any) -> list[Any]:
    """The members who can be found by phone: a usable number in the
    business file and no WhatsApp id yet."""
    return [m for m in business.members if not real_ids(m.ids) and _phones(m)]


def by_phone(business: Any, participants: Any) -> dict[str, list[str]]:
    """{member name: every id form of that person} for each waiting member
    whose phone number shows on exactly ONE person of the group.

    `participants` is WAHA's member list; one person can show under several
    ids, and the phone form is one of them. Nothing is taken on a guess: the
    person must not be Jarvis or a member who is known already, and two
    waiting members who lead to the same person both stay as they are.
    People who left, and entries that cannot be read, match nobody."""
    if not isinstance(participants, list):
        raise ValueError("the group's member list is not a list")
    people = [_forms(p) for p in participants if not (isinstance(p, dict) and p.get("role") == "left")]
    known = {_local(i) for i in real_ids(business.jarvis_ids)} | {
        _local(i) for m in business.members for i in real_ids(m.ids)}
    claims: dict[int, list[str]] = {}
    for member in waiting_for_phone(business):
        phones = _phones(member)
        hits = [n for n, forms in enumerate(people) if any(_local(f) in phones for f in forms)]
        if len(hits) == 1 and not any(_local(f) in known for f in people[hits[0]]):
            claims.setdefault(hits[0], []).append(member.name)
    return {names[0]: people[n] for n, names in claims.items() if len(names) == 1}


def label_by_phone(root: Path, businesses_dir: Any, groups: Iterable[str], waha: Any) -> set[str]:
    """At every start: write down the members whose phone number (in the
    business file) shows in the member list of a group Jarvis listens to.
    They are known from then on without writing the code words.

    WAHA is only asked when somebody is waiting: a member with a phone
    number and no id. Anything unclear, or any trouble, changes nothing;
    starting never waits for this or fails because of it. Returns the names
    still waiting, who may use the code words instead. The lines printed
    carry names and counts, never a number or an id."""
    left: set[str] = set()
    try:
        from jarvis.context import Registry

        for group in groups:
            # Read again for each group: what was just written counts for the next one.
            found = Registry.load(Path(root), businesses_dir).resolve(group, "")
            waiting = [m.name for m in waiting_for_phone(found.business)] if found else []
            if not waiting:
                continue  # nobody to look for: WAHA is not asked
            try:
                matches = by_phone(found.business, waha.group_participants(group))
                for name, forms in matches.items():
                    if add_member_id(Path(root), found.business.key, name, forms):
                        print(f"{name} is known now from the phone number in the business file.", flush=True)
            except Exception as err:  # WAHA trouble, an odd answer, a full disk
                matches = {}
                print(f"Nobody was matched by phone number ({type(err).__name__}).", flush=True)
            else:
                missing = [name for name in waiting if name not in matches]
                if missing:
                    print(f"{len(missing)} member(s) with a phone number were not found in the group's member list:"
                          f" each writes '{CODE} <name> @Jarvis' once.", flush=True)
            left |= {name for name in waiting if name not in matches}
    except Exception as err:  # the business folders or local/ids.json could not be read
        print(f"Nobody was matched by phone number ({type(err).__name__}).", flush=True)
    return left
