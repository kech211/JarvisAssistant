"""The prompt has a size limit. Only what the model is shown is shortened;
stored data is never cut. For ordinary input the text does not change at all."""

import hashlib
import json
from datetime import datetime, timedelta

from jarvis.prompt_parts import CUT_MARK
from jarvis.settings import load_settings
from jarvis.types import IncomingMessage
from tests.conftest import REPO, TOKO_GROUP, WIB, make, make_toko, msg, reply


def chat_rows(user):
    return [json.loads(line) for line in user.split("<chat>")[1].split("</chat>")[0].strip().splitlines()]


def with_caps(root, **caps):
    settings = load_settings(root)
    settings.caps.update(caps)
    return settings


def test_a_very_long_message_is_shown_cut_and_stored_whole(root):
    j, client = make(root, [reply()])
    long = "a" * 1499 + "BATAS" + "z" * 5000
    j.store_only(msg(long, mid="m0", kind="photo", image_shows="i" * 4000))
    j.store_only(msg("b" * 1500, mid="m1", minute=1))
    j.handle(msg("@Jarvis " + "c" * 3000, mid="m2", minute=2, mentions_jarvis=True))
    rows = chat_rows(client.calls[0]["user"])
    assert rows[0]["caption"] == "a" * 1499 + "B" + CUT_MARK and rows[0]["image_shows"] == "i" * 1500 + CUT_MARK
    assert rows[1]["text"] == "b" * 1500  # exactly at the cap: untouched
    assert rows[2]["trigger"] and rows[2]["text"].endswith(CUT_MARK) and len(rows[2]["text"]) == 1500 + len(CUT_MARK)
    assert j.store.for_business("alpha").message("sim:alpha-group", "m0")["text"] == long


def test_long_item_and_note_lists_are_shown_shortened(root):
    j, client = make(root, [reply()])
    bs = j.store.for_business("alpha")
    bs.seed_task(id="T1", name="Belanja besar", items=[{"name": f"Barang{n:02d}", "qty": n, "unit": "pcs"} for n in range(40)],
                 notes=[f"catatan {n}" for n in range(1, 6)])
    bs.seed_task(id="T2", name="Belanja kecil", items=[{"name": f"Benda{n:02d}", "qty": 1, "unit": "pcs"} for n in range(30)],
                 notes=["satu", "dua", "tiga"])
    j.handle(msg("@Jarvis apa aja?", mentions_jarvis=True))
    t1, t2 = [line for line in client.calls[0]["user"].splitlines() if line.startswith(("T1 |", "T2 |"))]
    assert "Barang29 29 pcs, (+10 more items not shown)" in t1 and "Barang30" not in t1
    assert t1.endswith("notes: (2 earlier notes not shown) / catatan 3 / catatan 4 / catatan 5")
    assert "Benda29" in t2 and "not shown" not in t2 and t2.endswith("notes: satu / dua / tiga")
    assert len(bs.get_task("T1").items) == 40 and len(bs.get_task("T1").notes) == 5  # the store keeps everything


def test_over_the_size_limit_the_oldest_chat_lines_go_first_and_never_the_trigger(root):
    j, client = make(root, [reply()], settings=with_caps(root, max_user_prompt_chars=3000))
    for n in range(10):
        j.store_only(msg(f"pesan {n} " + "x" * 300, mid=f"m{n}", minute=n))
    j.handle(msg("@Jarvis ringkas dong " + "y" * 300, mid="t", minute=20, mentions_jarvis=True))
    user = client.calls[0]["user"]
    rows = chat_rows(user)
    kept = [r["id"] for r in rows]
    assert len(user) <= 3000 and kept[-1] == "t" and rows[-1]["trigger"] is True
    assert 1 < len(kept) < 11 and kept[:-1] == [f"m{n}" for n in range(11 - len(kept), 10)]  # the newest stay
    assert f"({11 - len(kept)} older chat messages are not shown here" in user
    assert j.store.for_business("alpha").message_count("sim:alpha-group") == 11


def test_when_dropping_chat_is_not_enough_fewer_tasks_are_shown_and_the_trigger_stays(root):
    j, client = make(root, [reply()], settings=with_caps(root, max_user_prompt_chars=2500))
    bs = j.store.for_business("alpha")
    for n in range(1, 41):
        bs.seed_task(id=f"T{n}", name=f"Pekerjaan nomor {n} " + "k" * 80)
    j.store_only(msg("obrolan lama", mid="m0"))
    j.handle(msg("@Jarvis apa yang belum beres?", mid="t", minute=1, mentions_jarvis=True))
    user = client.calls[0]["user"]
    assert [r["id"] for r in chat_rows(user)] == ["t"] and "apa yang belum beres?" in user
    assert 0 < user.count("Pekerjaan nomor") < 40 and "more open tasks not shown" in user


# --- ordinary input: not one byte may change -----------------------------------
# A scoring run keys stored model replies on the exact prompt text, so the
# prompts are pinned by hash. The hashes change only when prompts/, the
# pretend business in tests/fixtures, the example business in businesses/,
# the example cases or the layout in prompt_parts.py is edited on purpose.
# Then take them again: run this file, and copy the hashes the failing
# asserts print ("pytest tests/test_prompt_caps.py -vv") into the two tests.
def _hashes(calls):
    return {c["role"]: hashlib.sha256(f"{c['role']}\n{c['system']}\n{c['user']}".encode("utf-8")).hexdigest()
            for c in calls}


def _brain(role, system, user, schema):
    return {"route": "assistant", "reason": ""} if role == "router" else reply()


def test_prompts_for_an_ordinary_chat_are_byte_for_byte_unchanged(root):
    j, client = make_toko(root, _brain)
    bs = j.store.for_business("demo-toko")
    bs.seed_task(id="T1", name="Antar Cat Contoh 5 pail ke Bu Mega", owner="Yoga", deadline="2027-01-04",
                 items=[{"name": "Cat Contoh", "qty": 5, "unit": "pail"}])
    bs.seed_task(id="T2", name="Kirim katalog", owner="Yoga", status="done")
    at = datetime(2027, 1, 5, 9, 0, tzinfo=WIB)

    def m(mid, sender, text, minute, **kw):
        return IncomingMessage(group_id=TOKO_GROUP, sender_id=sender, sender_name=sender, message_id=mid,
                               sent_at=at + timedelta(minutes=minute), text=text, **kw)

    j.store_only(m("a1", "sim:yoga", "- dempul contoh 2 set", 0))
    j.store_only(m("a2", "sim:tia", "ini nota nya", 1, kind="photo", image_shows="nota toko bangunan"))
    j.handle(m("a9", "sim:yoga", "ak belikan nanti", 5))
    assert _hashes(client.calls) == {
        "router": "414a3c24bc7154c3227bdc16582b411bebb174fa5cb3e1bb7d5915cbcb7789e2",
        "assistant": "cb50d707725812ba727958c3ede2a1089c794d60d2a9ad690b2043a55d368a3e",
    }


def test_prompts_for_one_example_eval_case_are_byte_for_byte_unchanged():
    """The same pin through the eval adapter: case E04 of the invented example
    cases, in the tracked example business."""
    from jarvis.evals import adapter, runner
    from jarvis.models import ScriptedClient

    cases = runner.load_cases(REPO / "evals" / "cases" / "example-cases.json")
    case = next(c for c in cases if c["id"] == "E04")
    client = ScriptedClient(_brain)
    adapter.play_case(case, client, _repo_jarvis)
    assert _hashes(client.calls) == {
        "router": "d09804d473e92504c23afb0a29ed1a6bd9b04c59820aa340043bc8dafe0dbc4d",
        "assistant": "3c21b9973c062f95a7730d0115f3e85f10b793be50a0cd0526aabda599fc6dc8",
    }


def _repo_jarvis(model):
    """The repo's own prompts, settings and businesses, whatever the environment says."""
    from jarvis.pipeline import Jarvis
    return Jarvis(root=REPO, db_path=":memory:", model=model, businesses_dir=REPO / "businesses")
