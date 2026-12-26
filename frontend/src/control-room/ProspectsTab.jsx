import React, { useState, useEffect, useCallback } from 'react';
import {
  CheckCircle2, Database, Globe, Mail, RefreshCw, Search, ShieldAlert, X,
} from 'lucide-react';
import EmptyState from '../components/EmptyState';
import ErrorState from '../components/ErrorState';
import LoadingSpinner from '../components/LoadingSpinner';
import ProspectExport from './ProspectExport';

export default function ProspectsTab({ apiBase, onDraftProspect, onChanged }) {
  const [items, setItems] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [search, setSearch] = useState('');
  const [reviewFilter, setReviewFilter] = useState('');
  const [emailFilter, setEmailFilter] = useState('');
  const [geoFilter, setGeoFilter] = useState('');
  const [eligibilityFilter, setEligibilityFilter] = useState('');
  const [eligEvidence, setEligEvidence] = useState('');
  const [selected, setSelected] = useState(null);
  const [busy, setBusy] = useState(false);

  const [city, setCity] = useState('Ahmedabad');
  const [category, setCategory] = useState('Industrial Boilers');
  const [limit, setLimit] = useState(15);

  const loadProspects = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const qs = new URLSearchParams();
      if (search.trim()) qs.set('search', search.trim());
      if (reviewFilter) qs.set('review_status', reviewFilter);
      if (emailFilter) qs.set('email_category', emailFilter);
      if (geoFilter) qs.set('geo_status', geoFilter);
      if (eligibilityFilter) qs.set('eligibility_status', eligibilityFilter);
      const res = await fetch(`${apiBase}/control-room/prospects?${qs.toString()}`);
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Failed to load prospects');
      setItems(data.items || []);
    } catch (err) {
      setError(String(err.message || err));
    } finally {
      setLoading(false);
    }
  }, [apiBase, search, reviewFilter, emailFilter, geoFilter, eligibilityFilter]);

  useEffect(() => {
    loadProspects();
  }, [loadProspects]);

  const openDetail = async (id) => {
    setError('');
    try {
      const res = await fetch(`${apiBase}/control-room/prospects/${encodeURIComponent(id)}`);
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Failed to load evidence');
      setSelected(data);
    } catch (err) {
      setError(String(err.message || err));
    }
  };

  const handleReview = async (id, reviewStatus) => {
    setBusy(true);
    setError('');
    setMessage('');
    try {
      const res = await fetch(`${apiBase}/control-room/prospects/${encodeURIComponent(id)}/review`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ review_status: reviewStatus, note: 'Reviewed in Control Room (does not authorize sending)' }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Review update failed');
      setMessage(`Prospect marked ${reviewStatus}. Sending is NOT authorized.`);
      setSelected(data.prospect);
      await loadProspects();
      onChanged?.();
    } catch (err) {
      setError(String(err.message || err));
    } finally {
      setBusy(false);
    }
  };

  const handleImportExisting = async () => {
    setBusy(true);
    setError('');
    setMessage('');
    try {
      const res = await fetch(`${apiBase}/control-room/prospects/import-existing`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ limit: 500 }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Import failed');
      setMessage(`Reused existing DB records: ${data.imported} added, ${data.updated} updated, ${data.excluded_flagged} excluded.`);
      await loadProspects();
      onChanged?.();
    } catch (err) {
      setError(String(err.message || err));
    } finally {
      setBusy(false);
    }
  };

  const handleDiscover = async (e) => {
    e.preventDefault();
    setBusy(true);
    setError('');
    setMessage('');
    try {
      const res = await fetch(`${apiBase}/control-room/prospects/discover`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ city, category, limit: Number(limit) || 15, enrich_websites: true, check_mx: false }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Discovery failed');
      if (data.status === 'blocked' || data.status === 'error') {
        setError(`Discovery ${data.status}: ${data.error}`);
      } else {
        setMessage(`IndiaMART (${category}, ${city}): ${data.counts.staged} staged, ${data.counts.duplicate} duplicates, ${data.counts.excluded} excluded.`);
      }
      await loadProspects();
      onChanged?.();
    } catch (err) {
      setError(String(err.message || err));
    } finally {
      setBusy(false);
    }
  };

  const handleEligibility = async (id, eligibilityStatus) => {
    setBusy(true);
    setError('');
    setMessage('');
    try {
      const res = await fetch(`${apiBase}/control-room/prospects/${encodeURIComponent(id)}/eligibility`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ eligibility_status: eligibilityStatus, evidence: eligEvidence.trim() }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Eligibility update failed');
      setSelected(data.prospect);
      setEligEvidence('');
      setMessage(`Eligibility set to ${eligibilityStatus}. Does NOT authorize sending.`);
      await loadProspects();
      onChanged?.();
    } catch (err) {
      setError(String(err.message || err));
    } finally {
      setBusy(false);
    }
  };

  const handleProjectUpdate = async (id, payload) => {
    setBusy(true);
    setError('');
    setMessage('');
    try {
      const res = await fetch(`${apiBase}/control-room/prospects/${encodeURIComponent(id)}/project`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Project update failed');
      setSelected(data.prospect);
      setMessage(`Project updated (${data.prospect.project_status}).`);
      await loadProspects();
      onChanged?.();
    } catch (err) {
      setError(String(err.message || err));
    } finally {
      setBusy(false);
    }
  };

  const handleEnrich = async (id) => {
    setBusy(true);
    setError('');
    setMessage('');
    try {
      const res = await fetch(`${apiBase}/control-room/prospects/${encodeURIComponent(id)}/enrich?check_mx=false`, {
        method: 'POST',
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Enrichment failed');
      setSelected(data.prospect);
      setMessage(`Website enrichment finished: ${data.enrichment.status}.`);
      await loadProspects();
      onChanged?.();
    } catch (err) {
      setError(String(err.message || err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '1.25rem', padding: '1.5rem' }}>
      <section className="panel">
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline', gap: '0.75rem', flexWrap: 'wrap' }}>
          <h2 className="panel-title"><Search size={16} /> Source & Reuse Prospects (Ahmedabad)</h2>
          <ProspectExport apiBase={apiBase} />
        </div>
        <form onSubmit={handleDiscover} style={{ display: 'flex', gap: '0.75rem', flexWrap: 'wrap', alignItems: 'flex-end' }}>
          <div>
            <label className="form-label" htmlFor="disc-city">City</label>
            <input id="disc-city" className="form-input" value={city} onChange={(e) => setCity(e.target.value)} style={{ width: 150 }} />
          </div>
          <div>
            <label className="form-label" htmlFor="disc-cat">Category</label>
            <input id="disc-cat" className="form-input" value={category} onChange={(e) => setCategory(e.target.value)} style={{ width: 220 }} />
          </div>
          <div>
            <label className="form-label" htmlFor="disc-limit">Limit</label>
            <input id="disc-limit" type="number" min={1} max={50} className="form-input" value={limit} onChange={(e) => setLimit(e.target.value)} style={{ width: 85 }} />
          </div>
          <button type="submit" className="btn-primary" disabled={busy} style={{ width: 'auto' }}>
            <Globe size={14} /> Discover IndiaMART
          </button>
          <button type="button" className="btn-secondary" disabled={busy} onClick={handleImportExisting}>
            <Database size={14} /> Reuse Existing DB
          </button>
        </form>
        <div style={{ fontSize: '0.78rem', color: 'var(--text-muted)', marginTop: '0.6rem' }}>
          Discoveries are staged for manual review only. Approving a prospect for drafting never authorizes sending.
        </div>
      </section>

      {error && <ErrorState message={error} />}
      {message && (
        <div style={{ padding: '0.7rem 1rem', borderRadius: 8, background: 'rgba(16,185,129,0.1)', border: '1px solid rgba(16,185,129,0.3)', color: '#10b981', fontSize: '0.84rem' }}>
          {message}
        </div>
      )}

      <section className="panel">
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '0.75rem', marginBottom: '1rem' }}>
          <div style={{ display: 'flex', gap: '0.6rem', flexWrap: 'wrap' }}>
            <input
              className="form-input"
              placeholder="Search name, email, domain, area…"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              style={{ width: 240, padding: '0.5rem 0.75rem' }}
            />
            <select className="form-input" value={reviewFilter} onChange={(e) => setReviewFilter(e.target.value)} style={{ width: 175, padding: '0.5rem' }}>
              <option value="">All Review States</option>
              <option value="PENDING_REVIEW">Pending Review</option>
              <option value="APPROVED_FOR_DRAFT">Approved for Draft</option>
              <option value="HELD">Held</option>
              <option value="EXCLUDED">Excluded</option>
            </select>
            <select className="form-input" value={emailFilter} onChange={(e) => setEmailFilter(e.target.value)} style={{ width: 150, padding: '0.5rem' }}>
              <option value="">All Email Types</option>
              <option value="corporate">Corporate</option>
              <option value="freemail">Freemail (Review)</option>
              <option value="missing">Missing</option>
            </select>
            <select className="form-input" value={geoFilter} onChange={(e) => setGeoFilter(e.target.value)} style={{ width: 185, padding: '0.5rem' }}>
              <option value="">All Geography</option>
              <option value="ahmedabad_confirmed">Ahmedabad Confirmed</option>
              <option value="ahmedabad_uncertain">Ahmedabad Uncertain</option>
              <option value="outside_ahmedabad">Outside Ahmedabad</option>
            </select>
            <select className="form-input" value={eligibilityFilter} onChange={(e) => setEligibilityFilter(e.target.value)} style={{ width: 195, padding: '0.5rem' }}>
              <option value="">All Eligibility</option>
              <option value="eligible_permission">Eligible (Permission)</option>
              <option value="eligible_self_test">Eligible (Diagnostic)</option>
              <option value="held_provider_policy">Held (Provider Policy)</option>
              <option value="excluded">Excluded</option>
            </select>
          </div>
          <button className="btn-secondary" onClick={loadProspects}><RefreshCw size={14} /> Refresh</button>
        </div>

        {loading ? (
          <LoadingSpinner label="Loading prospects…" />
        ) : items.length === 0 ? (
          <EmptyState icon={Search} message="No prospects match your current filter. Click 'Reuse Existing DB' or run discovery." />
        ) : (
          <div style={{ overflowX: 'auto' }}>
            <table className="data-table" style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.83rem' }}>
              <thead>
                <tr style={{ textAlign: 'left', borderBottom: '1px solid var(--border-color)', color: 'var(--text-muted)' }}>
                  <th style={{ padding: '0.55rem' }}>Company</th>
                  <th style={{ padding: '0.55rem' }}>Area / Geo</th>
                  <th style={{ padding: '0.55rem' }}>Email & Provider</th>
                  <th style={{ padding: '0.55rem' }}>MX / Mailbox</th>
                  <th style={{ padding: '0.55rem' }}>Eligibility</th>
                  <th style={{ padding: '0.55rem' }}>Status</th>
                  <th style={{ padding: '0.55rem' }}>Actions</th>
                </tr>
              </thead>
              <tbody>
                {items.map((p) => (
                  <tr key={p.id} style={{ borderBottom: '1px solid var(--border-color)' }}>
                    <td style={{ padding: '0.55rem' }}>
                      <div style={{ fontWeight: 600 }}>{p.name}</div>
                      <div style={{ fontSize: '0.74rem', color: 'var(--text-muted)' }}>{p.category || '—'} {p.website_domain ? `• ${p.website_domain}` : '• no website'}</div>
                    </td>
                    <td style={{ padding: '0.55rem' }}>
                      <div>{p.area || p.city || '—'}</div>
                      <div style={{ fontSize: '0.72rem', color: p.geo_status === 'ahmedabad_confirmed' ? '#10b981' : '#f59e0b' }}>{p.geo_status}</div>
                    </td>
                    <td style={{ padding: '0.55rem' }}>
                      {p.contact_email ? (
                        <>
                          <div>{p.contact_email}</div>
                          <div style={{ fontSize: '0.72rem', color: p.email_category === 'freemail' ? '#f59e0b' : 'var(--text-muted)' }}>
                            {p.email_category}{p.freemail_provider ? ` (${p.freemail_provider} — review)` : ''}
                          </div>
                        </>
                      ) : <span style={{ color: 'var(--text-muted)' }}>missing</span>}
                    </td>
                    <td style={{ padding: '0.55rem', fontSize: '0.74rem' }}>
                      <div>MX: <strong>{p.domain_mx_status}</strong></div>
                      <div style={{ color: 'var(--text-muted)' }}>Mailbox: {p.mailbox_status}</div>
                    </td>
                    <td style={{ padding: '0.55rem', fontSize: '0.74rem' }}>
                      <span className={`status-badge ${p.eligibility_status === 'eligible_permission' || p.eligibility_status === 'eligible_self_test' ? 'status-badge-approved' : p.eligibility_status === 'excluded' ? 'status-badge-failed' : 'status-badge-pending'}`}>
                        {p.eligibility_status || 'held_provider_policy'}
                      </span>
                      {p.response_status && p.response_status !== 'none' && (
                        <div style={{ fontSize: '0.7rem', color: '#10b981', marginTop: 2 }}>{p.response_status}</div>
                      )}
                      {p.project_status && p.project_status !== 'none' && (
                        <div style={{ fontSize: '0.7rem', color: 'var(--color-accent)', marginTop: 2 }}>project: {p.project_status}</div>
                      )}
                    </td>
                    <td style={{ padding: '0.55rem' }}>
                      <span className={`status-badge ${p.review_status === 'APPROVED_FOR_DRAFT' ? 'status-badge-approved' : p.review_status === 'EXCLUDED' ? 'status-badge-failed' : 'status-badge-pending'}`}>
                        {p.review_status}
                      </span>
                      {p.exclusion_status !== 'clear' && (
                        <div style={{ fontSize: '0.7rem', color: '#f87171', marginTop: 2 }}>{p.exclusion_status}</div>
                      )}
                    </td>
                    <td style={{ padding: '0.55rem', whiteSpace: 'nowrap' }}>
                      <div style={{ display: 'flex', gap: '0.35rem' }}>
                        <button className="btn-secondary" style={{ padding: '0.3rem 0.55rem', fontSize: '0.75rem' }} onClick={() => openDetail(p.id)}>Evidence</button>
                        {p.review_status === 'APPROVED_FOR_DRAFT' && p.contact_email && (
                          <button className="btn-secondary" style={{ padding: '0.3rem 0.55rem', fontSize: '0.75rem', borderColor: 'var(--color-accent)', color: 'var(--color-accent)' }} onClick={() => onDraftProspect(p)}>
                            <Mail size={12} /> Draft
                          </button>
                        )}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {selected && (
        <div className="detail-drawer" role="dialog" aria-label="Prospect evidence">
          <div className="detail-drawer-backdrop" onClick={() => setSelected(null)} />
          <div className="detail-drawer-panel">
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '1rem' }}>
              <h3 style={{ fontSize: '1.1rem', fontWeight: 700 }}>{selected.name}</h3>
              <button className="btn-secondary" onClick={() => setSelected(null)} aria-label="Close evidence"><X size={16} /></button>
            </div>
            <div className="detail-section-title">Provenance & Qualification</div>
            <div className="detail-row"><span>Business ID:</span><strong>{selected.business_id}</strong></div>
            <div className="detail-row"><span>Source:</span><strong>{selected.source_provider} ({selected.source_type})</strong></div>
            <div className="detail-row"><span>Geography:</span><strong>{selected.geo_status}</strong></div>
            <div className="detail-row"><span>Email:</span><strong>{selected.contact_email || 'missing'}</strong></div>
            <div className="detail-row"><span>Email Category:</span><strong>{selected.email_category}{selected.freemail_provider ? ` (${selected.freemail_provider})` : ''}</strong></div>
            <div className="detail-row"><span>Domain MX:</span><strong>{selected.domain_mx_status}</strong></div>
            <div className="detail-row"><span>Mailbox Status:</span><strong>{selected.mailbox_status}</strong></div>
            <div className="detail-row"><span>Exclusion:</span><strong>{selected.exclusion_status}{selected.exclusion_reason ? ` — ${selected.exclusion_reason}` : ''}</strong></div>
            <div className="detail-row"><span>Outreach Eligibility:</span><strong>{selected.eligibility_status || 'held_provider_policy'}</strong></div>
            <div className="detail-row"><span>Eligibility Basis:</span><strong>{selected.eligibility_basis || '—'}</strong></div>
            <div className="detail-row"><span>Response:</span><strong>{selected.response_status || 'none'}</strong></div>
            <div className="detail-row"><span>Project:</span><strong>{selected.project_status || 'none'}</strong></div>
            <div className="detail-row"><span>Voluntary Testimonial / Case Study:</span><strong>{selected.testimonial_status || 'none'} / {selected.case_study_status || 'none'}</strong></div>
            <div style={{ marginTop: '0.75rem', padding: '0.6rem', borderRadius: 8, background: 'rgba(11,15,25,0.45)', border: '1px solid var(--border-color)' }}>
              <div style={{ fontSize: '0.76rem', color: 'var(--text-muted)', marginBottom: 4 }}>Update Provider-Policy Eligibility (evidence required for eligible)</div>
              <div style={{ display: 'flex', gap: '0.4rem', flexWrap: 'wrap' }}>
                <input className="form-input" placeholder="Consent / opt-in evidence ref" value={eligEvidence} onChange={(e) => setEligEvidence(e.target.value)} style={{ flex: 1, minWidth: 160, padding: '0.35rem 0.6rem', fontSize: '0.78rem' }} />
                <button className="btn-secondary" style={{ fontSize: '0.74rem', padding: '0.35rem 0.55rem' }} disabled={busy} onClick={() => handleEligibility(selected.id, 'eligible_permission')}>Mark Eligible</button>
                <button className="btn-secondary" style={{ fontSize: '0.74rem', padding: '0.35rem 0.55rem' }} disabled={busy} onClick={() => handleEligibility(selected.id, 'held_provider_policy')}>Hold (Policy)</button>
              </div>
              <div style={{ display: 'flex', gap: '0.4rem', flexWrap: 'wrap', marginTop: 6 }}>
                <button className="btn-secondary" style={{ fontSize: '0.74rem', padding: '0.3rem 0.5rem' }} disabled={busy} onClick={() => handleProjectUpdate(selected.id, { project_status: 'active' })}>Start Free Project</button>
                <button className="btn-secondary" style={{ fontSize: '0.74rem', padding: '0.3rem 0.5rem' }} disabled={busy} onClick={() => handleProjectUpdate(selected.id, { project_status: 'completed' })}>Mark Completed</button>
                <button className="btn-secondary" style={{ fontSize: '0.74rem', padding: '0.3rem 0.5rem' }} disabled={busy} onClick={() => handleProjectUpdate(selected.id, { testimonial_status: 'voluntary_approved' })}>Voluntary Testimonial</button>
              </div>
            </div>
            {selected.products?.length > 0 && (
              <div style={{ marginTop: '0.75rem' }}>
                <div className="detail-section-title">Products / Offerings</div>
                <div style={{ fontSize: '0.82rem', color: 'var(--text-secondary)' }}>{selected.products.join(', ')}</div>
              </div>
            )}

            <div style={{ display: 'flex', gap: '0.5rem', flexWrap: 'wrap', margin: '1rem 0' }}>
              <button className="btn-primary" style={{ width: 'auto', padding: '0.5rem 0.85rem', fontSize: '0.8rem' }} disabled={busy || selected.exclusion_status === 'suppressed' || selected.exclusion_status === 'prior_contact'} onClick={() => handleReview(selected.id, 'APPROVED_FOR_DRAFT')}>
                <CheckCircle2 size={14} /> Approve for Draft
              </button>
              <button className="btn-secondary" disabled={busy} onClick={() => handleReview(selected.id, 'HELD')}>Hold</button>
              <button className="btn-secondary" disabled={busy} onClick={() => handleReview(selected.id, 'EXCLUDED')}>
                <ShieldAlert size={14} /> Exclude
              </button>
              {selected.website_url && (
                <button className="btn-secondary" disabled={busy} onClick={() => handleEnrich(selected.id)}>
                  <Globe size={14} /> Enrich Site
                </button>
              )}
            </div>

            <div className="detail-section-title">Recorded Evidence ({selected.evidence?.length || 0})</div>
            {(selected.evidence || []).map((ev) => (
              <div key={ev.id} style={{ padding: '0.6rem', borderRadius: 8, background: 'rgba(11,15,25,0.6)', border: '1px solid var(--border-color)', marginBottom: '0.5rem', fontSize: '0.78rem' }}>
                <div style={{ fontWeight: 600, color: 'var(--color-accent)' }}>{ev.kind} • {ev.evidence_ref}</div>
                <div style={{ color: 'var(--text-secondary)', marginTop: 2, wordBreak: 'break-all' }}>{ev.source_url}</div>
                <div style={{ marginTop: 4 }}>{ev.snippet}</div>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
