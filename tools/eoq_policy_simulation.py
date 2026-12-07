"""
tools/eoq_policy_simulation.py
------------------------------------------------------------------
Panel comment G, step 4: does ordering by EOQ hold up in practice, or are its
savings bought by running out more often?

Two order rules on the committed reorder point (the service tiering), on the
same SKUs, the same demand and the same REAL opening stock - only the order
size differs:

    shortfall  the What to Order page's rule before comment G: bring the
               inventory position up to the reorder point + 30 days of demand
    eoq        the rule now (forecasting/ordering.py): the larger of the EOQ,
               capped at 6 months of demand, and that shortfall

The simulation is tools/inventory_simulation.py's own - continuous review,
lost sales, receipts after the lead time - and so is its population: the SKUs
whose opening stock is a real count in the inventory workbook, at the rolling
origins that have one. Everything the policy uses (rate, tier, reorder point,
EOQ) is fitted strictly before each origin. EOQ's holding cost is 25% of the
item's price (step5_prescriptive.item_holding_cost).

Reported per rule and ordering-cost scenario: fill rate, units and pesos of
lost sales, stock held (units and pesos), orders placed, and the window's
ordering + holding cost in pesos. The fill difference is read with a paired
bootstrap clustered on the SKU, as inventory_simulation.py reads its own.

Read-only. Writes data/eoq_policy_simulation.csv.

Run: python tools/eoq_policy_simulation.py
"""
import argparse
import math
import os
import sqlite3
import sys
from types import SimpleNamespace

import numpy as np
import pandas as pd

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "scripts"))
sys.path.insert(0, os.path.join(_ROOT, "tools"))
sys.path.insert(0, os.path.join(_ROOT, "backend"))

from forecasting import ordering  # noqa: E402
from forecasting.policy import (  # noqa: E402
    DEFAULT_BUFFER_QUANTILE, DEFAULT_TIER_MIN_EFFICIENCY, DEFAULT_TIER_TARGET,
    trailing_rate_fn,
)
from step5_prescriptive import (  # noqa: E402
    DAYS_PER_YEAR, MIN_SALE_DAYS_FOR_RATE, ORDERING_COST_SCENARIOS, item_holding_cost,
)
import validate_policy_holdout as vph  # noqa: E402
import inventory_simulation as sim  # noqa: E402

REVIEW_DAYS = 30            # backend/app.py REVIEW_PERIOD_DAYS
RULES = ("shortfall", "eoq")
OUT_CSV = os.path.join(_ROOT, "data", "eoq_policy_simulation.csv")
SEED = 20261207


def order_fn(rule, rop, rate, eoq_units, annual):
    """The order size as a function of the inventory position at the trigger."""
    def f(position):
        short = ordering.shortfall(rop + REVIEW_DAYS * rate, position)
        if rule == "shortfall":
            return short
        return ordering.order_quantity(True, short, eoq_units, annual)[0]
    return f


def run_origin(eligible, products, prices, idx, observed, split, workbook, args):
    fitted = vph.fit(eligible, prices, split, args.cluster_k, False, observed=observed)
    rate_fn = trailing_rate_fn(int(DAYS_PER_YEAR), observed=observed,
                               min_sale_days=MIN_SALE_DAYS_FOR_RATE)
    tiers = vph.assign_tiers(eligible, products, fitted, split, rate_fn, args)
    rops = sim.reorder_points(eligible, products, fitted, split, rate_fn, tiers, args)

    origin_month = str(idx[split].date())[:7]
    names = {pid: products.loc[pid, "item_name"] for pid in eligible}
    opening = sim.opening_stock_at(workbook, origin_month, names, max_staleness=1)
    covered = sorted(set(rops) & set(opening))
    days = args.holdout_days

    rows = []
    for scenario, S in ORDERING_COST_SCENARIOS.items():
        for pid in covered:
            rate = float(fitted[pid]["rate"])
            annual = rate * DAYS_PER_YEAR
            H, _basis = item_holding_cost(prices.get(pid))
            q_eoq = ordering.eoq(annual, S, H)
            price = prices.get(pid)
            for rule in RULES:
                rop = rops[pid]["tiered"]
                out = sim.simulate(eligible[pid][split:split + days], opening[pid]["units"],
                                   rop, order_fn(rule, rop, rate, q_eoq, annual),
                                   rops[pid]["lead_time"])
                rows.append({
                    "origin": str(idx[split].date()), "scenario": scenario, "rule": rule,
                    "sku": pid, "price_php": price, "holding_php_per_unit_year": H,
                    "demand": out["demand"], "served": out["served"], "short": out["short"],
                    "mean_on_hand": out["mean_on_hand"], "orders_placed": out["orders_placed"],
                    "units_ordered": out["units_ordered"],
                    "lost_sales_php": out["short"] * price if price else np.nan,
                    "stock_value_php": out["mean_on_hand"] * price if price else np.nan,
                    "ordering_cost_php": out["orders_placed"] * S,
                    "holding_cost_php": out["mean_on_hand"] * H * days / DAYS_PER_YEAR,
                })
    return rows


def bootstrap_fill(per_sku, n_boot, seed=SEED):
    """eoq - shortfall fill, paired and clustered on the SKU, with a 95% CI."""
    w = per_sku.pivot_table(index="sku", columns="rule", values=["served", "demand"], aggfunc="sum")
    dem = w[("demand", "eoq")].to_numpy(float)
    se, ss = w[("served", "eoq")].to_numpy(float), w[("served", "shortfall")].to_numpy(float)
    n = len(dem)

    def d(ix):
        tot = dem[ix].sum()
        return (se[ix].sum() - ss[ix].sum()) / tot if tot > 0 else np.nan

    rng = np.random.default_rng(seed)
    draws = np.array([d(rng.integers(0, n, n)) for _ in range(n_boot)])
    return d(np.arange(n)), float(np.nanpercentile(draws, 2.5)), float(np.nanpercentile(draws, 97.5)), n


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[2])
    ap.add_argument("--db", default=os.path.join(_ROOT, "ustore.db"))
    ap.add_argument("--holdout-days", type=int, default=vph.HOLDOUT_DAYS)
    ap.add_argument("--origins", type=int, default=vph.DEFAULT_ORIGINS)
    ap.add_argument("--bootstrap", type=int, default=10_000)
    args = ap.parse_args()
    tier_args = SimpleNamespace(cluster_k=4, buffer_quantile=DEFAULT_BUFFER_QUANTILE,
                                tier_target=DEFAULT_TIER_TARGET,
                                tier_min_efficiency=DEFAULT_TIER_MIN_EFFICIENCY,
                                holdout_days=args.holdout_days, shrink=False)

    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    eligible, products, prices, idx, observed = vph.load(con)
    workbook = sim.load_workbook()

    rows = []
    for k in range(args.origins):
        split = len(idx) - args.holdout_days * (k + 1)
        if split < 200:
            break
        rows += run_origin(eligible, products, prices, idx, observed, split, workbook, tier_args)
    per = pd.DataFrame(rows)
    if per.empty:
        sys.exit("No origin has an opening stock count - nothing to simulate.")
    per.to_csv(OUT_CSV, index=False, lineterminator="\n")

    print("=" * 96)
    print("EOQ ORDERING vs THE SHORTFALL ORDER - real opening stock, lost sales, continuous review")
    print("=" * 96)
    print(f"Origins: {', '.join(sorted(per['origin'].unique()))}  |  "
          f"SKUs with a real count: {per['sku'].nunique()} (of {len(eligible)} eligible)")
    print(f"Holding cost {ordering.HOLDING_RATE:.0%} of the item's price a year; "
          f"EOQ capped at {ordering.EOQ_CAP_MONTHS} months of demand; "
          f"{args.holdout_days}-day windows\n")

    agg = (per.groupby(["scenario", "rule"], sort=False)
              .agg(demand=("demand", "sum"), served=("served", "sum"), short=("short", "sum"),
                   lost_sales_php=("lost_sales_php", "sum"),
                   mean_on_hand=("mean_on_hand", "sum"), stock_value_php=("stock_value_php", "sum"),
                   orders=("orders_placed", "sum"), ordering_php=("ordering_cost_php", "sum"),
                   holding_php=("holding_cost_php", "sum"))
              .reset_index())
    n_orig = per["origin"].nunique()
    agg["fill_rate"] = agg["served"] / agg["demand"]
    # Stock held: summed over SKUs, averaged over origins (each origin's figure
    # is already a mean over its own window) - inventory_simulation.py's convention.
    agg["mean_on_hand"] /= n_orig
    agg["stock_value_php"] /= n_orig
    agg["ordering_plus_holding_php"] = agg["ordering_php"] + agg["holding_php"]
    fmt = {c: (lambda v: f"{v:,.0f}") for c in agg.columns if c not in ("scenario", "rule", "fill_rate")}
    fmt["fill_rate"] = lambda v: f"{v:.4f}"
    print(agg.to_string(index=False, formatters=fmt))

    print("\nFill difference, eoq - shortfall (paired, clustered on the SKU, "
          f"{args.bootstrap:,} resamples):")
    for scenario in ORDERING_COST_SCENARIOS:
        d, lo, hi, n = bootstrap_fill(per[per["scenario"] == scenario], args.bootstrap)
        verdict = ("EOQ serves MORE" if lo > 0 else "EOQ serves LESS" if hi < 0
                   else "not separable from zero")
        print(f"   {scenario:17s} {d:+.4f}  95% CI [{lo:+.4f}, {hi:+.4f}]  over {n} SKUs  -> {verdict}")
    print(f"\nWrote {OUT_CSV}")


if __name__ == "__main__":
    main()
