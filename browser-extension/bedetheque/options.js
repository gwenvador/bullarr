const serverInput = document.getElementById('server');
const keyInput = document.getElementById('apiKey');
const msg = document.getElementById('msg');

function show(text, ok) {
  msg.textContent = text;
  msg.className = ok ? 'ok' : 'ko';
}

chrome.storage.sync.get({ server: '', apiKey: '' }, (stored) => {
  serverInput.value = stored.server || '';
  keyInput.value = stored.apiKey || '';
});

document.getElementById('save').addEventListener('click', async () => {
  const server = serverInput.value.trim().replace(/\/+$/, '');
  let origin;
  try {
    origin = new URL(server).origin;
  } catch (_) {
    show('Adresse invalide', false);
    return;
  }
  // Chrome demande une fois l’autorisation d’appeler ce serveur.
  // Firefox n'accorde pas d'office l'accès aux sites : bedetheque.com est redemandé avec le serveur.
  const granted = await chrome.permissions.request({ origins: [`${origin}/*`, 'https://www.bedetheque.com/*'] }).catch(() => false);
  if (!granted) {
    show('Accès au serveur refusé', false);
    return;
  }
  await chrome.storage.sync.set({ server, apiKey: keyInput.value.trim() });
  show('Test…', true);
  const response = await new Promise((resolve) => chrome.runtime.sendMessage({
    type: 'lookup',
    payload: { series_url: 'https://www.bedetheque.com/serie-59-BD-Asterix.html', albums: [] },
  }, resolve));
  if (response?.ok) show('Connecté à Bullarr ✓', true);
  else if (response?.status === 401) show('Non connecté : ouvrez Bullarr et connectez-vous, ou mettez une clé API', false);
  else show(response?.error || 'Bullarr injoignable', false);
});
