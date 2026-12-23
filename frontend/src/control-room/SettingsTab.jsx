import React, { useState, useEffect, useCallback } from 'react';
import { RefreshCw, Save, Settings, ShieldCheck } from 'lucide-react';
import ErrorState from '../components/ErrorState';
import LoadingSpinner from '../components/LoadingSpinner';

export default function SettingsTab({ apiBase, onChanged }) {
  const [settings, setSettings] = useState({});
  const [runtime, setRuntime] = useState(null);
  const [mailProvider, setMailProvider] = useState(null);
  const [edited, setEdited] = useState({});
  const [loading, setLoading] = useState(true);
  const [savingKey, setSavingKey] = useState('');
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const res = await fetch(`${apiBase}/control-room/settings`);
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || 'Failed to load settings');
      setSettings(json.settings || {});
      setRuntime(json.runtime || null);
      setMailProvider(json.mail_provider || null);
      const next = {};
      Object.entries(json.settings || {}).forEach(([k, v]) => {
        next[k] = v.value;
      });
      setEdited(next);
    } catch (err) {
      setError(String(err.message || err));
    } finally {
      setLoading(false);
    }
  }, [apiBase]);

  useEffect(() => {
    load();
  }, [load]);

  const handleSave = async (key) => {
    setSavingKey(key);
    setError('');
    setMessage('');
    try {
      const res = await fetch(`${apiBase}/control-room/settings/${encodeURIComponent(key)}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ value: String(edited[key] ?? '') }),
      });
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || 'Setting rejected');
      setMessage(`Saved '${key}'. Non-secret settings do not authorize sending.`);
      await load();
      onChanged?.();
    } catch (err) {
      setError(String(err.message || err));
    } finally {
      setSavingKey('');
    }
  };

  if (loading && !runtime) return <div style={{ padding: '1.5rem' }}><LoadingSpinner label="Loading non-secret settings…" /></div>;

  const groups = [
    ['Business Filters & Discovery', (k) => k.startsWith('target.') || k.startsWith('policy.')],
    ['Local LM Adapter', (k) => k.startsWith('lm.')],
    ['Sender Identity & Compliance Footer', (k) => k.startsWith('outreach.')],
  ];

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '1.25rem', padding: '1.5rem' }}>
      {error && <ErrorState message={error} />}
      {message && (
        <div style={{ padding: '0.7rem 1rem', borderRadius: 8, background: 'rgba(16,185,129,0.1)', border: '1px solid rgba(16,185,129,0.3)', color: '#10b981', fontSize: '0.84rem' }}>
          {message}
        </div>
      )}

      <section className="panel">
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
          <h2 className="panel-title" style={{ margin: 0, border: 'none', padding: 0 }}><ShieldCheck size={16} /> Non-Secret Runtime Status</h2>
          <button className="btn-secondary" onClick={load}><RefreshCw size={13} /> Refresh</button>
        </div>
        <div style={{ display: 'flex', gap: '1.25rem', flexWrap: 'wrap', marginTop: '0.75rem', fontSize: '0.82rem' }}>
          <div>Workspace DB: <strong>{runtime?.workspace_db || '—'}</strong></div>
          <div>Operational DB: <strong>{runtime?.operational_db || 'not configured'}</strong></div>
          <div>Source DB: <strong>{runtime?.source_db || 'not configured'}</strong></div>
          <div>Mail Provider: <strong>{mailProvider?.provider || 'unconfigured'}</strong></div>
          <div>SMTP: <strong>{mailProvider?.smtp_host || '—'}:{mailProvider?.smtp_port || 465} ({mailProvider?.security || 'implicit_tls'})</strong></div>
          <div>IMAP: <strong>{mailProvider?.imap_host || '—'}:{mailProvider?.imap_port || 993} ({mailProvider?.security || 'implicit_tls'})</strong></div>
          <div>From: <strong>{mailProvider?.from_display || mailProvider?.sender_address || '—'}</strong></div>
          <div>Reply-To / Envelope: <strong>{mailProvider?.reply_to || '—'} / {mailProvider?.envelope_sender || '—'}</strong></div>
          <div>Mailbox Secret: <strong style={{ color: mailProvider?.credentials_configured ? '#10b981' : '#f59e0b' }}>{mailProvider?.credentials_configured ? 'PROVISIONED (hidden)' : 'NOT PROVISIONED'}</strong></div>
          <div>Gmail Auto-Fallback: <strong style={{ color: '#10b981' }}>DISABLED</strong></div>
          <div>Credentials Exposed: <strong style={{ color: '#10b981' }}>NO</strong></div>
          <div>Batch controls are available in <a href="#outreach">Outreach</a>.</div>
        </div>
      </section>

      {groups.map(([title, predicate]) => {
        const keys = Object.keys(settings).filter(predicate).sort();
        if (keys.length === 0) return null;
        return (
          <section className="panel" key={title}>
            <h2 className="panel-title"><Settings size={16} /> {title}</h2>
            <div style={{ display: 'flex', flexDirection: 'column', gap: '0.85rem' }}>
              {keys.map((key) => (
                <div key={key} style={{ display: 'grid', gridTemplateColumns: '240px 1fr auto', gap: '0.75rem', alignItems: 'center' }}>
                  <div>
                    <label htmlFor={'setting-'+key} style={{ fontWeight: 600, fontSize: '0.82rem' }}>{key}</label>
                    <div style={{ fontSize: '0.72rem', color: 'var(--text-muted)' }}>{settings[key].description}</div>
                  </div>
                  <input
                    id={'setting-'+key}
                    className="form-input"
                    value={edited[key] ?? ''}
                    onChange={(e) => setEdited({ ...edited, [key]: e.target.value })}
                  />
                  <button className="btn-secondary" disabled={savingKey === key} onClick={() => handleSave(key)}>
                    <Save size={13} /> {savingKey === key ? 'Saving…' : 'Save'}
                  </button>
                </div>
              ))}
            </div>
          </section>
        );
      })}
    </div>
  );
}
