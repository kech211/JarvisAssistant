"""Learning who is who: saved as it is heard, and a person who was away on
the first day can be learned later, while Jarvis runs."""

import json
import threading
import time

import pytest

from jarvis.whatsapp import __main__ as cli
from jarvis.whatsapp import learn
from tests.conftest import ALPHA, FIXTURES
from tests.whatsapp.pretend_waha import GROUP, KEY, PretendWaha, message_event

from tests.whatsapp.test_connection import SAVE


def late_lab(lab, root, replies=(), **kw):
    """Alpha gets a third person, Bayu, whom nobody has heard yet."""
    data = {**ALPHA, "members": [*ALPHA["members"], {"name": "Bayu", "role": "staff", "address_as": "Kak", "ids": [],
                                                     "display_names": [], "called": []}]}
    (root / "businesses" / "alpha" / "business.json").write_text(json.dumps(data))
    return lab(replies, learn_names=kw.pop("learn_names", ["Bayu"]), **kw)


def ids(root):
    return json.loads((root / "local" / "ids.json").read_text())["alpha"].get("members", {})


def who(l, sender):
    found = l.jarvis.registry.resolve(GROUP, sender)
    return found.member.name if found and found.member else None


def test_a_person_who_was_away_is_learned_later_without_anyone_else_writing_again(lab, root, caplog):
    l = late_lab(lab, root)
    before = json.loads((root / "local" / "ids.json").read_text())
    assert who(l, "5550003@lid") is None
    with caplog.at_level("INFO"):
        l.hear("A1", "Halo lab bayu @Jarvis", sender="5550003@lid")
        l.run(20)
    assert ids(root) == {"Bayu": ["5550003@lid"]}
    after = json.loads((root / "local" / "ids.json").read_text())
    assert after["alpha"]["groups"] == before["alpha"]["groups"] and after["beta"] == before["beta"]
    assert who(l, "5550003@lid") == "Bayu" and who(l, "sim:ana") == "Ana"
    assert l.model.calls == [] and l.waha.sends() == [], "the code words are not a chat message to answer"
    assert "5550003" not in caplog.text and "Bayu" in caplog.text


def test_nobody_can_take_a_name_that_already_has_an_id(lab, root):
    l = late_lab(lab, root)
    l.hear("A1", "halo lab Ana @Jarvis", sender="5550009@lid")     # Ana is known already
    l.hear("A2", "halo lab Bayu @Jarvis", sender="sim:adi")         # Adi is known: cannot also become Bayu
    l.hear("A3", "halo lab Budi @Jarvis", sender="5550008@lid")     # not a name of this business
    l.run(20)
    assert ids(root) == {}
    assert who(l, "5550009@lid") is None and who(l, "sim:adi") == "Adi"
    l.hear("A4", "halo lab Bayu @Jarvis", sender="5550003@lid")
    l.run(20)
    l.hear("A5", "halo lab Bayu @Jarvis", sender="5550666@lid")     # Bayu has an id now
    l.run(20)
    assert ids(root) == {"Bayu": ["5550003@lid"]}


def test_only_the_names_asked_for_can_be_learned_late(lab, root):
    l = late_lab(lab, root, learn_names=[])
    l.hear("A1", "halo lab Bayu @Jarvis", sender="5550003@lid")
    l.run(20)
    assert ids(root) == {}


def test_late_learning_survives_a_restart(lab, root):
    l = late_lab(lab, root)
    l.hear("A1", "halo lab Bayu @Jarvis", sender="5550003@lid")
    l.run(20)
    from jarvis.context import Registry
    assert Registry.load(root).resolve(GROUP, "5550003@lid").member.name == "Bayu"  # what a fresh start reads


@pytest.fixture
def server(monkeypatch):
    s = PretendWaha()
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("WAHA_URL", s.url)
    monkeypatch.setenv("WAHA_API_KEY", KEY)
    yield s
    s.close()


def discover(tmp_path, done):
    thread = threading.Thread(target=lambda: done.append(cli.main(
        ["discover", "--root", str(tmp_path), "--businesses", str(FIXTURES), "--session", "Jarvis",
         "--business", "demo-toko", "--group-name", "Demo Toko Staff", "--names", "Hadi,Tia"])))
    thread.start()
    return thread


def wait_for(check, seconds=5):
    deadline = time.time() + seconds
    while not check() and time.time() < deadline:
        time.sleep(0.02)
    assert check()


def test_each_name_is_saved_as_it_is_heard(server, tmp_path, capsys):
    progress = tmp_path / "local" / learn.PROGRESS_FILE
    done = []
    thread = discover(tmp_path, done)
    wait_for(lambda: server.ws_queries)
    server.events.put(message_event("A1", "halo lab Hadi @77700077", sender="5550001@lid"))
    wait_for(lambda: progress.exists() and "5550001@lid" in progress.read_text())
    assert not (tmp_path / "local" / "ids.json").exists()
    server.events.put(message_event("A2", "halo lab Tia @77700077", sender="5550002@lid"))
    thread.join(timeout=8)
    assert done == [0]
    assert not progress.exists(), "the notes are cleared once the real files are written"
    assert "5550001" not in capsys.readouterr().out


def test_a_restart_during_learning_only_needs_the_people_still_missing(server, tmp_path, capsys):
    (tmp_path / "local").mkdir()
    (tmp_path / "local" / learn.PROGRESS_FILE).write_text(json.dumps(
        {"saved_at": time.time() - 3600, "business": "demo-toko", "group_name": "Demo Toko Staff", "groups": [GROUP],
         "jarvis": ["77700077@lid"],
         "members": {"Hadi": ["5550001@lid"]}}))
    done = []
    thread = discover(tmp_path, done)
    wait_for(lambda: server.ws_queries)
    server.events.put(message_event("B1", "halo lab Tia", sender="5550002@lid"))
    thread.join(timeout=8)
    out = capsys.readouterr().out
    assert done == [0], out
    saved = json.loads((tmp_path / "local" / "ids.json").read_text())["demo-toko"]
    assert saved["members"] == {"Hadi": ["5550001@lid"], "Tia": ["5550002@lid"]}
    assert "77700077@lid" in saved["jarvis"]
    assert "already heard: Hadi" in out and "5550001" not in out


def notes(tmp_path, **change):
    data = {"saved_at": 1000.0, "business": "demo-toko", "group_name": "Demo Toko Staff", "groups": [GROUP],
            "jarvis": [], "members": {"Hadi": ["1@lid"]}, **change}
    (tmp_path / "local").mkdir(exist_ok=True)
    (tmp_path / "local" / learn.PROGRESS_FILE).write_text(data if isinstance(data, str) else json.dumps(data))
    return learn.load_progress(tmp_path, "demo-toko", "Demo Toko Staff", now=1000.0 + 60)


def test_only_fresh_notes_for_this_one_group_are_reused(tmp_path):
    assert notes(tmp_path) == ({GROUP}, set(), {"Hadi": {"1@lid"}})
    nothing = (set(), set(), {})
    assert notes(tmp_path, business="other") == nothing
    assert notes(tmp_path, group_name="X") == nothing
    assert notes(tmp_path, saved_at=1000.0 - 2 * 24 * 3600) == nothing, "an earlier attempt"
    assert notes(tmp_path, groups=[GROUP, "2@g.us"]) == nothing, "two groups can never be finished"
    assert notes(tmp_path, members={"Hadi": "1@lid"}) == nothing, "a hand-edited file"
    assert notes(tmp_path, members={"Hadi": []}) == ({GROUP}, set(), {})
    (tmp_path / "local" / learn.PROGRESS_FILE).write_text("not json")
    assert learn.load_progress(tmp_path, "demo-toko", "Demo Toko Staff") == nothing


def test_code_words_from_two_groups_stop_learning_and_leave_no_notes_behind(server, tmp_path, capsys):
    from tests.whatsapp.pretend_waha import OTHER_GROUP
    done = []
    thread = discover(tmp_path, done)
    wait_for(lambda: server.ws_queries)
    server.events.put(message_event("A1", "halo lab Hadi", sender="5550001@lid"))
    server.events.put(message_event("X1", "halo lab Tia", sender="5550002@lid", group=OTHER_GROUP))
    thread.join(timeout=8)
    assert done == [2]
    assert sorted(p.name for p in (tmp_path / "local").iterdir()) == [], "nothing written, and no notes to trip over"


def test_the_code_words_are_only_the_code_words(lab, root):
    names = {"bayu": "Bayu"}
    assert learn.claimed_name("Halo lab Bayu, @Jarvis", names) == "Bayu"
    assert learn.claimed_name("halo labbayu", names) is None
    assert learn.claimed_name("tadi halo lab bayu", names) is None


def test_a_claim_does_not_silence_or_wake_the_rest_of_the_burst(lab, root):
    l = late_lab(lab, root, replies=SAVE)
    l.hear("A1", "besok tolong cek stok lem ya", sender="5550003@lid")
    l.hear("A2", "halo lab Bayu @Jarvis", sender="5550003@lid")
    l.run(20)
    assert ids(root) == {"Bayu": ["5550003@lid"]}
    assert l.alpha.message(GROUP, "A1")["decided"] == 1, "the real message before the code words still got its decision"
    assert l.alpha.message(GROUP, "A1")["mentions_jarvis"] == 0, "the tag in the code words did not mark it as spoken to"


def test_a_known_person_cannot_become_a_second_one_under_another_form_of_their_id(lab, root):
    (root / "local").mkdir(exist_ok=True)
    l = late_lab(lab, root)
    learn.add_member_id(root, "alpha", "Bayu", "5550003@lid")
    data = json.loads((root / "businesses" / "alpha" / "business.json").read_text())
    data["members"].append({"name": "Cici", "role": "staff", "address_as": "Kak", "ids": [], "display_names": [], "called": []})
    (root / "businesses" / "alpha" / "business.json").write_text(json.dumps(data))
    l = lab([], learn_names=["Cici"])
    learn.add_member_id(root, "alpha", "Bayu", "5550003@lid")
    l.jarvis.registry = type(l.jarvis.registry).load(root)
    l.conn._map_groups()
    l.hear("A1", "halo lab Cici @Jarvis", sender="5550003:4@c.us")  # Bayu's number under another form
    l.run(20)
    assert "Cici" not in ids(root)


def test_a_failing_write_changes_nothing_and_jarvis_goes_on(lab, root, monkeypatch, caplog):
    l = late_lab(lab, root)

    def full_disk(*a, **k):
        raise OSError("no space left")

    monkeypatch.setattr(learn, "add_member_id", full_disk)
    l.hear("A1", "halo lab Bayu @Jarvis", sender="5550003@lid")
    l.run(20)
    assert ids(root) == {} and who(l, "sim:ana") == "Ana"
    assert l.attention() == [] and "could not learn Bayu" in caplog.text
    assert l.state.due_inbox(l.clock.now + 999, 0) == []


# --- the one member nobody introduced --------------------------------------
def roster(root, extra_ids=None):
    """Alpha with Bayu still unknown; the lab's ids file gives the group."""
    from jarvis.context import Registry
    data = {**ALPHA, "jarvis": {**ALPHA.get("jarvis", {})},
            "members": [{**m, "ids": []} for m in ALPHA["members"]]
            + [{"name": "Bayu", "role": "staff", "address_as": "Kak", "ids": [], "display_names": [], "called": []}]}
    (root / "businesses" / "alpha" / "business.json").write_text(json.dumps(data))
    (root / "local").mkdir(exist_ok=True)
    (root / "local" / "ids.json").write_text(json.dumps({"alpha": {
        "groups": {ALPHA["groups"][0]["name"]: [GROUP]}, "jarvis": ["6200000001@c.us", "77700077@lid"],
        "members": {"Ana": ["5550001@lid"], "Adi": ["5550002@lid"], **(extra_ids or {})}}}))
    return Registry.load(root).get("alpha")


EVERYONE = [{"id": "5550001@lid", "role": "superadmin"}, {"id": "5550002@lid", "role": "participant"},
            {"id": "5550003@lid", "role": "participant"}, {"id": "77700077@lid", "role": "admin"}]


def test_the_one_member_without_a_name_gets_the_one_name_without_an_id(root):
    business = roster(root)
    assert learn.by_elimination(business, EVERYONE, ["Ana", "Adi", "Bayu"])[0] == ("Bayu", ["5550003@lid"])
    # WAHA may show one person under two ids: both are kept, and both forms of a known person count as known
    two_forms = [{"id": "5550001:7@s.whatsapp.net"}, {"id": "5550002@lid"}, {"id": "6200000001@c.us"},
                 {"id": "5550003@lid", "pn": "628555000333@c.us"}]
    assert learn.by_elimination(business, two_forms, ["Bayu"])[0] == ("Bayu", ["5550003@lid", "628555000333@c.us"])


@pytest.mark.parametrize("why, participants, names", [
    ("two members without a name", [*EVERYONE, {"id": "5550009@lid"}], ["Bayu"]),
    ("nobody without a name", EVERYONE[:2] + EVERYONE[3:], ["Bayu"]),
    ("the name was not asked for", EVERYONE, ["Ana", "Adi"]),
    ("Jarvis itself is not recognised in the list", EVERYONE[:3], ["Bayu"]),
    ("someone who left does not count, so nobody is unnamed",
     EVERYONE[:2] + [{"id": "5550003@lid", "role": "left"}] + EVERYONE[3:], ["Bayu"]),
    ("not a list of members at all", {"error": "x"}, ["Bayu"]),
])
def test_anything_else_changes_nothing_and_says_only_counts(root, why, participants, names):
    found, counts = learn.by_elimination(roster(root), participants, names)
    assert found is None, why
    assert "555" not in counts and "@" not in counts


def test_two_open_names_are_never_guessed(root):
    business = roster(root)
    data = json.loads((root / "businesses" / "alpha" / "business.json").read_text())
    data["members"].append({"name": "Cici", "role": "staff", "address_as": "Kak", "ids": [], "display_names": [], "called": []})
    (root / "businesses" / "alpha" / "business.json").write_text(json.dumps(data))
    from jarvis.context import Registry
    assert learn.by_elimination(Registry.load(root).get("alpha"), EVERYONE, ["Bayu", "Cici"])[0] is None


class GroupWaha:
    def __init__(self, participants):
        self.participants, self.asked = participants, []

    def group_participants(self, group_id):
        self.asked.append(group_id)
        if isinstance(self.participants, Exception):
            raise self.participants
        return self.participants


def test_at_start_the_unnamed_member_is_written_down_once(root, capsys):
    from jarvis.context import Registry
    roster(root)
    waha = GroupWaha(EVERYONE)
    learn.label_unnamed(root, None, [GROUP], waha, ["Ana", "Adi", "Bayu"])
    assert waha.asked == [GROUP]
    assert Registry.load(root).resolve(GROUP, "5550003@lid").member.name == "Bayu"
    out = capsys.readouterr().out
    assert "Bayu" in out and "555" not in out and GROUP not in out
    waha.asked.clear()
    learn.label_unnamed(root, None, [GROUP], waha, ["Ana", "Adi", "Bayu"])
    assert waha.asked == [], "everybody has an id: WAHA is not even asked"


def test_a_start_never_fails_because_of_this(root, capsys):
    from jarvis.whatsapp.waha import WahaRefused
    roster(root)
    before = (root / "local" / "ids.json").read_text()
    for trouble in (WahaRefused("WAHA answered 404"), RuntimeError("anything"), [*EVERYONE, {"id": "5550009@lid"}]):
        learn.label_unnamed(root, None, [GROUP], GroupWaha(trouble), ["Bayu"])
    assert (root / "local" / "ids.json").read_text() == before
    out = capsys.readouterr().out
    assert "Nobody was labelled" in out and "555" not in out


def test_a_list_that_does_not_add_up_is_never_used(root):
    # A known person stored in phone form, the list in lid form, and the real Bayu not in the group:
    # the one "unnamed" entry is the known person, not Bayu.
    business = roster(root, extra_ids={"Adi": ["628555000222@c.us"]})
    assert learn.by_elimination(business, EVERYONE[:2] + EVERYONE[3:], ["Bayu"])[0] is None
    assert learn.by_elimination(business, EVERYONE, ["Bayu"])[0] is None, "Adi is not found, so two look unnamed"
    business = roster(root)
    odd = [{"id": {"_serialized": "5550009@c.us"}}, "junk"]
    for entry in odd:  # an entry that cannot be read could hide a second unnamed person
        found, counts = learn.by_elimination(business, [*EVERYONE, entry], ["Bayu"])
        assert found is None and "could not be read" in counts
    twice = [*EVERYONE, {"id": "6200000001@c.us"}]  # Jarvis listed under both of its ids as two entries
    assert learn.by_elimination(business, twice, ["Bayu"])[0] is None


def test_a_guessed_name_can_still_be_claimed_by_the_real_person(lab, root):
    late_lab(lab, root)
    assert learn.add_member_id(root, "alpha", "Bayu", ["5550777@lid"], guessed=True)
    assert learn.guessed_names(root, "alpha") == {"Bayu"}
    assert not learn.add_member_id(root, "alpha", "Bayu", ["5550888@lid"], guessed=True), "a guess never replaces a guess"
    from jarvis.context import Registry
    from tests.whatsapp.conftest import Lab
    l = late_lab(lab, root)                      # the fixture rewrites ids.json: put the guess back
    learn.add_member_id(root, "alpha", "Bayu", ["5550777@lid"], guessed=True)
    l.jarvis.registry = Registry.load(root)
    l.conn._map_groups()
    l.hear("A1", "halo lab Bayu @Jarvis", sender="5550777@lid")   # the guessed person themself: nothing to do
    l.hear("A2", "halo lab Bayu @Jarvis", sender="sim:adi")        # a known person cannot take it
    l.run(20)
    assert ids(root) == {"Bayu": ["5550777@lid"]} and learn.guessed_names(root, "alpha") == {"Bayu"}
    l.hear("A3", "halo lab Bayu @Jarvis", sender="5550003@lid")   # the real Bayu, under an id nobody has
    l.run(20)
    assert ids(root) == {"Bayu": ["5550003@lid"]} and learn.guessed_names(root, "alpha") == set()
    assert who(l, "5550003@lid") == "Bayu" and who(l, "5550777@lid") is None
    l.hear("A4", "halo lab Bayu @Jarvis", sender="5550666@lid")   # said by the person: final
    l.run(20)
    assert ids(root) == {"Bayu": ["5550003@lid"]}


# --- the real business file's shape: everybody also has a simulator id --------
def sim_roster(root, learned=("Ana", "Adi")):
    """Like the private business file: each person and Jarvis carry a stand-in
    id for the simulator ("sim:name"); the WhatsApp ids are in local/ids.json."""
    from jarvis.context import Registry
    data = {**ALPHA, "jarvis": {**ALPHA.get("jarvis", {}), "ids": ["sim:jarvis"]},
            "members": [{**m, "ids": [f"sim:{m['name'].lower()}"]} for m in ALPHA["members"]]
            + [{"name": "Bayu", "role": "staff", "address_as": "Kak", "ids": ["sim:bayu"], "display_names": [], "called": []}]}
    (root / "businesses" / "alpha" / "business.json").write_text(json.dumps(data))
    (root / "local").mkdir(exist_ok=True)
    wa = {"Ana": ["5550001@lid"], "Adi": ["5550002@lid"], "Bayu": ["5550003@lid"]}
    (root / "local" / "ids.json").write_text(json.dumps({"alpha": {
        "groups": {ALPHA["groups"][0]["name"]: [GROUP]}, "jarvis": ["6200000001@c.us", "77700077@lid"],
        "members": {name: wa[name] for name in learned}}}))
    return Registry.load(root).get("alpha")


def test_simulator_ids_do_not_count_as_knowing_someone_on_whatsapp(root, capsys):
    from jarvis.context import Registry
    business = sim_roster(root)
    assert learn.real_ids(["sim:bayu", "5550003@lid", "628@c.us"]) == ["5550003@lid", "628@c.us"]
    assert learn.by_elimination(business, EVERYONE, ["Ana", "Adi", "Bayu"])[0] == ("Bayu", ["5550003@lid"])
    waha = GroupWaha(EVERYONE)
    learn.label_unnamed(root, None, [GROUP], waha, ["Ana", "Adi", "Bayu"])
    assert waha.asked == [GROUP], "WAHA is asked although Bayu has a simulator id"
    assert Registry.load(root).resolve(GROUP, "5550003@lid").member.name == "Bayu"
    assert "Bayu is known now without an introduction" in capsys.readouterr().out
    learn.label_unnamed(root, None, [GROUP], waha, ["Ana", "Adi", "Bayu"])
    assert "nobody is left to label" in capsys.readouterr().out, "the quiet exit says so too"


def test_with_simulator_ids_nobody_is_guessed_when_two_people_are_unlearned(root):
    business = sim_roster(root, learned=("Ana",))
    assert learn.by_elimination(business, EVERYONE, ["Ana", "Adi", "Bayu"])[0] is None


def test_the_code_words_work_for_a_person_who_only_has_a_simulator_id(lab, root):
    sim_roster(root)
    l = lab([], learn_names=["Ana", "Adi", "Bayu"])
    sim_roster(root)  # the lab fixture rewrites ids.json: put the private shape back
    from jarvis.context import Registry
    l.jarvis.registry = Registry.load(root)
    l.conn._map_groups()
    l.hear("A1", "halo lab Bayu @Jarvis", sender="5550002@lid")   # Adi cannot become Bayu
    l.hear("A2", "halo lab Ana @Jarvis", sender="5550009@lid")    # Ana has a WhatsApp id: not open
    l.run(20)
    assert "Bayu" not in ids(root) and ids(root)["Ana"] == ["5550001@lid"]
    l.hear("A3", "halo lab Bayu @Jarvis", sender="5550003@lid")
    l.run(20)
    assert ids(root)["Bayu"] == ["5550003@lid"] and who(l, "5550003@lid") == "Bayu"


def test_the_start_up_step_says_nothing_untrue(root, capsys):
    sim_roster(root)
    waha = GroupWaha(EVERYONE)
    learn.label_unnamed(root, None, [GROUP], waha, [])
    assert capsys.readouterr().out == "" and waha.asked == []
    learn.label_unnamed(root, None, [GROUP], waha, ["Ana", "Bayuu"])
    assert "1 name(s) this business does not know" in capsys.readouterr().out and waha.asked == []
