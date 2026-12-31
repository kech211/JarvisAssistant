"""The command line: preview, the connection file, and the settings block."""

import json
from datetime import timedelta

from jarvis.page.__main__ import main, read_connection
from jarvis.page.config import load_page_config
from tests.conftest import FIXTURES, NOW
from tests.page.conftest import stamp


def test_preview_with_pretend_tasks_needs_no_google(tmp_path, root, capsys):
    out = tmp_path / "page.html"
    assert main(["preview", "--demo", "--root", str(root), "--businesses", str(FIXTURES), "--out", str(out)]) == 0
    html = out.read_text(encoding="utf-8")
    assert "Demo Toko Cat" in html and "Hari ini" in html and "Mungkin tugas?" in html


def test_connection_file(tmp_path):
    path = tmp_path / "connection.json"
    assert read_connection(None, NOW).connected is None
    assert read_connection(path, NOW).connected is None  # no file yet
    path.write_text(json.dumps({"connected": True, "at": stamp(NOW - timedelta(minutes=1))}))
    assert read_connection(path, NOW).connected is True
    path.write_text(json.dumps({"connected": True, "at": stamp(NOW - timedelta(minutes=30))}))
    assert read_connection(path, NOW).connected is False  # stopped being refreshed
    path.write_text(json.dumps({"connected": False, "at": stamp(NOW)}))
    assert read_connection(path, NOW).connected is False
    path.write_text("not json")
    assert read_connection(path, NOW).connected is False


def test_page_settings_block_is_optional(tmp_path):
    assert load_page_config(tmp_path).silent_after_days == 3
    (tmp_path / "settings.json").write_text(json.dumps({"page": {"silent_after_days": 5, "unknown": 1}}))
    config = load_page_config(tmp_path)
    assert config.silent_after_days == 5 and config.language == "id"


def test_silent_days_setting_is_used(world):
    from dataclasses import replace
    from jarvis.page.view import draw
    world.task(world.alpha, "Quiet", days_old=4)
    world.config = replace(world.config, silent_after_days=5)
    assert "Silent" not in str(draw(world.registry, world.store, world.now, world.config, draw_id="d")[0].values())


def test_sync_without_sheet_settings_idles_instead_of_stopping(root, monkeypatch, capsys):
    """Under "restart always" a command that stops is started again for ever."""
    import pytest
    import jarvis.page.__main__ as cli
    for name in ("JARVIS_SHEET_ID", "JARVIS_SHEET_KEY_JSON", "JARVIS_SHEET_KEY_FILE"):
        monkeypatch.delenv(name, raising=False)

    class Waited(Exception):
        pass

    def fake_idle(seconds):
        raise Waited
    monkeypatch.setattr(cli, "idle", fake_idle)
    with pytest.raises(Waited):
        cli.main(["sync", "--root", str(root), "--db", ":memory:"])
    said = capsys.readouterr().out
    assert "idle" in said and "JARVIS_SHEET_ID and JARVIS_SHEET_KEY_JSON" in said
    assert cli.main(["sync", "--once", "--root", str(root), "--db", ":memory:"]) == 1  # asked for one round: say no


def test_just_after_a_restart_not_connected_is_shown_as_starting(tmp_path, world):
    from jarvis.page.view import draw
    path = tmp_path / "connection.json"
    path.write_text(json.dumps({"connected": False, "state": "no_connection", "at": stamp(NOW)}))
    fresh = read_connection(path, NOW, started=NOW - timedelta(seconds=40))
    assert fresh.starting and not fresh.connected
    assert "just started" in str(draw(world.registry, world.store, NOW, world.config, draw_id="d",
                                      connection=fresh)[0].values())
    later = read_connection(path, NOW, started=NOW - timedelta(minutes=3))
    assert not later.starting and later.connected is False  # after two minutes it is a real alarm
    path.write_text(json.dumps({"connected": True, "state": "connected", "at": stamp(NOW)}))
    assert not read_connection(path, NOW, started=NOW).starting  # connected wins at once


def test_listening_only_is_said_on_the_page(tmp_path, world):
    from jarvis.page.view import draw
    path = tmp_path / "connection.json"
    path.write_text(json.dumps({"connected": True, "state": "listening_only", "at": stamp(NOW)}))
    text = str(draw(world.registry, world.store, NOW, world.config, draw_id="d",
                    connection=read_connection(path, NOW))[0].values())
    assert "reading only" in text


def test_the_loop_says_once_that_it_works_and_again_after_trouble(world, monkeypatch):
    import jarvis.page.sync as sync

    class Stop(Exception):
        pass
    rounds = iter([None, None, "fail", None, Stop])

    def nap(seconds):
        step = next(rounds)
        if step is Stop:
            raise Stop
        world.sheet.fail_writes = 1 if step == "fail" else 0
        if step == "fail":
            world.task(world.alpha, "new")  # gives the next round something to write
    monkeypatch.setattr(sync.time, "sleep", nap)
    lines = []
    try:
        sync.run_forever(world.registry, world.store, world.sheet, world.config, log=lines.append)
    except Stop:
        pass
    lines = [line for line in lines if not line.startswith("knowledge box")]  # the box step has lines of its own
    assert [("working" in line, "sheet problem" in line) for line in lines] == [
        (True, False), (False, True), (True, False)]


# --- the very first start: the business folders are still being unpacked -----------------------
class Waited(Exception):
    pass


def waiting_page(monkeypatch, on_look=lambda looks: None):
    """The page with pretend waiting. `on_look(n)` runs at the n-th five-second
    wait; the long wait for the Sheet settings ends the test with Waited."""
    import jarvis.page.__main__ as cli
    for name in ("JARVIS_SHEET_ID", "JARVIS_SHEET_KEY_JSON", "JARVIS_SHEET_KEY_FILE", "JARVIS_BUSINESS_NAMES"):
        monkeypatch.delenv(name, raising=False)
    waits = []

    def fake_idle(seconds):
        waits.append(seconds)
        if seconds != 5:
            raise Waited
        if len(waits) > 50:
            raise AssertionError("the page never stopped waiting")
        on_look(len(waits))
    monkeypatch.setattr(cli, "idle", fake_idle)
    return cli, waits


def test_sync_waits_for_the_business_folders_instead_of_stopping(root, tmp_path, monkeypatch, capsys):
    """On a new install the page starts before Jarvis has unpacked the
    private business folders. Stopping would only make Docker start it again."""
    import pytest
    import shutil
    target = tmp_path / "local" / "businesses"

    def unpack(looks):
        if looks == 2:
            target.mkdir(parents=True)  # there, but still empty: not ready either
        if looks == 4:
            target.rmdir()
            shutil.copytree(root / "businesses", target)
    cli, waits = waiting_page(monkeypatch, unpack)
    with pytest.raises(Waited):
        cli.main(["sync", "--root", str(root), "--businesses", str(target), "--db", ":memory:"])
    said = capsys.readouterr().out
    assert waits == [5, 5, 5, 5, 3600], "it looked every five seconds, then went on to its usual start"
    assert said.count("The business folders are not there yet; the page waits for Jarvis to unpack them.") == 1
    assert "page sync is idle" in said and str(tmp_path) not in said


def test_sync_with_the_folders_in_place_does_not_wait(root, monkeypatch, capsys):
    import pytest
    cli, waits = waiting_page(monkeypatch)
    with pytest.raises(Waited):
        cli.main(["sync", "--root", str(root), "--businesses", str(root / "businesses"), "--db", ":memory:"])
    assert waits == [3600] and "not there yet" not in capsys.readouterr().out


def test_any_other_trouble_with_the_business_folders_still_stops_the_page(root, monkeypatch):
    import pytest
    from jarvis.context import RegistryError
    cli, waits = waiting_page(monkeypatch)
    start = ["sync", "--root", str(root), "--businesses", str(root / "businesses"), "--db", ":memory:"]
    monkeypatch.setenv("JARVIS_BUSINESS_NAMES", "nobody=Some Name")
    with pytest.raises(RegistryError, match="does not have"):
        cli.main(start)
    monkeypatch.delenv("JARVIS_BUSINESS_NAMES")
    (root / "businesses" / "alpha" / "business.json").write_text(json.dumps({"key": "alpha"}))
    with pytest.raises(RegistryError, match="is missing"):
        cli.main(start)
    assert waits == []


def test_only_the_program_that_keeps_running_waits(root, tmp_path, monkeypatch):
    """One round, the check and the preview were asked for by a person at a
    keyboard: they say what is wrong and stop, as before."""
    import pytest
    from jarvis.context import RegistryError
    cli, waits = waiting_page(monkeypatch)
    for command in (["sync", "--once"], ["check"], ["preview", "--demo"]):
        with pytest.raises(RegistryError, match="business folder not found"):
            cli.main([*command, "--root", str(root), "--businesses", str(tmp_path / "nowhere"), "--db", ":memory:"])
    assert waits == []
