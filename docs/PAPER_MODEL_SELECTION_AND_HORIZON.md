# Paper text: model selection (comment E), the 30-day horizon (comment D) and the training data (comment F)

Ready to paste into the manuscript. Sections 1, 2 and 2A are written for the paper; section 3
lists the references they add; section 4 is for the authors only (where every figure comes
from).

Figures are from the last Run Forecast (12 walk-forward checks, 24 Oct 2025 – 18 Oct 2026),
`ustore.db` and the benchmark files in `data/`, read 7 Dec 2026.

---

## 1. Forecasting model selection

In response to the panel's recommendation to explore alternative forecasting models, the
study benchmarked more than 40 forecasting methods over three rounds before settling on the
models offered in the system. The candidates covered every major family:

- **simple averages:** moving averages over 3, 14, 30, 60, 90 and 180 days, a rolling median,
  a rolling 75th percentile, and the naive and seasonal-naive forecasts;
- **exponential smoothing:** simple exponential smoothing (EWMA) and ETS;
- **intermittent-demand methods:** Croston's method, the Syntetos–Boylan Approximation (SBA),
  the Teunter–Syntetos–Babai method (TSB), ADIDA and IMAPA;
- **ARIMA models:** ARIMA (1,1,1) and (2,1,2), weekly seasonal ARIMA, automatic order selection
  by AIC, and ARIMA with school-calendar inputs;
- **Prophet,** with and without the school calendar;
- **count regression:** negative binomial and zero-inflated negative binomial with calendar
  inputs;
- **machine learning:** random forest, extra trees, gradient boosting, XGBoost, LightGBM and
  ridge regression, per series and pooled across series.

Every method was scored on the same walk-forward design: each was trained only on the data
before a test window and asked to forecast the next 30 days, and this was repeated for 12
consecutive monthly windows. Accuracy is reported as the weighted absolute percentage error
(WAPE), the total absolute error divided by total sales, and as the mean absolute scaled error
(MASE). MAPE was not used to rank the methods because it is undefined in a window with no sales
and inflated by windows with very few, which are common in this data (Hyndman & Koehler, 2006).

No method from the larger families beat the simple ones by more than noise. The closest new
candidates came within one percentage point of WAPE of the best model at each level (negative
binomial with calendar inputs for categories, Poisson gradient boosting for Fast items), and
the paired bootstrap 95% intervals of the MASE difference included zero. This agrees with the
M3 and M4 forecasting competitions, in which simple statistical methods matched or beat more
complex and machine-learning methods (Makridakis et al., 2018). Because about 20 very different
methods reached roughly the same error, the remaining error comes from the volatility of the
store's sales, not from the choice of model.

The system therefore keeps six models at each level (Table X): the four most accurate in the
benchmark, plus two kept as references.

**Table X.** Forecasting models kept in the system, by accuracy over 12 monthly checks

| Level | Model | WAPE | Role |
|---|---|---:|---|
| Category (13) | **6-Month Average + School Calendar** | **47.6%** | Recommended |
| | 6-Month Average | 52.6% | Kept: accurate |
| | Prophet | 52.6% | Reference: established automatic model |
| | 3-Month Average | 58.0% | Kept: accurate, reacts faster to change |
| | TSB | 59.6% | Kept: built for intermittent demand |
| | Last 30 Days Average | 71.6% | Reference: naive baseline |
| Fast item (31) | **Category Blend + School Calendar** | **66.0%** | Recommended |
| | Weighted Average (EWMA) | 68.9% | Kept: accurate |
| | Category Blend | 69.1% | Kept: accurate |
| | TSB | 69.7% | Kept: built for intermittent demand |
| | Prophet | 76.5% | Reference: established automatic model |
| | Last 30 Days Average | 78.9% | Reference: naive baseline |

The models kept are supported by the forecasting literature:

- **Moving averages** are the standard benchmark that any forecasting method must beat, and
  they are hard to beat on short, noisy series (Hyndman & Athanasopoulos, 2021).
- **TSB** was designed for intermittent demand, where many days have no sales. Unlike Croston's
  method, it updates the chance of a sale every period, so it does not keep forecasting demand
  for an item that has stopped selling (Croston, 1972; Teunter et al., 2011). It suits the
  store, where 82% of item-days record no sale.
- **Prophet** is a widely used automatic forecasting model that handles trend, seasonality and
  holidays (Taylor & Letham, 2018). It is kept as a recognised reference point, even though it
  tended to over-forecast on this data.
- **The Last 30 Days Average** is the naive forecast: it assumes the next month sells the same
  as the last one, which is how the store would plan without the system. Every other model's
  accuracy is measured against it.

The recommended model at each level is the most accurate one. At the category level, the
6-Month Average with the school-calendar adjustment cut WAPE from 71.6% (naive) to 47.6%. At
the Fast-item level, the Category Blend with the school calendar averages the item's own TSB
forecast with its share of the category forecast. It cut WAPE from 78.9% to 66.0%. The other
models stay selectable on the Demand Forecast page, so the store can compare them on its own
items.

---

## 2. The 30-day forecasting horizon

The system forecasts the total demand of the next 30 days for every category and every Fast
item. The horizon was set by how the store buys and counts stock, and by what the data can
support:

1. **It matches the store's review cycle.** The store counts its stock at the start of each
   monthly billing cycle, so its stock is reviewed, and its purchasing decided, once a month.
   In a periodic-review policy, an order must cover the demand until the next review, which
   here is 30 days (Silver et al., 2017).
2. **It covers the supplier lead times.** Supplier lead times are 14 days for simple and
   printed shirts, 18 days for embroidered shirts and most other items, and 28 days for
   jackets. A 30-day forecast covers the longest of these, so the demand while an order is on
   its way always falls inside the horizon.
3. **It is the quantity the reorder calculation uses.** An order brings stock up to the
   reorder point plus 30 days of demand. The reorder point covers the lead time; the 30 days
   cover the period until the next review. The forecast therefore feeds the order directly,
   with no conversion between time scales.
4. **Daily sales are too sparse to forecast one day at a time.** Of the 99,458 item-days in the
   data, 81,747 (82%) record no sale. Summing demand over 30 days turns this pattern of
   occasional sales into a stable total. Temporal aggregation of this kind is an established
   way of improving forecasts of intermittent demand (Nikolopoulos et al., 2011).

The same horizon is used for categories and for Fast items, for the same reasons: both feed
the same monthly purchasing decision, and both are bound by the same supplier lead times.
Category totals are less sparse than single items, which is one reason they are forecast
more accurately (47.6% against 66.0% WAPE).

A 7- or 14-day forecast would not cover the 18- and 28-day lead times, so it could not size an
order that has to last until the delivery arrives. A 60-day forecast would reach past the next
monthly review, when the store can order again, and forecasts further ahead are less accurate.

---

## 2A. Quality of the training dataset

The forecasting models are trained on the store's own sales records, transformed into one
clean daily series per item. Table Y summarises the dataset.

**Table Y.** The training dataset

| | Count |
|---|---:|
| Sales period | 2 May 2024 – 18 Oct 2026 |
| Item-day records | 99,458 |
| &nbsp;&nbsp;with a sale | 17,711 (17.8%) |
| &nbsp;&nbsp;with no sale | 81,747 (82.2%) |
| Units sold | 99,240 |
| Catalogue items (after name consolidation) | 546 |
| &nbsp;&nbsp;with at least one unit sold | 286 |
| Suppliers (after name consolidation) | 20 |
| Records rejected by the transformation | 0 |
| Records with an allocated (estimated) quantity | 17,566 (17.7%) |
| Records with a known stock level | 14,160 (14.2%) |
| &nbsp;&nbsp;on which the item was out of stock | 1,787 |

The raw data come from handwritten tally sheets kept in Excel workbooks, which were not designed
for analysis. The following steps make them usable for training. Each step is applied the same
way on every update, so the cleaning is reproducible.

1. **Consistent item names.** The tally sheets name the same item in different ways (spelling,
   abbreviations, size or colour suffixes). A controlled vocabulary maps every name found on the
   sheets, 681 in all, to one canonical item, so each item's sales form a single series.
   Supplier names were standardised the same way. A name the vocabulary does not know is never
   dropped or guessed: it is held for staff to confirm under *Names to review*, and loaded once
   confirmed.
2. **Explicit zeros only where a sheet is a daily tally.** A blank cell on a daily tally sheet
   means nothing of that item was sold, so it is recorded as a zero. Some early sheets are
   periodic stock counts instead of daily tallies; their blanks mean "not recorded" and are left
   out rather than turned into zeros, which would understate demand.
3. **Price-grouped entries are allocated, and marked.** Part of the historical sheets record one
   quantity for every item sold at a given price instead of naming the item. These quantities
   are divided among the items at that price in proportion to their stock (from the inventory
   count of the same month, else the nearest month, else equally). The resulting records,
   17.7% of the dataset, are flagged as estimated, and the product classification gives them
   half the weight of a recorded sale.
4. **Out-of-stock days are separated from no-demand days.** A day with no sale can mean nobody
   wanted the item or that there was none to sell. Where a stock count exists, days on which the
   item was out of stock are flagged. The Fast/Slow/Non-moving classification leaves them out of
   an item's selling rate, so a stock-out is not read as slow demand. The flag is possible only
   where the store's inventory counts reach (14.2% of records); elsewhere the two cases cannot
   be told apart, and the forecasts treat every recorded day alike.
5. **Only everyday sales count as demand.** Units recorded as damaged, promotional or
   transferred leave the shelf, so they reduce stock, but they are kept out of the demand the
   models learn from. So are bulk orders and pre-orders: they are real sales, but one large
   order would otherwise read as a jump in everyday demand.
6. **Automatic checks on every update.** Each step of the pipeline ends with automatic checks on
   what it produced, and a failed check stops the update or is reported on the Update Analytics
   page. Every record in the source workbooks resolved to a known item and a valid date: the
   exception log, which holds any record that cannot be transformed, is empty.
7. **Every scored test is on real sales.** Sales before May 2024 survive only as batch totals
   for February–August 2023. Their split across days is modelled, so they are used only as extra
   *training* history, kept apart from the recorded sales. The shipped models look back at most
   a year from each forecast, so this history mainly sets TSB's starting point and Prophet's
   day-to-day pattern. It is never used to score a model: every test window in the accuracy
   figures is real recorded sales.

Two limits of the data remain. First, stock levels are known for only 14.2% of records, so
for most days a zero sale cannot be checked against stock on hand. Second, 17.7% of records are
estimates from price-grouped entries. Both are recorded in the data with a flag, so every result
that depends on them can be traced, and both shrink as staff record sales by item and enter
monthly counts in the system's Tally Interface.

---

## 3. References to add

Check each against the source and format it in the manuscript's style before use.

- Croston, J. D. (1972). Forecasting and stock control for intermittent demands. *Operational
  Research Quarterly, 23*(3), 289–303.
- Hyndman, R. J., & Athanasopoulos, G. (2021). *Forecasting: Principles and practice* (3rd
  ed.). OTexts.
- Hyndman, R. J., & Koehler, A. B. (2006). Another look at measures of forecast accuracy.
  *International Journal of Forecasting, 22*(4), 679–688.
- Makridakis, S., Spiliotis, E., & Assimakopoulos, V. (2018). Statistical and machine learning
  forecasting methods: Concerns and ways forward. *PLoS ONE, 13*(3), e0194889.
- Nikolopoulos, K., Syntetos, A. A., Boylan, J. E., Petropoulos, F., & Assimakopoulos, V.
  (2011). An aggregate–disaggregate intermittent demand approach (ADIDA) to forecasting: An
  empirical proposition and analysis. *Journal of the Operational Research Society, 62*(3),
  544–554.
- Silver, E. A., Pyke, D. F., & Thomas, D. J. (2017). *Inventory and production management in
  supply chains* (4th ed.). CRC Press.
- Taylor, S. J., & Letham, B. (2018). Forecasting at scale. *The American Statistician,
  72*(1), 37–45.
- Teunter, R. H., Syntetos, A. A., & Babai, M. Z. (2011). Intermittent demand: Linking
  forecasting to inventory obsolescence. *European Journal of Operational Research, 214*(3),
  606–615.

---

## 4. For the authors: where the figures come from

| Figure | Source |
|---|---|
| Table X WAPEs | `Result_Forecast_Check` in `ustore.db`: sum of absolute error ÷ sum of actual, per model, over 12 checks (156 category windows, 372 item windows). Re-running the forecast moves them slightly. |
| Methods tried, rounds 1–2 (32 methods) | `data/category_benchmark_summary.csv` (27 methods), `data/fastmoving_benchmark_summary.csv` (29 methods) |
| Round 3 (15 new candidates), "within one point", bootstrap intervals | `docs/PANEL_COMMENTS_SYSTEM_PLAN.md`, section 7 E. Its result files (`data/new_candidates_*.csv`) and script are **not on disk now**; rerun or restore them before the defence if the panel asks for them. |
| "About 20 methods reached the same error" | Same section 7 E |
| Lead times 14 / 18 / 28 days | `scripts/step5a_set_lead_times.py`; 129, 391 and 26 items |
| 82% of item-days with no sale | `Fact_Sales`: 81,747 of 99,458 rows |
| Order = reorder point + 30 days | `backend/app.py`, `REVIEW_PERIOD_DAYS = 30` |
| Table Y | `ustore.db`: `Fact_Sales` (rows, quantities, `imputation_flag`, `is_censored`), `Dim_Product`, `Exception_Log` (0 rows) |
| 681 sheet names | `data/vocab_mapping_FINAL_v5.csv` (682 lines including the header) |
| Zeros only on daily-tally sheets | `scripts/step0_convert_sales_with_zeros.py` (density test per month) |
| Allocation by stock, then nearest month, then equal split | Chapter 4 draft, Table 6; `scripts/proportional_allocation.py` |
| Half weight for allocated records; out-of-stock days left out (classification only) | `scripts/step3_fsn_classification.py` |
| Sales only, walk-in only, in the forecasts | `scripts/step4_forecast_model.py` (`transaction_type = 'sale'`, `walk_in_only`) |
| Synthetic 2023 training history | `forecasting/synthetic_history.py`, `Fact_Sales_Synthetic` (3,763 rows), read by step4 and step4c unless run with `--no-synthetic` |

**To keep straight in the defence:**

- The rounds 1–2 benchmarks were run on an earlier data snapshot (12 categories, 58 Fast
  items); Table X is the current one (13 categories, 31 Fast items). The rankings agree; the
  exact percentages differ.
- Prophet and the Last 30 Days Average are **not** among the most accurate models. The text
  says they are kept as references; do not describe all six as the best performers.
- Reason 1 rests on the manuscript's own description of the store: stock counted at the start
  of each monthly billing cycle (§3.3.2, Chapter 3 data sources). Check that wording still
  matches Chapter 3.
- **The synthetic 2023 history is in the shipped training data.** The pipeline loads it and
  step4 / step4c use it by default. Point 7 of section 2A discloses it; do not describe the
  training data as real sales only. `docs/SYNTHETIC_MISSING_MONTHS.md` says "nothing in the
  production pipeline reads the synthetic file", which the current code contradicts; its
  with/without figures are for a related but different experiment, so measure the shipped
  setting (`scripts/validate_protocols.py`) before quoting an effect.
- **The data contract no longer passes:** `tools/assert_invariants.py` checks the 4 Aug 2026
  rebuild (84,399 rows) and now passes 7 of 21, because the data has grown. Section 2A
  therefore does not claim it passes. It also shows Fast items falling from 58 to 31 and
  high-value-low-volume items from 6 to 0; check that the classification sections of the
  paper use the current figures.
- Table 6's split of the allocated records by weighting basis is from the older snapshot; the
  current split is not stored, so section 2A gives the method without the percentages.
- The horizon section explains the choice; it is not a measured comparison of horizons. If the
  panel wants one, the shipped models can be scored at 7, 14, 30 and 60 days (plan, section 7 D).
