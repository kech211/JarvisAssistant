"""A second, separate install for another business: a display name that can
be changed in a setting, phone numbers that stay private, and the server
files that pass the new settings on. Names and numbers here are invented."""

import json
from pathlib import Path

import pytest

from jarvis import prompt_parts
from jarvis.context import Member, Registry, RegistryError
from jarvis.page.config import PageConfig
from tests.conftest import ALPHA, REPO, msg, reply

PHONES = ["0812-0000-0001", "+62 812-0000-0002"]


def with_phones(root, phones=PHONES):
    members = [{**ALPHA["members"][0], "phones": phones}, *ALPHA["members"][1:]]
    (root / "businesses" / "alpha" / "business.json").write_text(json.dumps({**ALPHA, "members": members}))
    return root


# --- JARVIS_BUSINESS_NAMES ---------------------------------------------------
def test_without_the_setting_the_name_is_the_one_in_the_business_file(root):
    for env in ({}, {"JARVIS_BUSINESS_NAMES": ""}, {"JARVIS_BUSINESS_NAMES": "  "}, {"JARVIS_BUSINESS_NAMES": " ; "}):
        assert [b.name for b in Registry.load(root, env=env).all()] == ["Alpha", "Beta"]


def test_the_setting_gives_a_business_another_display_name(root, monkeypatch):
    env = {"JARVIS_BUSINESS_NAMES": " alpha = Toko Contoh & Kopi + Roti ;beta=Beta=Baru; "}
    registry = Registry.load(root, env=env)
    assert registry.get("alpha").name == "Toko Contoh & Kopi + Roti" and registry.get("beta").name == "Beta=Baru"
    assert registry.get("alpha").key == "alpha" and registry.get("alpha").groups == Registry.load(root, env={}).get("alpha").groups
    # Without `env`, the setting is read from the environment of the program.
    monkeypatch.setenv("JARVIS_BUSINESS_NAMES", "beta=Toko Lain")
    assert [b.name for b in Registry.load(root).all()] == ["Alpha", "Toko Lain"]
    monkeypatch.delenv("JARVIS_BUSINESS_NAMES")
    assert [b.name for b in Registry.load(root).all()] == ["Alpha", "Beta"]


@pytest.mark.parametrize("value, words", [
    ("gamma=Toko Lain", "does not have"), ("alpha", "key=name"), ("alpha=", "key=name"), ("=Toko", "key=name"),
    ("alpha=Satu;alpha=Dua", "twice"), ("alpha=Toko;beta", "key=name"), ("alpha=Toko\nbeta=Lain", "one line"),
    ("alpha=" + "x" * 81, "80 characters"), ("alpha=Toko\tContoh", "tabs"), ("alpha=Toko\x07", "control"),
    ("alpha=\"\"", "key=name"),
])
def test_a_wrong_names_setting_stops_loading_with_a_plain_sentence(root, value, words):
    with pytest.raises(RegistryError) as err:
        Registry.load(root, env={"JARVIS_BUSINESS_NAMES": value})
    assert "JARVIS_BUSINESS_NAMES" in str(err.value) and words in str(err.value)


def test_the_owners_page_shows_the_name_from_the_setting(root, monkeypatch):
    from datetime import datetime, timezone
    from jarvis.page.view import draw
    from jarvis.store import Store
    monkeypatch.setenv("JARVIS_BUSINESS_NAMES", "alpha=Toko Contoh & Kopi")
    store = Store(root / "data" / "j.db")
    try:
        page = draw(Registry.load(root), store, datetime(2027, 1, 5, 3, 0, tzinfo=timezone.utc), PageConfig(), draw_id="t")
    finally:
        store.close()
    assert "Toko Contoh & Kopi" in str(page)


@pytest.mark.parametrize("value, name", [
    ('alpha="Toko Contoh & Kopi"', "Toko Contoh & Kopi"), ("alpha='Toko Contoh'", "Toko Contoh"),
    ('alpha="Toko "Contoh""', 'Toko "Contoh"'), ("alpha=Toko 'Contoh", "Toko 'Contoh"), ("alpha=" + "x" * 80, "x" * 80),
])
def test_one_pair_of_quotes_around_a_name_is_taken_off(root, value, name):
    assert Registry.load(root, env={"JARVIS_BUSINESS_NAMES": value}).get("alpha").name == name


# --- phone numbers of members -------------------------------------------------
def test_members_carry_their_phone_numbers_and_none_by_default(root):
    alpha = Registry.load(with_phones(root)).get("alpha")
    assert alpha.members[0].phones == tuple(PHONES) and alpha.members[1].phones == ()
    assert Member("Ana", "owner", "Bu", (), (), ()).phones == ()


def test_a_phone_number_never_shows_when_a_member_or_a_business_is_printed(root):
    alpha = Registry.load(with_phones(root)).get("alpha")
    for shown in (repr(alpha), str(alpha.members[0]), f"{alpha.members!r}"):
        assert "0812" not in shown and "812-0000" not in shown


@pytest.mark.parametrize("phones", ["0812-0000-0001", {"home": "0812-0000-0001"}, [["0812-0000-0001"]], [None]])
def test_phones_that_are_not_a_list_of_numbers_stop_loading_without_showing_them(root, phones):
    with pytest.raises(RegistryError) as err:
        Registry.load(with_phones(root, phones))
    assert "phones" in str(err.value) and "Ana" in str(err.value) and "0812" not in str(err.value)


def test_a_phone_number_is_in_no_prompt(root):
    from jarvis.models import ScriptedClient
    from jarvis.pipeline import Jarvis
    client = ScriptedClient([reply(), reply()])
    jarvis = Jarvis(root=with_phones(root), db_path=root / "data" / "j.db", model=client)
    jarvis.handle(msg("@Jarvis siapa saja di tim ini, dan berapa nomor mereka?", mentions_jarvis=True))
    assert client.calls, "the model was asked"
    for call in client.calls:
        sent = json.dumps(call, default=str)
        assert "Ana" in call["system"] or "Ana" in call["user"]
        for piece in ("0812", "812-0000", "81200000001", "81200000002", "phones"):
            assert piece not in sent
    assert "0812" not in prompt_parts.people_block(jarvis.registry.get("alpha"))


def test_a_phone_number_is_not_in_the_cost_report_or_on_the_owners_page(root):
    from datetime import datetime, timezone
    from jarvis.models import ScriptedClient
    from jarvis.page.view import draw
    from jarvis.pipeline import Jarvis
    from jarvis.whatsapp.__main__ import cost_report
    jarvis = Jarvis(root=with_phones(root), db_path=root / "data" / "j.db", model=ScriptedClient([reply()]))
    jarvis.handle(msg("@Jarvis halo", mentions_jarvis=True))
    page = draw(jarvis.registry, jarvis.store, datetime(2027, 1, 5, 3, 0, tzinfo=timezone.utc), PageConfig(), draw_id="t")
    for text in (cost_report(root, root / "data" / "j.db"), str(page)):
        assert "0812" not in text and "812-0000" not in text and "8120000" not in text


# --- the server files ---------------------------------------------------------
def test_the_server_files_pass_the_new_settings_to_the_programs_that_read_them():
    yaml = pytest.importorskip("yaml")
    deploy = REPO / "deploy"
    text = (deploy / "docker-compose.hostinger.yml").read_text()
    assert len(text) < 8192, "the panel takes no more than 8192 characters"
    services = yaml.safe_load(text)["services"]
    passed = lambda service, name: services[service]["environment"].get(name) == "${" + name + ":-}"
    assert passed("jarvis", "JARVIS_BUNDLE_FILE") and passed("jarvis", "JARVIS_BUSINESS_NAMES")
    assert passed("page", "JARVIS_BUSINESS_NAMES")
    # The page reads the unpacked folders and the guard reads no business at all.
    assert "JARVIS_BUNDLE_FILE" not in services["page"]["environment"]
    assert not {"JARVIS_BUNDLE_FILE", "JARVIS_BUSINESS_NAMES"} & set(services["guard"]["environment"])
    header = text.split("x-start:")[0]
    local = (deploy / "docker-compose.yml").read_text()
    example = (deploy / "env.example").read_text()
    doc = (REPO / "docs" / "whatsapp-connection.md").read_text()
    for name in ("JARVIS_BUNDLE_FILE", "JARVIS_BUSINESS_NAMES"):
        assert name in header and name in local and f"\n{name}=\n" in example and f"`{name}`" in doc
    # The local file hands the whole .env to its programs: a line of its own would empty the setting.
    for service in yaml.safe_load(local)["services"].values():
        assert service["env_file"] == "../.env"
        assert not {"JARVIS_BUNDLE_FILE", "JARVIS_BUSINESS_NAMES"} & set(service.get("environment") or {})


def test_the_guard_reads_no_business_folder_and_no_sealed_bundle():
    """Why the guard gets neither new setting: it only needs the KEY, to seal backups."""
    source = (REPO / "jarvis" / "guard.py").read_text() + (REPO / "jarvis" / "backup.py").read_text()
    assert "Registry" not in source and "SEALED_FILE" not in source and "sealed_file(" not in source
