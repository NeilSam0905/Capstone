import { useState } from 'react';
import { getReorderSeason } from '../services/dataService';
import useData from '../hooks/useData';
import { Loading } from './Pending';
import DataTable from './DataTable';
import SearchSelect from './SearchSelect';
import InfoTip from './InfoTip';
import Icon from './Icon';
import ActiveThumb from './ActiveThumb';
import Modal from './Modal';
import { num, windowDates, stockNote, FSN_TONE, FSN_LABEL } from '../lib/format';

/** '1 item', '22 items' */
const count = (n, word) => `${num(n)} ${word}${n === 1 ? '' : 's'}`;

/**
 * Order ahead of the busy periods (the adviser, Nov 2026: "predict what
 * should be ordered ahead of a date or seasonality", "predict ROP based on
 * calendar"). From /api/reorder/season (backend/season_ahead.py): for each
 * coming enrollment or start of the first term, every counted item's stock is
 * projected day by day - the usual rate on ordinary days, the measured lift on
 * the busy ones, a regular order whenever it reaches its reorder point - which
 * gives the day it will reach its reorder point, and any EXTRA it needs so the
 * rush does not take it under its safety stock, with the day to order that by.
 * The list opens on what sold most on the same period's days in earlier years.
 *
 * Dates past the published school calendar are last year's, a year on, and
 * say so.
 */

const fmt = (iso, opts = { month: 'short', day: 'numeric' }) =>
  new Date(`${iso}T00:00:00`).toLocaleDateString('en-US', opts);
const withYear = iso => fmt(iso, { month: 'short', day: 'numeric', year: 'numeric' });

/** Plan Ahead, a dialog opened from Reorder Alerts (and the Overview's
 *  banner). Two tabs, so it opens on the one thing to act on: the Order Plan
 *  for a chosen busy period, and the Campus Events with their past years.
 *  `onHistory(item)` opens an item's sales history over it. */
export default function OrderAheadModal({ open, onClose, onHistory }) {
  const { data } = useData(getReorderSeason, []);
  const [pick, setPick] = useState(0);
  const [showAll, setShowAll] = useState(false);
  const [tab, setTab] = useState('plan');
  if (!open) return null;

  const windows = data?.windows ?? [];
  const events = data?.events ?? [];
  let body;
  if (!data) body = <Loading label="Projecting stock through the busy periods…" />;
  else if (!data.available) body = <div className="empty">{data.reason}</div>;
  else {
    body = (
      <>
        <div className="topsellers__bar" style={{ marginBottom: 12 }}>
          <div className="period-tabs" role="tablist" aria-label="Plan Ahead">
            <ActiveThumb />
            {[['plan', 'Order Plan'], ['events', `Campus Events (${events.length})`]].map(([k, label]) => (
              <button key={k} type="button" role="tab" aria-selected={tab === k}
                      className={'period-tab' + (tab === k ? ' is-active' : '')} onClick={() => setTab(k)}>
                {label}
              </button>
            ))}
          </div>
          <OrderAheadInfo />
        </div>
        <div className="modal-grow">
          {tab === 'events'
            ? <UpcomingEvents events={events}
                              onPlan={ev => {
                                const i = windows.findIndex(x => x.kind === 'event' && x.label === ev.name
                                  && x.end === ev.end);
                                if (i >= 0) { setPick(i); setTab('plan'); }
                              }} />
            : windows.length
              ? <OrderPlan data={data} w={windows[Math.min(pick, windows.length - 1)]} windows={windows}
                           pick={pick} setPick={setPick} showAll={showAll} setShowAll={setShowAll}
                           onHistory={onHistory} />
              : <div className="empty">No enrollment, start of term or rush event in the next 12 months.</div>}
        </div>
      </>
    );
  }
  return (
    <Modal open onClose={onClose} width={1180} title="Busy Periods" className="ahead-modal">
      {body}
    </Modal>
  );
}

/** A selling rate: '0.33', '4.96', '22.4'. */
const rate = v => (v == null ? '—' : v < 10 ? v.toFixed(2) : v.toFixed(1));

/** How much more an item sold a day in this period than on a normal day:
 *  its average a day then over its average a day across the last year. */
const vsNormal = p => (p.past_per_day && p.avg_daily_demand ? p.past_per_day / p.avg_daily_demand : null);

/** A multiple of normal sales as the increase over them: 4.06 -> '+306%',
 *  0.8 -> '−20%'. 1,000% or more reads 'Over 1,000%', since past that it
 *  mostly reflects one bulk order on so few days. */
function increase(x) {
  const pct = (x - 1) * 100;
  if (pct >= 1000) return 'Over 1,000%';
  return `${pct < 0 ? '−' : '+'}${num(Math.abs(pct))}%`;
}

/** An item's increase in this period over a normal day: a gold tag from
 *  +50%, plain text below that. The two rates are in the tooltip. */
function VsNormal({ p }) {
  const x = vsNormal(p);
  if (x == null) return <span className="muted">—</span>;
  const tip = `${rate(p.past_per_day)} a day then, ${rate(p.avg_daily_demand)} a day normally`;
  return x >= 1.5
    ? <span className="tag tag--gold" title={tip}>{increase(x)}</span>
    : <span className="muted" title={tip}>{increase(x)}</span>;
}

/** Days from `today` to a period's first day, for reading: 'Under way',
 *  'Tomorrow', '12 days'. */
function startsIn(today, start) {
  const n = Math.round((new Date(`${start}T00:00:00`) - new Date(`${today}T00:00:00`)) / 86400000);
  if (n <= 0) return 'Under way';
  return n === 1 ? 'Tomorrow' : `${num(n)} days`;
}

/** The Order Plan tab: one busy period, its figures and its items. It opens
 *  on what sold most on the same period's days in earlier years (Dec 2026: a
 *  list of the items short of stock repeated Reorder Now), each with how much
 *  more it sold then than normally and its stock; "All" lists every item. */
function OrderPlan({ data, w, windows, pick, setPick, showAll, setShowAll, onHistory }) {
  const withVs = w.items.map(p => ({ ...p, vs_normal: vsNormal(p) }));
  const popular = withVs
    .filter(p => p.past_units > 0)
    .sort((a, b) => b.past_units - a.past_units || a.item_name.localeCompare(b.item_name))
    .map((p, n) => ({ ...p, rank: n + 1 }));
  const rows = showAll ? withVs : popular;
  const then = w.history_days
    ? `on the ${count(w.history_days, 'tallied day')} of past ${w.label}`
      + (w.history_from ? ` (${fmt(w.history_from, { month: 'short', year: 'numeric' })}`
        + ` – ${fmt(w.history_to, { month: 'short', year: 'numeric' })})` : '')
    : '';

  const columns = [
    ...(showAll ? [] : [{
      key: 'rank', label: '#', width: '5%',
      render: v => <span className={'rank' + (v <= 3 ? ' is-top' : '')}>{v}</span>,
    }]),
    {
      key: 'item_name', label: 'Item', strong: true, width: showAll ? '39%' : '34%',
      render: (v, p) => (
        <button type="button" className="item-link cell-trunc" title={`${v}: show its sales history`}
                onClick={() => onHistory?.(p)}>{v}</button>
      ),
    },
    {
      key: 'fsn_class', label: 'Class', width: '10%',
      render: v => (v ? <span className={`tag tag--${FSN_TONE[v] || 'info'}`}>{FSN_LABEL[v] || v}</span> : '—'),
    },
    {
      key: 'past_units', num: true, width: '12%',
      label: <span title={`Units sold ${then}`}>Sold Then</span>,
      render: v => (v ? num(v) : <span className="muted">—</span>),
    },
    {
      key: 'vs_normal', width: '15%',
      label: <span title={`How much more it sold a day ${then} than on a normal day this past year`}>
        Increased By</span>,
      render: (_v, p) => <VsNormal p={p} />,
    },
    {
      key: 'current_stock', label: 'On Hand', num: true, width: '10%',
      render: (v, p) => (v == null ? <span className="muted" title="No stock count yet">—</span>
        : <span title={stockNote(p)}>{num(v)}</span>),
    },
    {
      key: 'rush_order', label: 'Extra for Rush', num: true, width: '14%',
      render: (v, p) => (p.status === 'uncounted'
        ? <span className="muted" title={`The rush itself needs about ${num(Math.round(p.window_need))}, safety stock included`}>
            —</span>
        : v ? <b>{num(v)}</b> : <span className="muted">—</span>),
    },
  ];

  return (
    <>
      <div className="filter-row" style={{ marginBottom: 10 }}>
        <div className="filter-field">
          <label className="filter-field__label" htmlFor="oa-window">Busy Period</label>
          <SearchSelect id="oa-window" value={String(pick)} onChange={v => setPick(+v)} minWidth={300}
                        searchable={false}
                        options={windows.map((x, i) => ({
                          value: String(i),
                          label: `${x.label} · ${windowDates(x)}${x.estimated ? ' (estimated)' : ''}`,
                        }))} />
        </div>
      </div>

      {w.estimated && (
        <p className="hint" style={{ margin: '0 0 12px' }}>
          The school calendar is published to {withYear(data.calendar_end)}, so these dates are last
          year&rsquo;s{w.from_start ? <> ({windowDates({ start: w.from_start, end: shiftBack(w.end) })})</> : null} a year
          on.
        </p>
      )}

      <div className="avp-stats">
        <div className="avp-stat">
          <span className="avp-stat__label">Sold most then</span>
          {popular.length
            ? <span className="avp-stat__val avp-stat__val--name" title={popular[0].item_name}>
                {popular[0].item_name}
              </span>
            : <span className="avp-stat__val">—</span>}
        </div>
        <div className="avp-stat">
          <span className="avp-stat__label">Starts in</span>
          <span className="avp-stat__val">{startsIn(data.today, w.start)}</span>
        </div>
        <div className="avp-stat">
          <span className="avp-stat__label">Store sales increased by</span>
          <span className="avp-stat__val"
                title={w.history_days ? `Against a normal day, measured on ${count(w.history_days, 'tallied day')}` : undefined}>
            {w.lift ? increase(w.lift) : '—'}
          </span>
        </div>
      </div>

      <div className="topsellers__bar" style={{ marginBottom: 8 }}>
        <div className="period-tabs period-tabs--sm" role="tablist" aria-label="Which items">
          <ActiveThumb />
          {[[false, `Popular Then (${popular.length})`], [true, `All ${w.items.length}`]].map(([k, label]) => (
            <button key={label} type="button" role="tab" aria-selected={showAll === k}
                    className={'period-tab' + (showAll === k ? ' is-active' : '')} onClick={() => setShowAll(k)}>
              {label}
            </button>
          ))}
        </div>
      </div>
      {rows.length
        ? <DataTable key={`${pick}:${showAll}`} columns={columns} data={rows} pageSize={10} minWidth={980} />
        : <div className="empty">No sales were tallied on this period&rsquo;s days in past years.</div>}
    </>
  );
}

/** What each event's track record says, as a tag. */
const EVENT_TAG = {
  rush:    { tone: 'warn', text: 'Rush' },
  mixed:   { tone: 'info', text: 'Mixed' },
  quieter: { tone: 'ok',   text: 'Quieter' },
  unknown: { tone: null,   text: 'No data yet' },
};

/** Every campus event in the next year with how the store sold on it in past
 *  years, so staff know what is coming. Only a Rush event gets an order plan
 *  (below, in the Busy Period list); the rest are for awareness, because a
 *  campus event is as likely to sell less than a regular day as more. */
function UpcomingEvents({ events, onPlan }) {
  if (!events.length) return null;
  return (
    <div className="ahead-events">
      <div className="ahead-events__h">
        <span className="advisory__basis-label" style={{ margin: 0 }}>Upcoming campus events</span>
      </div>
      <div className="tbl__scroll">
        <table className="tbl ahead-events__tbl">
          <tbody>
            {events.map(ev => {
              const tag = EVENT_TAG[ev.tag] ?? EVENT_TAG.unknown;
              const planned = ev.tag === 'rush' && !ev.part_of;
              return (
                <tr key={`${ev.start}${ev.name}`}>
                  <td className="ahead-events__date">
                    {windowDates(ev)}
                    {ev.estimated && <span className="ahead-sub">estimated</span>}
                  </td>
                  <td><span className="cell-trunc" style={{ '--trunc': '360px' }} title={ev.name}>{ev.name}</span></td>
                  <td className="ahead-events__years">
                    {ev.years.length
                      ? ev.years.map(y => (
                        <span key={y.start} className={'ahead-year' + (y.value == null ? ' is-none' : '')}
                              title={y.value == null ? `${y.start.slice(0, 4)}: nothing tallied around it`
                                : `${y.start}: ${y.value.toFixed(2)}× a regular day over ${y.recorded_days} tallied day(s)`}>
                          {y.start.slice(0, 4)} <b>{y.value == null ? '—' : `${y.value.toFixed(1)}×`}</b>
                        </span>
                      ))
                      : <span className="muted">first time on record</span>}
                  </td>
                  <td className="ahead-events__tag">
                    {tag.tone
                      ? <span className={`tag tag--${tag.tone}`}>{tag.text}</span>
                      : <span className="muted">{tag.text}</span>}
                    {ev.part_of && <span className="ahead-sub">planned in {ev.part_of}</span>}
                    {planned && (
                      <button type="button" className="linkish" style={{ marginLeft: 8 }} onClick={() => onPlan(ev)}>
                        See the plan
                      </button>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}

/** The window a year back, for the "last year's dates" note. */
function shiftBack(iso) {
  return `${+iso.slice(0, 4) - 1}${iso.slice(4)}`;
}

function OrderAheadInfo() {
  return (
    <InfoTip label="How is this worked out?" width={440}>
      <div className="infotip__h">Order ahead of a busy period</div>
      <p>
        The reorder point is set for a regular day&rsquo;s sales, so it cannot see a rush coming. For each counted item,
        its stock is projected day by day up to the end of the busy period:
      </p>
      <ul className="infotip__bullets">
        <li>it sells its usual amount a day (ADUS), and the measured multiple of it on the busy days;</li>
        <li>whenever it reaches its reorder point, it is reordered as the Reorder table says, arriving a lead time later.</li>
      </ul>
      <p>
        <b>Reaches ROP</b> is the day that first happens. If the rush would still take the stock under its safety stock,
        <b> Extra for Rush</b> is the difference, ordered a lead time before the rush starts so it is on the shelf in time.
      </p>
      <p>
        The busy periods are enrollment, the start of the first term, and any campus event that sold well above a
        regular day every year it was tallied (Paskuhan). Other events are listed for awareness only.
      </p>
      <p>Stock is as of the last inventory count, as in the Reorder table.</p>
    </InfoTip>
  );
}

/** One line for the Overview's reorder banner: the next busy period and what
 *  it asks for, with the way to the full list. */
export function OrderAheadLine({ onOpen }) {
  const { data } = useData(getReorderSeason, []);
  const w = data?.available ? data.windows?.[0] : null;
  if (!w) return null;
  return (
    <div className="hero__ahead">
      <span className="hero__ahead-icon"><Icon name="cal" size={15} /></span>
      <span>
        <b>Next rush: {w.label}</b>, {w.estimated ? 'around ' : ''}{windowDates(w)}
        {w.estimated ? ' (estimated)' : ''} · <b>{num(w.n_reorder)}</b>{' '}
        {w.n_reorder === 1 ? 'item reaches its' : 'items reach their'} reorder point before it ends
        {' · '}
        {w.n_rush
          ? <><b className="is-crit">{num(w.n_rush)}</b> {w.n_rush === 1 ? 'needs' : 'need'} extra stock,
            order by {withYear(w.earliest_order_by)}</>
          : 'the regular reorders cover the rush'}
      </span>
      {onOpen && (
        <button type="button" className="linkish" onClick={onOpen}>
          Plan ahead <Icon name="arrow" size={12} />
        </button>
      )}
    </div>
  );
}
