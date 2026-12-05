"""
backup.py - copies of ustore.db, so a deleted or damaged database file does
not take every tally entry, stock count, closure and event with it.

Everything staff enter lives in that one file. The only other copy used to be
the encrypted vault, which is only as recent as the last `vault.py lock` plus a
git commit - days or weeks, depending on who last remembered.

    python backend/backup.py             take a backup now
    python backend/backup.py --list      list the backups
    python backend/backup.py --restore backups/ustore-20261002-230000.db

serve.py (the daily-use server) also takes one a day on its own; see
BackupSchedule.

Copies are made with SQLite's online backup API, which is safe while the
backend is running and writing - a plain file copy of a database in WAL mode
can miss everything still in the -wal file. Each copy is checked with
`PRAGMA integrity_check` before it is kept. The last KEEP copies are kept, in
backups/ at the repo root (gitignored: plain store data, like ustore.db).

A restore saves the current database as a backup first, so a restore can be
undone the same way.

Off this computer (Google Drive)
--------------------------------
backups/ is on the same disk as ustore.db, so a failed or stolen computer
takes both. Each backup is therefore also copied into Google Drive, in a
folder per day:

    My Drive / USTore Backups / 2026-12-05 / ustore-20261205-221500.db

This module never signs in to Google. It writes into the folder that
Google Drive for desktop keeps in step with Drive (shown on Windows as a
drive letter, G: by default, holding "My Drive"), and the Drive app uploads
whatever lands there. drive_dir() finds that folder; USTORE_BACKUP_DRIVE_DIR
names another one outright, or turns the copy off ("off"). Without the Drive
app, the Tally Interface's Back up now button downloads the copy for staff
to put in Google Drive by hand, then asks them to confirm it is there.

What reaches Google Drive is the checked backup copy, never the live
ustore.db: syncing a database file while the server writes to it can
upload a half-written, corrupt copy.

status() is what the reminder reads: when the newest copy off this computer
(in the Drive folder, or confirmed uploaded by hand) is older than
REMIND_AFTER_HOURS, it is due.
"""
import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "ustore.db"
BACKUP_DIR = ROOT / "backups"
KEEP = 14
PREFIX = "ustore-"

DRIVE_ENV = "USTORE_BACKUP_DRIVE_DIR"           # a folder path, or "off"
DRIVE_URL_ENV = "USTORE_BACKUP_DRIVE_URL"       # the Drive page the dashboard opens
DRIVE_FOLDER_NAME = "USTore Backups"
DRIVE_URL = "https://drive.google.com/drive/my-drive"
DRIVE_KEEP_DAYS = 30                            # day folders kept in Drive
# A day, plus the hour the server's schedule may take to notice its daily copy is due.
REMIND_AFTER_HOURS = 25
STATE_NAME = "backup-status.json"               # in backups/: downloads and confirmed uploads
_DAY_FOLDER = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class BackupError(Exception):
    pass


def _copy(src_path, dst_path):
    """SQLite online backup of src into a new file at dst, then an integrity
    check of the copy. The copy is written under a temporary name and only
    renamed into place once it checks out."""
    tmp = dst_path.with_name(dst_path.name + ".partial")
    tmp.unlink(missing_ok=True)
    src = sqlite3.connect(src_path, timeout=30)
    try:
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
            result = dst.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            dst.close()
    finally:
        src.close()
    if result != "ok":
        tmp.unlink(missing_ok=True)
        raise BackupError(f"the copy failed its integrity check ({result}); nothing was kept")
    tmp.replace(dst_path)
    return dst_path


def backups(backup_dir=BACKUP_DIR):
    """Existing backups, newest first."""
    if not backup_dir.exists():
        return []
    return sorted(backup_dir.glob(f"{PREFIX}*.db"), reverse=True)


def take(db_path=DB_PATH, backup_dir=BACKUP_DIR, keep=KEEP, label=""):
    """Back up db_path now and prune to the newest `keep`. Returns the new file."""
    if not Path(db_path).exists():
        raise BackupError(f"{db_path} does not exist - nothing to back up")
    backup_dir.mkdir(parents=True, exist_ok=True)
    name = f"{PREFIX}{datetime.now().strftime('%Y%m%d-%H%M%S')}{('-' + label) if label else ''}.db"
    path = _copy(Path(db_path), backup_dir / name)
    for old in backups(backup_dir)[keep:]:
        old.unlink(missing_ok=True)
    return path


def restore(backup_path, db_path=DB_PATH, backup_dir=BACKUP_DIR):
    """Replace the database's contents with a backup's, after backing up the
    current database (labelled "before-restore"). Returns that safety copy."""
    backup_path = Path(backup_path)
    if not backup_path.exists():
        raise BackupError(f"{backup_path} does not exist")
    check = sqlite3.connect(backup_path)
    try:
        if check.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise BackupError(f"{backup_path} failed its integrity check - not restored")
    finally:
        check.close()
    safety = take(db_path, backup_dir, keep=KEEP + 1, label="before-restore") if Path(db_path).exists() else None
    src = sqlite3.connect(backup_path)
    try:
        dst = sqlite3.connect(db_path, timeout=30)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    return safety


# ------------------------------------------------------------ Google Drive

def drive_dir(env=None):
    """The folder in Google Drive that backups are copied into, or None.

    USTORE_BACKUP_DRIVE_DIR, when set, is used as it is ("off" = no copy).
    Otherwise Google Drive for desktop is looked for on Windows: it shows My
    Drive as "<letter>:\\My Drive" (G: unless the letter was taken). The
    "USTore Backups" folder inside it is created on first use."""
    env = os.environ if env is None else env
    raw = (env.get(DRIVE_ENV) or "").strip()
    if raw.lower() in ("off", "none", "no", "0"):
        return None
    if raw:
        return Path(raw)
    if os.name != "nt":
        return None
    for letter in "GHIJKLMNOPQRSTUVWXYZDEF":
        my_drive = Path(f"{letter}:\\") / "My Drive"
        try:
            if my_drive.is_dir():
                return my_drive / DRIVE_FOLDER_NAME
        except OSError:
            continue
    return None


def drive_url(env=None):
    """The Google Drive page the dashboard opens after a backup."""
    env = os.environ if env is None else env
    return (env.get(DRIVE_URL_ENV) or "").strip() or DRIVE_URL


def copy_to_drive(backup_path, drive=None, now=None, keep_days=DRIVE_KEEP_DAYS):
    """Copy a finished backup into today's folder in Google Drive
    (<drive>/YYYY-MM-DD/<same file name>) and return the copy's path; None
    when there is no Drive folder. Written under a temporary name and renamed
    once complete, so the Drive app never uploads half a file as the backup.
    Older day folders past `keep_days` are pruned (prune_drive)."""
    drive = drive_dir() if drive is None else Path(drive)
    if drive is None:
        return None
    now = now or datetime.now()
    folder = drive / now.strftime("%Y-%m-%d")
    folder.mkdir(parents=True, exist_ok=True)
    dst = folder / Path(backup_path).name
    tmp = dst.with_name(dst.name + ".partial")
    shutil.copyfile(backup_path, tmp)
    tmp.replace(dst)
    prune_drive(drive, keep_days)
    return dst


def drive_backups(drive):
    """Backups in the Drive folder, newest first: (path, day folder name)."""
    if drive is None or not Path(drive).is_dir():
        return []
    found = []
    for day in Path(drive).iterdir():
        if day.is_dir() and _DAY_FOLDER.match(day.name):
            found += [(f, day.name) for f in day.glob(f"{PREFIX}*.db")]
    return sorted(found, key=lambda t: t[0].stat().st_mtime, reverse=True)


def prune_drive(drive, keep_days=DRIVE_KEEP_DAYS):
    """Keep the newest `keep_days` day folders. Only this module's own files
    (ustore-*.db, and leftovers of an interrupted copy) are removed, and a
    day folder only when nothing else is left in it, so a file someone put
    there by hand is never deleted. Google Drive keeps what is removed here
    in its trash for 30 days."""
    days = sorted((d for d in Path(drive).iterdir() if d.is_dir() and _DAY_FOLDER.match(d.name)),
                  key=lambda d: d.name, reverse=True)
    for old in days[keep_days:]:
        for f in list(old.glob(f"{PREFIX}*.db")) + list(old.glob(f"{PREFIX}*.db.partial")):
            f.unlink(missing_ok=True)
        try:
            old.rmdir()
        except OSError:
            pass                                # something else is in it: leave the folder


# ----------------------------------------------------- status and reminder

def _state_path(backup_dir=None):
    return Path(BACKUP_DIR if backup_dir is None else backup_dir) / STATE_NAME


def _read_state(backup_dir=None):
    try:
        return json.loads(_state_path(backup_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def record(event, backup_dir=None, when=None, **details):
    """Note when a copy was downloaded ("download") or confirmed put in Google
    Drive by hand ("confirmed_upload"), in backups/backup-status.json. Kept
    beside the backups, not in ustore.db, so restoring an older database does
    not also wind back when it was last backed up."""
    path = _state_path(backup_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    state = _read_state(backup_dir)
    state[event] = {"at": (when or datetime.now()).isoformat(timespec="seconds"), **details}
    tmp = path.with_name(path.name + ".partial")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(path)


def _iso(ts):
    return datetime.fromtimestamp(ts).isoformat(timespec="seconds") if ts is not None else None


def status(backup_dir=None, drive="auto", now=None, env=None):
    """Where the latest copies are, and whether a backup is due.

    last_offsite is the newer of the newest copy in the Drive folder and the
    last upload confirmed by hand; `due` is True when there is none, or it is
    older than REMIND_AFTER_HOURS. A download alone does not count: the file
    lands in this computer's Downloads folder until someone moves it."""
    backup_dir = Path(BACKUP_DIR if backup_dir is None else backup_dir)
    drive = drive_dir(env) if drive == "auto" else (Path(drive) if drive else None)
    now = now or datetime.now()
    local = backups(backup_dir)
    in_drive = drive_backups(drive) if drive is not None else []
    state = _read_state(backup_dir)

    drive_last = _iso(in_drive[0][0].stat().st_mtime) if in_drive else None
    confirmed = (state.get("confirmed_upload") or {}).get("at")
    offsite = max([t for t in (drive_last, confirmed) if t], default=None)
    due = offsite is None or now - datetime.fromisoformat(offsite) > timedelta(hours=REMIND_AFTER_HOURS)
    return {
        "local": {"count": len(local), "keep": KEEP,
                  "last": _iso(local[0].stat().st_mtime) if local else None},
        "drive": {"available": drive is not None, "folder": str(drive) if drive is not None else None,
                  "last": drive_last, "last_day": in_drive[0][1] if in_drive else None,
                  "keep_days": DRIVE_KEEP_DAYS, "url": drive_url(env)},
        "last_download": (state.get("download") or {}).get("at"),
        "last_confirmed_upload": confirmed,
        "last_offsite": offsite,
        "due": due,
        "remind_after_hours": REMIND_AFTER_HOURS,
    }


class BackupSchedule:
    """Takes a backup once a day while the server runs: at start-up if the
    newest backup is more than a day old (or there is none), then every
    `interval` seconds, and copies it into today's Google Drive folder when
    there is one (copy_to_drive). A failure is logged and retried at the next
    interval; it never stops the server. A Drive copy that fails leaves the
    local backup in place, and the reminder then stays on.

    `on_backup(saved, copied, error)` is called after each backup taken -
    `copied` the Drive copy or None, `error` the Drive copy's failure or None -
    so the server can list it in the Logs page (app.log_scheduled_backup)."""

    def __init__(self, interval=24 * 3600, log=print, db_path=DB_PATH, backup_dir=BACKUP_DIR,
                 drive="auto", on_backup=None):
        self.interval, self.log = interval, log
        self.db_path, self.backup_dir = db_path, backup_dir
        self.drive = drive
        self.on_backup = on_backup
        self._stop = threading.Event()

    def _due(self):
        newest = backups(self.backup_dir)
        return not newest or time.time() - newest[0].stat().st_mtime >= self.interval

    def run_once(self):
        """One check: back up if due, then copy to Google Drive. Returns the
        Drive copy's path, or None."""
        if not self._due():
            return None
        try:
            saved = take(self.db_path, self.backup_dir)
            self.log(f"backup: saved {saved.name}")
        except (BackupError, sqlite3.Error, OSError) as exc:
            self.log(f"backup: FAILED - {exc}")
            return None
        copied, error = None, None
        try:
            drive = drive_dir() if self.drive == "auto" else self.drive
            copied = copy_to_drive(saved, drive) if drive is not None else None
        except OSError as exc:
            error = str(exc)
            self.log(f"backup: Google Drive copy FAILED - {exc}")
        if copied:
            self.log(f"backup: copied to Google Drive, {copied.parent.name}/{copied.name}")
        if self.on_backup is not None:
            try:
                self.on_backup(saved, copied, error)
            except Exception as exc:          # the log line must never stop the schedule
                self.log(f"backup: could not add it to the Logs page - {exc}")
        return copied

    def _run(self):
        while not self._stop.is_set():
            self.run_once()
            self._stop.wait(min(self.interval, 3600))     # re-check hourly

    def start(self):
        threading.Thread(target=self._run, name="ustore-backup", daemon=True).start()
        return self

    def stop(self):
        self._stop.set()


def main():
    ap = argparse.ArgumentParser(description="Back up or restore ustore.db.")
    ap.add_argument("--list", action="store_true", help="list the backups")
    ap.add_argument("--restore", metavar="FILE", help="restore this backup (the current database is backed up first)")
    ap.add_argument("--status", action="store_true", help="where the latest copies are, and whether one is due")
    args = ap.parse_args()
    try:
        if args.list:
            for b in backups():
                print(f"{b.name}  {b.stat().st_size / 1e6:.1f} MB")
            return
        if args.status:
            print(json.dumps(status(), indent=2))
            return
        if args.restore:
            safety = restore(args.restore)
            print(f"Restored {args.restore}." + (f" The database before it was saved as {safety.name}." if safety else ""))
            return
        saved = take()
        print(f"Saved {saved}")
        copied = copy_to_drive(saved)
        print(f"Copied to Google Drive: {copied}" if copied else
              f"No Google Drive folder found (install Google Drive for desktop, or set {DRIVE_ENV}).")
    except BackupError as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
