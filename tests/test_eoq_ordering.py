"""
Panel comment G: EOQ in purchasing decisions (forecasting/ordering.py), the
per-item holding cost step5 writes, and the savings the What to Order page
shows.
"""
import math
import os
import shutil
import sqlite3
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "backend"))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, os.path.join(ROOT, "tools"))

from forecasting import ordering as o  # noqa: E402

REAL_DB = os.path.join(ROOT, "ustore.db")


# ---- the rule ------------------------------------------------------------

def test_holding_cost_is_a_quarter_of_the_price_and_none_without_one():
    assert o.holding_cost(400.0) == pytest.approx(100.0)
    assert o.holding_cost(None) is None
    assert o.holding_cost(0) is None


def test_the_order_is_the_larger_of_the_eoq_and_the_shortfall():
    # EOQ 120.4 on 1,460 a year: well under the 730 cap, above a 50-unit shortfall
    assert o.order_quantity(True, 50, 120.4, 1460) == (121, "eoq")
    # a shortfall above the EOQ wins, and so does a tie
    assert o.order_quantity(True, 200, 120.4, 1460) == (200, "shortfall")
    assert o.order_quantity(True, 121, 120.4, 1460) == (121, "shortfall")
    # nothing is ordered above the reorder point, whatever the EOQ
    assert o.order_quantity(False, 0, 120.4, 1460) == (0, None)
    # no EOQ (no cost inputs): the shortfall alone
    assert o.order_quantity(True, 7, 0.0, 1460) == (7, "shortfall")


def test_the_eoq_is_capped_at_six_months_of_demand():
    assert o.order_size(5000.0, 1460) == 730
    assert o.is_capped(5000.0, 1460) and not o.is_capped(700.0, 1460)
    assert o.order_quantity(True, 10, 5000.0, 1460) == (730, "eoq")
    # the cap never pushes the order below what the shelf needs
    assert o.order_quantity(True, 900, 5000.0, 1460) == (900, "shortfall")


def test_a_part_unit_eoq_is_ordered_as_a_whole_unit():
    assert o.order_size(14.0000001, 1460) == 14
    assert o.order_size(14.2, 1460) == 15
    assert o.order_size(0.3, 2) == 1


def test_the_habit_counts_a_rise_between_consecutive_months_as_a_delivery():
    counts = [("2025-01", 10), ("2025-02", 30), ("2025-03", 20), ("2025-04", 15),
              ("2025-05", 40), ("2025-06", 35), ("2025-07", 30)]
    # 6 consecutive pairs, 2 rises -> 2/6 of the months -> 4 a year
    assert o.orders_per_year(counts) == pytest.approx(4.0)
    # a gap breaks the chain: Mar -> May is not compared
    gapped = [m for m in counts if m[0] != "2025-04"]
    assert o.orders_per_year(gapped) is None          # only 4 consecutive pairs left
    # no delivery seen: not measurable, rather than "zero orders a year"
    assert o.orders_per_year([(f"2025-{m:02d}", 100 - m) for m in range(1, 9)]) is None


def test_items_without_counts_take_the_median_of_those_with_them():
    rising = {f"2025-{m:02d}": (m % 2) * 10 for m in range(1, 8)}      # 3 rises in 6 pairs: 6/yr
    rare = {f"2025-{m:02d}": (10 if m == 4 else 0) for m in range(1, 8)}  # 1 rise: 2/yr
    got, median = o.habits({"A": rising, "B": rare}, ["A", "B", "C"])
    assert got["A"] == (pytest.approx(6.0), o.HABIT_COUNTED)
    assert got["B"] == (pytest.approx(2.0), o.HABIT_COUNTED)
    assert median == pytest.approx(4.0)
    assert got["C"] == (pytest.approx(4.0), o.HABIT_STORE_MEDIAN)


def test_the_saving_is_the_cost_gap_and_can_be_negative():
    D, S, H = 1460.0, 1250.0, 25.0
    q = math.ceil(math.sqrt(2 * D * S / H))                   # 383
    sv = o.saving(D, S, H, 12.0, math.sqrt(2 * D * S / H))
    assert sv["eoq_order"] == q
    assert sv["habit_cost"] == pytest.approx(12 * S + (D / 12) / 2 * H)
    assert sv["saving"] == pytest.approx(sv["habit_cost"] - (D / q * S + q / 2 * H))
    assert sv["saving"] > 0
    # ordering once a year is cheaper than the 6-month cap when an order is dear
    dear = o.saving(D, 200_000.0, 0.5, 1.0, 1e6)
    assert dear["eoq_order"] == 730 and dear["saving"] < 0


# ---- step5: the per-item holding cost -------------------------------------

def _db():
    if not os.path.exists(REAL_DB):
        pytest.skip("ustore.db not built")
    con = sqlite3.connect(f"file:{REAL_DB}?mode=ro", uri=True)
    if "holding_cost_basis" not in {r[1] for r in con.execute("PRAGMA table_info(Result_Prescriptive)")}:
        pytest.skip("step5 has not run since the per-item holding cost")
    return con


def test_step5_prices_holding_at_a_quarter_of_each_items_price():
    con = _db()
    rows = con.execute("""
        SELECT r.holding_cost_basis, r.holding_cost_php_per_unit_year, p.unit_price_php
          FROM Result_Prescriptive r JOIN Dim_Product p ON p.product_id = r.product_id
         WHERE r.rate_source IS NOT 'insufficient_data'""").fetchall()
    assert rows
    import step5_prescriptive as s5
    for basis, h, price in rows:
        if price:
            assert basis == "item_price" and h == pytest.approx(0.25 * price)
        else:
            assert basis == "store_average" and h == pytest.approx(s5.H_PHP_PER_UNIT_YEAR)


def test_eoq_is_no_longer_above_a_years_demand_for_most_items():
    """The finding behind comment G: at the blended PHP 1.46 holding cost EOQ
    was above a year of demand for 218 of 223 priced items. At 25% of each
    item's price it must be the exception, not the rule."""
    con = _db()
    n, over = con.execute("""
        SELECT COUNT(*), SUM(eoq > annual_demand) FROM Result_Prescriptive
         WHERE ordering_cost_scenario = 'low_admin_cost'""").fetchone()
    assert n > 0 and over < n / 2


# ---- the page --------------------------------------------------------------

@pytest.fixture
def api(tmp_path, monkeypatch):
    _db()
    import app as backend
    import db as dbmod
    db_path = tmp_path / "ustore.db"
    shutil.copy(REAL_DB, db_path)
    monkeypatch.setattr(dbmod, "DB_PATH", db_path)
    monkeypatch.setattr(dbmod, "_initialised", False)
    client = backend.app.test_client()
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    return client


def test_every_due_order_follows_the_rule(api):
    data = api.get("/api/reorder").get_json()
    if not data["available"]:
        pytest.skip("step5 has not run")
    for i in data["data"]["items"]:
        if not i.get("needs_reorder"):
            continue
        low = i["scenarios"]["low_admin_cost"]
        want = o.order_quantity(True, i["shortfall_qty"], low["eoq"], i["annual_demand"])
        assert (i["suggested_order_qty"], i["order_rule"]) == want
        assert i["suggested_order_qty"] >= i["shortfall_qty"]


def test_the_page_total_is_the_sum_of_the_item_savings(api):
    data = api.get("/api/reorder").get_json()
    if not data["available"]:
        pytest.skip("step5 has not run")
    s, items = data["data"]["summary"], data["data"]["items"]
    got = [i["eoq_saving_php"] for i in items if i["eoq_saving_php"] is not None]
    assert s["eoq_saving_items"] == len(got) > 0
    assert s["eoq_saving_total_php"] == pytest.approx(sum(got))
    assert all(i["eoq_saving_php"] is None for i in items if i["policy_state"] != "priced")


def test_the_simulation_accepts_an_order_that_depends_on_the_position():
    import inventory_simulation as sim
    # opening 5, ROP 4: day 1 sells 2 -> position 3 -> order up to 10 = 7 units
    out = sim.simulate([2, 0, 0, 0, 0], 5, 4, lambda pos: 10 - pos, 2)
    assert out["orders_placed"] == 1 and out["units_ordered"] == 7
    assert out["closing_on_hand"] == 10
