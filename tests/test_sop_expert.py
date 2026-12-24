"""The SOP expert answers from the business's documents, only when asked."""

import shutil

from tests.conftest import EXAMPLE, ask, example_msg, make_example, new_task, reply
from jarvis.settings import load_settings

TO_SOP = {"route": "sop_expert", "reason": "a rule"}


def sop_reply(text="retur bisa 14 hari Mbak", gap=None, actions=()):
    return {**reply(actions, kind="ack" if actions else "answer", text=text), "knowledge_gap": gap}


def test_a_question_to_jarvis_reaches_the_sop_expert_with_every_document(root):
    j, client = make_example(root, [TO_SOP, sop_reply()])
    j.store.for_business("example-toko").seed_task(id="T1", name="Antar pipa ke Bu Yuli", owner="Dimas")
    res = j.handle(ask("@Jarvis retur boleh berapa hari?", sender="sim:wulan"))
    router, expert = client.calls
    assert (res.route, res.status, res.reply.kind, res.reply.text) == ("sop_expert", "handled", "answer", "retur bisa 14 hari Mbak")
    # Spoken to, so the router must pick someone; its choices are built from the enabled specialists.
    assert router["schema"]["properties"]["route"]["enum"] == ["assistant", "sop_expert", "researcher"]
    for name in ("- assistant: ", "- sop_expert: ", "- researcher: "):
        assert name in router["system"]
    system = expert["system"] + expert["user"]  # people in the system part, the rest leads the user part
    names = ["01-people.md", "02-products-and-words.md", "03-how-work-runs.md", "04-rules.md", "05-facts-that-change.md"]
    places = [system.index(f'<document name="{n}">') for n in names]
    assert places == sorted(places)  # all five, in name order
    assert "within 14 days of purchase" in system and "Calls Santi \"Bu\"" in system and "- Wulan: shop admin" in system
    assert expert["role"] == "sop_expert" and "knowledge_gap" in expert["schema"]["required"]
    # The user part is the Assistant's: time, calendar, tasks, chat.
    assert all(part in expert["user"] for part in ("<calendar>", "<open_tasks>", "Antar pipa ke Bu Yuli", "<chat>"))
    assert j.store.for_business("example-toko").attention() == []


def test_what_the_documents_did_not_cover_goes_to_the_owners_page(root):
    j, _ = make_example(root, [TO_SOP, sop_reply("garansi bor belum ada di catatanku Mas 🙏 tanya Bu Santi ya",
                                                 gap="Warranty on power tools is not in the documents")])
    res = j.handle(ask("@Jarvis garansi bor berapa lama?", sender="sim:dimas"))
    bs = j.store.for_business("example-toko")
    notes = bs.attention()
    assert [(n["kind"], n["detail"], n["message_id"]) for n in notes] == [
        ("knowledge_gap", "Warranty on power tools is not in the documents", "m1")]
    assert "tanya Bu Santi" in res.reply.text and bs.outbox()[0]["text"] == res.reply.text


def test_the_sop_expert_can_save_a_task_in_the_same_turn(root):
    task = new_task("Ambil retur pipa dari Pak Bowo", owner="Dimas", deadline="2027-01-06")
    j, _ = make_example(root, [TO_SOP, sop_reply("boleh Bu, masih 14 hari. Aku catat Mas Dimas ambil besok", actions=[task])])
    res = j.handle(ask("@Jarvis pak bowo mau retur, boleh kan? kalau boleh catat dimas ambil besok"))
    assert [(a.type, a.task.owner, a.task.deadline) for a in res.actions] == [("new_task", "Dimas", "2027-01-06")]
    assert res.reply.kind == "ack" and res.rejected == []


def test_a_missing_or_wrong_typed_gap_is_simply_no_gap(root):
    j, _ = make_example(root, [TO_SOP, reply(kind="answer", text="ok"), TO_SOP, sop_reply(gap=7), TO_SOP, sop_reply(gap="  ")])
    for n in range(3):
        assert j.handle(ask("@Jarvis aturan retur?", mid=f"m{n}", minute=n)).status == "handled"
    assert j.store.for_business("example-toko").attention() == []


def test_documents_over_the_cap_are_left_out_whole_and_noted_once(root, tmp_path):
    shutil.copytree(EXAMPLE, tmp_path / "biz")
    folder = tmp_path / "biz" / "example-toko" / "knowledge"
    sizes = {p.name: len(p.read_text(encoding="utf-8").strip()) for p in folder.glob("*.md")}
    settings = load_settings(root)
    settings.caps["max_knowledge_chars"] = sizes["01-people.md"] + sizes["02-products-and-words.md"] + 10
    from tests.conftest import make
    j, client = make(root, [TO_SOP, sop_reply()], businesses_dir=tmp_path / "biz", settings=settings)
    j.handle(ask("@Jarvis aturan retur?"))
    system = client.calls[1]["system"] + client.calls[1]["user"]
    assert '<document name="02-products-and-words.md">' in system
    # The third does not fit, so it and everything after it stay out (in order until the cap, never half a document).
    assert system.count("<document name=") == 2
    assert "(not shown: 03-how-work-runs.md, 04-rules.md, 05-facts-that-change.md)" in system  # named, so the model knows
    notes = j.store.for_business("example-toko").attention()
    assert [n["kind"] for n in notes] == ["knowledge_too_large"]
    assert all(name in notes[0]["detail"] for name in ("03-how-work-runs.md", "04-rules.md", "05-facts-that-change.md"))
    assert len((folder / "04-rules.md").read_text(encoding="utf-8").strip()) == sizes["04-rules.md"]  # nothing stored is cut


def test_how_to_chatter_nobody_addressed_to_jarvis_never_reaches_the_expert(root):
    """The SOP expert and the Researcher only speak when Jarvis is asked: for
    an unmentioned message the router is not even offered them."""
    j, client = make_example(root, [{"route": "sop_expert", "reason": "tries anyway"}, reply()])
    res = j.handle(example_msg("retur yg udah dibuka boleh ga sih?", sender="sim:wulan"))
    assert client.calls[0]["schema"]["properties"]["route"]["enum"] == ["quiet", "assistant"]
    assert "sop_expert" not in client.calls[0]["system"] and "- researcher:" not in client.calls[0]["system"]
    assert res.route == "assistant" and [c["role"] for c in client.calls] == ["router", "assistant"]  # the safe hands
    assert res.reply.kind == "none" and j.store.for_business("example-toko").outbox() == []


def test_a_router_that_says_quiet_to_someone_waiting_is_overruled(root):
    j, client = make_example(root, [{"route": "quiet", "reason": "?"}, reply(kind="answer", text="hai Bu")])
    res = j.handle(ask("@Jarvis hai"))
    assert res.route == "assistant" and res.reply.text == "hai Bu"


def test_the_answer_is_kept_when_the_save_next_to_it_is_rejected(root):
    from jarvis import reply_policy
    task = new_task("Ambil retur pipa", owner="Bukan Anggota")
    j, _ = make_example(root, [TO_SOP, sop_reply("boleh Bu, masih dalam 14 hari. Aku catat ya", actions=[task])])
    res = j.handle(ask("@Jarvis retur masih boleh? sekalian catat ya"))
    assert res.rejected and res.actions == []
    assert res.reply.text == "boleh Bu, masih dalam 14 hari. Aku catat ya\n" + reply_policy.SAVE_FAILED
    bs = j.store.for_business("example-toko")
    assert bs.outbox()[0]["text"] == res.reply.text and [n["kind"] for n in bs.attention()] == ["rejected_action"]
