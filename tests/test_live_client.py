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
