"""Businesses are kept apart by code, not by the model."""

from jarvis.knowledge import Knowledge
from jarvis.context import Registry
from tests.conftest import make, msg, new_task, reply


def test_store_handles_cannot_see_each_other(root):
    j, _ = make(root, [])
    a, b = j.store.for_business("alpha"), j.store.for_business("beta")
    b.seed_task(id="T1", name="Beta secret job", owner="Bima")
    j.store_only(msg("pesan beta", sender="sim:bima", group="sim:beta-group", mid="b1"))
    assert a.tasks() == [] and a.get_task("T1") is None
    assert a.message("sim:beta-group", "b1") is None
    assert a.recent_messages("sim:beta-group", until=msg().sent_at, hours=12, limit=30) == []
    assert not any(hasattr(a, name) for name in ("business", "key", "conn"))  # nothing public to re-aim it


def test_task_ids_are_per_business(root):
    j, _ = make(root, [reply([new_task("Job A")]), reply([new_task("Job B")])])
    j.handle(msg("@Jarvis catat job a", mentions_jarvis=True, mid="a1"))
    j.handle(msg("@Jarvis catat job b", sender="sim:bima", group="sim:beta-group", mid="b1", mentions_jarvis=True))
    assert [t.id for t in j.store.for_business("alpha").tasks()] == ["T1"]
    assert [t.name for t in j.store.for_business("beta").tasks()] == ["Job B"]


def test_reply_naming_other_business_task_is_rejected(root):
    j, _ = make(root, [reply([{"type": "done_task", "task_id": "T9"}], "ack", "beres")])
    j.store.for_business("beta").seed_task(id="T9", name="Beta job", owner="Bima")
    res = j.handle(msg("@Jarvis T9 beres", mentions_jarvis=True))
    assert res.actions == [] and res.rejected and "T9" in res.rejected[0]["reason"]
    assert j.store.for_business("beta").get_task("T9").status == "open"
    assert j.store.for_business("alpha").attention()[0]["kind"] == "rejected_action"
    assert j.store.for_business("beta").attention() == []


def test_owner_from_other_business_is_rejected(root):
    j, _ = make(root, [reply([new_task("Job", owner="Bima")])])
    res = j.handle(msg("@Jarvis catat", mentions_jarvis=True))
    assert res.actions == [] and "owner" in res.rejected[0]["reason"]


def test_prompt_never_contains_other_business(root):
    j, client = make(root, [reply()])
    j.store.for_business("beta").seed_task(id="T1", name="Beta secret job", owner="Bima")
    j.store_only(msg("rahasia beta", sender="sim:bima", group="sim:beta-group", mid="b1"))
    # ("minggu ini" keeps the question off the free route, so a prompt is built)
    j.handle(msg("@Jarvis apa yang belum beres minggu ini?", mentions_jarvis=True))
    sent = client.calls[0]["system"] + client.calls[0]["user"]
    assert "ALPHA-SECRET-RULE" in sent and "Ana" in sent
    for leak in ("BETA-SECRET-RULE", "Beta secret job", "rahasia beta", "Bima", "Bela", "Voice of Beta"):
        assert leak not in sent


def test_knowledge_is_bound_to_one_folder(root):
    reg = Registry.load(root)
    k = Knowledge(reg.get("alpha"))
    text = " ".join(body for _, body in k.documents())
    assert "ALPHA-SECRET-RULE" in text and "BETA" not in text
    assert k.read("../../beta/knowledge/rules.md") is None


def test_message_in_group_a_changes_nothing_in_b(root):
    j, _ = make(root, [reply([{"type": "cancel_task", "task_id": "T1"}], "ack", "ok")])
    j.store.for_business("alpha").seed_task(id="T1", name="Alpha job")
    j.store.for_business("beta").seed_task(id="T1", name="Beta job")
    j.handle(msg("@Jarvis batal T1", mentions_jarvis=True))
    assert j.store.for_business("alpha").get_task("T1").status == "cancelled"
    assert j.store.for_business("beta").get_task("T1").status == "open"
    assert j.store.for_business("beta").outbox() == [] and j.store.for_business("beta").task_history() == []


def test_a_link_cannot_pull_in_another_business_file(root):
    alpha, beta = root / "businesses" / "alpha", root / "businesses" / "beta"
    (alpha / "knowledge" / "zz-borrowed.md").symlink_to(beta / "knowledge" / "rules.md")
    (alpha / "knowledge" / "own-link.md").symlink_to(alpha / "knowledge" / "rules.md")  # inside the folder: fine
    k = Knowledge(Registry.load(root).get("alpha"))
    assert [name for name, _ in k.documents()] == ["own-link.md", "people.md", "rules.md"]
    assert "BETA-SECRET-RULE" not in " ".join(text for _, text in k.documents())

    (alpha / "persona.md").unlink()
    (alpha / "persona.md").symlink_to(beta / "persona.md")
    assert k.persona() == ""
    j, client = make(root, [reply()])
    j.handle(msg("@Jarvis hai", mentions_jarvis=True))
    assert "BETA" not in client.calls[0]["system"] and "Voice of Beta" not in client.calls[0]["system"]


def test_a_linked_knowledge_folder_of_another_business_is_not_read(root, tmp_path):
    import shutil
    alpha, beta = root / "businesses" / "alpha", root / "businesses" / "beta"
    shutil.rmtree(alpha / "knowledge")
    (alpha / "knowledge").symlink_to(beta / "knowledge", target_is_directory=True)
    assert Knowledge(Registry.load(root).get("alpha")).documents() == []
