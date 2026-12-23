"""Reading WAHA events: shapes differ per engine, so nothing may crash."""

import pytest

from jarvis.whatsapp import events
from tests.whatsapp.pretend_waha import GROUP, message_event


def parse(event):
    return events.parse_message(event, "Jarvis", [GROUP])


def test_a_group_message_is_read_with_short_ids():
    msg = parse(message_event("3EB0AA", "halo", sender="111@lid", reply_to="3EB0ZZ"))
    assert (msg.group_id, msg.short_id, msg.sender_id, msg.reply_to) == (GROUP, "3EB0AA", "111@lid", "3EB0ZZ")
    assert msg.full_id == f"false_{GROUP}_3EB0AA_111@lid" and msg.kind == "text" and not msg.from_me
    assert events.WaMessage.from_dict(msg.as_dict()) == msg


@pytest.mark.parametrize("broken", [
    None, "text", [], {}, {"event": "message.any"}, {"event": "message.any", "session": "Jarvis"},
    {"event": "message.any", "session": "Jarvis", "payload": "x"},
    message_event(id=None), message_event(id=""), message_event(timestamp="soon"), message_event(timestamp=True),
    message_event(participant=None), message_event(text="   "), message_event(body=None), message_event(**{"from": 5}),
    message_event(event="message.reaction"), message_event(event="message.ack"),
])
def test_anything_odd_is_simply_not_a_message(broken):
    assert parse(broken) is None


def test_own_message_with_the_group_in_to():
    event = message_event("J1", "siap", from_me=True, to=GROUP, participant=None, **{"from": "6200000001@c.us"})
    msg = parse(event)
    assert msg.from_me and msg.group_id == GROUP and msg.sender_id == "6200000001@c.us"


def test_media_kinds():
    photo = parse(message_event(text="ini fotonya", hasMedia=True, media={"mimetype": "image/jpeg"}))
    voice = parse(message_event(text="", hasMedia=True, media={"mimetype": "audio/ogg; codecs=opus"}))
    odd = parse(message_event(text="", hasMedia=True, media=None))
    assert (photo.kind, voice.kind, odd.kind) == ("photo", "voice", "photo")


@pytest.mark.parametrize("raw", [
    {"mentionedIdList": ["77700077@lid"]},
    {"mentionedIdList": [{"_serialized": "77700077@lid", "user": "77700077"}]},
    {"message": {"extendedTextMessage": {"contextInfo": {"mentionedJid": ["77700077:12@s.whatsapp.net"]}}}},
    {"Message": {"extendedTextMessage": {"contextInfo": {"mentionedJID": ["77700077@lid"]}}}},
])
def test_a_tag_is_found_in_every_engine_shape(raw):
    msg = parse(message_event(text="tolong ya", _data=raw))
    assert events.is_mention(msg, ["6200000001@c.us", "77700077@lid"], ["Jarvis"])
    assert not events.is_mention(msg, ["6200000001@c.us"], ["Jarvis"])


@pytest.mark.parametrize("text,expected", [
    ("@77700077 apa yang belum beres?", True), ("@6200000001 cek", True), ("@Jarvis cek", True), ("@jarvis", True),
    ("Jarvis, kerjaan aku apa?", True), ("jarvis tolong", True),
    ("@888 cek", False), ("kemarin si jarvis salah catat", False), ("jarvisnya mana", False), ("halo semua", False),
    ("email ke toko@77700077.com", False),
])
def test_text_mentions(text, expected):
    msg = parse(message_event(text=text))
    assert events.is_mention(msg, ["6200000001@c.us", "77700077@lid"], ["Jarvis"]) is expected


def test_forwarded_and_sender_name_are_read_when_present():
    msg = parse(message_event(_data={"pushName": "Bu Ana", "message": {"x": {"contextInfo": {"isForwarded": True}}}}))
    assert msg.forwarded and msg.sender_name == "Bu Ana"
    assert parse(message_event(_data="broken")).sender_name == ""


def test_session_status_only_for_our_session():
    event = {"event": "session.status", "session": "Jarvis", "payload": {"status": "WORKING"}}
    assert events.session_status(event, "Jarvis") == "WORKING"
    assert events.session_status(event, "Other") is None
    assert events.session_status({"event": "session.status", "session": "Jarvis", "payload": None}, "Jarvis") is None


def test_tags_inside_a_quoted_message_do_not_count():
    raw = {"message": {"extendedTextMessage": {"text": "yang ini?", "contextInfo": {
        "quotedMessage": {"extendedTextMessage": {"contextInfo": {"mentionedJid": ["77700077@lid"], "isForwarded": True}}}}}}}
    msg = parse(message_event(text="yang ini?", _data=raw))
    assert not msg.forwarded and not events.is_mention(msg, ["77700077@lid"], ["Jarvis"])
