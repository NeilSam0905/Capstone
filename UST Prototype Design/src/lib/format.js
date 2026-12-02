/** Shared formatters and chart palette (kept out of charts.jsx so that file
 *  only exports components — see react-refresh/only-export-components). */
/** Today as YYYY-MM-DD in this computer's own time zone. Not
 *  toISOString(), which is UTC: in the Philippines (UTC+8) that is still
 *  yesterday until 8 a.m., so a sale typed early in the morning read as
 *  "in the future" (QA-027). The backend uses its local date the same way. */
export const localIsoDate = (d = new Date()) =>
  `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;

export const peso = n => '₱' + Math.round(n).toLocaleString();
// Under ₱1,000 in plain pesos: a chart's zero reads "₱0", not "₱0K", and a
// small figure is not rounded away to "₱0K".
export const pesoK = n => {
  if (Math.abs(n) < 1e3) return peso(n);
  return n >= 1e6 ? '₱' + (n / 1e6).toFixed(2) + 'M' : '₱' + (n / 1e3).toFixed(0) + 'K';
};
export const num = n => Math.round(n).toLocaleString();

/** 'staff' -> 'Staff'. A username as shown on screen; the stored and
 *  submitted username is left as it is. */
export const displayUser = u =>
  String(u ?? '').replace(/(^|[\s._-])(\p{L})/gu, (_, sep, c) => sep + c.toUpperCase());

/** Whether a username is the admin's (backend auth.ADMIN_USERNAME, matched
 *  the same way). Only decides what the interface offers - the backend
 *  checks it again on every request it matters to. */
export const isAdmin = u => String(u ?? '').trim().toLowerCase() === 'admin';

// Ten, so a category donut never repeats a colour - two categories in one
// colour read as one.
export const DONUT_COLORS = [
  'var(--gold)', '#16140F', '#2C5E8A', '#2E7D55', '#C1452F',
  '#B5791A', '#6B4C9A', '#2A9D8F', '#8D6E63', '#C2547E',
];

const MONTHS_SHORT = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const MONTHS_LONG = ['January', 'February', 'March', 'April', 'May', 'June',
  'July', 'August', 'September', 'October', 'November', 'December'];

/** '2025-08' -> 'Aug 25' */
export const shortMonth = m => {
  const [y, mo] = m.split('-');
  return `${MONTHS_SHORT[+mo - 1]} ${y.slice(2)}`;
};

/** '2025-08' -> 'August 2025' */
export const longMonth = m => {
  const [y, mo] = m.split('-');
  return `${MONTHS_LONG[+mo - 1]} ${y}`;
};

/** '2025-08' or '2025-08-21' -> 'August' */
export const monthName = d => MONTHS_LONG[+String(d).slice(5, 7) - 1] ?? '';

/** '2025-08-21' -> '08/21/2025'. Month/day/year for display only.
 *
 *  Everything in this project STORES dates as ISO 8601 (see the README's
 *  "every date in every CSV is ISO 8601" rule, and `<input type="date">`,
 *  whose value must be ISO) - this is purely a rendering step at the edge.
 *  Never feed its output back into an API call or an input value.
 *
 *  Anything that isn't an ISO date is returned untouched rather than
 *  mangled, so a null, an empty string or an already-formatted value
 *  passes through instead of rendering as "NaN/NaN/NaN". */
export const usDate = d => {
  if (typeof d !== 'string') return d ?? '';
  const m = d.match(/^(\d{4})-(\d{2})-(\d{2})$/);
  return m ? `${m[2]}/${m[3]}/${m[1]}` : d;
};

/** Where an item's on-hand figure comes from, for a tooltip. A staff count is
 *  run down by everything tallied out since it (catalog.py
 *  load_current_stock); a workbook figure is shown as counted. */
export const stockNote = i => {
  if (i?.current_stock == null) return undefined;
  if (i.stock_counted != null) {
    const out = i.stock_out_since_count ?? 0;
    return `Counted ${num(i.stock_counted)} as of ${dateRange({ start: i.stock_count_day })}`
      + (out ? `, minus ${num(out)} sold or removed since` : ', nothing sold since');
  }
  return i.stock_as_of ? `From the ${longMonth(i.stock_as_of)} inventory workbook; count it to keep it current` : undefined;
};

/** A date range for reading: { start, end } ISO -> 'Jan 12–16, 2027',
 *  'Dec 17, 2026', or 'Dec 30, 2026 – Jan 2, 2027'. Display only. */
export const windowDates = ({ start, end }) => {
  const day = (iso, opts) => new Date(`${iso}T00:00:00`).toLocaleDateString('en-US', opts);
  const full = { month: 'short', day: 'numeric', year: 'numeric' };
  if (!end || start === end) return day(start, full);
  if (start.slice(0, 4) !== end.slice(0, 4)) return `${day(start, full)} – ${day(end, full)}`;
  return start.slice(0, 7) === end.slice(0, 7)
    ? `${day(start, { month: 'short', day: 'numeric' })}–${+end.slice(8)}, ${end.slice(0, 4)}`
    : `${day(start, { month: 'short', day: 'numeric' })} – ${day(end, full)}`;
};

/** The same range with both ends written out in full: 'Dec 17 – Dec 18, 2026',
 *  'Dec 30, 2026 – Jan 2, 2027', or 'Dec 17, 2026' for one day. For a tile,
 *  where '17–18' is easy to misread as one date. Display only. */
export const dateRange = ({ start, end }) => {
  const day = (iso, opts) => new Date(`${iso}T00:00:00`).toLocaleDateString('en-US', opts);
  const full = { month: 'short', day: 'numeric', year: 'numeric' };
  if (!end || start === end) return day(start, full);
  return start.slice(0, 4) === end.slice(0, 4)
    ? `${day(start, { month: 'short', day: 'numeric' })} – ${day(end, full)}`
    : `${day(start, full)} – ${day(end, full)}`;
};

/** '2025-08-21T19:07:53' -> '08/21/2025 19:07'. Same rules as usDate. */
export const usDateTime = d => {
  if (typeof d !== 'string') return d ?? '';
  const m = d.match(/^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})/);
  return m ? `${m[2]}/${m[3]}/${m[1]} ${m[4]}:${m[5]}` : usDate(d);
};

/** A forecast figure rounded to how precisely it is really known, up or down
 *  to whichever is nearer: exact under 20, to the nearest 5 under 100, to the
 *  nearest 10 from there. 1,898 reads as 1,900; 734 as 730; 41 as 40. One
 *  step for everything above 100 keeps a range and its centre consistent:
 *  1,130 +/- 770 is 360-1,900, where a coarser step for the thousands made
 *  the estimate 1,150 and the arithmetic no longer added up. */
export function roundNice(n) {
  if (n == null || Number.isNaN(n)) return n;
  let step = 10;
  if (n < 20) step = 1;
  else if (n < 100) step = 5;
  return Math.round(n / step) * step;
}

/** FSN presentation: tone maps onto the design system's status colours. */
export const FSN_TONE = { F: 'ok', S: 'warn', N: 'crit' };
export const FSN_LABEL = { F: 'Fast', S: 'Slow', N: 'Non-Moving' };

/** The FSN decision rules (backend/decision_rules.py, manuscript Sec. 3.3.1):
 *  the action each item's class calls for, in display order. */
export const RULE = {
  keep_stocked:           { label: 'Keep in stock', tone: 'ok' },
  promote:                { label: 'Promote',       tone: 'warn' },
  review_discontinuation: { label: 'Review',        tone: 'gold' },
  clear_out:              { label: 'Clear out',     tone: 'crit' },
  discontinued:           { label: 'Discontinued',  tone: 'info' },
};
export const RULE_ORDER = Object.keys(RULE);


/** Model provenance, as a reader's label.
 *
 *  The tag on the Forecast page shows Result_Forecast.model_type, which is a
 *  pipeline identifier ("rolling_mean_30"), not a name. Unknown ids pass
 *  through unchanged rather than being hidden - an unrecognised model is
 *  exactly the thing a reader should still see. */
const MODEL_LABEL = {
  // Item default (step4): half the category's 6-month level split by the item's
  // recent share of it, half TSB, a smoothed recent-demand rate.
  topdown_tsb: 'Category share + recent-sales blend',
  prophet: 'Prophet',
  rolling_mean_30: '30-day average',
  RM6_6month_180d: '6-month average',
  RM3_3month_90d: '3-month average',
  'ewma_a0.1': 'Weighted average',
  tsb: 'TSB (intermittent)',
};
// A model id can carry modifiers after "+": "<model>[+calendar][+<shape>_shape]".
// `calendar` lowers the 30-day total when the school calendar shows quieter days
// ahead (forecasting/calendar_adjust.py); a shape spreads the total over the
// days by a date-aware pattern (step4 / step4c). An unknown modifier makes the
// whole id pass through unchanged, same rule as an unknown model.
const MODIFIER_LABEL = {
  calendar: 'calendar-adjusted',
  prophet_shape: 'Prophet daily pattern',
  weekday_shape: 'weekday pattern',
};
export const modelLabel = m => {
  if (!m) return '';
  if (MODEL_LABEL[m]) return MODEL_LABEL[m];
  const [base, ...mods] = m.split('+');
  if (!mods.length || mods.some(x => !MODIFIER_LABEL[x])) return m;
  return [MODEL_LABEL[base] ?? base, ...mods.map(x => MODIFIER_LABEL[x])].join(' + ');
};
export const isCalendarAdjusted = m => /(^|\+)calendar(\+|$)/.test(m ?? '');
