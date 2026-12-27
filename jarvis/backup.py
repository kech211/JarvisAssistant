"""Backups of the database: made while Jarvis runs, never readable without
the key, and proven restorable before they count.

  python -m jarvis.backup once --db data/jarvis.db --dest /backups
                               [--extras local/ids.json ...] [--status-file FILE]
  python -m jarvis.backup list --dest /backups
  python -m jarvis.backup verify --file /backups/jarvis-20261227-030000Z.tar.gz.enc
  python -m jarvis.backup restore --file THAT_FILE --to SOME_EMPTY_FOLDER [--force [--even-if-running]]

How one backup is made:
1. Snapshot. SQLite itself copies the live database into a scratch file (its
   "online backup"). That copy is complete and consistent even while Jarvis
   is writing. The raw file is never copied: with WAL switched on, the
   newest rows are not in it yet. The copy is then checked by SQLite
   (integrity_check); a copy that fails is an error, not a backup.
2. Archive. The snapshot (as `jarvis.db`) and a few small extra files (as
   `local/<name>`) go into one tar, which is gzipped and then encrypted and
   signed with Fernet, the same scheme as the sealed business bundle.
3. Proof. The encrypted file is opened again with the key, its database is
   checked and its rows are counted. Only when the counts equal the
   snapshot's does the file get its final name
   `jarvis-YYYYMMDD-HHMMSSZ.tar.gz.enc` (UTC), readable by its owner only.

The key is JARVIS_BACKUP_KEY, or else JARVIS_BUNDLE_KEY. Without a usable
key nothing is written at all: an unencrypted backup never exists. Readable
data lives only in a private scratch folder (the system's temp folder; set
TMPDIR to move it) that is removed before the function returns, also when a
step fails or the program is asked to stop. Should the program be killed
outright, the next start and the next backup remove what it left
(`clear_leftovers`).

Everything is done in small pieces, file to file: the archive is never held
in memory, so a large database costs time and disk space, not memory. Two
checks come first (`check_room`): a database larger than
JARVIS_BACKUP_MAX_DB_MB (default 60) is refused with a plain sentence, and
so is a disk with less free room than twice the database.

Old backups are thinned out by `prune`: the newest of each of the last 14
days and of each of the last 8 weeks stay, and the newest backup always
stays. One run deletes three files at most, so a clock that is wrong for a
moment cannot empty the folder.

A restore never has a default place to write to, and refuses a folder that
already holds a database unless told to (--force). Even then it refuses
when that database shows a sign of life from the last five minutes: Jarvis
is running on it. To put a backup back on the server: stop Jarvis first,
restore into an empty folder, look at it, then move it into place.

Nothing here prints or keeps a path, a key, or anything out of the
database: errors are fixed sentences with at most an exception's class name.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import time
import zlib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Mapping

KEY_SETTINGS = ("JARVIS_BACKUP_KEY", "JARVIS_BUNDLE_KEY")
DB_NAME = "jarvis.db"
NAME_PATTERN = re.compile(r"^jarvis-(\d{8}-\d{6})Z\.tar\.gz\.enc$")
EXTRA_PATTERN = re.compile(r"^local/[^/\\]+$")
# What SQLite may leave beside a database file. An old one beside a restored
# database would be applied to it, so a restore treats them as part of the database.
SIDE_FILES = ("-wal", "-shm", "-journal")
SOURCE_WAIT_SECONDS = 30  # how long the snapshot waits when the live file is locked
ARCHIVE_NAME = "archive.tar.gz"  # the readable archive, only ever inside a scratch folder
SCRATCH_PREFIXES = ("jarvis-backup-", "jarvis-verify-")  # the scratch folders made here, in the temp folder
PIECE = 3 * 16 * 4096  # bytes handled at a time (about 200 KB); a multiple of 3 and of 16, see _encrypt
SIZE_SETTING, DEFAULT_MAX_DB_MB = "JARVIS_BACKUP_MAX_DB_MB", 60.0
ROOM_FACTOR = 2  # free disk space needed, in database sizes: the copy and its archive lie side by side for a moment
MAX_DELETIONS = 3  # per prune run
LEFTOVER_AGE_SECONDS = 600  # before a backup: only scratch this old is cleared (another run may be at work)
RUNNING_SECONDS = 300  # a sign of life this fresh in a database: Jarvis is running on it


class BackupError(Exception):
    """A backup, check or restore that did not work. The text is a fixed
    sentence that is safe to log and to show to the owner."""


# --- small helpers -----------------------------------------------------------

def _utc(moment: datetime) -> datetime:
    """The same moment in UTC. A time without a zone is taken to be UTC."""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _iso(moment: datetime) -> str:
    return _utc(moment).isoformat(timespec="seconds")


def archive_name(now: datetime) -> str:
    """The file name of a backup made at `now`: jarvis-YYYYMMDD-HHMMSSZ.tar.gz.enc (UTC)."""
    return f"jarvis-{_utc(now):%Y%m%d-%H%M%S}Z.tar.gz.enc"


def _made_at(name: str) -> datetime | None:
    """When the backup with this file name was made, or None when the name is not a backup's."""
    found = NAME_PATTERN.match(name)
    if not found:
        return None
    try:
        return datetime.strptime(found.group(1), "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:  # eight digits that are not a date
        return None


def _remove(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _write_private(path: Path, data: bytes) -> None:
    """Write a file only its owner can read, and make sure it is on the disk."""
    handle = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(handle, "wb") as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    os.chmod(path, 0o600)  # the file may have existed with wider rights


def _open_existing(db_file: Path) -> sqlite3.Connection:
    """Open a database file that is there. (A plain sqlite3.connect would
    quietly create an empty database where none is.)"""
    return sqlite3.connect(Path(db_file).resolve().as_uri() + "?mode=rw", uri=True, timeout=SOURCE_WAIT_SECONDS)


# --- the key -----------------------------------------------------------------

def _fernet(key: str):
    from cryptography.fernet import Fernet
    try:
        return Fernet((key or "").strip().encode())
    except (ValueError, TypeError, binascii.Error):
        raise BackupError("The backup key is missing or not usable (it must be a Fernet key). Nothing was"
                          " written.") from None


def key_from_env(env: Mapping[str, str]) -> str:
    """The key backups are encrypted with: JARVIS_BACKUP_KEY, or else
    JARVIS_BUNDLE_KEY (already on the server, and also kept off it)."""
    for setting in KEY_SETTINGS:
        key = (env.get(setting) or "").strip()
        if key:
            _fernet(key)  # an unusable key is an error here, not half-way through a backup
            return key
    raise BackupError("No backup key is set (JARVIS_BACKUP_KEY or JARVIS_BUNDLE_KEY). Nothing was written:"
                      " a backup is never made unencrypted.")


def _key_halves(key: str) -> tuple[bytes, bytes]:
    """The two halves of a Fernet key: the one that signs, the one that encrypts."""
    _fernet(key)  # the same check and the same sentence as everywhere else
    raw = base64.urlsafe_b64decode((key or "").strip().encode())
    return raw[:16], raw[16:]


def _private_file(path: Path):
    return os.fdopen(os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb")


def _encrypt(plain_file: Path, sealed_file: Path, key: str) -> None:
    """Seal `plain_file` into `sealed_file`, a piece at a time.

    The result is exactly what `Fernet(key).encrypt(...)` gives: base64 of
    0x80, the time, a random start value, the AES-128-CBC ciphertext, and an
    HMAC-SHA256 signature over all of that. The library call needs the whole
    file in memory several times over; this needs one piece. Pieces are
    multiples of 3 bytes so the base64 text of each can be written as it comes."""
    from cryptography.hazmat.primitives import hashes, hmac, padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    signing, secret = _key_halves(key)
    start = os.urandom(16)
    cipher = Cipher(algorithms.AES(secret), modes.CBC(start)).encryptor()
    padder = padding.PKCS7(128).padder()
    signer = hmac.HMAC(signing, hashes.SHA256())
    with Path(plain_file).open("rb") as source, _private_file(sealed_file) as out:
        waiting = b""  # bytes that do not yet fill a group of three

        def put(data: bytes, last: bool = False) -> None:
            nonlocal waiting
            data = waiting + data
            cut = len(data) if last else len(data) // 3 * 3
            out.write(base64.urlsafe_b64encode(data[:cut]))
            waiting = data[cut:]

        def sign_and_put(data: bytes) -> None:
            signer.update(data)
            put(data)

        sign_and_put(b"\x80" + int(time.time()).to_bytes(8, "big") + start)
        while piece := source.read(PIECE):
            sign_and_put(cipher.update(padder.update(piece)))
        sign_and_put(cipher.update(padder.finalize()) + cipher.finalize())
        put(signer.finalize(), last=True)
        out.flush()
        os.fsync(out.fileno())
    os.chmod(sealed_file, 0o600)  # the file may have existed with wider rights


def _decrypt(sealed_file: Path, plain_file: Path, key: str) -> None:
    """Open a sealed backup into `plain_file`, a piece at a time. The
    signature covers the whole file and is checked before this returns: when
    it does not fit (wrong key, one changed byte) the output is removed and
    nothing of it was looked at. `plain_file` holds readable data: the
    caller puts it in a private folder and removes it."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, hmac, padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    signing, secret = _key_halves(key)
    try:
        source = Path(sealed_file).open("rb")
    except OSError as err:
        raise BackupError(f"The backup file could not be read ({type(err).__name__}).") from None
    signer = hmac.HMAC(signing, hashes.SHA256())
    unpadder = padding.PKCS7(128).unpadder()
    try:
        with source, _private_file(plain_file) as out:
            cipher = None
            text, held, head = b"", b"", b""
            while True:
                piece = source.read(PIECE * 4 // 3)
                text += piece.translate(None, b" \t\r\n")  # a line end from a mail program or an editor
                cut = len(text) if not piece else len(text) // 4 * 4
                held += base64.b64decode(text[:cut], altchars=b"-_", validate=True)
                text = text[cut:]
                # The last 32 bytes of the file are the signature: always held back.
                ready, held = held[:-32], held[-32:]
                signer.update(ready)
                if cipher is None:
                    head += ready
                    ready = b""
                    if len(head) >= 25:
                        if head[0] != 0x80:
                            raise ValueError("not a Fernet token")
                        cipher = Cipher(algorithms.AES(secret), modes.CBC(head[9:25])).decryptor()
                        ready = head[25:]
                if ready:
                    out.write(unpadder.update(cipher.update(ready)))
                if not piece:
                    break
            if cipher is None or len(held) != 32:
                raise ValueError("too short")
            signer.verify(held)
            out.write(unpadder.update(cipher.finalize()) + unpadder.finalize())
    except (InvalidSignature, ValueError, TypeError, binascii.Error):
        _remove(Path(plain_file))
        raise BackupError("The backup file could not be opened: wrong key, or the file is damaged.") from None
    except OSError as err:
        _remove(Path(plain_file))
        raise BackupError(f"The backup file could not be read ({type(err).__name__}).") from None
    except BaseException:
        _remove(Path(plain_file))
        raise


# --- looking into a database file ----------------------------------------------

def integrity_problems(db_file: Path) -> list[str]:
    """What SQLite's own check finds wrong with a database file. Empty: the file is sound."""
    try:
        conn = _open_existing(db_file)
        try:
            found = [str(row[0]) for row in conn.execute("PRAGMA integrity_check")]
        finally:
            conn.close()
    except sqlite3.Error as err:
        return [f"not a readable database ({type(err).__name__})"]
    return [line for line in found if line != "ok"]


def row_counts(db_file: Path) -> dict[str, int]:
    """How many rows each table holds. Numbers only: this is safe to print."""
    conn = _open_existing(db_file)
    try:
        tables = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        return {table: conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] for table in tables}
    finally:
        conn.close()


# --- the snapshot --------------------------------------------------------------

def snapshot(db_path: Path, target: Path) -> dict[str, int]:
    """Copy the live database into `target` with SQLite's online backup and
    check the copy. Returns the copy's row counts. `target` holds readable
    data: the caller puts it in a private folder and removes it."""
    db_path, target = Path(db_path), Path(target)
    if not db_path.is_file():
        raise BackupError("The database file was not found. Nothing was written.")
    try:
        _write_private(target, b"")  # an empty file is an empty database to SQLite
        source = _open_existing(db_path)
        try:
            copy = sqlite3.connect(str(target))
            try:
                # One go: SQLite reads everything that was committed at this
                # moment, WAL included. A writer in the middle of a transaction
                # is neither waited for nor disturbed.
                source.backup(copy)
                # The copy inherits "WAL" from the live file. Switch it off, so
                # that the copy is one complete file with nothing beside it.
                copy.execute("PRAGMA journal_mode=DELETE")
            finally:
                copy.close()
        finally:
            source.close()
        if any(Path(str(target) + side).exists() for side in SIDE_FILES):
            raise BackupError("The copy of the database was not one complete file. Nothing was kept.")
        if integrity_problems(target):
            raise BackupError("The copy of the database failed SQLite's integrity check. Nothing was kept.")
        return row_counts(target)
    except BaseException as err:
        for path in (target, *(Path(str(target) + side) for side in SIDE_FILES)):
            _remove(path)
        if isinstance(err, (sqlite3.Error, OSError)):
            raise BackupError(f"The database could not be copied ({type(err).__name__}). Nothing was kept.") from None
        raise


# --- the archive ---------------------------------------------------------------

def _pack(snapshot_file: Path, extras: Iterable[Path], archive_file: Path) -> None:
    """One gzipped tar, written to `archive_file`: the snapshot as jarvis.db,
    each extra file that exists as local/<name>."""
    members, seen = [(DB_NAME, Path(snapshot_file))], set()
    for extra in extras:
        extra = Path(extra)
        if not extra.is_file():
            continue  # not every server has every extra file
        if extra.name in seen:
            raise BackupError("Two extra files have the same name; only one of them would fit in the backup."
                              " Nothing was written.")
        seen.add(extra.name)
        members.append((f"local/{extra.name}", extra))
    with _private_file(archive_file) as out:
        with tarfile.open(fileobj=out, mode="w:gz", compresslevel=6) as tar:
            for name, path in members:
                info = tarfile.TarInfo(name)  # a bare entry: no owner names, no folder of this machine
                info.size, info.mtime, info.mode = path.stat().st_size, int(path.stat().st_mtime), 0o600
                with path.open("rb") as source:
                    tar.addfile(info, source)


def _unpack(archive_file: Path, folder: Path) -> list[str]:
    """Write the files of an archive into `folder`. Only jarvis.db and
    local/<name> are accepted, so a file made by someone else cannot write
    anywhere else. Returns the names written."""
    broken = BackupError("The backup file could be opened, but what is inside is not a usable backup.")
    try:
        with tarfile.open(str(archive_file), mode="r:gz") as tar:
            members = tar.getmembers()
            names = [member.name for member in members]
            for member in members:
                if not member.isfile() or not (member.name == DB_NAME or EXTRA_PATTERN.match(member.name)) \
                        or member.name.endswith(("/.", "/..")):
                    raise broken
            if names.count(DB_NAME) != 1 or len(set(names)) != len(names):
                raise broken
            for member in members:
                target = folder / member.name
                target.parent.mkdir(mode=0o700, exist_ok=True)
                handle = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(handle, "wb") as out:
                    shutil.copyfileobj(tar.extractfile(member), out)
            return names
    except (tarfile.TarError, EOFError, zlib.error, ValueError, OSError):
        raise broken from None


def verify(backup_file: Path, key: str) -> dict[str, int]:
    """Open a backup in a scratch folder, let SQLite check its database, and
    return how many rows each table holds. Nothing readable is left behind."""
    _fernet(key)  # an unusable key is said before anything is made
    scratch = Path(tempfile.mkdtemp(prefix="jarvis-verify-"))
    try:
        _decrypt(backup_file, scratch / ARCHIVE_NAME, key)
        _unpack(scratch / ARCHIVE_NAME, scratch)
        _remove(scratch / ARCHIVE_NAME)  # no longer needed: its room on the disk is given back
        if integrity_problems(scratch / DB_NAME):
            raise BackupError("The database inside the backup failed SQLite's integrity check.")
        try:
            return row_counts(scratch / DB_NAME)
        except sqlite3.Error as err:
            raise BackupError(f"The database inside the backup could not be read ({type(err).__name__}).") from None
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def make_backup(db_path: Path, dest: Path, key: str, now: datetime, extras: Iterable[Path] = ()) -> Path:
    """Make one encrypted, checked backup of `db_path` in the folder `dest`
    and return its path. On any failure no file is left, in `dest` or in temp."""
    _fernet(key)  # before anything is copied: no key, no backup
    dest = Path(dest)
    final = dest / archive_name(now)
    part = dest / f".{final.name}.part"  # hidden and not matching the pattern: never mistaken for a backup
    scratch = Path(tempfile.mkdtemp(prefix="jarvis-backup-"))  # private (mode 700) by definition
    try:
        rows = snapshot(db_path, scratch / DB_NAME)
        _pack(scratch / DB_NAME, extras, scratch / ARCHIVE_NAME)
        _remove(scratch / DB_NAME)  # packed: the copy's room on the disk is given back
        dest.mkdir(mode=0o700, parents=True, exist_ok=True)
        _encrypt(scratch / ARCHIVE_NAME, part, key)  # only sealed bytes ever reach `dest`
        shutil.rmtree(scratch, ignore_errors=True)  # nothing readable is left while the proof runs
        # The proof: what was just written opens with the key and holds the same rows.
        if verify(part, key) != rows:
            raise BackupError("The backup did not hold the same rows as the database copy. It was thrown away.")
        os.replace(part, final)
        return final
    finally:
        _remove(part)
        shutil.rmtree(scratch, ignore_errors=True)


# --- which backups there are, and which may go -----------------------------------

def list_backups(dest: Path) -> list[Path]:
    """The backup files in a folder, oldest first. Other files are not looked at."""
    dest = Path(dest)
    if not dest.is_dir():
        return []
    found = [path for path in dest.iterdir() if _made_at(path.name) and path.is_file() and not path.is_symlink()]
    return sorted(found, key=lambda path: path.name)  # the name starts with the time, so name order is time order


def prune(dest: Path, now: datetime, daily: int = 14, weekly: int = 8,
          at_most: int = MAX_DELETIONS) -> list[str]:
    """Delete the backups that are no longer needed and return their names.

    Kept: the newest backup of each of the last `daily` calendar days (UTC,
    today included) that has one; the newest backup of each of the last
    `weekly` ISO weeks (this week included); and always the newest backup of
    all. A backup dated after `now` (a clock that was wrong) is kept too.
    Files whose name is not a backup's are never touched.

    One run deletes `at_most` files, the oldest first. A daily backup never
    needs more than one or two; a clock that jumped far ahead would otherwise
    make every older backup look expired and delete them all in one go."""
    backups = list_backups(dest)
    if not backups:
        return []
    today = _utc(now).date()
    days = {today - timedelta(days=back) for back in range(max(daily, 0))}
    weeks = {_week(today - timedelta(weeks=back)) for back in range(max(weekly, 0))}
    newest_of_day: dict[date, Path] = {}
    newest_of_week: dict[tuple[int, int], Path] = {}
    keep = {backups[-1]}
    for path in backups:  # oldest first, so a later one of the same day or week replaces an earlier one
        made = _made_at(path.name)
        newest_of_day[made.date()] = path
        newest_of_week[_week(made.date())] = path
        if made > _utc(now):
            keep.add(path)
    keep.update(path for day, path in newest_of_day.items() if day in days)
    keep.update(path for week, path in newest_of_week.items() if week in weeks)
    deleted = []
    for path in backups:  # oldest first
        if len(deleted) >= at_most:
            break
        if path not in keep:
            path.unlink()
            deleted.append(path.name)
    return deleted


def _week(day: date) -> tuple[int, int]:
    """The ISO week a day belongs to, as (year, week number). Weeks start on Monday."""
    year, week, _ = day.isocalendar()
    return year, week


# --- restore -------------------------------------------------------------------

def _beat_age(db_file: Path, now: datetime) -> float | None:
    """Seconds since the database's last sign of life (the heartbeat Jarvis
    writes every few seconds while it runs). None: there is none to read."""
    try:
        conn = sqlite3.connect(Path(db_file).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute("SELECT value FROM wa_status WHERE key='heartbeat_at'").fetchone()
        finally:
            conn.close()
        beat = json.loads(row[0])
        if isinstance(beat, bool) or not isinstance(beat, (int, float)):
            return None
        return _utc(now).timestamp() - beat
    except Exception:  # not a database, no such table, no heartbeat: then nothing says it is running
        return None


def restore(backup_file: Path, key: str, target_dir: Path, force: bool = False, *,
            even_if_running: bool = False, now: datetime | None = None) -> list[Path]:
    """Write the backup's database to target_dir/jarvis.db and its extra
    files to target_dir/local/. Refuses when one of those files is already
    there, unless `force`. Returns the files written.

    Never point this at the folder of a running Jarvis: stop it first. With
    `force`, a database that shows a sign of life from the last five minutes
    is still refused, unless `even_if_running` says the caller is sure."""
    target_dir = Path(target_dir)
    _fernet(key)
    if force and not even_if_running and (target_dir / DB_NAME).is_file():
        age = _beat_age(target_dir / DB_NAME, now or datetime.now(timezone.utc))
        if age is not None and age < RUNNING_SECONDS:  # a sign of life "in the future" counts as fresh too
            raise BackupError("Jarvis seems to be running on the database in that folder: it wrote a sign of life"
                              " less than 5 minutes ago. Nothing was changed. Stop Jarvis first. If you are sure it"
                              " is stopped, add --even-if-running.")
    staging: Path | None = None
    try:
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            # Unpacked beside the final place (same disk), so that putting a file in place is one rename.
            staging = Path(tempfile.mkdtemp(prefix=".restore-", dir=str(target_dir)))
        except OSError as err:
            raise BackupError(f"The folder to restore into could not be used ({type(err).__name__}).") from None
        _decrypt(backup_file, staging / ARCHIVE_NAME, key)
        names = _unpack(staging / ARCHIVE_NAME, staging)
        _remove(staging / ARCHIVE_NAME)
        if integrity_problems(staging / DB_NAME):
            raise BackupError("The restored database failed SQLite's integrity check. Nothing was put in place.")
        old_side_files = [Path(str(target_dir / DB_NAME) + side) for side in SIDE_FILES]
        in_the_way = [path for path in [target_dir / name for name in names] + old_side_files
                      if path.exists() or path.is_symlink()]
        if in_the_way and not force:
            raise BackupError("The folder to restore into already holds a database or one of the extra files."
                              " Nothing was changed. Choose an empty folder, or say --force to replace them.")
        try:
            for path in old_side_files:  # leftovers of the old database must not be applied to the new one
                if path.exists() or path.is_symlink():
                    path.unlink()
            written = []
            for name in sorted(names):  # jarvis.db first
                final = target_dir / name
                final.parent.mkdir(mode=0o700, exist_ok=True)
                os.replace(staging / name, final)
                written.append(final)
            return written
        except OSError as err:
            raise BackupError(f"The restored files could not be put in place ({type(err).__name__})."
                              " The folder may hold only part of them.") from None
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        try:
            target_dir.rmdir()  # only succeeds when the folder is empty: a failed restore leaves no empty folder
        except OSError:
            pass


# --- one whole run ---------------------------------------------------------------

def _last_ok_at(status_file: Path | None) -> str | None:
    """When the last good backup was made, as the previous run wrote it down."""
    try:
        before = json.loads(Path(status_file).read_text(encoding="utf-8"))
        return before["last_ok_at"] if isinstance(before["last_ok_at"], str) else None
    except Exception:  # no file yet, not JSON, another shape: then it is simply not known
        return None


def _write_status(status_file: Path, status: dict) -> None:
    """Whole file or nothing: written beside the real one, then renamed over it."""
    status_file = Path(status_file)
    fresh = status_file.with_name(status_file.name + ".new")
    try:
        fresh.write_text(json.dumps(status, indent=1) + "\n", encoding="utf-8")
        os.replace(fresh, status_file)
    finally:
        _remove(fresh)


def record_offsite(status_file: Path, ok: bool, at: datetime, error: str | None = None) -> None:
    """Write down how a later try of the copy to the second place went. Only
    the "offsite" part of the status changes. No status file: nothing is done."""
    try:
        status = json.loads(Path(status_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(status, dict):
        return
    status["offsite"] = {"ok": bool(ok), "at": _iso(at), "error": None if ok else error}
    _write_status(status_file, status)


def clear_leftovers(dest: Path, min_age_seconds: float = 0, now_ts: float | None = None) -> int:
    """Remove what a backup that was killed half-way left behind: its scratch
    folders in the temp folder (`jarvis-backup-*`, `jarvis-verify-*`, they hold
    a readable copy) and half-written `.*.part` files in the backups folder.
    Nothing else is touched. With `min_age_seconds`, only what was not
    changed for that long goes, so a backup another program is making right
    now is left alone. Returns how many were removed. Never raises."""
    now_ts = time.time() if now_ts is None else now_ts
    removed = 0

    def old_enough(path: Path) -> bool:
        return min_age_seconds <= 0 or now_ts - path.lstat().st_mtime >= min_age_seconds

    for folder, wanted in ((Path(tempfile.gettempdir()), "folders"), (Path(dest), "parts")):
        try:
            entries = list(folder.iterdir())
        except OSError:
            continue
        for path in entries:
            try:
                if path.is_symlink() or not old_enough(path):
                    continue
                if wanted == "folders" and path.name.startswith(SCRATCH_PREFIXES) and path.is_dir():
                    shutil.rmtree(path)
                    removed += 1
                elif wanted == "parts" and path.name.startswith(".") and path.name.endswith(".part") \
                        and path.is_file():
                    path.unlink()
                    removed += 1
            except OSError:
                pass  # gone already, or not ours to remove: the next run tries again
    return removed


def _free_bytes(folder: Path) -> int:
    """Free room on the disk that holds `folder` (or its nearest folder that exists)."""
    folder = Path(folder).absolute()
    while not folder.exists() and folder != folder.parent:
        folder = folder.parent
    return shutil.disk_usage(folder).free


def max_db_bytes(env: Mapping[str, str]) -> tuple[float, float]:
    """(megabytes, bytes): the largest database a backup is made of."""
    text = (env.get(SIZE_SETTING) or "").strip()
    try:
        megabytes = float(text) if text else DEFAULT_MAX_DB_MB
    except ValueError:
        megabytes = math.nan
    if not (megabytes > 0 and math.isfinite(megabytes)):
        raise BackupError(f"{SIZE_SETTING} is not a number above zero. No backup was made.")
    return megabytes, megabytes * 1024 * 1024


def check_room(db_path: Path, dest: Path, env: Mapping[str, str]) -> None:
    """Refuse, with a plain sentence, a backup that would not fit: a database
    over the size limit, or a disk without room for the copy and its archive.
    Said before anything is copied, so it ends as an ordinary "the backup
    failed" alarm and never as a program that is killed half-way."""
    megabytes, limit = max_db_bytes(env)
    size = 0
    for path in (Path(db_path), Path(str(db_path) + "-wal")):  # rows not yet moved into the main file count too
        try:
            size += path.stat().st_size
        except OSError:
            pass  # a missing database is said by the snapshot step
    if size > limit:
        raise BackupError(f"The database is {size / 1024 / 1024:.0f} MB, larger than {megabytes:g} MB, the most the"
                          f" backup step is set to handle ({SIZE_SETTING}). No backup was made. Raise that setting"
                          " together with the guard's memory limit.")
    for folder in (Path(tempfile.gettempdir()), Path(dest)):
        try:
            free = _free_bytes(folder)
        except OSError:
            continue  # cannot be asked: the backup itself will say what is wrong
        if free < ROOM_FACTOR * size:
            raise BackupError("There is not enough free disk space for a backup: twice the size of the database is"
                              " needed, in the temp folder and in the backups folder. No backup was made.")


def run_once(db_path: Path, dest: Path, env: Mapping[str, str], now: datetime, *, extras: Iterable[Path] = (),
             offsite: Callable[[Path], None] | None = None, status_file: Path | None = None,
             daily: int = 14, weekly: int = 8) -> dict:
    """Clear leftovers, key, room, backup (checked), prune, then the copy to a
    second place. Never raises an error: what went wrong is in the returned
    dict, which is also written to `status_file`. Other code reads this
    dict; its keys do not change. (A request to stop the program is not an
    error: it passes through, after the scratch copy is removed.)"""
    at = _iso(now)
    status = {"ok": False, "at": at, "last_ok_at": _last_ok_at(status_file) if status_file else None,
              "file": None, "bytes": None, "kept": 0, "error": None, "offsite": None}
    made: Path | None = None
    try:
        clear_leftovers(dest, LEFTOVER_AGE_SECONDS)
    except Exception:
        pass  # tidying up must never stand in the way of a backup
    try:
        key = key_from_env(env)
        check_room(db_path, dest, env)
        made = make_backup(db_path, dest, key, now, extras)
        status.update(ok=True, last_ok_at=at, file=made.name, bytes=made.stat().st_size)
    except BackupError as err:
        status["error"] = str(err)  # a fixed sentence: see BackupError
    except Exception as err:
        status["error"] = f"The backup failed unexpectedly ({type(err).__name__}). Nothing was written."
    if made is not None:
        try:
            prune(dest, now, daily=daily, weekly=weekly)
        except Exception as err:
            # The new backup is good, so this run stays ok; the sentence tells the owner the folder is growing.
            status["error"] = f"The backup was made, but old backups could not be cleared away ({type(err).__name__})."
    try:
        status["kept"] = len(list_backups(dest))
    except Exception:
        pass
    if made is not None and offsite is not None:
        try:
            offsite(made)
            status["offsite"] = {"ok": True, "at": at, "error": None}
        except Exception as err:
            status["offsite"] = {"ok": False, "at": at,
                                 "error": f"The copy to the second place failed ({type(err).__name__})."}
    if status_file is not None:
        try:
            _write_status(status_file, status)
        except Exception as err:
            print(f"The backup status could not be written down ({type(err).__name__}).", flush=True)
    return status


# --- the command line --------------------------------------------------------------

def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None, now: datetime | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m jarvis.backup",
                                     description="Encrypted backups of the Jarvis database. The key is read from"
                                                 " JARVIS_BACKUP_KEY or JARVIS_BUNDLE_KEY, never from the command.")
    commands = parser.add_subparsers(dest="command", required=True)
    once = commands.add_parser("once", help="make one backup now, check it, and clear away old ones")
    once.add_argument("--db", required=True, type=Path, help="the live database file")
    once.add_argument("--dest", required=True, type=Path, help="the folder backups are kept in")
    once.add_argument("--extras", nargs="*", default=[], type=Path, help="small files to take along; missing ones"
                                                                         " are skipped")
    once.add_argument("--status-file", type=Path, help="where to write down how this run went")
    listing = commands.add_parser("list", help="show the backups in a folder")
    listing.add_argument("--dest", required=True, type=Path)
    check = commands.add_parser("verify", help="open a backup and check the database inside")
    check.add_argument("--file", required=True, type=Path)
    back = commands.add_parser("restore", help="write a backup's files into a folder of your choice")
    back.add_argument("--file", required=True, type=Path)
    # No default on purpose: a restore can never land on the live database by accident.
    back.add_argument("--to", required=True, type=Path, help="the folder to write into (best: an empty one)")
    back.add_argument("--force", action="store_true", help="replace files that are already there")
    back.add_argument("--even-if-running", action="store_true",
                      help="with --force: also replace a database that shows a sign of life from the last 5 minutes")
    args = parser.parse_args(argv)
    env = os.environ if env is None else env

    if args.command == "once":
        status = run_once(args.db, args.dest, env, now or datetime.now(timezone.utc), extras=args.extras,
                          status_file=args.status_file)
        if not status["ok"]:
            print(f"Backup FAILED. {status['error']}", flush=True)
            return 1
        print(f"Backup made and checked: {status['file']} ({status['bytes']:,} bytes)."
              f" {status['kept']} backups are kept.", flush=True)
        if status["error"]:
            print(status["error"], flush=True)
        return 0
    if args.command == "list":
        backups = list_backups(args.dest)
        if not backups:
            print("No backups in that folder.", flush=True)
            return 0
        for path in backups:
            print(f"{path.name}  {path.stat().st_size:,} bytes  made {_iso(_made_at(path.name))}", flush=True)
        print(f"{len(backups)} backups, oldest first.", flush=True)
        return 0
    try:
        key = key_from_env(env)
        if args.command == "verify":
            rows = verify(args.file, key)
            print("The backup opens and its database is sound. Rows per table:", flush=True)
            for table, count in rows.items():
                print(f"  {table}: {count:,}", flush=True)
            return 0
        written = restore(args.file, key, args.to, force=args.force, even_if_running=args.even_if_running,
                          now=now)
        print(f"Restored {len(written)} files into the folder you named; the database passed its check.",
              flush=True)
        return 0
    except BackupError as err:
        print(f"{'Check' if args.command == 'verify' else 'Restore'} FAILED. {err}", flush=True)
        return 1
    except Exception as err:
        print(f"{'Check' if args.command == 'verify' else 'Restore'} FAILED unexpectedly ({type(err).__name__}).",
              flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
