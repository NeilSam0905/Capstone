import { localIsoDate } from '../lib/format';
/**
 * dataService — the ONLY module in this app that touches data.
 *
 * Every screen calls these functions; no screen imports a fixture, a JSON
 * file or the tally store directly. Phase 3: this file now calls the real
 * Flask + SQLite API (see ../../../backend) instead of resolving from the
 * in-memory fixtures - every function keeps the exact signature and return
 * shape it had in Phase 1/2, so no screen changes for this swap.
 *
 * Field names mirror the star schema in create_schema.py (product_id,
 * item_name, unit_price_php, calendar_date, quantity_sold), so the API
 * responses have the same shape the fixtures used to.
 *
 * BIR compliance (see docs/PROMPT_1_FRONTEND.md §1): this is an internal
 * inventory counting service. It exposes unit counts, and unit prices as
 * reference data for supplier-remittance reporting. It must never gain a
 * cart, a checkout, a customer total, change due, or a receipt.
 */

const API_BASE = '/api';

/* ------------------------------------------------------------- GET cache

   Every screen refetches on mount, so moving Overview -> Reorder -> Overview
   used to re-run the same queries three times. Two things fix that here:

   - **Cache**, keyed on the full path (so `?supplier=X` is a different entry
     from `?supplier=Y`). A repeat GET inside the TTL resolves from memory and
     never touches the network.
   - **In-flight de-duplication**, keyed the same way. Two components mounting
     together and asking for the same path share ONE request rather than
     racing. Overview alone used to fire six.

   Correctness rule: any mutation clears everything. A single tally entry
   changes products, monthly units, stock, reorder and advisories at once, so
   per-endpoint invalidation would be a list to keep in sync and get wrong.
   Clearing is cheap - the next read just refetches.

   `cacheVersion` lets useData tell whether a snapshot it kept is still from
   the current generation, without importing anything back from the hook. */
const CACHE_TTL_MS = 60_000;
const cache = new Map();      // path -> { at, data }
const inflight = new Map();   // path -> Promise

let cacheVersion = 0;
export const getCacheVersion = () => cacheVersion;

const clearListeners = new Set();

/** Drop everything. Called after every write, and available to callers that
 *  know they have invalidated server state some other way. */
export function clearApiCache() {
  cache.clear();
  inflight.clear();
  cacheVersion += 1;
  clearListeners.forEach(fn => fn());
}

/** Run `fn` after every cache clear (i.e. after every write). The prefetcher
 *  uses it to re-warm the pages the write just made stale. Returns an
 *  unsubscribe function. */
export function onCacheCleared(fn) {
  clearListeners.add(fn);
  return () => clearListeners.delete(fn);
}

/* ---------------------------------------------------------------- peek

   What a loader WOULD resolve to, read synchronously from the cache - so a
   page can paint its data on the first frame instead of flashing a spinner
   while an already-cached promise resolves.

   `peekCached(() => getProducts(filters))` runs the loader with `get`
   switched to a cache lookup: it sends no request and returns the cached
   value, or undefined when there is none. Anything the loader returns other
   than a plain get() (a Promise.resolve(null) guard, say) is a miss.

   Age is ignored on purpose: a peek only picks what to show first, and the
   caller still runs the real loader, which refetches anything past the TTL.
   Entries never outlive a write - clearApiCache empties the map. */
const PEEK = Symbol('peek');
let peeking = false;

export function peekCached(loader) {
  peeking = true;
  try {
    const out = loader();
    return out && out[PEEK] ? out.data : undefined;
  } catch {
    return undefined;
  } finally {
    peeking = false;
  }
}

/* ---------------------------------------------------------------- auth

   Every route but /auth/* answers 401 { auth_required: true } without a
   signed-in session (backend/auth.py). That is not an error a screen can do
   anything about, so it is turned into one event here: App.jsx listens and
   puts the login page back. It also throws, so a 401 body is never cached
   as if it were the data a screen asked for. */
const authListeners = new Set();

/** Run `fn` when the server says the session has ended. Returns an
 *  unsubscribe function. */
export function onAuthExpired(fn) {
  authListeners.add(fn);
  return () => authListeners.delete(fn);
}

function sessionEnded(status, body) {
  if (status !== 401 || !body?.auth_required) return false;
  clearApiCache();
  authListeners.forEach(fn => fn());
  return true;
}

async function doFetch(method, path, body, extraHeaders) {
  let res;
  const headers = {
    ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}),
    ...extraHeaders,
  };
  try {
    res = await fetch(`${API_BASE}${path}`, {
      method,
      credentials: 'same-origin',
      headers: Object.keys(headers).length ? headers : undefined,
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
  } catch (err) {
    // Plain language on screen. The fetch failure rides along as `cause`, so a
    // developer is still one console expand away from the real reason.
    throw new Error('Cannot reach the server. Make sure it is running, then refresh this page.', { cause: err });
  }
  // Validation failures come back as 400 with a { ok:false, errors } body,
  // which callers already handle - only a response with no JSON body at
  // all (network error, backend down) or an ended session should throw.
  let out;
  try {
    out = await res.json();
  } catch (err) {
    // This used to surface as "GET /meta returned no JSON (status 502)". A
    // method, a path and a status code mean nothing to whoever is running the
    // tally, so they move off the message and onto the error itself - still the
    // first thing a developer sees when they expand it in the console.
    const failed = new Error('The server did not respond properly. Wait a moment, then refresh this page.', { cause: err });
    failed.request = `${method} ${path}`;
    failed.status = res.status;
    throw failed;
  }
  if (sessionEnded(res.status, out)) throw new Error(out.error);
  return out;
}

/* ----------------------------------------------------- admin confirmation
 *
 * Changing or removing an existing record needs the admin (backend app.py
 * _needs_admin). For anyone else the server answers 403 with
 * `admin_required`; the write is then held while the admin's password is
 * asked for (components/AdminConfirm.jsx registers the dialog here) and sent
 * again with it. A wrong password comes back the same way and the dialog
 * asks again, showing why; cancelling resolves the write as not saved. */
const ADMIN_HEADER = 'X-Admin-Password';
let adminPrompt = null;

/** Register the dialog that asks for the admin password: a function
 *  ({ action, error }) => Promise<password | null>. Returns an unregister. */
export function setAdminPrompt(fn) {
  adminPrompt = fn;
  return () => { if (adminPrompt === fn) adminPrompt = null; };
}

async function writeWithAdmin(method, path, body) {
  let out = await doFetch(method, path, body);
  let wrong = null;
  while (out?.admin_required && adminPrompt) {
    const password = await adminPrompt({ action: out.action, error: wrong });
    if (!password) {
      return { ok: false, cancelled: true, error: 'Not saved - the admin did not confirm this change.' };
    }
    out = await doFetch(method, path, body, { [ADMIN_HEADER]: password });
    wrong = out?.admin_required ? out.error : null;
  }
  return out;
}

async function request(method, path, body) {
  if (method !== 'GET') {
    const out = await writeWithAdmin(method, path, body);
    clearApiCache();
    return out;
  }

  const hit = cache.get(path);
  if (hit && Date.now() - hit.at < CACHE_TTL_MS) return hit.data;

  const pending = inflight.get(path);
  if (pending) return pending;

  const p = doFetch('GET', path)
    .then(data => {
      cache.set(path, { at: Date.now(), data });
      inflight.delete(path);
      return data;
    })
    .catch(err => {
      inflight.delete(path);
      throw err;
    });
  inflight.set(path, p);
  return p;
}

const get = path => {
  if (peeking) {
    const hit = cache.get(path);
    return hit ? { [PEEK]: true, data: hit.data } : undefined;
  }
  return request('GET', path);
};
const post = (path, body) => request('POST', path, body);
const put = (path, body) => request('PUT', path, body);
const del = path => request('DELETE', path);

function qs(params) {
  const usp = new URLSearchParams();
  for (const [k, v] of Object.entries(params || {})) {
    if (v !== undefined && v !== null && v !== '') usp.set(k, v);
  }
  const s = usp.toString();
  return s ? `?${s}` : '';
}

export const ALL_SUPPLIERS = 'All Suppliers';
export const ALL_CATEGORIES = 'All Categories';
/** The date filter's "pick your own months" option (backend catalog.CUSTOM_RANGE). */
export const CUSTOM_RANGE = 'Custom Range';
export const UNATTRIBUTED = 'Unattributed';

/** TRANSACTION_TYPE values. SALE is a sale; the rest are non-sale removals.
 *  Stored on Fact_Sales.transaction_type. */
export const TRANSACTION_TYPES = ['SALE', 'DAMAGED', 'PROMO', 'TRANSFER'];

// -------------------------------------------------------------------- auth

/** Who is signed in -> { authenticated, user }. Never cached: it is the one
 *  question whose answer changes without a write going through here. */
export const getSession = () => doFetch('GET', '/auth/session');

/** -> { ok:true, user } or { ok:false, error } (wrong password, locked out). */
export const login = (username, password) => post('/auth/login', { username, password });

export const logout = () => post('/auth/logout');

// ---------------------------------------------------------------- metadata

export const getMeta = () => get('/meta');

/** `forecastable: true` narrows the list to suppliers that own at least one
 *  SKU the model actually forecast — the Demand Forecast screen's dropdown.
 *  It falls back to the full list when the pipeline has produced no forecasts
 *  at all, matching that screen's own fallback. */
/** `period` (lib/reportPeriod.js periodParams: { month } or { start, end })
 *  narrows the list to suppliers with a sale in that period — the batch
 *  report's filter, whose report is a single day, week or month. */
export const getSuppliers = ({ forecastable = false, period } = {}) =>
  get(`/suppliers${qs({ forecastable: forecastable ? 1 : '', ...period })}`);

export const getCategories = () => get('/categories');

export const getMonths = () => get('/months');

// ---------------------------------------------------------------- catalog

/** The catalogue, cut by the topbar's three filters.
 *
 *  `dateRange` windows the *sales* figures each row carries (total_units,
 *  adus, avg_monthly, cv, revenue) — it does not window current_stock,
 *  days_of_supply or fsn_class, which describe the present rather than a
 *  slice of history. Passing it matters: every product-derived panel reads
 *  this endpoint, so while it was omitted the date filter moved the trend
 *  chart alone and left every other figure at its all-time value. */
export const getProducts = (filters = {}) =>
  get(`/products${qs({
    supplier: filters.supplier,
    category: filters.category,
    ...rangeParams(filters),
  })}`);

/** The date filter as query params: the preset label, plus the From/To months
 *  when it is "Custom Range" (whole months, inclusive). */
function rangeParams(filters) {
  const custom = filters.dateRange === CUSTOM_RANGE;
  return {
    dateRange: filters.dateRange,
    start: custom ? filters.rangeFrom : undefined,
    end: custom ? filters.rangeTo : undefined,
  };
}

/** Products that have at least one Fact_Sales row — the tally screen's
 *  item picker, so a user cannot tally against a name with no history. */
export const getSellableProducts = () => get('/products?has_history=1');

// ---------------------------------------------------------------- sales

export const getMonthlyUnits = (filters = {}) =>
  get(`/sales/monthly${qs({ supplier: filters.supplier, category: filters.category, ...rangeParams(filters) })}`);

/** The Overview's story in pesos: the latest tallied month against the one
 *  before and the same month last year, the last 90 days of daily sales, and
 *  the items that make 80% of sales. Supplier and category narrow the sums. */
/** `topRange` is the Top Sellers card's own period (backend
 *  TOP_EARNER_RANGES); left out, its ranking covers the last 12 months. */
/** `top` is Top Sellers' window: a preset name (top_range), or
 *  { from, to } as 'YYYY-MM' for whole months, inclusive (one month: from = to).
 *  `compare` and `month` are the two months the Sale Overview compares (the
 *  topbar's month comparator): left out, the month before and the latest
 *  tallied month. */
export const getOverviewPerformance = (filters = {}, top, compare, month) =>
  get(`/overview/performance${qs({
    supplier: filters.supplier, category: filters.category,
    ...(typeof top === 'object' && top ? { top_from: top.from, top_to: top.to } : { top_range: top }),
    compare, month,
  })}`);

/** One product's observed monthly units — measured history, no fit. */
export const getProductHistory = productId => get(`/products/${productId}/history`);

/** Whether one item moves: units sold in every month with tallied sales (0
 *  where it sold none) and every inventory count of it.
 *  -> { item_name, fsn_class, supplier_name, category, months:[{month, units}],
 *  total_units, months_sold, last_sale, stock:[{month, qty, source}] }. */
export const getProductMovement = productId => get(`/products/${productId}/movement`);

/** Per-supplier unit counts and remittance line totals for one period —
 *  `period` is { month: 'YYYY-MM' } or { start, end } ('YYYY-MM-DD'; one day
 *  or one week), as lib/reportPeriod.js periodParams builds it.
 *  §3.2's batch sales report: internal reporting, not a customer document. */
export const getBatchReport = (period, supplier) =>
  get(`/reports/batch${qs({ ...period, supplier })}`);

/** URL of the server-rendered PDF for one period.
 *
 *  Returns a URL rather than fetching, because the browser has to do the
 *  navigating: `inline` opens it in the PDF viewer (Print Preview), the
 *  default sends Content-Disposition: attachment (Export as PDF). Building it
 *  here keeps API_BASE in this module, per the rule that no screen constructs
 *  an API path of its own. */
export const batchReportPdfUrl = (period, { inline = false, supplier } = {}) =>
  `${API_BASE}/reports/batch.pdf${qs({ ...period, supplier, inline: inline ? 1 : '' })}`;

/** Same report, as a raw-data-shaped .csv/.xlsx download - same shared body
 *  as the PDF (backend/batch_export.py), so the numbers can never diverge. */
export const batchReportCsvUrl = (period, supplier) =>
  `${API_BASE}/reports/batch.csv${qs({ ...period, supplier })}`;
export const batchReportXlsxUrl = (period, supplier) =>
  `${API_BASE}/reports/batch.xlsx${qs({ ...period, supplier })}`;

/** The Summary Report (backend/summary_report.py): an academic year, a term
 *  or a quarter for the people the store reports to. Periods come as
 *  { kind: 'year' | 'term' | 'quarter', key, label, start, end, span }, and
 *  a report is asked for by its kind and key. */
export const getSummaryPeriods = () => get('/reports/summary/periods');
export const getSummaryReport = (kind, key) => get(`/reports/summary${qs({ kind, key })}`);
export const summaryReportPdfUrl = (kind, key, { inline = false } = {}) =>
  `${API_BASE}/reports/summary.pdf${qs({ kind, key, inline: inline ? 1 : '' })}`;
/** A period's sales goal in pesos; null removes it. Changing or removing a
 *  goal already set needs the admin. */
export const setSummaryGoal = (kind, key, goalPhp) =>
  put('/reports/summary/goal', { kind, key, goal_php: goalPhp });

// ---------------------------------------------------------------- FSN

export const getFsnSensitivity = () => get('/fsn/sensitivity');
/** How items are classed: rules, cutoffs at 75/80/85, borderline items, sources. */
export const getFsnBasis = () => get('/fsn/basis');

// ---------------------------- analytics the pipeline has produced (or not) --
// Do not "fill these in" client-side: forecasts come from
// step4_forecast_model.py and ROP/EOQ from Dim_Parameters +
// step5_prescriptive.py. The backend returns an explicit pending shape
// ({ available: false, reason, data: null }) rather than a number when the
// pipeline hasn't produced one.

export const getForecast = () => get('/forecast');
export const getForecastMetrics = () => get('/forecast');
/** `model` (optional) is another model's forecast, for the Demand Forecast
 *  page's comparison; without it, the recommended model's, which every other
 *  page uses. */
export const getProductForecast = (productId, model) =>
  get(`/forecast/${productId}${qs({ model })}`);

/** The models the Demand Forecast page compares (scripts/forecast_options.py).
 *  -> { item: { default, options:[{ id, label, desc, recommended, made }] },
 *  category: { ...same } }. `made` is when Run Forecast last made that
 *  model's forecast, or null if it never has. */
export const getForecastModels = () => get('/forecast/models');
/** What the next 30 days' forecast for one category or Fast item could miss,
 *  in pesos, if it misses the way it has over its last 12 checks (panel
 *  comment J; backend forecasting/error_cost.py). `scope` 'category' or
 *  'item', `key` the category name or product id. Potential, not measured. */
export const getForecastErrorCost = (scope, key) => get(`/forecast/error-cost${qs({ scope, key })}`);

// Category-level forecast, from step4c_category_forecast.py: the category's
// sales are added up first and THAT total is forecast, so it covers every item
// in the category. The items listed under it (`contributors`) are a breakdown
// from the per-item forecasts and do not add up to it. When step4c has not run
// the backend falls back to summing the item forecasts and says so in
// `data.source` ('category_model' | 'sum_of_items').
// encodeURIComponent because the names carry spaces and '&'
// ("Shirts & Tops", "Umbrellas & Gear").
export const getCategoryForecast = (category, model) =>
  get(`/forecast/category/${encodeURIComponent(category)}${qs({ model })}`);
// Which categories have a category-level forecast, biggest first. Includes
// categories with no Fast item, which the per-item forecasts cannot reach.
export const getCategoryForecasts = () => get('/forecast/categories');
export const getReorderAlerts = () => get('/reorder');
/** One item's reorder figures with an assumption changed (backend whatif.py):
 *  lead_time_days, stock_on_hand, scenario ('none' | 'enrollment' |
 *  'term_start' | 'bulk') with scenario_days or bulk_units, ordering_cost_php,
 *  holding_cost_php. A field left blank keeps the current figure. Read-only;
 *  a 400 comes back as { ok: false, errors }. */
export const getReorderWhatIf = (productId, params) =>
  get(`/reorder/${productId}/whatif${qs(params)}`);
/** An item's saved reorder settings (backend reorder_settings.py): what is
 *  saved, the calculated figures, and a preview with `params` (lead_time_days,
 *  safety_stock, ordering_cost_php, holding_cost_php; blank = calculated). */
export const getReorderSettings = (productId, params) =>
  get(`/reorder/${productId}/settings${qs(params)}`);
/** Save them (the admin's: anyone else is asked for the password). The
 *  Reorder table, suggested orders and forecast guidance use them from then
 *  on, through every Run Analytics, until reset. */
export const saveReorderSettings = (productId, body) => put(`/reorder/${productId}/settings`, body);
/** How the Reorder figures are worked out: the pipeline's recorded
 *  assumptions, lead-time groups and safety-stock kinds, read live. */
export const getReorderMethod = () => get('/reorder/method');
/** What to order ahead of each upcoming busy period (enrollment, the start
 *  of the first term): each item's stock projected through it, the day it
 *  reaches its reorder point, and any extra for the rush (season_ahead.py). */
export const getReorderSeason = () => get('/reorder/season');
/** Back to calculated: remove an item's saved settings. */
export const resetReorderSettings = productId => del(`/reorder/${productId}/settings`);
export const getAdvisories = () => get('/advisories');
/** The FSN decision rules (manuscript Sec. 3.3.1): each SKU's action, and the
 *  per-semester velocity "Review for Discontinuation" was judged on.
 *  `threshold` (units per selling day) is omitted for the backend's default,
 *  so the default request is the one prefetch warms. */
export const getDecisionRules = threshold =>
  get(`/fsn/decision-rules${qs({ threshold })}`);

/** Stock position IS available for the items inventory covers — real
 *  counts and days_of_supply (on hand / the reorder demand rate, the same as
 *  the Reorder list's days of cover). It carries no ROP, so it cannot say
 *  "reorder now"; it reports what is on hand and how long it lasts. */
export const getStockPosition = (filters = {}) =>
  get(`/stock${qs({ supplier: filters.supplier, category: filters.category })}`);

// ---------------------------------------------------------------- calendar

export const getCalendar = () => get('/calendar');

export const getDateFlags = isoDate => get(`/calendar/${isoDate}`);

// --------------------------------------------------------------------tally

/** The newest `limit` entries; with `q`, the newest whose item or supplier
 *  name contains it, searched over every entry (backend get_recent_entries). */
export const getRecentEntries = (limit = 50, q = '') => get(`/tally/recent${qs({ limit, q })}`);

export const getEntriesByDate = isoDate => get(`/tally${qs({ date: isoDate })}`);

/** Client-side pre-check so obviously-bad input never leaves the browser.
 *  This is a convenience, not the guarantee - the server re-validates
 *  every one of these rules, plus rules the client can't check on its own
 *  (product/date existence). See backend/validation.py. Returns a
 *  field->message map; an empty object means valid. */
/** Most units one entry may hold - the same cap as backend/validation.py
 *  MAX_ENTRY_UNITS (QA-019). */
const MAX_ENTRY_UNITS = 10000;

export function validateEntry({ product_id, quantity_sold, calendar_date, transaction_type, entry_price_php }) {
  const errors = {};
  if (entry_price_php != null && entry_price_php !== '') {
    const price = Number(entry_price_php);
    if (!Number.isFinite(price)) errors.entry_price_php = 'Price must be a number.';
    else if (price < 0) errors.entry_price_php = 'Price cannot be negative.';
  }
  if (!product_id) errors.product_id = 'Select an item.';
  if (quantity_sold === '' || quantity_sold == null) {
    errors.quantity_sold = 'Enter a quantity.';
  } else {
    const n = Number(quantity_sold);
    if (!Number.isFinite(n)) errors.quantity_sold = 'Quantity must be a number.';
    else if (!Number.isInteger(n)) errors.quantity_sold = 'Quantity must be a whole number.';
    else if (n <= 0) errors.quantity_sold = 'Quantity must be greater than zero.';
    else if (n > MAX_ENTRY_UNITS) errors.quantity_sold = `Quantity cannot be more than ${MAX_ENTRY_UNITS.toLocaleString()} - check for an extra zero.`;
  }
  if (!calendar_date) errors.calendar_date = 'Pick a date.';
  else if (!/^\d{4}-\d{2}-\d{2}$/.test(calendar_date)) errors.calendar_date = 'Date must be YYYY-MM-DD.';
  else if (calendar_date > localIsoDate()) errors.calendar_date = 'Date cannot be in the future.';
  if (!transaction_type) errors.transaction_type = 'Select a transaction type.';
  else if (!TRANSACTION_TYPES.includes(transaction_type)) errors.transaction_type = 'Unknown transaction type.';
  return errors;
}

export async function addEntry(entry) {
  const errors = validateEntry(entry);
  if (Object.keys(errors).length) return { ok: false, errors };
  return post('/tally', {
    product_id: Number(entry.product_id),
    quantity_sold: Number(entry.quantity_sold),
    calendar_date: entry.calendar_date,
    transaction_type: entry.transaction_type,
    // walk_in (default) / bulk / pre_order, for a SALE. Bulk and pre-orders
    // are kept out of the forecasts' training (scripts/order_types.py).
    order_type: entry.order_type,
    // What this sale went for, if not the listed price. Every peso total
    // counts it (backend db.pesos); blank is the listed price.
    entry_price_php: entry.entry_price_php === '' ? null : entry.entry_price_php ?? null,
  });
}

/** Correct a tally entry's date, quantity or type (backend edit_entry). The
 *  item stays; entries loaded from the tally workbook are changed there. */
/** `original` ({calendar_date, quantity_sold}) is the entry as the editor
 *  opened it: the server refuses the save (409) if someone changed the entry in
 *  between, instead of overwriting their change (QA-017). */
export async function editEntry(saleId, entry, original) {
  // The item is not part of an edit, so it is never the field at fault.
  const errors = validateEntry({ ...entry, product_id: saleId });
  if (Object.keys(errors).length) return { ok: false, errors };
  return put(`/tally/${saleId}`, {
    quantity_sold: Number(entry.quantity_sold),
    calendar_date: entry.calendar_date,
    transaction_type: entry.transaction_type,
    order_type: entry.order_type,
    ...(original ? { expected: { calendar_date: original.calendar_date, quantity_sold: original.quantity_sold } } : {}),
  });
}

/** Remove a tally entry recorded by mistake (backend delete_entry). */
export const deleteEntry = saleId => del(`/tally/${saleId}`);

/** Mark a date closed or open. `reason` is free text and optional — it is
 *  stored on Closure_Log.reason, which has always existed in the schema but
 *  had no way in from the interface until now. Reopening a date carries a
 *  reason too, since "why did this reopen" is as worth recording as why it
 *  shut. */
export async function setStoreClosed(isoDate, closed, reason = '') {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(isoDate)) {
    return { ok: false, errors: { calendar_date: 'Date must be YYYY-MM-DD.' } };
  }
  return put(`/calendar/${isoDate}/closure`, { closed: !!closed, reason: (reason || '').trim() });
}

export async function addEvent({ calendar_date, event_name, event_description }) {
  const errors = {};
  if (!calendar_date) errors.calendar_date = 'Pick a date.';
  if (!event_name?.trim()) errors.event_name = 'Give the event a label.';
  if (Object.keys(errors).length) return { ok: false, errors };
  return post('/events', {
    calendar_date,
    event_name: event_name.trim(),
    event_description: (event_description || '').trim(),
  });
}

export const getEventLog = () => get('/events');

/** Event names already on record (the school calendar and the event log),
 *  newest first: the suggestions under Flag an Event's Label. */
export const getEventLabels = () => get('/events/labels');

/** Move an upcoming closure, or change its reason: the old day is reopened
 *  and the new one closed (backend edit_closure). Upcoming dates only. */
export const editClosure = (isoDate, { calendar_date, reason }) =>
  put(`/calendar/closures/${isoDate}`, { calendar_date, reason: (reason || '').trim() });

/** Remove a cancelled upcoming event (backend delete_event). */
export const deleteEvent = eventId => del(`/events/${eventId}`);

/** Change an upcoming event's date, label or description (backend edit_event). */
export const editEvent = (eventId, { calendar_date, event_name, event_description }) =>
  put(`/events/${eventId}`, {
    calendar_date,
    event_name: (event_name || '').trim(),
    event_description: (event_description || '').trim(),
  });

export const getClosedDates = () => get('/calendar/closed');

/** No-op now that persistence is server-side; kept so anything still
 *  importing it (nothing in this app does) doesn't break. */
export const resetLocalState = () => {};

// -------------------------------------------------------------- inventory

/** Staff-entered stock counts for one month ('YYYY-MM').
 *  -> { month, counts:[...], total_units, workbook_month, latest_month }. */
export const getInventoryCounts = month => get(`/inventory?month=${encodeURIComponent(month)}`);

/** Enter units for one product (backend/stock_add.py), `mode`:
 *  'add'   adds them to its units on hand now, saved as this month's figure
 *          -> { ok, mode, added, before, after, count:{ item_name, count_month, quantity } };
 *  'count' a new count: they become the figure for `count_month`, replacing
 *          it -> { ok, mode, replaced (the old figure, or null), count }.
 *          Changing a recorded count asks for the admin's password. */
export const saveInventoryCount = ({ product_id, count_month, quantity, note, mode }) =>
  post('/inventory', { product_id, count_month, quantity, note, mode });

/** Correct the units on hand from Current Inventory. Unlike an addition it
 *  sets the figure exactly, and it is always an edit of the figure on record,
 *  so anyone but the admin is asked for the admin's password. */
export const correctOnHand = ({ product_id, count_month, quantity, note }) =>
  post('/inventory', { product_id, count_month, quantity, note, correction: true });

/** Remove a count recorded by mistake. */
export const deleteInventoryCount = countId => del(`/inventory/${countId}`);

// ---------------------------------------------------------- upcoming orders

/** Bulk / organisation orders and pre-orders the store knows are coming. The
 *  forecasts add each on its expected date, on top of everyday demand. */
export const getUpcomingOrders = () => get('/orders/upcoming');

export const addUpcomingOrder = ({ product_id, expected_date, quantity, order_type, note }) =>
  post('/orders/upcoming', { product_id: Number(product_id), expected_date, quantity, order_type, note });

export const deleteUpcomingOrder = orderId => del(`/orders/upcoming/${orderId}`);

// ---------------------------------------------------------------- restocks

/** Restock orders and when they arrived, so lead times are measured per
 *  supplier instead of the verbal 14/18/28-day estimates. -> { restocks:[...],
 *  suppliers:[{ supplier_name, deliveries, open, median_days, in_use,
 *  lead_time_now }], min_deliveries }. A supplier's median is used from the
 *  next pipeline run once it has `min_deliveries` deliveries. */
export const getRestocks = () => get('/restocks');

export const addRestock = ({ supplier_name, ordered_on, delivered_on, note }) =>
  post('/restocks', { supplier_name, ordered_on, delivered_on: delivered_on || null, note });

export const markRestockDelivered = (restockId, deliveredOn) =>
  put(`/restocks/${restockId}`, { delivered_on: deliveredOn });

export const deleteRestock = restockId => del(`/restocks/${restockId}`);

// ------------------------------------------------------- import / export

/** Upload a .csv/.xlsx of stock counts or sales tallies.
 *
 *  Multipart, so these bypass request() — that helper sets a JSON
 *  Content-Type, and a multipart body must be left alone for the browser to
 *  attach its own boundary. The server archives the file into `rawdata/`
 *  exactly as uploaded and returns
 *  { ok, imported, updated, rejected:[{row,item,reason}], rows_read, saved_to }.
 *
 *  Rejected rows are reported rather than dropped, so the caller is expected
 *  to show them.
 *
 *  The size is checked here first: over the server's cap (MAX_UPLOAD_MB in
 *  backend/app.py) Flask closes the connection mid-upload, and the browser
 *  then reports only that the server could not be reached. */
const MAX_UPLOAD_MB = 256;

async function upload(path, file, fields = {}) {
  if (file.size > MAX_UPLOAD_MB * 1024 * 1024) {
    return {
      ok: false,
      error: `That file is ${Math.round(file.size / 1024 / 1024)} MB; the upload limit is ${MAX_UPLOAD_MB} MB.`,
    };
  }
  const body = new FormData();
  body.append('file', file);
  for (const [k, v] of Object.entries(fields)) if (v != null) body.append(k, v);
  let res;
  try {
    res = await fetch(`${API_BASE}${path}`, { method: 'POST', body, credentials: 'same-origin' });
  } catch {
    throw new Error(
      'Cannot reach the backend. Make sure the Flask server is running on :5000 '
      + '(cd backend && python app.py).'
    );
  }
  clearApiCache();   // an import changes Fact_Sales / Inventory_Count
  let out;
  try {
    out = await res.json();
  } catch {
    return { ok: false, error: `Import failed (status ${res.status}).` };
  }
  sessionEnded(res.status, out);
  return out;
}

/** `mode` 'add': every item's units in the file are added to its stock on
 *  hand this month -> { mode, month (this one), imported (items), units_added }.
 *  `mode` 'count': each row is a new count for its month, replacing the
 *  figure -> { mode, imported (new), updated (replaced) }. `month` is the
 *  month for a plain sheet's rows without one. The store's own inventory
 *  report is read from its latest month with counts: { source:
 *  'inventory_report', report_month, sheets, no_count:[item], no_count_total }. */
export const importInventoryCounts = (file, month, mode) =>
  upload('/inventory/import', file, { month, mode });

/** Either import also returns `held` / `held_names`: rows whose item name the
 *  vocabulary does not know. They are not rejected; they wait under Names to
 *  review and are loaded when the name is settled there. */
export const importTallyEntries = file => upload('/tally/import', file);

/** The store's own tally workbook (the "<MONTH> - TBS" sheets), saved into
 *  rawdata/ for the next pipeline run to read.
 *  -> { ok, saved_as, months:['YYYY-MM'], replaced_file, takes_over:[{month, from:[...]}] }. */
export const addTallyWorkbook = file => upload('/tally/workbook', file);

// ------------------------------------------------------------ names to review

/** Item names the vocabulary does not know yet — from the tally sheets (the
 *  pipeline loaded them as provisional items) and from imported files (rows
 *  held) — with the matcher's suggestion where it has one.
 *  -> { names:[{ raw_name, source, units, supplier_name, held_rows, suggestion }],
 *       awaiting_run:[{ raw_name, item_name }], strong }. */
export const getNamesToReview = () => get('/names/review');

/** Settle one name. `action`: 'same' (with product_id), 'new' (an import-only
 *  name also takes category / supplier_name), or 'discard' (import-only).
 *  Appends one row to the controlled vocabulary. */
export const settleName = ({ raw_name, action, product_id, category, supplier_name }) =>
  post('/names/review', { raw_name, action, product_id, category, supplier_name });

/** An item's listed price and its history.
 *  -> { item_name, sheet_price, current_price,
 *       changes:[{ effective_from, price_php, previous_php, note, changed_by, changed_at }] }. */
export const getProductPrice = productId => get(`/products/${productId}/price`);

/** Change a listed price from a date on (today if left out): sales before it
 *  keep their price. Replacing a price asks for the admin's password. */
export const setProductPrice = (productId, { price_php, effective_from, note }) =>
  post(`/products/${productId}/price`, { price_php, effective_from, note });

/** The tally sheet now calls an item something else. The new name is added
 *  to the vocabulary as another name for the item: history and the name
 *  shown here are kept. */
export const renameProduct = (productId, newName) =>
  post(`/products/${productId}/rename`, { new_name: newName });

// ---------------------------------------------------------------- catalog

/** Create one item so a count can be recorded against something the catalogue
 *  does not have yet. Permanent: the backend also writes it to the vocabulary
 *  and the inventory source, which is what step1 rebuilds Dim_Product from. */
export const addProduct = ({ item_name, category, supplier_name }) =>
  post('/products', { item_name, category, supplier_name });

/** Mark an item discontinued (true) or back in stock (false). A discontinued
 *  item drops out of the tally item pickers; its history is kept. */
export const setProductDiscontinued = (productId, discontinued) =>
  put(`/products/${productId}/status`, { discontinued });

// --------------------------------------------------------------- pipeline

/** Kicks off create_schema.py -> step5_prescriptive.py as a background job.
 *  Returns { ok:false, error } (HTTP 409) if a run is already in progress.
 *
 *  `includeForecast: false` leaves out step4_forecast_model.py, which forecasts
 *  every Fast SKU (a blend of category share and TSB, plus a few Prophet fits
 *  for the daily pattern). It used to be a full-MCMC Prophet run costing 1-2
 *  hours, which is where the opt-out comes from; it now finishes in about 10
 *  seconds. Nothing else in the pipeline reads its output, so the rest of the
 *  run (rebuilt database, FSN classes, reorder points) is unaffected either
 *  way. */
export const runPipeline = ({ includeForecast = true } = {}) =>
  post('/pipeline/run', { include_forecast: includeForecast });

/** Terminates the step currently running and halts the rest of the run.
 *  Returns { ok:false, error } (HTTP 409) if nothing is in progress. */
export const stopPipeline = () => post('/pipeline/stop');

/** Poll this while a run is in flight — { status, steps:[{id,label,status,...}] }. */
export const getPipelineStatus = () => get('/pipeline/status');

/** Whether the analytics on screen are older than what has been tallied.
 *  Tally entries / events / closures are written to ustore.db the moment they
 *  are saved, but fsn_class, Result_Forecast and Result_Prescriptive are only
 *  recomputed by a pipeline run — so the Reorder and Classification screens can
 *  be showing numbers that predate everything typed in since. Shape:
 *  { stale, never_run, running, last_run:{finished_at,...}, pending:{tally_entries,events,closures}, total_pending }. */
export const getPipelineStaleness = () => get('/pipeline/staleness');

// ----------------------------------------------------------------- backup

/** Where the latest database copies are, and whether a backup is due
 *  (backend/backup.py status). Shape: { due, last_offsite, last_download,
 *  last_confirmed_upload, remind_after_hours, local:{count, keep, last},
 *  drive:{available, folder, last, last_day, keep_days, url} }. */
export const getBackupStatus = () => get('/backup/status');

/** Makes a checked copy of the database now and, when Google Drive for
 *  desktop is on the server's computer, puts it in today's Drive folder.
 *  Needs the admin (the confirmation dialog asks anyone else). Shape:
 *  { ok, token, file, today, drive:{available, folder, day, error}, status }. */
export const backUpNow = () => post('/backup/now');

/** The one-time download link for the copy backUpNow made. */
export const backupDownloadUrl = token => `${API_BASE}/backup/file${qs({ token })}`;

/** Staff confirm the downloaded copy is in Google Drive (no Drive app on the
 *  server's computer to put it there). Clears the reminder. */
export const confirmBackupUploaded = () => post('/backup/confirm');

/* ------------------------------------------------------------- edit log */

/** The edit log (backend/edit_log.py), newest first: every change to or
 *  removal of a saved record, with who made it and the value before and
 *  after. The admin's alone - anyone else is answered 403.
 *  params: { user, change_type, action ('edit' | 'remove'), q, from, to
 *  ('YYYY-MM-DD'), limit, offset }. Shape: { entries, total, users,
 *  change_types }.
 *
 *  Read past the cache on purpose: a change saved in another browser does
 *  not clear this one's, and this is the screen meant to show it. */
export const getEditLogs = (params = {}) => doFetch('GET', `/logs${qs(params)}`);
