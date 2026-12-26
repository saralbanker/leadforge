import React, { useRef, useState } from 'react';
import { Download } from 'lucide-react';

export default function ProspectExport({ apiBase }) {
  const endpoint = apiBase + '/control-room/prospect-exports';
  const dialog = useRef(null);
  const [summary, setSummary] = useState(null);
  const [quantity, setQuantity] = useState('');
  const [excludePrevious, setExcludePrevious] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const available = (excludePrevious ? summary?.new : summary?.total) ?? 0;
  const count = quantity === 'all' ? available : Number(quantity);
  const valid = Number.isSafeInteger(count) && count > 0 && count <= available;

  const request = async (path = '', options) => {
    const response = await fetch(endpoint + path, options);
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      throw new Error(typeof data.detail === 'string' ? data.detail : 'The export request failed. Try again.');
    }
    return response;
  };

  const refresh = async () => {
    const response = await request();
    const data = await response.json();
    setSummary(data);
    return data;
  };

  const open = async () => {
    setSummary(null);
    setQuantity('');
    setExcludePrevious(true);
    setError('');
    setMessage('');
    setBusy(true);
    dialog.current.showModal();
    try {
      const data = await refresh();
      setQuantity(data.new ? String(Math.min(20, data.new)) : '');
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const download = async (batch) => {
    setBusy(true);
    setError('');
    setMessage('');
    try {
      const response = batch
        ? await request('/' + encodeURIComponent(batch.id))
        : await request('', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ quantity: quantity === 'all' ? 'all' : count, exclude_previous: excludePrevious }),
          });
      const filename = response.headers.get('Content-Disposition')?.match(/filename="([^"]+)"/)?.[1];
      const url = URL.createObjectURL(await response.blob());
      const link = document.createElement('a');
      link.href = url;
      link.download = filename || 'leadforge-prospects.csv';
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      setMessage('CSV download started.');
    } catch (err) {
      setError(err.message);
    } finally {
      try {
        if (!batch) await refresh();
      } catch (err) {
        setSummary(null);
        setError(err.message);
      }
      setBusy(false);
    }
  };

  return (
    <>
      <button type="button" className="btn-primary" style={{ width: 'auto' }} onClick={open}>
        <Download size={14} /> Download CSV
      </button>
      <dialog ref={dialog} aria-labelledby="prospect-export-title"
        className="panel" style={{ margin: 'auto', width: 'min(35rem, calc(100vw - 2rem))', maxHeight: '85vh', overflow: 'auto' }}
        onCancel={(event) => { if (busy) event.preventDefault(); }}>
        <h2 id="prospect-export-title" className="panel-title">Download prospect CSV</h2>
        {summary && (
          <>
            <dl style={{ display: 'grid', gridTemplateColumns: '1fr auto', gap: '0.3rem 1rem' }}>
              <dt>Total eligible email addresses</dt><dd>{summary.total}</dd>
              <dt>Previously exported eligible addresses</dt><dd>{summary.previously_exported}</dd>
              <dt>New addresses available for export</dt><dd>{summary.new}</dd>
            </dl>
            {!available && (
              <p>No addresses available for this selection. {summary.total
                ? 'All eligible addresses have already been exported.'
                : 'Gmail exports require documented contact permission.'}</p>
            )}
          </>
        )}
        {!summary && busy && <p role="status">Loading export availability…</p>}
        <form onSubmit={(event) => { event.preventDefault(); if (valid && !busy) download(); }}>
          <fieldset disabled={busy || !summary} style={{ border: 0, padding: 0, margin: '1rem 0' }}>
            <label className="form-label" htmlFor="csv-quantity">Export quantity</label>
            <input id="csv-quantity" className="form-input" type="number" min={1} max={available || undefined}
              step={1} required value={quantity === 'all' ? (available || '') : quantity}
              onChange={(event) => setQuantity(event.target.value)} />
            <div style={{ display: 'flex', gap: '0.4rem', flexWrap: 'wrap', margin: '0.6rem 0' }}>
              {[20, 50, 100, 'all'].map((option) => (
                <button key={option} type="button" className="btn-secondary"
                  aria-pressed={quantity === String(option)}
                  disabled={option === 'all' ? !available : option > available}
                  onClick={() => setQuantity(String(option))}>
                  {option === 'all' ? 'All' : option}
                </button>
              ))}
            </div>
            <label>
              <input type="checkbox" checked={excludePrevious}
                onChange={(event) => setExcludePrevious(event.target.checked)} />
              {' '}Exclude previously exported addresses
            </label>
            {available > 0 && quantity !== '' && !valid && <p>Enter a whole number from 1 to {available}.</p>}
          </fieldset>
          {error && <p role="alert">{error}</p>}
          {message && <p role="status">{message}</p>}
          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '0.5rem' }}>
            <button type="button" className="btn-secondary" disabled={busy}
              onClick={() => dialog.current.close()}>Cancel</button>
            <button type="submit" className="btn-primary" style={{ width: 'auto' }} disabled={busy || !valid}>
              Download
            </button>
          </div>
        </form>
        {summary && (
          <details style={{ marginTop: '1rem' }}>
            <summary>Export history</summary>
            {summary.history.length ? (
              <table style={{ width: '100%' }}>
                <thead><tr><th scope="col">Batch date</th><th scope="col">Quantity</th><th scope="col">File</th></tr></thead>
                <tbody>
                  {summary.history.map((batch) => (
                    <tr key={batch.id}>
                      <td>{new Date(batch.exported_at_utc).toLocaleString()}</td>
                      <td>{batch.actual_count}</td>
                      <td><button type="button" className="btn-secondary" disabled={busy}
                        onClick={() => download(batch)}>Re-download</button></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            ) : <p>No export batches yet.</p>}
          </details>
        )}
      </dialog>
    </>
  );
}
