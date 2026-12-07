"""
eoq_savings_report.py - what ordering by EOQ saves a year, per item and store-wide,
for the paper (panel comment G).

    python scripts/eoq_savings_report.py

Reads what step5_prescriptive.py wrote (Result_Prescriptive: annual demand,
the per-item holding cost, EOQ under both ordering-cost scenarios) and the
monthly stock counts (inventory workbook + Inventory_Count). Writes nothing to
the database.

    data/eoq_savings_items.csv     one row per priced item and scenario
    data/eoq_savings_summary.csv   store-wide totals per scenario and baseline

For every item: TC(Q) = (D/Q)*S + (Q/2)*H, and

    saving = TC(the store's current habit) - TC(the capped EOQ)

under two baselines, because the store's real ordering is not recorded
(Restock_Log and Upcoming_Order are empty):

    counted   orders a year read from the monthly stock counts (a month whose
              count rose had a delivery); items without enough counts take
              the median of those with them. What the What to Order page
              shows (backend/eoq_savings.py).
    monthly   one order a month for every item - the plan's alternative.

These are the pipeline's own figures: an item's saved reorder settings, which
the page applies, are not used here. Costs are provisional (Block 5).
"""
import argparse
import os
import sqlite3
import sys

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "backend"))

from forecasting import ordering  # noqa: E402
import eoq_savings  # noqa: E402  (backend/eoq_savings.py: the counts the page reads)

OUT_ITEMS = os.path.join(ROOT, "data", "eoq_savings_items.csv")
OUT_SUMMARY = os.path.join(ROOT, "data", "eoq_savings_summary.csv")
BASELINES = ("counted", "monthly")


def load(con):
    return pd.read_sql_query("""
        SELECT r.product_id, p.item_name, r.fsn_class, p.unit_price_php AS price_php,
               r.ordering_cost_scenario AS scenario, r.ordering_cost_php AS S,
               r.holding_cost_php_per_unit_year AS H, r.holding_cost_basis,
               r.annual_demand AS D, r.eoq
          FROM Result_Prescriptive r JOIN Dim_Product p ON p.product_id = r.product_id
         WHERE r.rate_source IS NOT 'insufficient_data' AND r.eoq IS NOT NULL
         ORDER BY p.item_name, r.ordering_cost_scenario""", con)


def item_rows(df, habit):
    rows = []
    for r in df.itertuples(index=False):
        counted, source = habit[r.item_name]
        q = ordering.order_size(r.eoq, r.D)
        row = {"product_id": r.product_id, "item_name": r.item_name, "fsn_class": r.fsn_class,
               "price_php": r.price_php, "scenario": r.scenario, "ordering_cost_php": r.S,
               "holding_cost_php_per_unit_year": r.H, "holding_cost_basis": r.holding_cost_basis,
               "annual_demand": r.D, "eoq": r.eoq, "eoq_order": q,
               "eoq_capped": ordering.is_capped(r.eoq, r.D),
               "eoq_orders_per_year": r.D / q if q else None,
               "eoq_cost": ordering.total_cost(r.D, r.S, r.H, q),
               "habit_orders_per_year": counted, "habit_source": source}
        for base, n in (("counted", counted), ("monthly", ordering.ORDERS_PER_YEAR_MONTHLY)):
            sv = ordering.saving(r.D, r.S, r.H, n, r.eoq)
            row[f"cost_{base}"] = sv["habit_cost"] if sv else None
            row[f"saving_{base}"] = sv["saving"] if sv else None
        rows.append(row)
    return pd.DataFrame(rows)


def summary(items):
    out = []
    for scen, g in items.groupby("scenario", sort=False):
        for base in BASELINES:
            for cls in ("all", "F", "S"):
                s = g if cls == "all" else g[g["fsn_class"] == cls]
                before, saving = s[f"cost_{base}"].sum(), s[f"saving_{base}"].sum()
                out.append({
                    "scenario": scen, "ordering_cost_php": g["ordering_cost_php"].iloc[0],
                    "baseline": base, "fsn_class": cls, "items": len(s),
                    "items_saving": int((s[f"saving_{base}"] > 0).sum()),
                    "cost_now_php": before, "cost_eoq_php": s["eoq_cost"].sum(),
                    "saving_php": saving, "saving_share": saving / before if before else None,
                    "eoq_capped_items": int(s["eoq_capped"].sum()),
                })
    return pd.DataFrame(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--db", default=os.path.join(ROOT, "ustore.db"))
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    have = {r[1] for r in con.execute("PRAGMA table_info(Result_Prescriptive)")}
    if "holding_cost_basis" not in have:
        sys.exit("Result_Prescriptive has no holding_cost_basis - run "
                 "scripts/step5_prescriptive.py first.")
    df = load(con)
    if df.empty:
        sys.exit("Result_Prescriptive has no priced item - run the pipeline first.")
    habit, median = ordering.habits(eoq_savings.stock_counts(con), df["item_name"].unique())
    con.close()

    items = item_rows(df, habit)
    summ = summary(items)
    items.to_csv(OUT_ITEMS, index=False, lineterminator="\n")
    summ.to_csv(OUT_SUMMARY, index=False, lineterminator="\n")

    n_items = df["product_id"].nunique()
    n_counted = sum(1 for v in habit.values() if v[1] == ordering.HABIT_COUNTED)
    print(f"Priced items: {n_items}  |  habit read from stock counts: {n_counted}, "
          f"the rest at the median {median:.2f} orders a year")
    print(f"Holding cost: {ordering.HOLDING_RATE:.0%} of each item's price a year; "
          f"EOQ capped at {ordering.EOQ_CAP_MONTHS} months of demand\n")
    show = summ[summ["fsn_class"] == "all"].copy()
    for c in ("cost_now_php", "cost_eoq_php", "saving_php"):
        show[c] = show[c].map(lambda v: f"{v:,.0f}")
    show["saving_share"] = show["saving_share"].map(lambda v: f"{v:.1%}")
    print(show.drop(columns=["fsn_class"]).to_string(index=False))
    print(f"\nWrote {OUT_ITEMS}\n      {OUT_SUMMARY}")


if __name__ == "__main__":
    main()
