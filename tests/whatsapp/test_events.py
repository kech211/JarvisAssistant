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


# --- where the picture of a photo can be fetched ---------------------------------
URL = "http://localhost:3000/api/files/Jarvis/3EB0AA.jpeg"


def photo_event(media, **more):
    return message_event(text=more.pop("text", ""), hasMedia=True, media=media, **more)


def test_a_photo_carries_the_address_and_kind_of_its_picture():
    msg = parse(photo_event({"url": URL, "mimetype": "image/jpeg", "filename": None, "s3": None, "error": None}))
    assert (msg.kind, msg.media_url, msg.media_mime) == ("photo", URL, "image/jpeg")
    assert (msg.image_shows, msg.photo_kind) == (None, ""), "nothing is known about what it shows yet"
    assert events.WaMessage.from_dict(msg.as_dict()) == msg
    padded = parse(photo_event({"url": f"  {URL} ", "mimetype": "Image/JPEG; charset=binary"}))
    assert (padded.media_url, padded.media_mime) == (URL, "image/jpeg")


@pytest.mark.parametrize("media, found", [
    (None, (None, None)),  # the engine gave nothing
    ("http://localhost:3000/api/files/x.jpg", (None, None)),  # not the documented shape
    ([{"url": URL}], (None, None)),
    ({}, (None, None)),
    ({"mimetype": "image/jpeg"}, (None, "image/jpeg")),  # no address: media download is off or failed
    ({"url": None, "mimetype": "image/png"}, (None, "image/png")),
    ({"url": "", "mimetype": "image/png"}, (None, "image/png")),
    ({"url": 5, "mimetype": 7}, (None, None)),
    ({"url": {"href": URL}}, (None, None)),
    ({"url": "http://x/api/files/" + "a" * 3000}, (None, None)),  # absurdly long: not believed
    ({"url": URL}, (URL, None)),  # an address without a kind is still an address
])
def test_other_shapes_of_media_give_no_address_and_never_crash(media, found):
    msg = parse(photo_event(media))
    assert msg.kind == "photo" and (msg.media_url, msg.media_mime) == found


def test_only_a_photo_gets_an_address():
    voice = parse(photo_event({"url": URL, "mimetype": "audio/ogg; codecs=opus"}))
    assert voice.kind == "voice" and voice.media_url is None and voice.media_mime is None
    text = parse(message_event(text="halo", media={"url": URL, "mimetype": "image/jpeg"}))  # hasMedia is false
    assert text.kind == "text" and text.media_url is None
    sticker = parse(photo_event({"url": URL, "mimetype": "image/webp"},
                                _data={"message": {"stickerMessage": {"mimetype": "image/webp"}}}))
    assert sticker.kind == "photo" and sticker.media_url is None, "a sticker is never worth reading"
    assert sticker.media_mime == events.STICKER, "and it says so: no address is not a fault of WAHA here"
    bare = parse(photo_event({"mimetype": "image/webp"}, _data={"message": {"stickerMessage": {"isAnimated": True}}}))
    assert (bare.media_url, bare.media_mime) == (None, events.STICKER), "also when WAHA gave no address for it"


def test_a_row_stored_before_photos_were_read_is_still_understood():
    old = {"group_id": GROUP, "full_id": f"false_{GROUP}_A1_x", "short_id": "A1", "sender_id": "x", "sender_name": "X",
           "sent_at": 1_800_000_000.0, "text": "", "kind": "photo", "reply_to": None, "from_me": False,
           "forwarded": True, "mentioned": ["1@lid"]}
    msg = events.WaMessage.from_dict(old)
    assert (msg.kind, msg.media_url, msg.media_mime, msg.image_shows, msg.photo_kind) == ("photo", None, None, None, "")
    assert msg.mentioned == ("1@lid",) and msg.forwarded
    # A row written by a later version, with a field this one does not know, is read too.
    assert events.WaMessage.from_dict({**old, "something_new": 1}) == msg


def test_what_a_photo_shows_reaches_the_brain():
    from dataclasses import replace
    msg = parse(photo_event({"url": URL, "mimetype": "image/jpeg"}))
    assert events.to_incoming(msg, sender_id="x", mentions_jarvis=False).image_shows is None
    read = replace(msg, image_shows="struk toko, Rp45.000", photo_kind="receipt")
    incoming = events.to_incoming(read, sender_id="x", mentions_jarvis=False)
    assert (incoming.kind, incoming.image_shows, incoming.text) == ("photo", "struk toko, Rp45.000", "")
    assert not hasattr(incoming, "media_url"), "the address never reaches the brain"


# --- a tagged person: WhatsApp writes "@" and digits, the brain is given the name ---------------
def tag_business(*extra_members, jarvis_ids=("6200000001@c.us", "77700077@lid")):
    from pathlib import Path
    from jarvis.context import Business, Member
    members = (
        Member("Adi", "staff", "Kak", ("sim:adi", "555000111222333@lid"), ("Adi",), ("di",), phones=("0812-0000-0001",)),
        Member("Ana", "owner", "Bu", ("6281200000002@c.us", "6281200000003:7@s.whatsapp.net"), ("Ana",), ("an",)),
        *extra_members)
    return Business(key="alpha", name="Alpha", timezone="Asia/Jakarta", groups=((GROUP, "Alpha"),),
                    jarvis_ids=tuple(jarvis_ids), jarvis_names=("Jarvis", "Jar"), members=members,
                    specialists=("assistant",), folder=Path("."))


@pytest.mark.parametrize("written, read", [
    ("Tiket ke kota, dibayar oleh @6281200000001", "Tiket ke kota, dibayar oleh @Adi"),  # the number in business.json
    ("dibayar oleh @6281200000002 ya", "dibayar oleh @Ana ya"),  # the number inside an id
    ("@6281200000003, tolong", "@Ana, tolong"),  # an id with a device part
    ("dibayar oleh @555000111222333", "dibayar oleh @Adi"),  # the "lid" number
    ("@77700077 catat ya", "@Jarvis catat ya"),  # Jarvis itself, under its first name
    ("@6200000001 catat ya", "@Jarvis catat ya"),
    ("@6281200000001 dan @6281200000002 patungan", "@Adi dan @Ana patungan"),  # two people in one message
    ("(@6281200000001)\n@6281200000001.", "(@Adi)\n@Adi."),
])
def test_a_tag_is_given_to_the_brain_as_the_name(written, read):
    assert events.name_tags(written, tag_business()) == read


@pytest.mark.parametrize("text", [
    "halo semua", "", "dibayar oleh @Adi",
    "dibayar oleh @6289999999999",  # nobody we know
    "harga @ 250000 per unit", "total 250000", "harga @250000",  # amounts
    "kirim ke a@12345678 ya", "a@6281200000001", "x_@6281200000001",  # the look of a mail address
    "@62812000000019", "@1234",  # a longer number that only starts like a member's; too short for a tag
    "@81200000001", "@081200000001",  # WhatsApp never writes a tag without the country code
])
def test_text_without_a_known_tag_comes_out_exactly_as_it_was(text):
    assert events.name_tags(text, tag_business()) == text


def test_a_tag_that_could_be_two_people_is_left_alone():
    from jarvis.context import Member
    twin = Member("Bela", "staff", "Kak", ("6281200000001@c.us",), ("Bela",), ())  # Adi's number, as her id
    both = tag_business(twin)
    assert events.name_tags("oleh @6281200000001 dan @6281200000002", both) == "oleh @6281200000001 dan @Ana"
    # A number that is Jarvis's and a member's at once names nobody either.
    mixed = tag_business(jarvis_ids=("6281200000002@c.us",))
    assert events.name_tags("@6281200000002 tolong", mixed) == "@6281200000002 tolong"


def test_the_brain_and_the_history_get_the_name_and_speaking_to_jarvis_is_decided_as_before():
    business = tag_business()
    plain = parse(message_event("A1", "halo, dibayar oleh @6281200000001"))
    assert events.to_incoming(plain, sender_id="x", mentions_jarvis=False) \
        == events.to_incoming(plain, sender_id="x", mentions_jarvis=False, business=None)
    named = events.to_incoming(plain, sender_id="x", mentions_jarvis=False, business=business)
    assert named.text == "halo, dibayar oleh @Adi" and plain.text.endswith("@6281200000001"), "the kept message is not changed"
    assert not events.is_mention(plain, business.jarvis_ids, business.jarvis_names), "a tagged member is not Jarvis"
    to_jarvis = parse(message_event("A2", "tolong @77700077 catat"))
    assert events.is_mention(to_jarvis, business.jarvis_ids, business.jarvis_names)
    told = events.to_incoming(to_jarvis, sender_id="x", mentions_jarvis=True, business=business)
    assert told.text == "tolong @Jarvis catat" and told.mentions_jarvis
    from dataclasses import replace
    assert events.is_mention(replace(to_jarvis, text=told.text), business.jarvis_ids, business.jarvis_names), \
        "the name put in place of the number still counts as speaking to Jarvis"


def test_a_tag_in_the_caption_of_a_photo_is_named_too():
    photo = parse(photo_event({"url": URL, "mimetype": "image/jpeg"}, text="struk, dibayar @555000111222333"))
    incoming = events.to_incoming(photo, sender_id="x", mentions_jarvis=False, business=tag_business())
    assert (incoming.kind, incoming.text) == ("photo", "struk, dibayar @Adi")
