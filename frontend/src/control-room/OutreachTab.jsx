import React, { useState, useEffect, useCallback } from 'react';
import { Clock, FileCheck, RefreshCw, ShieldAlert, ShieldCheck, PauseCircle, PlayCircle } from 'lucide-react';
import EmptyState from '../components/EmptyState';
import ErrorState from '../components/ErrorState';
import LoadingSpinner from '../components/LoadingSpinner';

export default function OutreachTab({ apiBase, onChanged }) {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [decision, setDecision] = useState('');
  const [campaign, setCampaign] = useState('');
  const [selectedDraftIds, setSelectedDraftIds] = useState([]);
  const [prepared, setPrepared] = useState(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const res = await fetch(`${apiBase}/control-room/outreach/status`);
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || 'Failed to load outreach status');
      setData(json);
      if (!campaign && json.campaigns?.length) setCampaign(json.campaigns[0].id);
    } catch (err) {
      setError(String(err.message || err));
    } finally {
      setLoading(false);
    }
  }, [apiBase, campaign]);

  useEffect(() => {
    load();
  }, [load]);

  const handleStopResume = async (action) => {
    if (!decision.trim()) {
      setError('Enter an explicit operator decision reason first.');
      return;
    }
    setBusy(true);
    setError('');
    setMessage('');
    try {
      const res = await fetch(`${apiBase}/control-room/outreach/${action}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ decision: decision.trim() }),
      });
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || `${action} refused`);
      setMessage(action === 'stop' ? 'STOP recorded in SQLite. Prior launches invalidated.' : 'Sandbox resumed. A fresh reviewed launch is still required before any dispatch.');
      setDecision('');
      await load();
      onChanged?.();
    } catch (err) {
      setError(String(err.message || err));
    } finally {
      setBusy(false);
    }
  };

  const toggleDraft = (id) => {
    setSelectedDraftIds((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));
  };

  const handlePrepareBatch = async () => {
    if (!campaign || selectedDraftIds.length === 0) {
      setError('Select a registered campaign and at least one approved draft.');
      return;
    }
    setBusy(true);
    setError('');
    setMessage('');
    try {
      const res = await fetch(`${apiBase}/control-room/outreach/prepare-batch`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ campaign, draft_ids: selectedDraftIds, daily_cap: data?.status?.daily_cap || 5 }),
      });
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || 'Batch preparation failed');
      setPrepared(json);
      setMessage(`Prepared reviewed batch '${json.launch}' (${json.message_count} messages). NOT authorized to send.`);
      onChanged?.();
    } catch (err) {
      setError(String(err.message || err));
    } finally {
      setBusy(false);
    }
  };

  const downloadBatch = () => {
    const url = URL.createObjectURL(new Blob([prepared.artifact], { type: 'application/json' }));
    const link = document.createElement('a');
    link.href = url;
    link.download = 'leadforge-batch.json';
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  if (loading && !data) return <div style={{ padding: '1.5rem' }}><LoadingSpinner label="Loading Loop 1 operational status…" /></div>;

  const sched = data?.status || {};

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '1.25rem', padding: '1.5rem' }}>
      {error && <ErrorState message={error} />}
      {message && (
        <div style={{ padding: '0.7rem 1rem', borderRadius: 8, background: 'rgba(20,184,166,0.1)', border: '1px solid rgba(20,184,166,0.3)', color: 'var(--color-accent)', fontSize: '0.84rem' }}>
          {message}
        </div>
      )}

      <section className="panel">
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '0.75rem' }}>
          <h2 className="panel-title" style={{ margin: 0, border: 'none', padding: 0 }}><ShieldAlert size={16} /> Loop 1 Authority, Caps & STOP Control</h2>
          <button className="btn-secondary" onClick={load}><RefreshCw size={14} /> Refresh</button>
        </div>
        {!data?.configured ? (
          <EmptyState icon={ShieldAlert} message={data?.error || 'No operational SQLite database configured.'} />
        ) : (
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(260px, 1fr))', gap: '1rem', marginTop: '1rem' }}>
            <div style={{ fontSize: '0.85rem', display: 'flex', flexDirection: 'column', gap: '0.4rem' }}>
              <div className="detail-row"><span>Mode:</span><strong>{sched.mode}</strong></div>
              <div className="detail-row"><span>State:</span><strong>{sched.state}</strong></div>
              <div className="detail-row"><span>STOP Active:</span><strong style={{ color: sched.stopped ? '#f87171' : '#10b981' }}>{sched.stopped ? 'YES (HELD)' : 'NO'}</strong></div>
              <div className="detail-row"><span>Owner sending:</span><strong style={{ color: '#f87171' }}>{sched.production_enabled ? 'Enabled' : 'Disabled'}</strong></div>
              <div className="detail-row"><Clock size={14} /><span>Schedule:</span><strong>{(sched.days || []).join('/')} {(sched.window_ist || []).join('–')} IST</strong></div>
              <div className="detail-row"><span>Daily Cap / Used:</span><strong>{sched.daily_used} / {sched.daily_cap} (max {sched.max_daily_cap})</strong></div>
              <div className="detail-row"><span>Pacing:</span><strong>{sched.pacing_seconds}s</strong></div>
            </div>
            <div style={{ display: 'flex', flexDirection: 'column', gap: '0.65rem' }}>
              <label className="form-label" htmlFor="stop-decision">Operator Decision Note (required for STOP/Resume)</label>
              <input id="stop-decision" className="form-input" value={decision} onChange={(e) => setDecision(e.target.value)} placeholder="e.g. Manual safety pause during review" />
              <div style={{ display: 'flex', gap: '0.6rem', flexWrap: 'wrap' }}>
                <button className="btn-secondary" disabled={busy} style={{ borderColor: '#f87171', color: '#f87171' }} onClick={() => handleStopResume('stop')}>
                  <PauseCircle size={14} /> Engage STOP
                </button>
                <button className="btn-secondary" disabled={busy || sched.mode !== 'sandbox'} onClick={() => handleStopResume('resume')}>
                  <PlayCircle size={14} /> Resume Sandbox
                </button>
              </div>
              <div style={{ fontSize: '0.74rem', color: 'var(--text-muted)' }}>
                Use Outreach to review and send an owner batch. This page manages rehearsal campaigns.
              </div>
            </div>
          </div>
        )}
      </section>

      <section className="panel">
        <h2 className="panel-title"><FileCheck size={16} /> Prepare Reviewed Batch (Read-Only Draft Input)</h2>
        <div style={{ display: 'flex', gap: '0.75rem', alignItems: 'flex-end', flexWrap: 'wrap', marginBottom: '0.75rem' }}>
          <div>
            <label className="form-label" htmlFor="batch-campaign">Frozen Campaign</label>
            <select id="batch-campaign" className="form-input" value={campaign} onChange={(e) => setCampaign(e.target.value)} style={{ width: 240 }}>
              <option value="">Select campaign…</option>
              {(data?.campaigns || []).map((c) => <option key={c.id} value={c.id}>{c.id} ({c.member_count} members)</option>)}
            </select>
          </div>
          <button className="btn-primary" disabled={busy || !data?.configured || selectedDraftIds.length === 0 || !campaign} onClick={handlePrepareBatch} style={{ width: 'auto' }}>
            <ShieldCheck size={14} /> Prepare Reviewed Batch ({selectedDraftIds.length})
          </button>
        </div>

        {(data?.approved_drafts || []).length === 0 ? (
          <EmptyState icon={FileCheck} message="No approved, unsent drafts in workspace. Approve drafts in Email Studio first." />
        ) : (
          <div style={{ display: 'flex', flexDirection: 'column', gap: '0.4rem' }}>
            {data.approved_drafts.map((d) => (
              <label key={d.id} style={{ display: 'flex', alignItems: 'center', gap: '0.6rem', padding: '0.5rem 0.7rem', borderRadius: 6, background: 'rgba(11,15,25,0.4)', border: '1px solid var(--border-color)', fontSize: '0.82rem', cursor: 'pointer' }}>
                <input type="checkbox" checked={selectedDraftIds.includes(d.id)} onChange={() => toggleDraft(d.id)} />
                <strong>{d.recipient_email}</strong>
                <span style={{ color: 'var(--text-secondary)' }}>{d.subject}</span>
                <span className={`status-badge ${d.eligibility_status === 'eligible_permission' || d.eligibility_status === 'eligible_self_test' ? 'status-badge-approved' : 'status-badge-pending'}`} style={{ marginLeft: 'auto' }}>
                  {d.eligibility_status || 'held_provider_policy'}
                </span>
                <span style={{ color: 'var(--text-muted)', fontSize: '0.74rem' }}>{d.business_id}</span>
              </label>
            ))}
          </div>
        )}

        {prepared && (
          <div style={{ marginTop: '1rem', padding: '0.85rem', borderRadius: 8, background: 'rgba(20,184,166,0.08)', border: '1px solid rgba(20,184,166,0.25)', fontSize: '0.8rem' }}>
            <div><strong>Batch Prepared (NOT authorized to send)</strong></div>
            <div>Launch: {prepared.launch} • Digest: <code>{prepared.reviewed_sha256}</code></div>
            <button className="btn-secondary" onClick={downloadBatch}>Download batch JSON</button>
          </div>
        )}
      </section>

      <section className="panel">
        <h2 className="panel-title">Attempts & Dispatch History</h2>
        {data?.counts && <p>{data.counts.attempts} recorded attempts · {data.counts.acceptances} SMTP acceptances</p>}
        {(!data?.attempts || data.attempts.length === 0) ? (
          <EmptyState icon={Clock} message="No attempts recorded in the operational store." />
        ) : (
          <div style={{ overflowX: 'auto' }}>
            <table className="data-table" style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.82rem' }}>
              <thead>
                <tr style={{ textAlign: 'left', borderBottom: '1px solid var(--border-color)', color: 'var(--text-muted)' }}>
                  <th style={{ padding: '0.5rem' }}>Recipient</th>
                  <th style={{ padding: '0.5rem' }}>Cohort / Step</th>
                  <th style={{ padding: '0.5rem' }}>State</th>
                  <th style={{ padding: '0.5rem' }}>Message-ID</th>
                </tr>
              </thead>
              <tbody>
                {data.attempts.map((a) => (
                  <tr key={a.id} style={{ borderBottom: '1px solid var(--border-color)' }}>
                    <td style={{ padding: '0.5rem' }}>{a.recipient}</td>
                    <td style={{ padding: '0.5rem' }}>{a.cohort} / T{a.step}</td>
                    <td style={{ padding: '0.5rem' }}><span className={`status-badge ${a.state === 'accepted' ? 'status-badge-sent' : a.state === 'rejected' ? 'status-badge-failed' : 'status-badge-pending'}`}>{a.state}</span></td>
                    <td style={{ padding: '0.5rem', fontSize: '0.74rem', color: 'var(--text-muted)' }}>{a.message_id || '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}
