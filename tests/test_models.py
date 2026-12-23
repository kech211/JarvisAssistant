import hashlib
import json

import pytest

from jarvis.models import ReplayClient, ScriptedClient
from jarvis.types import MissingReply, ModelError, ModelReply

ARGS = dict(role="router", system="sys", user="usr", schema={"type": "object"})


def test_scripted_list_in_order_then_error():
    c = ScriptedClient([{"a": 1}, ModelReply(data={"b": 2}, model="x"), ModelError("no")])
    assert c.complete(**ARGS).data == {"a": 1}
    assert c.complete(**ARGS).model == "x"
    with pytest.raises(ModelError):
        c.complete(**ARGS)
    with pytest.raises(ModelError):
        c.complete(**ARGS)  # ran out of replies
    assert len(c.calls) == 4 and c.calls[0]["user"] == "usr"


def test_scripted_function():
    c = ScriptedClient(lambda role, system, user, schema: {"role": role})
    assert c.complete(**ARGS).data == {"role": "router"}


def test_replay_miss_writes_prompt_then_hit_reads_reply(tmp_path):
    key = hashlib.sha256(b"router\nsys\nusr").hexdigest()[:16]
    c = ReplayClient(tmp_path / "run")
    with pytest.raises(MissingReply) as err:
        c.complete(**ARGS)
    assert err.value.key == key
    asked = json.loads((tmp_path / "run" / f"{key}.prompt.json").read_text())
    assert asked == {"role": "router", "system": "sys", "user": "usr", "schema": {"type": "object"}}
    (tmp_path / "run" / f"{key}.reply.json").write_text('{"route": "quiet", "reason": "x"}')
    assert c.complete(**ARGS).data == {"route": "quiet", "reason": "x"}


def test_replay_broken_reply_is_a_model_error(tmp_path):
    key = hashlib.sha256(b"router\nsys\nusr").hexdigest()[:16]
    (tmp_path / f"{key}.reply.json").write_text("not json")
    with pytest.raises(ModelError):
        ReplayClient(tmp_path).complete(**ARGS)
