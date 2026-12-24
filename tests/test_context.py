import json

import pytest

from jarvis.context import Registry, RegistryError
from tests.conftest import BETA, make, msg, write_business


def test_group_and_sender_are_resolved_in_code(root):
    reg = Registry.load(root)
    found = reg.resolve("sim:alpha-group", "sim:adi")
    assert found.business.key == "alpha" and found.member.name == "Adi" and not found.is_jarvis
    assert reg.resolve("sim:alpha-group", "sim:jarvis").is_jarvis
    assert reg.resolve("sim:nowhere", "sim:adi") is None


def test_member_of_other_business_is_unknown_here(root):
    found = Registry.load(root).resolve("sim:alpha-group", "sim:bima")
    assert found.business.key == "alpha" and found.member is None


def test_duplicate_group_id_fails_loudly(root):
    clash = dict(BETA, key="gamma", name="Gamma")
    write_business(root, clash, "x")
    with pytest.raises(RegistryError, match="sim:beta-group"):
        Registry.load(root)


def test_nicknames_resolve_to_member_names(root):
    alpha = Registry.load(root).get("alpha")
    assert alpha.find_member("di").name == "Adi"
    assert alpha.find_member("  BU ana ").name == "Ana"
    assert alpha.find_member("@Adi").name == "Adi"
    assert alpha.find_member("bim") is None  # beta's nickname means nothing here


def test_local_overlay_adds_real_ids(root):
    (root / "local").mkdir()
    (root / "local" / "ids.json").write_text(json.dumps({
        "alpha": {"groups": {"Alpha staff": ["real-group"]}, "members": {"Ana": ["real-ana"]},
                  "jarvis": ["real-jarvis"]}}))
    reg = Registry.load(root)
    assert reg.resolve("real-group", "real-ana").member.name == "Ana"
    assert reg.resolve("real-group", "real-jarvis").is_jarvis
    assert reg.resolve("sim:alpha-group", "sim:ana").member.name == "Ana"


def test_overlay_with_unknown_name_fails(root):
    (root / "local").mkdir()
    (root / "local" / "ids.json").write_text(json.dumps({"alpha": {"members": {"Nobody": ["x"]}}}))
    with pytest.raises(RegistryError):
        Registry.load(root)


def test_fixture_businesses_load_from_a_separate_folder(root):
    from tests.conftest import FIXTURES
    reg = Registry.load(root, FIXTURES)  # root has alpha and beta; they are not read
    assert sorted(b.key for b in reg.all()) == ["demo-bakery", "demo-toko"]
    toko = reg.get("demo-toko")
    assert [m.name for m in toko.members] == ["Hadi", "Tia", "Yoga"]
    assert toko.find_member("yog").name == "Yoga" and toko.find_member("pak hadi").name == "Hadi"
    assert reg.resolve("sim:demo-toko", "sim:rina").member is None
    assert reg.resolve("sim:demo-bakery", "sim:rina").member is not None
    assert reg.resolve("sim:alpha-group", "sim:ana") is None


def test_overlay_is_still_read_from_the_root(root):
    from tests.conftest import FIXTURES
    (root / "local").mkdir()
    (root / "local" / "ids.json").write_text(json.dumps({"demo-toko": {"members": {"Tia": ["real-tia"]}}}))
    assert Registry.load(root, FIXTURES).resolve("sim:demo-toko", "real-tia").member.name == "Tia"


def test_the_overlay_can_be_left_unread(root):
    """The evals ask for this: their cases carry their own ids."""
    (root / "local").mkdir()
    (root / "local" / "ids.json").write_text(json.dumps({"somewhere-else": {"members": {"Ana": ["real-ana"]}},
                                                         "alpha": {"members": {"Ana": ["real-ana"]}}}))
    reg = Registry.load(root, local_ids=False)
    assert reg.resolve("sim:alpha-group", "sim:ana").member.name == "Ana"
    assert reg.resolve("sim:alpha-group", "real-ana").member is None
    with pytest.raises(RegistryError, match="unknown businesses"):
        Registry.load(root)  # the live program still reads it, and still fails loudly


def test_the_live_program_reads_the_overlay_by_default(root):
    """Jarvis built without saying anything about ids must know the real group."""
    (root / "local").mkdir()
    (root / "local" / "ids.json").write_text(json.dumps({"alpha": {"groups": {"Alpha staff": ["120363000000000001@g.us"]}}}))
    jarvis, _ = make(root, [])
    result = jarvis.store_only(msg(group="120363000000000001@g.us"))
    assert result.status != "ignored_unknown_group" and result.business == "alpha"
