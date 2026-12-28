import React, { useEffect, useRef, useState } from 'react';
import {
  ArrowLeft,
  ArrowRight,
  Check,
  ChevronLeft,
  ChevronRight,
  Clock3,
  CalendarDays,
  CircleCheck,
  Mail,
  Search,
  Send,
  X,
  Eye,
  UserRoundCog,
  Users,
  Inbox,
  ShieldCheck,
} from 'lucide-react';

import { activeSender, localWindow, ownerRequest, switchSender } from './ownerClient';

function DailyLimitInput({ defaultValue }) {
  return (
    <label>
      Daily email limit
      <input
        name="daily_cap"
        type="number"
        min="1"
        max={Number.MAX_SAFE_INTEGER}
        step="1"
        required
        defaultValue={defaultValue}
      />
    </label>
  );
}

function Modal({ title, close, children }) {
  const ref = useRef();
  useEffect(() => {
    const element = ref.current;
    element.showModal();
    return () => element.close();
  }, []);
  return (
    <dialog
      ref={ref}
      className="lf-modal"
      aria-label={title}
      onCancel={close}
      onClick={(e) => {
        if (e.target === ref.current) close();
      }}
    >
      <div>
        <header>
          <h2>{title}</h2>
          <button className="lf-icon" aria-label="Close" onClick={close}>
            <X size={20} />
          </button>
        </header>
        {children}
      </div>
    </dialog>
  );
}

function SenderReview({ diagnostic, provider, close, onReviewed }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function verify(event) {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    const file = fields.get('original');
    setBusy(true);
    setError('');
    try {
      if (!file.size || file.size > 256 * 1024) throw Error('Choose an original .eml up to 256 KiB.');
      const bytes = new Uint8Array(await file.arrayBuffer());
      let binary = '';
      for (const byte of bytes) binary += String.fromCharCode(byte);
      await ownerRequest('review-auth', {
        receiver: fields.get('receiver').trim(),
        original: btoa(binary),
        confirmed: fields.has('confirmed'),
      });
      await onReviewed();
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  }
  if (diagnostic === undefined) {
    return (
      <Modal title={`Verify ${provider} sender`} close={close}>
        <p>Restart Open LeadForge.sh and use the new window to verify this sender.</p>
      </Modal>
    );
  }
  return (
    <Modal title={`Verify ${provider} sender`} close={() => !busy && close()}>
      <form className="lf-form" onSubmit={verify}>
        <p>
          Your SMTP password signs you in. LeadForge also checks SPF, DKIM and DMARC in an email
          received directly from this sender.
        </p>
        {diagnostic ? (
          <div>
            <strong>{diagnostic.subject}</strong>
            <p>{new Date(diagnostic.sent_at).toLocaleString('en-IN', { timeZone: 'Asia/Kolkata' })} IST</p>
            <p>Sent copy {diagnostic.sent_confirmed ? 'confirmed' : 'missing'} · Reply {diagnostic.reply_received ? 'received' : 'pending'}</p>
            {!diagnostic.sent_confirmed && <p>{provider === 'SpaceMail'
              ? 'LeadForge will check the original message against the SpaceMail submission record.'
              : 'Wait for the mailbox monitor to confirm the diagnostic in Sent.'}</p>}
            {!diagnostic.reply_received && <p>Reply to the diagnostic and wait for the mailbox monitor.</p>}
          </div>
        ) : <p>Send an authorized diagnostic to a consenting test inbox and reply to it first.</p>}
        <label>
          Original message from the receiving inbox
          <input type="file" name="original" accept=".eml,message/rfc822" required />
          In Gmail, open the original message and choose More → Download message.
        </label>
        <label>
          Receiving server from Authentication-Results
          <input name="receiver" required placeholder="mx.google.com" maxLength={253} />
        </label>
        <label className="lf-confirm">
          <input type="checkbox" name="confirmed" required />
          I checked this original in the receiving mailbox and trust the named server’s results.
        </label>
        {error && <div className="lf-alert" role="alert">{error}</div>}
        <button className="lf-btn primary" disabled={busy || !diagnostic?.reply_received ||
          (provider === 'Gmail' && !diagnostic?.sent_confirmed)}>
          {busy ? 'Checking…' : 'Verify sender'}
        </button>
        <small>Verification keeps sending paused. Review the selected emails again before sending.</small>
      </form>
    </Modal>
  );
}

export function SenderSetup({ info, refresh, close }) {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');
  const [editing, setEditing] = useState(false);
  async function save(e) {
    e.preventDefault();
    const fields = Object.fromEntries(new FormData(e.currentTarget));
    if (fields.daily_cap) fields.daily_cap = Number(fields.daily_cap);
    setBusy(true);
    try {
      await ownerRequest('setup', fields);
      await refresh();
      close();
    } catch (e) {
      setErr(e.message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <Modal title="Sender account" close={close}>
      {!localWindow ? (
        <p>
          Launch <b>Open LeadForge.sh</b> from the project folder to set up an account and send from this
          computer. This window can preview drafts only.
        </p>
      ) : info?.configured && info.profile && !editing ? (
        <>
          {Object.keys(info.senders || {}).length > 1 && (
            <div className="lf-form">
              <label>
                Active sender
                <select value={activeSender} disabled={info.running} onChange={(e) => switchSender(e.target.value)}>
                  {Object.entries(info.senders).map(([key, email]) => (
                    <option key={key} value={key}>{email}</option>
                  ))}
                </select>
              </label>
            </div>
          )}
          <p>
            <b>{info.sender}</b>
            <br />
            {info.host} · Login {info.login} · Reply-To {info.reply_to}
          </p>
          <p>Saved locally. The provider checks your credentials when a batch starts.</p>
          <button className="lf-btn" onClick={() => setEditing(true)}>
            Update SMTP password or port
          </button>
          <button className="lf-btn primary" onClick={close}>
            Done
          </button>
        </>
      ) : (
        <form className="lf-form" onSubmit={save}>
          <p>
            Use an account that permits your outreach. Confirm your selection once before sending.
          </p>
          <label>
            {info?.configured ? "Registered sender and Reply-To" : "From email"}
            <input
              type="email"
              required
              name="sender"
              defaultValue={info?.reply_to || info?.sender}
              readOnly={info?.configured}
              placeholder="you@company.com"
            />
          </label>
          <label>
            SMTP login email (if different)
            <input type="email" name="login" defaultValue={info?.login} readOnly={info?.configured} />
          </label>
          <div className="lf-inline">
            <label>
              SMTP server
              <input
                name="host"
                required
                defaultValue={info?.host}
                readOnly={info?.configured}
                placeholder="smtp.provider.com"
              />
            </label>
            <label>
              Secure port
              <select name="port" defaultValue={info?.port || 465}>
                <option value="465">465 · TLS</option>
                <option value="587">587 · STARTTLS</option>
              </select>
            </label>
          </div>
          {!info?.configured && <DailyLimitInput />}
          <label>
            SMTP password
            <input required type="password" name="password" autoComplete="new-password" />
          </label>
          <p>
            Saved privately on this computer. Your sender and host are fixed at setup. Saving won’t send mail.
          </p>
          {err && (
            <div role="alert" className="lf-alert">
              {err}
            </div>
          )}
          <button className="lf-btn primary" disabled={busy}>
            {busy ? 'Saving…' : 'Save sender'}
          </button>
        </form>
      )}
    </Modal>
  );
}

function Plane() {
  return (
    <svg className="lf-plane" viewBox="0 0 178 104" fill="none" aria-hidden="true">
      <path
        d="M1 84c21-28 60-3 72-20 11-17-22-19-16 1 6 22 33 11 51-12"
        stroke="#55a88c"
        strokeWidth="1.7"
        strokeDasharray="4 5"
        strokeLinecap="round"
      />
      <path
        d="m87 39 78-27-27 68-19-22-13 11-2-20Z"
        fill="#0a6b51"
        stroke="#0a6b51"
        strokeLinejoin="round"
        strokeWidth="2"
      />
      <path d="m87 39 78-27-60 37Z" fill="#f5fffc" />
      <path d="m105 49 60-37-52 42-7 15Z" fill="#83cfad" />
      <path d="m113 54 52-42-27 68Z" fill="#29a577" />
      <path
        d="m87 39 78-27-27 68-19-22-13 11-2-20Z"
        stroke="#0a6b51"
        strokeLinejoin="round"
        strokeWidth="2"
      />
    </svg>
  );
}
function Email({ message }) {
  return (
    <article className="lf-email">
      <p>
        To <b>{message.recipient || message.email}</b>
      </p>
      <h3>{message.subject}</h3>
      <div>{message.body}</div>
    </article>
  );
}
function Progress({ info, navigate, reset }) {
  const s = info?.status || {};
  const states = s.batch?.states || {};
  const n = Object.values(states).reduce((a, b) => a + b, 0);
  const done = states.accepted || 0;
  return (
    <section className="lf-card lf-progress">
      <Mail size={34} />
      <h2>
        {info.running
          ? s.state === 'waiting'
            ? 'Waiting for the next send'
            : 'Sending emails'
          : s.state === 'complete'
            ? 'Batch complete'
            : 'Batch stopped'}
      </h2>
      <p>
        {done} of {n} accepted by the provider
      </p>
      <progress max={n || 1} value={done} />
      <p>
        {info.error ||
          (s.next_eligible_at
            ? 'Next email at ' +
              new Date(s.next_eligible_at * 1000).toLocaleTimeString('en-IN', { timeZone: 'Asia/Kolkata' }) +
              ' IST'
            : s.reason)}
      </p>
      {!info.running && (
        <button className="lf-btn primary" onClick={reset}>
          New batch
        </button>
      )}
      <button className="lf-link" onClick={() => navigate('history')}>
        View send history
      </button>
    </section>
  );
}
function HistoryPage({ info, navigate }) {
  return (
    <div className="lf-page">
      <div className="lf-heading">
        <h1>Send history</h1>
        <button className="lf-btn" onClick={() => navigate('outreach')}>
          Back to outreach
        </button>
      </div>
      <section className="lf-card lf-history">
        <h2>Recent attempts</h2>
        <p>Accepted means the provider took the email for delivery.</p>
        {!info?.attempts?.length && (
          <div className="lf-empty">
            <Inbox />
            No emails sent from this owner account yet.
          </div>
        )}
        {info?.attempts?.map((a, i) => (
          <div key={i} className="lf-attempt">
            <b>{a.recipient}</b>
            <span>
              {new Date(a.updated_at * 1000).toLocaleString('en-IN', { timeZone: 'Asia/Kolkata' })} IST
            </span>
            <strong className={a.failure ? "lf-refused" : ""}>{a.failure ? a.failure.category.replaceAll('_', ' ') : a.state === 'accepted' ? 'Accepted · outcome unknown' : a.state}</strong>
            {a.failure && <small className="lf-diagnostic">{a.failure.diagnostic}</small>}
          </div>
        ))}
      </section>
    </div>
  );
}

export default function Sender({ info, refresh, navigate, showSetup, historyPage }) {
  const [step, setStep] = useState(0);
  useEffect(() => {
    if (info?.running) setStep(3);
  }, [info?.running]);
  const [chosen, setChosen] = useState(null);
  const [search, setSearch] = useState('');
  const [page, setPage] = useState(0);
  const [peek, setPeek] = useState(null);
  const [verifying, setVerifying] = useState(false);
  const [basis, setBasis] = useState('');
  const [batch, setBatch] = useState(null);
  const [index, setIndex] = useState(0);
  const [review, setReview] = useState('');
  const [checked, setChecked] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [editingLimit, setEditingLimit] = useState(false);
  const [limitError, setLimitError] = useState('');
  const status = info?.status;
  const delivery = status?.delivery;
  const authReady = delivery?.authentication_ready;
  const spacemail = info?.host === 'mail.spacemail.com';
  const provider = spacemail ? 'SpaceMail' : info?.host === 'smtp.gmail.com' ? 'Gmail' : '';
  const needsVerification = !authReady && Boolean(provider);
  const finalCheck = step === (spacemail ? 1 : 2);
  const steps = spacemail ? ['Recipients', 'Review and send'] : ['Recipients', 'Review', 'Send'];
  const drafts = info?.drafts || [];
  const max = status ? Math.max(0, status.daily_cap - status.daily_used) : drafts.length;
  const ready = info?.configured && info?.profile;
  const eligible = drafts.filter((d) => d.available);
  const ids = (chosen || eligible.slice(0, spacemail ? max : Math.min(max, 5)).map((d) => d.id)).filter((id) =>
    eligible.some((d) => d.id === id),
  );
  const count = ids.length;
  const maxSelection = Math.min(max, eligible.length);
  const select = (n) => {
    setChosen(eligible.slice(0, n).map((d) => d.id));
    setSearch('');
    setPage(0);
  };
  const needBasis = !spacemail && drafts.some((d) => ids.includes(d.id) && d.needs_basis);
  const batchPermission = drafts.some((d) => ids.includes(d.id) && d.batch_permission);
  const filtered = drafts.filter((d) =>
    [d.email, d.name, d.subject].join(' ').toLowerCase().includes(search.trim().toLowerCase()),
  );
  const size = 6;
  const start = Math.min(page, Math.max(0, Math.ceil(filtered.length / size) - 1)) * size;
  const active = info?.running || step === 3;
  const total = batch && step ? batch.messages.length : count;
  const exceedsQuota = total > max;
  const reset = () => {
    setStep(0);
    setBatch(null);
    setChosen(null);
    setReview('');
    setChecked(false);
    setIndex(0);
    setError('');
    setPage(0);
    setSearch('');
  };
  const jump = (n) => {
    setStep(n);
    setError('');
    setChecked(false);
    window.scrollTo(0, 0);
  };
  const act = async (fn) => {
    setBusy(true);
    setError('');
    try {
      await fn();
      await refresh();
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  };
  async function saveLimit(event) {
    event.preventDefault();
    const daily_cap = Number(new FormData(event.currentTarget).get('daily_cap'));
    setBusy(true);
    setLimitError('');
    try {
      await ownerRequest('daily-limit', { daily_cap });
      setBatch(null);
      setChosen(null);
      setEditingLimit(false);
      await refresh();
    } catch (e) {
      setLimitError(e.message);
    } finally {
      setBusy(false);
    }
  }
  function prepare() {
    if (!ready) return showSetup();
    act(async () => {
      const result = await ownerRequest('preview', {
        ids,
        basis: needBasis ? basis.trim() : '',
        batch_permission: batchPermission,
      });
      setBatch(result);
      setIndex(0);
      jump(1);
    });
  }
  function send() {
    act(async () => {
      await ownerRequest('start', {
        digest: batch.reviewed_sha256,
        history: review.trim() || 'Owner confirmed checking prior sends, replies and opt-outs in the local window.',
        send_live: true,
        batch_permission: batch.batch_permission,
      });
      jump(3);
    });
  }
  if (historyPage) return <HistoryPage info={info} navigate={navigate} />;
  return (
    <div className="lf-page">
      <div className="lf-heading">
        <div>
          <h1>{active ? 'Batch progress' : ['New outreach', 'Review emails', 'Confirm send'][step]}</h1>
          <p>
            {active
              ? 'Keep the local launcher open while emails are sending.'
              : [
                  'Choose the businesses you want to email.',
                  'Check the exact copy for each business.',
                  'Review the sender and schedule before releasing this batch.',
                ][step]}
          </p>
        </div>
        {!active && (
          <ol className="lf-steps">
            {steps.map((label, i) => (
              <li key={label} className={i <= step ? 'filled' : ''}>
                <button
                  disabled={i >= step}
                  aria-current={i === step ? 'step' : undefined}
                  onClick={() => jump(i)}
                >
                  <span>{i < step ? <Check size={15} /> : i + 1}</span>
                  {label}
                </button>
              </li>
            ))}
          </ol>
        )}
      </div>
      {error && (
        <div className="lf-alert" role="alert">
          {error}
        </div>
      )}
      {info?.configured && (
        <section className="lf-readiness" aria-label="Delivery readiness">
          {delivery ? <>
            <div>
              <b>{delivery.authentication === 'smtp_login'
                ? 'Gmail sign-in at send time'
                : `Sender authentication ${delivery.authentication}`}</b>
              <span>{status.daily_used} / {status.daily_cap} used today</span>
              <span>{status.eligible} eligible before batch review</span>
              <span>{delivery.suppressed_addresses} addresses and {delivery.suppressed_domains} domains suppressed</span>
              <span>{delivery.permanent_bounces} permanent bounces from {delivery.accepted} accepted</span>
            </div>
            {delivery.authentication_issue && <details>
              <summary>View sender authentication rejection</summary>
              <p>{delivery.authentication_issue}</p>
            </details>}
            {needsVerification ? (
              <p>
                Sending is paused until you verify this sender.{' '}
                <button className="lf-link" onClick={() => setVerifying(true)}>Verify {provider} sender</button>
              </p>
            ) : !authReady && <p>Check SPF, aligned DKIM and DMARC in a received test message. Record the result with <code>review-owner-auth</code>.</p>}
            {spacemail && step === 0 && drafts.some((d) => ids.includes(d.id) && !d.eligible) && (
              <p>Keep only recipients who confirmed they want these emails. You can confirm opt-in during review.</p>
            )}
            {status.unresolved_attempts > 0 && <p>Resolve {status.unresolved_attempts} outstanding attempts before sending.</p>}
            {max === 0 && <p>Daily limit reached.</p>}
          </> : <p>Reopen the local launcher to load current delivery checks.</p>}
        </section>
      )}
      {active ? (
        <Progress info={info} navigate={navigate} reset={reset} />
      ) : (
        <div className="lf-grid">
          {step === 0 && (
            <div className="lf-mobile-next">
              <b>{count} selected</b>
              <button
                className="lf-btn primary"
                disabled={busy || (ready && (!count || exceedsQuota))}
                onClick={prepare}
              >
                {!ready ? 'Set up sender' : 'Review emails'}
                <ArrowRight size={16} />
              </button>
            </div>
          )}
          {step === 0 && (
            <section className="lf-card lf-list">
              <header className="lf-list-head">
                <h2>
                  Recipients <span>{drafts.length}</span>
                </h2>
                <label className="lf-search">
                  <Search size={16} />
                  <input
                    type="search"
                    aria-label="Search recipients"
                    placeholder="Search businesses"
                    value={search}
                    onChange={(e) => {
                      setSearch(e.target.value);
                      setPage(0);
                    }}
                  />
                </label>
              </header>
              <div className="lf-quick">
                <span>Quick select</span>
                {[5, 10, 15, 20].map((n) => (
                  <button
                    key={n}
                    disabled={n > max || n > eligible.length}
                    aria-pressed={n === count}
                    onClick={() => select(n)}
                  >
                    {n}
                  </button>
                ))}
                <button disabled={!maxSelection} onClick={() => select(maxSelection)}>
                  Select up to limit ({maxSelection})
                </button>
                <button className="lf-link" onClick={() => setChosen([])} disabled={!count}>
                  Clear
                </button>
              </div>
              <div className="lf-row lf-cols">
                <Users size={16} />
                <span>Business</span>
                <span>Email subject</span>
                <span>View</span>
              </div>
              {filtered.slice(start, start + size).map((d, i) => (
                <div className={'lf-row' + (ids.includes(d.id) ? ' selected' : '')} key={d.id}>
                  <input
                    type="checkbox"
                    id={'draft-' + d.id}
                    checked={ids.includes(d.id)}
                    disabled={!d.available || (!ids.includes(d.id) && count >= max)}
                    onChange={(e) =>
                      setChosen(e.target.checked ? [...ids, d.id] : ids.filter((id) => id !== d.id))
                    }
                  />
                  <label htmlFor={'draft-' + d.id}>
                    <span className={'lf-avatar tint' + ((start + i) % 6)}>
                      {d.name
                        .split(/\s+/)
                        .slice(0, 2)
                        .map((s) => s[0])
                        .join('')
                        .toUpperCase()}
                    </span>
                    <span>
                      <b>{d.name}</b>
                      <em>{d.email}</em>
                    </span>
                  </label>
                  <span title={d.subject}>{d.available ? d.subject : 'Permission required'}</span>
                  <button
                    className="lf-icon"
                    title="Preview email"
                    aria-label={'Preview email for ' + d.name}
                    onClick={() => setPeek(d)}
                  >
                    <Eye size={17} />
                  </button>
                </div>
              ))}
              {!filtered.length && (
                <div className="lf-empty">
                  <Mail size={30} />
                  {!info
                    ? 'Loading drafts…'
                    : search
                      ? 'No matching businesses'
                      : 'No approved drafts available'}
                  {info && (
                    <button
                      className="lf-link"
                      onClick={() => (search ? setSearch('') : navigate('email-studio'))}
                    >
                      {search ? 'Clear search' : 'Open email studio'}
                    </button>
                  )}
                </div>
              )}
              <footer>
                <span>
                  {filtered.length ? start + 1 : 0}–{Math.min(start + size, filtered.length)} of{' '}
                  {filtered.length} businesses
                </span>
                <button
                  className="lf-icon"
                  disabled={!start}
                  aria-label="Previous page"
                  onClick={() => setPage(start / size - 1)}
                >
                  <ChevronLeft size={17} />
                </button>
                <button
                  className="lf-icon"
                  disabled={start + size >= filtered.length}
                  aria-label="Next page"
                  onClick={() => setPage(start / size + 1)}
                >
                  <ChevronRight size={17} />
                </button>
              </footer>
            </section>
          )}
          {step > 0 && (
            <div className="lf-batch-review">
              {step === 1 && (
                <section className="lf-card lf-review">
                  <header>
                    <h2>
                      Email {index + 1} of {total}
                    </h2>
                    <button
                      className="lf-icon"
                      disabled={!index}
                      aria-label="Previous email"
                      onClick={() => setIndex(index - 1)}
                    >
                      <ChevronLeft size={19} />
                    </button>
                    <button
                      className="lf-icon"
                      disabled={index === total - 1}
                      aria-label="Next email"
                      onClick={() => setIndex(index + 1)}
                    >
                      <ChevronRight size={19} />
                    </button>
                  </header>
                  <Email message={batch.messages[index]} />
                  <div className="lf-pages">
                    {batch.messages.map((m, i) => (
                      <button
                        className="lf-icon"
                        key={m.draft_ref}
                        aria-current={index === i ? 'page' : undefined}
                        aria-label={'Review ' + m.recipient}
                        onClick={() => setIndex(i)}
                      >
                        {i + 1}
                      </button>
                    ))}
                  </div>
                </section>
              )}
              {finalCheck && (
                <section className="lf-card lf-final lf-form">
                  <h2>Final check</h2>
                  <p>
                    From <b>{batch.sender}</b> using {batch.smtp_host} · Reply-To {batch.reply_to}
                  </p>
                  <details>
                    <summary>Show {total} recipients</summary>
                    {batch.messages.map((m) => (
                      <p key={m.draft_ref}>{m.recipient}</p>
                    ))}
                  </details>
                  <label>
                    Contact history notes (optional)
                    <textarea
                      placeholder="Add any details about previous contact"
                      value={review}
                      maxLength={1024}
                      onChange={(e) => setReview(e.target.value)}
                    />
                  </label>
                  {info.offline ? (
                    <div className="lf-alert">Offline mode is on. Sending is disabled.</div>
                  ) : (
                    info.closed && (
                      <div className="lf-alert">
                        Sending closes at 5 PM IST on weekdays. Prepare a fresh batch on the next business day.
                      </div>
                    )
                  )}
                  {exceedsQuota && (
                    <div className="lf-alert" role="alert">
                      Only {max} emails remain in today's limit. Review a smaller batch.
                    </div>
                  )}
                </section>
              )}
            </div>
          )}
          <aside className={'lf-card lf-summary' + (step === 0 ? ' initial' : '')}>
            <div className="lf-summary-top">
              <h2>Batch summary</h2>
              <div>
                <b>{total}</b> {total === 1 ? 'email' : 'emails'}
              </div>
              <Plane />
            </div>
            <div className="lf-summary-body">
              <button className="lf-sender" onClick={showSetup}>
                <UserRoundCog size={18} />
                <span>
                  Sender<b>{ready ? info.sender : 'Set up sender'}</b>
                </span>
                <ChevronRight size={16} />
              </button>
              <div className="lf-detail">
                <CalendarDays />
                <span>
                  Sending window<b>Mon–Fri, 10 AM–5 PM IST</b>
                </span>
              </div>
              <div className="lf-detail">
                <Clock3 />
                <span>
                  Send interval<b>Every 2 minutes</b>
                </span>
              </div>
              {status && (
                <div className="lf-quota">
                  <div>
                    Daily limit <b>{status.daily_used} / {status.daily_cap} used</b>
                  </div>
                  <progress max={status.daily_cap} value={status.daily_used} />
                  <p>{max} remaining today</p>
                  {step === 0 && localWindow && (
                    <button className="lf-link" disabled={busy} onClick={() => {
                      setLimitError('');
                      setEditingLimit(true);
                    }}>
                      Edit daily limit
                    </button>
                  )}
                </div>
              )}
              {step === 0 && ready && needBasis && (
                <label className="lf-basis">
                  Provider approval reference (optional)
                  <textarea
                    maxLength={1024}
                    value={basis}
                    placeholder="Optional terms or approval reference"
                    onChange={(e) => setBasis(e.target.value)}
                  />
                </label>
              )}
              {step === 0 && ready && drafts.some((d) => !d.available) && (
                <p>Unavailable contacts need permission recorded in Prospects.</p>
              )}
              {step === 0 && (
                <button
                  className="lf-btn primary"
                  disabled={busy || (ready && (!count || count > max))}
                  onClick={prepare}
                >
                  {ready ? 'Review emails' : 'Set up sender'}
                  <ArrowRight size={17} />
                </button>
              )}
              {step === 1 && !spacemail && (
                <button className="lf-btn primary" onClick={() => jump(2)}>
                  Continue to send
                  <ArrowRight size={17} />
                </button>
              )}
              {finalCheck && needsVerification && (
                <button className="lf-btn primary" disabled={busy} onClick={() => setVerifying(true)}>
                  <ShieldCheck size={16} />
                  Verify sender to send
                </button>
              )}
              {finalCheck && authReady && (
                <div className="lf-form">
                  <label className="lf-confirm">
                    <input type="checkbox" checked={checked} onChange={(e) => setChecked(e.target.checked)} />
                    <span>
                      I checked for previous sends, replies and opt-outs.{' '}
                      {spacemail && batch.messages.some((m) => m.eligibility === 'held_provider_policy')
                        ? 'I confirmed these recipients opted in. '
                        : batch.batch_permission && 'I have permission to email these recipients. '}
                      I approve sending {total === 1 ? 'this email' : `these ${total} emails`}.
                    </span>
                  </label>
                </div>
              )}
              {finalCheck && !needsVerification && (
                <button
                  className="lf-btn primary"
                  disabled={busy || !checked || !authReady || info.offline || info.closed || exceedsQuota}
                  onClick={send}
                >
                  <Send size={16} />
                  Send {total} {total === 1 ? 'email' : 'emails'}
                </button>
              )}
              {step > 0 ? (
                <button className="lf-link" disabled={busy} onClick={() => jump(step - 1)}>
                  <ArrowLeft size={15} />
                  Back
                </button>
              ) : (
                <p className="lf-note">
                  <ShieldCheck size={15} />
                  Review before anything sends
                </p>
              )}
            </div>
          </aside>
        </div>
      )}
      {editingLimit && (
        <Modal title="Daily email limit" close={() => setEditingLimit(false)}>
          <form className="lf-form" onSubmit={saveLimit}>
            <DailyLimitInput defaultValue={status?.daily_cap} />
            {limitError && <div className="lf-alert" role="alert">{limitError}</div>}
            <button className="lf-btn primary" disabled={busy}>
              {busy ? 'Saving…' : 'Save daily limit'}
            </button>
          </form>
        </Modal>
      )}
      {verifying && (
        <SenderReview
          diagnostic={info.diagnostic}
          provider={provider}
          close={() => setVerifying(false)}
          onReviewed={async () => {
            setVerifying(false);
            if (step && batch) setChosen(batch.messages.map((message) => message.draft_ref));
            setBatch(null);
            setReview('');
            jump(0);
            await refresh();
          }}
        />
      )}
      {peek && (
        <Modal title="Email preview" close={() => setPeek(null)}>
          <Email message={peek} />
          <button className="lf-btn" onClick={() => setPeek(null)}>
            <CircleCheck size={16} />
            Done
          </button>
        </Modal>
      )}
    </div>
  );
}
