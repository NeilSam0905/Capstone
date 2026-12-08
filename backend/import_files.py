"""
import_files.py - a file that ADDS records is imported once, not twice.

Two imports add rather than replace (panel comment, Dec 2026: "does importing
overwrite existing data or add onto the records?"):

  - the Sales Tally import: every row becomes a new sale, so the same file
    imported again would record every sale twice;
  - the inventory import as "Add to stock": every unit goes onto the stock on
    hand, so the same delivery imported again would be counted twice.

Each import of either kind is remembered here (Import_File, backend/db.py) by
a fingerprint of the rows the import read, and the same rows are refused a
second time. A "New count" import is not checked: it replaces the figures, so
importing it again changes nothing.

The fingerprint is of the CONTENT, not the file's bytes. Excel re-saves a
workbook with new internal timestamps even when not a cell changed, so a byte
hash would let the same data through twice. The flip side: a file edited
afterwards (a rejected row fixed, say) is a different file, and importing it
adds its rows again - the refusal message cannot catch that, and the import
result says how many rows went in.

"Add to stock" is checked within one month only (the month the units go
into): a standing order with the same quantities next month is a real
delivery. Sales rows carry their own dates, so the same rows are the same
sales whenever they are imported again.

A file is remembered only once something from it was saved or held under
Names to review; a file whose every row was rejected can be fixed and tried
again.
"""
import hashlib
import json
from datetime import datetime

import db as dbmod

TALLY = "tally"
INVENTORY_ADD = "inventory_add"


def fingerprint(kind, rows, scope=""):
    """A stable hash of what an import read: its kind, its scope (the month,
    for Add to stock) and its rows, in order. Cell values are compared as
    text, so 12 and 12.0, or a date and its ISO string, do not tell two
    copies of a file apart by accident of how they were read."""
    payload = json.dumps({"kind": kind, "scope": scope, "rows": rows},
                         sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def previous(c, kind, digest):
    """The earlier import of the same rows, or None."""
    c.execute(dbmod.IMPORT_FILE_DDL)                # in case startup could not create it
    row = c.execute("""
        SELECT filename, imported_at, imported_by, rows_saved, scope FROM Import_File
         WHERE kind = ? AND sha256 = ?
    """, (kind, digest)).fetchone()
    if row is None:
        return None
    return {"file": row[0], "imported_at": row[1], "imported_by": row[2],
            "rows": row[3], "scope": row[4]}


def remember(c, kind, digest, filename, user, rows_saved, scope=""):
    """Record this import, in the caller's transaction (no commit), so the
    rows and the record are saved together. Raises sqlite3.IntegrityError if
    the same rows were recorded meanwhile - two uploads of one file at the
    same moment - and the caller rolls back."""
    c.execute(dbmod.IMPORT_FILE_DDL)
    c.execute("""
        INSERT INTO Import_File (kind, sha256, scope, filename, imported_at, imported_by, rows_saved)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (kind, digest, scope, filename, datetime.now().isoformat(timespec="seconds"), user, rows_saved))


def refusal(kind, prev):
    """The reply to a second import of the same rows: 409, nothing saved."""
    when = prev["imported_at"] or ""
    try:
        at = datetime.fromisoformat(when)
        when = f"{at:%m/%d/%Y} at {at:%I:%M %p}".replace(" at 0", " at ")
    except ValueError:
        pass
    who = f" by {prev['imported_by']}" if prev["imported_by"] else ""
    what = ("its sales are already in the records; importing it again would record them twice"
            if kind == TALLY else
            "its units are already in this month's stock; importing it again would add them twice")
    error = f"This file was already imported on {when}{who}: {what}. Nothing was imported."
    if kind == INVENTORY_ADD:
        error += " To set the figures from it instead, choose New count."
    return {"ok": False, "duplicate": prev, "error": error}
