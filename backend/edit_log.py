"""
edit_log.py — who changed what, from what, to what (Edit_Log, backend/db.py).

Every route in app.py that changes or removes a record already saved calls
`record()` before it commits, so the log line and the change are one
transaction: a refused or failed change leaves no line, and a saved change
cannot be missing one. Adding something new (a tally, an event, a first
stock count) is not an edit and is not logged here; its own row already
says who entered it.

Values are stored as the text the Logs page shows ("12 units, sale, 11/03/2026"),
not as raw columns: the log is a record of what the person saw change, and
must still read the same after the record it describes has been removed.

Database backups are listed here too (action 'backup'): Back up now, an
upload to Google Drive confirmed by hand, and the server's own daily backup,
which has no user (backup.BackupSchedule, serve.py).

Only the admin reads the log (GET /api/logs, app.py).
"""
from datetime import datetime

from flask import g

import auth
import db as dbmod

EDIT, REMOVE, BACKUP = "edit", "remove", "backup"
ACTIONS = (EDIT, REMOVE, BACKUP)
BACKUP_TYPE = "Database backup"

# A page of the log. The page asks for one page at a time; the cap keeps a
# hand-made request from pulling the whole table in one go.
DEFAULT_LIMIT = 50
MAX_LIMIT = 500


def admin_confirmed():
    """True when this request's change went through on the admin's password
    (app._needs_admin sets the flag), i.e. staff made it and the admin
    confirmed it."""
    return bool(g.get("admin_confirmed"))


def record(c, change_type, target, old, new, action=EDIT):
    """Add one line for a change about to be committed on `c`. Does not
    commit: the caller's commit saves the change and its line together."""
    _insert(c, auth.current_user(), int(admin_confirmed()), action, change_type, target, old, new)


def record_backup(c, target, outcome, automatic=False):
    """A database backup's line, committed at once: a backup is not part of
    any other change. `automatic`: the server's daily backup, made outside
    any request, so with no user."""
    if automatic:
        _insert(c, None, 0, BACKUP, BACKUP_TYPE, target, None, outcome)
    else:
        _insert(c, auth.current_user(), int(admin_confirmed()), BACKUP, BACKUP_TYPE, target, None, outcome)
    c.commit()


def _insert(c, username, confirmed, action, change_type, target, old, new):
    c.execute(dbmod.EDIT_LOG_DDL)                  # in case startup could not create it
    c.execute("""
        INSERT INTO Edit_Log (logged_at, username, admin_confirmed, action, change_type,
                              target, old_value, new_value)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (datetime.now().isoformat(timespec="seconds"), username,
          confirmed, action, change_type, target, _text(old), _text(new)))


def _text(value):
    if value is None:
        return None
    return str(value)


# ------------------------------------------------------- value formatting

def us_date(iso):
    """'2026-11-03' -> '11/03/2026', the date format the dashboard shows."""
    if not iso or len(str(iso)) < 10:
        return iso
    y, m, d = str(iso)[:10].split("-")
    return f"{m}/{d}/{y}"


def month(ym):
    """'2026-11' -> 'November 2026'."""
    try:
        return datetime.strptime(str(ym)[:7], "%Y-%m").strftime("%B %Y")
    except ValueError:
        return ym


def peso(value):
    if value is None:
        return "No price"
    return f"₱{value:,.2f}"


def units(n):
    return f"{n:,} unit" + ("" if n == 1 else "s")


def joined(*parts):
    """The non-empty parts, comma-separated."""
    return ", ".join(str(p) for p in parts if p not in (None, ""))


ORDER_TYPE_LABELS = {"walk_in": "walk-in", "bulk": "bulk order", "pre_order": "pre-order"}


def tally_entry(calendar_date, quantity, transaction_type, order_type=None):
    """'12 units, sale (bulk order), 11/03/2026'. Walk-in, the default, is left unsaid."""
    kind = str(transaction_type or "sale").lower()
    if order_type and order_type != "walk_in":
        kind += f" ({ORDER_TYPE_LABELS.get(order_type, order_type)})"
    return joined(units(quantity), kind, us_date(calendar_date))


# ----------------------------------------------------------------- reading

def read(c, user=None, change_type=None, action=None, q=None, date_from=None, date_to=None,
         limit=DEFAULT_LIMIT, offset=0):
    """A page of the log, newest first, with the total that matches and the
    users and change types there are to filter by."""
    c.execute(dbmod.EDIT_LOG_DDL)
    where, params = [], []
    if user:
        where.append("LOWER(username) = LOWER(?)")
        params.append(user)
    if change_type:
        where.append("change_type = ?")
        params.append(change_type)
    if action in ACTIONS:
        where.append("action = ?")
        params.append(action)
    if q:
        where.append("(target LIKE ? ESCAPE '\\' OR old_value LIKE ? ESCAPE '\\' "
                     "OR new_value LIKE ? ESCAPE '\\' OR change_type LIKE ? ESCAPE '\\')")
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        params += [like] * 4
    if date_from:
        where.append("logged_at >= ?")
        params.append(date_from)
    if date_to:
        where.append("logged_at < date(?, '+1 day')")
        params.append(date_to)
    clause = f"WHERE {' AND '.join(where)}" if where else ""

    total = c.execute(f"SELECT COUNT(*) FROM Edit_Log {clause}", params).fetchone()[0]
    entries = dbmod.rows(c, f"""
        SELECT log_id, logged_at, username, admin_confirmed, action, change_type, target,
               old_value, new_value
          FROM Edit_Log {clause}
         ORDER BY logged_at DESC, log_id DESC
         LIMIT ? OFFSET ?
    """, (*params, limit, offset))
    for e in entries:
        e["admin_confirmed"] = bool(e["admin_confirmed"])
    users = [r["username"] for r in dbmod.rows(c, """
        SELECT DISTINCT username FROM Edit_Log WHERE username IS NOT NULL ORDER BY LOWER(username)""")]
    types = [r["change_type"] for r in dbmod.rows(c, """
        SELECT DISTINCT change_type FROM Edit_Log ORDER BY change_type""")]
    return {"ok": True, "entries": entries, "total": total, "limit": limit, "offset": offset,
            "users": users, "change_types": types}
