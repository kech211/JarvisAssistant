"""The free route: clear questions about the task list answered by fixed
code, with no model call. All names are invented (alpha: Ana, Adi)."""

import copy

import pytest

from jarvis import free_route
from jarvis.pipeline import Jarvis
from jarvis.models import ScriptedClient
from tests.conftest import ALPHA, make, msg, reply, write_business, write_settings


def ask(text, **more):
    more.setdefault("mentions_jarvis", True)
    return msg(text, **more)


def alpha(j):
    return j.store.for_business("alpha")


def free(root, text, tasks=(), **more):
    """Ask with a model that has no replies: any model call would fail."""
    j, client = make(root, [])
    for t in tasks:
        alpha(j).seed_task(**t)
    res = j.handle(ask(text, **more))
    assert client.calls == [] and res.model_calls == 0 and res.error is None, res
    return j, res


ALL_FORMS = ["apa yang belum beres", "apa aja yang belum beres?", "yang belum beres apa aja", "ada tugas apa aja",
             "list tugas", "daftar tugas", "tugas apa aja yang belum selesai", "tugas apa aja yang belum beres",
             "@Jarvis apa aja yg blm beres ya?", "Jarvis, apa saja yang belom beres dong", "APA AJ YG BLM BERES nih",
             "@jarvis list tugas kak"]


@pytest.mark.parametrize("text", ALL_FORMS)
def test_all_open_tasks_forms(root, text):
    j, res = free(root, text, [{"name": "Antar cat", "owner": "Adi"}])
    assert (res.status, res.route, res.reply.kind) == ("handled", "free_route", "answer")
    assert res.reply.text == "yang belum beres:\n- Antar cat (Kak Adi)"
    bs = alpha(j)
    row = bs.message("sim:alpha-group", "m1")
    assert row["decided"] and row["handled_note"] == "free_route:all_open_tasks"
    out = bs.outbox()
    assert len(out) == 1 and out[0]["text"] == res.reply.text and out[0]["in_reply_to"] == "m1"
    assert bs.model_calls() == [] and bs.task_history() == []


@pytest.mark.parametrize("text", ["tugas adi apa", "tugas Adi apa aja?", "tugas di yang belum beres apa aja",
                                  "tugas adi yg blm selesai apa", "adi ada tugas apa aja", "tugas kak adi apa aja ya"])
def test_one_persons_tasks(root, text):
    _, res = free(root, text, [{"name": "Antar cat", "owner": "Adi"}, {"name": "Cek kas", "owner": "Ana"}])
    assert res.route == "free_route" and res.reply.text == "tugas Kak Adi yang belum beres:\n- Antar cat"


@pytest.mark.parametrize("text", ["tugasku apa", "tugasku apa aja", "tugas aku apa aja?", "tugasku tinggal apa"])
def test_the_askers_own_tasks(root, text):
    j, res = free(root, text, [{"name": "Antar cat", "owner": "Adi"}, {"name": "Cek kas", "owner": "Ana"}])
    assert res.reply.text == "tugas Bu Ana yang belum beres:\n- Cek kas"
    assert alpha(j).message("sim:alpha-group", "m1")["handled_note"] == "free_route:my_open_tasks"


NEAR_MISSES = ["apa yang belum beres kemarin", "tugas adi yang telat apa aja", "list tugas besok",
               "apa yang belum beres? terus stok cat gimana", "tugas apa aja yang belum beres tanggal 7",
               "tugas budi apa aja", "tugas tim apa aja", "tolong catat tugas adi antar cat",
               "tugasku udah beres", "daftar tugas " + "dong " * 20]


@pytest.mark.parametrize("text", NEAR_MISSES)
def test_near_misses_fall_through_to_the_model(root, text):
    j, client = make(root, [reply(kind="answer", text="dari model")])
    alpha(j).seed_task(name="Antar cat", owner="Adi")
    res = j.handle(ask(text))
    assert [c["role"] for c in client.calls] == ["assistant"]
    assert res.route == "assistant" and res.reply.text == "dari model"


def test_ambiguous_name_falls_through(root):
    two = copy.deepcopy(ALPHA)
    two.update(key="delta", name="Delta", groups=[{"id": "sim:delta-group", "name": "D"}])
    two["members"][0]["called"] = ["kakak"]
    two["members"][1]["called"] = ["kakak"]
    write_business(root, two, "d")
    j, client = make(root, [reply(kind="answer", text="yang mana?")])
    res = j.handle(ask("tugas kakak apa aja", group="sim:delta-group"))
    assert res.route == "assistant" and len(client.calls) == 1


def test_not_mentioned_goes_to_the_router(root):
    j, client = make(root, [{"route": "quiet", "reason": "?"}])
    res = j.handle(msg("apa yang belum beres"))
    assert [c["role"] for c in client.calls] == ["router"] and res.route == "quiet"


def test_a_photo_and_a_forward_fall_through(root):
    j, client = make(root, [reply(kind="answer", text="a"), reply(kind="answer", text="b")])
    assert j.handle(ask("list tugas", kind="photo")).route == "assistant"
    assert j.handle(ask("list tugas", mid="m2", minute=1, forwarded=True)).route == "assistant"


def test_two_bubbles_in_the_burst_fall_through(root):
    j, client = make(root, [reply(kind="answer", text="dari model")])
    j.store_only(msg("eh bentar", mid="m0", minute=-1))
    res = j.handle(ask("list tugas"))
    assert res.route == "assistant" and len(client.calls) == 1


def test_a_reply_to_jarvis_counts(root):
    j, client = make(root, [])
    j.handle(msg("ada yang bisa dibantu?", sender="sim:jarvis", mid="j1"))
    res = j.handle(msg("list tugas", reply_to="j1", mid="m2", minute=1))
    assert res.route == "free_route" and res.reply.text == "nggak ada yang belum beres 👍" and client.calls == []


def test_empty_lists(root):
    assert free(root, "list tugas")[1].reply.text == "nggak ada yang belum beres 👍"
    done = [{"name": "Sudah", "owner": "Adi", "status": "done"}, {"name": "Batal", "owner": "Adi", "status": "cancelled"}]
    assert free(root, "tugas adi apa aja", done)[1].reply.text == "Kak Adi lagi nggak ada tugas yang belum beres 👍"


def test_many_late_and_dated_tasks(root):
    tasks = [{"name": "Cek kas"},
             {"name": "Antar cat", "owner": "Adi", "deadline": "2027-01-08"},
             {"name": "Bayar listrik", "owner": "Ana", "deadline": "2027-01-04"},
             {"name": "Stok opname", "owner": "Adi", "deadline": "2027-01-05", "deadline_time": "15:00"},
             {"name": "Telepon pemasok", "owner": "Ana", "deadline": "2027-01-06", "status": "maybe"}]
    _, res = free(root, "apa aja yang belum beres", tasks)
    assert res.reply.text == ("yang belum beres:\n"
                              "- Bayar listrik (Bu Ana), Senin 4/1 (telat)\n"
                              "- Stok opname (Kak Adi), hari ini 15:00\n"
                              "- Telepon pemasok (Bu Ana), besok (belum pasti)\n"
                              "- Antar cat (Kak Adi), Jumat 8/1\n"
                              "- Cek kas (belum ada yang pegang)")


def test_an_over_long_list_keeps_whole_lines(root):
    write_settings(root, max_reply_chars=120)
    tasks = [{"name": f"Kirim pesanan nomor {n}", "owner": "Adi"} for n in range(1, 11)]
    _, res = free(root, "list tugas", tasks)
    lines = res.reply.text.split("\n")
    assert len(res.reply.text) <= 120 and lines[0] == "yang belum beres:"
    shown = lines[1:-1]
    assert shown and all(line.endswith("(Kak Adi)") for line in shown)
    assert lines[-1] == f"+{10 - len(shown)} lagi"


def test_another_businesss_tasks_never_appear(root):
    j, client = make(root, [])
    j.store.for_business("beta").seed_task(name="Rahasia beta", owner="Bima")
    alpha(j).seed_task(name="Antar cat", owner="Adi")
    res = j.handle(ask("list tugas"))
    assert "Rahasia" not in res.reply.text and "Antar cat" in res.reply.text
    # A name of the other business is nobody here: the model decides.
    j2, client2 = make(root, [reply(kind="answer", text="di sini aku cuma pegang Alpha")])
    assert j2.handle(ask("tugas bima apa aja")).route == "assistant"
    assert j.store.for_business("beta").outbox() == []


def test_switched_off_by_setting(root):
    write_settings(root, free_route=False)
    j, client = make(root, [reply(kind="answer", text="dari model")])
    res = j.handle(ask("list tugas"))
    assert res.route == "assistant" and len(client.calls) == 1


def test_delivered_twice_answers_once(root):
    j, res = free(root, "list tugas")
    again = j.handle(ask("list tugas"))
    assert again.status == "quiet" and len(alpha(j).outbox()) == 1


def test_a_rule_can_be_added_by_appending(root, monkeypatch):
    rule = free_route.Rule("ping", lambda text, business: text == "tes", lambda b, s, sender, now, m: "aku di sini")
    monkeypatch.setattr(free_route, "RULES", [*free_route.RULES, rule])
    j, res = free(root, "@Jarvis tes!")
    assert res.reply.text == "aku di sini"
    assert alpha(j).message("sim:alpha-group", "m1")["handled_note"] == "free_route:ping"


def test_normalise_folds_chat_spellings():
    from jarvis.context import Registry  # noqa: F401
    class B:  # only the names and ids are read
        jarvis_names = ("Jarvis",)
        jarvis_ids = ("sim:jarvis",)
    assert free_route.normalise("@Jarvis  Apa-aja yg BLM beres, ya?? 🙏", B) == "apa aja yang belum beres"
    assert free_route.normalise("ga gak ngga nggak tdk apa saja", B) == "tidak tidak tidak tidak tidak apa aja"


def test_a_bare_question_under_a_quoted_bubble_falls_through(root):
    j, client = make(root, [reply(kind="answer", text="dari model")])
    j.handle(msg("ada yang bisa dibantu?", sender="sim:jarvis", mid="j1"))
    res = j.handle(msg("yang belum beres apa?", reply_to="j1", mid="m2", minute=1))
    assert res.route == "assistant" and res.reply.text == "dari model" and len(client.calls) == 1


def test_jarvis_own_number_is_a_mention_of_jarvis(root):
    own = copy.deepcopy(ALPHA)
    own.update(key="gamma", name="Gamma", groups=[{"id": "sim:gamma-group", "name": "G"}])
    own["jarvis"]["ids"] = ["sim:jarvis", "6281200000@s.whatsapp.net"]
    write_business(root, own, "g")
    j, client = make(root, [])
    res = j.handle(ask("@6281200000 list tugas kak", group="sim:gamma-group"))
    assert res.route == "free_route" and client.calls == []


@pytest.mark.parametrize("text", ["@6281299999 list tugas", "@Jarvis tugas @adi apa aja", "list tugas @628777"])
def test_a_mention_of_someone_else_falls_through(root, text):
    j, client = make(root, [reply(kind="answer", text="dari model")])
    res = j.handle(ask(text))
    assert res.route == "assistant" and len(client.calls) == 1
    assert "@" in free_route.without_mention(text, j.registry.get("alpha"))


def test_a_fault_in_the_free_route_still_gets_an_answer_from_the_model(root, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("rule broke")
    monkeypatch.setattr(free_route, "try_answer", boom)
    j, client = make(root, [reply(kind="answer", text="dari model"), reply(kind="answer", text="lagi")])
    res = j.handle(ask("list tugas"))
    assert res.route == "assistant" and res.status == "handled" and res.reply.text == "dari model"
    j.handle(ask("list tugas", mid="m2", minute=30 * 60))
    notes = alpha(j).attention()
    assert [(n["kind"], n["detail"]) for n in notes] == [("free_route_error", "RuntimeError: rule broke")]
