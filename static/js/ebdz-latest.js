// Page "Nouveautés": EBDZ + Telegram fusionnés dans UNE SEULE timeline triée par date,
// même style/structure que la page Historique (voir history.js/history.html -
// "nouveautés utilise le même style que historique") plutôt que deux tableaux séparés
// avec leur propre habillage. Un sujet EBDZ reste dépliable (clic -> liste de ses
// fichiers, données déjà chargées côté client, pas de requête supplémentaire contrairement
// à Historique qui charge le détail d'un import à la demande) ; une ligne Telegram
// représente un seul fichier, non dépliable, avec son action de téléchargement directement
// dans la ligne.

let _nouveautesAutoAddLibraryId = null;
async function _nouveautesResolveAutoAddLibraryId() {
    if (_nouveautesAutoAddLibraryId) return _nouveautesAutoAddLibraryId;
    try {
        const libs = await (await fetch('/api/libraries')).json();
        if (Array.isArray(libs) && libs.length) _nouveautesAutoAddLibraryId = libs[0].id;
    } catch (e) { /* pas de bibliothèque résolue - _resolveSeriesForAutoAdd renverra null */ }
    return _nouveautesAutoAddLibraryId;
}

// Renvoie {seriesId, alreadyExists} si une correspondance suffisamment confiante a été
// trouvée ET associée/créée en bibliothèque, sinon null (incertain - à indiquer dans le
// toast par l'appelant, jamais deviné).
// rawHint: "L'autre_T03_Jaalab_Lilian_Martin_Glénat_2024@... matche Autre (Manù) au lieu
// de Autre (Lylian/Martín)... does not make sense" - `title` est déjà le titre NETTOYÉ
// (parse_filename a jeté auteur/éditeur/année), le seul texte qui reste avec cette
// information est le nom de fichier/titre ORIGINAL - transmis ici en plus pour départager
// une série homonyme sur Bédéthèque (voir search_and_get_best_match/raw_hint,
// scraper.py) plutôt que de perdre ce signal avant même la recherche.
async function _resolveSeriesForAutoAdd(title, rawHint, bedethequeUrl = null, reportError = false, withAutoAcquire = false) {
    try {
        let url = bedethequeUrl;
        if (!/^https:\/\/www\.bedetheque\.com\//i.test(url || '')) {
            const infoData = await (await fetch('/api/bedetheque/info?title=' + encodeURIComponent(title) + (rawHint ? '&raw=' + encodeURIComponent(rawHint) : ''))).json();
            if (!infoData.success || !infoData.info?.url) {
                if (reportError) throw new Error(infoData.error || 'Aucune fiche Bédéthèque confirmée');
                return null;
            }
            url = infoData.info.url;
        }
        const libraryId = await _nouveautesResolveAutoAddLibraryId();
        if (!libraryId) {
            if (reportError) throw new Error('Aucune bibliothèque disponible');
            return null;
        }
        const addResponse = await fetch('/api/bedetheque/add-series', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url, library_id: libraryId, skip_auto_acquire: !withAutoAcquire })
        });
        const addData = await addResponse.json();
        if (!addResponse.ok || !addData.success) {
            if (reportError) throw new Error(addData.error || 'Ajout de la série impossible');
            return null;
        }
        return { seriesId: addData.series_id, alreadyExists: !!addData.already_exists, autoAcquire: !!addData.auto_acquire_started, missing: (addData.missing_volumes || []).length };
    } catch (e) {
        if (reportError) throw e;
        return null;
    }
}

async function _queueNouveautesSeriesReview(ev, title, bedethequeUrl, reason, linkIndex = null) {
    const candidate = {
        source: ev.type === 'rss' ? 'prowlarr' : ev.type,
        title: ev.title || ev.filename || title,
        filename: ev.title || ev.filename || title,
        info_url: ev.link || ev.url || '',
        bedetheque_url: /^https:\/\/www\.bedetheque\.com\//i.test(bedethequeUrl || '') ? bedethequeUrl : null,
    };
    // De quoi télécharger plus tard, depuis la page de validation, sans repartir d'une recherche.
    if (ev.type === 'rss') {
        const direct = (ev.download_links || []).find(item => item.url);
        if (direct) candidate.link = direct.url;
    } else if (ev.type === 'telegram') {
        Object.assign(candidate, { channel: ev.channel, message_id: ev.message_id, channel_title: ev.channel_title || '' });
    } else if (ev.type === 'ebdz') {
        const first = linkIndex != null ? ev.links?.[linkIndex]
            : (ev.links || []).find(item => item.already_owned !== true && item.link);
        if (first?.link) {
            candidate.link = first.link;
            candidate.filename = decodeFilename(first.filename) || candidate.filename;
        }
    }
    const response = await fetch('/api/auto-acquire/reviews/series-match', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ series_title: title, candidates: [candidate], reason })
    });
    const data = await response.json();
    if (!response.ok || !data.success) throw new Error(data.error || 'Mise en validation impossible');
}

async function addToEmuleFromNouveautesLink(link, button, title, event) {
    const knownSeriesId = event.matched_series_id ?? null;
    const rawHint = decodeFilename(title) || event.title;
    const [, resolved] = await Promise.all([
        addToEmule(link, button, title, knownSeriesId, null, null, 'ebdz', event.url || ''),
        knownSeriesId ? Promise.resolve(null) : _resolveSeriesForAutoAdd(event.title, rawHint),
    ]);
    if (!knownSeriesId && resolved) {
        await _attachSeriesToPendingDownload('amule', resolved.seriesId, { link });
    }
}

// Vérifier le fichier cible avant de lancer un remplacement explicite : si la fiche
// n'a plus de fichier, ne pas convertir ce clic en simple ajout par inadvertance.
async function _nouveautesReplacementVolumeId(seriesId, filename, button) {
    const original = button.innerHTML;
    button.disabled = true;
    button.innerHTML = svgIcon('loader-circle', 'icon-spin');
    try {
        const response = await fetch('/api/import/replacement-required', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ series_id: seriesId, title: filename })
        });
        const data = await response.json();
        if (!response.ok || !data.success || !data.has_file || !data.volume_id) {
            throw new Error('Fichier existant introuvable pour ce tome');
        }
        return data.volume_id;
    } catch (error) {
        showToast('nouveautes-replace-error', error.message,
            { icon: 'circle-x', autoHideMs: 6000 });
        return null;
    } finally {
        button.innerHTML = original;
        button.disabled = false;
    }
}

// Un fichier possédé garde sa série comme destination et demande son remplacement.
async function replaceNouveautesEbdzLink(eventIndex, linkIndex, button) {
    const event = allNouveautesEvents[eventIndex];
    const link = event?.links?.[linkIndex];
    if (!event?.matched_series_id || link?.already_owned !== true) return;
    const filename = decodeFilename(link.filename);
    const volumeId = await _nouveautesReplacementVolumeId(event.matched_series_id, filename, button);
    if (!volumeId) return;
    const volumeMatch = String(link.parsed_volume || '').match(/^Tome\s+(\d+)$/i);
    addToEmule(link.link, button, filename, event.matched_series_id,
        volumeId, link.volume ?? (volumeMatch ? Number(volumeMatch[1]) : null), 'ebdz', event.url || '', true);
}

async function replaceNouveautesTelegramFile(eventIndex, button) {
    const event = allNouveautesEvents[eventIndex];
    if (!event?.series_id || event.already_owned !== true) return;
    const volumeId = await _nouveautesReplacementVolumeId(event.series_id, event.filename || '', button);
    if (!volumeId) return;
    downloadTelegramFile(event.channel, event.message_id, button, event.channel_title || '',
        event.filename || '', event.series_id, volumeId, event.volume ?? null,
        `https://t.me/${String(event.channel || '').replace(/^@/, '')}/${event.message_id}`, true);
}

async function replaceNouveautesRssFile(eventIndex, button) {
    const event = allNouveautesEvents[eventIndex];
    if (!event?.series_id || event.already_owned !== true) return;
    const volumeId = await _nouveautesReplacementVolumeId(event.series_id, event.title || '', button);
    if (!volumeId) return;

    const original = button.innerHTML;
    button.disabled = true;
    button.innerHTML = svgIcon('loader-circle', 'icon-spin');
    try {
        if (event.vk) {
            await _downloadVkNouveaute(event, event.series_id, volumeId, true);
            button.disabled = false;
            button.innerHTML = original;
            showToast('nouveautes-replace-vk', `📥 ${event.title} : téléchargement VK démarré`, { icon: 'download', autoHideMs: 5000 });
            return;
        }
        const torrentUrl = await _resolveRssTorrentUrl(event);
        if (!torrentUrl) throw new Error('Lien de téléchargement introuvable pour cette release');
        button.disabled = false;
        button.innerHTML = original;
        await addTorrentToQbittorrent(torrentUrl, button, event.title, event.series_id,
            volumeId, null, event.link || '', true);
    } catch (error) {
        button.disabled = false;
        button.innerHTML = original;
        showToast('nouveautes-replace-error', error.message,
            { icon: 'circle-x', autoHideMs: 6000 });
    }
}

// Lien de téléchargement d'une release RSS: lien direct du flux s'il y en a un, sinon la release
// exacte est retrouvée chez Prowlarr au clic (le flux RSS retire les liens contenant une clé API).
async function _resolveRssTorrentUrl(event) {
    const direct = (event.download_links || []).find(item => {
        const url = String(item.url || '').toLowerCase();
        return url.startsWith('magnet:') ||
            (url.startsWith('http') && (/\.torrent(?:[?#]|$)/.test(url) || url.includes('/download')));
    });
    let torrentUrl = direct?.url;
    if (!torrentUrl && event.prowlarr_indexer_id) {
        const query = event.series_title || event.bedetheque_title || event.parsed_title || event.title;
        const response = await fetch('/api/search/prowlarr?q=' + encodeURIComponent(query));
        const data = await response.json();
        if (!response.ok || !data.success) throw new Error('Recherche Prowlarr indisponible');
        const results = data.results || [];
        let release = event.link ? results.find(result => result.info_url === event.link) : null;
        if (!release) {
            const exact = results.filter(result =>
                String(result.title || '').toLowerCase() === String(event.title || '').toLowerCase());
            release = event.link
                ? exact.find(result => result.info_url === event.link)
                : exact.length === 1 ? exact[0] : null;
        }
        torrentUrl = release?.download_url;
    }
    if (!torrentUrl) throw new Error('Lien de téléchargement introuvable pour cette release');
    return torrentUrl;
}

// Envoie un lien torrent au premier client activé (qBittorrent, puis rTorrent, puis Deluge),
// en rattachant le téléchargement à la série. Sans alerte ni fenêtre: l'erreur remonte à l'appelant.
async function _sendRssTorrentToClient(torrentUrl, event, seriesId) {
    const clients = typeof enabledDownloadClients === 'undefined' ? {} : enabledDownloadClients;
    const client = ['qbittorrent', 'rtorrent', 'deluge'].find(name => clients[name]);
    if (!client) throw new Error('Aucun client torrent activé');
    const payload = {
        torrent_url: torrentUrl, title: event.title, series_id: seriesId,
        volume_id: null, volume_number: null, source: 'prowlarr', source_link: event.link || '', force_replace: false,
    };
    if (client === 'qbittorrent') {
        try {
            const config = await (await fetch('/api/qbittorrent/config')).json();
            if (config.default_category) payload.category = config.default_category;
        } catch (e) { /* catégorie par défaut optionnelle */ }
    }
    const response = await fetch(`/api/${client}/add`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload)
    });
    const data = await response.json();
    if (!response.ok || !data.success) throw new Error(data.error || `Ajout à ${client} impossible`);
    return client;
}

// Fichier du forum VK : téléchargé par Bullarr lui-même (répertoire d'import VK).
async function _downloadVkNouveaute(ev, seriesId, volumeId = null, forceReplace = false) {
    const url = (ev.download_links || [])[0]?.url;
    if (!url) throw new Error('Lien VK introuvable pour ce fichier');
    const response = await fetch('/api/vk/download', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            url, filename: ev.filename || ev.title || '', series_id: seriesId, volume_id: volumeId,
            volume_number: null, source_link: ev.link || '', force_replace: forceReplace
        })
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok || !data.success) throw new Error(data.error || `Téléchargement VK impossible (HTTP ${response.status})`);
    return 'VK';
}

async function downloadVkNouveaute(eventIndex, button) {
    const ev = allNouveautesEvents[eventIndex];
    if (!ev) return;
    button.disabled = true;
    try {
        await _downloadVkNouveaute(ev, ev.series_id || null);
        button.classList.add('add-button-added');
        button.innerHTML = svgIcon('check');
        showToast('vk-dl-' + eventIndex, `📥 ${ev.title} : téléchargement VK démarré - voir la page Import`,
            { icon: 'download', autoHideMs: 5000 });
    } catch (error) {
        button.disabled = false;
        showToast('vk-dl-error-' + eventIndex, error.message, { icon: 'circle-x', autoHideMs: 8000 });
    }
}

// Télécharge le(s) fichier(s) de la ligne (et uniquement ceux-là, sans recherche) vers le client
// adapté à sa source. Retourne le libellé de la destination pour le message affiché.
async function _downloadNouveautesRelease(ev, seriesId, linkIndex = null, attach = []) {
    if (ev.type === 'rss' && ev.vk) {
        const label = await _downloadVkNouveaute(ev, seriesId);
        attach.push({ client: 'vk', title: ev.filename || ev.title || '' });
        return label;
    }
    if (ev.type === 'telegram') {
        const response = await fetch('/api/telegram-channels/download', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                channel: ev.channel, message_id: ev.message_id, channel_title: ev.channel_title || '',
                filename: ev.filename || '', series_id: seriesId, volume_id: null, volume_number: ev.volume ?? null,
                source: 'telegram', source_link: `https://t.me/${String(ev.channel || '').replace(/^@/, '')}/${ev.message_id}`,
                force_replace: false
            })
        });
        const data = await response.json();
        if (!response.ok || !data.success) throw new Error(data.error || 'Téléchargement Telegram impossible');
        attach.push({ client: 'telegram', channel: ev.channel, message_id: ev.message_id });
        return 'Telegram';
    }
    if (ev.type === 'ebdz') {
        // Un sujet EBDZ peut regrouper plusieurs fichiers: seuls ceux qui ne sont pas déjà
        // possédés partent, un seul par tome quand plusieurs liens portent le même numéro.
        const seen = new Set();
        const pool = linkIndex != null ? [ev.links[linkIndex]].filter(Boolean) : (ev.links || []);
        const links = pool.filter(link => {
            if (link.already_owned === true) return false;
            const key = link.parsed_volume || link.volume;
            if (key != null && key !== '') {
                if (seen.has(String(key))) return false;
                seen.add(String(key));
            }
            return true;
        });
        if (!links.length) throw new Error('Aucun fichier à télécharger : tout est déjà possédé');
        for (const link of links) {
            const response = await fetch('/api/emule/add', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    link: link.link, title: decodeFilename(link.filename), series_id: seriesId, volume_id: null,
                    volume_number: link.volume ?? null, source: 'ebdz', source_link: ev.url || '', force_replace: false
                })
            });
            const data = await response.json();
            if (!response.ok || !data.success) throw new Error(data.error || 'Ajout à aMule impossible');
            attach.push({ client: 'amule', link: link.link });
        }
        return links.length > 1 ? `aMule (${links.length} fichiers)` : 'aMule';
    }
    const torrentUrl = await _resolveRssTorrentUrl(ev);
    const client = await _sendRssTorrentToClient(torrentUrl, ev, seriesId);
    attach.push({ client, title: ev.title });
    return client;
}

// Éclair de Nouveautés (EBDZ, Telegram et RSS): ajoute la série déjà matchée (sans lancer la
// recherche de tous ses tomes) puis télécharge le fichier de CETTE ligne. Sans fiche
// Bédéthèque confirmée, la ligne est envoyée en validation.
async function addSeriesAndDownloadNouveautes(index, button, linkIndex = null, groupTargets = null) {
    // « dès que je clique sur le bouton ça télécharge les fichiers de la ligne. ensuite ça
    // ajoute la série. si téléchargement automatique est actif alors ça cherche et
    // télécharge les fichiers manquants (quitte à reprendre celui qui vient de partir) ».
    const ev = allNouveautesEvents[index];
    const target = linkIndex != null ? ev?.links?.[linkIndex] : ev;
    if (!ev || !target || target._autoAddTriggered) return;
    const title = ev.type === 'telegram'
        ? (ev.series_title || ev.bedetheque_title || ev.parsed_title || ev.filename)
        : (ev.series_title || ev.matched_series_title || ev.bedetheque_title || ev.title);
    const rawHint = ev.type === 'telegram' ? ev.filename
        : ev.type === 'ebdz' ? ((linkIndex != null ? target : ev.links?.[0])?.filename ? decodeFilename((linkIndex != null ? target : ev.links[0]).filename) : ev.title)
        : ev.title;
    const bedethequeUrl = (ev.type === 'ebdz' ? ev.matched_bedetheque_url : ev.bedetheque_url) || ev.bedetheque_url;
    let seriesId = (ev.type === 'ebdz' ? ev.matched_series_id : ev.series_id) || null;
    const seriesWasKnown = !!seriesId;
    const original = button.innerHTML;
    target._autoAddTriggered = true;
    button.disabled = true;
    button.innerHTML = svgIcon('loader-circle', 'icon-spin');
    showToast('nouveautes-auto-add', `« ${title} » : envoi du fichier en cours…`, { icon: 'loader-circle' });
    const restore = () => { target._autoAddTriggered = false; button.disabled = false; button.innerHTML = original; };

    // 1. Les fichiers de la ligne (ou de tout le groupe) partent tout de suite.
    const targets = [[index, linkIndex], ...(groupTargets || [])
        .filter(([i, l]) => !(Number(i) === Number(index) && (l ?? null) === (linkIndex ?? null)))];
    const destinations = [];
    const errors = [];
    const attach = [];
    const sentVolumes = [];
    const seenVolumes = new Set();
    for (const [i, l] of targets) {
        const e = allNouveautesEvents[i];
        const t = l != null ? e?.links?.[l] : e;
        if (!e || !t) continue;
        if (t !== target && t._autoAddTriggered) continue;
        const hint = e.type === 'telegram' ? e.filename
            : e.type === 'ebdz' ? ((l != null ? t : e.links?.[0])?.filename ? decodeFilename((l != null ? t : e.links[0]).filename) : e.title)
            : e.title;
        const volume = _nouveautesReleaseVolume(e, t, l, hint);
        const key = volume ?? `#${i}:${l}`;
        if (seenVolumes.has(key)) continue;
        seenVolumes.add(key);
        try {
            destinations.push(await _downloadNouveautesRelease(e, seriesId, l, attach));
            t._autoAddTriggered = true;
            sentVolumes.push(volume ?? 'one-shot');
        } catch (error) {
            console.error('Nouveautés : envoi du fichier impossible', error);
            errors.push(error.message);
        }
    }
    const sentText = destinations.length
        ? `${destinations.length > 1 ? `${destinations.length} fichiers envoyés` : 'fichier envoyé'} à ${[...new Set(destinations)].join(', ')}`
        : `fichier non envoyé (${errors[0] || 'rien à envoyer'})`;
    if (destinations.length) {
        button.innerHTML = svgIcon('check');
        button.style.color = 'var(--color-accent)';
        showToast('nouveautes-auto-add', `« ${title} » : ${sentText}${seriesWasKnown ? '' : ' ; ajout de la série…'}`, { icon: 'loader-circle' });
    }

    // 2. Puis la série est ajoutée (sans recherche) et rattachée aux fichiers envoyés.
    let searchText = '';
    if (!seriesId) {
        try {
            const created = await _resolveSeriesForAutoAdd(title, rawHint, bedethequeUrl, true, false);
            seriesId = created.seriesId;
            await Promise.all(attach.map(({ client, ...rest }) => _attachSeriesToPendingDownload(client, seriesId, rest)));
        } catch (error) {
            let reviewQueued = false;
            try {
                await _queueNouveautesSeriesReview(ev, title, bedethequeUrl, error.message, linkIndex);
                reviewQueued = true;
            } catch (reviewError) {
                console.error('Validation de série impossible', reviewError);
            }
            showToast('nouveautes-auto-add', `« ${title} » : ${sentText} ; série non ajoutée : ${error.message}${reviewQueued ? ' Envoyée en validation.' : ''}`,
                { icon: destinations.length ? 'check' : 'circle-x', autoHideMs: 12000, ...(reviewQueued ? { href: '/validation' } : {}) });
            if (!destinations.length) restore();
            return;
        }
    }
    // 3. Si « Télécharger automatiquement à l'ajout » est actif : recherche des tomes
    //    manquants, sans ceux qui viennent de partir (sinon une recherche peu sûre les
    //    mettait en validation alors qu'ils sont déjà en téléchargement).
    try {
        const config = await (await fetch('/api/import/config')).json();
        if (config.auto_acquire_on_add_enabled) {
            const data = await _startSeriesAutoAcquire(seriesId, sentVolumes);
            searchText = data.started
                ? ` ; recherche des ${data.count} ${destinations.length ? 'autre' + (data.count > 1 ? 's ' : ' ') : ''}tome${data.count > 1 ? 's' : ''} manquant${data.count > 1 ? 's' : ''} lancée`
                : ` ; aucun ${destinations.length ? 'autre ' : ''}tome manquant`;
        }
    } catch (error) {
        searchText = ` ; recherche des tomes manquants impossible : ${error.message}`;
    }
    const added = seriesWasKnown ? '' : 'série ajoutée, ';
    showToast('nouveautes-auto-add', `« ${title} » : ${added}${sentText}${searchText}.`,
        { icon: destinations.length ? 'check' : 'circle-x', autoHideMs: 12000, href: `/series/${seriesId}` });
    if (!destinations.length) restore();
}

// « le + c'est pour les albums, pas pour je ne sais quoi » / « ajoute et télécharge les
// albums aussi si l'option est valide » : le « + » ouvrait Découvrir sur le nom de fichier
// brut (« Larcenet Une Aventure… CBZ-Divers » → toutes les séries de Larcenet). Il ajoute
// maintenant la série reconnue (fiche Bédéthèque) avec ses albums ; la recherche auto de
// ses tomes manquants part ensuite seulement si elle est activée dans les réglages
// (Recherche automatique). Sans fiche reconnue : Découvrir sur le titre de la série.
const _NOUVEAUTES_PLUS_TOOLTIP = "Ajouter la série et ses albums (téléchargés si la recherche automatique est activée)";

async function addSeriesFromNouveautes(index, button, linkIndex = null) {
    const ev = allNouveautesEvents[index];
    if (!ev || button.disabled) return;
    const target = linkIndex != null ? ev?.links?.[linkIndex] : ev;
    const title = ev.type === 'telegram'
        ? (ev.series_title || ev.bedetheque_title || ev.parsed_title || ev.filename)
        : (ev.series_title || ev.matched_series_title || ev.bedetheque_title || ev.title);
    const rawHint = ev.type === 'telegram' ? ev.filename
        : ev.type === 'ebdz' ? ((linkIndex != null ? target : ev.links?.[0])?.filename ? decodeFilename((linkIndex != null ? target : ev.links[0]).filename) : ev.title)
        : ev.title;
    const bedethequeUrl = (ev.type === 'ebdz' ? ev.matched_bedetheque_url : ev.bedetheque_url) || ev.bedetheque_url;
    const original = button.innerHTML;
    button.disabled = true;
    button.innerHTML = svgIcon('loader-circle', 'icon-spin');
    showToast('nouveautes-auto-add', `« ${title} » : ajout de la série…`, { icon: 'loader-circle' });
    try {
        const result = await _resolveSeriesForAutoAdd(title, rawHint, bedethequeUrl, true, true);
        button.innerHTML = svgIcon('check');
        button.style.color = 'var(--color-accent)';
        const what = result.alreadyExists ? 'série déjà dans la bibliothèque'
            : `série ajoutée avec ${result.missing} album${result.missing > 1 ? 's' : ''}`;
        const dl = result.alreadyExists ? ''
            : result.autoAcquire ? ' ; téléchargement des albums lancé si la recherche automatique est activée.' : '.';
        showToast('nouveautes-auto-add', `« ${title} » : ${what}${dl}`,
            { icon: 'check', autoHideMs: 9000, href: `/series/${result.seriesId}` });
    } catch (error) {
        button.disabled = false;
        button.innerHTML = original;
        const query = String(ev.bedetheque_title || ev.series_title || ev.parsed_title || _nouveautesPrettyName(title || '').text || title || '');
        showToast('nouveautes-auto-add', `« ${title} » : ${error.message}. Ouvre Découvrir pour choisir la série.`,
            { icon: 'circle-x', autoHideMs: 9000, href: `/discover?q=${encodeURIComponent(query)}` });
    }
}

// Numéro de tome de la release cliquée (null : album sans numéro / one-shot).
function _nouveautesReleaseVolume(ev, target, linkIndex, rawHint) {
    if (ev.type === 'ebdz' && linkIndex != null) {
        const v = target?.parsed_volume ?? target?.volume;
        if (v != null && v !== '') return String(Number(v));
    }
    if (ev.type === 'telegram' && ev.volume != null && ev.volume !== '') return String(Number(ev.volume));
    return _nouveautesGuessVolume(rawHint || ev.title || '') || null;
}

async function _waitAutoAcquireDone(seriesId, maxMs = 8 * 60 * 1000) {
    const start = Date.now();
    let sawRunning = false;
    while (Date.now() - start < maxMs) {
        await new Promise(r => setTimeout(r, 3000));
        let status;
        try {
            status = await (await fetch(`/api/bedetheque/auto-acquire/status/${seriesId}`)).json();
        } catch (e) { continue; }
        if (status.running) { sawRunning = true; continue; }
        // Avant le démarrage du fil, le statut peut encore être celui d'une recherche
        // précédente : on ne s'y fie qu'après l'avoir vue tourner (ou après 15 s).
        if (status.completed && (sawRunning || Date.now() - start > 15000)) return status;
    }
    return null;
}

async function _nouveautesZapFallback(ev, target, linkIndex, rawHint, seriesId, title) {
    const status = await _waitAutoAcquireDone(seriesId);
    if (!status) {
        showToast('nouveautes-auto-add', `« ${title} » : la recherche dure trop longtemps, fichier de la ligne non envoyé.`,
            { icon: 'circle-x', autoHideMs: 9000, href: `/series/${seriesId}` });
        return;
    }
    const volume = _nouveautesReleaseVolume(ev, target, linkIndex, rawHint);
    const lines = String(status.detail || '').split('\n').slice(1);
    const covered = lines.some(line => /^(Pack|Intégrale)\b/.test(line)
        || (volume ? line.startsWith(`Tome ${volume} :`) : line.startsWith('Album :')));
    if (covered) {
        showToast('nouveautes-auto-add', `« ${title} » : ${status.summary || 'recherche terminée.'} La recherche a trouvé ce tome, le fichier de la ligne n'est pas envoyé en plus.`,
            { icon: 'check', autoHideMs: 9000, href: `/series/${seriesId}` });
        return;
    }
    try {
        const destination = await _downloadNouveautesRelease(ev, seriesId, linkIndex);
        showToast('nouveautes-auto-add', `« ${title} » : rien de mieux trouvé${volume ? ` pour le tome ${volume}` : ''}, fichier de la ligne envoyé à ${destination}.${status.downloaded_count ? ` (${status.summary})` : ''}`,
            { icon: 'check', autoHideMs: 9000, href: `/series/${seriesId}` });
    } catch (error) {
        showToast('nouveautes-auto-add', `« ${title} » : envoi du fichier de la ligne impossible : ${error.message}`,
            { icon: 'circle-x', autoHideMs: 9000, href: `/series/${seriesId}` });
    }
}

async function _startSeriesAutoAcquire(seriesId, excludeVolumes = []) {
    const response = await fetch('/api/bedetheque/auto-acquire/run', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ series_id: seriesId, exclude_volumes: excludeVolumes })
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok || !data.success) throw new Error(data.error || `Recherche automatique impossible (HTTP ${response.status})`);
    return data;
}

async function _attachSeriesToPendingDownload(client, seriesId, identity) {
    for (let attempt = 0; attempt < 4; attempt++) {
        if (attempt > 0) await new Promise(r => setTimeout(r, 1500));
        try {
            const response = await fetch('/api/missing-monitor/attach-pending-series', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ client, series_id: seriesId, ...identity })
            });
            const data = await response.json();
            if (data.attached) return true;
        } catch (e) { /* best-effort */ }
    }
    return false;
}

let allNouveautesEvents = [];
let currentNouveautesFilter = 'all'; // 'all' | 'ebdz' | 'telegram' | 'rss'
// Instantané du dernier passage sur la page, avant qu'il soit avancé à la fin du
// chargement. Il permet de colorer les mêmes éléments que le badge de la sidebar, sans
// conserver un état supplémentaire côté serveur.
let nouveautesUnreadSince = null;
// Tri par en-tête cliquable ("tous les tableaux doivent pouvoir etre ordonné en cliquant
// sur leur header") - column: null revient à l'ordre par défaut (date décroissante, déjà
// appliqué à allNouveautesEvents au chargement).
let nouveautesSort = { column: null, direction: 'asc' };
let nouveautesOriginFilters = new Set();

function _nouveautesOrigin(e) {
    return e.type === 'ebdz' ? (e.category || '—') : e.type === 'rss' ? (e.feed_title || e.feed_name || 'RSS') : (e.channel_title || e.channel || '—');
}

const NOUVEAUTES_SOURCE_ICONS = {
    ebdz: ['/static/img/ebdz-logo.png', 'EBDZ'],
    telegram: ['/static/img/telegram-logo.svg', 'Telegram'],
    rss: ['/static/img/rss-logo.svg', 'RSS'],
};

function _nouveautesOriginIconsHtml(types) {
    return ['ebdz', 'telegram', 'rss'].filter(t => types && types.has(t)).map(t => {
        const [src, label] = NOUVEAUTES_SOURCE_ICONS[t];
        return `<img src="${src}" alt="${label}" title="${label}" class="nouveautes-source-icon" style="width:16px; height:16px;">`;
    }).join('');
}

function _nouveautesMatched(e) {
    // matched_series_id est l'identité locale la plus directe. Le fallback couvre
    // les réponses plus anciennes/cache qui ne contiennent que already_matched_thread.
    return e.type === 'ebdz'
        ? (!!e.matched_series_id || !!e.already_matched_thread || !!e.already_in_library)
        : !!e.already_in_library;
}

// Le filtre de la colonne « Série » suit le rattachement de la série à la bibliothèque.
// La possession des fichiers reste indiquée séparément dans le détail EBDZ et les badges.
function _nouveautesOwnership(e) {
    return _nouveautesMatched(e) ? 'owned' : 'missing';
}

function _nouveautesIsNew(event) {
    if (!nouveautesUnreadSince || !event?.date) return false;
    // event.date vient de SQLite (UTC, sans fuseau dans la chaîne) tandis que
    // nouveautesUnreadSince vient de Date.toISOString() (déjà UTC, avec 'Z') - comparer
    // l'un mal interprété comme heure LOCALE contre l'autre correctement en UTC décalait
    // le seuil "nouveau" de l'écart horaire local/UTC (1h/2h selon la saison). Voir
    // parseDbUtcDate, nav.js.
    const eventTime = parseDbUtcDate(event.date)?.getTime();
    const sinceTime = new Date(nouveautesUnreadSince).getTime();
    return Number.isFinite(eventTime) && Number.isFinite(sinceTime) && eventTime > sinceTime;
}

function _nouveautesSortValue(e, column) {
    switch (column) {
        case 'date': return e.date ? (parseDbUtcDate(e.date)?.getTime() ?? 0) : 0;
        case 'type': return e.type === 'ebdz' ? 'EBDZ' : e.type === 'rss' ? 'RSS' : 'Telegram';
        case 'origin': return _nouveautesOrigin(e).toLowerCase();
        case 'title': return (e.type === 'ebdz' ? e.title : e.type === 'rss' ? e.title : e.filename || '').toLowerCase();
        case 'genre': return ({ bd: 'BD', comics: 'Comics', manga: 'Manga' })[_nouveautesGenreKind(e)] || '~';
        case 'matched': return _nouveautesMatched(e) ? 1 : 0;
        // "Actions" n'a plus de notion de possédée/non possédée (déjà dans la colonne
        // Série, voir _nouveautesMatched) depuis que ce doublon a été retiré d'ici - trie
        // à la place par activité d'import (en attente > importé > aucune), le seul
        // signal qui reste vraiment "à trier" dans cette colonne.
        case 'status': {
            const s = _nouveautesImportStatus(e);
            return s === 'pending' ? 2 : s === 'imported' ? 1 : 0;
        }
        default: return 0;
    }
}

function _compareNouveautesEvents(a, b, column, direction) {
    const va = _nouveautesSortValue(a, column);
    const vb = _nouveautesSortValue(b, column);
    const cmp = (typeof va === 'number' && typeof vb === 'number')
        ? va - vb
        : String(va).localeCompare(String(vb), 'fr', { numeric: true, sensitivity: 'base' });
    return direction === 'asc' ? cmp : -cmp;
}

function _updateNouveautesSortIndicators() {
    document.querySelectorAll('#nouveautes-events-wrapper [data-sort-column]').forEach(th => {
        const active = th.dataset.sortColumn === nouveautesSort.column;
        const arrow = th.querySelector('.nouveautes-sort-arrow');
        if (arrow) arrow.textContent = active ? (nouveautesSort.direction === 'asc' ? ' ↑' : ' ↓') : ' ↕';
        th.style.color = active ? 'var(--color-accent)' : '';
        th.style.fontWeight = active ? '600' : '';
    });
}

function setNouveautesSort(column) {
    if (nouveautesSort.column === column) {
        nouveautesSort.direction = nouveautesSort.direction === 'asc' ? 'desc' : 'asc';
    } else {
        nouveautesSort.column = column;
        nouveautesSort.direction = 'asc';
    }
    _updateNouveautesSortIndicators();
    renderNouveautesEvents();
}
let nouveautesDaysWindow = 60;
const NOUVEAUTES_WINDOW_STEP = 60;
let nouveautesHasMoreEbdz = false;
let nouveautesLoadingOlder = false;
let nouveautesLoadingInitial = false;
// Faux tant que seuls les NOUVEAUTES_INITIAL_LIMIT premiers éléments sont chargés: le reste
// de la fenêtre n'est récupéré qu'à la demande (« Charger plus »), pas automatiquement.
let nouveautesFullWindowLoaded = false;
let nouveautesDisplayedCount = 0;
const NOUVEAUTES_PAGE_SIZE = 30;

let nouveautesPendingFilenames = new Set();

function _nouveautesImportStatus(event) {
    const filenames = event.type === 'ebdz' ? (event.links || []).map(l => l.filename) : [event.filename];
    if (filenames.some(f => nouveautesPendingFilenames.has(f))) return 'pending';
    if ((event.type === 'telegram' || event.type === 'rss') && event.downloaded) return 'downloaded';
    return null;
}

// Crayon « choisir ou changer le match » à côté du nom de la série (colonne Détails),
// matchée ou non - plus dans la colonne de la coche.
function _nouveautesMatchPencilHtml(event) {
    const seriesId = event.type === 'ebdz' ? event.matched_series_id : event.series_id;
    const idArg = seriesId == null ? 'null' : seriesId;
    if (event.type === 'ebdz') {
        return `<a href="#" class="icon-owned" data-tooltip="Choisir ou changer le match EBDZ" onclick="event.stopPropagation(); event.preventDefault(); openEbdzThreadMatchModal('${escapeForAttribute(event.thread_id)}', '${escapeForAttribute(event.title || '')}', ${idArg})">${svgIcon('pencil')}</a>`;
    }
    if (event.type === 'rss') {
        return `<a href="#" class="icon-owned" data-tooltip="Choisir ou changer le match RSS" onclick="event.stopPropagation(); event.preventDefault(); openTelegramMatchOverrideModal('${escapeForAttribute(event.title || '')}', ${idArg}, 'rss', '${escapeForAttribute(event.link || '')}')">${svgIcon('pencil')}</a>`;
    }
    if (event.type === 'telegram') {
        return `<a href="#" class="icon-owned" data-tooltip="Choisir ou changer le match Telegram" onclick="event.stopPropagation(); event.preventDefault(); openTelegramMatchOverrideModal('${escapeForAttribute(event.filename || '')}', ${idArg})">${svgIcon('pencil')}</a>`;
    }
    return '';
}

function _nouveautesSeriesHtml(event) {
    // Série locale rattachée, sinon fiche du catalogue Bédéthèque (bedetheque_title/url,
    // même repli pour RSS, EBDZ et Telegram).
    const seriesTitle = (event.type === 'ebdz' ? event.matched_series_title : event.series_title) || event.bedetheque_title;
    const bedethequeUrl = (event.type === 'ebdz' ? event.matched_bedetheque_url : event.bedetheque_url) || event.bedetheque_url;
    const pencilHtml = _nouveautesMatchPencilHtml(event);
    if (!seriesTitle && !bedethequeUrl) {
        return pencilHtml ? `<div class="nouveautes-matched-series">${pencilHtml}</div>` : '';
    }

    // Le lien et son logo restent ensemble dans Détails, y compris lorsqu'une source
    // fournit une fiche Bédéthèque avant le rattachement à une série locale.
    const label = seriesTitle || 'Bédéthèque';
    // Série possédée : sa couverture s'affiche au survol du nom (voir _initNouveautesCoverPreview).
    const ownedId = event.type === 'ebdz' ? event.matched_series_id : event.series_id;
    // Série non possédée : couverture lue sur Bédéthèque au survol (une fois, puis gardée).
    const coverAttr = ownedId ? ` data-cover-series-id="${Number(ownedId)}"`
        : (bedethequeUrl ? ` data-cover-bdt-url="${escapeHtml(bedethequeUrl)}"` : '');
    const content = bedethequeUrl
        ? `<a href="${escapeHtml(bedethequeUrl)}"${coverAttr} target="_blank" rel="noopener noreferrer"${ownedId ? '' : ' data-tooltip="Voir la série sur Bédéthèque"'} onclick="event.stopPropagation()"><img src="/static/img/bedetheque-logo.png" alt="" style="width:14px; height:14px; vertical-align:-2px; margin-right:4px;">${escapeHtml(label)}</a>`
        : `<span${coverAttr}>${escapeHtml(label)}</span>`;
    // Tags Bédéthèque (genre, années, tomes, parution) sur la ligne de la série, à côté de son nom.
    return `<div class="nouveautes-matched-series has-series" style="display:flex; align-items:center; flex-wrap:wrap; gap:6px;">${content}${pencilHtml}${_nouveautesBdtTagsHtml(event)}</div>`;
}

// « pour les séries que l'on possède, affiche la couverture en passant sur le nom » :
// une vignette flottante, chargée une fois par série (GET /api/series/<id>).
const _nouveautesCoverCache = new Map();

function _nouveautesSeriesCover(seriesId) {
    if (!_nouveautesCoverCache.has(seriesId)) {
        _nouveautesCoverCache.set(seriesId, fetch(`/api/series/${seriesId}`)
            .then(response => response.ok ? response.json() : null)
            .then(data => {
                if (!data) return null;
                const path = data.local_cover_path
                    || Object.values(data).find(value => value && typeof value === 'object' && value.cover_path)?.cover_path;
                if (!path) return null;
                return { url: /^(https?:)?\//.test(path) ? path : `/${path}`, title: data.title || '' };
            })
            .catch(() => null));
    }
    return _nouveautesCoverCache.get(seriesId);
}

// « Aventure, Humour · 2019–2024 · 5 tomes · Série en cours » : lu dans la fiche Bédéthèque
// déjà ouverte pour le drapeau (aucune lecture de plus).
function _nouveautesMetaText(meta) {
    if (!meta) return '';
    const years = meta.year_start ? (meta.year_end && meta.year_end !== meta.year_start
        ? `${meta.year_start}–${meta.year_end}` : `${meta.year_start}`) : '';
    const tomes = meta.total_volumes ? `${meta.total_volumes} tome${meta.total_volumes > 1 ? 's' : ''}` : '';
    return [meta.genre, years, tomes, meta.status].filter(Boolean).join(' · ');
}

// Tags Bédéthèque (genre, années, tomes, parution) à côté du nom, remplis dès que l'origine
// de la fiche est connue (même lecture que le drapeau).
function _nouveautesBdtTagsInner(meta) {
    if (!meta) return '';
    const years = meta.year_start ? (meta.year_end && meta.year_end !== meta.year_start
        ? `${meta.year_start}–${meta.year_end}` : `${meta.year_start}`) : '';
    const tags = [...String(meta.genre || '').split(',').map(g => g.trim()).filter(Boolean).map(g => ['genre', g]),
        years && ['years', years],
        meta.total_volumes && ['tomes', `${meta.total_volumes} tome${meta.total_volumes > 1 ? 's' : ''}`],
        meta.status && ['status', meta.status]].filter(Boolean);
    return tags.map(([kind, text]) => `<span class="nouveautes-bdt-tag is-${kind}">${escapeHtml(text)}</span>`).join('');
}

function _nouveautesBdtTagsHtml(event) {
    const url = _nouveautesBedethequeUrl(event);
    if (!url) return '';
    return `<span class="nouveautes-bdt-tags" data-bdt-url="${escapeHtml(url)}">${_nouveautesBdtTagsInner(_nouveautesOriginCache[url]?.meta)}</span>`;
}

function _nouveautesBedethequeCover(url, title) {
    const key = `bdt:${url}`;
    if (!_nouveautesCoverCache.has(key)) {
        const request = fetch(`/api/bedetheque/series-cover?url=${encodeURIComponent(url)}`)
            .then(response => response.ok ? response.json() : null)
            .then(data => {
                // Bédéthèque en pause ou budget atteint : on pourra réessayer au prochain survol.
                if (data && data.limited) _nouveautesCoverCache.delete(key);
                if (data && data.meta && _nouveautesOriginCache[url]) {
                    _nouveautesOriginCache[url].meta = data.meta;
                    _fillNouveautesGenreSlots();
                    _saveNouveautesOrigins();
                }
                return data && (data.cover || data.meta) ? { url: data.cover, title: title || '', meta: data.meta } : null;
            })
            .catch(() => { _nouveautesCoverCache.delete(key); return null; });
        _nouveautesCoverCache.set(key, request);
    }
    return _nouveautesCoverCache.get(key);
}

function _initNouveautesCoverPreview() {
    const body = document.getElementById('nouveautes-events-body');
    if (!body || body._coverPreview) return;
    body._coverPreview = true;
    const tip = document.createElement('div');
    tip.className = 'nouveautes-cover-tip';
    tip.hidden = true;
    document.body.appendChild(tip);
    let current = null;
    const place = target => {
        const rect = target.getBoundingClientRect();
        const width = 150;
        const left = Math.min(window.innerWidth - width - 12, rect.right + 12);
        const top = Math.max(8, Math.min(window.innerHeight - 230, rect.top - 40));
        tip.style.left = `${Math.max(8, left)}px`;
        tip.style.top = `${top}px`;
    };
    body.addEventListener('mouseover', async event => {
        const target = event.target.closest('[data-cover-series-id], [data-cover-bdt-url]');
        if (!target || target === current) return;
        current = target;
        const cover = target.dataset.coverSeriesId
            ? await _nouveautesSeriesCover(Number(target.dataset.coverSeriesId))
            : await _nouveautesBedethequeCover(target.dataset.coverBdtUrl, target.textContent.trim());
        if (current !== target || !cover) return;
        if (!cover.url) return;
        tip.innerHTML = `<img src="${escapeHtml(cover.url)}" alt="">${cover.title ? `<span>${escapeHtml(cover.title)}</span>` : ''}`;
        place(target);
        tip.hidden = false;
    });
    body.addEventListener('mouseout', event => {
        const target = event.target.closest('[data-cover-series-id], [data-cover-bdt-url]');
        if (!target || target.contains(event.relatedTarget)) return;
        current = null;
        tip.hidden = true;
    });
    window.addEventListener('scroll', () => { current = null; tip.hidden = true; }, { passive: true });
}

// Colonne Genre (BD / Comics / Manga) : origine de la fiche Bédéthèque de la série, lue par
// POST /api/bedetheque/origins (bibliothèque, puis cache, puis page Bédéthèque - quelques
// fiches par appel, le serveur répond « pending » tant qu'il en reste). Gardée en mémoire
// pour la page ; le filtre Genre charge les origines de toutes les lignes, pas seulement des
// lignes affichées.
const NOUVEAUTES_ORIGINS_KEY = 'bullarr:nouveautes:origins:v4';
// Les origines ne changent pas: gardées dans le navigateur, elles ne sont redemandées au serveur
// (puis à Bédéthèque) que pour les séries jamais vues.
const _nouveautesOriginCache = (() => {
    try {
        const stored = JSON.parse(localStorage.getItem(NOUVEAUTES_ORIGINS_KEY) || '{}') || {};
        // Tags absents gardés avant meta_pending : redemandés une fois (le serveur dit s'ils sont réglés).
        Object.values(stored).forEach(value => { if (value && value.meta === null && !value.metaFinal) delete value.meta; });
        return stored;
    } catch (e) { return {}; }
})();

function _saveNouveautesOrigins() {
    try {
        const known = {};
        Object.entries(_nouveautesOriginCache).forEach(([url, value]) => { if (value && value.origin) known[url] = value; });
        localStorage.setItem(NOUVEAUTES_ORIGINS_KEY, JSON.stringify(known));
    } catch (e) { /* stockage indisponible ou plein: les origines seront redemandées */ }
}
let _nouveautesOriginRun = null;

// Réglage « Genres affichés dans Nouveautés » retiré (« ça n'a pas l'air de marcher, tu peux
// supprimer ça ») : tous les genres restent affichés.
const nouveautesRssGenres = new Set(['bd', 'comics', 'manga']);

function _nouveautesRssGenreHidden(event) {
    if (event.type !== 'rss' || nouveautesRssGenres.size >= 3) return false;
    const kind = _nouveautesGenreKind(event);
    return !!kind && !nouveautesRssGenres.has(kind);
}

function _nouveautesBedethequeUrl(event) {
    return (event.type === 'ebdz' ? event.matched_bedetheque_url : event.bedetheque_url) || event.bedetheque_url || '';
}

function _nouveautesGenreKind(event) {
    const url = _nouveautesBedethequeUrl(event);
    return (url && _nouveautesOriginCache[url]?.kind) || null;
}

function _nouveautesGenreCellHtml(event) {
    const url = _nouveautesBedethequeUrl(event);
    const known = url ? _nouveautesOriginCache[url] : null;
    return `<td class="nouveautes-genre-cell" style="padding:10px;">${url
        ? `<span class="nouveautes-origin-slot" data-bdt-url="${escapeHtml(url)}"${known && known.meta ? ` data-tooltip="${escapeHtml(_nouveautesMetaText(known.meta))}"` : ''}>${known ? bedethequeOriginHtml(known.origin) : ''}</span>`
        : ''}</td>`;
}

function _fillNouveautesGenreSlots() {
    document.querySelectorAll('#nouveautes-events-body .nouveautes-origin-slot[data-bdt-url]').forEach(slot => {
        const known = _nouveautesOriginCache[slot.dataset.bdtUrl];
        if (known && !slot.innerHTML) slot.innerHTML = bedethequeOriginHtml(known.origin);
        if (known && known.meta && !slot.dataset.tooltip) slot.dataset.tooltip = _nouveautesMetaText(known.meta);
    });
    document.querySelectorAll('#nouveautes-events-body .nouveautes-bdt-tags[data-bdt-url]:empty').forEach(box => {
        const meta = _nouveautesOriginCache[box.dataset.bdtUrl]?.meta;
        if (meta) box.innerHTML = _nouveautesBdtTagsInner(meta);
    });
}

// Retourne true si de nouvelles origines ont été lues.
async function loadNouveautesOrigins(urls) {
    if (_nouveautesOriginRun) await _nouveautesOriginRun;
    const wanted = [...new Set((urls || []).filter(Boolean))];
    const unknown = url => !(url in _nouveautesOriginCache) || _nouveautesOriginCache[url].meta === undefined;
    let missing = wanted.filter(unknown);
    if (!missing.length) return false;
    _nouveautesOriginRun = (async () => {
        for (let round = 0; round < 60 && missing.length; round++) {
            try {
                const response = await fetch('/api/bedetheque/origins', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ urls: missing.slice(0, 100) })
                });
                const data = await response.json().catch(() => ({}));
                if (!response.ok || !data.success) return;
                const answered = Object.entries(data.origins || {});
                // meta_pending : fiche pas encore lue, tags redemandés au tour suivant (meta undefined).
                answered.forEach(([url, value]) => {
                    _nouveautesOriginCache[url] = value.meta_pending && !value.meta
                        ? { ...value, meta: undefined }
                        : { ...value, meta: value.meta || null, metaFinal: true };
                });
                _fillNouveautesGenreSlots();
                _saveNouveautesOrigins();
                // Budget horaire épuisé ou Bédéthèque en pause : on n'insiste pas, ces adresses
                // seront reprises à la prochaine ouverture de la page (rien n'est marqué inconnu).
                if (data.limited) return;
                // Rien de lu et rien en attente côté serveur : adresses non reconnues, on les écarte.
                if (!answered.length && !data.pending) {
                    missing.slice(0, 100).forEach(url => { _nouveautesOriginCache[url] = { origin: null, kind: null, meta: null }; });
                }
            } catch (error) {
                console.warn('Origine Bédéthèque indisponible:', error);
                return;
            }
            missing = wanted.filter(unknown);
            if (missing.length) await new Promise(resolve => setTimeout(resolve, 300));
        }
    })();
    try { await _nouveautesOriginRun; } finally { _nouveautesOriginRun = null; }
    return true;
}

// Lignes affichées d'abord (drapeaux visibles tout de suite) ; avec un filtre Genre actif,
// toutes les lignes, puis le tableau est redessiné avec les résultats.
async function fillNouveautesOriginFlags() {
    const visibleUrls = [...document.querySelectorAll('#nouveautes-events-body .nouveautes-origin-slot[data-bdt-url]')]
        .map(slot => slot.dataset.bdtUrl);
    const loadedVisible = await loadNouveautesOrigins(visibleUrls);
    // Genres RSS restreints : les origines de toutes les lignes RSS sont nécessaires pour
    // masquer les genres décochés (pas seulement des lignes affichées).
    if (nouveautesRssGenres.size < 3) {
        const loadedRss = await loadNouveautesOrigins(allNouveautesEvents.filter(e => e.type === 'rss').map(_nouveautesBedethequeUrl));
        if ((loadedVisible || loadedRss) && !_nouveautesGenreFilterValue()) renderNouveautesEvents(false);
    }
    if (_nouveautesGenreFilterValue()) {
        // Redessiné seulement si de nouvelles origines ont été lues (sinon boucle sans fin :
        // chaque rendu relance ce remplissage).
        const loaded = await loadNouveautesOrigins(allNouveautesEvents.map(_nouveautesBedethequeUrl));
        if (loaded && _nouveautesGenreFilterValue()) renderNouveautesEvents(false);
    }
}

function _nouveautesGenreFilterValue() {
    return document.getElementById('nouveautesGenreFilter')?.value || '';
}

function _nouveautesMatchedHtml(event) {
    const seriesId = event.type === 'ebdz' ? event.matched_series_id : event.series_id;
    if (!_nouveautesMatched(event)) return '';
    const matchedSeriesTitle = event.type === 'ebdz' ? event.matched_series_title : event.series_title;
    const checkTooltip = matchedSeriesTitle
        ? `Déjà dans votre bibliothèque : ${escapeForAttribute(matchedSeriesTitle)}`
        : 'Déjà dans votre bibliothèque';
    const checkHtml = seriesId
        ? `<a href="/series/${seriesId}" class="nouveautes-series-pill" data-tooltip="${checkTooltip} - ouvrir la fiche" onclick="event.stopPropagation()">${svgIcon('library')}<span>Fiche</span></a>`
        : `<span class="nouveautes-series-pill" data-tooltip="${checkTooltip}">${svgIcon('library')}<span>En biblio</span></span>`;
    if (event.type === 'ebdz') {
        const missing = event.missing_links_count || 0;
        if (missing > 0) {
            return `${checkHtml} <span class="badge-missing" data-tooltip="${missing} fichier${missing > 1 ? 's' : ''} de ce sujet manquant${missing > 1 ? 's' : ''} dans votre bibliothèque">${missing}</span>`;
        }
        return checkHtml;
    }
    if (event.already_owned === false) {
        return `${checkHtml} <span class="badge-missing" data-tooltip="Ce fichier n'est pas encore dans votre bibliothèque">manquant</span>`;
    }
    return checkHtml;
}

// Création d'une série depuis une fenêtre de rattachement de Nouveautés, avec l'interface de la page Import
// (voir _renderMatchSeriesPicker plus bas): le bouton Bédéthèque du champ « Nom de la nouvelle série » ouvre la
// fenêtre de recherche avec couvertures (match-modal.js) et mémorise la fiche choisie pour la série à créer.
const _nouveautesNewSeriesPicks = {};
let _nouveautesMatchTargetPrefix = null;

function _nouveautesTitleToSeriesName(title) {
    return String(title || '').replace(/[\\/:*?"<>|]/g, ' ').replace(/\s+/g, ' ').trim();
}

function _updateNewSeriesBedethequeIndicator(prefix) {
    const pick = _nouveautesNewSeriesPicks[prefix];
    const img = document.querySelector(`#${prefix}-new-series-bedetheque-btn img`);
    if (img) { img.style.filter = pick ? 'none' : 'grayscale(1)'; img.style.opacity = pick ? '1' : '.55'; }
    const status = document.getElementById(`${prefix}-new-series-status`);
    if (status) status.textContent = pick ? `Matché Bédéthèque : ${pick.title || pick.url}` : '';
}

// Fenêtre « Matcher sur Bédéthèque » (recherche par titre ou adresse, couvertures), comme sur Import.
function openNouveautesBedethequeMatchModal(prefix) {
    _nouveautesMatchTargetPrefix = prefix;
    const input = document.getElementById(`${prefix}-new-series-name`);
    let modal = document.getElementById('nouveautes-bedetheque-match-modal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'nouveautes-bedetheque-match-modal';
        modal.className = 'modal';
        modal.innerHTML = `
            <div class="modal-content" style="max-width:700px;">
                <span class="close-modal" onclick="closeNouveautesBedethequeMatchModal()">×</span>
                <div id="nouveautes-bedetheque-match-body"></div>
            </div>`;
    }
    // Replacée en fin de <body> à chaque ouverture: elle doit passer au-dessus de la fenêtre de rattachement.
    document.body.appendChild(modal);
    modal.classList.add('active');
    document.getElementById('nouveautes-bedetheque-match-body').innerHTML = buildMatchModalBodyHtml({
        logoSrc: '/static/img/bedetheque-logo.png',
        title: 'Matcher sur Bedetheque',
        helpText: "Cherchez par titre ou collez directement l'URL de la fiche série Bedetheque.",
        queryId: 'nouveautes-bedetheque-match-query',
        queryPlaceholder: 'Entrez le nom de série ou adresse Bedetheque...',
        prefillValue: input ? input.value.trim() : '',
        resultsId: 'nouveautes-bedetheque-match-results',
        searchOnclick: 'searchNouveautesBedethequeCandidates()',
        autoSearch: true,
    });
    wireMatchModalEnterKeys('nouveautes-bedetheque-match-query', searchNouveautesBedethequeCandidates);
    searchNouveautesBedethequeCandidates();
}

function closeNouveautesBedethequeMatchModal() {
    document.getElementById('nouveautes-bedetheque-match-modal')?.classList.remove('active');
}

async function searchNouveautesBedethequeCandidates() {
    const resultsEl = document.getElementById('nouveautes-bedetheque-match-results');
    const query = document.getElementById('nouveautes-bedetheque-match-query').value.trim();
    if (!query) { resultsEl.innerHTML = ''; return; }
    resultsEl.innerHTML = '<div class="loading"><div class="spinner"></div></div>';
    try {
        const data = await (await fetch(`/api/bedetheque/search?q=${encodeURIComponent(query)}`)).json();
        if (!data.success) { resultsEl.innerHTML = matchModalErrorHtml(data.error || 'Erreur inconnue'); return; }
        if (!data.results || !data.results.length) { resultsEl.innerHTML = matchModalNoResultsHtml('Aucune série trouvée sur Bedetheque'); return; }
        resultsEl.innerHTML = data.results.map((result, index) => bedethequeMatchCandidateCardHtml(
            `pickNouveautesBedethequeMatch('${escapeForAttribute(result.url)}', '${escapeForAttribute(result.title)}')`,
            result.title, escapeHtml(result.genre || ''), index, 'nouveautes-bedetheque-match'
        )).join('');
        loadBedethequeMatchCandidateCovers(data.results, 'nouveautes-bedetheque-match');
    } catch (error) {
        resultsEl.innerHTML = matchModalErrorHtml(error.message);
    }
}

function pickNouveautesBedethequeMatch(url, title) {
    const prefix = _nouveautesMatchTargetPrefix;
    closeNouveautesBedethequeMatchModal();
    const input = prefix && document.getElementById(`${prefix}-new-series-name`);
    if (!input) return;
    // La série sera créée sous le nom de la fiche choisie, aligné avec son match.
    if (title) input.value = _nouveautesTitleToSeriesName(title);
    _nouveautesNewSeriesPicks[prefix] = { url, title };
    _updateNewSeriesBedethequeIndicator(prefix);
}

// Sélecteur de série des fenêtres « Matcher la série »: même interface que « Sélectionner la destination » sur la
// page Import (import.js): champ « Série » avec recherche et liste déroulante dont la première entrée est
// « ➕ Créer une nouvelle série »; cette entrée fait apparaître « Nom de la nouvelle série » avec le bouton
// Bédéthèque; Annuler / Valider en bas. La série n'est créée qu'à la validation.
function _renderMatchSeriesPicker(prefix, { container, candidates, currentSeriesId, defaultNewName, onChosen, onNameOnly, onCancel }) {
    delete _nouveautesNewSeriesPicks[prefix];
    container.innerHTML = `
        <div class="destination-selector">
            <div class="form-group">
                <label for="${prefix}-series-search">Série</label>
                <div class="series-combobox">
                    <input type="text" id="${prefix}-series-search" autocomplete="off" placeholder="Tapez pour rechercher une série...">
                    <div class="series-combobox-list" id="${prefix}-series-list"></div>
                </div>
            </div>
            <div class="form-group" id="${prefix}-new-series-group" style="display:none;">
                <label for="${prefix}-new-series-name">Nom de la nouvelle série</label>
                <div style="display:flex; gap:8px; align-items:center;">
                    <input type="text" id="${prefix}-new-series-name" placeholder="Nom de la série" style="flex:1;" value="${escapeHtml(defaultNewName || '')}">
                    <button type="button" class="btn-icon-only" id="${prefix}-new-series-bedetheque-btn" data-tooltip="Matcher sur Bédéthèque">
                        <img src="/static/img/bedetheque-logo.png" alt="Bédéthèque" style="width:18px; height:18px; vertical-align:middle; filter:grayscale(1); opacity:.55;">
                    </button>
                </div>
                <small id="${prefix}-new-series-status" style="display:block; margin-top:4px; color:var(--color-text-muted);"></small>
            </div>
            <div class="form-actions">
                <button type="button" class="btn match-series-cancel" id="${prefix}-cancel">Annuler</button>
                <button type="button" class="btn btn-success match-series-validate" id="${prefix}-validate">${svgIcon('check')} Valider</button>
            </div>
        </div>`;
    const input = document.getElementById(`${prefix}-series-search`);
    const list = document.getElementById(`${prefix}-series-list`);
    const newGroup = document.getElementById(`${prefix}-new-series-group`);
    const nameInput = document.getElementById(`${prefix}-new-series-name`);
    const NAME_ONLY_VALUE = '__name_only__';
    const NAME_ONLY_LABEL = '🏷️ Associer un nom / Bédéthèque (sans créer la série)';
    const NEW_VALUE = '__new__';
    const NEW_LABEL = '➕ Créer une nouvelle série';
    const nameLabelEl = newGroup.querySelector('label');
    let selected = null;

    const placeList = () => {
        const rect = input.getBoundingClientRect();
        list.style.left = `${rect.left}px`;
        list.style.top = `${rect.bottom + 4}px`;
        list.style.width = `${rect.width}px`;
    };
    const renderList = query => {
        const needle = navNormalizeSearch((query || '').trim());
        const items = [];
        if (onNameOnly && (!needle || navNormalizeSearch(NAME_ONLY_LABEL).includes(needle))) items.push({ value: NAME_ONLY_VALUE, label: NAME_ONLY_LABEL });
        if (!needle || navNormalizeSearch(NEW_LABEL).includes(needle)) items.push({ value: NEW_VALUE, label: NEW_LABEL });
        candidates
            .filter(candidate => navNormalizeSearch(candidate.title).includes(needle))
            .sort((a, b) => Number(b.id === currentSeriesId) - Number(a.id === currentSeriesId))
            .slice(0, 50)
            .forEach(candidate => items.push({
                value: String(candidate.id), title: candidate.title,
                label: candidate.title + (candidate.id === currentSeriesId ? ' ✅ Match actuel' : ''),
            }));
        list.innerHTML = items.length
            ? items.map((item, index) => `<button type="button" class="series-combobox-item${selected && selected.value === item.value ? ' active' : ''}" data-item-index="${index}">${escapeHtml(item.label)}</button>`).join('')
            : '<div class="series-combobox-empty">Aucune série ne correspond</div>';
        list._items = items;
        placeList();
        list.style.display = 'block';
    };
    const choose = item => {
        selected = item;
        const isCustom = item.value === NEW_VALUE || item.value === NAME_ONLY_VALUE;
        input.value = item.value === NAME_ONLY_VALUE ? NAME_ONLY_LABEL : (item.value === NEW_VALUE ? NEW_LABEL : item.title);
        list.style.display = 'none';
        newGroup.style.display = isCustom ? 'block' : 'none';
        if (nameLabelEl) {
            nameLabelEl.textContent = item.value === NAME_ONLY_VALUE
                ? 'Nom de la série (sans créer sur le serveur)'
                : 'Nom de la nouvelle série';
        }
        if (isCustom) nameInput.focus();
    };

    input.addEventListener('focus', () => renderList(''));
    input.addEventListener('input', () => renderList(input.value));
    input.addEventListener('blur', () => { list.style.display = 'none'; });
    // mousedown (et non click): le champ garde le focus, sinon sa perte ferme la liste avant le choix.
    list.addEventListener('mousedown', event => {
        const button = event.target.closest('[data-item-index]');
        if (!button) return;
        event.preventDefault();
        choose(list._items[Number(button.dataset.itemIndex)]);
    });
    nameInput.addEventListener('input', () => {
        // Un nom modifié à la main n'est plus celui de la fiche choisie.
        const pick = _nouveautesNewSeriesPicks[prefix];
        if (pick && _nouveautesTitleToSeriesName(pick.title) !== nameInput.value.trim()) {
            delete _nouveautesNewSeriesPicks[prefix];
            _updateNewSeriesBedethequeIndicator(prefix);
        }
    });
    document.getElementById(`${prefix}-new-series-bedetheque-btn`).addEventListener('click', () => openNouveautesBedethequeMatchModal(prefix));
    document.getElementById(`${prefix}-cancel`).addEventListener('click', onCancel);

    const validateButton = document.getElementById(`${prefix}-validate`);
    validateButton.addEventListener('click', async () => {
        if (!selected) { alert('Veuillez sélectionner une série'); return; }
        if (selected.value === NAME_ONLY_VALUE && onNameOnly) {
            const name = nameInput.value.trim();
            if (!name) { alert('Veuillez entrer un nom de série'); return; }
            const pick = _nouveautesNewSeriesPicks[prefix];
            const label = validateButton.textContent;
            validateButton.disabled = true;
            validateButton.textContent = 'Association…';
            try {
                await onNameOnly(name, pick ? pick.url : '');
            } catch (error) {
                validateButton.disabled = false;
                validateButton.textContent = label;
                alert('❌ ' + error.message);
            }
            return;
        }
        if (selected.value !== NEW_VALUE) { await onChosen(Number(selected.value), selected.title); return; }
        const name = nameInput.value.trim();
        if (!name) { alert('Veuillez entrer un nom pour la nouvelle série'); return; }
        const label = validateButton.textContent;
        validateButton.disabled = true;
        validateButton.textContent = 'Création de la série…';
        try {
            // Sans fiche choisie, la meilleure fiche Bédéthèque du nom est cherchée (comme pour l'éclair ⚡).
            const pick = _nouveautesNewSeriesPicks[prefix];
            const created = await _resolveSeriesForAutoAdd(name, null, pick ? pick.url : null, true);
            if (!created || !created.seriesId) throw new Error('Création impossible');
            await onChosen(created.seriesId, name);
        } catch (error) {
            validateButton.disabled = false;
            validateButton.textContent = label;
            alert('❌ ' + error.message);
        }
    });
}

// "dans nouveautés ca a match une mauvaise serie... changer ca et selectionner
// manuellement la série" côté Telegram (voir changeMatchHtml, _nouveautesMatchedHtml
// ci-dessus) - même principe de liste filtrable que openMergeSeriesModal (library.js),
// réimplémenté ici (cette page ne charge pas library.js, 7500+ lignes, voir
// series-detail.html pour le choix équivalent côté EBDZ) mais listant TOUTES les
// bibliothèques (pas une seule): Nouveautés n'a pas de "série source" dont on connaîtrait
// déjà la bibliothèque, contrairement à une fusion lancée depuis une fiche série précise.
async function confirmNouveautesNameOverride(items, title, bedethequeUrl = '') {
    const response = await fetch('/api/ebdz/nouveautes/name-override', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ items, title, bedetheque_url: bedethequeUrl || '' }),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok || !data.success) throw new Error(data.error || 'Association impossible');
    closeTelegramMatchOverrideModal();
    closeEbdzThreadMatchModal();
    loadNouveautesEvents(false, false);
}

async function openTelegramMatchOverrideModal(filename, currentSeriesId, source = 'telegram', sourceIdentity = null) {
    let modal = document.getElementById('telegram-match-override-modal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'telegram-match-override-modal';
        modal.className = 'modal';
        document.body.appendChild(modal);
    }
    modal.innerHTML = '<div class="modal-content"><div class="loading"><div class="spinner"></div></div></div>';
    modal.classList.add('active');

    try {
        const libs = await (await fetch('/api/libraries')).json();
        const perLibrary = await Promise.all(
            (Array.isArray(libs) ? libs : []).map(lib => fetch(`/api/library/${lib.id}/series`).then(r => r.json()).catch(() => []))
        );
        const candidates = perLibrary.flat();

        modal.innerHTML = `
            <div class="modal-content match-series-modal">
                <span class="close-modal" onclick="closeTelegramMatchOverrideModal()" aria-label="Fermer">×</span>
                <h2 class="modal-title">${svgIcon('link')} Matcher la série</h2>
                <p class="modal-subtitle">Choisissez la série de ce fichier :</p>
                <div class="match-series-file">${escapeHtml(filename)}</div>
                <div id="telegram-match-override-candidates"></div>
            </div>
        `;
        _renderMatchSeriesPicker('telegram-match', {
            container: document.getElementById('telegram-match-override-candidates'),
            candidates, currentSeriesId,
            defaultNewName: String(filename || '').replace(/\.[a-z0-9]{2,4}$/i, '').replace(/[._]+/g, ' ').trim(),
            onChosen: (seriesId, title) => confirmTelegramMatchOverride(filename, seriesId, title, source, sourceIdentity || ''),
            onNameOnly: (title, url) => confirmNouveautesNameOverride([
                source === 'rss'
                    ? { source: 'rss', link: sourceIdentity || '', item_title: filename }
                    : { source: 'telegram', filename }
            ], title, url),
            onCancel: closeTelegramMatchOverrideModal,
        });
    } catch (error) {
        modal.innerHTML = `
            <div class="modal-content">
                <span class="close-modal" onclick="closeTelegramMatchOverrideModal()">×</span>
                <div class="no-data"><p>❌ ${escapeHtml(error.message)}</p></div>
            </div>
        `;
    }
}

function closeTelegramMatchOverrideModal() {
    const modal = document.getElementById('telegram-match-override-modal');
    if (modal) modal.classList.remove('active');
}

async function confirmTelegramMatchOverride(filename, seriesId, seriesTitle, source = 'telegram', sourceIdentity = '') {
    const candidatesEl = document.getElementById('telegram-match-override-candidates');
    candidatesEl.innerHTML = '<div class="loading"><div class="spinner"></div></div>';
    try {
        const isRss = source === 'rss';
        const response = await fetch(isRss ? '/api/ebdz/rss/match-override' : '/api/telegram-channels/match-override', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(isRss ? { link: sourceIdentity, title: filename, series_id: seriesId } : { filename, series_id: seriesId })
        });
        const data = await response.json();
        if (!data.success) {
            alert('❌ ' + (data.error || 'Erreur inconnue'));
            closeTelegramMatchOverrideModal();
            return;
        }
        closeTelegramMatchOverrideModal();
        // Recharge les données (pas de rescrape, pas de reset de page/filtres) pour que
        // _annotate_already_in_library reprenne la correction tout juste enregistrée.
        loadNouveautesEvents(false, false);
    } catch (error) {
        alert('❌ Erreur de connexion: ' + error.message);
        closeTelegramMatchOverrideModal();
    }
}

// Rattachement d'un groupe entier (en-tête de série) : la série choisie est appliquée à
// chaque album du groupe avec le même appel que son crayon individuel (sujet EBDZ,
// correction RSS ou Telegram), puis la page est rechargée une seule fois.
async function openNouveautesGroupMatchModal(indices, groupName) {
    const events = indices.map(i => allNouveautesEvents[i]).filter(Boolean);
    if (!events.length) return;
    let modal = document.getElementById('telegram-match-override-modal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'telegram-match-override-modal';
        modal.className = 'modal';
        document.body.appendChild(modal);
    }
    modal.innerHTML = '<div class="modal-content"><div class="loading"><div class="spinner"></div></div></div>';
    modal.classList.add('active');
    try {
        const libs = await (await fetch('/api/libraries')).json();
        const perLibrary = await Promise.all((Array.isArray(libs) ? libs : []).map(lib => fetch(`/api/library/${lib.id}/series`).then(r => r.json()).catch(() => [])));
        const candidates = perLibrary.flat();
        const first = events[0];
        const currentSeriesId = (first.type === 'ebdz' ? first.matched_series_id : first.series_id) ?? null;
        modal.innerHTML = `
            <div class="modal-content match-series-modal">
                <span class="close-modal" onclick="closeTelegramMatchOverrideModal()" aria-label="Fermer">×</span>
                <h2 class="modal-title">${svgIcon('link')} Matcher la série</h2>
                <p class="modal-subtitle">Choisissez la série des <strong>${events.length} albums</strong> de ce groupe :</p>
                <div class="match-series-file">${escapeHtml(groupName)}</div>
                <div id="telegram-match-override-candidates"></div>
            </div>`;
        _renderMatchSeriesPicker('group-match', {
            container: document.getElementById('telegram-match-override-candidates'),
            candidates, currentSeriesId,
            defaultNewName: _nouveautesTitleToSeriesName(groupName),
            onChosen: seriesId => confirmNouveautesGroupMatch(events, seriesId),
            onNameOnly: (title, url) => confirmNouveautesNameOverride(events.map(ev => (
                ev.type === 'ebdz' ? { source: 'ebdz', thread_id: ev.thread_id, thread_url: ev.url || '' }
                : ev.type === 'rss' ? { source: 'rss', link: ev.link || '', item_title: ev.title || '' }
                : { source: 'telegram', filename: ev.filename || '' }
            )), title, url),
            onCancel: closeTelegramMatchOverrideModal,
        });
    } catch (error) {
        modal.innerHTML = `<div class="modal-content"><span class="close-modal" onclick="closeTelegramMatchOverrideModal()">×</span><div class="no-data"><p>❌ ${escapeHtml(error.message)}</p></div></div>`;
    }
}

async function confirmNouveautesGroupMatch(events, seriesId) {
    const container = document.getElementById('telegram-match-override-candidates');
    if (container) container.innerHTML = '<div class="loading"><div class="spinner"></div></div>';
    const post = async (url, body) => {
        const response = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
        const data = await response.json().catch(() => ({}));
        if (!response.ok || !data.success) throw new Error(data.error || 'Match impossible');
    };
    const errors = [];
    const ebdzThreads = new Set();
    for (const event of events) {
        try {
            if (event.type === 'ebdz') {
                if (ebdzThreads.has(event.thread_id)) continue;
                ebdzThreads.add(event.thread_id);
                await post(`/api/series/${seriesId}/ebdz-match`, { thread_id: event.thread_id });
            } else if (event.type === 'rss') {
                await post('/api/ebdz/rss/match-override', { link: event.link || '', title: event.title || '', series_id: seriesId });
            } else if (event.type === 'telegram') {
                await post('/api/telegram-channels/match-override', { filename: event.filename, series_id: seriesId });
            }
        } catch (error) {
            errors.push(`${event.title || event.filename || ''} : ${error.message}`);
        }
    }
    closeTelegramMatchOverrideModal();
    if (errors.length) alert(`❌ ${errors.length} album(s) non rattaché(s) :\n${errors.slice(0, 5).join('\n')}`);
    loadNouveautesEvents(false, false);
}

// Modale de rattachement manuel d'un sujet EBDZ depuis Nouveautés. Contrairement
// au raccourci historique vers /series/<id>, elle est également disponible quand le sujet
// n'est associé à aucune série locale.
async function openEbdzThreadMatchModal(threadId, threadTitle, currentSeriesId) {
    let modal = document.getElementById('ebdz-thread-match-modal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'ebdz-thread-match-modal';
        modal.className = 'modal';
        document.body.appendChild(modal);
    }
    modal.innerHTML = '<div class="modal-content"><div class="loading"><div class="spinner"></div></div></div>';
    modal.classList.add('active');
    try {
        const libs = await (await fetch('/api/libraries')).json();
        const perLibrary = await Promise.all((Array.isArray(libs) ? libs : []).map(lib => fetch(`/api/library/${lib.id}/series`).then(r => r.json()).catch(() => [])));
        const candidates = perLibrary.flat();
        modal.innerHTML = `
            <div class="modal-content match-series-modal">
                <span class="close-modal" onclick="closeEbdzThreadMatchModal()" aria-label="Fermer">×</span>
                <h2 class="modal-title">${svgIcon('link')} Matcher la série</h2>
                <p class="modal-subtitle">Choisissez la série de ce sujet EBDZ :</p>
                <div class="match-series-file">${escapeHtml(threadTitle)}</div>
                <div id="ebdz-thread-match-candidates"></div>
            </div>`;
        _renderMatchSeriesPicker('ebdz-match', {
            container: document.getElementById('ebdz-thread-match-candidates'),
            candidates, currentSeriesId,
            defaultNewName: String(threadTitle || '').replace(/\s*[\[(].*$/, '').trim(),
            onChosen: seriesId => confirmEbdzThreadMatch(threadId, seriesId),
            onNameOnly: (title, url) => confirmNouveautesNameOverride([{ source: 'ebdz', thread_id: threadId }], title, url),
            onCancel: closeEbdzThreadMatchModal,
        });
    } catch (error) {
        modal.innerHTML = `<div class="modal-content"><span class="close-modal" onclick="closeEbdzThreadMatchModal()">×</span><div class="no-data"><p>❌ ${escapeHtml(error.message)}</p></div></div>`;
    }
}

function closeEbdzThreadMatchModal() {
    document.getElementById('ebdz-thread-match-modal')?.classList.remove('active');
}

async function confirmEbdzThreadMatch(threadId, seriesId) {
    try {
        const response = await fetch(`/api/series/${seriesId}/ebdz-match`, {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ thread_id: threadId })
        });
        const data = await response.json();
        if (!response.ok || !data.success) throw new Error(data.error || 'Match impossible');
        closeEbdzThreadMatchModal();
        loadNouveautesEvents(false, false);
    } catch (error) {
        alert('❌ ' + error.message);
    }
}

function _nouveautesImportStatusHtml(event) {
    const status = _nouveautesImportStatus(event);
    if (status === 'pending') {
        return `<span class="icon-owned" style="background:var(--color-accent); color:#fff;" data-tooltip="Déjà téléchargé, en attente d'import">${svgIcon('history')}</span>`;
    }
    if (status === 'downloaded') {
        return `<span class="icon-owned" data-tooltip="Déjà téléchargé">${svgIcon('check-check')}</span>`;
    }
    return '';
}

function formatSessionDate(scrapedAt) {
    if (!scrapedAt) return '—';
    const d = parseDbUtcDate(scrapedAt);
    return d ? d.toLocaleString('fr-FR', { timeZone: BULLARR_DISPLAY_TZ }) : '—';
}

// Colonne Date du tableau: juste le jour pour rester compact, SAUF pour aujourd'hui où
// l'heure seule suffit déjà à distinguer les entrées entre elles ("ce qui est arrivé
// aujourd'hui retire la date. juste l'heure. identique aux autres historiques" - même
// logique que historyEventRowHtml, history-shared.js). La date/heure complète reste
// consultable via le data-tooltip (voir formatSessionDate).
function formatSessionDateShort(scrapedAt) {
    if (!scrapedAt) return '—';
    const d = parseDbUtcDate(scrapedAt);
    if (!d) return '—';
    const isToday = isSameDisplayDate(d, new Date());
    return isToday
        ? d.toLocaleTimeString('fr-FR', { hour: '2-digit', minute: '2-digit', timeZone: BULLARR_DISPLAY_TZ })
        : d.toLocaleDateString('fr-FR', { timeZone: BULLARR_DISPLAY_TZ });
}

function filterNouveautesEvents(type) {
    currentNouveautesFilter = type;
    document.querySelectorAll('#nouveautes-filter-all, #nouveautes-filter-ebdz, #nouveautes-filter-telegram, #nouveautes-filter-rss')
        .forEach(btn => btn.classList.remove('history-filter-active'));
    document.getElementById('nouveautes-filter-' + type).classList.add('history-filter-active');
    renderNouveautesEvents();
}

// Sujet EBDZ déplié/replié (données déjà en mémoire dans l'événement lui-même, voir
// loadNouveautesEvents) - même principe que toggleImportFiles côté Historique mais sans
// fetch, la liste des fichiers d'un sujet est déjà connue dès le scrape.
// Colonne « Match » d'une ligne EBDZ (un fichier du sujet): même rendu que RSS, avec la
// mention « manquant » propre à CE fichier.
function _nouveautesEbdzLinkMatchedHtml(event, link) {
    const seriesId = event.matched_series_id;
    if (!_nouveautesMatched(event)) return '';
    const tooltip = event.matched_series_title
        ? `Déjà dans votre bibliothèque : ${escapeForAttribute(event.matched_series_title)}`
        : 'Déjà dans votre bibliothèque';
    const checkHtml = seriesId
        ? `<a href="/series/${seriesId}" class="nouveautes-series-pill" data-tooltip="${tooltip} - ouvrir la fiche" onclick="event.stopPropagation()">${svgIcon('library')}<span>Fiche</span></a>`
        : `<span class="nouveautes-series-pill" data-tooltip="${tooltip}">${svgIcon('library')}<span>En biblio</span></span>`;
    const missingHtml = link.already_owned === false
        ? ` <span class="badge-missing" data-tooltip="Ce fichier n'est pas encore dans votre bibliothèque">manquant</span>`
        : '';
    return `${checkHtml}${missingHtml}`;
}

// « que ce soit rss, telegram ou ebdz je voudrais que les lignes soient identiques » - un
// sujet EBDZ n'est plus une ligne repliable: chacun de ses fichiers a sa propre ligne, mise
// en page comme une ligne RSS (titre, série Bédéthèque, taille/tome, actions du fichier).
// « tu peux faire mieux ? » : les noms de release (Nestor.Burma.T02.FRENCH.cbz) sont
// affichés lisibles - points et soulignés remplacés par des espaces (sauf entre deux
// chiffres), extension en petite étiquette ; le nom exact reste dans l'infobulle.
function _nouveautesPrettyName(raw) {
    const name = String(raw || '');
    const match = name.match(/^(.*?)\.(cbz|cbr|cb7|cbt|pdf|epub|zip|rar|7z)$/i);
    let base = match ? match[1] : name;
    let ext = match ? match[2].toUpperCase() : '';
    // Suffixe de release « [CBZ]-Groupe » : le format devient l'étiquette, le groupe part dans l'infobulle.
    const tag = base.match(/\s*[[(](cbz|cbr|cb7|pdf|epub)[\])]\s*(?:-\s*[\w.-]+)?\s*$/i);
    if (tag && tag.index > 0) { base = base.slice(0, tag.index); ext = ext || tag[1].toUpperCase(); }
    if (/[._]/.test(base) && (base.match(/ /g) || []).length < 3) {
        base = base.replace(/_/g, ' ').replace(/(?<!\d)\.|\.(?!\d)/g, ' ');
    }
    base = base.replace(/\s+/g, ' ').trim() || name;
    return { text: base, ext, changed: base !== name };
}

function _nouveautesTitleHtml(raw) {
    const pretty = _nouveautesPrettyName(raw);
    return `<span class="nouveautes-title-text"${pretty.changed ? ` data-tooltip="${escapeHtml(String(raw || ''))}"` : ''}>${escapeHtml(pretty.text)}</span>${pretty.ext ? `<span class="nouveautes-ext">${pretty.ext}</span>` : ''}`;
}

// « 12 » → « Tome 12 » ; « Tome 23 », « HS 2 », « Intégrale » restent tels quels.
function _nouveautesVolumeLabel(value) {
    const text = String(value).trim();
    return /^\d/.test(text) ? `Tome ${text}` : text;
}

// Tome lu dans un nom de release RSS (« … T13.2007 FR », « Tome 5 », « Vol. 2 »).
function _nouveautesGuessVolume(title) {
    const match = String(title || '').match(/(?:^|[\s._\-(\[])(?:T|Tome|Vol(?:ume)?\.?)\s*\.?\s*(\d{1,3})(?!\d)/i);
    return match ? String(Number(match[1])) : '';
}

function _nouveautesMetaHtml(parts) {
    const items = parts.filter(Boolean).map(([cls, text]) => `<span class="${cls}">${escapeHtml(String(text))}</span>`);
    return items.length ? `<div class="nouveautes-meta">${items.join('')}</div>` : '';
}

// Série sous surveillance : un œil (même icône que « Surveillé » sur la fiche série).
// Dans un groupe, il ne reste que sur l'en-tête de la série (voir _groupNouveautesSeriesRows).
function _nouveautesMonitoredBadge() {
    return `<span class="badge-monitored" data-tooltip="Série surveillée : ses tomes manquants sont téléchargés dès qu'ils sortent" aria-label="Série surveillée">${svgIcon('eye')}</span>`;
}

function _nouveautesEbdzRowHtml(event, index) {
    const safeThreadTitle = escapeHtml(event.title || '');
    const typeIconHtml = event.url
        ? `<a href="${escapeHtml(event.url)}" target="_blank" rel="noopener noreferrer" data-tooltip="Voir « ${safeThreadTitle} » sur EBDZ" onclick="event.stopPropagation()"><img src="/static/img/ebdz-logo.png" alt="EBDZ" class="nouveautes-source-icon"></a>`
        : `<span data-tooltip="EBDZ"><img src="/static/img/ebdz-logo.png" alt="EBDZ" class="nouveautes-source-icon"></span>`;
    const seriesMatched = _nouveautesMatched(event);
    const newRowClass = _nouveautesIsNew(event) ? ' nouveautes-row-new' : '';
    const monitoredHtml = event.already_monitored ? `${_nouveautesMonitoredBadge()}` : '';
    return (event.links || []).map((link, linkIndex) => {
        const filename = decodeFilename(link.filename) || event.title || '';
        const owned = link.already_owned === true;
        const ownedRowClass = owned ? ' volume-table-row-owned' : '';
        const volumeLabel = link.parsed_volume ? String(link.parsed_volume) : '';
        const pendingHtml = nouveautesPendingFilenames.has(link.filename)
            ? `<span class="icon-owned" style="background:var(--color-accent); color:#fff;" data-tooltip="Déjà téléchargé, en attente d'import">${svgIcon('history')}</span>`
            : '';
        const downloadHtml = event.matched_series_id && owned
            ? `<button class="btn-icon-only" type="button" onclick="replaceNouveautesEbdzLink(${index}, ${linkIndex}, this)" data-tooltip="Télécharger et remplacer ce fichier" aria-label="Télécharger et remplacer ce fichier">${svgIcon('file-replace')}</button>`
            : `<button class="btn-icon-only result-action-emule" type="button" onclick="addToEmuleFromNouveautesLink('${escapeForAttribute(link.link)}', this, '${escapeForAttribute(filename)}', allNouveautesEvents[${index}])" data-tooltip="Ajouter à eMule/aMule" aria-label="Ajouter à eMule/aMule"><img src="/static/img/emule-logo.svg" alt="" class="torrent-client-logo"></button>`;
        const zapHtml = owned || link._autoAddTriggered ? ''
            : `<button class="btn-icon-only" type="button" onclick="addSeriesAndDownloadNouveautes(${index}, this, ${linkIndex})" data-tooltip="Ajouter la série et télécharger ce fichier, puis ses autres tomes manquants" aria-label="Ajouter la série et télécharger ce fichier, puis ses autres tomes manquants">${svgIcon('book-plus')}</button>`;
        const discoverHtml = true ? ''
            : `<button class="btn-icon-only nouveautes-add-series-btn" type="button" onclick="addSeriesFromNouveautes(${index}, this, ${linkIndex})" data-tooltip="${_NOUVEAUTES_PLUS_TOOLTIP}" aria-label="Ajouter la série">${svgIcon('plus')}</button>`;
        return `<tr class="nouveautes-event-row${(ownedRowClass + newRowClass)}" style="border-bottom:1px solid var(--color-border);">
            <td style="padding:10px; white-space:nowrap;" data-tooltip="${escapeHtml(formatSessionDate(event.date))}">${escapeHtml(formatSessionDateShort(event.date))}</td>
            <td style="padding:10px; text-align:center;">${typeIconHtml}</td>
            <td class="nouveautes-origin-cell" style="padding:10px; color:var(--color-text-muted); font-size:0.9em;">${escapeHtml(_nouveautesOrigin(event))}</td>
            <td class="nouveautes-details-cell" style="padding:10px;">
                <div class="nouveautes-title">${_nouveautesTitleHtml(filename)}</div>
                ${_nouveautesSeriesHtml(event)}
                ${_nouveautesMetaHtml([volumeLabel && ['nouveautes-meta-vol', _nouveautesVolumeLabel(volumeLabel)], link.filesize && ['nouveautes-meta-size', formatBytes(link.filesize)]])}
            </td>
            ${_nouveautesGenreCellHtml(event)}
            <td style="padding:10px; text-align:center;">${_nouveautesEbdzLinkMatchedHtml(event, link)}</td>
            <td class="nouveautes-actions-cell" style="padding:10px;"><div style="display:flex; align-items:center; gap:8px;">${monitoredHtml}${pendingHtml}<button class="btn-icon-only" type="button" onclick="copyLink('${escapeForAttribute(link.link)}', this)" data-tooltip="Copier le lien ed2k" aria-label="Copier le lien ed2k">${svgIcon('copy')}</button>${downloadHtml}${zapHtml}${discoverHtml}</div></td>
        </tr>`;
    }).join('');
}

async function _addNouveautesRssTorrentToQbittorrent(torrentUrl, button, title, eventIndex, itemIndex, sourceLink) {
    const event = allNouveautesEvents[eventIndex];
    await addTorrentToQbittorrent(torrentUrl, button, title, event?.series_id ?? null, null, null, sourceLink);
    if (button.classList.contains('add-button-added')) {
        const item = event?.download_links?.[itemIndex];
        if (item) {
            item._addedClients = item._addedClients || {};
            item._addedClients.qbittorrent = true;
        }
    }
}

function _nouveautesRssTorrentClientButtons(event, item, itemIndex) {
    const url = item?.url || '';
    const probe = url.toLowerCase();
    const isTorrent = probe.startsWith('magnet:') || probe.startsWith('ed2k://') || /\.torrent(?:$|[?#])/.test(probe) || probe.includes('torrent') || probe.includes('/download');
    if (!isTorrent || typeof enabledDownloadClients === 'undefined') return '';
    const title = escapeForAttribute(event.title || 'RSS torrent');
    const sourceLink = escapeForAttribute(event.link || '');
    const encodedUrl = escapeForAttribute(url);
    const buttons = [];
    if (enabledDownloadClients.qbittorrent && typeof addTorrentToQbittorrent === 'function') {
        const added = !!item?._addedClients?.qbittorrent;
        buttons.push(added
            ? `<button class="btn-icon-only add-button-added" type="button" disabled data-tooltip="Ajouté à qBittorrent" aria-label="Ajouté à qBittorrent"><span class="btn-icon">✓</span> <span style="font-size:0.85em;">Ajouté</span></button>`
            : `<button class="btn-icon-only" type="button" onclick="event.stopPropagation(); _addNouveautesRssTorrentToQbittorrent('${encodedUrl}', this, '${title}', ${event._index}, ${itemIndex}, '${sourceLink}')" data-tooltip="Envoyer à qBittorrent" aria-label="Envoyer à qBittorrent"><img src="/static/img/qbittorrent-logo.svg" alt="qBittorrent" class="torrent-client-logo"></button>`);
    }
    if (enabledDownloadClients.rtorrent && typeof addTorrentToRtorrent === 'function') {
        buttons.push(`<button class="btn-icon-only" type="button" onclick="addTorrentToRtorrent('${encodedUrl}', this, '${title}', null, null, null, '${sourceLink}')" data-tooltip="Envoyer à rTorrent" aria-label="Envoyer à rTorrent"><img src="/static/img/rtorrent-logo.svg" alt="rTorrent" class="torrent-client-logo"></button>`);
    }
    if (enabledDownloadClients.deluge && typeof addTorrentToDeluge === 'function') {
        buttons.push(`<button class="btn-icon-only" type="button" onclick="addTorrentToDeluge('${encodedUrl}', this, '${title}', null, null, null, '${sourceLink}')" data-tooltip="Envoyer à Deluge" aria-label="Envoyer à Deluge"><img src="/static/img/deluge-logo.svg" alt="Deluge" class="torrent-client-logo"></button>`);
    }
    return buttons.join('');
}

// Lien Prowlarr (/<indexeur>/download) gardé sans clé API: passé par le serveur, qui
// ajoute la clé configurée (sinon 401). Les autres liens restent directs.
function _nouveautesRssDownloadLink(item, title) {
    const url = item.url || '';
    if (/^https:\/\/(m\.)?vk\.(com|ru)\/doc-?\d+_\d+/.test(url)) return { href: url, label: 'Ouvrir le fichier sur VK' };
    if (url.startsWith('magnet:')) return { href: url, label: 'Ouvrir le lien magnet' };
    if (url.startsWith('ed2k://')) return { href: url, label: 'Ouvrir le lien ed2k' };
    const label = 'Télécharger le fichier torrent';
    if (/\/\d+\/download(?:\?|$)/.test(url.split('#')[0])) {
        return { href: `/api/qbittorrent/torrent-file?url=${encodeURIComponent(url)}&name=${encodeURIComponent(title || '')}`, label };
    }
    return { href: url, label };
}

function _nouveautesRssRowHtml(event) {
    // VK : le nom du sujet, répété en tête de chaque fichier (« THE SMURFS (English) - … »), est retiré.
    let rawTitle = event.title || 'Sans titre';
    if (event.vk && event.vk_topic && rawTitle.startsWith(`${event.vk_topic} - `)) rawTitle = rawTitle.slice(event.vk_topic.length + 3);
    const prettyTitle = _nouveautesPrettyName(rawTitle);
    const escapedTitle = escapeHtml(prettyTitle.text);
    const extHtml = prettyTitle.ext ? `<span class="nouveautes-ext">${prettyTitle.ext}</span>` : '';
    const title = event.link
        ? `<a class="nouveautes-rss-link" href="${escapeHtml(event.link)}" target="_blank" rel="noopener noreferrer" data-tooltip="${prettyTitle.changed ? `${escapeHtml(event.title)} - ` : ''}Ouvrir la page liée" onclick="event.stopPropagation()">${escapedTitle} ${svgIcon('external-link')}</a>${extHtml}`
        : `${_nouveautesTitleHtml(rawTitle)}`;
    // DupeFR fournit une vignette HTML dans description ; ne pas l’afficher comme du texte brut.
    let rawDescription = event.description ? event.description.replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim() : '';
    // VK : « Sujet · 387 Mo » → « 387 Mo » (le sujet est déjà le nom du groupe).
    if (event.vk && event.vk_topic && rawDescription.startsWith(`${event.vk_topic} · `)) rawDescription = rawDescription.slice(event.vk_topic.length + 3);
    const description = rawDescription ? escapeHtml(rawDescription).slice(0, 240) : '';
    const replaceOwned = event.already_owned === true && !!event.series_id;
    const addButton = event.title ? (replaceOwned
        ? `<button class="btn-icon-only" type="button" onclick="replaceNouveautesRssFile(${event._index}, this)" data-tooltip="Télécharger et remplacer ce fichier" aria-label="Télécharger et remplacer ce fichier">${svgIcon('file-replace')}</button>`
        : `${event._autoAddTriggered ? '' : `<button class="btn-icon-only" type="button" onclick="addSeriesAndDownloadNouveautes(${event._index}, this)" data-tooltip="Ajouter la série et télécharger ce fichier, puis ses autres tomes manquants" aria-label="Ajouter la série et télécharger ce fichier, puis ses autres tomes manquants">${svgIcon('book-plus')}</button>`}${true ? '' : `<button class="btn-icon-only nouveautes-add-series-btn" type="button" onclick="addSeriesFromNouveautes(${event._index}, this)" data-tooltip="${_NOUVEAUTES_PLUS_TOOLTIP}" aria-label="Ajouter la série">${svgIcon('plus')}</button>`}`) : '';
    const matchedSeriesHtml = _nouveautesSeriesHtml(event);
    // Ligne VK : le titre ouvre déjà le message sur VK ; le bouton télécharge dans Bullarr.
    const downloadButtons = event.vk ? '' : (event.download_links || []).map(item => {
        const link = _nouveautesRssDownloadLink(item, event.title);
        return `<a class="btn-icon-only" href="${escapeHtml(link.href)}" target="_blank" rel="noopener noreferrer" data-tooltip="${escapeHtml(link.label)}" aria-label="${escapeHtml(link.label)}" onclick="event.stopPropagation()">${svgIcon('download')}</a>`;
    }).join('');
    const torrentClientButtons = event.vk
        ? `<button class="btn-icon-only" type="button" onclick="downloadVkNouveaute(${event._index}, this)" data-tooltip="Télécharger dans Bullarr (VK)" aria-label="Télécharger dans Bullarr (VK)">${svgIcon('download')}</button>`
        : (event.download_links || []).map((item, itemIndex) => _nouveautesRssTorrentClientButtons(event, item, itemIndex)).join('');
    const rssMonitoredHtml = event.already_monitored ? `${_nouveautesMonitoredBadge()}` : '';
    const rssStatusHtml = `${rssMonitoredHtml}${_nouveautesImportStatusHtml(event)}`;
    // Release déjà possédée : ligne verte, comme les lignes EBDZ et Telegram.
    const ownedRowClass = event.already_owned === true ? 'volume-table-row-owned ' : '';
    return `<tr class="nouveautes-event-row ${ownedRowClass}${_nouveautesIsNew(event) ? 'nouveautes-row-new' : ''}" style="border-bottom:1px solid var(--color-border);"><td style="padding:10px; white-space:nowrap;" data-tooltip="${escapeHtml(formatSessionDate(event.date))}">${escapeHtml(formatSessionDateShort(event.date))}</td><td style="padding:10px; text-align:center;"><img src="/static/img/rss-logo.svg" alt="RSS" class="nouveautes-source-icon" data-tooltip="Flux RSS"></td><td class="nouveautes-origin-cell" style="padding:10px; color:var(--color-text-muted); font-size:0.9em;">${escapeHtml(_nouveautesOrigin(event))}</td><td class="nouveautes-details-cell" style="padding:10px;"><div class="nouveautes-title">${title}</div>${matchedSeriesHtml}${event.vk ? '' : _nouveautesMetaHtml([_nouveautesGuessVolume(rawTitle) && ['nouveautes-meta-vol', _nouveautesVolumeLabel(_nouveautesGuessVolume(rawTitle))], event.size > 0 && ['nouveautes-meta-size', formatBytes(event.size)]])}${description ? `<div class="nouveautes-desc">${description}</div>` : ''}</td>${_nouveautesGenreCellHtml(event)}<td style="padding:10px; text-align:center;">${_nouveautesMatchedHtml(event)}</td><td class="nouveautes-actions-cell" style="padding:10px;"><div style="display:flex; align-items:center; gap:8px;">${rssStatusHtml}${downloadButtons}${torrentClientButtons}${addButton}</div></td></tr>`;
}

function _nouveautesTelegramRowHtml(event) {
    const safeFilename = escapeHtml(event.filename);
    const ownedRowClass = event.already_owned === true ? ' volume-table-row-owned' : '';
    const telegramPostUrl = event.channel && event.message_id != null
        ? `https://t.me/${encodeURIComponent(String(event.channel).replace(/^@/, ''))}/${event.message_id}`
        : null;
    const telegramIconHtml = telegramPostUrl
        ? `<a href="${escapeHtml(telegramPostUrl)}" target="_blank" rel="noopener noreferrer" data-tooltip="Voir le post Telegram" onclick="event.stopPropagation()"><img src="/static/img/telegram-logo.svg" alt="Telegram" class="nouveautes-source-icon"></a>`
        : `<span data-tooltip="Telegram"><img src="/static/img/telegram-logo.svg" alt="Telegram" class="nouveautes-source-icon"></span>`;
    const newRowClass = _nouveautesIsNew(event) ? ' nouveautes-row-new' : '';
    const addToLibraryQuery = event.parsed_title || event.filename;
    const seriesMatched = _nouveautesMatched(event);
    const showReplace = !!event.series_id && event.already_owned === true;
    const addToLibraryHtml = `
        ${showReplace ? `<button class="btn-icon-only" onclick="replaceNouveautesTelegramFile(${event._index}, this)" data-tooltip="Télécharger et remplacer ce fichier" aria-label="Télécharger et remplacer ce fichier">${svgIcon('file-replace')}</button>` : event._autoAddTriggered ? '' : `<button class="btn-icon-only" onclick="addSeriesAndDownloadNouveautes(${event._index}, this)" data-tooltip="Ajouter la série et télécharger ce fichier, puis ses autres tomes manquants">${svgIcon('book-plus')}</button>`}
        ${true ? '' : `<button class="btn-icon-only nouveautes-add-series-btn" onclick="addSeriesFromNouveautes(${event._index}, this)" data-tooltip="${_NOUVEAUTES_PLUS_TOOLTIP}" aria-label="Ajouter la série">${svgIcon('plus')}</button>`}
    `;
    return `
        <tr class="nouveautes-event-row ${(ownedRowClass + newRowClass).trim()}" style="border-bottom:1px solid var(--color-border);">
            <td style="padding:10px; white-space:nowrap;" data-tooltip="${escapeHtml(formatSessionDate(event.date))}">${escapeHtml(formatSessionDateShort(event.date))}</td>
            <td style="padding:10px; white-space:nowrap; text-align:center;">${telegramIconHtml}</td>
            <td class="nouveautes-origin-cell" style="padding:10px; color:var(--color-text-muted); font-size:0.9em;">${escapeHtml(_nouveautesOrigin(event))}</td>
            <td class="nouveautes-details-cell" style="padding:10px;">
                <div class="nouveautes-title">${_nouveautesTitleHtml(event.filename)}</div>
                ${_nouveautesSeriesHtml(event)}
                ${_nouveautesMetaHtml([event.parsed_volume && ['nouveautes-meta-vol', _nouveautesVolumeLabel(event.parsed_volume)], event.file_size && ['nouveautes-meta-size', formatBytes(event.file_size)]])}
            </td>
            ${_nouveautesGenreCellHtml(event)}
            <td style="padding:10px; text-align:center;">${_nouveautesMatchedHtml(event)}</td>
            <td class="nouveautes-actions-cell" style="padding:10px; text-align:left;">
                <div style="display:flex; align-items:center; justify-content:flex-start; gap:8px;">
                    <button class="btn-icon-only" onclick="downloadTelegramFile('${escapeForAttribute(event.channel)}', ${event.message_id}, this, '${escapeForAttribute(event.channel_title || '')}', '${escapeForAttribute(event.filename || '')}', ${event.series_id ?? 'null'}, null, ${event.volume ?? 'null'})" data-tooltip="Télécharger vers l'import">${svgIcon('download')}</button>
                    ${event.already_monitored ? `${_nouveautesMonitoredBadge()}` : ''}
                    ${_nouveautesImportStatusHtml(event)}
                    ${addToLibraryHtml}
                </div>
            </td>
        </tr>
    `;
}

// Menu de filtre "Origine" reconstruit depuis les événements déjà chargés (pas de liste
// figée côté serveur: les catégories de forum EBDZ/canaux Telegram dépendent de la config
// de l'utilisateur) - même pattern que populateDynamicFilterOptions/toggleSeriesFilter
// (bibliothèque, library.js): un bouton par valeur, actif/inactif selon
// nouveautesOriginFilters, qui reste ouvert entre deux clics pour en cocher plusieurs.
function _populateNouveautesOriginOptions() {
    const menu = document.getElementById('nouveautesOriginFilterMenu');
    const countEl = document.getElementById('nouveautesOriginFilterCount');
    if (!menu || !countEl) return;

    // Scopé au filtre de type actif (Tous/EBDZ/Telegram, voir filterNouveautesEvents) -
    // sinon le menu "Origine" listait aussi les canaux Telegram quand on ne regarde que
    // l'onglet EBDZ (et inversement), au lieu de ne proposer que les origines pertinentes
    // pour ce qui est effectivement affiché.
    const eventsForOrigins = currentNouveautesFilter === 'all'
        ? allNouveautesEvents
        : allNouveautesEvents.filter(e => e.type === currentNouveautesFilter);
    // Source(s) de chaque origine, pour son icône dans le menu (un même nom peut en
    // théorie venir de deux sources: une icône par source).
    const originTypes = new Map();
    for (const e of eventsForOrigins) {
        const o = _nouveautesOrigin(e);
        if (!originTypes.has(o)) originTypes.set(o, new Set());
        originTypes.get(o).add(e.type);
    }
    const origins = [...new Set(eventsForOrigins.map(_nouveautesOrigin).filter(o => o && o !== '—'))]
        .sort((a, b) => a.localeCompare(b, 'fr', { sensitivity: 'base' }));
    // Une origine cochée qui a disparu de l'ensemble actuel (ex: filtre EBDZ/Telegram
    // changé entre-temps) ne doit pas rester "fantôme" dans le Set indéfiniment
    for (const value of nouveautesOriginFilters) {
        if (!origins.includes(value)) nouveautesOriginFilters.delete(value);
    }

    menu.innerHTML = origins.length === 0
        ? '<div style="padding:8px 10px; color:#999; font-size:0.85em;">Aucune origine</div>'
        : origins.map(o => `
            <button type="button" class="toolbar-dropdown-item${nouveautesOriginFilters.has(o) ? ' active' : ''}"
                    style="display:flex; align-items:center; gap:8px;"
                    onclick="toggleNouveautesOriginFilter('${escapeForAttribute(o)}')">${_nouveautesOriginIconsHtml(originTypes.get(o))}${escapeHtml(o)}</button>
        `).join('');

    countEl.textContent = nouveautesOriginFilters.size ? `(${nouveautesOriginFilters.size})` : '';
    document.getElementById('nouveautesOriginFilterBtn')?.classList.toggle('toolbar-btn-filter-active', nouveautesOriginFilters.size > 0);
}

function toggleNouveautesOriginFilter(value) {
    if (nouveautesOriginFilters.has(value)) {
        nouveautesOriginFilters.delete(value);
    } else {
        nouveautesOriginFilters.add(value);
    }
    renderNouveautesEvents();
}

function toggleNouveautesOriginMenu(anchorBtn) {
    const menu = document.getElementById('nouveautesOriginFilterMenu');
    if (!menu) return;
    const opening = menu.style.display !== 'block';
    if (!opening) {
        menu.style.display = 'none';
        return;
    }

    _populateNouveautesOriginOptions();
    document.body.appendChild(menu);
    const rect = anchorBtn.getBoundingClientRect();
    menu.style.position = 'fixed';
    menu.style.visibility = 'hidden';
    menu.style.display = 'block';
    menu.style.left = '0';
    menu.style.right = 'auto';
    const menuWidth = menu.offsetWidth;
    const menuHeight = menu.offsetHeight;

    const spaceBelow = window.innerHeight - rect.bottom;
    const opensUpward = spaceBelow < menuHeight + 6 && rect.top > menuHeight + 6;
    menu.style.top = opensUpward ? `${rect.top - menuHeight - 6}px` : `${rect.bottom + 6}px`;

    const opensLeftward = rect.left + menuWidth > window.innerWidth && rect.right - menuWidth > 0;
    if (opensLeftward) {
        menu.style.left = 'auto';
        menu.style.right = `${window.innerWidth - rect.right}px`;
    } else {
        menu.style.left = `${rect.left}px`;
        menu.style.right = 'auto';
    }
    menu.style.visibility = 'visible';
}

document.addEventListener('click', (e) => {
    const menu = document.getElementById('nouveautesOriginFilterMenu');
    if (!menu || menu.style.display !== 'block') return;
    if (e.target.closest('#nouveautesOriginFilterMenu') || e.target.closest('#nouveautesOriginFilterBtn')) return;
    menu.style.display = 'none';
});

// resetPage=false uniquement depuis "Charger plus" (loadMoreNouveautesEvents) - un
// changement de filtre/recherche/onglet doit, lui, repartir de la première page plutôt
// que de garder une position de pagination qui n'a plus de sens pour le nouvel ensemble
// filtré (même principe que discoverDisplayedCount dans discover.js).
let _nouveautesScrollSyncReady = false;
function syncNouveautesHorizontalScrollbars() {
    const top = document.getElementById('nouveautes-top-scrollbar');
    const wrapper = document.getElementById('nouveautes-events-wrapper');
    const table = wrapper?.querySelector('.nouveautes-table');
    if (!top || !wrapper || !table) return;
    const width = Math.max(table.scrollWidth, wrapper.clientWidth);
    top.firstElementChild.style.width = `${width}px`;
    top.style.display = table.scrollWidth > wrapper.clientWidth ? 'block' : 'none';
    if (!_nouveautesScrollSyncReady) {
        let syncing = false;
        top.addEventListener('scroll', () => {
            if (syncing) return;
            syncing = true;
            wrapper.scrollLeft = top.scrollLeft;
            syncing = false;
        }, { passive: true });
        wrapper.addEventListener('scroll', () => {
            if (syncing) return;
            syncing = true;
            top.scrollLeft = wrapper.scrollLeft;
            syncing = false;
        }, { passive: true });
        window.addEventListener('resize', syncNouveautesHorizontalScrollbars);
        _nouveautesScrollSyncReady = true;
    }
    top.scrollLeft = wrapper.scrollLeft;
}

function renderNouveautesEvents(resetPage = true) {
    const query = navNormalizeSearch(document.getElementById('nouveautesTitleFilter').value.trim());
    const ownershipFilter = document.getElementById('nouveautesOwnershipFilter')?.value || '';
    const genreFilter = _nouveautesGenreFilterValue();
    _populateNouveautesOriginOptions();

    let filtered = allNouveautesEvents.filter((e, index) => {
        e._index = index;
        if (currentNouveautesFilter !== 'all' && e.type !== currentNouveautesFilter) return false;
        if (ownershipFilter && _nouveautesOwnership(e) !== ownershipFilter) return false;
        if (genreFilter && _nouveautesGenreKind(e) !== genreFilter) return false;
        if (_nouveautesRssGenreHidden(e)) return false;
        if (nouveautesOriginFilters.size && !nouveautesOriginFilters.has(_nouveautesOrigin(e))) return false;
        if (!query) return true;
        const haystack = navNormalizeSearch(e.type === 'ebdz' || e.type === 'rss' ? e.title : e.filename);
        return haystack.includes(query);
    });
    // e._index (position dans allNouveautesEvents, utilisé par les boutons de chaque ligne) reste
    // valide après un tri: c'est une propriété posée sur l'objet lui-même pendant le
    // filter() ci-dessus, pas une position recalculée - un sort() qui ne fait que
    // réordonner le tableau filtré ne la casse pas.
    if (nouveautesSort.column) {
        filtered = [...filtered].sort((a, b) => _compareNouveautesEvents(a, b, nouveautesSort.column, nouveautesSort.direction));
    }
    // « si les mêmes albums apparaissent dans les 2 dernières heures, concatène-les » : les
    // albums d'une même série publiés à moins de 2 h d'écart sont rapprochés (même s'ils
    // sont entrecoupés d'autres séries) pour que _groupNouveautesSeriesRows les replie ensemble.
    if (!nouveautesSort.column || nouveautesSort.column === 'date') {
        filtered = _nouveautesGatherRecentSeries(filtered);
    }

    if (resetPage) nouveautesDisplayedCount = Math.min(NOUVEAUTES_PAGE_SIZE, filtered.length);

    const body = document.getElementById('nouveautes-events-body');
    const empty = document.getElementById('nouveautes-events-empty');
    const loadMoreDiv = document.getElementById('nouveautes-events-load-more');

    if (filtered.length === 0) {
        body.innerHTML = '';
        empty.style.display = nouveautesLoadingOlder ? 'none' : 'block';
        _renderNouveautesLoadMoreButton(loadMoreDiv, 0);
        syncNouveautesHorizontalScrollbars();
        return;
    }
    empty.style.display = 'none';

    const visible = filtered.slice(0, nouveautesDisplayedCount);
    body.innerHTML = visible.map(e => {
        const html = e.type === 'ebdz' ? _nouveautesEbdzRowHtml(e, e._index) : e.type === 'rss' ? _nouveautesRssRowHtml(e) : _nouveautesTelegramRowHtml(e);
        const key = _nouveautesSeriesGroupKey(e);
        return key ? html.replace(/<tr class="nouveautes-event-row/g, `<tr data-event-index="${e._index}" data-series-group="${escapeHtml(key)}" data-series-name="${escapeHtml(_nouveautesSeriesDisplayName(e))}" data-series-compact="${escapeHtml(_nouveautesCompactName(_nouveautesSeriesDisplayName(e)))}" class="nouveautes-event-row`) : html;
    }).join('');
    // « mets le nom de la série en premier et le nom du torrent en dessous, comme l'en-tête
    // de groupe » : la ligne série (logo Bédéthèque + nom + crayon) passe au-dessus du titre.
    body.querySelectorAll('.nouveautes-details-cell > .nouveautes-matched-series.has-series').forEach(line => line.parentElement.prepend(line));
    _groupNouveautesSeriesRows(body);
    _initNouveautesCoverPreview();
    checkEmuleStatus();
    fillNouveautesOriginFlags();

    _renderNouveautesLoadMoreButton(loadMoreDiv, filtered.length - nouveautesDisplayedCount);
    syncNouveautesHorizontalScrollbars();
}

// « concatène ensemble les albums qui sont de la même série et qui apparaissent
// successivement » : les lignes consécutives d'une même série sont repliées sous la
// première, qui porte un bouton « +N » pour les déplier. Les lignes restent dans le DOM
// (actions, statuts et origines inchangés), seulement masquées.
const _nouveautesExpandedGroups = new Set();

function _nouveautesSeriesGroupKey(e) {
    const seriesId = e.type === 'ebdz' ? e.matched_series_id : e.series_id;
    if (seriesId) return `s:${seriesId}`;
    const bdtUrl = _nouveautesBedethequeUrl(e);
    if (bdtUrl) return `b:${bdtUrl}`;
    // VK sans série reconnue : les fichiers d'un même sujet (« THE SMURFS (English) ») vont ensemble.
    if (e.vk && e.vk_topic) return `vk:${navNormalizeSearch(String(e.vk_topic))}`;
    const title = e.type === 'ebdz'
        ? (e.matched_series_title || e.bedetheque_title || _nouveautesGuessSeriesTitle(e.title) || e.title)
        : (e.series_title || e.bedetheque_title || e.parsed_title || _nouveautesGuessSeriesTitle(e.title || e.filename));
    const norm = title ? navNormalizeSearch(String(title)) : '';
    return norm ? `t:${norm}` : null;
}

// « pourquoi c'est pas ensemble? » : une release RSS sans série reconnue (« Dragonball
// Perfect Edition T21-mep ») n'a ni série ni titre analysé ; le nom de série est alors ce
// qui précède le numéro de tome, pour regrouper « … T21-mep », « … T24 », « … T01-MEP ».
function _nouveautesGuessSeriesTitle(raw) {
    const text = _nouveautesPrettyName(raw).text;
    const match = text.match(/^(.*?)(?:^|[\s._\-(\[])(?:T|Tome|Vol(?:ume)?\.?)\s*\.?\s*\d{1,3}(?!\d)/i);
    const name = match ? match[1].replace(/[\s._\-(\[]+$/, '').trim() : '';
    return name.length >= 2 ? name : '';
}

// « pourquoi sur le web ca a 32 albums » : un album rattaché à sa fiche Bédéthèque
// (« Dragon Ball (Perfect Edition) ») et ses voisins au nom deviné (« Dragonball Perfect
// Edition T05 ») ont des clés différentes. Même nom sans espaces ni ponctuation = même série.
function _nouveautesCompactName(name) {
    const compact = navNormalizeSearch(String(name || '')).replace(/[^a-z0-9]/g, '');
    return compact.length >= 4 ? compact : '';
}

function _nouveautesSameSeriesRow(a, b) {
    const key = a.dataset.seriesGroup;
    if (key && b.dataset.seriesGroup === key) return true;
    const compact = a.dataset.seriesCompact;
    return !!compact && b.dataset.seriesCompact === compact;
}

const NOUVEAUTES_GATHER_WINDOW_MS = 2 * 60 * 60 * 1000;

// Liste triée par date (dans un sens ou l'autre) : chaque album entraîne juste derrière lui
// les albums suivants de la même série (même clé ou même nom compact) publiés à moins de
// 2 h du DERNIER album entraîné (fenêtre glissante, comme l'APK : T9 20:03, T8 19:01,
// T7 17:20 restent ensemble). L'ordre relatif du reste ne change pas.
function _nouveautesGatherRecentSeries(list) {
    const times = list.map(e => _nouveautesSortValue(e, 'date'));
    const keys = list.map(e => [_nouveautesSeriesGroupKey(e), _nouveautesCompactName(_nouveautesSeriesDisplayName(e))]);
    const used = new Array(list.length).fill(false);
    const out = [];
    for (let i = 0; i < list.length; i++) {
        if (used[i]) continue;
        used[i] = true;
        out.push(list[i]);
        const [key, compact] = keys[i];
        if ((!key && !compact) || !times[i]) continue;
        let lastTime = times[i];
        for (let j = i + 1; j < list.length; j++) {
            if (!times[j] || Math.abs(lastTime - times[j]) > NOUVEAUTES_GATHER_WINDOW_MS) break;
            if (used[j]) continue;
            if ((key && keys[j][0] === key) || (compact && keys[j][1] === compact)) {
                used[j] = true;
                out.push(list[j]);
                lastTime = times[j];
            }
        }
    }
    return out;
}

function _nouveautesSeriesDisplayName(e) {
    const name = (e.type === 'ebdz' ? e.matched_series_title : e.series_title)
        || e.bedetheque_title || (e.vk && e.vk_topic) || e.parsed_title
        || _nouveautesGuessSeriesTitle(e.title || e.filename) || e.title || e.filename || '';
    return String(name);
}

// Groupe de lignes consécutives d'une même série : une ligne d'en-tête « série » (date,
// type et origine de la plus récente, nom de la série, nombre d'albums) remplace les
// albums tant qu'il est replié ; déplié, TOUS les albums apparaissent dessous, avec
// Date / Type / Origine laissés vides quand ils répètent ceux de l'en-tête.
function _groupNouveautesSeriesRows(body) {
    const rows = [...body.querySelectorAll(':scope > tr.nouveautes-event-row')];
    let i = 0;
    while (i < rows.length) {
        let j = i + 1;
        while (j < rows.length && _nouveautesSameSeriesRow(rows[j - 1], rows[j])) j++;
        const members = rows.slice(i, j);
        if (members.length > 1) {
            const first = members[0];
            const groupId = `${first.dataset.seriesGroup || ""}|${first.cells[0]?.textContent.trim() || ''}`;
            const expanded = _nouveautesExpandedGroups.has(groupId);

            const header = document.createElement('tr');
            // « pourquoi couleur différente » : l'en-tête garde le repère « nouveau » de ses albums.
            const ownedCount = members.filter(r => r.classList.contains('volume-table-row-owned')).length;
            header.className = 'nouveautes-series-group-row'
                + (members.some(r => r.classList.contains('nouveautes-row-new')) ? ' nouveautes-row-new' : '')
                + (ownedCount === members.length ? ' nouveautes-group-owned' : '');
            [0, 1, 2].forEach(c => { if (first.cells[c]) header.appendChild(first.cells[c].cloneNode(true)); });
            const details = document.createElement('td');
            details.className = 'nouveautes-details-cell';
            details.style.padding = '10px';
            const name = document.createElement('div');
            name.className = 'nouveautes-series-group-name';
            // « bouge le lien bedetheque des sous-albums vers le title header » : le lien
            // de la série (logo + nom) passe sur l'en-tête du groupe et disparaît des albums,
            // qui ne gardent que leur crayon de match.
            const seriesLink = members
                .map(r => r.querySelector('.nouveautes-matched-series a[href]:not([href="#"])'))
                .find(Boolean);
            if (seriesLink) name.appendChild(seriesLink.cloneNode(true));
            else name.textContent = first.dataset.seriesName || '';
            // Tags Bédéthèque : une seule fois, sur l'en-tête du groupe (ils sont remplis plus
            // tard par _fillNouveautesGenreSlots s'ils sont encore vides : l'élément est déplacé).
            const groupTags = members.map(r => r.querySelector('.nouveautes-bdt-tags')).find(Boolean) || null;
            members.forEach(r => r.querySelectorAll('.nouveautes-bdt-tags').forEach(el => { if (el !== groupTags) el.remove(); }));
            if (groupTags) groupTags.remove();
            members.forEach(r => {
                r.querySelectorAll('.nouveautes-matched-series a[href]:not([href="#"])').forEach(a => a.remove());
                // Le crayon restant, seul sur sa ligne, rejoint la ligne du titre de l'album.
                const matched = r.querySelector('.nouveautes-details-cell > .nouveautes-matched-series');
                const titleLine = r.querySelector('.nouveautes-details-cell > div:first-child');
                if (matched && titleLine && titleLine !== matched && !matched.textContent.trim()) {
                    titleLine.append(...matched.childNodes);
                    matched.remove();
                }
            });
            const nameRow = document.createElement('div');
            nameRow.className = 'nouveautes-series-group-head';
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'nouveautes-group-toggle';
            // « mets le stylo au niveau du groupe » : un seul crayon sur l'en-tête, qui
            // rattache tous les albums du groupe à la même série ; plus de crayon par album.
            const indices = members.map(r => Number(r.dataset.eventIndex)).filter(Number.isInteger);
            members.forEach(r => {
                r.querySelectorAll('.nouveautes-details-cell a[href="#"][onclick*="Match"]').forEach(a => a.remove());
                r.querySelectorAll('.nouveautes-details-cell > .nouveautes-matched-series').forEach(line => { if (!line.children.length && !line.textContent.trim()) line.remove(); });
            });
            const pencil = document.createElement('a');
            pencil.href = '#';
            pencil.className = 'icon-owned nouveautes-group-match';
            pencil.dataset.tooltip = `Choisir ou changer la série de ces ${members.length} albums`;
            pencil.innerHTML = svgIcon('pencil');
            pencil.addEventListener('click', ev => {
                ev.preventDefault();
                ev.stopPropagation();
                openNouveautesGroupMatchModal(indices, first.dataset.seriesName || '');
            });
            // Surveillance : une propriété de la série, affichée une seule fois sur son en-tête.
            const monitored = members.some(r => r.querySelector('.badge-monitored'));
            members.forEach(r => r.querySelectorAll('.badge-monitored').forEach(el => el.remove()));
            nameRow.append(name, pencil, btn);
            // Albums déjà possédés du groupe : « ✓ Possédés » (tous) ou « ✓ 4/6 possédés ».
            if (ownedCount) {
                const ownedChip = document.createElement('span');
                ownedChip.className = 'nouveautes-owned-chip';
                ownedChip.textContent = ownedCount === members.length ? '✓ Possédés' : `✓ ${ownedCount}/${members.length} possédés`;
                nameRow.append(ownedChip);
            }
            if (groupTags) nameRow.append(groupTags);
            details.append(nameRow);
            header.appendChild(details);
            // « le bouton pour tout télécharger en un coup, juste l'éclair » : l'éclair vise
            // déjà toute la série (tous ses tomes manquants) : un éclair sur l'en-tête, en plus
            // de celui de chaque album (« garde l'éclair dans les albums aussi »).
            const zaps = members.flatMap(r => [...r.querySelectorAll('.nouveautes-actions-cell [onclick^="addSeriesAndDownloadNouveautes"]')]);
            // « pourquoi certains en-têtes n'ont pas l'éclair » : albums tous déjà possédés
            // (bouton « remplacer » à la place) - l'éclair de l'en-tête vise quand même les
            // autres tomes manquants de la série, il est donc toujours proposé.
            const zapArgs = (zaps.length && zaps[0].getAttribute('onclick').match(/addSeriesAndDownloadNouveautes\((\d+), this(?:, (\d+))?\)/))
                || (Number.isInteger(Number(first.dataset.eventIndex)) && first.dataset.eventIndex !== '' ? [null, first.dataset.eventIndex, undefined] : null);
            // « retire Fiche et drapeau par ligne, mets-les dans l'en-tête » : Genre et
            // Série (pastille « Fiche ») ne sont affichés qu'une fois, sur l'en-tête ; les
            // albums gardent seulement leur mention « manquant ».
            const genreIndex = header.cells.length;
            if (first.cells[genreIndex]?.classList.contains('nouveautes-genre-cell') && first.cells[genreIndex + 1]) {
                header.appendChild(first.cells[genreIndex].cloneNode(true));
                const seriesCell = document.createElement('td');
                seriesCell.style.cssText = 'padding:10px; text-align:center;';
                const pill = members.map(r => r.querySelector('.nouveautes-series-pill')).find(Boolean);
                if (pill) seriesCell.appendChild(pill.cloneNode(true));
                header.appendChild(seriesCell);
                members.forEach(r => {
                    r.querySelector(':scope > td.nouveautes-genre-cell')?.replaceChildren();
                    r.querySelectorAll('.nouveautes-series-pill').forEach(p => p.remove());
                });
            }
            const rest = first.cells.length - header.cells.length;
            if (rest > 0) {
                // colSpan = 0 vaut 1 en HTML : la cellule n'est créée que s'il reste des colonnes.
                // « il devrait y avoir le + aussi » : le « + » Découvrir des albums est repris.
                const plus = null; // un seul bouton (téléchargement) : « l'éclair et le + c'est un peu confus »
                const hasActions = !!(zapArgs || plus || monitored);
                const fillerSpan = hasActions ? rest - 1 : rest;
                if (fillerSpan > 0) {
                    const filler = document.createElement('td');
                    filler.colSpan = fillerSpan;
                    header.appendChild(filler);
                }
                if (hasActions) {
                    const actions = document.createElement('td');
                    actions.className = 'nouveautes-actions-cell nouveautes-group-actions';
                    actions.style.padding = '10px';
                    const wrap = document.createElement('div');
                    wrap.style.cssText = 'display:flex; align-items:center; gap:8px;';
                    const groupTargets = zaps.map(z => z.getAttribute('onclick').match(/addSeriesAndDownloadNouveautes\((\d+), this(?:, (\d+))?\)/))
                        .filter(Boolean).map(m => [Number(m[1]), m[2] != null ? Number(m[2]) : null]);
                    if (zapArgs) {
                    const zap = document.createElement('button');
                    zap.type = 'button';
                    zap.className = 'btn-icon-only';
                    zap.setAttribute('onclick', `addSeriesAndDownloadNouveautes(${Number(zapArgs[1])}, this, ${zapArgs[2] != null ? Number(zapArgs[2]) : 'null'}, ${JSON.stringify(groupTargets)})`);
                    zap.dataset.tooltip = `Ajouter la série et télécharger ce fichier, puis ses autres tomes manquants`;
                    zap.setAttribute('aria-label', 'Ajouter la série et télécharger ce fichier, puis ses autres tomes manquants');
                    zap.innerHTML = svgIcon('book-plus');
                    zap.addEventListener('click', ev => ev.stopPropagation());
                    wrap.appendChild(zap);
                    }
                    if (plus) {
                        const plusCopy = plus.cloneNode(true);
                        plusCopy.addEventListener('click', ev => ev.stopPropagation());
                        wrap.appendChild(plusCopy);
                    }
                    // « l'icône surveillé doit être à côté du téléchargement, à droite ».
                    if (monitored) wrap.insertAdjacentHTML('beforeend', _nouveautesMonitoredBadge());
                    actions.appendChild(wrap);
                    header.appendChild(actions);
                }
            }
            first.before(header);

            const cellKey = (row, c) => {
                const cell = row.cells[c];
                if (!cell) return '';
                const img = cell.querySelector('img');
                return `${cell.textContent.trim()}|${img ? img.getAttribute('alt') : ''}`;
            };
            members.forEach(r => {
                r.classList.add('nouveautes-row-grouped');
                [0, 1, 2].forEach(c => {
                    if (r.cells[c] && cellKey(r, c) === cellKey(header, c)) r.cells[c].classList.add('nouveautes-cell-repeat');
                });
                // « j'aime pas le grand blanc » : quand Date, Type et Origine répètent tous
                // l'en-tête, ces trois cellules vides sont fusionnées dans Détails, dont le
                // contenu part alors un peu en retrait au lieu d'après la colonne Origine.
                // « ça doit être aligné » : tous les albums d'un groupe sont fusionnés de la
                // même façon ; une source ou une origine différente de l'en-tête
                // passe en puce sous le titre au lieu de garder sa colonne.
                if ([0, 1, 2].every(c => r.cells[c])
                        && r.cells[3] && r.cells[3].classList.contains('nouveautes-details-cell')) {
                    const details = r.cells[3];
                    const diff = [1, 2].filter(c => !r.cells[c].classList.contains('nouveautes-cell-repeat')); // l'heure des autres albums ne sert à rien
                    if (diff.length) {
                        let meta = details.querySelector(':scope > .nouveautes-meta');
                        if (!meta) {
                            meta = document.createElement('div');
                            meta.className = 'nouveautes-meta';
                            details.appendChild(meta);
                        }
                        diff.slice().reverse().forEach(c => {
                            const cell = r.cells[c];
                            const chip = document.createElement('span');
                            chip.className = `nouveautes-group-diff nouveautes-group-diff-${['date', 'type', 'origin'][c]}`;
                            if (cell.dataset.tooltip) chip.dataset.tooltip = cell.dataset.tooltip;
                            chip.append(...cell.childNodes);
                            meta.prepend(chip);
                        });
                    }
                    r.cells[2].remove(); r.cells[1].remove(); r.cells[0].remove();
                    details.colSpan = 4;
                    r.classList.add('nouveautes-row-merged');
                }
            });

            const paint = open => {
                members.forEach(r => r.classList.toggle('nouveautes-row-collapsed', !open));
                header.classList.toggle('nouveautes-series-group-open', open);
                btn.innerHTML = `${svgIcon(open ? 'chevron-up' : 'chevron-down')} ${members.length} albums`;
                btn.setAttribute('aria-expanded', String(open));
            };
            paint(expanded);
            header.addEventListener('click', ev => {
                if (ev.target.closest('a') && !ev.target.closest('.nouveautes-group-toggle')) return;
                const open = !_nouveautesExpandedGroups.has(groupId);
                if (open) _nouveautesExpandedGroups.add(groupId); else _nouveautesExpandedGroups.delete(groupId);
                paint(open);
                syncNouveautesHorizontalScrollbars();
            });
        }
        i = j;
    }
}

function _renderNouveautesLoadMoreButton(loadMoreDiv, remaining) {
    if (nouveautesLoadingOlder) {
        loadMoreDiv.style.display = 'block';
        loadMoreDiv.innerHTML = `<div id="nouveautes-load-older-spinner" style="display:inline-flex; align-items:center; gap:8px; color:var(--color-text-muted);">${svgIcon('loader-circle', 'icon-spin')} Chargement</div>`;
    } else if (nouveautesLoadingInitial) {
        loadMoreDiv.style.display = 'none';
    } else if (remaining > 0) {
        loadMoreDiv.style.display = 'block';
        loadMoreDiv.innerHTML = `<button class="btn" onclick="loadMoreNouveautesEvents()">${svgIcon('chevron-down')} Charger plus (${remaining} restant${remaining > 1 ? 's' : ''})</button>`;
    } else if (!nouveautesFullWindowLoaded) {
        loadMoreDiv.style.display = 'block';
        loadMoreDiv.innerHTML = `<button class="btn" onclick="loadMoreNouveautesEvents()">${svgIcon('chevron-down')} Charger plus</button>`;
    } else if (nouveautesHasMoreEbdz && currentNouveautesFilter !== 'rss') {
        loadMoreDiv.style.display = 'block';
        loadMoreDiv.innerHTML = `<button class="btn" onclick="loadOlderNouveautesEvents()">${svgIcon('chevron-down')} Charger une période plus ancienne</button>`;
    } else {
        loadMoreDiv.style.display = 'none';
    }
}

async function loadMoreNouveautesEvents() {
    if (!nouveautesFullWindowLoaded && nouveautesDisplayedCount >= allNouveautesEvents.length) {
        // Lot initial épuisé: récupérer maintenant le reste de la fenêtre.
        const loadMoreDiv = document.getElementById('nouveautes-events-load-more');
        nouveautesLoadingOlder = true;
        _renderNouveautesLoadMoreButton(loadMoreDiv, 0);
        try {
            await _loadNouveautesBatch(null, nouveautesLoadGeneration, false);
            nouveautesFullWindowLoaded = true;
        } catch (e) {
            console.error('Chargement complet des nouveautés impossible', e);
        } finally {
            nouveautesLoadingOlder = false;
        }
    }
    nouveautesDisplayedCount += NOUVEAUTES_PAGE_SIZE;
    renderNouveautesEvents(false);
}

async function loadOlderNouveautesEvents() {
    const olderThanDays = nouveautesDaysWindow;
    nouveautesDaysWindow += NOUVEAUTES_WINDOW_STEP;
    const loadMoreDiv = document.getElementById('nouveautes-events-load-more');
    nouveautesLoadingOlder = true;
    // Masquer immédiatement l'état vide avant toute requête. Sinon, lorsque la
    // dernière liste filtrée était vide, « Aucun élément trouvé » reste affiché
    // sous le spinner pendant le chargement de la période suivante.
    const empty = document.getElementById('nouveautes-events-empty');
    if (empty) empty.style.display = 'none';
    loadMoreDiv.style.display = 'block';
    loadMoreDiv.innerHTML = `<div id="nouveautes-load-older-spinner" style="display:inline-flex; align-items:center; gap:8px; color:var(--color-text-muted);">${svgIcon('loader-circle', 'icon-spin')} Chargement</div>`;
    try {
        await loadNouveautesEvents(false, false, olderThanDays);
    } finally {
        nouveautesLoadingOlder = false;
        renderNouveautesEvents(false);
    }
}

// "dans nouveauté il n'y a que 100 entrées pour le premier affichage ca devrait suffire" -
// seul le premier lot (le plus récent, annotation comprise) est chargé; la fenêtre complète
// (nouveautesDaysWindow jours, potentiellement des milliers d'items) n'est récupérée que
// quand l'utilisateur clique « Charger plus » après avoir épuisé ce lot (voir
// loadMoreNouveautesEvents). Elle était auparavant rechargée d'office en arrière-plan, ce
// qui rendait la page très lente (annotation de toute la fenêtre à chaque ouverture).
const NOUVEAUTES_INITIAL_LIMIT = 100;
const NOUVEAUTES_CACHE_KEY = 'bullarr:nouveautes:v1';
const NOUVEAUTES_CACHE_MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000;
let nouveautesLoadGeneration = 0;

function _saveNouveautesCache(loadedTypes = ['ebdz', 'telegram', 'rss']) {
    try {
        let cached = null;
        try { cached = JSON.parse(localStorage.getItem(NOUVEAUTES_CACHE_KEY) || 'null'); } catch (e) { cached = null; }
        const eventsByType = {};
        (cached?.events || []).forEach(event => {
            (eventsByType[event.type] ||= []).push(event);
        });
        loadedTypes.forEach(type => {
            eventsByType[type] = allNouveautesEvents.filter(event => event.type === type);
        });
        localStorage.setItem(NOUVEAUTES_CACHE_KEY, JSON.stringify({
            savedAt: Date.now(),
            events: ['ebdz', 'telegram', 'rss'].flatMap(type => eventsByType[type] || []),
        }));
    } catch (e) { /* cache indisponible ou trop volumineux - le réseau reste la source */ }
}

function _restoreNouveautesCache() {
    try {
        const cached = JSON.parse(localStorage.getItem(NOUVEAUTES_CACHE_KEY) || 'null');
        if (!cached || !Array.isArray(cached.events) || !cached.events.length) return false;
        if (Date.now() - Number(cached.savedAt || 0) > NOUVEAUTES_CACHE_MAX_AGE_MS) return false;
        // Les lignes RSS en cache s'affichent aussi tout de suite (annotations et origines comprises);
        // la réponse du serveur, filtrée selon les réglages actuels, les remplace aussitôt après.
        allNouveautesEvents = cached.events;
        if (!allNouveautesEvents.length) return false;
        renderNouveautesEvents(true);
        return true;
    } catch (e) {
        return false;
    }
}

function _mergeNouveautesClientState(events) {
    const addedByUrl = new Map();
    allNouveautesEvents.forEach(event => {
        (event.download_links || []).forEach(item => {
            if (item.url && item._addedClients) addedByUrl.set(item.url, item._addedClients);
        });
    });
    events.forEach(event => {
        (event.download_links || []).forEach(item => {
            const added = item.url && addedByUrl.get(item.url);
            if (added) item._addedClients = added;
        });
    });
}

async function loadNouveautesEvents(forceScrape, resetPage = true, olderThanDays = null) {
    const loading = document.getElementById('nouveautes-events-loading');
    const btn = document.getElementById('nouveautesRescanBtn');

    // Un chargement complet (visite/actualisation) démarre une nouvelle fenêtre de
    // comparaison avec le badge. Le bouton "Charger une période plus ancienne" conserve
    // volontairement le point de référence de la visite en cours.
    if (resetPage) {
        nouveautesLoadingInitial = true;
        document.getElementById('nouveautes-events-load-more').style.display = 'none';
        try { nouveautesUnreadSince = localStorage.getItem('nouveautesLastSeenAt'); }
        catch (e) { nouveautesUnreadSince = null; }
    }

    if (forceScrape) {
        btn.disabled = true;
        btn.innerHTML = '⏳';
        // Sondage partagé (nav.js) démarré tout de suite pour le scrape EBDZ (peut prendre
        // du temps, délai anti-bot par page scrapée) - affiche un toast persistant qui
        // survit à une navigation vers une autre page.
        pollEbdzScrapeStatus();
        await Promise.all([
            fetch('/api/ebdz/scrape', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({}) }).catch(() => {}),
            fetch('/api/telegram-channels/scrape', { method: 'POST' }).catch(() => {})
        ]);
        btn.disabled = false;
        btn.innerHTML = svgIcon('refresh-cw');
    }

    // Une recherche/rechargement plus récent a démarré entre-temps (nouveau clic
    // Actualiser, changement de filtre déclenchant loadOlderNouveautesEvents...) - même
    // garde-fou que bdSearchGeneration/searchBothGeneration (search.js): une réponse
    // tardive d'un chargement périmé ne doit jamais écraser l'affichage courant.
    nouveautesLoadGeneration++;
    const generation = nouveautesLoadGeneration;

    const restoredFromCache = resetPage ? _restoreNouveautesCache() : allNouveautesEvents.length > 0;
    loading.style.display = restoredFromCache ? 'none' : 'block';
    document.getElementById('nouveautes-events-empty').style.display = 'none';
    if (!restoredFromCache) document.getElementById('nouveautes-events-body').innerHTML = '';

    try {
        // pendingScanData: fichiers actuellement dans la file d'import (voir
        // _nouveautesImportStatus) - même endpoint que la page /import elle-même, un seul
        // appel supplémentaire par chargement de la page Nouveautés.
        // Le scan d'import peut parcourir le stockage et ne doit jamais retarder
        // les trois sources de Nouveautés. Il met à jour les marqueurs ensuite.
        if (resetPage) {
            // Fichiers en attente lus en base (état déjà tenu à jour par l'import automatique): le scan complet
            // du disque (/api/import/scan, ~4 s) saturait le serveur et ralentissait les trois sources.
            const pendingScanPromise = fetch('/api/import/pending-count')
                .then(r => r.json()).catch(() => ({ success: false }));
            pendingScanPromise.then(pendingScanData => {
                if (generation !== nouveautesLoadGeneration) return;
                nouveautesPendingFilenames = new Set(
                    pendingScanData.success ? (pendingScanData.items || []).map(item => item.filename) : []
                );
                if (allNouveautesEvents.length) renderNouveautesEvents(false);
            });
        }

        if (resetPage) {
            nouveautesFullWindowLoaded = false;
            await _loadNouveautesBatch(NOUVEAUTES_INITIAL_LIMIT, generation, true, null, false, !!forceScrape);
            loading.style.display = 'none';
            if (generation === nouveautesLoadGeneration) {
                nouveautesLoadingInitial = false;
                renderNouveautesEvents(false);
            }
        } else {
            // Pour une période plus ancienne, le lot limité aux 100 éléments les plus
            // récents ne contient pas les nouveaux éléments demandés. Charger directement
            // la fenêtre complète évite que le bouton semble ne rien faire avant le rendu
            // du second appel en arrière-plan.
            await _loadNouveautesBatch(null, generation, false, olderThanDays, true);
            nouveautesFullWindowLoaded = true;
            loading.style.display = 'none';
        }
    } catch (error) {
        if (generation === nouveautesLoadGeneration) nouveautesLoadingInitial = false;
        loading.style.display = 'none';
        document.getElementById('nouveautes-events-body').innerHTML =
            `<tr><td colspan="7" style="padding:20px; text-align:center; color:#c0392b;">Erreur: ${escapeHtml(error.message)}</td></tr>`;
    }
}

function _nouveautesEventKey(event) {
    if (event.type === 'telegram') return `telegram:${event.channel || ''}:${event.message_id || ''}`;
    if (event.type === 'rss') return `rss:${event.link || event.title || ''}`;
    return `ebdz:${event.thread_id || event.url || event.title || ''}:${event.date || ''}`;
}

// Flux RSS en cours d'actualisation côté serveur (cache périmé) : la page affiche d'abord les
// données en cache puis redemande le flux quelques secondes plus tard (3 essais au plus).
let nouveautesRssRefreshing = false;
let nouveautesRssRefetchTimer = null;

function _scheduleNouveautesRssRefetch(generation, limit, attempt = 1) {
    clearTimeout(nouveautesRssRefetchTimer);
    if (attempt > 3) return;
    nouveautesRssRefetchTimer = setTimeout(async () => {
        if (generation !== nouveautesLoadGeneration) return;
        try {
            const response = await fetch(`/api/ebdz/rss/latest?limit=${limit || 100}`);
            if (!response.ok) return;
            const data = await response.json();
            if (generation !== nouveautesLoadGeneration || !data.success) return;
            const fresh = (data.entries || []).map(entry => ({ type: 'rss', ...entry }));
            const merged = [...allNouveautesEvents.filter(event => event.type !== 'rss'), ...fresh]
                .sort((a, b) => new Date(b.date) - new Date(a.date));
            _mergeNouveautesClientState(merged);
            allNouveautesEvents = merged;
            renderNouveautesEvents(false);
            _saveNouveautesCache();
            if (data.refreshing) _scheduleNouveautesRssRefetch(generation, limit, attempt + 1);
        } catch (error) {
            console.warn('Actualisation RSS Nouveautés impossible:', error);
        }
    }, 4000 * attempt);
}

async function _loadNouveautesBatch(limit, generation, resetPage, olderThanDays = null, appendEvents = false, refreshRss = false) {
    const limitParam = limit ? `&limit=${limit}` : '';
    const olderRangeParam = olderThanDays == null ? '' : `&older_than_days=${olderThanDays}`;

    // Garder les lignes visibles jusqu'à la réponse des trois sources. Un rendu par
    // source fait temporairement disparaître les autres et déplace les lignes RSS.
    let ebdzEvents = allNouveautesEvents.filter(event => event.type === 'ebdz');
    let telegramEvents = allNouveautesEvents.filter(event => event.type === 'telegram');
    let rssEvents = allNouveautesEvents.filter(event => event.type === 'rss');

    const renderBatch = (pageReset = resetPage) => {
        if (generation !== nouveautesLoadGeneration) return;
        const refreshedEvents = [...ebdzEvents, ...telegramEvents, ...rssEvents]
            .sort((a, b) => new Date(b.date) - new Date(a.date));
        _mergeNouveautesClientState(refreshedEvents);
        if (appendEvents) {
            const byKey = new Map(allNouveautesEvents.map(event => [_nouveautesEventKey(event), event]));
            refreshedEvents.forEach(event => byKey.set(_nouveautesEventKey(event), event));
            allNouveautesEvents = [...byKey.values()].sort((a, b) => new Date(b.date) - new Date(a.date));
        } else {
            allNouveautesEvents = refreshedEvents;
        }
        renderNouveautesEvents(pageReset);
        _saveNouveautesCache();
    };

    const ebdzPromise = fetch(`/api/ebdz/latest?days=${nouveautesDaysWindow}${olderRangeParam}${limitParam}`).then(r => r.json()).catch(() => ({ success: false })).then(ebdzData => {
        if (generation !== nouveautesLoadGeneration) return;
        if (ebdzData.success && ebdzData.sessions) {
            ebdzEvents = [];
            ebdzData.sessions.forEach(session => {
                session.results.forEach(thread => {
                    ebdzEvents.push({ ...thread, type: 'ebdz', date: session.scraped_at });
                });
            });
        }
        if (ebdzData.success) nouveautesHasMoreEbdz = !!ebdzData.has_more;
    });

    const telegramPromise = fetch(`/api/telegram-channels/latest?days=${nouveautesDaysWindow}${olderRangeParam}${limitParam}`).then(r => r.json()).catch(() => ({ success: false })).then(telegramData => {
        if (generation !== nouveautesLoadGeneration) return;
        if (telegramData.success) telegramEvents = (telegramData.files || []).map(f => ({
            ...f, type: 'telegram', date: f.message_date, downloaded: !!f.downloaded,
        }));
    });

    const rssPromise = olderThanDays != null
        ? Promise.resolve()
        : fetch(`/api/ebdz/rss/latest?limit=${limit || 100}${refreshRss ? '&refresh=1' : ''}`)
            .then(r => { if (!r.ok) throw new Error('RSS indisponible'); return r.json(); })
            .catch(() => ({ success: false }))
            .then(rssData => {
                if (generation !== nouveautesLoadGeneration) return;
                nouveautesRssRefreshing = !!rssData.refreshing;
                if (rssData.success) {
                    rssEvents = (rssData.entries || []).map(entry => ({ type: 'rss', ...entry }));
                }
                if (!rssData.success || rssData.errors?.length) {
                    const names = (rssData.errors || []).map(error => error.name).join(', ');
                    showToast('nouveautes-rss-error', `RSS${names ? ' (' + names + ')' : ''} : actualisation impossible. Dernières données disponibles affichées.`, { icon: 'triangle-alert', autoHideMs: 10000 });
                } else {
                    dismissToast('nouveautes-rss-error');
                }
            });

    // EBDZ et Telegram viennent de la base : on affiche tout de suite, sans attendre
    // Prowlarr (RSS, plus lent). Les lignes RSS déjà connues restent à l'écran et la
    // liste est complétée dès que le flux répond.
    await Promise.all([ebdzPromise, telegramPromise]);
    if (generation !== nouveautesLoadGeneration) return;
    renderBatch();
    await rssPromise;
    if (generation !== nouveautesLoadGeneration) return;
    if (rssEvents.length || nouveautesRssRefreshing) renderBatch(false);
    if (nouveautesRssRefreshing) _scheduleNouveautesRssRefetch(generation, limit);

    try {
        localStorage.setItem('nouveautesLastSeenAt', new Date().toISOString());
    } catch (e) { /* localStorage indisponible (navigation privée...) - pas bloquant */ }
}

window.addEventListener('download-clients-ready', () => {
    if (allNouveautesEvents.length) renderNouveautesEvents(false);
});

loadNouveautesEvents();
