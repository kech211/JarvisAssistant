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

SAVE = [{"speak": "no", "specialist": "assistant"}]


def late_lab(lab, root, **kw):
    """Alpha gets a third person, Bayu, whom nobody has heard yet."""
    data = {**ALPHA, "members": [*ALPHA["members"], {"name": "Bayu", "role": "staff", "address_as": "Kak", "ids": [],
                                                     "display_names": [], "called": []}]}
    (root / "businesses" / "alpha" / "business.json").write_text(json.dumps(data))
    return lab([], learn_names=kw.pop("learn_names", ["Bayu"]), **kw)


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
        {"business": "demo-toko", "group_name": "Demo Toko Staff", "groups": [GROUP], "jarvis": ["77700077@lid"],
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


def test_notes_from_learning_another_group_or_business_are_not_reused(tmp_path):
    (tmp_path / "local").mkdir()
    (tmp_path / "local" / learn.PROGRESS_FILE).write_text(json.dumps(
        {"business": "other", "group_name": "X", "groups": ["1@g.us"], "jarvis": [], "members": {"Hadi": ["1@lid"]}}))
    assert learn.load_progress(tmp_path, "demo-toko", "Demo Toko Staff") == (set(), set(), {})
    (tmp_path / "local" / learn.PROGRESS_FILE).write_text("not json")
    assert learn.load_progress(tmp_path, "demo-toko", "Demo Toko Staff") == (set(), set(), {})
