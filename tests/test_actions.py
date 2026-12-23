from tests.conftest import make, msg, new_task, reply


def run(root, actions, seed=(), text="@Jarvis tolong", kind="ack", say="sip"):
    j, _ = make(root, [reply(actions, kind, say)])
    bs = j.store.for_business("alpha")
    for task in seed:
        bs.seed_task(**task)
    return j.handle(msg(text, mentions_jarvis=True)), bs


def test_new_task_with_items_owner_and_date(root):
    res, bs = run(root, [new_task("Beli alat", owner="DI", deadline="2027-01-06", deadline_time="15:00",
                                  items=[{"name": "Selotip kertas", "qty": 2, "unit": "set"}])])
    t = bs.tasks()[0]
    assert (t.id, t.owner, t.deadline, t.deadline_time, t.status) == ("T1", "Adi", "2027-01-06", "15:00", "open")
    assert t.items == [{"name": "Selotip kertas", "qty": 2, "unit": "set"}]
    assert t.asked_by == "Ana" and t.source_message_ids == ["m1"] and t.group_id == "sim:alpha-group"
    assert bs.message("sim:alpha-group", "m1")["handled_note"] == "saved as T1"
    assert bs.task_history("T1")[0]["action"] == "new_task" and res.actions[0].type == "new_task"


def test_maybe_is_saved_as_maybe(root):
    _, bs = run(root, [new_task("Foto ulang display", certainty="maybe")])
    assert bs.tasks()[0].status == "maybe" and bs.tasks()[0].owner is None


def test_sources_are_noted_and_unknown_sources_dropped(root):
    j, _ = make(root, [{"route": "assistant", "reason": ""},
                       reply([new_task("Beli", source_message_ids=["m1", "ghost"])])])
    j.store_only(msg("- lem 2 set", mid="m1"))
    j.handle(msg("ak belikan nanti", mid="m2", minute=1))
    bs = j.store.for_business("alpha")
    assert bs.tasks()[0].source_message_ids == ["m1"]
    assert bs.message("sim:alpha-group", "m1")["handled_note"] == "saved as T1"


def test_bad_date_time_name_are_rejected_but_valid_ones_apply(root):
    res, bs = run(root, [new_task("A", deadline="2027-02-30"), new_task("B", deadline_time="25:00"),
                         new_task("  "), new_task("Good one")])
    assert [t.name for t in bs.tasks()] == ["Good one"]
    assert len(res.rejected) == 3 and all(r["reason"] for r in res.rejected)
    assert [a["kind"] for a in bs.attention()] == ["rejected_action"] * 3


def test_update_task_every_field(root):
    seed = [dict(id="T4", name="Beli alat", owner="Adi", items=[
        {"name": "Kuas K3", "qty": 3, "unit": "pcs"}, {"name": "Selotip kertas", "qty": 2, "unit": "set"}])]
    changes = {"name": "Beli alat plafon", "owner": "bu ana", "deadline": "2027-01-08", "deadline_time": "09:30",
               "add_items": [{"name": "Kuas roll", "qty": 2, "unit": "pcs"}], "remove_items": [" selotip  KERTAS "],
               "note": "nunggu stok"}
    res, bs = run(root, [{"type": "update_task", "task_id": "T4", "changes": changes}], seed)
    t = bs.get_task("T4")
    assert (t.name, t.owner, t.deadline, t.deadline_time) == ("Beli alat plafon", "Ana", "2027-01-08", "09:30")
    assert [i["name"] for i in t.items] == ["Kuas K3", "Kuas roll"] and t.notes == ["nunggu stok"]
    h = bs.task_history("T4")[-1]
    assert h["before"]["owner"] == "Adi" and h["after"]["owner"] == "Ana" and h["by"] == "Ana"
    assert res.actions[0].changes["deadline"] == "2027-01-08"


def test_update_accepts_the_flat_model_shape(root):
    flat = {"type": "update_task", "task_id": "T1", "name": None, "owner": None, "deadline": "2027-01-11",
            "deadline_time": None, "items": [], "add_items": [], "remove_items": [], "note": None,
            "certainty": None, "source_message_ids": []}
    _, bs = run(root, [flat], [dict(id="T1", name="Antar", deadline="2027-01-06")])
    assert bs.get_task("T1").deadline == "2027-01-11"


def test_update_can_clear_and_confirm(root):
    ch = {"deadline": "none", "owner": "none", "certainty": "sure"}
    _, bs = run(root, [{"type": "update_task", "task_id": "T1", "changes": ch}],
                [dict(id="T1", name="Antar", owner="Adi", deadline="2027-01-06", status="maybe")])
    t = bs.get_task("T1")
    assert (t.owner, t.deadline, t.status) == (None, None, "open")


def test_update_rejections(root):
    seed = [dict(id="T1", name="Antar", items=[{"name": "Cat", "qty": 1, "unit": "pail"}]),
            dict(id="T2", name="Lama", status="done")]
    res, bs = run(root, [
        {"type": "update_task", "task_id": "T1", "changes": {"remove_items": ["Kuas"]}},
        {"type": "update_task", "task_id": "T1", "changes": {}},
        {"type": "update_task", "task_id": "T2", "changes": {"note": "x"}},
        {"type": "update_task", "task_id": "T1", "changes": {"owner": "Zorro"}},
        {"type": "fly_away", "task_id": "T1"},
    ], seed)
    # The empty update is a harmless no-op: ignored, not rejected.
    assert len(res.rejected) == 4 and res.actions == [] and len(bs.attention()) == 4
    assert bs.get_task("T1").items[0]["name"] == "Cat" and bs.task_history() == []


def test_done_cancel_reopen_and_their_status_rules(root):
    seed = [dict(id="T1", name="A"), dict(id="T2", name="B", status="maybe"), dict(id="T3", name="C", status="done"),
            dict(id="T4", name="D", status="cancelled"), dict(id="T5", name="E"), dict(id="T6", name="F", status="done")]
    res, bs = run(root, [
        {"type": "done_task", "task_id": "T1"}, {"type": "cancel_task", "task_id": "T2"},
        {"type": "reopen_task", "task_id": "T3"}, {"type": "reopen_task", "task_id": "T4"},
        {"type": "reopen_task", "task_id": "T5"}, {"type": "done_task", "task_id": "T6"},
        {"type": "cancel_task", "task_id": "T99"}, {"type": "done_task", "task_id": None},
    ], seed)
    assert [bs.get_task(f"T{n}").status for n in range(1, 7)] == ["done", "cancelled", "open", "open", "open", "done"]
    assert [a.type for a in res.actions] == ["done_task", "cancel_task", "reopen_task", "reopen_task"]
    # "done" on the already done T6 is a harmless no-op: ignored, not rejected.
    assert len(res.rejected) == 3 and len(bs.task_history()) == 4


def test_one_message_correction_reopens_and_closes_the_right_one(root):
    seed = [dict(id="T1", name="Antar cat Bu Mega", owner="Adi", status="done"),
            dict(id="T2", name="Kirim sample Pak Joko", owner="Adi")]
    res, bs = run(root, [{"type": "reopen_task", "task_id": "T1"}, {"type": "done_task", "task_id": "T2"}], seed,
                  text="bukan, yang itu belum. yg udah sample pak joko", say="maaf Kak, Bu Mega aku buka lagi")
    assert bs.get_task("T1").status == "open" and bs.get_task("T2").status == "done"
    assert res.reply.kind == "ack" and "Bu Mega" in res.reply.text
    h = bs.task_history("T1")[0]
    assert (h["action"], h["before"]["status"], h["after"]["status"], h["source_message_id"]) == ("reopen_task", "done", "open", "m1")


def test_new_ids_continue_after_seeded_ones(root):
    _, bs = run(root, [new_task("Baru")], [dict(id="T7", name="Lama")])
    assert [t.id for t in bs.tasks()] == ["T7", "T8"]


def test_time_without_date_means_today(root):
    _, bs = run(root, [new_task("Telp Pak Anton", deadline_time="15:00")])
    assert bs.tasks()[0].deadline == "2027-01-05"


def test_adding_an_item_that_exists_changes_its_quantity(root):
    seed = [dict(id="T1", name="Beli", items=[{"name": "Selotip Kertas", "qty": 2, "unit": "set"}])]
    _, bs = run(root, [{"type": "update_task", "task_id": "T1",
                        "changes": {"add_items": [{"name": "selotip kertas", "qty": 3, "unit": "set"}]}}], seed)
    assert bs.get_task("T1").items == [{"name": "Selotip Kertas", "qty": 3, "unit": "set"}]


# --- harmless no-ops are ignored, not rejected ----------------------------------
def test_a_no_op_keeps_the_models_own_reply(root, caplog):
    import logging
    seed = [dict(id="T1", name="Antar cat", owner="Adi", deadline="2027-01-06", status="done"),
            dict(id="T2", name="Kirim sample", status="cancelled"),
            dict(id="T3", name="Beli lem", owner="Adi", items=[{"name": "Lem", "qty": 2, "unit": "set"}])]
    no_ops = [{"type": "done_task", "task_id": "T1"}, {"type": "cancel_task", "task_id": "T2"},
              {"type": "update_task", "task_id": "T3", "changes": {}},
              {"type": "update_task", "task_id": "T3", "changes": {"owner": "di"}},  # already Adi's
              {"type": "update_task", "task_id": "T3", "changes": {"add_items": [{"name": "lem", "qty": 2, "unit": "set"}]}}]
    with caplog.at_level(logging.DEBUG, logger="jarvis"):
        res, bs = run(root, no_ops, seed, kind="answer", say="Antar cat udah beres dari tadi kok Bu")
    assert res.status == "handled" and res.actions == [] and res.rejected == []
    assert (res.reply.kind, res.reply.text) == ("answer", "Antar cat udah beres dari tadi kok Bu")
    assert bs.attention() == [] and bs.task_history() == []
    assert caplog.text.count("ignored an action") == 5 and "T1 is already done" in caplog.text


def test_closing_the_other_way_is_still_rejected(root):
    seed = [dict(id="T1", name="A", status="done"), dict(id="T2", name="B", status="cancelled")]
    res, bs = run(root, [{"type": "cancel_task", "task_id": "T1"}, {"type": "done_task", "task_id": "T2"}], seed)
    assert len(res.rejected) == 2 and res.reply.text != "sip" and len(bs.attention()) == 2


def test_reopen_puts_back_the_status_from_before_closing(root):
    j, _ = make(root, [reply([{"type": k, "task_id": t}], "ack", "ok") for k, t in [
        ("done_task", "T1"), ("reopen_task", "T1"), ("cancel_task", "T2"), ("reopen_task", "T2"),
        ("reopen_task", "T3")]])
    bs = j.store.for_business("alpha")
    bs.seed_task(id="T1", name="Mungkin foto ulang", status="maybe")
    bs.seed_task(id="T2", name="Antar cat")
    bs.seed_task(id="T3", name="Tanpa riwayat", status="done")  # seeded closed: nothing known, so "open"
    for n in range(5):
        j.handle(msg("@Jarvis tolong", mid=f"m{n}", minute=n, mentions_jarvis=True))
    assert [bs.get_task(t).status for t in ("T1", "T2", "T3")] == ["maybe", "open", "open"]
    assert bs.task_history("T1")[-1]["after"]["status"] == "maybe"
