"""Photos in the WhatsApp connection: a receipt posted as a picture is read
once by a small vision model and then decided like a typed line; anything
that goes wrong leaves the photo as it always was (history only) with one
note for the owner. Everything runs against a fake WAHA and a scripted
model; the "pictures" are a few invented bytes."""

import json
import logging

import pytest

from jarvis.models import ScriptedClient
from jarvis.photo_reader import FakePhotoReader
from jarvis.types import ModelError, ModelReply
from jarvis.whatsapp.connection import Connection
from jarvis.whatsapp.state import State
from jarvis.whatsapp.waha import MediaRefused, WahaDown, WahaRefused, WahaUnknown
from tests.conftest import new_expense, new_task, reply
from tests.whatsapp.conftest import BETA_GROUP, Lab
from tests.whatsapp.pretend_waha import GROUP

JPEG = b"\xff\xd8\xff\xe0" + b"pretend picture " * 8
SECRET = "VERY-SECRET-TOKEN"
URL = "http://localhost:3000/api/files/Jarvis/{mid}.jpeg?token=" + SECRET
RECEIPT = {"kind": "receipt", "text": "bukti transfer BCA, Rp250.000, 15 Jan 2027 08.10, ke Toko Kabel Jaya,"
                                      " keterangan: kabel 50m, ref 884120077, transfer BCA"}
OTHER = {"kind": "other", "text": "foto pemasangan kamera di dinding"}
ROUTE = {"route": "assistant", "reason": "expense"}
EXPENSE = reply([new_expense(250000, "kabel 50m", paid_to="Toko Kabel Jaya", ref="884120077", method="transfer")])


def photo_lab(root, replies=(), features=("photos", "expenses"), business="alpha", **kw):
    """The usual lab, with the features switched on for one business."""
    path = root / "businesses" / business / "business.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["features"] = list(features)
    path.write_text(json.dumps(data), encoding="utf-8")
    return Lab(root, list(replies), **kw)


def post(l, mid="P1", text="", mime="image/jpeg", data=JPEG, url=True, **more):
    """Someone posts a photo. `url=False`: WAHA gives no address for the picture."""
    media = {"mimetype": mime}
    if url:
        media["url"] = URL.format(mid=mid)
        l.waha.media[media["url"]] = data
    return l.hear(mid, text, hasMedia=True, media=media, **more)


def roles(l):
    return [c["role"] for c in l.model.calls]


def notes(l):
    return [(r["kind"], r["message_id"], r["detail"]) for r in l.alpha.attention()]


def reads(l):
    return [c for c in l.alpha.model_calls() if c["role"] == "photo_reader"]


def nothing_private_in(l, caplog):
    """The address of a picture (and so its token) and the picture itself are nowhere to be found."""
    import sqlite3
    conn = sqlite3.connect(l.db)
    dump = "\n".join(conn.iterdump())
    conn.close()
    for hay in (dump, caplog.text):
        assert SECRET not in hay and "api/files" not in hay and "pretend picture" not in hay
    assert all(SECRET not in d and "api/files" not in d for _, _, d in notes(l))
    return True


# --- a receipt is read and decided -----------------------------------------------
def test_a_receipt_photo_alone_is_read_and_handed_to_the_brain_with_what_it_shows(root, caplog):
    caplog.set_level(logging.DEBUG)
    l = photo_lab(root, [RECEIPT, ROUTE, EXPENSE])
    assert post(l, "P1", forwarded=True, _data={"isForwarded": True}) == "accepted"
    l.run(5)
    assert l.model.calls == [] and l.waha.downloads == [], "the group has not paused yet: nothing is fetched or read"
    l.run(40)
    assert roles(l) == ["photo_reader", "router", "assistant"]
    assert l.waha.downloads == [URL.format(mid="P1")]
    assert l.model.calls[0]["images"] == [("image/jpeg", JPEG)]
    stored = l.alpha.message(GROUP, "P1")
    assert (stored["kind"], stored["text"], stored["image_shows"], stored["decided"]) == ("photo", "", RECEIPT["text"], 1)
    assert RECEIPT["text"] in l.model.calls[1]["user"] and RECEIPT["text"] in l.model.calls[2]["user"]
    (expense,) = l.alpha.expenses()
    assert (expense.amount, expense.ref, expense.source_message_ids) == (250000, "884120077", ["P1"])
    assert l.waha.sends() == [("reaction", GROUP, "🧾", f"false_{GROUP}_P1_sim:ana")]
    assert notes(l) == [] and l.state.waiting_inbox() == 0
    (logged,) = reads(l)
    assert (logged["message_id"], logged["ok"], logged["model"]) == ("P1", 1, "scripted")
    assert nothing_private_in(l, caplog)


def test_a_photo_that_is_no_receipt_stays_history_with_its_few_words(root):
    l = photo_lab(root, [OTHER])
    post(l, "P1")
    l.run(40)
    assert roles(l) == ["photo_reader"], "read, but the brain is not woken for it"
    stored = l.alpha.message(GROUP, "P1")
    assert (stored["image_shows"], stored["decided"]) == (OTHER["text"], 0)
    assert l.waha.sends() == [] and notes(l) == []
    # Later the model sees it as context.
    l.model._replies += [{"route": "quiet", "reason": "chatter"}]
    l.hear("A2", "kamera lantai 2 sudah terpasang ya")
    l.run(40)
    assert roles(l) == ["photo_reader", "router"] and OTHER["text"] in l.model.calls[1]["user"]


def test_a_caption_and_a_photo_in_one_burst_are_decided_once_with_both_visible(root):
    l = photo_lab(root, [RECEIPT, ROUTE, EXPENSE])
    l.hear("A1", "beli kabel buat proyek ruko")
    l.run(3)
    post(l, "P1")
    l.run(40)
    assert roles(l) == ["photo_reader", "router", "assistant"], "one decision for the burst"
    user = l.model.calls[2]["user"]
    assert "beli kabel buat proyek ruko" in user and RECEIPT["text"] in user
    chat = user.split("<chat>")[1].split("</chat>")[0]
    trigger = [line for line in chat.splitlines() if '"trigger": true' in line]
    assert len(trigger) == 1 and '"P1"' in trigger[0], "the receipt, the last bubble, is the trigger"
    assert len(l.alpha.expenses()) == 1
    assert [l.alpha.message(GROUP, mid)["decided"] for mid in ("A1", "P1")] == [1, 1]


def test_a_photo_followed_by_words_is_read_first_and_the_words_are_the_trigger(root):
    l = photo_lab(root, [OTHER, {"route": "assistant", "reason": "task"}, reply([new_task("Pasang kamera lantai 2")])])
    post(l, "P1")
    l.run(3)
    l.hear("A2", "ini yg lantai 2, besok lanjut pasang ya")
    l.run(40)
    assert roles(l) == ["photo_reader", "router", "assistant"]
    assert OTHER["text"] in l.model.calls[2]["user"]
    assert l.alpha.message(GROUP, "P1")["image_shows"] == OTHER["text"]


def test_a_photo_with_its_own_caption_is_read_too_and_decided_as_before(root):
    l = photo_lab(root, [RECEIPT, ROUTE, EXPENSE])
    post(l, "P1", text="bukti tf kabel")
    l.run(40)
    assert roles(l) == ["photo_reader", "router", "assistant"]
    stored = l.alpha.message(GROUP, "P1")
    assert (stored["text"], stored["image_shows"]) == ("bukti tf kabel", RECEIPT["text"])


def test_being_spoken_to_is_decided_as_before_a_receipt_alone_is_not_a_mention(root):
    l = photo_lab(root, [RECEIPT, {"route": "quiet", "reason": "nothing to do"}])
    post(l, "P1")
    l.run(40)
    assert roles(l) == ["photo_reader", "router"] and l.alpha.message(GROUP, "P1")["mentions_jarvis"] == 0
    assert l.waha.sends() == [], "the router may stay quiet: nobody spoke to Jarvis"


def test_photos_are_read_in_listen_only_mode_too(root):
    l = photo_lab(root, [RECEIPT, ROUTE, EXPENSE], dry_run=True)
    post(l, "P1")
    l.run(40)
    assert roles(l) == ["photo_reader", "router", "assistant"] and len(l.alpha.expenses()) == 1
    assert l.waha.sends() == [] and l.outbox() == [("reaction", "dry_run")]


def test_two_receipts_in_one_burst_are_both_read_and_decided_together(root):
    second = {"kind": "receipt", "text": "struk toko, Rp45.000, 15 Jan 2027, di Toko Sinar, lakban 3 rol, tunai"}
    l = photo_lab(root, [RECEIPT, second, ROUTE, EXPENSE])
    post(l, "P1")
    post(l, "P2")
    l.run(40)
    assert roles(l) == ["photo_reader", "photo_reader", "router", "assistant"]
    assert RECEIPT["text"] in l.model.calls[3]["user"] and second["text"] in l.model.calls[3]["user"]
    assert l.alpha.message(GROUP, "P2")["image_shows"] == second["text"]


# --- without the feature nothing changes ----------------------------------------------
def test_a_business_without_the_feature_makes_no_media_request_and_no_model_call(lab, caplog):
    caplog.set_level(logging.DEBUG)
    l = lab([])
    assert post(l, "P1") == "accepted"
    post(l, "P2", url=False)
    l.run(40)
    assert l.waha.downloads == [] and l.model.calls == [] and l.waha.calls == []
    stored = l.alpha.message(GROUP, "P1")
    assert (stored["kind"], stored["image_shows"], stored["decided"]) == ("photo", None, 0)
    assert l.attention() == [] and l.alpha.model_calls() == [] and l.state.waiting_inbox() == 0


def test_without_the_feature_a_caption_still_triggers_as_before_and_the_photo_is_not_read(lab):
    l = lab([{"route": "quiet", "reason": "chatter"}])
    post(l, "P1", text="ini notanya ya")
    l.run(40)
    assert roles(l) == ["router"] and l.waha.downloads == []
    assert "image_shows" not in l.model.calls[0]["user"]


def test_the_expenses_feature_alone_does_not_read_photos(root):
    l = photo_lab(root, [], features=("expenses",))
    post(l, "P1")
    l.run(40)
    assert l.waha.downloads == [] and l.model.calls == [] and l.attention() == []


def test_the_feature_of_one_business_does_not_reach_the_other(root):
    l = photo_lab(root, [], business="beta", groups=(GROUP, BETA_GROUP))
    post(l, "P1")  # in alpha's group; only beta reads photos
    l.run(40)
    assert l.waha.downloads == [] and l.model.calls == []


def test_someone_off_the_roster_never_gets_a_photo_read(root):
    l = photo_lab(root, [])
    post(l, "P1", sender="sim:stranger")
    l.run(40)
    assert l.waha.downloads == [] and l.model.calls == [] and l.attention() == ["unknown_sender"]


def test_jarvis_own_pictures_and_files_that_are_no_pictures_are_left_alone(root):
    l = photo_lab(root, [])
    post(l, "J1", sender="sim:jarvis")
    post(l, "V1", mime="video/mp4")
    post(l, "D1", mime="application/pdf")
    l.run(40)
    assert l.waha.downloads == [] and l.model.calls == [] and l.attention() == []


# --- every failure leaves history and one note ------------------------------------------
def unread(l, mid="P1"):
    """The photo is exactly what it was before photos were read: stored, not described, not decided."""
    stored = l.alpha.message(GROUP, mid)
    return (stored["kind"], stored["image_shows"], stored["decided"]) == ("photo", None, 0) \
        and l.state.waiting_inbox() == 0 and l.waha.sends() == []


def test_no_address_from_waha_leaves_history_and_one_note_a_day(root, caplog):
    l = photo_lab(root, [])
    post(l, "P1", url=False)
    post(l, "P2", url=False)
    l.run(40)
    assert unread(l, "P1") and unread(l, "P2") and l.model.calls == [] and l.waha.downloads == []
    (note,) = notes(l)
    assert note[0] == "photo_unread" and "WAHA" in note[2] and "15-01-2027" in note[2]
    l.clock.now += 24 * 3600
    post(l, "P3", url=False)
    l.run(40)
    assert len(notes(l)) == 2, "the next day says it again, once"


@pytest.mark.parametrize("error, words", [
    (WahaRefused("WAHA answered 404 to GET media file"), "tidak bisa diambil"),
    (WahaDown("WAHA could not be reached for GET media file"), "tidak bisa diambil"),
    (WahaUnknown("no clear answer from WAHA to GET media file (TimeoutError)"), "tidak bisa diambil"),
    (MediaRefused("the address of the picture is not a file of this WAHA server"), "tidak diambil"),
    (RuntimeError("a bug, with http://localhost:3000/api/files/x?token=VERY-SECRET-TOKEN in it"), "gangguan"),
])
def test_a_download_that_fails_leaves_history_and_one_note(root, caplog, error, words):
    caplog.set_level(logging.DEBUG)
    l = photo_lab(root, [])
    post(l, "P1")
    l.waha.media[URL.format(mid="P1")] = error
    l.run(120)
    assert unread(l) and l.model.calls == [] and len(l.waha.downloads) == 1, "tried once, never again"
    (note,) = notes(l)
    assert note[:2] == ("photo_unread", "P1") and words in note[2]
    assert reads(l) == [] and nothing_private_in(l, caplog)


def test_a_picture_over_the_size_cap_is_not_read(root):
    (root / "settings.json").write_text(json.dumps({**json.loads((root / "settings.json").read_text()),
                                                    "caps": {"max_photo_bytes": 50}}))
    l = photo_lab(root, [])
    post(l, "P1")
    l.run(40)
    assert unread(l) and l.model.calls == []
    assert [n[0] for n in notes(l)] == ["photo_unread"] and "terlalu besar" in notes(l)[0][2]


def test_a_file_that_is_not_a_picture_the_model_reads_is_not_sent(root):
    l = photo_lab(root, [])
    post(l, "P1", mime="image/heic", data=b"\x00\x00\x00\x18ftypheic pretend")
    l.run(40)
    assert unread(l) and l.model.calls == [] and reads(l) == []
    assert [n[0] for n in notes(l)] == ["photo_unread"] and "JPEG" in notes(l)[0][2]


@pytest.mark.parametrize("answer", [
    ModelError("rate limit reached: the API asked Jarvis to slow down"),
    ModelError("the model did not answer within 240 seconds"),
    {"kind": "receipt", "text": ""},
    {"nonsense": True},
])
def test_a_model_failure_leaves_history_one_note_and_a_failed_row_in_the_call_log(root, caplog, answer):
    caplog.set_level(logging.DEBUG)
    l = photo_lab(root, [answer])
    post(l, "P1")
    l.run(120)
    assert unread(l) and roles(l) == ["photo_reader"], "one try; no router, no second read"
    (note,) = notes(l)
    assert note[:2] == ("photo_unread", "P1") and "gagal membaca" in note[2]
    (logged,) = reads(l)
    assert (logged["ok"], logged["message_id"]) == (0, "P1")
    assert nothing_private_in(l, caplog)


def test_the_message_after_a_failed_photo_is_decided_as_always(root):
    l = photo_lab(root, [ModelError("boom"), {"route": "assistant", "reason": "task"}, reply([new_task("Kirim barang")])])
    post(l, "P1")
    l.run(3)
    l.hear("A2", "nanti aku kirim barangnya")
    l.run(40)
    assert roles(l) == ["photo_reader", "router", "assistant"] and [t.name for t in l.alpha.tasks()] == ["Kirim barang"]
    assert l.alpha.message(GROUP, "P1")["image_shows"] is None and l.attention() == ["photo_unread"]


# --- once only, also across a restart -----------------------------------------------------
def restart(l, replies=()):
    """The program stops and starts again on the same data file."""
    l.model = ScriptedClient(list(replies))
    l.jarvis.model = l.model
    l.conn = Connection(l.jarvis, l.cfg, l.waha, l.db, now=l.clock, sleep=l.clock.sleep)
    l.state = l.conn.state
    return l


def test_a_restart_does_not_read_a_photo_again(root):
    l = photo_lab(root, [RECEIPT, ModelError("the brain is down")])
    post(l, "P1")
    l.run(40)
    assert roles(l) == ["photo_reader", "router"] and l.alpha.message(GROUP, "P1")["decided"] == 0
    # The same message is delivered again after a restart (WAHA sometimes does), and one more arrives.
    restart(l, [ROUTE, EXPENSE])
    assert post(l, "P1") == "duplicate"
    l.hear("A2", "itu buat proyek ruko ya")
    l.run(40)
    assert roles(l) == ["router", "assistant"] and len(l.waha.downloads) == 1, "decided now, with the first reading"
    assert RECEIPT["text"] in l.model.calls[1]["user"]


def test_a_burst_that_is_tried_again_keeps_its_reading(root, monkeypatch):
    l = photo_lab(root, [RECEIPT, ROUTE, EXPENSE])
    post(l, "P1")
    real, failures = l.jarvis.handle, [1, 1]

    def flaky(msg):
        if failures:
            failures.pop()
            raise RuntimeError("the brain could not store it")
        return real(msg)

    monkeypatch.setattr(l.jarvis, "handle", flaky)
    l.run(40)
    assert roles(l) == ["photo_reader", "router", "assistant"] and len(l.waha.downloads) == 1
    assert l.alpha.message(GROUP, "P1")["image_shows"] == RECEIPT["text"]


def test_a_stop_in_the_middle_of_a_read_is_not_tried_again_and_says_so_once(root):
    l = photo_lab(root, [])
    post(l, "P1")

    def crash(url, max_bytes):
        l.waha.downloads.append(url)
        raise KeyboardInterrupt  # the program is stopped while the picture is being fetched

    l.waha.download_media = crash
    with pytest.raises(KeyboardInterrupt):
        l.run(40)
    assert l.state.photo(GROUP, "P1")["state"] == "trying" and l.state.waiting_inbox() == 1
    del l.waha.download_media
    restart(l, [])
    l.run(40)
    l.run(40)
    assert len(l.waha.downloads) == 1 and l.model.calls == [] and unread(l)
    (note,) = notes(l)
    assert note[:2] == ("photo_unread", "P1") and "berhenti" in note[2]


def test_the_address_is_dropped_once_the_photo_was_tried(root):
    l = photo_lab(root, [RECEIPT, {"route": "quiet", "reason": "x"}])
    post(l, "P1")
    assert l.state.photo(GROUP, "P1")["url"] == URL.format(mid="P1")
    l.run(40)
    photo = l.state.photo(GROUP, "P1")
    assert (photo["state"], photo["shows"], photo["url"]) == ("receipt", RECEIPT["text"], None)


def test_a_photo_kept_before_this_version_is_left_as_it_was(root):
    l = photo_lab(root, [])
    post(l, "P1")
    State(l.db)._conn.execute("DELETE FROM wa_photos")  # as if stored by the version before
    l.run(40)
    assert unread(l) and l.waha.downloads == [] and l.model.calls == [] and l.attention() == []


def test_the_stored_message_keeps_the_shape_the_older_version_reads(root):
    import sqlite3
    l = photo_lab(root, [])
    post(l, "P1")
    conn = sqlite3.connect(l.db)
    stored = json.loads(conn.execute("SELECT message FROM wa_inbox").fetchone()[0])
    conn.close()
    assert set(stored) == {"group_id", "full_id", "short_id", "sender_id", "sender_name", "sent_at", "text", "kind",
                           "reply_to", "from_me", "forwarded", "mentioned"}


# --- the daily cap ------------------------------------------------------------------------
def with_caps(root, **caps):
    settings = json.loads((root / "settings.json").read_text())
    settings["caps"] = {**settings["caps"], **caps}
    (root / "settings.json").write_text(json.dumps(settings))


def test_over_the_daily_cap_photos_are_not_read_with_one_note_a_day(root):
    with_caps(root, max_photo_reads_per_day=2)
    l = photo_lab(root, [OTHER, ModelError("boom"), OTHER])
    for mid in ("P1", "P2", "P3", "P4"):
        post(l, mid)
        l.run(40)
    assert roles(l) == ["photo_reader", "photo_reader"], "a failed read counts too: it was a try"
    assert len(l.waha.downloads) == 2 and unread(l, "P3") and unread(l, "P4")
    capped = [n for n in notes(l) if "Batas baca foto" in n[2]]
    assert len(capped) == 1 and capped[0][0] == "photo_unread" and "2 foto" in capped[0][2]
    l.clock.now += 24 * 3600  # the next day in the business's time zone
    post(l, "P5")
    l.run(40)
    assert roles(l) == ["photo_reader"] * 3 and l.alpha.message(GROUP, "P5")["image_shows"] == OTHER["text"]


def test_a_cap_of_zero_switches_reading_off(root):
    with_caps(root, max_photo_reads_per_day=0)
    l = photo_lab(root, [])
    post(l, "P1")
    l.run(40)
    post(l, "P2", url=False)
    l.run(40)
    assert unread(l) and unread(l, "P2") and l.waha.downloads == [] and l.model.calls == []
    assert l.attention() == [], "switched off on purpose: nothing to report"


def test_the_cap_is_counted_per_business(root):
    with_caps(root, max_photo_reads_per_day=1)
    l = photo_lab(root, [OTHER])
    l.jarvis.store.for_business("beta").log_model_call(
        message_id="b1", role="photo_reader", model="m", input_tokens=1, output_tokens=1, cached_tokens=0,
        at="2027-01-15T08:00:00+00:00", called_at="2027-01-15T08:00:00+00:00")
    post(l, "P1")
    l.run(40)
    assert roles(l) == ["photo_reader"], "the other business's read does not count here"


# --- the spending limits --------------------------------------------------------------------
def budgeted(root, replies, env):
    from jarvis.whatsapp.__main__ import put_under_budget
    l = photo_lab(root, replies)
    budget = put_under_budget(l.jarvis, str(l.db), env)
    return l, budget


def test_a_photo_read_is_counted_against_the_business_and_written_to_the_call_log(root):
    paid = ModelReply(data=dict(RECEIPT), model="test-small-model", input_tokens=1500, output_tokens=80, seconds=1.5)
    l, budget = budgeted(root, [paid, {"route": "quiet", "reason": "x"}], {"JARVIS_SPEND_LIMITS_USD": "alpha=5"})
    post(l, "P1")
    l.run(40)
    assert roles(l) == ["photo_reader", "router"]
    after_read = budget.spent("alpha")
    assert after_read > 0 and budget.spent("beta") == 0 and budget.spent() == pytest.approx(after_read)
    (logged,) = reads(l)
    assert (logged["role"], logged["model"], logged["input_tokens"], logged["output_tokens"], logged["ok"],
            logged["seconds"]) == ("photo_reader", "test-small-model", 1500, 80, 1, 1.5)
    # `at` is the time of the message; `called_at` the moment of the read, after the group paused.
    assert logged["at"] == "2027-01-15T08:00:00+00:00" < logged["called_at"] < "2027-01-15T08:01:00+00:00"
    # The cost report and the recount of the spending counter both see the row.
    from jarvis import costs
    from jarvis.whatsapp.budget import logged_spend
    assert "photo_reader" in costs.report(costs.summarize(l.jarvis.store, l.jarvis.settings), "x")
    assert logged_spend(l.jarvis.store.all_model_calls(), l.jarvis.settings)[1]["alpha"] > 0


def test_at_the_business_limit_the_photo_is_not_read_and_not_fetched_again(root, caplog):
    l, budget = budgeted(root, [], {"JARVIS_SPEND_LIMITS_USD": "alpha=1"})
    budget.add(1.0, "earlier calls", "alpha")
    post(l, "P1")
    l.run(120)
    assert l.model.calls == [], "refused before the model was asked"
    assert unread(l) and l.waha.downloads == [], "asked before the picture is fetched"
    (note,) = notes(l)
    assert note[:2] == ("photo_unread", "P1") and "Batas biaya" in note[2]
    assert budget.spent("alpha") == 1.0, "a refused read costs nothing"
    assert reads(l) == [] and l.state.photo(GROUP, "P1")["state"] == "unread", "no call was made: none is logged"
    assert "SPENDING LIMIT REACHED for business alpha" in caplog.text


def test_at_the_overall_cap_no_photo_is_read_either(root):
    l, budget = budgeted(root, [], {"JARVIS_SPEND_LIMIT_USD": "2"})
    budget.add(2.0, "earlier calls")
    post(l, "P1")
    l.run(40)
    assert l.model.calls == [] and unread(l) and "Batas biaya" in notes(l)[0][2]


def test_a_read_that_timed_out_is_charged_a_guess_that_counts_the_picture(root):
    from jarvis.whatsapp.budget import GUESSED_IMAGE_TOKENS, GUESSED_OUTPUT_TOKENS, charge
    late = ModelError("the model did not answer within 240 seconds")
    late.maybe_billed, late.timed_out_attempts = True, 1
    l, budget = budgeted(root, [late], {})
    post(l, "P1")
    l.run(40)
    call = l.model.calls[0]
    size = (len(call["system"]) + len(call["user"])) // 2 + GUESSED_IMAGE_TOKENS
    assert budget.spent("alpha") == pytest.approx(charge(l.jarvis.settings, model="", role="photo_reader",
                                                         input_tokens=size, cache_write_tokens=size,
                                                         output_tokens=GUESSED_OUTPUT_TOKENS))


# --- a fake reader, for the simulator and for tests ------------------------------------------
def test_the_connection_takes_a_fake_reader_that_calls_no_model(root):
    l = photo_lab(root, [ROUTE, EXPENSE])
    fake = FakePhotoReader([RECEIPT])
    l.conn = Connection(l.jarvis, l.cfg, l.waha, l.db, now=l.clock, sleep=l.clock.sleep, photo_reader=fake)
    post(l, "P1")
    l.run(40)
    assert roles(l) == ["router", "assistant"] and fake.seen == [(len(JPEG), "image/jpeg")]
    assert l.alpha.message(GROUP, "P1")["image_shows"] == RECEIPT["text"] and reads(l) == []


def test_the_start_says_which_businesses_have_their_photos_read(root, caplog):
    caplog.set_level(logging.INFO)
    photo_lab(root, [])
    assert "Photos are read for: alpha" in caplog.text


# --- review fixes -----------------------------------------------------------------------------
def photo_rows(l):
    import sqlite3
    conn = sqlite3.connect(l.db)
    try:
        return conn.execute("SELECT short_id, url, mime, state FROM wa_photos ORDER BY short_id").fetchall()
    finally:
        conn.close()


def test_an_install_without_the_feature_writes_nothing_about_photos(lab):
    l = lab([{"route": "quiet", "reason": "chatter"}], groups=(GROUP, BETA_GROUP))
    post(l, "P1")
    post(l, "P2", text="ini notanya")
    post(l, "P3", url=False)
    post(l, "P4", group=BETA_GROUP, sender="sim:bima")
    assert photo_rows(l) == [], "no address is kept for a business that never reads photos"
    l.run(40)
    assert photo_rows(l) == [] and l.waha.downloads == [] and l.attention() == []


def test_only_the_groups_of_a_business_with_the_feature_keep_an_address(root):
    l = photo_lab(root, [OTHER], groups=(GROUP, BETA_GROUP))
    post(l, "P1")
    post(l, "P2", group=BETA_GROUP, sender="sim:bima")
    assert [row[0] for row in photo_rows(l)] == ["P1"]


def test_an_address_that_will_never_be_used_is_forgotten_at_once(root):
    l = photo_lab(root, [])
    post(l, "N1", sender="sim:stranger")                       # not on the roster
    post(l, "V1", mime="video/mp4")                            # not a picture
    post(l, "J1", sender="sim:jarvis")                         # Jarvis's own
    post(l, "S1", mime="image/webp", _data={"message": {"stickerMessage": {"mimetype": "image/webp"}}})
    assert sum(1 for row in photo_rows(l) if row[1]) == 3, "kept while the group has not paused (a sticker has none)"
    l.run(40)
    assert [(row[0], row[1], row[3]) for row in photo_rows(l)] == [
        ("J1", None, "unread"), ("N1", None, "unread"), ("S1", None, "unread"), ("V1", None, "unread")]
    assert l.waha.downloads == [] and l.model.calls == []


@pytest.mark.parametrize("url", [True, False])
def test_a_sticker_is_never_read_and_never_reported(root, url):
    l = photo_lab(root, [])
    post(l, "S1", mime="image/webp", url=url, _data={"message": {"stickerMessage": {"mimetype": "image/webp"}}})
    l.run(40)
    assert l.waha.downloads == [] and l.model.calls == [] and unread(l, "S1")
    assert notes(l) == [], "a sticker without an address says nothing about WAHA"


def test_at_the_spending_limit_nothing_is_fetched_or_logged_and_the_note_is_once_a_day(root):
    l, budget = budgeted(root, [], {"JARVIS_SPEND_LIMITS_USD": "alpha=1"})
    budget.add(1.0, "earlier calls", "alpha")
    for mid in ("P1", "P2"):
        post(l, mid)
        l.run(40)
    assert l.waha.downloads == [] and l.model.calls == [] and reads(l) == [] and l.alpha.model_calls() == []
    assert [row[3] for row in photo_rows(l)] == ["unread", "unread"]
    (note,) = notes(l)
    assert note[0] == "photo_unread" and "Batas biaya" in note[2] and "15-01-2027" in note[2]
    l.clock.now += 24 * 3600
    post(l, "P3")
    l.run(40)
    assert len(notes(l)) == 2 and l.waha.downloads == [], "the next day says it again, once"


def burst(l, n, **more):
    for i in range(1, n + 1):
        post(l, f"P{i}", **more)


@pytest.mark.parametrize("trouble, words", [
    (WahaUnknown("no clear answer from WAHA to GET media file (it took longer than 30 seconds)"), "tidak bisa diambil"),
    (ModelError("the model did not answer within 45 seconds"), "gagal membaca"),
])
def test_after_the_first_failure_the_other_photos_of_the_round_are_not_tried(root, trouble, words):
    model = isinstance(trouble, ModelError)
    l = photo_lab(root, [trouble] if model else [])
    burst(l, 4)
    if not model:
        l.waha.media[URL.format(mid="P1")] = trouble
    l.run(40)
    assert len(l.waha.downloads) == 1 and len(l.model.calls) == (1 if model else 0), "one slow failure, not four"
    assert all(unread(l, f"P{i}") for i in range(1, 5))
    assert [row[1:] for row in photo_rows(l)] == [(None, "image/jpeg", "unread")] * 4
    first, rest = notes(l)
    assert first[:2] == ("photo_unread", "P1") and words in first[2]
    assert rest[:2] == ("photo_unread", "P2") and "3 foto" in rest[2], "ONE note for the three that were not tried"
    assert len(reads(l)) == (1 if model else 0), "a photo that was not tried is not in the call log"
    # The next round starts fresh.
    l.model._replies += [OTHER]
    post(l, "P9")
    l.run(40)
    assert l.alpha.message(GROUP, "P9")["image_shows"] == OTHER["text"]


def test_at_most_five_photos_are_read_in_one_round_and_the_rest_get_one_note(root):
    l = photo_lab(root, [OTHER] * 5)
    burst(l, 8)
    l.run(40)
    assert roles(l) == ["photo_reader"] * 5 and len(l.waha.downloads) == 5
    assert [row[3] for row in photo_rows(l)] == ["other"] * 5 + ["unread"] * 3
    (note,) = notes(l)
    assert note[:2] == ("photo_unread", "P6") and "5 foto" in note[2] and "3 foto" in note[2]
    assert all(row[1] is None for row in photo_rows(l))


def test_the_cap_per_round_can_be_changed_in_the_settings(root):
    with_caps(root, max_photo_reads_per_burst=2)
    l = photo_lab(root, [OTHER] * 2)
    burst(l, 3)
    l.run(40)
    assert roles(l) == ["photo_reader"] * 2 and len(notes(l)) == 1


def test_the_heartbeat_is_fresh_around_every_read(root):
    """A read can take a minute; five of them must not make Jarvis look stopped."""
    beats = []
    l = photo_lab(root, [])

    def slow(data, mime):
        beats.append(l.clock.now - l.state.status()["heartbeat_at"])   # just before the read
        l.clock.now += 50
        return OTHER

    l.conn = Connection(l.jarvis, l.cfg, l.waha, l.db, now=l.clock, sleep=l.clock.sleep, photo_reader=FakePhotoReader(slow))
    burst(l, 5)
    l.clock.now += 10
    l.conn.tick()
    assert beats == [0] * 5, "written before each read"
    from jarvis.whatsapp.status import read_status
    assert read_status(l.db, l.clock.now)["state"] != "not_running"


def test_addresses_kept_by_the_version_before_are_dropped_at_start_where_photos_are_not_read(lab):
    l = lab([], groups=(GROUP, BETA_GROUP))
    conn = State(l.db)._conn
    conn.execute("INSERT INTO wa_photos (group_id, short_id, url, mime) VALUES (?,?,?,?)",
                 (GROUP, "OLD1", URL.format(mid="OLD1"), "image/jpeg"))   # as the version before stored it
    conn.execute("INSERT INTO wa_photos (group_id, short_id, url, mime) VALUES (?,?,?,?)",
                 ("555@g.us", "OLD2", URL.format(mid="OLD2"), "image/jpeg"))  # a group no longer listened to
    Connection(l.jarvis, l.cfg, l.waha, l.db, now=l.clock, sleep=l.clock.sleep)
    assert [(row[0], row[1]) for row in photo_rows(l)] == [("OLD1", None), ("OLD2", None)]


def test_an_address_waiting_in_a_group_with_the_feature_survives_a_restart(root):
    l = photo_lab(root, [OTHER])
    post(l, "P1")
    restart(l, [OTHER])
    assert photo_rows(l)[0][1] == URL.format(mid="P1")
    l.run(40)
    assert l.alpha.message(GROUP, "P1")["image_shows"] == OTHER["text"]
