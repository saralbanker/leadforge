import React from 'react';
import {
  Activity, AlertTriangle, CheckCircle2, Clock, Cpu, Mail,
  RefreshCw, ShieldAlert, ShieldCheck, Users, FileText,
} from 'lucide-react';
import MetricCard from '../components/MetricCard';
import ProgressBar from '../components/ProgressBar';
import EmptyState from '../components/EmptyState';

const stateBadgeClass = (state) => {
  if (state === 'ready' || state === 'complete') return 'status-badge status-badge-sent';
  if (state === 'waiting' || state === 'idle') return 'status-badge status-badge-pending';
  return 'status-badge status-badge-failed';
};

export default function OverviewTab({ data, onRefresh, onNavigate }) {
  const op = data?.operational || {};
  const ws = data?.workspace || {};
  const camp = data?.campaign || {};
  const lm = data?.lm || {};
  const mp = data?.mail_provider || {};
  const cap = op.daily_cap || 5;
  const used = op.daily_used || 0;

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '1.25rem', padding: '1.5rem' }}>
      {(op.stopped || op.cmp34_blocking || !op.configured) && (
        <div className="delivery-failure-banner" role="alert">
          <ShieldAlert size={20} style={{ flexShrink: 0, marginTop: 2 }} />
          <div>
            <strong>
              {!op.configured
                ? 'Operational SQLite store not configured'
                : op.cmp34_blocking
                  ? 'CMP-34 global hold is active'
                  : 'STOP is active — sending is held'}
            </strong>
            <div style={{ marginTop: 4 }}>
              {op.reason || 'Production scheduling is disabled. All reviews and drafts stay staged without authorizing outreach.'}
            </div>
          </div>
        </div>
      )}

      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '0.75rem' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', flexWrap: 'wrap' }}>
          <span className={stateBadgeClass(op.state)}>
            {op.state || 'unconfigured'}
          </span>
          <span className="status-badge status-badge-pending">
            mode: {op.mode || 'none'}
          </span>
          <span className="status-badge status-badge-failed">
            {data?.production_enabled ? 'Owner mode' : 'Sending disabled'}
          </span>
          <span className="status-badge status-badge-approved">
            provider: {mp.provider || 'unconfigured'}
          </span>
          {mp.sender_address && (
            <span className="status-badge status-badge-pending">
              from: {mp.sender_address}
            </span>
          )}
        </div>
        <button className="btn-secondary" onClick={onRefresh}>
          <RefreshCw size={14} /> Refresh
        </button>
      </div>

      <div className="metric-grid" style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(185px, 1fr))', gap: '1rem' }}>
        <MetricCard Icon={Clock} value={`${used} / ${cap}`} label="Daily Quota (Loop 1)" accent="#14b8a6" />
        <MetricCard
          Icon={CheckCircle2}
          value={`${camp.occupied_slots ?? 0} / ${camp.capacity_max ?? 5}`}
          label={camp.intake_paused ? 'Projects (Intake Paused)' : 'Free Website Projects'}
          accent={camp.intake_paused ? '#f59e0b' : '#10b981'}
        />
        <MetricCard Icon={Users} value={ws.prospects_eligible ?? 0} label="Policy-Eligible" accent="#10b981" />
        <MetricCard Icon={ShieldAlert} value={ws.prospects_held_policy ?? 0} label="Draft Ready / Held (Policy)" accent="#f59e0b" />
        <MetricCard Icon={FileText} value={ws.drafts_approved ?? 0} label="Approved Drafts" accent="#14b8a6" />
        <MetricCard Icon={Mail} value={ws.prospects_interested ?? 0} label="Interested Businesses" accent="#10b981" />
        <MetricCard
          Icon={Cpu}
          value={lm.connected ? (lm.model_available ? 'Ready' : 'No Model') : 'Offline'}
          label="Local LM Adapter"
          accent={lm.connected && lm.model_available ? '#10b981' : '#f59e0b'}
        />
      </div>

      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(320px, 1fr))', gap: '1.25rem' }}>
        <section className="panel">
          <h2 className="panel-title"><ShieldCheck size={16} /> Readiness & Schedule</h2>
          <div style={{ display: 'flex', flexDirection: 'column', gap: '0.6rem', fontSize: '0.88rem' }}>
            <div className="detail-row"><span>Campaign / Offer:</span><strong>{camp.objective || 'PORTFOLIO_AND_REPUTATION'} · {camp.offer || 'FREE_WEBSITE_DEVELOPMENT'}</strong></div>
            <div className="detail-row"><span>Active Mail Provider:</span><strong>{mp.provider || 'unconfigured'} ({mp.smtp_host || '—'}:{mp.smtp_port || 465} / {mp.imap_host || '—'}:{mp.imap_port || 993})</strong></div>
            <div className="detail-row"><span>Sender Identity:</span><strong>{mp.from_display || mp.sender_address || '—'}</strong></div>
            <div className="detail-row"><span>Reply-To / Envelope:</span><strong>{mp.reply_to || '—'} / {mp.envelope_sender || '—'}</strong></div>
            <div className="detail-row"><span>Provider Credentials:</span><strong style={{ color: mp.credentials_configured ? '#10b981' : '#f59e0b' }}>{mp.credentials_configured ? 'Configured locally (hidden)' : 'Missing — provision locally'}</strong></div>
            {mp.quota?.hourly_cap && (
              <div className="detail-row"><span>Provider Quota ({mp.quota.plan}):</span><strong>{mp.quota.hourly_cap}/hr · {mp.quota.max_recipients_per_message} rcpt/msg · No Gmail fallback</strong></div>
            )}
            <div className="detail-row"><span>Voluntary Outcomes:</span><strong>{camp.voluntary_testimonials ?? 0} testimonials · {camp.approved_case_studies ?? 0} case studies</strong></div>
            <div className="detail-row"><span>Window (IST):</span><strong>{(op.window_ist || ['10:00', '17:00']).join('–')}</strong></div>
            <div className="detail-row"><span>Allowed Days:</span><strong>{(op.days || ['Mon', 'Tue', 'Wed', 'Thu', 'Fri']).join(', ')}</strong></div>
            <div className="detail-row"><span>Pacing:</span><strong>{op.pacing_seconds ?? 120}s durable interval</strong></div>
            <div className="detail-row"><span>Revision / Epoch:</span><strong>{op.revision ?? '—'} / {op.launch_epoch ?? '—'}</strong></div>
            <div className="detail-row"><span>Reconciliation:</span><strong>{op.reconciliation?.status || 'missing'}</strong></div>
            <div className="detail-row"><span>Open Quarantines:</span><strong>{(op.open_quarantines || []).length ? op.open_quarantines.join(', ') : 'None'}</strong></div>
            <div className="detail-row"><span>Unresolved Attempts:</span><strong>{op.unresolved_attempts ?? 0}</strong></div>
            <div style={{ marginTop: '0.5rem' }}>
              <ProgressBar value={used} max={cap} label="Daily quota used" />
            </div>
            <div style={{ display: 'flex', gap: '0.5rem', marginTop: '0.75rem', flexWrap: 'wrap' }}>
              <button className="btn-secondary" onClick={() => onNavigate('prospects')}>Review Prospects</button>
              <button className="btn-secondary" onClick={() => onNavigate('email-studio')}>Open Email Studio</button>
              <button className="btn-secondary" onClick={() => onNavigate('outreach')}>View Outreach & STOP</button>
            </div>
          </div>
        </section>

        <section className="panel">
          <h2 className="panel-title"><AlertTriangle size={16} /> Recent Errors & Warnings</h2>
          {(!data?.recent_errors || data.recent_errors.length === 0) ? (
            <EmptyState icon={CheckCircle2} message="No warnings or errors recorded." />
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: '0.6rem' }}>
              {data.recent_errors.map((err) => (
                <div key={err.id} style={{ padding: '0.6rem 0.75rem', borderRadius: 8, background: 'rgba(239,68,68,0.08)', border: '1px solid rgba(239,68,68,0.2)', fontSize: '0.82rem' }}>
                  <div style={{ fontWeight: 600, color: '#f87171' }}>{err.category}</div>
                  <div style={{ color: 'var(--text-primary)', marginTop: 2 }}>{err.message}</div>
                  <div style={{ color: 'var(--text-muted)', fontSize: '0.72rem', marginTop: 2 }}>{err.ts_utc}</div>
                </div>
              ))}
            </div>
          )}
        </section>
      </div>

      <section className="panel">
        <h2 className="panel-title"><Activity size={16} /> Recent Activity</h2>
        {(!data?.recent_activity || data.recent_activity.length === 0) ? (
          <EmptyState icon={Activity} message="No workspace activity yet. Import existing records or run discovery from Prospects." />
        ) : (
          <div style={{ overflowX: 'auto' }}>
            <table className="data-table" style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.84rem' }}>
              <thead>
                <tr style={{ textAlign: 'left', borderBottom: '1px solid var(--border-color)', color: 'var(--text-muted)' }}>
                  <th style={{ padding: '0.5rem' }}>Time (UTC)</th>
                  <th style={{ padding: '0.5rem' }}>Category</th>
                  <th style={{ padding: '0.5rem' }}>Message</th>
                </tr>
              </thead>
              <tbody>
                {data.recent_activity.map((item) => (
                  <tr key={item.id} style={{ borderBottom: '1px solid var(--border-color)' }}>
                    <td style={{ padding: '0.5rem', color: 'var(--text-muted)', whiteSpace: 'nowrap' }}>{item.ts_utc}</td>
                    <td style={{ padding: '0.5rem' }}><span className="status-badge status-badge-approved">{item.category}</span></td>
                    <td style={{ padding: '0.5rem' }}>{item.message}</td>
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
