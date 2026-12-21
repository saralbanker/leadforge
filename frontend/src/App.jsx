import React, { useState, useEffect, useCallback } from 'react';
import {
  Activity, Inbox, Mail, Send, Settings, Users, ShieldAlert,
} from 'lucide-react';
import ErrorState from './components/ErrorState';
import LoadingSpinner from './components/LoadingSpinner';
import OverviewTab from './control-room/OverviewTab';
import ProspectsTab from './control-room/ProspectsTab';
import EmailStudioTab from './control-room/EmailStudioTab';
import OutreachTab from './control-room/OutreachTab';
import InboxTab from './control-room/InboxTab';
import SettingsTab from './control-room/SettingsTab';

const API_BASE = import.meta.env.VITE_API_BASE || '/api';

export default function App() {
  const [activeTab, setActiveTab] = useState('overview');
  const [overview, setOverview] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [studioProspectId, setStudioProspectId] = useState('');

  const fetchOverview = useCallback(async () => {
    try {
      const res = await fetch(`${API_BASE}/control-room/overview`);
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || 'Failed to load Control Room overview');
      setOverview(json);
      setError('');
    } catch (err) {
      setError(String(err.message || err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchOverview();
  }, [fetchOverview]);

  const op = overview?.operational || {};
  const ws = overview?.workspace || {};

  const tabs = [
    { id: 'overview', label: 'Overview', Icon: Activity, badge: 0 },
    { id: 'prospects', label: 'Prospects', Icon: Users, badge: ws.prospects_pending || 0 },
    { id: 'email-studio', label: 'Email Studio', Icon: Mail, badge: ws.drafts_pending || 0 },
    { id: 'outreach', label: 'Outreach', Icon: Send, badge: ws.drafts_approved || 0 },
    { id: 'inbox', label: 'Inbox', Icon: Inbox, badge: (op.open_quarantines || []).length },
    { id: 'settings', label: 'Settings', Icon: Settings, badge: 0 },
  ];

  const handleDraftProspect = (prospect) => {
    setStudioProspectId(prospect.id);
    setActiveTab('email-studio');
  };

  return (
    <div style={{ minHeight: '100vh', display: 'flex', flexDirection: 'column' }}>
      <header className="header" style={{ flexWrap: 'wrap', gap: '1rem' }}>
        <div className="brand-container">
          <ShieldAlert className="brand-icon" />
          <div>
            <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
              <span className="brand-title">LeadForge Control Room</span>
              <span className="brand-badge">ORVION • LOCAL</span>
            </div>
            <div style={{ fontSize: '0.78rem', color: 'var(--text-muted)', marginTop: 2 }}>
              Ahmedabad industrial SME acquisition • Review & staging only (no live sending)
            </div>
          </div>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', flexWrap: 'wrap' }}>
          <span className="status-badge status-badge-pending">
            Daily: {op.daily_used ?? 0} / {op.daily_cap ?? 5}
          </span>
          <span className={`status-badge ${op.stopped ? 'status-badge-failed' : 'status-badge-approved'}`}>
            {op.stopped ? 'STOP ACTIVE' : `SANDBOX: ${op.state || 'idle'}`}
          </span>
          <span className="status-badge status-badge-failed">
            PROD DISABLED
          </span>
        </div>
      </header>

      <nav className="tab-bar" role="tablist" aria-label="Control Room workflows">
        {tabs.map(({ id, label, Icon, badge }) => (
          <button
            key={id}
            role="tab"
            aria-selected={activeTab === id}
            className={`tab ${activeTab === id ? 'tab-active' : ''}`}
            onClick={() => setActiveTab(id)}
          >
            <Icon size={14} />
            <span>{label}</span>
            {badge > 0 && (
              <span
                style={{
                  marginLeft: 4,
                  background: 'var(--color-accent)',
                  color: 'var(--bg-primary)',
                  borderRadius: 10,
                  padding: '1px 6px',
                  fontSize: '0.68rem',
                  fontWeight: 700,
                }}
              >
                {badge}
              </span>
            )}
          </button>
        ))}
      </nav>

      <main style={{ flexGrow: 1 }}>
        {error && activeTab === 'overview' && (
          <div style={{ padding: '1rem 1.5rem 0' }}>
            <ErrorState message={error} />
          </div>
        )}
        {loading && !overview && activeTab === 'overview' ? (
          <div style={{ padding: '2rem' }}>
            <LoadingSpinner label="Loading Control Room status…" />
          </div>
        ) : (
          <>
            {activeTab === 'overview' && (
              <OverviewTab data={overview} onRefresh={fetchOverview} onNavigate={setActiveTab} />
            )}
            {activeTab === 'prospects' && (
              <ProspectsTab apiBase={API_BASE} onDraftProspect={handleDraftProspect} onChanged={fetchOverview} />
            )}
            {activeTab === 'email-studio' && (
              <EmailStudioTab apiBase={API_BASE} initialProspectId={studioProspectId} onChanged={fetchOverview} />
            )}
            {activeTab === 'outreach' && (
              <OutreachTab apiBase={API_BASE} onChanged={fetchOverview} />
            )}
            {activeTab === 'inbox' && (
              <InboxTab apiBase={API_BASE} onChanged={fetchOverview} />
            )}
            {activeTab === 'settings' && (
              <SettingsTab apiBase={API_BASE} onChanged={fetchOverview} />
            )}
          </>
        )}
      </main>
    </div>
  );
}
