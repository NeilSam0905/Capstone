# Potential inventory losses from inaccurate forecasts

Panel comment J: *"Add the potential inventory losses from inaccurate forecasts."* Figures from
the last Run Forecast (the checks end 2026-10-18), computed 2026-12-07.

## 1. Method

Each forecast is scored on the same 12 walk-forward windows behind the Demand Forecast
page's accuracy figures: 30-day windows from 2025-10-24 to 2026-10-18, stored in
`Result_Forecast_Check`. In every window, for every Fast item and every category:

| Miss | Units | Pesos |
|---|---|---|
| Forecast too low | units short = actual − forecast | **sales at risk** = units short × price |
| Forecast too high | extra units = forecast − actual | **extra stock** = extra units × price, plus a month's holding at 25% a year |

**Price.** Items use their own selling price. A category uses the unit-weighted average price
its priced items sold for over the 12 windows. Every window has a price.

**These are potential losses, not measured ones.** A low forecast loses a sale only if the
shelf had nothing else to give, and safety stock covers part of it. The real lost sales are
measured by `tools/inventory_simulation.py` on the items with stock counts. The selling price
also overstates what extra stock ties up by the store's markup.

### Methods compared

| Method | What it forecasts |
|---|---|
| **Shipped** | Fast items: Category Blend + School Calendar. Categories: 6-Month Average + School Calendar |
| Naive | The last day's sales, for 30 days |
| Last 30 Days Average | The last 30 days, repeated |
| 6-Month Average | The average day of the last 180, repeated |

The three simple methods are recomputed from the same series the forecasts are scored on,
using only the days before each window. These checks match exactly:

- all 528 stored actuals;
- the stored Last 30 Days Average, at both levels;
- the stored category 6-Month Average.

## 2. Results (₱, 12 windows)

### Fast items (31)

| Method | Units short | Units extra | Sales at risk | Extra stock | Holding on it | Total miss | Shipped vs this |
|---|---:|---:|---:|---:|---:|---:|---:|
| **Shipped** | 9,720 | 8,250 | **2,544,287** | **2,072,148** | 42,578 | **4,616,435** | |
| Naive | 18,280 | 6,877 | 4,888,460 | 1,613,825 | 33,161 | 6,502,285 | −29.0% |
| Last 30 Days Average | 10,943 | 10,517 | 2,990,895 | 2,787,340 | 57,274 | 5,778,235 | −20.1% |
| 6-Month Average | 11,325 | 8,427 | 3,165,643 | 2,052,891 | 42,183 | 5,218,534 | −11.5% |

### Categories (13)

| Method | Units short | Units extra | Sales at risk | Extra stock | Holding on it | Total miss | Shipped vs this |
|---|---:|---:|---:|---:|---:|---:|---:|
| **Shipped** | 10,973 | 12,076 | **3,819,204** | **4,214,151** | 86,592 | **8,033,355** | |
| Naive | 23,335 | 9,056 | 7,712,511 | 3,573,733 | 73,433 | 11,286,245 | −28.8% |
| Last 30 Days Average | 16,399 | 18,246 | 5,857,627 | 6,402,463 | 131,557 | 12,260,090 | −34.5% |
| 6-Month Average | 10,396 | 15,042 | 3,643,950 | 5,211,426 | 107,084 | 8,855,376 | −9.3% |

The total miss is sales at risk plus extra stock. The holding cost is part of the extra
stock's cost, so it is not added again.

## 3. Reading it

- **Fast items:** the shipped forecasts would have put **₱2.54M of sales at risk** and tied
  **₱2.07M** up in extra stock over the 12 months.
- **Against simpler methods:** the shipped models miss **9–35% fewer pesos**. Against ordering
  on last month's sales (Last 30 Days Average), that is ₱1.16M less at item level (−20%) and
  ₱4.23M less at category level (−35%).
- **The plain 6-Month Average is the closest competitor.** At category level it has slightly
  fewer sales at risk (₱3.64M against ₱3.82M) but ₱1.00M more in extra stock. The calendar
  adjustment trades a little shortage risk for much less overstock.
- **Naive misses mostly on the short side.** Repeating the last day under-forecasts badly
  after a quiet day.
- **The sums are large next to annual sales because they add 12 separate misses.** They are
  the peso size of forecast error, not a loss the store booked.

## 4. Where it is

- **Demand Forecast page:** an **If the Next 30 Days Is Missed** card for the category or
  item on screen. It looks ahead rather than back:
  - It takes the recommended forecast for the next 30 days.
  - It applies how far that series' forecast fell short and overshot, as a share of what was
    forecast, over its own last 12 checks.
  - It shows the result as sales at risk (if too low) and extra stock (if too high).
  - Example: Bags is forecast at 226 units. It has run 33% short and 29% over, which gives
    about ₱14,300 at risk or ₱12,700 of extra stock.
  - An (i) explains why the figures are potential (`GET /api/forecast/error-cost?scope=&key=`,
    `forecasting/error_cost.py::outlook`).
  - The 12-month totals above stay for the paper only.
- **Paper tables:**
  - `python scripts/forecast_error_cost.py` writes `data/forecast_error_cost_summary.csv` and
    `data/forecast_error_cost_folds.csv` (every window, method and series).
  - The card and the script use the same functions (`forecasting/error_cost.py`), and a test
    checks they agree.
