import React, { useCallback, useEffect, useState } from 'react';
import {
  LayoutDashboard,
  Inbox,
  Mail,
  Send,
  Settings,
  Users,
  History,
  Menu,
  X,
  ChevronRight,
  Layers3,
  PanelLeft,
  RotateCw,
} from 'lucide-react';
import OverviewTab from './control-room/OverviewTab';
import ProspectsTab from './control-room/ProspectsTab';
import EmailStudioTab from './control-room/EmailStudioTab';
import OutreachTab from './control-room/OutreachTab';
import InboxTab from './control-room/InboxTab';
import SettingsTab from './control-room/SettingsTab';
import Sender, { SenderSetup } from './control-room/Sender';
import { ownerRequest, localWindow } from './control-room/ownerClient';
import './control-room/owner.css';

const API_BASE = import.meta.env.VITE_API_BASE || '/api';
const pages = [
  ['outreach', 'Outreach', Send],
  ['prospects', 'Prospects', Users],
  ['email-studio', 'Email studio', Mail],
  ['inbox', 'Inbox', Inbox],
  ['history', 'Send history', History],
  ['overview', 'Overview', LayoutDashboard],
  ['settings', 'Settings', Settings],
  ['advanced', 'Batch tools', Layers3],
];
const current = () => pages.find(([key]) => location.hash === '#' + key)?.[0] || 'outreach';

export default function App() {
  const [tab, changeTab] = useState(current);
  const [overview, setOverview] = useState(null);
  const [info, setInfo] = useState(null);
  const [error, setError] = useState('');
  const [prospect, setProspect] = useState('');
  const [open, setOpen] = useState(false);
  const [setup, setSetup] = useState(false);
  const [busy, setBusy] = useState(false);
  const navigate = (key) => {
    location.hash = key;
    setOpen(false);
  };
  const overviewRefresh = useCallback(async () => {
    try {
      const res = await fetch(API_BASE + '/control-room/overview');
      if (!res.ok) throw Error('Could not load the workspace.');
      setOverview(await res.json());
    } catch (e) {
      setError(e.message);
    }
  }, []);
  const refresh = useCallback(async () => {
    setBusy(true);
    try {
      if (localWindow) setInfo(await ownerRequest('status'));
      else {
        const [drafts, prospects] = await Promise.all(
          ['drafts?status=APPROVED', 'prospects?limit=500'].map(async (route) => {
            const res = await fetch(API_BASE + '/control-room/' + route);
            if (!res.ok) throw Error('Could not load approved drafts. Open the local LeadForge launcher.');
            return (await res.json()).items;
          }),
        );
        const companies = new Map(prospects.map((p) => [p.business_id, p]));
        setInfo({
          drafts: drafts
            .filter((d) => !d.sent_at && d.validation_valid)
            .map((d) => ({
              ...d,
              name: companies.get(d.business_id)?.name || d.recipient_email,
              email: d.recipient_email,
              available: companies.get(d.business_id)?.exclusion_status === 'clear',
            })),
        });
      }
      setError('');
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  }, []);
  useEffect(() => {
    const onHash = () => {
      changeTab(current());
      setOpen(false);
      window.scrollTo(0, 0);
    };
    window.addEventListener('hashchange', onHash);
    return () => window.removeEventListener('hashchange', onHash);
  }, []);
  useEffect(() => {
    refresh();
    if (tab === 'overview') overviewRefresh();
  }, [tab, refresh, overviewRefresh]);
  useEffect(() => {
    if (!localWindow) return;
    const timer = setInterval(refresh, info?.running ? 3000 : 30000);
    return () => clearInterval(timer);
  }, [info?.running, refresh]);
  const [, label, Icon] = pages.find(([key]) => key === tab);
  const senderReady = info?.configured && info?.profile;
  return (
    <div
      className="lf-app"
      onKeyDown={(e) => {
        if (e.key === 'Escape') setOpen(false);
      }}
    >
      {open && <button className="lf-shade" aria-label="Close menu" onClick={() => setOpen(false)} />}
      <aside className={'lf-side' + (open ? ' is-open' : '')}>
        <a className="lf-logo" href="#outreach" onClick={() => setOpen(false)}>
          <span>
            <Send size={21} strokeWidth={2.3} />
          </span>
          LeadForge
        </a>
        <button className="lf-icon lf-close" onClick={() => setOpen(false)} aria-label="Close navigation">
          <X />
        </button>
        <nav aria-label="Workspace">
          {pages.map(([key, name, Glyph], index) => (
            <React.Fragment key={key}>
              {index === 0 && <small>Workspace</small>}
              {index === 5 && <small>Manage</small>}
              <a
                href={'#' + key}
                aria-current={key === tab ? 'page' : undefined}
                onClick={() => setOpen(false)}
              >
                <Glyph size={18} />
                {name}
                {key === 'outreach' && info?.running && <span className="lf-dot" />}
              </a>
            </React.Fragment>
          ))}
        </nav>
        <div className="lf-sidefoot">
          {info?.running && (
            <button
              className="lf-btn danger"
              onClick={() =>
                ownerRequest('stop', {})
                  .then(refresh)
                  .catch((e) => setError(e.message))
              }
            >
              Stop sending
            </button>
          )}
          <button
            className="lf-profile"
            onClick={() => {
              setSetup(true);
              setOpen(false);
            }}
          >
            <span className="lf-initial">{info?.sender?.[0].toUpperCase() || 'O'}</span>
            <span>
              <b>{senderReady ? 'Sender account' : 'Owner workspace'}</b>
              <em>{info?.sender || 'Set up sender'}</em>
            </span>
            <ChevronRight size={16} />
          </button>
        </div>
      </aside>
      <div className="lf-body">
        <header className="lf-bar">
          <button
            className="lf-icon lf-hamburger"
            aria-label="Open navigation"
            aria-expanded={open}
            onClick={() => setOpen(true)}
          >
            <Menu size={22} />
          </button>
          <div className="lf-crumb">
            <PanelLeft size={17} /> Workspace <ChevronRight size={14} />
          </div>
          <strong>{label}</strong>
          <button className="lf-account" onClick={() => setSetup(true)}>
            <i className={senderReady && info.status?.delivery?.authentication === 'reviewed' ? 'lf-dot' : 'lf-dot amber'} />
            {senderReady ? (info.status?.delivery?.authentication === 'reviewed' ? 'Sender reviewed' : 'Check sender') : 'Set up sender'}
          </button>
          <button
            className="lf-icon"
            aria-label="Refresh"
            title="Refresh"
            onClick={() => {
              refresh();
              if (tab === 'overview') overviewRefresh();
            }}
          >
            <RotateCw size={17} className={busy ? 'lf-spin' : ''} />
          </button>
        </header>
        {error && (
          <div className="lf-alert" role="alert">
            {error}
          </div>
        )}
        <main>
          <div hidden={tab !== 'outreach' && tab !== 'history'}>
            <Sender
              info={info}
              refresh={refresh}
              navigate={navigate}
              showSetup={() => setSetup(true)}
              historyPage={tab === 'history'}
            />
          </div>
          {tab !== 'outreach' && tab !== 'history' && (
            <div className="lf-legacy">
              <h1>
                <Icon size={24} />
                {label}
              </h1>
              {tab === 'overview' && (
                <OverviewTab data={overview} onRefresh={overviewRefresh} onNavigate={navigate} />
              )}
              {tab === 'prospects' && (
                <ProspectsTab
                  apiBase={API_BASE}
                  onDraftProspect={(p) => {
                    setProspect(p.id);
                    navigate('email-studio');
                  }}
                  onChanged={refresh}
                />
              )}
              {tab === 'email-studio' && (
                <EmailStudioTab apiBase={API_BASE} initialProspectId={prospect} onChanged={refresh} />
              )}
              {tab === 'advanced' && <OutreachTab apiBase={API_BASE} onChanged={refresh} />}
              {tab === 'inbox' && <InboxTab apiBase={API_BASE} onChanged={refresh} />}
              {tab === 'settings' && <SettingsTab apiBase={API_BASE} onChanged={refresh} />}
            </div>
          )}
        </main>
      </div>
      {setup && <SenderSetup info={info} refresh={refresh} close={() => setSetup(false)} />}
    </div>
  );
}
