"""
eoq_savings.py - what ordering by EOQ saves a year, against how the store
orders now (panel comment G). The rule and the formulas are
forecasting/ordering.py's; this module only gathers the stock counts the
store's ordering habit is read from and puts the figures on the What to Order
items (GET /api/reorder).

The habit is read from the monthly stock counts: the inventory workbook, and
the counts staff enter in the Tally Interface (Inventory_Count), a staff count
replacing the workbook's for the same item and month. A month whose count is
higher than the month before had a delivery. Items without enough counts take
the median of the items that have them.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.append(ROOT)        # forecasting/; appended so backend's own modules stay first
from forecasting import ordering  # noqa: E402

from db import INVENTORY_CSV  # noqa: E402

_workbook = {"mtime": None, "counts": {}}


def _workbook_counts():
    """{item: {month: units}} from the workbook, re-read only when it changes."""
    try:
        mtime = os.path.getmtime(INVENTORY_CSV)
    except OSError:
        return {}
    if _workbook["mtime"] != mtime:
        _workbook.update(mtime=mtime, counts=ordering.workbook_counts(INVENTORY_CSV))
    return _workbook["counts"]


def stock_counts(con):
    """{item name: {YYYY-MM: units}}: the workbook's counts with the staff's
    counts laid over them."""
    out = {k: dict(v) for k, v in _workbook_counts().items()}
    try:
        rows = con.execute("""
            SELECT p.item_name, ic.count_month, SUM(ic.quantity)
              FROM Inventory_Count ic JOIN Dim_Product p ON p.product_id = ic.product_id
             WHERE ic.count_month IS NOT NULL AND ic.quantity IS NOT NULL
             GROUP BY 1, 2""").fetchall()
    except Exception:            # sqlite3.OperationalError: an older ustore.db
        rows = []
    for name, month, qty in rows:
        if name and month and month not in ordering.PARTIAL_COUNT_MONTHS:
            out.setdefault(name, {})[month[:7]] = float(qty)
    return out


def _scenario_saving(item, scenario, orders):
    sc = item["scenarios"].get(scenario) or {}
    return ordering.saving(item["annual_demand"], sc.get("ordering_cost_php"),
                           sc.get("holding_cost_php_per_unit_year"), orders, sc.get("eoq"))


def apply(con, items):
    """Put each priced item's habit and EOQ saving on it, in place, and
    return the page's totals. Items that are not priced get None."""
    priced = [i for i in items if i.get("policy_state") == "priced" and i.get("annual_demand")]
    habit, median = ordering.habits(stock_counts(con), [i["item_name"] for i in priced])
    totals = {"low_admin_cost": 0.0, "high_goods_value": 0.0}
    n_items = n_saving = 0
    for i in items:
        i.update(habit_orders_per_year=None, habit_source=None, eoq_saving_php=None,
                 eoq_saving_high_php=None, cost_at_habit=None, cost_at_eoq_order=None)
    for i in priced:
        orders, source = habit[i["item_name"]]
        low = _scenario_saving(i, "low_admin_cost", orders)
        high = _scenario_saving(i, "high_goods_value", orders)
        i.update(habit_orders_per_year=orders, habit_source=source)
        if low:
            i.update(eoq_saving_php=low["saving"], cost_at_habit=low["habit_cost"],
                     cost_at_eoq_order=low["eoq_cost"])
            totals["low_admin_cost"] += low["saving"]
            n_items += 1
            n_saving += low["saving"] > 0
        if high:
            i["eoq_saving_high_php"] = high["saving"]
            totals["high_goods_value"] += high["saving"]
    return {
        "eoq_saving_total_php": totals["low_admin_cost"],
        "eoq_saving_total_high_php": totals["high_goods_value"],
        "eoq_saving_items": n_items,
        "eoq_saving_items_positive": n_saving,
        "habit_orders_per_year_median": median,
        "habit_counted_items": sum(1 for v in habit.values() if v[1] == ordering.HABIT_COUNTED),
        "eoq_cap_months": ordering.EOQ_CAP_MONTHS,
    }
