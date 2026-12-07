import { useState, useCallback, useEffect, useId, useRef } from 'react';
import {
  addEntry, addEvent, setStoreClosed, getSellableProducts, getRecentEntries,
  getEntriesByDate, getEventLog, getEventLabels, getClosedDates, getMeta,
  runPipeline, stopPipeline, getPipelineStatus, getPipelineStaleness,
  getInventoryCounts, saveInventoryCount, correctOnHand, deleteInventoryCount,
  getStockPosition, ALL_CATEGORIES, ALL_SUPPLIERS, UNATTRIBUTED, addProduct,
  importInventoryCounts, importTallyEntries, addTallyWorkbook,
  getNamesToReview, settleName, renameProduct, getProductPrice, setProductPrice,
  setProductDiscontinued,
  getRestocks, addRestock, markRestockDelivered, deleteRestock,
  getUpcomingOrders, addUpcomingOrder, deleteUpcomingOrder,
  editClosure, editEvent, deleteEvent, editEntry, deleteEntry,
  getBackupStatus, backUpNow, backupDownloadUrl, confirmBackupUploaded,
} from '../services/dataService';
import useData from '../hooks/useData';
import { Loading } from '../components/Pending';
import DataTable from '../components/DataTable';
import ErrorBanner from '../components/ErrorBanner';
import Icon from '../components/Icon';
import ActiveThumb from '../components/ActiveThumb';
import ComboBox from '../components/ComboBox';
import InfoTip from '../components/InfoTip';
import SearchSelect from '../components/SearchSelect';
import Modal from '../components/Modal';
import { num, usDate, usDateTime, longMonth, displayUser, stockNote, localIsoDate } from '../lib/format';
import brandMark from '../assets/ustore-mark.png';
import { TALLY_TAB_KEY } from '../config';

const TYPE_TONE = { SALE: 'ok', DAMAGED: 'crit', PROMO: 'info', TRANSFER: 'hvl' };

/** The Transaction Type choices. A sale also says what KIND of sale it was:
 *  bulk / organisation orders and pre-orders are kept out of the forecasts,
 *  which predict everyday walk-in sales (scripts/order_types.py). Folded into
 *  this one list, as "TYPE:order", so the form keeps its layout. */
const ENTRY_KINDS = [
  { value: 'SALE',           label: 'Sale (Walk-In)',
    hint: 'Units sold to a customer at the counter.' },
  { value: 'SALE:bulk',      label: 'Sale (Bulk/Organization)',
    hint: 'One large order (an organisation, an office).' },
  { value: 'SALE:pre_order', label: 'Sale (Pre-Order)',
    hint: 'Collected against an order placed earlier.' },
  { value: 'DAMAGED',  label: 'Damaged',  hint: 'Units removed as damaged or unsellable.' },
  { value: 'PROMO',    label: 'Promo',    hint: 'Units released for a promotion or giveaway.' },
  { value: 'TRANSFER', label: 'Transfer', hint: 'Units moved to another storage location.' },
];
const KIND_HINT = Object.fromEntries(ENTRY_KINDS.map(k => [k.value, k.hint]));
const ORDER_LABEL = { bulk: 'BULK', pre_order: 'PRE-ORDER' };

/** An entry's type as one label: a sale says which kind (no order type
 *  means walk-in, scripts/order_types.py), the rest in plain case. */
const TYPE_LABEL = { DAMAGED: 'Damaged', PROMO: 'Promo', TRANSFER: 'Transfer' };
const SALE_LABEL = { bulk: 'Sale (Bulk)', pre_order: 'Sale (Pre-Order)' };
function typeLabel(type, orderType) {
  const t = String(type ?? '').toUpperCase();
  if (t === 'SALE') return SALE_LABEL[orderType] ?? 'Sale (Walk-In)';
  return TYPE_LABEL[t] ?? type;
}

const today = () => localIsoDate();   // local, not UTC (QA-027)

/* ------------------------------------------------- shared form helpers */

/** Categories present in the item list, so the dropdown can never offer one
 *  that would filter the list down to nothing. Derived from the products the
 *  form already has rather than fetched from /api/categories, which lists
 *  every category in the catalogue including those with no sellable item. */
function categoriesOf(products) {
  return [...new Set(products.map(p => p.category).filter(Boolean))].sort();
}

/** The item <select> and the category <select> are always paired, and the
 *  category one exists only to shorten the item one. Narrowing the category
 *  must therefore clear an item that is no longer in range — otherwise the
 *  form silently keeps a product_id the user can no longer see. */
function itemsInCategory(products, category) {
  return category === ALL_CATEGORIES ? products : products.filter(p => p.category === category);
}

/** The Item control of both tally cards: searchable, and its list always
 *  opens below the field (a native <select> near the bottom of the screen
 *  flew up over the whole form). `value` is the form's product_id string. */
function ItemPicker({ items, value, onChange, invalid }) {
  const options = items.map(p => ({
    value: String(p.product_id),
    label: p.category !== 'Uncategorised' ? `${p.item_name} (${p.category})` : p.item_name,
  }));
  return (
    <SearchSelect variant="field" minWidth={0} value={String(value)} options={options}
                  onChange={onChange} invalid={invalid}
                  emptyLabel="Select an Item" placeholder="Search items…" />
  );
}

/** The Category control of both tally cards: the app's own dropdown, like
 *  the Item picker under it, so its list always opens below the field (a
 *  native <select> here flew up over the notice at the top of the page).
 *  Re-picking the category already shown changes nothing. */
function CategoryPicker({ categories, value, onChange }) {
  const options = [ALL_CATEGORIES, ...categories].map(c => ({ value: c, label: c }));
  return (
    <SearchSelect variant="field" minWidth={0} searchable={false} value={value} options={options}
                  onChange={c => { if (c !== value) onChange(c); }} />
  );
}

/** Import a .csv/.xlsx and report what happened to every row.
 *
 *  The server archives the upload into rawdata/ and returns counts plus a
 *  per-row rejection list. Showing those rejections is the whole point: a
 *  silent partial import is the failure mode worth designing against, since
 *  an item name that misses the controlled vocabulary looks identical to one
 *  that was never in the file.
 *
 *  The <input type="file"> is hidden behind its own label — the native
 *  control cannot be styled to match the buttons around it, and it is reset
 *  after every pick so choosing the same file twice still fires onChange. */
function ImportButton({ onImport, onDone, label = 'Import CSV / Excel', hint, title }) {
  const input = useRef(null);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState(null);

  async function pick(e) {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file) return;
    setBusy(true);
    setResult(null);
    let out;
    try {
      out = await onImport(file);
    } catch (err) {
      out = { ok: false, error: err.message };
    } finally {
      setBusy(false);
    }
    setResult(out);
    onDone?.(out);
  }

  return (
    <>
      <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
        <input ref={input} type="file" accept=".csv,.xlsx" onChange={pick} style={{ display: 'none' }} />
        <button className="btn btn--ghost btn--sm" disabled={busy} title={title}
                onClick={() => input.current?.click()}>
          <Icon name="download" size={13} /> {busy ? 'Importing…' : label}
        </button>
        {hint && <span className="hint">{hint}</span>}
      </span>
      {result && <ImportResult result={result} />}
    </>
  );
}

function ImportResult({ result }) {
  if (!result.ok) {
    return (
      <div className="notice notice--warn" style={{ marginTop: 12 }}>
        <b>Import failed:</b> {result.error || 'Unknown error.'}
      </div>
    );
  }
  const { imported = 0, updated = 0, units_added: unitsAdded, rejected = [], rejected_total = 0, rows_read = 0,
          held = 0, held_names: heldNames = [], no_count: noCount = [], no_count_total = 0 } = result;
  const clean = rejected_total === 0;
  return (
    <div className={`notice notice--${clean ? 'ok' : 'warn'}`} style={{ marginTop: 12 }}>
      <b>{clean ? 'Imported' : 'Imported with problems'}</b>
      {/* Added to stock: this month, whatever month the file is for. A new
          count: into the file's month (the inventory report's latest month
          with counts). The report says which of its months was read. */}
      {result.report_month && <> from <b>{longMonth(result.report_month)}</b></>}
      {result.mode === 'count' && result.month && <> into <b>{longMonth(result.month)}</b></>}:{' '}
      {num(rows_read)} row{rows_read === 1 ? '' : 's'} read · {num(imported)}
      {result.mode === 'add'
        ? <> item{imported === 1 ? '' : 's'} added to stock ({num(unitsAdded ?? 0)} units)</>
        : <> new count{imported === 1 ? '' : 's'}{updated > 0 && <> · {num(updated)} replaced</>}</>}
      {held > 0 && <> · <b>{num(held)} waiting</b></>}
      {rejected_total > 0 && <> · <b>{num(rejected_total)} rejected</b></>}
      {result.saved_to && (
        <div className="hint" style={{ marginTop: 4 }}>File archived to rawdata/</div>
      )}
      {/* Unknown item names are held, not rejected: re-importing the file
          after fixing them would add every other row a second time. */}
      {held > 0 && (
        <div style={{ marginTop: 6 }}>
          {heldNames.length === 1
            ? <><b>{heldNames[0].name}</b> is</>
            : <>{num(heldNames.length)} item names are</>} not in the item list yet. Those rows are kept and
          are added once the name is settled under <b>Names to review</b> at the top of this page.
        </div>
      )}
      {rejected.length > 0 && (
        <details style={{ marginTop: 8 }}>
          <summary style={{ cursor: 'pointer', fontSize: 12.5 }}>
            Show rejected rows ({num(rejected.length)}{rejected_total > rejected.length
              ? ` of ${num(rejected_total)}` : ''})
          </summary>
          <ul className="date-list" style={{ marginTop: 8 }}>
            {rejected.map((r, i) => (
              <li key={r.row ?? `r${i}`}>
                {r.row != null ? <><b>Row {r.row}</b>{r.item ? ` — ${r.item}` : ''}</> : <b>{r.item}</b>}
                : {r.reason}
              </li>
            ))}
          </ul>
        </details>
      )}
      {noCount.length > 0 && (
        <details style={{ marginTop: 8 }}>
          <summary style={{ cursor: 'pointer', fontSize: 12.5 }}>
            {num(no_count_total)} item{no_count_total === 1 ? ' has' : 's have'} no figure
            for {longMonth(result.month)} on the sheet (N/A or blank), so their counts were left as they were
          </summary>
          <ul className="date-list" style={{ marginTop: 8 }}>
            {noCount.map(name => <li key={name}>{name}</li>)}
          </ul>
        </details>
      )}
    </div>
  );
}

export default function TallyInterface({ setView, user, signOut }) {
  const [reloadKey, setReloadKey] = useState(0);
  const bump = useCallback(() => setReloadKey(k => k + 1), []);

  // Re-read on every bump(): adding an item or marking one discontinued
  // changes this list, and the pickers must follow.
  const { data: products } = useData(getSellableProducts, [reloadKey], []);
  const { data: recent, loading: recentLoading } = useData(() => getRecentEntries(25), [reloadKey], []);
  // Only the error is read now — the connected/disconnected status bar this
  // also fed was removed. The call stays because it is what detects a
  // backend that is not running.
  const { data: meta, error: connectionError } = useData(getMeta, []);
  // Re-read on every `bump()`: saving an entry, an event or a closure is
  // exactly what makes the analytics stale, and a finished pipeline run is
  // what clears it. Both already call bump().
  const { data: staleness } = useData(getPipelineStaleness, [reloadKey]);
  const { data: review } = useData(getNamesToReview, [reloadKey], null);
  // Whether the database is due a copy off this computer (backend/backup.py):
  // the reminder banner, the Update Analytics bell and the Back up card.
  const { data: backupStatus } = useData(getBackupStatus, [reloadKey]);
  const [tab, setTab] = useState(savedTab);
  // The sections share one scrolling area, so without this a tab opens at
  // however far down the last one was.
  const bodyRef = useRef(null);
  const goTo = useCallback(next => {
    setTab(next);
    if (bodyRef.current) bodyRef.current.scrollTop = 0;
    try { sessionStorage.setItem(TAB_KEY, next); } catch { /* remembered for this visit only */ }
  }, []);

  return (
    <div className="tally-wrap">
      <header className="tally-head">
        <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
          <img src={brandMark} alt="USTore" className="brand-mark" />
          <div>
            <div style={{ fontWeight: 800, fontSize: 17, letterSpacing: '-.01em' }}>USTore Digital Tally Interface</div>
            <div className="tally-head__sub">Internal Inventory Tally Tool </div>
          </div>
        </div>
        <div className="user-chip">
          {user && <span className="user-chip__name">Signed in as <b>{displayUser(user)}</b></span>}
          {signOut && <button className="btn btn--on-dark" onClick={signOut}>Sign out</button>}
          <button className="btn btn--gold" onClick={() => setView('dashboard')}>
            View Analytics Dashboard <Icon name="arrow" size={15} />
          </button>
        </div>
      </header>

      <div className="tally-body" ref={bodyRef}>
        {/* Grouped so they stack close together; hidden by CSS when none shows. */}
        <div className="tally-banners">
          {connectionError && <ErrorBanner error={connectionError} />}
          <CalendarEndBanner meta={meta} goTo={goTo} />
          <StalenessBanner staleness={staleness} goTo={goTo} />
          {/* On the Inventory tab the card itself is right there. */}
          {tab !== 'stock' && <NamesBanner review={review} goTo={goTo} />}
          {/* Likewise the Back up card on Update Analytics. */}
          {tab !== 'update' && <BackupBanner status={backupStatus} goTo={goTo} />}
        </div>

        <TallyTabs active={tab} onChange={goTo} staleness={staleness}
                   namesWaiting={review?.names?.length ?? 0} backupDue={Boolean(backupStatus?.due)} />

        {/* Every section stays mounted and is only hidden, so switching tab
            never loses a half-filled form. */}
        <section className="tally-section tone-orange" hidden={tab !== 'sales'} aria-label="Sales Tally">
          <SalesTally products={products} onSaved={bump}
                      recent={recent} recentLoading={recentLoading} />
          <UpcomingOrders products={products} reloadKey={reloadKey} />
          <EntriesByDate reloadKey={reloadKey} />
        </section>
        <section className="tally-section tone-ok" hidden={tab !== 'stock'} aria-label="Inventory">
          <NamesToReview data={review} products={products} onChanged={bump} />
          <MonthlyInventoryCount products={products} onSaved={bump} />
          <RestockDeliveries products={products} reloadKey={reloadKey} />
        </section>
        <section className="tally-section tone-info" hidden={tab !== 'calendar'} aria-label="Calendar">
          <ClosureAndEventCards onSaved={bump} reloadKey={reloadKey} />
        </section>
        <section className="tally-section tone-hvl" hidden={tab !== 'update'} aria-label="Update Analytics">
          <FullPipelineRun onChanged={bump} attention={needsUpdate(staleness)} />
          <BackupCard status={backupStatus} onChanged={bump} />
        </section>
      </div>
    </div>
  );
}

/* ------------------------------------------------------------ sections */

/** The tally screen's four sections, each with its own colour so a glance
 *  says where you are: the card stripes and title badges inside a section
 *  take its colour (.tone-* in redesign.css). */
const SECTIONS = [
  { id: 'sales',    label: 'Sales Tally',      icon: 'trend', tone: 'orange', desc: 'Record sales' },
  { id: 'stock',    label: 'Inventory',        icon: 'box',   tone: 'ok',   desc: 'Counts and deliveries' },
  { id: 'calendar', label: 'Calendar',         icon: 'cal',   tone: 'info', desc: 'Closures and busy days' },
  { id: 'update',   label: 'Update Analytics', icon: 'zap',   tone: 'hvl',  desc: 'Refresh the dashboard' },
];
const TAB_KEY = TALLY_TAB_KEY;

/** The tab last open in this browser tab, so a reload lands where you were. */
function savedTab() {
  try {
    const t = sessionStorage.getItem(TAB_KEY);
    if (SECTIONS.some(s => s.id === t)) return t;
  } catch { /* storage blocked: start on Sales */ }
  return 'sales';
}

/** True while the dashboard needs an update: the last one failed or was
 *  stopped, or records are waiting. The Update Analytics tab rings its bell
 *  and Run Analytics is marked, so it is plain what to click. */
function needsUpdate(staleness) {
  return Boolean(staleness?.stale && !staleness.running);
}

function TallyTabs({ active, onChange, staleness, namesWaiting = 0, backupDue = false }) {
  // Update Analytics carries a bell while the dashboard needs an update, with
  // the number of records waiting when that is the reason, and while the
  // database is due a backup. Stock carries one with the number of item names
  // waiting under Names to review.
  const waiting = needsUpdate(staleness)
    ? (staleness.interrupted ? null : staleness.total_pending || null) : undefined;
  const updateTitle = staleness?.interrupted
    ? 'The last update did not finish - open this tab and click Run Analytics'
    : 'Records waiting for the next update - open this tab and click Run Analytics';
  const bellTitle = [
    waiting !== undefined && updateTitle,
    backupDue && 'The database is due a backup - open this tab and click Back up now',
  ].filter(Boolean).join('. ');
  const namesTitle = `${namesWaiting} item name${namesWaiting === 1 ? '' : 's'} to settle under Names to review`;
  return (
    <nav className="tally-tabs" role="tablist" aria-label="Tally sections">
      {SECTIONS.map(s => (
        <button key={s.id} type="button" role="tab" aria-selected={active === s.id}
                className={`tally-tab tone-${s.tone}${active === s.id ? ' is-active' : ''}`}
                onClick={() => onChange(s.id)}>
          <span className="tally-tab__icon"><Icon name={s.icon} size={18} /></span>
          <span className="tally-tab__text">
            <span className="tally-tab__label">
              {s.label}
              {s.id === 'update' && (waiting !== undefined || backupDue) && (
                <span className="tally-tab__badge tally-tab__badge--bell" title={bellTitle}
                      aria-label={bellTitle}>
                  <Icon name="bell" size={12} />
                  {waiting != null && num(waiting)}
                </span>
              )}
              {s.id === 'stock' && namesWaiting > 0 && (
                <span className="tally-tab__badge tally-tab__badge--bell" title={namesTitle}
                      aria-label={namesTitle}>
                  <Icon name="bell" size={12} />
                  {num(namesWaiting)}
                </span>
              )}
            </span>
            <span className="tally-tab__desc">{s.desc}</span>
          </span>
        </button>
      ))}
    </nav>
  );
}

/** A card's title with its icon in a badge tinted the section's colour, and
 *  an optional line under it saying what the card is for (or its counts). */
function CardTitle({ icon, sub, children }) {
  return (
    <span className="card-title">
      <span className="card-title__icon"><Icon name={icon} size={20} /></span>
      <span className="card-title__text">
        <span className="card-title__h">{children}</span>
        {sub && <span className="card-title__sub">{sub}</span>}
      </span>
    </span>
  );
}

/** A banner's mention of another section, as a link that opens it. */
function TabLink({ to, goTo, children }) {
  return <button type="button" className="linkish tab-link" onClick={() => goTo(to)}>{children}</button>;
}

/* ------------------------------------------------------- Names to review */

/** ₱120 or ₱120.50: an entered price is shown as it was typed. */
const pesoExact = v => `₱${Number(v).toLocaleString(undefined, { maximumFractionDigits: 2 })}`;

const SOURCE_LABEL = { sheet: 'tally sheet', import: 'imported file', 'sheet+import': 'sheet + import' };

/** What the Names to review list can be narrowed to. */
const REVIEW_FILTERS = [
  { key: 'all', label: 'All names', test: () => true },
  { key: 'strong', label: 'Strong match', test: n => n.suggestion?.strength === 'strong' },
  { key: 'possible', label: 'Possible match', test: n => !!n.suggestion && n.suggestion.strength !== 'strong' },
  { key: 'none', label: 'No match found', test: n => !n.suggestion },
  { key: 'sheet', label: 'From the tally sheet', test: n => n.source !== 'import' },
  { key: 'import', label: 'From an imported file', test: n => n.source !== 'sheet' },
];

/** "1 Jul – 31 Jul 2026 · MADEBYRUZ · 40 units" — what is known about a name. */
function evidence(n) {
  const parts = [];
  if (n.first_date) parts.push(`on the sheets ${usDate(n.first_date)} – ${usDate(n.last_date)}`);
  if (n.supplier_name) parts.push(n.supplier_name);
  if (n.units != null) parts.push(`${num(n.units)} units sold`);
  if (n.sheet_price != null) parts.push(`sheet price ${num(n.sheet_price)}`);
  if (n.held_rows > 0) parts.push(`${num(n.held_rows)} imported row${n.held_rows === 1 ? '' : 's'} waiting`);
  return parts.join(' · ');
}

/** Item names the system does not know yet, and the one decision each needs:
 *  which item is it?
 *
 *  They come from the tally sheets — the store renames rows (about 50 on the
 *  July 2026 sheet) — and from imported files. A sheet name no longer stops
 *  the pipeline: the run loads it as a provisional item and lists it here,
 *  with a suggestion when the matcher finds one (same supplier, similar
 *  words and price, the old name stopping where the new one starts).
 *
 *  Each answer adds one line to the controlled vocabulary — nothing is
 *  written without someone choosing it, including "strong" suggestions.
 *  A sheet name takes effect at the next pipeline run; held import rows are
 *  added at once. The card is hidden when there is nothing to settle.
 *
 *  Lives on the Inventory tab, folded shut; NamesBanner points the other tabs at
 *  it. `data` is getNamesToReview(), read once by the page for both. */
function NamesToReview({ data, products, onChanged }) {
  const [search, setSearch] = useState('');
  const [show, setShow] = useState('all');           // a REVIEW_FILTERS key
  const [busy, setBusy] = useState(null);           // raw_name being saved, or '*' for the batch
  const [choosing, setChoosing] = useState(null);    // { raw_name, product_id } while picking an item
  const [creating, setCreating] = useState(null);    // { raw_name, category, supplier_name } for an import-only name
  const [message, setMessage] = useState(null);      // { ok, text }
  const [confirmAll, setConfirmAll] = useState(false);

  const names = data?.names ?? [];
  const awaiting = data?.awaiting_run ?? [];
  if (names.length === 0 && awaiting.length === 0) return null;

  // An answer can only point at a settled item: another provisional name is
  // a guess, and pointing one guess at another chains them.
  const provisional = new Set(names.map(n => n.provisional_product_id).filter(Boolean));
  const settledItems = products.filter(p => !provisional.has(p.product_id));
  const strong = names.filter(n => n.suggestion?.strength === 'strong');
  const needle = search.trim().toLowerCase();
  const shown = names.filter(n => (REVIEW_FILTERS.find(f => f.key === show)?.test ?? (() => true))(n)
    && (!needle || [n.raw_name, n.suggestion?.item_name, n.supplier_name]
      .some(text => text?.toLowerCase().includes(needle))));

  async function settle(n, action, extra = {}) {
    setBusy(n.raw_name);
    setMessage(null);
    try {
      const r = await settleName({ raw_name: n.raw_name, action, ...extra });
      if (!r.ok) { setMessage({ ok: false, text: r.error }); return; }
      setChoosing(null);
      setCreating(null);
      setMessage({ ok: true, text: outcome(r) });
      onChanged?.();
    } catch (err) {
      setMessage({ ok: false, text: err.message });
    } finally {
      setBusy(null);
    }
  }

  async function acceptStrong() {
    setBusy('*');
    setMessage(null);
    let done = 0;
    const failed = [];
    for (const n of strong) {
      try {
        const r = await settleName({ raw_name: n.raw_name, action: 'same', product_id: n.suggestion.product_id });
        if (r.ok) done += 1; else failed.push(`${n.raw_name}: ${r.error}`);
      } catch (err) {
        failed.push(`${n.raw_name}: ${err.message}`);
      }
    }
    setBusy(null);
    setConfirmAll(false);
    setMessage({
      ok: failed.length === 0,
      text: `${num(done)} name${done === 1 ? '' : 's'} settled as the suggested item.`
        + (failed.length ? ` Not saved: ${failed.join('; ')}` : ' Run Analytics to apply them.'),
    });
    onChanged?.();
  }

  return (
    <details className="card card__pad card--names-review tone-warn collapse collapse--card">
      <summary>
        <CardTitle icon="search"
                   sub={names.length > 0
                     ? 'Names from the tally sheets or imports that are not in the item list yet.'
                     : `${num(awaiting.length)} settled, waiting for the next update`}>
          Names to review
          {names.length > 0 && <span className="tag tag--warn">{num(names.length)}</span>}
        </CardTitle>
      </summary>

      {names.length > 0 && (
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between',
                      gap: 12, flexWrap: 'wrap', margin: '12px 0' }}>
          <span className="hint">
            These item names are not in the item list yet. Please select one of the choices below.
          </span>
          {strong.length > 1 && (
            <button className="btn btn--ghost btn--sm" disabled={busy != null} onClick={() => setConfirmAll(true)}>
              <Icon name="check" size={13} /> Review {num(strong.length)} strong suggestions
            </button>
          )}
        </div>
      )}

      {message && (
        <div className={`notice notice--${message.ok ? 'ok' : 'warn'}`} style={{ marginBottom: 10 }}>
          {message.text}
        </div>
      )}

      {names.length > 0 && (
        <div className="review-tools">
          <input type="search" className="review-tools__search" value={search}
                 placeholder="Search names, suggested items or suppliers…" aria-label="Search names to review"
                 onChange={e => setSearch(e.target.value)} />
          <SearchSelect value={show} onChange={setShow} searchable={false} minWidth={200}
                        options={REVIEW_FILTERS.map(f => ({ value: f.key, label: f.label }))} />
          <span className="hint">Showing {num(shown.length)} of {num(names.length)}</span>
        </div>
      )}

      {names.length > 0 && shown.length === 0 && <div className="empty">No names match that search.</div>}

      {shown.length > 0 && (
        <ul className="review-list">
          {shown.map(n => {
            const s = n.suggestion;
            const isBusy = busy === n.raw_name || busy === '*';
            const importOnly = n.source === 'import';
            return (
              <li key={n.raw_name} className="review-row">
                <div className="review-row__head">
                  <b className="review-row__name">{n.raw_name}</b>
                  <span className="tag">{SOURCE_LABEL[n.source] ?? n.source}</span>
                </div>
                <div className="hint">{evidence(n)}</div>
                <div className="review-row__suggest">
                  {s ? (
                    <>
                      Probably <b>{s.item_name}</b>{' '}
                      <span className={`tag ${s.strength === 'strong' ? 'tag--ok' : 'tag--warn'}`}>
                        {s.strength === 'strong' ? 'strong match' : 'possible match'}
                      </span>
                      {s.reason && <span className="hint"> — {s.reason}</span>}
                    </>
                  ) : <span className="muted">No similar item found.</span>}
                </div>

                {choosing?.raw_name === n.raw_name ? (
                  <div className="review-row__pick">
                    <ItemPicker items={settledItems} value={choosing.product_id}
                                onChange={v => setChoosing(c => ({ ...c, product_id: v }))} />
                    <button className="btn btn--ink btn--sm" disabled={!choosing.product_id || isBusy}
                            onClick={() => settle(n, 'same', { product_id: Number(choosing.product_id) })}>
                      {isBusy ? 'Saving…' : 'Same item'}
                    </button>
                    <button className="btn btn--ghost btn--sm" onClick={() => setChoosing(null)}>Cancel</button>
                  </div>
                ) : creating?.raw_name === n.raw_name ? (
                  <div className="review-row__pick">
                    <ComboBox value={creating.category} options={categoriesOf(products)}
                              onChange={v => setCreating(c => ({ ...c, category: v }))}
                              placeholder="Category" newLabel="new category" />
                    <ComboBox value={creating.supplier_name}
                              options={[...new Set(products.map(p => p.supplier_name).filter(Boolean))].sort()}
                              onChange={v => setCreating(c => ({ ...c, supplier_name: v }))}
                              placeholder="Supplier (optional)" newLabel="new supplier" />
                    <button className="btn btn--ink btn--sm" disabled={isBusy}
                            onClick={() => settle(n, 'new', { category: creating.category,
                                                              supplier_name: creating.supplier_name })}>
                      {isBusy ? 'Saving…' : 'Add as new item'}
                    </button>
                    <button className="btn btn--ghost btn--sm" onClick={() => setCreating(null)}>Cancel</button>
                  </div>
                ) : (
                  <div className="btn-row">
                    {/* Only a strong match gets the primary button: a possible
                        match is a lead to check, not an answer to accept. */}
                    {s && (
                      <button className={`btn btn--sm ${s.strength === 'strong' ? 'btn--ink' : 'btn--ghost'}`}
                              disabled={isBusy}
                              onClick={() => settle(n, 'same', { product_id: s.product_id })}>
                        {isBusy ? 'Saving…' : 'Yes, same item'}
                      </button>
                    )}
                    <button className="btn btn--ghost btn--sm" disabled={isBusy}
                            onClick={() => { setCreating(null); setChoosing({ raw_name: n.raw_name, product_id: '' }); }}>
                      {s ? 'A different item…' : 'Choose the item…'}
                    </button>
                    <button className="btn btn--ghost btn--sm" disabled={isBusy}
                            onClick={() => (importOnly
                              ? (setChoosing(null), setCreating({ raw_name: n.raw_name, category: '', supplier_name: '' }))
                              : settle(n, 'new'))}>
                      It is a new item
                    </button>
                    {importOnly && (
                      <button className="btn btn--ghost btn--sm" disabled={isBusy}
                              title="Drop the imported rows that use this name"
                              onClick={() => settle(n, 'discard')}>
                        Discard rows
                      </button>
                    )}
                  </div>
                )}
              </li>
            );
          })}
        </ul>
      )}

      {awaiting.length > 0 && (
        <details className="collapse" style={{ marginTop: names.length ? 16 : 12 }}>
          <summary>
            <span className="section-h">Settled, waiting for the next update</span>
            <span className="hint">{num(awaiting.length)} name{awaiting.length === 1 ? '' : 's'}</span>
          </summary>
          <ul className="date-list" style={{ marginTop: 10 }}>
            {awaiting.map(a => (
              <li key={a.raw_name}>
                <b>{a.raw_name}</b>{a.item_name !== a.raw_name ? <> → {a.item_name}</> : ' (new item)'}
              </li>
            ))}
          </ul>
        </details>
      )}

      <Modal
        open={confirmAll}
        onClose={() => setConfirmAll(false)}
        title={`Accept ${num(strong.length)} strong suggestions`}
        subtitle="Each name below will be saved as the item shown. To answer any of them differently, close this and use that name's own buttons first."
        width={760}
      >
        <ul className="date-list review-confirm">
          {strong.map(n => (
            <li key={n.raw_name}><b>{n.raw_name}</b> → {n.suggestion.item_name}</li>
          ))}
        </ul>
        <div className="btn-row" style={{ marginTop: 14 }}>
          <button className="btn btn--ink btn--sm" disabled={busy != null} onClick={acceptStrong}>
            {busy === '*' ? 'Saving…' : `Save all ${num(strong.length)}`}
          </button>
          <button className="btn btn--ghost btn--sm" onClick={() => setConfirmAll(false)}>Cancel</button>
        </div>
      </Modal>
    </details>
  );
}

function outcome(r) {
  if (r.action === 'discard') return `Dropped ${num(r.discarded)} imported row${r.discarded === 1 ? '' : 's'} for “${r.raw_name}”.`;
  const what = r.action === 'new' ? `“${r.raw_name}” added as a new item.` : `“${r.raw_name}” saved as ${r.item_name}.`;
  const added = (r.applied?.tally ?? 0) + (r.applied?.inventory ?? 0);
  return what
    + (added ? ` ${num(added)} waiting imported row${added === 1 ? '' : 's'} added.` : '')
    + (r.next_run ? ' The next update applies it to the sales history.' : '');
}

/* ------------------------------------------------------------ Sales Tally */

function SalesTally({ products, onSaved, recent, recentLoading }) {
  const [form, setForm] = useState({
    calendar_date: today(), transaction_type: 'SALE', product_id: '', quantity_sold: '', entry_price_php: '',
  });
  const [category, setCategory] = useState(ALL_CATEGORIES);
  const [errors, setErrors] = useState({});
  const [saved, setSaved] = useState(null);
  const [editing, setEditing] = useState(false);
  const closeEditor = useCallback(() => setEditing(false), []);

  const categories = categoriesOf(products);
  const visible = itemsInCategory(products, category);
  const set = (key, value) => {
    setForm(f => ({ ...f, [key]: value }));
    setErrors(e => ({ ...e, [key]: undefined }));
    setSaved(null);
  };
  // Only a sale has a price; damaged, promo and transfer units did not sell.
  const isSale = form.transaction_type.startsWith('SALE');
  const item = products.find(p => p.product_id === Number(form.product_id));
  const listed = item?.current_price_php ?? item?.unit_price_php;
  const [pricing, setPricing] = useState(false);

  /** Narrowing the category drops the selected item if it falls outside the
   *  new range, so the form can never submit a product the list no longer
   *  shows. */
  function setCategoryAndPrune(next) {
    setCategory(next);
    setSaved(null);
    const stillVisible = itemsInCategory(products, next)
      .some(p => p.product_id === Number(form.product_id));
    if (!stillVisible) setForm(f => ({ ...f, product_id: '' }));
  }

  async function submit() {
    const [transaction_type, order_type] = form.transaction_type.split(':');
    const result = await addEntry({ ...form, transaction_type, order_type });
    if (!result.ok) {
      const { order_type: orderErr, ...rest } = result.errors || {};
      setErrors(orderErr ? { ...rest, transaction_type: orderErr } : rest);
      setSaved(null);
      return;
    }
    setErrors({});
    setSaved({ ...result.entry, warning: result.warning });
    setForm(f => ({ ...f, product_id: '', quantity_sold: '', entry_price_php: '' }));
    onSaved();
  }

  return (
    <div className="card card__pad card--sales-tally">
      <div className="card-h">
        <CardTitle icon="trend" sub="Record each sale, damaged unit, promo or transfer, one item at a time.">
          Sales Tally
        </CardTitle>
        <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <button type="button" className="btn btn--ghost btn--sm" onClick={() => setEditing(true)}
                  title="Change or remove an entry already recorded">
            <Icon name="cal" size={13} /> Edit entries
          </button>
          <ImportButton onImport={importTallyEntries} onDone={onSaved} />
        </span>
      </div>
      {editing && <EditTallyModal onClose={closeEditor} onSaved={onSaved} />}
      {pricing && item && <ItemPriceModal item={item} onClose={() => setPricing(false)} onSaved={onSaved} />}

      <div className="form-grid">
        <Field label="Date" error={errors.calendar_date}>
          <input type="date" value={form.calendar_date} max={today()}
                 className={errors.calendar_date ? 'is-err' : ''}
                 onChange={e => set('calendar_date', e.target.value)} />
        </Field>

        <Field label="Transaction Type" error={errors.transaction_type} hint={KIND_HINT[form.transaction_type]}>
          <select value={form.transaction_type}
                  className={errors.transaction_type ? 'is-err' : ''}
                  onChange={e => set('transaction_type', e.target.value)}>
            {ENTRY_KINDS.map(k => <option key={k.value} value={k.value}>{k.label}</option>)}
          </select>
        </Field>

        <Field label="Category" hint={category === ALL_CATEGORIES ? undefined
                 : `${visible.length} item${visible.length === 1 ? '' : 's'} in this category`}>
          <CategoryPicker categories={categories} value={category} onChange={setCategoryAndPrune} />
        </Field>

        <Field label="Item" error={errors.product_id}>
          <ItemPicker items={visible} value={form.product_id} invalid={!!errors.product_id}
                      onChange={v => set('product_id', v)} />
        </Field>

        <Field label="Quantity" error={errors.quantity_sold}>
          <input type="number" min="1" step="1" value={form.quantity_sold} placeholder="Enter Quantity"
                 className={errors.quantity_sold ? 'is-err' : ''}
                 onChange={e => set('quantity_sold', e.target.value)} />
        </Field>

        {isSale && (
          <Field label="Price per unit (optional)" error={errors.entry_price_php}
                 hint={item && (
                   <button type="button" className="linkish" onClick={() => setPricing(true)}>
                     Edit listed price
                   </button>
                 )}>
            <input type="number" min="0" step="0.01" value={form.entry_price_php}
                   placeholder={listed != null ? `Listed price: ${pesoExact(listed)}` : 'No listed price'}
                   className={errors.entry_price_php ? 'is-err' : ''}
                   onChange={e => set('entry_price_php', e.target.value)} />
          </Field>
        )}
      </div>

      <div className="btn-row form-actions">
        <button className="btn btn--ink" onClick={submit}><Icon name="check" size={15} /> Record Entry</button>
        {saved ? (
          <span className="ok-text" style={{ fontSize: 12.5 }}>
            <Icon name="check" size={14} />
            Recorded {saved.quantity_sold} × {saved.item_name}
            {saved.entry_price_php != null ? ` at ${pesoExact(saved.entry_price_php)}` : ''}
            {' '}({typeLabel(saved.transaction_type, saved.order_type)})
            {saved.warning && (
              <span className="warn-text" role="status" style={{ display: 'block', color: 'var(--warn)', marginTop: 4 }}>
                {saved.warning}
              </span>
            )}
          </span>
        ) : (
          <span className="hint"></span>
        )}
      </div>

      {/* Collapsible: the form is what this card is for, and a ten-row table
          under it pushed Monthly Inventory Count off screen. Closed by
          default — <details> keeps the whole thing out of the layout until
          opened, and the summary still carries the counts so it is useful
          shut. Same header shape as Monthly Inventory Count's "Counted in
          <month>" block, so the two cards read the same way. */}
      <details className="collapse" style={{ marginTop: 20 }}>
        <summary>
          <span className="section-h">Recent Entries</span>
          <span className="hint">
            {recent.length === 0 ? 'nothing tallied yet'
              : `${num(recent.length)} most recent · ${num(recent.reduce((s, e) => s + e.quantity_sold, 0))} units`}
          </span>
        </summary>
        <div style={{ marginTop: 12 }}>
          {recentLoading
            ? <Loading />
            : recent.length === 0
              ? <div className="empty">No entries recorded yet.</div>
              : <DataTable columns={RECENT_COLUMNS} data={recent.map(e => ({ ...e, rowKey: entryKey(e) }))}
                           pageSize={10} minWidth={760} />}
        </div>
      </details>
    </div>
  );
}

/* -------------------------------------------------------- Upcoming Orders */

/** Bulk / organisation orders and pre-orders the store already knows about.
 *
 *  The forecasts predict everyday (walk-in) sales; an order like this is added
 *  on top, on the day it is expected, at the next pipeline run. When it is
 *  collected, tally it as "Sale (Bulk/Organization)" or "Sale (Pre-Order)" so it is not
 *  read as everyday demand. Collapsed by default: most days there is none. */
function UpcomingOrders({ products, reloadKey }) {
  const [own, setOwn] = useState(0);
  const { data: orders } = useData(getUpcomingOrders, [reloadKey, own], []);
  const [form, setForm] = useState({ product_id: '', expected_date: '', quantity: '', order_type: 'bulk', note: '' });
  const [errors, setErrors] = useState({});
  const [saved, setSaved] = useState(null);
  const todayIso = today();
  const upcoming = orders.filter(o => o.expected_date >= todayIso);

  const set = (key, value) => {
    setForm(f => ({ ...f, [key]: value }));
    setErrors(e => ({ ...e, [key]: undefined }));
    setSaved(null);
  };

  async function save() {
    const r = await addUpcomingOrder(form);
    if (!r.ok) { setErrors(r.errors || {}); return; }
    const item = products.find(p => p.product_id === Number(form.product_id));
    setSaved(`${form.quantity} × ${item?.item_name ?? 'item'} expected ${usDate(form.expected_date)}.`);
    setForm({ product_id: '', expected_date: '', quantity: '', order_type: form.order_type, note: '' });
    setErrors({});
    setOwn(k => k + 1);
  }

  async function remove(id) {
    await deleteUpcomingOrder(id);
    setOwn(k => k + 1);
  }

  return (
    <details className="card card__pad card--upcoming collapse collapse--card">
      <summary>
        <CardTitle icon="calPlus"
                   sub={upcoming.length === 0 ? 'None recorded. Add an order the store already knows is coming.'
                     : `${num(upcoming.length)} coming · ${num(upcoming.reduce((s, o) => s + o.quantity, 0))} units`}>
          Upcoming Bulk Orders
        </CardTitle>
      </summary>

      <div className="form-grid" style={{ marginTop: 12 }}>
        <div className="col-2">
          <Field label="Item" error={errors.product_id}>
            <ItemPicker items={products} value={form.product_id} invalid={!!errors.product_id}
                        onChange={v => set('product_id', v)} />
          </Field>
        </div>
        <Field label="Expected on" error={errors.expected_date}>
          <input type="date" value={form.expected_date} min={todayIso}
                 className={errors.expected_date ? 'is-err' : ''}
                 onChange={e => set('expected_date', e.target.value)} />
        </Field>
        <Field label="Quantity" error={errors.quantity}>
          <input type="number" min="1" step="1" value={form.quantity} placeholder="Units"
                 className={errors.quantity ? 'is-err' : ''}
                 onChange={e => set('quantity', e.target.value)} />
        </Field>
        <Field label="Kind" error={errors.order_type}>
          <select value={form.order_type} onChange={e => set('order_type', e.target.value)}>
            <option value="bulk">Bulk / organisation order</option>
            <option value="pre_order">Pre-order</option>
          </select>
        </Field>
        <Field label="Note (optional)">
          <input type="text" value={form.note} placeholder="e.g. Student council"
                 onChange={e => set('note', e.target.value)} />
        </Field>
      </div>

      <div className="btn-row form-actions">
        <button className="btn btn--ink" onClick={save}><Icon name="calPlus" size={15} /> Add Order</button>
        {saved && <span className="ok-text" style={{ fontSize: 12.5 }}><Icon name="check" size={14} />{saved}</span>}
      </div>

      {orders.length > 0 && (
        <ul className="date-list" style={{ marginTop: 14, maxHeight: 220 }}>
          {orders.map(o => (
            <li key={o.order_id} className="restock-open">
              <span>
                <b>{usDate(o.expected_date)}</b> · {num(o.quantity)} × {o.item_name}
                {' '}<span className="tag tag--gold">{ORDER_LABEL[o.order_type]}</span>
                {o.note ? <span className="muted"> · {o.note}</span> : null}
                {o.expected_date < todayIso && <span className="muted"> · past</span>}
              </span>
              <button className="btn btn--ghost btn--sm" onClick={() => remove(o.order_id)}>Remove</button>
            </li>
          ))}
        </ul>
      )}
    </details>
  );
}

/* ----------------------------------------------- Monthly Inventory Count */

const thisMonth = () => new Date().toISOString().slice(0, 7);

/** Monthly stock count, entered by whoever does the count.
 *
 *  This is the digital counterpart of the inventory workbook the store already
 *  keeps by hand, and it fills the project's largest data gap: only ~17% of
 *  Fact_Sales rows have any stock signal behind them, and the workbook stops
 *  at its last export month. Counts recorded here take over from the workbook
 *  as soon as they are more recent (see catalog.py's load_current_stock), so
 *  the Stock Status and Reorder screens start showing a real on-hand figure
 *  for items the workbook never covered.
 *
 *  Two buttons, two meanings (backend/stock_add.py):
 *  - Add to Stock ADDS the units to the item's units on hand (a delivery):
 *    2 on hand, 5 entered → 7, saved as this month's figure whatever month
 *    is shown. Sales typed after that come off it.
 *  - Save as New Count REPLACES the figure for the month shown (a
 *    stock-take): 2 on hand, 5 counted → 5. Changing a count already recorded
 *    that month to a different figure asks for the admin; a figure made only
 *    by additions does not.
 *  An import does the one picked beside its button.
 *
 *  Zero is a valid, and important, count: it is the store recording that it is
 *  out of an item. */
const IMPORT_MODES = [
  { value: 'add', label: 'Add to stock', title: 'Each item\'s units in the file are added to what is on hand (a delivery)' },
  { value: 'count', label: 'New count', title: 'Each item\'s units in the file become its figure on hand (a stock-take)' },
];

function MonthlyInventoryCount({ products, onSaved }) {
  const [month, setMonth] = useState(thisMonth());
  const [form, setForm] = useState({ product_id: '', quantity: '', note: '' });
  const [category, setCategory] = useState(ALL_CATEGORIES);
  const [errors, setErrors] = useState({});
  const [saved, setSaved] = useState(null);
  const [reloadKey, setReloadKey] = useState(0);
  const [stockOpen, setStockOpen] = useState(false);
  const [addOpen, setAddOpen] = useState(false);
  const [importMode, setImportMode] = useState('add');

  const { data, loading } = useData(() => getInventoryCounts(month), [month, reloadKey], null);
  const counts = data?.counts ?? [];

  const categories = categoriesOf(products);
  const visible = itemsInCategory(products, category);

  const set = (key, value) => {
    setForm(f => ({ ...f, [key]: value }));
    setErrors(e => ({ ...e, [key]: undefined }));
    setSaved(null);
  };

  function setCategoryAndPrune(next) {
    setCategory(next);
    setSaved(null);
    const stillVisible = itemsInCategory(products, next)
      .some(p => p.product_id === Number(form.product_id));
    if (!stillVisible) setForm(f => ({ ...f, product_id: '' }));
  }

  async function submit(mode) {
    const result = await saveInventoryCount({
      ...form, mode, count_month: mode === 'add' ? thisMonth() : month,
    });
    if (!result.ok) { setErrors(result.errors || { quantity: result.error }); setSaved(null); return; }
    setErrors({});
    setSaved(result);
    setMonth(result.count.count_month);             // show the month it went into
    setForm({ product_id: '', quantity: '', note: '' });
    setReloadKey(k => k + 1);
    onSaved?.();
  }

  async function remove(countId) {
    await deleteInventoryCount(countId);
    setSaved(null);
    setReloadKey(k => k + 1);
    onSaved?.();
  }

  const columns = [
    { key: 'item_name', label: 'Item', strong: true, truncate: true, width: '38%' },
    { key: 'supplier_name', label: 'Supplier', truncate: true, width: '26%' },
    { key: 'quantity', label: 'On hand', num: true, strong: true, width: '12%' },
    { key: 'date_logged', label: 'Saved', width: '16%', render: usDateTime },
    {
      key: 'count_id', label: '', width: '8%',
      render: id => (
        <button className="btn btn--ghost btn--sm" onClick={() => remove(id)} title="Remove this count">
          Remove
        </button>
      ),
    },
  ];
  const rows = counts.map(c => ({ ...c, rowKey: `ic${c.count_id}` }));

  return (
    <div className="card card__pad card--inventory-count">
      <div className="card-h">
        <CardTitle icon="db"
                   sub={(data?.latest_month || data?.workbook_month)
                     ? `Latest inventory data: ${longMonth(data.latest_month || data.workbook_month)}`
                     : 'Units added to the stock on hand.'}>
          Monthly Inventory Count
        </CardTitle>
        {/* The three actions sit together on one row; their hints live on
            the line below, where a long import hint cannot push the Import
            button onto a row of its own. */}
        <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <button className="btn btn--ghost btn--sm" onClick={() => setStockOpen(true)}>
            <Icon name="box" size={13} /> Check current inventory
          </button>
          <button className="btn btn--ghost btn--sm" onClick={() => setAddOpen(v => !v)}>
            <Icon name="calPlus" size={13} /> Add New Item
          </button>
          {/* What the import does, as two joined options rather than a
              dropdown, so both choices are on screen before the file is. */}
          <span className="import-mode" role="group" aria-label="Import as">
            <span className="import-mode__k">Import as</span>
            {IMPORT_MODES.map(m => (
              <button key={m.value} type="button" aria-pressed={importMode === m.value}
                      className={'import-mode__opt' + (importMode === m.value ? ' is-on' : '')}
                      title={m.title} onClick={() => setImportMode(m.value)}>
                {m.label}
              </button>
            ))}
          </span>
          <ImportButton
            onImport={file => importInventoryCounts(file, month, importMode)}
            onDone={res => {
              // Show the month the units went into: this month for an
              // addition, the file's month for a new count.
              if (res?.ok && res.month) setMonth(res.month);
              setReloadKey(k => k + 1);
              onSaved?.();
            }}
            title={importMode === 'add'
              ? 'Each item\'s units in the file are added to its stock on hand this month'
              : 'Each item\'s units in the file replace its figure: the store\'s inventory report '
                + `for its latest month with counts, a sheet with Item · Units On Hand for ${longMonth(month)}`}
          />
        </span>
      </div>

      <AddItemModal
        open={addOpen}
        products={products}
        onClose={() => setAddOpen(false)}
        onAdded={p => {
          setAddOpen(false);
          setCategory(ALL_CATEGORIES);
          setForm(f => ({ ...f, product_id: String(p.product_id) }));
          onSaved?.();            // refreshes the item list this card was given
        }}
      />

      <div className="form-grid">
        <Field label="Count Month" error={errors.count_month}
               hint="For a new count. Add to Stock always goes into this month.">
          <input type="month" value={month} max={thisMonth()}
                 className={errors.count_month ? 'is-err' : ''}
                 onChange={e => { setMonth(e.target.value); setSaved(null); }} />
        </Field>

        <Field label="Category" hint={category === ALL_CATEGORIES ? undefined
                 : `${visible.length} item${visible.length === 1 ? '' : 's'} in this category`}>
          <CategoryPicker categories={categories} value={category} onChange={setCategoryAndPrune} />
        </Field>

        <Field label="Item" error={errors.product_id}>
          <ItemPicker items={visible} value={form.product_id} invalid={!!errors.product_id}
                      onChange={v => set('product_id', v)} />
        </Field>

        <Field label="Units" error={errors.quantity}>
          <input type="number" min="0" step="1" value={form.quantity} placeholder="Enter Units"
                 className={errors.quantity ? 'is-err' : ''}
                 onChange={e => set('quantity', e.target.value)} />
        </Field>

        <div className="col-2">
          <Field label="Note (optional)">
            <input type="text" value={form.note} placeholder="e.g. Damaged Units Excluded"
                   onChange={e => set('note', e.target.value)} />
          </Field>
        </div>
      </div>

      <div className="btn-row form-actions">
        <button className="btn btn--ink" onClick={() => submit('add')}
                title="Adds these units to what is on hand: 2 on hand + 5 = 7">
          <Icon name="box" size={15} /> Add to Stock
        </button>
        <button className="btn btn--ghost" onClick={() => submit('count')}
                title="These units become the figure on hand: 2 on hand, 5 counted = 5">
          <Icon name="check" size={15} /> Save as New Count
        </button>
        {saved && (
          <span className="ok-text" style={{ fontSize: 12.5 }}>
            <Icon name="check" size={14} />
            {saved.mode === 'add'
              ? <>Added {num(saved.added)} × {saved.count.item_name}: {num(saved.before)} → {num(saved.after)} on hand</>
              : <>{saved.replaced != null
                  ? `New count for ${saved.count.item_name}: ${num(saved.replaced)} → ${num(saved.count.quantity)} units`
                  : `Counted ${num(saved.count.quantity)} × ${saved.count.item_name}`}
                {' '}for {longMonth(saved.count.count_month)}</>}
          </span>
        )}
      </div>

      {/* Collapsible, matching Recent Entries in Sales Tally: the
          form is what the card is for, and the table under it pushed the rest
          of the page down. The summary keeps the counts so it stays useful
          shut. Re-keyed on `month` so switching month reopens it — a closed
          section would otherwise hide the fact that the list just changed. */}
      <details className="collapse" style={{ marginTop: 20 }} key={month}>
        <summary>
          <span className="section-h">Counted in {longMonth(month)}</span>
          <span className="hint">
            {counts.length === 0 ? 'Nothing Counted Yet' :
              `${num(counts.length)} item${counts.length === 1 ? '' : 's'} · ${num(data.total_units)} units`}
          </span>
        </summary>
        <div style={{ marginTop: 12 }}>
          {loading
            ? <Loading />
            : counts.length === 0
              ? <div className="empty">No stock counts recorded for {longMonth(month)}.</div>
              : <DataTable columns={columns} data={rows} pageSize={10} minWidth={600} />}
        </div>
      </details>

      <CurrentStockModal open={stockOpen} onClose={() => setStockOpen(false)}
                         onChanged={() => { setReloadKey(k => k + 1); onSaved?.(); }} />
    </div>
  );
}

/** An item's listed price: the change, and the history of them. A new price
 *  starts on a date, today unless another is picked: sales before that date
 *  keep the price they sold at, in every report, and the Price typed with a
 *  sale still wins over it. The history is added to, never edited, so a wrong
 *  price is put right by another change. Replacing a price asks for the
 *  admin's password (the backend's rule, dataService's dialog). */
function ItemPriceModal({ item, onClose, onSaved }) {
  const [own, setOwn] = useState(0);
  const { data } = useData(() => getProductPrice(item.product_id), [item.product_id, own], null);
  const [form, setForm] = useState({ price_php: '', effective_from: today(), note: '' });
  const [errors, setErrors] = useState({});
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState(null);
  const set = (key, value) => {
    setForm(f => ({ ...f, [key]: value }));
    setErrors(e => ({ ...e, [key]: undefined }));
    setSaved(null);
  };

  async function save() {
    setBusy(true);
    try {
      const r = await setProductPrice(item.product_id, form);
      if (!r.ok) { setErrors(r.errors || { price_php: r.error }); return; }
      setErrors({});
      setSaved(r);
      setForm(f => ({ ...f, price_php: '', note: '' }));
      setOwn(k => k + 1);
      onSaved?.();
    } catch (err) {
      setErrors({ price_php: err.message });
    } finally {
      setBusy(false);
    }
  }

  const changes = data?.changes ?? [];
  return (
    <Modal open onClose={onClose} width={680} title="Listed price" subtitle={item.item_name}>
      <div className="price-now">
        <span className="section-h">Price now</span>
        <b>{data?.current_price != null ? pesoExact(data.current_price) : 'No listed price'}</b>
      </div>

      <div className="form-grid">
        <Field label="New price" error={errors.price_php}>
          <input type="number" min="0" step="0.01" value={form.price_php} autoFocus placeholder="₱ per unit"
                 className={errors.price_php ? 'is-err' : ''}
                 onChange={e => set('price_php', e.target.value)} />
        </Field>
        <Field label="Starts on" error={errors.effective_from}
               hint="Sales before this date keep their old price.">
          <input type="date" value={form.effective_from}
                 className={errors.effective_from ? 'is-err' : ''}
                 onChange={e => set('effective_from', e.target.value)} />
        </Field>
        <div className="col-2">
          <Field label="Note (optional)">
            <input type="text" value={form.note} placeholder="e.g. New supplier price"
                   onChange={e => set('note', e.target.value)} />
          </Field>
        </div>
      </div>

      <div className="btn-row" style={{ marginTop: 14 }}>
        <button className="btn btn--ink btn--sm" disabled={busy || form.price_php === ''} onClick={save}>
          {busy ? 'Saving…' : 'Save Price'}
        </button>
        {saved && (
          <span className="ok-text" style={{ fontSize: 12.5 }}>
            <Icon name="check" size={14} />
            {pesoExact(saved.price_php)} from {usDate(saved.effective_from)}
          </span>
        )}
      </div>

      <div className="section-h" style={{ margin: '18px 0 8px' }}>Price History</div>
      <div className="modal-grow">
        <table className="tbl">
          <thead>
            <tr><th>Starts</th><th className="num">Price</th><th className="num">Was</th><th>Changed by</th><th>Note</th></tr>
          </thead>
          <tbody>
            {changes.map(c => (
              <tr key={c.change_id}>
                <td className="strong">{usDate(c.effective_from)}</td>
                <td className="num strong">{pesoExact(c.price_php)}</td>
                <td className="num">{c.previous_php != null ? pesoExact(c.previous_php) : <span className="muted">—</span>}</td>
                <td>{c.changed_by ? displayUser(c.changed_by) : <span className="muted">—</span>}</td>
                <td>{c.note ?? <span className="muted">—</span>}</td>
              </tr>
            ))}
            <tr>
              <td className="strong">Original</td>
              <td className="num strong">
                {data?.sheet_price != null ? pesoExact(data.sheet_price) : <span className="muted">No price</span>}
              </td>
              <td className="num"><span className="muted">—</span></td>
              <td colSpan={2}><span className="muted">From the store&apos;s sheets</span></td>
            </tr>
          </tbody>
        </table>
      </div>
    </Modal>
  );
}

/** Create an item the catalogue does not have yet, so today's count is not
 *  blocked on a vocabulary update.
 *
 *  The warning is not decoration. `step1_apply_mapping.py` opens with
 *  `DELETE FROM Dim_Product` and rebuilds it from
 *  `data/vocab_mapping_FINAL_v5.csv`, so an item added here disappears at the
 *  next full pipeline run unless it is also added to that file. Saying so at
 *  the point of creation is the only place a user would ever see it. */
function AddItemModal({ open, products, onClose, onAdded }) {
  const [item, setItem] = useState({ item_name: '', category: '', supplier_name: '' });
  const [errors, setErrors] = useState({});
  const [busy, setBusy] = useState(false);

  // Clear on open so a cancelled attempt does not reappear half-filled.
  const [wasOpen, setWasOpen] = useState(open);
  if (wasOpen !== open) {
    setWasOpen(open);
    if (open) { setItem({ item_name: '', category: '', supplier_name: '' }); setErrors({}); }
  }

  const categories = categoriesOf(products);
  const suppliers = [...new Set(products.map(p => p.supplier_name).filter(Boolean))].sort();

  // Whether what is typed would introduce a value the catalogue has not seen.
  // Surfaced in the dialog because creating a category or supplier is a wider
  // change than adding one item, and the user should know before saving.
  const isNewCategory = !!item.category.trim()
    && !categories.some(c => c.toLowerCase() === item.category.trim().toLowerCase());
  const isNewSupplier = !!item.supplier_name.trim()
    && !suppliers.some(x => x.toLowerCase() === item.supplier_name.trim().toLowerCase());

  async function submit() {
    setBusy(true);
    const result = await addProduct(item);
    setBusy(false);
    if (!result.ok) { setErrors(result.errors || {}); return; }
    setErrors({});
    onAdded(result.product);
  }

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="Add New Item"
      subtitle="Adds the item permanently — to the catalogue, the controlled vocabulary and the inventory source."
      width={620}
      overflowVisible
    >
      <div className="form-grid">
        <div className="col-2">
          <Field label="Item Name" error={errors.item_name}>
            <input type="text" value={item.item_name} placeholder="e.g. UST Tumbler 500ml (Gold)"
                   className={errors.item_name ? 'is-err' : ''}
                   autoFocus
                   onChange={e => { setItem(v => ({ ...v, item_name: e.target.value }));
                                    setErrors(x => ({ ...x, item_name: undefined })); }} />
          </Field>
        </div>

        {/* Free text with suggestions, not a closed <select>: a genuinely new
            item may well belong to a category or supplier the catalogue has
            not seen either, and a closed list would block exactly the case
            this dialog exists for. ComboBox keeps that open AND visible -
            typing an unknown value offers it explicitly as "new", where the
            <datalist> this replaced simply showed nothing and looked broken. */}
        <Field label="Category" hint="Pick one, or type a new category">
          <ComboBox
            value={item.category}
            onChange={v => setItem(s => ({ ...s, category: v }))}
            options={categories}
            placeholder="Uncategorised"
            newLabel="new category"
          />
        </Field>

        <Field label="Supplier" hint="Pick one, or type a new supplier">
          <ComboBox
            value={item.supplier_name}
            onChange={v => setItem(s => ({ ...s, supplier_name: v }))}
            options={suppliers}
            placeholder="Optional"
            newLabel="new supplier"
          />
        </Field>
      </div>

      {(isNewCategory || isNewSupplier) && (
        <div className="notice" style={{ marginTop: 12 }}>
          This will also create{' '}
          {isNewCategory && <>a new category <b>{item.category.trim()}</b></>}
          {isNewCategory && isNewSupplier && <> and </>}
          {isNewSupplier && <>a new supplier <b>{item.supplier_name.trim()}</b></>}.
        </div>
      )}

      <div className="btn-row" style={{ marginTop: 16 }}>
        <button className="btn btn--ink btn--sm" onClick={submit} disabled={busy}>
          {busy ? 'Adding…' : 'Add Item'}
        </button>
        <button className="btn btn--ghost btn--sm" onClick={onClose}>Cancel</button>
      </div>
    </Modal>
  );
}

/** The tally sheet now calls an item something else.
 *
 *  Saying so here, before the next pipeline run, means the new name never
 *  shows up as unknown. The new name becomes another name for the item in
 *  the controlled vocabulary: the item keeps its sales history and the name
 *  it has on this screen and the dashboard (the convention the July 2026
 *  renames followed). If the run got there first, the new name is already
 *  under Names to review and this settles it the same way. */
/** Everything the store currently believes it holds — the same figures the
 *  Stock Status screen reads (/api/stock), which take a count entered above
 *  over the historical workbook as soon as it is more recent.
 *
 *  It opens over the form rather than navigating away from it, because the
 *  question it answers ("what do we have right now") comes up mid-count.
 *  Items with no stock record at all are absent rather than shown as zero —
 *  the backend only returns rows where current_stock is not null, and "we
 *  have none" and "we have never counted this" are different statements.
 *
 *  Edit opens a row in place, in the style of Edit Tally Entries (no Delete:
 *  a count is removed from Counted in <month> instead). Two things can change:
 *  - the units on hand, saved as this month's count for that item (replacing
 *    any count already recorded for this month), so the newest count wins as
 *    always. It changes the figure on record, so it is an edit even as the
 *    month's first count: anyone but the admin is asked for the password;
 *  - the name the tally sheet now uses for it. The item keeps its history and
 *    the name shown here; from the next update, rows under the new name count
 *    as this item (POST /api/products/<id>/rename). This was the Stock tab's
 *    Rename Item dialog.
 *  The open row also marks the item discontinued, or restores it
 *  (Product_Status, the admin's); a discontinued item is tagged here. There
 *  is no Delete: an item is rebuilt from the controlled vocabulary on every
 *  run and its sales history hangs off it, so discontinuing is the removal. */
function CurrentStockModal({ open, onClose, onChanged }) {
  const [reloadKey, setReloadKey] = useState(0);
  // Only fetch once the dialog is actually opened: this is the whole catalogue
  // with derived stock, and the card renders on every visit to the page.
  const { data, loading } = useData(
    () => (open ? getStockPosition() : Promise.resolve(null)), [open, reloadKey], null);
  const items = data?.items ?? [];

  const [q, setQ] = useState('');
  const [category, setCategory] = useState(ALL_CATEGORIES);
  const [supplier, setSupplier] = useState(ALL_SUPPLIERS);
  const [stockOnly, setStockOnly] = useState(false);
  // { product_id, value, newName } while one row is being edited.
  const [editing, setEditing] = useState(null);
  const [pricing, setPricing] = useState(null);   // the row whose price is open
  const [busyId, setBusyId] = useState(null);
  const [message, setMessage] = useState(null);   // { ok, text }

  // Reset the filters each time it opens: the question this answers is asked
  // fresh ("what do we have right now"), and reopening onto someone's stale
  // search looks like missing data.
  const [wasOpen, setWasOpen] = useState(open);
  if (wasOpen !== open) {
    setWasOpen(open);
    if (open) {
      setQ(''); setCategory(ALL_CATEGORIES); setSupplier(ALL_SUPPLIERS); setStockOnly(false);
      setEditing(null); setMessage(null);
    }
  }

  // stable, so the Saved dialog's Modal does not re-run its focus effect on
  // every render and take focus off Confirm
  const clearMessage = useCallback(() => setMessage(null), []);

  function changed(text) {
    setMessage({ ok: true, text });
    setReloadKey(k => k + 1);
    onChanged?.();
  }

  const qtyChanged = item => !!editing && editing.value !== ''
    && Number(editing.value) !== (item.current_stock ?? 0);
  const nameGiven = () => !!editing?.newName.trim();

  async function saveRow(item) {
    if (!qtyChanged(item) && !nameGiven()) return;
    setBusyId(item.product_id);
    const done = [];
    try {
      if (qtyChanged(item)) {
        const result = await correctOnHand({
          product_id: item.product_id,
          count_month: thisMonth(),
          quantity: editing.value,
          note: 'Adjusted from Current inventory',
        });
        if (!result.ok) {
          setMessage({ ok: false, text: Object.values(result.errors || {})[0] || result.error || 'Could not save that figure.' });
          return;
        }
        done.push(`on hand set to ${num(result.count.quantity)} for ${longMonth(result.count.count_month)}`);
      }
      if (nameGiven()) {
        const r = await renameProduct(item.product_id, editing.newName);
        if (!r.ok) {
          // A count saved just before stays saved: say so, and keep the row
          // open on the name so it can be corrected.
          if (done.length) {
            setReloadKey(k => k + 1);
            onChanged?.();
          }
          setMessage({
            ok: false,
            text: (done.length ? `${item.item_name}: ${done.join('; ')}. ` : '')
              + (r.error || 'Could not save the new name.'),
          });
          return;
        }
        done.push(`“${r.new_name}” is now another name for it on the tally sheet`
          + ((r.applied?.tally || r.applied?.inventory) ? ' (waiting imported rows under that name were added)' : ''));
      }
      setEditing(null);
      changed(`${item.item_name}: ${done.join('; ')}.`);
    } catch (err) {
      setMessage({ ok: false, text: err.message });
    } finally {
      setBusyId(null);
    }
  }

  // Discontinue or restore the open row's item (PUT /api/products/<id>/status,
  // the admin's: anyone else is asked for the password by AdminConfirm).
  // Reversible, and nothing is removed: the item leaves the tally item
  // pickers and reads as discontinued in the analytics, history kept.
  async function toggleDiscontinued(item) {
    const next = !item.discontinued;
    setBusyId(item.product_id);
    try {
      const r = await setProductDiscontinued(item.product_id, next);
      if (!r.ok) {
        setMessage({ ok: false, text: r.error || 'Could not change the item’s status.' });
        return;
      }
      setEditing(null);
      changed(next
        ? `${item.item_name} is marked discontinued. It no longer appears when recording sales or counts; `
          + 'its history and stock figures are kept. Open Edit again and click Restore to undo.'
        : `${item.item_name} is back in stock and appears when recording sales and counts again.`);
    } catch (err) {
      setMessage({ ok: false, text: err.message });
    } finally {
      setBusyId(null);
    }
  }

  function onEditKey(e, row) {
    if (e.key === 'Enter') saveRow(row);
    if (e.key === 'Escape') { e.stopPropagation(); setEditing(null); }
  }

  const categories = [...new Set(items.map(i => i.category || 'Uncategorised'))].sort();
  const suppliers = [...new Set(items.map(i => i.supplier_name || UNATTRIBUTED))].sort();

  const needle = q.trim().toLowerCase();
  const shown = items.filter(i =>
    (!needle || i.item_name.toLowerCase().includes(needle)
      || (i.supplier_name || '').toLowerCase().includes(needle))
    && (category === ALL_CATEGORIES || (i.category || 'Uncategorised') === category)
    && (supplier === ALL_SUPPLIERS || (i.supplier_name || UNATTRIBUTED) === supplier)
    && (!stockOnly || i.current_stock > 0));

  const columns = [
    {
      key: 'item_name', label: 'Item', strong: true, width: '30%',
      render: (v, row) => (
        <span className="stock-item">
          <span className="cell-trunc" title={v}>{v}</span>
          {row.discontinued && <span className="tag tag--crit">Discontinued</span>}
        </span>
      ),
    },
    { key: 'category',       label: 'Category', truncate: true, width: '15%' },
    { key: 'supplier_name',  label: 'Supplier', truncate: true, width: '16%' },
    {
      key: 'current_price_php', label: 'Price', num: true, width: '10%',
      render: v => (v == null ? <span className="muted">—</span> : pesoExact(v)),
    },
    {
      key: 'current_stock', label: 'On hand', num: true, strong: true, width: '9%',
      render: (v, row) => <span title={stockNote(row)}>{num(v)}</span>,
    },
    {
      key: 'days_of_supply', label: 'Days left', num: true, width: '8%',
      render: v => v == null ? <span className="muted">—</span> : Math.round(v),
    },
    {
      key: 'product_id', label: '', width: '12%',
      render: (id, row) => {
        const busy = busyId === id;
        // A gold Edit link, as on a row in Edit Tally Entries. The open row's
        // fields are drawn by editorFor below, so it shows no link.
        if (editing?.product_id === id) return null;
        // Mark discontinued / Restore is in the open row (editorFor).
        return (
          <span className="edit-dates__actions stock-actions">
            <button type="button" className="linkish" disabled={busy}
                    title="Correct the units on hand, or record a new name the tally sheet uses"
                    onClick={() => {
                      setMessage(null);
                      setEditing({ product_id: id, value: String(row.current_stock ?? 0), newName: '' });
                    }}>
              Edit
            </button>
            <button type="button" className="linkish" title="Change the listed price, or see its history"
                    onClick={() => { setMessage(null); setPricing(row); }}>
              Price
            </button>
          </span>
        );
      },
    },
  ];

  // The row being edited, laid out like an open row in Edit Tally Entries:
  // the row's own line stays (item, category, supplier under their headers)
  // and the fields with Save / Cancel go on the line under it.
  function editorFor(row) {
    if (editing?.product_id !== row.product_id) return null;
    const busy = busyId === row.product_id;
    return (
      <div className="stock-editrow">
        <div className="stock-editrow__fields">
          <input
            type="text" className="stock-rename__input" value={editing.newName}
            placeholder="New name on the tally sheet (optional)"
            aria-label={`Name the tally sheet now uses for ${row.item_name}`}
            title="Type it as the sheet has it. Capitals and extra spaces do not matter."
            onChange={e => setEditing(x => ({ ...x, newName: e.target.value }))}
            onKeyDown={e => onEditKey(e, row)}
          />
          <label className="stock-editrow__qty">
            <span className="hint">On hand</span>
            <input
              type="number" min="0" step="1" className="stock-edit"
              value={editing.value} autoFocus aria-label={`Units on hand for ${row.item_name}`}
              onChange={e => setEditing(x => ({ ...x, value: e.target.value }))}
              onKeyDown={e => onEditKey(e, row)}
            />
          </label>
          <span className="edit-dates__actions">
            <button type="button" className="btn btn--ink btn--sm"
                    disabled={busy || (!qtyChanged(row) && !nameGiven())} onClick={() => saveRow(row)}>
              {busy ? 'Saving…' : 'Save'}
            </button>
            <button type="button" className="btn btn--ghost btn--sm" disabled={busy}
                    onClick={() => setEditing(null)}>Cancel</button>
          </span>
          {/* Set apart at the far end, in red, so it is not taken for Save. */}
          <button type="button"
                  className={'btn btn--sm stock-editrow__status' + (row.discontinued ? ' btn--ghost' : ' btn--crit')}
                  disabled={busy} onClick={() => toggleDiscontinued(row)}
                  title={row.discontinued
                    ? 'Put this item back in the tally item lists'
                    : 'Take this item out of the tally item lists. Its history is kept, and it can be restored.'}>
            {row.discontinued ? 'Restore item' : 'Mark discontinued'}
          </button>
        </div>
      </div>
    );
  }

  const inStock = items.filter(i => i.current_stock > 0);
  const out = items.length - inStock.length;
  const filtered = shown.length !== items.length;

  return (
    <>
    {pricing && (
      <ItemPriceModal item={pricing} onClose={() => setPricing(null)}
                      onSaved={() => { setReloadKey(k => k + 1); onChanged?.(); }} />
    )}
    <Modal
      open={open}
      onClose={onClose}
      title="Current inventory"
      width={1100}
      subtitle={loading ? 'Loading…' : items.length === 0 ? 'No item has a stock record yet.'
        : `${num(inStock.length)} item${inStock.length === 1 ? '' : 's'} with stock on hand`
          + (out > 0 ? ` · ${num(out)} counted at zero` : '')
          + ` · ${num(data.total - data.covered)} of ${num(data.total)} never counted`}
    >
      {loading ? <Loading /> : items.length === 0
        ? <div className="empty">No stock counts or workbook figures exist yet.</div>
        : (
          <>
            <div className="modal-filters">
              <input
                type="search"
                value={q}
                placeholder="Search Item Or Supplier…"
                onChange={e => setQ(e.target.value)}
                aria-label="Search current inventory"
              />
              <select value={category} onChange={e => setCategory(e.target.value)} aria-label="Filter by category">
                <option value={ALL_CATEGORIES}>{ALL_CATEGORIES}</option>
                {categories.map(c => <option key={c} value={c}>{c}</option>)}
              </select>
              <select value={supplier} onChange={e => setSupplier(e.target.value)} aria-label="Filter by supplier">
                <option value={ALL_SUPPLIERS}>{ALL_SUPPLIERS}</option>
                {suppliers.map(s => <option key={s} value={s}>{s}</option>)}
              </select>
              <label className={`check check--chip${stockOnly ? ' is-on' : ''}`}>
                <input type="checkbox" checked={stockOnly} onChange={e => setStockOnly(e.target.checked)} />
                <span className="switch" aria-hidden="true" />
                In stock only
              </label>
            </div>

            <div className="hint" style={{ margin: '2px 0 10px' }}>
              {filtered
                ? <>Showing <b>{num(shown.length)}</b> of {num(items.length)} items</>
                : <>Showing all {num(items.length)} items</>}
            </div>

            {message && !message.ok && (
              <div className="notice notice--warn" style={{ marginBottom: 10 }}>{message.text}</div>
            )}

            <div className="modal-grow">
              {shown.length === 0
                ? <div className="empty">No item matches those filters.</div>
                : <DataTable
                    columns={columns}
                    data={shown.map(i => ({
                      ...i,
                      category: i.category || 'Uncategorised',
                      supplier_name: i.supplier_name || UNATTRIBUTED,
                      rowKey: `st${i.product_id}`,
                    }))}
                    pageSize={12}
                    minWidth={860}
                    rowEditor={editorFor}
                  />}
            </div>
          </>
        )}
      {message?.ok && <SavedDialog text={message.text} onConfirm={clearMessage} />}
    </Modal>
    </>
  );
}

/** What a save changed, as a dialog the reader closes with Confirm, so the
 *  result is acknowledged rather than left as a line above the table.
 *  Mounted only while there is something to say. */
function SavedDialog({ text, onConfirm }) {
  const button = useRef(null);
  // after the Modal focuses its own panel, put focus on Confirm so Enter closes it
  useEffect(() => { button.current?.focus(); }, []);
  return (
    <Modal open onClose={onConfirm} width={460} title="Saved"
           subtitle="The change is recorded.">
      <p className="admin-confirm__text saved-dialog__text">
        <Icon name="check" size={15} />
        <span>{text}</span>
      </p>
      <div className="btn-row">
        <button ref={button} type="button" className="btn btn--ink btn--sm" onClick={onConfirm}>Confirm</button>
      </div>
    </Modal>
  );
}

/* ------------------------------------------------------ Restock Deliveries */

/** When a restock was ordered and when it arrived.
 *
 *  The reorder points use lead times the store gave verbally (14 days for
 *  shirts, 18 for embroidered, 28 for jackets). Recording real restocks
 *  measures them: once a supplier has enough deliveries, the next pipeline
 *  run uses the median of its real delivery times for that supplier's items
 *  (step5a_set_lead_times.py). An order can be recorded when it is placed and
 *  marked delivered when it arrives, or both at once afterwards. */
function RestockDeliveries({ products, reloadKey }) {
  const [own, setOwn] = useState(0);
  const { data } = useData(getRestocks, [reloadKey, own], null);
  const [form, setForm] = useState({ supplier_name: '', ordered_on: '', delivered_on: '', note: '' });
  const [errors, setErrors] = useState({});
  const [message, setMessage] = useState(null);
  const [arrival, setArrival] = useState({});          // restock_id -> date being entered
  const reload = () => setOwn(k => k + 1);

  const suppliers = [...new Set(products.map(p => p.supplier_name).filter(s => s && s !== UNATTRIBUTED))].sort();
  const restocks = data?.restocks ?? [];
  const summary = data?.suppliers ?? [];
  const minDeliveries = data?.min_deliveries ?? 3;
  const open = restocks.filter(r => !r.delivered_on);

  const set = (key, value) => {
    setForm(f => ({ ...f, [key]: value }));
    setErrors(e => ({ ...e, [key]: undefined }));
    setMessage(null);
  };

  async function save() {
    // Both dates are required here: a restock is recorded once it has
    // arrived. The server still takes an open order (the "On the way" list
    // and its Arrived button keep working for those already recorded).
    if (!form.delivered_on) {
      setErrors(e => ({ ...e, delivered_on: 'Pick the date it arrived.' }));
      return;
    }
    const r = await addRestock(form);
    if (!r.ok) { setErrors(r.errors || {}); return; }
    setErrors({});
    setMessage(`Recorded a restock from ${form.supplier_name}.`);
    setForm({ supplier_name: form.supplier_name, ordered_on: '', delivered_on: '', note: '' });
    reload();
  }

  async function arrived(r) {
    const res = await markRestockDelivered(r.restock_id, arrival[r.restock_id] || today());
    if (!res.ok) { setMessage(Object.values(res.errors || {})[0] || res.error); return; }
    setMessage(`${r.supplier_name}: delivery recorded.`);
    reload();
  }

  async function remove(id) {
    await deleteRestock(id);
    reload();
  }

  return (
    <div className="card card__pad card--restocks">
      <div className="card-h">
        <CardTitle icon="box" sub="Record when each restock was ordered and when it arrived.">
          Restock Deliveries
        </CardTitle>
      </div>

      <div className="form-grid form-grid--3">
        <Field label="Supplier" error={errors.supplier_name}>
          <ComboBox value={form.supplier_name} onChange={v => set('supplier_name', v)}
                    options={suppliers} placeholder="Choose a supplier" newLabel="new supplier" />
        </Field>
        <Field label="Ordered on" error={errors.ordered_on}>
          <input type="date" value={form.ordered_on} max={today()}
                 className={errors.ordered_on ? 'is-err' : ''}
                 onChange={e => set('ordered_on', e.target.value)} />
        </Field>
        <Field label="Delivered on" error={errors.delivered_on}>
          <input type="date" value={form.delivered_on} max={today()}
                 className={errors.delivered_on ? 'is-err' : ''}
                 onChange={e => set('delivered_on', e.target.value)} />
        </Field>
        <div className="col-2">
          <Field label="Note (optional)">
            <input type="text" value={form.note} placeholder="e.g. Jackets and polo shirts"
                   onChange={e => set('note', e.target.value)} />
          </Field>
        </div>
      </div>

      <div className="btn-row form-actions">
        <button className="btn btn--ink" onClick={save}><Icon name="box" size={15} /> Record Restock</button>
        {message && <span className="ok-text" style={{ fontSize: 12.5 }}><Icon name="check" size={14} />{message}</span>}
      </div>

      {open.length > 0 && (
        <div style={{ marginTop: 16 }}>
          <div className="list-h">On the way <span className="list-h__n">{num(open.length)}</span></div>
          <ul className="date-list" style={{ maxHeight: 220 }}>
            {open.map(r => (
              <li key={r.restock_id} className="restock-open">
                <span><b>{r.supplier_name}</b> · ordered {usDate(r.ordered_on)}{r.note ? ` · ${r.note}` : ''}</span>
                <span className="restock-open__act">
                  <input type="date" value={arrival[r.restock_id] || today()} min={r.ordered_on} max={today()}
                         onChange={e => setArrival(a => ({ ...a, [r.restock_id]: e.target.value }))} />
                  <button className="btn btn--ghost btn--sm" onClick={() => arrived(r)}>Arrived</button>
                </span>
              </li>
            ))}
          </ul>
        </div>
      )}

      {summary.length > 0 && (
        <details className="collapse" style={{ marginTop: 16 }}>
          <summary>
            <span className="section-h">Lead times by supplier</span>
            <span className="hint">{num(summary.filter(s => s.in_use).length)} measured · {num(restocks.length)} restocks recorded</span>
          </summary>
          <div style={{ marginTop: 12 }}>
            <DataTable
              columns={[
                { key: 'supplier_name', label: 'Supplier', strong: true, truncate: true, width: '34%' },
                { key: 'deliveries', label: 'Deliveries', num: true, width: '13%' },
                { key: 'median_days', label: 'Median days', num: true, width: '15%',
                  render: (v, s) => v == null ? <span className="muted">—</span>
                    : <>{v}<span className="muted"> ({s.min_days}–{s.max_days})</span></> },
                { key: 'lead_time_now', label: 'Used now', num: true, width: '13%',
                  render: v => v == null ? <span className="muted">—</span> : `${v} d` },
                { key: 'in_use', label: '', width: '25%',
                  render: (v, s) => v
                    ? <span className="tag tag--ok">measured</span>
                    : <span className="hint">{minDeliveries - s.deliveries} more deliver{minDeliveries - s.deliveries === 1 ? 'y' : 'ies'} needed</span> },
              ]}
              data={summary.map(s => ({ ...s, rowKey: `ls${s.supplier_name}` }))}
              pageSize={10} minWidth={620}
            />
            <ul className="date-list" style={{ marginTop: 12 }}>
              {restocks.filter(r => r.delivered_on).slice(0, 30).map(r => (
                <li key={r.restock_id} className="restock-open">
                  <span>
                    <b>{r.supplier_name}</b> · {usDate(r.ordered_on)} → {usDate(r.delivered_on)}
                    <span className="muted"> ({r.days} days)</span>
                  </span>
                  <button className="btn btn--ghost btn--sm" onClick={() => remove(r.restock_id)}
                          title="Remove a restock recorded by mistake">Remove</button>
                </li>
              ))}
            </ul>
          </div>
        </details>
      )}
    </div>
  );
}

/* -------------------------- Store Closure / Suspension · Flag an Event */

function ClosureAndEventCards({ onSaved, reloadKey }) {
  const [closureDate, setClosureDate] = useState(today());
  const [closureReason, setClosureReason] = useState('');
  const [event, setEvent] = useState({ calendar_date: today(), event_name: '', event_description: '' });
  const [errors, setErrors] = useState({});
  const [note, setNote] = useState(null);
  const [editing, setEditing] = useState(false);
  const closeEditor = useCallback(() => setEditing(false), []);

  const { data: closed } = useData(getClosedDates, [reloadKey], []);
  const { data: events } = useData(getEventLog, [reloadKey], []);
  // Names already on the school calendar or flagged before, offered as the
  // label is typed so the same event is spelled the same way every year. A
  // new name is still allowed.
  const { data: eventLabels } = useData(getEventLabels, [reloadKey], []);

  const editButton = (
    <button type="button" className="btn btn--ghost btn--sm" onClick={() => setEditing(true)}
            title="Change or remove a closure or an event, upcoming or previous">
      <Icon name="cal" size={13} /> Edit dates
    </button>
  );

  async function toggleClosed(isClosed) {
    const result = await setStoreClosed(closureDate, isClosed, closureReason);
    if (!result.ok) { setErrors(result.errors || { calendar_date: result.error }); return; }
    setErrors({});
    setNote(`${closureDate} marked ${isClosed ? 'CLOSED' : 'open'}`
      + (closureReason.trim() ? ` — ${closureReason.trim()}` : '.'));
    setClosureReason('');
    onSaved();
  }

  async function submitEvent() {
    const result = await addEvent(event);
    if (!result.ok) { setErrors(result.errors); return; }
    setErrors({});
    setNote(`Event "${result.event.event_name}" flagged on ${usDate(result.event.calendar_date)}.`);
    setEvent({ calendar_date: event.calendar_date, event_name: '', event_description: '' });
    onSaved();
  }

  return (
    <>
      <div className="grid-2">
        <div className="card card__pad card--store-closure tone-crit">
          <div className="card-h">
            <CardTitle icon="calOff" sub="Days the store did not open.">Store Closure / Suspension</CardTitle>
            {editButton}
          </div>

          <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
            <Field label="Date" error={errors.calendar_date}>
              <input type="date" value={closureDate}
                     onChange={e => { setClosureDate(e.target.value); setNote(null); }} />
            </Field>

            {/* Closure_Log.reason has existed in the schema since the table was
                created but had no way in from the interface. Free text and
                optional — a closure is still recorded without one. */}
            <Field label="Reason for Store Closure">
              <input type="text" value={closureReason}
                     placeholder="Optional — e.g. University Holiday, Inventory Day, Typhoon"
                     onChange={e => { setClosureReason(e.target.value); setNote(null); }} />
            </Field>
          </div>

          <div className="btn-row form-actions">
            <button className="btn btn--crit-solid" onClick={() => toggleClosed(true)}>
              <Icon name="calOff" size={15} /> Mark closed
            </button>
            <button className="btn btn--ghost" onClick={() => toggleClosed(false)}>Mark open</button>
          </div>

          {/* A scrolling list rather than one comma-joined line: as running
              prose this wrapped into an unreadable paragraph that pushed the
              rest of the card off screen.

              Two records of a closure exist and BOTH are shown, tagged by
              origin (see /api/calendar/closed):
                calendar  the published academic calendar, plus whatever was
                          flagged through this card
                workbook  read out of the TBS spreadsheets, where each date's
                          header cell is coloured and the sheet's own legend
                          says what the colour means
              The workbook knows closures the term calendar cannot - most of
              them Sundays, which no academic calendar has an opinion about -
              so showing only the calendar under-reported closures by more
              than half. */}
          <div className="card-list">
            <div className="list-h">
              Flagged closed {closed.length > 0 && <span className="list-h__n">{num(closed.length)}</span>}
              {closed.length > 0 && <span className="list-h__note">newest first</span>}
            </div>
            {closed.length === 0 && <div className="empty empty--box empty--sm">No dates are flagged closed.</div>}
            {closed.length > 0 && (
              <ul className="date-list date-list--closures">
                {closed.map(c => (
                  <li key={c.calendar_date}>
                    <span className="closure__date">{usDate(c.calendar_date)}</span>
                    {c.reason && <span className="closure__reason">{c.reason}</span>}
                    <span className={`closure__src closure__src--${c.source}`}
                          title={c.source === 'workbook'
                            ? 'Read from the colour legend in the TBS spreadsheet'
                            : c.source === 'both'
                              ? 'Flagged in the calendar and in the spreadsheet'
                              : 'From the academic calendar or flagged here'}>
                      {c.source === 'both' ? 'both' : c.source}
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </div>

        <div className="card card__pad card--flag-event">
          <div className="card-h">
            <CardTitle icon="calPlus" sub="Busy days, such as fairs and festivities.">Flag an Event</CardTitle>
            {editButton}
          </div>

          <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
            <Field label="Date" error={errors.calendar_date}>
              <input type="date" value={event.calendar_date}
                     onChange={e => setEvent(v => ({ ...v, calendar_date: e.target.value }))} />
            </Field>
            <Field label="Label" error={errors.event_name}>
              <ComboBox value={event.event_name} options={eventLabels ?? []} placeholder="e.g. Paskuhan Festivities"
                        invalid={!!errors.event_name} newLabel="new event"
                        onChange={v => { setEvent(x => ({ ...x, event_name: v })); setErrors(x => ({ ...x, event_name: undefined })); }} />
            </Field>
            <Field label="Description">
              <input type="text" value={event.event_description} placeholder="Optional"
                     onChange={e => setEvent(v => ({ ...v, event_description: e.target.value }))} />
            </Field>
          </div>

          <div className="btn-row form-actions">
            <button className="btn btn--ink" onClick={submitEvent}><Icon name="calPlus" size={15} /> Flag event</button>
          </div>

          <div className="card-list">
            <div className="list-h">
              Recently flagged {events.length > 0 && <span className="list-h__n">{num(events.length)}</span>}
            </div>
            {events.length === 0 ? (
              <div className="empty empty--box empty--sm">No events flagged yet.</div>
            ) : (
              <ul className="date-list date-list--closures date-list--events">
                {events.slice(0, 6).map(e => (
                  <li key={e.local_id ?? e.event_id}>
                    <span className="closure__date">{usDate(e.calendar_date)}</span>
                    <span className="closure__reason">{e.event_name}</span>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </div>
      </div>
      {note && <div className="ok-text" style={{ fontSize: 12.5 }}><Icon name="check" size={14} />{note}</div>}
      {editing && (
        <EditCalendarModal onClose={closeEditor} closed={closed} events={events} onSaved={onSaved} />
      )}
    </>
  );
}

/* ------------------------------------------------ Edit upcoming dates */

/** Today in the store's own time. today() above is UTC, which in Manila is
 *  still yesterday until 8 a.m. - and this decides what counts as upcoming,
 *  the same rule the backend applies with its local date. */
function localToday() {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}

/** An upcoming date can only move forward of today; a previous one is a
 *  correction to the record, so it stays on or before today. */
function dateBounds(past) {
  return past ? { max: localToday() } : { min: localToday() };
}

/** The store's closures and events, as the same compact list the Flagged
 *  closed card shows, with each row editable in place: Edit opens the row
 *  for a new date and reason (or label), Delete asks once and removes it.
 *
 *  Two tabs. Upcoming: what the school calendar may still shift, soonest
 *  first. Previous: corrections to the record, newest first, with a month
 *  filter - there are well over a hundred past closures. A closure read only
 *  from the tally workbook is shown there but cannot be changed here: the
 *  pipeline reads it back from the workbook on every run, so the workbook is
 *  where it is fixed.
 *
 *  Each row saves on its own, so one bad date never blocks the others.
 *  Mounted only while open, so every opening starts clean. */
function EditCalendarModal({ onClose, closed, events, onSaved }) {
  const [done, setDone] = useState(null);
  const [tab, setTab] = useState('upcoming');          // upcoming | previous
  const [month, setMonth] = useState('all');           // 'YYYY-MM' | all, Previous only

  const now = localToday();
  const past = tab === 'previous';
  const inTab = d => (past ? d < now : d >= now);
  const inMonth = d => !past || month === 'all' || d.startsWith(month);
  const order = (a, b) => (past ? b.localeCompare(a) : a.localeCompare(b));

  const count = {
    upcoming: closed.filter(c => c.calendar_date >= now && c.source !== 'workbook').length
      + events.filter(e => e.calendar_date >= now).length,
    previous: closed.filter(c => c.calendar_date < now).length
      + events.filter(e => e.calendar_date < now).length,
  };
  const months = [...new Set([...closed, ...events]
    .map(x => x.calendar_date)
    .filter(d => d < now)
    .map(d => d.slice(0, 7)))].sort((a, b) => b.localeCompare(a));

  const closures = closed
    .filter(c => inTab(c.calendar_date) && inMonth(c.calendar_date) && (past || c.source !== 'workbook'))
    .sort((a, b) => order(a.calendar_date, b.calendar_date));
  const shownEvents = events
    .filter(e => inTab(e.calendar_date) && inMonth(e.calendar_date))
    .sort((a, b) => order(a.calendar_date, b.calendar_date));

  function saved(message) {
    setDone(message);
    onSaved();
  }

  function switchTab(next) {
    setTab(next);
    setDone(null);
  }

  return (
    <Modal open onClose={onClose} width={780} title="Edit Dates"
           subtitle="Change or remove a store closure or an event - upcoming ones when the school calendar shifts, previous ones to correct the record.">
      <div className="modal-grow">
        <div className="edit-dates">
          <div className="edit-dates__bar">
            <div className="edit-dates__tabs" role="tablist" aria-label="Which dates">
              <ActiveThumb />
              {[['upcoming', 'Upcoming'], ['previous', 'Previous']].map(([key, label]) => (
                <button key={key} type="button" role="tab" aria-selected={tab === key}
                        className={'edit-dates__tab' + (tab === key ? ' is-active' : '')}
                        onClick={() => switchTab(key)}>
                  {label} <span className="edit-dates__count">{num(count[key])}</span>
                </button>
              ))}
            </div>
            {past && (
              <label className="hint edit-dates__month">
                Month
                <select className="inline-select" value={month} onChange={e => setMonth(e.target.value)}>
                  <option value="all">All months</option>
                  {months.map(m => <option key={m} value={m}>{longMonth(m)}</option>)}
                </select>
              </label>
            )}
          </div>

          {past && (
            <div className="notice notice--info edit-dates__note">
              A change to a past date changes the history the forecasts learn from. It takes effect at
              the next update.
            </div>
          )}
          {done && <div className="ok-text" style={{ fontSize: 12.5 }}><Icon name="check" size={14} />{done}</div>}

          <div className="section-h edit-dates__h">
            <Icon name="calOff" size={14} /> Store closures
            <span className="hint">{closures.length} {past ? 'previous · newest first' : 'upcoming · soonest first'}</span>
          </div>
          {closures.length === 0
            ? <div className="hint">{past ? 'No previous closures in this month.' : 'No upcoming closures.'}</div>
            : (
              <ul className="date-list date-list--closures date-list--edit">
                {closures.map(c => <ClosureItem key={c.calendar_date} closure={c} past={past} onSaved={saved} />)}
              </ul>
            )}

          <div className="section-h edit-dates__h">
            <Icon name="calPlus" size={14} /> Events
            <span className="hint">{shownEvents.length} {past ? 'previous · newest first' : 'upcoming · soonest first'}</span>
          </div>
          {shownEvents.length === 0
            ? <div className="hint">{past ? 'No previous events in this month.' : 'No upcoming events.'}</div>
            : (
              <ul className="date-list date-list--closures date-list--edit">
                {shownEvents.map(e => <EventItem key={e.event_id} event={e} past={past} onSaved={saved} />)}
              </ul>
            )}
        </div>
      </div>
    </Modal>
  );
}

/** Edit / Delete, or the two buttons that confirm a delete. */
function RowActions({ mode, setMode, onDelete, busy, deleteLabel }) {
  if (mode === 'confirm') {
    return (
      <span className="edit-dates__actions">
        <span className="edit-dates__ask">{deleteLabel}</span>
        <button type="button" className="btn btn--crit btn--sm" disabled={busy} onClick={onDelete}>
          {busy ? 'Deleting…' : 'Delete'}
        </button>
        <button type="button" className="btn btn--ghost btn--sm" onClick={() => setMode('view')}>Keep</button>
      </span>
    );
  }
  return (
    <span className="edit-dates__actions">
      <button type="button" className="linkish" onClick={() => setMode('edit')}>Edit</button>
      <button type="button" className="linkish linkish--crit" onClick={() => setMode('confirm')}>Delete</button>
    </span>
  );
}

function ClosureItem({ closure, past, onSaved }) {
  const [mode, setMode] = useState('view');          // view | edit | confirm
  const [day, setDay] = useState(closure.calendar_date);
  const [reason, setReason] = useState(closure.reason || '');
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);
  const changed = day !== closure.calendar_date || reason.trim() !== (closure.reason || '');

  function cancel() {
    setMode('view');
    setDay(closure.calendar_date);
    setReason(closure.reason || '');
    setError(null);
  }

  async function save() {
    setBusy(true);
    const r = await editClosure(closure.calendar_date, { calendar_date: day, reason });
    setBusy(false);
    if (!r.ok) { setError(r.errors?.calendar_date || r.error || 'Could not save.'); return; }
    setError(null);
    setMode('view');
    onSaved(day === closure.calendar_date
      ? `Closure on ${usDate(day)} updated.`
      : `Closure moved from ${usDate(closure.calendar_date)} to ${usDate(day)}.`);
  }

  // A closure is a day marked shut, not a row of its own: removing it marks
  // the day open again (Closure_Log replays that over the published calendar).
  async function remove() {
    setBusy(true);
    const r = await setStoreClosed(closure.calendar_date, false, 'Closure removed');
    setBusy(false);
    if (!r.ok) { setError(r.errors?.calendar_date || r.error || 'Could not delete.'); setMode('view'); return; }
    onSaved(`Closure on ${usDate(closure.calendar_date)} removed - the store is open that day.`);
  }

  if (mode === 'edit') {
    return (
      <li className="is-editing">
        <input type="date" value={day} aria-label="Closure date" {...dateBounds(past)}
               onChange={e => { setDay(e.target.value); setError(null); }} />
        <input type="text" value={reason} placeholder="Reason (optional)" aria-label="Reason"
               onChange={e => setReason(e.target.value)} />
        <span className="edit-dates__actions">
          <button type="button" className="btn btn--ink btn--sm" disabled={!changed || busy} onClick={save}>
            {busy ? 'Saving…' : 'Save'}
          </button>
          <button type="button" className="btn btn--ghost btn--sm" onClick={cancel}>Cancel</button>
        </span>
        {error && <span className="field__err edit-dates__err">{error}</span>}
      </li>
    );
  }

  const fromWorkbookOnly = closure.source === 'workbook';
  return (
    <li>
      <span className="closure__date">{usDate(closure.calendar_date)}</span>
      <span className="closure__reason">{closure.reason || 'No reason given'}</span>
      <span className={`closure__src closure__src--${closure.source}`}
            title={fromWorkbookOnly ? 'Read from the tally workbook - change it there; every update reads it back'
              : closure.source === 'both' ? 'In the calendar and the tally workbook - a change here updates the calendar record'
                : 'From the academic calendar or flagged here'}>
        {closure.source}
      </span>
      {fromWorkbookOnly
        ? <span className="edit-dates__actions hint">Change in the workbook</span>
        : <RowActions mode={mode} setMode={setMode} onDelete={remove} busy={busy}
                      deleteLabel="Open the store this day?" />}
      {error && <span className="field__err edit-dates__err">{error}</span>}
    </li>
  );
}

function EventItem({ event, past, onSaved }) {
  const blank = {
    calendar_date: event.calendar_date,
    event_name: event.event_name || '',
    event_description: event.event_description || '',
  };
  const [mode, setMode] = useState('view');          // view | edit | confirm
  const [form, setForm] = useState(blank);
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);
  const changed = form.calendar_date !== event.calendar_date
    || form.event_name.trim() !== (event.event_name || '')
    || form.event_description.trim() !== (event.event_description || '');
  const set = (k, v) => { setForm(f => ({ ...f, [k]: v })); setError(null); };

  function cancel() {
    setMode('view');
    setForm(blank);
    setError(null);
  }

  async function save() {
    setBusy(true);
    const r = await editEvent(event.event_id, form);
    setBusy(false);
    if (!r.ok) {
      setError(r.errors?.calendar_date || r.errors?.event_name || r.error || 'Could not save.');
      return;
    }
    setError(null);
    setMode('view');
    onSaved(form.calendar_date === event.calendar_date
      ? `“${form.event_name.trim()}” updated.`
      : `“${form.event_name.trim()}” moved from ${usDate(event.calendar_date)} to ${usDate(form.calendar_date)}.`);
  }

  async function remove() {
    setBusy(true);
    const r = await deleteEvent(event.event_id);
    setBusy(false);
    if (!r.ok) { setError(r.error || 'Could not delete.'); setMode('view'); return; }
    onSaved(`“${event.event_name}” on ${usDate(event.calendar_date)} deleted.`);
  }

  if (mode === 'edit') {
    return (
      <li className="is-editing">
        <input type="date" value={form.calendar_date} aria-label="Event date" {...dateBounds(past)}
               onChange={e => set('calendar_date', e.target.value)} />
        <input type="text" value={form.event_name} placeholder="Label" aria-label="Label"
               onChange={e => set('event_name', e.target.value)} />
        <input type="text" value={form.event_description} placeholder="Description (optional)"
               aria-label="Description" onChange={e => set('event_description', e.target.value)} />
        <span className="edit-dates__actions">
          <button type="button" className="btn btn--ink btn--sm" disabled={!changed || busy} onClick={save}>
            {busy ? 'Saving…' : 'Save'}
          </button>
          <button type="button" className="btn btn--ghost btn--sm" onClick={cancel}>Cancel</button>
        </span>
        {error && <span className="field__err edit-dates__err">{error}</span>}
      </li>
    );
  }

  return (
    <li>
      <span className="closure__date">{usDate(event.calendar_date)}</span>
      <span className="closure__reason">
        <b className="edit-dates__label">{event.event_name}</b>
        {event.event_description && <> · {event.event_description}</>}
      </span>
      <RowActions mode={mode} setMode={setMode} onDelete={remove} busy={busy}
                  deleteLabel="Delete this event?" />
      {error && <span className="field__err edit-dates__err">{error}</span>}
    </li>
  );
}

/* --------------------------------------------------- Edit tally entries */

/** How many of the latest entries the editor lists before a day is picked. */
const RECENT_EDITABLE = 50;

/** The Transaction Type choice a saved entry was made with ("SALE:bulk"). */
function kindOf(entry) {
  const t = entry.transaction_type;
  return t === 'SALE' && ORDER_LABEL[entry.order_type] ? `SALE:${entry.order_type}` : t;
}

/** The latest tally entries, or one day's, each editable in place the way
 *  Edit Dates edits a closure: Edit opens the row for a new date, type and
 *  quantity, Delete asks once. The item itself is not changed here - a wrong
 *  item is removed and recorded again. Rows loaded from the tally workbook
 *  are editable too: the backend keeps the change so the pipeline re-applies
 *  it after reloading the workbook (scripts/tally_corrections.py). Mounted
 *  only while open. */
function EditTallyModal({ onClose, onSaved }) {
  const [date, setDate] = useState('');               // '' = the most recent entries
  const [own, setOwn] = useState(0);
  const [done, setDone] = useState(null);
  // The search box. Without a day picked it searches every entry on the
  // server (the latest RECENT_EDITABLE that match), so an older entry can be
  // found without knowing its date; with a day picked it narrows that day's
  // list, which is already here in full.
  const [q, setQ] = useState('');
  const [search, setSearch] = useState('');           // q, once typing pauses
  useEffect(() => {
    const t = setTimeout(() => setSearch(q.trim()), 250);
    return () => clearTimeout(t);
  }, [q]);
  const { data: loaded, loading } = useData(
    () => (date ? getEntriesByDate(date) : getRecentEntries(RECENT_EDITABLE, search)),
    [date, own, date ? '' : search], []);
  const needle = search.toLowerCase();
  const entries = date && needle
    ? loaded.filter(e => `${e.item_name} ${e.supplier_name ?? ''}`.toLowerCase().includes(needle))
    : loaded;
  const total = entries.reduce((s, e) => s + e.quantity_sold, 0);
  let empty = date ? `No entries recorded on ${usDate(date)}.` : 'No entries recorded yet.';
  if (search) empty = date ? `No entry on ${usDate(date)} matches “${search}”.` : `No entry matches “${search}”.`;

  function saved(message) {
    setDone(message);
    setOwn(k => k + 1);
    onSaved();
  }

  return (
    <Modal open onClose={onClose} width={780} title="Edit Tally Entries"
           subtitle="Correct the date, type or quantity of an entry, or remove one recorded by mistake.">
      <div className="modal-grow">
        <div className="edit-dates">
          <div className="edit-dates__bar">
            <label className="hint edit-dates__month">
              {date ? 'Entries on' : 'Recent entries · or pick a day'}
              <input type="date" className="edit-tally__date" value={date} max={today()}
                     onChange={e => { setDate(e.target.value); setDone(null); }} />
              {date && (
                <button type="button" className="linkish" onClick={() => { setDate(''); setDone(null); }}>
                  Show recent
                </button>
              )}
            </label>
            <span className="hint">
              {date ? '' : 'Latest '}
              {entries.length} entr{entries.length === 1 ? 'y' : 'ies'}{search ? ' found' : ''} · {num(total)} units
            </span>
          </div>

          <div className="edit-tally__search">
            <Icon name="search" size={15} />
            <input type="search" value={q} onChange={e => setQ(e.target.value)}
                   placeholder={date ? `Search entries on ${usDate(date)} by item or supplier…`
                                     : 'Search all entries by item or supplier…'}
                   aria-label="Search tally entries" />
          </div>

          <div className="notice notice--info edit-dates__note">
            A change reaches the forecasts at the next update.
          </div>
          {done && <div className="ok-text" style={{ fontSize: 12.5 }}><Icon name="check" size={14} />{done}</div>}

          {loading ? <Loading /> : entries.length === 0
            ? <div className="hint">{empty}</div>
            : (
              <ul className="date-list date-list--closures date-list--edit">
                {entries.map(e => <TallyItem key={entryKey(e)} entry={e} onSaved={saved} showDate={!date} />)}
              </ul>
            )}
        </div>
      </div>
    </Modal>
  );
}

function TallyItem({ entry, onSaved, showDate }) {
  const blank = {
    calendar_date: entry.calendar_date,
    kind: kindOf(entry),
    quantity_sold: String(entry.quantity_sold),
  };
  const [mode, setMode] = useState('view');          // view | edit | confirm
  const [form, setForm] = useState(blank);
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);
  const changed = form.calendar_date !== blank.calendar_date || form.kind !== blank.kind
    || Number(form.quantity_sold) !== entry.quantity_sold;
  const set = (k, v) => { setForm(f => ({ ...f, [k]: v })); setError(null); };

  function cancel() {
    setMode('view');
    setForm(blank);
    setError(null);
  }

  async function save() {
    const [transaction_type, order_type] = form.kind.split(':');
    setBusy(true);
    const r = await editEntry(entry.sale_id, {
      calendar_date: form.calendar_date, quantity_sold: form.quantity_sold, transaction_type, order_type,
    }, { calendar_date: entry.calendar_date, quantity_sold: entry.quantity_sold });
    setBusy(false);
    if (!r.ok) {
      const e = r.errors || {};
      setError(e.calendar_date || e.quantity_sold || e.transaction_type || e.order_type || r.error || 'Could not save.');
      return;
    }
    setError(null);
    setMode('view');
    onSaved(form.calendar_date === entry.calendar_date
      ? `${entry.item_name} updated.`
      : `${entry.item_name} moved from ${usDate(entry.calendar_date)} to ${usDate(form.calendar_date)}.`);
  }

  async function remove() {
    setBusy(true);
    const r = await deleteEntry(entry.sale_id);
    setBusy(false);
    if (!r.ok) { setError(r.error || 'Could not delete.'); setMode('view'); return; }
    onSaved(`${num(entry.quantity_sold)} × ${entry.item_name} on ${usDate(entry.calendar_date)} deleted.`);
  }

  if (mode === 'edit') {
    return (
      <li className="is-editing">
        <span className="edit-dates__label edit-tally__item" title={entry.item_name}>{entry.item_name}</span>
        <input type="date" value={form.calendar_date} max={today()} aria-label="Date"
               onChange={e => set('calendar_date', e.target.value)} />
        <select value={form.kind} aria-label="Transaction type" onChange={e => set('kind', e.target.value)}>
          {ENTRY_KINDS.map(k => <option key={k.value} value={k.value}>{k.label}</option>)}
        </select>
        <input type="number" min="1" step="1" value={form.quantity_sold} aria-label="Quantity"
               className="edit-tally__qty" onChange={e => set('quantity_sold', e.target.value)} />
        <span className="edit-dates__actions">
          <button type="button" className="btn btn--ink btn--sm" disabled={!changed || busy} onClick={save}>
            {busy ? 'Saving…' : 'Save'}
          </button>
          <button type="button" className="btn btn--ghost btn--sm" onClick={cancel}>Cancel</button>
        </span>
        {error && <span className="field__err edit-dates__err">{error}</span>}
      </li>
    );
  }

  const label = `${num(entry.quantity_sold)} × ${entry.item_name}`;
  return (
    <li className="edit-tally__row">
      {showDate && <span className="closure__date">{usDate(entry.calendar_date)}</span>}
      <b className="edit-dates__label edit-tally__name" title={label}>{label}</b>
      {TYPE_CELL(entry.transaction_type, entry)}
      <RowActions mode={mode} setMode={setMode} onDelete={remove} busy={busy}
                  deleteLabel="Delete this entry?" />
      {error && <span className="field__err edit-dates__err">{error}</span>}
    </li>
  );
}

/* ------------------------------------------------------- Entries by Date */

function entryKey(e) {
  return e.local_id ? `l${e.local_id}` : `s${e.sale_id}`;
}

const TYPE_CELL = (v, row) => (
  <span className={`tag tag--type tag--${TYPE_TONE[String(v ?? '').toUpperCase()] || 'info'}`}>
    {typeLabel(v, row?.order_type)}
  </span>
);

/** Shared by the Recent Entries block inside Sales Tally. Lifted to
 *  module scope when that block moved into the form card, so the table shape
 *  is defined once. */
const RECENT_COLUMNS = [
  { key: 'calendar_date', label: 'Date', width: '14%', render: usDate },
  { key: 'item_name',     label: 'Item', strong: true, truncate: true, width: '26%' },
  { key: 'quantity_sold', label: 'Qty', num: true, strong: true, width: '8%' },
  { key: 'entry_price_php', label: 'Price', num: true, width: '9%',
    render: v => (v != null ? pesoExact(v) : <span className="muted" title="The item's listed price">Listed</span>) },
  { key: 'supplier_name', label: 'Supplier', truncate: true, width: '16%' },
  { key: 'transaction_type', label: 'Type', width: '16%', render: TYPE_CELL },
  {
    key: 'is_local', label: 'Origin', width: '11%',
    render: v => v ? <span className="badge-local">this session</span> : <span className="muted">tallied</span>,
  },
];

function EntriesByDate({ reloadKey }) {
  const [date, setDate] = useState(today());
  const { data: entries, loading } = useData(() => getEntriesByDate(date), [date, reloadKey], []);
  const total = entries.reduce((s, e) => s + e.quantity_sold, 0);

  const columns = [
    { key: 'item_name',        label: 'Item', strong: true, truncate: true, width: '46%' },
    { key: 'supplier_name',    label: 'Supplier', truncate: true, width: '28%' },
    { key: 'transaction_type', label: 'Type', width: '16%', render: TYPE_CELL },
    { key: 'quantity_sold',    label: 'Qty', num: true, strong: true, width: '10%' },
  ];
  const rows = entries.map(e => ({ ...e, rowKey: entryKey(e) }));

  return (
    <div className="card card__pad card--entries-by-date">
      <div className="card-h">
        <CardTitle icon="cal"
                   sub={!loading && entries.length > 0
                     ? `${entries.length} entr${entries.length === 1 ? 'y' : 'ies'} · ${num(total)} units on ${usDate(date)}`
                     : 'Everything tallied on the day you pick.'}>
          Entries by Date
        </CardTitle>
        <div className="field" style={{ flexDirection: 'row', alignItems: 'center' }}>
          <input type="date" value={date} onChange={e => setDate(e.target.value)} />
        </div>
      </div>
      {loading ? <Loading /> : entries.length === 0 ? (
        <div className="empty empty--box">
          <Icon name="cal" size={20} />
          <span>No entries recorded on {usDate(date)}.</span>
        </div>
      ) : (
        <DataTable columns={columns} data={rows} pageSize={10} minWidth={480} />
      )}
    </div>
  );
}


/* ------------------------------------------------------------- staleness */

/** "The numbers on the dashboard are older than what you have typed in."
 *
 *  Everything this screen writes - a tally entry, a flagged event, a store
 *  closure - is in ustore.db the instant it is saved, and the Recent Entries
 *  table below reflects it immediately. The ANALYTICS do not: fsn_class,
 *  Result_Forecast and Result_Prescriptive are only recomputed by a pipeline
 *  run, so without this banner the Reorder Alerts screen will happily show
 *  reorder points computed before a fortnight of tallying, with nothing on
 *  screen saying so.
 *
 *  Deliberately only shown when there is something concrete to point at
 *  (`stale` is false when the pending counts are all zero), so it does not
 *  become a permanent decoration people learn to ignore. */
/** The published school calendar (enrollment, exam weeks, breaks -
 *  calendar_ranges.csv) only runs so far ahead. The calendar the tally saves
 *  into extends itself (scripts/calendar_extent.py), so entries after that
 *  day still save; what the system stops knowing is when the store is shut
 *  or busy. So from CALENDAR_WARN_DAYS before it, and after it, this asks
 *  staff to record those days themselves - which the cards below do. */
const CALENDAR_WARN_DAYS = 120;

/** Closing the banner is remembered in this browser for this calendar end
 *  date and this side of it: it comes back when a new calendar is loaded,
 *  and once the date has passed, since "ended" is the more urgent message. */
const CALENDAR_DISMISS_KEY = 'tally.calendarBannerClosed';

function readDismissed() {
  try { return localStorage.getItem(CALENDAR_DISMISS_KEY); } catch { return null; }
}

function CalendarEndBanner({ meta, goTo }) {
  const [dismissed, setDismissed] = useState(readDismissed);
  const end = meta?.academic_calendar_end;
  if (!end) return null;
  const daysLeft = Math.round((new Date(`${end}T00:00:00`) - new Date(`${today()}T00:00:00`)) / 86400000);
  if (daysLeft > CALENDAR_WARN_DAYS) return null;
  const key = `${end}:${daysLeft >= 0 ? 'ahead' : 'ended'}`;
  if (dismissed === key) return null;

  function close() {
    setDismissed(key);
    try { localStorage.setItem(CALENDAR_DISMISS_KEY, key); } catch { /* hidden until reload */ }
  }

  return (
    <Banner tone="info" icon="cal" onClose={close}
            title={daysLeft >= 0
              ? `The school calendar is loaded up to ${usDate(end)} — ${daysLeft} day${daysLeft === 1 ? '' : 's'} from now.`
              : `The school calendar ended on ${usDate(end)}.`}>
      Tallies after that date still save. From then on the system does not know the school&apos;s
      holidays, breaks or exam weeks, so record them yourself: mark each closing day and holiday
      in <TabLink to="calendar" goTo={goTo}>Store Closure / Suspension</TabLink>, flag busy days
      in <TabLink to="calendar" goTo={goTo}>Flag an Event</TabLink>, and keep doing
      the <TabLink to="stock" goTo={goTo}>Monthly Inventory Count</TabLink>.
    </Banner>
  );
}

/** Closing the update banner is remembered in this browser for what it said:
 *  the latest run, whether one is running or failed, and what is waiting. It
 *  comes back as soon as any of that changes - another run, or a new entry. */
const STALENESS_DISMISS_KEY = 'tally.stalenessBannerClosed';

function readStalenessDismissed() {
  try { return localStorage.getItem(STALENESS_DISMISS_KEY); } catch { return null; }
}

/** A notice with a title that stays, an explanation under it that folds away
 *  (the arrow beside the X), and an X that closes it - the banners at the top
 *  of the screen and the update's failed / skipped boxes. The title is plain
 *  content, not the toggle, so it can hold a link to another tab. */
function Banner({ tone, icon, title, onClose, style, children }) {
  const [open, setOpen] = useState(true);
  const bodyId = useId();
  return (
    <div className={`notice notice--${tone} notice--closable tally-banner`} style={style}>
      <div className="tally-banner__head">
        <Icon name={icon} size={16} />
        <b>{title}</b>
      </div>
      <button type="button" className="tally-banner__toggle" onClick={() => setOpen(o => !o)}
              aria-expanded={open} aria-controls={bodyId}
              aria-label={open ? 'Hide the details' : 'Show the details'}
              title={open ? 'Hide the details' : 'Show the details'}>
        <span className={`tally-banner__chev${open ? ' is-open' : ''}`}><Icon name="chevron" size={14} /></span>
      </button>
      <button type="button" className="notice__close" onClick={onClose} aria-label="Close this notice"
              title="Close">
        <Icon name="close" size={14} />
      </button>
      <div id={bodyId} className="tally-banner__body" hidden={!open}>{children}</div>
    </div>
  );
}

const NAMES_DISMISS_KEY = 'tally.namesBannerClosed';

/** Points the other tabs at Names to review, which sits folded on the Stock
 *  tab. Closing it holds until the number of names to settle changes. */
function NamesBanner({ review, goTo }) {
  const [dismissed, setDismissed] = useState(() => {
    try { return localStorage.getItem(NAMES_DISMISS_KEY); } catch { return null; }
  });
  const n = review?.names?.length ?? 0;
  const key = String(n);
  if (n === 0 || dismissed === key) return null;
  function close() {
    setDismissed(key);
    try { localStorage.setItem(NAMES_DISMISS_KEY, key); } catch { /* hidden until reload */ }
  }
  return (
    <Banner tone="warn" icon="alert" onClose={close}
            title={`${num(n)} item name${n === 1 ? ' needs' : 's need'} review, please settle ${n === 1 ? 'it' : 'them'}`}>
      These names from the tally sheets or imported files are not in the item list yet, so their sales and
      counts are not tied to an item. Settle them under Names to review in
      the <TabLink to="stock" goTo={goTo}>Inventory tab</TabLink> to fix the issue.
    </Banner>
  );
}

function StalenessBanner({ staleness, goTo }) {
  const [dismissed, setDismissed] = useState(readStalenessDismissed);
  if (!staleness || !staleness.stale) return null;

  const { pending = {}, never_run: neverRun, running, interrupted, last_run: lastRun } = staleness;
  const parts = [
    [pending.tally_entries, 'tally entry', 'tally entries'],
    [pending.events, 'flagged event', 'flagged events'],
    [pending.closures, 'closure change', 'closure changes'],
    [pending.name_decisions, 'settled item name', 'settled item names'],
  ]
    .filter(([n]) => n > 0)
    .map(([n, one, many]) => `${num(n)} ${n === 1 ? one : many}`);

  const what = parts.length ? parts.join(', ').replace(/, ([^,]*)$/, ' and $1') : 'new records';

  const key = [staleness.latest_run_id ?? '', running ? 'running' : interrupted ?? 'stale', ...parts].join('|');
  if (dismissed === key) return null;
  function close() {
    setDismissed(key);
    try { localStorage.setItem(STALENESS_DISMISS_KEY, key); } catch { /* hidden until reload */ }
  }

  // A run that was stopped or failed part-way is its own kind of stale: no new
  // data is waiting, but the tables are half-rebuilt (step3 may have rewritten
  // fsn_class with step5 never reaching Result_Prescriptive). Say that rather
  // than reporting a pending count of nothing.
  if (interrupted && !running) {
    return (
      <Banner tone="warn" icon="alert" onClose={close}
              title={`The last update ${interrupted === 'cancelled' ? 'was stopped' : 'failed'}, please re-run it`}>
        Some steps completed and some did not, so FSN classes, forecasts and reorder points may not agree
        with each other or with the sales data. Run Analytics in
        the <TabLink to="update" goTo={goTo}>Update Analytics tab</TabLink> to fix the issue.
      </Banner>
    );
  }

  return (
    <Banner tone={running ? 'info' : 'warn'} icon={running ? 'clock' : 'alert'} onClose={close}
            title={running
              ? 'Dashboard is currently updating please wait for it to finish.'
              : <>Analytics are out of date please run it again on <TabLink to="update" goTo={goTo}>Update
                Analytics tab</TabLink> to refresh them.</>}>
      <div>
        {neverRun ? (
          <>
            {what} {parts.length === 1 && pending.tally_entries === 1 ? 'is' : 'are'} in the database, but no
            update has been run for it yet. FSN classes, forecasts and reorder points on the
            dashboard were not computed from this data.
          </>
        ) : (
          <>
            {what} recorded since the last completed run
            {lastRun?.finished_at ? <> on <span className="tnum">{usDateTime(lastRun.finished_at)}</span></> : null}.
            FSN classes, forecasts and reorder points do not include {parts.length > 1 ? 'them' : 'it'} yet.
          </>
        )}
      </div>
    </Banner>
  );
}

/* ---------------------------------------------------------------- backup */

const BACKUP_DISMISS_KEY = 'tally.backupBannerClosed';

/** "When did this database last get a copy off this computer?" */
function lastBackupText(status) {
  return status?.last_offsite
    ? <>The last copy in Google Drive is from <span className="tnum">{usDateTime(status.last_offsite)}</span>.</>
    : <>No copy of the database is in Google Drive yet.</>;
}

/** The reminder: shown on every other tab while a backup is due
 *  (backend/backup.py status). Closing it holds for the rest of the day. */
function BackupBanner({ status, goTo }) {
  const [dismissed, setDismissed] = useState(() => {
    try { return localStorage.getItem(BACKUP_DISMISS_KEY); } catch { return null; }
  });
  if (!status?.due) return null;
  const key = `${localIsoDate()}|${status.last_offsite ?? ''}`;
  if (dismissed === key) return null;
  function close() {
    setDismissed(key);
    try { localStorage.setItem(BACKUP_DISMISS_KEY, key); } catch { /* hidden until reload */ }
  }
  return (
    <Banner tone="warn" icon="db" onClose={close}
            title={<>The database is due a backup, please back it up on
              the <TabLink to="update" goTo={goTo}>Update Analytics tab</TabLink>.</>}>
      {lastBackupText(status)} Every sale, count and closure is kept in one file on this computer, so if
      this computer breaks or is lost, everything since the last copy goes with it.
    </Banner>
  );
}

/** Starts the browser's own download of `url`, saved as `name`. */
function startDownload(url, name) {
  const a = document.createElement('a');
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
}

/** "Back up the database": a checked copy of ustore.db, downloaded here and,
 *  when Google Drive for desktop is on the server's computer, saved in
 *  today's folder in Google Drive (My Drive / USTore Backups / YYYY-MM-DD),
 *  which the Drive app uploads. Without the Drive app, the card says where to
 *  put the download and asks staff to confirm it is there - the confirmation
 *  is what clears the reminder, since a download alone is still on this
 *  computer. Google Drive opens in a new tab either way. */
function BackupCard({ status, onChanged }) {
  const [working, setWorking] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [result, setResult] = useState(null);       // backUpNow's answer
  const [driveBlocked, setDriveBlocked] = useState(false);
  const [error, setError] = useState(null);

  const drive = status?.drive;
  const driveUrl = drive?.url || 'https://drive.google.com/drive/my-drive';
  const synced = result ? result.drive?.available && !result.drive?.error : drive?.available;

  async function backUp() {
    setError(null);
    setWorking(true);
    try {
      const res = await backUpNow();
      if (res.cancelled) { setError('Not backed up: the admin did not confirm the download.'); return; }
      if (!res.ok) { setError(res.error || 'The backup could not be made.'); return; }
      setResult(res);
      startDownload(backupDownloadUrl(res.token), res.file);
      // Opened after the copy is made, so it shows the new file. A browser may
      // block a tab that does not open straight from the click; the button
      // below opens it then.
      const tab = window.open(driveUrl, '_blank');
      if (tab) tab.opener = null;
      setDriveBlocked(!tab);
      onChanged?.();
    } catch (err) {
      setError(err.message || 'Could not reach the server.');
    } finally {
      setWorking(false);
    }
  }

  async function confirm() {
    setError(null);
    setConfirming(true);
    try {
      const res = await confirmBackupUploaded();
      if (!res.ok) { setError(res.error || 'Could not save that.'); return; }
      setResult(r => ({ ...r, confirmed: true }));
      onChanged?.();
    } catch (err) {
      setError(err.message || 'Could not reach the server.');
    } finally {
      setConfirming(false);
    }
  }

  const today = result?.today ?? localIsoDate();
  const openDrive = (
    <a className={`btn ${driveBlocked ? 'btn--gold' : 'btn--ghost'} btn--sm`} href={driveUrl}
       target="_blank" rel="noopener noreferrer">
      Open Google Drive <Icon name="arrow" size={13} />
    </a>
  );

  // Waiting for "Done" counts as due: the copy is still only on this computer.
  const due = result ? !synced && !result.confirmed : Boolean(status?.due);
  const lastOffsite = result?.status?.last_offsite ?? status?.last_offsite;

  return (
    <div className="card card__pad card--backup">
      <div className="run-hero">
        <span className={`run-hero__icon ${due ? 'tone-warn' : 'tone-ok'}`}><Icon name="db" size={26} /></span>
        <div className="run-hero__text">
          <div className="run-hero__title">
            Back up the{' '}
            <span className="nowrap">database<InfoTip label="Why back up" width={400}>
              <p>
                Every sale, count, closure and setting is kept in <b>one file</b> on this computer. If the
                computer breaks, is lost, or the file is damaged, everything since the last copy is gone.
              </p>
            </InfoTip></span>
          </div>
          <div className="hint">
            {drive?.available
              ? <>Each backup is saved in Google Drive, in <b>USTore Backups</b>. The server also does this by itself once a day.</>
              : <>Downloads a copy of the database for you to put in Google Drive, in <b>USTore Backups</b>.</>}
          </div>
        </div>
        {status && (
          <span className={`tag ${due ? 'tag--warn' : 'tag--ok'}`}>
            <Icon name={due ? 'alert' : 'check'} size={12} /> {due ? 'Backup due' : 'Up to date'}
          </span>
        )}
      </div>

      <dl className="backup-facts">
        <div>
          <dt>Last copy in Google Drive</dt>
          <dd className="tnum">{lastOffsite ? usDateTime(lastOffsite) : 'None yet'}</dd>
        </div>
        <div>
          <dt>Saved to</dt>
          <dd>Google Drive › USTore Backups</dd>
        </div>
        <div>
          <dt>Upload</dt>
          <dd>{drive?.available ? 'Automatic (Drive app)' : 'By hand'}</dd>
        </div>
      </dl>

      <div className="btn-row">
        <button className="btn btn--ink" onClick={backUp} disabled={working || confirming}>
          <Icon name="download" size={15} /> {working ? 'Backing up…' : 'Back up now'}
        </button>
        {!(result && !synced && !result.confirmed) && openDrive}
      </div>
      {error && <div className="field__err" style={{ marginTop: 10 }}>{error}</div>}

      {result && synced && (
        <div className="notice notice--ok backup-result">
          <b><Icon name="check" size={14} /> Backed up.</b> Saved in Google Drive
          under <b>USTore Backups › {result.drive.day}</b>; the Drive app uploads it by itself. A copy was
          also downloaded to this computer.
        </div>
      )}

      {result && !synced && !result.confirmed && (
        <div className="backup-steps">
          <div className="backup-steps__title">One more step: put the copy in Google Drive</div>
          {result.drive?.error && <div className="field__err">{result.drive.error}</div>}
          <ol>
            <li><span className="tnum">{result.file}</span> was downloaded to this computer (usually the
              Downloads folder).</li>
            <li>In Google Drive{driveBlocked ? '' : ', opened in a new tab'}, open the <b>USTore Backups</b> folder
              (make it the first time).</li>
            <li>In it, make a folder named <b className="tnum">{today}</b> and drag the file into it.</li>
            <li>When the upload finishes, click <b>Done</b>.</li>
          </ol>
          <div className="btn-row">
            {openDrive}
            <button className="btn btn--ink btn--sm" onClick={confirm} disabled={confirming}>
              <Icon name="check" size={14} /> {confirming ? 'Saving…' : 'Done'}
            </button>
          </div>
        </div>
      )}

      {result?.confirmed && (
        <div className="notice notice--ok backup-result">
          <b><Icon name="check" size={14} /> Backed up.</b> The reminder is off until tomorrow.
        </div>
      )}
    </div>
  );
}

/* -------------------------------------------------------------- pipeline */

/** 12.4 -> "12s", 754 -> "12m 34s". Steps that run past a minute (step0 on a
 *  full rawdata/ folder, step3 on a large Fact_Sales) need more than a bare
 *  seconds count to stay readable. */
function dur(seconds) {
  if (seconds == null) return null;
  const s = Math.round(seconds);
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, '0')}s`;
}

const STEP_TAG = {
  done:      { cls: 'tag--ok',   label: 'done' },
  // finished and wrote its results, but a check it reports fell short
  warning:   { cls: 'tag--warn', label: 'done, check' },
  error:     { cls: 'tag--crit', label: 'failed' },
  skipped:   { cls: 'tag--warn', label: 'skipped' },
  running:   { cls: 'tag--info', label: 'running' },
  cancelled: { cls: 'tag--warn', label: 'stopped' },
  pending:   { cls: '',          label: 'pending' },
  deselected: { cls: '',         label: 'Not Ran' },
};

/** create_schema.py -> step5_prescriptive.py, run and polled from the backend
 *  (see backend/pipeline.py). Always renders its progress bar / step list —
 *  even before the first successful poll — using this idle placeholder, so
 *  the card never silently goes blank if a request fails; every fetch below
 *  is caught and surfaced as `pipelineError` instead of failing silently. */
const IDLE_STEPS = [
  ['Build database schema', 'seconds'],
  ['Populate calendar dimension', 'seconds'],
  ['Convert raw tally sheets', '~1 min'],
  ['Apply vocabulary + supplier mapping', '~10 s'],
  ['Allocate price-grouped rows to SKUs', '~10 s'],
  ['Load Fact_Sales', '~30 s'],
  ['Classify Fast / Slow / Non-moving', '~1 min'],
  ['Forecast demand (rolling mean)', '~10 s'],
  ['Set supplier lead times', '~5 s'],
  ['Compute ROP / EOQ / safety stock', '~10 s'],
].map(([label, estimate], i) => ({
  id: `idle-${i}`, label, estimate, status: 'pending',
  optional: label.includes('Forecast') || label.includes('raw tally sheets'),
}));

/** One failed or skipped step, as a sentence rather than a stack trace.
 *
 *  The backend reduces each failure to a plain-language line (see
 *  pipeline.py's _summarise_error) and keeps the raw stderr in
 *  `error_detail`. Showing the traceback by default meant the commonest
 *  outcome of all - step0 finding no rawdata/ folder, which is not a problem
 *  and does not affect the results - was reported as thirty lines of
 *  interpreter frames ending in a FileNotFoundError. The frames are still one
 *  click away for whoever wants them. */
function StepProblem({ step }) {
  return (
    <div style={{ marginTop: 8 }}>
      <div><b>{step.label}:</b> {step.error}</div>
      {step.error_detail && (
        <details style={{ marginTop: 4 }}>
          <summary className="hint" style={{ cursor: 'pointer' }}>Technical details</summary>
          <pre className="pipeline-log" style={{ marginTop: 6 }}>{step.error_detail}</pre>
        </details>
      )}
    </div>
  );
}

/** Add the store's own tally workbook to rawdata/, where the next pipeline
 *  run reads it. This is how next academic year's workbook gets in without a
 *  developer: step0 reads every workbook in that folder, so there is no list
 *  to edit. A workbook of the same name is moved to rawdata/replaced/, never
 *  overwritten, and a month already in another workbook is read from this
 *  one from now on (the response says which). */
function AddWorkbookButton({ onResult }) {
  const input = useRef(null);
  const [busy, setBusy] = useState(false);

  async function pick(e) {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file) return;
    setBusy(true);
    onResult(null);
    try {
      onResult(await addTallyWorkbook(file));
    } catch (err) {
      onResult({ ok: false, error: err.message });
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <input ref={input} type="file" accept=".xlsx" onChange={pick} style={{ display: 'none' }} />
      <button className="btn btn--ghost btn--sm" disabled={busy} onClick={() => input.current?.click()}
              title="The store's tally workbook, with its monthly '<MONTH> - TBS' sheets">
        <Icon name="download" size={13} /> {busy ? 'Checking…' : 'Add Tally Workbook'}
      </button>
    </>
  );
}

function WorkbookResult({ result }) {
  if (!result) return null;
  if (!result.ok) {
    return <div className="notice notice--warn" style={{ marginBottom: 12 }}><b>Not added:</b> {result.error}</div>;
  }
  const over = result.takes_over ?? [];
  return (
    <div className="notice notice--ok" style={{ marginBottom: 12 }}>
      <b>Saved {result.saved_as}</b> — tally sheets for {result.months.map(longMonth).join(', ')}.
      {result.replaced_file && <> The previous copy was moved to <span className="mono">{result.replaced_file}</span>.</>}
      {over.length > 0 && (
        <> {over.map(t => longMonth(t.month)).join(', ')} {over.length === 1 ? 'is' : 'are'} also
        in {[...new Set(over.flatMap(t => t.from))].join(', ')}; from now
        on {over.length === 1 ? 'it is' : 'they are'} read from this workbook instead.</>
      )}
      {' '}Run Analytics to load it.
    </div>
  );
}

function FullPipelineRun({ onChanged, attention = false }) {
  // The failed / skipped boxes under the run, closed with their X until the
  // next run starts.
  const [closedNotices, setClosedNotices] = useState({});
  const closeNotice = which => setClosedNotices(c => ({ ...c, [which]: true }));
  const [workbookResult, setWorkbookResult] = useState(null);
  const [pipelineStatus, setPipelineStatus] = useState(null);
  const [starting, setStarting] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [pipelineError, setPipelineError] = useState(null);
  const timerRef = useRef(null);

  const poll = useCallback(async function pollOnce() {
    try {
      const s = await getPipelineStatus();
      setPipelineStatus(s);
      if (s.status === 'running') {
        timerRef.current = setTimeout(pollOnce, 1200);
        return;
      }
      setPipelineError(null);
      // Refresh the page's other reads (Recent Entries, and the staleness
      // banner, which a completed run is exactly what clears).
      if (s.status === 'done' || s.status === 'warning') onChanged?.();
    } catch (err) {
      setPipelineError(err.message || 'Lost connection to the backend while checking the update.');
    }
  }, [onChanged]);

  // Pick up an already-running pipeline (e.g. kicked off from another tab).
  useEffect(() => {
    getPipelineStatus()
      .then(s => { setPipelineStatus(s); if (s.status === 'running') poll(); })
      .catch(err => setPipelineError(err.message || 'Could not reach the backend.'));
    return () => clearTimeout(timerRef.current);
  }, [poll]);

  async function start(includeForecast) {
    setPipelineError(null);
    setClosedNotices({});        // a new run's problems show again
    setStarting(true);
    try {
      const res = await runPipeline({ includeForecast });
      if (!res.ok) { setPipelineError(res.error || 'Could not start the update.'); return; }
      onChanged?.();  // so the staleness banner switches to its "running" wording
      poll();
    } catch (err) {
      setPipelineError(err.message || 'Could not reach the backend.');
    } finally {
      setStarting(false);
    }
  }

  async function stop() {
    setStopping(true);
    try {
      const res = await stopPipeline();
      if (!res.ok) { setPipelineError(res.error || 'Could not stop the update.'); return; }
      poll();
    } catch (err) {
      setPipelineError(err.message || 'Could not reach the backend.');
    } finally {
      setStopping(false);
    }
  }

  const running = pipelineStatus?.status === 'running';
  const steps = pipelineStatus?.steps?.length ? pipelineStatus.steps : IDLE_STEPS;
  // Deselected steps are excluded from the denominator as well as the
  // numerator, so a forecast-less run reads 9/9 rather than stalling at 9/10.
  const scheduled = steps.filter(s => s.status !== 'deselected');
  const total = scheduled.length;
  // Only steps that got through count: done, or an optional step skipped on
  // purpose. A failed or stopped step does not, so an update that fails on its
  // last step reads 13 of 14 (93%), never a finished-looking 100%.
  const completed = scheduled.filter(s => ['done', 'warning', 'skipped'].includes(s.status)).length;
  const current = steps.find(s => s.status === 'running');
  const pct = total ? Math.round((completed / total) * 100) : 0;
  const failures = steps.filter(s => s.status === 'error' && s.error);
  const warnings = steps.filter(s => s.status === 'warning' && s.error);
  const skipped = steps.filter(s => s.status === 'skipped' && s.error);
  // The backend streams each step's stdout line by line (backend/pipeline.py
  // runs the scripts with `python -u`), so this is a live tail, not a
  // post-mortem dump. It matters most on step3/step4, which print a line per
  // SKU and are otherwise many silent minutes of an unmoving progress bar.
  const tailStep = current || [...steps].reverse().find(s => s.output);

  const finished = !running && !pipelineError ? pipelineStatus?.status : null;

  return (
    <div className="card card__pad card--pipeline-run">
      {/* Says what the run is for, in the store's words; the explanation sits
          behind the (i), as on the dashboard. How it is done (the step list)
          is under Progress below - the staff only choose between the two runs. */}
      <div className="run-hero">
        <span className="run-hero__icon"><Icon name="zap" size={26} /></span>
        <div className="run-hero__text">
          <div className="run-hero__title">
            Bring the dashboard up to{' '}
            {/* the last word and the (i) wrap together, never the (i) alone */}
            <span className="nowrap">date<InfoTip label="What updating does" width={400}>
              <p>
                Reads the tally sheets and everything saved on this screen, then works out again which items
                are <b>fast, slow or not moving</b>, how much stock is left and <b>what to reorder</b>.
              </p>
              <p>
                Nothing you recorded is lost. New item names are kept and listed under <b>Names to review</b>.
              </p>
            </InfoTip></span>
          </div>
          <div className="run-hero__sub">
            Run it after recording sales, counts or dates, so the dashboard includes them.
          </div>
        </div>
        <AddWorkbookButton onResult={setWorkbookResult} />
      </div>
      <WorkbookResult result={workbookResult} />

      <div className="run-choices">
        <button type="button"
                className="run-choice"
                onClick={() => start(false)} disabled={running || starting}>
          {attention && !running && (
            <span className="run-choice__flag"><Icon name="bell" size={12} /> Click here</span>
          )}
          <span className="run-choice__title"><Icon name="zap" size={16} /> Run Analytics</span>
          <span className="run-choice__desc">
            Updates sales, the fast / slow / non-moving groups and the reorder points. Keeps the current
            item forecasts.
          </span>
          <span className="run-choice__go">Start <Icon name="arrow" size={13} /></span>
        </button>
        <button type="button" className="run-choice" onClick={() => start(true)} disabled={running || starting}>
          <span className="run-choice__title"><Icon name="trend" size={16} /> Run Forecast</span>
          <span className="run-choice__desc">
            Everything in Run Analytics, plus a fresh forecast of each fast-selling item for the next 30
            days, made with every model so they can be compared on the Demand Forecast page.
          </span>
          <span className="run-choice__go">Start <Icon name="arrow" size={13} /></span>
        </button>
      </div>

      {(running || finished || pipelineError) && (
        <div className="run-status">
          {running && (
            <>
              <div className="run-status__row">
                <span className="run-status__text">
                  <b>Updating<span className="loading-dots" aria-hidden="true"><span>.</span><span>.</span><span>.</span></span></b>
                  {' '}{completed} of {total} steps done
                  {/* Before the first step the backend restores the data files
                      from vault/ (pipeline.py's _run_all), which can take a few
                      seconds with no step running - name it, so 0% isn't read
                      as stuck. */}
                  <span className="muted"> · {current ? current.label : 'Preparing the data files'}</span>
                </span>
                <button className="btn btn--crit btn--sm" onClick={stop} disabled={stopping}>
                  {stopping ? 'Stopping…' : 'Stop'}
                </button>
              </div>
            </>
          )}
          {pipelineError && <span className="field__err">{pipelineError}</span>}
          {finished === 'done' && (
            <span className="ok-text" style={{ fontSize: 12.5 }}>
              <Icon name="check" size={14} /> Done. The dashboard is up to date.
            </span>
          )}
          {finished === 'warning' && (
            <span style={{ color: 'var(--warn)', fontWeight: 700, fontSize: 12.5, display: 'flex', alignItems: 'center', gap: 6 }}>
              <Icon name="alert" size={14} /> Done. The dashboard is up to date, with one check to note. See below.
            </span>
          )}
          {finished === 'error' && (
            <span style={{ color: 'var(--crit)', fontWeight: 700, fontSize: 12.5, display: 'flex', alignItems: 'center', gap: 6 }}>
              <Icon name="xCircle" size={14} /> The update stopped on an error. See below.
            </span>
          )}
          {finished === 'cancelled' && (
            <span className="hint" style={{ fontWeight: 700 }}>The update was stopped.</span>
          )}
        </div>
      )}

      {failures.length > 0 && !closedNotices.failures && (
        <Banner tone="warn" icon="alert" style={{ marginTop: 12 }} onClose={() => closeNotice('failures')}
                title="The update stopped here.">
          {failures.map(s => <StepProblem key={s.id} step={s} />)}
        </Banner>
      )}

      {warnings.length > 0 && !closedNotices.warnings && (
        <Banner tone="warn" icon="alert" style={{ marginTop: 12 }} onClose={() => closeNotice('warnings')}
                title="The update finished. One check did not pass.">
          {warnings.map(s => <StepProblem key={s.id} step={s} />)}
        </Banner>
      )}

      {skipped.length > 0 && !closedNotices.skipped && (
        <Banner tone="info" icon="info" style={{ marginTop: 12 }} onClose={() => closeNotice('skipped')}
                title={skipped.length === 1
                  ? 'One optional step was skipped. The update finished without it.'
                  : `${skipped.length} optional steps were skipped. The update finished without them.`}>
          {skipped.map(s => <StepProblem key={s.id} step={s} />)}
        </Banner>
      )}

      {/* Progress, with the step list folded under it, closed by default. A
          <details> keeps the list out of the way without unmounting it, so the
          live log keeps streaming. */}
      <details className="run-details">
        <summary>
          <span className="run-details__chev"><Icon name="chevron" size={14} /></span>
          <span className="run-details__label">Progress</span>
          <span className="progress run-details__bar">
            <span className={'progress__fill'
                    + (finished === 'done' || finished === 'warning' ? ' progress__fill--done' : '')
                    + (finished === 'error' ? ' progress__fill--failed' : '')}
                  style={{ width: `${pct}%` }} />
          </span>
          <span className="run-details__pct">{pct}%</span>
        </summary>
        <div className="hint" style={{ margin: '10px 0' }}>
          Reads every tally workbook in <span className="mono">rawdata/</span>, rebuilds{' '}
          <span className="mono">ustore.db</span> and recomputes FSN classes, lead times and reorder points.
          Tally entries, events and closures recorded on this screen are preserved and folded back in.
        </div>
        <div className="pipeline-steps">
          {steps.map(s => (
            <div key={s.id} className="pipeline-step">
              <span className={`pipeline-step__dot pipeline-step__dot--${s.status}`} />
              <span className="pipeline-step__label">
                {s.label}{s.optional ? <span className="muted"> (optional)</span> : null}
              </span>
              {s.duration_s != null
                ? <span className="hint tnum">{dur(s.duration_s)}</span>
                : s.estimate && <span className="hint">{s.estimate}</span>}
              {s.status !== 'pending' && (
                <span className={`tag ${STEP_TAG[s.status].cls}`}>{STEP_TAG[s.status].label}</span>
              )}
            </div>
          ))}
        </div>

        {tailStep?.output && (
          <div style={{ marginTop: 12 }}>
            <div className="hint" style={{ marginBottom: 6 }}>Output: <b>{tailStep.label}</b></div>
            <pre className="pipeline-log">{tailStep.output}</pre>
          </div>
        )}
      </details>
    </div>
  );
}

/* --------------------------------------------------------------- helpers */

function Field({ label, error, hint, children }) {
  return (
    <div className="field">
      <label>{label}</label>
      {children}
      {error && <span className="field__err">{error}</span>}
      {!error && hint && <span className="field__hint">{hint}</span>}
    </div>
  );
}
