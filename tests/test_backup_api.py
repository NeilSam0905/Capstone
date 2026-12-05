"""
tests/test_backup_api.py
------------------------------------------------------------------
The Update Analytics tab's "Back up the database" card (backend/app.py
/api/backup/*, backend/backup.py), on a throwaway database:

  - Back up now needs the admin: staff are refused with `admin_required`
    and nothing is copied, until the admin's password comes with it;
  - it puts a checked copy in today's Google Drive folder when there is one,
    and returns a link that downloads that copy once, to whoever made it;
  - with no Google Drive folder, the reminder stays on until staff confirm
    they put the downloaded copy in Google Drive themselves.
  - every backup is listed in the Logs page (Edit_Log, action 'backup'):
    Back up now with who made it, a confirmed upload, and the server's
    daily backup with no user; a refused backup leaves no line.
------------------------------------------------------------------
"""
import os
import sqlite3
import sys
from datetime import date

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import app as backend  # noqa: E402
import auth  # noqa: E402
import backup  # noqa: E402
import db as dbmod  # noqa: E402

ADMIN = {auth.ADMIN_PASSWORD_HEADER: "admin123"}
TODAY = date.today().isoformat()


def make_api(tmp_path, monkeypatch, drive):
    path = tmp_path / "ustore.db"
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE Dim_Product (product_id INTEGER PRIMARY KEY, item_name TEXT, supplier_name TEXT);
        INSERT INTO Dim_Product VALUES (1, 'Lanyard', 'VL');
    """)
    c.commit()
    c.close()
    monkeypatch.setattr(dbmod, "DB_PATH", path)
    monkeypatch.setattr(dbmod, "_initialised", False)
    monkeypatch.setattr(auth, "_failures", {})
    monkeypatch.setattr(backend, "_calendar_checked", True)
    monkeypatch.setattr(backend, "_backup_links", {})
    monkeypatch.setattr(backup, "BACKUP_DIR", tmp_path / "backups")
    monkeypatch.setenv(backup.DRIVE_ENV, str(drive) if drive else "off")
    return backend.app.test_client()


@pytest.fixture
def api(tmp_path, monkeypatch):
    client = make_api(tmp_path, monkeypatch, tmp_path / "drive")
    client.drive = tmp_path / "drive"
    client.backups = tmp_path / "backups"
    return client


@pytest.fixture
def api_no_drive(tmp_path, monkeypatch):
    return make_api(tmp_path, monkeypatch, None)


def sign_in(client, user):
    with client.session_transaction() as s:
        s["user"] = user


def test_staff_need_the_admin_to_download_the_database(api):
    sign_in(api, "staff")
    r = api.post("/api/backup/now")
    body = r.get_json()
    assert r.status_code == 403 and body["admin_required"]
    assert body["action"] == "Downloading a copy of the database"
    assert not api.backups.exists() and not api.drive.exists()          # nothing copied


def test_back_up_now_saves_to_todays_drive_folder_and_downloads_once(api):
    sign_in(api, "staff")
    assert api.get("/api/backup/status").get_json()["due"]
    r = api.post("/api/backup/now", headers=ADMIN)
    body = r.get_json()
    assert r.status_code == 200 and body["ok"]
    assert body["drive"]["available"] and body["drive"]["day"] == TODAY
    assert len(list((api.drive / TODAY).glob("ustore-*.db"))) == 1
    assert not body["status"]["due"]                                    # in Drive: reminder off

    first = api.get(f"/api/backup/file?token={body['token']}")
    assert first.status_code == 200
    assert first.data.startswith(b"SQLite format 3")
    assert body["file"] in first.headers["Content-Disposition"]
    assert api.get(f"/api/backup/file?token={body['token']}").status_code == 404    # used up
    assert api.get("/api/backup/status").get_json()["last_download"] is not None


def test_the_download_link_is_only_for_whoever_made_it(api):
    sign_in(api, "admin")
    token = api.post("/api/backup/now").get_json()["token"]             # the admin: no password asked
    sign_in(api, "staff")
    assert api.get(f"/api/backup/file?token={token}").status_code == 404
    assert api.get("/api/backup/file?token=made-up").status_code == 404


def test_without_drive_the_reminder_waits_for_a_confirmed_upload(api_no_drive):
    sign_in(api_no_drive, "admin")
    body = api_no_drive.post("/api/backup/now").get_json()
    assert body["ok"] and not body["drive"]["available"]
    assert body["status"]["due"]                                        # only downloaded so far
    api_no_drive.get(f"/api/backup/file?token={body['token']}")
    assert api_no_drive.get("/api/backup/status").get_json()["due"]
    out = api_no_drive.post("/api/backup/confirm").get_json()
    assert out["ok"] and not out["status"]["due"] and out["status"]["last_confirmed_upload"]


def backup_lines(path):
    c = sqlite3.connect(path)
    try:
        return c.execute("SELECT username, admin_confirmed, action, change_type, target, new_value "
                         "FROM Edit_Log WHERE action = 'backup' ORDER BY log_id").fetchall()
    except sqlite3.OperationalError:          # no Edit_Log yet: nothing logged
        return []
    finally:
        c.close()


def test_back_up_now_is_listed_in_the_logs(api):
    sign_in(api, "staff")
    api.post("/api/backup/now")                                         # refused: no line
    assert backup_lines(dbmod.DB_PATH) == []
    body = api.post("/api/backup/now", headers=ADMIN).get_json()
    [(user, confirmed, action, kind, target, outcome)] = backup_lines(dbmod.DB_PATH)
    assert (user, confirmed, action, kind, target) == ("staff", 1, "backup", "Database backup", body["file"])
    assert f"USTore Backups › {TODAY}" in outcome

    sign_in(api, "admin")
    logs = api.get("/api/logs?action=backup").get_json()
    assert logs["total"] == 1 and logs["entries"][0]["action"] == "backup"
    assert api.get("/api/logs?action=edit").get_json()["total"] == 0


def test_a_confirmed_upload_is_listed_in_the_logs(api_no_drive):
    sign_in(api_no_drive, "admin")
    api_no_drive.post("/api/backup/now")
    api_no_drive.post("/api/backup/confirm")
    lines = backup_lines(dbmod.DB_PATH)
    assert [l[0] for l in lines] == ["admin", "admin"]
    assert "not in Google Drive yet" in lines[0][5]
    assert lines[1][4] == "Google Drive" and lines[1][5].startswith("Put in Google Drive by hand")


def test_the_daily_backup_is_listed_with_no_user(api, tmp_path):
    sched = backup.BackupSchedule(log=lambda m: None, db_path=dbmod.DB_PATH, backup_dir=api.backups,
                                  drive=api.drive, on_backup=backend.log_scheduled_backup)
    copied = sched.run_once()
    [(user, confirmed, action, kind, target, outcome)] = backup_lines(dbmod.DB_PATH)
    assert user is None and confirmed == 0 and action == "backup" and target == copied.name
    assert outcome.startswith("Daily automatic backup") and copied.parent.name in outcome
