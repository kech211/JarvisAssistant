import json

from jarvis import sim
from tests.conftest import FIXTURES, TOKO_GROUP


def script(tmp_path, chat, group=TOKO_GROUP, **top):
    path = tmp_path / "chat.json"
    data = {"now": "2027-01-05T12:55:00+07:00", "group": group, "chat": chat, **top}
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def run_main(root, *args):
    return sim.main([*args, "--db", ":memory:", "--root", str(root), "--businesses", str(FIXTURES)])


def test_script_runs_offline_and_prints_each_step(root, tmp_path, capsys):
    chat = [{"time": "12.54", "from": "Yoga", "type": "text", "text": "dempul contoh 2 set"},
            {"time": "12.55", "from": "Hadi", "type": "text", "text": "@jarvis apa yang belum beres?"}]
    code = run_main(root, "--script", script(tmp_path, chat), "--tasks")
    out = capsys.readouterr().out
    assert code == 0 and "Yoga" in out and "quiet" in out and "handled" in out and "Tasks" in out


def test_messages_are_built_from_the_eval_shape(root):
    j = sim.build(root, ":memory:", "scripted", FIXTURES)
    data = {"now": "2027-01-05T00:10:00+07:00", "group": TOKO_GROUP, "chat": [
        {"time": "23.50", "from": "Tia", "type": "photo", "text": "nota", "image_shows": "nota toko", "id": "p1"},
        {"time": "00.05", "from": "Yoga", "type": "voice", "transcript": "halo pak", "reply_to": "p1"},
        {"time": "00.10", "from": "Hadi", "type": "text", "text": "ok @JARVIS catat", "forwarded": True},
        {"time": "00.10", "from": "Tamu", "type": "text", "text": "halo", "mentions": ["Jarvis"]}]}
    a, b, c, d = sim.messages_from_script(j, data)
    assert (a.sender_id, a.kind, a.image_shows, a.message_id) == ("sim:tia", "photo", "nota toko", "p1")
    assert a.sent_at.isoformat() == "2027-01-04T23:50:00+07:00"  # before midnight means yesterday
    assert (b.text, b.reply_to, b.kind) == ("halo pak", "p1", "voice")
    assert c.mentions_jarvis and c.forwarded and c.group_id == TOKO_GROUP
    assert d.sender_id.startswith("sim:unknown") and d.mentions_jarvis and len({a.message_id, b.message_id, c.message_id, d.message_id}) == 4


def test_interactive_line_and_jarvis_echo(root, capsys):
    j = sim.build(root, ":memory:", "scripted", FIXTURES)
    sim.play_line(j, TOKO_GROUP, "Hadi: @Jarvis halo")
    bs = j.store.for_business("demo-toko")
    out = bs.outbox()
    assert len(out) == 1 and out[0]["kind"] == "text"
    senders = [m["sender"] for m in bs.recent_messages(TOKO_GROUP, until=None, hours=None, limit=10)]
    assert senders == ["Hadi", "Jarvis"]  # Jarvis's own line is echoed back like WhatsApp would
    assert "Jarvis" in capsys.readouterr().out


def test_second_business_group_can_be_chosen(root, tmp_path, capsys):
    chat = [{"time": "12.54", "from": "Rina", "type": "text", "text": "@Jarvis hai"}]
    assert run_main(root, "--script", script(tmp_path, chat, group="sim:demo-bakery")) == 0
    assert "handled" in capsys.readouterr().out


def test_businesses_folder_can_come_from_the_environment(root, monkeypatch):
    assert sim.build(root, ":memory:", "scripted").registry.get("alpha")  # default: <root>/businesses
    monkeypatch.setenv("JARVIS_BUSINESSES_DIR", str(FIXTURES))
    j = sim.build(root, ":memory:", "scripted")
    assert sorted(b.key for b in j.registry.all()) == ["demo-bakery", "demo-toko"]


def test_without_a_group_the_only_business_is_used(root, tmp_path, capsys):
    from tests.conftest import EXAMPLE
    path = tmp_path / "chat.json"
    path.write_text(json.dumps({"now": "2027-01-05T12:55:00+07:00",
                                "chat": [{"time": "12.55", "from": "Santi", "text": "@Jarvis hai"}]}), encoding="utf-8")
    assert sim.main(["--script", str(path), "--tasks", "--db", ":memory:", "--root", str(root), "--businesses", str(EXAMPLE)]) == 0
    out = capsys.readouterr().out
    assert "handled" in out and "Tasks of Toko Contoh" in out


def test_with_several_businesses_one_must_be_named(root, tmp_path, capsys):
    import pytest
    path = tmp_path / "chat.json"
    path.write_text(json.dumps({"chat": [{"from": "Hadi", "text": "@Jarvis hai"}]}), encoding="utf-8")
    with pytest.raises(SystemExit, match="--business"):
        run_main(root, "--script", str(path))
    with pytest.raises(SystemExit, match="nowhere"):
        run_main(root, "--script", str(path), "--business", "nowhere")
    assert run_main(root, "--script", str(path), "--business", "demo-toko") == 0
    assert "handled" in capsys.readouterr().out
    path.write_text(json.dumps({"business": "demo-bakery", "chat": [{"from": "Rina", "text": "@Jarvis hai"}]}), encoding="utf-8")
    assert run_main(root, "--script", str(path), "--tasks") == 0  # the script may name the business too
    assert "Tasks of Demo Bakery" in capsys.readouterr().out


def test_no_real_search_without_the_real_model(root):
    from jarvis.websearch import NoSearcher
    assert isinstance(sim.build(root, ":memory:", "scripted", FIXTURES).searcher, NoSearcher)


def test_a_mistyped_businesses_folder_is_a_clear_error_not_a_traceback(root, monkeypatch, tmp_path):
    import pytest
    from jarvis.context import RegistryError
    monkeypatch.setenv("JARVIS_BUSINESSES_DIR", str(tmp_path / "bussineses"))
    with pytest.raises(RegistryError, match="folder not found"):
        sim.build(root, ":memory:", "scripted")
    with pytest.raises(SystemExit, match="folder not found.*bussineses.*JARVIS_BUSINESSES_DIR"):
        sim.main(["--tasks", "--db", ":memory:", "--root", str(root)])
