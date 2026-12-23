import React, { useState, useEffect, useCallback } from 'react';
import { Ban, Inbox, RefreshCw, ShieldAlert } from 'lucide-react';
import EmptyState from '../components/EmptyState';
import ErrorState from '../components/ErrorState';
import LoadingSpinner from '../components/LoadingSpinner';

export default function InboxTab({ apiBase, onChanged }) {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [view, setView] = useState('events');
  const [suppKind, setSuppKind] = useState('email');
  const [suppValue, setSuppValue] = useState('');
  const [suppClass, setSuppClass] = useState('UNSUBSCRIBE');
  const [suppEvidence, setSuppEvidence] = useState('');
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const res = await fetch(`${apiBase}/control-room/inbox`);
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || 'Failed to load inbox');
      setData(json);
    } catch (err) {
      setError(String(err.message || err));
    } finally {
      setLoading(false);
    }
  }, [apiBase]);

  useEffect(() => {
    load();
  }, [load]);

  const handleSuppress = async (e) => {
    e.preventDefault();
    setBusy(true);
    setError('');
    setMessage('');
    try {
      const res = await fetch(`${apiBase}/control-room/inbox/suppress`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ kind: suppKind, value: suppValue, classification: suppClass, evidence: suppEvidence }),
      });
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || 'Suppression refused');
      setMessage(`Recorded permanent suppression for ${suppKind}:${suppValue}.`);
      setSuppValue('');
      setSuppEvidence('');
      await load();
      onChanged?.();
    } catch (err) {
      setError(String(err.message || err));
    } finally {
      setBusy(false);
    }
  };

  if (loading && !data) return <div style={{ padding: '1.5rem' }}><LoadingSpinner label="Loading inbox & exclusions…" /></div>;

  const events = view === 'replies'
    ? data?.replies || []
    : view === 'bounces'
      ? data?.bounces || []
      : view === 'opt_outs'
        ? data?.opt_outs || []
        : view === 'opportunities'
          ? data?.opportunities || []
          : data?.all_events || [];

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '1.25rem', padding: '1.5rem' }}>
      {error && <ErrorState message={error} />}
      {message && (
        <div style={{ padding: '0.7rem 1rem', borderRadius: 8, background: 'rgba(16,185,129,0.1)', border: '1px solid rgba(16,185,129,0.3)', color: '#10b981', fontSize: '0.84rem' }}>
          {message}
        </div>
      )}

      {(data?.founder_alerts || []).length > 0 && (
        <section className="panel">
          <h2 className="panel-title"><ShieldAlert size={16} /> Founder Alerts ({data.founder_alerts.length})</h2>
          <div style={{ display: 'flex', flexDirection: 'column', gap: '0.45rem' }}>
            {data.founder_alerts.map((a) => (
              <div key={a.id} style={{ padding: '0.55rem 0.75rem', borderRadius: 6, background: a.category === 'founder_alert' ? 'rgba(16,185,129,0.1)' : 'rgba(239,68,68,0.08)', border: '1px solid var(--border-color)', fontSize: '0.82rem' }}>
                <strong>{a.category === 'founder_alert' ? 'INTERESTED' : 'OPT-OUT'}</strong> — {a.message}
                <div style={{ fontSize: '0.72rem', color: 'var(--text-muted)' }}>{a.ts_utc}</div>
              </div>
            ))}
          </div>
        </section>
      )}

      <section className="panel">
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '0.75rem', marginBottom: '1rem' }}>
          <h2 className="panel-title" style={{ margin: 0, border: 'none', padding: 0 }}><Inbox size={16} /> Replies, Bounces, Opt-Outs & Opportunities</h2>
          <div style={{ display: 'flex', gap: '0.4rem', flexWrap: 'wrap' }}>
            {[
              ['events', `All (${data?.all_events?.length || 0})`],
              ['replies', `Replies (${data?.counts?.replies || 0})`],
              ['bounces', `Bounces (${data?.counts?.bounces || 0})`],
              ['opt_outs', `Opt-outs (${data?.opt_outs?.length || 0})`],
              ['opportunities', `Opportunities (${data?.opportunities?.length || 0})`],
            ].map(([id, label]) => (
              <button key={id} className={view === id ? 'btn-primary' : 'btn-secondary'} style={{ width: 'auto', padding: '0.35rem 0.7rem', fontSize: '0.76rem' }} onClick={() => setView(id)}>{label}</button>
            ))}
            <button className="btn-secondary" onClick={load}><RefreshCw size={13} /></button>
          </div>
        </div>
        {events.length === 0 ? (
          <EmptyState icon={Inbox} message={data?.configured ? 'No mailbox events in this category.' : (data?.error || 'No operational SQLite database configured.')} />
        ) : (
          <div style={{ overflowX: 'auto' }}>
            <table className="data-table" style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.82rem' }}>
              <thead>
                <tr style={{ textAlign: 'left', borderBottom: '1px solid var(--border-color)', color: 'var(--text-muted)' }}>
                  <th style={{ padding: '0.5rem' }}>Time</th>
                  <th style={{ padding: '0.5rem' }}>Type</th>
                  <th style={{ padding: '0.5rem' }}>Recipient / From</th>
                  <th style={{ padding: '0.5rem' }}>Subject / Note</th>
                </tr>
              </thead>
              <tbody>
                {events.map((e) => (
                  <tr key={e.event_id} style={{ borderBottom: '1px solid var(--border-color)' }}>
                    <td style={{ padding: '0.5rem', whiteSpace: 'nowrap', color: 'var(--text-muted)' }}>{e.ts_utc}</td>
                    <td style={{ padding: '0.5rem' }}><span className="status-badge status-badge-pending">{e.event_type}</span></td>
                    <td style={{ padding: '0.5rem' }}>{e.recipient || e.from_addr || '—'}</td>
                    <td style={{ padding: '0.5rem' }}>{e.subject || e.note || e.dsn_status || '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(320px, 1fr))', gap: '1.25rem' }}>
        <section className="panel">
          <h2 className="panel-title"><Ban size={16} /> Record Verified Suppression (Sandbox)</h2>
          <form onSubmit={handleSuppress} style={{ display: 'flex', flexDirection: 'column', gap: '0.7rem' }}>
            <div style={{ display: 'flex', gap: '0.5rem' }}>
              <select className="form-input" value={suppKind} onChange={(e) => setSuppKind(e.target.value)} style={{ width: 120 }}>
                <option value="email">email</option>
                <option value="domain">domain</option>
              </select>
              <input className="form-input" required placeholder="address or domain" value={suppValue} onChange={(e) => setSuppValue(e.target.value)} />
            </div>
            <select className="form-input" value={suppClass} onChange={(e) => setSuppClass(e.target.value)}>
              {(data?.suppression_classifications || ['UNSUBSCRIBE', 'NEGATIVE_REPLY', 'HARD_BOUNCE_5XX']).map((c) => (
                <option key={c} value={c}>{c}</option>
              ))}
            </select>
            <input className="form-input" required placeholder="Evidence reference (required)" value={suppEvidence} onChange={(e) => setSuppEvidence(e.target.value)} />
            <button type="submit" className="btn-secondary" disabled={busy || !['sandbox', 'owner'].includes(data?.mode)} style={{ width: 'fit-content' }}>
              Record Suppression
            </button>
          </form>
        </section>

        <section className="panel">
          <h2 className="panel-title"><ShieldAlert size={16} /> Quarantines & Permanent Suppressions</h2>
          <div style={{ fontSize: '0.82rem', marginBottom: '0.6rem' }}>
            Open Quarantines: <strong>{(data?.quarantines || []).filter((q) => !q.resolution).length}</strong> • Permanent Suppressions: <strong>{data?.suppressions?.length || 0}</strong> • Prior Contacts: <strong>{data?.prior_contacts?.length || 0}</strong>
          </div>
          {(data?.quarantines || []).filter((q) => !q.resolution).map((q) => (
            <div key={q.id} style={{ padding: '0.55rem 0.7rem', borderRadius: 6, background: 'rgba(239,68,68,0.08)', border: '1px solid rgba(239,68,68,0.25)', marginBottom: '0.4rem', fontSize: '0.78rem' }}>
              <strong>{q.id}</strong>: {q.detail}
            </div>
          ))}
        </section>
      </div>
    </div>
  );
}
