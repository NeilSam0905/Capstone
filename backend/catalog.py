"""
catalog.py — per-product measured stats (ADUS, stock, days of supply, etc.),
computed live from ustore.db on every request instead of being dumped to a
JSON fixture once. The math is ported unchanged from
`UST Prototype Design/scripts/generate_fixtures.py` (the reference
implementation Phase 1 wrote for exactly this computation) - same queries,
same denominators, just re-expressed as live reads so a new tally shows up
immediately instead of needing a fixture regeneration.

Nothing here invents a number: anything the pipeline has not produced
(current_stock with no count on record, days_of_supply with no demand rate)
stays None/null rather than being guessed.
"""
import csv
import re
import statistics
from collections import defaultdict
from datetime import date

from db import ENTRY_PHP, ENTRY_UNITS, INVENTORY_CSV, SALE_ONLY, pesos, rows

ALL_SUPPLIERS = "All Suppliers"
ALL_CATEGORIES = "All Categories"
UNATTRIBUTED = "Unattributed"


def load_csv_stock():
    """Latest inventory count per canonical item name, from the historical
    inventory workbook. Covers a minority of products and stops at the
    workbook's last month (Block 3/B10)."""
    if not INVENTORY_CSV.exists():
        return {}
    latest = {}
    with open(INVENTORY_CSV, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            item = r["canonical_item_name"].strip()
            month = r["Date"][:7]
            try:
                qty = float(r["Quantity"] or 0)
            except ValueError:
                continue
            cur = latest.get(item)
            if cur is None or month > cur["month"]:
                latest[item] = {"month": month, "qty": 0.0}
                cur = latest[item]
            if month == latest[item]["month"]:
                latest[item]["qty"] += qty
    return latest


def load_counted_stock(con):
    """Latest staff-entered monthly count per product_id, from the Digital
    Tallying Interface's inventory card (Inventory_Count)."""
    if not con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='Inventory_Count'"
    ).fetchone():
        return {}
    cols = {r[1] for r in con.execute("PRAGMA table_info(Inventory_Count)")}
    seen_col = "seen_through_sale_id" if "seen_through_sale_id" in cols else "NULL"
    added_col = "added_balance" if "added_balance" in cols else "NULL"
    out = {}
    for r in rows(con, f"""
            SELECT product_id, count_month, quantity, date_logged, {seen_col} AS seen,
                   {added_col} AS added
              FROM Inventory_Count
             WHERE (product_id, count_month) IN (
                   SELECT product_id, MAX(count_month) FROM Inventory_Count GROUP BY product_id)
        """):
        day = count_day(r["count_month"], r["date_logged"])
        typed_that_day = bool(r["date_logged"]) and str(r["date_logged"])[:10] == day
        out[r["product_id"]] = {
            "month": r["count_month"], "qty": float(r["quantity"]), "day": day,
            # Only a count that stands for the day it was typed knows which of
            # that day's sales it already saw; a count standing for the 1st of
            # its month comes before every sale of that day.
            "seen": r["seen"] if typed_that_day else None,
            # on hand + units added (stock_add.py), not a shelf count
            "added": bool(r["added"]),
        }
    return out


def count_day(month, logged):
    """The day a count stands for. The monthly count sheets record on-hand
    stock at the START of each billing month (manuscript, Chapter 3, data
    sources), so a count stands for the 1st of its month - unless it was typed
    later in that same month (a recount, or a correction from Current
    Inventory), when it stands for the day it was typed. A count typed after
    its month ended (an imported report) keeps the 1st."""
    if logged and str(logged)[:7] == month:
        return str(logged)[:10]
    return f"{month}-01"


def units_out_since(con, day_by_pid, seen_by_pid=None, added=frozenset()):
    """product_id -> units that left the shelf on or after that product's
    count day: every tallied row, whatever its type - sales, and the damaged,
    promo and transfer removals that are not demand but do empty the shelf.

    A product in `added` has units added to its stock (stock_add.py) rather
    than a shelf count, and its figure already has every sale typed before it
    taken off. For it, a sale entered in the app comes off exactly when it was
    typed after the figure (sale_id above `seen_through_sale_id`), whatever
    day it is dated: Sales Tally always subtracts, and never twice. A
    workbook-loaded row has no lasting sale_id, so the day rule below stays.

    On the count day itself, a sale entered in the app (tally_date_flag = 0)
    whose sale_id is at or below the count's `seen_through_sale_id` was
    already in the tally when the count was typed - it left the shelf before
    the count, so the count already reflects it and it is not taken off again
    (QA-040: counting 15 after selling 4 that day must show 15, not 11).
    App rows keep their sale_id across pipeline runs (step2 only reloads
    tally_date_flag = 1), so the comparison stays valid.

    Everything else on the count day is still included: a workbook-loaded row
    has no time and is renumbered on every run, and an older count has no
    marker, so whether such a sale came before or after the count is unknown -
    counting it makes the estimate lower (an earlier reorder alert), not
    higher (a missed one)."""
    if not day_by_pid or not con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='Fact_Sales'").fetchone():
        return {}
    seen_by_pid = seen_by_pid or {}
    by_id = {pid for pid in added if seen_by_pid.get(pid) is not None}
    lowest_seen = min((seen_by_pid[pid] for pid in by_id), default=None)
    out = defaultdict(float)
    for r in rows(con, """
        SELECT f.product_id, d.calendar_date, f.rowid AS sale_id,
               f.tally_date_flag AS flag, f.quantity_sold AS units
          FROM Fact_Sales f JOIN Dim_Date d ON d.date_id = f.date_id
         WHERE d.calendar_date >= ? OR (? IS NOT NULL AND f.rowid > ?)
    """, (min(day_by_pid.values()), lowest_seen, lowest_seen)):
        pid = r["product_id"]
        day = day_by_pid.get(pid)
        if not day:
            continue
        seen = seen_by_pid.get(pid)
        if pid in by_id and r["flag"] == 0:
            if r["sale_id"] > seen:
                out[pid] += r["units"] or 0
            continue
        if r["calendar_date"] < day:
            continue
        if (r["calendar_date"] == day and seen is not None and r["flag"] == 0
                and r["sale_id"] <= seen):
            continue
        out[pid] += r["units"] or 0
    return out


def stock_history(con, product_id, item_name):
    """Every month one item was counted, oldest first, from both sources
    load_current_stock reads: [{month, qty, source}]. A month in both takes
    the staff count, as load_current_stock does."""
    by_month = {}
    if INVENTORY_CSV.exists():
        with open(INVENTORY_CSV, encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r["canonical_item_name"].strip() != item_name:
                    continue
                try:
                    qty = float(r["Quantity"] or 0)
                except ValueError:
                    continue
                m = by_month.setdefault(r["Date"][:7], {"month": r["Date"][:7], "qty": 0.0, "source": "workbook"})
                m["qty"] += qty
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='Inventory_Count'").fetchone():
        for r in rows(con, "SELECT count_month, quantity FROM Inventory_Count WHERE product_id = ?",
                      (product_id,)):
            by_month[r["count_month"]] = {"month": r["count_month"], "qty": float(r["quantity"]),
                                          "source": "counted"}
    return [{**v, "qty": int(v["qty"])} for _, v in sorted(by_month.items())]


def load_discontinued(con):
    """Item names the store has marked discontinued (Product_Status). Empty
    on a database that predates the table."""
    if not con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='Product_Status'"
    ).fetchone():
        return set()
    return {r["item_name"] for r in rows(
        con, "SELECT item_name FROM Product_Status WHERE discontinued = 1")}


def load_current_stock(con, name_by_id):
    """The one current-stock number per product, from the two sources this
    project has: the historical inventory workbook and staff counts typed
    into the interface.

    **The more recent month wins, and a tie goes to the staff count.** A
    count someone took this month is better evidence than a workbook row
    from the same month, and the workbook does not extend past its last
    export - so once the store is entering counts, they take over naturally
    without a switch to flip.

    **A staff count is then a running balance:** the count, less every unit
    tallied out since its count day (units_out_since), never below 0. The
    tally is what moves stock between counts. Units entered in the
    Inventory tab are added to the figure (stock_add.py), and sales typed
    after that come off it; the admin's correction resets it.

    A workbook figure is NOT run down. The newest is months old and the
    deliveries since are unknown, so subtracting that long a run of sales
    would read as empty shelves. It stays as counted until staff count the
    item in the Inventory tab, after which it runs down like any count.

    Keyed by product_id on the way out (the CSV side is keyed by canonical
    item name, which is what it has)."""
    csv_stock = load_csv_stock()
    counted = load_counted_stock(con)

    out = {}
    for pid, name in name_by_id.items():
        from_csv = csv_stock.get(name)
        from_staff = counted.get(pid)
        if from_staff and (not from_csv or from_staff["month"] >= from_csv["month"]):
            out[pid] = {**from_staff, "source": "counted"}
        elif from_csv:
            out[pid] = {**from_csv, "source": "workbook"}

    days = {pid: s["day"] for pid, s in out.items() if s["source"] == "counted"}
    gone = units_out_since(con, days, {pid: out[pid].get("seen") for pid in days},
                           {pid for pid in days if out[pid].get("added")})
    for pid in days:
        s = out[pid]
        s["counted_qty"] = s["qty"]
        s["out_since"] = gone.get(pid, 0.0)
        s["qty"] = max(0.0, s["qty"] - s["out_since"])
    return out


def compute_stats(con, date_range=None, start=None, end=None):
    """product_id -> measured stats dict. Mirrors generate_fixtures.py.

    `date_range` (one of the topbar's labels) windows the *sales* aggregates —
    total_units, adus, avg_monthly, cv, first/last sale and the monthly series
    — to the months that range covers. For "Custom Range", `start`/`end`
    ('YYYY-MM', inclusive) are the window; see range_bounds.

    It deliberately does NOT window current_stock or days_of_supply. Those
    describe the stockroom as it is now, not a slice of history, so re-cutting
    them per filter would make them wrong. fsn_class is likewise left alone:
    it is a pipeline output over the full history, not something this request
    recomputes.

    None (the default) means the full history, so every existing caller —
    /api/reorder and /api/fsn among them — behaves exactly as before.
    """
    products = rows(con, "SELECT product_id, item_name FROM Dim_Product")
    name_by_id = {p["product_id"]: p["item_name"] for p in products}

    lo, hi = range_bounds(date_range, months_seen(con), start, end)
    conds, args = [], []
    if lo:
        conds.append("substr(d.calendar_date, 1, 7) >= ?")
        args.append(lo)
    if hi:
        conds.append("substr(d.calendar_date, 1, 7) <= ?")
        args.append(hi)
    # Every sales aggregate below counts sales only (see db.SALE_ONLY).
    full = f"WHERE {SALE_ONLY}"
    where = " AND ".join([full] + conds)
    args = tuple(args)

    agg_sql = f"""
        SELECT f.product_id,
               {ENTRY_UNITS}                                          AS entry_units,
               {ENTRY_PHP}                                            AS entry_php,
               SUM(f.quantity_sold)                                   AS total_units,
               COUNT(DISTINCT f.date_id)                              AS observed_days,
               COUNT(DISTINCT CASE WHEN f.is_censored = 1 THEN f.date_id END) AS censored_days,
               SUM(CASE WHEN f.imputation_flag = 1 THEN f.quantity_sold * 0.5
                        ELSE f.quantity_sold END)                     AS weighted_units,
               MIN(d.calendar_date)                                   AS first_sale,
               MAX(d.calendar_date)                                   AS last_sale
        FROM Fact_Sales f JOIN Dim_Date d ON d.date_id = f.date_id
        {{where}}
        GROUP BY f.product_id
    """
    monthly_sql = """
        SELECT f.product_id, substr(d.calendar_date, 1, 7) AS month,
               SUM(f.quantity_sold) AS units, COUNT(DISTINCT f.date_id) AS tally_days
        FROM Fact_Sales f JOIN Dim_Date d ON d.date_id = f.date_id
        {where}
        GROUP BY 1, 2 ORDER BY 1, 2
    """

    # Two passes when a window is active, and they answer different questions.
    # The full-history pass decides which products this map covers, and so
    # which of them carry a stock reading and a days-of-supply. The windowed
    # pass supplies the sales figures. Holding membership on the full history
    # is what stops "Last 3 Months" from blanking the stock column for an item
    # that simply did not sell in those three months.
    full_agg = rows(con, agg_sql.format(where=full))
    if conds:
        win_agg = {a["product_id"]: a for a in rows(con, agg_sql.format(where=where), args)}
        monthly = rows(con, monthly_sql.format(where=where), args)
    else:
        win_agg = {a["product_id"]: a for a in full_agg}
        monthly = rows(con, monthly_sql.format(where=full))
    series = defaultdict(list)
    for m in monthly:
        series[m["product_id"]].append(m)

    rate = load_demand_rate(con)
    stock = load_current_stock(con, name_by_id)

    # A product outside the window sold nothing in it — which is a real zero,
    # not missing data, and must not read as "no stats" to compute_catalog.
    no_sales = {"total_units": 0, "observed_days": 0, "censored_days": 0,
                "weighted_units": 0, "first_sale": None, "last_sale": None,
                "entry_units": 0, "entry_php": 0.0}

    stats = {}
    for full in full_agg:
        pid = full["product_id"]
        a = win_agg.get(pid, no_sales)
        denom = a["observed_days"] - a["censored_days"]
        units_by_month = [m["units"] for m in series[pid]]
        sigma = statistics.pstdev(units_by_month) if len(units_by_month) > 1 else 0.0
        mean_month = sum(units_by_month) / len(units_by_month) if units_by_month else 0.0
        st = stock.get(pid)
        stats[pid] = {
            "product_id": pid,
            "total_units": a["total_units"],
            "entry_units": a["entry_units"],
            "entry_php": a["entry_php"],
            "observed_days": a["observed_days"],
            "censored_days": a["censored_days"],
            "active_tally_dates": denom,
            "adus": round(a["weighted_units"] / denom, 4) if denom else 0.0,
            "avg_monthly": round(mean_month, 1),
            "sigma_monthly": round(sigma, 2),
            "cv": round(sigma / mean_month * 100, 1) if mean_month else 0.0,
            "first_sale": a["first_sale"],
            "last_sale": a["last_sale"],
            "current_stock": int(st["qty"]) if st else None,
            "stock_as_of": st["month"] if st else None,
            "stock_source": st["source"] if st else None,
            # The running balance's parts (staff counts only; None otherwise):
            # current_stock = stock_counted - stock_out_since_count, floored at 0.
            "stock_counted": int(st["counted_qty"]) if st and "counted_qty" in st else None,
            "stock_out_since_count": int(st["out_since"]) if st and "out_since" in st else None,
            "stock_count_day": st.get("day") if st else None,
            "days_of_supply": days_of_supply(int(st["qty"]) if st else None, rate.get(pid)),
        }
    return stats, series


def load_demand_rate(con):
    """product_id -> the daily demand rate the reorder point was priced on
    (Result_Prescriptive.avg_daily_demand), for items that HAVE a reorder
    point. The same rate /api/reorder divides by for days_cover_remaining, so
    the Stock Position and Current Stock "days" agree with the Reorder list
    (QA-041). Items with no learnable rate get no days figure anywhere."""
    if not con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='Result_Prescriptive'"
    ).fetchone():
        return {}
    return {r["product_id"]: r["rate"] for r in rows(con, """
        SELECT product_id, MAX(avg_daily_demand) AS rate
          FROM Result_Prescriptive
         WHERE reorder_point IS NOT NULL
         GROUP BY product_id
    """)}


def days_of_supply(stock, rate):
    """Days the units on hand last at the reorder rate - current_stock (the
    running balance) / rate, as app.py computes days_cover_remaining. It used
    to be the pipeline's Fact_Sales.days_of_supply, a workbook-era figure that
    ignored staff counts and every sale since, so the same item could read
    168 days on Stock Position and 1,065 on Reorder."""
    if stock is None or not rate or rate <= 0:
        return None
    return round(stock / rate, 1)


def compute_catalog(con, date_range=None, start=None, end=None):
    """Dim_Product joined to its measured stats — mirrors dataService.js's
    CATALOG constant. `date_range` (and `start`/`end` for a custom range) is
    passed straight to compute_stats; see there for exactly which fields it
    windows and which it leaves alone."""
    products = rows(con, """
        SELECT product_id, item_name, category, unit_price_php, supplier_name,
               payment_status, lead_time_days, fsn_class, is_hvl, entry_date, is_active
        FROM Dim_Product ORDER BY item_name
    """)
    stats, _series = compute_stats(con, date_range, start, end)
    discontinued = load_discontinued(con)
    # The price in force today, for showing. unit_price_php stays the sheet
    # price: pesos() needs it for sales from before a price change.
    current_price = {r["product_id"]: r["price_php"] for r in rows(con, """
        SELECT product_id, price_php FROM Item_Price_Change WHERE effective_from <= ?
        ORDER BY effective_from, change_id
    """, (date.today().isoformat(),))}

    catalog = []
    for p in products:
        s = stats.get(p["product_id"], {})
        total_units = s.get("total_units") or 0
        is_discontinued = p["item_name"] in discontinued
        row = {
            **p,
            # Marked discontinued by the store: reads as inactive everywhere
            # is_active is honoured (the tally item pickers among them).
            "is_active": 0 if is_discontinued else p["is_active"],
            "discontinued": is_discontinued,
            "current_price_php": current_price.get(p["product_id"], p["unit_price_php"]),
            "supplier_name": p["supplier_name"] or UNATTRIBUTED,
            "category": p["category"] or "Uncategorised",
            "total_units": total_units,
            "adus": s.get("adus", 0.0),
            "avg_monthly": s.get("avg_monthly", 0.0),
            "cv": s.get("cv", 0.0),
            "active_tally_dates": s.get("active_tally_dates", 0),
            "censored_days": s.get("censored_days", 0),
            "current_stock": s.get("current_stock"),
            "stock_as_of": s.get("stock_as_of"),
            "stock_source": s.get("stock_source"),
            "stock_counted": s.get("stock_counted"),
            "stock_out_since_count": s.get("stock_out_since_count"),
            "stock_count_day": s.get("stock_count_day"),
            "days_of_supply": s.get("days_of_supply"),
            "first_sale": s.get("first_sale"),
            "last_sale": s.get("last_sale"),
            "revenue": pesos(total_units, p["unit_price_php"], s.get("entry_units", 0), s.get("entry_php", 0.0)),
            "has_history": p["product_id"] in stats,
        }
        catalog.append(row)
    return catalog


def matches(product, supplier=None, category=None):
    return (not supplier or supplier == ALL_SUPPLIERS or product["supplier_name"] == supplier) \
        and (not category or category == ALL_CATEGORIES or product["category"] == category)


def months_seen(con):
    return sorted({r["month"] for r in rows(con, """
        SELECT DISTINCT substr(d.calendar_date, 1, 7) AS month
        FROM Fact_Sales f JOIN Dim_Date d ON d.date_id = f.date_id
    """)})


RANGE_MONTHS = {"This Month": 1, "Last 3 Months": 3,
                "Last 6 Months": 6, "Last 12 Months": 12}
ALL_TIME = "All Time"
CUSTOM_RANGE = "Custom Range"
_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def _month_or_none(v):
    return v if isinstance(v, str) and _MONTH_RE.match(v) else None


def range_bounds(date_range, months, start=None, end=None, default_n=None):
    """(first, last) month ('YYYY-MM') the range admits; either may be None,
    meaning unbounded on that side.

    "Custom Range" takes `start`/`end` as given (inclusive, whole months; a
    malformed one is ignored rather than guessed at, and a reversed pair is
    swapped). Every other label is range_cutoff's lower bound with no upper
    one."""
    if date_range == CUSTOM_RANGE:
        lo, hi = _month_or_none(start), _month_or_none(end)
        if lo and hi and lo > hi:
            lo, hi = hi, lo
        return lo, hi
    return range_cutoff(date_range, months, default_n), None


def range_cutoff(date_range, months, default_n=None):
    """First month ('YYYY-MM') the range admits, or None meaning "no window".

    Counted in months that actually carry sales rather than calendar months,
    so "Last 3 Months" means the last three months with data in them, and
    "This Month" means the most recent month that has any. That is what makes
    the shortest range useful: the calendar month you are standing in is
    routinely still empty, and a range that renders an empty dashboard is a
    range nobody picks twice.
    """
    if date_range == ALL_TIME or not months:
        return None
    n = RANGE_MONTHS.get(date_range, default_n)
    if n is None:
        return None
    return months[max(0, len(months) - n)]


def in_range(month, date_range, months, start=None, end=None):
    # default_n=12 preserves /api/sales/monthly's long-standing behaviour for a
    # missing or unrecognised range. range_cutoff's own default is "no window",
    # which is what the catalog needs so an un-filtered call stays full-history.
    lo, hi = range_bounds(date_range, months, start, end, default_n=12)
    return (lo is None or month >= lo) and (hi is None or month <= hi)


def fsn_sensitivity(con, thresholds=(75, 80, 85)):
    """step3_fsn_classification.py's sensitivity table - the F/S/N split at
    three ADUS percentile cutoffs - computed by step3's own classify(), so it
    applies the same two rules as the live classes: no Fast item without a
    sale in the last 90 days, and an item with no recorded sales is
    Non-moving. The 80th row therefore equals Dim_Product's split. It used to
    rank ADUS alone (p80 F=63 against a live F=31 - QA-012)."""
    import pandas as pd
    import step3_fsn_classification as step3      # scripts/, on sys.path via pipeline

    products = pd.read_sql("SELECT product_id, item_name, entry_date FROM Dim_Product", con)
    r = step3.classify(products, step3.load_fact(con))
    out = {}
    for t in thresholds:
        if f"class_{t}" not in r.moving:
            continue
        labels = r.moving[f"class_{t}"]
        out[f"p{t}"] = {
            "F": int((labels == "F").sum()),
            "S": int((labels == "S").sum()),
            "N": int(len(r.non_moving)),
            "cutoff": round(float(r.cutoffs[t]), 4),
        }
    return out


# The manuscript's sources for the FSN method (Sec. 2.1.3 and 3.3.1), as its
# reference list prints them. `basis` says what each one supports, so the
# Classification page can show why each rule is there, not only that it is.
FSN_REFERENCES = [
    {"cite": "Dunford et al., 2014",
     "basis": "The Pareto principle: roughly 80% of the output comes from 20% of the "
              "inputs. This is why the Fast cutoff is the top 20% of selling rates "
              "(the 80th percentile).",
     "full": "Dunford, R., Su, Q., Tamang, E., & Wintour, A. (2014). The Pareto principle. "
             "PEARL. https://doi.org/10.24382/swfr-wr17"},
    {"cite": "Tambunan et al., 2018",
     "basis": "FSN analysis with Pareto-based class boundaries, applied to a comparable "
              "inventory; FSN directs attention to the items that drive most sales.",
     "full": "Tambunan, M. M., Syahputri, K., Rizkya, I., Sari, R. M., & Cahyo, M. D. (2018). "
             "Storage design using fast moving, slow moving and non moving (FSN) analysis. "
             "MATEC Web of Conferences, 197, Article 14005. "
             "https://doi.org/10.1051/matecconf/201819714005"},
    {"cite": "Mohammed et al., 2024",
     "basis": "Pareto-based FSN boundaries in retail and institutional inventory "
              "management.",
     "full": "Mohammed, H. O., Abdullahi, S., & Abba, A. (2024). Inventory management "
             "methods, approaches, benefits, and challenges. International Journal of Social "
             "Sciences and Management Review, 7(4), 164-177. "
             "https://doi.org/10.37602/IJSSMR.2024.7410"},
    {"cite": "Axsäter, 2006",
     "basis": "Classifying items by how fast they deplete over a period: the selling "
              "rate (ADUS) the classes are drawn on.",
     "full": "Axsäter, S. (2006). Inventory control (2nd ed.). Springer."},
    {"cite": "Han et al., 2022",
     "basis": "The three classes: fast and consistent turnover, irregular or reduced "
              "turnover, and no sales in the observation window (Non-moving).",
     "full": "Han, J., Pei, J., & Tong, H. (2022). Data mining: Concepts and techniques "
             "(4th ed.). Morgan Kaufmann."},
    {"cite": "Syntetos et al., 2005",
     "basis": "Demand that comes and goes is a pattern of its own and is judged on the "
              "days an item was actually on sale, not on calendar days.",
     "full": "Syntetos, A. A., Boylan, J. E., & Croston, J. D. (2005). On the categorization "
             "of demand patterns. Journal of the Operational Research Society, 56(5), "
             "495-503. https://doi.org/10.1057/palgrave.jors.2601841"},
]


def fsn_basis(con, thresholds=(75, 80, 85), borderline_limit=50):
    """How the FSN classes are drawn, with the numbers behind them: the rules
    and their settings (from step3_fsn_classification.py, not restated), the
    ADUS cutoff and F/S/N split at each threshold, how many items keep their
    class across all three (the manuscript's stability test, Sec. 3.3.1), the
    borderline items, and the sources.

    Computed by step3's own classify() on the data as it is now. The classes on
    Dim_Product were written by the last update, so `last_update` carries
    their split too, and `matches_last_update` says whether the two agree; a
    tally recorded since then can move an item before the next update does.
    """
    import pandas as pd
    import step3_fsn_classification as step3      # scripts/, on sys.path via pipeline

    products = pd.read_sql("SELECT product_id, item_name, entry_date FROM Dim_Product", con)
    r = step3.classify(products, step3.load_fact(con))
    moving, primary = r.moving, step3.PRIMARY_THRESHOLD
    thresholds = [t for t in thresholds if f"class_{t}" in moving]

    by_threshold = [{
        "percentile": t,
        "cutoff": round(float(r.cutoffs[t]), 4),
        "F": int((moving[f"class_{t}"] == "F").sum()),
        "S": int((moving[f"class_{t}"] == "S").sum()),
        "N": int(len(r.non_moving)),
        "primary": t == primary,
    } for t in thresholds]

    label_cols = [f"class_{t}" for t in thresholds]
    borderline = moving[moving[label_cols].nunique(axis=1) > 1] if len(moving) else moving
    n_moving = int(len(moving))
    n_stable = n_moving - int(len(borderline))
    hvl = int(moving["HVL"].sum()) if "HVL" in moving else 0

    stored = {k: 0 for k in ("F", "S", "N")}
    for row in con.execute("SELECT fsn_class, COUNT(*) FROM Dim_Product "
                           "WHERE fsn_class IS NOT NULL GROUP BY fsn_class"):
        if row[0] in stored:
            stored[row[0]] = int(row[1])
    live = next((b for b in by_threshold if b["primary"]), None)

    window_end = r.last_any_sale
    return {
        "rules": {
            "primary_percentile": primary,
            "thresholds": thresholds,
            "stale_days": step3.STALE_DAYS,
            "hvl_min_dates": step3.HVL_MIN_DATES,
            "imputed_weight": 0.5,
            "excludes_censored_days": bool(step3.EXCLUDE_CENSORED_DAYS),
        },
        "window_end": None if pd.isna(window_end) else window_end.date().isoformat(),
        "by_threshold": by_threshold,
        "moving": n_moving,
        "stable": n_stable,
        "stable_share": round(n_stable / n_moving, 4) if n_moving else None,
        # The manuscript's test: the 80th percentile is confirmed when most
        # items keep their class at all three cutoffs.
        "confirmed": bool(n_moving and n_stable / n_moving > 0.5),
        "borderline_count": int(len(borderline)),
        "borderline": [{
            "product_id": int(b.product_id),
            "item_name": b.item_name,
            "adus": round(float(b.ADUS), 3),
            "selling_days": int(b.active_tally_dates),
            "classes": {str(t): getattr(b, f"class_{t}") for t in thresholds},
        } for b in borderline.sort_values("ADUS", ascending=False)
                             .head(borderline_limit).itertuples()],
        "demoted_stale": int(len(r.demoted)),
        "hvl": hvl,
        "never_sold": int(len(r.never_sold)),
        "last_update": stored,
        "matches_last_update": bool(live and all(stored[k] == live[k] for k in ("F", "S", "N"))),
        "references": FSN_REFERENCES,
    }
