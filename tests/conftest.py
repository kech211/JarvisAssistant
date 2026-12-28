"""Shared test helpers: a throw-away root with two pretend businesses.

No test here reads the real business folders. Pretend businesses come from
three places: `alpha` and `beta`, written into a temp folder by the `root`
fixture; `demo-toko` and `demo-bakery` in tests/fixtures/businesses; and
the tracked template business `example-toko` in businesses/, which has
every specialist switched on.
"""

import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from jarvis.models import ScriptedClient
from jarvis.pipeline import Jarvis
from jarvis.types import IncomingMessage

REPO = Path(__file__).resolve().parent.parent
FIXTURES = REPO / "tests" / "fixtures" / "businesses"  # demo-toko and demo-bakery, both invented
TOKO_GROUP = "sim:demo-toko"
# The tests write their own settings file, so changing a model or a cap in
# the real settings.json can never turn the suite red.
TEST_SETTINGS = {
    "models": {"router": "test-small-model", "assistant": "test-big-model", "judge": "test-judge-model",
               "searcher": "test-search-model"},
    "effort": {"router": "low", "assistant": "medium"},
    "max_output_tokens": {"router": 2000, "assistant": 8000},
    "caps": {"max_model_calls_per_message": 3, "max_recent_messages": 30, "recent_window_hours": 12,
             "max_open_tasks": 60, "max_reply_chars": 600},
}


def write_settings(folder: Path, **caps) -> Path:
    data = dict(TEST_SETTINGS, caps={**TEST_SETTINGS["caps"], **caps})
    (folder / "settings.json").write_text(json.dumps(data), encoding="utf-8")
    return folder
WIB = timezone(timedelta(hours=7))
NOW = datetime(2027, 1, 5, 10, 0, tzinfo=WIB)  # a Tuesday


def _business(key, name, group, people, specialists=("assistant",)):
    return {
        "key": key,
        "name": name,
        "timezone": "Asia/Jakarta",
        "groups": [{"id": group, "name": name + " staff"}],
        "jarvis": {"ids": ["sim:jarvis"], "names": ["Jarvis"]},
        "members": people,
        "specialists": list(specialists),
    }


def write_business(root: Path, data: dict, secret: str) -> None:
    folder = root / "businesses" / data["key"]
    (folder / "knowledge").mkdir(parents=True)
    (folder / "business.json").write_text(json.dumps(data), encoding="utf-8")
    (folder / "persona.md").write_text(f"Voice of {data['name']}.", encoding="utf-8")
    (folder / "knowledge" / "rules.md").write_text(f"# Rules\n{secret}\n", encoding="utf-8")
    # The Assistant is only shown the people document, so the secret sits there too.
    (folder / "knowledge" / "people.md").write_text(f"# People\n{secret}\n", encoding="utf-8")


ALPHA = _business("alpha", "Alpha", "sim:alpha-group", [
    {"name": "Ana", "role": "owner", "address_as": "Bu", "ids": ["sim:ana"],
     "display_names": ["Ana"], "called": ["an", "bu ana"]},
    {"name": "Adi", "role": "staff", "address_as": "Kak", "ids": ["sim:adi"],
     "display_names": ["Adi"], "called": ["di"]},
])
BETA = _business("beta", "Beta", "sim:beta-group", [
    {"name": "Bima", "role": "owner", "address_as": "Pak", "ids": ["sim:bima"],
     "display_names": ["Bima"], "called": ["bim"]},
    {"name": "Bela", "role": "staff", "address_as": "Kak", "ids": ["sim:bela"],
     "display_names": ["Bela"], "called": ["bel"]},
])


@pytest.fixture
def root(tmp_path):
    """A project root with businesses alpha and beta, the real prompts and
    the test settings."""
    shutil.copytree(REPO / "prompts", tmp_path / "prompts")
    write_settings(tmp_path)
    write_business(tmp_path, ALPHA, "ALPHA-SECRET-RULE")
    write_business(tmp_path, BETA, "BETA-SECRET-RULE")
    return tmp_path


def msg(text="halo", sender="sim:ana", group="sim:alpha-group", mid="m1", minute=0, **more):
    return IncomingMessage(
        group_id=group, sender_id=sender, sender_name=more.pop("sender_name", sender.split(":")[-1].title()),
        sent_at=NOW + timedelta(minutes=minute), message_id=mid, text=text, **more,
    )


def reply(actions=(), kind="none", text=""):
    """A specialist reply in the documented shape."""
    return {"actions": list(actions), "reply": {"kind": kind, "text": text}}


def new_task(name="Kirim barang", **more):
    base = {"type": "new_task", "name": name, "owner": None, "deadline": None,
            "deadline_time": None, "items": [], "certainty": "sure", "source_message_ids": []}
    base.update(more)
    return base


def make(root, replies, **kw):
    """A Jarvis on an in-memory store with a scripted model."""
    client = ScriptedClient(replies)
    return Jarvis(root=root, db_path=":memory:", model=client, **kw), client


def make_toko(root, replies, **kw):
    """The same, reading the pretend businesses in tests/fixtures instead."""
    return make(root, replies, businesses_dir=FIXTURES, **kw)


def toko_msg(text="halo", sender="sim:hadi", mid="m1", minute=0, **more):
    return msg(text, sender=sender, group=TOKO_GROUP, mid=mid, minute=minute, **more)


EXAMPLE = REPO / "businesses"  # the tracked template business, invented
EXAMPLE_GROUP = "sim:example-toko"


def make_example(root, replies, **kw):
    """A Jarvis for the example business (assistant, sop_expert and researcher all on)."""
    return make(root, replies, businesses_dir=EXAMPLE, **kw)


def example_msg(text="halo", sender="sim:santi", mid="m1", minute=0, **more):
    return msg(text, sender=sender, group=EXAMPLE_GROUP, mid=mid, minute=minute, **more)


def ask(text, **more):
    """A message that mentions Jarvis in the example business's group."""
    return example_msg(text, mentions_jarvis=True, **more)


# A third pretend business, the only one with the "expenses" feature on. It
# has its own folder so that the two businesses above stay exactly as they were.
TEKNIK = REPO / "tests" / "fixtures" / "expense_businesses"  # demo-teknik, invented
TEKNIK_GROUP = "sim:demo-teknik"


def make_teknik(root, replies, **kw):
    """A Jarvis for demo-teknik (Assistant only, expenses on, time zone +08:00)."""
    return make(root, replies, businesses_dir=TEKNIK, **kw)


def teknik_msg(text="halo", sender="sim:rini", mid="m1", minute=0, **more):
    return msg(text, sender=sender, group=TEKNIK_GROUP, mid=mid, minute=minute, **more)


def new_expense(amount=250000, what="kabel", **more):
    """A new_expense action as the model writes it: unused text fields are "" and are dropped."""
    return {"type": "new_expense", "amount": amount, "what": what, **more}
