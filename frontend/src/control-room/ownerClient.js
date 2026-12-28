if (location.hash.startsWith('#window=')) {
  sessionStorage.setItem('lf-window', location.hash.slice(8));
  history.replaceState(null, '', '#outreach');
}
export const localWindow = !!sessionStorage.getItem('lf-window');
export const activeSender = new URLSearchParams(location.search).get('sender') === 'gmail' ? 'gmail' : 'default';

export function switchSender(sender) {
  const url = new URL(location.href);
  if (sender === 'gmail') url.searchParams.set('sender', sender);
  else url.searchParams.delete('sender');
  location.assign(url);
}

export async function ownerRequest(path, body) {
  const prefix = activeSender === 'gmail' ? '/senders/gmail' : '';
  const res = await fetch(prefix + '/api/owner/' + path, {
    method: body ? 'POST' : 'GET',
    headers: {
      'Content-Type': 'application/json',
      'X-LeadForge-Window': sessionStorage.getItem('lf-window'),
    },
    body: body && JSON.stringify(body),
  });
  const json = await res.json();
  if (!res.ok)
    throw Error(typeof json.detail === 'string' ? json.detail : 'Check the details and try again.');
  return json;
}
