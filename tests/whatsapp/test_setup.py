"""Finding the ids by listening (`discover`) and starting on a server (`serve`)."""

import base64
import io
import json
import shutil
import tarfile
import threading
import time

import pytest

from jarvis.whatsapp import __main__ as cli
from tests.conftest import FIXTURES
from tests.whatsapp.pretend_waha import GROUP, KEY, OTHER_GROUP, PretendWaha, message_event


@pytest.fixture
def server(monkeypatch):
    s = PretendWaha()
    monkeypatch.setenv("WAHA_URL", s.url)
    monkeypatch.setenv("WAHA_API_KEY", KEY)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("JARVIS_DRY_RUN", raising=False)
    yield s
    s.close()


def args(root, *more):
    return ["--root", str(root), "--businesses", str(FIXTURES), "--session", "Jarvis", *more]


def test_discover_learns_the_ids_by_listening_only_and_leaves_sending_off(server, tmp_path, capsys):
    done = []
    thread = threading.Thread(target=lambda: done.append(cli.main(
        ["discover", *args(tmp_path, "--business", "demo-toko", "--group-name", "Demo Toko Staff", "--names", "Hadi,Tia")])))
    thread.start()
    deadline = time.time() + 5
    while not server.ws_queries and time.time() < deadline:
        time.sleep(0.02)
    server.events.put(message_event("X1", "rahasia grup lain", group=OTHER_GROUP, sender="1@lid"))  # another group: not used
    server.events.put(message_event("A0", "selamat pagi", sender="5550001@lid"))  # no code words: not used
    server.events.put(message_event("A1", "Halo lab hadi @77700077", sender="5550001@lid", group=GROUP))
    server.events.put(message_event("A2", "halo lab Budi", sender="5550009@lid"))  # not a member name
    server.events.put(message_event("A3", "halo lab Tia", sender="5550002@lid",
                                    _data={"mentionedIdList": ["77700077@lid"]}))
    thread.join(timeout=8)
    out = capsys.readouterr().out
    assert done == [0], out
    assert "5550001" not in out and GROUP not in out and "rahasia" not in out, "ids and chat are never printed"
    whatsapp = json.loads((tmp_path / "local" / "whatsapp.json").read_text())
    ids = json.loads((tmp_path / "local" / "ids.json").read_text())
    assert whatsapp == {"session": "Jarvis", "listen_groups": [GROUP], "dry_run": True}
    assert ids["demo-toko"]["members"] == {"Hadi": ["5550001@lid"], "Tia": ["5550002@lid"]}
    assert ids["demo-toko"]["groups"] == {"Demo Toko Staff": [GROUP]}
    assert set(ids["demo-toko"]["jarvis"]) == {"6200000001@c.us", "77700077@lid"}
    assert set(server.paths()) == {("GET", "/api/sessions/Jarvis")}, "discover only reads"


def test_discover_refuses_to_overwrite_and_to_guess(server, tmp_path, capsys):
    (tmp_path / "local").mkdir()
    (tmp_path / "local" / "ids.json").write_text("{}")
    assert cli.main(["discover", *args(tmp_path, "--business", "demo-toko", "--group-name", "Demo Toko Staff")]) == 2
    (tmp_path / "local" / "ids.json").unlink()
    assert cli.main(["discover", *args(tmp_path, "--business", "nope", "--group-name", "Demo Toko Staff")]) == 2
    assert cli.main(["discover", *args(tmp_path, "--business", "demo-toko", "--group-name", "Nope")]) == 2
    assert server.requests == [] and server.ws_queries == []


class Stop(Exception):
    pass


def test_serve_unpacks_the_private_bundle_and_waits_calmly_when_a_setting_is_missing(server, tmp_path, monkeypatch, capsys):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:xz") as archive:
        archive.add(FIXTURES / "demo-toko", arcname="demo-toko")
    monkeypatch.setenv("JARVIS_BUSINESS_BUNDLE", base64.b64encode(buffer.getvalue()).decode())
    monkeypatch.setenv("WAHA_SESSION", "Jarvis")
    (tmp_path / "local").mkdir()
    (tmp_path / "local" / "whatsapp.json").write_text(json.dumps({"session": "Jarvis", "listen_groups": [GROUP]}))
    shutil.copytree(FIXTURES.parent.parent.parent / "prompts", tmp_path / "prompts")

    def no_sleep(seconds):
        raise Stop

    monkeypatch.setattr(cli.time, "sleep", no_sleep)
    with pytest.raises(Stop):  # stands for "waits forever"
        cli.main(["serve", "--root", str(tmp_path), "--db", str(tmp_path / "data" / "j.db")])
    out = capsys.readouterr().out
    assert (tmp_path / "local" / "businesses" / "demo-toko" / "business.json").exists()
    assert "Session 'Jarvis' is WORKING" in out
    assert "WAITING, not running: ANTHROPIC_API_KEY must be set" in out and KEY not in out


def test_serve_says_clearly_when_the_session_does_not_exist(server, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("WAHA_SESSION", "Nope")
    server.answers["/api/sessions/Nope"] = (404, {"error": "not found"})
    monkeypatch.setattr(cli.time, "sleep", lambda s: (_ for _ in ()).throw(Stop()))
    with pytest.raises(Stop):
        cli.main(["serve", "--root", str(tmp_path)])
    assert "no such session" in capsys.readouterr().out


STORE_LINE = "WAHA message store: enabled={}, full sync={} (reading old messages after an outage needs both)"


def _serve_until_it_waits(tmp_path, monkeypatch, capsys):
    """Run `serve` up to the point where it waits for the missing model key; what it printed."""
    monkeypatch.setenv("WAHA_SESSION", "Jarvis")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    (tmp_path / "local").mkdir(exist_ok=True)
    (tmp_path / "local" / "whatsapp.json").write_text(json.dumps({"session": "Jarvis", "listen_groups": [GROUP]}))
    monkeypatch.setattr(cli.time, "sleep", lambda s: (_ for _ in ()).throw(Stop()))
    with pytest.raises(Stop):
        cli.main(["serve", "--root", str(tmp_path), "--db", str(tmp_path / "data" / "j.db")])
    return capsys.readouterr().out


@pytest.mark.parametrize("config, words", [
    ({"noweb": {"store": {"enabled": True, "fullSync": False}}}, ("true", "false")),
    ({"noweb": {"store": {"enabled": True, "fullSync": True}}}, ("true", "true")),
    ({"metadata": {"SECRET-CONFIG-VALUE": "SECRET-CONFIG-VALUE"}}, ("not set", "not set")),
    (None, ("not set", "not set")),
])
def test_serve_says_in_one_line_whether_waha_keeps_old_messages(server, tmp_path, monkeypatch, capsys, config, words):
    if config is not None:
        server.session["config"] = config
    out = _serve_until_it_waits(tmp_path, monkeypatch, capsys)
    lines = out.splitlines()
    at = next(i for i, line in enumerate(lines) if line.startswith("WAHA version:"))
    assert lines[at + 1] == STORE_LINE.format(*words)  # right after the version line
    assert out.count("WAHA message store") == 1
    assert "SECRET-CONFIG-VALUE" not in out and "6200000001" not in out  # nothing else of that answer is printed
    assert "Session 'Jarvis' is WORKING" in out
    # Reading only: every request to WAHA was a GET, and the session was asked about once.
    assert {method for method, _, _ in server.requests} == {"GET"}
    assert [path for _, path, _ in server.requests].count("/api/sessions/Jarvis") == 1


def test_serve_starts_all_the_same_when_the_message_store_cannot_be_read(server, tmp_path, monkeypatch, capsys):
    def broken(self, info=None):
        raise RuntimeError("SECRET-FAULT-TEXT")

    monkeypatch.setattr(cli.Waha, "store_settings", broken)
    out = _serve_until_it_waits(tmp_path, monkeypatch, capsys)
    assert STORE_LINE.format("unknown", "unknown") in out and "SECRET-FAULT-TEXT" not in out
    assert "WAITING, not running: ANTHROPIC_API_KEY must be set" in out  # it went on to the next step as always


def test_status_command_prints_one_clear_line(tmp_path, capsys):
    assert cli.main(["status", "--db", str(tmp_path / "none.db")]) == 1
    assert capsys.readouterr().out.startswith("Jarvis has never been connected")


# --- the spending cap -------------------------------------------------------------
def test_the_spending_cap_stops_model_calls_and_survives_a_restart(tmp_path, caplog):
    from jarvis.models import ScriptedClient
    from jarvis.types import ModelError, ModelReply
    from jarvis.settings import load_settings
    from jarvis.whatsapp.budget import Budget, BudgetedClient, charge
    from jarvis.whatsapp.state import State
    from jarvis.whatsapp.status import read_status
    from tests.conftest import REPO

    def cost_usd(model, input_tokens, output_tokens, **more):  # at the prices of the shipped settings.json
        return charge(load_settings(REPO), model=model, input_tokens=input_tokens, output_tokens=output_tokens, **more)

    assert cost_usd("claude-sonnet-5-6", 1_000_000, 0) == 2.0 and cost_usd("claude-haiku-5-5", 0, 1_000_000) == 0.5
    assert cost_usd("claude-sonnet-5-6", 1_000_000, 0, cached_tokens=1_000_000) == pytest.approx(0.10)
    assert cost_usd("claude-sonnet-5-6", 1_000_000, 0, cache_write_tokens=1_000_000) == pytest.approx(2.5), "writes: the cache-write price"
    assert cost_usd("some-new-model", 1_000_000, 0) > cost_usd("claude-sonnet-5-6", 1_000_000, 0), "unknown is never cheap"
    db = tmp_path / "j.db"
    big = ModelReply(data={}, model="claude-sonnet-5-6", input_tokens=100_000, output_tokens=5_000)  # $0.25
    client = BudgetedClient(ScriptedClient(lambda *a: big), Budget(State(db), 0.50))
    call = lambda c: c.complete(role="assistant", system="s", user="u", schema={})
    call(client), call(client)
    with pytest.raises(ModelError, match="spending limit"):
        call(client)
    again = BudgetedClient(ScriptedClient(lambda *a: big), Budget(State(db), 0.50))  # after a restart
    with pytest.raises(ModelError):
        call(again)
    assert "SPENDING LIMIT REACHED" in caplog.text
    assert read_status(db)["spent_usd"] == pytest.approx(0.50) and read_status(db)["spend_limit_usd"] == 0.5
    call(BudgetedClient(ScriptedClient(lambda *a: big), Budget(State(db), 5)))  # the limit was raised


def test_a_failing_model_call_is_loud_in_the_log(tmp_path, caplog):
    from jarvis.models import ScriptedClient
    from jarvis.types import ModelError
    from jarvis.whatsapp.budget import Budget, BudgetedClient
    from jarvis.whatsapp.state import State
    client = BudgetedClient(ScriptedClient([ModelError("AuthenticationError: key expired")]), Budget(State(tmp_path / "j.db"), 5))
    with pytest.raises(ModelError):
        client.complete(role="router", system="s", user="u", schema={})
    assert "MODEL CALL FAILED" in caplog.text and "key expired" in caplog.text


def test_a_cut_off_model_call_still_counts_against_the_cap_but_a_refused_key_does_not(tmp_path):
    from jarvis.models import ScriptedClient
    from jarvis.types import ModelError
    from jarvis.whatsapp.budget import Budget, BudgetedClient
    from jarvis.whatsapp.state import State
    budget = Budget(State(tmp_path / "j.db"), 5)
    errors = [ModelError("the API key was refused: set ANTHROPIC_API_KEY in the environment"),
              ModelError("model stopped with stop_reason=max_tokens")]
    client = BudgetedClient(ScriptedClient(errors), budget, {"assistant": "claude-sonnet-5-6"})
    for expected in (0.0, 0.08):
        with pytest.raises(ModelError):
            client.complete(role="assistant", system="s" * 1000, user="u" * 1000, schema={})
        assert budget.spent() == pytest.approx(expected, abs=0.01)
    assert budget.spent() > 0.08


def test_everything_jarvis_writes_while_running_is_git_ignored():
    import subprocess
    from tests.conftest import REPO
    for name in ("data/jarvis.db", "data/jarvis.db-wal", "data/jarvis.db-shm", "data/connection.json",
                 "local/ids.json", "local/whatsapp.json", "local/businesses/x/business.json", ".env"):
        assert subprocess.run(["git", "check-ignore", "-q", name], cwd=REPO).returncode == 0, name


def test_the_cost_summary_for_the_log_has_numbers_only(tmp_path):
    from jarvis.store import Store
    shutil.copy(FIXTURES.parent.parent.parent / "settings.json", tmp_path / "settings.json")
    db = str(tmp_path / "j.db")
    assert "No model calls are on record" in cli.cost_report(tmp_path, db)
    Store(db).close()
    waits = []

    def stop_after_first(seconds):
        waits.append(seconds)
        raise Stop

    with pytest.raises(Stop):
        cli._log_costs_daily(tmp_path, db, wait=stop_after_first)
    assert waits == [24 * 3600]


def test_the_capped_searcher_shows_usage_to_the_brain_and_charges_every_search(tmp_path):
    from jarvis.whatsapp.budget import SEARCH_USD, Budget, BudgetedSearcher
    from jarvis.whatsapp.state import State

    class Inner:
        available = True
        last_usage = None

        def search(self, query):
            self.last_usage = {"model": "claude-haiku-5-5", "input_tokens": 0, "output_tokens": 0, "web_searches": 2}
            return []

    budget = Budget(State(str(tmp_path / "j.db")), 5)
    searcher = BudgetedSearcher(Inner(), budget)
    searcher.search("harga lem")
    assert searcher.last_usage["web_searches"] == 2 and searcher.available is True
    assert budget.spent() == pytest.approx(2 * SEARCH_USD)
