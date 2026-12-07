# Panel comments: system changes plan

**Status:**
- B (FSN) is **done** (2026-12-07).
- C (backup, recovery, automatic update) is covered by **another member's change, already pushed**.
  The version made here was undone so the two do not clash.
- G (EOQ) and J (losses) are **done** (2026-12-07). They had been delegated to another
  member; check with them before their own version is pushed, so the two do not clash.
- D, E and F are left out for now.
**Last updated:** 2026-12-07 (G and J)

---

## 1. The panelist's comments (scribe's notes)

| # | Comment | About |
|---|---|---|
| A | Clarify the specific objectives so that each one is clear and measurable | Paper |
| B | Support the FSN classification with defined thresholds and references | System + paper |
| C | Establish data backup, recovery, and automatic update procedures | System |
| D | Justify the 30-day forecasting horizon per category and fast-moving product | System + paper |
| E | Explore and compare alternative forecasting models and parameters to reduce the high MAPE | System |
| F | Clarify and improve the quality of the training dataset | System |
| G | Integrate the EOQ into purchasing decisions and quantify the cost savings it can achieve | System |
| H | Simplify the conceptual framework | Paper |
| I | Include forecasting accuracy metrics in the related studies | Paper |
| J | Add the potential inventory losses from inaccurate forecasts | System + paper |

Comments A, H and I are about the paper only. They are not covered here.

---

## 2. Scope of this plan

| Comment | Decision |
|---|---|
| B. FSN thresholds and references | **In scope** (section 3) |
| C. Backup, recovery, automatic update | **Done by another member** (already pushed). Section 4 is kept as the original plan only |
| G. EOQ in purchasing, cost savings | **Done** (section 5; results in `docs/EOQ_PURCHASING.md`) |
| J. Losses from inaccurate forecasts | **Done** (section 6; results in `docs/FORECAST_ERROR_COST.md`) |
| D. 30-day horizon | Left out for now |
| E. Alternative models for MAPE | Left out for now. The benchmark has already been run; see section 7 |
| F. Training data quality | Left out for now |

---

## 3. Comment B: FSN thresholds and references

### What the system does now
The rules are in `scripts/step3_fsn_classification.py`:

- **Fast (F):** in the top 20% by average units sold per day the item is on the tally
  sheet (80th percentile). Days when the item was out of stock are not counted, and
  estimated (split batch) rows count half.
- **Slow (S):** sold at least once but is not Fast.
- **Non-moving (N):** no recorded sales.
- **90-day rule:** an item with no sale in the last 90 days cannot be Fast.
- **Limited-history flag:** a Fast item with fewer than 30 days on the sheet is marked
  as such. This is a flag, not a fourth class.
- **Sensitivity check:** the classification is re-run at the 75th and 85th
  percentiles. Items that change class between them are reported as borderline.

The cutoff values and sensitivity counts are only printed to the console during a
pipeline run. They are not saved anywhere. The FSN Classification page removed them
on purpose to stay simple for staff.

### Planned changes
1. **Save the numbers on each pipeline run.** step3 writes them to the existing
   `Dim_Parameters` table:
   - the cutoff values at 75/80/85%;
   - the count of items per class at each cutoff;
   - the number of borderline items;
   - the number of items moved to Slow by the 90-day rule;
   - the date the window ends.

   The classification itself does not change.
2. **Add a "How items are classed" button to the FSN Classification page.** It opens
   a panel with:
   - each rule in plain words with the current number;
   - the 75/80/85 comparison table;
   - the borderline count;
   - a short "Basis" section with references.

   The main page stays as it is.
3. A small backend endpoint feeds the panel. A test checks that it matches what step3
   saved.

### Done (2026-12-07)

**One change from the plan: nothing is saved to `Dim_Parameters`.**
- `step5_prescriptive.py` empties that table on every run.
- `tools/assert_invariants.py` checks its row count.

Instead, the figures are computed when the panel opens, by step3's own
`classify()`. They cannot drift from the classes they explain. The
classification itself is unchanged.

**What was built**
- **Backend:** `GET /api/fsn/basis` (`catalog.fsn_basis`). It returns:
  - the rules and their settings, read from step3, not restated;
  - the cutoff and the F/S/N split at the 75th, 80th and 85th percentiles;
  - how many items keep their class at all three cutoffs;
  - the borderline items;
  - the items moved to Slow by the 90-day rule, the HVL count, and the window end;
  - whether the split matches what the last update wrote to `Dim_Product`;
  - the references.
- **Frontend:** a **How items are classed** button on the FSN Classification item
  list. It opens `FsnBasisModal` with four parts:
  - the rules with their live numbers;
  - "Is the cutoff stable?", with the 75/80/85 table and the manuscript's
    stability test (Sec. 3.3.1: confirmed when most items keep their class);
  - the borderline items, folded.

  A Basis section with the references was removed after review (2026-12-07):
  it took too much space. The API still returns the references.
- **Current figures:**
  - 80th percentile: ADUS ≥ 1.58, giving 34 Fast, 258 Slow and 259 Non-moving.
  - 75th percentile: 44 Fast. 85th percentile: 23 Fast.
  - 271 of 292 selling items (92.8%) keep their class, so the 80th percentile is
    confirmed. 21 are borderline.
  - 30 are moved to Slow by the 90-day rule. There are 0 HVL items.
- **References** (from the manuscript's reference list, with DOIs; returned by the
  API, not shown on the page), each with what it supports:
  - Dunford et al. (2014): the Pareto 80/20 cutoff.
  - Tambunan et al. (2018) and Mohammed et al. (2024): Pareto-based FSN boundaries
    in comparable inventories.
  - Axsäter (2006): classifying by depletion rate.
  - Han et al. (2022): the three classes.
  - Syntetos, Boylan & Croston (2005): judging intermittent demand on selling days.
- **Tests:** `tests/test_fsn_basis.py`, 4 tests.

**For the paper**
- Sec. 2.1.3 cites "Syntetos et al., 2014". The reference list has only the two
  2005 Syntetos papers.
- Jenks (natural breaks) is not cited in this manuscript, so the panel does not
  cite it either.

---

## 4. Comment C: backup, recovery, automatic update

### What the system does now
- **Backup is done.**
  - A daily automatic backup runs while the server is on (`backend/backup.py`,
    started by `backend/serve.py`).
  - Each copy is checked for damage before it is kept. The last 14 copies are kept
    in `backups/`.
  - Each copy also goes into Google Drive (My Drive › USTore Backups › date). Copies
    there are kept 30 days.
  - The Tally Interface has a "Back up now" button.
  - Every backup is listed on the Logs page.
- **Restore works and is tested**, but only from the command line
  (`python backend/backup.py --restore <file>`). A restore saves the current database
  first, so it can be undone. No written procedure explains it for staff.
- **Analytics only update** when someone clicks Run Full Pipeline. A banner warns when
  the figures shown are older than the latest entries.

### Planned changes
1. **Recovery procedure**, in `docs/BACKUP_AND_RECOVERY.md`, with step-by-step
   instructions for each case:
   - database deleted or damaged → restore the latest local copy;
   - computer lost or broken → take the copy from Google Drive › USTore Backups;
   - a bad edit → restore an earlier day's copy;
   - a restore done by mistake → undo it with the automatic "before-restore" copy.
2. **Restore button on the Logs page** (optional, see decisions):
   - admin only, next to each listed backup, with a confirmation that names the date;
   - refused while an update is running;
   - always saves the current database first;
   - recorded on the Logs page, after which the banner asks for an update.
3. **Automatic nightly update:**
   - runs once a day after a set time, only if new data has come in and no update
     is already running;
   - takes a backup first;
   - recorded on the Logs page like the daily backup; a failure stays visible in
     the banner;
   - if the computer was off at that time, it runs at the next start;
   - can be switched off.

   Recent manual runs took about 2–6 minutes.
4. **Tests:**
   - restore through the button;
   - restore from a Google Drive copy;
   - the update schedule runs when due and data is new, and skips when nothing is
     new or a run is in progress.

---

## 5. Comment G: EOQ in purchasing decisions and cost savings

### What the system does now
- EOQ, reorder point and safety stock are calculated in `scripts/step5_prescriptive.py`.
- The What to Order page shows EOQ beside the Order box, with "Saves about ₱X a year".
  That figure compares EOQ with the system's own suggested quantity, and only for
  items due now.
- The page tells staff **"EOQ is for reference only. Buy the Order Quantity."** EOQ
  is therefore not used in purchasing.

### Problem found
EOQ is larger than a whole year of demand for **218 of 223 priced items**, so it
cannot be used as it stands.

- **Cause:** holding cost is one store-wide figure of **₱1.46 per unit per year**:
  25% of ₱210,000 inventory value ÷ 36,051 units on hand, about ₱5.83 per unit.
- **Comparison:** the median item price is **₱377**, so the holding cost per unit is
  far too low and EOQ comes out far too large.
- **With holding cost at 25% of each item's own price:**
  - EOQ drops below a year's demand for most items;
  - median EOQ for a Fast item is **194 units against 708 sold a year**, about 3–4
    orders a year;
  - **64 items**, mostly Slow, would still get an EOQ above a year's demand.

### Planned changes
1. **Per-item holding cost.** Each item's holding cost becomes 25% of its own price a
   year, in step5. This is a provisional assumption, not something protected by
   `CLAUDE.md`. Tests that pin the old ₱1.46 figure would be updated to the new
   method, and every changed test will be reported.
2. **EOQ drives the order.** When an item reaches its reorder point, the Order
   quantity becomes the larger of:
   - EOQ;
   - the quantity needed to cover the shortfall.

   It is capped at a set number of months of demand so Slow items are not
   overbought. The "reference only" note is removed.
3. **Savings in pesos.**
   - Formula: yearly ordering + holding cost under the store's current ordering habit
     minus the yearly cost at EOQ, where TC(Q) = (D/Q)·S + (Q/2)·H.
   - Given per item and store-wide, for both ordering-cost scenarios (₱1,250 and
     ₱200,000 per order), because the ordering cost is still an estimate.
   - Shown on What to Order as one total, with a CSV table for the paper.
4. **Check that it works in practice.** Rerun `tools/inventory_simulation.py` with EOQ
   ordering. It measures lost sales and stock levels on the items with real stock
   counts, so the savings are not bought by running out more often.

### Data limits
- `Restock_Log` and `Upcoming_Order` are empty, so the system has no record of
  actual orders.
- USTore's purchase cost per item is not in the data; only the selling price is.

### Done (2026-12-07)

Full results: `docs/EOQ_PURCHASING.md`.

**Decisions taken**
- **Ordering habit (the savings baseline):** estimated from the monthly stock counts, as
  recommended. 31 items have enough counts; the rest take their median, 3 orders a year.
  "One order a month" is also reported, as the alternative baseline.
- **Cap:** 6 months of demand.
- **Price:** the selling price. The purchase cost is not in the data.

**What was built**
- **Shared rule:** `forecasting/ordering.py`, used by step5, the What to Order page, the
  settings preview, the What if, the savings report and the simulation.
- **step5:** H is now 25% of each item's price. It was ₱1.46 store-wide. An item with no price
  keeps ₱1.46.
  - `holding_cost_basis` is added to `Result_Prescriptive`.
  - Two `Dim_Parameters` rows are added.
  - A new gate checks H.
  - EOQ is above a year of demand for 68 of 217 items. It was 218 of 223.
- **Order quantity:** the larger of the EOQ (capped at 6 months) and the shortfall. Today 22
  of the 23 items due are ordered at EOQ. The "reference only" note is gone.
- **Savings:**
  - Shown per item and as one total under the list: ₱333,843 a year at ₱1,250 per order.
    That is 21% of ordering and holding cost against the counted habit.
  - Per item and store-wide for both ordering-cost scenarios in
    `data/eoq_savings_items.csv` and `data/eoq_savings_summary.csv`
    (`scripts/eoq_savings_report.py`).
- **Practice check:** `tools/eoq_policy_simulation.py`, on 56 items with real counts and 3
  origins.
  - EOQ ordering: fill 0.8494 → 0.8762 (+2.7 points, 95% CI +0.5 to +4.9).
  - Lost sales ₱225,815 → ₱176,115.
  - Orders 81 → 44; stock held +5%.
- **Tests:** `tests/test_eoq_ordering.py`, 13 tests.

**Not yet updated (needs approval):** these 5 existing tests pin the old order rule (the
shortfall alone, or the old EOQ saving), so they fail now:
- `test_whatif.py::test_nothing_changed_shows_the_current_figures`
- `test_whatif.py::test_a_part_unit_short_is_ordered_as_a_whole_unit`
- `test_whatif.py::test_the_eoq_saving_is_the_yearly_cost_gap`
- `test_reorder_settings.py::test_the_preview_orders_up_to_one_review_period_past_the_reorder_point`
- `test_reorder_settings.py::test_a_part_unit_short_is_ordered_as_a_whole_unit`

---

## 6. Comment J: potential losses from inaccurate forecasts

### What the system does now
- `tools/inventory_simulation.py` measures actual lost sales against real opening
  stock, but only for the 27% of items that have stock counts.
- Forecast error has never been expressed in pesos.

### Planned changes
1. **A new script, `scripts/forecast_error_cost.py`.** It uses the same 12 test months
   as the model benchmark (Oct 2025 – Oct 2026). For every month, Fast item and
   category it computes:
   - **under-forecast:** units short × price = **sales at risk**;
   - **over-forecast:** extra units × price = **money tied up in extra stock**, plus
     its holding cost for the month.

   A category's price is the unit-weighted average price of its items. All 34 Fast
   items have a price.
2. **Comparison with simpler methods.** The shipped model is compared against Naive,
   the Last 30 Days Average and the 6-Month Average. The paper can then state how
   much the model reduces potential losses compared with ordering on last month's
   sales.
3. **Outputs:**
   - a CSV and a short results document for the paper;
   - one small card on the Demand Forecast page: "Forecast misses, last 12 months:
     ₱X sales at risk, ₱Y extra stock".
4. **Labelled as potential.** A shortfall in the forecast is not automatically a lost
   sale, because safety stock covers part of it. The inventory simulation gives the
   measured lost sales for the items it covers.

### Done (2026-12-07)

Full results: `docs/FORECAST_ERROR_COST.md`.

**Changes from the plan**
- **Scope:** the script costs the stored checks from the last Run Forecast:
  `Result_Forecast_Check`, the same 12 windows from 2025-10-24 to 2026-10-18. That run has
  **31** Fast items, not 34, and 13 categories.
- **Card:** the Demand Forecast card looks ahead instead of back (changed after review,
  2026-12-07). For the category or item on screen, it applies that forecast's typical miss
  over its last 12 checks to the next 30 days' forecast. The 12-month totals are kept for the
  paper.

**What was built**
- **Shared costing:** `forecasting/error_cost.py`.
- **Script:** `scripts/forecast_error_cost.py` adds Naive, Last 30 Days Average and 6-Month
  Average, recomputed from the scored series. These match exactly: all 528 stored actuals and
  the stored Last 30 Days and 6-Month figures.
- **Results, Fast items:**
  - ₱2.54M sales at risk;
  - ₱2.07M extra stock;
  - 20% fewer pesos missed than the Last 30 Days Average.
- **Results, categories:**
  - ₱3.82M sales at risk;
  - ₱4.21M extra stock;
  - 35% fewer pesos missed than the Last 30 Days Average.
- **Shipped vs simpler methods:** 9–35% fewer pesos missed.
- **Page:** an **If the Next 30 Days Is Missed** card on Demand Forecast
  (`GET /api/forecast/error-cost`), labelled as potential.
- **Tests:** `tests/test_forecast_error_cost.py`, 6 tests.

---

## 7. Context for the items left out

### E. Alternative models (benchmark already run)
`scripts/benchmark_new_candidates.py` tested 15 new candidates against the existing and
shipped models. All were scored on the same 12 monthly windows (Oct 2025 – Oct 2026),
13 categories and 34 Fast items. Settings were chosen on training data only.

**Candidates tested:**
- automatic ARIMA order selection by AIC;
- automatic weekly seasonal ARIMA;
- ARIMA and seasonal ARIMA with school-calendar inputs;
- ARIMA on weekly totals and on log sales;
- ADIDA, IMAPA;
- negative binomial and zero-inflated negative binomial with calendar inputs;
- Poisson gradient boosting across all series;
- spike-capped averages.

**Results:**

| Level | Best overall | WAPE | Closest new candidate | WAPE |
|---|---|---|---|---|
| Category | Shipped: 6-Month Average + calendar | 45.78% | Negative binomial (calendar) | 46.51% |
| Fast item | Shipped: top-down + TSB + calendar | 64.52% | Poisson boosting | 65.35% |

- No new candidate beat the shipped models by more than noise. Paired bootstrap 95%
  ranges of the MASE difference:
  - category: −0.081 to +0.029;
  - item: −0.111 to +0.477.
- More ARIMA tuning moved category WAPE by only about 1–4 points against
  ARIMA (1,1,1), and it stayed below the shipped model.
- No method reached MAPE ≤ 20% on any series. About 20% of category months and 15–19%
  of item months fell within 20%. Since about 20 quite different models all hit
  roughly the same error, the limit is the volatility of the sales data, not the
  choice of model.

Results are in `data/new_candidates_summary.csv` and `data/new_candidates_folds.csv`.
The `data/` folder is gitignored, and the script is not yet committed.

**Paper text (2026-12-07):** `docs/PAPER_MODEL_SELECTION_AND_HORIZON.md`, section 1: the
methods tried, and the six models kept at each level (four most accurate, plus Prophet and
the Last 30 Days Average as references), with references. Note: on 2026-12-07 the two
`new_candidates_*.csv` files and the script were not found on disk.

### D. 30-day horizon (not started)
Current evidence:
- supplier lead times are 14–28 days (`scripts/step5a_set_lead_times.py`), so 30 days
  covers the longest wait for a delivery;
- stock counts are monthly;
- the reorder calculation uses the 30-day total.

A possible later test would score the shipped models at 7, 14, 30 and 60 days.

**Paper text (2026-12-07):** `docs/PAPER_MODEL_SELECTION_AND_HORIZON.md`, section 2: four
reasons for 30 days (monthly review, lead times, the reorder calculation, 82% of item-days
with no sale), for categories and Fast items alike. An explanation, not a measured test.

### F. Training data quality (not started)
The cleaning steps exist but are spread across scripts and docs:
- vocabulary mapping;
- proportional allocation of batch sales, with those rows flagged as estimated;
- leaving out days when the item was out of stock;
- 21 checks in `tools/assert_invariants.py`;
- `docs/DATA_PROVENANCE.md`.

A possible later step is one data-quality report per month.

**Paper text (2026-12-07):** `docs/PAPER_MODEL_SELECTION_AND_HORIZON.md`, section 2A: the
dataset in figures (Table Y) and the seven cleaning steps, with the two remaining limits
(stock known for 14.2% of records; 17.7% allocated). It discloses the synthetic 2023
training history that step4 / step4c use by default.

---

## 8. Decisions

| Comment | Decision | Answer |
|---|---|---|
| B | References for FSN and the 80th-percentile (Pareto) cutoff | **Decided:** the manuscript's own references (Dunford 2014; Tambunan 2018; Mohammed 2024; Axsäter 2006; Han 2022; Syntetos, Boylan & Croston 2005). |
| C | Time of day for the automatic update | 4 PM, when the store closes (passed on; the pushed change is another member's) |
| C | Restore button on the Logs page | Yes (passed on; the pushed change is another member's) |
| G | The store's current ordering habit, as the savings baseline | **Decided:** estimated from the monthly stock counts (a rise between counts = a delivery); items without enough counts take the median. One order a month is reported too. |
| G | Maximum months of demand one order may cover | **Decided:** 6 months |
| G, J | Price used for holding cost and losses | **Decided:** selling price (the purchase cost is not in the data) |

---

## 9. Change log (filled in as changes are made)

| Given Comment | Output |
|---|---|
| Support the FSN classification with defined thresholds and references | **How items are classed** on the FSN Classification page. It shows each rule with its live number: Fast at ADUS ≥ 1.58 (80th percentile), no Fast item without a sale in 90 days, and "thin history" under 30 selling days. It re-runs the classes at the 75th, 80th and 85th percentiles (44 / 34 / 23 Fast). 271 of 292 items (92.8%) keep their class, which confirms the 80th percentile; the 21 borderline items are listed. The cutoff's references (Dunford 2014 for Pareto; Tambunan 2018 and Mohammed 2024 for Pareto-based FSN) stay in the paper, not on the page. The figures come from the pipeline's own classifier through `/api/fsn/basis`. |
| Establish data backup, recovery, and automatic update procedures | *Done by another member (already pushed)* |
| Integrate the EOQ into purchasing decisions and quantify the cost savings it can achieve | **EOQ now sets the order on What to Order.** The holding cost is 25% of each item's own price (it was one store-wide ₱1.46), so EOQ is above a year of demand for 68 of 217 items instead of 218 of 223. When stock reaches the reorder point, the order is the larger of the EOQ (at most 6 months of sales) and what the shelf needs. Against the store's current ordering, read from its monthly stock counts, EOQ ordering saves about **₱334,000 a year (21%)** at ₱1,250 per order; one order a month as the baseline gives ₱2.2M. In an inventory simulation on real opening stock, EOQ ordering served more demand (fill +2.7 points) and lost ₱49,700 less in sales, with half the orders. Per-item and store-wide tables are in `data/eoq_savings_*.csv`. |
| Add the potential inventory losses from inaccurate forecasts | **If the Next 30 Days Is Missed** on Demand Forecast: for the category or item on screen, what the next 30 days' forecast could cost if it misses the way it has over its last 12 checks (sales at risk if too low, extra stock if too high). For the paper, over the 12 monthly checks, the Fast-item forecasts would have put ₱2.54M of sales at risk and ₱2.07M in extra stock (categories: ₱3.82M and ₱4.21M). That is 9–35% less than simpler methods (Naive, Last 30 Days Average, 6-Month Average); against ordering on last month's sales it is 20% less for items and 35% less for categories. Labelled as potential: safety stock covers part of a shortfall. Tables are in `data/forecast_error_cost_*.csv`. |
