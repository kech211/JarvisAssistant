"""Backups of the database: made while Jarvis runs, never readable without
the key, and proven restorable before they count.

  python -m jarvis.backup once --db data/jarvis.db --dest /backups
                               [--extras local/ids.json ...] [--status-file FILE]
  python -m jarvis.backup list --dest /backups
  python -m jarvis.backup verify --file /backups/jarvis-20261227-030000Z.tar.gz.enc
  python -m jarvis.backup restore --file THAT_FILE --to SOME_EMPTY_FOLDER [--force]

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
step fails.

Old backups are thinned out by `prune`: the newest of each of the last 14
days and of each of the last 8 weeks stay, and the newest backup always
stays.

A restore never has a default place to write to, and refuses a folder that
already holds a database unless told to (--force). To put a backup back on
the server: stop Jarvis first, restore into an empty folder, look at it,
then move it into place.

Nothing here prints or keeps a path, a key, or anything out of the
database: errors are fixed sentences with at most an exception's class name.
"""

from __future__ import annotations

import argparse
import binascii
import io
import json
import os
import re
import shutil
import sqlite3
import sys
import tarfile
import tempfile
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


def _encrypt(data: bytes, key: str) -> bytes:
    return _fernet(key).encrypt(data)


def _decrypt(sealed: bytes, key: str) -> bytes:
    from cryptography.fernet import InvalidToken
    fernet = _fernet(key)
    try:
        return fernet.decrypt(sealed.strip())
    except (InvalidToken, ValueError, TypeError, binascii.Error):
        raise BackupError("The backup file could not be opened: wrong key, or the file is damaged.") from None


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

def _pack(snapshot_file: Path, extras: Iterable[Path]) -> bytes:
    """One gzipped tar: the snapshot as jarvis.db, each extra file that exists as local/<name>."""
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
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", compresslevel=6) as tar:
        for name, path in members:
            info = tarfile.TarInfo(name)  # a bare entry: no owner names, no folder of this machine
            info.size, info.mtime, info.mode = path.stat().st_size, int(path.stat().st_mtime), 0o600
            with path.open("rb") as source:
                tar.addfile(info, source)
    return buffer.getvalue()


def _unpack(data: bytes, folder: Path) -> list[str]:
    """Write the files of an archive into `folder`. Only jarvis.db and
    local/<name> are accepted, so a file made by someone else cannot write
    anywhere else. Returns the names written."""
    broken = BackupError("The backup file could be opened, but what is inside is not a usable backup.")
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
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


def _read_sealed(backup_file: Path) -> bytes:
    try:
        return Path(backup_file).read_bytes()
    except OSError as err:
        raise BackupError(f"The backup file could not be read ({type(err).__name__}).") from None


def verify(backup_file: Path, key: str) -> dict[str, int]:
    """Open a backup in a scratch folder, let SQLite check its database, and
    return how many rows each table holds. Nothing readable is left behind."""
    data = _decrypt(_read_sealed(backup_file), key)
    scratch = Path(tempfile.mkdtemp(prefix="jarvis-verify-"))
    try:
        _unpack(data, scratch)
        del data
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
        sealed = _encrypt(_pack(scratch / DB_NAME, extras), key)
        shutil.rmtree(scratch, ignore_errors=True)  # the readable copy is gone before anything reaches `dest`
        dest.mkdir(mode=0o700, parents=True, exist_ok=True)
        _write_private(part, sealed)
        del sealed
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


def prune(dest: Path, now: datetime, daily: int = 14, weekly: int = 8) -> list[str]:
    """Delete the backups that are no longer needed and return their names.

    Kept: the newest backup of each of the last `daily` calendar days (UTC,
    today included) that has one; the newest backup of each of the last
    `weekly` ISO weeks (this week included); and always the newest backup of
    all. A backup dated after `now` (a clock that was wrong) is kept too.
    Files whose name is not a backup's are never touched."""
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
    for path in backups:
        if path not in keep:
            path.unlink()
            deleted.append(path.name)
    return deleted


def _week(day: date) -> tuple[int, int]:
    """The ISO week a day belongs to, as (year, week number). Weeks start on Monday."""
    year, week, _ = day.isocalendar()
    return year, week


# --- restore -------------------------------------------------------------------

def restore(backup_file: Path, key: str, target_dir: Path, force: bool = False) -> list[Path]:
    """Write the backup's database to target_dir/jarvis.db and its extra
    files to target_dir/local/. Refuses when one of those files is already
    there, unless `force`. Returns the files written.

    Never point this at the folder of a running Jarvis: stop it first."""
    target_dir = Path(target_dir)
    data = _decrypt(_read_sealed(backup_file), key)
    staging: Path | None = None
    try:
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            # Unpacked beside the final place (same disk), so that putting a file in place is one rename.
            staging = Path(tempfile.mkdtemp(prefix=".restore-", dir=str(target_dir)))
        except OSError as err:
            raise BackupError(f"The folder to restore into could not be used ({type(err).__name__}).") from None
        names = _unpack(data, staging)
        del data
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


def run_once(db_path: Path, dest: Path, env: Mapping[str, str], now: datetime, *, extras: Iterable[Path] = (),
             offsite: Callable[[Path], None] | None = None, status_file: Path | None = None,
             daily: int = 14, weekly: int = 8) -> dict:
    """Key, backup (checked), prune, then the copy to a second place. Never
    raises: what went wrong is in the returned dict, which is also written
    to `status_file`. Other code reads this dict; its keys do not change."""
    at = _iso(now)
    status = {"ok": False, "at": at, "last_ok_at": _last_ok_at(status_file) if status_file else None,
              "file": None, "bytes": None, "kept": 0, "error": None, "offsite": None}
    made: Path | None = None
    try:
        made = make_backup(db_path, dest, key_from_env(env), now, extras)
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
        written = restore(args.file, key, args.to, force=args.force)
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
