"""
tests/test_stock_add.py
------------------------------------------------------------------
The Inventory tab's two entries (backend/stock_add.py). Add to Stock ADDS
to the units on hand, and Sales Tally always subtracts:

  - 2 on hand, 5 entered -> 7, from the form, a count file, the store's
    inventory report, or a held row settled later; free to anyone;
  - a sale typed after the addition comes off it, even one dated earlier;
    a sale typed before it is not taken off twice;
  - a second addition starts from the on-hand figure at that moment;
  - an item listed twice in one file is added twice;
  - the admin's correction still sets the figure exactly.

A New Count REPLACES the figure: 2 on hand, 5 counted -> 5. It is free over
a figure made by additions; changing a recorded count asks for the admin.
A held row is applied the way its file was imported.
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

TODAY = date.today()
MONTH = TODAY.strftime("%Y-%m")
ADMIN = {auth.ADMIN_PASSWORD_HEADER: "admin123"}


@pytest.fixture
def api(tmp_path, monkeypatch):
    path = tmp_path / "ustore.db"
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE Dim_Product (product_id INTEGER PRIMARY KEY, item_name TEXT, supplier_name TEXT);
        INSERT INTO Dim_Product VALUES (1, 'Lanyard', 'VL'), (2, 'ID Lace', 'VL');
        CREATE TABLE Dim_Date (date_id INTEGER PRIMARY KEY, calendar_date TEXT UNIQUE,
            semester_id TEXT, semester_week INTEGER, is_enrollment_period INTEGER DEFAULT 0,
            is_exam_week INTEGER DEFAULT 0, is_event_day INTEGER DEFAULT 0, is_sem_break INTEGER DEFAULT 0,
            is_tally_date INTEGER DEFAULT 0, is_tally_date_positive INTEGER DEFAULT 0,
            is_store_closed INTEGER DEFAULT 0);
        CREATE TABLE Fact_Sales (sale_id INTEGER PRIMARY KEY, product_id INTEGER, date_id INTEGER,
            quantity_sold INTEGER, transaction_type TEXT DEFAULT 'sale', tally_date_flag INTEGER DEFAULT 0);
        CREATE TABLE Inventory_Count (count_id INTEGER PRIMARY KEY, product_id INTEGER NOT NULL,
            count_month TEXT NOT NULL, quantity INTEGER NOT NULL, note TEXT, counted_by TEXT,
            date_logged TEXT, UNIQUE (product_id, count_month));
    """)
    for n in range(-40, 40):
        d = TODAY + timedelta(days=n)
        c.execute("INSERT INTO Dim_Date (date_id, calendar_date) VALUES (?, ?)",
                  (calendar_extent.date_id_for(d), d.isoformat()))
    c.commit()
    c.close()

    # Throwaway copies of every file an import or a settled name writes:
    # never the real vocabulary, inventory CSV or rawdata/.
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
    return client


def on_hand(api, pid=1):
    c = sqlite3.connect(api.db)
    c.row_factory = sqlite3.Row
    return catalog.load_current_stock(c, {1: "Lanyard", 2: "ID Lace"}).get(pid, {}).get("qty")


def sell(api, units, days_ago=0, pid=1):
    """A sale typed into the app now, dated `days_ago` days back."""
    c = sqlite3.connect(api.db)
    did = calendar_extent.date_id_for(TODAY - timedelta(days=days_ago))
    c.execute("INSERT INTO Fact_Sales (product_id, date_id, quantity_sold) VALUES (?, ?, ?)", (pid, did, units))
    c.commit()


def add(api, units, pid=1, headers=None, mode="add", **extra):
    return api.post("/api/inventory", json={"product_id": pid, "count_month": MONTH, "mode": mode,
                                            "quantity": units, **extra}, headers=headers)


def new_count(api, units, pid=1, headers=None):
    return add(api, units, pid, headers, mode="count")


def import_file(api, text, mode):
    return api.post("/api/inventory/import", data={"file": (io.BytesIO(text.encode()), "c.csv"), "mode": mode},
                    content_type="multipart/form-data").get_json()


def test_two_on_hand_and_five_entered_make_seven(api):
    assert add(api, 2).status_code == 200
    r = add(api, 5)                                              # staff, no admin password
    body = r.get_json()
    assert r.status_code == 200
    assert (body["before"], body["added"], body["after"]) == (2, 5, 7)
    assert on_hand(api) == 7


def test_a_sale_typed_after_the_addition_comes_off(api):
    add(api, 10)
    sell(api, 3)
    assert on_hand(api) == 7
    add(api, 5)                                                  # 7 + 5, not 10 + 5
    assert on_hand(api) == 12
    sell(api, 2)
    assert on_hand(api) == 10


def test_a_sale_typed_later_but_dated_earlier_still_comes_off(api):
    add(api, 10)
    sell(api, 4, days_ago=3)                                     # a missed sale typed in today
    assert on_hand(api) == 6


def test_a_sale_typed_before_the_addition_is_not_taken_twice(api):
    c = sqlite3.connect(api.db)
    c.execute("INSERT INTO Inventory_Count (product_id, count_month, quantity, date_logged) "
              "VALUES (1, ?, 20, ?)", (MONTH, f"{MONTH}-01T08:00:00"))
    c.commit()
    sell(api, 5, days_ago=0)
    before = on_hand(api)
    add(api, 3)
    assert on_hand(api) == before + 3


def test_a_file_adds_and_an_item_listed_twice_is_added_twice(api):
    add(api, 2)
    data = f"Item,Units On Hand,Month\nLanyard,5,{MONTH}\nLanyard,1,{MONTH}\nID Lace,4,{MONTH}\n"
    r = import_file(api, data, "add")
    assert r["ok"] and (r["imported"], r["updated"], r["units_added"], r["month"]) == (2, 0, 10, MONTH)
    assert on_hand(api) == 8 and on_hand(api, 2) == 4
    import_file(api, data, "add")
    assert on_hand(api) == 14                                    # a second import adds again


def test_the_admin_correction_still_sets_the_figure(api):
    add(api, 9)
    r = add(api, 4, correction=True)
    assert r.status_code == 403 and r.get_json()["admin_required"]
    assert add(api, 4, correction=True, headers=ADMIN).status_code == 200
    assert on_hand(api) == 4
    add(api, 6)
    assert on_hand(api) == 10


# ---- New Count ------------------------------------------------------------

def test_a_new_count_replaces_what_is_on_hand(api):
    add(api, 2)
    r = new_count(api, 5)                                        # over additions only: free
    assert r.status_code == 200 and r.get_json()["mode"] == "count"
    assert on_hand(api) == 5
    sell(api, 1)
    assert on_hand(api) == 4                                     # sales still come off


def test_changing_a_recorded_count_asks_for_the_admin(api):
    assert new_count(api, 10).status_code == 200
    assert new_count(api, 10).status_code == 200                 # the same figure again
    r = new_count(api, 12)
    assert r.status_code == 403 and r.get_json()["admin_required"]
    assert new_count(api, 12, headers=ADMIN).status_code == 200
    assert on_hand(api) == 12
    assert add(api, 3).status_code == 200                        # adding over it is free
    assert on_hand(api) == 15


def test_a_file_imported_as_a_new_count_replaces(api):
    add(api, 9)
    data = f"Item,Units On Hand,Month\nLanyard,5,{MONTH}\n"
    r = import_file(api, data, "count")
    assert r["ok"] and (r["mode"], r["imported"], r["updated"]) == ("count", 0, 1)
    assert on_hand(api) == 5
    import_file(api, data, "count")
    assert on_hand(api) == 5                                     # a re-import corrects
    assert import_file(api, data, "nope")["ok"] is False


@pytest.mark.parametrize("mode, expected", [("add", 7), ("count", 5)])
def test_a_held_row_is_applied_the_way_its_file_was_imported(api, mode, expected):
    add(api, 2)
    r = import_file(api, f"Item,Units On Hand,Month\nLanyrd,5,{MONTH}\n", mode)
    assert r["held"] == 1
    api.post("/api/names/review", json={"raw_name": "Lanyrd", "action": "same", "product_id": 1})
    assert on_hand(api) == expected
