"""The private business folders on the server: handed over as a bundle
(plain in a setting, or sealed in a file), and replaced when the bundle
changes, without touching what Jarvis learned or wrote."""

import base64
import io
import json
import tarfile

import pytest

from jarvis.whatsapp import bundle
from jarvis.whatsapp.config import ConfigError
from tests.conftest import FIXTURES

pytest.importorskip("cryptography")


def business(folder, key, note):
    (folder / key / "knowledge").mkdir(parents=True)
    data = json.loads((FIXTURES / "demo-toko" / "business.json").read_text())
    (folder / key / "business.json").write_text(json.dumps({**data, "key": key, "name": key}))
    (folder / key / "knowledge" / "rules.md").write_text(note)
    return folder


def plain(folder):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:xz") as tar:
        for child in sorted(folder.iterdir()):
            tar.add(child, arcname=child.name)
    return base64.b64encode(buffer.getvalue()).decode()


def rules(root):
    return (root / "local" / "businesses" / "toko" / "knowledge" / "rules.md").read_text()


def test_a_plain_bundle_is_unpacked_once_and_left_alone_while_it_stays_the_same(tmp_path):
    env = {"JARVIS_BUSINESS_BUNDLE": plain(business(tmp_path / "src", "toko", "first"))}
    assert bundle.install(tmp_path, env) == "unpacked"
    (tmp_path / "local" / "businesses" / "toko" / "knowledge" / "rules.md").write_text("edited on the server")
    assert bundle.install(tmp_path, env) == "unchanged"
    assert rules(tmp_path) == "edited on the server"


def test_a_changed_bundle_replaces_the_folder_and_keeps_everything_else(tmp_path):
    bundle.install(tmp_path, {"JARVIS_BUSINESS_BUNDLE": plain(business(tmp_path / "v1", "toko", "first"))})
    (tmp_path / "local" / "ids.json").write_text("{\"toko\": {}}")
    (tmp_path / "local" / "whatsapp.json").write_text("{}")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "jarvis.db").write_text("tasks and spending")
    (tmp_path / "local" / "businesses" / "toko" / "knowledge" / "old-only.md").write_text("gone in v2")

    assert bundle.install(tmp_path, {"JARVIS_BUSINESS_BUNDLE": plain(business(tmp_path / "v2", "toko", "second"))}) == "updated"

    assert rules(tmp_path) == "second"
    assert not (tmp_path / "local" / "businesses" / "toko" / "knowledge" / "old-only.md").exists()
    assert (tmp_path / "local" / "ids.json").read_text() == "{\"toko\": {}}"
    assert (tmp_path / "local" / "whatsapp.json").exists()
    assert (tmp_path / "data" / "jarvis.db").read_text() == "tasks and spending"
    assert sorted(p.name for p in (tmp_path / "local").iterdir()) == ["businesses", "businesses.version", "ids.json", "whatsapp.json"]


def test_a_folder_unpacked_by_an_older_version_is_replaced_once(tmp_path):
    target = tmp_path / "local" / "businesses"
    business(target, "toko", "short notes from the first deploy")  # no version mark beside it
    env = {"JARVIS_BUSINESS_BUNDLE": plain(business(tmp_path / "src", "toko", "full"))}
    assert bundle.install(tmp_path, env) == "updated"
    assert rules(tmp_path) == "full"
    assert bundle.install(tmp_path, env) == "unchanged"


def test_no_bundle_leaves_an_existing_folder_alone(tmp_path):
    business(tmp_path / "local" / "businesses", "toko", "by hand")
    assert bundle.install(tmp_path, {}) is None
    assert rules(tmp_path) == "by hand"


def test_a_sealed_file_is_unreadable_without_its_key_and_wins_over_the_plain_setting(tmp_path):
    source = business(tmp_path / "src", "toko", "SECRET-RULE discount 12 percent")
    sealed, key = bundle.seal(source)
    assert b"SECRET-RULE" not in sealed and b"toko" not in sealed
    assert b"SECRET-RULE" not in base64.urlsafe_b64decode(sealed + b"=" * (-len(sealed) % 4))
    (tmp_path / "deploy").mkdir()
    (tmp_path / bundle.SEALED_FILE).write_bytes(sealed)
    env = {"JARVIS_BUNDLE_KEY": key, "JARVIS_BUSINESS_BUNDLE": plain(business(tmp_path / "short", "toko", "short"))}

    assert bundle.install(tmp_path, env) == "unpacked"
    assert rules(tmp_path) == "SECRET-RULE discount 12 percent"


def test_a_wrong_key_stops_with_a_plain_message_and_keeps_the_folder_in_use(tmp_path):
    bundle.install(tmp_path, {"JARVIS_BUSINESS_BUNDLE": plain(business(tmp_path / "v1", "toko", "first"))})
    sealed, key = bundle.seal(business(tmp_path / "src", "toko", "second"))
    _, other_key = bundle.seal(tmp_path / "src")
    (tmp_path / "deploy").mkdir()
    (tmp_path / bundle.SEALED_FILE).write_bytes(sealed)

    for bad in (other_key, "not a key"):
        with pytest.raises(ConfigError) as err:
            bundle.install(tmp_path, {"JARVIS_BUNDLE_KEY": bad})
        assert "JARVIS_BUNDLE_KEY" in str(err.value) and bad not in str(err.value)
    assert rules(tmp_path) == "first"


def test_a_key_without_a_sealed_file_falls_back_to_the_plain_setting(tmp_path, capsys):
    _, key = bundle.seal(business(tmp_path / "src", "toko", "x"))
    env = {"JARVIS_BUNDLE_KEY": key, "JARVIS_BUSINESS_BUNDLE": plain(tmp_path / "src")}
    assert bundle.install(tmp_path, env) == "unpacked"
    assert key not in capsys.readouterr().out


def test_a_broken_bundle_never_replaces_a_working_folder(tmp_path):
    bundle.install(tmp_path, {"JARVIS_BUSINESS_BUNDLE": plain(business(tmp_path / "v1", "toko", "first"))})
    (tmp_path / "empty").mkdir()
    (tmp_path / "empty" / "notes.txt").write_text("no business folder in here")
    for bad in ("this is not base64 tar", plain(tmp_path / "empty")):
        with pytest.raises(ConfigError):
            bundle.install(tmp_path, {"JARVIS_BUSINESS_BUNDLE": bad})
    assert rules(tmp_path) == "first"
    assert not (tmp_path / "local" / "businesses.unpacking").exists()


def test_leftovers_of_an_interrupted_update_are_cleared(tmp_path):
    env = {"JARVIS_BUSINESS_BUNDLE": plain(business(tmp_path / "src", "toko", "good"))}
    business(tmp_path / "local" / "businesses.unpacking", "toko", "half")
    business(tmp_path / "local" / "businesses.old", "toko", "old")
    assert bundle.install(tmp_path, env) == "updated"  # the old folder was put back first, then replaced
    assert rules(tmp_path) == "good"
    assert sorted(p.name for p in (tmp_path / "local").iterdir()) == ["businesses", "businesses.version"]


def test_the_seal_command_writes_the_file_and_the_key_apart(tmp_path, capsys):
    from jarvis.whatsapp import __main__ as cli
    source = business(tmp_path / "src", "toko", "sealed by command")
    out, key_file = tmp_path / "repo" / "bundle.sealed", tmp_path / "private" / "key.txt"
    assert cli.main(["seal", "--from", str(source), "--out", str(out), "--key-file", str(key_file)]) == 0
    key = key_file.read_text().strip()
    assert key and key not in capsys.readouterr().out
    (tmp_path / "deploy").mkdir()
    (tmp_path / bundle.SEALED_FILE).write_bytes(out.read_bytes())
    assert bundle.install(tmp_path, {"JARVIS_BUNDLE_KEY": key}) == "unpacked"
    # sealing again with the same key file keeps the key, so the server setting stays valid
    (source / "toko" / "knowledge" / "rules.md").write_text("changed")
    cli.main(["seal", "--from", str(source), "--out", str(out), "--key-file", str(key_file)])
    assert key_file.read_text().strip() == key
    (tmp_path / bundle.SEALED_FILE).write_bytes(out.read_bytes())
    assert bundle.install(tmp_path, {"JARVIS_BUNDLE_KEY": key}) == "updated"
    assert rules(tmp_path) == "changed"


def test_a_bundle_jarvis_could_not_start_with_never_replaces_the_folder(tmp_path):
    import shutil
    shutil.copytree(FIXTURES / "demo-toko", tmp_path / "v1" / "demo-toko")
    bundle.install(tmp_path, {"JARVIS_BUSINESS_BUNDLE": plain(tmp_path / "v1")})
    data = json.loads((tmp_path / "v1" / "demo-toko" / "business.json").read_text())
    person = data["members"][0]["name"]
    (tmp_path / "local" / "ids.json").write_text(json.dumps({"demo-toko": {"members": {person: ["628111222333@c.us"]}}}))

    data["members"][0]["name"] = "Renamed"  # the learned ids still say the old name
    shutil.copytree(tmp_path / "v1", tmp_path / "renamed")
    (tmp_path / "renamed" / "demo-toko" / "business.json").write_text(json.dumps(data))
    (tmp_path / "halfdone" / "demo-toko").mkdir(parents=True)
    (tmp_path / "halfdone" / "demo-toko" / "business.json").write_text("{\"key\": \"demo-toko\"}")
    for bad in ("renamed", "halfdone"):
        with pytest.raises(ConfigError) as err:
            bundle.install(tmp_path, {"JARVIS_BUSINESS_BUNDLE": plain(tmp_path / bad)})
        assert "cannot be used" in str(err.value) and "628111222333" not in str(err.value)
        saved = json.loads((tmp_path / "local" / "businesses" / "demo-toko" / "business.json").read_text())
        assert saved["members"][0]["name"] == person
    assert not (tmp_path / "local" / "businesses.unpacking").exists()


def test_an_empty_archive_is_a_plain_refusal(tmp_path):
    buffer = io.BytesIO()
    tarfile.open(fileobj=buffer, mode="w:xz").close()
    with pytest.raises(ConfigError):
        bundle.install(tmp_path, {"JARVIS_BUSINESS_BUNDLE": base64.b64encode(buffer.getvalue()).decode()})


def test_an_update_cut_off_between_its_two_steps_puts_the_old_folder_back(tmp_path):
    business(tmp_path / "local" / "businesses.old", "toko", "was in use")
    assert bundle.install(tmp_path, {}) is None  # even when the bundle is gone or its key is wrong
    assert rules(tmp_path) == "was in use"
    assert not (tmp_path / "local" / "businesses.old").exists()


def test_the_key_file_is_for_its_owner_only(tmp_path):
    from jarvis.whatsapp import __main__ as cli
    key_file = tmp_path / "key.txt"
    cli.main(["seal", "--from", str(business(tmp_path / "src", "toko", "x")), "--out", str(tmp_path / "b.sealed"),
              "--key-file", str(key_file)])
    assert key_file.stat().st_mode & 0o077 == 0


# --- a second install: another sealed file, named in JARVIS_BUNDLE_FILE -----
def two_sealed_files(tmp_path):
    """The code root of two installs: each has its own sealed file and key."""
    (tmp_path / "deploy").mkdir()
    first, key = bundle.seal(business(tmp_path / "one", "toko", "the first business"))
    second, other_key = bundle.seal(business(tmp_path / "two", "toko", "the second business"))
    (tmp_path / bundle.SEALED_FILE).write_bytes(first)
    (tmp_path / "deploy" / "second.sealed").write_bytes(second + b"\n")
    return key, other_key


def test_the_bundle_file_setting_opens_another_sealed_file_and_unset_is_as_before(tmp_path):
    key, other_key = two_sealed_files(tmp_path)
    assert bundle.sealed_file({}) == bundle.sealed_file({"JARVIS_BUNDLE_FILE": "  "}) == bundle.SEALED_FILE
    assert bundle.install(tmp_path, {"JARVIS_BUNDLE_KEY": key}) == "unpacked"
    assert rules(tmp_path) == "the first business"
    env = {"JARVIS_BUNDLE_KEY": other_key, "JARVIS_BUNDLE_FILE": " deploy/second.sealed "}
    assert bundle.install(tmp_path, env) == "updated"
    assert rules(tmp_path) == "the second business"
    assert bundle.install(tmp_path, env) == "unchanged"


@pytest.mark.parametrize("named", ["/etc/passwd", "deploy/../local/ids.json", "../deploy/second.sealed",
                                   "local/second.sealed", "second.sealed", "deploy", "deploy/", "deploy\\second.sealed",
                                   "deploy/./../x", "~/deploy/second.sealed", "deploy/sub/../../x"])
def test_a_bundle_file_outside_deploy_is_refused_before_anything_is_read(tmp_path, named):
    key, other_key = two_sealed_files(tmp_path)
    for env in ({"JARVIS_BUNDLE_KEY": other_key, "JARVIS_BUNDLE_FILE": named}, {"JARVIS_BUNDLE_FILE": named}):
        with pytest.raises(ConfigError) as err:
            bundle.install(tmp_path, env)
        assert "JARVIS_BUNDLE_FILE" in str(err.value) and "deploy/" in str(err.value)
        assert named.startswith("deploy") and len(named) < 8 or named not in str(err.value), "what was typed is not shown: it may be a key pasted in the wrong box"
    assert not (tmp_path / "local" / "businesses").exists()


def test_a_link_inside_deploy_that_leads_out_of_it_is_refused(tmp_path):
    key, other_key = two_sealed_files(tmp_path)
    (tmp_path / "elsewhere.sealed").write_bytes((tmp_path / "deploy" / "second.sealed").read_bytes())
    (tmp_path / "deploy" / "link.sealed").symlink_to(tmp_path / "elsewhere.sealed")
    with pytest.raises(ConfigError, match="JARVIS_BUNDLE_FILE"):
        bundle.install(tmp_path, {"JARVIS_BUNDLE_KEY": other_key, "JARVIS_BUNDLE_FILE": "deploy/link.sealed"})


def test_a_named_bundle_file_that_is_missing_stops_the_start_instead_of_falling_back(tmp_path, capsys):
    key, other_key = two_sealed_files(tmp_path)
    plain_one = plain(business(tmp_path / "three", "toko", "the plain setting"))
    env = {"JARVIS_BUNDLE_KEY": key, "JARVIS_BUNDLE_FILE": "deploy/not-here.sealed", "JARVIS_BUSINESS_BUNDLE": plain_one}
    with pytest.raises(ConfigError) as err:
        bundle.install(tmp_path, env)
    assert "JARVIS_BUNDLE_FILE" in str(err.value) and key not in str(err.value)
    assert not (tmp_path / "local" / "businesses").exists(), "neither the default sealed file nor the plain bundle"
    # Unset, a missing sealed file is as before: one line, then the plain setting.
    (tmp_path / bundle.SEALED_FILE).unlink()
    assert bundle.install(tmp_path, {"JARVIS_BUNDLE_KEY": key, "JARVIS_BUSINESS_BUNDLE": plain_one}) == "unpacked"
    assert capsys.readouterr().out == ("JARVIS_BUNDLE_KEY is set, but this version of the code has no"
                                       " deploy/business-bundle.sealed.\n")


def test_a_named_bundle_file_without_a_key_stops_the_start(tmp_path):
    two_sealed_files(tmp_path)
    env = {"JARVIS_BUNDLE_FILE": "deploy/second.sealed",
           "JARVIS_BUSINESS_BUNDLE": plain(business(tmp_path / "three", "toko", "the plain setting"))}
    with pytest.raises(ConfigError, match="JARVIS_BUNDLE_KEY"):
        bundle.install(tmp_path, env)
    assert not (tmp_path / "local" / "businesses").exists()


def test_the_wrong_key_for_a_named_file_says_so_without_showing_the_key(tmp_path):
    key, other_key = two_sealed_files(tmp_path)
    with pytest.raises(ConfigError) as err:
        bundle.install(tmp_path, {"JARVIS_BUNDLE_KEY": key, "JARVIS_BUNDLE_FILE": "deploy/second.sealed"})
    assert "JARVIS_BUNDLE_KEY does not open" in str(err.value) and "JARVIS_BUNDLE_FILE" in str(err.value)
    assert key not in str(err.value)
    # Unset, the sentence is the one it always was.
    with pytest.raises(ConfigError) as err:
        bundle.install(tmp_path, {"JARVIS_BUNDLE_KEY": other_key})
    assert str(err.value) == ("JARVIS_BUNDLE_KEY does not open deploy/business-bundle.sealed: wrong key, or the"
                              " file is damaged")
