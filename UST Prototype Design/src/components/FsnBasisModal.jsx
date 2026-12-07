import { getFsnBasis } from '../services/dataService';
import useData from '../hooks/useData';
import Modal from './Modal';
import { Loading } from './Pending';
import { num, FSN_TONE, FSN_LABEL } from '../lib/format';

/**
 * How items are classed (panel comment: "support the FSN classification with
 * defined thresholds and references").
 *
 * The Classification page leaves the method out on purpose (see its header):
 * the store needs the groups, not the cutoffs. This dialog is where the method
 * is kept for anyone who asks why an item is in its group: each rule with the
 * number it uses, the 75th/80th/85th percentile check, and the items near the
 * cutoff. The manuscript's sources are left out to keep it short; the API
 * still returns them (catalog.FSN_REFERENCES) for the paper and the docs.
 *
 * Every figure comes from /api/fsn/basis, which runs the pipeline's own
 * classify() (scripts/step3_fsn_classification.py). Nothing is restated here,
 * so the dialog cannot drift from the classes it explains.
 */
const pct = v => `${Math.round(v * 1000) / 10}%`;
const ord = t => `${t}th`;

/** Mount it only while open: it fetches on mount. */
export default function FsnBasisModal({ onClose }) {
  const { data: b, error } = useData(getFsnBasis, [], null);

  return (
    <Modal
      open
      onClose={onClose}
      title="How Items Are Classed"
      subtitle="The rules behind Fast, Slow and Non-Moving, and the figures they use."
      width={820}
    >
      <div className="modal-grow" style={{ overflowY: 'auto', paddingRight: 4 }}>
        {error && <div className="empty">The classification basis could not be loaded.</div>}
        {!error && !b && <Loading label="Loading the classification basis…" />}
        {b && <Basis b={b} />}
      </div>
    </Modal>
  );
}

function Basis({ b }) {
  const r = b.rules;
  const primary = b.by_threshold.find(t => t.primary) ?? b.by_threshold[0];
  const others = b.by_threshold.filter(t => !t.primary).map(t => ord(t.percentile)).join(' and ');
  const nNon = primary?.N ?? 0;

  return (
    <div className="stack" style={{ gap: 18 }}>
      <section>
        <div className="section-h" style={{ marginBottom: 8 }}>The rules</div>
        <ol style={{ margin: 0, paddingLeft: 20, display: 'grid', gap: 7 }}>
          <li>
            <b>Selling rate.</b> Each item&rsquo;s average daily unit sales (ADUS): units sold divided
            by the days it was on the tally sheet, not calendar days. Sales estimated from a monthly
            total count for {r.imputed_weight === 0.5 ? 'half' : r.imputed_weight}
            {r.excludes_censored_days ? ', and days the item was out of stock are left out' : ''}.
          </li>
          <li>
            <span className={`tag tag--${FSN_TONE.F}`}>{FSN_LABEL.F}</span>{' '}
            A selling rate in the top {100 - r.primary_percentile}% of the catalogue
            (the {ord(r.primary_percentile)} percentile: at least <b>{primary?.cutoff.toFixed(2)}</b> units
            a day), and at least one sale in the last {r.stale_days} days.
          </li>
          <li>
            <span className={`tag tag--${FSN_TONE.S}`}>{FSN_LABEL.S}</span>{' '}
            Sold, but below the cutoff. An item above the cutoff with no sale in the
            last {r.stale_days} days is also Slow, so an old sales burst does not keep it Fast
            ({num(b.demoted_stale)} item{b.demoted_stale === 1 ? '' : 's'} now).
          </li>
          <li>
            <span className={`tag tag--${FSN_TONE.N}`}>{FSN_LABEL.N}</span>{' '}
            No recorded sales ({num(nNon)} items, {num(b.never_sold)} of them on the tally sheets
            but never sold).
          </li>
          <li>
            <span className="tag tag--hvl">Thin history</span>{' '}
            A Fast item with fewer than {r.hvl_min_dates} selling days. It stays Fast; the tag says
            there is less history behind it ({num(b.hvl)} item{b.hvl === 1 ? '' : 's'} now).
          </li>
        </ol>
        {b.window_end && (
          <p className="hint" style={{ marginTop: 8 }}>
            &ldquo;The last {r.stale_days} days&rdquo; ends on the last day anything sold: {b.window_end}.
          </p>
        )}
      </section>

      <section>
        <div className="section-h" style={{ marginBottom: 8 }}>Is the cutoff stable?</div>
        <p style={{ margin: '0 0 10px' }}>
          The same rules are run again at the {others} percentiles. If most items keep their group at
          all three, the {ord(r.primary_percentile)} percentile is confirmed.
        </p>
        <div style={{ overflowX: 'auto' }}>
          <table className="tbl">
            <thead>
              <tr>
                <th>Cutoff</th>
                <th className="num">Rate at least (units/day)</th>
                <th className="num">{FSN_LABEL.F}</th>
                <th className="num">{FSN_LABEL.S}</th>
                <th className="num">{FSN_LABEL.N}</th>
              </tr>
            </thead>
            <tbody>
              {b.by_threshold.map(t => (
                <tr key={t.percentile} className={t.primary ? 'strong' : undefined}>
                  <td className={t.primary ? 'strong' : undefined}>
                    {ord(t.percentile)} percentile{t.primary ? ' (used)' : ''}
                  </td>
                  <td className="num">{t.cutoff.toFixed(2)}</td>
                  <td className="num">{num(t.F)}</td>
                  <td className="num">{num(t.S)}</td>
                  <td className="num">{num(t.N)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {b.moving > 0 && (
          <p style={{ margin: '10px 0 0' }}>
            <b>{num(b.stable)} of {num(b.moving)}</b> items that sold ({pct(b.stable_share)}) keep their
            group at all three cutoffs,{' '}
            {b.confirmed
              ? <>so the {ord(r.primary_percentile)} percentile is confirmed.</>
              : <>which is not a majority: the {ord(r.primary_percentile)} percentile should be reviewed.</>}
            {' '}Non-Moving does not depend on the cutoff.
          </p>
        )}
        {!b.matches_last_update && (
          <p className="hint" style={{ marginTop: 8 }}>
            Tallies recorded since the last update would change the groups to the {ord(r.primary_percentile)} row
            above. The page still shows the last update&rsquo;s groups
            ({FSN_LABEL.F} {b.last_update.F}, {FSN_LABEL.S} {b.last_update.S}, {FSN_LABEL.N} {b.last_update.N});
            the next update applies the new ones.
          </p>
        )}
      </section>

      {b.borderline_count > 0 && (
        <details className="collapse">
          <summary>
            <span className="section-h">Borderline items</span>
            <span className="hint">
              {num(b.borderline_count)} item{b.borderline_count === 1 ? '' : 's'} change group between cutoffs:
              worth a check against what the store knows of them
            </span>
          </summary>
          <div style={{ overflowX: 'auto' }}>
            <table className="tbl">
              <thead>
                <tr>
                  <th>Item</th>
                  <th className="num">Rate (units/day)</th>
                  <th className="num">Selling days</th>
                  {r.thresholds.map(t => <th key={t}>{ord(t)}</th>)}
                </tr>
              </thead>
              <tbody>
                {b.borderline.map(i => (
                  <tr key={i.product_id}>
                    <td className="strong">{i.item_name}</td>
                    <td className="num">{i.adus.toFixed(2)}</td>
                    <td className="num">{num(i.selling_days)}</td>
                    {r.thresholds.map(t => {
                      const c = i.classes[String(t)];
                      return <td key={t}><span className={`tag tag--${FSN_TONE[c]}`}>{FSN_LABEL[c]}</span></td>;
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {b.borderline.length < b.borderline_count && (
            <p className="hint">The {b.borderline.length} with the highest selling rate are shown.</p>
          )}
        </details>
      )}
    </div>
  );
}
