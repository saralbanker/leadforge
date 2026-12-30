import React, { useState, useEffect, useCallback } from 'react';
import { CheckCircle2, Cpu, Edit3, RefreshCw, Sparkles, Save, AlertTriangle } from 'lucide-react';
import EmptyState from '../components/EmptyState';
import ErrorState from '../components/ErrorState';

export default function EmailStudioTab({ apiBase, initialProspectId, onChanged }) {
  const [templates, setTemplates] = useState([]);
  const [placeholders, setPlaceholders] = useState([]);
  const [selectedTemplateId, setSelectedTemplateId] = useState('');
  const [outreachTemplate, setOutreachTemplate] = useState(null);
  const [outreachPreview, setOutreachPreview] = useState(null);
  const showingOutreach = !!outreachTemplate && selectedTemplateId === outreachTemplate.id;
  const [tmplForm, setTmplForm] = useState({ name: '', subject_template: '', body_template: '', category: 'website_design', description: '' });

  const [prospects, setProspects] = useState([]);
  const [selectedProspectId, setSelectedProspectId] = useState(initialProspectId || '');
  const [drafts, setDrafts] = useState([]);
  const [activeDraft, setActiveDraft] = useState(null);
  const [editForm, setEditForm] = useState({ recipient_email: '', subject: '', body: '' });
  const [lmStatus, setLmStatus] = useState(null);

  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');

  const loadAll = useCallback(async () => {
    setError('');
    try {
      const [tRes, pRes, dRes, lRes] = await Promise.all([
        fetch(`${apiBase}/control-room/templates`),
        fetch(`${apiBase}/control-room/prospects?limit=200&review_status=APPROVED_FOR_DRAFT`),
        fetch(`${apiBase}/control-room/drafts`),
        fetch(`${apiBase}/control-room/lm/status`),
      ]);
      if (!tRes.ok) throw new Error('Could not load email templates.');
      const [tData, pData, dData, lData] = await Promise.all([tRes.json(), pRes.json(), dRes.json(), lRes.json()]);
      setTemplates(tData.items || []);
      setOutreachTemplate(tData.outreach_template || null);
      setPlaceholders(tData.allowed_placeholders || []);
      setProspects((pData.items || []).filter((p) => p.contact_email && p.exclusion_status === 'clear'));
      setDrafts(dData.items || []);
      setLmStatus(lData);
      const available = [tData.outreach_template, ...(tData.items || [])].filter(Boolean);
      const found = available.find((t) => t.id === selectedTemplateId) || available[0];
      if (found) {
        setSelectedTemplateId(found.id);
        setTmplForm({
          name: found.name,
          category: found.category,
          subject_template: found.subject_template || '',
          body_template: found.body_template,
          description: found.description || '',
        });
      }
    } catch (err) {
      setError(String(err.message || err));
    }
  }, [apiBase, selectedTemplateId]);

  useEffect(() => {
    loadAll();
  }, [loadAll]);

  useEffect(() => {
    if (initialProspectId) setSelectedProspectId(initialProspectId);
  }, [initialProspectId]);

  const selectTemplate = (tid) => {
    setSelectedTemplateId(tid);
    setOutreachPreview(null);
    const t = tid === outreachTemplate?.id ? outreachTemplate : templates.find((item) => item.id === tid);
    if (t) {
      setTmplForm({
        name: t.name,
        category: t.category,
        subject_template: t.subject_template,
        body_template: t.body_template,
        description: t.description || '',
      });
    }
  };

  const selectDraft = (d) => {
    setActiveDraft(d);
    setEditForm({ recipient_email: d.recipient_email, subject: d.subject, body: d.body });
  };

  const handlePreviewOutreach = async () => {
    setBusy(true);
    setError('');
    setOutreachPreview(null);
    try {
      const query = new URLSearchParams({ prospect_id: selectedProspectId });
      const res = await fetch(`${apiBase}/control-room/templates/first-touch/preview?${query}`);
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Could not preview the outreach email.');
      setOutreachPreview({ prospectId: selectedProspectId, subject: data.subject, body: data.body });
    } catch (err) {
      setError(String(err.message || err));
    } finally {
      setBusy(false);
    }
  };

  const handleSaveTemplate = async () => {
    setBusy(true);
    setError('');
    setMessage('');
    try {
      const path = showingOutreach ? 'first-touch/subject' : encodeURIComponent(selectedTemplateId);
      const res = await fetch(`${apiBase}/control-room/templates/${path}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(showingOutreach ? { subject: tmplForm.subject_template } : tmplForm),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Template validation failed');
      setMessage(showingOutreach ? 'Outreach subject saved.' : 'Template saved. Template edits do NOT authorize sending.');
      if (showingOutreach) {
        setOutreachPreview(null);
        onChanged?.();
      }
      await loadAll();
    } catch (err) {
      setError(String(err.message || err));
    } finally {
      setBusy(false);
    }
  };

  const handleGenerate = async (useLm) => {
    if (!selectedProspectId) {
      setError('Select a real recipient prospect first.');
      return;
    }
    setBusy(true);
    setError('');
    setMessage('');
    try {
      const res = await fetch(`${apiBase}/control-room/drafts/generate`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ prospect_id: selectedProspectId, template_id: selectedTemplateId, use_lm: useLm }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Draft generation failed');
      selectDraft(data.draft);
      setMessage(
        data.draft.lm_error
          ? `Draft created in ${data.draft.generation_mode} mode (LM note: ${data.draft.lm_error}).`
          : `Draft generated (${data.draft.generation_mode}). Does NOT authorize sending.`
      );
      await loadAll();
      onChanged?.();
    } catch (err) {
      setError(String(err.message || err));
    } finally {
      setBusy(false);
    }
  };

  const handleSaveEdit = async () => {
    if (!activeDraft) return;
    setBusy(true);
    setError('');
    setMessage('');
    try {
      const res = await fetch(`${apiBase}/control-room/drafts/${encodeURIComponent(activeDraft.id)}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(editForm),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Save edit failed');
      selectDraft(data.draft);
      setMessage('Manual edit saved and re-validated. Approval reset to PENDING_REVIEW.');
      await loadAll();
      onChanged?.();
    } catch (err) {
      setError(String(err.message || err));
    } finally {
      setBusy(false);
    }
  };

  const handleReviewDraft = async (status) => {
    if (!activeDraft) return;
    setBusy(true);
    setError('');
    setMessage('');
    try {
      const res = await fetch(`${apiBase}/control-room/drafts/${encodeURIComponent(activeDraft.id)}/review`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ status, note: 'Reviewed in Email Studio (does not authorize sending)' }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Draft review failed');
      selectDraft(data.draft);
      setMessage(`Draft marked ${status}. Draft approval does NOT authorize sending.`);
      await loadAll();
      onChanged?.();
    } catch (err) {
      setError(String(err.message || err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '1.25rem', padding: '1.5rem' }}>
      {error && <ErrorState message={error} />}
      {message && (
        <div style={{ padding: '0.7rem 1rem', borderRadius: 8, background: 'rgba(20,184,166,0.1)', border: '1px solid rgba(20,184,166,0.3)', color: 'var(--color-accent)', fontSize: '0.84rem' }}>
          {message}
        </div>
      )}

      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(360px, 1fr))', gap: '1.25rem' }}>
        <section className="panel">
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '0.75rem' }}>
            <h2 className="panel-title" style={{ margin: 0, border: 'none', padding: 0 }}><Edit3 size={16} /> Email Templates</h2>
            <select className="form-input" aria-label="Email template" value={selectedTemplateId} onChange={(e) => selectTemplate(e.target.value)} style={{ width: 200, padding: '0.4rem' }}>
              {outreachTemplate && <option value={outreachTemplate.id}>{outreachTemplate.name}</option>}
              {templates.map((t) => <option key={t.id} value={t.id}>{t.name}</option>)}
            </select>
          </div>
          {showingOutreach ? (
            <>
              <div className="form-group">
                <label className="form-label" htmlFor="outreach-tmpl-subject">Subject line</label>
                <input id="outreach-tmpl-subject" className="form-input" value={tmplForm.subject_template}
                  aria-describedby="outreach-subject-help" onChange={(e) => setTmplForm({ ...tmplForm, subject_template: e.target.value })} />
                <small id="outreach-subject-help">Leave blank to use each approved draft’s subject.</small>
              </div>
              <div className="form-group">
                <label className="form-label" htmlFor="outreach-tmpl-body">Body Template</label>
                <textarea id="outreach-tmpl-body" className="form-input" rows={16} value={outreachTemplate.body_template} readOnly />
              </div>
              <button className="btn-primary" disabled={busy || tmplForm.subject_template === outreachTemplate.subject_template}
                onClick={handleSaveTemplate} style={{ width: 'auto' }}>
                <Save size={14} /> Save subject
              </button>
            </>
          ) : (
            <>
              <div className="form-group">
                <label className="form-label" htmlFor="tmpl-subj">Subject Template</label>
                <input id="tmpl-subj" className="form-input" value={tmplForm.subject_template} onChange={(e) => setTmplForm({ ...tmplForm, subject_template: e.target.value })} />
              </div>
              <div className="form-group">
                <label className="form-label" htmlFor="tmpl-body">Body Template</label>
                <textarea id="tmpl-body" className="form-input" rows={10} value={tmplForm.body_template} onChange={(e) => setTmplForm({ ...tmplForm, body_template: e.target.value })} style={{ fontFamily: 'var(--mono-font)', fontSize: '0.8rem' }} />
              </div>
              <div style={{ fontSize: '0.74rem', color: 'var(--text-muted)', marginBottom: '0.75rem' }}>
                Allowed placeholders: {placeholders.map((p) => `{{${p}}}`).join(', ')}
              </div>
              <button className="btn-primary" disabled={busy} onClick={handleSaveTemplate} style={{ width: 'auto' }}>
                <Save size={14} /> Save Template
              </button>
            </>
          )}
        </section>

        <section className="panel">
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '0.75rem' }}>
            <h2 className="panel-title" style={{ margin: 0, border: 'none', padding: 0 }}><Sparkles size={16} /> {showingOutreach ? 'Recipient Preview' : 'Recipient Preview & Generator'}</h2>
            <button className="btn-secondary" onClick={loadAll}><RefreshCw size={13} /></button>
          </div>
          {!showingOutreach && (
            <div style={{ fontSize: '0.78rem', marginBottom: '0.75rem', padding: '0.5rem 0.75rem', borderRadius: 6, background: 'rgba(11,15,25,0.5)', border: '1px solid var(--border-color)' }}>
              <Cpu size={13} style={{ verticalAlign: 'middle', marginRight: 6 }} />
              LM: <strong>{lmStatus?.connected ? (lmStatus.model_available ? `${lmStatus.model} ready` : 'connected, no model pulled') : 'offline'}</strong>
              {lmStatus?.error ? <span style={{ color: '#f59e0b' }}> — {lmStatus.error}</span> : null}
            </div>
          )}
          <div className="form-group">
            <label className="form-label" htmlFor="draft-recipient">Real Recipient Prospect</label>
            <select id="draft-recipient" className="form-input" value={selectedProspectId} onChange={(e) => {
              setSelectedProspectId(e.target.value);
              setOutreachPreview(null);
            }}>
              <option value="">Select a prospect with email…</option>
              {prospects.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name} — {p.contact_email} ({p.email_category}{p.freemail_provider ? `/${p.freemail_provider}` : ''})
                </option>
              ))}
            </select>
          </div>
          {showingOutreach ? (
            <>
              <button className="btn-secondary" disabled={busy || !selectedProspectId} onClick={handlePreviewOutreach}>
                Preview outreach email
              </button>
              {outreachPreview?.prospectId === selectedProspectId && (
                <div className="form-group" style={{ marginTop: '0.75rem' }}>
                  <label className="form-label" htmlFor="outreach-preview-subject">Subject</label>
                  <input id="outreach-preview-subject" className="form-input" value={outreachPreview.subject || 'From approved draft'} readOnly />
                  <label className="form-label" htmlFor="outreach-preview">Personalized body</label>
                  <textarea id="outreach-preview" className="form-input" rows={12} value={outreachPreview.body} readOnly />
                </div>
              )}
            </>
          ) : (
            <div style={{ display: 'flex', gap: '0.6rem', flexWrap: 'wrap', marginBottom: '1rem' }}>
              <button className="btn-primary" disabled={busy || !selectedProspectId} onClick={() => handleGenerate(true)} style={{ width: 'auto' }}>
                <Sparkles size={14} /> Generate with Local LM
              </button>
              <button className="btn-secondary" disabled={busy || !selectedProspectId} onClick={() => handleGenerate(false)}>
                Template Only (No LM)
              </button>
            </div>
          )}

          {!activeDraft ? (
            !showingOutreach && <EmptyState icon={Edit3} message="Generate a draft or select one below to edit, validate, and review." />
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: '0.65rem' }}>
              <div style={{ display: 'flex', gap: '0.4rem', flexWrap: 'wrap', alignItems: 'center' }}>
                <span className={`status-badge ${activeDraft.status === 'APPROVED' ? 'status-badge-approved' : activeDraft.status === 'REJECTED' ? 'status-badge-failed' : 'status-badge-pending'}`}>{activeDraft.status}</span>
                <span className="status-badge status-badge-approved">{activeDraft.generation_mode}</span>
                {activeDraft.manual_edited && <span className="status-badge status-badge-pending">manually edited</span>}
              </div>
              <input className="form-input" value={editForm.recipient_email} onChange={(e) => setEditForm({ ...editForm, recipient_email: e.target.value })} placeholder="Recipient email" />
              <input className="form-input" value={editForm.subject} onChange={(e) => setEditForm({ ...editForm, subject: e.target.value })} placeholder="Subject" />
              <textarea className="form-input" rows={8} value={editForm.body} onChange={(e) => setEditForm({ ...editForm, body: e.target.value })} />

              <div style={{ padding: '0.65rem', borderRadius: 8, background: activeDraft.validation_valid ? 'rgba(16,185,129,0.08)' : 'rgba(239,68,68,0.08)', border: `1px solid ${activeDraft.validation_valid ? 'rgba(16,185,129,0.25)' : 'rgba(239,68,68,0.25)'}`, fontSize: '0.78rem' }}>
                <div style={{ fontWeight: 600, marginBottom: 4 }}>
                  {activeDraft.validation_valid ? 'Deterministic validation passed' : 'Validation blocked approval'}
                </div>
                {(activeDraft.validation?.errors || []).map((err, i) => (
                  <div key={i} style={{ color: '#f87171' }}><AlertTriangle size={11} style={{ verticalAlign: 'middle', marginRight: 4 }} />{err}</div>
                ))}
                {(activeDraft.validation?.warnings || []).map((w, i) => (
                  <div key={i} style={{ color: '#f59e0b' }}>Note: {w}</div>
                ))}
              </div>

              <div style={{ display: 'flex', gap: '0.5rem', flexWrap: 'wrap' }}>
                <button className="btn-secondary" disabled={busy} onClick={handleSaveEdit}><Save size={14} /> Save Edit</button>
                <button className="btn-primary" disabled={busy || !activeDraft.validation_valid} onClick={() => handleReviewDraft('APPROVED')} style={{ width: 'auto' }}>
                  <CheckCircle2 size={14} /> Approve Draft
                </button>
                <button className="btn-secondary" disabled={busy} onClick={() => handleReviewDraft('REJECTED')}>Reject</button>
              </div>
              <div style={{ fontSize: '0.72rem', color: 'var(--text-muted)' }}>
                Approving a draft only marks it eligible for reviewed batch preparation in Outreach. It never sends email.
              </div>
            </div>
          )}
        </section>
      </div>

      <section className="panel">
        <h2 className="panel-title">Drafts Queue ({drafts.length})</h2>
        {drafts.length === 0 ? (
          <EmptyState icon={Sparkles} message="No drafts created yet." />
        ) : (
          <div style={{ overflowX: 'auto' }}>
            <table className="data-table" style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.82rem' }}>
              <thead>
                <tr style={{ textAlign: 'left', borderBottom: '1px solid var(--border-color)', color: 'var(--text-muted)' }}>
                  <th style={{ padding: '0.5rem' }}>Recipient</th>
                  <th style={{ padding: '0.5rem' }}>Subject</th>
                  <th style={{ padding: '0.5rem' }}>Mode</th>
                  <th style={{ padding: '0.5rem' }}>Valid</th>
                  <th style={{ padding: '0.5rem' }}>Status</th>
                </tr>
              </thead>
              <tbody>
                {drafts.map((d) => (
                  <tr key={d.id} onClick={() => selectDraft(d)} style={{ borderBottom: '1px solid var(--border-color)', cursor: 'pointer', background: activeDraft?.id === d.id ? 'rgba(20,184,166,0.08)' : 'transparent' }}>
                    <td style={{ padding: '0.5rem' }}>{d.recipient_email}</td>
                    <td style={{ padding: '0.5rem' }}>{d.subject}</td>
                    <td style={{ padding: '0.5rem' }}>{d.generation_mode}{d.lm_status ? ` (${d.lm_status})` : ''}</td>
                    <td style={{ padding: '0.5rem', color: d.validation_valid ? '#10b981' : '#f87171' }}>{d.validation_valid ? 'PASS' : 'FAIL'}</td>
                    <td style={{ padding: '0.5rem' }}><span className={`status-badge ${d.status === 'APPROVED' ? 'status-badge-approved' : d.status === 'REJECTED' ? 'status-badge-failed' : 'status-badge-pending'}`}>{d.status}</span></td>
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
