import { useEffect, useMemo, useState } from 'react';
import { getEditLogs } from '../services/dataService';
import useData from '../hooks/useData';
import DataTable from '../components/DataTable';
import { Loading } from '../components/Pending';
import Icon from '../components/Icon';
import { displayUser, num, usDateTime } from '../lib/format';

/**
 * Logs: every change to, or removal of, a record already saved - a tally
 * entry, a stock count, a price, an event, a closure, a reorder setting -
 * by staff or by the admin, with the value before and after
 * (backend/edit_log.py, Edit_Log).
 *
 * The admin's page alone: the sidebar shows it only to the admin, and the
 * server refuses the log to anyone else, whatever the interface shows.
 *
 * Adding something new (a tally, an event, a first stock count) is not an
 * edit and is not listed; its own record already says who entered it.
 *
 * Every database backup is listed too (action 'backup'): Back up now, an
 * upload to Google Drive confirmed by hand, and the server's daily backup,
 * which has no user and shows as Automatic.
 *
 * Filters are applied by the server, which returns the newest LIMIT lines
 * that match; the table pages and sorts those.
 */
const LIMIT = 500;
const SEARCH_DELAY_MS = 250;
const ALL = '';

const ACTIONS = [
  { value: ALL, label: 'Everything' },
  { value: 'edit', label: 'Changes only' },
  { value: 'remove', label: 'Removals only' },
  { value: 'backup', label: 'Backups only' },
];

/** The tag beside a line's type: what kind of line it is. */
const ACTION_TAG = {
  edit: { cls: 'tag--info', label: 'Changed' },
  remove: { cls: 'tag--crit', label: 'Removed' },
  backup: { cls: 'tag--ok', label: 'Backup' },
};

/** getEditLogs, with a refused read (not the admin) thrown as an error. */
const loadLogs = params => getEditLogs(params).then(out => {
  if (out?.ok === false) throw new Error(out.error);
  return out;
});

export default function Logs() {
  const [q, setQ] = useState('');
  const [search, setSearch] = useState('');          // q, once typing pauses
  const [user, setUser] = useState(ALL);
  const [changeType, setChangeType] = useState(ALL);
  const [action, setAction] = useState(ALL);
  const [from, setFrom] = useState('');
  const [to, setTo] = useState('');
  const [refreshes, setRefreshes] = useState(0);

  useEffect(() => {
    const t = setTimeout(() => setSearch(q.trim()), SEARCH_DELAY_MS);
    return () => clearTimeout(t);
  }, [q]);

  const { data, loading, error } = useData(
    () => loadLogs({ q: search, user, change_type: changeType, action, from, to, limit: LIMIT }),
    [search, user, changeType, action, from, to, refreshes],
  );

  const entries = useMemo(
    () => (data?.entries ?? []).map(e => ({ ...e, rowKey: e.log_id })),
    [data],
  );
  const total = data?.total ?? 0;
  const filtered = !!(search || user || changeType || action || from || to);

  const clear = () => {
    setQ(''); setSearch(''); setUser(ALL); setChangeType(ALL); setAction(ALL); setFrom(''); setTo('');
  };

  const columns = [
    {
      // Date over time: on one line the pair outgrew the column and the time
      // was cut off behind an ellipsis.
      key: 'logged_at', label: 'Date', width: '118px',
      render: v => {
        const [day, time] = String(usDateTime(v)).split(' ');
        return (
          <span className="log__date">
            <span>{day}</span>
            {time && <span className="log__time">{time}</span>}
          </span>
        );
      },
    },
    {
      key: 'username', label: 'User', width: '132px',
      render: (v, row) => (
        <div className="log__user">
          <span className="log__name">
            {displayUser(v) || (row.action === 'backup' ? <span className="log__none">Automatic</span> : '—')}
          </span>
          {row.admin_confirmed && <span className="tag tag--gold" title="Made by staff with the admin's password">Admin confirmed</span>}
        </div>
      ),
    },
    {
      key: 'change_type', label: 'Type Change', width: '24%',
      render: (v, row) => (
        <div className="log__type">
          <span className="log__type-line">
            <span className="log__name">{v}</span>
            <span className={'tag ' + (ACTION_TAG[row.action] ?? ACTION_TAG.edit).cls}>
              {(ACTION_TAG[row.action] ?? ACTION_TAG.edit).label}
            </span>
          </span>
          {row.target && <span className="log__target">{row.target}</span>}
        </div>
      ),
    },
    { key: 'old_value', label: 'Old Value', render: v => v ?? <span className="log__none">—</span> },
    {
      key: 'new_value', label: 'New Value',
      render: (v, row) => (row.action === 'remove'
        ? <span className="log__none">Removed</span>
        : v ?? <span className="log__none">—</span>),
    },
  ];

  return (
    <div className="stack">
      <div className="card card__pad">
        <div className="card-h">
          <span className="section-h">Edit Logs</span>
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
            <span className="count-pill">
              <b>{num(total)}</b> {total === 1 ? 'entry' : 'entries'}{filtered ? ' match' : ''}
            </span>
            <button type="button" className="btn btn--ghost btn--sm" onClick={() => setRefreshes(n => n + 1)}
                    title="Load changes saved since this page opened">
              <Icon name="clock" size={13} /> Refresh
            </button>
          </span>
        </div>

        <p className="hint log__intro">
          Every change to or removal of a saved record, by staff or the admin, with its value before and
          after, and every backup of the database. Adding something new is not listed here.
        </p>

        <div className="filter-row">
          <div className="filter-field filter-field--grow">
            <label className="filter-field__label" htmlFor="lg-search">Search</label>
            <input id="lg-search" type="search" value={q} onChange={e => setQ(e.target.value)}
                   placeholder="Item, date or value…" />
          </div>
          <div className="filter-field">
            <label className="filter-field__label" htmlFor="lg-user">User</label>
            <select id="lg-user" value={user} onChange={e => setUser(e.target.value)}>
              <option value={ALL}>All Users</option>
              {(data?.users ?? []).map(u => <option key={u} value={u}>{displayUser(u)}</option>)}
            </select>
          </div>
          <div className="filter-field">
            <label className="filter-field__label" htmlFor="lg-type">Type Change</label>
            <select id="lg-type" value={changeType} onChange={e => setChangeType(e.target.value)}>
              <option value={ALL}>All Types</option>
              {(data?.change_types ?? []).map(t => <option key={t} value={t}>{t}</option>)}
            </select>
          </div>
          <div className="filter-field">
            <label className="filter-field__label" htmlFor="lg-action">Show</label>
            <select id="lg-action" value={action} onChange={e => setAction(e.target.value)}>
              {ACTIONS.map(a => <option key={a.value} value={a.value}>{a.label}</option>)}
            </select>
          </div>
          <div className="filter-field">
            <label className="filter-field__label" htmlFor="lg-from">From</label>
            <input id="lg-from" type="date" value={from} max={to || undefined}
                   onChange={e => setFrom(e.target.value)} />
          </div>
          <div className="filter-field">
            <label className="filter-field__label" htmlFor="lg-to">To</label>
            <input id="lg-to" type="date" value={to} min={from || undefined}
                   onChange={e => setTo(e.target.value)} />
          </div>
          {filtered && (
            <button type="button" className="btn btn--ghost btn--sm filter-row__clear" onClick={clear}>
              Clear
            </button>
          )}
        </div>

        {error && (
          <div className="notice notice--warn" role="alert" style={{ marginBottom: 12 }}>
            {error.message}
          </div>
        )}

        {!data && loading ? <Loading label="Loading the logs…" />
          : entries.length === 0 ? (
            !error && (
              <div className="empty">
                {filtered ? 'Nothing matches those filters.' : 'No edits or backups yet.'}
              </div>
            )
          ) : (
            <div className="log">
              <DataTable columns={columns} data={entries} pageSize={15} minWidth={820} />
            </div>
          )}

        {total > entries.length && entries.length > 0 && (
          <p className="hint" style={{ marginTop: 10 }}>
            Showing the latest {num(entries.length)} of {num(total)}. Narrow the dates or filters to see older ones.
          </p>
        )}
      </div>
    </div>
  );
}
