"""
forecasting/ordering.py - how much to order, and what EOQ ordering saves.

Panel comment G: "Integrate the EOQ into purchasing decisions and quantify the
cost savings it can achieve." One module, so the pipeline (step5), the What to
Order page (backend/app.py, reorder_settings.py, whatif.py), the savings table
for the paper (scripts/eoq_savings_report.py) and the inventory simulation
(tools/eoq_policy_simulation.py) all apply the same rule.

Holding cost, per item
----------------------
H = 25% of the item's own price, per unit per year. It used to be one blended
store-wide figure, 25% x PHP 210,000 inventory value / 36,051 units on hand =
PHP 1.46 per unit per year. Against a median item price of PHP 377 that is
far too low, and it made EOQ larger than a whole year of demand for 218 of 223
priced items. An item with no price keeps the blended figure (recorded as
`store_average` in Result_Prescriptive.holding_cost_basis). Both are
provisional, as every cost input is until the USTore site visit.

The order quantity
------------------
When stock is at or below the reorder point, the order is the LARGER of

  - the EOQ, capped at EOQ_CAP_MONTHS of the item's demand, and
  - the shortfall: what brings stock up to the reorder point plus one review
    period (30 days) of demand - the order the page used before.

The cap keeps a slow seller from being bought years ahead when its EOQ is
large; the shortfall keeps the order from leaving the shelf short when the
EOQ is small. Nothing is ordered while stock is above the reorder point.

The savings
-----------
TC(Q) = (D/Q) x S + (Q/2) x H, pesos of ordering and holding a year when
every order is Q units. The saving is TC at the store's current ordering
habit minus TC at the capped EOQ:

  habit   the orders a year the store places for the item now, read from the
          monthly stock counts: a month whose count is higher than the month
          before had a delivery. Measured only where an item has at least
          MIN_COUNT_PAIRS consecutive monthly counts and at least one
          delivery among them; every other item takes the median of the
          measured items.

The saving can be negative: when the store already orders less often than
the capped EOQ would, and ordering is expensive, the habit is cheaper. It is
reported signed, never clipped.
"""
import csv
import math
import statistics

HOLDING_RATE = 0.25            # of the item's price, per year (provisional)
EOQ_CAP_MONTHS = 6             # most demand one EOQ order may cover
MIN_COUNT_PAIRS = 6            # consecutive monthly counts needed to read a habit
ORDERS_PER_YEAR_MONTHLY = 12.0  # the "one order a month" alternative baseline

# The workbook month that is a partial count (187 of ~1,400 rows filled).
# step5_prescriptive.UNITS_ON_HAND_SOURCE and tools/inventory_simulation.py
# exclude the same month for the same reason.
PARTIAL_COUNT_MONTHS = frozenset({"2026-04"})

HABIT_COUNTED = "counted"          # read from the item's own stock counts
HABIT_STORE_MEDIAN = "store_median"  # the median of the counted items


def holding_cost(price, rate=HOLDING_RATE):
    """PHP per unit per year: `rate` of the item's price. None without a
    positive price."""
    if price is None or not math.isfinite(float(price)) or float(price) <= 0:
        return None
    return rate * float(price)


def eoq(annual, ordering, holding):
    """sqrt(2DS/H); 0.0 unless every input is positive."""
    if annual and ordering and holding and annual > 0 and ordering > 0 and holding > 0:
        return math.sqrt(2.0 * annual * ordering / holding)
    return 0.0


def total_cost(annual, ordering, holding, q):
    """TC(Q) = (D/Q)*S + (Q/2)*H, PHP a year. None without every input."""
    if not q or q <= 0 or not annual or not ordering or not holding:
        return None
    return (annual / q) * ordering + (q / 2.0) * holding


def eoq_cap(annual, months=EOQ_CAP_MONTHS):
    """The most units one order may cover: `months` of yearly demand."""
    return None if not annual or annual <= 0 else annual * months / 12.0


def order_size(eoq_units, annual, months=EOQ_CAP_MONTHS):
    """The EOQ as it is ordered: capped at `months` of demand and rounded UP
    to whole units (a part unit cannot be ordered). None without an EOQ."""
    if not eoq_units or eoq_units <= 0:
        return None
    cap = eoq_cap(annual, months)
    q = min(eoq_units, cap) if cap else eoq_units
    return max(1, math.ceil(round(q, 6)))      # round(.., 6): 14.0000001 stays 14


def is_capped(eoq_units, annual, months=EOQ_CAP_MONTHS):
    cap = eoq_cap(annual, months)
    return bool(eoq_units and cap and eoq_units > cap)


def shortfall(target, stock):
    """Units that bring `stock` up to `target`, rounded up; 0 when none."""
    return max(0, math.ceil(round(target - stock, 6)))


def order_quantity(needs, short_units, eoq_units, annual, months=EOQ_CAP_MONTHS):
    """What to order: 0 unless `needs`; else the larger of the capped EOQ and
    the shortfall. Returns (units, rule) with rule 'eoq' or 'shortfall' - which
    of the two set it (the shortfall wins a tie: it is what the shelf needs)."""
    if not needs:
        return 0, None
    q = order_size(eoq_units, annual, months)
    if q is None or q <= short_units:
        return short_units, "shortfall"
    return q, "eoq"


# ------------------------------------------------------------ the habit ----

def orders_per_year(counts, min_pairs=MIN_COUNT_PAIRS):
    """Deliveries a year read from monthly stock counts, or None.

    `counts` is [(YYYY-MM, units)], any order. Only CONSECUTIVE months are
    compared; a month whose count is above the month before had a delivery.
    None with fewer than `min_pairs` comparisons or no delivery seen.
    """
    by_month = sorted((m, float(q)) for m, q in counts)
    pairs = deliveries = 0
    for (m0, q0), (m1, q1) in zip(by_month, by_month[1:]):
        if _months_between(m0, m1) != 1:
            continue
        pairs += 1
        if q1 > q0:
            deliveries += 1
    if pairs < min_pairs or deliveries == 0:
        return None
    return deliveries / pairs * 12.0


def _months_between(a, b):
    return (int(b[:4]) * 12 + int(b[5:7])) - (int(a[:4]) * 12 + int(a[5:7]))


def workbook_counts(path, exclude=PARTIAL_COUNT_MONTHS):
    """{item name: {YYYY-MM: units}} from the inventory workbook. Rows are
    summed within an (item, month): the workbook splits an item by size and
    location (backend/catalog.py::load_csv_stock does the same)."""
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            for r in csv.DictReader(f):
                item = (r.get("canonical_item_name") or "").strip()
                month = (r.get("Date") or "")[:7]
                if not item or len(month) != 7 or month in exclude:
                    continue
                try:
                    qty = float(r.get("Quantity") or 0)
                except ValueError:
                    continue
                by = out.setdefault(item, {})
                by[month] = by.get(month, 0.0) + qty
    except OSError:
        return {}
    return out


def habits(counts_by_item, items):
    """{item: (orders a year, source)} for every name in `items`, and the
    store median used for the rest. `counts_by_item` is {item: {month: units}}.
    The median is over the items in `items` that have a measured habit, so it
    describes the items being priced, not the whole workbook."""
    measured = {}
    for name in items:
        c = counts_by_item.get(name)
        if c:
            n = orders_per_year(c.items())
            if n is not None:
                measured[name] = n
    median = statistics.median(measured.values()) if measured else ORDERS_PER_YEAR_MONTHLY
    out = {name: ((measured[name], HABIT_COUNTED) if name in measured
                  else (median, HABIT_STORE_MEDIAN)) for name in items}
    return out, median


def habit_cost(annual, ordering, holding, orders_a_year):
    """TC when the year's demand comes in `orders_a_year` equal orders."""
    if not orders_a_year or orders_a_year <= 0 or not annual or annual <= 0:
        return None
    return total_cost(annual, ordering, holding, annual / orders_a_year)


def saving(annual, ordering, holding, orders_a_year, eoq_units, months=EOQ_CAP_MONTHS):
    """{habit_cost, eoq_cost, saving, eoq_order} in PHP a year, or None
    without every input. eoq_order is the capped, whole-unit EOQ."""
    q = order_size(eoq_units, annual, months)
    before = habit_cost(annual, ordering, holding, orders_a_year)
    after = total_cost(annual, ordering, holding, q) if q else None
    if before is None or after is None:
        return None
    return {"habit_cost": before, "eoq_cost": after, "saving": before - after, "eoq_order": q}
