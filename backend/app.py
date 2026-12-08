"""
app.py — USTore backend (Flask + SQLite), Phase 3 of docs/PROMPT_3_BACKEND.md.

Reads and writes ../ustore.db directly (see db.py for why: it's the same
database the ETL pipeline already builds and populates - this app is not a
second seed path). Endpoint shapes match what
`UST Prototype Design/src/services/dataService.js` already consumes, per
`UST Prototype Design/BACKEND_TODO.md` - so swapping the frontend from
mocks to this API is a same-shape change, not a rewrite.

BIR compliance (see docs/PROMPT_1_FRONTEND.md / docs/PROMPT_3_BACKEND.md §1): this is
an internal inventory counting service only. No checkout, payment, customer
total, or receipt endpoint exists anywhere in this file, and none should be
added.

Run:
    pip install -r requirements.txt
    python app.py
Serves on http://127.0.0.1:5000. The frontend dev server proxies /api to
this port (see vite.config.js) so no CORS is needed in normal dev use;
flask-cors is enabled as a fallback, limited to the dashboard's own
addresses (auth.allowed_origins).

Every /api route except /api/auth/* needs a signed-in session (auth.py).
"""
import copy
import csv
import io
import math
import os
import re
import secrets
import sqlite3
import statistics
import sys
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from flask import Flask, Response, g, jsonify, request, send_file
from flask_cors import CORS

import advisory_outlook
import season_ahead
import auth
import backup
import batch_export
import batch_pdf
import catalog
import db as dbmod
import decision_rules
import edit_log
import import_files
from edit_log import ORDER_TYPE_LABELS, REMOVE, joined, peso, units, us_date, month as month_label
import pipeline
import summary_report
import validation
import whatif
import reorder_settings
import eoq_savings
import stock_add
from forecasting import error_cost, ordering   # repo root; on sys.path via whatif
import names                  # after pipeline: it needs scripts/ on sys.path
import order_types            # scripts/order_types.py
import calendar_extent        # scripts/calendar_extent.py
import tally_corrections       # scripts/tally_corrections.py
import inventory_report       # reads with scripts/Inventory Excel Converter.py
import forecast_models

app = Flask(__name__)
auth.configure(app)
# Only the dashboard may call this API from a browser, and it sends the
# session cookie, hence supports_credentials.
CORS(app, origins=auth.allowed_origins(), supports_credentials=True)

# The plain data files are gitignored; after a fresh clone or a pull they come
# from the encrypted vault/ (scripts/vault.py). Never overwrites local work.
# USTORE_SKIP_VAULT_UNLOCK=1 turns this off; the test suite sets it (conftest.py)
# so running pytest never restores files into the real working copy (QA-023).
_vault_note = None if os.environ.get("USTORE_SKIP_VAULT_UNLOCK") == "1" else pipeline.vault.ensure_unlocked()
if _vault_note:
    print(_vault_note, flush=True)

# Uploaded workbooks are archived here, so a spreadsheet imported through the
# interface lands in the same folder step0 reads its source workbooks from.
# Gitignored (real client data), and created on demand rather than assumed -
# a clean clone has no rawdata/.
RAWDATA_DIR = Path(__file__).resolve().parent.parent / "rawdata"

# An import is a whole workbook, so the JSON-sized default is far too small,
# but an unbounded upload is a trivial way to fill the disk. The store's
# inventory report carries a photo of every item and is ~185 MB (it was
# 131 MB in 2026-04), so the cap leaves room for it to keep growing.
# UST Prototype Design/src/services/dataService.js checks the same figure
# before sending: over the cap, the server closes the connection mid-upload
# and the browser reports only that it could not reach the server.
MAX_UPLOAD_MB = 256
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024


@app.errorhandler(413)
def _too_large(_exc):
    return jsonify({"ok": False, "error": f"That file is over the {MAX_UPLOAD_MB} MB upload limit."}), 413


def _safe_name(name):
    """Filenames are built from user-supplied months/dates, so strip anything
    that could climb out of RAWDATA_DIR before it reaches the filesystem."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", str(name))


def _write_rawdata(filename, payload):
    """Archive an uploaded file into rawdata/ and return the path, or None if
    it could not be written. A failed archive must never fail the import: the
    rows the user wanted loaded are the point, the copy is a side effect."""
    try:
        RAWDATA_DIR.mkdir(parents=True, exist_ok=True)
        path = RAWDATA_DIR / _safe_name(filename)
        path.write_bytes(payload)
        return str(path)
    except OSError as exc:
        app.logger.warning("could not write %s to rawdata/: %s", filename, exc)
        return None


def _norm_header(s):
    """'Units On Hand' / 'units_on_hand' / ' UNITS ON HAND ' -> 'unitsonhand'.
    The store's workbooks are hand-kept and their headers vary in case,
    spacing and punctuation; matching on letters and digits alone is what
    lets one importer read all of them."""
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _read_table(storage):
    """Read an uploaded .csv/.xlsx into (headers, rows-as-dicts).

    Raises ValueError with a message meant for the user - the interface shows
    it verbatim, so it has to say what to fix, not what went wrong internally.
    """
    name = (storage.filename or "").lower()
    raw = storage.read()
    if not raw:
        raise ValueError("The file is empty.")

    if name.endswith(".xlsx"):
        from openpyxl import load_workbook
        try:
            # read_only + data_only: we want values, not formulas, and these
            # workbooks can carry thousands of rows of embedded formatting.
            wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        except Exception as exc:                       # openpyxl raises a zoo
            raise ValueError(f"Could not read that .xlsx file ({exc}).") from exc
        ws = wb.active
        table = [list(r) for r in ws.iter_rows(values_only=True)]
    elif name.endswith(".csv"):
        for encoding in ("utf-8-sig", "utf-8", "cp1252"):
            try:
                text = raw.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        else:
            raise ValueError("Could not decode that CSV - save it as UTF-8 and retry.")
        table = [row for row in csv.reader(io.StringIO(text))]
    else:
        raise ValueError("Upload a .csv or .xlsx file.")

    table = [r for r in table if any(str(c).strip() for c in r if c is not None)]
    if not table:
        raise ValueError("The file has no rows.")

    headers = [_norm_header(h) for h in table[0]]
    rows = []
    for values in table[1:]:
        row = {}
        for i, h in enumerate(headers):
            if h:
                row[h] = values[i] if i < len(values) else None
        rows.append(row)
    return headers, rows


def _pick(row, *names):
    """First non-empty value among several accepted column spellings."""
    for n in names:
        v = row.get(_norm_header(n))
        if v is not None and str(v).strip() != "":
            return v
    return None


def _as_int(value):
    """Spreadsheet numbers arrive as 5, 5.0 or '5' depending on the cell.
    Returns None when the value is not a whole number."""
    try:
        f = float(str(value).strip().replace(",", ""))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):        # 'inf' / 'nan' parse but are not numbers (QA-016)
        return None
    return int(f) if f == int(f) else None


def _as_iso_date(value):
    """Accept a real date cell, an ISO string, or nothing. Deliberately does
    NOT accept DD/MM or MM/DD: the whole pipeline refuses ambiguous dates for
    the reason set out in the README, and an importer is exactly where a
    silently-misread date would do the most damage."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    s = str(value or "").strip()[:10]
    return s if validation.is_iso_date(s) else None


def _product_index(c):
    """name_key -> product_id, for matching a spreadsheet's item column: each
    item's own name and every sheet name the vocabulary maps onto it."""
    return names.name_index(c, VOCAB_CSV)


def _lookup(index, item):
    return index.get(names.name_matcher.name_key(item))


def _accepted_upload(storage):
    """Reject anything that is not a spreadsheet BEFORE it is archived.

    rawdata/ is a pipeline input folder - step0 globs it - so letting an
    unparseable upload land there would put junk in front of the ETL. The
    extension check therefore gates the archive, not just the parse."""
    name = (storage.filename or "").lower()
    if not (name.endswith(".csv") or name.endswith(".xlsx")):
        return "Upload a .csv or .xlsx file."
    return None


def _archive_upload(storage):
    """Keep the file exactly as uploaded, under a timestamped name so two
    imports of the same workbook do not overwrite each other."""
    storage.stream.seek(0)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return _write_rawdata(f"import_{stamp}_{storage.filename or 'upload'}",
                          storage.stream.read())


def con():
    if "con" not in g:
        g.con = dbmod.get_db()
    return g.con


def _extend_calendar(c):
    """Make sure Dim_Date runs to the end of next year (scripts/
    calendar_extent.py), so a date staff enter is never refused just because
    the calendar file stops. One MAX() when it already does. Best-effort: if
    the pipeline holds the write lock right now, the date checks downstream
    still say what is wrong, and the next request tries again."""
    try:
        if calendar_extent.extend_dim_date(c):
            c.commit()
    except Exception:                       # noqa: BLE001 - never fail a request over this
        app.logger.exception("could not extend Dim_Date")


_calendar_checked = False


@app.before_request
def _extend_calendar_once():
    """Once per server process, on its first request: covers a server that
    has been running since last year, before anything reads the calendar.
    Not at import time - the test suite imports this module."""
    global _calendar_checked
    if not _calendar_checked and request.path.startswith("/api/"):
        _calendar_checked = True
        _extend_calendar(con())


@app.teardown_appcontext
def _close_con(_exc):
    c = g.pop("con", None)
    if c is not None:
        c.close()


# ------------------------------------------------------------------- auth

# Reachable signed out: the login form needs these three.
PUBLIC_PATHS = {"/api/auth/login", "/api/auth/logout", "/api/auth/session"}


@app.before_request
def _require_login():
    """Every /api route needs a signed-in user, and every write must come from
    the dashboard's own address (see auth.origin_allowed for why CORS alone
    does not cover writes). CORS preflights pass through: they carry no
    cookie and change nothing."""
    if request.method == "OPTIONS" or not request.path.startswith("/api/"):
        return None
    if request.method not in auth.SAFE_METHODS and not auth.origin_allowed(request):
        return jsonify({"ok": False, "error": "This request did not come from the dashboard."}), 403
    if request.path in PUBLIC_PATHS:
        return None
    if not auth.current_user():
        return jsonify({"ok": False, "auth_required": True,
                        "error": "Your session has ended. Sign in again."}), 401
    return None


@app.get("/api/auth/session")
def get_session():
    user = auth.current_user()
    return jsonify({"authenticated": user is not None, "user": user})


@app.post("/api/auth/login")
def login():
    payload = request.get_json(silent=True) or {}
    addr = request.remote_addr or "?"
    wait = auth.locked_for(addr)
    if wait:
        return jsonify({"ok": False, "error": f"Too many wrong attempts. Try again in {wait} seconds."}), 429
    if not str(payload.get("username") or "").strip() or not payload.get("password"):
        return jsonify({"ok": False, "error": "Enter your username and password."}), 400
    user = auth.check_login(con(), payload.get("username"), payload.get("password"), addr)
    if user is None:
        return jsonify({"ok": False, "error": "Wrong username or password."}), 401
    auth.sign_in(user)
    return jsonify({"ok": True, "user": user})


@app.post("/api/auth/logout")
def logout():
    auth.sign_out()
    return jsonify({"ok": True})


def _needs_admin(what):
    """None when this edit may go ahead; otherwise the response refusing it.

    Changing or removing a record that already exists - a stock count, a
    closure, an event, a restock, an upcoming order, an item's name or status -
    needs the admin. The admin signed in does it directly; anyone else sends
    the admin's password in the X-Admin-Password header, which the interface
    asks for in a confirmation dialog when a write comes back `admin_required`
    (services/dataService.js). Adding a new record (a tally, a first count, a
    new closure or event) does not. Checked here, on the server, so the rule
    holds however the request is made. Wrong passwords lock the address out
    like wrong logins do (auth.check_admin_password)."""
    if auth.is_admin(auth.current_user()):
        return None
    addr = request.remote_addr or "?"
    wait = auth.locked_for(f"admin:{addr}")
    if wait:
        return jsonify({"ok": False, "error": f"Too many wrong admin passwords. Try again in {wait} seconds."}), 429
    password = request.headers.get(auth.ADMIN_PASSWORD_HEADER)
    if not password:
        return jsonify({"ok": False, "admin_required": True, "action": what,
                        "error": f"{what} needs the admin's password."}), 403
    if not auth.check_admin_password(con(), password, addr):
        return jsonify({"ok": False, "admin_required": True, "action": what,
                        "error": "That is not the admin password."}), 403
    g.admin_confirmed = True                # Edit_Log: staff's change, confirmed by the admin
    return None


@app.get("/api/logs")
def get_edit_logs():
    """The edit log (backend/edit_log.py), newest first: the admin's alone.
    Query: user, change_type, action (edit | remove | backup), q (searches the record
    and both values), from / to ('YYYY-MM-DD', inclusive), limit, offset."""
    if not auth.is_admin(auth.current_user()):
        return jsonify({"ok": False, "error": "Only the admin can view the logs."}), 403
    a = request.args
    for key in ("from", "to"):
        if a.get(key) and not validation.is_iso_date(a[key]):
            return jsonify({"ok": False, "error": f"'{key}' must be a date, YYYY-MM-DD."}), 400
    limit = _as_int(a.get("limit"))
    offset = _as_int(a.get("offset"))
    limit = edit_log.DEFAULT_LIMIT if limit is None or limit < 1 else min(limit, edit_log.MAX_LIMIT)
    offset = 0 if offset is None or offset < 0 else offset
    return jsonify(edit_log.read(
        con(), user=(a.get("user") or "").strip() or None,
        change_type=(a.get("change_type") or "").strip() or None,
        action=a.get("action"), q=(a.get("q") or "").strip() or None,
        date_from=a.get("from") or None, date_to=a.get("to") or None,
        limit=limit, offset=offset))


def _bool_flag(v):
    return request.args.get(v) in ("1", "true", "True")


def _days(n):
    """5 -> '5 days', 1 -> '1 day', for the advisory sentences."""
    return f"{n} day{'' if n == 1 else 's'}"


def _us_date(iso):
    """'2026-10-09' -> '10/09/2026', for dates baked into prose the frontend
    renders as-is. Structured date fields stay ISO - the frontend formats
    those itself (lib/format.js usDate) and anything feeding an API call or an
    <input type="date"> must remain ISO. This is only for the advisory
    `description` strings, which are sentences, not data."""
    try:
        y, m, d = str(iso).split("-")
        return f"{m}/{d}/{y}" if len(y) == 4 else str(iso)
    except (ValueError, AttributeError):
        return str(iso)


# --------------------------------------------------------------- metadata

@app.get("/api/meta")
def get_meta():
    c = con()
    products = dbmod.rows(c, "SELECT product_id, unit_price_php FROM Dim_Product")
    stats, _ = catalog.compute_stats(c)
    dim_date_span = dbmod.one(c, "SELECT MIN(calendar_date) a, MAX(calendar_date) b FROM Dim_Date")
    # The last day the published school calendar (calendar_ranges.csv) covers.
    # Dim_Date runs further (scripts/calendar_extent.py), but past this day it
    # knows no enrollment, exam week or break - staff have to log closures
    # and events themselves, which is what the Tally Interface warns about.
    academic_end = dbmod.one(
        c, "SELECT MAX(calendar_date) d FROM Dim_Date WHERE semester_id IS NOT NULL")["d"]
    sales_span = dbmod.one(c, f"""
        SELECT MIN(d.calendar_date) a, MAX(d.calendar_date) b
        FROM Fact_Sales f JOIN Dim_Date d ON d.date_id = f.date_id
        WHERE {dbmod.SALE_ONLY}
    """)
    fact_sales_rows = c.execute("SELECT COUNT(*) FROM Fact_Sales").fetchone()[0]
    total_units = c.execute(f"SELECT SUM(f.quantity_sold) FROM Fact_Sales f WHERE {dbmod.SALE_ONLY}").fetchone()[0]
    n_params = c.execute("SELECT COUNT(*) FROM Dim_Parameters").fetchone()[0]
    n_reorder = c.execute("SELECT COUNT(*) FROM Result_Prescriptive").fetchone()[0]
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    has_forecast = "Result_Forecast" in tables and c.execute(
        "SELECT COUNT(*) FROM Result_Forecast "
        "WHERE model_type IS NOT 'policy_rate'").fetchone()[0] > 0

    priced = [p for p in products if p["unit_price_php"] is not None]
    unpriced_units = sum(
        stats[p["product_id"]]["total_units"]
        for p in products
        if p["unit_price_php"] is None and p["product_id"] in stats
    )

    return jsonify({
        "generated_at": date.today().isoformat(),
        "source": "ustore.db (live)",
        "sales_span": [sales_span["a"], sales_span["b"]],
        "calendar_span": [dim_date_span["a"], dim_date_span["b"]],
        "academic_calendar_end": academic_end,
        "fact_sales_rows": fact_sales_rows,
        "total_units": total_units,
        "products": len(products),
        "products_with_sales": len(stats),
        "products_with_price": len(priced),
        "unpriced_units": unpriced_units,
        "products_with_stock": sum(1 for s in stats.values() if s["current_stock"] is not None),
        "recent_window_days": 60,
        "available": {
            "sales": True,
            "fsn": True,
            "batch_report": True,
            "forecast": bool(has_forecast),
            "reorder": n_params > 0 and n_reorder > 0,
        },
        # Only populated when the thing is actually pending. This used to be a
        # fixed string blaming a missing cmdstan build, rendered even on
        # databases that had forecasts in them. Both halves were wrong: recent
        # prophet releases ship their own cmdstan, so a missing forecast means
        # step4 has not been run (it is the long, opt-out step in the Tally
        # Interface's pipeline runner), not that it cannot be.
        "pending_reason": {
            "forecast": None if has_forecast else FORECAST_PENDING_REASON,
            "reorder": "Dim_Parameters is empty - no lead times, ordering or holding costs "
                       "have been collected yet (Block 5, the USTore site visit)."
                       if not (n_params > 0 and n_reorder > 0) else None,
        },
    })


@app.get("/api/suppliers")
def get_suppliers():
    c = con()

    # ?year=YYYY, ?month=YYYY-MM, or ?start=&end=YYYY-MM-DD — only suppliers
    # with a sale in that period, for the batch report's filter. Taken from
    # build_batch_report()'s own output rather than a query of its own, so the
    # dropdown cannot offer a supplier whose section that report would then
    # come back empty for. An unparseable period is ignored rather than
    # rejected: a filter list is not worth a failed screen.
    if request.args.get("year") or request.args.get("month") or request.args.get("start"):
        period, error = _batch_period()
        if not error:
            sold = sorted({e["supplier"] for e in build_batch_report(c, period)})
            return jsonify([catalog.ALL_SUPPLIERS, *sold])

    cat = catalog.compute_catalog(c)
    # ?forecastable=1 — only suppliers with at least one SKU the model actually
    # forecast. The Demand Forecast screen lists nothing but forecastable SKUs,
    # so offering it a supplier whose items are all unforecast leads straight
    # to an empty page.
    if _bool_flag("forecastable"):
        ids = _forecastable_ids(c)
        # An empty set means the pipeline has not produced any forecast at all.
        # That screen then falls back to every SKU with sales history, so the
        # supplier list must not narrow to nothing underneath it.
        if ids:
            cat = [p for p in cat if p["product_id"] in ids]
    return jsonify([catalog.ALL_SUPPLIERS, *sorted({p["supplier_name"] for p in cat})])


@app.get("/api/categories")
def get_categories():
    cat = catalog.compute_catalog(con())
    return jsonify([catalog.ALL_CATEGORIES, *sorted({p["category"] for p in cat})])


@app.get("/api/months")
def get_months():
    return jsonify(catalog.months_seen(con()))


# ---------------------------------------------------------------- catalog

@app.get("/api/products")
def get_products():
    c = con()
    supplier = request.args.get("supplier") or None
    category = request.args.get("category") or None
    # The topbar's date range belongs here, not only on /api/sales/monthly.
    # Every product-derived panel (total units, top sellers, category mix)
    # reads this endpoint, so without it "Last 3 Months" moved the trend line
    # and left every other figure on the page at its all-time value.
    date_range = request.args.get("dateRange") or None
    cat = catalog.compute_catalog(c, date_range,
                                  request.args.get("start"), request.args.get("end"))
    cat = [p for p in cat if catalog.matches(p, supplier, category)]
    if _bool_flag("has_history"):
        cat = [p for p in cat if p["is_active"] and p["total_units"] >= 0 and p["has_history"]]
        cat.sort(key=lambda p: p["item_name"])
    return jsonify(cat)


DATA_DIR = Path(__file__).resolve().parent.parent / "data"
VOCAB_CSV = DATA_DIR / "vocab_mapping_FINAL_v5.csv"
INVENTORY_SOURCE_CSV = DATA_DIR / "USTore_inventory_excel_long.csv"


@app.post("/api/products")
def add_product():
    """Create one new item, permanently.

    Writes to three places, because anything less does not survive:

      - `Dim_Product`, so the item is usable in this session immediately;
      - `data/vocab_mapping_FINAL_v5.csv`, the controlled vocabulary;
      - `data/USTore_inventory_excel_long.csv`, the inventory source, which is
        what `step1_apply_mapping.py` actually derives the product roster from.

    Writing to the vocabulary is a deliberate, user-directed exception to the
    rule that it is a hand-maintained file. The two CSV appends happen BEFORE
    the database insert so that a filesystem failure leaves nothing behind: a
    row in Dim_Product that no CSV backs would vanish at the next pipeline run
    and look like data loss.
    """
    payload = request.get_json(silent=True) or {}
    name = str(payload.get("item_name") or "").strip()
    category = str(payload.get("category") or "").strip() or "Uncategorised"
    supplier = str(payload.get("supplier_name") or "").strip() or None

    errors = {}
    if not name:
        errors["item_name"] = "Enter an item name."
    elif len(name) > 200:
        errors["item_name"] = "Item name is too long."

    c = con()
    if not errors and c.execute(
        "SELECT 1 FROM Dim_Product WHERE LOWER(TRIM(item_name)) = ?", (name.lower(),)
    ).fetchone():
        errors["item_name"] = "An item with that name already exists."
    if errors:
        return jsonify({"ok": False, "errors": errors}), 400

    # CSVs first: see the docstring. If these fail the item is never created,
    # rather than created in a form that the next pipeline run would erase.
    try:
        names.register_new_item(VOCAB_CSV, INVENTORY_SOURCE_CSV, name, category,
                                payload.get("unit_price_php"))
    except (OSError, StopIteration, csv.Error) as exc:
        app.logger.exception("could not register %r in the source CSVs", name)
        return jsonify({"ok": False, "errors": {
            "item_name": f"Could not write to the data files ({exc}). Item not added."
        }}), 500

    # fsn_class and lead_time_days are left NULL on purpose: step3 classifies
    # and step5a sets lead times. Guessing either here would put a number in
    # front of the prescriptive math that no rule produced.
    cur = c.execute("""
        INSERT INTO Dim_Product (item_name, category, supplier_name, entry_date, is_active, is_hvl)
        VALUES (?, ?, ?, ?, 1, 0)
    """, (name, category, supplier, date.today().isoformat()))
    c.commit()

    return jsonify({"ok": True, "product": {
        "product_id": cur.lastrowid,
        "item_name": name,
        "category": category,
        "supplier_name": supplier or catalog.UNATTRIBUTED,
    }})


def _price_on(c, product_id, sheet_price, iso_date):
    """The listed price in force on a date."""
    r = dbmod.one(c, """
        SELECT price_php FROM Item_Price_Change WHERE product_id = ? AND effective_from <= ?
        ORDER BY effective_from DESC, change_id DESC LIMIT 1
    """, (product_id, iso_date))
    return r["price_php"] if r else sheet_price


def _prices_on(c, iso_date):
    """Every item's listed price in force on a date, {product_id: price or
    None}: _price_on for the whole catalogue in one query."""
    return {r["product_id"]: r["price_php"] for r in dbmod.rows(c, """
        SELECT p.product_id,
               COALESCE((SELECT x.price_php FROM Item_Price_Change x
                         WHERE x.product_id = p.product_id AND x.effective_from <= ?
                         ORDER BY x.effective_from DESC, x.change_id DESC LIMIT 1),
                        p.unit_price_php) AS price_php
        FROM Dim_Product p
    """, (iso_date,))}


@app.get("/api/products/<int:product_id>/price")
def get_product_price(product_id):
    """An item's listed price and its history, newest first. `sheet_price` is
    the price on the store's sheets, in force until the first change."""
    c = con()
    p = dbmod.one(c, "SELECT item_name, unit_price_php FROM Dim_Product WHERE product_id = ?", (product_id,))
    if p is None:
        return jsonify({"ok": False, "error": "That item no longer exists."}), 404
    return jsonify({
        "ok": True, "product_id": product_id, "item_name": p["item_name"],
        "sheet_price": p["unit_price_php"],
        "current_price": _price_on(c, product_id, p["unit_price_php"], date.today().isoformat()),
        "changes": dbmod.rows(c, """
            SELECT change_id, effective_from, price_php, previous_php, note, changed_by, changed_at
            FROM Item_Price_Change WHERE product_id = ?
            ORDER BY effective_from DESC, change_id DESC
        """, (product_id,)),
    })


@app.post("/api/products/<int:product_id>/price")
def set_product_price(product_id):
    """Change a listed price from a date on: {price_php, effective_from?, note?}.
    `effective_from` defaults to today. Sales before it keep the price they
    sold at, in every report; a sale with its own price keeps that. Added to
    the history, never overwriting it, so a mistake is corrected by another
    change. Replacing a price is the admin's, as any edit of a saved record;
    giving an unpriced item its first price is not."""
    payload = request.get_json(silent=True) or {}
    c = con()
    p = dbmod.one(c, "SELECT item_name, unit_price_php FROM Dim_Product WHERE product_id = ?", (product_id,))
    if p is None:
        return jsonify({"ok": False, "error": "That item no longer exists."}), 404

    errors = {}
    price, problem = validation.entry_price(payload.get("price_php"))
    if problem or price is None:
        errors["price_php"] = problem or "Enter the new price."
    effective_from = str(payload.get("effective_from") or date.today().isoformat())
    if not validation.is_iso_date(effective_from):
        errors["effective_from"] = "Pick the date the price starts."
    if errors:
        return jsonify({"ok": False, "errors": errors}), 400

    previous = _price_on(c, product_id, p["unit_price_php"], effective_from)
    if previous == price:
        return jsonify({"ok": False, "errors": {"price_php": "That is already the price on that date."}}), 400
    if previous is not None:
        refused = _needs_admin("Changing a listed price")
        if refused:
            return refused

    note = str(payload.get("note") or "").strip() or None
    c.execute(dbmod.ITEM_PRICE_CHANGE_DDL)         # in case startup could not create it
    c.execute("""
        INSERT INTO Item_Price_Change
            (product_id, effective_from, price_php, previous_php, note, changed_by, changed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (product_id, effective_from, price, previous, note, auth.current_user(),
          datetime.now().isoformat(timespec="seconds")))
    if previous is not None:                       # a first price is added, not changed
        edit_log.record(c, "Listed price", p["item_name"], peso(previous),
                        joined(peso(price), f"from {us_date(effective_from)}", note))
    c.commit()
    return jsonify({"ok": True, "product_id": product_id, "price_php": price,
                    "effective_from": effective_from, "previous_php": previous})


@app.post("/api/products/<int:product_id>/rename")
def rename_product(product_id):
    """The tally sheet now calls this item something else ({"new_name"}).

    Adds the new name to the vocabulary as another name for the item, so the
    next pipeline run reads rows under it as this item: history kept, name on
    the dashboard unchanged (see names.rename)."""
    gate = _needs_admin("Renaming an item")
    if gate:
        return gate
    payload = request.get_json(silent=True) or {}
    c = con()
    try:
        result = names.rename(c, VOCAB_CSV, product_id, payload.get("new_name"))
    except names.ReviewError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status
    except (OSError, StopIteration, csv.Error) as exc:
        app.logger.exception("could not write the vocabulary for a rename")
        return jsonify({"ok": False, "error": f"Could not write to the vocabulary ({exc})."}), 500
    # names.rename commits itself (the vocabulary row is already written by
    # then), so the line follows in its own commit.
    edit_log.record(c, "Item name on the tally sheet", result["item_name"],
                    result["item_name"], result["new_name"])
    c.commit()
    return jsonify({"ok": True, **result})


@app.get("/api/names/review")
def get_name_review():
    """Item names the vocabulary does not know yet, from the tally sheets
    (provisional items, step1) and from imported files (held rows), with a
    suggestion where name_matcher has one. See backend/names.py."""
    try:
        return jsonify(names.review_list(con(), VOCAB_CSV))
    except OSError as exc:
        return jsonify({"ok": False, "error": f"Could not read the vocabulary ({exc})."}), 500


@app.post("/api/names/review")
def settle_name():
    """Settle one name: {"raw_name", "action": "same" | "new" | "discard",
    "product_id" (same), "category"/"supplier_name" (new, import-only)}.
    Appends one row to the vocabulary; see names.settle."""
    payload = request.get_json(silent=True) or {}
    try:
        result = names.settle(con(), VOCAB_CSV, INVENTORY_SOURCE_CSV,
                              payload.get("raw_name"), payload.get("action"),
                              product_id=payload.get("product_id"),
                              category=payload.get("category"),
                              supplier_name=payload.get("supplier_name"))
    except names.ReviewError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status
    except (OSError, StopIteration, csv.Error) as exc:
        app.logger.exception("could not write the vocabulary for a name review")
        return jsonify({"ok": False, "error": f"Could not write to the data files ({exc})."}), 500
    return jsonify({"ok": True, **result})


@app.put("/api/products/<int:product_id>/status")
def set_product_status(product_id):
    """Mark an item discontinued, or back in stock ({"discontinued": bool}).

    Stored in Product_Status by item name (see backend/db.py for why), so it
    survives a pipeline run. A discontinued item leaves the tally item
    pickers; its history, counts and stock figures are untouched."""
    gate = _needs_admin("Changing an item's status")
    if gate:
        return gate
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload.get("discontinued"), bool):
        return jsonify({"ok": False, "error": "Send discontinued: true or false."}), 400
    c = con()
    product = dbmod.one(c, "SELECT item_name FROM Dim_Product WHERE product_id = ?", (product_id,))
    if not product:
        return jsonify({"ok": False, "error": "No such item."}), 404
    c.execute(dbmod.PRODUCT_STATUS_DDL)   # in case startup could not create it
    was = dbmod.one(c, "SELECT discontinued FROM Product_Status WHERE item_name = ?",
                    (product["item_name"],))
    was_discontinued = bool(was and was["discontinued"])
    if was_discontinued != payload["discontinued"]:
        status = {False: "In stock", True: "Discontinued"}
        edit_log.record(c, "Item status", product["item_name"],
                        status[was_discontinued], status[payload["discontinued"]])
    c.execute("""
        INSERT INTO Product_Status (item_name, discontinued, changed_at) VALUES (?, ?, ?)
        ON CONFLICT (item_name) DO UPDATE SET
            discontinued = excluded.discontinued, changed_at = excluded.changed_at
    """, (product["item_name"], int(payload["discontinued"]),
          datetime.now().isoformat(timespec="seconds")))
    c.commit()
    return jsonify({"ok": True, "product_id": product_id, "item_name": product["item_name"],
                    "discontinued": payload["discontinued"]})


@app.get("/api/products/<int:product_id>/history")
def get_product_history(product_id):
    c = con()
    if not dbmod.one(c, "SELECT 1 FROM Dim_Product WHERE product_id = ?", (product_id,)):
        return jsonify({"ok": False, "error": "No such item."}), 404      # as /movement does
    rows = dbmod.rows(c, f"""
        SELECT substr(d.calendar_date, 1, 7) AS month,
               SUM(f.quantity_sold) AS units, COUNT(DISTINCT f.date_id) AS tally_days
        FROM Fact_Sales f JOIN Dim_Date d ON d.date_id = f.date_id
        WHERE f.product_id = ? AND {dbmod.SALE_ONLY}
        GROUP BY 1 ORDER BY 1
    """, (product_id,))
    return jsonify(rows)


@app.get("/api/products/<int:product_id>/movement")
def get_product_movement(product_id):
    """Whether one item moves: its units sold in EVERY month the store tallied
    sales (a month it sold none is a 0, not missing - /history leaves those
    out, which is all of them for a non-moving item), and every inventory count
    of it. The advisories open this when an item is clicked, so "no sales,
    stock still on the shelf" is shown, not only said."""
    c = con()
    product = dbmod.one(c, """
        SELECT product_id, item_name, fsn_class, category,
               COALESCE(supplier_name, ?) AS supplier_name
          FROM Dim_Product WHERE product_id = ?
    """, (catalog.UNATTRIBUTED, product_id))
    if not product:
        return jsonify({"error": f"No product {product_id}."}), 404
    tallied = [r["month"] for r in dbmod.rows(c, f"""
        SELECT DISTINCT substr(d.calendar_date, 1, 7) AS month
          FROM Fact_Sales f JOIN Dim_Date d ON d.date_id = f.date_id
         WHERE {dbmod.SALE_ONLY} AND f.quantity_sold > 0
         ORDER BY 1
    """)]
    sold = {r["month"]: r for r in dbmod.rows(c, f"""
        SELECT substr(d.calendar_date, 1, 7) AS month, SUM(f.quantity_sold) AS units,
               MAX(d.calendar_date) AS last_day
          FROM Fact_Sales f JOIN Dim_Date d ON d.date_id = f.date_id
         WHERE f.product_id = ? AND {dbmod.SALE_ONLY} AND f.quantity_sold > 0
         GROUP BY 1
    """, (product_id,))}
    # The months with a rush in them (enrollment, the first two weeks of the
    # first term), so the chart can show whether the item sells to the
    # seasons - the reorder side's history (the adviser, Nov 2026).
    busy = {}
    for kind, runs in season_ahead.busy_runs(c).items():
        for s, e in runs:
            for m in {s[:7], e[:7]}:
                busy.setdefault(m, kind)
    months = [{"month": m, "units": sold[m]["units"] if m in sold else 0, "busy": busy.get(m)}
              for m in tallied]
    return jsonify({
        **product,
        "months": months,
        "total_units": sum(m["units"] for m in months),
        "months_sold": sum(1 for m in months if m["units"] > 0),
        "last_sale": max((r["last_day"] for r in sold.values()), default=None),
        "stock": catalog.stock_history(c, product_id, product["item_name"]),
    })


# ------------------------------------------------------------------ sales

@app.get("/api/sales/monthly")
def get_monthly_units():
    c = con()
    cat = catalog.compute_catalog(c)
    supplier = request.args.get("supplier") or None
    category = request.args.get("category") or None
    date_range = request.args.get("dateRange") or None
    start, end = request.args.get("start"), request.args.get("end")
    keep = {p["product_id"] for p in cat if catalog.matches(p, supplier, category)}
    price_by_id = {p["product_id"]: p["unit_price_php"] for p in cat}
    months = catalog.months_seen(c)

    monthly = dbmod.rows(c, f"""
        SELECT f.product_id, substr(d.calendar_date, 1, 7) AS month, SUM(f.quantity_sold) AS units,
               {dbmod.ENTRY_UNITS} AS entry_units, {dbmod.ENTRY_PHP} AS entry_php
        FROM Fact_Sales f JOIN Dim_Date d ON d.date_id = f.date_id
        WHERE {dbmod.SALE_ONLY}
        GROUP BY 1, 2
    """)
    by_month = {}
    for row in monthly:
        if row["product_id"] not in keep or not catalog.in_range(row["month"], date_range, months, start, end):
            continue
        acc = by_month.setdefault(row["month"], {"month": row["month"], "units": 0, "revenue": 0.0, "priced_units": 0})
        acc["units"] += row["units"]
        php = dbmod.pesos(row["units"], price_by_id.get(row["product_id"]), row["entry_units"], row["entry_php"])
        if php is not None:
            acc["revenue"] += php
            acc["priced_units"] += row["units"]
    return jsonify(sorted(by_month.values(), key=lambda a: a["month"]))


# How many trailing days of daily sales the Overview's performance line shows,
# and the window its top earners are ranked over.
PERFORMANCE_DAILY_DAYS = 90
TOP_EARNER_WINDOW_DAYS = 365
# The Top Sellers card's own Period filter (?top_range=). Trailing days back
# from the last tallied sale, like the default window; "This Month" is the
# latest tallied month and "All Time" has no start (handled in the route).
TOP_EARNER_RANGES = {"This Month": None, "Last 3 Months": 91, "Last 6 Months": 183,
                     "Last 12 Months": TOP_EARNER_WINDOW_DAYS, "All Time": None}
# What `top.range` says when ?top_from= / ?top_to= set the window instead.
TOP_CUSTOM_RANGE = "Custom Range"
TOP_EARNER_SHARE = 0.80          # list items down to this share of sales
SMALL_SELLER_UNITS = 10          # "sold this many or fewer" = negligible
STOPPED_MIN_UNITS = 5            # sold this many last month, none this month
CATEGORY_DRIVERS = 2             # items named behind each category's change


def _month_before(month, years=0, months=1):
    y, m = int(month[:4]) - years, int(month[5:7]) - months
    while m < 1:
        y, m = y - 1, m + 12
    return f"{y:04d}-{m:02d}"


def _month_end(month):
    """'2026-02' -> date(2026, 2, 28)."""
    y, m = int(month[:4]), int(month[5:7])
    return date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)


@app.get("/api/overview/performance")
def get_overview_performance():
    """The Overview's story in pesos: how the store is doing, and which
    products drive the sales.

    Summed here from Fact_Sales x Dim_Product's unit price (unpriced items left
    out; `priced_unit_share` says how much that is).

    Every date is anchored on the last day any sale was tallied, store-wide,
    not on today: the latest month is the latest TALLIED month, and a filter
    cannot move it. Supplier / category narrow the sums.

    `by_category` splits the latest and previous months by category, so the
    Overview can say where sales moved rather than only that they did, and
    names the items that moved each one most. `stopped_selling` lists the
    items that sold last month and not once this month: one that suddenly
    stops has often run out, so they are the ones to check first.

    `?compare=YYYY-MM` puts any earlier tallied month in place of "the month
    before" for all of that (the adviser, Nov 2026: compare a chosen month
    with the current one). `compare_months` lists the months it can be, and
    each month figure carries `days`, the days it has sales on, since months
    were tallied on very different numbers of days.

    `?month=YYYY-MM` moves the other side too: any tallied month in place of
    the latest one, so the topbar's month comparator can set both months (the
    adviser, Nov 2026). `latest_month` then carries that month's figure,
    `compare_months` the tallied months before it, and the default compare is
    the month before it. `months` lists every tallied month it can be, newest
    first; `latest_tallied_month` stays the latest one whatever is chosen.

    Top Sellers' window is `?top_range=` (one of TOP_EARNER_RANGES) or
    `?top_from=YYYY-MM&top_to=YYYY-MM`, whole months inclusive, which takes
    precedence (the adviser, Nov 2026: a chosen range or month, not only the
    presets; one month is top_from = top_to)."""
    top_range = request.args.get("top_range") or "Last 12 Months"
    if top_range not in TOP_EARNER_RANGES:
        return jsonify({"available": False, "reason": f"Unknown period {top_range!r}."}), 400
    top_from, top_to = request.args.get("top_from"), request.args.get("top_to")
    if top_from or top_to:
        if not (catalog._month_or_none(top_from) and catalog._month_or_none(top_to)):
            return jsonify({"available": False,
                            "reason": "Give both top_from and top_to as YYYY-MM."}), 400
        if top_from > top_to:
            return jsonify({"available": False,
                            "reason": f"{top_from} is after {top_to}."}), 400
        top_range = TOP_CUSTOM_RANGE
    compare = request.args.get("compare") or None
    chosen_month = request.args.get("month") or None
    c = con()
    cat = catalog.compute_catalog(c)
    supplier = request.args.get("supplier") or None
    category = request.args.get("category") or None
    by_id = {p["product_id"]: p for p in cat}
    keep = {p["product_id"] for p in cat if catalog.matches(p, supplier, category)}

    rows = dbmod.rows(c, f"""
        SELECT f.product_id, d.calendar_date AS day, SUM(f.quantity_sold) AS units,
               {dbmod.ENTRY_UNITS} AS entry_units, {dbmod.ENTRY_PHP} AS entry_php
        FROM Fact_Sales f JOIN Dim_Date d ON d.date_id = f.date_id
        WHERE {dbmod.SALE_ONLY} AND f.quantity_sold > 0
        GROUP BY 1, 2
    """)
    if not rows:
        return jsonify({"available": False, "reason": "No sales have been tallied yet."})
    history_end = max(r["day"] for r in rows)
    end = date.fromisoformat(history_end)
    daily_start = (end - timedelta(days=PERFORMANCE_DAILY_DAYS - 1)).isoformat()
    latest = history_end[:7]
    window_end = history_end
    if top_range == TOP_CUSTOM_RANGE:
        window_start = f"{top_from}-01"
        window_end = min(history_end, _month_end(top_to).isoformat())
    elif top_range == "This Month":
        window_start = f"{latest}-01"
    elif top_range == "All Time":
        window_start = min(r["day"] for r in rows)
    else:
        window_start = (end - timedelta(days=TOP_EARNER_RANGES[top_range] - 1)).isoformat()
    # Store-wide, so the lists do not change with the supplier or category.
    tallied_months = sorted({r["day"][:7] for r in rows}, reverse=True)
    if chosen_month is not None and chosen_month not in tallied_months:
        return jsonify({"available": False,
                        "reason": f"No tallied month {chosen_month!r} to compare."}), 400
    current = chosen_month or latest
    compare_months = [m for m in tallied_months if m < current]
    if compare is not None and compare not in compare_months:
        return jsonify({"available": False,
                        "reason": f"No tallied month {compare!r} before {current} to compare with."}), 400
    previous = compare or _month_before(current)

    daily, monthly, items, by_category, by_item = {}, {}, {}, {}, {}
    units_all = units_priced = 0
    for r in rows:
        pid = r["product_id"]
        if pid not in keep:
            continue
        php = dbmod.pesos(r["units"], (by_id.get(pid) or {}).get("unit_price_php"),
                          r["entry_units"], r["entry_php"])
        month = r["day"][:7]
        m = monthly.setdefault(month, {"month": month, "php": 0.0, "units": 0, "days": set()})
        m["units"] += r["units"]
        m["days"].add(r["day"])
        if month in (current, previous):
            bi = by_item.setdefault(pid, {"units": 0, "previous_units": 0, "php": 0.0, "previous_php": 0.0})
            bi["units" if month == current else "previous_units"] += r["units"]
        in_window = window_start <= r["day"] <= window_end
        if in_window:
            units_all += r["units"]
        if php is None:
            continue
        m["php"] += php
        if month in (current, previous):
            name = (by_id.get(pid) or {}).get("category") or "Uncategorised"
            bc = by_category.setdefault(name, {"category": name, "php": 0.0, "previous_php": 0.0})
            bc["php" if month == current else "previous_php"] += php
            by_item[pid]["php" if month == current else "previous_php"] += php
        if r["day"] >= daily_start:
            daily[r["day"]] = daily.get(r["day"], 0.0) + php
        if in_window:
            units_priced += r["units"]
            it = items.setdefault(pid, {"php": 0.0, "units": 0})
            it["php"] += php
            it["units"] += r["units"]

    def month_figure(mo):
        m = monthly.get(mo)
        return None if not m else {"month": mo, "php": round(m["php"], 2), "units": m["units"],
                                   "days": len(m["days"])}

    # The latest month is complete only if the tallies run to its last day.
    month_end = _month_end(latest)
    days = [(end - timedelta(days=i)).isoformat() for i in range(PERFORMANCE_DAILY_DAYS - 1, -1, -1)]

    ranked = sorted(items.items(), key=lambda kv: -kv[1]["php"])
    total = sum(v["php"] for _, v in ranked) or 0.0
    top, cum = [], 0.0
    for pid, v in ranked:
        cum += v["php"]
        p = by_id.get(pid, {})
        top.append({
            "product_id": pid, "item_name": p.get("item_name"), "category": p.get("category"),
            "supplier_name": p.get("supplier_name"), "fsn_class": p.get("fsn_class"),
            "units": v["units"], "php": round(v["php"], 2),
            "share": v["php"] / total if total else 0.0, "cum_share": cum / total if total else 0.0,
        })
    n_for_share = next((i + 1 for i, t in enumerate(top) if t["cum_share"] >= TOP_EARNER_SHARE), len(top))
    small = [t for t in top if t["units"] <= SMALL_SELLER_UNITS]

    def category_of(pid):
        return (by_id.get(pid) or {}).get("category") or "Uncategorised"

    def drivers(category, diff):
        """The items that moved `category` furthest the way it moved."""
        moved = [(pid, v["php"] - v["previous_php"]) for pid, v in by_item.items()
                 if category_of(pid) == category]
        moved = sorted((t for t in moved if t[1] * diff > 0), key=lambda t: -abs(t[1]))
        return [{"item_name": by_id[pid]["item_name"], "diff": round(d, 2)}
                for pid, d in moved[:CATEGORY_DRIVERS]]

    stopped = sorted(
        ({"product_id": pid, "item_name": by_id[pid]["item_name"], "category": category_of(pid),
          "previous_units": v["previous_units"], "previous_php": round(v["previous_php"], 2)}
         for pid, v in by_item.items()
         if v["previous_units"] >= STOPPED_MIN_UNITS and v["units"] == 0),
        key=lambda s: (-s["previous_php"], -s["previous_units"]))

    return jsonify({
        "available": True,
        "history_end": history_end,
        "latest_month": month_figure(current),
        # A month before the latest tallied one is over, so it is complete.
        "latest_month_complete": current != latest or end == month_end,
        "latest_tallied_month": latest,
        "months": tallied_months,
        "previous_month": month_figure(previous),
        "compare_month": previous,
        "default_compare_month": _month_before(current),
        "compare_months": compare_months,
        "same_month_last_year": month_figure(_month_before(latest, years=1, months=0)),
        "by_category": sorted(
            ({"category": v["category"], "php": round(v["php"], 2),
              "previous_php": round(v["previous_php"], 2),
              "drivers": drivers(v["category"], v["php"] - v["previous_php"])}
             for v in by_category.values()),
            key=lambda v: -v["php"]),
        "stopped_selling": {"min_units": STOPPED_MIN_UNITS, "items": stopped},
        "daily": [{"date": d, "php": round(daily.get(d, 0.0), 2)} for d in days],
        "priced_unit_share": units_priced / units_all if units_all else None,
        "top": {
            "window_start": window_start, "window_end": window_end, "range": top_range,
            "total_php": round(total, 2), "n_selling": len(top),
            "n_for_share": n_for_share, "share": TOP_EARNER_SHARE,
            "top10_share": top[min(10, len(top)) - 1]["cum_share"] if top else 0.0,
            # Every item that sold, not only the top: the Overview ranks the
            # same list by units as well as pesos, and lists it in full.
            "items": top,
        },
        "small_sellers": {
            "max_units": SMALL_SELLER_UNITS, "count": len(small),
            "share": sum(t["php"] for t in small) / total if total else 0.0,
        },
    })


# A batch report covers a year, a month, one day or one week. A span of days
# stops at a month: its grid has a column per day, and past a month it no
# longer fits a page at a readable size. A year's grid has a column per month.
BATCH_MAX_DAYS = 31
YEAR_RE = re.compile(r"^\d{4}$")


def _batch_period():
    """The report period the request asks for, as (period, error).

    ?year=YYYY is a year; ?month=YYYY-MM a month; ?start=&end=YYYY-MM-DD a
    span of days (one day is start == end, a week seven days). The
    period is what batch_pdf.period_span() and the renderers take: the year
    or month string, or the (start, end) pair."""
    start, end = request.args.get("start"), request.args.get("end")
    if start or end:
        try:
            if not (validation.ISO_DATE_RE.match(start or "") and validation.ISO_DATE_RE.match(end or "")):
                raise ValueError
            first, last = date.fromisoformat(start), date.fromisoformat(end)
        except ValueError:
            return None, "start= and end= must both be dates, YYYY-MM-DD."
        if last < first:
            return None, "end= is before start=."
        if (last - first).days >= BATCH_MAX_DAYS:
            return None, f"A batch report covers at most {BATCH_MAX_DAYS} days; use month= for a month."
        return (start, end), None
    year = request.args.get("year")
    if year is not None:
        if not YEAR_RE.match(year):
            return None, "year= must be a year, YYYY."
        return year, None
    month = request.args.get("month")
    if not month or not validation.ISO_MONTH_RE.match(month):
        return None, "year=YYYY, month=YYYY-MM, or start= and end=YYYY-MM-DD, is required."
    return month, None


def _period_error(message):
    return jsonify({"ok": False, "errors": {"period": message}}), 400


def build_batch_report(c, period, only_supplier=None):
    """The period's sales grouped by supplier — the shared body of both
    /api/reports/batch (JSON, for the screen) and /api/reports/batch.pdf
    (the document Purchasing and Finance actually receive). Neither may
    compute this differently from the other. `period` is a month
    ('YYYY-MM'), a year ('YYYY') or a (start, end) span of days; see
    _batch_period().

    `only_supplier` narrows the report to that supplier's section. It is applied
    here, in the shared body, rather than on the screen: a filter that trimmed
    the table but not the PDF/CSV/XLSX beside it would hand someone an export
    that disagrees with what they were looking at when they clicked."""
    cat = catalog.compute_catalog(c)
    product_by_id = {p["product_id"]: p for p in cat}

    totals = dbmod.rows(c, f"""
        SELECT f.product_id, SUM(f.quantity_sold) AS units,
               {dbmod.ENTRY_UNITS} AS entry_units, {dbmod.ENTRY_PHP} AS entry_php,
               {dbmod.ENTRY_PRICES} AS entry_prices
        FROM Fact_Sales f JOIN Dim_Date d ON d.date_id = f.date_id
        WHERE d.calendar_date BETWEEN ? AND ? AND {dbmod.SALE_ONLY}
        GROUP BY 1
    """, batch_pdf.period_span(period))

    by_supplier = {}
    for row in totals:
        if row["units"] <= 0:
            continue
        p = product_by_id.get(row["product_id"])
        if not p:
            continue
        supplier = p["supplier_name"] or catalog.UNATTRIBUTED
        entry = by_supplier.setdefault(supplier, {
            "supplier": supplier, "items": [], "total_units": 0, "subtotal": 0.0, "unpriced_units": 0,
        })
        line_total = dbmod.pesos(row["units"], p["unit_price_php"], row["entry_units"], row["entry_php"])
        # Not all at the sheet price: the line shows what the units averaged,
        # so its price and total still agree, and the renderers use line_total.
        mixed = row["entry_units"] > 0
        priced_units = row["units"] if p["unit_price_php"] is not None else row["entry_units"]
        entry["items"].append({
            # product_id travels with the line so the XLSX renderer can join
            # each row to its per-date quantities. Two suppliers can carry the
            # same item_name, so the name is not a key.
            "product_id": row["product_id"],
            "item_name": p["item_name"],
            "quantity": row["units"],
            "unit_price_php": round(line_total / priced_units, 2) if mixed else p["unit_price_php"],
            "line_total": line_total,
            "sale_prices": mixed,
            # More than one price in the period, so that price is an average.
            "avg_price": mixed and (row["entry_units"] < row["units"] or row["entry_prices"] > 1),
        })
        entry["total_units"] += row["units"]
        if line_total is not None:
            entry["subtotal"] += line_total
        entry["unpriced_units"] += row["units"] - (priced_units if line_total is not None else 0)

    out = []
    for entry in by_supplier.values():
        # Named `only_supplier`, not `supplier`: the loop above binds `supplier`
        # to each row's own supplier, so a parameter of that name is shadowed
        # by the time this runs and every section but the last one's is dropped.
        if (only_supplier and only_supplier != catalog.ALL_SUPPLIERS
                and entry["supplier"] != only_supplier):
            continue
        entry["items"].sort(key=lambda i: i["quantity"], reverse=True)
        out.append(entry)
    out.sort(key=lambda e: e["subtotal"], reverse=True)
    return out


def build_batch_daily(c, period):
    """The period laid out day by day, for the TBS-shaped .xlsx export.

    `build_batch_report` aggregates each item to a period total, which is
    what the screen, the PDF and the CSV show. The store's own TBS workbook
    is a grid instead - one column per calendar day - so this returns the
    same Fact_Sales rows at day resolution. The two cannot disagree: the
    row totals are SUM() formulas over these columns, and both read the
    same table.

    Dates come from Dim_Date rather than from Python's calendar so the
    column set is the pipeline's own calendar, including the closure flags
    the Tally Interface writes.
    """
    days = dbmod.rows(c, """
        SELECT calendar_date, is_store_closed, is_event_day,
               is_enrollment_period, is_exam_week, is_sem_break
        FROM Dim_Date
        WHERE calendar_date BETWEEN ? AND ?
        ORDER BY calendar_date
    """, batch_pdf.period_span(period))

    qty_rows = dbmod.rows(c, f"""
        SELECT f.product_id, d.calendar_date AS day, SUM(f.quantity_sold) AS units
        FROM Fact_Sales f JOIN Dim_Date d ON d.date_id = f.date_id
        WHERE d.calendar_date BETWEEN ? AND ? AND {dbmod.SALE_ONLY}
        GROUP BY 1, 2
        HAVING SUM(f.quantity_sold) > 0
    """, batch_pdf.period_span(period))

    by_product = {}
    for row in qty_rows:
        by_product.setdefault(row["product_id"], {})[row["day"]] = row["units"]

    # One mark per day, so the export can shade the date columns the way the
    # store colour-codes theirs. First match wins: a closed day is a closed
    # day whatever else the calendar says about it, and an event during
    # enrollment is read as the event. These are exactly the Dim_Date
    # regressors the forecast is fitted on (see step4_forecast_model.py), so
    # the sheet shows the same calendar the model sees.
    MARKS = (("is_store_closed", "closed"), ("is_event_day", "event"),
             ("is_enrollment_period", "enrollment"), ("is_exam_week", "exam"),
             ("is_sem_break", "break"))

    def mark(day):
        for column, name in MARKS:
            if day[column]:
                return name
        return None

    marks = {d["calendar_date"]: mark(d) for d in days}
    columns = [d["calendar_date"] for d in days]

    # A year is laid out a column per month, each the month's total. The
    # marks stay per day: no month column is shaded, and the legend still
    # counts the year's closed, event and exam days.
    if batch_pdf.is_year(period):
        columns = [f"{period}-{m:02d}" for m in range(1, 13)]
        for product, per_day in by_product.items():
            per_month = {}
            for day, units in per_day.items():
                per_month[day[:7]] = per_month.get(day[:7], 0) + units
            by_product[product] = per_month

    return {
        "dates": columns,
        "marks": {d: m for d, m in marks.items() if m},
        "quantities": by_product,
        # The store writes this in the legend block as "N DAYS". It counts
        # days that actually sold, not days the store was open - an open day
        # with no recorded sale is not a selling day on their sheet either.
        "selling_days": len({r["day"] for r in qty_rows}),
    }


@app.get("/api/reports/batch")
def get_batch_report():
    period, error = _batch_period()
    if error:
        return _period_error(error)
    return jsonify(build_batch_report(con(), period, request.args.get("supplier") or None))


@app.get("/api/reports/batch.pdf")
def get_batch_report_pdf():
    """The batch sales report as a real PDF file.

    Rendered server-side with **fpdf2**, chosen because it is pure Python with
    no system libraries behind it. This is what previously blocked the feature:
    weasyprint needs GTK/Pango/Cairo installed separately on Windows, and
    reportlab pulls a C extension - neither is something a store's machine
    should have to acquire to print a monthly report. fpdf2 installs from a
    plain wheel and was already present in this environment.

    `?inline=1` serves it for viewing in the browser (the Print Preview
    button); the default is a download (Export as PDF).
    """
    period, error = _batch_period()
    if error:
        return _period_error(error)

    c = con()
    report = build_batch_report(c, period, request.args.get("supplier") or None)
    pdf_bytes = batch_pdf.render(report, period, build_batch_daily(c, period))

    disposition = "inline" if _bool_flag("inline") else "attachment"
    filename = f"USTore_Batch_Sales_Report_{batch_pdf.period_slug(period)}.pdf"
    return Response(pdf_bytes, mimetype="application/pdf", headers={
        "Content-Disposition": f'{disposition}; filename="{filename}"',
        "Content-Length": str(len(pdf_bytes)),
    })


@app.get("/api/reports/batch.csv")
def get_batch_report_csv():
    """The batch sales report as CSV, in the same row shape as the store's
    own TBS workbooks (see batch_export.py). Same build_batch_report() body
    as the PDF and the screen - never a different number."""
    period, error = _batch_period()
    if error:
        return _period_error(error)

    report = build_batch_report(con(), period, request.args.get("supplier") or None)
    csv_bytes = batch_export.render_csv(report, period)
    filename = f"USTore_Batch_Sales_Report_{batch_pdf.period_slug(period)}.csv"
    return Response(csv_bytes, mimetype="text/csv", headers={
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Content-Length": str(len(csv_bytes)),
    })


@app.get("/api/reports/batch.xlsx")
def get_batch_report_xlsx():
    """The batch sales report as an .xlsx workbook, laid out as the store's
    own TBS sheet: supplier blocks, one column per calendar day, TOTAL
    QUANTITY / ITEM PRICE / FOR REMITTANCE. Same build_batch_report() body
    as the CSV, PDF and screen, plus build_batch_daily() for the grid."""
    period, error = _batch_period()
    if error:
        return _period_error(error)

    c = con()
    report = build_batch_report(c, period, request.args.get("supplier") or None)
    xlsx_bytes = batch_export.render_xlsx(report, period, build_batch_daily(c, period))
    filename = f"USTore_Batch_Sales_Report_{batch_pdf.period_slug(period)}.xlsx"
    return Response(xlsx_bytes,
                    mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={
                        "Content-Disposition": f'attachment; filename="{filename}"',
                        "Content-Length": str(len(xlsx_bytes)),
                    })


# --------------------------------------------------------- summary report
#
# An academic year, term or quarter on a page or two, with the store's sales
# goal, for the people the store reports to (summary_report.py).

def _summary_period(c, args):
    """The period ?kind=&key= names, as (period, error response)."""
    kind, key = args.get("kind"), args.get("key")
    if kind not in summary_report.KINDS or not key:
        return None, _period_error("kind= (year, term or quarter) and key= are required.")
    period = summary_report.find(c, kind, str(key))
    if not period:
        return None, _period_error(f"No {kind} {key!r} with tallied sales.")
    return period, None


@app.get("/api/reports/summary/periods")
def get_summary_periods():
    return jsonify(summary_report.periods(con()))


@app.get("/api/reports/summary")
def get_summary_report():
    c = con()
    period, error = _summary_period(c, request.args)
    if error:
        return error
    report = summary_report.build(c, period)
    # The goal's verdict in words, as the PDF prints it, so the screen cannot
    # word it differently: [[text, tone], ...] with tone ok | crit | null.
    report["goal_text"] = summary_report.goal_lines(report, summary_report.peso_text)
    return jsonify(report)


@app.get("/api/reports/summary.pdf")
def get_summary_report_pdf():
    """The Summary Report as a PDF. `?inline=1` opens it in the browser
    (Print Preview); the default is a download (Export as PDF)."""
    c = con()
    period, error = _summary_period(c, request.args)
    if error:
        return error
    pdf_bytes = summary_report.render_pdf(summary_report.build(c, period), auth.current_user())
    disposition = "inline" if _bool_flag("inline") else "attachment"
    return Response(pdf_bytes, mimetype="application/pdf", headers={
        "Content-Disposition": f'{disposition}; filename="{summary_report.filename(period)}"',
        "Content-Length": str(len(pdf_bytes)),
    })


@app.put("/api/reports/summary/goal")
def set_summary_goal():
    """{kind, key, goal_php}: the sales goal for a period, in pesos; goal_php
    null removes it. Setting a period's first goal is adding a record;
    changing or removing one needs the admin, as for any saved record."""
    payload = request.get_json(silent=True) or {}
    c = con()
    period, error = _summary_period(c, payload)
    if error:
        return error
    goal = payload.get("goal_php")
    if goal is not None and (isinstance(goal, bool) or not isinstance(goal, (int, float))
                             or not math.isfinite(goal) or goal <= 0):
        return jsonify({"ok": False, "error": "The goal must be an amount in pesos above zero."}), 400
    existing = summary_report.get_goal(c, period["kind"], period["key"])
    if existing is None and goal is None:
        return jsonify({"ok": True, "goal_php": None})
    if existing is not None:
        gate = _needs_admin("Changing a sales goal")
        if gate:
            return gate
    if existing is not None and existing["goal_php"] != goal:
        # Before goal_record, whose commit then saves the goal and its line together.
        edit_log.record(c, "Sales goal", period.get("label") or f"{period['kind']} {period['key']}",
                        peso(existing["goal_php"]), None if goal is None else peso(goal),
                        action=REMOVE if goal is None else edit_log.EDIT)
    summary_report.goal_record(c, period["kind"], period["key"],
                               float(goal) if goal is not None else None, auth.current_user())
    return jsonify({"ok": True, "goal_php": goal})


# -------------------------------------------------------------------- FSN

@app.get("/api/fsn/sensitivity")
def get_fsn_sensitivity():
    return jsonify(catalog.fsn_sensitivity(con()))


@app.get("/api/fsn/basis")
def get_fsn_basis():
    """How items are classed: the rules, the cutoff and split at the 75th/80th/
    85th percentile, how many items keep their class across the three, the
    borderline items, and the manuscript's sources (catalog.fsn_basis)."""
    return jsonify(catalog.fsn_basis(con()))


@app.get("/api/fsn/decision-rules")
def get_fsn_decision_rules():
    """What to do about each SKU's FSN class (manuscript Sec. 3.3.1), with the
    per-semester velocity the "Review for Discontinuation" rule was judged on.
    ?threshold= (units per selling day) overrides the default."""
    raw = request.args.get("threshold")
    threshold = decision_rules.parse_threshold(raw)
    if raw not in (None, "") and decision_rules.parse_threshold(raw, strict=True) is None:
        return jsonify({"ok": False, "errors": {"threshold": (
            f"threshold must be a number of units per selling day from 0 to {decision_rules.MAX_THRESHOLD:g}.")}}), 400
    return jsonify(decision_rules.evaluate(con(), threshold))


# --------------------------------------------------------------- reorder

# One tally/billing cycle. Matches the 30-day horizon the forecast targets
# (§3.3.2) and the monthly supplier-remittance cycle the store already runs on,
# so "enough to last until the next count" means the same thing in both places.
REVIEW_PERIOD_DAYS = 30

# The forecast -> prescriptive contract's three rate states, as the API sees
# them. Only the third needs a name here: the screen has to render "we do not
# know" differently from "you have enough", and before the contract those two
# were the same pixel. See docs/PRESCRIPTIVE_CONTRACT.md.
RATE_INSUFFICIENT = "insufficient_data"
POLICY_STATE_PRICED = "priced"
POLICY_STATE_INSUFFICIENT = "insufficient_data"
TIER_NOT_STOCKABLE = "not_stockable"
NOT_STOCKABLE_NOTE = (
    "Made-to-order candidate. This item's own history shows that every extra "
    "unit of stock returns less service than the store's efficiency floor, so "
    "the reorder point covers normal demand and buys no safety stock. Low "
    "availability here is a deliberate choice, not an oversight - if it must be "
    "available on demand, it needs a standing order, not a bigger buffer."
)
INSUFFICIENT_DATA_NOTE = (
    "Insufficient data - manual review. This item has no demand in the trailing "
    "365 days, so the pipeline cannot estimate a rate for it and deliberately "
    "emits no reorder point. A blank here means \"not known\", NOT \"stock is "
    "fine\": first-season designs, one-off drops and discontinued lines all land "
    "here, and they need a person to decide, not a number."
)

ORDER_QTY_NOTE = (
    "When stock is at or below the reorder point, the order is the larger of the "
    f"EOQ (at most {ordering.EOQ_CAP_MONTHS} months of the item's sales) and what "
    f"brings stock up to the reorder point plus {REVIEW_PERIOD_DAYS} days of demand. "
    "EOQ uses a holding cost of 25% of the item's own price a year; the ordering and "
    "holding costs are still estimates (Block 5/B9)."
)


@app.get("/api/reorder")
def get_reorder():
    c = con()
    items = _reorder_items(c)
    if items is None:
        return jsonify({
            "available": False,
            "reason": "Dim_Parameters is empty - no lead times, ordering or holding costs "
                      "have been collected yet (Block 5, the USTore site visit).",
            "data": None,
        })

    # Sales at stake: what waiting costs. The units the store would run short of
    # before a delivery ordered today arrives, at the item's listed price - the
    # what-if's "now" figure (whatif.units_short), so the table and the what-if
    # agree. None without a count, a selling rate or a price.
    prices = _prices_on(c, date.today().isoformat())
    for i in items:
        price = prices.get(i["product_id"])
        short = whatif.units_short(i["avg_daily_demand"], i["lead_time_days"], i["current_stock"])
        i["price_php"] = price
        i["units_short"] = short
        i["php_at_stake"] = None if short is None or price is None else short * price
    # What ordering by EOQ saves a year against how often the store orders the
    # item now (panel comment G): TC(habit) - TC(capped EOQ), TC(Q) = (D/Q)S +
    # (Q/2)H, at the item's own costs (after saved settings). Signed: where the
    # store already orders less often and ordering is dear, the habit is cheaper.
    savings = eoq_savings.apply(c, items)

    priced = [i for i in items if i["policy_state"] == POLICY_STATE_PRICED]
    flagged = [i for i in items if i["policy_state"] == POLICY_STATE_INSUFFICIENT]
    due = [i for i in items if i["needs_reorder"]]
    eoq_over = sum(
        1 for i in priced if i["scenarios"].get("low_admin_cost", {}).get("exceeds_annual_demand")
    )

    return jsonify({
        "available": True,
        "reason": None,
        "data": {
            "items": items,
            "summary": {
                "priced_skus": len(priced),
                # Reported, not hidden: these SKUs are IN the table and on the
                # screen, carrying a state instead of a number.
                "insufficient_data_skus": len(flagged),
                "not_stockable_skus": sum(
                    1 for i in priced if i.get("service_tier") == TIER_NOT_STOCKABLE),
                "insufficient_data_note": INSUFFICIENT_DATA_NOTE,
                "total_skus": len(items),
                "with_stock_count": sum(1 for i in items if i["current_stock"] is not None),
                "no_stock_count": sum(1 for i in items if i["current_stock"] is None),
                "reorder_now": len(due),
                "approaching_rop": sum(1 for i in items if i["approaching_rop"]),
                "suggested_units_total": sum(i["suggested_order_qty"] for i in due),
                "php_at_stake_total": sum(i["php_at_stake"] or 0.0 for i in due),
                "reorder_status_unknown": len(flagged),
                "suppliers_affected": len({i["supplier_name"] for i in due if i["supplier_name"]}),
                "review_period_days": REVIEW_PERIOD_DAYS,
                "order_qty_note": ORDER_QTY_NOTE,
                "eoq_exceeding_annual_demand": eoq_over,
                "eoq_orders": sum(1 for i in due if i.get("order_rule") == "eoq"),
                **savings,
            },
        },
    })


@app.get("/api/reorder/season")
def get_reorder_season():
    """What to order ahead of each upcoming busy period - enrollment, the
    start of the first term - item by item: stock expected when it starts,
    what it needs, how many to order and the day to order by
    (season_ahead.py). Windows past the published school calendar are last
    year's, a year on, and marked `estimated`."""
    c = con()
    items = _reorder_items(c)
    if items is None:
        return jsonify({"available": False,
                        "reason": "Reorder points have not been calculated yet - choose Run Analytics."})
    return jsonify({"available": True, **season_ahead.season_plan(
        c, items, date.today().isoformat(), events=_campus_events(c))})


def _campus_events(c):
    """Every campus event on record, past and future, as [{name, start, end}]:
    the published calendar's event days (calendar_ranges.csv, read-only) and
    the ones staff logged (Event_Log). season_ahead matches each upcoming one
    with its earlier years."""
    out = []
    try:
        with open(DATA_DIR / "calendar_ranges.csv", newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                if (row.get("flag") or "").strip() == "is_event_day" and row.get("event_name"):
                    out.append({"name": re.sub(r"\(date uncertain[^)]*\)", "", row["event_name"]).strip(),
                                "start": row["start_date"].strip(), "end": row["end_date"].strip()})
    except (OSError, ValueError, KeyError):
        pass
    out += [{"name": r["event_name"], "start": r["event_date"], "end": r["event_date"]}
            for r in dbmod.rows(c, "SELECT event_date, event_name FROM Event_Log "
                                   "WHERE event_date IS NOT NULL AND event_name IS NOT NULL")]
    return out


@app.get("/api/reorder/<int:product_id>/whatif")
def get_reorder_whatif(product_id):
    """One item's figures with an assumption changed (whatif.py): lead_time_days,
    stock_on_hand, scenario (none / enrollment / term_start / bulk) with
    scenario_days or bulk_units, ordering_cost_php, holding_cost_php. Anything
    left out keeps the item's current figure. Read-only."""
    c = con()
    items = _reorder_items(c)
    if items is None:
        return jsonify({"ok": False, "error": "Reorder points have not been computed yet."}), 404
    item = next((i for i in items if i["product_id"] == product_id), None)
    if item is None:
        return jsonify({"ok": False, "error": "That item has no reorder calculation."}), 404
    if item["policy_state"] != POLICY_STATE_PRICED:
        return jsonify({"ok": False, "error": item.get("policy_note") or INSUFFICIENT_DATA_NOTE}), 409
    params, errors = whatif.parse(request.args)
    if errors:
        return jsonify({"ok": False, "errors": errors}), 400
    p = dbmod.one(c, "SELECT unit_price_php FROM Dim_Product WHERE product_id = ?", (product_id,))
    price = _price_on(c, product_id, p["unit_price_php"] if p else None, date.today().isoformat())
    days = whatif.day_kinds.load_days(c)
    return jsonify(whatif.compute(item, price, whatif.day_kinds.lifts(c, days),
                                  whatif.day_kinds.enrollment_days_typical(c), params,
                                  REVIEW_PERIOD_DAYS))


@app.get("/api/reorder/method")
def get_reorder_method():
    """How the Reorder figures are worked out, for the page's explanation:
    the assumptions step5 recorded in Dim_Parameters, how many items each
    lead time and each kind of safety stock covers (Result_Prescriptive), and
    how many items use saved settings. Read live, so the explanation follows
    every pipeline run instead of quoting numbers that can go stale."""
    c = con()
    params = {r["parameter_name"]: r["value"] for r in dbmod.rows(
        c, "SELECT parameter_name, value FROM Dim_Parameters")}
    if not params:
        return jsonify({"available": False})
    lead_times = dbmod.rows(c, """
        SELECT lead_time_days AS days, lead_time_category AS category,
               COUNT(DISTINCT product_id) AS items
          FROM Result_Prescriptive WHERE lead_time_days IS NOT NULL
         GROUP BY 1, 2 ORDER BY 1, 3 DESC""")
    buffers = {r["source"] or "none": r["items"] for r in dbmod.rows(c, """
        SELECT buffer_source AS source, COUNT(DISTINCT product_id) AS items
          FROM Result_Prescriptive GROUP BY 1""")}
    names = {r["item_name"] for r in dbmod.rows(c, "SELECT item_name FROM Dim_Product")}
    import step5a_set_lead_times as step5a
    p = params.get
    return jsonify({
        "available": True,
        "review_period_days": REVIEW_PERIOD_DAYS,
        "min_deliveries": step5a.MIN_DELIVERIES,
        "holding_rate": p("assumption.holding_cost_annual_rate"),
        "inventory_value_low": p("assumption.inventory_value_php_low"),
        "inventory_value_mid": p("assumption.inventory_value_php_mid"),
        "inventory_value_high": p("assumption.inventory_value_php_high"),
        "units_on_hand": p("assumption.units_on_hand_estimate"),
        "holding_cost": p("derived.holding_cost_php_per_unit_year"),
        "holding_rate_per_item": p("assumption.holding_cost_per_item_rate"),
        "eoq_cap_months": p("policy.eoq_cap_months") or ordering.EOQ_CAP_MONTHS,
        "holding_basis": {r["basis"] or "store_average": r["items"] for r in dbmod.rows(c, """
            SELECT holding_cost_basis AS basis, COUNT(DISTINCT product_id) AS items
              FROM Result_Prescriptive WHERE rate_source IS NOT 'insufficient_data'
             GROUP BY 1""")} if "holding_cost_basis" in {
                r["name"] for r in dbmod.rows(c, "PRAGMA table_info(Result_Prescriptive)")} else {},
        "ordering_cost_low": p("assumption.ordering_cost_low_admin_php"),
        "ordering_cost_high": p("assumption.ordering_cost_high_goods_value_php"),
        "buffer_quantile": p("service.buffer_quantile"),
        "z": {"F": p("service.z_value.F"), "S": p("service.z_value.S")},
        "lead_times": lead_times,
        "buffers": {
            "measured": buffers.get("empirical_quantile", 0),
            "fallback": buffers.get("normal_z_sigma_fallback", 0),
            "not_stockable": buffers.get("no_buffer_not_stockable", 0),
            "none": buffers.get("none", 0),
        },
        "adjusted": sum(1 for n in reorder_settings.load(c) if n in names),
    })


def _settings_item(c, product_id):
    """(item, None) for a priced item's pipeline figures, settings left out,
    or (None, refusal response)."""
    items = _reorder_items(c, apply_settings=False)
    if items is None:
        return None, (jsonify({"ok": False, "error": "Reorder points have not been computed yet."}), 404)
    item = next((i for i in items if i["product_id"] == product_id), None)
    if item is None:
        return None, (jsonify({"ok": False, "error": "That item has no reorder calculation."}), 404)
    if item["policy_state"] != POLICY_STATE_PRICED:
        return None, (jsonify({"ok": False,
                               "error": item.get("policy_note") or INSUFFICIENT_DATA_NOTE}), 409)
    return item, None


def _describe_settings(s):
    """A saved reorder setting as the Logs page shows it; None or nothing set
    is the pipeline's own figures."""
    if not s or not reorder_settings.any_set(s):
        return "Calculated figures"
    shown = (("lead_time_days", "Lead time", lambda v: f"{v:g} days"),
             ("safety_stock", "Safety stock", lambda v: units(round(v)) if v == round(v) else f"{v:g} units"),
             ("ordering_cost_php", "Ordering cost", peso),
             ("holding_cost_php", "Holding cost", peso))
    return joined(*(f"{label} {fmt(s[k])}" for k, label, fmt in shown if s.get(k) is not None),
                  f"note: {s['note']}" if s.get("note") else None)


@app.get("/api/reorder/<int:product_id>/settings")
def get_reorder_settings(product_id):
    """An item's saved reorder settings, its calculated figures, and a preview
    of the figures with the settings in the query string (lead_time_days,
    safety_stock, ordering_cost_php, holding_cost_php; blank = calculated).
    Read-only: the form shows the preview before anything is saved."""
    c = con()
    item, refused = _settings_item(c, product_id)
    if refused:
        return refused
    values, errors = reorder_settings.parse(request.args)
    if errors:
        return jsonify({"ok": False, "errors": errors}), 400
    saved = reorder_settings.load(c).get(item["item_name"])
    calc = reorder_settings.figures(item, REVIEW_PERIOD_DAYS)
    preview = (reorder_settings.figures(reorder_settings.apply(copy.deepcopy(item), values),
                                        REVIEW_PERIOD_DAYS)
               if reorder_settings.any_set(values) else calc)
    return jsonify({
        "ok": True, "product_id": product_id, "item_name": item["item_name"],
        "avg_daily_demand": item["avg_daily_demand"], "annual_demand": item["annual_demand"],
        "review_period_days": REVIEW_PERIOD_DAYS,
        "saved": None if saved is None else {k: saved.get(k) for k in
                                             (*reorder_settings.FIELDS, "note", "changed_by", "changed_at")},
        "calculated": calc, "preview": preview,
    })


@app.put("/api/reorder/<int:product_id>/settings")
def save_reorder_settings(product_id):
    """Save an item's reorder settings: {lead_time_days, safety_stock,
    ordering_cost_php, holding_cost_php, note}; blank keeps the calculated
    figure. Replaces any saved before. The admin's, as it changes what the
    store is told to order."""
    payload = request.get_json(silent=True) or {}
    c = con()
    item, refused = _settings_item(c, product_id)
    if refused:
        return refused
    values, errors = reorder_settings.parse(payload)
    if not errors and not reorder_settings.any_set(values):
        return jsonify({"ok": False, "error": "Change at least one setting, or use Back to calculated "
                                              "to clear them."}), 400
    if errors:
        return jsonify({"ok": False, "errors": errors}), 400
    gate = _needs_admin("Changing an item's reorder settings")
    if gate:
        return gate
    c.execute(dbmod.REORDER_SETTING_DDL)          # in case startup could not create it
    before = _describe_settings(reorder_settings.load(c).get(item["item_name"]))
    after = _describe_settings(values)
    if before != after:
        edit_log.record(c, "Reorder settings", item["item_name"], before, after)
    c.execute("""
        INSERT INTO Reorder_Setting (item_name, lead_time_days, safety_stock, ordering_cost_php,
                                     holding_cost_php, note, changed_by, changed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (item_name) DO UPDATE SET
            lead_time_days = excluded.lead_time_days, safety_stock = excluded.safety_stock,
            ordering_cost_php = excluded.ordering_cost_php, holding_cost_php = excluded.holding_cost_php,
            note = excluded.note, changed_by = excluded.changed_by, changed_at = excluded.changed_at
    """, (item["item_name"], values["lead_time_days"], values["safety_stock"],
          values["ordering_cost_php"], values["holding_cost_php"], values["note"],
          auth.current_user(), datetime.now().isoformat(timespec="seconds")))
    c.commit()
    applied = reorder_settings.apply(copy.deepcopy(item), values)
    return jsonify({"ok": True, "product_id": product_id, "item_name": item["item_name"],
                    "figures": reorder_settings.figures(applied, REVIEW_PERIOD_DAYS)})


@app.delete("/api/reorder/<int:product_id>/settings")
def reset_reorder_settings(product_id):
    """Back to calculated: remove an item's saved reorder settings."""
    c = con()
    p = dbmod.one(c, "SELECT item_name FROM Dim_Product WHERE product_id = ?", (product_id,))
    if p is None:
        return jsonify({"ok": False, "error": "No such item."}), 404
    if p["item_name"] not in reorder_settings.load(c):
        return jsonify({"ok": False, "error": "This item has no saved settings."}), 404
    gate = _needs_admin("Resetting an item's reorder settings")
    if gate:
        return gate
    edit_log.record(c, "Reorder settings", p["item_name"],
                    _describe_settings(reorder_settings.load(c)[p["item_name"]]), _describe_settings(None))
    c.execute("DELETE FROM Reorder_Setting WHERE item_name = ?", (p["item_name"],))
    c.commit()
    return jsonify({"ok": True, "product_id": product_id, "item_name": p["item_name"]})


def _reorder_items(c, apply_settings=True):
    """Every SKU in Result_Prescriptive with its stock position and what to do
    about it, sorted by name - or None when the prescriptive step has nothing
    (Dim_Parameters empty). Shared by /api/reorder and the forecast guidance,
    so the two can never suggest different order quantities for one item.

    A priced item the store has saved reorder settings for (Reorder_Setting,
    reorder_settings.py) carries them: its figures are worked out from them,
    the pipeline's own under `calculated`, what was set under `adjusted`.
    `apply_settings=False` gives the pipeline's figures alone."""
    saved = reorder_settings.load(c) if apply_settings else {}
    n_params = c.execute("SELECT COUNT(*) FROM Dim_Parameters").fetchone()[0]
    reorder_rows = dbmod.rows(c, """
        SELECT rp.*, p.item_name, p.supplier_name
        FROM Result_Prescriptive rp
        JOIN Dim_Product p ON p.product_id = rp.product_id
        ORDER BY p.item_name, rp.ordering_cost_scenario
    """)
    if n_params == 0 or not reorder_rows:
        return None

    by_product = {}
    for r in reorder_rows:
        pid = r["product_id"]
        item = by_product.setdefault(pid, {
            "product_id": pid,
            "item_name": r["item_name"],
            "supplier_name": r["supplier_name"],
            "fsn_class": r["fsn_class"],
            "lead_time_days": r["lead_time_days"],
            "lead_time_category": r["lead_time_category"],
            "avg_daily_demand": r["avg_daily_demand"],
            "annual_demand": r["annual_demand"],
            "sigma_demand": r["sigma_demand"],
            "sigma_source": r["sigma_source"],
            "z_value": r["z_value"],
            "safety_stock": r["safety_stock"],
            "reorder_point": r["reorder_point"],
            "demand_method": r["demand_method"],
            # The forecast -> prescriptive contract. rate_source is what the
            # screen must branch on: 'insufficient_data' means this SKU has
            # no learnable demand rate and carries NO reorder point. See
            # docs/PRESCRIPTIVE_CONTRACT.md.
            "rate_source": r.get("rate_source"),
            "service_tier": r.get("service_tier"),
            "buffer_quantile": r.get("buffer_quantile"),
            "buffer_source": r.get("buffer_source"),
            "safety_stock_normal_legacy": r.get("safety_stock_normal_legacy"),
            "is_provisional": bool(r["is_provisional"]),
            "scenarios": {},
            "adjusted": None,       # the store's saved settings, when any
            "calculated": None,     # the pipeline's figures, when adjusted
        })
        item["scenarios"][r["ordering_cost_scenario"]] = {
            "ordering_cost_php": r["ordering_cost_php"],
            "holding_cost_php_per_unit_year": r["holding_cost_php_per_unit_year"],
            "eoq": r["eoq"],
            "cost_at_eoq": r["cost_at_eoq"],
            "cost_at_half_eoq": r["cost_at_half_eoq"],
            "cost_at_double_eoq": r["cost_at_double_eoq"],
        }

    # ---- what to actually do about it -------------------------------
    # Joining stock here rather than leaving the frontend to do it: the
    # order quantity below has to be derived from on-hand, and a screen must
    # not invent an analytic the backend has not computed.
    stats, _ = catalog.compute_stats(c)

    for item in by_product.values():
        st = stats.get(item["product_id"], {})
        stock = st.get("current_stock")

        item["current_stock"] = stock
        item["stock_as_of"] = st.get("stock_as_of")
        item["stock_source"] = st.get("stock_source")
        item["stock_counted"] = st.get("stock_counted")
        item["stock_out_since_count"] = st.get("stock_out_since_count")
        item["stock_count_day"] = st.get("stock_count_day")

        # A SKU with no learnable demand rate has NO reorder point, and the
        # old `item["reorder_point"] or 0.0` turned that NULL into 0.0 - which
        # then rendered as needs_reorder=False, i.e. "you have enough stock".
        # That is a recommendation the pipeline has no evidence for, and it is
        # exactly the silent zero the contract exists to prevent. These SKUs
        # get an explicit state instead, and every downstream number stays
        # None rather than being computed off a fabricated zero.
        if item.get("rate_source") == RATE_INSUFFICIENT or item["reorder_point"] is None:
            item["rate_source"] = RATE_INSUFFICIENT
            item["policy_state"] = POLICY_STATE_INSUFFICIENT
            item["policy_note"] = INSUFFICIENT_DATA_NOTE
            item["days_cover_remaining"] = None
            item["needs_reorder"] = None
            item["approaching_rop"] = None
            item["order_up_to_level"] = None
            item["suggested_order_qty"] = None
            item["suggested_order_min"] = None
            item["shortfall_qty"] = None
            item["order_rule"] = None
            item["eoq_order_qty"] = None
            item["eoq_capped"] = None
            for scen in item["scenarios"].values():
                scen["exceeds_annual_demand"] = None
            continue

        item["policy_state"] = POLICY_STATE_PRICED
        if item["item_name"] in saved:
            reorder_settings.apply(item, saved[item["item_name"]])
        # A not_stockable SKU has a reorder point covering normal demand and no
        # safety stock at all. That is deliberate and the screen must say so,
        # otherwise it reads as an under-stocked item somebody should "fix".
        item["policy_note"] = (
            NOT_STOCKABLE_NOTE if item.get("service_tier") == TIER_NOT_STOCKABLE
            else None)
        add = item["avg_daily_demand"] or 0.0
        rop = item["reorder_point"]

        item["days_cover_remaining"] = round(stock / add, 1) if (stock is not None and add > 0) else None
        item["needs_reorder"] = stock is not None and stock <= rop
        item["approaching_rop"] = stock is not None and rop < stock <= rop * 1.2

        # The order (panel comment G, forecasting/ordering.py): when due, the
        # larger of the EOQ - capped at EOQ_CAP_MONTHS of demand so a slow
        # seller is not bought years ahead - and the shortfall, what brings
        # stock up to the reorder point plus one review period of demand (the
        # order this page used before EOQ had a per-item holding cost).
        # Rounded UP: a part unit can't be ordered, and rounding to nearest
        # left items flagged "Reorder now" with an order of 0 (a gap under
        # half a unit) and others a unit short (2.5 -> 2). round(.., 6) drops float noise
        # so an exact 14.0 isn't pushed to 15.
        target = rop + REVIEW_PERIOD_DAYS * add
        item["order_up_to_level"] = round(target, 1)
        low = item["scenarios"].get("low_admin_cost") or {}
        short = ordering.shortfall(target, stock) if item["needs_reorder"] else 0
        item["shortfall_qty"] = short
        item["suggested_order_qty"], item["order_rule"] = ordering.order_quantity(
            item["needs_reorder"], short, low.get("eoq"), item["annual_demand"])
        item["eoq_order_qty"] = ordering.order_size(low.get("eoq"), item["annual_demand"])
        item["eoq_capped"] = ordering.is_capped(low.get("eoq"), item["annual_demand"])
        # The same order without the safety stock: what the expected sales
        # alone would use up. The pair is the range the Overview shows, so a
        # provisional quantity is not read as exact - the low end if delivery
        # and sales go as averaged, the high end with the full buffer.
        ss = item["safety_stock"] or 0.0
        item["suggested_order_min"] = (
            min(item["suggested_order_qty"], max(0, math.ceil(round(target - ss - stock, 6))))
            if item["needs_reorder"] else 0
        )

        for scen in item["scenarios"].values():
            scen["exceeds_annual_demand"] = bool(
                item["annual_demand"] and scen["eoq"] and scen["eoq"] > item["annual_demand"]
            )

    return sorted(by_product.values(), key=lambda i: i["item_name"])


# ---------------------------------------------------------------- stock

@app.get("/api/stock")
def get_stock():
    c = con()
    cat = catalog.compute_catalog(c)
    supplier = request.args.get("supplier") or None
    category = request.args.get("category") or None
    items = [p for p in cat if catalog.matches(p, supplier, category) and p["current_stock"] is not None]
    items.sort(key=lambda p: (p["days_of_supply"] is None, p["days_of_supply"] or 0))
    return jsonify({"items": items, "covered": len(items), "total": len(cat)})


# ------------------------------------------------------------ inventory

@app.get("/api/inventory")
def get_inventory_counts():
    """Staff-entered stock counts for one month (?month=YYYY-MM), newest
    first, joined to the product name so the table needs no second call.

    Also returns `workbook_month`: the last month the historical inventory
    workbook covers, and `latest_month`: the last month either it or the
    counts recorded here cover (an imported inventory report lands in the
    counts). The interface shows the latest so whoever is counting can see
    where the existing data stops and what they are extending."""
    month = request.args.get("month") or ""
    if not validation.is_iso_month(month):
        return jsonify({"ok": False, "errors": {"count_month": "Month must be YYYY-MM."}}), 400

    counts = dbmod.rows(con(), """
        SELECT ic.count_id, ic.product_id, p.item_name, p.supplier_name, p.category,
               ic.count_month, ic.quantity, ic.note, ic.date_logged
          FROM Inventory_Count ic
          JOIN Dim_Product p ON p.product_id = ic.product_id
         WHERE ic.count_month = ?
         ORDER BY ic.count_id DESC
    """, (month,))
    for r in counts:
        r["supplier_name"] = r["supplier_name"] or catalog.UNATTRIBUTED

    workbook = catalog.load_csv_stock()
    workbook_month = max((v["month"] for v in workbook.values()), default=None)
    counted_month = dbmod.one(con(), "SELECT MAX(count_month) AS m FROM Inventory_Count")["m"]
    return jsonify({
        "month": month,
        "counts": counts,
        "total_units": sum(r["quantity"] for r in counts),
        "workbook_month": workbook_month,
        "latest_month": max(filter(None, (workbook_month, counted_month)), default=None),
    })


@app.post("/api/inventory/import")
def import_inventory_counts():
    """Bulk stock counts from a .csv/.xlsx, archived into rawdata/ as uploaded.

    Expected columns (header spelling is matched loosely - case, spacing and
    punctuation are ignored):

        Item            required, must match a Dim_Product item_name
        Units On Hand   required, whole number >= 0  (aliases: Quantity, Stock)
        Month           optional, YYYY-MM - falls back to the ?month= form field;
                        checked (no future month), but see below
        Note            optional

    The `mode` form field works as in the single-count form (stock_add.py):
      add     each row's units go onto the item's units on hand, this month.
              An item listed twice is added twice, and importing the same
              file again adds it again.
      count   (the default) each row is a new count for its month, replacing
              the figure there; a re-import corrects rather than accumulates.

    Rows that cannot be used are REPORTED, never silently dropped - the same
    rule step2 follows with Exception_Log. Valid rows are still applied, so a
    500-row workbook is not rejected wholesale over two bad lines.

    Item may be an item's name or any tally-sheet name the vocabulary maps
    onto it. A valid row whose name is neither is HELD (Pending_Import_Row)
    and counted under "Names to review"; it is applied once the name is
    settled there.

    The store's own inventory report workbook (monthly "<MONTH> <YEAR>
    INVENTORY" sheets) is recognised and read differently: see
    _import_inventory_report. The ?month= field does not apply to it.
    """
    storage = request.files.get("file")
    if storage is None or not storage.filename:
        return jsonify({"ok": False, "error": "Choose a .csv or .xlsx file to import."}), 400
    bad = _accepted_upload(storage)
    if bad:
        return jsonify({"ok": False, "error": bad}), 400

    default_month = (request.form.get("month") or "").strip()
    if default_month and not validation.ISO_MONTH_RE.match(default_month):
        return jsonify({"ok": False, "error": "Month must be YYYY-MM."}), 400
    mode = (request.form.get("mode") or stock_add.COUNT).strip()
    if mode not in stock_add.MODES:
        return jsonify({"ok": False, "error": "Choose add or count."}), 400

    today_month = date.today().strftime("%Y-%m")
    report = rows = None
    if storage.filename.lower().endswith(".xlsx"):
        storage.stream.seek(0)
        report = inventory_report.read_latest_month(storage.stream.read(), today_month)
    if report is None:
        storage.stream.seek(0)
        try:
            _, rows = _read_table(storage)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc), "saved_to": _archive_upload(storage)}), 400

    # Add to stock adds: the same rows a second time this month would count
    # the same delivery twice (import_files.py). A new count replaces, so a
    # repeat changes nothing and is not checked. Checked before the file is
    # archived, so a refused copy is not kept.
    digest = None
    if mode == stock_add.ADD:
        digest = import_files.fingerprint(import_files.INVENTORY_ADD,
                                          report if report is not None else rows, today_month)
        prev = import_files.previous(con(), import_files.INVENTORY_ADD, digest)
        if prev:
            return jsonify(import_files.refusal(import_files.INVENTORY_ADD, prev)), 409

    saved = _archive_upload(storage)
    if report is not None:
        return _import_inventory_report(report, storage.filename, saved, today_month, mode, digest)

    c = con()
    products = _product_index(c)
    good = []                                      # (product_id, month, units, note)
    rejected = []
    held = {}                                      # name -> rows held for review

    for i, row in enumerate(rows, start=2):        # start=2: row 1 is the header
        item = _pick(row, "Item", "Item Name", "Product", "Canonical Item Name")
        qty = _as_int(_pick(row, "Units On Hand", "Quantity", "Units", "Stock", "On Hand"))
        month = str(_pick(row, "Month", "Count Month") or default_month).strip()[:7]
        note = _pick(row, "Note", "Remarks")

        if not item:
            rejected.append({"row": i, "item": "", "reason": "No item name."}); continue
        item = str(item).strip()
        if qty is None or qty < 0 or qty > validation.MAX_COUNT_UNITS:
            rejected.append({"row": i, "item": item,
                             "reason": "Units on hand must be a whole number from 0 to "
                                       f"{validation.MAX_COUNT_UNITS:,}."}); continue
        if not validation.is_iso_month(month):
            rejected.append({"row": i, "item": item,
                             "reason": "No usable month (YYYY-MM)."}); continue
        if month > today_month:
            rejected.append({"row": i, "item": item,
                             "reason": "Month is in the future."}); continue
        pid = _lookup(products, item)
        if pid is None:
            names.hold_row(c, "inventory", item, qty, storage.filename, count_month=month,
                           note=(str(note).strip() if note else None),
                           entered_by=auth.current_user(), count_mode=mode)
            held[item] = held.get(item, 0) + 1
            continue

        good.append((pid, month, qty, (str(note).strip() if note else None)))

    summary = _save_imported(c, mode, good)
    refused = _remember_import(c, import_files.INVENTORY_ADD, digest, storage.filename,
                               summary["imported"] + sum(held.values()), today_month)
    if refused:
        return refused
    c.commit()
    return jsonify({
        "ok": True, **summary,
        "rejected": rejected[:50], "rejected_total": len(rejected),
        **_held_summary(held),
        "rows_read": len(rows), "saved_to": saved,
    })


def _save_imported(c, mode, rows):
    """Save an import's usable rows [(product_id, month, units, note)].

    add:   every unit goes onto the stock on hand this month, whatever month
           the file is for -> {mode, month (this one), imported (items added
           to), updated: 0, units_added}.
    count: each row is a new count for its month, replacing the figure there
           -> {mode, imported (new), updated (replaced)}. Replacing a count
           with a different figure is written to the edit log."""
    if mode == stock_add.ADD:
        adds = stock_add.Additions(c, "import")
        added = {}
        for pid, _month, qty, note in rows:
            adds.add(pid, qty, note)
            added[pid] = added.get(pid, 0) + qty
        return {"mode": mode, "month": adds.month, "imported": len(added), "updated": 0,
                "units_added": sum(added.values())}

    now = datetime.now().isoformat(timespec="seconds")
    imported = updated = 0
    for pid, month, qty, note in rows:
        previous = stock_add.set_count(c, pid, month, qty, note, "import", now)
        if previous and not previous["added_balance"] and previous["quantity"] != qty:
            item = dbmod.one(c, "SELECT item_name FROM Dim_Product WHERE product_id = ?", (pid,))
            edit_log.record(c, "Stock count (file import)",
                            joined(item["item_name"] if item else f"Item {pid}", month_label(month)),
                            units(previous["quantity"]), joined(units(qty), note))
        if previous:
            updated += 1
        else:
            imported += 1
    return {"mode": mode, "imported": imported, "updated": updated}


def _import_inventory_report(report, filename, saved, today_month, mode=stock_add.COUNT, digest=None):
    """Load the store's inventory report: its latest month with counts, one
    total per item (inventory_report.item_totals). Later months laid out but
    not filled in yet are passed over. `report_month` says which of the
    report's months was read. As `mode` says (_save_imported), each total is
    either added to the item's units on hand this month, or a new count for
    the report's month.

    An item whose rows all read "N/A" or blank has no figure that month; it
    is listed under `no_count` and left as it was, rather than recorded as
    zero. Unknown names are held exactly as in a plain import, with the
    item's total."""
    month = report["month"]
    if month is None:
        return jsonify({"ok": False, "saved_to": saved, "error":
                        f"This inventory report has no counts in any month up to "
                        f"{datetime.strptime(today_month, '%Y-%m'):%B %Y}."}), 400

    c = con()
    products = _product_index(c)
    totals = inventory_report.item_totals(report["rows"])
    counts = {}                                    # product_id -> units, items sharing an id added
    rejected, no_count, held = [], [], {}

    for item, qty in totals:
        if qty is None:
            no_count.append(item); continue
        if qty != int(qty):
            rejected.append({"row": None, "item": item,
                             "reason": f"Units on hand add up to {qty}, not a whole number."}); continue
        pid = _lookup(products, item)
        if pid is None:
            names.hold_row(c, "inventory", item, int(qty), filename, count_month=month,
                           entered_by=auth.current_user(), count_mode=mode)
            held[item] = 1
            continue
        counts[pid] = counts.get(pid, 0) + int(qty)

    summary = _save_imported(c, mode, [(pid, month, qty, None) for pid, qty in counts.items()])
    refused = _remember_import(c, import_files.INVENTORY_ADD, digest, filename,
                               summary["imported"] + sum(held.values()), today_month)
    if refused:
        return refused
    c.commit()
    return jsonify({
        "ok": True, "source": "inventory_report", "month": month, "report_month": month,
        "sheets": report["sheets"], **summary,
        "rejected": rejected[:50], "rejected_total": len(rejected),
        "no_count": no_count[:50], "no_count_total": len(no_count),
        **_held_summary(held),
        "rows_read": len(report["rows"]), "saved_to": saved,
    })


def _remember_import(c, kind, digest, filename, rows_saved, scope=""):
    """Record an adding import (import_files.py) in the transaction that saves
    its rows. Nothing is recorded when there is no fingerprint (a New count)
    or nothing was saved or held, so a file whose every row was rejected can
    be fixed and tried again. Returns the 409 reply, after rolling the rows
    back, if the same rows were recorded meanwhile - one file uploaded twice
    at the same moment - else None."""
    if digest is None or rows_saved == 0:
        return None
    try:
        import_files.remember(c, kind, digest, filename, auth.current_user(), rows_saved, scope)
    except sqlite3.IntegrityError:
        c.rollback()
        return jsonify(import_files.refusal(kind, import_files.previous(c, kind, digest))), 409
    return None


def _held_summary(held):
    return {"held": sum(held.values()),
            "held_names": [{"name": n, "rows": k} for n, k in sorted(held.items())][:50]}


@app.post("/api/inventory")
def add_inventory_count():
    """Enter units for one product, one of two ways (stock_add.py):

    - `mode: "add"` ADDS them to the units on hand now, saved as this month's
      figure; sales typed after it come off it. 2 on hand, 5 entered -> 7. A
      new record, free to anyone, like a tally entry. `count_month` is checked
      but the units always go onto this month's stock.
    - `mode: "count"` (the default) is a NEW COUNT: the units become the
      figure for `count_month`, replacing what was there. 2 on hand, 5
      counted -> 5. Free, except that changing a count already recorded for
      that month to a different figure is an edit and asks for the admin; a
      month's figure made only by additions is not a count, so a stock-take
      over it is free.

    A correction from Current Inventory ({"correction": true}) is a new count
    that is always an edit: it changes the on-hand figure the store already
    has on record (an earlier count or the workbook), and the interface sends
    it only when the figure differs from that one."""
    payload = request.get_json(silent=True) or {}
    c = con()
    errors = validation.validate_inventory_count(c, payload)
    mode = payload.get("mode") or stock_add.COUNT
    if mode not in stock_add.MODES:
        errors["mode"] = "Choose add or count."
    if errors:
        return jsonify({"ok": False, "errors": errors}), 400

    product_id = int(payload["product_id"])
    quantity = int(float(payload["quantity"]))
    note = (payload.get("note") or "").strip() or None
    product = dbmod.one(c, "SELECT item_name FROM Dim_Product WHERE product_id = ?", (product_id,))
    correction = payload.get("correction") is True

    if mode == stock_add.ADD and not correction:
        adds = stock_add.Additions(c, auth.current_user())
        before, after = adds.add(product_id, quantity, note)
        c.commit()
        return jsonify({
            "ok": True, "mode": mode, "added": quantity, "before": before, "after": after,
            "count": {"product_id": product_id, "item_name": product["item_name"],
                      "count_month": adds.month, "quantity": after, "note": note},
        })

    count_month = payload["count_month"]
    previous = dbmod.one(c, "SELECT * FROM Inventory_Count WHERE product_id = ? AND count_month = ?",
                         (product_id, count_month))
    changes_a_count = bool(previous and not previous.get("added_balance")
                           and previous["quantity"] != quantity)
    if correction:
        gate = _needs_admin("Correcting the units on hand")
    elif changes_a_count:
        gate = _needs_admin("Changing a recorded stock count")
    else:
        gate = None
    if gate:
        return gate
    if correction or changes_a_count:
        edit_log.record(c, "Units on hand" if correction else "Stock count",
                        joined(product["item_name"] if product else f"Item {product_id}", month_label(count_month)),
                        units(previous["quantity"]) if previous else "No count this month",
                        joined(units(quantity), note))
    stock_add.set_count(c, product_id, count_month, quantity, note, auth.current_user(),
                        datetime.now().isoformat(timespec="seconds"))
    c.commit()
    return jsonify({
        "ok": True, "mode": stock_add.COUNT,
        "replaced": previous["quantity"] if previous else None,
        "count": {
            "product_id": product_id,
            "item_name": product["item_name"],
            "count_month": count_month,
            "quantity": quantity,
            "note": note,
        },
    })


@app.delete("/api/inventory/<int:count_id>")
def delete_inventory_count(count_id):
    gate = _needs_admin("Removing a stock count")
    if gate:
        return gate
    c = con()
    row = dbmod.one(c, """
        SELECT ic.count_month, ic.quantity, ic.note, p.item_name
          FROM Inventory_Count ic LEFT JOIN Dim_Product p ON p.product_id = ic.product_id
         WHERE ic.count_id = ?""", (count_id,))
    if not row:
        return jsonify({"ok": False, "error": "No such inventory count."}), 404
    edit_log.record(c, "Stock count", joined(row["item_name"], month_label(row["count_month"])),
                    joined(units(row["quantity"]), row["note"]), None, action=REMOVE)
    c.execute("DELETE FROM Inventory_Count WHERE count_id = ?", (count_id,))
    c.commit()
    return jsonify({"ok": True})


# ------------------------------------------------------------- restocks

def _restock_dates(payload, require_ordered=True):
    """(ordered_on, delivered_on, errors) from a restock form. Delivered may be
    blank (still on its way), never before the order, and neither in the future."""
    today_iso = date.today().isoformat()
    errors = {}
    ordered = str(payload.get("ordered_on") or "").strip()
    delivered = str(payload.get("delivered_on") or "").strip() or None
    if require_ordered:
        if not validation.is_iso_date(ordered):
            errors["ordered_on"] = "Pick the date it was ordered."
        elif ordered > today_iso:
            errors["ordered_on"] = "The order date cannot be in the future."
    if delivered is not None:
        if not validation.is_iso_date(delivered):
            errors["delivered_on"] = "Delivered date must be YYYY-MM-DD."
        elif delivered > today_iso:
            errors["delivered_on"] = "The delivery date cannot be in the future."
        elif ordered and validation.is_iso_date(ordered) and delivered < ordered:
            errors["delivered_on"] = "It cannot arrive before it was ordered."
    return ordered, delivered, errors


@app.get("/api/restocks")
def get_restocks():
    """Recorded restocks, newest first, and per supplier what they add up to:
    deliveries so far, the median days from order to delivery, and whether
    that median is used yet (step5a: from MIN_DELIVERIES deliveries on, at the
    next pipeline run). `lead_time_now` is the lead time the reorder points
    currently use for that supplier's items (the most common one)."""
    import step5a_set_lead_times as step5a
    c = con()
    if "Restock_Log" not in _table_names(c):
        return jsonify({"restocks": [], "suppliers": [], "min_deliveries": step5a.MIN_DELIVERIES})
    restocks = dbmod.rows(c, """
        SELECT restock_id, supplier_name, ordered_on, delivered_on, note, entered_by,
               CASE WHEN delivered_on IS NOT NULL
                    THEN CAST(ROUND(julianday(delivered_on) - julianday(ordered_on)) AS INTEGER) END AS days
          FROM Restock_Log ORDER BY ordered_on DESC, restock_id DESC LIMIT 200
    """)
    now = {r["supplier_name"]: r["lead_time_days"] for r in dbmod.rows(c, """
        SELECT supplier_name, lead_time_days FROM (
            SELECT supplier_name, lead_time_days, COUNT(*) n,
                   ROW_NUMBER() OVER (PARTITION BY supplier_name ORDER BY COUNT(*) DESC) rk
              FROM Dim_Product WHERE supplier_name IS NOT NULL GROUP BY 1, 2)
         WHERE rk = 1""")}
    days = step5a.delivery_days(c)
    open_orders = {r["supplier_name"]: r["n"] for r in dbmod.rows(c, """
        SELECT supplier_name, COUNT(*) n FROM Restock_Log WHERE delivered_on IS NULL GROUP BY 1""")}
    suppliers = []
    for s in sorted(set(days) | set(open_orders)):
        d = days.get(s, [])
        suppliers.append({
            "supplier_name": s, "deliveries": len(d), "open": open_orders.get(s, 0),
            "median_days": round(statistics.median(d), 1) if d else None,
            "min_days": min(d) if d else None, "max_days": max(d) if d else None,
            "in_use": len(d) >= step5a.MIN_DELIVERIES, "lead_time_now": now.get(s),
        })
    return jsonify({"restocks": restocks, "suppliers": suppliers, "min_deliveries": step5a.MIN_DELIVERIES})


@app.post("/api/restocks")
def add_restock():
    """Record a restock order: {supplier_name, ordered_on, delivered_on?, note?}."""
    payload = request.get_json(silent=True) or {}
    supplier = str(payload.get("supplier_name") or "").strip()
    ordered, delivered, errors = _restock_dates(payload)
    if not supplier:
        errors["supplier_name"] = "Choose the supplier."
    if errors:
        return jsonify({"ok": False, "errors": errors}), 400
    c = con()
    c.execute(dbmod.RESTOCK_LOG_DDL)               # in case startup could not create it
    cur = c.execute("""
        INSERT INTO Restock_Log (supplier_name, ordered_on, delivered_on, note, entered_by, date_logged)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (supplier, ordered, delivered, (str(payload.get("note") or "").strip() or None),
          auth.current_user(), datetime.now().isoformat(timespec="seconds")))
    c.commit()
    return jsonify({"ok": True, "restock_id": cur.lastrowid})


@app.put("/api/restocks/<int:restock_id>")
def mark_restock_delivered(restock_id):
    """Set (or correct) the day a restock arrived: {delivered_on}."""
    payload = request.get_json(silent=True) or {}
    c = con()
    row = dbmod.one(c, "SELECT supplier_name, ordered_on, delivered_on FROM Restock_Log WHERE restock_id = ?",
                    (restock_id,)) if "Restock_Log" in _table_names(c) else None
    if row is None:
        return jsonify({"ok": False, "error": "No such restock."}), 404
    # Marking an order delivered is a new fact; changing the date is an edit.
    if row["delivered_on"]:
        gate = _needs_admin("Changing a delivery date")
        if gate:
            return gate
    _o, delivered, errors = _restock_dates({**payload, "ordered_on": row["ordered_on"]})
    if delivered is None:
        errors["delivered_on"] = "Pick the date it arrived."
    if errors:
        return jsonify({"ok": False, "errors": errors}), 400
    if row["delivered_on"] and row["delivered_on"] != delivered:
        edit_log.record(c, "Restock delivery date",
                        f"{row['supplier_name']}, ordered {us_date(row['ordered_on'])}",
                        us_date(row["delivered_on"]), us_date(delivered))
    c.execute("UPDATE Restock_Log SET delivered_on = ? WHERE restock_id = ?", (delivered, restock_id))
    c.commit()
    return jsonify({"ok": True})


@app.delete("/api/restocks/<int:restock_id>")
def delete_restock(restock_id):
    gate = _needs_admin("Removing a restock")
    if gate:
        return gate
    c = con()
    row = dbmod.one(c, "SELECT * FROM Restock_Log WHERE restock_id = ?",
                    (restock_id,)) if "Restock_Log" in _table_names(c) else None
    if row is None:
        return jsonify({"ok": False, "error": "No such restock."}), 404
    edit_log.record(c, "Restock", row["supplier_name"], joined(
        f"Ordered {us_date(row['ordered_on'])}",
        f"delivered {us_date(row['delivered_on'])}" if row["delivered_on"] else "not delivered yet",
        row["note"]), None, action=REMOVE)
    c.execute("DELETE FROM Restock_Log WHERE restock_id = ?", (restock_id,))
    c.commit()
    return jsonify({"ok": True})


# -------------------------------------------------------------- calendar

@app.get("/api/calendar")
def get_calendar():
    return jsonify(dbmod.rows(con(), "SELECT * FROM Dim_Date ORDER BY calendar_date"))


@app.get("/api/calendar/closed")
def get_closed_dates():
    """Every date the store was shut, from BOTH records of it.

    There are two, and they do not agree:

      Dim_Date.is_store_closed   the published academic calendar
                                 (calendar_ranges.csv) plus anything staff
                                 flagged through this interface.
      Dim_Day_Status             read out of the TBS workbooks themselves,
                                 where each date's header cell is coloured
                                 and a per-sheet legend gives the meaning
                                 ("NO OPERATION", "HOLIDAY (DAY OF VALOR)").

    The workbook is the store's own record of what it actually did, and it
    knows things the academic calendar cannot: 48 of the dates it marks
    "NO OPERATION" are Sundays, which no term calendar has an opinion
    about. Showing only Dim_Date therefore under-reports closures badly.

    Rows are merged by date and carry their provenance, so the interface
    can show WHY a date is flagged and where that came from rather than
    presenting two different sets of truth as one list. Returned most
    recent first: the list spans 2023-2026 and the recent end is the part
    anyone is checking.
    """
    c = con()
    rows = dbmod.rows(c, """
        WITH merged AS (
            SELECT calendar_date,
                   1 AS from_calendar, 0 AS from_workbook,
                   NULL AS label
            FROM Dim_Date WHERE is_store_closed = 1

            UNION ALL

            SELECT calendar_date,
                   0 AS from_calendar, 1 AS from_workbook,
                   legend_label AS label
            FROM Dim_Day_Status WHERE is_store_closed = 1
        )
        SELECT calendar_date,
               MAX(from_calendar) AS from_calendar,
               MAX(from_workbook) AS from_workbook,
               MAX(label)         AS label
        FROM merged
        GROUP BY calendar_date
        ORDER BY calendar_date DESC
    """) if "Dim_Day_Status" in _table_names(c) else dbmod.rows(c, """
        SELECT calendar_date, 1 AS from_calendar, 0 AS from_workbook,
               NULL AS label
        FROM Dim_Date WHERE is_store_closed = 1
        ORDER BY calendar_date DESC
    """)

    # Closure_Log holds the reason a staff member typed. It is the better
    # label when there is one, because it describes this specific closure
    # rather than the legend category the workbook filed it under.
    reasons = {}
    if "Closure_Log" in _table_names(c):
        # Oldest first, so a later entry's reason (an edit) overwrites an
        # earlier one for the same day.
        for r in dbmod.rows(c, "SELECT closure_date, reason FROM Closure_Log "
                               "WHERE is_closed = 1 AND reason IS NOT NULL ORDER BY closure_id"):
            if r["reason"]:
                reasons[r["closure_date"]] = r["reason"]

    out = []
    for r in rows:
        d = r["calendar_date"]
        src = ("both" if r["from_calendar"] and r["from_workbook"]
               else "workbook" if r["from_workbook"] else "calendar")
        out.append({
            "calendar_date": d,
            "source": src,
            "reason": reasons.get(d) or r["label"] or None,
        })
    return jsonify(out)


def _table_names(c):
    return {r[0] for r in c.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


@app.get("/api/calendar/<iso_date>")
def get_date_flags(iso_date):
    if not validation.is_iso_date(iso_date):
        return jsonify({"ok": False, "errors": {"calendar_date": "Date must be a real date, YYYY-MM-DD."}}), 400
    row = dbmod.one(con(), "SELECT * FROM Dim_Date WHERE calendar_date = ?", (iso_date,))
    if row is None:
        return jsonify({"ok": False, "error": "That date is not in the calendar."}), 404
    return jsonify(row)


@app.put("/api/calendar/<iso_date>/closure")
def set_closure(iso_date):
    if not validation.is_iso_date(iso_date):
        return jsonify({"ok": False, "errors": {"calendar_date": "Date must be YYYY-MM-DD."}}), 400
    payload = request.get_json(silent=True) or {}
    closed = 1 if payload.get("closed") else 0
    reason = (payload.get("reason") or "").strip() or None

    c = con()
    # So the UPDATE below has a row to land on. A date past even the extended
    # calendar is still logged, and populate_dim_date.py applies it once the
    # calendar reaches it.
    _extend_calendar(c)
    # Marking a day closed adds a closure; reopening a closed day removes one.
    if not closed:
        was = dbmod.one(c, "SELECT is_store_closed FROM Dim_Date WHERE calendar_date = ?", (iso_date,))
        if was and was["is_store_closed"]:
            gate = _needs_admin("Reopening a closed day")
            if gate:
                return gate
            edit_log.record(c, "Store closure", us_date(iso_date),
                            joined("Closed", _closure_reason(c, iso_date)), joined("Open", reason))
    # Remediation D3. Log the toggle in Closure_Log (durable across a
    # populate_dim_date.py rebuild, which reads it back - see that
    # script) AND update Dim_Date directly (so the change is visible
    # immediately, same dual-write shape as add_event() below).
    c.execute("""
        INSERT INTO Closure_Log (closure_date, is_closed, reason, created_by, date_logged)
        VALUES (?, ?, ?, ?, ?)
    """, (iso_date, closed, reason, auth.current_user(), datetime.now().isoformat(timespec="seconds")))
    c.execute("UPDATE Dim_Date SET is_store_closed = ? WHERE calendar_date = ?", (closed, iso_date))
    c.commit()
    return jsonify({"ok": True})


def _closure_reason(c, iso_date):
    """The reason the latest closing of a day was logged with, or None (a
    closure from the published calendar has no Closure_Log row)."""
    r = dbmod.one(c, """
        SELECT reason FROM Closure_Log WHERE closure_date = ? AND is_closed = 1
         ORDER BY date_logged DESC, closure_id DESC LIMIT 1""", (iso_date,))
    return r["reason"] if r else None


@app.put("/api/calendar/closures/<iso_date>")
def edit_closure(iso_date):
    """Move a closure to another day, or change its reason - upcoming ones
    when the school calendar shifts, past ones to correct the record:
    {calendar_date, reason?}. A closure is a date in Dim_Date, not a row of
    its own, so a move is logged as the two toggles it amounts to - the old
    day reopened, the new day closed - in Closure_Log, which every
    populate_dim_date.py rebuild replays (latest entry per day wins). That
    works for a closure from the published calendar as well as one flagged
    here: the log overrides the calendar file without editing it. A past
    change reaches the forecasts at the next pipeline run (the Tally page's
    staleness banner says so)."""
    gate = _needs_admin("Changing a closure")
    if gate:
        return gate
    payload = request.get_json(silent=True) or {}
    new_date = str(payload.get("calendar_date") or "").strip()
    reason = (payload.get("reason") or "").strip() or None

    if not validation.is_iso_date(iso_date) or not validation.is_iso_date(new_date):
        return jsonify({"ok": False, "errors": {"calendar_date": "Date must be YYYY-MM-DD."}}), 400

    c = con()
    _extend_calendar(c)
    gap = _calendar_gap(c, new_date)
    if gap:
        return jsonify({"ok": False, "errors": {"calendar_date": gap}}), 400
    row = dbmod.one(c, "SELECT is_store_closed FROM Dim_Date WHERE calendar_date = ?", (iso_date,))
    if not row or not row["is_store_closed"]:
        return jsonify({"ok": False, "error": f"{iso_date} is not marked closed."}), 404

    old_reason = _closure_reason(c, iso_date)
    if new_date != iso_date or old_reason != reason:
        edit_log.record(c, "Store closure", us_date(iso_date),
                        joined(f"Closed {us_date(iso_date)}", old_reason),
                        joined(f"Closed {us_date(new_date)}", reason))
    user, now = auth.current_user(), datetime.now().isoformat(timespec="seconds")
    log = "INSERT INTO Closure_Log (closure_date, is_closed, reason, created_by, date_logged) VALUES (?, ?, ?, ?, ?)"
    if new_date != iso_date:
        c.execute(log, (iso_date, 0, f"Moved to {new_date}", user, now))
        c.execute("UPDATE Dim_Date SET is_store_closed = 0 WHERE calendar_date = ?", (iso_date,))
    c.execute(log, (new_date, 1, reason, user, now))
    c.execute("UPDATE Dim_Date SET is_store_closed = 1 WHERE calendar_date = ?", (new_date,))
    c.commit()
    return jsonify({"ok": True, "closure": {"calendar_date": new_date, "reason": reason,
                                            "previous_date": iso_date}})


# ----------------------------------------------------------------- tally

def _order_type(transaction_type, raw):
    """Fact_Sales.order_type for a new row: walk_in / bulk / pre_order for a
    sale (walk-in when not given), None for a damaged / promo / transfer
    removal, which is not a sale of any kind, and False when `raw` is not an
    order type at all. The forecasts train on walk-in sales only
    (scripts/order_types.py)."""
    if str(transaction_type).upper() != "SALE":
        return None
    order_type = order_types.normalize(raw)
    return False if order_type is None else order_type


@app.get("/api/orders/upcoming")
def get_upcoming_orders():
    """Known bulk / organisation orders and pre-orders still to come (and any
    from the last 14 days, so a just-collected one can still be seen). The
    forecasts add each on its expected date (scripts/order_types.py)."""
    c = con()
    if "Upcoming_Order" not in _table_names(c):
        return jsonify([])
    since = (date.today() - timedelta(days=14)).isoformat()
    return jsonify(dbmod.rows(c, """
        SELECT o.order_id, o.product_id, p.item_name, o.expected_date, o.quantity,
               o.order_type, o.note, o.entered_by
          FROM Upcoming_Order o JOIN Dim_Product p ON p.product_id = o.product_id
         WHERE o.expected_date >= ?
         ORDER BY o.expected_date, o.order_id
    """, (since,)))


@app.post("/api/orders/upcoming")
def add_upcoming_order():
    """{product_id, expected_date, quantity, order_type: bulk | pre_order, note?}"""
    payload = request.get_json(silent=True) or {}
    c = con()
    errors = {}
    pid = _as_int(payload.get("product_id"))
    if pid is None or not dbmod.one(c, "SELECT 1 FROM Dim_Product WHERE product_id = ?", (pid,)):
        errors["product_id"] = "Select an item."
    expected = str(payload.get("expected_date") or "").strip()
    if not validation.is_iso_date(expected):
        errors["expected_date"] = "Pick the date it will be collected."
    elif expected < date.today().isoformat():
        errors["expected_date"] = "That date has passed - tally the sale instead."
    qty = _as_int(payload.get("quantity"))
    if qty is None or qty <= 0:
        errors["quantity"] = "Quantity must be a whole number > 0."
    order_type = order_types.normalize(payload.get("order_type"), default=None)
    if order_type not in ("bulk", "pre_order"):
        errors["order_type"] = "Choose bulk or pre-order."
    if errors:
        return jsonify({"ok": False, "errors": errors}), 400
    c.execute(dbmod.UPCOMING_ORDER_DDL)            # in case startup could not create it
    cur = c.execute("""
        INSERT INTO Upcoming_Order (product_id, expected_date, quantity, order_type, note, entered_by, date_logged)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (pid, expected, qty, order_type, (str(payload.get("note") or "").strip() or None),
          auth.current_user(), datetime.now().isoformat(timespec="seconds")))
    c.commit()
    return jsonify({"ok": True, "order_id": cur.lastrowid})


@app.delete("/api/orders/upcoming/<int:order_id>")
def delete_upcoming_order(order_id):
    gate = _needs_admin("Removing an upcoming order")
    if gate:
        return gate
    c = con()
    row = dbmod.one(c, """
        SELECT o.*, p.item_name FROM Upcoming_Order o LEFT JOIN Dim_Product p ON p.product_id = o.product_id
         WHERE o.order_id = ?""", (order_id,)) if "Upcoming_Order" in _table_names(c) else None
    if row is None:
        return jsonify({"ok": False, "error": "No such order."}), 404
    edit_log.record(c, "Upcoming order", row["item_name"] or f"Item {row['product_id']}", joined(
        units(row["quantity"]), ORDER_TYPE_LABELS.get(row["order_type"], row["order_type"]),
        f"expected {us_date(row['expected_date'])}", row["note"]), None, action=REMOVE)
    c.execute("DELETE FROM Upcoming_Order WHERE order_id = ?", (order_id,))
    c.commit()
    return jsonify({"ok": True})


@app.get("/api/tally/recent")
def get_recent_entries():
    """The newest tally entries. `q` narrows them to an item or supplier name
    containing it, searched over every entry (Edit Tally Entries' search box),
    not just the newest `limit`."""
    limit = request.args.get("limit", default=50, type=int)
    q = (request.args.get("q") or "").strip()
    search, params = "", [catalog.UNATTRIBUTED]
    if q:
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        search = "AND (p.item_name LIKE ? ESCAPE '\\' OR p.supplier_name LIKE ? ESCAPE '\\')"
        params += [like, like]
    rows = dbmod.rows(con(), f"""
        SELECT f.sale_id, f.product_id, d.calendar_date, f.quantity_sold,
               UPPER(f.transaction_type) AS transaction_type, f.imputation_flag, f.is_censored, f.entered_by,
               f.order_type, f.tally_date_flag, f.entry_price_php, p.item_name,
               COALESCE(p.supplier_name, ?) AS supplier_name
        FROM Fact_Sales f
        JOIN Dim_Date d ON d.date_id = f.date_id
        JOIN Dim_Product p ON p.product_id = f.product_id
        WHERE f.quantity_sold > 0 {search}
        ORDER BY d.calendar_date DESC, f.sale_id DESC
        LIMIT ?
    """, (*params, limit))
    for r in rows:
        r["is_local"] = False
    return jsonify(rows)


@app.get("/api/tally")
def get_entries_by_date():
    iso_date = request.args.get("date")
    if not iso_date:
        return jsonify({"ok": False, "errors": {"calendar_date": "date=YYYY-MM-DD is required."}}), 400
    if not validation.is_iso_date(iso_date):
        return jsonify({"ok": False, "errors": {"calendar_date": "Date must be a real date, YYYY-MM-DD."}}), 400
    rows = dbmod.rows(con(), """
        SELECT f.sale_id, f.product_id, d.calendar_date, f.quantity_sold,
               UPPER(f.transaction_type) AS transaction_type, f.imputation_flag, f.is_censored, f.entered_by,
               f.order_type, f.tally_date_flag, p.item_name, COALESCE(p.supplier_name, ?) AS supplier_name
        FROM Fact_Sales f
        JOIN Dim_Date d ON d.date_id = f.date_id
        JOIN Dim_Product p ON p.product_id = f.product_id
        WHERE f.quantity_sold > 0 AND d.calendar_date = ?
        ORDER BY f.sale_id DESC
    """, (catalog.UNATTRIBUTED, iso_date))
    for r in rows:
        r["is_local"] = False
    return jsonify(rows)


@app.post("/api/tally")
def add_entry():
    payload = request.get_json(silent=True) or {}
    c = con()
    _extend_calendar(c)
    errors = validation.validate_entry(c, payload)
    transaction_type = str(payload.get("transaction_type") or "").upper()
    order_type = _order_type(transaction_type, payload.get("order_type"))
    if order_type is False:
        errors["order_type"] = "Choose walk-in, bulk or pre-order."
    # A price says what a sale went for; damaged, promo and transfer units
    # did not sell, so a price there is ignored rather than refused.
    entry_price, price_error = validation.entry_price(payload.get("entry_price_php"))
    if price_error:
        errors["entry_price_php"] = price_error
    if transaction_type != "SALE":
        entry_price = None
    if errors:
        return jsonify({"ok": False, "errors": errors}), 400

    product_id = int(payload["product_id"])
    quantity_sold = int(float(payload["quantity_sold"]))
    calendar_date = payload["calendar_date"]

    date_row = dbmod.one(c, "SELECT date_id FROM Dim_Date WHERE calendar_date = ?", (calendar_date,))
    # Stored in lower case like every historical row ('sale'); shown in upper case.
    cur = c.execute("""
        INSERT INTO Fact_Sales
            (product_id, date_id, quantity_sold, imputation_flag, tally_date_flag,
             transaction_type, entered_by, order_type, entry_price_php)
        VALUES (?, ?, ?, 0, 0, ?, ?, ?, ?)
    """, (product_id, date_row["date_id"], quantity_sold, transaction_type.lower(),
          auth.current_user(), order_type, entry_price))
    c.commit()

    product = dbmod.one(c, "SELECT item_name, supplier_name FROM Dim_Product WHERE product_id = ?", (product_id,))
    entry = {
        "sale_id": cur.lastrowid,
        "product_id": product_id,
        "item_name": product["item_name"],
        "supplier_name": product["supplier_name"] or catalog.UNATTRIBUTED,
        "quantity_sold": quantity_sold,
        "calendar_date": calendar_date,
        "transaction_type": transaction_type,
        "order_type": order_type,
        "entry_price_php": entry_price,
        "entered_by": auth.current_user(),
        "is_local": False,
    }
    # Saved either way - the calendar can be wrong (a closure kept by mistake,
    # an unplanned opening) - but said out loud, so a mistyped date is caught
    # (QA-020).
    day = dbmod.one(c, "SELECT * FROM Dim_Date WHERE calendar_date = ?", (calendar_date,))
    warning = None
    if day and day.get("is_store_closed"):
        warning = (f"{calendar_date} is marked as a day the store was closed. If the date is wrong, "
                   "fix the entry; if the store did open, reopen the day on the Calendar tab.")
    return jsonify({"ok": True, "entry": entry, "warning": warning})


@app.put("/api/tally/<int:sale_id>")
def edit_entry(sale_id):
    """Correct a tally entry: its date, quantity or transaction type.
    {calendar_date, quantity_sold, transaction_type, order_type?}. The item
    stays - a wrong item is removed and recorded again.

    An entry typed or imported here (tally_date_flag = 0) is simply changed.
    One loaded from the tally workbook (tally_date_flag = 1) is changed too,
    and the change is also kept in Tally_Correction: step2 deletes and reloads
    every workbook row on each pipeline run, and re-applies it from there
    (scripts/tally_corrections.py). The forecasts pick a change up at the
    next pipeline run."""
    gate = _needs_admin("Changing a tally entry")
    if gate:
        return gate
    payload = request.get_json(silent=True) or {}
    c = con()
    tally_corrections.ensure(c)
    row = _tally_row(c, sale_id)
    if row is None:
        return jsonify({"ok": False, "error": "That entry no longer exists."}), 404
    # The values the editor opened with. If the entry has changed since (someone
    # else saved first), refuse rather than silently overwrite their change
    # (QA-017). Optional, so an API caller that does not send it is unaffected.
    expected = payload.get("expected")
    if isinstance(expected, dict) and (
            str(expected.get("calendar_date")) != row["calendar_date"]
            or _as_int(expected.get("quantity_sold")) != row["quantity_sold"]):
        return jsonify({"ok": False, "conflict": True, "error": (
            f"Someone changed this entry since you opened it - it is now {row['quantity_sold']} on "
            f"{row['calendar_date']}. Close and reopen it, then make your change again.")}), 409

    _extend_calendar(c)
    errors = validation.validate_entry(c, {**payload, "product_id": row["product_id"]})
    transaction_type = str(payload.get("transaction_type") or "").upper()
    order_type = _order_type(transaction_type, payload.get("order_type"))
    if order_type is False:
        errors["order_type"] = "Choose walk-in, bulk or pre-order."
    if errors:
        return jsonify({"ok": False, "errors": errors}), 400

    quantity_sold = int(float(payload["quantity_sold"]))
    calendar_date = payload["calendar_date"]
    date_row = dbmod.one(c, "SELECT date_id FROM Dim_Date WHERE calendar_date = ?", (calendar_date,))
    correction_id = _record_correction(c, row, calendar_date=calendar_date, quantity=quantity_sold,
                                       transaction_type=transaction_type.lower(), order_type=order_type)
    before = edit_log.tally_entry(row["calendar_date"], row["quantity_sold"],
                                  row["transaction_type"], row["order_type"])
    after = edit_log.tally_entry(calendar_date, quantity_sold, transaction_type, order_type)
    if before != after:
        edit_log.record(c, "Tally entry", row["item_name"], before, after)
    c.execute("""
        UPDATE Fact_Sales SET date_id = ?, quantity_sold = ?, transaction_type = ?, order_type = ?,
                              correction_id = ?
        WHERE sale_id = ?
    """, (date_row["date_id"], quantity_sold, transaction_type.lower(), order_type, correction_id, sale_id))
    c.commit()
    return jsonify({"ok": True, "entry": {
        "sale_id": sale_id, "calendar_date": calendar_date, "quantity_sold": quantity_sold,
        "transaction_type": transaction_type, "order_type": order_type,
    }})


@app.delete("/api/tally/<int:sale_id>")
def delete_entry(sale_id):
    """Remove a tally entry recorded by mistake. A workbook row's removal is
    kept in Tally_Correction, as edit_entry keeps a change."""
    gate = _needs_admin("Removing a tally entry")
    if gate:
        return gate
    c = con()
    tally_corrections.ensure(c)
    row = _tally_row(c, sale_id)
    if row is None:
        return jsonify({"ok": False, "error": "That entry no longer exists."}), 404
    _record_correction(c, row, is_deleted=1)
    edit_log.record(c, "Tally entry", row["item_name"],
                    edit_log.tally_entry(row["calendar_date"], row["quantity_sold"],
                                         row["transaction_type"], row["order_type"]),
                    None, action=REMOVE)
    c.execute("DELETE FROM Fact_Sales WHERE sale_id = ?", (sale_id,))
    c.commit()
    return jsonify({"ok": True, "deleted": {"sale_id": sale_id}})


def _tally_row(c, sale_id):
    return dbmod.one(c, """
        SELECT f.sale_id, f.product_id, f.quantity_sold, f.imputation_flag, f.tally_date_flag,
               f.correction_id, f.transaction_type, f.order_type, d.calendar_date, p.item_name
        FROM Fact_Sales f
        JOIN Dim_Date d ON d.date_id = f.date_id
        JOIN Dim_Product p ON p.product_id = f.product_id
        WHERE f.sale_id = ?
    """, (sale_id,))


def _record_correction(c, row, calendar_date=None, quantity=None, transaction_type=None,
                       order_type=None, is_deleted=0):
    """For a workbook row, the Tally_Correction step2 will re-apply: the one it
    already has, updated, or a new one naming the row as the workbook has it.
    None for an entry made here, which the pipeline never reloads."""
    if not row["tally_date_flag"]:
        return None
    values = (calendar_date, quantity, transaction_type, order_type, is_deleted)
    if row["correction_id"] and dbmod.one(c, "SELECT 1 AS ok FROM Tally_Correction WHERE correction_id = ?",
                                          (row["correction_id"],)):
        c.execute("""
            UPDATE Tally_Correction SET calendar_date = ?, quantity = ?, transaction_type = ?,
                   order_type = ?, is_deleted = ?, entered_by = ?, date_logged = ?
            WHERE correction_id = ?
        """, (*values, auth.current_user(), datetime.now().isoformat(timespec="seconds"), row["correction_id"]))
        return row["correction_id"]
    cur = c.execute("""
        INSERT INTO Tally_Correction (item_name, original_date, original_quantity, imputation_flag,
            calendar_date, quantity, transaction_type, order_type, is_deleted, entered_by, date_logged)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (row["item_name"], row["calendar_date"], row["quantity_sold"], row["imputation_flag"] or 0,
          *values, auth.current_user(), datetime.now().isoformat(timespec="seconds")))
    return cur.lastrowid


@app.post("/api/tally/import")
def import_tally():
    """Bulk sales-tally entries from a .csv/.xlsx, archived into rawdata/ as
    uploaded. Shaped like the source workbooks step0 reads:

        Date              required, ISO YYYY-MM-DD, not in the future
        Item              required, must match a Dim_Product item_name
        Total Quantity    required, whole number > 0  (aliases: Quantity, Qty)
        Transaction Type  optional, defaults to SALE
        Order Type        optional, for sales: walk-in (default), bulk, pre-order

    Dates must be ISO. DD/MM and MM/DD are refused rather than guessed - with
    both accepted, 05/11/2025 is valid under either reading and lands six
    months apart depending on which won, which is exactly the defect the
    pipeline was cleaned up to remove (README, "Key design decisions").

    Appends, it does not upsert: two tallies of the same item on the same day
    are two real movements. Rows that cannot be used are reported, not dropped.

    Item may be an item's name or any tally-sheet name the vocabulary maps
    onto it. A valid row whose name is neither is HELD (Pending_Import_Row),
    not rejected: because this appends, re-importing the file once the name
    was known would load every other row twice. It is applied when the name
    is settled under "Names to review".

    Because it appends, the same rows are imported once: a second import of
    them is refused with 409 and nothing saved (import_files.py).
    """
    storage = request.files.get("file")
    if storage is None or not storage.filename:
        return jsonify({"ok": False, "error": "Choose a .csv or .xlsx file to import."}), 400
    bad = _accepted_upload(storage)
    if bad:
        return jsonify({"ok": False, "error": bad}), 400

    storage.stream.seek(0)
    try:
        _, rows = _read_table(storage)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc), "saved_to": _archive_upload(storage)}), 400

    # Checked before the file is archived, so a refused copy is not kept.
    digest = import_files.fingerprint(import_files.TALLY, rows)
    prev = import_files.previous(con(), import_files.TALLY, digest)
    if prev:
        return jsonify(import_files.refusal(import_files.TALLY, prev)), 409
    saved = _archive_upload(storage)

    c = con()
    _extend_calendar(c)
    products = _product_index(c)
    dates = {r["calendar_date"]: r["date_id"]
             for r in dbmod.rows(c, "SELECT date_id, calendar_date FROM Dim_Date")}
    today_iso = date.today().isoformat()
    user = auth.current_user()
    imported = 0
    rejected = []
    held = {}

    for i, row in enumerate(rows, start=2):
        item = _pick(row, "Item", "Item Name", "Product", "Canonical Item Name")
        qty = _as_int(_pick(row, "Total Quantity", "Quantity", "Qty", "Units", "Quantity Sold"))
        iso = _as_iso_date(_pick(row, "Date", "Calendar Date", "Sale Date"))
        ttype = str(_pick(row, "Transaction Type", "Type") or "SALE").strip().upper()
        raw_order = _pick(row, "Order Type", "Order", "Sale Type")

        if not item:
            rejected.append({"row": i, "item": "", "reason": "No item name."}); continue
        item = str(item).strip()
        if iso is None:
            rejected.append({"row": i, "item": item,
                             "reason": "Date missing or not ISO YYYY-MM-DD."}); continue
        if iso > today_iso:
            rejected.append({"row": i, "item": item, "reason": "Date is in the future."}); continue
        if iso not in dates:
            rejected.append({"row": i, "item": item,
                             "reason": validation.calendar_gap_message(c, iso)}); continue
        if qty is None or qty <= 0 or qty > validation.MAX_ENTRY_UNITS:
            rejected.append({"row": i, "item": item,
                             "reason": "Quantity must be a whole number from 1 to "
                                       f"{validation.MAX_ENTRY_UNITS:,}."}); continue
        if ttype not in validation.TRANSACTION_TYPES:
            rejected.append({"row": i, "item": item,
                             "reason": f"Unknown transaction type '{ttype}'."}); continue
        order_type = _order_type(ttype, raw_order)
        if order_type is False:
            rejected.append({"row": i, "item": item,
                             "reason": f"Unknown order type '{raw_order}' (walk-in, bulk or pre-order)."}); continue
        pid = _lookup(products, item)
        if pid is None:
            names.hold_row(c, "tally", item, qty, storage.filename, calendar_date=iso,
                           transaction_type=ttype.lower(), entered_by=user, order_type=order_type)
            held[item] = held.get(item, 0) + 1
            continue

        c.execute("""
            INSERT INTO Fact_Sales
                (product_id, date_id, quantity_sold, imputation_flag, tally_date_flag,
                 transaction_type, entered_by, order_type)
            VALUES (?, ?, ?, 0, 0, ?, ?, ?)
        """, (pid, dates[iso], qty, ttype.lower(), user, order_type))
        imported += 1

    refused = _remember_import(c, import_files.TALLY, digest, storage.filename,
                               imported + sum(held.values()))
    if refused:
        return refused
    c.commit()
    return jsonify({
        # `kind` tells the shared import message these are sales, not counts.
        "ok": True, "kind": "sales", "imported": imported, "updated": 0,
        "rejected": rejected[:50], "rejected_total": len(rejected),
        **_held_summary(held),
        "rows_read": len(rows), "saved_to": saved,
    })


# ---------------------------------------------------------------- events

@app.get("/api/events")
def get_events():
    rows = dbmod.rows(con(), "SELECT * FROM Event_Log ORDER BY event_date DESC, event_id DESC")
    for r in rows:
        r["is_local"] = False
        # The interface reads `calendar_date`, as POST's reply already names
        # it; without this the Flag an Event list showed labels with no date.
        r["calendar_date"] = r["event_date"]
    return jsonify(rows)


@app.get("/api/events/labels")
def get_event_labels():
    """Every event name already on record - the published calendar's event
    days (calendar_ranges.csv, read-only) and the Event_Log - so Flag an
    Event can offer them as the staff type. One entry per name, ignoring
    case, newest first; a reviewer's "(date uncertain - verify)" note on the
    calendar file is not part of the name."""
    dated = []
    try:
        with open(DATA_DIR / "calendar_ranges.csv", newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                if (row.get("flag") or "").strip() == "is_event_day":
                    dated.append(((row.get("start_date") or "").strip(), row.get("event_name") or ""))
    except (OSError, KeyError):
        pass
    dated += [(r["event_date"] or "", r["event_name"] or "")
              for r in dbmod.rows(con(), "SELECT event_date, event_name FROM Event_Log")]

    labels, seen = [], set()
    for _day, name in sorted(dated, key=lambda d: d[0], reverse=True):
        name = re.sub(r"\(date uncertain[^)]*\)", "", name).strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            labels.append(name)
    return jsonify(labels)


def _calendar_gap(c, iso_date):
    """Why `iso_date` cannot hold a closure or event, or None when it can.
    Dim_Date is extended to the end of next year first (_extend_calendar), so
    this is a date before the calendar starts or improbably far ahead - and a
    flag on a day with no Dim_Date row would be silently lost."""
    if dbmod.one(c, "SELECT 1 AS ok FROM Dim_Date WHERE calendar_date = ?", (iso_date,)):
        return None
    return validation.calendar_gap_message(c, iso_date)


def _published_event_days():
    """Days calendar_ranges.csv itself marks is_event_day (Paskuhan and the
    like). Read-only - the file is protected (CLAUDE.md). Needed when an event
    moves off a day: that day keeps its flag if the published calendar has
    one there too, exactly as populate_dim_date.py would rebuild it."""
    days = set()
    try:
        with open(DATA_DIR / "calendar_ranges.csv", newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                if (row.get("flag") or "").strip() != "is_event_day":
                    continue
                start = date.fromisoformat(row["start_date"].strip())
                end = date.fromisoformat(row["end_date"].strip())
                while start <= end:
                    days.add(start.isoformat())
                    start += timedelta(days=1)
    except (OSError, ValueError, KeyError):
        pass
    return days


@app.put("/api/events/<int:event_id>")
def edit_event(event_id):
    """Change an event's date, label or description - an upcoming one when the
    calendar shifts, a past one to correct the record (it reaches the
    forecasts at the next pipeline run). {calendar_date, event_name,
    event_description?}.

    Dim_Date follows at once: the new day is flagged, and the old day loses
    its flag unless another logged event or the published calendar still
    puts one there (the same rule populate_dim_date.py rebuilds by)."""
    gate = _needs_admin("Changing an event")
    if gate:
        return gate
    payload = request.get_json(silent=True) or {}
    new_date = str(payload.get("calendar_date") or "").strip()
    name = (payload.get("event_name") or "").strip()
    description = (payload.get("event_description") or "").strip()

    c = con()
    row = dbmod.one(c, "SELECT * FROM Event_Log WHERE event_id = ?", (event_id,))
    if row is None:
        return jsonify({"ok": False, "error": "That event no longer exists."}), 404

    errors = {}
    if not validation.is_iso_date(new_date):
        errors["calendar_date"] = "Date must be YYYY-MM-DD."
    else:
        _extend_calendar(c)
        gap = _calendar_gap(c, new_date)
        if gap:
            errors["calendar_date"] = gap
    if not name:
        errors["event_name"] = "Give the event a label."
    if errors:
        return jsonify({"ok": False, "errors": errors}), 400

    old_date = row["event_date"]
    before = joined(row["event_name"], us_date(old_date), row["event_description"])
    after = joined(name, us_date(new_date), description)
    if before != after:
        edit_log.record(c, "Event", row["event_name"], before, after)
    c.execute("UPDATE Event_Log SET event_date = ?, event_name = ?, event_description = ? "
              "WHERE event_id = ?", (new_date, name, description, event_id))
    c.execute("UPDATE Dim_Date SET is_event_day = 1 WHERE calendar_date = ?", (new_date,))
    if old_date != new_date:
        _refresh_event_flag(c, old_date)
    c.commit()
    return jsonify({"ok": True, "event": {
        "event_id": event_id, "event_date": new_date, "calendar_date": new_date,
        "event_name": name, "event_description": description, "previous_date": old_date,
    }})


def _refresh_event_flag(c, iso_date):
    """Dim_Date.is_event_day for one day, from what is still there: another
    logged event, or the published calendar (populate_dim_date.py's rule)."""
    still = c.execute("SELECT 1 FROM Event_Log WHERE event_date = ? LIMIT 1",
                      (iso_date,)).fetchone() or iso_date in _published_event_days()
    c.execute("UPDATE Dim_Date SET is_event_day = ? WHERE calendar_date = ?",
              (1 if still else 0, iso_date))


@app.delete("/api/events/<int:event_id>")
def delete_event(event_id):
    """Remove an event - an upcoming one that was cancelled, or a past one
    that was logged by mistake. A past removal reaches the forecasts at the
    next pipeline run."""
    gate = _needs_admin("Removing an event")
    if gate:
        return gate
    c = con()
    row = dbmod.one(c, "SELECT event_date, event_name, event_description FROM Event_Log WHERE event_id = ?",
                    (event_id,))
    if row is None:
        return jsonify({"ok": False, "error": "That event no longer exists."}), 404
    edit_log.record(c, "Event", row["event_name"],
                    joined(row["event_name"], us_date(row["event_date"]), row["event_description"]),
                    None, action=REMOVE)
    c.execute("DELETE FROM Event_Log WHERE event_id = ?", (event_id,))
    _refresh_event_flag(c, row["event_date"])
    c.commit()
    return jsonify({"ok": True, "deleted": {"event_id": event_id, "calendar_date": row["event_date"],
                                            "event_name": row["event_name"]}})


@app.post("/api/events")
def add_event():
    payload = request.get_json(silent=True) or {}
    calendar_date = payload.get("calendar_date")
    event_name = (payload.get("event_name") or "").strip()
    event_description = (payload.get("event_description") or "").strip()

    errors = {}
    if not calendar_date:
        errors["calendar_date"] = "Pick a date."
    elif not validation.is_iso_date(calendar_date):
        # Stored as given, and read back by populate_dim_date.py on every
        # pipeline run - one malformed date used to fail every later run.
        errors["calendar_date"] = "Date must be YYYY-MM-DD."
    if not event_name:
        errors["event_name"] = "Give the event a label."
    if errors:
        return jsonify({"ok": False, "errors": errors}), 400

    c = con()
    _extend_calendar(c)     # see set_closure
    cur = c.execute("""
        INSERT INTO Event_Log (event_date, event_name, event_description, created_by, date_logged)
        VALUES (?, ?, ?, ?, ?)
    """, (calendar_date, event_name, event_description, auth.current_user(),
          datetime.now().isoformat(timespec="seconds")))
    c.execute("UPDATE Dim_Date SET is_event_day = 1 WHERE calendar_date = ?", (calendar_date,))
    c.commit()

    event = {
        "event_id": cur.lastrowid,
        "event_date": calendar_date,
        "calendar_date": calendar_date,
        "event_name": event_name,
        "event_description": event_description,
        "created_by": auth.current_user(),
        "is_local": False,
    }
    return jsonify({"ok": True, "event": event})


# -------------------------------------------------------------- forecast

def _forecastable_ids(c):
    """product_ids step4_forecast_model.py produced a forecast for.

    Empty when the pipeline has not run. Callers must read that as "no
    restriction is knowable yet", not as "nothing qualifies"."""
    if not _has_forecast_table(c):
        return set()
    return {r["product_id"] for r in dbmod.rows(
        c, "SELECT DISTINCT product_id FROM Result_Forecast "
           "WHERE model_type IS NOT 'policy_rate'")}


def _monthly_history(c, product_ids, until=None):
    """Observed units per month, summed over exactly `product_ids`, with the
    number of days the store tallied in that month.

    Sent alongside a forecast so the Demand Forecast chart can show the months
    leading up to it. Callers pass the same items the forecast covers - for
    the category model every product in its forecast_category, for the
    sum-of-items fallback only the Fast contributors - so the history and the
    forecast on one chart are totals of the same thing.

    `tally_days` is what lets the chart put a month on the same axis as the
    daily forecast (units / tally_days = units per day). It counts every day
    the store tallied ANY sales, from these items' first sale on: a tally day
    with no row for these items is a real zero and belongs in the average. A
    month nobody tallied at all is simply absent.

    `until` (an ISO date) stops the history where the forecast's own training
    data stops - the category model trims the zero-padded days after the last
    sale (its `history_end`), and averaging those days into the last month
    would show a dip that is not in the data the forecast was made from."""
    ids = list(product_ids)
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    return dbmod.rows(c, f"""
        WITH tally AS (
            SELECT DISTINCT d.calendar_date AS date, d.date_id
            FROM Fact_Sales f JOIN Dim_Date d ON d.date_id = f.date_id
            WHERE {dbmod.SALE_ONLY}
        ),
        mine AS (
            SELECT f.date_id, SUM(f.quantity_sold) AS units
            FROM Fact_Sales f WHERE f.product_id IN ({marks}) AND {dbmod.SALE_ONLY}
            GROUP BY f.date_id
        ),
        first_sale AS (
            SELECT MIN(t.date) AS date
            FROM tally t JOIN mine m ON m.date_id = t.date_id
            WHERE m.units > 0
        )
        SELECT substr(t.date, 1, 7) AS month,
               SUM(COALESCE(m.units, 0)) AS units,
               COUNT(*) AS tally_days
        FROM tally t LEFT JOIN mine m ON m.date_id = t.date_id
        WHERE t.date >= (SELECT date FROM first_sale)
          AND (? IS NULL OR t.date <= ?)
        GROUP BY 1 ORDER BY 1
    """, [*ids, until, until])


def _has_forecast_table(c):
    tables = {r[0] for r in c.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    return "Result_Forecast" in tables and c.execute(
        "SELECT COUNT(*) FROM Result_Forecast "
        "WHERE model_type IS NOT 'policy_rate'").fetchone()[0] > 0


# No column in Dim_Product says whether an item is still stocked - `is_active`
# is 1 for every one of the 519 products, and `payment_status` is "UNKNOWN" for
# the items this would matter for, so neither is a usable signal. This infers
# it instead: an item with no recorded sale in the last year is flagged as
# likely no longer stocked, so the screen can say so instead of showing a
# near-zero forecast with no explanation. It is a heuristic, not a confirmed
# status - a slow, genuinely seasonal item could trip it too, which is why the
# wording below says "likely" and gives the actual last-sale date to check.
DISCONTINUED_DAYS = 365


def _last_sale_date(c, product_id):
    """The most recent date this product recorded a real (>0) sale, or None
    if it never has."""
    row = dbmod.one(c, f"""
        SELECT MAX(d.calendar_date) AS d
        FROM Fact_Sales f JOIN Dim_Date d ON d.date_id = f.date_id
        WHERE f.product_id = ? AND f.quantity_sold > 0 AND {dbmod.SALE_ONLY}
    """, (product_id,))
    return row["d"] if row else None


def _discontinued_flags(last_sale_date, reference_date):
    """(days_since_last_sale, likely_discontinued) as of `reference_date`
    (a forecast's own snapshot_date/history_end, not wall-clock "now" - the
    calendar here runs past the real date). Never having sold at all counts
    as likely discontinued too, though that should not occur for a Fast item."""
    if not last_sale_date or not reference_date:
        return None, last_sale_date is None
    days = (date.fromisoformat(reference_date) - date.fromisoformat(last_sale_date)).days
    return days, days >= DISCONTINUED_DAYS


# Wording is aimed at the person using the dashboard, not at whoever wrote the
# ETL: from the frontend there is exactly one action that fixes this, and it is
# the Tally Interface's pipeline runner.
FORECAST_PENDING_REASON = (
    "The pipeline has not been run yet, please run it from the tally interface and this page will automatically display the results."
)

_FORECAST_PENDING = {
    "available": False,
    "reason": FORECAST_PENDING_REASON,
    "data": None,
}


# ------------------------------------------------------ forecast guidance

# Flagged dates no more than this many days apart are one window: a weekend or
# a holiday inside an exam week must not split it, and two exam periods two
# months apart must not merge into one "10/09 to 12/20" stretch.
WINDOW_GAP_DAYS = 3

GUIDANCE_DAYS = 30            # the horizon the forecast and the advice cover
REORDER_LIST_LIMIT = 8        # items named in a category's "reorder these" list


def _date_runs(dates, gap=WINDOW_GAP_DAYS):
    """ISO dates -> [{"start", "end", "days"}], one per unbroken window."""
    runs = []
    for d in sorted(set(dates)):
        if runs and (date.fromisoformat(d) - date.fromisoformat(runs[-1]["end"])).days <= gap:
            runs[-1]["end"] = d
            runs[-1]["days"] += 1
        else:
            runs.append({"start": d, "end": d, "days": 1})
    return runs


def _calendar_window(c, start, end):
    """What the school calendar and the event log hold between two dates:
    the calendar signals the forecast is fitted on, so the advice can name
    them rather than leave a spike on the chart unexplained."""
    days = dbmod.rows(c, """
        SELECT calendar_date, is_store_closed, is_enrollment_period, is_exam_week, is_sem_break
        FROM Dim_Date WHERE calendar_date BETWEEN ? AND ? ORDER BY calendar_date
    """, (start, end))
    events = dbmod.rows(c, """
        SELECT event_date AS date, event_name AS name FROM Event_Log
        WHERE event_date BETWEEN ? AND ? ORDER BY event_date
    """, (start, end)) if "Event_Log" in _table_names(c) else []

    def runs(col):
        return _date_runs([d["calendar_date"] for d in days if d[col]])

    return {
        "start": start, "end": end,
        "enrollment": runs("is_enrollment_period"),
        "exams": runs("is_exam_week"),
        "sem_break": runs("is_sem_break"),
        "closed_days": sum(1 for d in days if d["is_store_closed"]),
        "events": events,
    }


# calendar_ranges.csv's flags, as the forecast chart's points name them.
CALENDAR_MARK_KINDS = {"is_store_closed": "closed", "is_event_day": "event",
                       "is_enrollment_period": "enrollment", "is_exam_week": "exams",
                       "is_sem_break": "break"}


def _calendar_marks(c, start, end):
    """What the calendar names between two dates, for the points on the
    forecast chart: [{start, end, name, kind}] soonest first, each clipped to
    the window. From the school calendar (calendar_ranges.csv, read-only), the
    events staff flagged and the closures they recorded. A reviewer's "(date
    uncertain - verify)" note on the calendar file is not part of the name."""
    marks = []

    def add(a, b, name, kind):
        name = re.sub(r"\(date uncertain[^)]*\)", "", name or "").strip()
        if name and a and b and a <= end and b >= start:
            marks.append({"start": max(a, start), "end": min(b, end), "name": name, "kind": kind})

    try:
        with open(DATA_DIR / "calendar_ranges.csv", newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                kind = CALENDAR_MARK_KINDS.get((row.get("flag") or "").strip())
                if kind:
                    add((row.get("start_date") or "").strip(), (row.get("end_date") or "").strip(),
                        row.get("event_name"), kind)
    except (OSError, KeyError):
        app.logger.warning("could not read calendar_ranges.csv for the forecast chart")

    tables = _table_names(c)
    if "Event_Log" in tables:
        for r in dbmod.rows(c, "SELECT event_date, event_name FROM Event_Log"):
            add(r["event_date"], r["event_date"], r["event_name"], "event")
    if "Closure_Log" in tables:
        for r in dbmod.rows(c, "SELECT closure_date, reason FROM Closure_Log WHERE is_closed = 1"):
            add(r["closure_date"], r["closure_date"], r["reason"] or "Store closed", "closed")

    unique = {(m["start"], m["end"], m["name"].lower()): m for m in marks}
    return sorted(unique.values(), key=lambda m: (m["start"], m["end"]))


def _chart_marks(c, forecast):
    """The calendar entries to draw on a forecast's chart. Over the forecast's
    own dates, not the advice's window from today: the chart starts the day
    after the last sale."""
    return _calendar_marks(c, forecast[0]["forecast_date"], forecast[-1]["forecast_date"]) if forecast else []


def _busiest_week(rows, total):
    """The 7 consecutive forecast days with the most demand."""
    if len(rows) < 7 or total <= 0:
        return None
    sums = [sum(r["yhat"] for r in rows[i:i + 7]) for i in range(len(rows) - 6)]
    i = max(range(len(sums)), key=sums.__getitem__)
    return {"start": rows[i]["forecast_date"][:10], "end": rows[i + 6]["forecast_date"][:10],
            "units": round(sums[i], 1), "share": round(sums[i] / total, 3)}


def _item_stock_advice(pid, stats, reorder, rate, total, high, today):
    """Stock against the forecast for one item, and the one thing to do.

    Dates are projected from TODAY at the forecast's average daily rate, not
    along the forecast's own dates: the forecast starts the day after the last
    tally, which can be weeks ago, and "order by" a date already gone is no
    advice at all. The reorder point and the suggested quantity are
    Result_Prescriptive's (shared with Reorder Alerts via _reorder_items), so
    this page and that one cannot disagree about an item."""
    st = stats.get(pid, {})
    r = reorder.get(pid)
    stock = st.get("current_stock")
    rop = r["reorder_point"] if r else None
    out = {
        "current_stock": stock, "stock_as_of": st.get("stock_as_of"), "reorder_point": rop,
        "days_cover": None, "runs_out_on": None, "order_by": None,
        "suggested_order_qty": r["suggested_order_qty"] if r else None,
        "to_cover_30d": None, "to_cover_30d_high": None,
    }
    if total < 0.5:
        return out, "no_demand"
    if stock is None:
        return out, "count_stock"

    out["to_cover_30d"] = max(0, math.ceil(total - stock))
    out["to_cover_30d_high"] = max(0, math.ceil(high - stock))
    if rate > 0:
        out["days_cover"] = round(stock / rate, 1)
        out["runs_out_on"] = (today + timedelta(days=int(stock / rate))).isoformat()
        if rop is not None and stock > rop:
            out["order_by"] = (today + timedelta(days=int((stock - rop) / rate))).isoformat()

    if r and r["needs_reorder"]:
        return out, "reorder_now"
    if out["order_by"] and out["order_by"] <= (today + timedelta(days=GUIDANCE_DAYS - 1)).isoformat():
        return out, "order_by"
    if out["to_cover_30d"] > 0:
        return out, "short"                    # no ROP to warn earlier, but the month outruns stock
    if out["to_cover_30d_high"] > 0:
        return out, "watch"                    # covers the expected month, not a busy one
    return out, "covered"


def _category_stock_advice(product_ids, stats, reorder, total):
    """A category's stock position is the items in it: which of them are at
    their reorder point now, from the same rule as Reorder Alerts. Category
    stock is not summed against the category forecast - counts exist for only
    some items, and a partial sum against a whole-category figure would make
    every category look short."""
    ids = set(product_ids)
    counted = sum(1 for pid in ids if stats.get(pid, {}).get("current_stock") is not None)
    due = sorted((reorder[pid] for pid in ids if pid in reorder and reorder[pid]["needs_reorder"]),
                 key=lambda i: -i["suggested_order_qty"])
    out = {
        "items_total": len(ids), "items_counted": counted,
        "reorder_now_total": len(due),
        "reorder_units_total": sum(i["suggested_order_qty"] for i in due),
        "reorder_now": [{k: i[k] for k in ("product_id", "item_name", "supplier_name", "current_stock",
                                           "reorder_point", "suggested_order_qty")}
                        for i in due[:REORDER_LIST_LIMIT]],
    }
    if total < 0.5:
        return out, "no_demand"
    if due:
        return out, "reorder_items"
    if counted == 0:
        return out, "count_stock"
    return out, "covered"


_store_stock_held = [None]               # [(key, value)], swapped in whole across threads


def _store_stock_key():
    """Changes whenever anything compute_stats or _reorder_items read could
    have: the database (a commit lands in the -wal file, a checkpoint in the
    main file - by this app or by the pipeline's own process), the inventory
    workbook, and the date. An empty -wal is left out: every connection
    creates one on opening and deletes it on closing, so its time moves on
    every request while it holds nothing."""
    parts = [date.today().isoformat()]
    for path in (dbmod.DB_PATH, Path(f"{dbmod.DB_PATH}-wal"), dbmod.INVENTORY_CSV):
        try:
            st = path.stat()
            parts.append((st.st_mtime_ns, st.st_size) if st.st_size else None)
        except OSError:
            parts.append(None)
    return tuple(parts)


def _store_stock(c):
    """(compute_stats, _reorder_items by product_id) for the whole store, as
    the forecast guidance reads them. Working them out takes over a second and
    every item and category forecast needs the same answer, so it is kept
    until the data under it changes (_store_stock_key) - which is what lets
    the Demand Forecast page load every forecast up front. The callers only
    read it."""
    key = _store_stock_key()
    held = _store_stock_held[0]
    if held is None or held[0] != key:
        stats, _ = catalog.compute_stats(c)
        reorder = {i["product_id"]: i for i in (_reorder_items(c) or [])}
        held = (key, (stats, reorder))
        _store_stock_held[0] = held
    return held[1]


def _forecast_guidance(c, forecast, history, product_ids, single_item, rmse=None):
    """The forecast chart, read out in plain terms for whoever orders stock:
    how much to expect, against what has been selling, when the busy days
    are, what the calendar holds, and what to do about stock.

    Everything here is derived from numbers the pipeline already produced
    (Result_Forecast / Result_Category_Forecast, Result_Prescriptive, the
    stock counts) - it explains them, it does not add a second forecast.
    Returns None when there is nothing to read."""
    rows = [r for r in forecast if r.get("yhat") is not None]
    if not rows:
        return None
    n = len(rows)
    total = sum(r["yhat"] for r in rows)
    low = sum(r["yhat"] if r.get("yhat_lower") is None else r["yhat_lower"] for r in rows)
    high = sum(r["yhat"] if r.get("yhat_upper") is None else r["yhat_upper"] for r in rows)
    # An item's daily band is one day's spread repeated on every day (step4),
    # so its 30-day sum overstates the range several times over. With the
    # item's own 30-day RMSE the range is total +/- RMSE instead - the rule
    # the category band follows, and the range the Expected Demand table shows
    # for the same item (_range_30d), so the two pages cannot disagree.
    band = _range_30d(total, rmse)
    if band:
        low, high = band["low"], band["high"]
    rate = total / n
    today = date.today()
    start, end = rows[0]["forecast_date"][:10], rows[-1]["forecast_date"][:10]

    # The last month on record, as units per tally day - the same axis the
    # chart puts history on, so "up 20%" matches what the eye sees there.
    recent = next((h for h in reversed(history or []) if h.get("tally_days")), None)
    recent_rate = recent["units"] / recent["tally_days"] if recent else None

    # Calendar for the days the advice is about: the coming 30 from today, or
    # the forecast's own window when that has not started yet.
    cal_start = max(today.isoformat(), start)
    cal_end = (date.fromisoformat(cal_start) + timedelta(days=GUIDANCE_DAYS - 1)).isoformat()

    stats, reorder = _store_stock(c)
    if single_item:
        stock, action = _item_stock_advice(product_ids[0], stats, reorder, rate, total, high, today)
    else:
        stock, action = _category_stock_advice(product_ids, stats, reorder, total)

    return {
        "window": {"start": start, "end": end, "days": n, "passed": end < today.isoformat()},
        "expected": {"total": round(total, 1), "low": round(low, 1), "high": round(high, 1),
                     "per_day": round(rate, 2)},
        "recent": ({"month": recent["month"], "per_day": round(recent_rate, 2)} if recent else None),
        "change_pct": (round(100 * (rate - recent_rate) / recent_rate) if recent_rate else None),
        "busiest_week": _busiest_week(rows, total),
        "calendar": _calendar_window(c, cal_start, cal_end),
        "scope": "item" if single_item else "category",
        "stock": stock,
        "action": action,
        "today": today.isoformat(),
    }


@app.get("/api/forecast")
def get_forecast_general():
    c = con()
    if not _has_forecast_table(c):
        return jsonify(_FORECAST_PENDING)
    # Return a summary: list of product_ids that have forecasts
    products_with_forecast = dbmod.rows(c, """
        SELECT DISTINCT rf.product_id, p.item_name, p.fsn_class, p.is_hvl,
               rf.model_type, rf.is_heuristic, rf.snapshot_date
        FROM Result_Forecast rf
        JOIN Dim_Product p ON p.product_id = rf.product_id
        WHERE rf.model_type IS NOT 'policy_rate'
        GROUP BY rf.product_id
    """)
    return jsonify({
        "available": True,
        "reason": None,
        "data": {
            "product_count": len(products_with_forecast),
            "products": products_with_forecast,
        },
    })


def _compare_source(scope):
    """(forecast table, metrics table, extra WHERE, extra args) for the model
    asked for with ?model= (forecast_models.source): the main tables for the
    recommended model or none, the comparison tables filtered on `model`
    otherwise. Raises ValueError for a model not offered."""
    model = request.args.get("model") or None
    compare = forecast_models.source(scope, model)
    if compare is None:
        main = {forecast_models.ITEM: ("Result_Forecast", "Result_Forecast_Metrics"),
                forecast_models.CATEGORY: ("Result_Category_Forecast", "Result_Category_Forecast_Metrics")}
        return (*main[scope], "", ())
    return (*compare, " AND model = ?", (model,))


def _model_metrics(c, scope, key):
    """Every offered model's overall walk-forward check for one item
    (scope 'item', key = product_id) or category (key = its name): the
    Demand Forecast page's comparison of models in the (i) by the Reliable
    tag. [{id, label, recommended, made, n_obs, mae, mape, wape, mase,
    beats_naive_mae}] in the offered order; the figures are null for a model
    Run Forecast has not made (or could not check) for this one.

    wape is the weighted percent error over the same past 30-day checks the
    Actual vs Predicted dialog shows: total units missed / total units sold
    x 100. Unlike mape, a period that sold very little cannot blow it up."""
    tables = _table_names(c)
    key_col = "product_id" if scope == forecast_models.ITEM else "forecast_category"
    main = {forecast_models.ITEM: "Result_Forecast_Metrics",
            forecast_models.CATEGORY: "Result_Category_Forecast_Metrics"}[scope]
    compare = forecast_models.COMPARE_TABLES[scope][1]
    found = {}
    for table, extra in ((main, ""), (compare, ", model")):
        if table not in tables:
            continue
        cols = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
        mase = "mase" if "mase" in cols else "NULL AS mase"
        for r in dbmod.rows(c, f"""
                SELECT n_obs, mae, mape, {mase}, beats_naive_mae{extra} FROM {table}
                WHERE {key_col} = ? AND period_scope = 'overall'""", (key,)):
            found[r.pop("model", None) or forecast_models.DEFAULTS[scope]] = r
    wape = {}
    if forecast_models.CHECK_TABLE in tables:
        for r in dbmod.rows(c, f"""
                SELECT model, SUM(ABS(pred_30d - actual_30d)) AS missed, SUM(actual_30d) AS sold
                FROM {forecast_models.CHECK_TABLE}
                WHERE scope = ? AND series_key = ? GROUP BY model""", (scope, str(key))):
            if r["sold"]:
                wape[r["model"]] = r["missed"] / r["sold"] * 100
    return [{"id": o["id"], "label": o["label"], "recommended": bool(o.get("recommended")),
             "made": o["id"] in found,
             **(found.get(o["id"]) or dict.fromkeys(("n_obs", "mae", "mape", "mase", "beats_naive_mae"))),
             "wape": wape.get(o["id"]) if o["id"] in found else None}
            for o in forecast_models.OPTIONS[scope]]


NOT_MADE_YET = ("This model's forecast has not been made yet. Choose Run Forecast in the Tally "
                "Interface's Update Analytics tab: it makes every model's forecast for comparison.")


@app.get("/api/forecast/<int:product_id>")
def get_forecast(product_id):
    """One item's forecast. ?model= shows another model's, for the Demand
    Forecast page's comparison (forecast_models.py); without it, the
    recommended model's, which the rest of the dashboard uses."""
    c = con()
    if not _has_forecast_table(c):
        return jsonify(_FORECAST_PENDING)
    try:
        f_table, m_table, which, which_args = _compare_source(forecast_models.ITEM)
    except ValueError as exc:
        return jsonify({"available": False, "reason": str(exc), "data": None}), 400
    tables = _table_names(c)
    if f_table not in tables:
        return jsonify({"available": False, "reason": NOT_MADE_YET, "data": None})

    forecast_rows = dbmod.rows(c, f"""
        SELECT forecast_date, yhat, yhat_lower, yhat_upper,
               model_type, is_heuristic, snapshot_date
        FROM {f_table}
        WHERE product_id = ? AND model_type IS NOT 'policy_rate'{which}
        ORDER BY forecast_date
    """, (product_id, *which_args))

    if not forecast_rows:
        return jsonify({
            "available": False,
            "reason": NOT_MADE_YET if which else f"No forecast exists for product {product_id}.",
            "data": None,
        })

    metrics = []
    if m_table in tables:
        # mase / naive_mase arrived later (step4 adds them to an existing
        # table), so they are read only where the columns are there.
        cols = {r[1] for r in c.execute(f"PRAGMA table_info({m_table})")}
        mase = ", ".join(m if m in cols else f"NULL AS {m}" for m in ("mase", "naive_mase"))
        metrics = dbmod.rows(c, f"""
            SELECT tier, validation_method, period_scope, n_obs,
                   mae, rmse, mape, naive_mae, naive_rmse, naive_mape, {mase},
                   beats_naive_mae, meets_mape_threshold, snapshot_date
            FROM {m_table}
            WHERE product_id = ?{which}
        """, (product_id, *which_args))

    product = dbmod.one(c,
        "SELECT item_name, fsn_class, is_hvl FROM Dim_Product WHERE product_id = ?",
        (product_id,))

    snapshot_date = forecast_rows[0]["snapshot_date"]
    last_sale_date = _last_sale_date(c, product_id)
    days_since_last_sale, likely_discontinued = _discontinued_flags(last_sale_date, snapshot_date)
    history = _monthly_history(c, [product_id])
    overall = next((m for m in metrics if m["period_scope"] == "overall"), None)
    rmse = overall["rmse"] if overall else None
    total = sum(r["yhat"] or 0 for r in forecast_rows)

    return jsonify({
        "available": True,
        "reason": None,
        "data": {
            "product_id": product_id,
            "item_name": product["item_name"] if product else None,
            "fsn_class": product["fsn_class"] if product else None,
            "is_hvl": product["is_hvl"] if product else 0,
            "model_type": forecast_rows[0]["model_type"],
            "model_label": forecast_models.label(forecast_models.ITEM, forecast_rows[0]["model_type"]),
            "is_heuristic": bool(forecast_rows[0]["is_heuristic"]),
            "snapshot_date": snapshot_date,
            "last_sale_date": last_sale_date,
            "days_since_last_sale": days_since_last_sale,
            "likely_discontinued": likely_discontinued,
            "forecast": forecast_rows,
            "history": history,
            "metrics": metrics,
            "model_metrics": _model_metrics(c, forecast_models.ITEM, product_id),
            "checks": _forecast_checks(c, forecast_models.ITEM, product_id),
            "sold_since": _sold_since_forecast(c, [product_id], forecast_rows),
            "calendar_marks": _chart_marks(c, forecast_rows),
            "range_30d": _range_30d(total, rmse),
            "guidance": _forecast_guidance(c, forecast_rows, history, [product_id],
                                           single_item=True, rmse=rmse),
        },
    })


def _table_names(c):
    return {r[0] for r in c.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


def _forecast_checks(c, scope, key):
    """Actual vs predicted (the adviser, Nov 2026): each past 30-day period
    the shown model was checked on - what it forecast, what sold, and what
    simply repeating the last 30 days would have said - oldest first, from
    the same run that wrote its accuracy figures (forecast_options.CHECK_TABLE).
    None when Run Forecast has not saved them yet, [] when this item or
    category could not be checked."""
    if forecast_models.CHECK_TABLE not in _table_names(c):
        return None
    model = request.args.get("model") or forecast_models.DEFAULTS[scope]
    return dbmod.rows(c, f"""
        SELECT start_date, end_date, actual_30d, pred_30d, naive_30d
        FROM {forecast_models.CHECK_TABLE}
        WHERE scope = ? AND model = ? AND series_key = ?
        ORDER BY fold
    """, (scope, model, str(key)))


def _sold_since_forecast(c, product_ids, forecast_rows):
    """Walk-in units sold on each forecast day already tallied - the actuals
    drawn over the forecast as they come in. Walk-in only, as the forecast
    is (scripts/order_types.py). [] until a day after the forecast was made
    has a tally; Run Analytics then makes a new forecast from them.

    A day counts as tallied when the store recorded a sale of anything that
    day: Fact_Sales carries zero rows for untallied days too, and those are
    not days of zero demand (forecasting/day_kinds.py). On a tallied day these
    items can still have sold 0, which is shown."""
    if not product_ids or not forecast_rows:
        return []
    first, last = forecast_rows[0]["forecast_date"], forecast_rows[-1]["forecast_date"]
    ids = ",".join("?" * len(product_ids))
    return dbmod.rows(c, f"""
        WITH tallied AS (
            SELECT DISTINCT f.date_id FROM Fact_Sales f JOIN Dim_Date d ON d.date_id = f.date_id
            WHERE {dbmod.SALE_ONLY} AND f.quantity_sold > 0 AND d.calendar_date BETWEEN ? AND ?)
        SELECT d.calendar_date AS date,
               COALESCE(SUM(CASE WHEN f.product_id IN ({ids}) AND {order_types.walk_in_only(c)}
                                 THEN f.quantity_sold END), 0) AS units
        FROM tallied t JOIN Dim_Date d ON d.date_id = t.date_id
        LEFT JOIN Fact_Sales f ON f.date_id = t.date_id AND {dbmod.SALE_ONLY}
        GROUP BY 1 ORDER BY 1
    """, (first, last, *product_ids))


def _range_30d(total, rmse):
    """The likely 30-day range: the forecast plus or minus its usual miss
    (RMSE) over its own walk-forward 30-day checks, never below zero - the
    same rule the category model's band follows (step4c spreads its RMSE
    across the days, so the summed daily bounds are total +/- RMSE). None
    when the forecast has no checks to size it from."""
    if total is None or rmse is None:
        return None
    return {"low": round(max(total - rmse, 0.0), 1), "high": round(total + rmse, 1),
            "rmse": round(rmse, 1)}


def _item_rmse(c, product_ids):
    """product_id -> overall 30-day RMSE from Result_Forecast_Metrics.

    Not the item's daily band in Result_Forecast: step4 sets that to one
    day's standard deviation on EVERY day, so 30 of them summed is a range
    several times wider than the item's real 30-day miss."""
    if not product_ids or "Result_Forecast_Metrics" not in _table_names(c):
        return {}
    marks = ",".join("?" * len(product_ids))
    return {r["product_id"]: r["rmse"] for r in dbmod.rows(c, f"""
        SELECT product_id, rmse FROM Result_Forecast_Metrics
         WHERE period_scope = 'overall' AND rmse IS NOT NULL AND product_id IN ({marks})
    """, tuple(product_ids))}


def _attach_ranges(c, contributors):
    """Give each contributor its likely 30-day range (see _range_30d)."""
    rmse = _item_rmse(c, [r["product_id"] for r in contributors])
    for r in contributors:
        r["range_30d"] = _range_30d(r.get("yhat_30d"), rmse.get(r["product_id"]))
    return contributors


def _category_contributors(c, category):
    """The category's Fast items that have their own forecast, biggest first.

    `last_sale_date` rides along so the caller can flag an item that likely
    is not stocked any more (see DISCONTINUED_DAYS / _discontinued_flags) -
    computed here as one query rather than one round trip per contributor."""
    return dbmod.rows(c, """
        SELECT p.product_id, p.item_name, p.fsn_class, p.is_hvl,
               COALESCE(p.supplier_name, ?) AS supplier_name,
               SUM(f.yhat) AS yhat_30d,
               (SELECT MAX(d.calendar_date) FROM Fact_Sales f2
                JOIN Dim_Date d ON d.date_id = f2.date_id
                WHERE f2.product_id = p.product_id AND f2.quantity_sold > 0
                  AND LOWER(COALESCE(f2.transaction_type, 'sale')) = 'sale') AS last_sale_date
        FROM Result_Forecast f
        JOIN Dim_Product p ON p.product_id = f.product_id
        WHERE p.category = ? AND f.model_type IS NOT 'policy_rate'
        GROUP BY p.product_id
        ORDER BY yhat_30d DESC
    """, (catalog.UNATTRIBUTED, category))


def _flag_discontinued(contributors, reference_date):
    """Adds days_since_last_sale / likely_discontinued to each contributor
    row in place, as of the category's own reference date. Returns the same
    list for a fluent call at the point contributors are built."""
    for r in contributors:
        r["days_since_last_sale"], r["likely_discontinued"] = \
            _discontinued_flags(r.get("last_sale_date"), reference_date)
    return contributors


def _category_counts(c, category):
    return dbmod.one(c, """
        SELECT COUNT(*) AS n_products,
               SUM(CASE WHEN fsn_class='F' THEN 1 ELSE 0 END) AS n_fast
        FROM Dim_Product WHERE category = ?
    """, (category,))


@app.get("/api/forecast/categories")
def get_forecast_categories():
    """The categories that have a category-level forecast, biggest first.

    The Demand Forecast screen builds its category picker from this. It used
    to derive the picker from the Fast items that have a forecast, which left
    out any category with no Fast item at all (Home & Novelty, Apparel
    Accessories) even though those categories do sell."""
    c = con()
    rows = []
    if "Result_Category_Forecast" in _table_names(c):
        rows = dbmod.rows(c, """
            SELECT forecast_category AS category, SUM(yhat) AS total_30d,
                   MIN(model_type) AS model_type, MIN(snapshot_date) AS snapshot_date
            FROM Result_Category_Forecast
            GROUP BY forecast_category
            ORDER BY total_30d DESC
        """)
    if not rows:
        return jsonify({"available": False, "reason": FORECAST_PENDING_REASON, "data": None})
    return jsonify({"available": True, "reason": None, "data": {"categories": rows}})


@app.get("/api/forecast/category/<path:category>")
def get_forecast_category(category):
    """The 30-day forecast for a whole category.

    Served from Result_Category_Forecast (scripts/step4c_category_forecast.py):
    the category's sales are added up FIRST and that total is forecast, which
    covers every item in the category and measured more accurate than adding
    up item forecasts (see that script's docstring for the comparison). The
    response carries its own walk-forward `metrics` so the screen can say how
    far off it has typically been.

    `contributors` are the Fast items that have their own forecast, from
    Result_Forecast. They are a breakdown, NOT the parts of the total: each
    item is forecast on its own (step4), only Fast items are forecast at all,
    and the category model uses a different window, so the two do not add up.
    `contributors_total_30d` carries the items' own sum so the screen can show
    both numbers, and `source` tells it which shape it is looking at.

    When the category table is absent or has nothing for this category (the
    pipeline has not run step4c, or an older database), this falls back to the
    previous behaviour - the SUM of the Fast items' forecasts - and reports
    `source: "sum_of_items"` so the screen can word it accordingly.

    ?model= shows another model's category forecast, for the page's
    comparison (forecast_models.py); one not made yet says so rather than
    falling back to anything.
    """
    c = con()
    tables = _table_names(c)
    try:
        f_table, m_table, which, which_args = _compare_source(forecast_models.CATEGORY)
    except ValueError as exc:
        return jsonify({"available": False, "reason": str(exc), "data": None}), 400
    cat_rows = []
    if f_table in tables:
        cat_rows = dbmod.rows(c, f"""
            SELECT forecast_date, yhat, yhat_lower, yhat_upper
            FROM {f_table}
            WHERE forecast_category = ?{which}
            ORDER BY forecast_date
        """, (category, *which_args))
    if not cat_rows:
        if which:
            return jsonify({"available": False, "reason": NOT_MADE_YET, "data": None})
        return _category_forecast_from_items(c, category)

    head = dbmod.one(c, f"""
        SELECT model_type, is_heuristic, snapshot_date, history_end
        FROM {f_table} WHERE forecast_category = ?{which} LIMIT 1
    """, (category, *which_args))
    metrics = []
    if m_table in tables:
        metrics = dbmod.rows(c, f"""
            SELECT validation_method, period_scope, n_obs, mae, rmse, mape, mase,
                   naive_mae, naive_mase, beats_naive_mae, mean_actual_30d
            FROM {m_table} WHERE forecast_category = ?{which}
        """, (category, *which_args))
    contributors = _category_contributors(c, category) if _has_forecast_table(c) else []
    _flag_discontinued(contributors, head["history_end"])
    _attach_ranges(c, contributors)
    meta = _category_counts(c, category)
    # History for the chart covers the same items the category model was
    # trained on: every product whose forecast_category this is, with a blank
    # one counted as "Uncategorised" - step4c_category_forecast.py's RESIDUE.
    series_ids = [r["product_id"] for r in dbmod.rows(c, """
        SELECT product_id FROM Dim_Product
        WHERE COALESCE(forecast_category, 'Uncategorised') = ?
    """, (category,))]
    history = _monthly_history(c, series_ids, until=head["history_end"])

    return jsonify({
        "available": True,
        "reason": None,
        "data": {
            "category": category,
            "source": "category_model",
            "model_type": head["model_type"],
            "model_label": forecast_models.label(forecast_models.CATEGORY, head["model_type"]),
            "snapshot_date": head["snapshot_date"],
            "history_end": head["history_end"],
            "is_heuristic": bool(head["is_heuristic"]),
            "n_products": meta["n_products"] if meta else 0,
            "n_fast": (meta["n_fast"] or 0) if meta else 0,
            "n_forecast": len(contributors),
            "total_30d": round(sum(r["yhat"] or 0 for r in cat_rows), 3),
            "contributors_total_30d": round(sum(r["yhat_30d"] or 0 for r in contributors), 3),
            "forecast": cat_rows,
            "history": history,
            "contributors": contributors,
            "metrics": metrics,
            "model_metrics": _model_metrics(c, forecast_models.CATEGORY, category),
            "checks": _forecast_checks(c, forecast_models.CATEGORY, category),
            "sold_since": _sold_since_forecast(c, series_ids, cat_rows),
            "calendar_marks": _chart_marks(c, cat_rows),
            "guidance": _forecast_guidance(c, cat_rows, history, series_ids, single_item=False),
        },
    })


def _category_forecast_from_items(c, category):
    """The category forecast built by SUMMING the per-SKU rows in
    Result_Forecast - what this endpoint did before step4c existed, kept as
    the fallback so a database without Result_Category_Forecast still works.

    Only Fast SKUs get a forecast, so this total covers the items in
    `contributors` and no others - the response says how many that is, and
    how many products the category holds in total, so the figure is never
    read as covering the whole category when it does not. It always equals the
    sum of the items shown underneath it, which the category model does not.
    """
    if not _has_forecast_table(c):
        return jsonify(_FORECAST_PENDING)

    rows = dbmod.rows(c, """
        SELECT f.forecast_date,
               SUM(f.yhat)       AS yhat,
               SUM(f.yhat_lower) AS yhat_lower,
               SUM(f.yhat_upper) AS yhat_upper
        FROM Result_Forecast f
        JOIN Dim_Product p ON p.product_id = f.product_id
        WHERE p.category = ? AND f.model_type IS NOT 'policy_rate'
        GROUP BY f.forecast_date
        ORDER BY f.forecast_date
    """, (category,))

    if not rows:
        total = dbmod.one(c,
            "SELECT COUNT(*) AS n FROM Dim_Product WHERE category = ?",
            (category,))
        return jsonify({
            "available": False,
            "reason": (f"No item in {category} has a forecast yet. "
                       "Only Fast-moving items are forecast, and this "
                       "category has none."
                       if total and total["n"] else
                       f"No products are in {category}."),
            "data": None,
        })

    contributors = _category_contributors(c, category)
    meta = _category_counts(c, category)

    head = dbmod.one(c, """
        SELECT f.model_type, f.snapshot_date,
               MAX(f.is_heuristic) AS any_heuristic
        FROM Result_Forecast f
        JOIN Dim_Product p ON p.product_id = f.product_id
        WHERE p.category = ? AND f.model_type IS NOT 'policy_rate'
    """, (category,))
    _flag_discontinued(contributors, head["snapshot_date"] if head else None)
    _attach_ranges(c, contributors)

    total = round(sum(r["yhat_30d"] or 0 for r in contributors), 3)
    ids = [r["product_id"] for r in contributors]
    history = _monthly_history(c, ids)
    return jsonify({
        "available": True,
        "reason": None,
        "data": {
            "category": category,
            "source": "sum_of_items",
            "model_type": head["model_type"] if head else None,
            "snapshot_date": head["snapshot_date"] if head else None,
            "history_end": None,
            "is_heuristic": bool(head["any_heuristic"]) if head else False,
            "n_products": meta["n_products"] if meta else 0,
            "n_fast": (meta["n_fast"] or 0) if meta else 0,
            "n_forecast": len(contributors),
            "total_30d": total,
            "contributors_total_30d": total,
            "forecast": rows,
            "history": history,
            "contributors": contributors,
            "metrics": [],
            "calendar_marks": _chart_marks(c, rows),
            "guidance": _forecast_guidance(c, rows, history, ids, single_item=False),
        },
    })


# ------------------------------------------------------------ advisories

@app.get("/api/advisories")
def get_advisories():
    """Calendar-contextual advisories: combine demand forecast (if any) with
    upcoming calendar events to produce actionable stocking recommendations.
    Returns an honest pending shape when the forecast hasn't been generated."""
    c = con()
    has_forecast = _has_forecast_table(c)
    # Read once: every advisory's item list and the decision-rule ones below
    # need the stock position, and each compute_catalog is a full scan.
    products = {p["product_id"]: p for p in catalog.compute_catalog(c)}

    def affected_items(fsn=("F",), limit=8, ids=None):
        """The SKUs an advisory is actually about, with the numbers that make
        it checkable: forecast, stock on hand, reorder point.

        An advisory that says "make sure Fast-moving items are stocked" is not
        actionable until it names them, so every advisory carries its own list
        and the interface shows it on click. LEFT JOINs throughout - a SKU with
        no forecast or no stock count still belongs in the list, reported as
        null rather than dropped.

        `ids`, when given, names the SKUs outright (already ranked by the
        caller) instead of taking a class."""
        if ids is not None:
            ids = list(ids)[:limit]
            if not ids:
                return []
            where, args = f"p.product_id IN ({','.join('?' * len(ids))})", tuple(ids)
        else:
            where, args = f"p.fsn_class IN ({','.join('?' * len(fsn))})", tuple(fsn)
        rows = dbmod.rows(c, f"""
            SELECT p.product_id, p.item_name, p.fsn_class, p.category,
                   COALESCE(p.supplier_name, ?) AS supplier_name,
                   {"(SELECT SUM(yhat) FROM Result_Forecast rf WHERE rf.product_id = p.product_id"
                    " AND rf.model_type IS NOT 'policy_rate')"
                    if has_forecast else "NULL"} AS forecast_30d,
                   (SELECT r.reorder_point FROM Result_Prescriptive r
                     WHERE r.product_id = p.product_id LIMIT 1) AS reorder_point
              FROM Dim_Product p
             WHERE {where}
             ORDER BY {"forecast_30d DESC," if has_forecast else ""} p.item_name
             LIMIT ?
        """, (catalog.UNATTRIBUTED, *args, limit))
        if ids is not None:
            rank = {pid: i for i, pid in enumerate(ids)}
            rows.sort(key=lambda r: rank[r["product_id"]])
        stock = {pid: p["current_stock"] for pid, p in products.items()}
        for r in rows:
            r["current_stock"] = stock.get(r["product_id"])
            r["below_rop"] = (
                r["current_stock"] is not None and r["reorder_point"] is not None
                and r["current_stock"] <= r["reorder_point"]
            )
        return rows

    # "Upcoming" is the store's own today. SQLite's date('now') is UTC, which
    # in Manila is still yesterday until 8 a.m.
    today = date.today().isoformat()

    # Upcoming events from Event_Log
    upcoming_events = dbmod.rows(c, """
        SELECT e.event_date, e.event_name, e.event_description,
               d.is_enrollment_period, d.is_exam_week, d.is_sem_break,
               d.semester_id, d.semester_week
        FROM Event_Log e
        LEFT JOIN Dim_Date d ON d.calendar_date = e.event_date
        WHERE e.event_date >= ?
        ORDER BY e.event_date
        LIMIT 10
    """, (today,))

    # Upcoming calendar periods (enrollment, exams) from Dim_Date. Every
    # upcoming flagged date, grouped into windows below: this used to take the
    # first 30 flagged dates and report the first and last of them as one
    # range, which turned midterms (Oct 9-14) and finals (Dec 14-20) into
    # "Exams scheduled 10/09 to 12/20" - ten weeks of quiet that are not there.
    upcoming_periods = dbmod.rows(c, """
        SELECT calendar_date, is_enrollment_period, is_exam_week
        FROM Dim_Date
        WHERE calendar_date >= ?
          AND (is_enrollment_period = 1 OR is_exam_week = 1)
        ORDER BY calendar_date
    """, (today,))

    advisories = []

    def span(run):
        return (_us_date(run["start"]) if run["start"] == run["end"]
                else f"{_us_date(run['start'])} to {_us_date(run['end'])}")

    # The predictive part of each calendar advisory (advisory_outlook.py):
    # what the window should sell per selling day, and the same window last
    # year for its chart. Measured once here for every advisory. An advisory
    # still shows without it if it cannot be worked out.
    try:
        days = advisory_outlook.day_kinds.load_days(c)
        lifts = advisory_outlook.day_kinds.lifts(c, days)
    except Exception:  # noqa: BLE001 - the advisories must not fail over their outlook
        app.logger.exception("could not measure the advisory outlook")
        days = lifts = None

    def past_runs(flag):
        dates = [r["calendar_date"] for r in dbmod.rows(
            c, f"SELECT calendar_date FROM Dim_Date WHERE {flag} = 1 AND calendar_date < ?", (today,))]
        return _date_runs(dates)

    def outlook(run, runs_before, kind=None):
        if days is None:
            return None
        try:
            return advisory_outlook.outlook(days, lifts, run["start"], run["end"], runs_before, kind)
        except Exception:  # noqa: BLE001
            app.logger.exception("could not work out the outlook for %s", run)
            return None

    # One advisory per window, so each carries its own dates.
    enrollment_runs = _date_runs([r["calendar_date"] for r in upcoming_periods if r["is_enrollment_period"]])
    past_enrollment = past_runs("is_enrollment_period") if enrollment_runs else []
    for run in enrollment_runs:
        advisories.append({
            "type": "enrollment",
            "severity": "high",
            "title": "Enrollment Period Approaching",
            "description": f"Enrollment runs {span(run)}. "
                           "Historically the highest-volume sales window — "
                           "ensure Fast-moving items (uniforms, IDs, school supplies) are stocked.",
            "date_range": [run["start"], run["end"]],
            "has_forecast": has_forecast,
            # One short line for store staff, saying only what the description
            # does not: no table, column or script names, no method.
            "basis": "Enrollment buyers come for the fast-moving items listed below.",
            "items": affected_items(("F",)),
            "outlook": outlook(run, past_enrollment),
        })

    exam_runs = _date_runs([r["calendar_date"] for r in upcoming_periods if r["is_exam_week"]])
    past_exams = past_runs("is_exam_week") if exam_runs else []
    for run in exam_runs:
        advisories.append({
            "type": "exam_week",
            "severity": "medium",
            "title": "Exam Week Upcoming",
            # Measured, not assumed: past exam weeks sold about the same per
            # day as regular days (tallied open days: ~160 vs ~158 units/day
            # over all history, ~185 vs ~184 over the last year), so the
            # advice is to restock as usual rather than to hold off.
            "description": f"Exams scheduled {span(run)}. "
                           "Past exam weeks sold about the same per day as regular days; "
                           "restock as usual.",
            "date_range": [run["start"], run["end"]],
            "has_forecast": has_forecast,
            # None: the description already says all there is to say.
            "basis": None,
            "items": affected_items(("F",)),
            "outlook": outlook(run, past_exams),
        })

    for event in upcoming_events:
        same_event = _date_runs([r["event_date"] for r in dbmod.rows(c, """
            SELECT event_date FROM Event_Log WHERE event_name = ? AND event_date < ?
        """, (event["event_name"], today))])
        advisories.append({
            "type": "event",
            "severity": "medium",
            "title": event["event_name"],
            "description": event["event_description"] or
                           f"Event on {_us_date(event['event_date'])}. Check stock for high-demand items.",
            "date_range": [event["event_date"], event["event_date"]],
            "has_forecast": has_forecast,
            "basis": "Events bring more buyers than a regular day: check the fast-moving "
                     "items listed below.",
            "items": affected_items(("F",)),
            # The event's own day takes the event lift even where Dim_Date does
            # not flag it: it is in Event_Log because it is an event.
            "outlook": outlook({"start": event["event_date"], "end": event["event_date"]},
                               same_event, kind="event"),
        })

    # If forecast exists, add top fast-movers that may need restocking
    if has_forecast:
        # Get fast-moving items with low projected supply
        fast_items = dbmod.rows(c, """
            SELECT p.item_name, p.product_id,
                   SUM(rf.yhat) AS total_forecast_30d
            FROM Result_Forecast rf
            JOIN Dim_Product p ON p.product_id = rf.product_id
            WHERE p.fsn_class = 'F' AND rf.model_type IS NOT 'policy_rate'
            GROUP BY rf.product_id
            ORDER BY total_forecast_30d DESC
            LIMIT 5
        """)
        if fast_items:
            top_names = ", ".join(i["item_name"] for i in fast_items[:3])
            items = affected_items(("F",), limit=5)
            # Counted, and on hand less than the month's expected sales: these
            # run out before the 30 days are up unless they are reordered.
            short = sum(1 for i in items if i["current_stock"] is not None
                        and i["forecast_30d"] and i["current_stock"] < i["forecast_30d"])
            uncounted = sum(1 for i in items if i["current_stock"] is None)
            notes = []
            if short:
                notes.append(f"{short} of the {len(items)} {'does' if short == 1 else 'do'} not "
                             "have enough on hand to last the month.")
            elif not uncounted:
                notes.append("Each has enough on hand to last the month.")
            if uncounted == len(items):
                notes.append("None of them has an inventory count yet, so the system cannot "
                             "tell whether the stock will last.")
            elif uncounted:
                notes.append(f"{uncounted} {'has' if uncounted == 1 else 'have'} no inventory "
                             "count yet, so the system cannot tell for "
                             f"{'it' if uncounted == 1 else 'those'}.")
            stock_note = " ".join(notes)
            advisories.insert(0, {
                "type": "forecast_alert",
                "severity": "high",
                "title": "Top Forecasted Demand — Next 30 Days",
                "description": f"Expected to sell the most in the next 30 days: {top_names}. "
                               + stock_note,
                "date_range": None,
                "has_forecast": True,
                "basis": "An item with less on hand than its expected sales runs out within "
                         "the month unless it is reordered.",
                "items": items,
            })

    if not advisories:
        advisories.append({
            "type": "info",
            "severity": "low",
            "title": "No upcoming calendar signals",
            "description": "No enrollment, exam weeks, or flagged events are coming up. "
                           "Advisories appear here when calendar signals exist."
                           + ("" if has_forecast
                              else " The demand forecast has not been generated yet — "
                                   "run the pipeline from the Tally Interface to enable "
                                   "forecast-based advisories."),
            "date_range": None,
            "has_forecast": has_forecast,
            "basis": None,
            "items": [],
        })

    # After the calendar fallback on purpose: these are standing decisions
    # about the catalogue, not calendar signals, so they must not hide the
    # "no upcoming calendar signals" card when that is the truth.
    advisories.extend(_decision_rule_advisories(
        c, products, enrollment_runs, upcoming_events, affected_items, has_forecast))

    return jsonify({
        "available": True,
        "has_forecast": has_forecast,
        "advisories": advisories,
    })


def _next_high_traffic(enrollment_runs, upcoming_events):
    """The next enrollment window or logged event, whichever starts first, as
    (what, start, end) - or None when the calendar holds neither."""
    options = [("enrollment", r["start"], r["end"]) for r in enrollment_runs[:1]]
    options += [(e["event_name"], e["event_date"], e["event_date"]) for e in upcoming_events[:1]]
    return min(options, key=lambda o: o[1]) if options else None


def _decision_rule_advisories(c, products, enrollment_runs, upcoming_events,
                              affected_items, has_forecast):
    """The FSN decision rules (manuscript Sec. 3.3.1) as advisories: promote
    the Slow movers, review the ones slow for two semesters running, clear out
    the Non-moving items still holding stock. Each appears only when it names
    at least one item. The rule itself lives in decision_rules.py; this only
    words it and picks which items to list."""
    rules = decision_rules.evaluate(c)
    by_action = {}
    for item in rules["items"]:
        by_action.setdefault(item["action"], []).append(item["product_id"])

    def most_stock_first(pids):
        """Most units on hand first (uncounted last), then most units sold:
        the items tying up the most shelf stock lead the list."""
        def key(pid):
            p = products.get(pid, {})
            stock = p.get("current_stock")
            return (stock is None, -(stock or 0), -(p.get("total_units") or 0))
        return sorted(pids, key=key)

    def plural(n, word):
        return f"{n} {word}{'' if n == 1 else 's'}"

    out = []

    promote = by_action.get(decision_rules.PROMOTE, [])
    if promote:
        window = _next_high_traffic(enrollment_runs, upcoming_events)
        if window:
            what, start, end = window
            when = _us_date(start) if start == end else f"{_us_date(start)} to {_us_date(end)}"
            during = f"enrollment ({when})" if what == "enrollment" else f"{what} ({when})"
        else:
            during = "the next enrollment period or campus event"
        out.append({
            "type": "slow_moving",
            "severity": "medium",
            "title": "Promote Slow-Moving Items",
            "description": f"{plural(len(promote), 'slow-moving item')} "
                           f"{'sells' if len(promote) == 1 else 'sell'} only now and then. "
                           "Move them with bundled pricing, better shelf placement, or targeted "
                           f"marketing during {during}.",
            "date_range": [window[1], window[2]] if window else None,
            "has_forecast": has_forecast,
            "basis": "Items with the most stock on hand are listed first.",
            "items": affected_items(ids=most_stock_first(promote)),
        })

    review = by_action.get(decision_rules.REVIEW, [])
    if review:
        sems = " and ".join(s["semester_id"] for s in rules["semesters"])
        out.append({
            "type": "discontinuation",
            "severity": "medium",
            "title": "Review for Discontinuation",
            "description": f"{plural(len(review), 'slow-moving item')} sold below "
                           f"{rules['threshold']:g} units per selling day in both {sems}. "
                           "Decide whether to keep carrying them.",
            "date_range": None,
            "has_forecast": has_forecast,
            "basis": "The limit can be changed on the FSN Classification page.",
            "items": affected_items(ids=most_stock_first(review)),
        })

    holding = [pid for pid in by_action.get(decision_rules.CLEAR_OUT, [])
               if (products.get(pid, {}).get("current_stock") or 0) > 0]
    if holding:
        units = sum(products[pid]["current_stock"] for pid in holding)
        out.append({
            "type": "non_moving",
            "severity": "medium",
            "title": "Non-Moving Items Holding Stock",
            "description": f"{plural(len(holding), 'item')} "
                           f"{'has' if len(holding) == 1 else 'have'} no recorded sales but still "
                           f"{'holds' if len(holding) == 1 else 'hold'} "
                           f"{units:,} units on hand. Evaluate returning them to the supplier, "
                           "marking them down for clearance, or discontinuing them.",
            "date_range": None,
            "has_forecast": has_forecast,
            "basis": "These are never included in reorder suggestions.",
            "items": affected_items(ids=most_stock_first(holding)),
        })

    return out


# ------------------------------------------------------ tally workbooks

@app.post("/api/tally/workbook")
def add_tally_workbook():
    """Add the store's own tally workbook (the monthly "<MONTH> - TBS" sheets)
    to rawdata/, where the next pipeline run's step0 reads it - so a new
    academic year's workbook needs no developer and no file copying.

    Checked before it is kept: it must have at least one tally sheet. A
    workbook of the same name already in rawdata/ is moved to
    rawdata/replaced/ first, never overwritten in place. The response says
    which months it covers and which of them another workbook also has -
    step0 reads those months from this one, the most recently added."""
    import openpyxl
    from step0_convert_sales_with_zeros import (
        APP_IMPORT_PREFIX, find_workbooks, sheet_month, tbs_sheet_names)

    storage = request.files.get("file")
    if storage is None or not storage.filename:
        return jsonify({"ok": False, "error": "Choose the tally workbook (.xlsx) to add."}), 400
    if not storage.filename.lower().endswith(".xlsx"):
        return jsonify({"ok": False, "error": "A tally workbook is an .xlsx file."}), 400
    payload = storage.read()
    # The store's own file name, kept as it is (spaces and all) so a newer copy
    # of the same workbook replaces the old one instead of sitting beside it.
    # Only a directory part and characters Windows forbids are removed.
    filename = re.sub(r'[<>:"|?*\x00-\x1f]', "_", re.split(r"[\\/]", storage.filename)[-1]).strip()
    if filename.startswith(APP_IMPORT_PREFIX):     # step0 skips import_* (app import archives)
        filename = "tally_" + filename
    try:
        wb = openpyxl.load_workbook(io.BytesIO(payload), read_only=True, data_only=True)
    except Exception as exc:                       # openpyxl raises a zoo
        return jsonify({"ok": False, "error": f"Could not read that workbook ({exc})."}), 400
    try:
        months = sorted({m for m in (sheet_month(wb[sn]) for sn in tbs_sheet_names(wb, filename)) if m})
    finally:
        wb.close()
    if not months:
        return jsonify({"ok": False, "error": "No tally sheets found. The pipeline reads sheets named like "
                                              "'AUGUST 2026 - TBS' with the dates across the first row."}), 400

    try:
        others = [p for p in find_workbooks(str(RAWDATA_DIR)) if Path(p).name != filename]
    except FileNotFoundError:
        others = []
    overlap = {}                                   # month -> other workbooks that have it
    for path in others:
        wbo = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            for sn in tbs_sheet_names(wbo, path):
                m = sheet_month(wbo[sn])
                if m in months:
                    overlap.setdefault(m, []).append(Path(path).name)
        finally:
            wbo.close()

    target = RAWDATA_DIR / filename
    replaced = None
    try:
        RAWDATA_DIR.mkdir(parents=True, exist_ok=True)
        if target.exists():
            old = RAWDATA_DIR / "replaced" / f"{datetime.now().strftime('%Y%m%d-%H%M%S')}_{filename}"
            old.parent.mkdir(exist_ok=True)
            target.replace(old)
            replaced = str(old.relative_to(RAWDATA_DIR.parent))
        target.write_bytes(payload)
    except OSError as exc:
        return jsonify({"ok": False, "error": f"Could not save the workbook to rawdata/ ({exc})."}), 500

    return jsonify({
        "ok": True, "saved_as": filename, "months": months,
        "replaced_file": replaced,
        "takes_over": [{"month": m, "from": sorted(set(f))} for m, f in sorted(overlap.items())],
    })


# --------------------------------------------------------------- pipeline

@app.post("/api/pipeline/run")
def run_pipeline():
    """Body (optional): {"skip": ["step4"]}, or the friendlier
    {"include_forecast": false} the Tally Interface sends.

    Only step4 and step4d can be opted out of (pipeline.SKIPPABLE): the item
    forecasts and every other model's forecasts for the Demand Forecast
    page's comparison - minutes, and output no later step reads. Run
    Analytics leaves both out; Run Forecast runs them. Everything else always
    runs, so a "quick" run still produces a fully rebuilt database, FSN
    classes and reorder points."""
    payload = request.get_json(silent=True) or {}
    skip = set(payload.get("skip") or [])
    if payload.get("include_forecast") is False:
        skip |= {"step4", "step4d"}

    started = pipeline.start_pipeline(skip)
    if not started:
        return jsonify({"ok": False, "error": "The pipeline is already running."}), 409
    return jsonify({"ok": True, "skipped": sorted(skip & pipeline.SKIPPABLE)})


@app.post("/api/pipeline/stop")
def stop_pipeline():
    stopped = pipeline.stop_pipeline()
    if not stopped:
        return jsonify({"ok": False, "error": "No pipeline run is in progress."}), 409
    return jsonify({"ok": True})


@app.get("/api/pipeline/status")
def pipeline_status():
    return jsonify(pipeline.get_status())


@app.get("/api/pipeline/staleness")
def pipeline_staleness():
    """Whether the analytics on screen are older than what has been tallied.

    Everything the Digital Tallying Interface writes lands in the database
    immediately, but fsn_class / Result_Forecast / Result_Prescriptive are
    only recomputed when the pipeline runs - so a screen can be showing
    reorder points that predate a week of tally entries with nothing
    indicating it. See pipeline.get_staleness()."""
    state = pipeline.get_staleness(con())
    # Names settled under "Names to review" since the last run: the vocabulary
    # has them, but Dim_Product and everything after it does not yet.
    if state.get("supported"):
        n = names.awaiting_run_count(con(), VOCAB_CSV)
        state["pending"]["name_decisions"] = n
        state["total_pending"] += n
        state["stale"] = state["stale"] or n > 0
    return jsonify(state)


# ----------------------------------------------------------------- backup
#
# The Update Analytics tab's "Back up the database" card (backend/backup.py
# has the how and why). Back up now makes a checked copy, puts it in today's
# Google Drive folder when Google Drive for desktop is on this computer, and
# hands the browser a one-time link to download it. Downloading the whole
# database (every record, and the accounts' password hashes) needs the admin,
# like the Logs page: the admin signed in, or the admin's password typed in
# the confirmation dialog. The schedule in serve.py copies to Drive daily
# without anyone clicking.

BACKUP_LINK_SECONDS = 300
_backup_links = {}                  # token -> (path, download name, user, expires)
_backup_links_lock = threading.Lock()


@app.get("/api/backup/status")
def backup_status():
    """Where the latest copies are and whether a backup is due (backup.status)."""
    return jsonify(backup.status())


@app.post("/api/backup/now")
def backup_now():
    refused = _needs_admin("Downloading a copy of the database")
    if refused:
        return refused
    try:
        saved = backup.take(dbmod.DB_PATH, backup.BACKUP_DIR, label="manual")
    except (backup.BackupError, sqlite3.Error, OSError) as exc:
        return jsonify({"ok": False, "error": f"The backup could not be made: {exc}"}), 500
    drive = {"available": False, "folder": None, "day": None, "error": None}
    try:
        folder = backup.drive_dir()
        if folder is not None:
            drive.update(available=True, folder=str(folder))
            copied = backup.copy_to_drive(saved, folder)
            drive["day"] = copied.parent.name
    except OSError as exc:
        drive["error"] = f"Could not write to the Google Drive folder: {exc}"
    name = f"ustore-backup-{datetime.now():%Y-%m-%d-%H%M}.db"
    edit_log.record_backup(con(), name, _backup_outcome(drive.get("day"), drive["error"],
                                                        "Back up now, downloaded to this computer"))
    token = secrets.token_urlsafe(24)
    with _backup_links_lock:
        now = time.time()
        for t in [t for t, v in _backup_links.items() if v[3] < now]:
            del _backup_links[t]
        _backup_links[token] = (saved, name, auth.current_user(), now + BACKUP_LINK_SECONDS)
    return jsonify({"ok": True, "token": token, "file": name, "today": date.today().isoformat(),
                    "drive": drive, "status": backup.status()})


@app.get("/api/backup/file")
def backup_file():
    """The copy Back up now made, once, to whoever made it, within
    BACKUP_LINK_SECONDS. A plain link, so the browser downloads it itself."""
    token = request.args.get("token") or ""
    with _backup_links_lock:
        link = _backup_links.pop(token, None)
    if not link or link[3] < time.time() or link[2] != auth.current_user() or not Path(link[0]).exists():
        return jsonify({"ok": False, "error": "This download link has expired. Click Back up now again."}), 404
    backup.record("download", backup.BACKUP_DIR, by=auth.current_user(), file=link[1])
    return send_file(link[0], as_attachment=True, download_name=link[1], mimetype="application/octet-stream")


@app.post("/api/backup/confirm")
def backup_confirm():
    """Staff confirm they put the downloaded copy in Google Drive by hand (no
    Google Drive for desktop on this computer). Clears the reminder."""
    backup.record("confirmed_upload", backup.BACKUP_DIR, by=auth.current_user())
    edit_log.record_backup(con(), "Google Drive", f"Put in Google Drive by hand, "
                                                  f"in USTore Backups › {date.today().isoformat()}")
    return jsonify({"ok": True, "status": backup.status()})


def _backup_outcome(day, error, made):
    """What a backup's Logs line says happened to it."""
    if day:
        return f"{made}; saved in Google Drive, USTore Backups › {day}"
    if error:
        return f"{made}; the Google Drive copy failed ({error})"
    return f"{made}; not in Google Drive yet"


def log_scheduled_backup(saved, copied, error):
    """BackupSchedule's on_backup (serve.py): the daily backup's line in the
    Logs page, with no user. Runs outside any request, so on its own
    connection."""
    c = sqlite3.connect(dbmod.DB_PATH, timeout=30)
    try:
        edit_log.record_backup(c, Path(saved).name,
                               _backup_outcome(copied and Path(copied).parent.name, error,
                                               "Daily automatic backup"),
                               automatic=True)
    finally:
        c.close()


@app.get("/api/forecast/models")
def get_forecast_models():
    """The models the Demand Forecast page compares, per scope ('item',
    'category'): each option with `made` (the date of the forecast Run
    Forecast last made with it, or null - never made yet). The recommended
    model's forecast is the dashboard's own, so it is `made` whenever any
    forecast exists. Choosing among them only changes what that page shows:
    `?model=` on /api/forecast/<id> and /api/forecast/category/<name>."""
    c = con()
    made = forecast_models.made(c)
    tables = _table_names(c)
    main_made = {
        forecast_models.ITEM: (dbmod.one(c, "SELECT MAX(snapshot_date) AS d FROM Result_Forecast "
                                            "WHERE model_type IS NOT 'policy_rate'")["d"]
                               if "Result_Forecast" in tables else None),
        forecast_models.CATEGORY: (dbmod.one(c, "SELECT MAX(snapshot_date) AS d FROM Result_Category_Forecast")["d"]
                                   if "Result_Category_Forecast" in tables else None),
    }
    return jsonify({
        scope: {
            "default": forecast_models.DEFAULTS[scope],
            "options": [{**o, "made": main_made[scope] if o["id"] == forecast_models.DEFAULTS[scope]
                         else made[scope].get(o["id"])} for o in opts],
        }
        for scope, opts in forecast_models.OPTIONS.items()
    })


@app.get("/api/forecast/error-cost")
def get_forecast_error_cost():
    """What the next 30 days' forecast could miss, in pesos, for one category
    (?scope=category&key=<name>) or Fast item (?scope=item&key=<product_id>)
    (panel comment J, forecasting/error_cost.py::outlook): the recommended
    forecast's total for the next 30 days, and the units short and extra it
    would carry if it misses the way it did over its own last checks - at the
    item's price, or the category's average price. Potential, not measured:
    safety stock covers part of a shortfall. The 12-month totals for the paper
    are scripts/forecast_error_cost.py's."""
    scope = request.args.get("scope") or ""
    key = (request.args.get("key") or "").strip()
    if scope not in (forecast_models.ITEM, forecast_models.CATEGORY) or not key:
        return jsonify({"ok": False, "error": "Give scope (item or category) and key."}), 400
    c = con()
    tables = _table_names(c)
    if scope == forecast_models.ITEM:
        if not key.isdigit() or "Result_Forecast" not in tables:
            return jsonify({"ok": True, "available": False})
        row = dbmod.one(c, """SELECT SUM(yhat) AS units, MIN(forecast_date) AS start,
                                     MAX(forecast_date) AS end FROM Result_Forecast
                               WHERE product_id = ? AND model_type IS NOT 'policy_rate'""", (int(key),))
    else:
        if "Result_Category_Forecast" not in tables:
            return jsonify({"ok": True, "available": False})
        row = dbmod.one(c, """SELECT SUM(yhat) AS units, MIN(forecast_date) AS start,
                                     MAX(forecast_date) AS end FROM Result_Category_Forecast
                               WHERE forecast_category = ?""", (key,))
    model = forecast_models.DEFAULTS[scope]
    out = error_cost.outlook(c, scope, key, model, row["units"] if row else None)
    if out is None:
        return jsonify({"ok": True, "available": False})
    return jsonify({"ok": True, "available": True, "scope": scope, "key": key,
                    "model": model, "model_label": forecast_models.label(scope, model),
                    "forecast_units": row["units"], "start_date": row["start"], "end_date": row["end"],
                    "holding_rate": error_cost.HOLDING_RATE, **out})


def require_database():
    """Stop at start-up when ustore.db is missing, instead of serving a 500 on
    every request (QA-021). Called by `python app.py` and serve.py, not at
    import, so the tests can point the app at their own database."""
    if not dbmod.DB_PATH.exists():
        sys.exit(f"{dbmod.DB_PATH} not found - rebuild it first (see the repo README), "
                 "or restore it with: python scripts/vault.py unlock")


if __name__ == "__main__":
    require_database()
    app.run(debug=False, port=5000)
