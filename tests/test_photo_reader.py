"""Reading a photo: the reader itself, and the one extra argument (`images`)
on every model client between Jarvis and the API. No real model, no real
picture: the "pictures" here are a few invented bytes with the right start."""

import base64
import json
from types import SimpleNamespace

import pytest

from jarvis import photo_reader
from jarvis.anthropic_client import AnthropicClient
from jarvis.gemini_client import GeminiClient
from jarvis.live_client import LiveClient
from jarvis.models import ReplayClient, ScriptedClient
from jarvis.photo_reader import FakePhotoReader, PhotoReader, Unreadable, image_type, tidy
from jarvis.pipeline import _Meter
from jarvis.settings import DEFAULT_CAPS, Settings, load_settings
from jarvis.types import ModelError, ModelReply
from tests.conftest import REPO

JPEG = b"\xff\xd8\xff\xe0" + b"pretend picture " * 8
PNG = b"\x89PNG\r\n\x1a\n" + b"pretend"
GIF = b"GIF89a" + b"pretend"
WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8 pretend"
RECEIPT = {"kind": "receipt", "text": "bukti transfer BCA, Rp1.850.000, 12 Des 2026 14.05, ke CV Kertas Makmur,"
                                      " keterangan: kertas A4, ref 884120077, transfer BCA"}


def reader(**caps):
    return PhotoReader(REPO, Settings(caps={**DEFAULT_CAPS, **caps}))


# --- the reader ------------------------------------------------------------------
def test_a_receipt_is_read_with_one_call_that_carries_the_picture_and_the_fixed_prompt():
    model = ScriptedClient([RECEIPT])
    reading = reader().read(model, JPEG, "image/jpeg")
    assert (reading.kind, reading.text) == ("receipt", RECEIPT["text"])
    assert reading.reply.data == RECEIPT
    (call,) = model.calls
    assert call["role"] == "photo_reader" and call["images"] == [("image/jpeg", JPEG)]
    assert call["system"] == (REPO / "prompts" / "photo_reader.md").read_text(encoding="utf-8").strip()
    assert call["schema"]["properties"]["kind"]["enum"] == ["receipt", "other"]
    assert call["schema"]["required"] == ["kind", "text"] and call["schema"]["additionalProperties"] is False
    assert "{{" not in call["system"] and len(call["user"]) < 100, "the same short words for every photo"


def test_anything_else_gets_a_few_words_and_the_kind_other():
    reading = reader().read(ScriptedClient([{"kind": "other", "text": "foto pemasangan kamera di dinding"}]), PNG)
    assert (reading.kind, reading.text) == ("other", "foto pemasangan kamera di dinding")


@pytest.mark.parametrize("answer", [
    {}, {"kind": "receipt"}, {"kind": "receipt", "text": ""}, {"kind": "receipt", "text": "   \n "},
    {"kind": "invoice", "text": "nota"}, {"kind": None, "text": "nota"}, {"kind": "receipt", "text": 45000},
    {"kind": "receipt", "text": None}, {"text": "nota"},
])
def test_an_answer_without_a_usable_kind_or_text_is_a_failed_read_that_was_paid_for(answer):
    paid = ModelReply(data=answer, model="m", input_tokens=900, output_tokens=40)
    with pytest.raises(ModelError) as caught:
        reader().read(ScriptedClient([paid]), JPEG)
    assert caught.value.usage is paid and caught.value.maybe_billed is True


def test_a_model_failure_comes_through_as_it_is():
    with pytest.raises(ModelError, match="rate limit"):
        reader().read(ScriptedClient([ModelError("rate limit reached")]), JPEG)


@pytest.mark.parametrize("data, kind", [(JPEG, "image/jpeg"), (PNG, "image/png"), (GIF, "image/gif"),
                                        (WEBP, "image/webp")])
def test_the_kind_of_picture_is_told_from_its_bytes_not_from_what_waha_calls_it(data, kind):
    assert image_type(data) == kind
    model = ScriptedClient([RECEIPT])
    reader().read(model, data, "application/octet-stream")
    assert model.calls[0]["images"] == [(kind, data)]


@pytest.mark.parametrize("data", [b"", b"%PDF-1.7 pretend", b"\x00\x00\x00\x18ftypheic pretend", b"RIFF\x10\x00\x00\x00WAVE",
                                  b"<html>not found</html>", b"\xff\xd8"])
def test_a_file_that_is_not_one_of_the_four_kinds_is_never_sent(data):
    model = ScriptedClient([RECEIPT])
    with pytest.raises(Unreadable):
        reader().read(model, data, "image/jpeg")  # whatever WAHA calls it
    assert model.calls == []


# --- what is stored: one line, long numbers masked, cut ------------------------------
def test_account_card_and_phone_numbers_are_masked_and_the_reference_stays():
    said = ("bukti transfer BCA, Rp1.850.000, 12 Des 2026 14.05, ke CV Kertas Makmur rek 0091234567, hp 0812-3456-7890,"
            " kartu 4111 1111 1111 1111, NIK 3174010203040005, ref 884120077123, saldo tidak disalin")
    assert tidy(said, 400) == ("bukti transfer BCA, Rp1.850.000, 12 Des 2026 14.05, ke CV Kertas Makmur rek …, hp …,"
                               " kartu …, NIK …, ref 884120077123, saldo tidak disalin")
    for form in ("ref 20261228000123", "Ref: 20261228000123", "REF#20261228000123", "ref. 20261228000123"):
        assert tidy(form, 400) == form, "the number right after the word ref keeps its digits"
    assert tidy("ref INV/2026/12/000881234", 400) == "ref INV/2026/12/000881234"
    # Only the first word after "ref" is the reference; a long number further on is not.
    assert tidy("ref 884120077 dari rekening 1234567890", 400) == "ref 884120077 dari rekening …"
    assert tidy("preferensi 1234567890", 400) == "preferensi …", "a word that only holds the letters ref does not count"
    assert tidy("Rp12.500.000 tgl 28-12-2026 jam 14.05", 400) == "Rp12.500.000 tgl 28-12-2026 jam 14.05"


def test_the_reader_uses_the_same_rule_for_long_numbers_as_the_expense_fields():
    from jarvis import actions
    assert photo_reader.mask_long_numbers is actions.mask_long_numbers


def test_the_description_is_one_line_and_cut_at_the_cap():
    assert tidy("struk toko,\n  Rp45.000\ttunai ", 400) == "struk toko, Rp45.000 tunai"
    assert tidy("a" * 900, 400) == "a" * 400 and tidy(None, 400) == "" and tidy(123, 400) == ""
    long = {"kind": "receipt", "text": "struk " + "lakban " * 200}
    assert len(reader().read(ScriptedClient([long]), JPEG).text) <= DEFAULT_CAPS["max_image_shows_chars"] == 400
    assert len(reader(max_image_shows_chars=50).read(ScriptedClient([long]), JPEG).text) <= 50
    masked = reader().read(ScriptedClient([{"kind": "receipt", "text": "transfer ke rek 0091234567 Rp10.000"}]), JPEG)
    assert masked.text == "transfer ke rek … Rp10.000"


def test_the_prompt_asks_for_what_the_bookkeeping_needs_and_forbids_private_numbers():
    text = (REPO / "prompts" / "photo_reader.md").read_text(encoding="utf-8")
    for word in ('"receipt"', '"other"', "Rupiah", "ref", "account numbers", "card numbers", "phone numbers", "NIK",
                 "balance", "Indonesian"):
        assert word in text, word


# --- the fake reader (simulator, tests) ---------------------------------------------
def test_the_fake_reader_answers_from_a_script_without_any_model():
    fake = FakePhotoReader([RECEIPT, {"kind": "other", "text": "foto gudang, hp 081234567890"}, ModelError("boom"),
                            {"kind": "odd", "text": "x"}])
    first = fake.read(None, JPEG, "image/jpeg")
    assert (first.kind, first.text, first.reply) == ("receipt", RECEIPT["text"], None)
    assert fake.read(None, PNG).text == "foto gudang, hp …", "tidied like a real answer"
    with pytest.raises(ModelError, match="boom"):
        fake.read(None, JPEG)
    assert fake.read(None, JPEG).kind == "other"
    with pytest.raises(ModelError, match="no more"):
        fake.read(None, JPEG)
    assert fake.seen[:2] == [(len(JPEG), "image/jpeg"), (len(PNG), None)], "sizes only: the picture is not kept"
    by_function = FakePhotoReader(lambda data, mime: {"kind": "receipt", "text": f"struk {len(data)} byte"})
    assert by_function.read(None, b"abc").text == "struk 3 byte"


# --- the request to the API, with and without a picture -------------------------------
class Sdk:
    def __init__(self, data=None):
        self.sent, self.data = [], data if data is not None else RECEIPT
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **request):
        self.sent.append(request)
        usage = SimpleNamespace(input_tokens=1200, output_tokens=60, cache_read_input_tokens=0,
                                cache_creation_input_tokens=0)
        return SimpleNamespace(stop_reason="end_turn", usage=usage, model=request["model"],
                               content=[SimpleNamespace(type="text", text=json.dumps(self.data))])


def _one(settings, schema):
    sdk = Sdk()
    AnthropicClient(settings, sdk=sdk).complete(role="photo_reader", system="s", user="u", schema=schema,
                                                images=[("image/jpeg", JPEG)])
    return sdk.sent[0]


Sdk.one = staticmethod(_one)
SETTINGS = Settings(models={"photo_reader": "small-vision", "router": "small"}, effort={"photo_reader": "low"},
                    max_output_tokens={"photo_reader": 1200})


def test_a_call_without_pictures_builds_exactly_the_request_it_always_built():
    schema = {"type": "object"}
    plain, none, empty = Sdk(), Sdk(), Sdk()
    AnthropicClient(SETTINGS, sdk=plain).complete(role="router", system="s", user="u", schema=schema)
    AnthropicClient(SETTINGS, sdk=none).complete(role="router", system="s", user="u", schema=schema, images=None)
    AnthropicClient(SETTINGS, sdk=empty).complete(role="router", system="s", user="u", schema=schema, images=[])
    assert plain.sent == none.sent == empty.sent == [{
        "timeout": 240, "model": "small", "max_tokens": 8000,
        "system": [{"type": "text", "text": "s", "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": "u"}],
        "output_config": {"format": {"type": "json_schema", "schema": schema}}}]
    assert json.dumps(plain.sent, sort_keys=True) == json.dumps(none.sent, sort_keys=True)


def test_a_picture_goes_as_a_base64_image_block_before_the_text():
    sdk = Sdk()
    out = AnthropicClient(SETTINGS, sdk=sdk).complete(role="photo_reader", system="read it", user="describe",
                                                      schema=photo_reader.SCHEMA, images=[("image/jpeg", JPEG)])
    assert out.data == RECEIPT and (out.model, out.input_tokens, out.output_tokens) == ("small-vision", 1200, 60)
    (request,) = sdk.sent
    assert request == {
        "timeout": 240, "model": "small-vision", "max_tokens": 1200,
        "system": [{"type": "text", "text": "read it", "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                         "data": base64.standard_b64encode(JPEG).decode("ascii")}},
            {"type": "text", "text": "describe"}]}],
        "output_config": {"format": {"type": "json_schema", "schema": photo_reader.SCHEMA}, "effort": "low"}}
    data = request["messages"][0]["content"][0]["source"]["data"]
    assert "\n" not in data and base64.standard_b64decode(data) == JPEG


def test_the_whole_way_from_the_reader_to_the_request():
    sdk = Sdk()
    reading = reader().read(LiveClient(SETTINGS, anthropic=AnthropicClient(SETTINGS, sdk=sdk)), WEBP)
    assert reading.kind == "receipt"
    content = sdk.sent[0]["messages"][0]["content"]
    assert [block["type"] for block in content] == ["image", "text"]
    assert content[0]["source"]["media_type"] == "image/webp" and content[1]["text"] == photo_reader.ASK


@pytest.mark.parametrize("kind, data", [("image/heic", JPEG), ("application/pdf", JPEG), ("image/svg+xml", JPEG),
                                        ("", JPEG), ("image/jpeg", b""), ("image/jpeg", "text")])
def test_a_kind_of_file_the_api_does_not_read_is_refused_before_anything_is_sent(kind, data):
    sdk = Sdk()
    with pytest.raises(ModelError) as caught:
        AnthropicClient(SETTINGS, sdk=sdk).complete(role="photo_reader", system="s", user="u", schema={},
                                                    images=[(kind, data)])
    assert sdk.sent == [] and caught.value.maybe_billed is False


# --- every client in between passes the picture on, or says no ------------------------
class Recorder:
    def __init__(self):
        self.calls = []

    def complete(self, **call):
        self.calls.append(call)
        return ModelReply(data=dict(RECEIPT), model="m", input_tokens=10, output_tokens=5)


def test_the_live_client_and_the_per_message_meter_pass_pictures_on_and_leave_other_calls_alone(root):
    inner = Recorder()
    live = LiveClient(SETTINGS, anthropic=inner)
    live.complete(role="photo_reader", system="s", user="u", schema={}, images=[("image/png", PNG)])
    live.complete(role="router", system="s", user="u", schema={})
    assert inner.calls[0]["images"] == [("image/png", PNG)]
    assert inner.calls[1] == {"role": "router", "system": "s", "user": "u", "schema": {}}, "no new argument at all"

    from jarvis.store import Store
    inner = Recorder()
    meter = _Meter(inner, Store(":memory:").for_business("alpha"), "m1", 3, "2027-01-05T10:00:00+07:00")
    meter.complete(role="photo_reader", system="s", user="u", schema={}, images=[("image/png", PNG)])
    meter.complete(role="router", system="s", user="u", schema={})
    assert inner.calls[0]["images"] == [("image/png", PNG)] and "images" not in inner.calls[1]


def test_the_scripted_client_keeps_the_pictures_only_on_calls_that_have_some():
    client = ScriptedClient([RECEIPT, RECEIPT])
    client.complete(role="photo_reader", system="s", user="u", schema={}, images=[("image/png", PNG)])
    client.complete(role="router", system="s", user="u", schema={})
    assert client.calls[0]["images"] == [("image/png", PNG)]
    assert client.calls[1] == {"role": "router", "system": "s", "user": "u", "schema": {}}


def test_the_gemini_and_replay_clients_refuse_a_picture_clearly_and_send_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "pretend-key")
    gemini = GeminiClient(Settings(models={"photo_reader": "gemini-test-small"}))
    monkeypatch.setattr(gemini, "_post", lambda *a, **k: pytest.fail("a picture must never be sent to Gemini"))
    for client in (gemini, ReplayClient(tmp_path / "replies")):
        with pytest.raises(ModelError, match="cannot send pictures") as caught:
            client.complete(role="photo_reader", system="s", user="u", schema={}, images=[("image/jpeg", JPEG)])
        assert caught.value.maybe_billed is False
    assert not (tmp_path / "replies").exists(), "no prompt file was written either"
    # Through the live client, a Gemini model for the role is refused the same way.
    live = LiveClient(Settings(models={"photo_reader": "gemini-test-small"}), gemini=gemini)
    with pytest.raises(ModelError, match="cannot send pictures"):
        reader().read(live, JPEG)


# --- settings ---------------------------------------------------------------------------
def test_the_shipped_settings_name_the_photo_reader_and_its_caps():
    settings = load_settings(REPO)
    assert settings.models["photo_reader"] == "claude-haiku-5-5" and settings.effort["photo_reader"] == "low"
    assert settings.max_output_tokens["photo_reader"] == 2000
    assert settings.models["photo_reader"] in settings.prices
    assert (settings.caps["max_photo_reads_per_day"], settings.caps["max_photo_bytes"],
            settings.caps["max_image_shows_chars"]) == (40, 3_700_000, 400)
    # A picture grows by a third when it is sent (base64): what leaves stays under 5 MB.
    assert settings.caps["max_photo_bytes"] * 4 / 3 < 5_000_000
    assert settings.caps["max_photo_reads_per_burst"] == 5


def test_the_photo_caps_have_defaults_and_are_checked(tmp_path):
    (tmp_path / "settings.json").write_text("{}", encoding="utf-8")
    caps = load_settings(tmp_path).caps
    assert (caps["max_photo_reads_per_day"], caps["max_photo_bytes"], caps["max_image_shows_chars"]) == (40, 3_700_000, 400)
    assert caps["max_photo_reads_per_burst"] == 5
    for name, wrong in (("max_photo_reads_per_burst", 0), ("max_photo_reads_per_burst", "5"), ("max_photo_reads_per_day", -1), ("max_photo_reads_per_day", "40"), ("max_photo_bytes", 0),
                        ("max_photo_bytes", 1.5), ("max_image_shows_chars", 0), ("max_image_shows_chars", True)):
        (tmp_path / "settings.json").write_text(json.dumps({"caps": {name: wrong}}), encoding="utf-8")
        with pytest.raises(ValueError, match=name):
            load_settings(tmp_path)
    (tmp_path / "settings.json").write_text(json.dumps({"caps": {"max_photo_reads_per_day": 0}}), encoding="utf-8")
    assert load_settings(tmp_path).caps["max_photo_reads_per_day"] == 0  # zero is a real choice: no photo is read


# --- the photo reader's own time limits (settings.json, "api_overrides") --------------------
PHOTO_LIMITS = {"timeout_seconds": 45, "max_attempts": 1, "retry_wait_seconds": 2, "total_seconds": 60}


def test_the_shipped_settings_give_the_photo_reader_short_limits_and_nobody_else(tmp_path):
    from jarvis.settings import DEFAULT_API
    settings = load_settings(REPO)
    assert settings.api_for("photo_reader") == PHOTO_LIMITS
    for role in ("router", "assistant", "sop_expert", "researcher", "researcher_query", "searcher", "judge", "x"):
        assert settings.api_for(role) == settings.api == DEFAULT_API
    # A short settings file still protects the worker; a file can say otherwise, role by role.
    (tmp_path / "settings.json").write_text("{}", encoding="utf-8")
    assert load_settings(tmp_path).api_for("photo_reader") == PHOTO_LIMITS
    (tmp_path / "settings.json").write_text(json.dumps({"api": {"retry_wait_seconds": 1}, "api_overrides": {
        "photo_reader": {"timeout_seconds": 20}, "router": {"max_attempts": 2}}}), encoding="utf-8")
    changed = load_settings(tmp_path)
    assert changed.api_for("photo_reader") == {**PHOTO_LIMITS, "timeout_seconds": 20, "retry_wait_seconds": 1}
    assert changed.api_for("router") == {**DEFAULT_API, "retry_wait_seconds": 1, "max_attempts": 2}
    assert changed.api_for("assistant") == changed.api
    assert Settings().api_for("photo_reader") == Settings().api, "a Settings made in code has no overrides"


@pytest.mark.parametrize("block", [{"photo_reader": {"timeout_seconds": 0}}, {"photo_reader": {"max_attempts": 0}},
                                   {"photo_reader": {"total_seconds": "long"}}, {"photo_reader": 45}, ["photo_reader"],
                                   {"photo_reader": {"timeout": 45}}])
def test_a_wrong_override_is_said_plainly(tmp_path, block):
    (tmp_path / "settings.json").write_text(json.dumps({"api_overrides": block}), encoding="utf-8")
    with pytest.raises(ValueError, match="settings.json: api_overrides"):
        load_settings(tmp_path)


def test_the_client_uses_the_limits_of_the_role_and_every_other_request_is_what_it_was():
    schema = {"type": "object"}
    limited = Settings(models=SETTINGS.models, effort=SETTINGS.effort, max_output_tokens=SETTINGS.max_output_tokens,
                       api_overrides={"photo_reader": {"timeout_seconds": 45, "max_attempts": 1, "total_seconds": 60}})
    before, after = Sdk(), Sdk()
    AnthropicClient(SETTINGS, sdk=before).complete(role="router", system="s", user="u", schema=schema)
    AnthropicClient(limited, sdk=after).complete(role="router", system="s", user="u", schema=schema)
    assert json.dumps(before.sent) == json.dumps(after.sent) and after.sent[0]["timeout"] == 240
    AnthropicClient(limited, sdk=after).complete(role="photo_reader", system="s", user="u", schema=schema,
                                                 images=[("image/jpeg", JPEG)])
    assert after.sent[1]["timeout"] == 45
    assert {k: v for k, v in after.sent[1].items() if k != "timeout"} == {
        k: v for k, v in Sdk.one(SETTINGS, schema).items() if k != "timeout"}, "only the time limit differs"


def test_a_photo_read_that_fails_is_not_tried_again_while_other_roles_still_are():
    class APIConnectionError(Exception):
        pass

    class Busy(Sdk):
        def _create(self, **request):
            self.sent.append(request)
            raise APIConnectionError("no route")

    limited = Settings(models=SETTINGS.models, api_overrides={"photo_reader": {"max_attempts": 1}})
    photo, router = Busy(), Busy()
    with pytest.raises(ModelError):
        AnthropicClient(limited, sdk=photo, sleep=lambda s: None).complete(
            role="photo_reader", system="s", user="u", schema={}, images=[("image/jpeg", JPEG)])
    with pytest.raises(ModelError):
        AnthropicClient(limited, sdk=router, sleep=lambda s: None).complete(role="router", system="s", user="u", schema={})
    assert (len(photo.sent), len(router.sent)) == (1, 3)
