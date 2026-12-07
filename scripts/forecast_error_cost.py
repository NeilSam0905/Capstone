"""
forecast_error_cost.py - the potential inventory losses from forecast misses,
in pesos, for the shipped models and three simpler methods (panel comment J).

    python scripts/forecast_error_cost.py

Scored on the same 12 walk-forward windows the Demand Forecast page's
accuracy figures come from (Result_Forecast_Check, written by Run Forecast),
for every Fast item and every category:

    Shipped                the recommended model, as stored by the last run
                           (item: Category Blend + School Calendar;
                            category: 6-Month Average + School Calendar)
    Naive                  the last day's sales, repeated for 30 days
    Last 30 Days Average   the last 30 days' sales, repeated
    6-Month Average        the average day of the last 180, repeated

The three simple forecasts are recomputed here from the same series step4 /
step4c score, over the same windows, using only the days before each window;
the script checks first that those series reproduce every stored actual.

Each window's miss is costed by forecasting/error_cost.py: units short x
price = sales at risk; extra units x price = money tied up in extra stock,
plus its holding cost for the month (25% a year). Potential, not measured:
safety stock covers part of a shortfall (see the module's docstring).

    data/forecast_error_cost_folds.csv     every window, method and series
    data/forecast_error_cost_summary.csv   totals per level and method

Read-only.
"""
import argparse
import os
import sqlite3
import sys

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from forecasting import error_cost as ec  # noqa: E402
import forecast_options as fo  # noqa: E402
import step4_forecast_model as s4  # noqa: E402
import step4c_category_forecast as s4c  # noqa: E402

OUT_FOLDS = os.path.join(ROOT, "data", "forecast_error_cost_folds.csv")
OUT_SUMMARY = os.path.join(ROOT, "data", "forecast_error_cost_summary.csv")
H = ec.HORIZON_DAYS

SHIPPED = "Shipped"
SIMPLE = {                                  # name: f(history before the window) -> 30-day total
    "Naive": lambda v: float(v[-1]) * H,
    "Last 30 Days Average": lambda v: float(np.mean(v[-30:])) * H,
    "6-Month Average": lambda v: float(np.mean(v[-180:])) * H,
}
# The stored model each simple method should reproduce, where one is stored:
# a check that this script's windows are the page's windows.
STORED_TWIN = {("item", "Last 30 Days Average"): "rolling_mean_30",
               ("category", "Last 30 Days Average"): "rolling_mean_30",
               ("category", "6-Month Average"): "RM6_6month_180d"}
LEVEL_NAME = {"item": "Fast items", "category": "Categories"}


def item_series(con):
    products, fact, dim_date = s4.load_common(con)
    idx, _ = s4.build_calendar(fact, dim_date)
    by = dict(list(fact.groupby("product_id")))
    return idx, lambda key: (s4.build_series(by[int(key)], idx) if int(key) in by
                             else np.zeros(len(idx)))


def category_series(con):
    wide, _ = s4c.load_category_series(con)
    series, _, _ = s4c.trim_padding(wide)
    return series.index, lambda key: series[key].to_numpy(float)


def score(con, scope, idx, series_of):
    """Every window of the shipped model and the simple methods, costed."""
    model = fo.DEFAULTS[scope]
    rows = ec.check_rows(con, scope, model)
    if not rows:
        sys.exit(f"No stored {scope} checks for {model} - run Run Forecast "
                 f"(scripts/step4_forecast_model.py, step4c_category_forecast.py) first.")
    price = ec.prices_for(con, scope, rows)
    twins = {m: {(str(k), f): p for k, f, _s, _e, _a, p in ec.check_rows(con, scope, m)}
             for (sc, _n), m in STORED_TWIN.items() if sc == scope}

    out, mismatch, twin_off, twin_n = [], 0, {}, {}
    cache = {}
    for key, fold, start, end, actual, pred in rows:
        v = cache.setdefault(key, series_of(key))
        at = idx.get_loc(pd.Timestamp(start))
        if abs(v[at:at + H].sum() - actual) > 1e-6:
            mismatch += 1
        hist = v[:at]
        p = price.get(str(key))
        base = {"level": scope, "series_key": key, "fold": fold, "start_date": start,
                "end_date": end, "actual": actual, "price_php": p}
        out.append({**base, "method": SHIPPED, "model_id": model, "pred": pred,
                    **ec.fold_cost(actual, pred, p)})
        for name, f in SIMPLE.items():
            q = f(hist)
            twin = STORED_TWIN.get((scope, name))
            if twin and (str(key), fold) in twins[twin]:
                twin_n[name] = twin_n.get(name, 0) + 1
                if abs(twins[twin][(str(key), fold)] - q) > 1e-6:
                    twin_off[name] = twin_off.get(name, 0) + 1
            out.append({**base, "method": name, "model_id": None, "pred": q,
                        **ec.fold_cost(actual, q, p)})
    return pd.DataFrame(out), mismatch, len(rows), twin_off, twin_n


def summarise(folds):
    s = (folds.dropna(subset=["sales_at_risk_php"])
              .groupby(["level", "method"], sort=False)
              .agg(series=("series_key", "nunique"), windows=("fold", "count"),
                   actual_units=("actual", "sum"), short_units=("short_units", "sum"),
                   extra_units=("extra_units", "sum"),
                   sales_at_risk_php=("sales_at_risk_php", "sum"),
                   extra_stock_php=("extra_stock_php", "sum"),
                   extra_holding_php=("extra_holding_php", "sum"))
              .reset_index())
    s["miss_php"] = s["sales_at_risk_php"] + s["extra_stock_php"]
    shipped = s[s["method"] == SHIPPED].set_index("level")["miss_php"]
    s["shipped_vs_this_php"] = s.apply(lambda r: shipped[r["level"]] - r["miss_php"], axis=1)
    s["shipped_vs_this_pct"] = s.apply(
        lambda r: (shipped[r["level"]] / r["miss_php"] - 1) if r["miss_php"] else np.nan, axis=1)
    return s


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--db", default=os.path.join(ROOT, "ustore.db"))
    args = ap.parse_args()
    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)

    parts = []
    for scope, load in (("item", item_series), ("category", category_series)):
        idx, series_of = load(con)
        df, mismatch, n, twin_off, twin_n = score(con, scope, idx, series_of)
        print(f"{LEVEL_NAME[scope]}: {df['series_key'].nunique()} series x "
              f"{df['fold'].nunique()} windows ({df['start_date'].min()} .. {df['end_date'].max()})")
        print(f"   actuals reproduced from the series: {n - mismatch} of {n}"
              + ("" if not mismatch else "  <- the data changed since the last Run Forecast"))
        for name, k in twin_n.items():
            print(f"   {name} matches the stored {STORED_TWIN[(scope, name)]}: "
                  f"{k - twin_off.get(name, 0)} of {k}")
        unpriced = df.loc[df["method"] == SHIPPED, "price_php"].isna().sum()
        if unpriced:
            print(f"   {unpriced} window(s) have no price and are left out of the peso totals")
        parts.append(df)
    con.close()

    folds = pd.concat(parts, ignore_index=True)
    summ = summarise(folds)
    folds.to_csv(OUT_FOLDS, index=False, lineterminator="\n")
    summ.to_csv(OUT_SUMMARY, index=False, lineterminator="\n")

    print("\nPotential losses over the 12 windows (PHP; selling prices; potential, not measured):\n")
    show = summ[["level", "method", "series", "short_units", "extra_units", "sales_at_risk_php",
                 "extra_stock_php", "extra_holding_php", "miss_php", "shipped_vs_this_pct"]].copy()
    for c in ("short_units", "extra_units", "sales_at_risk_php", "extra_stock_php",
              "extra_holding_php", "miss_php"):
        show[c] = show[c].map(lambda v: f"{v:,.0f}")
    show["shipped_vs_this_pct"] = show["shipped_vs_this_pct"].map(
        lambda v: "" if pd.isna(v) or v == 0 else f"{v:+.1%}")
    print(show.rename(columns={"shipped_vs_this_pct": "shipped vs this"}).to_string(index=False))
    print(f"\nWrote {OUT_FOLDS}\n      {OUT_SUMMARY}")


if __name__ == "__main__":
    main()
