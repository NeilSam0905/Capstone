# EOQ in purchasing decisions, and what it saves

Panel comment G: *"Integrate the EOQ into purchasing decisions and quantify the cost savings
it can achieve."* Figures from the database as of 2026-12-07. All cost inputs are still
provisional, pending the USTore site visit.

## 1. What changed

| | Before | Now |
|---|---|---|
| Holding cost H | One store-wide figure: ₱1.46 per unit per year (25% × ₱210,000 ÷ 36,051 units) | **25% of each item's own price** per year (median ₱93.75) |
| EOQ above a year of demand | 218 of 223 priced items | **68 of 217** |
| Order quantity | Reorder point + 30 days of demand − stock on hand. EOQ "for reference only" | **The larger of the EOQ (capped at 6 months of demand) and that shortfall** |
| Savings shown | EOQ vs the system's own suggested quantity, items due now only | **EOQ vs the store's current ordering habit**, every priced item, plus a page total |

- **Holding cost.** One item has no price. It keeps the store-wide ₱1.46.
  `Result_Prescriptive.holding_cost_basis` records which basis each row used. A new step5
  gate checks that every `item_price` row is exactly 25% of the price.
- **The cap.** 131 of 217 items have an EOQ above 6 months of demand, mostly Slow items. The
  cap stops them from being bought years ahead.
- **The rule.** When stock reaches the reorder point, the order is the larger of the capped
  EOQ and the shortfall. EOQ alone could leave the shelf short; the shortfall alone ignores
  ordering cost.

Code: `forecasting/ordering.py` (one rule for every stage), `scripts/step5_prescriptive.py`,
`backend/app.py`, `backend/reorder_settings.py`, `backend/whatif.py`, `backend/eoq_savings.py`.

## 2. EOQ by class (₱1,250 per order)

| Class | Items | Median yearly demand | Median EOQ order | Median orders a year |
|---|---:|---:|---:|---:|
| Fast | 31 | 692 | 188 | 3.8 |
| Slow | 186 | 54 | 26 | 2.0 |

## 3. Cost savings

TC(Q) = (D/Q)·S + (Q/2)·H, in pesos a year. The saving is TC at the store's current ordering
habit minus TC at the capped EOQ.

The system has no record of actual orders (`Restock_Log` and `Upcoming_Order` are empty), so
the current habit is estimated in two ways:

- **Counted:** read from the monthly stock counts. A month whose count rose had a delivery.
  31 items have at least 6 consecutive monthly counts and at least one delivery. The rest
  take their median, **3 orders a year**. This is what the What to Order page shows.
- **Monthly:** one order a month for every item. This is the alternative the plan proposed.

| Ordering cost S | Baseline | Cost now (₱/yr) | Cost at EOQ (₱/yr) | **Saving (₱/yr)** | Share | Items saving |
|---|---|---:|---:|---:|---:|---:|
| ₱1,250 (admin cost) | counted | 1,576,901 | 1,243,058 | **333,843** | 21.2% | 211 of 217 |
| ₱1,250 (admin cost) | monthly | 3,442,678 | 1,243,058 | **2,199,619** | 63.9% | 217 of 217 |
| ₱200,000 (goods value) | counted | 130,986,230 | 81,252,296 | 49,733,934 | 38.0% | 208 of 217 |
| ₱200,000 (goods value) | monthly | 520,987,678 | 81,252,296 | 439,735,382 | 84.4% | 217 of 217 |

**Headline for the paper:** about **₱334,000 a year (21%)** at ₱1,250 per order against the
counted habit.

- At ₱1,250 per order, Fast items account for ₱101,577 of the saving and Slow items for
  ₱232,266.
- The ₱200,000 rows take the store's monthly goods value as if it were the cost of one order.
  They show how far the result moves with S. They are not a likely figure.
- The saving is reported signed. For 6 items the current habit is already cheaper, and it
  stays in the total as a negative.

Per item: `data/eoq_savings_items.csv`. Totals by class: `data/eoq_savings_summary.csv`.
Both come from `python scripts/eoq_savings_report.py`.

## 4. Does it work in practice?

`tools/eoq_policy_simulation.py` uses the inventory simulation's own model: continuous
review, lost sales, and real opening stock from the inventory workbook. It compares the two
order rules on the same items, demand and opening stock:

- 56 items with a real count;
- 3 origins (2025-10-24, 2026-01-22, 2026-04-22), 90 days each;
- the same reorder point for both rules; only the order size differs.

At S = ₱1,250:

| Rule | Fill rate | Units short | Lost sales (₱) | Mean stock (units) | Orders | Ordering + holding (₱) |
|---|---:|---:|---:|---:|---:|---:|
| Shortfall (before) | 0.8494 | 730 | 225,815 | 7,029 | 81 | 794,524 |
| **EOQ (now)** | **0.8762** | **600** | **176,115** | 7,400 | **44** | **756,997** |

- **Fill difference, EOQ minus shortfall:** **+0.0268**, 95% CI [+0.0045, +0.0494] (paired
  bootstrap clustered on the item).
- **At S = ₱200,000:** +0.0219, 95% CI [+0.0045, +0.0387].

**The savings are not bought by running out more often.** EOQ ordering served more demand and
lost ₱49,700 less in sales. It placed about half as many orders and held 5% more stock. This
covers the 56 items with a real stock count, not the whole catalogue. Data:
`data/eoq_policy_simulation.csv`.

## 5. What the store sees

- **Order box.** Shows the EOQ order when the EOQ sets it. The tooltip says how much the shelf
  actually needs.
- **EOQ box.** Shows the capped EOQ and "Saves about ₱X a year". The tooltip gives the habit
  it is compared with.
- **Under the list:** "Ordering by EOQ saves about ₱333,843 a year across 217 items". The (i)
  gives the habit, the cap, and the ₱200,000 reading.
- **How It's Worked Out.** The Order Quantity and EOQ formulas, and H as 25% of the item's
  price.
- **What if and Edit Settings.** A typed ordering or holding cost now moves the order too,
  whenever the EOQ sets it.

**The trade-off to state plainly.** Orders are larger and less frequent. Today 23 items are due:

| | Units | Value at selling price |
|---|---:|---:|
| Old rule | 902 | ₱191,275 |
| EOQ rule | 2,389 | ₱436,990 |

Over a year the store orders and holds for less, but each order needs more cash up front.

## 6. Limits

- **Holding cost uses the selling price.** The purchase cost is not in the data, so H is
  overstated by the store's markup and the EOQ is somewhat too small. That makes the savings
  conservative.
- **S is charged per item.** In practice one supplier order covers several items, so the
  real ordering cost per item is lower.
- **The habit is measured on 31 items.** The rest use the median. A count that rose because
  of a return or a correction is read as a delivery.
- **Not measured in the simulation:** the cash and storage space that larger orders need.
