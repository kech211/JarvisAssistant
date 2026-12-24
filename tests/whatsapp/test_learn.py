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
