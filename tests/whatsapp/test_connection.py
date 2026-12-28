"""The needed behaviour of the WhatsApp connection, against a fake WAHA."""

from jarvis.whatsapp.status import read_status
from jarvis.whatsapp.waha import WahaDown, WahaRefused, WahaUnknown
from tests.conftest import new_task, reply
from tests.whatsapp.conftest import BETA_GROUP, T0
from tests.whatsapp.pretend_waha import GROUP, OTHER_GROUP

ANSWER = reply(kind="answer", text="kosong nih, Bu")
SAVE = [{"route": "assistant", "reason": "task"}, reply([new_task("Kirim barang")])]


# --- only the listed group ---------------------------------------------------
def test_other_groups_private_chats_and_other_sessions_are_never_stored(lab):
    l = lab([])
    assert l.hear(group=OTHER_GROUP) == "ignored"
    assert l.hear(group=BETA_GROUP) == "ignored"  # a real business group, but not listed
    assert l.hear(group="6200000002@c.us") == "ignored"
    assert l.hear(session="SomeoneElse") == "ignored"
    l.run(30)
    assert l.state.waiting_inbox() == 0 and l.model.calls == [] and l.waha.calls == []
    assert l.alpha.message(GROUP, "A1") is None


def test_a_listed_group_that_no_business_owns_stops_the_start(lab):
    import pytest
    from jarvis.whatsapp.config import ConfigError
    with pytest.raises(ConfigError):
        lab([], groups=(GROUP, OTHER_GROUP))


def test_the_sender_refuses_a_group_that_is_not_listed(lab):
    l = lab([])
    l.alpha.add_outbox(group_id=OTHER_GROUP, kind="text", text="hai", in_reply_to=None, at="2027-01-15T08:00:00+00:00")
    l.run(30)
    assert l.waha.calls == [] and l.outbox() == [("text", "pending")]


# --- reply only, with natural pacing ----------------------------------------
def test_a_mention_gets_one_quoted_reply_after_a_pause_and_typing(lab):
    l = lab([ANSWER])
    l.hear("A1", "@Jarvis ada apa?")
    l.run(5)
    assert l.model.calls == [], "the group has not paused yet: nothing is decided"
    l.run(40)
    assert l.waha.calls == [("typing", GROUP, True), ("typing", GROUP, False),
                            ("text", GROUP, "kosong nih, Bu", f"false_{GROUP}_A1_sim:ana")]
    assert l.outbox() == [("text", "sent")]
    assert 1.5 <= l.clock.slept[0] <= 9, "typing lasts a human amount of time"


def test_nothing_is_ever_sent_without_an_incoming_message(lab):
    l = lab([])
    l.run(3600, step=30)
    assert l.waha.calls == [] and l.model.calls == []


def test_chatter_gets_no_reply(lab):
    l = lab([{"route": "quiet", "reason": "chatter"}])
    l.hear("A1", "barang sudah sampai, mantap")
    l.run(40)
    assert l.waha.calls == [] and l.alpha.message(GROUP, "A1")["decided"] == 1


def test_a_quiet_save_sends_only_a_reaction(lab):
    l = lab(SAVE)
    l.hear("A1", "nanti aku kirim barangnya")
    l.run(40)
    assert l.waha.calls == [("reaction", GROUP, "📝", f"false_{GROUP}_A1_sim:ana")]
    assert [t.name for t in l.alpha.tasks()] == ["Kirim barang"]


def test_a_burst_gets_one_decision_on_its_last_bubble_after_the_group_pauses(lab):
    l = lab(SAVE)
    for i, text in enumerate(["lem epoxy 2 set", "amplas 5 lembar", "ak belikan nanti"]):
        l.hear(f"A{i}", text)
        l.run(4)
        assert l.model.calls == []
    l.run(40)
    assert [c["role"] for c in l.model.calls] == ["router", "assistant"], "one decision for the whole burst"
    assert "lem epoxy 2 set" in l.model.calls[1]["user"] and "amplas 5 lembar" in l.model.calls[1]["user"]
    assert [l.alpha.message(GROUP, f"A{i}")["decided"] for i in range(3)] == [1, 1, 1], "the core marks the whole burst decided"
    assert l.waha.sends() == [("reaction", GROUP, "📝", f"false_{GROUP}_A2_sim:ana")]


def test_a_burst_that_speaks_to_jarvis_early_still_gets_its_answer(lab):
    l = lab([ANSWER])
    l.hear("A1", "@Jarvis")
    l.hear("A2", "apa yang belum beres?")
    l.run(40)
    assert [c["role"] for c in l.model.calls] == ["assistant"] and len(l.waha.sends()) == 1


def test_a_photo_after_the_words_does_not_steal_the_decision(lab):
    l = lab(SAVE)
    l.hear("A1", "nanti aku kirim barangnya")
    l.hear("A2", "", hasMedia=True, media={"mimetype": "image/jpeg"})
    l.run(40)
    assert len(l.alpha.tasks()) == 1 and l.alpha.message(GROUP, "A2")["kind"] == "photo"


def test_two_sends_are_never_closer_than_the_minimum_gap(lab):
    l = lab([ANSWER, ANSWER], quiet_seconds=1, first_delay_seconds=[0, 0])
    l.hear("A1", "@Jarvis satu")
    times = []
    for second in range(120):
        if second == 3:
            l.hear("A2", "@Jarvis dua")
        before = len(l.waha.sends())
        l.conn.tick()
        if len(l.waha.sends()) > before:
            times.append(l.clock.now)
        l.clock.now += 1
    assert len(times) == 2 and times[1] - times[0] >= 5


# --- the send limit ----------------------------------------------------------
def test_at_the_send_limit_the_task_is_still_saved_and_the_owner_is_told(lab):
    l = lab([ANSWER] + SAVE, max_sends_per_hour=1)
    l.hear("A1", "@Jarvis ada apa?")
    l.run(40)
    assert len(l.waha.sends()) == 1
    l.hear("A2", "nanti aku kirim barangnya")
    l.run(700, step=5)
    assert [t.name for t in l.alpha.tasks()] == ["Kirim barang"], "saving never depends on sending"
    assert len(l.waha.sends()) == 1, "the limit holds"
    assert l.outbox() == [("text", "sent"), ("reaction", "skipped_late")]
    assert l.attention() == ["reply_not_sent"]
    assert "hourly send limit" in l.alpha.attention()[0]["detail"]


def test_a_reply_held_by_the_limit_is_sent_when_room_opens_in_time(lab):
    l = lab([ANSWER, ANSWER], max_sends_per_hour=1, max_reply_age_seconds=7200)
    l.hear("A1", "@Jarvis satu")
    l.run(40)
    l.hear("A2", "@Jarvis dua")
    l.run(3500, step=10)
    assert len(l.waha.sends()) == 1
    l.run(200, step=10)
    assert len(l.waha.sends()) == 2 and l.attention() == []


def test_the_daily_limit_holds(lab):
    l = lab([ANSWER] * 3, max_sends_per_day=2, max_sends_per_hour=50)
    for i in range(3):
        l.hear(f"A{i}", "@Jarvis hai")
        l.run(60)
    l.run(700, step=10)
    assert len(l.waha.sends()) == 2 and l.outbox()[2] == ("text", "skipped_late")


# --- failures are never silent, and never doubled ----------------------------
def test_waha_unreachable_is_retried_once_then_reported(lab):
    l = lab([ANSWER])
    l.waha.fail = [WahaDown("x"), WahaDown("x")]
    l.hear("A1", "@Jarvis ada apa?")
    l.run(400)
    assert l.waha.sends() == [] and l.waha.fail == []
    assert l.outbox() == [("text", "failed")] and l.attention() == ["send_failed"]


def test_waha_unreachable_once_then_fine_sends_exactly_once(lab):
    l = lab([ANSWER])
    l.waha.fail = [WahaDown("x")]
    l.hear("A1", "@Jarvis ada apa?")
    l.run(400)
    assert len(l.waha.sends()) == 1 and l.outbox() == [("text", "sent")] and l.attention() == []


def test_a_clear_no_from_waha_is_reported_and_not_retried(lab):
    l = lab([ANSWER])
    l.waha.fail = [WahaRefused("WAHA answered 422")]
    l.hear("A1", "@Jarvis ada apa?")
    l.run(400)
    assert l.waha.sends() == [] and l.outbox() == [("text", "failed")] and l.attention() == ["send_failed"]


def test_an_unclear_answer_is_never_sent_again_and_counts_against_the_limit(lab):
    l = lab([ANSWER, ANSWER], max_sends_per_hour=1)
    l.waha.fail = [WahaUnknown("timeout")]
    l.hear("A1", "@Jarvis ada apa?")
    l.run(400)
    assert l.waha.sends() == [] and l.outbox() == [("text", "unknown")] and l.attention() == ["send_failed"]
    l.hear("A2", "@Jarvis lagi")
    l.run(100)
    assert l.waha.sends() == [], "the maybe-delivered send used the hour's only slot"


def test_a_send_cut_off_by_a_crash_is_not_repeated_after_restart(lab, root):
    l = lab([ANSWER])
    l.hear("A1", "@Jarvis ada apa?")
    l.run(8)  # decided, now waiting in the outbox
    l.state.adopt_outbox([GROUP], lambda row: 0)
    l.state.mark_sending(l.state.next_send()["id"])  # ...and the program dies right here
    from jarvis.whatsapp.connection import Connection
    again = Connection(l.jarvis, l.cfg, l.waha, l.db, now=l.clock, sleep=l.clock.sleep)
    for _ in range(60):
        again.tick()
        l.clock.now += 1
    assert l.waha.sends() == [] and l.outbox() == [("text", "unknown")] and l.attention() == ["send_failed"]


def test_the_same_message_delivered_twice_is_handled_once(lab):
    l = lab(SAVE)
    assert l.hear("A1", "nanti aku kirim barangnya") == "accepted"
    assert l.hear("A1", "nanti aku kirim barangnya") == "duplicate"
    l.run(20)
    assert l.hear("A1", "nanti aku kirim barangnya", event="message") == "duplicate"
    l.run(40)
    assert len(l.alpha.tasks()) == 1 and len(l.waha.sends()) == 1 and len(l.model.calls) == 2


def test_a_model_failure_keeps_the_message_and_tells_the_owner(lab):
    from jarvis.types import ModelError
    l = lab([ModelError("down")])
    l.hear("A1", "nanti aku kirim barangnya")
    l.run(40)
    assert l.alpha.message(GROUP, "A1") is not None and l.attention() == ["model_error"]
    assert l.state.waiting_inbox() == 0


def test_messages_survive_a_restart_before_they_were_decided(lab):
    l = lab(SAVE)
    l.hear("A1", "nanti aku kirim barangnya")
    from jarvis.whatsapp.connection import Connection
    again = Connection(l.jarvis, l.cfg, l.waha, l.db, now=l.clock, sleep=l.clock.sleep)
    l.clock.now += 10
    again.tick()
    assert [t.name for t in l.alpha.tasks()] == ["Kirim barang"]


def test_a_reply_is_not_sent_while_whatsapp_is_offline_and_expires_with_a_note(lab):
    l = lab([ANSWER])
    l.intake.on_event({"event": "session.status", "session": "Jarvis", "payload": {"status": "SCAN_QR_CODE"}})
    l.hear("A1", "@Jarvis ada apa?")
    l.run(700, step=5)
    assert l.waha.calls == [] and l.outbox() == [("text", "skipped_late")] and l.attention() == ["reply_not_sent"]


def test_an_old_message_is_still_decided_but_its_reply_is_not_sent(lab):
    l = lab([ANSWER])
    l.hear("A1", "@Jarvis ada apa?", at=T0 - 3600)
    l.run(40)
    assert l.waha.calls == [] and l.outbox() == [("text", "skipped_late")]


# --- Jarvis's own messages -----------------------------------------------------
def test_jarvis_own_message_is_stored_and_a_quoted_reply_to_it_counts_as_a_mention(lab):
    l = lab([ANSWER])
    l.hear("J1", "siap, sudah dicatat", sender="sim:jarvis", from_me=True)
    l.run(10)
    assert l.alpha.message(GROUP, "J1")["sender"] == "Jarvis" and l.model.calls == []
    l.hear("A2", "yang mana?", reply_to=f"true_{GROUP}_J1_sim:jarvis")
    l.run(40)
    assert [c["role"] for c in l.model.calls] == ["assistant"], "spoken to: straight to the specialist"
    assert len(l.waha.sends()) == 1


def test_a_photo_without_words_is_kept_as_history_only(lab):
    l = lab([])
    l.hear("A1", "", hasMedia=True, media={"mimetype": "image/jpeg", "url": None})
    l.run(20)
    assert l.alpha.message(GROUP, "A1")["kind"] == "photo" and l.model.calls == []


# --- dry run ---------------------------------------------------------------------
def test_dry_run_decides_and_saves_but_sends_nothing(lab):
    l = lab([ANSWER] + SAVE, dry_run=True)
    l.hear("A1", "@Jarvis ada apa?")
    l.run(20)
    l.hear("A2", "nanti aku kirim barangnya")
    l.run(700, step=5)
    assert l.waha.calls == [] and l.outbox() == [("text", "dry_run"), ("reaction", "dry_run")]
    assert len(l.alpha.tasks()) == 1 and l.attention() == []
    assert read_status(l.db, l.clock.now)["state"] == "listening_only"


# --- the connection signal ---------------------------------------------------------
def test_the_signal_tells_the_states_apart(lab, tmp_path):
    assert read_status(tmp_path / "nothing.db")["state"] == "never_started"
    l = lab([])
    l.conn.tick()
    status = read_status(l.db, l.clock.now)
    assert status["ok"] and status["state"] == "connected" and status["line"] == "Jarvis is connected."
    l.intake.on_event({"event": "session.status", "session": "Jarvis", "payload": {"status": "FAILED"}})
    assert read_status(l.db, l.clock.now)["state"] == "whatsapp_offline"
    l.intake.disconnected("the WebSocket went silent")
    status = read_status(l.db, l.clock.now)
    assert not status["ok"] and status["state"] == "no_connection" and status["last_error"]
    assert read_status(l.db, l.clock.now + 500)["state"] == "not_running"


def test_the_signal_counts_what_is_waiting_and_what_was_not_sent(lab):
    l = lab([ANSWER])
    l.waha.fail = [WahaRefused("no")]
    l.hear("A1", "@Jarvis ada apa?")
    assert read_status(l.db, l.clock.now)["waiting_to_decide"] == 1
    l.run(60)
    status = read_status(l.db, l.clock.now)
    assert status["waiting_to_decide"] == 0 and status["not_sent_last_24h"] == 1


def test_a_stretch_without_listening_is_reported_to_the_owner(lab):
    l = lab([])
    l.intake.disconnected("the WebSocket went silent")
    l.clock.now += 300
    l.intake.connected("WORKING")
    l.conn.tick()
    assert l.attention() == ["connection_gap"]
    l.conn.tick()
    assert l.attention() == ["connection_gap"], "reported once"


def test_even_a_short_blip_is_reported_and_dated_from_the_last_sign_of_life(lab):
    l = lab([])
    l.intake.disconnected("the WebSocket went silent", last_heard=l.clock.now - 70)
    l.clock.now += 10
    l.intake.connected("WORKING")
    l.conn.tick()
    assert l.attention() == ["connection_gap"] and "selama 80 detik, 15-01-2027 14:58:50 sampai 15-01-2027 15:00:10 WIB" in l.alpha.attention()[0]["detail"]


def test_the_first_start_ever_reports_no_gap(lab):
    l = lab([])
    l.conn.tick()
    assert l.attention() == []


def test_time_the_program_was_off_is_reported_after_restart(lab):
    l = lab([])
    l.conn.tick()
    l.clock.now += 900
    from jarvis.whatsapp.connection import Connection
    again = Connection(l.jarvis, l.cfg, l.waha, l.db, now=l.clock, sleep=l.clock.sleep)
    l.intake.connected("WORKING")
    again.tick()
    assert l.attention() == ["connection_gap"]


def test_a_small_file_tells_the_page_whether_jarvis_is_connected(lab):
    import json
    from datetime import datetime
    l = lab([])
    l.conn.tick()
    signal = json.loads((l.db.parent / "connection.json").read_text())
    assert signal["connected"] is True and signal["state"] == "connected"
    assert datetime.fromisoformat(signal["at"]).timestamp() == l.clock.now and datetime.fromisoformat(signal["at"]).tzinfo
    l.intake.disconnected("x")
    l.run(30)
    assert json.loads((l.db.parent / "connection.json").read_text())["connected"] is True, "rewritten once a minute"
    l.run(40)
    assert json.loads((l.db.parent / "connection.json").read_text())["connected"] is False


# --- found by the independent review -----------------------------------------------
def test_an_outbox_row_that_answers_no_received_message_is_never_sent(lab):
    l = lab([])
    now = "2027-01-15T08:00:00+00:00"  # = T0
    l.alpha.add_outbox(group_id=GROUP, kind="text", text="dari simulator", in_reply_to=None, at=now)
    l.alpha.add_outbox(group_id=GROUP, kind="text", text="dari simulator", in_reply_to="m1", at=now)
    l.alpha.add_outbox(group_id=GROUP, kind="reaction", text="📝", in_reply_to="m1", at=now)
    l.run(120)
    assert l.waha.calls == [] and [s for _, s in l.outbox()] == ["failed"] * 3
    assert l.attention() == ["send_failed"] * 3


def test_a_text_and_its_reaction_keep_the_gap_even_though_typing_takes_time(lab):
    l = lab([ANSWER])
    l.hear("A1", "@Jarvis ada apa?")
    l.run(8)
    l.alpha.add_outbox(group_id=GROUP, kind="reaction", text="👍", in_reply_to="A1", at="2027-01-15T08:00:00+00:00")
    times = []
    real_send = l.waha._send
    l.waha._send = lambda call, group: (real_send(call, group), times.append(l.clock.now))
    l.run(120)
    assert len(times) == 2 and times[1] - times[0] >= 5


def test_a_message_that_breaks_the_brain_does_not_block_the_next_one(lab, monkeypatch):
    l = lab(SAVE)
    real = l.jarvis.handle
    monkeypatch.setattr(l.jarvis, "handle", lambda m: (_ for _ in ()).throw(RuntimeError("boom")) if m.message_id == "A1" else real(m))
    l.hear("A1", "pesan aneh")
    l.run(20)
    l.hear("A2", "nanti aku kirim barangnya")
    l.run(40)
    assert [t.name for t in l.alpha.tasks()] == ["Kirim barang"]
    assert l.attention() == ["message_not_stored"] and l.state.waiting_inbox() == 0
    assert read_status(l.db, l.clock.now)["state"] == "connected", "the heartbeat kept going"


def test_millisecond_and_nonsense_timestamps(lab):
    l = lab([{"route": "quiet", "reason": "x"}])
    assert l.hear("A1", "halo", at=int(T0 * 1000)) == "accepted"
    assert l.hear("A2", "halo", at=10 ** 30) == "ignored" and l.hear("A3", "halo", at=5) == "ignored"
    l.run(20)
    assert l.alpha.message(GROUP, "A1")["sent_at"].startswith("2027-01-15T08:00:00")


def test_an_event_that_cannot_be_kept_leaves_a_note_and_the_line_stays_up(lab, monkeypatch):
    import threading
    from jarvis.whatsapp.connection import listen

    class Line:
        closed = False
        frames = ['{"event": "message.any"}', "boom", None]
        def recv(self):
            return self.frames.pop(0)
        def close(self):
            pass

    l = lab([])
    stop = threading.Event()
    def on_event(event):
        stop.set() if not Line.frames[1:] else None
        raise RuntimeError("disk full")
    monkeypatch.setattr(l.intake, "on_event", on_event)
    Line.frames = ['{"event": "a"}', '{"event": "b"}', None]
    listen(l.cfg, l.intake, l.waha, stop, connect=lambda *a, **k: Line())
    assert len(l.intake.state.gaps()) >= 2, "each lost event is written down"


def test_each_person_gets_their_own_decision_in_a_shared_burst(lab):
    l = lab([ANSWER, {"route": "quiet", "reason": "ok"}])
    l.hear("A1", "@Jarvis pesanan yang kemarin itu gimana kabarnya ya?", sender="sim:ana")
    l.hear("B1", "ok", sender="sim:adi")
    l.run(40)
    assert l.waha.sends() == [("text", GROUP, "kosong nih, Bu", f"false_{GROUP}_A1_sim:ana")], "the answer quotes the asker"
    assert [c["role"] for c in l.model.calls] == ["assistant", "router"]


def test_a_trouble_reply_followed_by_a_crash_does_not_lead_to_a_second_answer(lab):
    from jarvis.types import ModelError
    from jarvis.whatsapp.connection import Connection
    l = lab([ModelError("down"), ANSWER])
    l.hear("A1", "@Jarvis ada apa?")
    l.clock.now += 10
    rows = l.state.due_inbox(l.clock.now, 6)
    l.jarvis.handle(__import__("jarvis.whatsapp.events", fromlist=["x"]).to_incoming(
        rows[0]["message"], sender_id="sim:ana", mentions_jarvis=True))  # decided with an error, then the program dies
    again = Connection(l.jarvis, l.cfg, l.waha, l.db, now=l.clock, sleep=l.clock.sleep)
    l.intake.connected("WORKING")
    for _ in range(60):
        again.tick()
        l.clock.now += 1
    assert len(l.waha.sends()) == 1 and len(l.model.calls) == 1


class ScriptedLine:
    """A pretend WebSocket: hands out frames, then closes or raises."""
    closed, on_idle, close_note = False, None, ""

    def __init__(self, frames, clock=None, hold=0):
        self.frames, self.clock, self.hold, self.last_heard = list(frames), clock, hold, 0.0

    def recv(self):
        frame = self.frames.pop(0)
        if frame is None and self.clock is not None:
            self.clock.now += self.hold  # the line stayed up this long before it dropped
            self.last_heard = self.clock.now
        if isinstance(frame, Exception):
            raise frame
        return frame

    def close(self):
        pass


class CountingStop:
    def __init__(self, tries):
        self.tries, self.pauses = tries, []

    def is_set(self):
        return len(self.pauses) >= self.tries

    def wait(self, seconds):
        self.pauses.append(seconds)


class Even:
    @staticmethod
    def uniform(a, b):
        return 1.0


def test_a_failing_status_check_does_not_cost_the_line_or_the_message(lab):
    from jarvis.whatsapp.connection import listen
    l = lab([])
    l.intake.disconnected("x")
    l.waha.session_status = lambda: (_ for _ in ()).throw(RuntimeError("WAHA answered 500"))
    from tests.whatsapp.pretend_waha import message_event
    import json
    line = ScriptedLine([json.dumps(message_event("A1", "halo", at=l.clock.now)), None])
    listen(l.cfg, l.intake, l.waha, CountingStop(1), connect=lambda *a, **k: line, rng=Even, now=l.clock)
    assert l.state.waiting_inbox() == 1, "the message that proved the line is kept"


def test_only_a_real_event_proves_the_line(lab):
    from jarvis.whatsapp.connection import listen
    l = lab([])
    l.intake.disconnected("x")
    line = ScriptedLine(['"Unauthorized"', '{"error": "no"}', "not json", None])
    listen(l.cfg, l.intake, l.waha, CountingStop(1), connect=lambda *a, **k: line, rng=Even, now=l.clock)
    assert l.state.status()["listener"] == "disconnected" and l.state.gaps() == []


def test_the_pause_grows_while_failing_and_is_short_again_after_a_line_that_held(lab):
    from jarvis.whatsapp.connection import listen
    l = lab([])
    lines = [ScriptedLine([None]) for _ in range(6)] + [ScriptedLine(['{"event": "x"}', None], l.clock, hold=3600)] \
        + [ScriptedLine(['{"event": "x"}', None], l.clock, hold=3)] + [ScriptedLine([None])]
    stop = CountingStop(len(lines))
    listen(l.cfg, l.intake, l.waha, stop, connect=lambda *a, **k: lines.pop(0), rng=Even, now=l.clock)
    assert stop.pauses == [2, 4, 8, 16, 32, 60, 2, 4, 8]
    gaps = [(g["started"] - T0, g["ended"] - T0) for g in l.state.gaps()]
    assert gaps == [(0, 0), (3600, 3600)], "one note per real loss and recovery; the failed tries add none"


# --- a tagged member reaches the brain by name -------------------------------
def test_a_tagged_member_reaches_the_brain_and_the_history_by_name(lab, root):
    """WhatsApp writes a tag as "@" and the person's number. No prompt holds a
    number, so the brain is given the name instead."""
    import json
    from tests.conftest import ALPHA
    people = [dict(m, phones=["0812-0000-0001"]) if m["name"] == "Adi" else m for m in ALPHA["members"]]
    (root / "businesses" / "alpha" / "business.json").write_text(json.dumps({**ALPHA, "members": people}))
    l = lab(SAVE)
    l.hear("A0", "tiket pesawat 2 juta")
    l.hear("A1", "Tiket ke kota, dibayar oleh @6281200000001", _data={"mentionedIdList": ["6281200000001@c.us"]})
    l.run(40)
    assert [c["role"] for c in l.model.calls] == ["router", "assistant"]
    for call in l.model.calls:
        assert "dibayar oleh @Adi" in call["user"] and "6281200000001" not in call["system"] + call["user"]
    assert l.alpha.message(GROUP, "A1")["text"] == "Tiket ke kota, dibayar oleh @Adi"
    assert l.alpha.message(GROUP, "A1")["mentions_jarvis"] == 0, "tagging a member is not speaking to Jarvis"
