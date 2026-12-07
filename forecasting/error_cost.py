"""
forecasting/error_cost.py - forecast misses in pesos (panel comment J: "Add the
potential inventory losses from inaccurate forecasts").

Every scored 30-day check (forecast_options.CHECK_TABLE, Result_Forecast_Check:
the 12 walk-forward windows behind each model's accuracy figures) is costed:

    under-forecast   units short  = max(0, actual - forecast)
                     sales at risk = units short x price
    over-forecast    extra units  = max(0, forecast - actual)
                     extra stock  = extra units x price        (money tied up)
                     its holding  = extra stock x 25% a year x 30/365

These are POTENTIAL losses, not measured ones. A shortfall in the forecast is
a lost sale only if the shelf had nothing else to give: safety stock covers
part of it, and tools/inventory_simulation.py measures the real lost sales on
the items it can. Prices are selling prices (the purchase cost is not in the
data), so "extra stock" is valued at what it would sell for.

Price of a category: the unit-weighted average price of its priced items'
sales over the scored windows - what a unit of that category typically sold
for.

Shared by the Demand Forecast page's card (backend/app.py,
GET /api/forecast/error-cost) and the paper's tables
(scripts/forecast_error_cost.py), so the two cannot disagree.
"""
HOLDING_RATE = 0.25          # a year, as forecasting/ordering.py
HORIZON_DAYS = 30
DAYS_PER_YEAR = 365.0
RESIDUE = "Uncategorised"    # step1b / step4c's bucket for an item with no category


def fold_cost(actual, pred, price, holding_rate=HOLDING_RATE, days=HORIZON_DAYS):
    """One check's miss in units and pesos. Pesos are None without a price."""
    short = max(0.0, float(actual) - float(pred))
    extra = max(0.0, float(pred) - float(actual))
    out = {"short_units": short, "extra_units": extra,
           "sales_at_risk_php": None, "extra_stock_php": None, "extra_holding_php": None}
    if price is not None and price > 0:
        out.update(sales_at_risk_php=short * price, extra_stock_php=extra * price,
                   extra_holding_php=extra * price * holding_rate * days / DAYS_PER_YEAR)
    return out


def total(rows):
    """Sum fold_cost() rows that carry a price. Also counts the unpriced."""
    keys = ("short_units", "extra_units", "sales_at_risk_php", "extra_stock_php", "extra_holding_php")
    out = dict.fromkeys(keys, 0.0)
    priced = unpriced = 0
    for r in rows:
        if r["sales_at_risk_php"] is None:
            unpriced += 1
            continue
        priced += 1
        for k in keys:
            out[k] += r[k]
    out.update(checks=priced, checks_unpriced=unpriced)
    return out


def item_prices(con):
    """{product_id: selling price} for the items that have one."""
    return {int(pid): float(p) for pid, p in con.execute(
        "SELECT product_id, unit_price_php FROM Dim_Product WHERE unit_price_php > 0")}


def category_prices(con, start, end):
    """{forecast category: unit-weighted average price} over [start, end],
    from the sales of the category's priced items."""
    rows = con.execute("""
        SELECT COALESCE(p.forecast_category, ?), SUM(f.quantity_sold * p.unit_price_php),
               SUM(f.quantity_sold)
          FROM Fact_Sales f
          JOIN Dim_Date d    ON d.date_id = f.date_id
          JOIN Dim_Product p ON p.product_id = f.product_id
         WHERE LOWER(COALESCE(f.transaction_type, 'sale')) = 'sale'
           AND p.unit_price_php > 0 AND d.calendar_date BETWEEN ? AND ?
         GROUP BY 1""", (RESIDUE, start, end)).fetchall()
    return {c: v / u for c, v, u in rows if u and u > 0}


def check_rows(con, scope, model):
    """The stored checks for one scope and model:
    [(series_key, fold, start_date, end_date, actual_30d, pred_30d)]."""
    try:
        return con.execute("""
            SELECT series_key, fold, start_date, end_date, actual_30d, pred_30d
              FROM Result_Forecast_Check WHERE scope = ? AND model = ?
             ORDER BY series_key, fold""", (scope, model)).fetchall()
    except Exception:          # sqlite3.OperationalError: no forecast run yet
        return []


def prices_for(con, scope, rows):
    """The price lookup for `rows` (check_rows output) at `scope`."""
    if scope == "item":
        return {str(k): v for k, v in item_prices(con).items()}
    if not rows:
        return {}
    return category_prices(con, min(r[2] for r in rows), max(r[3] for r in rows))


def unpriced_items(con, category, start, end):
    """[{item_name, units}] - the category's items that sold over [start, end]
    but have no price, most sold first. Their sales are left out of the
    category's average price (category_prices)."""
    rows = con.execute("""
        SELECT p.item_name, SUM(f.quantity_sold)
          FROM Fact_Sales f
          JOIN Dim_Date d    ON d.date_id = f.date_id
          JOIN Dim_Product p ON p.product_id = f.product_id
         WHERE LOWER(COALESCE(f.transaction_type, 'sale')) = 'sale'
           AND (p.unit_price_php IS NULL OR p.unit_price_php <= 0)
           AND COALESCE(p.forecast_category, ?) = ?
           AND d.calendar_date BETWEEN ? AND ?
         GROUP BY p.item_name HAVING SUM(f.quantity_sold) > 0
         ORDER BY 2 DESC, 1""", (RESIDUE, category, start, end)).fetchall()
    return [{"item_name": n, "units": u} for n, u in rows]


def outlook(con, scope, key, model, forecast_units):
    """What the next 30 days' forecast could miss, for one series, if it misses
    the way it did over its own stored checks: the past checks' units short and
    units extra as a share of what was forecast, applied to `forecast_units`.

    {checks, months_low, months_high, under_rate, over_rate, short_units,
     extra_units, price, sales_at_risk_php, extra_stock_php, extra_holding_php}
    - or None when the series has no checks or forecast nothing in them.
    Pesos are None without a price. Like the rest of this module: potential,
    not measured."""
    rows = [r for r in check_rows(con, scope, model) if str(r[0]) == str(key)]
    pred = sum(r[5] for r in rows)
    if not rows or pred <= 0 or forecast_units is None:
        return None
    under = sum(max(0.0, a - p) for *_x, a, p in rows) / pred
    over = sum(max(0.0, p - a) for *_x, a, p in rows) / pred
    price = prices_for(con, scope, rows).get(str(key))
    short, extra = under * forecast_units, over * forecast_units
    cost = fold_cost(short, 0.0, price)          # short units x price
    held = fold_cost(0.0, extra, price)          # extra units x price, and its holding
    unpriced = (unpriced_items(con, key, min(r[2] for r in rows), max(r[3] for r in rows))
                if scope == "category" else [])
    return {"checks": len(rows), "unpriced_items": unpriced,
            "months_low": sum(1 for *_x, a, p in rows if a > p),
            "months_high": sum(1 for *_x, a, p in rows if p > a),
            "under_rate": under, "over_rate": over,
            "short_units": short, "extra_units": extra, "price": price,
            "sales_at_risk_php": cost["sales_at_risk_php"],
            "extra_stock_php": held["extra_stock_php"],
            "extra_holding_php": held["extra_holding_php"]}


def cost_checks(con, scope, model):
    """(total, per-check rows) for one scope and model's stored checks."""
    rows = check_rows(con, scope, model)
    price = prices_for(con, scope, rows)
    per = [{"series_key": k, "fold": f, "start_date": s, "end_date": e, "actual": a, "pred": p,
            "price": price.get(str(k)), **fold_cost(a, p, price.get(str(k)))}
           for k, f, s, e, a, p in rows]
    return total(per), per
