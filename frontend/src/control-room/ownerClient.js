if (location.hash.startsWith('#window=')) {
  sessionStorage.setItem('lf-window', location.hash.slice(8));
  history.replaceState(null, '', '#outreach');
}
export const localWindow = !!sessionStorage.getItem('lf-window');
export async function ownerRequest(path, body) {
  const res = await fetch('/api/owner/' + path, {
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
