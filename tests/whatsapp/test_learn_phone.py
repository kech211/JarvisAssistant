"""Members known from the phone numbers in the business file: nobody has to
introduce themselves. Every number here is invented (0812-0000-00xx)."""

import json

import pytest

from jarvis.context import Registry
from jarvis.whatsapp import __main__ as cli
from jarvis.whatsapp import learn
from tests.conftest import ALPHA
from tests.whatsapp.pretend_waha import GROUP
from tests.whatsapp.test_learn import GroupWaha

JARVIS = {"id": "77700077@lid", "pn": "6200000001@c.us", "role": "admin"}
ANA = {"id": "5550001@lid", "role": "superadmin"}
RINA = {"id": "5550003@lid", "pn": "6281200000001@c.us", "jid": "6281200000001:4@s.whatsapp.net"}
DODI = {"id": "6281200000002@c.us", "lid": "5550004@lid"}
RINA_IDS = ["5550003@lid", "6281200000001:4@s.whatsapp.net", "6281200000001@c.us"]


def person(name, phones=None, **more):
    data = {"name": name, "role": "staff", "address_as": "Kak", "ids": [], "display_names": [], "called": [], **more}
    return data if phones is None else {**data, "phones": phones}


def roster(root, *people, ids=None):
    """Alpha with Ana known, Adi without an id or a phone, plus `people`."""
    members = [ALPHA["members"][0], {**ALPHA["members"][1], "ids": []}, *people]
    (root / "businesses" / "alpha" / "business.json").write_text(json.dumps({**ALPHA, "members": members}))
    (root / "local").mkdir(exist_ok=True)
    (root / "local" / "ids.json").write_text(json.dumps({"alpha": {
        "groups": {ALPHA["groups"][0]["name"]: [GROUP]}, "jarvis": ["6200000001@c.us", "77700077@lid"],
        "members": {"Ana": ["5550001@lid"], **(ids or {})}}}))
    return Registry.load(root).get("alpha")


def learned(root):
    return json.loads((root / "local" / "ids.json").read_text())["alpha"]


@pytest.mark.parametrize("written, digits", [
    ("0812-0000-0001", "6281200000001"), ("+62 812-0000-0001", "6281200000001"), ("6281200000001", "6281200000001"),
    ("81200000001", "6281200000001"), ("(0812) 0000.0001", "6281200000001"), (" 0812 0000 0001 ", "6281200000001"),
    ("0062 812 0000 0001", "6281200000001"), ("+65 8000 0001", "6580000001"), (81200000001, "6281200000001"),
    ("", None), ("0812", None), ("call me", None), ("0812-0000-0001 (home)", None), (None, None), (["0812"], None),
])
def test_a_phone_number_is_read_as_digits_with_the_country_code(written, digits):
    assert learn.phone_digits(written) == digits


def test_a_member_is_known_from_the_phone_number_under_every_form_of_their_id(root, capsys):
    roster(root, person("Rina", ["0812-0000-0001"]), person("Dodi", ["+62 812-0000-0002", "0812-0000-0009"]))
    waha = GroupWaha([JARVIS, ANA, RINA, DODI, {"id": "5550005@lid"}])
    assert learn.label_by_phone(root, None, [GROUP], waha) == set()
    assert waha.asked == [GROUP]
    assert learned(root)["members"] == {"Ana": ["5550001@lid"], "Rina": RINA_IDS,
                                        "Dodi": ["5550004@lid", "6281200000002@c.us"]}
    assert "guessed" not in learned(root), "a phone number in the business file is not a guess"
    registry = Registry.load(root)
    assert all(registry.resolve(GROUP, i).member.name == "Rina" for i in RINA_IDS)
    assert registry.resolve(GROUP, "5550005@lid").member is None
    out = capsys.readouterr().out
    assert "Rina is known now from the phone number in the business file." in out
    assert "Dodi is known now from the phone number in the business file." in out
    assert not any(c.isdigit() for c in out) and "@" not in out and GROUP not in out


def test_when_nobody_is_open_waha_is_not_asked_at_all(root, capsys):
    cases = [
        (),                                                                  # no phones in the file at all
        (person("Rina", ["0812-0000-0001"], ids=["5550003@lid"]),),          # has a phone and a real id already
        (person("Rina", ["not a number"]),),                                 # nothing usable to look for
    ]
    for people in cases:
        roster(root, *people)
        waha = GroupWaha(RuntimeError("must not be called"))
        assert learn.label_by_phone(root, None, [GROUP, "999@g.us"], waha) == set()
        assert waha.asked == []
    assert capsys.readouterr().out == ""
    roster(root, person("Rina", ["0812-0000-0001"]), ids={"Rina": ["5550003@lid"]})  # learned on an earlier start
    waha = GroupWaha(RuntimeError("must not be called"))
    assert learn.label_by_phone(root, None, [GROUP], waha) == set() and waha.asked == []


def test_a_stand_in_id_for_the_simulator_does_not_count_as_known(root):
    roster(root, person("Rina", ["0812-0000-0001"], ids=["sim:rina"]))
    learn.label_by_phone(root, None, [GROUP], GroupWaha([JARVIS, ANA, RINA]))
    assert learned(root)["members"]["Rina"] == RINA_IDS


@pytest.mark.parametrize("why, people, participants, ids", [
    ("not in the group", [person("Rina", ["0812-0000-0001"])], [JARVIS, ANA, DODI], None),
    ("the number shows on two people", [person("Rina", ["0812-0000-0001"])],
     [JARVIS, ANA, RINA, {"id": "5550008@lid", "pn": "6281200000001@c.us"}], None),
    ("two numbers of one member lead to two people", [person("Rina", ["0812-0000-0001", "0812-0000-0002"])],
     [JARVIS, ANA, RINA, DODI], None),
    ("two members carry the same number", [person("Rina", ["0812-0000-0001"]), person("Dodi", ["+6281200000001"])],
     [JARVIS, ANA, RINA], None),
    ("that person is another member already", [person("Rina", ["0812-0000-0001"])], [JARVIS, ANA, RINA],
     {"Adi": ["5550003@lid"]}),
    ("that person is Jarvis", [person("Rina", ["0812-0000-0001"])],
     [{**JARVIS, "jid": "6281200000001@s.whatsapp.net"}, ANA], None),
    ("the person left the group", [person("Rina", ["0812-0000-0001"])], [JARVIS, ANA, {**RINA, "role": "left"}], None),
    ("entries that cannot be read", [person("Rina", ["0812-0000-0001"])], [JARVIS, "x", None, {"id": 5}, {}], None),
    ("only a part of the number matches", [person("Rina", ["0812-0000-0001"])],
     [JARVIS, ANA, {"id": "62812000000011@c.us"}, {"id": "281200000001@c.us"}], None),
])
def test_anything_unclear_changes_nothing_and_says_only_names_and_counts(root, capsys, why, people, participants, ids):
    roster(root, *people, ids=ids)
    before = (root / "local" / "ids.json").read_text()
    left = learn.label_by_phone(root, None, [GROUP], GroupWaha(participants))
    assert (root / "local" / "ids.json").read_text() == before, why
    assert left == {p["name"] for p in people}, why
    out = capsys.readouterr().out
    assert f"{len(people)} member(s) with a phone number were not found in the group's member list: each writes" \
           " 'halo lab <name> @Jarvis' once." in out
    assert "812" not in out and "555" not in out and "@c.us" not in out and "@lid" not in out


def test_one_clear_member_is_written_while_an_unclear_one_waits(root, capsys):
    roster(root, person("Rina", ["0812-0000-0001"]), person("Dodi", ["0812-0000-0007"]))
    assert learn.label_by_phone(root, None, [GROUP], GroupWaha([JARVIS, ANA, RINA, DODI])) == {"Dodi"}
    assert learned(root)["members"] == {"Ana": ["5550001@lid"], "Rina": RINA_IDS}
    out = capsys.readouterr().out
    assert "Rina is known now" in out and "1 member(s) with a phone number were not found" in out


def test_trouble_with_waha_never_stops_the_start(root, capsys):
    from jarvis.whatsapp.waha import WahaRefused
    roster(root, person("Rina", ["0812-0000-0001"]))
    before = (root / "local" / "ids.json").read_text()
    for trouble in (WahaRefused("WAHA answered 404 for 6281200000001"), RuntimeError("0812-0000-0001"),
                    {"error": "not a list"}, None):
        assert learn.label_by_phone(root, None, [GROUP], GroupWaha(trouble)) == {"Rina"}
    assert (root / "local" / "ids.json").read_text() == before
    out = capsys.readouterr().out
    assert out.count("Nobody was matched by phone number") == 4 and "812" not in out
    # A business folder that cannot even be read: still no error, nobody matched.
    (root / "businesses" / "alpha" / "business.json").write_text("{ not json")
    assert learn.label_by_phone(root, None, [GROUP], GroupWaha([JARVIS, ANA, RINA])) == set()


def test_a_group_of_no_business_is_passed_over(root):
    roster(root, person("Rina", ["0812-0000-0001"]))
    waha = GroupWaha([JARVIS, ANA, RINA])
    learn.label_by_phone(root, None, ["999@g.us", GROUP], waha)
    assert waha.asked == [GROUP] and learned(root)["members"]["Rina"] == RINA_IDS


def test_a_member_with_a_phone_who_was_not_found_can_still_use_the_code_words(lab, root):
    data = {**ALPHA, "members": [*ALPHA["members"], person("Rina", ["0812-0000-0001"])]}
    (root / "businesses" / "alpha" / "business.json").write_text(json.dumps(data))
    l = lab((), learn_names=["Rina"])
    l.hear("A1", "halo lab Rina @Jarvis", sender="5550003@lid")
    l.run(20)
    assert learned(root)["members"] == {"Rina": ["5550003@lid"]}
    assert l.jarvis.registry.resolve(GROUP, "5550003@lid").member.name == "Rina"
    assert l.model.calls == [] and l.waha.sends() == []


class Stop(Exception):
    pass


def test_run_matches_by_phone_first_and_lets_those_not_found_use_the_code_words(root, monkeypatch):
    """The order at start: phones, then elimination, then the people are
    read. Somebody with a phone number who was not found may use the code
    words without being listed in JARVIS_SETUP_NAMES."""
    from jarvis import sim
    from jarvis.whatsapp import connection
    roster(root, person("Rina", ["0812-0000-0001"]), person("Dodi", ["0812-0000-0002"]))
    (root / "local" / "whatsapp.json").write_text(json.dumps({"session": "Jarvis", "listen_groups": [GROUP]}))
    for name, value in (("WAHA_URL", "http://waha.test"), ("WAHA_API_KEY", "k"), ("JARVIS_SETUP_NAMES", "Adi")):
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("JARVIS_BUSINESSES_DIR", str(root / "businesses"))
    seen = []
    monkeypatch.setattr(cli, "check_model_key", lambda: None)
    monkeypatch.setattr(cli.Waha, "group_participants",
                        lambda self, group: seen.append("participants") or [JARVIS, ANA, RINA, {"id": "5550009@lid"}])
    real = learn.label_unnamed
    monkeypatch.setattr(learn, "label_unnamed", lambda *a: seen.append(("unnamed", sorted(a[4]))) or real(*a))

    class Connection:
        def __init__(self, jarvis, cfg, waha, db, learn_names=()):
            seen.append(("learn_names", sorted(learn_names)))
            seen.append(("rina", jarvis.registry.resolve(GROUP, "5550003@lid").member.name))

        def run_forever(self):
            raise Stop

    monkeypatch.setattr(connection, "Connection", Connection)
    monkeypatch.setattr(cli.threading, "Thread", lambda **kw: type("T", (), {"start": lambda self: None})())
    with pytest.raises(Stop):
        cli.main(["run", "--root", str(root), "--db", str(root / "data" / "j.db")])
    assert seen[0] == "participants" and seen[1] == ("unnamed", ["Adi"])
    assert ("rina", "Rina") in seen, "the people are read after the phone numbers were matched"
    assert ("learn_names", ["Adi", "Dodi"]) in seen
