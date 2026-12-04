// Toutes les requêtes vers Bullarr partent d'ici (pas de la page Bédéthèque) : l'extension a
// le droit d'appeler le serveur Bullarr, avec la session déjà ouverte dans Chrome ou une clé API.

async function settings() {
  const stored = await chrome.storage.sync.get({ server: '', apiKey: '' });
  return { server: (stored.server || '').replace(/\/+$/, ''), apiKey: (stored.apiKey || '').trim() };
}

let csrfToken = null;

async function call(path, { method = 'GET', body } = {}, retried = false) {
  const { server, apiKey } = await settings();
  if (!server) return { ok: false, status: 0, unconfigured: true };
  const headers = { Accept: 'application/json' };
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  if (apiKey) {
    headers['X-Api-Key'] = apiKey;
  } else if (method !== 'GET') {
    if (!csrfToken) {
      const res = await fetch(`${server}/api/auth/csrf`, { credentials: 'include', headers: { Accept: 'application/json' } });
      if (res.status === 401 || res.redirected) return { ok: false, status: 401, server };
      csrfToken = (await res.json()).token;
    }
    headers['X-CSRF-Token'] = csrfToken;
  }
  let res;
  try {
    res = await fetch(`${server}${path}`, {
      method, headers, credentials: apiKey ? 'omit' : 'include',
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
  } catch (error) {
    return { ok: false, status: 0, error: 'Bullarr injoignable', server };
  }
  // Jeton CSRF périmé (nouvelle session) : un seul nouvel essai avec un jeton frais.
  if (res.status === 403 && !apiKey && !retried) {
    const text = await res.clone().text();
    if (text.includes('Jeton de sécurité')) {
      csrfToken = null;
      return call(path, { method, body }, true);
    }
  }
  const type = res.headers.get('content-type') || '';
  if (res.status === 401 || (!type.includes('json') && res.redirected)) {
    return { ok: false, status: 401, server };
  }
  let data = null;
  try { data = await res.json(); } catch (_) { /* réponse non JSON */ }
  return { ok: res.ok && data?.success !== false, status: res.status, data, error: data?.error, server };
}

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  (async () => {
    if (message.type === 'lookup') {
      return call('/api/requests/albums', { method: 'POST', body: message.payload });
    }
    if (message.type === 'request') {
      return call('/api/requests', { method: 'POST', body: message.payload });
    }
    if (message.type === 'requestAlbum') {
      return call('/api/requests/album', { method: 'POST', body: message.payload });
    }
    if (message.type === 'options') {
      await chrome.runtime.openOptionsPage();
      return { ok: true };
    }
    return { ok: false, error: 'Message inconnu' };
  })().then(sendResponse, (error) => sendResponse({ ok: false, error: String(error) }));
  return true;
});

chrome.storage.onChanged.addListener(() => { csrfToken = null; });
