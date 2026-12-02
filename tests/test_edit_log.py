"""
tests/test_edit_log.py
------------------------------------------------------------------
The edit log (backend/edit_log.py, Edit_Log, GET /api/logs), on a
throwaway database:

  - a change or removal of a saved record leaves one line: who, what,
    the value before and after;
  - a staff change made with the admin's password is marked as confirmed;
    the admin's own is not;
  - a refused change, or one that changes nothing, leaves no line;
  - adding something new is not an edit and is not logged;
  - only the admin can read the log, and its filters narrow it.
------------------------------------------------------------------
"""
import os
import sqlite3
import sys
from datetime import date, timedelta

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import app as backend  # noqa: E402
import auth  # noqa: E402
import calendar_extent  # noqa: E402
import db as dbmod  # noqa: E402

TODAY = date.today()
MONTH = TODAY.strftime("%Y-%m")
ADMIN = {auth.ADMIN_PASSWORD_HEADER: "admin123"}


def day(offset):
    return (TODAY + timedelta(days=offset)).isoformat()


def us(iso):
    y, m, d = iso.split("-")
    return f"{m}/{d}/{y}"


@pytest.fixture
def api(tmp_path, monkeypatch):
    path = tmp_path / "ustore.db"
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE Dim_Product (product_id INTEGER PRIMARY KEY, item_name TEXT, category TEXT,
            supplier_name TEXT, unit_price_php REAL);
        INSERT INTO Dim_Product VALUES (1, 'Lanyard', 'Lanyards & IDs', 'VL', 50);
        CREATE TABLE Dim_Date (date_id INTEGER PRIMARY KEY, calendar_date TEXT UNIQUE,
            semester_id TEXT, semester_week INTEGER, is_enrollment_period INTEGER DEFAULT 0,
            is_exam_week INTEGER DEFAULT 0, is_event_day INTEGER DEFAULT 0, is_sem_break INTEGER DEFAULT 0,
            is_tally_date INTEGER DEFAULT 0, is_tally_date_positive INTEGER DEFAULT 0,
            is_store_closed INTEGER DEFAULT 0);
        CREATE TABLE Fact_Sales (sale_id INTEGER PRIMARY KEY, product_id INTEGER NOT NULL,
            date_id INTEGER NOT NULL, quantity_sold INTEGER, cumulative_monthly_units INTEGER,
            daily_depletion_rate REAL, days_of_supply REAL, is_censored INTEGER,
            imputation_flag INTEGER DEFAULT 0, tally_date_flag INTEGER DEFAULT 0,
            transaction_type TEXT DEFAULT 'sale', entered_by TEXT, order_type TEXT);
        CREATE TABLE Closure_Log (closure_id INTEGER PRIMARY KEY, closure_date TEXT,
            is_closed INTEGER, reason TEXT, created_by TEXT, date_logged TEXT);
        CREATE TABLE Event_Log (event_id INTEGER PRIMARY KEY, event_date TEXT,
            event_name TEXT, event_description TEXT, created_by TEXT, date_logged TEXT);
        CREATE TABLE Inventory_Count (count_id INTEGER PRIMARY KEY, product_id INTEGER NOT NULL,
            count_month TEXT NOT NULL, quantity INTEGER NOT NULL, note TEXT, counted_by TEXT,
            date_logged TEXT, UNIQUE (product_id, count_month));
    """)
    for n in range(-10, 40):
        d = TODAY + timedelta(days=n)
        c.execute("INSERT INTO Dim_Date (date_id, calendar_date) VALUES (?, ?)",
                  (calendar_extent.date_id_for(d), d.isoformat()))
    c.execute("INSERT INTO Fact_Sales (sale_id, product_id, date_id, quantity_sold, transaction_type) "
              "VALUES (1, 1, ?, 3, 'sale')", (calendar_extent.date_id_for(TODAY - timedelta(days=2)),))
    c.commit()
    c.close()

    monkeypatch.setattr(dbmod, "DB_PATH", path)
    monkeypatch.setattr(dbmod, "_initialised", False)
    monkeypatch.setattr(auth, "_failures", {})
    monkeypatch.setattr(backend, "_published_event_days", lambda: set())
    client = backend.app.test_client()
    client.db = path
    return client


def sign_in(api, user):
    with api.session_transaction() as s:
        s["user"] = user


def lines(api):
    c = sqlite3.connect(api.db)
    c.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in c.execute("SELECT * FROM Edit_Log ORDER BY log_id")]
    except sqlite3.OperationalError:            # table not created yet: nothing logged
        return []


def edit_tally(api, headers=None, **body):
    payload = {"calendar_date": day(-2), "quantity_sold": 3, "transaction_type": "SALE"} | body
    return api.put("/api/tally/1", json=payload, headers=headers)


# ---------------------------------------------------------------- writing

def test_a_staff_edit_is_logged_with_both_values_and_the_admin_confirmation(api):
    sign_in(api, "staff")
    assert edit_tally(api, quantity_sold=5, headers=ADMIN).status_code == 200
    [line] = lines(api)
    assert line["username"] == "staff" and line["admin_confirmed"] == 1
    assert line["action"] == "edit" and line["change_type"] == "Tally entry" and line["target"] == "Lanyard"
    assert line["old_value"] == f"3 units, sale, {us(day(-2))}"
    assert line["new_value"] == f"5 units, sale, {us(day(-2))}"


def test_the_admins_own_edit_is_not_marked_confirmed(api):
    sign_in(api, "admin")
    assert edit_tally(api, calendar_date=day(-1), order_type="bulk").status_code == 200
    [line] = lines(api)
    assert line["username"] == "admin" and line["admin_confirmed"] == 0
    assert line["new_value"] == f"3 units, sale (bulk order), {us(day(-1))}"


def test_a_removal_keeps_what_was_removed(api):
    sign_in(api, "admin")
    assert api.delete("/api/tally/1").status_code == 200
    [line] = lines(api)
    assert line["action"] == "remove" and line["new_value"] is None
    assert line["old_value"] == f"3 units, sale, {us(day(-2))}"


def test_a_refused_edit_leaves_no_line(api):
    sign_in(api, "staff")
    assert edit_tally(api, quantity_sold=5).status_code == 403                          # no password
    assert edit_tally(api, quantity_sold=5, headers={auth.ADMIN_PASSWORD_HEADER: "x"}).status_code == 403
    assert edit_tally(api, quantity_sold=-4, headers=ADMIN).status_code == 400          # invalid
    assert lines(api) == []


def test_saving_the_same_values_is_not_logged(api):
    sign_in(api, "admin")
    assert edit_tally(api).status_code == 200
    assert lines(api) == []


def test_adding_new_records_is_not_logged(api):
    sign_in(api, "staff")
    assert api.post("/api/events", json={"calendar_date": day(5), "event_name": "Fair"}).status_code == 200
    assert api.post("/api/inventory", json={"product_id": 1, "count_month": MONTH, "quantity": 10}).status_code == 200
    assert api.put(f"/api/calendar/{day(3)}/closure", json={"closed": True, "reason": "Holiday"}).status_code == 200
    assert lines(api) == []


def test_stock_count_change_and_removal(api):
    sign_in(api, "admin")
    count = {"product_id": 1, "count_month": MONTH, "quantity": 10}
    api.post("/api/inventory", json=count)
    api.post("/api/inventory", json={**count, "quantity": 12})
    count_id = sqlite3.connect(api.db).execute("SELECT count_id FROM Inventory_Count").fetchone()[0]
    api.delete(f"/api/inventory/{count_id}")
    change, removal = lines(api)
    month = TODAY.strftime("%B %Y")
    assert (change["change_type"], change["target"], change["old_value"], change["new_value"]) == \
        ("Stock count", f"Lanyard, {month}", "10 units", "12 units")
    assert (removal["action"], removal["old_value"]) == ("remove", "12 units")


def test_event_edit_and_reopening_a_day(api):
    sign_in(api, "admin")
    ev = api.post("/api/events", json={"calendar_date": day(5), "event_name": "Fair"}).get_json()["event"]
    api.put(f"/api/events/{ev['event_id']}", json={"calendar_date": day(6), "event_name": "Book Fair"})
    api.put(f"/api/calendar/{day(3)}/closure", json={"closed": True, "reason": "Holiday"})
    api.put(f"/api/calendar/{day(3)}/closure", json={"closed": False})
    event, closure = lines(api)
    assert (event["old_value"], event["new_value"]) == (f"Fair, {us(day(5))}", f"Book Fair, {us(day(6))}")
    assert (closure["change_type"], closure["old_value"], closure["new_value"]) == \
        ("Store closure", "Closed, Holiday", "Open")


def test_item_status_and_price(api):
    sign_in(api, "admin")
    api.put("/api/products/1/status", json={"discontinued": True})
    api.put("/api/products/1/status", json={"discontinued": True})          # no change: no line
    api.post("/api/products/1/price", json={"price_php": 55, "effective_from": day(0)})
    status, price = lines(api)
    assert (status["old_value"], status["new_value"]) == ("In stock", "Discontinued")
    assert (price["change_type"], price["old_value"], price["new_value"]) == \
        ("Listed price", "₱50.00", f"₱55.00, from {us(day(0))}")


# ---------------------------------------------------------------- reading

def test_only_the_admin_reads_the_log(api):
    sign_in(api, "staff")
    assert api.get("/api/logs").status_code == 403
    sign_in(api, "admin")
    r = api.get("/api/logs")
    assert r.status_code == 200 and r.get_json()["entries"] == []


def test_the_log_reads_newest_first_and_filters(api):
    sign_in(api, "staff")
    edit_tally(api, quantity_sold=5, headers=ADMIN)
    sign_in(api, "admin")
    api.put("/api/products/1/status", json={"discontinued": True})
    api.delete("/api/tally/1")

    body = api.get("/api/logs").get_json()
    assert body["total"] == 3 and body["users"] == ["admin", "staff"]
    assert [e["change_type"] for e in body["entries"]] == ["Tally entry", "Item status", "Tally entry"]
    assert body["entries"][-1]["admin_confirmed"] is True

    assert api.get("/api/logs?user=staff").get_json()["total"] == 1
    assert api.get("/api/logs?action=remove").get_json()["total"] == 1
    assert api.get("/api/logs?change_type=Item%20status").get_json()["total"] == 1
    assert api.get("/api/logs?q=discontinued").get_json()["total"] == 1
    assert api.get(f"/api/logs?from={day(1)}").get_json()["total"] == 0
    assert api.get(f"/api/logs?to={day(0)}").get_json()["total"] == 3
    page = api.get("/api/logs?limit=2&offset=2").get_json()
    assert len(page["entries"]) == 1 and page["total"] == 3
    assert api.get("/api/logs?from=yesterday").status_code == 400
