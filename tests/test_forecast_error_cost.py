"""
Panel comment J: forecast misses in pesos (forecasting/error_cost.py), the
Demand Forecast page's card (GET /api/forecast/error-cost) and the paper's
comparison (scripts/forecast_error_cost.py).
"""
import os
import shutil
import sqlite3
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "backend"))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from forecasting import error_cost as ec  # noqa: E402

REAL_DB = os.path.join(ROOT, "ustore.db")


def test_a_low_forecast_puts_sales_at_risk_and_a_high_one_ties_up_stock():
    low = ec.fold_cost(actual=50, pred=30, price=200.0)
    assert (low["short_units"], low["extra_units"]) == (20, 0)
    assert low["sales_at_risk_php"] == 4000.0 and low["extra_stock_php"] == 0.0
    high = ec.fold_cost(actual=30, pred=50, price=200.0)
    assert (high["short_units"], high["extra_units"]) == (0, 20)
    assert high["extra_stock_php"] == 4000.0
    assert high["extra_holding_php"] == pytest.approx(4000.0 * 0.25 * 30 / 365)
    exact = ec.fold_cost(actual=30, pred=30, price=200.0)
    assert exact["sales_at_risk_php"] == exact["extra_stock_php"] == 0.0


def test_a_window_without_a_price_is_counted_but_left_out_of_the_pesos():
    rows = [ec.fold_cost(10, 5, 100.0), ec.fold_cost(10, 5, None)]
    t = ec.total(rows)
    assert (t["checks"], t["checks_unpriced"]) == (1, 1)
    assert t["sales_at_risk_php"] == 500.0 and t["short_units"] == 5.0


def test_a_category_is_priced_at_the_unit_weighted_price_of_its_sales():
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE Dim_Date (date_id INTEGER, calendar_date TEXT);
        CREATE TABLE Dim_Product (product_id INTEGER, unit_price_php REAL, forecast_category TEXT);
        CREATE TABLE Fact_Sales (product_id INTEGER, date_id INTEGER, quantity_sold REAL,
                                 transaction_type TEXT);
        INSERT INTO Dim_Date VALUES (1, '2026-01-10'), (2, '2026-03-10');
        INSERT INTO Dim_Product VALUES (1, 100, 'Pens'), (2, 300, 'Pens'), (3, NULL, 'Pens'),
                                       (4, 50, NULL);
        INSERT INTO Fact_Sales VALUES (1, 1, 3, 'sale'), (2, 1, 1, 'sale'), (3, 1, 9, 'sale'),
                                      (1, 1, 5, 'damaged'), (2, 2, 7, 'sale'), (4, 1, 2, 'sale');
    """)
    got = ec.category_prices(con, "2026-01-01", "2026-01-31")
    assert got["Pens"] == pytest.approx((3 * 100 + 1 * 300) / 4)    # unpriced, damaged, Mar left out
    assert got[ec.RESIDUE] == pytest.approx(50.0)


@pytest.fixture
def api(tmp_path, monkeypatch):
    if not os.path.exists(REAL_DB):
        pytest.skip("ustore.db not built")
    import app as backend
    import db as dbmod
    db_path = tmp_path / "ustore.db"
    shutil.copy(REAL_DB, db_path)
    monkeypatch.setattr(dbmod, "DB_PATH", db_path)
    monkeypatch.setattr(dbmod, "_initialised", False)
    client = backend.app.test_client()
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    return client


def test_the_outlook_applies_the_past_miss_shares_to_the_next_30_days():
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE Dim_Product (product_id INTEGER, unit_price_php REAL);
        INSERT INTO Dim_Product VALUES (7, 100);
        CREATE TABLE Result_Forecast_Check (scope TEXT, model TEXT, series_key TEXT, fold INTEGER,
            start_date TEXT, end_date TEXT, actual_30d REAL, pred_30d REAL, naive_30d REAL,
            snapshot_date TEXT);
        INSERT INTO Result_Forecast_Check VALUES
            ('item', 'm', '7', 0, '2026-01-01', '2026-01-30', 60, 50, 0, 'x'),
            ('item', 'm', '7', 1, '2026-01-31', '2026-03-01', 40, 50, 0, 'x'),
            ('item', 'm', '7', 2, '2026-03-02', '2026-03-31', 30, 50, 0, 'x');
    """)
    o = ec.outlook(con, "item", 7, "m", 200.0)
    # past: 10 short and 30 extra on 150 forecast -> 1/15 and 1/5 of the forecast
    assert (o["checks"], o["months_low"], o["months_high"]) == (3, 1, 2)
    assert o["short_units"] == pytest.approx(200 / 15) and o["extra_units"] == pytest.approx(40)
    assert o["sales_at_risk_php"] == pytest.approx(100 * 200 / 15)
    assert o["extra_stock_php"] == pytest.approx(4000)
    assert ec.outlook(con, "item", 8, "m", 200.0) is None         # no checks of its own


def test_the_card_matches_the_stored_forecast_and_checks(api):
    con = sqlite3.connect(f"file:{REAL_DB}?mode=ro", uri=True)
    import forecast_options as fo
    cat = con.execute("SELECT series_key FROM Result_Forecast_Check WHERE scope = 'category' "
                      "AND model = ? LIMIT 1", (fo.DEFAULTS["category"],)).fetchone()
    if cat is None:
        pytest.skip("no forecast run yet")
    r = api.get("/api/forecast/error-cost", query_string={"scope": "category", "key": cat[0]}).get_json()
    assert r["available"]
    units = con.execute("SELECT SUM(yhat) FROM Result_Category_Forecast WHERE forecast_category = ?",
                        cat).fetchone()[0]
    assert r["forecast_units"] == pytest.approx(units)
    assert r["short_units"] == pytest.approx(r["under_rate"] * units)
    assert r["sales_at_risk_php"] == pytest.approx(r["short_units"] * r["price"])
    assert api.get("/api/forecast/error-cost", query_string={"scope": "nope", "key": "x"}).status_code == 400


def test_the_paper_script_reproduces_the_stored_checks_and_the_card():
    """Its simple forecasts are recomputed from the series step4/step4c score;
    the stored actuals and the stored Last 30 Days Average must come back
    exactly, and its Shipped totals must be the card's."""
    if not os.path.exists(REAL_DB):
        pytest.skip("ustore.db not built")
    con = sqlite3.connect(f"file:{REAL_DB}?mode=ro", uri=True)
    import forecast_error_cost as fec
    for scope, load in (("item", fec.item_series), ("category", fec.category_series)):
        if not ec.check_rows(con, scope, fec.fo.DEFAULTS[scope]):
            pytest.skip("no forecast run yet")
        idx, series_of = load(con)
        df, mismatch, n, twin_off, twin_n = fec.score(con, scope, idx, series_of)
        assert mismatch == 0 and n > 0
        assert twin_n and not twin_off
        shipped = df[df["method"] == fec.SHIPPED]
        tot, _ = ec.cost_checks(con, scope, fec.fo.DEFAULTS[scope])
        assert shipped["sales_at_risk_php"].sum() == pytest.approx(tot["sales_at_risk_php"])
        assert shipped["extra_stock_php"].sum() == pytest.approx(tot["extra_stock_php"])
