"""The private business folders (people, persona, knowledge documents) on a
server that has no terminal. They never sit in the repository in readable
form. Two ways in:

- JARVIS_BUSINESS_BUNDLE: a base64 tar archive in a setting. Fine while it
  is small; panels cap the size of settings.
- a sealed file (deploy/business-bundle.sealed) that travels with the code,
  opened with JARVIS_BUNDLE_KEY. The file is encrypted and signed (Fernet:
  AES with HMAC-SHA256); without the key it is noise. When both are there,
  the sealed file wins. A second install (another business, another key)
  names its own sealed file in JARVIS_BUNDLE_FILE.

A bundle that differs from the one unpacked last time REPLACES
local/businesses as a whole. Nothing else is touched: the learned ids
(local/ids.json), local/whatsapp.json and the database live beside it.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import lzma
import re
import shutil
import tarfile
import zlib
from pathlib import Path, PurePosixPath
from typing import Mapping

from jarvis.whatsapp.config import ConfigError

SEALED_FILE = "deploy/business-bundle.sealed"
SEALED_FOLDER = "deploy"
FILE_ENV = "JARVIS_BUNDLE_FILE"


def sealed_file(env: Mapping[str, str]) -> str:
    """Which sealed file this install opens, as a path below the code root:
    the one named in JARVIS_BUNDLE_FILE, else deploy/business-bundle.sealed.

    Several installs run the same code, each with its own business, so each
    names its own file. Only a file inside deploy/ is taken: the setting
    must never make Jarvis read some other file of the server. What was
    typed is not repeated in the refusal; it may be a key in the wrong box."""
    named = env.get(FILE_ENV, "").strip()
    if not named:
        return SEALED_FILE
    path = PurePosixPath(named)
    inside = (not path.is_absolute() and "\\" not in named and len(path.parts) >= 2
              and path.parts[0] == SEALED_FOLDER and not {"..", "~"} & set(path.parts) and not named.endswith("/"))
    if not inside:
        raise ConfigError(f"{FILE_ENV} must name a file inside {SEALED_FOLDER}/ of the code (for example"
                          f" {SEALED_FOLDER}/second-bundle.sealed): not a full path, and without '..'")
    return str(path)


def _named_file(root: Path, env: Mapping[str, str]) -> Path:
    """The sealed file JARVIS_BUNDLE_FILE asks for. It was asked for by
    name, so it must be there, really inside deploy/ (a link that leads
    out of it does not count) and come with its key: starting with another
    bundle instead would start the wrong business."""
    sealed = root / sealed_file(env)
    if not sealed.is_file():
        raise ConfigError(f"{FILE_ENV} names a sealed file that this version of the code does not have. Nothing"
                          " else is used in its place")
    if not sealed.resolve().is_relative_to((root / SEALED_FOLDER).resolve()):
        raise ConfigError(f"{FILE_ENV} must name a file inside {SEALED_FOLDER}/ of the code: this one leads out of it")
    if not env.get("JARVIS_BUNDLE_KEY", "").strip():
        raise ConfigError(f"{FILE_ENV} is set, but JARVIS_BUNDLE_KEY is not: the sealed file cannot be opened")
    return sealed


def seal(folder: Path, key: str | None = None) -> tuple[bytes, str]:
    """Pack every business folder inside `folder` and encrypt the result.
    Returns (sealed bytes, key). A new key is made unless one is given."""
    from cryptography.fernet import Fernet

    children = sorted(p for p in Path(folder).iterdir() if (p / "business.json").is_file())
    if not children:
        raise ConfigError(f"{folder} holds no business folder (a folder with a business.json)")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:xz") as tar:
        for child in children:
            tar.add(child, arcname=child.name)
    key = key or Fernet.generate_key().decode()
    return Fernet(key.encode()).encrypt(buffer.getvalue()), key


def _archive(root: Path, env: Mapping[str, str]) -> bytes | None:
    """The tar archive to use, or None when no bundle was handed over."""
    named = bool(env.get(FILE_ENV, "").strip())
    key, sealed = env.get("JARVIS_BUNDLE_KEY", "").strip(), _named_file(root, env) if named else root / SEALED_FILE
    if key and sealed.is_file():
        from cryptography.fernet import Fernet, InvalidToken
        try:
            return Fernet(key.encode()).decrypt(sealed.read_bytes().strip())
        except (InvalidToken, ValueError, binascii.Error):
            which = f"the sealed file named in {FILE_ENV}" if named else SEALED_FILE
            raise ConfigError(f"JARVIS_BUNDLE_KEY does not open {which}: wrong key, or the file is"
                              " damaged") from None
    if key:
        print(f"JARVIS_BUNDLE_KEY is set, but this version of the code has no {SEALED_FILE}.", flush=True)
    plain = env.get("JARVIS_BUSINESS_BUNDLE", "").strip()
    if not plain:
        return None
    try:
        return base64.b64decode(plain, validate=True)
    except (binascii.Error, ValueError):
        raise ConfigError("JARVIS_BUSINESS_BUNDLE is not a base64 tar archive") from None


def install(root: Path, env: Mapping[str, str]) -> str | None:
    """Make local/businesses match the bundle. Returns "unpacked" (first
    time), "updated" (replaced), "unchanged", or None without a bundle."""
    local = Path(root) / "local"
    target, staging, old, mark = (local / n for n in ("businesses", "businesses.unpacking", "businesses.old",
                                                      "businesses.version"))
    # An update that was cut off half-way: put the folder that was in use back first.
    if old.is_dir() and not target.exists():
        old.rename(target)
    for leftover in (staging, old):
        shutil.rmtree(leftover, ignore_errors=True)
    data = _archive(Path(root), env)
    if data is None:
        return None
    version = hashlib.sha256(data).hexdigest()
    if target.is_dir() and mark.is_file() and mark.read_text().strip() == version:
        return "unchanged"
    try:
        staging.mkdir(parents=True)
        try:
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as archive:
                archive.extractall(staging, filter="data")
        except (tarfile.TarError, OSError, EOFError, ValueError, lzma.LZMAError, zlib.error):
            raise ConfigError("the business bundle is not a tar archive that can be unpacked") from None
        if not any((child / "business.json").is_file() for child in staging.iterdir()):
            raise ConfigError("the business bundle holds no business folder (a folder with a business.json)")
        # It must also load, together with the ids learned earlier, BEFORE it
        # replaces the folder in use: a bundle Jarvis cannot start with changes nothing.
        from jarvis.context import Registry, RegistryError
        try:
            Registry.load(Path(root), staging)
        except (RegistryError, KeyError, ValueError, TypeError, OSError) as err:
            why = re.sub(r"\d{5,}[\w@.\-]*", "<id>", str(err))  # a log line never shows an id
            raise ConfigError(f"the business bundle cannot be used ({type(err).__name__}: {why})."
                              " If a person was renamed, the ids learned under the old name are still in"
                              " local/ids.json") from None
    except ConfigError:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    # All or nothing: the folder in use is swapped by renames, never edited in place.
    replaced = target.exists()
    if replaced:
        target.rename(old)
    staging.rename(target)
    shutil.rmtree(old, ignore_errors=True)
    fresh = mark.with_name(mark.name + ".new")
    fresh.write_text(version + "\n")
    fresh.replace(mark)
    return "updated" if replaced else "unpacked"
