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

from jarvis.context import MIN_PHONE_DIGITS, phone_digits  # noqa: F401  (the one rule for reading a phone number)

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


def _marked(root: Path, business: str, mark: str) -> set[str]:
    try:
        data = json.loads((Path(root) / "local" / "ids.json").read_text(encoding="utf-8"))
        return {str(n) for n in data.get(business, {}).get(mark, [])}
    except (OSError, ValueError, AttributeError, TypeError):
        return set()


def guessed_names(root: Path, business: str) -> set[str]:
    """Names whose ids were worked out by elimination, not said by the
    person. Such a name can still be claimed with the code words."""
    return _marked(root, business, "guessed")


def phone_names(root: Path, business: str) -> set[str]:
    """Names whose ids ALL came from the phone number in the business file
    (the group's member list, or a sender whose number it is). WhatsApp may
    name that person in a message under a form that was not foreseen, so
    such a name can still be claimed with the code words by a sender who is
    nobody yet: there is always a way to become known."""
    return _marked(root, business, "by_phone")


def open_names(root: Path, businesses: Iterable[Any], names: Iterable[str]) -> list[str]:
    """Who of `names` can really be claimed with the code words right now:
    a member without a WhatsApp id, or with one that was only guessed. For
    the line the start prints; names only."""
    wanted = {str(n).strip().lower() for n in names}
    found = set()
    for business in businesses:
        guessed = guessed_names(root, business.key)
        found |= {m.name for m in business.members
                  if m.name.lower() in wanted and (not real_ids(m.ids) or m.name in guessed)}
    return sorted(found)


def add_member_id(root: Path, business: str, name: str, sender_id: str | list[str], guessed: bool = False,
                  by_phone: bool = False) -> bool:
    """Write one learned person (one id, or the forms of their id) into
    local/ids.json. True when something was written. What is allowed
    depends on the proof:

    - the code words (neither flag): only for a name that has no id, or
      whose ids are marked as a guess (they are replaced) or as coming from
      the phone number alone (the new id is added). The mark goes: what the
      person says is final. A name that is taken cannot be taken over.
    - `guessed` (elimination): only for a name that has no id; marked.
    - `by_phone` (the number in the business file): the ids are ADDED to
      what the name has; a guess is replaced. A name that had no id of its
      own is marked "by_phone"; a name the person claimed stays unmarked."""
    path = Path(root) / "local" / "ids.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    entry = data.setdefault(business, {})
    members = entry.setdefault("members", {})
    guesses, phoned = ({str(n) for n in entry.get(mark, [])} for mark in ("guessed", "by_phone"))
    new = [sender_id] if isinstance(sender_id, str) else sorted(sender_id)
    have = list(members.get(name) or [])
    if by_phone:
        have = [] if name in guesses else have
        fresh = sorted({*have, *new})
        if fresh == sorted(have):
            return False
        if not have:
            phoned.add(name)
    elif guessed:
        if have:
            return False
        fresh = new
        guesses.add(name)
    else:
        if have and name not in guesses and name not in phoned:
            return False
        fresh = sorted({*have, *new}) if have and name not in guesses else new
        phoned.discard(name)
    if not guessed:
        guesses.discard(name)
    members[name] = fresh
    for mark, names in (("guessed", guesses), ("by_phone", phoned)):
        entry.pop(mark, None)
        if names:
            entry[mark] = sorted(names)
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
PHONE_FIELDS = ("pn", "phoneNumber", "phone")  # where a member list may carry a bare number (no "@")
PHONE_DOMAINS = ("c.us", "s.whatsapp.net")  # the ids whose first part is the phone number


def member_phones(member: Any) -> set[str]:
    """The phone numbers of one member of the business file, normalised."""
    return {digits for digits in map(phone_digits, getattr(member, "phones", ())) if digits}


_phones = member_phones


def phone_forms(digits: str) -> list[str]:
    """The two plain ids of a phone number, without a ":device" part. A
    message names its sender by one of them when it names a number at all."""
    return [f"{digits}@{domain}" for domain in PHONE_DOMAINS]


def _numbers(person: Any, forms: list[str]) -> set[str]:
    """Every number one entry of the member list shows: the first part of
    each id, and a bare number under "pn" / "phoneNumber" / "phone"."""
    found = {_local(f) for f in forms}
    if isinstance(person, dict):
        for value in (person.get(k) for k in PHONE_FIELDS):
            if not (isinstance(value, str) and "@" in value):
                found.add(phone_digits(value) or "")
    return found - {""}


def waiting_for_phone(business: Any) -> list[Any]:
    """The members who can be found by phone: a usable number in the
    business file and no WhatsApp id yet."""
    return [m for m in business.members if not real_ids(m.ids) and member_phones(m)]


def by_phone(business: Any, participants: Any) -> dict[str, list[str]]:
    """{member name: the ids to store for that person} for each waiting
    member whose phone number shows on exactly ONE person of the group.

    `participants` is WAHA's member list; one person can show under several
    ids, and the phone form is one of them, or the number stands bare under
    "pn" / "phoneNumber" / "phone". The ids to store are every form the
    list shows plus the two plain forms of the matched number
    (`phone_forms`): the list may show "628...:12@s.whatsapp.net" where a
    message says "628...@c.us", and ids are compared as whole texts.
    Nothing is taken on a guess: the person must not be Jarvis or a member
    who is known already, and two waiting members who lead to the same
    person both stay as they are. People who left, and entries that cannot
    be read, match nobody."""
    if not isinstance(participants, list):
        raise ValueError("the group's member list is not a list")
    people = []
    for person in participants:
        if isinstance(person, dict) and person.get("role") == "left":
            continue
        forms = _forms(person)
        people.append((forms, _numbers(person, forms)))
    known = {_local(i) for i in real_ids(business.jarvis_ids)} | {
        _local(i) for m in business.members for i in real_ids(m.ids)}
    claims: dict[int, list[tuple[str, set[str]]]] = {}
    for member in waiting_for_phone(business):
        phones = member_phones(member)
        hits = [n for n, (_, numbers) in enumerate(people) if numbers & phones]
        if len(hits) == 1 and not people[hits[0]][1] & known:
            claims.setdefault(hits[0], []).append((member.name, people[hits[0]][1] & phones))
    return {found[0][0]: sorted({*people[n][0], *(f for digits in found[0][1] for f in phone_forms(digits))})
            for n, found in claims.items() if len(found) == 1}


def label_by_phone(root: Path, businesses_dir: Any, groups: Iterable[str], waha: Any) -> set[str]:
    """At every start (and again later while somebody still waits, see
    Connection): write down the members whose phone number (in the business
    file) shows in the member list of a group Jarvis listens to. They are
    known from then on without writing the code words.

    WAHA is only asked when somebody is waiting: a member with a phone
    number and no id. Anything unclear, or any trouble, changes nothing;
    starting never waits for this or fails because of it.

    Returns the names that may use the code words instead: the members who
    were really looked for and NOT found in a member list that was read.
    When the list could not be read nobody is returned: a name is never
    opened to the code words because WAHA had trouble. The lines printed
    carry names and counts, never a number or an id."""
    left: set[str] = set()
    written: set[str] = set()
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
                    if add_member_id(Path(root), found.business.key, name, forms, by_phone=True):
                        written.add(name)
                        print(f"{name} is known now from the phone number in the business file.", flush=True)
            except Exception as err:  # WAHA trouble, an odd answer, a full disk
                print(f"Nobody was matched by phone number ({type(err).__name__}). It is tried again later;"
                      " no name was opened to the code words because of this.", flush=True)
                continue
            missing = [name for name in waiting if name not in matches]
            if missing:
                print(f"{len(missing)} member(s) with a phone number were not found in the group's member list:"
                      f" each writes '{CODE} <name> @Jarvis' once.", flush=True)
            left |= set(missing)
    except Exception as err:  # the business folders or local/ids.json could not be read
        print(f"Nobody was matched by phone number ({type(err).__name__}).", flush=True)
    return left - written
