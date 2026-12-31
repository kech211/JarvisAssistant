"""The business registry: which group belongs to which business, and who a
sender is. This is fixed code on purpose. The model is never asked to work
out which business a message belongs to.
"""

from __future__ import annotations

import json
import os
import unicodedata
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Mapping
from zoneinfo import ZoneInfo


class RegistryError(Exception):
    """The businesses/ folder is set up wrongly. Loading stops."""


# Extras a business switches on with "features" in business.json. A business
# that names none is sent exactly the prompts it was sent before they existed.
KNOWN_FEATURES = ("expenses", "photos")


@dataclass(frozen=True)
class Member:
    name: str
    role: str
    address_as: str  # how Jarvis addresses this person, for example "Ko"
    ids: tuple[str, ...]  # platform ids of this person
    display_names: tuple[str, ...]  # names WhatsApp may show for them
    called: tuple[str, ...]  # nicknames used in the chat
    # Phone numbers as written in business.json, to find this person in the group's member list (see
    # whatsapp/learn.py). Private: they are left out of repr, so no log line or error text can show them.
    phones: tuple[str, ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class Business:
    key: str
    name: str
    timezone: str
    groups: tuple[tuple[str, str], ...]  # (group id, group name)
    jarvis_ids: tuple[str, ...]
    jarvis_names: tuple[str, ...]
    members: tuple[Member, ...]
    specialists: tuple[str, ...]
    folder: Path
    private_terms: tuple[str, ...] = ()  # words that must never leave in a web search (see privacy.py)
    features: tuple[str, ...] = ()  # opt-in extras, each one of KNOWN_FEATURES ("expenses", "photos")
    # Members whose payments normally come out of the business's own money (the finance people):
    # an expense they pay is owed back to nobody. Everyone else is owed what they paid (see
    # DESIGN.md, "Reimbursement"). Only read for a business with the "expenses" feature.
    pays_from_business: tuple[str, ...] = ()

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def member_by_sender(self, sender_id: str) -> Member | None:
        return next((m for m in self.members if sender_id in m.ids), None)

    def id_for_name(self, name: str) -> str:
        """The simulator and the evals name senders ("Dimas"); this gives the
        platform id to send as. Somebody not on the roster gets a made-up id,
        so they arrive as an unknown sender, like on WhatsApp."""
        if _plain(name) in {_plain(n) for n in self.jarvis_names} and self.jarvis_ids:
            return self.jarvis_ids[0]
        member = self.find_member(name)
        return member.ids[0] if member and member.ids else "sim:unknown-" + "-".join(_plain(name).split())

    def find_member(self, text: str | None) -> Member | None:
        """Resolve a name or nickname ("dim", "@Dimas") to a member.

        Only whole-word matches count, and a nickname shared by two people
        resolves to nobody, so a wrong owner is never guessed.
        """
        wanted = _plain(text)
        if not wanted:
            return None
        hits = [m for m in self.members
                if wanted in {_plain(n) for n in (m.name, *m.called, *m.display_names)}]
        return hits[0] if len(hits) == 1 else None


@dataclass(frozen=True)
class Resolved:
    business: Business
    member: Member | None  # None: Jarvis itself, or somebody not on the roster
    is_jarvis: bool


def _plain(text: str | None) -> str:
    return " ".join((text or "").lower().replace("@", " ").split())


class Registry:
    def __init__(self, businesses: list[Business]):
        self._by_key: dict[str, Business] = {}
        self._by_group: dict[str, Business] = {}
        for b in businesses:
            if b.key in self._by_key:
                raise RegistryError(f"business key used twice: {b.key}")
            self._by_key[b.key] = b
            for group_id, _ in b.groups:
                other = self._by_group.get(group_id)
                if other is not None:
                    raise RegistryError(
                        f"group id {group_id} is claimed by both {other.key} and {b.key}")
                self._by_group[group_id] = b

    @classmethod
    def load(cls, root: Path | str, businesses_dir: Path | str | None = None, local_ids: bool = True,
             env: Mapping[str, str] | None = None) -> "Registry":
        """Read every <businesses_dir>/<folder>/business.json.

        The business folders hold private data, so they may live outside the
        code: `businesses_dir` says where (default: <root>/businesses).
        `local_ids=False` leaves <root>/local/ids.json unread (the evals:
        their cases use the ids in business.json). `env` is where the
        setting JARVIS_BUSINESS_NAMES is read from (default: the
        environment of this program).
        """
        root = Path(root)
        folder = Path(businesses_dir) if businesses_dir else root / "businesses"
        if not folder.is_dir():
            raise RegistryError(f"business folder not found: {folder} (check the --businesses option and the "
                                "JARVIS_BUSINESSES_DIR environment variable)")
        overlay = _read_overlay(root) if local_ids else {}
        found = []
        for path in sorted(folder.glob("*/business.json")):
            data = json.loads(path.read_text(encoding="utf-8"))
            found.append(_build(data, path.parent, overlay.pop(data.get("key"), {})))
        if overlay:
            raise RegistryError(f"local/ids.json names unknown businesses: {sorted(overlay)}")
        return cls(_renamed(found, (os.environ if env is None else env).get(NAMES_ENV)))

    def get(self, key: str) -> Business:
        return self._by_key[key]

    def all(self) -> list[Business]:
        return list(self._by_key.values())

    def resolve(self, group_id: str, sender_id: str) -> Resolved | None:
        """None means the group is not ours and the message is ignored."""
        business = self._by_group.get(group_id)
        if business is None:
            return None
        if sender_id in business.jarvis_ids:
            return Resolved(business, None, True)
        return Resolved(business, business.member_by_sender(sender_id), False)


NAMES_ENV = "JARVIS_BUSINESS_NAMES"
MAX_NAME_CHARS = 80  # a display name from the setting; a longer one is a pasting mistake


def display_names(value: str | None) -> dict[str, str]:
    """The setting JARVIS_BUSINESS_NAMES as {business key: display name}.

    Shape: "alpha=Toko Contoh & Kopi;beta=Other Name". The name of a
    business sits in its business.json, inside the sealed bundle; this
    setting changes the name people see without sealing the bundle again.
    Pairs are split at ";" and each pair at its first "=", so a name may
    hold "&", "+", "=" and spaces. Not set, or empty: no name changes.
    One pair of quotes around a name ('alpha="Toko Contoh"', as some panels
    keep them) is taken off. A name is at most MAX_NAME_CHARS long and holds
    no tab or other control character: it is shown on the page and put into
    every prompt, so anything else stops loading."""
    names: dict[str, str] = {}
    value = (value or "").strip()
    if "\n" in value or "\r" in value:  # two settings pasted into one box
        raise RegistryError(f"{NAMES_ENV} must be one line: pairs key=name, separated by ';'")
    if any(unicodedata.category(ch) == "Cc" for ch in value):
        raise RegistryError(f"{NAMES_ENV} must not hold tabs or other control characters")
    for pair in value.split(";"):
        if not pair.strip():
            continue  # a ";" at the end, or two in a row
        key, _, name = (part.strip() for part in pair.partition("="))
        if len(name) >= 2 and name[0] == name[-1] and name[0] in "\"'":
            name = name[1:-1].strip()  # one pair of quotes around the name, never more
        if not key or not name:
            raise RegistryError(f"{NAMES_ENV} must be pairs key=name, separated by ';' (for example"
                                " alpha=Toko Contoh & Kopi;beta=Other Name)")
        if key in names:
            raise RegistryError(f"{NAMES_ENV} names the business {key} twice")
        if len(name) > MAX_NAME_CHARS:
            raise RegistryError(f"{NAMES_ENV}: the name of {key} is longer than {MAX_NAME_CHARS} characters")
        names[key] = name
    return names


def _renamed(businesses: list[Business], value: str | None) -> list[Business]:
    """The businesses, each under its display name from the setting when it
    has one. A key no business has is a typing mistake: it stops loading,
    so a name is never silently left as it was."""
    names = display_names(value)
    unknown = sorted(set(names) - {b.key for b in businesses})
    if unknown:
        raise RegistryError(f"{NAMES_ENV} names a business this install does not have: {unknown}."
                            f" Known: {sorted(b.key for b in businesses)}")
    return [replace(b, name=names[b.key]) if b.key in names else b for b in businesses]


MIN_PHONE_DIGITS = 8  # shorter than this is not a mobile number, and could match an id by accident
_PHONE_PUNCTUATION = set("-.()/")


def phone_digits(written: object) -> str | None:
    """A phone number as WhatsApp writes it inside an id: digits only, with
    the country code. "0812-0000-0001", "+62 812 0000 0001" and "81200000001"
    are all 6281200000001. A number written with "+" or "00" keeps its own
    country code; without one it is taken as Indonesian (62). The "0" some
    people keep after the Indonesian country code ("62 0812...",
    "+62 (0) 812...") is dropped: no Indonesian number has one there.

    Spaces of any kind, dashes, dots, brackets, slashes and the invisible
    marks a number carries when it is copied out of WhatsApp (U+202A,
    U+202C, U+200E, a no-break space...) are taken out first. Anything that
    is then not plainly a phone number is None and matches nobody."""
    if isinstance(written, bool) or not isinstance(written, (str, int)):
        return None
    text = "".join(ch for ch in str(written) if ch not in _PHONE_PUNCTUATION
                   and not ch.isspace() and unicodedata.category(ch) not in ("Cf", "Zs", "Pd"))
    abroad = text.startswith("+")
    digits = text.replace("+", "")
    if not digits.isascii() or not digits.isdigit():
        return None
    if digits.startswith("00"):
        digits, abroad = digits[2:], True
    if not abroad and digits.startswith("0"):
        digits = "62" + digits[1:]
    elif not abroad and digits.startswith("8"):
        digits = "62" + digits
    if digits.startswith("620"):
        digits = "62" + digits[3:]
    return digits if len(digits) >= MIN_PHONE_DIGITS else None


def _phones(member: dict) -> tuple[str, ...]:
    """The optional "phones" list of one member in business.json, as text.
    Anything but a list of numbers that can be read as phone numbers stops
    loading; the sentence names the member and never shows what was written."""
    phones = member.get("phones", [])
    if not isinstance(phones, list) or not all(isinstance(p, (str, int)) and not isinstance(p, bool) for p in phones):
        raise RegistryError(f"business.json: the phones of {member.get('name')} must be a list of phone numbers")
    if not all(phone_digits(p) for p in phones):
        raise RegistryError(f"business.json: a phone number of {member.get('name')} cannot be read as a phone number"
                            " (digits with the country code or a leading zero; what was written is not shown here)")
    return tuple(str(p) for p in phones)


def _read_overlay(root: Path) -> dict:
    """Real WhatsApp ids live in the git-ignored local/ids.json, never in the repo.

    Shape: {"example-toko": {"groups": {"Toko Contoh Staff": ["..."]}, "jarvis": ["..."],
                             "members": {"Santi": ["..."]}}}
    """
    path = root / "local" / "ids.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _features(wanted: object, key: str) -> tuple[str, ...]:
    """A misspelt feature would silently stay off, so an unknown name stops loading."""
    if not isinstance(wanted, list) or any(name not in KNOWN_FEATURES for name in wanted):
        raise RegistryError(f"business {key}: \"features\" must be a list of {list(KNOWN_FEATURES)}, not {wanted!r}")
    return tuple(dict.fromkeys(wanted))


def _pays_from_business(wanted: object, members: list[Member], key: str) -> tuple[str, ...]:
    """The optional "pays_from_business" list of business.json as member
    names. A name that is no member would silently leave that person owed
    money for everything they pay, so it stops loading."""
    if not isinstance(wanted, list) or not all(isinstance(name, str) for name in wanted):
        raise RegistryError(f"business {key}: \"pays_from_business\" must be a list of member names, not {wanted!r}")
    known = {_plain(m.name): m.name for m in members}
    unknown = [name for name in wanted if _plain(name) not in known]
    if unknown:
        raise RegistryError(f"business {key}: \"pays_from_business\" names {unknown}, who are not members."
                            f" Members: {sorted(known.values())}")
    return tuple(dict.fromkeys(known[_plain(name)] for name in wanted))


def _build(data: dict, folder: Path, extra: dict) -> Business:
    try:
        key = data["key"]
        groups = [(g["id"], g["name"]) for g in data["groups"]]
        for group_name, ids in extra.get("groups", {}).items():
            if group_name not in {name for _, name in groups}:
                raise RegistryError(f"local/ids.json: {key} has no group named {group_name}")
            groups += [(i, group_name) for i in ids]
        member_extra = dict(extra.get("members", {}))
        members = []
        for m in data["members"]:
            members.append(Member(
                name=m["name"], role=m.get("role", ""), address_as=m.get("address_as", ""),
                ids=tuple(m.get("ids", [])) + tuple(member_extra.pop(m["name"], [])),
                display_names=tuple(m.get("display_names", [])), called=tuple(m.get("called", [])),
                phones=_phones(m),
            ))
        if member_extra:
            raise RegistryError(f"local/ids.json: {key} has no member named {sorted(member_extra)}")
        jarvis = data.get("jarvis", {})
        return Business(
            key=key, name=data["name"], timezone=data.get("timezone", "Asia/Jakarta"),
            groups=tuple(groups),
            jarvis_ids=tuple(jarvis.get("ids", [])) + tuple(extra.get("jarvis", [])),
            jarvis_names=tuple(jarvis.get("names", ["Jarvis"])),
            members=tuple(members), specialists=tuple(data.get("specialists", ["assistant"])),
            folder=folder, private_terms=tuple(data.get("private_terms", [])),
            features=_features(data.get("features", []), key),
            pays_from_business=_pays_from_business(data.get("pays_from_business", []), members, key),
        )
    except KeyError as missing:
        raise RegistryError(f"{folder / 'business.json'} is missing {missing}") from None
