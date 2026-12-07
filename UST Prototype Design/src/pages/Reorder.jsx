import { useEffect, useState } from 'react';
import {
  getStockPosition, getReorderAlerts, getReorderMethod, getReorderSeason, getProductMovement,
} from '../services/dataService';
import { MonthBars } from '../components/charts';
import OrderAheadModal from '../components/OrderAhead';
import ItemHistory from '../components/ItemHistory';
import { ORDER_AHEAD_ANCHOR } from '../config';
import useData from '../hooks/useData';
import KPICard, { KpiStats } from '../components/KPICard';
import DataTable from '../components/DataTable';
import Icon from '../components/Icon';
import InfoTip from '../components/InfoTip';
import SearchSelect from '../components/SearchSelect';
import Pending, { Loading, PendingValue } from '../components/Pending';
import ReorderWhatIf from '../components/ReorderWhatIf';
import ReorderSettings from '../components/ReorderSettings';
import Modal from '../components/Modal';
import {
  num, usDate, localIsoDate, dateRange, stockNote, peso as pesoWhole, shortMonth, longMonth, FSN_TONE, FSN_LABEL,
} from '../lib/format';

/** Fast, Slow, then Non-Moving: the order the recommendations table opens in. */
const CLASS_ORDER = { F: 0, S: 1, N: 2 };

const ALL_SUPPLIERS = 'All Suppliers';

/** The Status filter of the recommendations table. "Approaching" is the
 *  backend's own flag (stock above the reorder point by at most 20%). */
const STATUS = {
  All:         { label: 'All Statuses',    test: () => true },
  reorder:     { label: 'Reorder now',     test: i => !!i.needs_reorder },
  approaching: { label: 'Approaching ROP', test: i => !!i.approaching_rop },
  ok:          { label: 'Stock is fine',   test: i => i.policy_state === 'priced' && i.current_stock != null && !i.needs_reorder && !i.approaching_rop },
  uncounted:   { label: 'No stock count',  test: i => i.current_stock == null },
  // Too few sale days for a selling rate: no reorder point to test stock against.
  norop:       { label: 'No reorder point', test: i => i.policy_state !== 'priced' },
};

/**
 * Reorder Alerts, kept to one list (consultation, Nov 2026: "too many boxes").
 *
 *   three tiles      what is due now, what is close, and the next busy period;
 *                    each one opens what it counts
 *   What to Order    THE list. It opens on the items to reorder now, most
 *                    urgent first, with the total to order under it - what the
 *                    old Priority card showed - and its Status filter widens it
 *                    to every item (the old Recommendations table). The items
 *                    are on the left; the picked one's details on the right,
 *                    in plain words: what to do, when an order placed now
 *                    would arrive, and how the app decided (Dec 2026: a row of
 *                    lead time, safety stock, ROP and EOQ columns said what
 *                    the figures were, not what to do with them). Its row of
 *                    buttons opens everything else as a dialog:
 *                      Plan Ahead            ordering ahead of busy periods
 *                      Stock Position        every counted item's stock
 *                      How It's Worked Out   the formulas, inputs and sources
 *                      Edit Settings         the store's own figures for an item
 */
export default function Reorder({ filters }) {
  const { data: stock, loading } = useData(() => getStockPosition(filters), [filters], null,
    { key: `reorder:stock:${filters.supplier}|${filters.category}` });
  // Bumped after reorder settings are saved or reset, to fetch the table again.
  const [reload, setReload] = useState(0);
  const { data: alerts } = useData(getReorderAlerts, [reload]);
  const { data: method } = useData(getReorderMethod, [reload]);
  const { data: season } = useData(getReorderSeason, [reload]);
  // The settings dialog: { id } while open (id null = pick an item there),
  // else null; and what its save changed.
  const [editing, setEditing] = useState(null);
  const [savedMsg, setSavedMsg] = useState(null);
  // The item open in the what-if dialog, or null.
  const [whatIf, setWhatIf] = useState(null);
  // The item whose sales history is open, or null.
  const [history, setHistory] = useState(null);
  // The dialog open from the list's buttons: 'ahead' | 'stock' | 'method' |
  // null. Arriving from the Overview's "Plan ahead" opens on Plan Ahead; the
  // request is cleared once read, so coming back later does not reopen it.
  const [panel, setPanel] = useState(() => {
    try { return sessionStorage.getItem(ORDER_AHEAD_ANCHOR) === '1' ? 'ahead' : null; } catch { return null; }
  });
  useEffect(() => {
    try { sessionStorage.removeItem(ORDER_AHEAD_ANCHOR); } catch { /* nothing to clear */ }
  }, []);

  const items = stock?.items ?? [];
  const withDos = items.filter(p => p.days_of_supply != null);
  const medianDos = withDos.length
    ? [...withDos].sort((a, b) => a.days_of_supply - b.days_of_supply)[Math.floor(withDos.length / 2)].days_of_supply
    : null;

  const alertItems = alerts?.available ? alerts.data.items : [];
  // step5 marks every reorder figure provisional while costs and lead times are
  // estimates (Dim_Parameters). The list no longer carries a Provisional tag
  // (Dec 2026: too much text); How It's Worked Out still says so.
  const summary = alerts?.available ? alerts.data.summary : null;
  const next = season?.available ? season.windows?.[0] : null;

  // Search and filters. The list opens on the items to reorder now.
  const [q, setQ] = useState('');
  const [status, setStatus] = useState('reorder');
  const [fsn, setFsn] = useState('All');
  const [supplier, setSupplier] = useState(ALL_SUPPLIERS);
  const suppliers = [...new Set(alertItems.map(i => i.supplier_name).filter(Boolean))]
    .sort((a, b) => a.localeCompare(b));
  const needle = q.trim().toLowerCase();
  const urgentFirst = status === 'reorder';
  // Due items most urgent first - least days of cover left, then the fastest
  // seller - and numbered; any other view opens Fast, Slow, then the rest.
  const ordered = urgentFirst
    ? [...alertItems].sort((a, b) =>
      (a.days_cover_remaining ?? 0) - (b.days_cover_remaining ?? 0)
      || (b.avg_daily_demand ?? 0) - (a.avg_daily_demand ?? 0))
    : [...alertItems].sort((a, b) => (CLASS_ORDER[a.fsn_class] ?? 9) - (CLASS_ORDER[b.fsn_class] ?? 9));
  const inStatus = ordered.filter(STATUS[status].test);
  const shown = inStatus
    .map((i, n) => ({ ...i, rank: n + 1 }))
    .filter(i =>
      (!needle || i.item_name?.toLowerCase().includes(needle)
        || i.supplier_name?.toLowerCase().includes(needle))
      && (fsn === 'All' || i.fsn_class === fsn)
      && (supplier === ALL_SUPPLIERS || i.supplier_name === supplier));
  const narrowed = needle !== '' || fsn !== 'All' || supplier !== ALL_SUPPLIERS;
  const clearFilters = () => { setQ(''); setStatus('reorder'); setFsn('All'); setSupplier(ALL_SUPPLIERS); };
  const showStatus = s => {
    setStatus(s);
    requestAnimationFrame(() => document.getElementById('ro-list')?.scrollIntoView({ behavior: 'smooth', block: 'start' }));
  };

  const columns = [
    { key: 'item_name',     label: 'Product Name', strong: true, truncate: true, width: '26%' },
    { key: 'supplier_name', label: 'Supplier', truncate: true, width: '24%' },
    { key: 'current_stock', label: 'Current Stock', num: true, width: '12%', render: (v, row) => <span title={stockNote(row)}>{num(v)}</span> },
    { key: 'stock_as_of',   label: 'Counted', width: '10%', render: v => <span className="muted">{usDate(v)}</span> },
    {
      key: 'days_of_supply', label: 'Days of Supply', num: true, width: '12%',
      render: v => v == null
        ? <span className="muted">—</span>
        : <span style={v < 30 ? { color: 'var(--warn)', fontWeight: 700 } : undefined}>{num(v)}</span>,
    },
    { key: 'adus', label: 'ADUS', num: true, width: '8%', render: v => v.toFixed(3) },
    {
      key: 'censored_days', label: 'Stockout', num: true, width: '8%',
      render: v => v > 0 ? <span style={{ color: 'var(--warn)', fontWeight: 700 }}>{v}</span> : <span className="muted">—</span>,
    },
  ];

  // The item open in the details panel: the one picked, or the list's first
  // when the pick is filtered out (or nothing is picked yet).
  const [picked, setPicked] = useState(null);
  const current = shown.find(i => i.product_id === picked) ?? shown[0] ?? null;

  if (loading) return <Loading label="Loading stock position…" />;

  const due = alertItems.filter(i => i.needs_reorder);
  const dueSuppliers = new Set(due.map(i => i.supplier_name || '—')).size;
  const nearSuppliers = new Set(alertItems.filter(i => i.approaching_rop)
    .map(i => i.supplier_name || '—')).size;
  const after = season?.available ? season.windows?.[1] : null;

  return (
    <div className="stack">
      <div className="grid-3">
        <KPICard
          label="Reorder Now"
          value={summary ? <ItemCount n={summary.reorder_now} /> : <PendingValue />}
          icon="alert"
          tone={summary?.reorder_now ? 'crit' : undefined}
          onClick={summary?.reorder_now ? () => showStatus('reorder') : undefined}
          linkLabel="Show them"
          aside={summary && (summary.reorder_now
            ? <KpiStats stats={[
                [num(summary.suggested_units_total), 'units to order'],
                [num(dueSuppliers), dueSuppliers === 1 ? 'supplier' : 'suppliers'],
              ]} />
            : <span className="kpi-none">Nothing to order today</span>)}
        />
        <KPICard
          label="Approaching ROP"
          value={summary ? <ItemCount n={summary.approaching_rop} /> : <PendingValue />}
          icon="bell"
          onClick={summary?.approaching_rop ? () => showStatus('approaching') : undefined}
          linkLabel="Show them"
          aside={summary && (summary.approaching_rop
            ? <KpiStats stats={[[num(nearSuppliers), nearSuppliers === 1 ? 'supplier' : 'suppliers']]} />
            : <span className="kpi-none">None right now</span>)}
        />
        {next ? (
          <KPICard
            label="Next Busy Period"
            value={busyName(next)}
            sub={`${dateRange(next)}${next.estimated ? ' (estimated)' : ''}`}
            icon="cal"
            accent
            onClick={() => setPanel('ahead')}
            linkLabel="Plan ahead"
            aside={after && (
              <div className="kpi-after">
                <span className="kpi-after__h">After that</span>
                <span className="kpi-after__name">{busyName(after)}</span>
                <span className="kpi-after__date">
                  {dateRange(after)}{after.estimated ? ' (estimated)' : ''}
                </span>
              </div>
            )}
          />
        ) : (
          <KPICard
            label="Median Days of Supply"
            value={medianDos != null ? `${Math.round(medianDos)}d` : <PendingValue />}
            sub={`How long the typical item's stock lasts · ${withDos.length} of ${items.length} counted items`}
            icon="clock"
            accent
            onClick={() => setPanel('stock')}
            linkLabel="Stock position"
          />
        )}
      </div>

      {!alerts?.available && (
        <Pending title="Reorder alerts are not computed yet" reason={alerts?.reason}>
          <div className="pending__body">
            ROP = (forecasted daily demand × lead time) + Safety Stock, and Safety Stock = Z × σ<sub>demand</sub> × √lead
            time. Both need a per-supplier lead time and a forecast; neither is in the database. Stock Position shows
            what the data does support today: measured stock on hand and how long it lasts at the observed rate.
          </div>
          <button type="button" className="btn btn--ghost btn--sm" style={{ marginTop: 10 }}
                  onClick={() => setPanel('stock')}>
            <Icon name="box" size={13} /> Stock Position
          </button>
        </Pending>
      )}

      {alerts?.available && (
        <div className="card card__pad" id="ro-list" style={{ scrollMarginTop: 12 }}>
          <div className="card-h ro-head">
            <span className="section-h" style={{ display: 'inline-flex', alignItems: 'center', gap: 10 }}>
              What to Order
              <span className="count-pill">
                {shown.length !== alertItems.length
                  ? <><b>{num(shown.length)}</b> of {num(alertItems.length)}</>
                  : <><b>{num(alertItems.length)}</b> items</>}
              </span>
              <WhatIfGuide />
            </span>
            <span className="ro-toolbar">
              <button type="button" className="btn btn--ghost btn--sm" onClick={() => setPanel('ahead')}
                      title="What to order before enrollment, the start of term and Paskuhan">
                <Icon name="cal" size={13} /> Plan Ahead
              </button>
              <button type="button" className="btn btn--ghost btn--sm" onClick={() => setPanel('stock')}
                      title="Every counted item's stock and how long it lasts">
                <Icon name="box" size={13} /> Stock Position
              </button>
              <button type="button" className="btn btn--ghost btn--sm" onClick={() => setPanel('method')}
                      title="The formulas behind every figure here, their inputs and sources">
                <Icon name="info" size={13} /> How It&rsquo;s Worked Out
              </button>
              <EditSettingsButton onClick={() => setEditing({ id: null })}
                                  adjusted={alertItems.filter(i => i.adjusted).length} />
            </span>
          </div>

          <div className="filter-row">
            <div className="filter-field">
              <label className="filter-field__label" htmlFor="ro-status">Show</label>
              <SearchSelect id="ro-status" value={status} onChange={setStatus} minWidth={190}
                            searchable={false}
                            options={Object.entries(STATUS).map(([value, s]) => ({
                              value, label: `${s.label} (${num(alertItems.filter(s.test).length)})`,
                            }))} />
            </div>
            <div className="filter-field filter-field--grow">
              <label className="filter-field__label" htmlFor="ro-search">Search</label>
              <input id="ro-search" type="search" value={q} placeholder="Item or supplier…"
                     onChange={e => setQ(e.target.value)} />
            </div>
            <div className="filter-field">
              <label className="filter-field__label" htmlFor="ro-class">Class</label>
              <SearchSelect id="ro-class" value={fsn} onChange={setFsn} minWidth={150} searchable={false}
                            options={[
                              { value: 'All', label: 'All Classes' },
                              ...['F', 'S', 'N'].map(k => ({ value: k, label: FSN_LABEL[k] })),
                            ]} />
            </div>
            <div className="filter-field">
              <label className="filter-field__label" htmlFor="ro-supplier">Supplier</label>
              <SearchSelect id="ro-supplier" value={supplier} onChange={setSupplier} minWidth={220}
                            searchable={suppliers.length > 10} placeholder="Search suppliers…"
                            options={[ALL_SUPPLIERS, ...suppliers].map(s => ({ value: s, label: s }))} />
            </div>
            {(narrowed || status !== 'reorder') && (
              <button type="button" className="btn btn--ghost btn--sm filter-row__clear" onClick={clearFilters}>
                Clear
              </button>
            )}
          </div>

          {shown.length === 0
            ? (
              <div className="empty">
                {status === 'reorder' && !narrowed
                  ? <>Nothing needs reordering today: every counted item is above its Reorder Point.{' '}
                    <button type="button" className="linkish" onClick={() => setStatus('All')}>Show every item</button></>
                  : 'No item matches those filters.'}
              </div>
            )
            : (
              <div className="ro-split">
                <ItemList rows={shown} current={current} ranked={urgentFirst}
                          onPick={row => setPicked(row.product_id)} />
                <ItemDetail row={current} onWhatIf={setWhatIf}
                            onEdit={row => setEditing({ id: row.product_id })} />
              </div>
            )}

          {urgentFirst && due.length > 0 && (
            <div className="order-total">
              <span className="order-total__label">
                Total to Order
              </span>
              <span className="order-total__val">
                {num(summary.suggested_units_total)} units
              </span>
            </div>
          )}
          <EoqSavingsTotal s={summary} />
        </div>
      )}

      <OrderAheadModal open={panel === 'ahead'} onClose={() => setPanel(null)} onHistory={setHistory} />

      {panel === 'stock' && (
        <Modal open onClose={() => setPanel(null)} width={1060} title="Stock Position"
               subtitle={`${num(items.length)} items with an inventory count`
                 + (medianDos != null ? ` · the typical item's stock lasts ${Math.round(medianDos)} days at its recent rate` : '')}>
          <div className="modal-grow">
            {items.length === 0
              ? <div className="empty">No inventory counts match this filter.</div>
              : <DataTable columns={columns} data={items} minWidth={900} />}
          </div>
        </Modal>
      )}

      {panel === 'method' && method?.available && (
        <Modal open onClose={() => setPanel(null)} width={900} title="How It's Worked Out"
               subtitle="The four formulas behind every figure on this page. Each (i) shows its inputs, their values and where they come from. The results are provisional: lead times and the ordering and holding costs are still estimates, pending the USTore site visit.">
          <div className="modal-grow">
            <FormulaList m={method} />
            <div className="btn-row" style={{ marginTop: 14 }}>
              <EditSettingsButton onClick={() => { setPanel(null); setEditing({ id: null }); }}
                                  adjusted={alertItems.filter(i => i.adjusted).length} />
            </div>
          </div>
        </Modal>
      )}

      <ItemHistory item={history} onClose={() => setHistory(null)} />
      <ReorderWhatIf item={whatIf} onClose={() => setWhatIf(null)} />
      <ReorderSettings open={!!editing} initialId={editing?.id ?? null}
                       items={alertItems.filter(i => i.policy_state === 'priced')}
                       onClose={() => setEditing(null)}
                       onSaved={text => { setEditing(null); setSavedMsg(text); setReload(k => k + 1); }} />
      {savedMsg && (
        <Modal open width={460} title="Saved" subtitle="The change is recorded." onClose={() => setSavedMsg(null)}>
          <p style={{ margin: '0 0 16px' }}>{savedMsg}</p>
          <button type="button" className="btn btn--ink btn--sm" onClick={() => setSavedMsg(null)}>OK</button>
        </Modal>
      )}
    </div>
  );
}

/** A tile's count with its unit beside it, smaller: '24 items'. */
function ItemCount({ n }) {
  return <>{num(n)}<span className="kpi__unit">{n === 1 ? 'item' : 'items'}</span></>;
}

/** A busy period's name for a tile: 'Paskuhan', not 'Paskuhan Festivities'. */
const busyName = w => (w.kind === 'event' ? w.label.replace(/ Festivities$/, '') : w.label);

/* ---------------------------------------------------- reorder settings */

/** Plain names for step5a's lead-time groups. */
const LEAD_GROUP = {
  simple_dtf_puff_shirt: 'printed shirts, jerseys, polos, tees',
  embroidered_shirt: 'embroidered shirts',
  jacket: 'jackets, windbreakers',
  'default (confirmed non-apparel)': 'non-apparel',
  'default (uncategorized)': 'everything else',
};
const leadGroup = c => LEAD_GROUP[c] ?? (String(c).startsWith('measured') ? 'measured from deliveries' : c);

const peso = v => `₱${Number(v).toLocaleString(undefined, { maximumFractionDigits: 4 })}`;

/** How It's Worked Out: the four formulas behind the page, each with an (i)
 *  that opens its inputs, their values and where they come from, read live
 *  from the pipeline (GET /api/reorder/method) so the numbers follow every
 *  run. Shown in a dialog from the What to Order card (it was a folded card
 *  of its own), with Edit Reordering Settings beside it, next to the
 *  assumptions those settings replace. */
function FormulaList({ m }) {
  // Lead times, one line per number of days: "18 days: embroidered shirts,
  // non-apparel, everything else (222 items)".
  const byDays = {};
  for (const lt of m.lead_times) {
    (byDays[lt.days] ??= { groups: [], items: 0 });
    byDays[lt.days].groups.push(leadGroup(lt.category));
    byDays[lt.days].items += lt.items;
  }
  const b = m.buffers;
  const q = Math.round((m.buffer_quantile ?? 0.8) * 100);

  return (
      <div className="formula-list">
        <Formula name="Reorder Point" text="average daily demand × lead time + Safety Stock">
          <MethodBlock title="Reorder Point (ROP)" formula="ROP = average daily demand × lead time + Safety Stock"
          note="The stock level that should last until a new delivery arrives, with a buffer for surprises."
          rule="Stock at or below the Reorder Point means order now.">
          <MethodRow input="Average daily demand" value="Each item's own sales per day over the last 365 days">
            <b>The store&rsquo;s tally sheets.</b> Days with nothing recorded are left out.
          </MethodRow>
          <MethodRow input="Lead time" value={
            <div className="lead-list">
              {Object.entries(byDays).map(([d, g]) => (
                <div className="lead-list__row" key={d}>
                  <span className="lead-list__days">{d} days</span>
                  <span className="lead-list__what">{g.groups.join(', ')}</span>
                  <span className="lead-list__n">{num(g.items)} items</span>
                </div>
              ))}
            </div>
          }>
            <b>The USTore&rsquo;s own estimates by item type.</b> Once a supplier has {m.min_deliveries} logged
            deliveries, its median delivery time replaces the estimate.
          </MethodRow>
          <MethodRow input="Safety Stock" value="The cushion for a slow delivery or a busy week">
            Worked out per item: see the Safety Stock (i).
          </MethodRow>
        </MethodBlock>
        </Formula>
        <Formula name="Safety Stock" text={`the forecast miss over the lead time that ${q}% of past misses stayed under`}>
          <MethodBlock title="Safety Stock" formula={`Safety Stock = the forecast miss over the lead time that ${q}% of past misses stayed under`}
          note="Measured from each item's own history rather than assumed from a bell curve."
          rule="A bigger buffer means fewer stockouts, but more money sitting in stock.">
          <MethodRow input="Measured buffer" value={`${num(b.measured)} items`}>
            <b>Each item&rsquo;s own past forecast misses</b> over its lead time: the buffer covers {q}% of them.
          </MethodRow>
          {b.fallback > 0 && (
            <MethodRow input="Z × σ × √lead time" value={`${num(b.fallback)} items · Z ${m.z.F} Fast, ${m.z.S} Slow`}>
              Used only when an item has too little history to measure its misses.
            </MethodRow>
          )}
          <MethodRow input="Not worth stocking" value={`${num(b.not_stockable)} items · no buffer`}>
            Sells too rarely for extra stock to pay off. The Reorder Point covers normal demand only.
          </MethodRow>
          <MethodRow input="No Reorder Point" value={`${num(b.none)} items`}>
            Too few sale days to learn a selling rate. Shown as unknown, never as zero.
          </MethodRow>
        </MethodBlock>
        </Formula>
        <Formula name="Order Quantity"
                 text={`the larger of the EOQ and Reorder Point + ${m.review_period_days} days of demand − stock on hand`}>
          <MethodBlock title="Order Quantity staff actually see"
          formula={`Order = the larger of EOQ (at most ${m.eoq_cap_months} months of sales) and Reorder Point + ${m.review_period_days} days of demand − stock on hand`}
          note="The EOQ is the cheapest order size at the estimated costs. When the shelf needs more than that, the order brings stock back up to the Reorder Point plus one more month of sales."
          rule="Nothing is ordered while stock is above the Reorder Point.">
          <MethodRow input="EOQ" value={`Capped at ${m.eoq_cap_months} months of the item's sales`}>
            The cap keeps a slow seller from being bought years ahead.
          </MethodRow>
          <MethodRow input={`${m.review_period_days} days of demand`} value="Average daily demand × 30">
            One review period, so an order lasts until the next one is placed.
          </MethodRow>
          <MethodRow input="Stock on hand" value="The latest count">
            <b>The Tally Interface</b> inventory counts, or the inventory workbook when it is newer.
          </MethodRow>
        </MethodBlock>
        </Formula>
        <Formula name="EOQ" text="√(2 × yearly demand × ordering cost ÷ holding cost)">
          <MethodBlock title="EOQ" formula="EOQ = √(2 × D × S ÷ H)"
          note="The order size at which a year of ordering and holding costs least. Its saving is shown against how often the store orders each item now, read from the monthly stock counts."
          rule="EOQ sets the order whenever it is larger than what the shelf needs.">
          <MethodRow input="D, yearly demand" value="365 × average daily demand">
            <b>The store&rsquo;s tally sheets</b>, as above.
          </MethodRow>
          <MethodRow input="S, ordering cost (low)" value={`${peso(m.ordering_cost_low)} per order`}>
            <b>Assumption:</b> the midpoint of a plausible ₱500–2,000 admin cost per order (staff time,
            paperwork, a call to the supplier).
          </MethodRow>
          <MethodRow input="S, ordering cost (high)" value={`${peso(m.ordering_cost_high)} per order`}>
            <b>The USTore&rsquo;s own figure</b> of ₱200,000–500,000 per month, taken at the low end as if it were
            the cost of one order.
          </MethodRow>
          <MethodRow input="H, holding cost"
                     value={`${Math.round((m.holding_rate_per_item ?? m.holding_rate) * 100)}% of the item's price per year`}>
            <b>Assumption:</b> a yearly holding rate on each item&rsquo;s own selling price
            ({num(m.holding_basis?.item_price ?? 0)} items). The purchase cost is not in the data.
            {m.holding_basis?.store_average > 0 && (
              <> An item with no price ({num(m.holding_basis.store_average)}) uses the store average,{' '}
                {peso(m.holding_cost)} per unit: {Math.round(m.holding_rate * 100)}% × {peso(m.inventory_value_mid)}{' '}
                inventory value ÷ {num(m.units_on_hand)} units on hand.</>
            )}
          </MethodRow>
        </MethodBlock>
        </Formula>
      </div>
  );
}

/** One formula, and an (i) that opens its inputs, values and sources. */
function Formula({ name, text, children }) {
  return (
    <div className="formula">
      <span className="formula__name">{name}</span>
      <span className="formula__eq">=</span>
      <span className="formula__text">{text}</span>
      <span className="formula__tip">
        <InfoTip label={`How the ${name.toLowerCase()} is worked out`} width={560}>
          <div className="method-stack">{children}</div>
        </InfoTip>
      </span>
    </div>
  );
}

/** One formula's tip: a heading, the formula, what it means in a sentence,
 *  then each input as a short stacked block - its name, its value, and
 *  where it comes from - read top to bottom rather than across a table, and
 *  the one thing to remember as a bold line. */
function MethodBlock({ title, formula, note, rule, children }) {
  return (
    <>
      <div className="infotip__h">{title}</div>
      <p className="tip-formula">{formula}</p>
      {note && <p>{note}</p>}
      <div className="infotip__h" style={{ marginTop: 12 }}>The inputs</div>
      <div className="input-list">{children}</div>
      {rule && <p className="reliab__rule"><Icon name="alert" size={13} /> {rule}</p>}
    </>
  );
}

function MethodRow({ input, value, children }) {
  return (
    <div className="input-row">
      <div className="input-row__name">{input}</div>
      <div className="input-row__value">{value}</div>
      {children && <div className="input-row__src"><span className="input-row__label">Source</span>{children}</div>}
    </div>
  );
}

/** Opens Edit reordering settings (ReorderSettings). Black, as the app's
 *  actions are, so it is not read as an explanation like the formulas' (i).
 *  `adjusted` counts the items already using saved settings. */
function EditSettingsButton({ onClick, adjusted = 0 }) {
  return (
    <button type="button" className="btn btn--ink btn--sm settings-btn" onClick={onClick}
            title="Set an item's lead time, Safety Stock or costs. Saved, unlike What if.">
      <Icon name="pencil" size={13} /> Edit Settings
      {adjusted > 0 && <span className="settings-btn__n" title={`${adjusted} adjusted`}>{num(adjusted)}</span>}
    </button>
  );
}

/* ------------------------------------------------------------- what-if */

/** The Recommendations card's guide to the What if button: a gold pill that
 *  opens a short, plain explanation, in place of a one-line hint that listed
 *  four things to try without saying what any of them would show. */
function WhatIfGuide() {
  const rows = [
    ['gold', 'Busy period', 'Enrollment or the start of a term, when sales run above a regular day. See how much more stock to keep.'],
    ['info', 'Bulk order', 'An office or organization buys many at once. See whether it leaves the shelf short.'],
    ['warn', 'Lead time', 'The supplier takes more (or fewer) days to deliver. See how the Reorder Point moves.'],
    ['ok', 'Costs', 'A different cost per order or cost of keeping stock. This changes the EOQ, and the order when the EOQ sets it.'],
  ];
  return (
    <InfoTip text="What if?" label="How to use What if" width={440}>
      <div className="infotip__h">Test a change before you order</div>
      <p>
        Pick an item in the list and press <b>What if</b> in its details. You can change one assumption
        and compare the figures <b>now</b> with the figures <b>if</b> it happens.
      </p>
      <div className="explain" style={{ marginTop: 10 }}>
        {rows.map(([tone, name, text]) => (
          <div className="explain__row" key={name}>
            <span className={`tag tag--${tone}`}>{name}</span>
            <p>{text}</p>
          </div>
        ))}
      </div>
    </InfoTip>
  );
}

/* ------------------------------------------------- list and details */

/** An item's status, as the Show filter names it. */
function statusOf(row) {
  if (row.policy_state !== 'priced') return { label: 'No reorder point', tone: 'info' };
  if (row.current_stock == null) return { label: 'No stock count', tone: 'info' };
  if (row.needs_reorder) return { label: 'Reorder now', tone: 'crit' };
  if (row.approaching_rop) return { label: 'Approaching', tone: 'warn' };
  return { label: 'Stock is fine', tone: 'ok' };
}

/** What to Order's left side: every item the filters leave, one line each,
 *  with the figure that matters for it - the units to order when it is due.
 *  The up and down arrow keys move through it. */
function ItemList({ rows, current, ranked, onPick }) {
  const onKey = e => {
    if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
    const btns = [...e.currentTarget.querySelectorAll('.ro-row')];
    const at = btns.indexOf(document.activeElement);
    if (at < 0) return;
    e.preventDefault();
    const to = Math.max(0, Math.min(btns.length - 1, at + (e.key === 'ArrowDown' ? 1 : -1)));
    btns[to].focus();
    btns[to].click();
  };
  return (
    <ul className="ro-list" aria-label="Items" onKeyDown={onKey}>
      {rows.map(row => {
        const on = row.product_id === current?.product_id;
        return (
          <li key={row.product_id}>
            <button type="button" className={'ro-row' + (on ? ' is-on' : '')}
                    aria-current={on ? 'true' : undefined} onClick={() => onPick(row)}>
              {ranked && <span className={'rank' + (row.rank <= 3 ? ' is-top' : '')}>{row.rank}</span>}
              <span className="ro-row__main">
                <span className="ro-row__name">{row.item_name}</span>
                <span className="ro-row__sub">{row.supplier_name || 'Unattributed'}</span>
              </span>
              <RowFigure row={row} />
            </button>
          </li>
        );
      })}
    </ul>
  );
}

function RowFigure({ row }) {
  if (row.needs_reorder) {
    return <span className="ro-row__fig"><b>{num(row.suggested_order_qty)}</b> to order</span>;
  }
  if (row.policy_state !== 'priced') return <span className="ro-row__fig">No reorder point</span>;
  if (row.current_stock == null) return <span className="ro-row__fig">No count</span>;
  return (
    <span className={'ro-row__fig' + (row.approaching_rop ? ' is-near' : '')}>
      {num(row.current_stock)} on hand
    </span>
  );
}

/** What to Order's right side: the picked item at a glance - the order, the
 *  EOQ beside it with what it would save, and the figures behind them as
 *  small boxes, with its actions (Dec 2026: fewer words; the details sit in
 *  tooltips). Every figure is the backend's (GET /api/reorder). */
function ItemDetail({ row, onWhatIf, onEdit }) {
  if (!row) return null;
  const status = statusOf(row);
  const priced = row.policy_state === 'priced';
  const low = row.scenarios?.low_admin_cost;
  const high = row.scenarios?.high_goods_value;
  const hasEoq = priced && low?.eoq > 0;
  // The figures behind the two boxes, inside them: the stock position under
  // Order, the selling rate and delivery time (what EOQ and the ROP are
  // worked out from) under EOQ - or all under Order when there is no EOQ.
  const stockFacts = [
    { label: 'On hand', value: row.current_stock == null ? '—' : num(row.current_stock),
      title: stockNote(row) ?? 'No stock count yet' },
    { label: 'ROP', value: num(row.reorder_point), title: 'Reorder point: order when on hand is at or below this' },
    { label: 'Safety stock', value: num(row.safety_stock ?? 0) },
  ];
  const rateFacts = [
    { label: 'Sells a day', value: row.avg_daily_demand != null ? row.avg_daily_demand.toFixed(2) : '—' },
    { label: 'Lead time', value: `${num(row.lead_time_days)} days` },
  ];
  return (
    <section className="ro-detail" aria-label={`${row.item_name}: details`}>
      <header className="ro-detail__head">
        <h3 className="ro-detail__name">{row.item_name}</h3>
        <div className="ro-detail__tags">
          {row.fsn_class && (
            <span className={`tag tag--${FSN_TONE[row.fsn_class] || 'info'}`}>
              {FSN_LABEL[row.fsn_class] || row.fsn_class}
            </span>
          )}
          <span className={`tag tag--${status.tone}`}>{status.label}</span>
          {row.adjusted && (
            <span className="tag tag--gold"
                  title={'Uses saved settings'
                    + (row.adjusted.changed_by ? ` set by ${row.adjusted.changed_by}` : '')
                    + (row.adjusted.note ? `: ${row.adjusted.note}` : '')}>
              Adjusted
            </span>
          )}
        </div>
      </header>

      <div className="ro-boxes">
        <OrderBox row={row} facts={priced && (hasEoq ? stockFacts : [...stockFacts, ...rateFacts])} />
        {hasEoq && (
          <div className="ro-act ro-act--eoq"
               title={'Economic order quantity: the cheapest order size at the estimated ordering and holding costs'
                 + (row.eoq_capped ? `. Capped at 6 months of sales (the formula gives ${num(low.eoq)})` : '')
                 + (high?.eoq ? `. ${num(high.eoq)} with the high goods-value ordering cost` : '')}>
            <div className="ro-act__k"><Icon name="peso" size={12} />EOQ</div>
            <div className="ro-act__big">
              <b>{num(row.eoq_order_qty)}</b> {row.eoq_order_qty === 1 ? 'unit' : 'units'}
            </div>
            {row.eoq_saving_php > 0 && (
              <p title={`A year of ordering and holding: ${pesoWhole(row.cost_at_habit)} ordering about`
                + ` ${habitTimes(row.habit_orders_per_year)} a year as now`
                + (row.habit_source === 'counted' ? ' (from its stock counts)' : " (the store's typical item)")
                + `, ${pesoWhole(row.cost_at_eoq_order)} ordering ${num(row.eoq_order_qty)} each time`}>
                Saves about <b>{pesoWhole(row.eoq_saving_php)}</b> a year
              </p>
            )}
            <BoxFacts facts={rateFacts} />
          </div>
        )}
      </div>

      <SalesChart row={row} />

      <div className="btn-row ro-detail__actions">
        {priced && (
          <button type="button" className="btn btn--ghost btn--sm" onClick={() => onWhatIf(row)}
                  title="Try a busy period, a bulk order, a new lead time or new costs for this item. Not saved.">
            What if…
          </button>
        )}
        {priced && (
          <button type="button" className="btn btn--ghost btn--sm" onClick={() => onEdit(row)}
                  title="Set this item's lead time, Safety Stock or costs. Saved, unlike What if.">
            <Icon name="pencil" size={13} /> Edit settings
          </button>
        )}
      </div>
    </section>
  );
}

/** The picked item's units sold each month the store tallied sales, shown in
 *  the panel rather than behind a button (Dec 2026). Enrollment and
 *  start-of-term months are drawn in full colour, the rest lighter, so a
 *  seasonal item shows at a glance; hovering a bar gives the month and units.
 *  Same data as the Sales History dialog (GET /api/products/:id/movement). */
function SalesChart({ row }) {
  const { data, error, stale } = useData(() => getProductMovement(row.product_id), [row.product_id]);
  const months = data?.months ?? [];
  const ready = data && !stale;
  const anyBusy = months.some(m => m.busy) && data?.total_units > 0;
  return (
    <div className="ro-chart">
      <div className="ro-chart__head">
        <span className="ro-act__k">Sales history</span>
        {ready && months.length > 0 && (
          <span className="ro-chart__sum">
            <b>{num(data.total_units)}</b> sold · {shortMonthYear(months[0].month)} – {shortMonthYear(months[months.length - 1].month)}
          </span>
        )}
      </div>
      <div className="ro-chart__plot">
        {error ? <div className="hint">Could not load its sales.</div>
          : !ready ? <Loading label="Loading its sales…" />
          : !months.length ? <div className="hint">No sales tallied yet.</div>
          : (
            <MonthBars height={170} unit="sold" ariaLabel={`Units of ${row.item_name} sold each month`}
                       data={months.map(m => ({
                         label: shortMonth(m.month), tip: longMonth(m.month), value: m.units,
                         mark: !!m.busy, note: BUSY_MONTH[m.busy],
                       }))} />
          )}
      </div>
      {ready && anyBusy && (
        <div className="dwbars-legend">
          <span><i style={{ background: 'var(--accent)' }} />Enrollment or start of term</span>
          <span><i style={{ background: 'var(--accent)', opacity: 0.4 }} />Other months</span>
        </div>
      )}
    </div>
  );
}

const BUSY_MONTH = { enrollment: 'Enrollment month', term_start: 'Start of the first term' };
const shortMonthYear = ym => new Date(`${ym}-01T00:00:00`)
  .toLocaleDateString('en-US', { month: 'short', year: 'numeric' });

/** The panel's headline: the units to order now, or in two words why there
 *  is no number. The reason sits in the tooltip. */
function OrderBox({ row, facts }) {
  // `detail` is the line under the figure, as the EOQ box has: what the
  // order is made of, or why there is none.
  let big, tip, detail;
  if (row.policy_state !== 'priced') {
    big = 'Decide by hand';
    tip = 'It has not sold in the last year, so there is no reorder point to go by.';
    detail = <p>No sales in the last year, so there is no reorder point to go by.</p>;
  } else if (row.current_stock == null) {
    big = 'Count first';
    tip = 'No stock count yet. Enter one in the Tally Interface.';
    detail = <p>No stock count yet. Enter one in the Tally Interface.</p>;
  } else if (row.needs_reorder) {
    const qty = row.suggested_order_qty;
    big = <><b>{num(qty)}</b> {qty === 1 ? 'unit' : 'units'}</>;
    tip = row.order_rule === 'eoq'
      ? `The EOQ: the cheapest order size at the estimated costs. The shelf needs ${num(row.shortfall_qty)}.`
      : 'Brings stock back up to the reorder point plus 30 more days of sales';
    // When it lands if ordered now: the lead time on from today, in the
    // store's time.
    const arrives = row.lead_time_days != null ? new Date() : null;
    if (arrives) arrives.setDate(arrives.getDate() + Math.round(row.lead_time_days));
    detail = arrives && (
      <p title={`${num(row.lead_time_days)} days lead time`}>
        If ordered now, arrives <b>{usDate(localIsoDate(arrives))}</b>
      </p>
    );
  } else {
    big = row.approaching_rop ? 'Not yet' : 'None needed';
    tip = row.approaching_rop ? 'Stock is close to the reorder point' : 'Stock is above the reorder point';
    detail = (
      <p>
        {row.approaching_rop ? 'Close to' : 'Above'} the ROP of <b>{num(row.reorder_point)}</b>
        {row.days_cover_remaining != null && <>, about <b>{num(Math.round(row.days_cover_remaining))}</b> days of stock left</>}
      </p>
    );
  }
  return (
    <div className={'ro-act' + (row.needs_reorder ? '' : ' ro-act--calm')} title={tip}>
      <div className="ro-act__k"><Icon name="box" size={12} />Order</div>
      <div className="ro-act__big">{big}</div>
      {detail}
      {facts && <BoxFacts facts={facts} />}
    </div>
  );
}

/** "twice", "1.5 times": how often an item is ordered a year. */
function habitTimes(n) {
  if (n == null) return '—';
  const r = Math.round(n * 10) / 10;
  return r === 1 ? 'once' : r === 2 ? 'twice' : `${r} times`;
}

/** Under the list: what ordering by EOQ saves a year across every priced item,
 *  against how often the store orders each one now (GET /api/reorder's
 *  summary, panel comment G). The high ordering-cost reading is in the (i). */
function EoqSavingsTotal({ s }) {
  if (!s?.eoq_saving_items) return null;
  return (
    <div className="eoq-total">
      <span>
        Ordering by EOQ saves about <b>{pesoWhole(s.eoq_saving_total_php)}</b> a year across{' '}
        {num(s.eoq_saving_items)} items, against how often the store orders them now.
      </span>
      <InfoTip label="How the EOQ saving is worked out" width={460}>
        <div className="infotip__h">What ordering by EOQ saves</div>
        <p>
          For each item, a year of ordering and holding costs at the store&rsquo;s current habit, minus the same
          costs when every order is the EOQ (at most {s.eoq_cap_months} months of sales).
        </p>
        <p>
          The current habit is read from the monthly stock counts: a month whose count went up had a delivery.
          {' '}{num(s.habit_counted_items)} items have enough counts; the rest take the typical item&rsquo;s{' '}
          {habitTimes(s.habit_orders_per_year_median)} a year.
        </p>
        <p>
          At ₱1,250 per order. If an order really costs ₱200,000 (the store&rsquo;s monthly figure read as one
          order), the saving is {pesoWhole(s.eoq_saving_total_high_php)} a year. Both costs are still estimates.
        </p>
      </InfoTip>
    </div>
  );
}

/** The figures behind a box, in a row along its foot. */
function BoxFacts({ facts }) {
  return (
    <dl className="ro-act__facts">
      {facts.map(f => (
        <div key={f.label} className="ro-act__fact" title={f.title}>
          <dt>{f.label}</dt>
          <dd>{f.value}</dd>
        </div>
      ))}
    </dl>
  );
}

