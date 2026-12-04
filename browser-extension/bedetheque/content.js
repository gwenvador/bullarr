// Fiche série (serie-*.html) et fiche album (BD-*.html) de Bédéthèque : un bandeau Bullarr
// sous le titre de la série et une pastille par album (possédé, manquant → Demander, demandé).
(() => {
  const send = (type, payload) => new Promise((resolve) => {
    chrome.runtime.sendMessage({ type, payload }, (response) => resolve(response || { ok: false }));
  });
  const clean = (url) => (url || '').split('#')[0].split('?')[0];
  const text = (node) => (node?.textContent || '').replace(/\s+/g, ' ').trim();

  const isAlbumPage = /\/BD-[^/]+\.html$/.test(location.pathname);
  const titleLink = document.querySelector('h1 a[href*="/serie-"]');
  if (!titleLink) return;
  const seriesUrl = clean(titleLink.href);
  const seriesTitle = text(titleLink);

  // Albums affichés : la liste de la fiche série, ou l'album seul de sa fiche.
  const albums = [];
  if (isAlbumPage) {
    const canonical = document.querySelector('link[rel="canonical"]')?.href || location.href;
    const sub = document.querySelector('h2.bdt-ah-sub');
    if (sub) albums.push({ url: clean(canonical), name: text(sub), anchor: sub });
  } else {
    document.querySelectorAll('article.bdt-edition, ul.liste-albums li[itemtype="https://schema.org/Book"]').forEach((node) => {
      const link = node.querySelector('h3 a[itemprop="url"], h3 a.titre');
      const name = node.querySelector('span[itemprop="name"]');
      if (link && name) albums.push({ url: clean(link.href), name: text(name), anchor: link.closest('h3') });
    });
  }

  const el = (tag, cls, content) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (content != null) node.textContent = content;
    return node;
  };

  // Bandeau de la série, juste sous le <h1>.
  const banner = el('div', 'bullarr-banner');
  const logo = el('img', 'bullarr-logo');
  logo.src = chrome.runtime.getURL('icons/icon-32.png');
  logo.alt = '';
  const status = el('span', 'bullarr-status', 'Bullarr…');
  banner.append(logo, status);
  const h1 = titleLink.closest('h1');
  h1.insertAdjacentElement('afterend', banner);

  let server = '';
  let state = null;

  function setBanner(message, actions = []) {
    status.textContent = message;
    banner.querySelectorAll('.bullarr-action').forEach((node) => node.remove());
    actions.forEach((node) => banner.append(node));
  }

  function button(label, onClick, cls = '') {
    const btn = el('button', `bullarr-btn bullarr-action ${cls}`.trim(), label);
    btn.type = 'button';
    btn.addEventListener('click', async (event) => {
      event.preventDefault();
      event.stopPropagation();
      btn.disabled = true;
      const old = btn.textContent;
      btn.textContent = '…';
      const done = await onClick();
      if (!done) { btn.disabled = false; btn.textContent = old; }
    });
    return btn;
  }

  function link(label, href) {
    const a = el('a', 'bullarr-btn bullarr-link bullarr-action', label);
    a.href = href;
    a.target = '_blank';
    a.rel = 'noopener';
    return a;
  }

  function loginNeeded() {
    setBanner('Bullarr : connectez-vous pour voir vos BD.', [link('Se connecter', `${server}/login`), retryButton()]);
  }

  function retryButton() {
    return button('Réessayer', async () => { await refresh(); return true; }, 'bullarr-ghost');
  }

  function showError(response) {
    if (response.unconfigured) {
      return setBanner('Bullarr : indiquez l’adresse de votre serveur.',
        [button('Configurer', async () => { await send('options'); return false; })]);
    }
    if (response.status === 401) return loginNeeded();
    setBanner(`Bullarr : ${response.error || 'erreur'}`, [retryButton()]);
  }

  async function requestSeries() {
    const response = await send('request', { url: seriesUrl, title: seriesTitle });
    if (!response.ok) { showError(response); return false; }
    const s = response.data.status;
    if (s === 'adding') setBanner(`Bullarr : ajout en cours dans ${response.data.library || 'la bibliothèque'}…`);
    else if (s === 'pending') setBanner('Bullarr : demande envoyée, en attente de validation.');
    else if (s === 'already') await refresh();
    else setBanner(`Bullarr : ${s}`);
    if (s === 'adding') setTimeout(refresh, 15000);
    return true;
  }

  // Album pas encore dans la fiche Bullarr (nouveauté) : le serveur relit la liste des albums
  // sur Bédéthèque, puis le demande comme un tome manquant.
  async function requestAlbum(album, badge) {
    badge.replaceChildren(el('span', 'bullarr-pill bullarr-requested', 'Lecture de Bédéthèque…'));
    const response = await send('requestAlbum', { series_url: seriesUrl, url: album.url, name: album.name });
    return showVolumeResult(response, badge);
  }

  async function requestVolume(info, badge) {
    const response = await send('request', { series_id: state.series.series_id, volume_id: info.volume_id });
    return showVolumeResult(response, badge);
  }

  function showVolumeResult(response, badge) {
    if (!response.ok) {
      if (response.status === 401) loginNeeded();
      badge.replaceChildren(el('span', 'bullarr-pill bullarr-error', response.error || 'Erreur'));
      return true;
    }
    const s = response.data.status;
    const label = s === 'searching' ? 'Recherche lancée' : s === 'already' ? 'Possédé' : 'Demandé';
    badge.replaceChildren(el('span', `bullarr-pill ${s === 'already' ? 'bullarr-owned' : 'bullarr-requested'}`, label));
    return true;
  }

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  // Série absente : « Ajouter à Bullarr » sur un album ajoute d'abord la série (lecture de la
  // fiche Bédéthèque en arrière-plan côté serveur), attend qu'elle soit là, puis lance ce tome.
  async function addSeriesThenAlbum(album, badge) {
    const pill = (cls, label) => badge.replaceChildren(el('span', `bullarr-pill ${cls}`, label));
    const response = await send('request', { url: seriesUrl, title: seriesTitle });
    if (!response.ok) {
      if (response.status === 401) loginNeeded();
      pill('bullarr-error', response.error || 'Erreur');
      return true;
    }
    if (response.data.status === 'pending') {
      pill('bullarr-requested', 'Série demandée');
      setBanner('Bullarr : série demandée, en attente de validation.');
      return true;
    }
    pill('bullarr-requested', 'Ajout de la série…');
    setBanner(`Bullarr : ajout de la série en cours${response.data.library ? ` dans ${response.data.library}` : ''}…`);
    for (let i = 0; i < 36; i += 1) {
      const check = await send('lookup', { series_url: seriesUrl, albums: [{ url: album.url, name: album.name }] });
      if (check.ok && check.data.series.state === 'library') {
        await refresh();
        const info = state.albums[album.url];
        const fresh = document.querySelector(`.bullarr-album[data-url="${CSS.escape(album.url)}"]`) || badge;
        if (info && !info.owned && !info.requested) await requestVolume(info, fresh);
        return true;
      }
      await sleep(5000);
    }
    pill('bullarr-muted', 'Ajout long : rechargez la page');
    return true;
  }

  function renderAlbums() {
    document.querySelectorAll('.bullarr-album').forEach((node) => node.remove());
    const seriesState = state?.series?.state;
    if (seriesState === 'absent' || seriesState === 'rejected') {
      albums.forEach((album) => {
        const badge = el('span', 'bullarr-album');
        badge.dataset.url = album.url;
        const btn = button(state.can_add ? 'Ajouter à Bullarr' : 'Demander à Bullarr',
          () => addSeriesThenAlbum(album, badge), 'bullarr-small');
        btn.classList.remove('bullarr-action');
        btn.title = state.can_add ? 'Ajoute la série à Bullarr puis lance la recherche de cet album'
          : 'Demande la série (validation par un administrateur)';
        badge.append(btn);
        album.anchor.insertAdjacentElement(isAlbumPage ? 'beforeend' : 'afterend', badge);
      });
      return;
    }
    if (seriesState !== 'library') return;
    const seriesHref = `${server}/series/${state.series.series_id}`;
    albums.forEach((album) => {
      const info = state.albums[album.url];
      const badge = el('span', 'bullarr-album');
      badge.dataset.url = album.url;
      if (!info) {
        const btn = button(state.can_add ? 'Ajouter à Bullarr' : 'Demander', () => requestAlbum(album, badge), 'bullarr-small');
        btn.classList.remove('bullarr-action');
        btn.title = 'Album pas encore dans la fiche Bullarr : relire la série sur Bédéthèque puis '
          + (state.can_add ? 'lancer sa recherche' : 'le demander');
        badge.append(btn);
      } else if (info.owned) {
        const a = el('a', 'bullarr-pill bullarr-owned', `✓ ${info.label}`);
        a.href = seriesHref;
        a.target = '_blank';
        a.rel = 'noopener';
        a.title = 'Dans Bullarr : ouvrir la série';
        badge.append(a);
      } else if (info.requested) {
        badge.append(el('span', 'bullarr-pill bullarr-requested', info.requested === 'searching' ? 'Recherche en cours' : 'Demandé'));
      } else {
        const label = state.can_add ? 'Ajouter à Bullarr' : 'Demander';
        const btn = button(label, () => requestVolume(info, badge), 'bullarr-small');
        btn.classList.remove('bullarr-action');
        btn.title = state.can_add ? `${info.label} manquant : lancer sa recherche` : `${info.label} manquant : le demander`;
        badge.append(btn);
      }
      album.anchor.insertAdjacentElement(isAlbumPage ? 'beforeend' : 'afterend', badge);
    });
  }

  async function refresh() {
    setBanner('Bullarr…');
    const response = await send('lookup', {
      series_url: seriesUrl,
      albums: albums.map(({ url, name }) => ({ url, name })),
    });
    if (response.server) server = response.server;
    if (!response.ok) { showError(response); return; }
    state = response.data;
    const s = state.series;
    if (s.state === 'library') {
      const count = s.total ? ` · ${s.owned}/${s.total} tomes` : '';
      setBanner(`Dans Bullarr${count}`, [link('Ouvrir dans Bullarr', `${server}/series/${s.series_id}`)]);
    } else if (s.state === 'pending') {
      setBanner('Bullarr : série demandée, en attente.');
    } else if (s.state === 'rejected') {
      setBanner('Bullarr : demande refusée.', [button('Redemander', requestSeries)]);
    } else {
      setBanner('Pas dans Bullarr', [button(state.can_add ? 'Ajouter la série à Bullarr' : 'Demander la série', requestSeries)]);
    }
    renderAlbums();
  }

  refresh();
})();
