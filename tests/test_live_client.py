"""The routing client: the model id of a role decides which provider answers."""

import pytest

from jarvis.live_client import LiveClient, is_gemini
from jarvis.models import ScriptedClient
from jarvis.settings import Settings, load_settings
from jarvis.types import ModelError
from tests.conftest import FIXTURES, REPO

SETTINGS = Settings(models={"router": "gemini-test-small", "assistant": "test-big-model", "judge": "claude-test"})


def ask(client, role):
    return client.complete(role=role, system="s", user="u", schema={}).data


def test_a_gemini_model_id_goes_to_gemini_and_everything_else_to_claude():
    claude, gemini = ScriptedClient(lambda *a: {"from": "claude"}), ScriptedClient(lambda *a: {"from": "gemini"})
    client = LiveClient(SETTINGS, anthropic=claude, gemini=gemini)
    assert ask(client, "router") == {"from": "gemini"}
    assert ask(client, "assistant") == {"from": "claude"} and ask(client, "judge") == {"from": "claude"}
    assert ask(client, "role-without-a-model") == {"from": "claude"}  # Claude's client words that error
    assert [c["role"] for c in gemini.calls] == ["router"]


def test_a_provider_is_only_built_when_a_role_needs_it(monkeypatch):
    """With Claude-only settings no Gemini key is ever looked for, and the other way round."""
    import jarvis.anthropic_client as claude_module
    import jarvis.gemini_client as gemini_module

    def must_not_be_built(*args, **kwargs):
        raise AssertionError("this provider is not used by any role that was called")

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(gemini_module, "GeminiClient", must_not_be_built)
    monkeypatch.setattr(claude_module, "AnthropicClient", lambda settings: ScriptedClient(lambda *a: {"ok": 1}))
    assert ask(LiveClient(SETTINGS), "assistant") == {"ok": 1}

    monkeypatch.setattr(claude_module, "AnthropicClient", must_not_be_built)
    monkeypatch.setattr(gemini_module, "GeminiClient", lambda settings: ScriptedClient(lambda *a: {"ok": 2}))
    assert ask(LiveClient(SETTINGS), "router") == {"ok": 2}


def test_a_gemini_role_without_a_key_fails_with_a_clear_error(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(ModelError, match="GEMINI_API_KEY"):
        ask(LiveClient(SETTINGS), "router")


def test_the_shipped_settings_use_claude_for_every_role():
    assert not any(is_gemini(model) for model in load_settings(REPO).models.values())


def test_the_simulator_builds_the_routing_client_for_the_real_model(root):
    from jarvis import sim

    assert isinstance(sim.build(root, ":memory:", "anthropic", FIXTURES).model, LiveClient)


# ---------------------------------------------------------------- what may go to Google

@pytest.fixture
def gemini_root(root, monkeypatch):
    """A project whose settings put the router on a Gemini model."""
    import json

    path = root / "settings.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["models"]["router"] = "gemini-test-small"
    path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.delenv("JARVIS_GEMINI_PAID_KEY", raising=False)
    return root


def test_the_guard_says_nothing_when_no_model_is_a_gemini_one(monkeypatch):
    from jarvis.live_client import gemini_guard

    monkeypatch.delenv("JARVIS_GEMINI_PAID_KEY", raising=False)
    assert gemini_guard(["claude-test", None], businesses=FIXTURES, cases="anywhere.json") is None


def test_the_simulator_refuses_to_send_a_private_business_to_gemini(gemini_root, capsys):
    from jarvis import sim
    from jarvis.live_client import GeminiRefused

    with pytest.raises(GeminiRefused, match="JARVIS_GEMINI_PAID_KEY"):
        sim.build(gemini_root, ":memory:", "anthropic", FIXTURES)
    args = ["--model", "anthropic", "--db", ":memory:", "--root", str(gemini_root), "--tasks"]
    assert sim.main([*args, "--businesses", str(FIXTURES)]) == 2
    said = capsys.readouterr().err
    assert "JARVIS_GEMINI_PAID_KEY" in said and "billing" in said and "--businesses businesses" in said


def test_the_simulator_may_send_the_invented_business_or_anything_once_the_owner_agreed(gemini_root, monkeypatch, capsys):
    from jarvis import sim

    assert isinstance(sim.build(gemini_root, ":memory:", "anthropic", REPO / "businesses").model, LiveClient)
    printed = capsys.readouterr().out
    assert "Google" in printed and "gemini-test-small" in printed and str(REPO / "businesses") in printed
    monkeypatch.setenv("JARVIS_GEMINI_PAID_KEY", "yes")
    assert isinstance(sim.build(gemini_root, ":memory:", "anthropic", FIXTURES).model, LiveClient)
    assert str(FIXTURES) in capsys.readouterr().out


def test_the_simulator_without_a_gemini_model_is_not_guarded(root, monkeypatch, capsys):
    from jarvis import sim

    monkeypatch.delenv("JARVIS_GEMINI_PAID_KEY", raising=False)
    sim.build(root, ":memory:", "anthropic", FIXTURES)
    sim.build(root, ":memory:", "scripted", FIXTURES)
    assert "Google" not in capsys.readouterr().out


def test_the_simulator_on_the_shipped_settings_asks_claude_exactly_as_the_claude_client_does(monkeypatch):
    """sim.build(..., "anthropic") goes through LiveClient; the request must be the one AnthropicClient sends."""
    from types import SimpleNamespace

    import anthropic

    from jarvis import sim
    from jarvis.anthropic_client import AnthropicClient

    class FakeSDK:
        def __init__(self):
            self.sent = []
            self.messages = SimpleNamespace(create=self._create)

        def _create(self, **request):
            self.sent.append(request)
            usage = SimpleNamespace(input_tokens=1, output_tokens=1, cache_read_input_tokens=0,
                                    cache_creation_input_tokens=0)
            return SimpleNamespace(stop_reason="end_turn", usage=usage, model=request["model"],
                                   content=[SimpleNamespace(type="text", text='{"route": "quiet"}')])

    through_sim, direct = FakeSDK(), FakeSDK()
    monkeypatch.setattr(anthropic, "Anthropic", lambda *args, **kwargs: through_sim)
    model = sim.build(REPO, ":memory:", "anthropic", REPO / "businesses").model
    schema = {"type": "object", "properties": {"route": {"type": "string"}}, "required": ["route"],
              "additionalProperties": False}
    roles = [role for role in load_settings(REPO).models if role != "searcher"]
    for role in roles:
        model.complete(role=role, system="SYS", user="USR", schema=schema)
        AnthropicClient(load_settings(REPO), sdk=direct).complete(role=role, system="SYS", user="USR", schema=schema)
    assert len(through_sim.sent) == len(roles) and through_sim.sent == direct.sent
