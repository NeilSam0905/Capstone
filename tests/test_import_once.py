"""
tests/test_import_once.py
------------------------------------------------------------------
A file that ADDS records is imported once (backend/import_files.py; panel
comment, Dec 2026: "does importing overwrite existing data or add onto the
records?"):

  - Sales Tally: the same rows imported again are refused with 409 and
    nothing is saved, even under another file name; the refused copy is not
    archived; a file with one row changed goes in;
  - Inventory "Add to stock": the same rows again this month are refused and
    the stock stays where it was; the refusal points at New count; the same
    rows count as a new delivery in another month;
  - Inventory "New count" is not checked: a repeat replaces with the same
    figures, which changes nothing;
  - a file whose every row was rejected is not remembered, so it can be
    fixed and tried again; one whose rows were held under Names to review is;
  - a sales import says it added sales entries, not "new counts".
------------------------------------------------------------------
"""
import io
import os
import sqlite3
import sys
from datetime import date, timedelta

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import app as backend  # noqa: E402
import auth  # noqa: E402
import calendar_extent  # noqa: E402
import catalog  # noqa: E402
import db as dbmod  # noqa: E402
import import_files  # noqa: E402

TODAY = date.today()
MONTH = TODAY.strftime("%Y-%m")
YESTERDAY = (TODAY - timedelta(days=1)).isoformat()


@pytest.fixture
def api(tmp_path, monkeypatch):
    path = tmp_path / "ustore.db"
    c = sqlite3.connect(path)
    c.executescript(f"""
        CREATE TABLE Dim_Product (product_id INTEGER PRIMARY KEY, item_name TEXT, supplier_name TEXT);
        INSERT INTO Dim_Product VALUES (1, 'Lanyard', 'VL'), (2, 'ID Lace', 'VL');
        CREATE TABLE Dim_Date (date_id INTEGER PRIMARY KEY, calendar_date TEXT UNIQUE,
            semester_id TEXT, semester_week INTEGER, is_enrollment_period INTEGER DEFAULT 0,
            is_exam_week INTEGER DEFAULT 0, is_event_day INTEGER DEFAULT 0, is_sem_break INTEGER DEFAULT 0,
            is_tally_date INTEGER DEFAULT 0, is_tally_date_positive INTEGER DEFAULT 0,
            is_store_closed INTEGER DEFAULT 0);
        CREATE TABLE Fact_Sales (sale_id INTEGER PRIMARY KEY, product_id INTEGER, date_id INTEGER,
            quantity_sold INTEGER, imputation_flag INTEGER, tally_date_flag INTEGER DEFAULT 0,
            transaction_type TEXT DEFAULT 'sale', entered_by TEXT, order_type TEXT, is_censored INTEGER);
        CREATE TABLE Inventory_Count (count_id INTEGER PRIMARY KEY, product_id INTEGER NOT NULL,
            count_month TEXT NOT NULL, quantity INTEGER NOT NULL, note TEXT, counted_by TEXT,
            date_logged TEXT, UNIQUE (product_id, count_month));
        {dbmod.PENDING_IMPORT_DDL};
    """)
    for n in range(-40, 40):
        d = TODAY + timedelta(days=n)
        c.execute("INSERT INTO Dim_Date (date_id, calendar_date) VALUES (?, ?)",
                  (calendar_extent.date_id_for(d), d.isoformat()))
    c.commit()
    c.close()
    vocab = tmp_path / "vocab.csv"
    vocab.write_text("raw_name,canonical_item_name,merged,row_count,source,revisit_with_store\n"
                     "Lanyard,Lanyard,no,10,sales,\nID Lace,ID Lace,no,10,sales,\n", encoding="utf-8")
    inventory = tmp_path / "inventory.csv"
    inventory.write_text("Category,Date,Item,Price,Quantity,Notes\n", encoding="utf-8")
    monkeypatch.setattr(backend, "VOCAB_CSV", vocab)
    monkeypatch.setattr(backend, "INVENTORY_SOURCE_CSV", inventory)
    monkeypatch.setattr(backend, "RAWDATA_DIR", tmp_path / "rawdata")
    monkeypatch.setattr(catalog, "load_csv_stock", lambda: {})
    monkeypatch.setattr(dbmod, "DB_PATH", path)
    monkeypatch.setattr(dbmod, "_initialised", False)
    monkeypatch.setattr(auth, "_failures", {})
    client = backend.app.test_client()
    with client.session_transaction() as s:
        s["user"] = "staff"
    client.db = path
    client.rawdata = tmp_path / "rawdata"
    return client


def upload(api, path, text, name="file.csv", **fields):
    return api.post(path, data={"file": (io.BytesIO(text.encode()), name), **fields},
                    content_type="multipart/form-data")


def sales(api):
    c = sqlite3.connect(api.db)
    try:
        return c.execute("SELECT product_id, quantity_sold FROM Fact_Sales ORDER BY sale_id").fetchall()
    finally:
        c.close()


def on_hand(api, pid=1):
    c = sqlite3.connect(api.db)
    c.row_factory = sqlite3.Row
    try:
        return catalog.load_current_stock(c, {1: "Lanyard", 2: "ID Lace"}).get(pid, {}).get("qty")
    finally:
        c.close()


def archived(api):
    return len(list(api.rawdata.glob("import_*"))) if api.rawdata.exists() else 0


SALES = f"Date,Item,Quantity\n{YESTERDAY},Lanyard,3\n{YESTERDAY},ID Lace,2\n"


# ------------------------------------------------------------------ sales

def test_the_same_sales_file_is_refused_the_second_time(api):
    first = upload(api, "/api/tally/import", SALES, "aug.csv").get_json()
    assert first["ok"] and first["imported"] == 2 and first["kind"] == "sales"
    assert archived(api) == 1

    r = upload(api, "/api/tally/import", SALES, "aug (copy).csv")         # renamed: same rows
    body = r.get_json()
    assert r.status_code == 409 and not body["ok"]
    assert body["duplicate"]["file"] == "aug.csv" and body["duplicate"]["imported_by"] == "staff"
    assert "record them twice" in body["error"] and "Nothing was imported" in body["error"]
    assert sales(api) == [(1, 3), (2, 2)]                                  # not twice
    assert archived(api) == 1                                              # the refused copy is not kept


def test_a_sales_file_with_a_row_changed_goes_in(api):
    upload(api, "/api/tally/import", SALES)
    changed = SALES.replace("ID Lace,2", "ID Lace,4")
    r = upload(api, "/api/tally/import", changed)
    assert r.status_code == 200 and r.get_json()["imported"] == 2
    assert sales(api) == [(1, 3), (2, 2), (1, 3), (2, 4)]


def test_a_file_with_every_row_rejected_can_be_tried_again(api):
    bad = "Date,Item,Quantity\nyesterday,Lanyard,3\n"
    assert upload(api, "/api/tally/import", bad).get_json()["rejected_total"] == 1
    r = upload(api, "/api/tally/import", bad)
    assert r.status_code == 200 and r.get_json()["rejected_total"] == 1   # not refused as a repeat


def test_a_file_held_under_names_to_review_is_remembered(api):
    held = f"Date,Item,Quantity\n{YESTERDAY},Brand New Pin,7\n"
    assert upload(api, "/api/tally/import", held).get_json()["held"] == 1
    assert upload(api, "/api/tally/import", held).status_code == 409     # it would be held twice
    c = sqlite3.connect(api.db)
    assert c.execute("SELECT COUNT(*) FROM Pending_Import_Row").fetchone()[0] == 1
    c.close()


# -------------------------------------------------------------- inventory

COUNTS = f"Item,Units On Hand,Month\nLanyard,5,{MONTH}\nID Lace,4,{MONTH}\n"


def test_add_to_stock_twice_in_a_month_is_refused(api):
    r = upload(api, "/api/inventory/import", COUNTS, mode="add").get_json()
    assert r["ok"] and r["units_added"] == 9
    assert on_hand(api) == 5

    again = upload(api, "/api/inventory/import", COUNTS, "delivery-again.csv", mode="add")
    body = again.get_json()
    assert again.status_code == 409 and body["duplicate"]["scope"] == MONTH
    assert "add them twice" in body["error"] and "New count" in body["error"]
    assert on_hand(api) == 5 and on_hand(api, 2) == 4                     # not 10 and 8


def test_a_new_count_can_be_imported_again(api):
    for _ in range(2):
        r = upload(api, "/api/inventory/import", COUNTS, mode="count")
        assert r.status_code == 200 and r.get_json()["ok"]
    assert on_hand(api) == 5                                              # replaced, not added


def test_a_new_count_does_not_block_adding_the_same_file(api):
    upload(api, "/api/inventory/import", COUNTS, mode="count")
    r = upload(api, "/api/inventory/import", COUNTS, mode="add")
    assert r.status_code == 200 and on_hand(api) == 10


def test_the_same_delivery_in_another_month_is_a_new_one():
    rows = [{"Item": "Lanyard", "Units On Hand": 5}]
    this = import_files.fingerprint(import_files.INVENTORY_ADD, rows, "2026-12")
    assert this == import_files.fingerprint(import_files.INVENTORY_ADD, rows, "2026-12")
    assert this != import_files.fingerprint(import_files.INVENTORY_ADD, rows, "2027-01")
    assert this != import_files.fingerprint(import_files.TALLY, rows)    # kinds never collide
