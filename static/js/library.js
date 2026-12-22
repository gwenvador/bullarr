
function _replaceWithSanitizedDom(target, markup) {
    // lgtm [js/xss-through-dom] the parsed fragment is sanitized before insertion.
    const parsed = new DOMParser().parseFromString(String(markup || ''), 'text/html');
    for (const element of parsed.querySelectorAll('script, iframe, object, embed, link, meta, style')) element.remove();
    for (const element of parsed.querySelectorAll('*')) {
        for (const attribute of [...element.attributes]) {
            const name = attribute.name.toLowerCase();
            const value = attribute.value.trim();
            let unsafeUrl = false;
            if (name === 'href' || name === 'src' || name === 'action') {
                try {
                    const protocol = new URL(value, document.baseURI).protocol;
                    unsafeUrl = !['http:', 'https:'].includes(protocol);
                } catch (_) {
                    unsafeUrl = true;
                }
            }
            if (name.startsWith('on') || name === 'srcdoc' || name === 'style' || unsafeUrl) {
                element.removeAttribute(attribute.name);
            }
        }
    }
    target.replaceChildren(...[...parsed.body.childNodes].map(node => document.importNode(node, true)));
}
// Le libraryId est défini par le template HTML
// Si ce n'est pas défini (par exemple depuis index.html), on le récupère depuis l'URL
if (typeof window.libraryId === 'undefined') {
    const params = new URLSearchParams(window.location.search);
    const urlLibraryId = params.get('libraryId');
    window.libraryId = urlLibraryId ? parseInt(urlLibraryId) : null;
}

let seriesData = [];
let selectedSeriesIds = new Set();
// Filtres actifs (multi-sélection): clés comme 'missing', 'oneshot', 'ebdz-unmatched',
// 'genre:Histoire', 'author:Alcante', 'year:2020'. Plusieurs filtres d'une même catégorie
// se combinent en OU (ex: genre:Histoire OU genre:Guerre), les catégories entre elles en ET
let activeFilters = new Set();
let seriesSortMode = 'alpha'; // voir SERIES_SORT_MODES
// Inverse le sens par défaut du critère (un second clic sur le même critère le bascule).
let seriesSortReversed = false;
// Ordre d'affichage des affiches / de l'aperçu (la vue tableau trie par en-tête de colonne).
// desc : sens par défaut ; value : valeur comparée (null = donnée absente, toujours en fin).
const SERIES_SORT_MODES = {
    alpha: { label: 'Alphabétique', desc: false, value: s => (s.title || '').toLowerCase() },
    votes: { label: 'Popularité', desc: true, value: s => s.total_votes || null },
    added: { label: "Date d'ajout", desc: true, value: s => s.id || null },
    year: { label: 'Année', desc: true, value: s => parseInt(s.year, 10) || null },
    size: { label: 'Taille', desc: true, value: s => s.total_size || null },
    volumes: { label: 'Tomes', desc: true, value: s => s.total_volumes || null },
};
let seriesViewMode = localStorage.getItem('seriesViewMode') || 'poster'; // 'poster', 'overview', 'table'
// Tri par en-tête cliquable de la vue tableau (remplace le menu "Ordonner" retiré de la
// toolbar) - appliqué en plus de/par-dessus seriesSortMode, uniquement pour cette vue
let seriesTableSort = { column: null, direction: 'asc' };
// Vue de la liste des tomes sur la fiche série (pas la même clé/état que seriesViewMode
// ci-dessus, qui concerne la liste des SÉRIES sur la page bibliothèque) - 'overview'
// (cartes, comportement historique) ou 'table' (nom/format/taille/emplacement)
let volumesViewMode = localStorage.getItem('volumesViewMode') || 'overview';
// Tri courant de la vue tableau des tomes (clic sur un en-tête de colonne) - non
// persisté (contrairement à volumesViewMode): un tri par nom sur une série n'a pas de
// raison de s'appliquer par défaut à la suivante consultée.
let volumesTableSort = { column: null, direction: 'asc' };
let currentSeriesTitle = '';
// Dernières données complètes chargées par renderSeriesDetail (page de détail d'une
// série), utilisé pour retrouver la couverture/le résumé locaux (ComicInfo.xml) même
// quand seriesData (liste de la bibliothèque) n'est pas chargée sur cette page
let currentSeriesDetail = null;

// Série précédente/suivante de la bibliothèque courante (voir renderSeriesDetail), gardée
// à ce niveau pour que le raccourci clavier ←/→ (voir listener plus bas) puisse naviguer
// sans dépendre du rendu du bandeau ⬅️/➡️ qui, lui, calcule la même chose localement
let adjacentSeriesNav = { prev: null, next: null };

// Durée de vie d'une entrée préchargée avant d'être considérée périmée (voir
// prefetchAdjacentSeries/renderSeriesDetail) - assez court pour ne jamais montrer une
// série visiblement obsolète (ex: métadonnées MAJ entre-temps dans un autre onglet),
// assez long pour couvrir le temps de lecture d'une fiche avant de cliquer ⬅️/➡️
const SERIES_PREFETCH_TTL_MS = 60000;

function _seriesPrefetchKey(id) {
    return `series-prefetch-${id}`;
}

// Précharge la page ET les données de la série précédente/suivante dès qu'on sait
// lesquelles c'est (voir renderSeriesDetail), pour qu'un clic ⬅️/➡️ (ou raccourci ←/→)
// arrive quasi instantané au lieu d'attendre un aller-retour réseau complet. Cette page
// navigue en rechargement complet (viewSeries fait un window.location.href, pas un
// fetch en place), donc un cache JS en mémoire serait perdu à chaque clic - deux
// mécanismes survivent, eux, au rechargement:
// - <link rel="prefetch"> pour la page HTML elle-même (le navigateur la récupère et la
//   garde en cache disque, prête à servir instantanément à la navigation réelle)
// - le JSON de l'API (/api/series/<id>, la partie la plus coûteuse côté serveur) stocké
//   explicitement dans sessionStorage, PAS un simple fetch() "à blanc" compté sur le
//   cache HTTP du navigateur: Flask n'envoie aucun en-tête Cache-Control/ETag sur cette
//   route, donc un fetch() de préchauffage seul ne servait jamais réellement de cache -
//   la navigation réelle refaisait systématiquement une requête fraîche (et son
//   spinner), le préchargement de page ci-dessus ne changeant rien à ça puisque c'est le
//   script de la page qui refetch les données au chargement, pas le HTML statique qui
//   les contient déjà.
function prefetchAdjacentSeries() {
    [adjacentSeriesNav.prev, adjacentSeriesNav.next].forEach(s => {
        if (!s) return;
        const pageHref = `/series/${s.id}`;
        if (!document.querySelector(`link[rel="prefetch"][href="${pageHref}"]`)) {
            const link = document.createElement('link');
            link.rel = 'prefetch';
            link.href = pageHref;
            document.head.appendChild(link);
        }
        fetch(`/api/series/${s.id}`)
            .then(r => r.ok ? r.json() : null)
            .then(data => {
                if (!data) return;
                try {
                    sessionStorage.setItem(_seriesPrefetchKey(s.id), JSON.stringify({ data, ts: Date.now() }));
                } catch (e) {
                    // Quota sessionStorage dépassé ou navigation privée: pas grave, on
                    // retombera simplement sur un fetch normal à l'arrivée
                }
            })
            .catch(() => {});
    });
}

// Lit une entrée préchargée si elle existe et n'est pas périmée (voir
// SERIES_PREFETCH_TTL_MS) - consommée une seule fois (retirée du storage) pour ne jamais
// resservir une donnée devenue obsolète après une action qui modifie la série.
function _consumeSeriesPrefetch(seriesId) {
    const key = _seriesPrefetchKey(seriesId);
    try {
        const raw = sessionStorage.getItem(key);
        if (!raw) return null;
        sessionStorage.removeItem(key);
        const { data, ts } = JSON.parse(raw);
        if (Date.now() - ts > SERIES_PREFETCH_TTL_MS) return null;
        return data;
    } catch (e) {
        return null;
    }
}

// Indique si une série est marquée one-shot, en cherchant dans seriesData ou les
// données de la page de détail actuellement affichée (même logique que ci-dessus)
function isSeriesOneshot(seriesId) {
    const fromList = seriesData.find(s => s.id === seriesId);
    if (fromList) return !!fromList.is_oneshot;
    if (currentSeriesDetail && currentSeriesDetail.id === seriesId) return !!currentSeriesDetail.is_oneshot;
    return false;
}

async function loadLibraryInfo() {
    try {
        const titleEl = document.getElementById('library-title');
        const pathEl = document.getElementById('library-path');

        // Ne charger que si on est sur la page library.html
        if (!titleEl || !pathEl) {
            return;
        }

        const response = await fetch(`/api/libraries/${libraryId}`);
        if (!response.ok) {
            titleEl.innerHTML = '<span class="header-title-icon">' + svgIcon('library', 'header-title-svg') + '</span> Bibliothèque introuvable';
            pathEl.textContent = `Aucune bibliothèque avec l'id ${libraryId}`;
            return;
        }
        const library = await response.json();

        // emoji enveloppé dans header-title-icon (masqué en mobile, voir style.css) -
        // même traitement que le h1 statique des autres pages (voir templates), sauf ici
        // où le titre est injecté dynamiquement plutôt qu'écrit en dur dans le HTML.
        titleEl.innerHTML = `<span class="header-title-icon">${svgIcon('library', 'header-title-svg')}</span> ${escapeHtml(library.name)}`;
        pathEl.textContent = library.path;
    } catch (error) {
        console.error('Erreur chargement bibliothèque:', error);
    }
}

async function renameCurrentLibrary() {
    const titleEl = document.getElementById('library-title');
    const currentName = titleEl.textContent.replace(/^📚\s*/, '');
    const newName = prompt('Nouveau nom de la bibliothèque:', currentName);

    if (!newName || !newName.trim() || newName.trim() === currentName) return;

    try {
        const response = await fetch(`/api/libraries/${libraryId}`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name: newName.trim() })
        });
        const data = await response.json();

        if (data.success) {
            titleEl.textContent = `📚 ${data.name}`;
        } else {
            alert('❌ Erreur: ' + (data.error || 'Erreur inconnue'));
        }
    } catch (error) {
        alert('❌ Erreur de connexion: ' + error.message);
    }
}


// Cache local de la bibliothèque: la dernière liste connue est affichée immédiatement,
// puis revalidée en arrière-plan. Les imports/scans restent détectés par le marqueur
// Technical rationale retained for maintainability.
const LIBRARY_CACHE_TTL_MS = 10 * 60 * 1000;

function _libraryCacheKey() {
    return `library-cache-${libraryId}`;
}

function _readLibraryCache() {
    try {
        const cached = JSON.parse(localStorage.getItem(_libraryCacheKey()) || 'null');
        if (!cached || !Array.isArray(cached.series) || !cached.stats) return null;
        cached.stale = Date.now() - (cached.ts || 0) > LIBRARY_CACHE_TTL_MS;
        return cached;
    } catch (e) {
        return null;
    }
}

function _writeLibraryCache(series, stats) {
    try {
        localStorage.setItem(_libraryCacheKey(), JSON.stringify({ series, stats, ts: Date.now() }));
        if (typeof libraryId !== "undefined" && libraryId != null) localStorage.setItem("bullarrCurrentLibraryId", String(libraryId));
    } catch (e) {
        // Quota dépassé/navigation privée: le cache est facultatif.
    }
}

let _libraryRenderedSignature = null;
let _libraryLoadPromise = null;

function _libraryDataSignature(series, stats) {
    return JSON.stringify([series, stats], (key, value) => key === '_searchHaystack' ? undefined : value);
}

function _applyLibraryData(series, stats) {
    seriesData = series;
    // Pré-calcule une fois par série le texte de recherche normalisé (titre + auteur +
    // genre + tags), pour ne pas re-normaliser ces champs à chaque frappe dans la barre
    // de recherche (coûteux sur une bibliothèque de centaines/milliers de séries)
    // s.year: déjà résolu côté serveur (manual > bedetheque > local, un seul COALESCE
    // SQL - voir get_library_series, routes.py) et toujours une chaîne (CAST AS TEXT) -
    // "i want one single table in the database with the information. i don't want
    // overcomplicated calculation": pas de repli à recalculer ici.
    seriesData.forEach(s => { s._searchHaystack = buildSearchHaystack(s); });
    updateStats(stats);
    populateDynamicFilterOptions();
    refreshFilterDropdownUI();
    // Ré-applique la recherche/les filtres/le tri actifs (plutôt que d'afficher la
    // liste brute) pour qu'un rechargement manuel ou après scan ne fasse pas
    // silencieusement disparaître le filtrage en cours (cf. filterSeries)
    filterSeries();
}

async function loadLibraryData() {
    if (_libraryLoadPromise) return _libraryLoadPromise;
    _libraryLoadPromise = _loadLibraryData();
    try {
        return await _libraryLoadPromise;
    } finally {
        _libraryLoadPromise = null;
    }
}

async function _loadLibraryData() {
    const grid = document.getElementById('series-grid');

    // Ne charger les données que si on est sur la page library.html
    if (!grid) {
        return;
    }

    const cached = _readLibraryCache();
    const renderedFromCache = !!cached;
    if (cached) {
        const cachedSignature = _libraryDataSignature(cached.series, cached.stats);
        if (cachedSignature !== _libraryRenderedSignature) {
            _applyLibraryData(cached.series, cached.stats);
            _libraryRenderedSignature = cachedSignature;
        }
        grid.setAttribute('data-cache-refreshing', 'true');
    } else {
        grid.innerHTML = '<div class="loading"><div class="spinner"></div><p>Chargement des données...</p></div>';
    }

    try {
        const [seriesResponse, statsResponse] = await Promise.all([
            fetch(`/api/library/${libraryId}/series`),
            fetch(`/api/library/${libraryId}/stats`)
        ]);

        const series = await seriesResponse.json();
        const stats = await statsResponse.json();

        _writeLibraryCache(series, stats);
        loadKeepReading();
        const freshSignature = _libraryDataSignature(series, stats);
        if (freshSignature !== _libraryRenderedSignature) {
            _applyLibraryData(series, stats);
            _libraryRenderedSignature = freshSignature;
        }
        grid.removeAttribute('data-cache-refreshing');
    } catch (error) {
        console.error('Erreur dans loadLibraryData:', error);
        grid.removeAttribute('data-cache-refreshing');
        if (!renderedFromCache) {
            grid.innerHTML = `<div class="no-data"><h3>Erreur de chargement</h3><p>${escapeHtml(String(error.message))}</p></div>`;
        }
    }
}

// "aussi peut faire quelque chose pour que le tableau soit a jour en permanence et
// eviter d'avoir à le charger tout le temps" - un sondage périodique d'un marqueur bon
// marché (GET /api/library/<id>/last-updated, un simple agrégat SQL) plutôt qu'un
// rechargement complet à intervalle fixe: le fetch complet de la liste des séries (avec
// tri/filtre à ré-appliquer) ne se déclenche que si ce marqueur a changé depuis le
// dernier sondage. Capte les changements faits N'IMPORTE OÙ (import manuel, scheduler
// auto-import, script de backfill en arrière-plan...), pas seulement ceux déclenchés
// depuis cet onglet.
let _libraryFreshnessMarker = null;
let _libraryPollTimer = null;

async function pollLibraryFreshness() {
    if (document.hidden) return;
    try {
        const response = await fetch(`/api/library/${libraryId}/last-updated`);
        const data = await response.json();
        if (data.error) return;
        const marker = `${data.marker}|${data.series_count}|${data.volumes_count}`;
        // null au tout premier sondage (juste après le chargement initial): sert
        // uniquement à mémoriser l'état de référence, jamais à déclencher un rechargement
        // qui viendrait de se terminer une seconde plus tôt.
        if (_libraryFreshnessMarker !== null && marker !== _libraryFreshnessMarker) {
            loadLibraryData();
        }
        _libraryFreshnessMarker = marker;
    } catch (e) {
        // Sondage best-effort - une erreur ponctuelle n'a pas besoin d'interrompre quoi
        // que ce soit, le prochain passage réessaiera de lui-même.
    }
}

function startLibraryFreshnessPolling() {
    if (_libraryPollTimer) return;
    pollLibraryFreshness();
    _libraryPollTimer = setInterval(pollLibraryFreshness, 20000);
    document.addEventListener('visibilitychange', () => {
        if (!document.hidden) pollLibraryFreshness();
    });
}

function updateStats(stats) {
    // Vérifier que les éléments de stats existent (ils n'existent que sur library.html)
    const seriesCountEl = document.getElementById('series-count');
    const volumesCountEl = document.getElementById('volumes-count');
    const totalSizeEl = document.getElementById('total-size');
    const avgPagesEl = document.getElementById('avg-pages');
    
    if (seriesCountEl) seriesCountEl.textContent = stats.total_series;
    if (volumesCountEl) volumesCountEl.textContent = stats.total_volumes;
    if (totalSizeEl) totalSizeEl.textContent = formatBytes(stats.total_size);
    if (avgPagesEl) avgPagesEl.textContent = stats.avg_pages;
}

// Recherche cette série via la fenêtre modale (search-ed2k-modal, voir
// searchMissingVolume) plutôt que de naviguer vers la page /search séparée - toutes les
// recherches passent maintenant par cette même modale, quel que soit le point d'entrée.
function searchSeriesInSearchTab(seriesId) {
    // Cherche d'abord dans seriesData (liste de bibliothèque), sinon dans les données de
    // la page de détail actuellement affichée (seriesData y est vide)
    let title;
    const fromList = seriesData.find(item => item.id === seriesId);
    if (fromList) {
        title = fromList.title;
    } else if (currentSeriesDetail && currentSeriesDetail.id === seriesId) {
        title = currentSeriesDetail.title;
    }
    if (!title) return;

    // Pas de numéro de tome: recherche "série entière" (voir searchMissingVolume,
    // hasNumber=false) - seriesId suffit à restreindre au bon thread EBDZ côté serveur
    // (search_volume résout ebdz_thread_id depuis series_id) sans avoir à le recalculer ici
    searchMissingVolume(title, null, { seriesId });
}

// "ajouter aussi recherche automatique dans la page de la série et dans la molette des
// volumes" - alternative à searchMissingVolume/searchSeriesInSearchTab ci-dessus: pas de
// résultats à revoir un par un, cherche et télécharge directement chaque tome trouvé avec
// confiance. runSeriesAutoAcquire (search-results-table.js) est le point d'entrée UNIQUE,
// partagé avec Découvrir (discover.js) - "recherche et recherche automatique de discover
// et de la page album doit être la même... pas de code en double pour rien", voir son
// commentaire pour le détail de ce qu'il remplaçait ici (runAutoAcquireNowForSeries/
// ForVolume/ForOneshot, 3 fonctions quasi-identiques).

// Dégradés utilisés comme affiche de substitution quand une série n'a pas de couverture
// (Komga ou Bédéthèque). Choisi de façon stable à partir du titre pour ne pas "sauter"
// d'une couleur à l'autre entre deux rendus de la même série.
const POSTER_PLACEHOLDER_GRADIENTS = [
    'linear-gradient(135deg, #667eea 0%, #764ba2 100%)',
    'linear-gradient(135deg, #06b6d4 0%, #0e7490 100%)',
    'linear-gradient(135deg, #f59e0b 0%, #d97706 100%)',
    'linear-gradient(135deg, #10b981 0%, #059669 100%)',
    'linear-gradient(135deg, #ef4444 0%, #b91c1c 100%)',
    'linear-gradient(135deg, #8b5cf6 0%, #6d28d9 100%)'
];

function posterPlaceholderGradient(title) {
    let hash = 0;
    for (let i = 0; i < title.length; i++) {
        hash = (hash * 31 + title.charCodeAt(i)) >>> 0;
    }
    return POSTER_PLACEHOLDER_GRADIENTS[hash % POSTER_PLACEHOLDER_GRADIENTS.length];
}

// Couverture à afficher sur l'affiche: priorité à la vignette extraite localement
// (première page d'un volume, via ComicInfo.xml/scan) puis Bédéthèque, sinon Komga
function pickPosterCoverPath(s) {
    return s.local_cover_path || s.bedetheque_cover_path || s.komga_cover_path || null;
}

// Construit le HTML d'une couverture (image réelle ou placeholder coloré) à une taille
// donnée, réutilisé par les 3 vues (affiches/aperçu/tableau)
function buildCoverHtml(s, imgClass, placeholderClass) {
    const coverPath = pickPosterCoverPath(s);
    if (coverPath) {
        const coverUrl = `/${coverPath}`;
        // Les couvertures de la grille, de l'aperçu et du tableau restent des zones de
        // navigation vers la fiche série (le clic remonte à .poster-card/.overview-row).
        return `<img class="${imgClass}" src="${escapeHtml(coverUrl)}" alt="${escapeHtml(s.title)}" loading="lazy">`;
    }
    return `<div class="${placeholderClass}" style="background: ${posterPlaceholderGradient(s.title)}">📚</div>`;
}

// Affiche une couverture en grand sans quitter la vue Bibliothèque. Le contenu est
// renseigné via textContent/src plutôt que concaténé dans le HTML de la modale, afin
// que les titres provenant de la base restent inoffensifs même s'ils contiennent des
// caractères spéciaux.
//
// gallery (optionnel) : {items: [{url, title}], index} - la visionneuse devient une galerie
// (couverture puis pages d'aperçu de la fiche série) : flèches ‹ ›, touches ← →, glissement
// du doigt, et compteur « 2/5 » dans la légende.
let _coverGallery = null;

function _ensureCoverGalleryControls(modal) {
    const content = modal.querySelector('.cover-image-modal-content');
    if (!content || content.querySelector('.cover-gallery-nav')) return;
    [['prev', '‹', 'Image précédente', -1], ['next', '›', 'Image suivante', 1]].forEach(([name, label, aria, step]) => {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = `cover-gallery-nav cover-gallery-${name}`;
        button.textContent = label;
        button.setAttribute('aria-label', aria);
        button.addEventListener('click', event => { event.stopPropagation(); stepCoverGallery(step); });
        content.appendChild(button);
    });
    const image = document.getElementById('cover-image-modal-image');
    let touchStartX = null;
    image.addEventListener('touchstart', event => { touchStartX = event.changedTouches[0].clientX; }, { passive: true });
    image.addEventListener('touchend', event => {
        if (touchStartX === null) return;
        const dx = event.changedTouches[0].clientX - touchStartX;
        touchStartX = null;
        if (Math.abs(dx) > 40) stepCoverGallery(dx < 0 ? 1 : -1);
    });
}

function _showCoverGalleryItem() {
    const image = document.getElementById('cover-image-modal-image');
    const caption = document.getElementById('cover-image-modal-caption');
    const item = _coverGallery.items[_coverGallery.index];
    image.src = item.url;
    image.alt = item.title || '';
    if (caption) caption.textContent = `${item.title || ''} (${_coverGallery.index + 1}/${_coverGallery.items.length})`;
}

function stepCoverGallery(step) {
    if (!_coverGallery || _coverGallery.items.length < 2) return;
    const count = _coverGallery.items.length;
    _coverGallery.index = (_coverGallery.index + step + count) % count;
    _showCoverGalleryItem();
}

function openCoverModal(imageUrl, title, gallery = null) {
    const modal = document.getElementById('cover-image-modal');
    const image = document.getElementById('cover-image-modal-image');
    const caption = document.getElementById('cover-image-modal-caption');
    if (!modal || !image) return;
    _coverGallery = gallery && gallery.items && gallery.items.length > 1
        ? { items: gallery.items, index: Math.max(0, gallery.index || 0) } : null;
    _ensureCoverGalleryControls(modal);
    modal.classList.toggle('cover-gallery-active', !!_coverGallery);
    if (_coverGallery) {
        _showCoverGalleryItem();
    } else {
        image.src = imageUrl;
        image.alt = title || 'Couverture';
        if (caption) caption.textContent = title || '';
    }
    modal.classList.add('active');
}

function closeCoverModal() {
    const modal = document.getElementById('cover-image-modal');
    const image = document.getElementById('cover-image-modal-image');
    if (!modal) return;
    modal.classList.remove('active', 'cover-gallery-active');
    _coverGallery = null;
    if (image) image.removeAttribute('src');
}

// Boutons d'action rapide (Chercher/Éditer), réutilisés par les vues aperçu et tableau -
// Supprimer n'est plus une icône séparée ici, c'est une tuile du menu "⚙️ Éditer" (voir
// openSeriesEditModal) comme le reste des actions de gestion d'une série. Le bouton EBDZ
// qui existait avant Éditer a été retiré pour la même raison que le bouton Komga avant
// lui: son résultat s'écrivait dans un conteneur toujours display:none (voir
// buildHiddenStatusAnchorsHtml), jamais affiché nulle part dans la grille (le matching en
// masse reste possible via "EBDZ (tout)"/"Matcher toutes les séries avec Komga" ailleurs).
function buildQuickActionsHtml(s, btnClass) {
    return `
        <button class="${btnClass}" onclick="event.stopPropagation(); searchSeriesInSearchTab(${s.id})"
                title="Rechercher cette série dans l'onglet Recherche" aria-label="Rechercher cette série dans l'onglet Recherche">${svgIcon('search')}</button>
        <button class="${btnClass}" onclick="event.stopPropagation(); runSeriesAutoAcquire(${s.id}, {seriesTitle: '${escapeForAttribute(s.title)}', buttonEl: this})"
                title="Rechercher automatiquement et télécharger les albums manquants" aria-label="Rechercher automatiquement et télécharger les albums manquants">${svgIcon('radar')}</button>
        <button class="${btnClass}" onclick="event.stopPropagation(); openSeriesEditModal(${s.id})"
                title="Éditer cette série" aria-label="Éditer cette série">${svgIcon('settings')}</button>
    `;
}

// Ancres cachées ciblées par checkEbdzVolumes/checkKomgaMetadata (context 'card'):
// on ne montre plus le détail complet dans la grille (uniquement dans la page de
// détail), mais ces fonctions ont besoin d'un conteneur existant pour s'exécuter
function buildHiddenStatusAnchorsHtml(s) {
    return `
        <div id="ebdz-status-card-${s.id}" style="display: none;"></div>
        <div id="komga-status-card-${s.id}" style="display: none;"></div>
    `;
}

// Détail des albums possédés d'une série, par catégorie (tomes, intégrales, HS,
// épisodes et spéciaux), à partir des compteurs renvoyés par l'API bibliothèque.
function buildVolumeCountLabel(s) {
    const parts = [];
    const add = (count, singular, plural = singular + 's') => {
        if (Number(count) > 0) parts.push(`${count} ${Number(count) > 1 ? plural : singular}`);
    };
    add(s.owned_tomes, 'tome');
    add(s.owned_integrals, 'intégrale');
    add(s.owned_hs, 'hors-série');
    add(s.owned_episodes, 'épisode');
    add(s.owned_specials, 'spécial');
    return parts.length ? parts.join(' · ') : '0 album';
}

// ===== « Continuer la lecture » (comme le « Keep reading » de Komga) =====
// Albums commencés, du plus récemment lu au plus ancien (GET /api/komga/keep-reading) ; un
// clic ouvre le lecteur à la page atteinte. Le bouton relit tout de suite l'avancement dans
// Komga et rattache les tomes qui ne l'étaient pas (POST /api/komga/read-progress/sync).
async function loadKeepReading() {
    const section = document.getElementById('keep-reading-section');
    if (!section) return;
    let data;
    try {
        data = await (await fetch(`/api/komga/keep-reading?library_id=${libraryId}`)).json();
    } catch (error) {
        return;
    }
    if (!data || !data.success || !data.enabled) { section.hidden = true; return; }
    const items = data.items || [];
    const cards = items.map(item => {
        const pages = item.pages_count;
        const percent = pages ? Math.min(100, Math.round(100 * item.page / pages)) : 0;
        const cover = item.cover_path
            ? `<img src="/${escapeHtml(item.cover_path)}" alt="" loading="lazy">`
            : '<span class="keep-reading-cover-placeholder">📖</span>';
        return `
            <button type="button" class="keep-reading-card" onclick="openComicReader(${item.volume_id})"
                    title="Reprendre ${escapeHtml(item.series_title)} - ${escapeHtml(item.label)} à la page ${item.page}">
                <span class="keep-reading-cover">${cover}<span class="keep-reading-progress"><span style="width:${percent}%"></span></span></span>
                <span class="keep-reading-title">${escapeHtml(item.series_title)}</span>
                <span class="keep-reading-meta">${escapeHtml(item.label)}</span>
            </button>`;
    }).join('');
    section.innerHTML = `
        <div class="keep-reading-header">
            <h3><button type="button" class="keep-reading-toggle" onclick="toggleKeepReading()" aria-expanded="${!_isKeepReadingCollapsed()}" aria-controls="keep-reading-body">${svgIcon('chevron-down')}<span>Continuer la lecture</span>${items.length ? `<span class="keep-reading-count">${items.length}</span>` : ''}</button></h3>
            ${data.mode === 'local' ? '' /* pas de compte Komga relié : avancement gardé par Bullarr, rien à synchroniser */
                : `<button type="button" class="toolbar-btn keep-reading-sync" onclick="syncKomgaReading(this)" title="Relire l'avancement de lecture dans Komga">${svgIcon('refresh-cw')} Synchroniser avec Komga</button>`}
            <span class="keep-reading-status" id="keep-reading-status"></span>
        </div>
        <div class="keep-reading-body" id="keep-reading-body">${items.length
            ? `<div class="keep-reading-row">${cards}</div>`
            : '<p class="keep-reading-empty">Aucun album en cours de lecture.</p>'}</div>`;
    section.classList.toggle('keep-reading-collapsed', _isKeepReadingCollapsed());
    section.hidden = false;
}

// Rangée repliable ; l'état est gardé dans le navigateur (comme les groupes de tomes).
function _isKeepReadingCollapsed() {
    try { return localStorage.getItem('keepReadingCollapsed') === 'true'; } catch (e) { return false; }
}

function toggleKeepReading() {
    const collapsed = !_isKeepReadingCollapsed();
    try { localStorage.setItem('keepReadingCollapsed', String(collapsed)); } catch (e) { /* ignore */ }
    const section = document.getElementById('keep-reading-section');
    if (!section) return;
    section.classList.toggle('keep-reading-collapsed', collapsed);
    const toggle = section.querySelector('.keep-reading-toggle');
    if (toggle) toggle.setAttribute('aria-expanded', String(!collapsed));
}

async function syncKomgaReading(button) {
    button.disabled = true;
    const status = () => document.getElementById('keep-reading-status');
    status().textContent = 'Synchronisation…';
    try {
        const response = await fetch('/api/komga/read-progress/sync', { method: 'POST' });
        const data = await response.json();
        if (!data.success) throw new Error(data.error || `HTTP ${response.status}`);
        if (data.local) { status().textContent = ''; await loadKeepReading(); return; }
        await loadLibraryData();
        await loadKeepReading();
        const plural = (n, word) => `${n} ${word}${n > 1 ? 's' : ''}`;
        let message = `Komga : ${plural(data.read, 'album')} lu${data.read > 1 ? 's' : ''}, ${data.reading} en cours. `
            + `${plural(data.linked_volumes, 'tome')} rattaché${data.linked_volumes > 1 ? 's' : ''} à Komga`
            + (data.relinked ? ` (dont ${data.relinked} à l'instant)` : '')
            + `, ${data.volumes_with_progress} avec un avancement.`;
        if (!data.linked_volumes) message += ' Aucun tome rattaché : matchez vos séries sur Komga (fiche série → Éditer manuellement → Komga).';
        status().textContent = message;
    } catch (error) {
        status().textContent = '❌ ' + error.message;
    } finally {
        button.disabled = false;
    }
}

// Après une lecture dans le lecteur intégré : la rangée reflète la page atteinte.
document.addEventListener('comic-reader-closed', () => {
    if (document.getElementById('keep-reading-section')) loadKeepReading();
});

// Avancement de lecture lu dans Komga (voir blueprints/komga/read_progress.py) : tomes
// possédés rattachés à Komga, lus et en cours. null si la série n'a aucun tome rattaché.
function komgaReadingInfo(s) {
    const total = Number(s.komga_book_count) || 0;
    if (!total) return null;
    const read = Number(s.komga_read_count) || 0;
    const reading = Number(s.komga_reading_count) || 0;
    // Pages lues des tomes commencés comprises (komga_read_units) ; tomes finis seuls sinon.
    const units = s.komga_read_units != null ? Number(s.komga_read_units) || 0 : read;
    return { total, read, reading, started: read + reading > 0, percent: Math.min(100, Math.round(100 * units / total)) };
}

function _seriesReadLabel(s) {
    const info = komgaReadingInfo(s);
    if (!info || !info.started) return 'Non lu';
    return info.read >= info.total ? 'Lu' : 'En cours';
}

function komgaReadingLabel(info) {
    if (!info) return '';
    return `${info.read}/${info.total} lu${info.read > 1 ? 's' : ''}` + (info.reading ? ` · ${info.reading} en cours` : '');
}

function buildPosterReadingHtml(s) {
    const info = komgaReadingInfo(s);
    if (!info || !info.started) return '';
    return `<div class="poster-read-progress" title="Lecture (Komga) : ${escapeHtml(komgaReadingLabel(info))}"><span style="width:${info.percent}%"></span></div>`;
}

// Pastille en haut à gauche de l'affiche : statut de publication (En cours / Finie / One-shot).
function buildPosterStatusBadgeHtml(s) {
    const raw = (s.bedetheque_status || '').toLowerCase();
    if (raw.includes('en cours')) {
        return `<span class="poster-status-badge poster-status-ongoing" title="${escapeHtml(s.bedetheque_status)}"><span class="poster-status-dot"></span>En cours</span>`;
    }
    if (raw.includes('pause')) {
        return `<span class="poster-status-badge poster-status-hiatus" title="${escapeHtml(s.bedetheque_status)}"><span class="poster-status-dot"></span>En pause</span>`;
    }
    if (raw.includes('abandon')) {
        return `<span class="poster-status-badge poster-status-dropped" title="${escapeHtml(s.bedetheque_status)}"><span class="poster-status-dot"></span>Abandonnée</span>`;
    }
    if (raw.includes('fini') || raw.includes('termin') || s.manual_complete_override) {
        return `<span class="poster-status-badge poster-status-finished" title="${escapeHtml(s.bedetheque_status || 'Série finie')}"><span class="poster-status-dot"></span>Finie</span>`;
    }
    if (s.is_oneshot) {
        return `<span class="poster-status-badge poster-status-finished" title="One-shot"><span class="poster-status-dot"></span>One-shot</span>`;
    }
    return '';
}

// Pastille en bas à droite de l'affiche : ratio possédés / parus (ex. 4 / 8).
function buildPosterBadgeHtml(s) {
    const info = komgaReadingInfo(s);
    const allRead = !!(info && info.read >= info.total);
    const tomes = Number(s.owned_tomes) || 0;
    const ownedTotal = tomes + ['owned_integrals', 'owned_hs', 'owned_episodes', 'owned_specials']
        .reduce((sum, key) => sum + (Number(s[key]) || 0), 0);
    const published = Number(s.bedetheque_total_volumes) || 0;
    const ownedForRatio = tomes > 0 ? tomes : ownedTotal;

    let label;
    if (published > 0) {
        label = `${ownedForRatio} / ${published}`;
    } else if (s.is_oneshot) {
        label = `${ownedTotal > 0 ? 1 : 0} / 1`;
    } else {
        label = `${ownedTotal}`;
    }

    const cls = allRead ? 'poster-badge poster-badge-read'
        : (!ownedTotal ? 'poster-badge poster-badge-empty' : 'poster-badge');
    const title = allRead
        ? `Tout est lu (Komga) · ${buildVolumeCountLabel(s)}`
        : buildVolumeCountLabel(s);
    return `<span class="${cls}" title="${escapeHtml(title)}">${allRead ? '✓ ' : ''}${label}</span>`;
}

// Construit l'affiche (poster) d'une série : pastille En cours/Finie en haut à gauche,
// ratio possédés/parus en bas à droite, titre et nombre de volumes sous la couverture.
function buildPosterCardHtml(s) {
    const imageHtml = buildCoverHtml(s, 'poster-image', 'poster-placeholder');
    const selected = selectedSeriesIds.has(s.id);
    const tomes = Number(s.owned_tomes) || 0;
    const ownedTotal = tomes + ['owned_integrals', 'owned_hs', 'owned_episodes', 'owned_specials']
        .reduce((sum, key) => sum + (Number(s[key]) || 0), 0);
    const komga = komgaReadingInfo(s);
    const metaParts = [`${ownedTotal} ${pluralize(ownedTotal, 'volume')}`];
    if (komga?.started) metaParts.push(komgaReadingLabel(komga));

    return `
    <div class="poster-card${selected ? ' is-selected' : ''}" data-series-id="${s.id}" onclick="onPosterCardClick(event, ${s.id})">
        <div class="poster-image-wrapper">
            ${imageHtml}
            ${buildPosterStatusBadgeHtml(s)}
            <a class="poster-link" href="/series/${s.id}" title="${escapeHtml(s.title)}" aria-label="Ouvrir ${escapeHtml(s.title)}" onclick="event.stopPropagation()"></a>
            <label class="poster-select" onclick="event.stopPropagation()" title="Sélectionner">
                <input type="checkbox" class="series-select-checkbox" data-series-id="${s.id}" ${selected ? 'checked' : ''} onchange="toggleSeriesSelection(${s.id}, this.checked)" aria-label="Sélectionner ${escapeHtml(s.title)}">
                <span class="poster-select-box" aria-hidden="true">${svgIcon('check')}</span>
            </label>
            <div class="poster-actions">
                <button class="poster-action-btn" onclick="event.stopPropagation(); searchSeriesInSearchTab(${s.id})"
                        title="Rechercher cette série dans l'onglet Recherche" aria-label="Rechercher cette série dans l'onglet Recherche">${svgIcon('search')}</button>
                <button class="poster-action-btn" onclick="event.stopPropagation(); openSeriesEditModal(${s.id})"
                        title="Éditer: renommer, matcher EBDZ, matcher Komga" aria-label="Éditer: renommer, matcher EBDZ, matcher Komga">${svgIcon('settings')}</button>
            </div>
            <div class="poster-corner">${seriesListIconsHtml(s)}${buildPosterBadgeHtml(s)}</div>
            ${buildPosterReadingHtml(s)}
        </div>
        <div class="poster-footer">
            <div class="poster-footer-title" title="${escapeHtml(s.title)}">${escapeHtml(s.title)}</div>
            <div class="poster-footer-meta">${escapeHtml(metaParts.join(' · '))}</div>
        </div>
        ${buildHiddenStatusAnchorsHtml(s)}
    </div>
    `;
}

// Construit une ligne "aperçu" (façon vue Overview de Radarr): couverture moyenne
// + titre/badges/infos à côté + actions à droite
function buildOverviewRowHtml(s) {
    // Statut en texte simple sans couleur (même classification que le badge coloré de la
    // vue affiches et le texte de la vue tableau, voir _seriesBadgeInfo) - demandé
    // explicitement: garder Terminé/En cours/Incomplet/Manquant mais sans le fond coloré.
    // Matching EBDZ/Komga et Dernier scan retirés de cette vue (demandé explicitement).
    const statusInfo = _seriesBadgeInfo(s);
    const imageHtml = buildCoverHtml(s, 'cover-thumb-overview', 'cover-thumb-overview poster-placeholder-mini');
    const volumeLabel = buildVolumeCountLabel(s);
    const summary = s.local_summary || '';

    return `
    <div class="overview-row" data-series-id="${s.id}" onclick="viewSeries(${s.id})">
        <input type="checkbox" class="series-select-checkbox" data-series-id="${s.id}" ${selectedSeriesIds.has(s.id) ? 'checked' : ''} onclick="event.stopPropagation()" onchange="toggleSeriesSelection(${s.id}, this.checked)" style="width:18px; height:18px; cursor:pointer; flex-shrink:0;" title="Sélectionner" aria-label="Sélectionner ${escapeHtml(s.title)}">
        ${imageHtml}
        <div class="overview-info">
            <div class="overview-title"><a class="series-title-link" href="/series/${s.id}" onclick="event.stopPropagation()">${escapeHtml(s.title)}</a>${seriesListIconsHtml(s)}</div>
            ${summary ? `<p class="overview-summary">${escapeHtml(summary)}</p>` : ''}
            <div class="overview-tags">
                ${bedethequeOriginHtml(s.bedetheque_origin)}
                ${statusInfo ? `<span class="overview-tag">${svgIcon(statusInfo.icon)} ${escapeHtml(statusInfo.label)}</span>` : ''}
                <span class="overview-tag">${svgIcon('book-open')} ${volumeLabel}</span>
                ${komgaReadingInfo(s)?.started ? `<span class="overview-tag overview-tag-reading" title="Avancement de lecture (Komga)">✓ ${escapeHtml(komgaReadingLabel(komgaReadingInfo(s)))}</span>` : ''}
                ${s.to_read_later ? `<span class="overview-tag overview-tag-read-later">${svgIcon('bookmark')} À lire</span>` : ''}
                ${s.is_favorite ? `<span class="overview-tag overview-tag-favorite">${svgIcon('heart')} Favori</span>` : ''}
                ${seriesLowDefBadgeHtml(s)}
                ${overviewUserTagsHtml(s.tags)}
            </div>
        </div>
        <div class="overview-actions">${buildQuickActionsHtml(s, 'poster-action-btn poster-action-btn-light')}</div>
        ${buildHiddenStatusAnchorsHtml(s)}
    </div>
    `;
}

// Colonnes optionnelles de la vue tableau, désactivées par défaut (masquées tant que
// l'utilisateur ne les active pas via le bouton "⚙️ Colonnes"), persistées dans
// localStorage comme seriesViewMode - render(s) produit le contenu d'une <td>, à partir
// d'une série de seriesData. filterType: 'select' (par défaut, voir _tableFilterColumns)
// propose la liste des valeurs distinctes réellement présentes plutôt qu'un texte libre -
// 'text' pour les colonnes à forte cardinalité (chemin, résumé, nombre de tomes manquants)
// où une liste déroulante serait juste aussi longue qu'inutilisable qu'un champ texte.
//
// Année/Genre ne sont plus ici: colonnes par défaut désormais (voir buildTableRowHtml/
// buildSeriesTableHtml). Matching/Résumé/Dernier scan étaient par défaut avant et sont
// passées ici en optionnelles pour alléger la vue par défaut (Titre/Tomes/Statut/Année/
// Genre/Actions demandés explicitement) - l'ancienne colonne "Matching" combinée
// (icônes EBDZ+Komga, buildPosterMiniBadgesHtml) est remplacée par les deux colonnes
// dédiées ebdzMatch/komgaMatch déjà existantes plutôt que dupliquée ici: son rendu HTML
// (pas du texte brut) ne peut pas passer par escapeHtml comme les autres colonnes
// optionnelles.
// Colonnes "Matching EBDZ/Komga" ("l'emoticon avec le oui et non. trop coloré trouve
// quelque chose de plus moderne") - remplace les émoji ✅/❌ (glyphes couleur pleine sur
// la plupart des rendus) par ✓/✗, dont le rendu reste monochrome (hérite la couleur du
// texte). Texte brut volontairement (pas de <span>/icône Lucide ici): ce render() passe
// par le même pipeline que toutes les colonnes optionnelles (buildTableRowHtml,
// _seriesTableSortValue...), qui applique escapeHtml() sur la valeur retournée - du HTML
// y ressortirait échappé tel quel, affiché comme du texte littéral au lieu d'être rendu.
function _matchStatusHtml(matched) {
    return matched ? '✓' : '✗';
}

const TABLE_OPTIONAL_COLUMNS = [
    { key: 'summary', label: 'Résumé', icon: '📝', header: 'Résumé', filterType: 'text', render: s => s.local_summary || '—' },
    // Dernier changement de la série (album importé ou remplacé, renommage, conversion...), pas la date d'un scan.
    { key: 'lastChange', label: 'Dernière update', icon: '🕓', header: 'Dernière update', filterType: 'text',
      render: s => parseDbUtcDate(s.last_changed_at)?.toLocaleDateString('fr-FR', { timeZone: BULLARR_DISPLAY_TZ }) ?? '—' },
    { key: 'addedAt', label: "Date d'ajout", icon: '➕', header: "Date d'ajout", filterType: 'text',
      render: s => parseDbUtcDate(s.added_at)?.toLocaleDateString('fr-FR', { timeZone: BULLARR_DISPLAY_TZ }) ?? '—' },
    // multi: true - "Humour, Jeunesse" est 2 valeurs (ComicInfo.xml multi-auteurs/genres),
    // pas une seule chaîne combinée (voir _tableFilterColumns/splitMultiValue).
    { key: 'author', label: 'Auteur', icon: '✍️', header: 'Auteur', render: s => s.local_author || '—', multi: true },
    { key: 'oneshot', label: 'One-Shot', icon: '🔸', header: 'One-Shot', render: s => s.is_oneshot ? 'Oui' : 'Non' },
    { key: 'publisher', label: 'Éditeur', icon: '🏢', header: 'Éditeur', render: s => s.bedetheque_editeurs || '—' },
    { key: 'universe', label: 'Univers', icon: '🌐', header: 'Univers', render: s => s.universe_name || '—' },
    { key: 'missing', label: 'Tomes manquants', icon: '❗', header: 'Manquants', filterType: 'text',
      render: s => (s.missing_volumes && s.missing_volumes.length) ? String(s.missing_volumes.length) : '0' },
    { key: 'ebdzMatch', label: 'Matching EBDZ', icon: '<img class="table-header-source-logo" src="/static/img/ebdz-logo.png" alt="EBDZ">', header: '<img class="table-header-source-logo" src="/static/img/ebdz-logo.png" alt="EBDZ"> EBDZ', render: s => _matchStatusHtml(s.ebdz_match_status === 'matched') },
    // Avancement de lecture Komga (tomes possédés rattachés) : « 3/12 lus · 1 en cours ».
    { key: 'reading', label: 'Lecture (Komga)', icon: '<img class="table-header-source-logo" src="/static/img/komga-logo.svg" alt="Komga">', header: 'Lecture', filterType: 'text',
      render: s => komgaReadingLabel(komgaReadingInfo(s)) || '—' },
    { key: 'komgaMatch', label: 'Matching Komga', icon: '<img class="table-header-source-logo" src="/static/img/komga-logo.svg" alt="Komga">', header: '<img class="table-header-source-logo" src="/static/img/komga-logo.svg" alt="Komga"> Komga', render: s => _matchStatusHtml(s.komga_match_status === 'matched') },
    // Popularité : somme des votes Bédéthèque de tous les tomes (clic sur l'en-tête pour trier).
    { key: 'votes', label: 'Votes', icon: '⭐', header: 'Votes', filterType: 'text',
      render: s => s.total_votes ? Number(s.total_votes).toLocaleString('fr-FR') : '—' },
    { key: 'path', label: 'Chemin', icon: '📁', header: 'Chemin', filterType: 'text', render: s => s.path || '—' },
    { key: 'tags', label: 'Tags', icon: '🏷️', header: 'Tags', filterType: 'text', render: s => (s.tags || []).join(', ') || '—' },
    { key: 'quality', label: 'Qualité', icon: '🖼️', header: 'Qualité', render: s => _seriesQualityLabel(s) }
];

const TABLE_FIXED_COLUMNS = [
    { key: 'title', label: 'Titre', icon: '🔤' },
    { key: 'volumes', label: 'Tomes', icon: '📚' },
    { key: 'status', label: 'Statut', icon: '📌' },
    { key: 'year', label: 'Année', icon: '📅' },
    { key: 'genre', label: 'Genre', icon: '🏷️' },
    { key: 'type', label: 'Type', icon: '🌍' },
];

function _availableTableOptionalColumns() {
    return TABLE_OPTIONAL_COLUMNS.filter(col => {
        if (col.key === 'ebdzMatch') return enabledIntegrations.ebdz;
        if (col.key === 'komgaMatch' || col.key === 'reading') return enabledIntegrations.komga;
        return true;
    });
}

let visibleTableColumns = new Set(JSON.parse(localStorage.getItem('tableVisibleColumns') || '[]'));
let hiddenTableColumns = new Set(JSON.parse(localStorage.getItem('tableHiddenColumns') || '[]'));

function _isTableColumnVisible(key) {
    // Le titre et les actions structurent toujours la ligne; seules les autres
    // colonnes de données sont masquables depuis le menu.
    if (key === 'title') return true;
    return TABLE_FIXED_COLUMNS.some(col => col.key === key)
        ? !hiddenTableColumns.has(key)
        : visibleTableColumns.has(key);
}

function toggleTableColumn(key) {
    if (key === 'title') return;
    if (TABLE_FIXED_COLUMNS.some(col => col.key === key)) {
        if (hiddenTableColumns.has(key)) hiddenTableColumns.delete(key);
        else hiddenTableColumns.add(key);
        localStorage.setItem('tableHiddenColumns', JSON.stringify([...hiddenTableColumns]));
    } else {
        if (visibleTableColumns.has(key)) visibleTableColumns.delete(key);
        else visibleTableColumns.add(key);
        localStorage.setItem('tableVisibleColumns', JSON.stringify([...visibleTableColumns]));
    }
    renderTableColumnsMenu();
    filterSeries();
}

// ===== Panneau « Affichage » du tableau : densité, préréglages, colonnes =====
const TABLE_DENSITIES = [['compact', 'Compacte'], ['comfortable', 'Confortable'], ['roomy', 'Aérée']];
// hidden : colonnes de base masquées ; visible : colonnes facultatives affichées.
const TABLE_BUILTIN_PRESETS = [
    { name: 'Par défaut', hidden: [], visible: [] },
    { name: 'Compact', hidden: ['year', 'genre', 'type'], visible: [] },
    { name: 'Métadonnées', hidden: [], visible: ['author', 'publisher', 'oneshot', 'universe', 'tags'] },
    { name: 'Suivi', hidden: ['genre', 'type'], visible: ['missing', 'lastChange', 'reading', 'votes'] },
];

function _tableDensity() {
    try {
        const value = localStorage.getItem('tableDensity');
        return TABLE_DENSITIES.some(([key]) => key === value) ? value : 'comfortable';
    } catch (e) {
        return 'comfortable';
    }
}

function applyTableDensity() {
    if (document.body) document.body.dataset.tableDensity = _tableDensity();
}

function setTableDensity(density) {
    try { localStorage.setItem('tableDensity', density); } catch (e) { /* stockage indisponible */ }
    applyTableDensity();
    renderTableColumnsMenu();
}

function _customTablePresets() {
    try {
        const presets = JSON.parse(localStorage.getItem('tablePresets') || '[]');
        return Array.isArray(presets) ? presets.filter(p => p && p.name) : [];
    } catch (e) {
        return [];
    }
}

function _storeCustomTablePresets(presets) {
    try { localStorage.setItem('tablePresets', JSON.stringify(presets)); } catch (e) { /* stockage indisponible */ }
}

function _setTableColumnsState(hidden, visible) {
    hiddenTableColumns = new Set(hidden || []);
    visibleTableColumns = new Set(visible || []);
    localStorage.setItem('tableHiddenColumns', JSON.stringify([...hiddenTableColumns]));
    localStorage.setItem('tableVisibleColumns', JSON.stringify([...visibleTableColumns]));
    renderTableColumnsMenu();
    filterSeries();
}

function _sameKeys(set, list) {
    const other = new Set(list || []);
    return set.size === other.size && [...set].every(key => other.has(key));
}

function _tablePresetIsActive(preset) {
    return _sameKeys(hiddenTableColumns, preset.hidden) && _sameKeys(visibleTableColumns, preset.visible)
        && (!preset.density || preset.density === _tableDensity());
}

function applyTablePreset(kind, index) {
    const preset = kind === 'builtin' ? TABLE_BUILTIN_PRESETS[index] : _customTablePresets()[index];
    if (!preset) return;
    if (preset.density) {
        try { localStorage.setItem('tableDensity', preset.density); } catch (e) { /* stockage indisponible */ }
        applyTableDensity();
    }
    _setTableColumnsState(preset.hidden, preset.visible);
}

function saveTablePreset() {
    const input = document.getElementById('table-preset-name');
    const name = (input && input.value || '').trim().slice(0, 40);
    if (!name) {
        if (input) input.focus();
        return;
    }
    const presets = _customTablePresets().filter(p => p.name !== name);
    presets.push({ name, hidden: [...hiddenTableColumns], visible: [...visibleTableColumns], density: _tableDensity() });
    _storeCustomTablePresets(presets);
    renderTableColumnsMenu();
}

function deleteTablePreset(index) {
    const presets = _customTablePresets();
    presets.splice(index, 1);
    _storeCustomTablePresets(presets);
    renderTableColumnsMenu();
}

function resetTableDisplay() {
    try { localStorage.removeItem('tableDensity'); } catch (e) { /* stockage indisponible */ }
    applyTableDensity();
    _setTableColumnsState([], []);
}

function renderTableColumnsMenu() {
    const menu = document.getElementById('table-columns-menu');
    if (!menu) return;
    applyTableDensity();
    const density = _tableDensity();
    const columns = [...TABLE_FIXED_COLUMNS, ..._availableTableOptionalColumns()]
        .filter(col => col.key !== 'title');
    const presetRow = (preset, kind, index) => `
        <div class="table-display-preset${_tablePresetIsActive(preset) ? ' active' : ''}">
            <button type="button" class="table-display-preset-name" onclick="applyTablePreset('${kind}', ${index})">${escapeHtml(preset.name)}</button>
            ${kind === 'builtin'
                ? '<span class="table-display-preset-tag">Intégré</span>'
                : `<button type="button" class="table-display-preset-delete" onclick="deleteTablePreset(${index})" title="Supprimer ce préréglage" aria-label="Supprimer ${escapeHtml(preset.name)}">×</button>`}
        </div>`;
    menu.innerHTML = `
        <div class="table-display-title">Affichage</div>
        <div class="table-display-heading">
            <span>Colonnes</span>
            <button type="button" class="table-display-reset" onclick="resetTableDisplay()" title="Densité confortable et colonnes par défaut">↺ Réinitialiser</button>
        </div>
        <div class="table-display-card">
            <div class="table-display-card-title">Densité du tableau</div>
            <div class="table-display-segment">
                ${TABLE_DENSITIES.map(([key, label]) => `<button type="button" class="${key === density ? 'active' : ''}" aria-pressed="${key === density}" onclick="setTableDensity('${key}')">${label}</button>`).join('')}
            </div>
        </div>
        <div class="table-display-card">
            <div class="table-display-card-title">Préréglages</div>
            ${TABLE_BUILTIN_PRESETS.map((preset, index) => presetRow(preset, 'builtin', index)).join('')}
            ${_customTablePresets().map((preset, index) => presetRow(preset, 'custom', index)).join('')}
            <form class="table-display-save" onsubmit="event.preventDefault(); saveTablePreset();">
                <input type="text" id="table-preset-name" maxlength="40" placeholder="Nom du préréglage actuel" autocomplete="off">
                <button type="submit">Enregistrer</button>
            </form>
        </div>
        <div class="table-display-card table-display-columns">
            <label class="table-display-check"><input type="checkbox" checked disabled><span>Titre</span><span class="table-display-badge">Toujours affiché</span></label>
            ${columns.map(col => `<label class="table-display-check"><input type="checkbox"${_isTableColumnVisible(col.key) ? ' checked' : ''} onchange="toggleTableColumn('${col.key}')"><span>${escapeHtml(col.label)}</span></label>`).join('')}
        </div>`;
}

document.addEventListener('DOMContentLoaded', applyTableDensity);

// Tags de l'utilisateur dans la vue Aperçu : « #tag » discrets, distincts des puces
// d'information (statut, tomes) ; au-delà de OVERVIEW_MAX_TAGS, une puce « +N ».
const OVERVIEW_MAX_TAGS = 8;
function overviewUserTagsHtml(tags) {
    const list = tags || [];
    if (!list.length) return '';
    const shown = list.slice(0, OVERVIEW_MAX_TAGS);
    const rest = list.slice(OVERVIEW_MAX_TAGS);
    const more = rest.length
        ? `<span class="overview-user-tag overview-user-tag-more" data-tooltip="${escapeHtml(rest.join(', '))}">+${rest.length}</span>`
        : '';
    return `<span class="overview-user-tags">${shown.map(tag =>
        `<a class="overview-user-tag overview-user-tag-link" href="?tag=${encodeURIComponent(tag)}" onclick="return openTagFilter('${escapeForAttribute(tag)}', event)" data-tooltip="Voir les séries avec ce tag"><span class="overview-user-tag-hash">#</span>${escapeHtml(tag)}</a>`).join('')}${more}</span>`;
}

// « fais que les tags soient cliquables » : sur la page bibliothèque, filtre sur place ;
// ailleurs (fiche série), ouvre la bibliothèque de la série filtrée sur ce tag.
function openTagFilter(tag, event, libId = null) {
    return _openLibraryFilter('tag', tag, event, libId);
}

// « ajoute un lien dans les genres de la même façon » : même principe, filtre Genre.
function openGenreFilter(genre, event, libId = null) {
    return _openLibraryFilter('genre', genre, event, libId);
}

function _openLibraryFilter(kind, value, event, libId = null) {
    if (event) event.stopPropagation();
    if (typeof applyTagFilterInPlace === 'function' && typeof activeFilters !== 'undefined'
            && document.getElementById('series-sort-section') && !libId) {
        if (event) event.preventDefault();
        applyFilterInPlace(kind, value);
        return false;
    }
    // La fiche série (/api/series/<id>) donne la bibliothèque dans library.id, pas library_id.
    const target = libId ?? currentSeriesDetail?.library?.id ?? currentSeriesDetail?.library_id;
    if (target == null) return true;
    if (event) event.preventDefault();
    window.location.href = `/library/${target}?${kind}=${encodeURIComponent(value)}`;
    return false;
}

// Liens « genre » : « Aventure, Histoire » -> un lien par genre.
function genreLinksHtml(genreText, libId = null) {
    return splitMultiValue(genreText).map(g =>
        `<a class="series-genre-link" href="#" onclick="return openGenreFilter('${escapeForAttribute(g)}', event, ${libId ?? 'null'})" data-tooltip="Voir les séries de ce genre">${escapeHtml(g)}</a>`
    ).join(', ');
}

// Icônes des listes personnelles, affichées à côté du titre quand la série y figure
function seriesListIconsHtml(s) {
    const readLater = s.to_read_later ? `<span class="series-list-icon series-list-icon-read-later" data-tooltip="À lire plus tard : cette série est dans ta liste à lire" aria-label="À lire plus tard">${svgIcon('bookmark')}</span>` : '';
    const favorite = s.is_favorite ? `<span class="series-list-icon series-list-icon-favorite" data-tooltip="Favori : cette série est dans tes favoris" aria-label="Favori">${svgIcon('heart')}</span>` : '';
    return readLater || favorite ? `<span class="series-list-icons">${readLater}${favorite}</span>` : '';
}

// Cellule Titre du tableau : au survol, la couverture de la série s'affiche en vignette
// (voir _bindSeriesCoverPreview). Sans couverture, on garde l'infobulle texte habituelle.
function _seriesTableTitleCellHtml(s) {
    const coverPath = pickPosterCoverPath(s);
    const hint = coverPath ? `data-cover="${escapeHtml('/' + coverPath)}"` : `data-tooltip="${escapeHtml(s.title)}"`;
    return `<td class="series-table-title" ${hint} data-cover-title="${escapeHtml(s.title)}"><a class="series-title-link" href="/series/${s.id}" onclick="event.stopPropagation()">${escapeHtml(s.title)}</a>${seriesListIconsHtml(s)}</td>`;
}

let _seriesCoverPreviewEl = null;
let _seriesCoverPreviewTimer = null;

function _hideSeriesCoverPreview() {
    clearTimeout(_seriesCoverPreviewTimer);
    if (_seriesCoverPreviewEl) _seriesCoverPreviewEl.classList.remove('visible');
}

function _showSeriesCoverPreview(cell, event) {
    if (!_seriesCoverPreviewEl) {
        _seriesCoverPreviewEl = document.createElement('div');
        _seriesCoverPreviewEl.className = 'series-cover-preview';
        _seriesCoverPreviewEl.setAttribute('aria-hidden', 'true');
        _seriesCoverPreviewEl.innerHTML = '<img alt=""><div class="series-cover-preview-title"></div>';
        document.body.appendChild(_seriesCoverPreviewEl);
    }
    const box = _seriesCoverPreviewEl;
    const image = box.querySelector('img');
    if (image.getAttribute('src') !== cell.dataset.cover) image.setAttribute('src', cell.dataset.cover);
    box.querySelector('.series-cover-preview-title').textContent = cell.dataset.coverTitle || '';
    box.classList.add('visible');
    _positionSeriesCoverPreview(event);
}

function _positionSeriesCoverPreview(event) {
    const box = _seriesCoverPreviewEl;
    if (!box) return;
    const margin = 16;
    const width = box.offsetWidth;
    const height = box.offsetHeight;
    // À droite du pointeur, ou à gauche s'il n'y a pas la place ; toujours dans l'écran.
    let left = event.clientX + margin;
    if (left + width > window.innerWidth - 8) left = Math.max(8, event.clientX - margin - width);
    let top = event.clientY - height / 2;
    top = Math.min(Math.max(8, top), Math.max(8, window.innerHeight - height - 8));
    box.style.left = `${left}px`;
    box.style.top = `${top}px`;
}

function _bindSeriesCoverPreview() {
    document.addEventListener('mouseover', event => {
        const cell = event.target.closest && event.target.closest('.series-table-title[data-cover], .volume-table-name[data-cover]');
        if (!cell) return;
        if (event.relatedTarget && cell.contains(event.relatedTarget)) return;
        clearTimeout(_seriesCoverPreviewTimer);
        // Court délai : pas de vignette qui clignote quand la souris traverse le tableau.
        _seriesCoverPreviewTimer = setTimeout(() => _showSeriesCoverPreview(cell, event), 150);
    });
    document.addEventListener('mousemove', event => {
        if (_seriesCoverPreviewEl && _seriesCoverPreviewEl.classList.contains('visible')) _positionSeriesCoverPreview(event);
    });
    document.addEventListener('mouseout', event => {
        const cell = event.target.closest && event.target.closest('.series-table-title[data-cover], .volume-table-name[data-cover]');
        if (!cell || (event.relatedTarget && cell.contains(event.relatedTarget))) return;
        _hideSeriesCoverPreview();
    });
    window.addEventListener('scroll', _hideSeriesCoverPreview, true);
}
_bindSeriesCoverPreview();

// Construit une ligne de la vue "tableau" (façon vue Table de Radarr). Colonnes par
// défaut: Titre/Tomes/Statut/Année/Genre/Actions - Statut en texte simple (pas d'icône,
// pas de couleur par statut, voir _seriesStatusLabel) plutôt que le badge coloré de la
// vue grille (calculateSeriesBadge), demandé explicitement pour rester sobre dans un
// tableau dense.
function buildTableRowHtml(s) {
    const statusLabel = _seriesStatusLabel(s);
    const volumeLabel = buildVolumeCountLabel(s);

    const optionalCellsHtml = _availableTableOptionalColumns()
        .filter(col => _isTableColumnVisible(col.key))
        .map(col => {
            const value = String(col.render(s));
            return `<td class="series-table-optional-cell" data-label="${escapeHtml(col.header)}" data-tooltip="${escapeHtml(value)}">${escapeHtml(value)}</td>`;
        }).join('');

    return `
    <tr class="series-table-row" data-series-id="${s.id}" onclick="viewSeries(${s.id})">
        <td class="volume-table-select-cell" onclick="event.stopPropagation()"><input type="checkbox" class="series-select-checkbox series-table-row-checkbox" data-series-id="${s.id}" ${selectedSeriesIds.has(s.id) ? 'checked' : ''} onchange="toggleSeriesSelection(${s.id}, this.checked)" aria-label="Sélectionner ${escapeHtml(s.title)}"></td>
        ${_isTableColumnVisible('title') ? _seriesTableTitleCellHtml(s) : ''}
        ${_isTableColumnVisible('volumes') ? `<td class="series-table-pill">${volumeLabel}</td>` : ''}
        ${_isTableColumnVisible('status') ? `<td class="series-table-pill">${escapeHtml(statusLabel)}</td>` : ''}
        ${_isTableColumnVisible('year') ? `<td class="series-table-pill">${escapeHtml(s.year || '—')}</td>` : ''}
        ${_isTableColumnVisible('genre') ? `<td class="series-table-pill">${seriesGenre(s) ? genreLinksHtml(seriesGenre(s)) : '—'}</td>` : ''}
        ${_isTableColumnVisible('type') ? `<td class="series-table-pill">${bedethequeOriginHtml(s.bedetheque_origin) || escapeHtml(bedethequeOriginLabel(s.bedetheque_origin))}</td>` : ''}
        ${optionalCellsHtml}
        <td class="series-table-actions" onclick="event.stopPropagation()"><div class="series-table-actions-inner">${buildQuickActionsHtml(s, 'poster-action-btn poster-action-btn-light')}</div></td>
        ${buildHiddenStatusAnchorsHtml(s)}
    </tr>
    `;
}

// Libellé simple ("Manquant"/"Terminé"/"Incomplet"/"En cours") pour filtrer/lister les
// valeurs distinctes de la colonne Statut (voir _tableFilterColumns), à partir de la
// même classification que calculateSeriesBadge/calculateSeriesBadgePlain.
function _seriesStatusLabel(s) {
    const info = _seriesBadgeInfo(s);
    return info ? info.label : '—';
}

// Une entrée par colonne filtrable de la vue tableau, dans le même ordre que les <td>
// produits par buildTableRowHtml (colonne Actions exclue, ce n'est pas une donnée) - sert
// à la fois à générer la ligne de filtres et à savoir sur quel <td> (par index) appliquer
// chaque filtre dans filterSeriesTableRows, sans dépendre du texte de l'en-tête.
//
// type 'select' (par défaut): liste déroulante des valeurs réellement présentes dans
// `series` pour cette colonne (getValue), plutôt qu'un champ texte libre - demandé
// explicitement, un champ libre oblige à deviner l'orthographe exacte d'un genre/auteur.
// type 'text': recherche par sous-chaîne, réservé aux colonnes à forte cardinalité
// (résumé, chemin...) où une liste déroulante serait aussi longue qu'inutilisable.
// "keep the scrolldown for all the entry in the table. for titre, genre, auteur, editeur
// I want the filter not the scrolldown" - TOUTES les colonnes gardent un filtre (aucune
// n'en est privée) - seul le TYPE de filtre change pour ces 4 colonnes précises: texte
// libre ("filter") plutôt que liste déroulante ("scrolldown") - à forte cardinalité
// (des dizaines/centaines de titres, auteurs ou éditeurs distincts), une liste déroulante
// y est bien moins pratique qu'un champ où taper directement. Comparé par label (voir
// header ci-dessous) plutôt que par clé de colonne: les 5 colonnes par défaut n'ont pas
// de clé propre dans ce fichier, seulement un libellé.
// Genre est revenu en liste déroulante (« dans bibliothèque genre devrait être un dropdown ») : peu
// de valeurs distinctes, découpées une à une quand une série en cumule plusieurs (multi: true).
const _TEXT_FILTER_TABLE_COLUMN_LABELS = new Set(['Titre', 'Auteur', 'Éditeur']);

function _tableFilterColumns(series) {
    const fixed = TABLE_FIXED_COLUMNS.filter(col => _isTableColumnVisible(col.key));
    const optional = _availableTableOptionalColumns().filter(col => _isTableColumnVisible(col.key));
    const fixedFilters = {
        title: { label: 'Titre', type: 'text' },
        volumes: { label: 'Tomes', type: 'text' },
        status: { label: 'Statut', type: 'select', getValue: _seriesStatusLabel },
        year: { label: 'Année', type: 'select', getValue: s => s.year || '—' },
        genre: { label: 'Genre', type: 'select', getValue: s => seriesGenre(s) || '—', multi: true },
        type: { label: 'Type', type: 'select', getValue: s => bedethequeOriginLabel(s.bedetheque_origin) },
    };
    const cols = [
        ...fixed.map(col => fixedFilters[col.key]),
        // multi: true - "certains sont avec des virgules et donc sont definis comme
        // humour, jeunesse. ca devrait etre 2 genres differents" - local_genre (comme
        // local_author) peut combiner plusieurs valeurs ComicInfo.xml dans une seule
        // chaîne ("Humour, Jeunesse"), même format multi-valeur que la section de filtre
        // Genre du menu principal (voir splitMultiValue/DYNAMIC_FILTER_SECTIONS). Liste déroulante
        // pour Genre (chaque genre listé une seule fois) ; Auteur et Éditeur restent en filtre
        // texte (voir _TEXT_FILTER_TABLE_COLUMN_LABELS).
        ...optional.map(col => ({
            label: col.header,
            type: col.filterType || 'select',
            getValue: col.render,
            multi: !!col.multi,
        })),
    ];
    for (const col of cols) {
        if (_TEXT_FILTER_TABLE_COLUMN_LABELS.has(col.label)) {
            col.type = 'text';
        } else if (col.type === 'select') {
            const rawValues = series.map(col.getValue);
            col.values = [...new Set(col.multi ? rawValues.flatMap(splitMultiValue) : rawValues)]
                .sort((a, b) => a.localeCompare(b, 'fr'));
        }
    }
    return cols;
}

// Filtre la vue tableau colonne par colonne (en plus des filtres globaux de la barre
// d'outils, qui reconstruisent seriesData/le tableau entier) - un simple masquage de
// lignes déjà rendues: correspondance exacte pour un filtre "select" (la valeur choisie
// est déjà exactement le texte affiché dans la cellule) - sauf colonne multi-valeur
// (Genre/Auteur, voir _tableFilterColumns/splitMultiValue): la cellule affiche encore le
// texte combiné ("Humour, Jeunesse"), la valeur choisie ("Humour") n'y correspond alors
// jamais mot pour mot, il faut la chercher parmi les valeurs découpées. Sous-chaîne
// insensible à la casse pour un filtre "text". Pas besoin de retoucher filterSeries()/
// activeFilters pour ça, la vue tableau est la seule à avoir un filtre par colonne.
// « si je filtre dans le tableau, ça doit rester dans les autres vues » : les filtres de
// colonnes (Auteur, Genre...) sont gardés ici, par clé de colonne, pour toute la session.
// Le tableau les applique en masquant ses lignes (pas de re-rendu pendant la frappe) ;
// les vues Affiches et Aperçu les appliquent aux données (filterSeries) et les rappellent
// dans une barre de puces au-dessus de la grille, avec ✕ pour les retirer.
const SERIES_COLUMN_FILTERS_KEY = 'seriesColumnFilters';
const seriesColumnFilters = new Map((() => {
    try { return Object.entries(JSON.parse(sessionStorage.getItem(SERIES_COLUMN_FILTERS_KEY) || '{}')); } catch (e) { return []; }
})());

function _saveSeriesColumnFilters() {
    try { sessionStorage.setItem(SERIES_COLUMN_FILTERS_KEY, JSON.stringify(Object.fromEntries(seriesColumnFilters))); } catch (e) { /* stockage indisponible */ }
}

function setSeriesColumnFilter(column, el) {
    const value = el.value.trim();
    if (value) seriesColumnFilters.set(column, value); else seriesColumnFilters.delete(column);
    _saveSeriesColumnFilters();
    _syncFilterControlActive(el);
    filterSeriesTableRows();
    _refreshSeriesTableFilterOptions();
}

// « ça devrait changer quand un filtre est changé » : chaque liste déroulante du tableau
// ne propose que les valeurs encore possibles avec les AUTRES filtres de colonnes (ex.
// Genre ne liste que les genres des séries de l'auteur choisi). La valeur choisie reste
// toujours dans sa propre liste.
let _seriesTableSource = [];

function _refreshSeriesTableFilterOptions() {
    const selects = document.querySelectorAll('.series-table-filter-select');
    if (!selects.length) return;
    const specs = _seriesColumnFilterSpecs();
    selects.forEach(select => {
        const column = select.id.replace('series-table-filter-', '');
        const spec = specs[column];
        if (!spec) return;
        const current = select.value;
        const raw = _seriesTableSource
            .filter(s => _seriesMatchesColumnFilters(s, specs, column))
            .map(s => String(spec.getValue(s) ?? '').trim());
        const values = [...new Set(spec.multi ? raw.flatMap(splitMultiValue) : raw)];
        if (current && !values.includes(current)) values.push(current);
        values.sort((a, b) => a.localeCompare(b, 'fr'));
        select.innerHTML = `<option value="">Tous</option>` + values
            .map(v => `<option value="${escapeHtml(v)}"${v === current ? ' selected' : ''}>${escapeHtml(v)}</option>`).join('');
    });
}

function clearSeriesColumnFilter(column) {
    if (column) seriesColumnFilters.delete(column); else seriesColumnFilters.clear();
    _saveSeriesColumnFilters();
    filterSeries();
}

// Même valeur que la cellule du tableau, par clé de colonne (voir buildTableRowHtml).
function _seriesColumnFilterSpecs() {
    const specs = {
        title: { label: 'Titre', type: 'text', getValue: s => s.title || '' },
        volumes: { label: 'Tomes', type: 'text', getValue: buildVolumeCountLabel },
        status: { label: 'Statut', type: 'select', getValue: _seriesStatusLabel },
        year: { label: 'Année', type: 'select', getValue: s => s.year || '—' },
        genre: { label: 'Genre', type: 'select', getValue: s => seriesGenre(s) || '—', multi: true },
        type: { label: 'Type', type: 'select', getValue: s => bedethequeOriginLabel(s.bedetheque_origin) },
    };
    for (const col of _availableTableOptionalColumns()) {
        specs[col.key] = {
            label: col.header,
            type: _TEXT_FILTER_TABLE_COLUMN_LABELS.has(col.header) ? 'text' : (col.filterType || 'select'),
            multi: !!col.multi,
            getValue: col.render,
        };
    }
    return specs;
}

function _seriesMatchesColumnFilters(s, specs, except = null) {
    for (const [column, value] of seriesColumnFilters) {
        if (column === except) continue;
        const spec = specs[column];
        if (!spec) continue;
        const text = String(spec.getValue(s) ?? '').trim();
        if (spec.type === 'select') {
            if (spec.multi ? !splitMultiValue(text).includes(value) : text !== value) return false;
        } else if (!normalizeForSearch(text).includes(normalizeForSearch(value))) {
            return false;
        }
    }
    return true;
}

function _seriesColumnFiltersBarHtml() {
    if (!seriesColumnFilters.size) return '';
    const specs = _seriesColumnFilterSpecs();
    const chips = [...seriesColumnFilters].map(([column, value]) => {
        const label = specs[column]?.label || column;
        return `<span class="series-column-filter-chip">${svgIcon('filter')} ${escapeHtml(label)} : ${escapeHtml(value)}
            <button type="button" onclick="clearSeriesColumnFilter('${escapeForAttribute(column)}')" aria-label="Retirer le filtre ${escapeHtml(label)}" data-tooltip="Retirer ce filtre">×</button></span>`;
    }).join('');
    const clearAll = seriesColumnFilters.size > 1
        ? `<button type="button" class="series-column-filter-clear" onclick="clearSeriesColumnFilter()">Tout retirer</button>` : '';
    return `${chips}${clearAll}`;
}

function filterSeriesTableRows() {
    const controls = document.querySelectorAll('.series-table-filter-input, .series-table-filter-select');
    const active = [...controls]
        .map(el => ({
            colIndex: parseInt(el.dataset.colIndex),
            isSelect: el.tagName === 'SELECT',
            isMulti: el.dataset.multi === '1',
            value: el.value.trim(),
        }))
        .filter(f => f.value);

    document.querySelectorAll('.series-table-row').forEach(row => {
        const matches = active.every(f => {
            const cell = row.children[f.colIndex];
            if (!cell) return false;
            const text = cell.textContent.trim();
            if (!f.isSelect) return normalizeForSearch(text).includes(normalizeForSearch(f.value));
            return f.isMulti ? splitMultiValue(text).includes(f.value) : text === f.value;
        });
        row.style.display = matches ? '' : 'none';
    });
}

// Tri par en-tête cliquable (remplace le menu "Ordonner" de la toolbar, retiré) - même
// principe que _compareVolumesForSort pour la vue tableau des tomes: valeur comparable
// par colonne, null/'' toujours en fin quel que soit le sens du tri. Couvre aussi bien
// les 5 colonnes par défaut que les colonnes optionnelles (TABLE_OPTIONAL_COLUMNS,
// via leur render(s) déjà utilisé pour le filtre - voir _tableFilterColumns) : toutes
// les colonnes sont cliquables pour trier, pas seulement celles affichées par défaut.
function _seriesTableSortValue(s, column) {
    switch (column) {
        case 'title': return (s.title || '').toLowerCase();
        // One-shot n'a pas vraiment "un nombre de tomes" comparable à une série numérotée
        // - toujours avant un tome "1" (pas la même chose, demandé explicitement): -1
        // trie avant tout total_volumes réel (toujours >= 1) en ordre croissant.
        case 'volumes': return s.is_oneshot ? -1 : (s.total_volumes || 0);
        case 'status': return _seriesStatusLabel(s);
        case 'year': return s.year || null;
        case 'genre': return seriesGenre(s).toLowerCase() || null;
        case 'type': return bedethequeOriginLabel(s.bedetheque_origin);
        case 'votes': return s.total_votes || null;
        // Part de tomes lus (puis en cours), pas le texte « 3/12 lus » affiché.
        case 'reading': {
            const info = komgaReadingInfo(s);
            return info && info.started ? info.read / info.total + info.reading / (1000 * info.total) : null;
        }
        // Dates triées sur la valeur brute (AAAA-MM-JJ…), pas sur le texte « jj/mm/aaaa » affiché.
        case 'addedAt': return s.added_at || null;
        case 'lastChange': return s.last_changed_at || null;
        default: {
            const col = _availableTableOptionalColumns().find(c => c.key === column);
            return col ? col.render(s) : null;
        }
    }
}

function _compareSeriesForSort(a, b, column, direction) {
    const va = _seriesTableSortValue(a, column);
    const vb = _seriesTableSortValue(b, column);
    const aEmpty = va === null || va === undefined || va === '' || va === '—';
    const bEmpty = vb === null || vb === undefined || vb === '' || vb === '—';
    if (aEmpty && bEmpty) return 0;
    if (aEmpty) return 1;
    if (bEmpty) return -1;

    const cmp = (typeof va === 'number' && typeof vb === 'number')
        ? va - vb
        : String(va).localeCompare(String(vb), 'fr', { numeric: true, sensitivity: 'base' });
    return direction === 'asc' ? cmp : -cmp;
}

// Clic sur un en-tête: même colonne recliquée -> inverse le sens, nouvelle colonne ->
// ascendant. Re-filtre/re-trie/re-affiche depuis seriesData plutôt qu'un simple
// ré-agencement du DOM, pour rester cohérent avec une recherche/un filtre déjà actif.
function setSeriesTableSort(column) {
    if (seriesTableSort.column === column) {
        seriesTableSort.direction = seriesTableSort.direction === 'asc' ? 'desc' : 'asc';
    } else {
        seriesTableSort.column = column;
        seriesTableSort.direction = 'asc';
    }
    filterSeries();
}

function _seriesTableHeaderHtml(column, label, filterCol, colIndex) {
    const current = seriesColumnFilters.get(column) || '';
    const active = seriesTableSort.column === column;
    const arrow = active ? (seriesTableSort.direction === 'asc' ? ' ↑' : ' ↓') : ' ↕';
    const filterHtml = filterCol ? `
        <span class="th-filterable-filter" onclick="event.stopPropagation()">
            <span class="th-filterable-icon" onclick="this.nextElementSibling.focus()">${svgIcon('filter')}</span>
            ${filterCol.type === 'select'
                ? `<select id="series-table-filter-${column}" aria-label="Filtrer par ${escapeHtml(label)}" class="series-table-filter-select th-filterable-control${current ? ' has-value' : ''}" data-col-index="${colIndex}" data-multi="${filterCol.multi ? '1' : ''}" onchange="setSeriesColumnFilter('${column}', this)">
                       <option value="">Tous</option>
                       ${[...new Set([...filterCol.values, ...(current ? [current] : [])])].map(v => `<option value="${escapeHtml(v)}"${String(v) === current ? ' selected' : ''}>${escapeHtml(v)}</option>`).join('')}
                   </select>`
                : `<input type="text" id="series-table-filter-${column}" aria-label="Filtrer par ${escapeHtml(label)}" class="series-table-filter-input th-filterable-control${current ? ' has-value' : ''}" data-col-index="${colIndex}"
                           placeholder="Filtrer..." value="${escapeHtml(current)}" oninput="setSeriesColumnFilter('${column}', this)">`}
        </span>
    ` : '';
    return `
        <th class="volume-table-sortable${active ? ' volume-table-sort-active' : ''}" onclick="setSeriesTableSort('${column}')">
            <div class="th-filterable-row">
                <span class="th-filterable-label">${label}${arrow}</span>
                ${filterHtml}
            </div>
        </th>
    `;
}

function buildSeriesTableHtml(series) {
    _seriesTableSource = series;
    const filterCols = _tableFilterColumns(series);
    const fixedColumns = TABLE_FIXED_COLUMNS
        .filter(col => _isTableColumnVisible(col.key))
        .map(col => ({ column: col.key, label: col.label }));
    const optionalColumns = _availableTableOptionalColumns()
        .filter(col => _isTableColumnVisible(col.key))
        .map(col => ({ column: col.key, label: col.header }));

    // colIndex décalé de +1 (i + 1): row.children[0] est désormais la case à cocher
    // (voir buildTableRowHtml/toggleSeriesSelection), pas la première colonne de données -
    // sans ce décalage, filterSeriesTableRows() lisait le contenu (vide) de la case à
    // cocher au lieu du texte de la colonne "Titre" et ne matchait donc plus jamais rien
    // ("si je tappe pouvoir. il y a rien qui s'affiche").
    const headersHtml = [...fixedColumns, ...optionalColumns]
        .map((col, i) => _seriesTableHeaderHtml(col.column, col.label, filterCols[i], i + 1))
        .join('');

    const sortedSeries = seriesTableSort.column
        ? [...series].sort((a, b) => _compareSeriesForSort(a, b, seriesTableSort.column, seriesTableSort.direction))
        : series;

    return `
        <table class="series-table">
            <thead>
                <tr>
                    <th class="volume-table-select-cell"><input type="checkbox" id="series-table-select-all" onchange="toggleAllSeriesTableSelection(this.checked)" title="Tout sélectionner (séries visibles)"></th>
                    ${headersHtml}
                    <th>Actions</th>
                </tr>
            </thead>
            <tbody>
                ${sortedSeries.map(buildTableRowHtml).join('')}
            </tbody>
        </table>
    `;
}

// Construit le HTML d'une série pour le mode de vue actuellement sélectionné
function buildSeriesItemHtml(s) {
    if (seriesViewMode === 'table') return buildTableRowHtml(s);
    if (seriesViewMode === 'overview') return buildOverviewRowHtml(s);
    return buildPosterCardHtml(s);
}

// Reconstruit entièrement l'élément d'une série déjà affichée (carte, ligne d'aperçu
// ou ligne de tableau selon le mode de vue actif), à partir du cache seriesData.
// Appelé après un enrichissement/matching/unmatching individuel ou en masse, pour que
// la couverture et les pastilles reflètent tout de suite le nouveau statut.
function refreshSeriesItem(seriesId) {
    const el = document.querySelector(`[data-series-id="${seriesId}"]`);
    if (!el) return;
    const s = seriesData.find(item => item.id === seriesId);
    if (!s) return;
    el.outerHTML = buildSeriesItemHtml(s);
}

function setSeriesViewMode(mode) {
    seriesViewMode = mode;
    localStorage.setItem('seriesViewMode', mode);
    updateViewSwitcherButtons();
    filterSeries();
}

// Taille des miniatures (vue affiches) : facteur appliqué à la largeur minimale des
// colonnes (--poster-scale, voir .series-grid.poster-grid), gardé dans ce navigateur.
const POSTER_SCALE_MIN = 0.7;
const POSTER_SCALE_MAX = 1.8;

function _posterScale() {
    let value = 1;
    try { value = parseFloat(localStorage.getItem('posterScale')); } catch (e) { /* stockage indisponible */ }
    return Number.isFinite(value) ? Math.min(POSTER_SCALE_MAX, Math.max(POSTER_SCALE_MIN, value)) : 1;
}

function applyPosterScale() {
    const scale = _posterScale();
    document.getElementById('series-grid')?.style.setProperty('--poster-scale', String(scale));
    const range = document.getElementById('poster-size-range');
    if (range && parseFloat(range.value) !== scale) range.value = String(scale);
}

function setPosterScale(value) {
    const scale = Math.min(POSTER_SCALE_MAX, Math.max(POSTER_SCALE_MIN, parseFloat(value) || 1));
    try { localStorage.setItem('posterScale', String(scale)); } catch (e) { /* stockage indisponible */ }
    applyPosterScale();
}

function _posterDetailsVisible() {
    try { return localStorage.getItem('posterDetailsVisible') !== '0'; } catch (e) { return true; }
}

function applyPosterDetails() {
    const visible = _posterDetailsVisible();
    const grid = document.getElementById('series-grid');
    if (grid) grid.classList.toggle('poster-details-hidden', !visible);
    const btn = document.getElementById('poster-details-toggle-btn');
    if (btn) {
        btn.setAttribute('aria-pressed', visible ? 'true' : 'false');
        btn.classList.toggle('active', visible);
        btn.title = visible
            ? 'Masquer les détails sur les miniatures (En cours, Finie, volumes)'
            : 'Afficher les détails sur les miniatures (En cours, Finie, volumes)';
        const iconWrap = btn.querySelector('.toolbar-btn-icon');
        if (iconWrap && typeof svgIcon === 'function') {
            iconWrap.innerHTML = svgIcon(visible ? 'eye' : 'eye-off');
        }
    }
}

function togglePosterDetails() {
    const next = !_posterDetailsVisible();
    try { localStorage.setItem('posterDetailsVisible', next ? '1' : '0'); } catch (e) { /* stockage indisponible */ }
    applyPosterDetails();
}

function updateViewSwitcherButtons() {
    document.querySelectorAll('.view-switch-btn').forEach(btn => {
        btn.classList.toggle('active', btn.dataset.view === seriesViewMode);
    });
    const columnsSection = document.getElementById('table-columns-section');
    if (columnsSection) columnsSection.style.display = seriesViewMode === 'table' ? '' : 'none';
    // Export CSV disponible dans toutes les vues (affiches, aperçu, tableau).
    const exportButton = document.getElementById('table-export-csv-btn');
    if (exportButton) exportButton.style.display = '';
    const posterSize = document.getElementById('poster-size-control');
    if (posterSize) posterSize.style.display = seriesViewMode === 'poster' ? '' : 'none';
    const posterDetailsBtn = document.getElementById('poster-details-toggle-btn');
    if (posterDetailsBtn) posterDetailsBtn.style.display = seriesViewMode === 'poster' ? '' : 'none';
    applyPosterDetails();
    // Mode « Sélectionner » : vue affiches seulement (le tableau a ses propres cases).
    const selectButton = document.getElementById('series-select-mode-btn');
    if (selectButton) selectButton.style.display = seriesViewMode === 'poster' ? '' : 'none';
    if (seriesViewMode !== 'poster' && seriesSelectMode) setSeriesSelectMode(false);
    applyPosterScale();
    // Le tableau se trie par ses en-têtes de colonnes ; affiches et aperçu ont le menu « Trier ».
    const sortSection = document.getElementById('series-sort-section');
    if (sortSection) sortSection.style.display = seriesViewMode === 'table' ? 'none' : '';
}

function _renderSeriesColumnFiltersBar() {
    const grid = document.getElementById('series-grid');
    if (!grid) return;
    let bar = document.getElementById('series-column-filters');
    const html = seriesViewMode === 'table' ? '' : _seriesColumnFiltersBarHtml();
    if (!html) { bar?.remove(); return; }
    if (!bar) {
        bar = document.createElement('div');
        bar.id = 'series-column-filters';
        bar.className = 'series-column-filters';
        grid.parentElement.insertBefore(bar, grid);
    }
    bar.innerHTML = html;
}

function displaySeries(series) {
    const grid = document.getElementById('series-grid');
    _renderSeriesColumnFiltersBar();

    if (series.length === 0) {
        grid.className = 'series-grid';
        const searchInput = document.getElementById('search');
        const narrowed = activeFilters.size > 0 || seriesColumnFilters.size > 0 || !!(searchInput && searchInput.value.trim());
        grid.innerHTML = narrowed
            ? `<div class="no-data"><span class="no-data-icon">${svgIcon('search-x')}</span><h3>Aucune série ne correspond</h3><p>Aucune série de cette bibliothèque ne correspond aux filtres ou à la recherche.</p><button class="btn btn-secondary" type="button" onclick="clearSeriesFilters()">Retirer les filtres</button></div>`
            : `<div class="no-data"><span class="no-data-icon">${svgIcon('library-big')}</span><h3>Aucune série</h3><p>Scannez votre bibliothèque pour commencer</p></div>`;
        return;
    }

    if (seriesViewMode === 'table') {
        grid.className = 'series-list series-table-wrapper';
        grid.innerHTML = buildSeriesTableHtml(series);
        if (seriesColumnFilters.size) {
            filterSeriesTableRows();
            _refreshSeriesTableFilterOptions();
        }
    } else if (seriesViewMode === 'overview') {
        grid.className = 'series-list overview-list';
        grid.innerHTML = series.map(buildOverviewRowHtml).join('');
    } else {
        grid.className = _posterDetailsVisible() ? 'series-grid poster-grid' : 'series-grid poster-grid poster-details-hidden';
        grid.innerHTML = series.map(buildPosterCardHtml).join('');
        applyPosterDetails();
    }

    initClearableSearchInputs(grid);
    updateSeriesBulkActionsBar();
}

function toggleSeriesSelection(seriesId, checked) {
    if (checked) selectedSeriesIds.add(seriesId); else selectedSeriesIds.delete(seriesId);
    document.querySelectorAll(`.poster-card[data-series-id="${seriesId}"]`)
        .forEach(card => card.classList.toggle('is-selected', checked));
    updateSeriesBulkActionsBar();
}

// Mode sélection (bouton « Sélectionner ») : les cases apparaissent sur les affiches et
// un clic sur une affiche la coche au lieu d'ouvrir la série. Échap ou ✕ pour en sortir.
let seriesSelectMode = false;

function setSeriesSelectMode(on) {
    seriesSelectMode = !!on;
    document.body.classList.toggle('series-select-mode', seriesSelectMode);
    const button = document.getElementById('series-select-mode-btn');
    if (button) {
        button.classList.toggle('active', seriesSelectMode);
        button.setAttribute('aria-pressed', String(seriesSelectMode));
    }
    if (seriesSelectMode) updateSeriesBulkActionsBar(); else clearSeriesSelection();
}

function toggleSeriesSelectMode() {
    setSeriesSelectMode(!seriesSelectMode);
}

function onPosterCardClick(event, seriesId) {
    if (!seriesSelectMode) { viewSeries(seriesId); return; }
    const checkbox = event.currentTarget.querySelector('.series-select-checkbox');
    if (!checkbox) return;
    checkbox.checked = !checkbox.checked;
    toggleSeriesSelection(seriesId, checkbox.checked);
}

// Coche toutes les séries affichées (celles qui passent la recherche et les filtres).
function selectAllVisibleSeries() {
    document.querySelectorAll('#series-grid .series-select-checkbox').forEach(checkbox => {
        const row = checkbox.closest('.series-table-row');
        if (row && row.style.display === 'none') return;
        const id = parseInt(checkbox.dataset.seriesId, 10);
        checkbox.checked = true;
        selectedSeriesIds.add(id);
        checkbox.closest('.poster-card')?.classList.add('is-selected');
    });
    updateSeriesBulkActionsBar();
}

document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && seriesSelectMode && !document.querySelector('.modal.show, .modal[style*="block"]')) {
        setSeriesSelectMode(false);
    }
});

// "Tout sélectionner" de la vue tableau - seulement les lignes VISIBLES (respecte un
// filtre de colonne déjà actif), même raisonnement que toggleAllVolumeTableSelection.
function toggleAllSeriesTableSelection(checked) {
    document.querySelectorAll('.series-table-row').forEach(row => {
        if (row.style.display === 'none') return;
        const checkbox = row.querySelector('.series-table-row-checkbox');
        if (!checkbox) return;
        checkbox.checked = checked;
        const id = parseInt(checkbox.dataset.seriesId, 10);
        if (checked) selectedSeriesIds.add(id); else selectedSeriesIds.delete(id);
    });
    updateSeriesBulkActionsBar();
}

function clearSeriesSelection() {
    selectedSeriesIds.clear();
    document.querySelectorAll('.series-select-checkbox').forEach(cb => { cb.checked = false; });
    document.querySelectorAll('.poster-card.is-selected').forEach(card => card.classList.remove('is-selected'));
    const selectAll = document.getElementById('series-table-select-all');
    if (selectAll) selectAll.checked = false;
    updateSeriesBulkActionsBar();
}

function updateSeriesBulkActionsBar() {
    const bar = document.getElementById('series-bulk-actions-bar');
    if (!bar) return;
    const count = selectedSeriesIds.size;
    if (count === 0 && !seriesSelectMode) {
        bar.style.display = 'none';
        bar.innerHTML = '';
        return;
    }
    // Barre flottante en bas de l'écran (façon Booklore) : nombre sélectionné, actions en
    // icônes (libellé en infobulle), ✕ pour quitter la sélection.
    const disabled = count ? '' : ' disabled';
    const action = (onclick, icon, label, extra = '') =>
        `<button type="button" class="series-bulk-btn${extra}" onclick="${onclick}" data-tooltip="${label}" aria-label="${label}"${disabled}>${svgIcon(icon)}</button>`;
    bar.style.display = 'flex';
    bar.innerHTML = `
        <span class="series-bulk-count" title="${count} ${pluralize(count, 'série')} ${pluralize(count, 'sélectionnée')}">${count}</span>
        <button type="button" class="series-bulk-btn" onclick="selectAllVisibleSeries()" data-tooltip="Tout sélectionner (séries affichées)" aria-label="Tout sélectionner">${svgIcon('check-check')}</button>
        <span class="series-bulk-sep" aria-hidden="true"></span>
        ${action('bulkScanSelectedSeries()', 'refresh-cw', 'Actualiser')}
        ${action('bulkUpdateMetadataSelectedSeries()', 'tag', 'Mettre à jour les métadonnées')}
        ${action('bulkAutoAcquireSelectedSeries()', 'radar', 'Recherche automatique')}
        ${action('openMoveSeriesDialog()', 'folder-input', 'Déplacer vers une autre bibliothèque')}
        <span class="series-bulk-sep" aria-hidden="true"></span>
        ${action('bulkDeleteSelectedSeries()', 'trash-2', 'Supprimer', ' series-bulk-danger')}
        <span class="series-bulk-sep" aria-hidden="true"></span>
        <button type="button" class="series-bulk-btn" onclick="setSeriesSelectMode(false)" data-tooltip="Quitter la sélection" aria-label="Quitter la sélection">${svgIcon('x')}</button>
    `;
}

// Résout les ids sélectionnés en objets série complets depuis seriesData (déjà en
// mémoire) - même raisonnement que _selectedVolumesData.
function _selectedSeriesData() {
    return [...selectedSeriesIds].map(id => seriesData.find(s => s.id === id)).filter(Boolean);
}

// Même pattern "sélection groupée séquentielle + un seul toast" que _runBulkVolumeAction
// (fiche série) - scanSeries/deleteSeries (usage individuel, boutons ⚙️/carte) ont chacun
// leurs propres alert()/redirection, impraticables en boucle ; on reprend directement leurs
// appels réseau ici.
async function _runBulkSeriesAction(seriesList, toastId, verbFn, actionFn) {
    const failures = [];
    for (let i = 0; i < seriesList.length; i++) {
        const s = seriesList[i];
        showToast(toastId, verbFn(i + 1, seriesList.length));
        try {
            const response = await actionFn(s);
            const data = await response.json();
            if (!data.success) failures.push(`${s.title}: ${data.error || 'erreur inconnue'}`);
        } catch (error) {
            failures.push(`${s.title}: ${error.message}`);
        }
    }
    showToast(toastId, failures.length ? `Terminé avec ${failures.length} ${pluralize(failures.length, 'erreur')}` : 'Terminé',
        { icon: failures.length ? 'triangle-alert' : 'check', autoHideMs: 4000 });
    if (failures.length) alert('❌ Échecs:\n' + failures.join('\n'));
    clearSeriesSelection();
    if (typeof loadLibraryData === 'function') loadLibraryData();
}

// « Déplacer vers… » : choix de la bibliothèque cible, puis déplacement côté serveur en
// arrière-plan (dossiers copiés entre montages : peut prendre du temps), suivi ici.
async function openMoveSeriesDialog(seriesList = null) {
    const series = Array.isArray(seriesList) ? seriesList : _selectedSeriesData();
    if (series.length === 0) return;
    let libs = [];
    try { libs = await (await fetch('/api/libraries')).json(); } catch (error) { /* liste vide ci-dessous */ }
    const currentLibraryId = Number(series[0]?.library_id || libraryId);
    const targets = (Array.isArray(libs) ? libs : []).filter(lib => lib.id !== currentLibraryId);
    document.getElementById('move-series-modal')?.remove();
    const modal = document.createElement('div');
    modal.id = 'move-series-modal';
    modal.className = 'modal active';
    const count = `${series.length} ${pluralize(series.length, 'série')}`;
    modal.innerHTML = `
        <div class="modal-content lib-create-modal" role="dialog" aria-modal="true" aria-labelledby="move-series-title">
            <button type="button" class="lib-create-close" aria-label="Fermer" data-close>${svgIcon('x')}</button>
            <h2 class="lib-create-title" id="move-series-title">Déplacer ${count}</h2>
            <p class="lib-create-intro">Les dossiers sont déplacés sur le disque vers la bibliothèque choisie.</p>
            ${targets.length ? `<div class="move-series-targets" role="radiogroup">
                ${targets.map((lib, index) => `
                    <label class="lib-check move-series-target">
                        <input type="radio" name="move-series-target" value="${lib.id}" ${index === 0 ? 'checked' : ''}>
                        <span><strong>${escapeHtml(lib.name)}</strong><small>${escapeHtml(lib.path)} · ${Number(lib.series_count || 0).toLocaleString('fr-FR')} séries</small></span>
                    </label>`).join('')}
            </div>` : '<p class="lib-hint">Aucune autre bibliothèque. Créez-en une depuis « Mes bibliothèques ».</p>'}
            <ul class="move-series-list">${series.slice(0, 8).map(s => `<li>${escapeHtml(s.title)}</li>`).join('')}${series.length > 8 ? `<li>… et ${series.length - 8} autres</li>` : ''}</ul>
            <div class="lib-create-actions">
                <button type="button" class="lib-btn lib-btn-ghost" data-close>Annuler</button>
                <button type="button" class="lib-btn lib-btn-primary" data-confirm ${targets.length ? '' : 'disabled'}>${svgIcon('folder-input')} Déplacer</button>
            </div>
        </div>`;
    const close = () => modal.remove();
    modal.addEventListener('click', event => {
        if (event.target === modal || event.target.closest('[data-close]')) close();
    });
    modal.addEventListener('keydown', event => { if (event.key === 'Escape') close(); });
    modal.querySelector('[data-confirm]').addEventListener('click', () => {
        const checked = modal.querySelector('input[name="move-series-target"]:checked');
        if (!checked) return;
        const target = targets.find(lib => String(lib.id) === checked.value);
        close();
        moveSelectedSeries(series, target);
    });
    document.body.appendChild(modal);
    modal.querySelector('[data-confirm]').focus();
}

async function moveSelectedSeries(series, target) {
    const toastId = 'move-series';
    showToast(toastId, `Déplacement vers ${target.name}…`);
    try {
        const response = await fetch('/api/series/move', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ library_id: target.id, series_ids: series.map(s => s.id) })
        });
        const started = await response.json();
        if (!started.success) throw new Error(started.error || 'Erreur inconnue');
        let job;
        for (;;) {
            await new Promise(resolve => setTimeout(resolve, 1500));
            job = (await (await fetch(`/api/series/move/${started.job_id}`)).json()).job;
            if (!job) throw new Error('Suivi du déplacement perdu');
            if (job.status !== 'running') break;
            showToast(toastId, `Déplacement vers ${target.name}… (${job.current}/${job.total})`);
        }
        if (job.status === 'failed') throw new Error(job.error || 'Erreur inconnue');
        const failures = job.results.filter(r => !r.success);
        const moved = job.results.filter(r => r.success && !r.skipped).length;
        showToast(toastId, `${moved} ${pluralize(moved, 'série')} ${pluralize(moved, 'déplacée')} vers ${target.name}`,
            { icon: failures.length ? 'triangle-alert' : 'check', autoHideMs: 5000 });
        if (failures.length) alert('❌ Non déplacées :\n' + failures.map(r => `${r.title} : ${r.error}`).join('\n'));
    } catch (error) {
        showToast(toastId, 'Déplacement interrompu', { icon: 'triangle-alert', autoHideMs: 5000 });
        alert('❌ ' + error.message);
    }
    clearSeriesSelection();
    if (typeof loadLibraryData === 'function') loadLibraryData();
}

async function bulkScanSelectedSeries() {
    const series = _selectedSeriesData();
    if (series.length === 0) return;

    await _runBulkSeriesAction(
        series, 'bulk-scan-series',
        (i, n) => `Actualisation... (${i}/${n})`,
        s => fetch(`/api/scan/series/${s.id}`, { method: 'POST', headers: { 'Content-Type': 'application/json' } })
    );
}

async function bulkUpdateMetadataSelectedSeries() {
    const series = _selectedSeriesData();
    if (series.length === 0) return;
    if (!confirm(`Mettre à jour les métadonnées Bédéthèque (série + tomes) de ${series.length} ${pluralize(series.length, 'série')} ?`)) return;

    await _runBulkSeriesAction(
        series, 'bulk-update-metadata-series',
        (i, n) => `Mise à jour des métadonnées... (${i}/${n})`,
        s => fetch(`/api/bedetheque/update-metadata/series/${s.id}`, {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ scope: 'all' })
        })
    );
}

async function bulkAutoAcquireSelectedSeries() {
    const series = _selectedSeriesData();
    if (series.length === 0) return;
    showToast('bulk-auto-acquire-series', `Recherche automatique lancée pour ${series.length} ${pluralize(series.length, 'série')}…`, { icon: 'radar', autoHideMs: 5000 });
    const failures = [];
    let started = 0;
    for (const s of series) {
        try {
            const response = await fetch('/api/bedetheque/auto-acquire/run', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ series_id: s.id })
            });
            const data = await response.json();
            if (!data.success) failures.push(`${s.title}: ${data.error || 'erreur inconnue'}`);
            else if (data.started) started++;
        } catch (error) {
            failures.push(`${s.title}: ${error.message}`);
        }
    }
    showToast('bulk-auto-acquire-series', failures.length
        ? `${started} recherche(s) lancée(s), ${failures.length} erreur(s).`
        : `${started} recherche(s) automatique(s) lancée(s) pour les séries sélectionnées.`,
        { icon: failures.length ? 'triangle-alert' : 'check', autoHideMs: 6000 });
    if (failures.length) alert('❌ Échecs:\n' + failures.join('\n'));
    clearSeriesSelection();
}

async function bulkDeleteSelectedSeries() {
    const series = _selectedSeriesData();
    if (series.length === 0) return;
    if (!confirm(`⚠️ Action irréversible : supprime définitivement ${series.length} ${pluralize(series.length, 'série')} ET tous leurs fichiers du disque.\n\n${series.map(s => '- ' + s.title).join('\n')}\n\nConfirmer la suppression ?`)) {
        return;
    }

    await _runBulkSeriesAction(
        series, 'bulk-delete-series',
        (i, n) => `Suppression... (${i}/${n})`,
        s => fetch(`/api/series/${s.id}`, { method: 'DELETE' })
    );
}

// Détermine le statut d'une série (icône/libellé/raison), sans se soucier du rendu -
// calculateSeriesBadge (coloré, vue grille) et _seriesStatusLabel (texte simple sans
// icône ni couleur, vue tableau) partagent cette même classification.
// "Terminé" reprend le vocabulaire de Bédéthèque (bedetheque_status y est déjà
// "Terminée") plutôt que "Finie", qui n'existe nulle part ailleurs dans l'appli.
function _seriesBadgeInfo(series) {
    if (series.manual_complete_override) {
        return { key: 'complete', icon: 'check', label: 'Terminé', reason: 'Déclarée complète manuellement' };
    }

    if (!series.total_volumes) {
        return { key: 'empty', icon: '📭', label: 'Vide', reason: 'Série ajoutée à la bibliothèque, aucun volume téléchargé pour l\'instant' };
    }

    // Un one-shot n'a par nature pas d'autre tome à venir - toujours "Terminé", sans
    // passer par le texte de bedetheque_status (souvent juste "One shot", qui ne dit rien
    // de l'état "fini"/"en cours" et ferait sinon retomber ce cas sur "Incomplet").
    if (series.is_oneshot) {
        return { key: 'complete', icon: 'check', label: 'Terminé', reason: 'One-shot' };
    }

    const hasBedethequeInfo = series.bedetheque_total_volumes;
    const hasMissingVolumes = series.missing_volumes && series.missing_volumes.length > 0;
    // Le statut réel renvoyé par Bédéthèque pour une série finie est "Série finie" (vérifié
    // en base: 106 séries avec exactement ce texte) - "termin*" ne matchait jamais rien,
    // donc "Terminé" ne pouvait tout simplement jamais s'afficher, ces séries retombant
    // à tort sur "Incomplet"/"En cours". Le mot-clé réel est "fini".
    const isBedethequeComplete = series.bedetheque_status && (
        series.bedetheque_status.toLowerCase().includes('terminé') ||
        series.bedetheque_status.toLowerCase().includes('termin') ||
        series.bedetheque_status.toLowerCase().includes('fini')
    );
    const isBedethequeOngoing = series.bedetheque_status &&
        series.bedetheque_status.toLowerCase().includes('en cours');
    // "now we can validate if a serie is complete or no... check we have the same number
    // of volume than the parus => if egal it is complete / if not check if we have INT
    // => if yes complete / if not check we have all the INT1, INT2... => if yes complete
    // / if not then it is not complete" - series.bedetheque_complete (calculé côté
    // serveur par update_series_stats, voir scanner.py) applique exactement ces 3 étapes
    // maintenant que INT/HS/spéciaux sont fiablement classifiés (voir
    // _parse_int_hs_prefix, scraper.py) - remplace l'ancien signal "!hasMissingVolumes"
    // (best-effort, dépendait d'un parsing de plage dans le TITRE de l'intégrale, voir
    // _parse_integral_tome_range) comme référence principale. null (série pas encore
    // matchée à Bédéthèque, pas de parus à comparer) retombe sur l'ancien signal.
    const isFullyOwned = series.bedetheque_complete !== null && series.bedetheque_complete !== undefined
        ? series.bedetheque_complete
        : (hasBedethequeInfo && !hasMissingVolumes);
    const volumesDontMatch = hasBedethequeInfo && series.total_volumes !== series.bedetheque_total_volumes;

    // IMPORTANT: Checker "Manquant" AVANT "Terminé" pour donner la priorité aux volumes manquants
    // 2. "Manquant" : série terminée sur Bédéthèque ET volumes manquants
    if (isBedethequeComplete && hasMissingVolumes) {
        return {
            key: 'missing', icon: '📚', label: 'Manquant',
            reason: `Terminée sur Bédéthèque (${series.bedetheque_status}) mais il manque les volumes ${series.missing_volumes.join(', ')} dans votre collection`
        };
    }

    // 1. "Terminé" : rien ne manque dans la séquence possédée ET série terminée sur Bédéthèque
    if (isFullyOwned && isBedethequeComplete) {
        return {
            key: 'complete', icon: 'check', label: 'Terminé',
            reason: `Série terminée (${series.bedetheque_status}) - ${series.bedetheque_complete_reason || `${series.total_volumes} ${pluralize(series.total_volumes, 'volume')} ${pluralize(series.total_volumes, 'possédé')} sur ${series.bedetheque_total_volumes}`}`
        };
    }

    // 3. "Incomplet" : volumes manquants ET série pas terminée sur Bédéthèque
    if (hasMissingVolumes && !isBedethequeComplete) {
        const statusPart = series.bedetheque_status ? ` (statut Bédéthèque: ${series.bedetheque_status})` : ' (pas de statut Bédéthèque)';
        return {
            key: 'incomplete', icon: 'triangle-alert', label: 'Incomplet',
            reason: `Il manque les volumes ${series.missing_volumes.join(', ')} dans la séquence possédée${statusPart}`
        };
    }

    // 4. "En cours" : (volumes ne correspondent pas) OU (série en cours sur Bédéthèque)
    if (volumesDontMatch || isBedethequeOngoing) {
        const reasonParts = [];
        if (volumesDontMatch) {
            reasonParts.push(`${series.total_volumes} ${pluralize(series.total_volumes, 'volume')} ${pluralize(series.total_volumes, 'possédé')} contre ${series.bedetheque_total_volumes} ${pluralize(series.bedetheque_total_volumes, 'annoncé')} sur Bédéthèque`);
        }
        if (isBedethequeOngoing) {
            reasonParts.push(`série en cours sur Bédéthèque (${series.bedetheque_status})`);
        }
        return { key: 'ongoing', icon: 'refresh-cw', label: 'En cours', reason: reasonParts.join(' — ') };
    }

    return null;
}

// Normalise un texte pour une recherche insensible aux accents/casse (ex: "ecole"
// retrouve "École"), même logique que normalize_search_text côté serveur (EBDZ)
function normalizeForSearch(text) {
    return String(text)
        .replace(/œ/g, 'oe').replace(/Œ/g, 'OE')
        .replace(/æ/g, 'ae').replace(/Æ/g, 'AE')
        .normalize('NFKD')
        .replace(/[\u0300-\u036f]/g, '')
        .toLowerCase();
}

// Construit le texte de recherche normalisé d'une série (titre + auteur + genre + tags),
// mis en cache dans s._searchHaystack au chargement pour que la recherche en direct dans
// la barre de recherche n'ait plus qu'une comparaison de sous-chaîne à faire par série,
// au lieu de re-normaliser plusieurs champs à chaque frappe pour chaque série
function buildSearchHaystack(s) {
    const parts = [s.title, s.local_author, seriesGenre(s), ...(s.tags || []), s.low_def_volumes ? 'Basse déf.' : ''].filter(Boolean);
    return normalizeForSearch(parts.join(' '));
}

// Catégorie d'une clé de filtre, utilisée pour grouper la logique OU/ET: toutes les
// clés d'une même catégorie (ex: deux genres) se combinent en OU, les catégories
// différentes (ex: genre + année) se combinent en ET
function getFilterCategory(key) {
    if (key === 'missing' || key === 'oneshot' || key === 'ebdz-unmatched' || key === 'missing-metadata' || key === 'to-read' || key === 'favorite') return key;
    const idx = key.indexOf(':');
    return idx === -1 ? key : key.slice(0, idx);
}

function seriesMatchesFilterKey(s, key) {
    if (key === 'missing') return s.missing_volumes.length > 0;
    if (key === 'oneshot') return s.is_oneshot;
    if (key === 'ebdz-unmatched') return s.ebdz_match_status === 'unmatched';
    if (key === 'missing-metadata') return s.volumes_without_metadata > 0;
    if (key === 'to-read') return !!s.to_read_later;
    if (key === 'favorite') return !!s.is_favorite;
    // « ajoute un filtre lu / non-lu » : avancement de lecture des tomes possédés (le même
    // que la barre et la pastille « Lu » des affiches). Sans tome suivi = non lu.
    if (key.startsWith('read:')) return _seriesReadLabel(s) === key.slice('read:'.length);
    if (key.startsWith('genre:')) {
        const wanted = key.slice('genre:'.length).toLowerCase();
        const genres = seriesGenreList(s);
        return wanted === GENRE_NONE ? genres.length === 0 : genres.some(g => g.toLowerCase() === wanted);
    }
    if (key.startsWith('author:')) return splitMultiValue(s.local_author).includes(key.slice('author:'.length));
    if (key.startsWith('year:')) return (s.year || '') === key.slice('year:'.length);
    if (key.startsWith('status:')) return _seriesStatusLabel(s) === key.slice('status:'.length);
    if (key.startsWith('origin:')) return _seriesOriginLabel(s) === key.slice('origin:'.length);
    if (key === UPSCALED_FILTER_KEY) return (s.upscaled_volumes || 0) > 0;
    if (key.startsWith('quality:')) return _seriesQualityLabel(s) === key.slice('quality:'.length);
    if (key.startsWith('tag:')) {
        const wanted = normalizeForSearch(key.slice('tag:'.length)).replace(/-/g, ' ');
        return (s.tags || []).some(tag => normalizeForSearch(tag).replace(/-/g, ' ') === wanted);
    }
    return true;
}

// Compteurs absents (données d'une ancienne réponse) : on garde la série plutôt que de la masquer.
function seriesHasAlbums(s) {
    const counts = [s.owned_tomes, s.owned_integrals, s.owned_hs, s.owned_episodes, s.owned_specials];
    if (counts.every(c => c === undefined || c === null)) return true;
    return counts.some(c => Number(c) > 0);
}

function filterSeries() {
    const searchInput = document.getElementById('search');
    const searchTerm = normalizeForSearch(searchInput ? searchInput.value : '');
    // Recherche sur titre + auteur + genre + tags (texte pré-normalisé et mis en cache
    // dans _searchHaystack par loadLibraryData/buildSearchHaystack), pas seulement le titre
    // Une série sans aucun album (ajoutée depuis Enrichir mais encore rien reçu) n'a pas sa place
    // dans la grille… sauf quand on la cherche : recherche tapée ou filtre de tag (lien ?tag=).
    const lookingFor = !!searchTerm || [...activeFilters].some(key => key.startsWith('tag:'));
    let filtered = seriesData.filter(s =>
        (lookingFor || seriesHasAlbums(s)) && (s._searchHaystack || buildSearchHaystack(s)).includes(searchTerm)
    );


    if (activeFilters.size > 0) {
        const byCategory = new Map();
        activeFilters.forEach(key => {
            const cat = getFilterCategory(key);
            if (!byCategory.has(cat)) byCategory.set(cat, []);
            byCategory.get(cat).push(key);
        });

        filtered = filtered.filter(s => {
            for (const keys of byCategory.values()) {
                if (!keys.some(k => seriesMatchesFilterKey(s, k))) return false;
            }
            return true;
        });
    }

    // Filtres de colonnes du tableau : appliqués aux données dans les autres vues ; le
    // tableau, lui, masque ses lignes (filterSeriesTableRows) pour garder toutes les options.
    if (seriesColumnFilters.size && seriesViewMode !== 'table') {
        const specs = _seriesColumnFilterSpecs();
        filtered = filtered.filter(s => _seriesMatchesColumnFilters(s, specs));
    }

    filtered = sortSeriesList(filtered);

    displaySeries(filtered);
}

// Trie une liste de séries selon seriesSortMode ('alpha', 'volumes' ou 'added'), sans
// muter le tableau d'origine (seriesData doit rester dans son ordre alphabétique de référence)
function sortSeriesList(list) {
    const sorted = [...list];
    const mode = SERIES_SORT_MODES[seriesSortMode] || SERIES_SORT_MODES.alpha;
    const descending = mode.desc !== seriesSortReversed;
    // "Date d'ajout" : pas de colonne dédiée, l'id (auto-incrémenté, jamais réutilisé)
    // reflète fidèlement l'ordre d'ajout, y compris pour les séries existantes.
    sorted.sort((a, b) => {
        const va = mode.value(a);
        const vb = mode.value(b);
        // Donnée absente (série sans vote, sans année...) : toujours à la fin, quel que soit le sens.
        if (va === null && vb !== null) return 1;
        if (vb === null && va !== null) return -1;
        let cmp = 0;
        if (va !== null) {
            cmp = typeof va === 'number' ? va - vb : String(va).localeCompare(String(vb), 'fr', { numeric: true });
            if (descending) cmp = -cmp;
        }
        return cmp || (a.title || '').localeCompare(b.title || '', 'fr');
    });
    return sorted;
}

// Retire les menus déroulants "détachés" (voir toggleToolbarDropdown, anchorEl) restés
// enfants directs de <body> - à appeler avant tout re-rendu qui reconstruit une zone
// contenant un bouton ⚙️ molette (renderSeriesDetail, changement de vue/tri/colonnes des
// tomes...). Sans ce nettoyage, un menu déjà ouvert au moins une fois se retrouve
// dupliqué en id après le re-rendu (l'ancien exemplaire, orphelin, traîne encore dans
// <body> avec son dernier état - ex: le bouton "MAJ de ce tome" resté bloqué sur son ✅ de
// Technical rationale retained for maintainability.
// devient icone validation alors que ca devrait rester MAJ metadata".
function cleanupDetachedDropdownMenus() {
    document.querySelectorAll('body > .toolbar-dropdown-menu').forEach(el => el.remove());
}

// Affiche/masque le menu d'un des boutons déroulants de la toolbar (Filtrer/Ordonner),
// en fermant les autres menus éventuellement ouverts.
//
// anchorEl (optionnel): quand fourni, le menu est détaché de son parent et repositionné
// en `position: fixed` ancré au bouton, ancré au viewport plutôt qu'à un ancêtre qui
// scrolle - nécessaire pour le menu "⚙️ Actions" de series-detail, dont la toolbar est
// à l'intérieur de .content (overflow-y: auto): en position:absolute normale, le menu
// scrollait avec la page et pouvait ressortir hors écran plutôt que de s'afficher
// par-dessus. Les autres dropdowns (Filtrer/Ordonner de la page bibliothèque), eux,
// n'ont pas ce problème et continuent d'utiliser le positionnement absolu classique
// (pas d'anchorEl fourni à leur appel).
function toggleToolbarDropdown(menuId, anchorEl) {
    document.querySelectorAll('.toolbar-dropdown-menu').forEach(el => {
        if (el.id !== menuId) el.style.display = 'none';
    });
    const menu = document.getElementById(menuId);
    if (!menu) return;

    const opening = menu.style.display !== 'block';
    if (opening && anchorEl) {
        document.body.appendChild(menu);
        const rect = anchorEl.getBoundingClientRect();
        menu.style.position = 'fixed';

        // Mesure la taille réelle du menu (masqué mais affiché, donc mesurable) pour
        // savoir s'il tient en dessous du bouton et à droite avant de choisir où
        // l'ouvrir - sans ça, un bouton proche du bord (ex: colonne Actions tout à
        // droite d'un tableau large) ouvrait quand même le menu ancré à gauche du
        // bouton et le poussait hors de l'écran, invisible et inaccessible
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
        return;
    }
    menu.style.display = opening ? 'block' : 'none';
}

document.addEventListener('click', (e) => {
    // Menus "action" (⚙️ Actions série/tome, voir toolbar-dropdown-menu-autoclose):
    // chaque entrée déclenche une action ponctuelle (ouvre un modal, lance un fetch...),
    // jamais une sélection multiple - donc on referme systématiquement après un clic sur
    // une entrée, sinon le menu (détaché en position:fixed, très haut z-index) restait
    // ouvert par-dessus le modal que l'action venait d'ouvrir. Les dropdowns de filtre
    // (Genre/Auteur/Statut, sélection multiple) n'ont pas cette classe et gardent leur
    // comportement habituel (restent ouverts pour cocher plusieurs options).
    if (e.target.closest('.toolbar-dropdown-menu-autoclose button')) {
        document.querySelectorAll('.toolbar-dropdown-menu').forEach(el => el.style.display = 'none');
        return;
    }
    if (e.target.closest('.toolbar-dropdown') || e.target.closest('.toolbar-dropdown-menu')) return;
    // Clic dans un menu qui vient de se redessiner (panneau Affichage) : la cible n'est plus
    // dans la page, ce n'est pas un clic à l'extérieur.
    if (!e.target.isConnected) return;
    document.querySelectorAll('.toolbar-dropdown-menu').forEach(el => el.style.display = 'none');
});

// Un menu détaché en position:fixed (voir toggleToolbarDropdown) reste plaqué à sa
// position d'ouverture si la page scrolle sous lui: plutôt que de le faire suivre (coût
// de recalcul à chaque scroll pour un menu qu'on referme de toute façon en général avant
// de scroller), on le referme simplement au premier scroll
document.querySelector('.content')?.addEventListener('scroll', () => {
    document.querySelectorAll('.toolbar-dropdown-menu').forEach(el => el.style.display = 'none');
}, { passive: true });

// Le menu "⚙️ Actions" se referme dès qu'on clique une entrée (voir plus haut), donc le
// "En cours..."/⏳ affiché sur l'entrée elle-même (bouton du menu) n'est jamais visible.
// Ces deux fonctions affichent plutôt ce statut sur l'icône ⚙️ elle-même, qui elle reste
// visible pendant toute la durée de l'action.
function setSeriesActionsGearBusy(seriesId, busy) {
    const gear = document.getElementById(`series-actions-gear-${seriesId}`);
    if (!gear) return;
    if (busy) {
        gear.dataset.originalIcon = gear.innerHTML;
        gear.innerHTML = '<span class="toolbar-btn-icon">⏳</span><span class="toolbar-btn-label">Actions</span>';
    } else if (gear.dataset.originalIcon !== undefined) {
        gear.innerHTML = gear.dataset.originalIcon;
        delete gear.dataset.originalIcon;
    }
}

function setVolumeActionsGearBusy(volumeId, busy) {
    const gear = document.getElementById(`volume-actions-gear-${volumeId}`);
    if (!gear) return;
    if (busy) {
        gear.dataset.originalIcon = gear.innerHTML;
        gear.innerHTML = '⏳';
    } else if (gear.dataset.originalIcon !== undefined) {
        gear.innerHTML = gear.dataset.originalIcon;
        delete gear.dataset.originalIcon;
    }
}

// Découpe une valeur multi-valuée d'une série (ex: genre "Histoire, Guerre" ou auteur
// "Alcante, Bollée" issus du ComicInfo.xml) en une liste de valeurs individuelles
// Genre effectif d'une série (manuel, sinon Bédéthèque, sinon ComicInfo - voir l'API).
function seriesGenre(s) {
    return s.genre || s.local_genre || '';
}

// Genres d'une série, découpés (« Aventure, Histoire ») ; « Non défini » compte comme
// sans genre. Comparaison insensible à la casse (« Roman Graphique » = « Roman graphique »).
function seriesGenreList(s) {
    return splitMultiValue(seriesGenre(s)).filter(g => g.toLowerCase() !== 'non défini');
}

const GENRE_NONE = '—';

function splitMultiValue(value) {
    if (!value) return [];
    return value.split(',').map(v => v.trim()).filter(Boolean);
}

// Description de chaque section de filtres dynamiques: id du conteneur dans le menu
// déroulant, champ de seriesData à lire, préfixe de mode utilisé par filterSeries(),
// icône affichée devant chaque option, si la valeur doit être découpée (multi-valeur)
// ou utilisée telle quelle (valeur unique, ex: année)
// Origine Bédéthèque regroupée en BD / Comics / Manga (bedethequeOriginLabel, nav.js).
function _seriesOriginLabel(s) {
    const label = bedethequeOriginLabel(s.bedetheque_origin);
    return label === '—' ? 'Inconnue' : label;
}

// Statut (même libellé que le badge des affiches) et origine : menus construits depuis
// les valeurs présentes dans la bibliothèque, avec le nombre de séries pour chacune.
const _STATUS_FILTER_ORDER = ['Terminé', 'En cours', 'Incomplet', 'Manquant', 'Vide', '—'];
const _ORIGIN_FILTER_ORDER = ['BD', 'Comics', 'Manga'];
const _STATUS_DOT_CLASS = { 'Terminé': 'complete', 'En cours': 'ongoing', 'Incomplet': 'incomplete', 'Manquant': 'missing', 'Vide': 'empty' };
const _ORIGIN_ICONS = { BD: '/static/img/origin-bd.svg', Comics: '/static/img/origin-comics.svg', Manga: '/static/img/origin-manga.svg' };

function _statusFilterIcon(v) {
    return `<span class="filter-status-dot filter-status-${_STATUS_DOT_CLASS[v] || 'none'}"></span>`;
}

function _originFilterIcon(v) {
    const src = _ORIGIN_ICONS[v];
    return src
        ? `<img class="filter-origin-icon" src="${src}" alt="" aria-hidden="true">`
        : `<span class="filter-item-icon">${svgIcon('info')}</span>`;
}

// Qualité d'une série : celle de son tome le plus faible (voir _volumeQualityTier), pour
// repérer les séries à améliorer à la lecture ou à remplacer par une meilleure version.
const _QUALITY_FILTER_ORDER = ['Basse déf.', 'Standard', 'HD', 'Non mesurée'];
function _seriesQualityLabel(s) {
    const side = s.min_page_side || 0;
    if (!side) return 'Non mesurée';
    return _volumeQualityTier({ page_width: side, page_height: 0 });
}

function _qualityFilterIcon() {
    return `<span class="filter-item-icon">${svgIcon('image')}</span>`;
}

// « ajoute une option pour dire les albums qui ont été upscalés » : entrée « Upscalées » du
// menu Qualité (séries dont au moins un tome a été passé en HD sur le serveur).
const UPSCALED_FILTER_KEY = 'quality:Upscalées';
function _appendUpscaledFilterItem() {
    const menu = document.getElementById('quality-filter-menu');
    if (!menu) return;
    const count = seriesData.filter(s => seriesHasAlbums(s) && (s.upscaled_volumes || 0) > 0).length;
    if (!count) return;
    menu.querySelector('.toolbar-dropdown-empty')?.remove();
    menu.insertAdjacentHTML('beforeend', `<button class="toolbar-dropdown-item" data-filter="${escapeHtml(UPSCALED_FILTER_KEY)}" onclick="toggleSeriesFilter(this.dataset.filter)"><span class="filter-item-icon">${svgIcon('sparkles')}</span><span>Upscalées</span><span class="filter-count">${count}</span></button>`);
}

function seriesLowDefBadgeHtml(s) {
    if (!s.low_def_volumes) return '';
    const owned = [s.owned_tomes, s.owned_integrals, s.owned_hs, s.owned_episodes, s.owned_specials]
        .reduce((sum, c) => sum + (Number(c) || 0), 0);
    const detail = owned > 1 ? `${s.low_def_volumes} album${s.low_def_volumes > 1 ? 's' : ''} sur ${owned} en basse définition`
        : 'Album en basse définition';
    return `<span class="overview-tag overview-tag-lowdef" data-tooltip="${escapeHtml(detail)} (pages de ${s.min_page_side} px au plus)">${svgIcon('image')} Basse déf.${owned > 1 ? ` ${s.low_def_volumes}/${owned}` : ''}</span>`;
}

function _fillCountFilterMenu(menuId, prefix, getValue, order, iconFor) {
    const menu = document.getElementById(menuId);
    if (!menu) return;
    const counts = new Map();
    seriesData.filter(seriesHasAlbums).forEach(s => {
        const v = getValue(s);
        counts.set(v, (counts.get(v) || 0) + 1);
    });
    const rank = v => { const i = order.indexOf(v); return i < 0 ? 99 : i; };
    const values = [...counts.keys()].sort((a, b) =>
        (rank(a) - rank(b)) || (counts.get(b) - counts.get(a)) || a.localeCompare(b, 'fr'));
    menu.innerHTML = values.length
        ? values.map(v => `<button class="toolbar-dropdown-item" data-filter="${escapeHtml(prefix + v)}" onclick="toggleSeriesFilter(this.dataset.filter)">${iconFor(v)}<span>${escapeHtml(v === '—' ? 'Sans statut' : v)}</span><span class="filter-count">${counts.get(v)}</span></button>`).join('')
        : '<div class="toolbar-dropdown-empty">Aucune valeur</div>';
}

function populateStatusLanguageFilters() {
    _fillCountFilterMenu('status-filter-menu', 'status:', _seriesStatusLabel, _STATUS_FILTER_ORDER, _statusFilterIcon);
    _fillCountFilterMenu('origin-filter-menu', 'origin:', _seriesOriginLabel, _ORIGIN_FILTER_ORDER, _originFilterIcon);
    _fillCountFilterMenu('quality-filter-menu', 'quality:', _seriesQualityLabel, _QUALITY_FILTER_ORDER, _qualityFilterIcon);
    _appendUpscaledFilterItem();
    _fillGenreFilterMenu();
}

// Menu « Genre » : tous les genres de la bibliothèque avec leur nombre de séries, une
// série à plusieurs genres compte dans chacun. Champ de recherche (plus de 100 genres).
function _fillGenreFilterMenu() {
    const menu = document.getElementById('genre-filter-menu');
    if (!menu) return;
    const counts = new Map();   // clé en minuscules -> nombre
    const labels = new Map();   // clé -> {libellé: occurrences} pour garder la graphie la plus courante
    let none = 0;
    seriesData.filter(seriesHasAlbums).forEach(s => {
        const genres = [...new Set(seriesGenreList(s).map(g => g.toLowerCase()))];
        if (!genres.length) { none += 1; return; }
        seriesGenreList(s).forEach(g => {
            const variants = labels.get(g.toLowerCase()) || {};
            variants[g] = (variants[g] || 0) + 1;
            labels.set(g.toLowerCase(), variants);
        });
        genres.forEach(key => counts.set(key, (counts.get(key) || 0) + 1));
    });
    const label = key => Object.entries(labels.get(key)).sort((a, b) => b[1] - a[1])[0][0];
    const keys = [...counts.keys()].sort((a, b) => (counts.get(b) - counts.get(a)) || label(a).localeCompare(label(b), 'fr'));
    const item = (value, text, count, icon) =>
        `<button class="toolbar-dropdown-item" data-filter="${escapeHtml('genre:' + value)}" data-genre-search="${escapeHtml(normalizeForSearch(text))}" onclick="toggleSeriesFilter(this.dataset.filter)">${icon}<span>${escapeHtml(text)}</span><span class="filter-count">${count}</span></button>`;
    const items = keys.map(key => item(label(key), label(key), counts.get(key), '<span class="filter-item-icon genre-filter-dot"></span>'));
    if (none) items.push(item(GENRE_NONE, 'Sans genre', none, `<span class="filter-item-icon">${svgIcon('info')}</span>`));
    const previous = menu.querySelector('.genre-filter-search input')?.value || '';
    menu.innerHTML = items.length
        ? `<div class="genre-filter-search">${svgIcon('search')}<input type="search" placeholder="Chercher un genre (${keys.length})…" aria-label="Chercher un genre" oninput="filterGenreMenu(this.value)" value="${escapeHtml(previous)}"></div>
           <div class="genre-filter-items">${items.join('')}</div>
           <div class="toolbar-dropdown-empty genre-filter-nomatch" hidden>Aucun genre</div>`
        : '<div class="toolbar-dropdown-empty">Aucun genre</div>';
    if (previous) filterGenreMenu(previous);
    if (typeof refreshFilterDropdownUI === 'function') { try { refreshFilterDropdownUI(); } catch (e) { /* état visuel seulement */ } }
}

function filterGenreMenu(value) {
    const needle = normalizeForSearch(value || '').trim();
    const menu = document.getElementById('genre-filter-menu');
    let shown = 0;
    menu.querySelectorAll('.genre-filter-items .toolbar-dropdown-item').forEach(btn => {
        const visible = !needle || btn.dataset.genreSearch.includes(needle);
        btn.hidden = !visible;
        if (visible) shown += 1;
    });
    const nomatch = menu.querySelector('.genre-filter-nomatch');
    if (nomatch) nomatch.hidden = shown > 0;
}

const DYNAMIC_FILTER_SECTIONS = [
    { containerId: 'genre-filter-list', field: 'genre', prefix: 'genre:', icon: '🏷️', multi: true },
    { containerId: 'author-filter-list', field: 'local_author', prefix: 'author:', icon: '✍️', multi: true },
    { containerId: 'year-filter-list', field: 'year', prefix: 'year:', icon: '📅', multi: false }
];

// Reconstruit les sous-listes du menu Filtrer (genre/auteur/année) à partir des valeurs
// locales (ComicInfo.xml) présentes dans seriesData, puisqu'elles dépendent du contenu de
// chaque bibliothèque et ne peuvent pas être codées en dur comme les autres options
function populateDynamicFilterOptions() {
    populateStatusLanguageFilters();
    DYNAMIC_FILTER_SECTIONS.forEach(section => {
        const container = document.getElementById(section.containerId);
        const sectionEl = document.getElementById(section.containerId.replace('-list', '-section'));
        if (!container) return;

        const values = new Set();
        seriesData.forEach(s => {
            const raw = s[section.field];
            if (section.multi) {
                splitMultiValue(raw).forEach(v => values.add(v));
            } else if (raw) {
                values.add(String(raw));
            }
        });

        const sorted = section.field === 'year'
            ? [...values].sort((a, b) => b.localeCompare(a))
            : [...values].sort((a, b) => a.localeCompare(b, 'fr'));

        if (sorted.length === 0) {
            container.innerHTML = '';
            if (sectionEl) sectionEl.style.display = 'none';
            return;
        }

        container.innerHTML = sorted.map(v => `
            <button class="toolbar-dropdown-item${activeFilters.has(section.prefix + v) ? ' active' : ''}"
                    data-filter="${section.prefix}${escapeHtml(v)}" onclick="toggleSeriesFilter(this.dataset.filter)">${section.icon} ${escapeHtml(v)}</button>
        `).join('');
        if (sectionEl) sectionEl.style.display = '';
    });
}

// Libellé lisible d'une clé de filtre, utilisé pour les badges dans la toolbar
// [catégorie, valeur] d'un filtre actif, pour les puces sous la barre d'outils.
const _FILTER_KEY_CATEGORIES = { 'read:': 'Lecture', 'status:': 'Statut', 'origin:': 'Origine', 'quality:': 'Qualité', 'genre:': 'Genre', 'author:': 'Auteur', 'year:': 'Année', 'tag:': 'Tag' };
const _FILTER_KEY_FIXED = {
    'missing': ['', 'Volumes manquants'], 'oneshot': ['', 'One-shot'], 'ebdz-unmatched': ['', 'Matching EBDZ'],
    'missing-metadata': ['', 'Sans métadonnées'], 'to-read': ['Liste', 'À lire plus tard'], 'favorite': ['Liste', 'Favoris'],
};
function getFilterKeyParts(key) {
    if (_FILTER_KEY_FIXED[key]) return _FILTER_KEY_FIXED[key];
    for (const [prefix, cat] of Object.entries(_FILTER_KEY_CATEGORIES)) {
        if (key.startsWith(prefix)) return [cat, key.slice(prefix.length)];
    }
    return ['', key];
}

function getFilterKeyLabel(key) {
    if (key === 'missing') return '⚠️ Volumes manquants';
    if (key === 'oneshot') return '🔸 One-Shot';
    if (key === 'ebdz-unmatched') return '🎯 Matching EBDZ';
    if (key === 'missing-metadata') return '📄 Sans métadonnées';
    if (key === 'to-read') return '🔖 À lire plus tard';
    if (key === 'favorite') return '♥ Favoris';
    if (key.startsWith('tag:')) return '🏷️ ' + key.slice('tag:'.length);
    if (key.startsWith('read:')) return 'Lecture : ' + key.slice('read:'.length);
    if (key.startsWith('status:')) return 'Statut : ' + key.slice('status:'.length);
    if (key.startsWith('origin:')) return 'Origine : ' + key.slice('origin:'.length);
    if (key.startsWith('quality:')) return 'Qualité : ' + key.slice('quality:'.length);
    for (const section of DYNAMIC_FILTER_SECTIONS) {
        if (key.startsWith(section.prefix)) {
            return `${section.icon} ${key.slice(section.prefix.length)}`;
        }
    }
    return key;
}

// Affiche les filtres actifs sous forme de badges dans la toolbar, juste à côté du
// bouton Filtrer (un badge par filtre, chacun retirable individuellement, plus un
// bouton "Tout effacer" dès qu'il y en a plusieurs)
function updateActiveFilterBadges() {
    const container = document.getElementById('active-filter-badges');
    if (!container) return;

    if (activeFilters.size === 0) {
        container.style.display = 'none';
        container.innerHTML = '';
        return;
    }

    container.style.display = 'inline-flex';
    const pills = [...activeFilters].map(key => {
        const [cat, value] = getFilterKeyParts(key);
        return `
        <span class="active-filter-badge" data-filter-key="${escapeHtml(key)}">
            ${cat ? `<span class="active-filter-badge-cat">${escapeHtml(cat)}</span>` : ''}<span class="active-filter-badge-value">${escapeHtml(value)}</span>
            <button type="button" class="active-filter-badge-clear" onclick="toggleSeriesFilter(this.parentElement.dataset.filterKey)" aria-label="Retirer ce filtre">${svgIcon('x')}</button>
        </span>`;
    }).join('');
    const clearAll = activeFilters.size > 1
        ? `<button type="button" class="active-filter-clear-all" onclick="clearSeriesFilters()">${svgIcon('x')}Tout effacer</button>`
        : '';
    container.innerHTML = pills + clearAll;
}

// Persistance des filtres actifs et du mode de tri d'une bibliothèque dans le
// localStorage (comme seriesViewMode déjà), pour qu'ils survivent à une navigation vers
// une autre page puis un retour, ou à un simple rechargement de la page (F5). Scopé par
// libraryId puisque les filtres dynamiques (genre/auteur/année) sont propres à chaque
// bibliothèque
function getFilterStorageKey(suffix) {
    return `libraryFilters_${libraryId}_${suffix}`;
}

function saveFilterState() {
    try {
        localStorage.setItem(getFilterStorageKey('active'), JSON.stringify([...activeFilters]));
        localStorage.setItem(getFilterStorageKey('sort'), seriesSortMode);
        localStorage.setItem(getFilterStorageKey('sortReversed'), seriesSortReversed ? '1' : '0');
    } catch (e) {
        // localStorage indisponible (navigation privée, quota...): pas bloquant, on
        // continue simplement sans persistance
        console.warn('Impossible de sauvegarder l\'état des filtres:', e);
    }
}

// Restaure les filtres/tri sauvegardés pour cette bibliothèque, appelé une fois au
// chargement de la page, avant le premier appel à loadLibraryData()
function restoreFilterState() {
    try {
        const savedFilters = JSON.parse(localStorage.getItem(getFilterStorageKey('active')) || '[]');
        activeFilters = new Set(Array.isArray(savedFilters) ? savedFilters : []);
        // Lien depuis la recherche du haut de page (?tag=...): filtre sur ce tag seul
        const tagFromUrl = new URLSearchParams(window.location.search).get('tag');
        if (tagFromUrl) {
            activeFilters = new Set([...activeFilters].filter(key => !key.startsWith('tag:')));
            activeFilters.add('tag:' + tagFromUrl);
            saveFilterState();
        }
        // Lien depuis un genre de fiche série (?genre=...)
        const genreFromUrl = new URLSearchParams(window.location.search).get('genre');
        if (genreFromUrl) {
            activeFilters = new Set([...activeFilters].filter(key => !key.startsWith('genre:')));
            activeFilters.add('genre:' + genreFromUrl);
            saveFilterState();
        }
        const savedSort = localStorage.getItem(getFilterStorageKey('sort'));
        if (savedSort && SERIES_SORT_MODES[savedSort]) seriesSortMode = savedSort;
        seriesSortReversed = localStorage.getItem(getFilterStorageKey('sortReversed')) === '1';
    } catch (e) {
        activeFilters = new Set();
    }
    updateSortDropdownActiveButton();
}

function toggleSeriesFilter(key) {
    if (activeFilters.has(key)) {
        activeFilters.delete(key);
    } else {
        activeFilters.add(key);
    }
    refreshFilterDropdownUI();
    saveFilterState();
    filterSeries();
}

// Clic sur un tag dans la recherche du haut de page alors qu'on est déjà sur cette
// bibliothèque : filtre sur ce tag seul sans recharger la page (voir selectHeaderSearchTag).
function applyTagFilterInPlace(tag) {
    applyFilterInPlace('tag', tag);
}

// Filtre « tag » ou « genre » sur cette seule valeur, sans recharger la page.
function applyFilterInPlace(kind, value) {
    activeFilters = new Set([...activeFilters].filter(key => !key.startsWith(kind + ':')));
    activeFilters.add(kind + ':' + value);
    refreshFilterDropdownUI();
    saveFilterState();
    filterSeries();
    const url = new URL(window.location.href);
    url.searchParams.set(kind, value);
    window.history.replaceState(null, '', url);
}

function clearSeriesFilters() {
    activeFilters.clear();
    const titleFilter = document.getElementById('search');
    if (titleFilter) titleFilter.value = '';
    refreshFilterDropdownUI();
    saveFilterState();
    filterSeries();
}

// Boutons de la toolbar déclenchant chacun un dropdown de filtre dédié (Statut/Genre/
// Auteur/Année, cf. templates/library.html): utilisé pour mettre en surbrillance le
// bouton lui-même dès qu'un filtre de sa catégorie est actif, même dropdown fermé
const FILTER_TOOLBAR_BUTTONS = [
    { id: 'status-filter-btn', match: key => key.startsWith('status:') },
    { id: 'origin-filter-btn', match: key => key.startsWith('origin:') },
    { id: 'quality-filter-btn', match: key => key.startsWith('quality:') },
    { id: 'lists-filter-btn', match: key => key === 'to-read' || key === 'favorite' },
    { id: 'read-filter-btn', match: key => key.startsWith('read:') },
    { id: 'genre-filter-btn', match: key => key.startsWith('genre:') },
    { id: 'author-filter-btn', match: key => key.startsWith('author:') },
    { id: 'year-filter-btn', match: key => key.startsWith('year:') }
];

function refreshFilterDropdownUI() {
    // Les items de filtre (data-filter) sont maintenant répartis sur plusieurs menus
    // (un par catégorie) au lieu d'un seul menu géant: on les cible tous globalement,
    // le sélecteur reste sans ambiguïté puisque seuls ces items portent data-filter.
    document.querySelectorAll('.toolbar-dropdown-item[data-filter]').forEach(btn => {
        btn.classList.toggle('active', activeFilters.has(btn.dataset.filter));
    });
    FILTER_TOOLBAR_BUTTONS.forEach(({ id, match }) => {
        const btn = document.getElementById(id);
        if (btn) btn.classList.toggle('toolbar-btn-filter-active', [...activeFilters].some(match));
    });
    updateActiveFilterBadges();
}

// Met à jour l'état visuel (classe active) des options du menu Ordonner d'après
// seriesSortMode, sans ouvrir/fermer le menu (utilisé à la fois par setSeriesSortMode et
// par restoreFilterState au chargement de la page)
function updateSortDropdownActiveButton() {
    const mode = SERIES_SORT_MODES[seriesSortMode] || SERIES_SORT_MODES.alpha;
    const descending = mode.desc !== seriesSortReversed;
    // Flèche au trait (même jeu d'icônes que la barre d'outils) plutôt que ↑/↓ en texte.
    const arrowPath = descending
        ? '<path d="M12 5v14" /><path d="m19 12-7 7-7-7" />'
        : '<path d="m5 12 7-7 7 7" /><path d="M12 19V5" />';
    const arrow = `<span class="sort-direction" aria-label="${descending ? 'décroissant' : 'croissant'}"><svg class="icon" xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">${arrowPath}</svg></span>`;
    document.querySelectorAll('#sort-dropdown-menu .toolbar-dropdown-item').forEach(btn => {
        const active = btn.dataset.sort === seriesSortMode;
        btn.classList.toggle('active', active);
        btn.querySelector('.sort-direction')?.remove();
        if (active) btn.insertAdjacentHTML('beforeend', arrow);
    });
    const label = document.getElementById('series-sort-label');
    if (label) label.innerHTML = `${escapeHtml(mode.label)}${arrow}`;
}

function setSeriesSortMode(mode) {
    // Même critère recliqué : on inverse le sens (plus populaire / moins populaire...).
    seriesSortReversed = mode === seriesSortMode ? !seriesSortReversed : false;
    seriesSortMode = mode;
    updateSortDropdownActiveButton();
    toggleToolbarDropdown('sort-dropdown-menu');
    saveFilterState();
    filterSeries();
}

// "le bouton recharger c'est hyper lent. ca fait un scan en cours. alors que ca devrait
// juste recharger la bibliotheque" - un rechargement doit juste rejouer loadLibraryData
// (relit la BD, déjà tenue à jour par pollLibraryFreshness/le scheduler d'import
// automatique) plutôt que scanLibrary/POST /api/scan/<id> (relit CHAQUE fichier sur
// disque - page_count/ComicInfo/couverture - lent sur une grosse bibliothèque). Un vrai
// scan disque reste accessible depuis /?all=1 (bouton "Scanner" de index.js) pour le cas
// où un fichier a été déposé manuellement en dehors du pipeline d'import.
async function reloadLibraryData(buttonEl) {
    if (buttonEl) buttonEl.disabled = true;
    try {
        await loadLibraryData();
    } finally {
        if (buttonEl) buttonEl.disabled = false;
    }
}

async function waitForScanJob(jobId) {
    while (true) {
        await new Promise(resolve => setTimeout(resolve, 1500));
        const response = await fetch(`/api/scan/jobs/${encodeURIComponent(jobId)}`);
        if (!response.ok) throw new Error('Impossible de suivre le scan');
        const payload = await response.json();
        const job = payload.job;
        if (job.status === 'running') continue;
        if (job.status === 'succeeded') return job.result || {};
        throw new Error(job.error || 'Scan interrompu');
    }
}

async function scanLibrary(passedLibraryId, forceFull, buttonEl) {
    // Support deux modes d'appel:
    // 1. Depuis library.html: sans libraryId, utilise le libraryId global; buttonEl est
    //    passé explicitement par le bouton (via "this") plutôt que de dépendre de
    //    l'event global implicite, qui peut ne plus être fiable une fois qu'on est dans
    //    une fonction async (ex: après un confirm() imbriqué) et laisser le bouton
    //    bloqué sur "Scan en cours..." si jamais il ne pointe plus vers le bon élément
    // 2. Depuis index.html: avec libraryId en paramètre, pas de bouton à mettre à jour
    // forceFull: scan complet (ré-extrait page_count/ComicInfo.xml/couverture de tous les
    // fichiers, même inchangés) au lieu du scan rapide par défaut (fichiers nouveaux/modifiés uniquement)

    let libId = passedLibraryId || libraryId;

    if (!libId) {
        alert('❌ Erreur: Aucune bibliothèque sélectionnée');
        return;
    }

    const scanUrl = `/api/scan/${libId}${forceFull ? '?force=1' : ''}`;

    // Vérifier si on est sur library.html en regardant si l'élément series-grid existe
    const isLibraryPage = document.getElementById('series-grid') !== null;

    if (isLibraryPage && buttonEl) {
        // Mode library.html: bouton "Scanner"/"Scan complet" de la toolbar
        const button = buttonEl;
        const originalHtml = button.innerHTML;
        button.disabled = true;
        button.innerHTML = '<span class="toolbar-btn-icon">⏳</span><span class="toolbar-btn-label">Scan en cours...</span>';

        try {
            const response = await fetch(scanUrl, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({})
            });

            const started = await response.json();

            if (started.success) {
                await waitForScanJob(started.job_id);
                await loadLibraryData();
            } else {
                alert('❌ Erreur: ' + (data.error || 'Erreur inconnue'));
            }
        } catch (error) {
            alert('❌ Erreur de connexion: ' + error.message);
        } finally {
            button.disabled = false;
            button.innerHTML = originalHtml;
        }
    } else {
        // Mode index.html: le bouton "Scanner" sur la liste des bibliothèques
        if (!confirm('Voulez-vous scanner cette bibliothèque ? Cela peut prendre du temps.')) {
            return;
        }

        try {
            const response = await fetch(scanUrl, { method: 'POST' });
            const started = await response.json();

            if (started.success) {
                const result = await waitForScanJob(started.job_id);
                alert(`✅ Scan terminé ! ${result.series_count} séries trouvées.`);
                location.reload();
            } else {
                alert('❌ Erreur: ' + (data.error || 'Erreur inconnue'));
            }
        } catch (error) {
            alert('❌ Erreur: ' + error.message);
        }
    }
}

async function scanSeries(seriesId, forceFull) {
    // forceFull: scan complet (ré-extrait page_count/ComicInfo.xml/couverture de tous
    // les volumes, même inchangés) au lieu du scan rapide par défaut (ne retraite que
    // les fichiers nouveaux/modifiés depuis le dernier scan)
    setSeriesActionsGearBusy(seriesId, true);
    try {
        const url = `/api/scan/series/${seriesId}${forceFull ? '?force=1' : ''}`;
        const response = await fetch(url, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' }
        });

        const started = await response.json();
        const data = started.success ? await waitForScanJob(started.job_id) : started;

        if (started.success && data.deleted) {
            // Le répertoire n'existe plus: la série a été supprimée de la base. On ne
            // peut plus afficher sa page de détail, retour à la bibliothèque
            alert('🗑️ ' + data.message);
            const libId = (currentSeriesDetail && currentSeriesDetail.library && currentSeriesDetail.library.id) || libraryId;
            window.location.href = libId ? `/library/${libId}` : '/';
        } else if (started.success) {
            // Recharger la vue de détail en place pour voir les changements - seulement
            // si on est bien sur la page de détail (#modal-body n'existe pas quand ce
            // bouton est déclenché depuis l'overlay au survol d'une affiche de la grille)
            if (document.getElementById('modal-body')) {
                await renderSeriesDetail(seriesId);
            } else if (typeof loadLibraryData === 'function') {
                loadLibraryData();
            }
        } else {
            alert('❌ Erreur: ' + (data.error || 'Erreur inconnue'));
            setSeriesActionsGearBusy(seriesId, false);
        }
    } catch (error) {
        alert('❌ Erreur de connexion: ' + error.message);
        setSeriesActionsGearBusy(seriesId, false);
    }
}

function triggerSeriesFileUpload(seriesId, forcedVolumeOverride) {
    let input = document.getElementById('series-file-upload-input');
    if (!input) {
        input = document.createElement('input');
        input.type = 'file';
        input.id = 'series-file-upload-input';
        input.accept = '.cbz,.cbr,.zip,.rar,.pdf';
        input.style.display = 'none';
        document.body.appendChild(input);
    }
    input.value = '';
    input.onchange = () => {
        if (input.files && input.files[0]) {
            uploadSeriesFile(seriesId, input.files[0], forcedVolumeOverride);
        }
    };
    input.click();
}

// Un fichier envoyé sans numéro de tome reconnu ("pour une série avec volume ajouter un
// fichier ça va où?") demande confirmation plutôt que de s'insérer à l'aveugle comme
// édition sans numéro - même liste de tomes connus de la série (possédés ou emplacements
// réservés Bédéthèque) que le sélecteur équivalent de la page /import (voir
// updateVolumeOverrideVisibility/buildVolumeOverride dans import.js), reconstruite ici en
// modale légère créée à la demande. Retourne un objet volume_override (vide si "sans
// numéro" délibérément choisi), ou null si l'utilisateur annule.
// Résolveur de la promesse en cours (voir cleanup ci-dessous) - permis à
// closeUploadVolumeConfirmModal (fermeture par ✕/Échap/clic sur le fond, voir
// MODAL_CLOSE_FUNCTIONS dans nav.js) de résoudre proprement en "annulé" au lieu de
// laisser _confirmUploadVolumeSlot en attente indéfiniment (uploadSeriesFile resterait
// alors bloqué en plein milieu, toast/état "busy" jamais nettoyés)
let _uploadVolumeConfirmResolve = null;

function closeUploadVolumeConfirmModal() {
    const modal = document.getElementById('upload-volume-confirm-modal');
    if (modal) modal.classList.remove('active');
    if (_uploadVolumeConfirmResolve) {
        const resolve = _uploadVolumeConfirmResolve;
        _uploadVolumeConfirmResolve = null;
        resolve(null);
    }
}

async function _confirmUploadVolumeSlot(seriesId, fileData) {
    const parsed = fileData.parsed;
    const isAmbiguous = parsed.volume == null && !parsed.is_integral && !parsed.is_hs && !parsed.is_episode;
    if (!isAmbiguous) return {};

    let volumes = [];
    try {
        const resp = await fetch(`/api/series/${seriesId}/volumes`);
        volumes = await resp.json();
    } catch (e) {
        volumes = [];
    }

    return new Promise(resolve => {
        let modal = document.getElementById('upload-volume-confirm-modal');
        if (!modal) {
            modal = document.createElement('div');
            modal.id = 'upload-volume-confirm-modal';
            modal.className = 'modal';
            document.body.appendChild(modal);
        }

        // Libellé partagé, voir buildVolumeOptionLabel (nav.js) - dernière des 4 copies de
        // cette construction à être consolidée (voir _bdVolumeOptionLabel/
        // _manualEditVolumeOptionLabel dans ce même fichier).
        const optionsHtml = volumes.map((v, index) =>
            `<option value="${index}">${escapeHtml(buildVolumeOptionLabel(v, { showOwned: true }))}</option>`
        ).join('');

        modal.innerHTML = `
            <div class="modal-content" style="max-width:480px;">
                <span class="close-modal" id="upload-volume-confirm-x">×</span>
                <h2 class="modal-title">Quel tome est-ce ?</h2>
                <p class="modal-subtitle">« ${escapeHtml(fileData.filename)} » ne précise pas de numéro de tome reconnu.</p>
                <div class="form-group">
                    <select id="upload-volume-confirm-slot">
                        ${optionsHtml}
                        <option value="manual">Autre : nouveau tome, intégrale, HS…</option>
                        <option value="none">Sans numéro (édition unique)</option>
                    </select>
                    <div id="upload-volume-confirm-manual" style="display:none; margin-top:8px;">
                        <select id="upload-volume-confirm-type">
                            <option value="volume">Tome numéroté</option>
                            <option value="integral">Intégrale</option>
                            <option value="hs">Hors-série</option>
                            <option value="episode">Épisode</option>
                        </select>
                        <input type="number" id="upload-volume-confirm-number" placeholder="Numéro" style="margin-top:6px;">
                    </div>
                </div>
                <div class="form-actions">
                    <button class="btn btn-neutral-sm" id="upload-volume-confirm-cancel">Annuler l'ajout</button>
                    <button class="btn btn-success" id="upload-volume-confirm-ok">Valider</button>
                </div>
            </div>
        `;
        modal.classList.add('active');

        document.getElementById('upload-volume-confirm-slot').onchange = function() {
            document.getElementById('upload-volume-confirm-manual').style.display = this.value === 'manual' ? 'block' : 'none';
        };

        _uploadVolumeConfirmResolve = resolve;
        const cleanup = (result) => {
            modal.classList.remove('active');
            _uploadVolumeConfirmResolve = null;
            resolve(result);
        };
        document.getElementById('upload-volume-confirm-x').onclick = () => cleanup(null);
        document.getElementById('upload-volume-confirm-cancel').onclick = () => cleanup(null);
        document.getElementById('upload-volume-confirm-ok').onclick = () => {
            const slot = document.getElementById('upload-volume-confirm-slot').value;
            if (slot === 'none') { cleanup({}); return; }
            if (slot === 'manual') {
                const type = document.getElementById('upload-volume-confirm-type').value;
                const raw = document.getElementById('upload-volume-confirm-number').value.trim();
                const number = raw === '' ? null : parseInt(raw, 10);
                if (type === 'volume') cleanup({ volume: number, is_integral: false, integral_number: null, is_hs: false, hs_number: null, is_episode: false, episode_number: null });
                else if (type === 'integral') cleanup({ volume: null, is_integral: true, integral_number: number, is_hs: false, hs_number: null, is_episode: false, episode_number: null });
                else if (type === 'hs') cleanup({ volume: null, is_integral: false, integral_number: null, is_hs: true, hs_number: number, is_episode: false, episode_number: null });
                else cleanup({ volume: null, is_integral: false, integral_number: null, is_hs: false, hs_number: null, is_episode: true, episode_number: number });
                return;
            }
            const v = volumes[parseInt(slot, 10)];
            cleanup({
                volume: v.volume_number != null ? v.volume_number : null,
                is_integral: !!v.is_integral,
                integral_number: v.integral_number != null ? v.integral_number : null,
                is_hs: !!v.is_hs,
                hs_number: v.hs_number != null ? v.hs_number : null,
                is_episode: !!v.is_episode,
                episode_number: v.episode_number != null ? v.episode_number : null
            });
        };
    });
}

// Envoi d'un fichier avec progression (fetch n'expose pas l'avancement d'un envoi): XMLHttpRequest, mise à jour au
// plus quatre fois par seconde et seulement quand le pourcentage change (le toast est persisté à chaque mise à jour).
async function _uploadWithProgress(url, formData, onProgress) {
    // XMLHttpRequest ne passe pas par le fetch de nav.js qui ajoute le jeton de sécurité: on l'ajoute ici
    // (sans lui, le serveur répond « Jeton de sécurité manquant ou invalide »).
    const csrfToken = await window.getCsrfToken();
    return new Promise((resolve, reject) => {
        const request = new XMLHttpRequest();
        let lastPercent = -1;
        let lastUpdate = 0;
        request.upload.onprogress = event => {
            if (!event.lengthComputable) return;
            const percent = Math.min(100, Math.floor(event.loaded * 100 / event.total));
            const now = Date.now();
            if (percent === lastPercent || (percent < 100 && now - lastUpdate < 250)) return;
            lastPercent = percent;
            lastUpdate = now;
            onProgress({ loaded: event.loaded, total: event.total, percent });
        };
        request.onload = () => {
            try {
                resolve(JSON.parse(request.responseText));
            } catch (error) {
                // Réponse non JSON: souvent le serveur web devant Bullarr (taille maximale, délai dépassé).
                reject(new Error(request.status === 413
                    ? 'fichier trop volumineux pour le serveur web'
                    : `réponse inattendue du serveur (HTTP ${request.status})`));
            }
        };
        request.onerror = () => reject(new Error('connexion interrompue pendant l\'envoi'));
        request.ontimeout = () => reject(new Error('délai dépassé pendant l\'envoi'));
        request.open('POST', url);
        request.setRequestHeader('X-CSRF-Token', csrfToken);
        request.send(formData);
    });
}

async function uploadSeriesFile(seriesId, file, forcedVolumeOverride) {
    setSeriesActionsGearBusy(seriesId, true);
    showToast('series-upload', `Envoi de « ${file.name} »...`, { icon: 'upload' });

    try {
        const formData = new FormData();
        formData.append('file', file);

        const uploadData = await _uploadWithProgress(`/api/series/${seriesId}/upload-file`, formData, progress => {
            const sizes = `${formatBytes(progress.loaded)} / ${formatBytes(progress.total)}`;
            showToast('series-upload', progress.percent >= 100
                ? `« ${file.name} » envoyé (${sizes}) : traitement par le serveur...`
                : `Envoi de « ${file.name} » : ${progress.percent} % (${sizes})`, { icon: 'upload' });
        });

        if (!uploadData.success) {
            alert('❌ Erreur: ' + (uploadData.error || "Échec de l'envoi"));
            return;
        }

        const volumeOverride = forcedVolumeOverride || await _confirmUploadVolumeSlot(seriesId, uploadData.file);
        if (volumeOverride === null) {
            // Annulé: le fichier envoyé reste orphelin dans _uploads/<series_id>/ sans ce
            // nettoyage explicite (jamais réintégré au scan normal, voir upload_series_file)
            await fetch('/api/import/file', {
                method: 'DELETE',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    import_root: uploadData.file.import_root,
                    relative_path: uploadData.file.relative_path
                })
            }).catch(() => {});
            showToast('series-upload', 'Ajout annulé', { icon: 'info', autoHideMs: 3000 });
            return;
        }
        if (Object.keys(volumeOverride).length > 0) {
            uploadData.file.destination.volume_override = volumeOverride;
        }

        // Le fichier envoyé est déjà rattaché à cette série (destination pré-remplie par
        // le serveur, voir upload_series_file) - réutilise tel quel le pipeline d'import
        // existant (dédoublonnage par format, conversion cbr->cbz, ComicInfo, scan Komga)
        // au lieu d'en dupliquer la logique ici.
        showToast('series-upload', `Import de « ${file.name} »...`, { icon: 'download' });
        const importResponse = await fetch('/api/import/execute', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ files: [uploadData.file] })
        });
        const importData = await importResponse.json();

        if (!importData.success) {
            alert('❌ Erreur: ' + (importData.error || "Échec de l'import"));
            return;
        }
        if (importData.failed_count > 0) {
            const failure = (importData.failures && importData.failures[0]) || {};
            alert(`❌ Échec de l'import: ${failure.error || 'erreur inconnue'}`);
            return;
        }

        showToast('series-upload', '✅ Fichier ajouté', { icon: 'check', autoHideMs: 4000 });
        await renderSeriesDetail(seriesId);
    } catch (error) {
        alert(`❌ Erreur de connexion: ${error.message}`);
    } finally {
        dismissToast('series-upload');
        setSeriesActionsGearBusy(seriesId, false);
    }
}

// Enregistre la liste complète des tags d'une série, puis met à jour la fiche et la liste
async function saveSeriesTags(seriesId, tags) {
    const response = await fetch(`/api/series/${seriesId}/tags`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ tags })
    });
    const data = await response.json();
    if (!response.ok || data.error) throw new Error(data.error || 'Erreur inconnue');
    const item = seriesData.find(s => s.id === seriesId);
    if (item) item.tags = data.tags;
    if (currentSeriesDetail && currentSeriesDetail.id === seriesId) currentSeriesDetail.tags = data.tags;
    return data.tags;
}

// Chips « tag × » de la fenêtre des tags d'une série
function _seriesTagChipsHtml(seriesId, tags) {
    const libId = currentSeriesDetail && currentSeriesDetail.id === seriesId
        ? (currentSeriesDetail.library?.id ?? currentSeriesDetail.library_id ?? null) : null;
    return tags.map(tag => `<span class="overview-tag series-tag-editable"><a class="series-tag-link" href="${libId != null ? `/library/${libId}?tag=${encodeURIComponent(tag)}` : '#'}" onclick="return openTagFilter('${escapeForAttribute(tag)}', event, ${libId ?? 'null'})" data-tooltip="Voir les séries avec ce tag">${escapeHtml(tag)}</a><button type="button" class="series-tag-remove" onclick="removeSeriesTag(${seriesId}, '${escapeForAttribute(tag)}', event)" data-tooltip="Supprimer le tag « ${escapeHtml(tag)} »" aria-label="Supprimer le tag ${escapeHtml(tag)}">×</button></span>`).join('');
}

// Met à jour la fenêtre des tags et le compteur « Tags (n) » sans reconstruire la fiche:
// la page ne bouge pas, la fenêtre reste ouverte.
function _refreshSeriesTagsEditor(seriesId, tags) {
    const menu = document.getElementById(`series-tags-menu-${seriesId}`);
    if (!menu) return;
    const list = menu.querySelector('.series-detail-tags-list');
    if (list) list.innerHTML = _seriesTagChipsHtml(seriesId, tags);
    // Par id : à l'ouverture, le menu est déplacé dans <body> (toggleToolbarDropdown), son
    // parent n'est plus la fiche et querySelector réécrivait le bouton « Liens » à la place.
    const trigger = document.getElementById(`series-tags-trigger-${seriesId}`);
    if (trigger) trigger.innerHTML = `${svgIcon('tag')} Tags (${tags.length})`;
    const input = document.getElementById(`series-tag-input-${seriesId}`);
    if (input) {
        input.value = '';
        input.focus();
    }
}

async function addSeriesTag(seriesId, event) {
    if (event) event.stopPropagation();
    const input = document.getElementById(`series-tag-input-${seriesId}`);
    const tag = String(input ? input.value : '').trim().toLowerCase().replace(/\s+/g, '-');
    if (!tag) return;
    const current = (currentSeriesDetail && currentSeriesDetail.id === seriesId ? currentSeriesDetail.tags : null) || [];
    if (current.includes(tag)) {
        if (input) input.value = '';
        return;
    }
    try {
        const updated = await saveSeriesTags(seriesId, [...current, tag]);
        _refreshSeriesTagsEditor(seriesId, updated);
    } catch (error) {
        alert('❌ Erreur: ' + error.message);
    }
}

// Fenêtre Tags : l'IA propose des tags pour cette série ; un clic sur une proposition l'ajoute.
const _aiTagSuggestions = {};

function _renderAiTagSuggestions(seriesId) {
    const box = document.getElementById(`series-tag-ai-result-${seriesId}`);
    if (!box) return;
    const tags = _aiTagSuggestions[seriesId] || [];
    box.hidden = false;
    box.innerHTML = tags.length
        ? `<div class="series-tag-ai-head"><span>Propositions de l'IA</span>${tags.length > 1 ? `<button type="button" class="series-tag-ai-all" onclick="addAllAiSuggestedTags(${seriesId}, event)">Tout ajouter</button>` : ''}</div>
           <div class="series-tag-ai-list">${tags.map(tag => `<button type="button" class="series-tag-ai-chip" onclick="addAiSuggestedTag(${seriesId}, '${escapeForAttribute(tag)}', event)" data-tooltip="Ajouter « ${escapeHtml(tag)} »">+ ${escapeHtml(tag)}</button>`).join('')}</div>`
        : '<p class="series-tag-ai-empty">Rien à ajouter : l\'IA ne propose pas d\'autre tag.</p>';
}

async function suggestSeriesTagsWithAi(seriesId, event) {
    if (event) event.stopPropagation();
    const btn = document.getElementById(`series-tag-ai-btn-${seriesId}`);
    const box = document.getElementById(`series-tag-ai-result-${seriesId}`);
    if (btn) { btn.disabled = true; btn.classList.add('is-busy'); }
    if (box) { box.hidden = false; box.innerHTML = '<p class="series-tag-ai-empty">L\'IA réfléchit…</p>'; }
    try {
        const response = await fetch(`/api/ai/series/${seriesId}/suggest`, { method: 'POST' });
        const data = await response.json().catch(() => ({}));
        if (!response.ok || !data.success) throw new Error(data.error || `HTTP ${response.status}`);
        _aiTagSuggestions[seriesId] = data.tags || [];
        _renderAiTagSuggestions(seriesId);
    } catch (error) {
        if (box) box.innerHTML = `<p class="series-tag-ai-error">${escapeHtml(error.message)}</p>`;
    } finally {
        if (btn) { btn.disabled = false; btn.classList.remove('is-busy'); }
    }
}

async function _addSeriesTagsFromAi(seriesId, tags) {
    const current = (currentSeriesDetail && currentSeriesDetail.id === seriesId ? currentSeriesDetail.tags : null) || [];
    const merged = [...current, ...tags.filter(tag => !current.includes(tag))];
    try {
        const updated = await saveSeriesTags(seriesId, merged);
        _aiTagSuggestions[seriesId] = (_aiTagSuggestions[seriesId] || []).filter(tag => !updated.includes(tag));
        _refreshSeriesTagsEditor(seriesId, updated);
        _renderAiTagSuggestions(seriesId);
    } catch (error) {
        alert('❌ Erreur: ' + error.message);
    }
}

function addAiSuggestedTag(seriesId, tag, event) {
    if (event) event.stopPropagation();
    return _addSeriesTagsFromAi(seriesId, [tag]);
}

function addAllAiSuggestedTags(seriesId, event) {
    if (event) event.stopPropagation();
    return _addSeriesTagsFromAi(seriesId, _aiTagSuggestions[seriesId] || []);
}

async function removeSeriesTag(seriesId, tag, event) {
    if (event) event.stopPropagation();
    const current = (currentSeriesDetail && currentSeriesDetail.id === seriesId ? currentSeriesDetail.tags : null) || [];
    try {
        const updated = await saveSeriesTags(seriesId, current.filter(existing => existing !== tag));
        _refreshSeriesTagsEditor(seriesId, updated);
    } catch (error) {
        alert('❌ Erreur: ' + error.message);
    }
}

// Bascule « à lire plus tard » ou « favori » d'une série, puis met à jour la fiche et la liste
// « Marquer comme lu / non lu » : un tome, ou tous les tomes possédés d'une série.
async function _postReadStatus(url, read) {
    const response = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ read })
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok || !data.success) throw new Error(data.error || 'Erreur inconnue');
    return data;
}

function _volumeReadMenuItemHtml(v) {
    return v.komga_read_completed
        ? `<button type="button" class="toolbar-dropdown-item" onclick="setVolumeReadStatus(${v.id}, false)">${svgIcon('undo')} Marquer comme non lu</button>`
        : `<button type="button" class="toolbar-dropdown-item" onclick="setVolumeReadStatus(${v.id}, true)">${svgIcon('check-check')} Marquer comme lu</button>`;
}

// Upscaling hors ligne depuis la molette de la série : tous les tomes cbz en basse
// définition d'un coup (modèle choisi dans Actions → Upscaling), annulation, et retour aux
// versions SD gardées.
const _SERIES_UPSCALE_BUSY = ['queued', 'running'];

function _seriesUpscaleGroups(data) {
    const owned = (data.volumes || []).filter(v => v.filepath);
    const busy = owned.filter(v => _SERIES_UPSCALE_BUSY.includes(v.upscale_status));
    const eligible = owned.filter(v => {
        const side = Math.max(v.page_width || 0, v.page_height || 0);
        return !v.sd_backup && !_SERIES_UPSCALE_BUSY.includes(v.upscale_status)
            && (v.format || '').toLowerCase() === 'cbz' && side > 0 && side <= _lowDefMaxSide();
    });
    const restorable = owned.filter(v => v.sd_backup && !_SERIES_UPSCALE_BUSY.includes(v.upscale_status));
    // « Tomes lourds » : mêmes critères que la page Upscaling (plus de 3 Mo par page, ou pages
    // de plus de 3200 px) ; la molette d'un tome permet aussi de réduire un tome moins lourd.
    const reducible = owned.filter(v => !_volumeDownscaleBlocked(v)
        && (bullarrIsHeavyVolume(v) || Math.max(v.page_width || 0, v.page_height || 0) > Math.max(...(window.BULLARR_DOWNSCALE_CHOICES || [3200]))));
    return { busy, eligible, restorable, reducible };
}

// Réduction d'un tome trop lourd : raison pour laquelle il ne peut pas l'être, sinon ''.
function _volumeDownscaleBlocked(v) {
    const side = Math.max(v.page_width || 0, v.page_height || 0);
    const choices = typeof bullarrDownscaleChoices === 'function' ? bullarrDownscaleChoices() : [2000, 2400, 2800, 3200];
    const smallest = choices.length ? Math.min(...choices) : 0;
    const heavy = typeof bullarrIsHeavyVolume === 'function' && bullarrIsHeavyVolume(v);
    const perPage = v.page_count && v.file_size ? v.file_size / v.page_count / 1048576 : 0;
    if (_SERIES_UPSCALE_BUSY.includes(v.upscale_status)) return 'Traitement en cours pour ce tome';
    if (v.sd_backup) return v.backup_kind === 'downscale'
        ? 'Déjà réduit : restaurez d\'abord l\'original, ou supprimez-le depuis la page Upscaling'
        : 'Tome upscalé : restaurez d\'abord la version SD';
    if ((v.format || '').toLowerCase() !== 'cbz') return 'Seuls les tomes cbz peuvent être réduits : convertissez-le d\'abord en cbz';
    if (!side) return 'Définition des pages pas encore mesurée';
    if (!smallest) return 'Aucune définition de réduction au-dessus du seuil de basse définition';
    if (side <= smallest && !heavy) {
        return `Rien à réduire : pages de ${side} px (sous ${smallest} px)${perPage ? ` et ${perPage.toLocaleString('fr-FR', { maximumFractionDigits: 1 })} Mo par page en moyenne` : ''}`;
    }
    return '';
}

function _isDownscaleModel(model) {
    return String(model || '').startsWith('downscale:');
}

function _seriesUpscaleMenuItemsHtml(data, seriesId) {
    const { busy, eligible, restorable } = _seriesUpscaleGroups(data);
    const count = n => (n > 1 ? ` (${n} tomes)` : '');
    let html = '';
    if (eligible.length) html += `<button class="toolbar-dropdown-item" onclick="upscaleSeriesVolumes(${seriesId})" title="Agrandit x2 sur le serveur les tomes en basse définition ; les originaux SD sont gardés">${svgIcon('sparkles')} Upscaler en HD${count(eligible.length)}</button>`;
    else if (!busy.length) {
        // Toujours visible : grisé, avec la raison en info-bulle.
        const owned = (data.volumes || []).filter(v => v.filepath);
        const reason = !owned.length ? 'Aucun tome sur le disque'
            : restorable.length === owned.length ? 'Tous les tomes sont déjà upscalés'
            : !owned.some(v => (v.format || '').toLowerCase() === 'cbz') ? 'Seuls les tomes cbz peuvent être upscalés : convertissez-les d\'abord en cbz'
            : `Aucun tome en basse définition : toutes les pages dépassent le seuil de ${_lowDefMaxSide()} px (réglable dans Configuration → Upscaling)`;
        html += `<button type="button" class="toolbar-dropdown-item is-disabled" aria-disabled="true" data-tooltip="${escapeHtml(reason)}" onclick="event.stopPropagation()">${svgIcon('sparkles')} Upscaler en HD</button>`;
    }
    // Réduction des tomes trop lourds : toujours visible, grisée avec la raison sinon.
    const { reducible } = _seriesUpscaleGroups(data);
    if (reducible.length) html += `<button class="toolbar-dropdown-item" onclick="downscaleSeriesVolumes(${seriesId})" title="Réduit sur le serveur les tomes aux pages trop grandes ou trop lourdes">${svgIcon('minimize-2')} Réduire les tomes lourds${count(reducible.length)}</button>`;
    else {
        const owned = (data.volumes || []).filter(v => v.filepath);
        const reasons = owned.map(_volumeDownscaleBlocked);
        const reason = !owned.length ? 'Aucun tome sur le disque'
            : reasons.every(r => r === 'Traitement en cours pour ce tome') ? 'Traitement en cours pour les tomes de la série'
            : !owned.some(v => (v.format || '').toLowerCase() === 'cbz') ? 'Seuls les tomes cbz peuvent être réduits : convertissez-les d\'abord en cbz'
            : owned.every(v => v.sd_backup || _SERIES_UPSCALE_BUSY.includes(v.upscale_status)) ? 'Tous les tomes ont déjà un original gardé (upscalés ou réduits)'
            : `Aucun tome trop lourd : pages de ${Math.max(...(window.BULLARR_DOWNSCALE_CHOICES || [3200]))} px au plus et moins de ${Math.round(window.BULLARR_HEAVY_PAGE_BYTES / 1048576)} Mo par page`;
        html += `<button type="button" class="toolbar-dropdown-item is-disabled" aria-disabled="true" data-tooltip="${escapeHtml(reason)}" onclick="event.stopPropagation()">${svgIcon('minimize-2')} Réduire les tomes lourds</button>`;
    }
    const reducing = busy.length && busy.every(v => _isDownscaleModel(v.upscale_model));
    if (busy.length) html += `<button class="toolbar-dropdown-item" onclick="cancelSeriesUpscale(${seriesId})">${svgIcon('x')} ${reducing ? 'Annuler la réduction' : 'Annuler l\'upscaling'}${count(busy.length)}</button>`;
    const originals = restorable.length && restorable.every(v => v.backup_kind === 'downscale');
    if (restorable.length) html += `<button class="toolbar-dropdown-item" onclick="restoreSeriesSd(${seriesId})" title="Remet les fichiers d'origine gardés à l'upscaling ou à la réduction">${svgIcon('undo')} ${originals ? 'Restaurer l\'original' : 'Restaurer la version SD'}${count(restorable.length)}</button>`;
    return html;
}

async function downscaleSeriesVolumes(seriesId) {
    const data = currentSeriesDetail;
    if (!data || data.id !== seriesId) return;
    const { reducible } = _seriesUpscaleGroups(data);
    if (!reducible.length) return;
    const options = await pickDownscaleOptions(reducible.length > 1 ? `Réduire ${reducible.length} tomes` : 'Réduire ce tome',
        `${reducible.length > 1 ? `Les ${reducible.length} tomes lourds de la série sont réduits` : 'Le tome lourd de la série est réduit'} sur le serveur, un à la fois : les pages plus grandes que la définition choisie sont réduites, les pages lourdes (PNG…) réencodées en JPEG de bonne qualité. Un fichier n'est remplacé que si sa version réduite est plus légère.`, 0);
    if (!options) return;
    try {
        const response = await fetch('/api/upscale/batch', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ volume_ids: reducible.map(v => v.id), downscale: options })
        });
        const result = await response.json();
        if (!result.success) throw new Error(result.error || 'Erreur inconnue');
        const refused = (result.errors || []).length;
        showToast(`series-upscale-${seriesId}`, `${result.queued.length} tome(s) en file d'attente pour la réduction${refused ? `, ${refused} refusé(s) : ${result.errors[0].error}` : ''}.`, { icon: 'minimize-2', href: '/upscaling#heavy' });
        _pollSeriesUpscale(seriesId, result.queued, 'downscale');
        await renderSeriesDetail(seriesId);
    } catch (error) {
        alert('❌ ' + error.message);
    }
}

async function upscaleSeriesVolumes(seriesId) {
    const data = currentSeriesDetail;
    if (!data || data.id !== seriesId) return;
    const { eligible } = _seriesUpscaleGroups(data);
    if (!eligible.length) return;
    const model = await pickUpscaleModel(eligible.length > 1 ? `Upscaler ${eligible.length} tomes en HD` : 'Upscaler ce tome en HD',
        `${eligible.length > 1 ? `Les ${eligible.length} tomes en basse définition de la série sont agrandis` : 'Le tome en basse définition de la série est agrandi'} x2 sur le serveur, un à la fois, puis remplacés par leur version HD. Les originaux sont gardés et restaurables.`);
    if (!model) return;
    try {
        const response = await fetch('/api/upscale/batch', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ volume_ids: eligible.map(v => v.id), model })
        });
        const result = await response.json();
        if (!result.success) throw new Error(result.error || 'Erreur inconnue');
        const refused = (result.errors || []).length;
        showToast(`series-upscale-${seriesId}`, `${result.queued.length} tome(s) en file d'attente pour l'upscaling HD${refused ? `, ${refused} refusé(s) : ${result.errors[0].error}` : ''}.`, { icon: 'sparkles', href: '/upscaling' });
        _pollSeriesUpscale(seriesId, result.queued);
        await renderSeriesDetail(seriesId);
    } catch (error) {
        alert('❌ ' + error.message);
    }
}

async function cancelSeriesUpscale(seriesId) {
    const data = currentSeriesDetail;
    if (!data || data.id !== seriesId) return;
    const { busy } = _seriesUpscaleGroups(data);
    await Promise.all(busy.map(v => fetch(`/api/volumes/${v.id}/upscale`, { method: 'DELETE' }).catch(() => null)));
    showToast(`series-upscale-${seriesId}`, 'Upscaling annulé, les tomes non traités sont inchangés.', { autoHideMs: 4000 });
    await renderSeriesDetail(seriesId);
}

async function restoreSeriesSd(seriesId) {
    const data = currentSeriesDetail;
    if (!data || data.id !== seriesId) return;
    const { restorable } = _seriesUpscaleGroups(data);
    if (!restorable.length) return;
    if (!confirm(`Remettre le fichier d'origine de ${restorable.length > 1 ? `ces ${restorable.length} tomes` : 'ce tome'} ? Les versions HD ou réduites seront supprimées.`)) return;
    const failures = [];
    for (const v of restorable) {
        try {
            const result = await (await fetch(`/api/volumes/${v.id}/upscale/restore`, { method: 'POST' })).json();
            if (!result.success) failures.push(result.error || 'Erreur inconnue');
        } catch (error) {
            failures.push(error.message);
        }
    }
    const done = restorable.length - failures.length;
    showToast(`series-upscale-${seriesId}`, failures.length
        ? `${done} tome(s) remis dans leur version d'origine, ${failures.length} en échec : ${failures[0]}`
        : `${done} tome(s) remis dans leur version d'origine.`, { autoHideMs: failures.length ? 8000 : 4000 });
    await renderSeriesDetail(seriesId);
}

// Un seul toast pour toute la série : tome en cours, page, et tomes restants.
const _seriesUpscalePolls = {};

function _pollSeriesUpscale(seriesId, volumeIds, kind) {
    const reduce = kind === 'downscale';
    clearTimeout(_seriesUpscalePolls[seriesId]);
    _seriesUpscalePolls[seriesId] = setTimeout(async () => {
        let jobs = null;
        try {
            const data = await (await fetch('/api/upscale/jobs')).json();
            jobs = (data.jobs || []).filter(job => volumeIds.includes(job.volume_id));
        } catch (e) { /* nouvel essai plus tard */ }
        const toastId = `series-upscale-${seriesId}`;
        if (jobs === null) { _pollSeriesUpscale(seriesId, volumeIds, kind); return; }
        const pending = jobs.filter(job => _SERIES_UPSCALE_BUSY.includes(job.status));
        const done = jobs.filter(job => job.status === 'done').length;
        const failed = jobs.filter(job => job.status === 'error');
        if (pending.length) {
            const running = pending.find(job => job.status === 'running');
            const position = `${done + failed.length + 1}/${volumeIds.length}`;
            const what = reduce ? 'Réduction' : 'Upscaling HD';
            const text = running ? `${what}, tome ${position} : page ${running.page || 0}/${running.total || '?'}`
                : `${what} : ${pending.length} tome(s) en file d'attente…`;
            showToast(toastId, text, { icon: reduce ? 'minimize-2' : 'sparkles', href: '/upscaling' });
            _pollSeriesUpscale(seriesId, volumeIds, kind);
            return;
        }
        const version = reduce ? 'réduite' : 'HD';
        showToast(toastId, failed.length
            ? `${done} tome(s) remplacé(s) par leur version ${version}, ${failed.length} en échec : ${failed[0].error}`
            : `${done} tome(s) remplacé(s) par leur version ${version}.`, { autoHideMs: failed.length ? 8000 : 6000 });
        if (currentSeriesDetail && currentSeriesDetail.id === seriesId) renderSeriesDetail(seriesId);
    }, 4000);
}

function _seriesReadMenuItemHtml(data) {
    const owned = (data.volumes || []).filter(v => v.filepath);
    if (!owned.length) return '';
    const allRead = owned.every(v => v.komga_read_completed);
    return `<button class="toolbar-dropdown-item" onclick="setSeriesReadStatus(${data.id}, ${!allRead})">${svgIcon(allRead ? 'undo' : 'check-check')} ${allRead ? 'Marquer la série comme non lue' : 'Marquer la série comme lue'}</button>`;
}

// « ça recharge la page, pas besoin » : seuls le badge, la pastille de couverture et les
// libellés des menus des tomes concernés sont mis à jour.
function _applyReadStateInPlace(volumeIds, read) {
    if (!currentSeriesDetail) return;
    const ids = new Set(volumeIds);
    (currentSeriesDetail.volumes || []).forEach(v => {
        if (!ids.has(v.id)) return;
        v.komga_read_completed = read;
        v.komga_read_page = read ? (v.komga_pages_count || v.page_count || v.komga_read_page) : null;
        document.querySelectorAll(`.volume-table-row-checkbox[data-volume-id="${v.id}"]`).forEach(cb => {
            const host = cb.closest('tr, .volume-item');
            if (!host) return;
            host.querySelectorAll('.volume-reading-badge').forEach(e => e.remove());
            const nameEl = host.querySelector('.volume-table-name, .volume-filename');
            if (nameEl) nameEl.insertAdjacentHTML('beforeend', buildVolumeReadingBadgeHtml(v));
            const cover = host.querySelector('.volume-cover-frame') || host.querySelector('.volume-cover-wrapper');
            if (cover) {
                cover.querySelectorAll('.volume-cover-read, .volume-cover-progress').forEach(e => e.remove());
                cover.insertAdjacentHTML('beforeend', buildVolumeCoverReadingHtml(v));
            }
        });
        document.querySelectorAll(`[onclick^="setVolumeReadStatus(${v.id},"]`).forEach(b => { b.outerHTML = _volumeReadMenuItemHtml(v); });
    });
    document.querySelectorAll(`[onclick^="setSeriesReadStatus(${currentSeriesDetail.id},"]`).forEach(b => { b.outerHTML = _seriesReadMenuItemHtml(currentSeriesDetail); });
}

async function setVolumeReadStatus(volumeId, read) {
    try {
        await _postReadStatus(`/api/volumes/${volumeId}/read-status`, read);
        showToast('volume-read-status', read ? 'Tome marqué comme lu' : 'Tome marqué comme non lu', { icon: read ? 'check-check' : 'undo', autoHideMs: 3000 });
        _applyReadStateInPlace([volumeId], read);
    } catch (error) {
        alert('❌ ' + error.message);
    }
}

async function setSeriesReadStatus(seriesId, read) {
    try {
        const data = await _postReadStatus(`/api/series/${seriesId}/read-status`, read);
        const n = data.updated || 0;
        showToast('series-read-status', `${n} ${n > 1 ? 'tomes marqués' : 'tome marqué'} comme ${read ? 'lu' : 'non lu'}${n > 1 ? 's' : ''}`
            + (data.failed ? ` (${data.failed} non rattaché${data.failed > 1 ? 's' : ''} à Komga)` : ''), { icon: read ? 'check-check' : 'undo', autoHideMs: 4000 });
        _applyReadStateInPlace(data.volume_ids || [], read);
    } catch (error) {
        alert('❌ ' + error.message);
    }
}

async function setSeriesReadingList(seriesId, field, value) {
    try {
        const response = await fetch(`/api/series/${seriesId}/reading-lists`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ [field]: value })
        });
        const data = await response.json();
        if (!data.success) throw new Error(data.error || 'Erreur inconnue');
        const item = seriesData.find(s => s.id === seriesId);
        if (item) {
            item.to_read_later = data.to_read_later;
            item.is_favorite = data.is_favorite;
        }
        // La grille n'existe que sur la bibliothèque: sur la fiche série seule, filterSeries plante.
        if (typeof filterSeries === 'function' && document.getElementById('series-grid')) filterSeries();
        // « pourquoi ça recharge la page » : la fiche entière était re-rendue (renderSeriesDetail) ;
        // seuls les badges du titre et les deux entrées du menu changent, mis à jour sur place.
        _applyReadingListsInPlace(seriesId, data);
    } catch (error) {
        alert('❌ Erreur: ' + error.message);
    }
}

function _applyReadingListsInPlace(seriesId, data) {
    if (typeof currentSeriesDetail !== 'undefined' && currentSeriesDetail && Number(currentSeriesDetail.id) === Number(seriesId)) {
        currentSeriesDetail.to_read_later = data.to_read_later;
        currentSeriesDetail.is_favorite = data.is_favorite;
    }
    const titleBox = document.querySelector('.series-detail-title-with-icon');
    if (titleBox) {
        titleBox.querySelectorAll('.series-detail-chip-read-later, .series-detail-chip-favorite').forEach(el => el.remove());
        if (data.to_read_later) titleBox.insertAdjacentHTML('beforeend', `<span class="series-detail-chip series-detail-chip-read-later" data-tooltip="Dans ta liste à lire">${svgIcon('bookmark')} À lire</span>`);
        if (data.is_favorite) titleBox.insertAdjacentHTML('beforeend', `<span class="series-detail-chip series-detail-chip-favorite" data-tooltip="Dans tes favoris">${svgIcon('heart')} Favori</span>`);
    }
    const labels = {
        to_read_later: on => `${svgIcon('bookmark')} ${on ? 'Retirer de « À lire plus tard »' : 'Ajouter à « À lire plus tard »'}`,
        is_favorite: on => `${svgIcon('heart')} ${on ? 'Retirer des favoris' : 'Ajouter aux favoris'}`,
    };
    document.querySelectorAll(`[data-reading-list][onclick^="setSeriesReadingList(${seriesId},"]`).forEach(btn => {
        const field = btn.dataset.readingList;
        const on = !!data[field];
        btn.innerHTML = labels[field](on);
        btn.setAttribute('onclick', `setSeriesReadingList(${seriesId}, '${field}', ${!on})`);
    });
    document.querySelectorAll('.toolbar-dropdown-menu').forEach(el => { el.style.display = 'none'; });
    showToast('series-reading-list', data.is_favorite || data.to_read_later
        ? [data.to_read_later && 'À lire plus tard', data.is_favorite && 'Favori'].filter(Boolean).join(' · ')
        : 'Retirée de tes listes', { icon: data.is_favorite ? 'heart' : 'bookmark', autoHideMs: 2500 });
}

async function toggleOneshot(seriesId) {
    setSeriesActionsGearBusy(seriesId, true);
    try {
        const response = await fetch(`/api/series/${seriesId}/toggle-oneshot`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' }
        });

        const data = await response.json();

        if (data.success) {
            // Recharger la vue de détail pour afficher le nouvel état
            renderSeriesDetail(seriesId);

            // Recharger aussi la liste pour mettre à jour les badges (si on est dans library.html)
            setTimeout(() => {
                if (typeof loadLibraryData === 'function') {
                    loadLibraryData();
                }
            }, 500);
        } else {
            alert('❌ Erreur: ' + (data.error || 'Erreur inconnue'));
            setSeriesActionsGearBusy(seriesId, false);
        }
    } catch (error) {
        alert('❌ Erreur de connexion: ' + error.message);
        setSeriesActionsGearBusy(seriesId, false);
    }
}

async function toggleSeriesCompleteOverride(seriesId) {
    setSeriesActionsGearBusy(seriesId, true);
    try {
        const response = await fetch(`/api/series/${seriesId}/toggle-complete-override`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' }
        });

        const data = await response.json();

        if (data.success) {
            renderSeriesDetail(seriesId);
            setTimeout(() => {
                if (typeof loadLibraryData === 'function') {
                    loadLibraryData();
                }
            }, 500);
        } else {
            alert('❌ Erreur: ' + (data.error || 'Erreur inconnue'));
            setSeriesActionsGearBusy(seriesId, false);
        }
    } catch (error) {
        alert('❌ Erreur de connexion: ' + error.message);
        setSeriesActionsGearBusy(seriesId, false);
    }
}

// Bascule la surveillance "façon Sonarr" d'une série (table missing_volume_monitor,
// voir MissingVolumeDetector.create_monitor_entry côté Flask) - réutilise l'endpoint
// existant de /missing-monitor plutôt que d'en créer un dédié à la fiche série.
// auto_download_enabled n'est jamais activé depuis ce bouton: le téléchargement reste
// toujours une action manuelle (bouton par résultat de recherche), voir searchMissingVolume.
async function toggleSeriesMonitor(seriesId, currentlyMonitored) {
    const btn = document.getElementById(`monitor-btn-${seriesId}`);
    if (btn) btn.disabled = true;
    try {
        const response = await fetch(`/api/missing-monitor/series/${seriesId}/monitor`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ enabled: !currentlyMonitored })
        });
        const data = await response.json();
        if (data.success) {
            // Mutation locale uniquement : icône/label/tooltip du bouton, sans
            // recharger ni rerendre toute la fiche série (voir demande utilisateur).
            const monitoredNow = !!data.monitored;
            if (btn) {
                btn.setAttribute('onclick', `toggleSeriesMonitor(${seriesId}, ${monitoredNow ? 'true' : 'false'})`);
                btn.setAttribute('data-tooltip', monitoredNow
                    ? 'Série surveillée: recherche EBDZ/Prowlarr des tomes manquants active'
                    : 'Activer la surveillance de cette série (recherche EBDZ/Prowlarr des tomes manquants)');
                const iconEl = btn.querySelector('.toolbar-btn-icon');
                const labelEl = btn.querySelector('.toolbar-btn-label');
                if (iconEl) iconEl.innerHTML = svgIcon(monitoredNow ? 'eye' : 'eye-off');
                if (labelEl) labelEl.textContent = monitoredNow ? 'Surveillé' : 'Surveiller';
                if (typeof currentSeriesDetail !== 'undefined' && currentSeriesDetail && currentSeriesDetail.id === seriesId) {
                    currentSeriesDetail.monitored = monitoredNow;
                }
                btn.disabled = false;
            }
        } else {
            alert('❌ Erreur: ' + (data.error || 'Erreur inconnue'));
            if (btn) btn.disabled = false;
        }
    } catch (error) {
        alert('❌ Erreur de connexion: ' + error.message);
        if (btn) btn.disabled = false;
    }
}

async function deleteSeries(seriesId) {
    // currentSeriesDetail est déjà chargé pour la série affichée (renderSeriesDetail),
    // on l'utilise pour retrouver le titre exact et la bibliothèque d'origine sans
    // requête supplémentaire. Repli sur seriesData (liste de la page bibliothèque, voir
    // buildQuickActionsHtml) quand l'appel vient de la grille/du tableau plutôt que de la
    // fiche série - sans lui le dialogue de confirmation affichait juste "#123" au lieu
    // du vrai titre.
    const series = (currentSeriesDetail && currentSeriesDetail.id === seriesId)
        ? currentSeriesDetail
        : (typeof seriesData !== 'undefined' ? seriesData.find(s => s.id === seriesId) : null);
    const title = series ? series.title : `#${seriesId}`;

    // Action irréversible (supprime aussi les fichiers du disque): simple confirm(),
    // sans exiger de retaper le titre
    if (!confirm(`⚠️ Action irréversible : supprime définitivement "${title}" ET tous ses fichiers du disque.\n\nConfirmer la suppression ?`)) {
        return;
    }

    try {
        const response = await fetch(`/api/series/${seriesId}`, { method: 'DELETE' });
        const data = await response.json();

        if (data.success) {
            alert(`🗑️ "${title}" supprimée définitivement.`);
            const libId = data.library_id || (series && series.library && series.library.id) || libraryId;
            window.location.href = libId ? `/library/${libId}` : '/';
        } else {
            alert('❌ Erreur: ' + (data.error || 'Erreur inconnue'));
        }
    } catch (error) {
        alert('❌ Erreur de connexion: ' + error.message);
    }
}

// Ouvre la page dédiée au détail d'une série (au lieu d'une fenêtre modale)
function viewSeries(seriesId) {
    window.location.href = `/series/${seriesId}`;
}

// Navigation ⬅️/➡️ (et raccourci clavier ←/→) SANS rechargement complet de page -
// contrairement à viewSeries ci-dessus, utilisé partout ailleurs (bibliothèque,
// recherche, découvrir) pour ouvrir une fiche série la première fois, où un vrai
// changement de page reste approprié (contexte/scripts différents). Ici on reste sur la
// même page: renderSeriesDetail refait déjà tout le travail utile (fetch + reconstruction
// du DOM, y compris la lecture du cache sessionStorage préchargé) - il ne manquait que la
// gestion d'URL/historique pour que ⬅️/➡️ n'aient plus besoin d'un aller-retour navigateur
// complet (chargement HTML/CSS/JS) pour un simple changement de série.
async function navigateToSeriesInPage(seriesId) {
    // Un rechargement complet remettait ces deux choses à zéro gratuitement - à refaire
    // explicitement ici: un menu ⚙️ resté ouvert de la fiche précédente n'a plus de sens
    // une fois son tome disparu du DOM, et rester scrollé en bas de l'ancienne fiche en
    // arrivant sur une nouvelle donne l'impression que rien n'a changé
    document.querySelectorAll('.toolbar-dropdown-menu').forEach(el => el.style.display = 'none');
    const contentEl = document.querySelector('.content');
    if (contentEl) contentEl.scrollTop = 0;

    await renderSeriesDetail(seriesId);
    // pushState APRÈS le rendu: si renderSeriesDetail devait échouer, l'URL ne change
    // pas et on ne pousse pas d'entrée d'historique vers une page qui n'a pas pu charger
    history.pushState({ seriesId }, '', `/series/${seriesId}`);
    if (currentSeriesTitle) document.title = currentSeriesTitle;
}

// Bouton retour/avant du navigateur après une navigation ⬅️/➡️ en AJAX (voir
// navigateToSeriesInPage): popstate se déclenche SANS recharger la page quand on a
// utilisé pushState, donc il faut explicitement refaire le rendu ici - sans ce listener,
// le bouton retour changerait l'URL affichée mais laisserait la fiche précédente à l'écran.
window.addEventListener('popstate', (e) => {
    const seriesId = e.state && e.state.seriesId;
    // history.state est vide sur l'entrée d'origine (chargement serveur classique, pas de
    // pushState) - dans ce cas seul un vrai rechargement peut retrouver ce state initial
    if (!seriesId) {
        window.location.reload();
        return;
    }
    renderSeriesDetail(seriesId).then(() => {
        if (currentSeriesTitle) document.title = currentSeriesTitle;
    });
});

// Construit les badges de métadonnées (tags/auteur/artistes/éditeur/résolution) d'un
// volume à partir de son ComicInfo.xml, avec repli sur les infos extraites du nom de
// fichier. Partagé par la carte volume (buildVolumeItemHtml) et le header d'un
// one-shot (celui-ci n'affiche pas de carte volume, voir renderSeriesDetail)
function buildVolumeMetaBadgesHtml(v) {
    const ci = v.comicinfo || {};
    const hasNoMetadata = Object.keys(ci).length === 0;
    const artists = [ci.penciller, ci.inker, ci.colorist].filter(Boolean);
    const uniqueArtists = [...new Set(artists)];

    return `
        ${hasNoMetadata ? `<span class="badge badge-warning" title="Pas de ComicInfo.xml exploitable dans ce fichier (absent, illisible, ou sans aucun champ rempli)">⚠️ Pas de métadonnées</span>` : ''}
        ${v.is_integral ? `<span class="badge badge-integral" title="Regroupe plusieurs tomes en un seul livre, pas de tome dédié nécessaire">📦 Intégrale${v.integral_number ? ' ' + v.integral_number : ''}</span>` : ''}
        ${v.is_hs ? `<span class="badge badge-hs" title="Hors-série: en dehors de la numérotation normale de la série">✨ Hors-série${v.hs_number ? ' ' + v.hs_number : ''}</span>` : ''}
        ${v.is_episode ? `<span class="badge badge-episode" title="Épisode: publication séparée des tomes qui la compilent ensuite">🎬 Épisode${v.episode_number ? ' ' + v.episode_number : ''}</span>` : ''}
    `;
}

// « les noms, genre… c'est pas très clair » : champs nommés (Scénario, Dessin, Éditeur…)
// au lieu de puces anonymes. Scénario et dessin fusionnés quand c'est la même personne.
function buildVolumeCreditsHtml(v) {
    const ci = v.comicinfo || {};
    const artists = [...new Set([ci.penciller, ci.inker, ci.colorist].filter(Boolean))].join(', ');
    const writer = ci.writer || v.author || '';
    const fields = [];
    if (writer && artists && artists === writer) fields.push(['Auteur', writer]);
    else {
        if (writer) fields.push([ci.writer ? 'Scénario' : 'Auteur', writer]);
        if (artists) fields.push(['Dessin', artists]);
    }
    if (ci.publisher) fields.push(['Éditeur', ci.publisher]);
    if (ci.genre) fields.push(['Genre', ci.genre]);
    if (_volumeQualityLabel(v)) fields.push(['Qualité', _volumeQualityLabel(v)]);
    if (v.release_group) fields.push(['Release', String(v.release_group)]);
    if (!fields.length) return '';
    return `<dl class="volume-credits">${fields.map(([k, val]) => `<div><dt>${escapeHtml(k)}</dt><dd title="${escapeHtml(val)}">${escapeHtml(val)}</dd></div>`).join('')}</dl>`;
}

// Construit la ligne "année • pages • taille • format" d'un volume. Partagée par la
// carte volume (buildVolumeItemHtml) et le header d'un one-shot (voir buildVolumeMetaBadgesHtml).
// v.format est toujours renseigné pour un tome réellement possédé (celui-ci n'est appelé
// que dans ce cas, voir buildVolumeItemHtml - un tome "placeholder" sans fichier a sa
// propre ligne de détail, pas celle-ci)
function buildVolumeFileDetailHtml(v) {
    const ci = v.comicinfo || {};
    const ratingHtml = ci.communityrating
        ? ` · <span class="bd-rating-link" data-tooltip="Voir les avis Bédéthèque" onclick="openBedethequeReviewsModal(${v.id})">★ ${escapeHtml(String(ci.communityrating))}/5${ci.communityratingcount ? ` (${escapeHtml(String(ci.communityratingcount))} votes)` : ''}</span>`
        : '';
    return `${(ci.year || v.year) ? `<span${_volumeDateTooltipAttr(v)}>${escapeHtml(_volumeDateLabel(v))}</span> · ` : ''}${v.page_count} pages · ${formatBytes(v.file_size)} · ${(v.format || '').toUpperCase()}${ratingHtml}`;
}

// Construit les actions propres à un tome précis (MAJ métadonnées, conversion
// cbr->cbz, renommage): partagé par la carte volume (buildVolumeItemHtml) et le header
// d'un one-shot/intégrale (celui-ci n'affiche pas de carte volume, voir
// renderSeriesDetail) - sans ce partage, ces actions étaient inaccessibles pour ces
// séries puisqu'aucune carte volume n'est rendue pour elles
//
// Liens directs Komga/Bédéthèque + icône molette (actions): les liens ci-dessous pointent
// vers CE tome précis (livre Komga individuel / page d'album Bédéthèque), différents de
// ceux du bloc "🔗 Liens" du header qui pointent vers la SÉRIE - donc pas de doublon,
// chacun mène à une page différente
// Liens directs vers ce tome précis (Komga: livre matché pour ce volume; Bédéthèque: URL
// du tag <Web> de ComicInfo.xml), regroupés derrière une icône 🔗. Extrait de
// buildVolumeActionIconsHtml pour être réutilisable seul par la carte "placeholder" (tome
// non possédé, voir plus bas) - celle-ci n'a pas de fichier donc pas de menu ⚙️ Actions
// (MAJ métadonnées/conversion/renommage n'ont pas de sens sans fichier), mais le lien
// Bédéthèque de l'album, lui, est déjà connu dès la création du placeholder et doit rester
// consultable.
function buildVolumeLinksIconHtml(v) {
    const ci = v.comicinfo || {};

    const komgaLinkHtml = v.komga_book_url
        ? `<a href="${escapeHtml(v.komga_book_url)}" target="_blank" rel="noopener" class="volume-link-icon" title="Ouvrir ce tome sur Komga"><img src="/static/img/komga-logo.svg" alt="Komga"></a>`
        : '';
    const bedethequeUrl = (ci.web && /bedetheque\.com/i.test(ci.web)) ? ci.web : null;
    const bedethequeLinkHtml = bedethequeUrl
        ? `<a href="${escapeHtml(bedethequeUrl)}" target="_blank" rel="noopener" class="volume-link-icon" title="Ouvrir ce tome sur Bédéthèque"><img src="/static/img/bedetheque-logo.png" alt="Bédéthèque"></a>`
        : '';
    if (!komgaLinkHtml && !bedethequeLinkHtml) return '';

    const linksMenuId = `volume-links-menu-${v.id}`;
    return `
        <div class="toolbar-dropdown">
            <button type="button" class="volume-link-icon" onclick="toggleToolbarDropdown('${linksMenuId}', this)" title="Liens externes pour ce tome" aria-label="Liens externes pour ce tome">${svgIcon('link')}</button>
            <div class="toolbar-dropdown-menu series-detail-links-menu" id="${linksMenuId}" style="display: none;">
                <div class="series-detail-links-icons">
                    ${komgaLinkHtml}
                    ${bedethequeLinkHtml}
                </div>
            </div>
        </div>
    `;
}

// Liens « Acheter » d'un album (Fnac, Amazon, BDfugue): recherche par ISBN quand le catalogue
// Bédéthèque en cache le donne, sinon par série + titre de l'album. Rien n'est demandé à
// Bédéthèque.
// toolbar: version bouton de la barre d'outils de la fiche série (one-shot: son album; série:
// le premier album), même bulle de logos que le caddie d'un album.
// Lecteur intégré (reader.js) : icône lecture (play) à côté du panier, pour un tome dont le
// fichier est présent sur le disque.
function buildVolumeReadIconHtml(v) {
    if (!v.filepath || v.filesystem_present === 0) return '';
    return `<button type="button" class="volume-link-icon volume-read-icon" onclick="event.stopPropagation(); openComicReader(${Number(v.id)})" title="Lire cet album" aria-label="Lire cet album">${svgIcon('play')}</button>`;
}

function buildVolumeBuyItemsHtml(v, toolbar = false) {
    const ci = v.comicinfo || {};
    const number = v.volume_number != null ? `Tome ${v.volume_number}` : '';
    const query = v.isbn || [currentSeriesDetail?.title, ci.title || number].filter(Boolean).join(' ');
    if (!query) return '';
    const q = encodeURIComponent(query);
    const shops = [
        ['Fnac', 'fnac', `https://www.fnac.com/SearchResult/ResultList.aspx?Search=${q}`],
        ['Amazon', 'amazon', `https://www.amazon.fr/s?k=${q}&i=stripbooks`],
        ['BDfugue', 'bdfugue', `https://www.bdfugue.com/catalogsearch/result/?q=${q}`],
    ];
    const how = v.isbn ? ` (ISBN ${escapeHtml(v.isbn)})` : '';
    // Caddie à côté de la molette: un clic ouvre une petite bulle avec les logos des magasins
    // sur une ligne, chacun lien direct vers la recherche de l'album.
    const menuId = `${toolbar ? 'series' : 'volume'}-buy-menu-${v.id}`;
    const buttonHtml = toolbar
        ? `<button type="button" class="toolbar-btn" data-menu="${escapeHtml(menuId)}" onclick="toggleToolbarDropdown(this.dataset.menu, this)" data-tooltip="Acheter ${currentSeriesDetail?.is_oneshot ? 'cet album' : 'le premier album'}${how}"><span class="toolbar-btn-icon">${svgIcon('shopping-cart')}</span><span class="toolbar-btn-label">Acheter</span></button>`
        : `<button type="button" class="volume-link-icon" data-menu="${escapeHtml(menuId)}" onclick="toggleToolbarDropdown(this.dataset.menu, this)" title="Acheter cet album${how}">${svgIcon('shopping-cart')}</button>`;
    return `
        <div class="toolbar-dropdown">
            ${buttonHtml}
            <div class="toolbar-dropdown-menu toolbar-dropdown-menu-autoclose volume-shop-popover" id="${menuId}" style="display: none;">
                ${shops.map(([name, key, url]) =>
                    `<a class="volume-shop-link" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer" data-tooltip="Acheter sur ${name}" aria-label="Acheter sur ${name}"><img src="/static/img/shop-${key}.ico" alt="${name}"></a>`).join('')}
            </div>
        </div>`;
}

// Album proposé à l'achat depuis la barre d'outils: l'album du one-shot, sinon le premier tome
// (plus petit numéro), à défaut le premier album de la liste.
function _seriesBuyVolume(data) {
    const volumes = data.volumes || [];
    if (!volumes.length) return null;
    const numbered = volumes.filter(v => v.volume_number != null && !v.is_hs && !v.is_integral && !v.is_episode)
        .sort((a, b) => a.volume_number - b.volume_number);
    return numbered[0] || volumes[0];
}

function buildVolumeMissingActionsGearHtml(v) {
    const volNum = v.volume_number ?? v.integral_number ?? v.hs_number ?? v.episode_number ?? 'null';
    // Même garde que le menu d'un tome possédé: n'a de sens que si la série est déjà
    // matchée sur Bédéthèque (voir _ensure_bedetheque_match, jamais de recherche
    // automatique sans confirmation).
    const updateMetadataItemHtml = (currentSeriesDetail && currentSeriesDetail.bedetheque && currentSeriesDetail.bedetheque.url)
        ? `<button type="button" class="toolbar-dropdown-item" onclick="updateVolumeMetadataFromBedetheque(${v.id}, event)">${svgIcon('tag')} MAJ de ce tome</button>`
        : '';
    const searchItemHtml = `<button type="button" class="toolbar-dropdown-item" onclick="searchMissingVolume(currentSeriesDetail.title, ${volNum}, {seriesId: currentSeriesDetail.id, isIntegral: ${!!v.is_integral}, isHs: ${!!v.is_hs}, isEpisode: ${!!v.is_episode}})">${svgIcon('radar')} Rechercher</button>`;
    const autoAcquireItemHtml = (volNum !== 'null')
        ? `<button type="button" class="toolbar-dropdown-item" onclick="runSeriesAutoAcquire(currentSeriesDetail.id, {volumeNumber: ${volNum}, isIntegral: ${!!v.is_integral}, isHs: ${!!v.is_hs}, isEpisode: ${!!v.is_episode}, seriesTitle: currentSeriesDetail.title, buttonEl: this})">${svgIcon('radar')} Recherche automatique</button>`
        : '';
    // Numéro déjà connu du placeholder (créé depuis Bédéthèque) transmis d'avance à
    // triggerSeriesFileUpload, comme pour un tome possédé - "Ajouter un fichier" plutôt
    // que "Remplacer" puisqu'il n'y a justement rien à remplacer.
    const uploadFileItemHtml = `<button type="button" class="toolbar-dropdown-item" onclick="triggerSeriesFileUpload(currentSeriesDetail.id, {volume: ${v.volume_number ?? 'null'}, is_integral: ${!!v.is_integral}, integral_number: ${v.integral_number ?? 'null'}, is_hs: ${!!v.is_hs}, hs_number: ${v.hs_number ?? 'null'}, is_episode: ${!!v.is_episode}, episode_number: ${v.episode_number ?? 'null'}})">${svgIcon('upload')} Ajouter un fichier</button>`;
    const missingVolumeLabel = `Tome ${v.volume_number != null ? v.volume_number : '?'}`;
    const deleteItemHtml = `<button type="button" class="toolbar-dropdown-item toolbar-dropdown-item-danger" onclick="deleteVolume(${v.id}, currentSeriesDetail.id, '${escapeForAttribute(missingVolumeLabel)}', true)">${svgIcon('trash-2')} Retirer ce tome</button>`;
    const menuId = `volume-missing-actions-menu-${v.id}`;
    return `
        <div class="toolbar-dropdown">
            <button type="button" class="volume-link-icon" id="volume-missing-actions-gear-${v.id}" onclick="toggleToolbarDropdown('${menuId}', this)" title="Actions sur ce tome" aria-label="Actions sur ce tome">${svgIcon('settings')}</button>
            <div class="toolbar-dropdown-menu toolbar-dropdown-menu-autoclose" id="${menuId}" style="display: none;">
                ${updateMetadataItemHtml}
                <div class="toolbar-dropdown-separator" role="separator"></div>
                ${searchItemHtml}
                ${autoAcquireItemHtml}
                ${uploadFileItemHtml}
                <div class="toolbar-dropdown-separator" role="separator"></div>
                ${deleteItemHtml}
            </div>
        </div>
        ${buildVolumeBuyItemsHtml(v)}
    `;
}

// Menu ⚙️ Actions seul (MAJ métadonnées/conversion/renommage/édition/recherche), sans le
// bouton 🔗 Liens - extrait pour la vue Tableau des tomes (voir buildVolumeTableRowHtml)
// dont la colonne "Actions" ne doit contenir que de vraies actions, pas un lien de
// consultation externe (voir buildVolumeActionIconsHtml pour la version combinée liens+
// actions utilisée par la carte).
function buildVolumeActionsGearHtml(v) {
    const ci = v.comicinfo || {};

    // Action (pas une navigation, donc <button> et non <a>) qui écrit les métadonnées
    // Bedetheque dans le ComicInfo.xml de ce seul tome. La mise à jour de TOUS les tomes
    // reste uniquement dans le header de la série (bouton "MAJ métadonnées" de la
    // toolbar, voir updateSeriesMetadataFromBedetheque) - pas dupliquée ici.
    // Masquée tant que la série n'est pas matchée sur Bédéthèque (currentSeriesDetail.
    // bedetheque.url): l'action ne peut structurellement rien mettre à jour sans match
    // (voir _ensure_bedetheque_match côté Flask, qui ne matche plus jamais tout seul
    // pour cette route) - autant ne pas proposer un bouton qui ne peut qu'échouer/
    // rediriger vers le matching, plutôt que de le laisser cliquable pour rien.
    const updateMetadataItemHtml = (currentSeriesDetail && currentSeriesDetail.bedetheque && currentSeriesDetail.bedetheque.url)
        ? `<button type="button" class="toolbar-dropdown-item" onclick="updateVolumeMetadataFromBedetheque(${v.id}, event)">${svgIcon('tag')} MAJ de ce tome</button>`
        : '';
    // Convertisseur ->cbz, affiché sur les tomes cbr/pdf/zip nu (la mise à jour des
    // métadonnées ci-dessus ne fonctionne que sur du cbz) - action indépendante, pas
    // mélangée à la mise à jour des métadonnées. "regarde s'il y a une option dans la
    // molette des volumes pour convertir vers cbz" - n'existait jusqu'ici que pour le
    // cbr (voir convert-cbr côté Flask), étendu à pdf/zip (convert-pdf/convert-zip).
    const _convertibleFormat = (v.format || '').toLowerCase();
    const convertCbrItemHtml = ['cbr', 'pdf', 'zip'].includes(_convertibleFormat)
        ? `<button type="button" class="toolbar-dropdown-item" onclick="convertVolumeToCbz(${v.id}, event, '${_convertibleFormat}')">${svgIcon('package')} Convertir en cbz</button>`
        : '';
    // Point d'entrée direct vers l'édition manuelle de CE tome (voir
    // openManualEditModal): sans ça, une série non matchée sur Bédéthèque (donc sans
    // "MAJ de ce tome", masqué ci-dessus) et un tome cbz (donc sans "Convertir en cbz")
    // se retrouvait avec un menu ⚙️ vide - aucun chemin direct vers l'édition d'un tome
    // précis sans passer par le menu "Actions" de la série puis chercher la bonne ligne
    // dans la longue liste de tomes de la modale.
    const editManuallyItemHtml = `<button type="button" class="toolbar-dropdown-item" onclick="openManualEditModal(currentSeriesDetail.id, ${v.id})">${svgIcon('pencil')} Éditer ce tome</button>`;
    // Upscaling hors ligne sur le serveur : tome cbz en basse définition (étiquette « Basse
    // déf. »), remplacé par sa version HD ; l'original est gardé (« Restaurer la version SD »).
    const _side = Math.max(v.page_width || 0, v.page_height || 0);
    const _upscaling = ['queued', 'running'].includes(v.upscale_status);
    // Toujours affiché : grisé, avec la raison en info-bulle, quand le tome ne peut pas l'être.
    const _upscaleBlocked = v.sd_backup ? 'Déjà upscalé : restaurez d\'abord la version SD'
        : (v.format || '').toLowerCase() !== 'cbz' ? 'Seuls les tomes cbz peuvent être upscalés : convertissez-le d\'abord en cbz'
        : !_side ? 'Définition des pages pas encore mesurée'
        : _side > _lowDefMaxSide() ? `Déjà en bonne définition : pages de ${_side} px, au-dessus du seuil de ${_lowDefMaxSide()} px (réglable dans Configuration → Upscaling)`
        : '';
    const upscaleItemHtml = _upscaling
        ? `<button type="button" class="toolbar-dropdown-item" onclick="cancelVolumeUpscale(${v.id}, event)">${svgIcon('x')} ${_isDownscaleModel(v.upscale_model) ? 'Annuler la réduction' : 'Annuler l\'upscaling'}</button>`
        : _upscaleBlocked
            ? `<button type="button" class="toolbar-dropdown-item is-disabled" aria-disabled="true" data-tooltip="${escapeHtml(_upscaleBlocked)}" onclick="event.stopPropagation()">${svgIcon('sparkles')} Upscaler en HD</button>`
            : `<button type="button" class="toolbar-dropdown-item" onclick="upscaleVolume(${v.id}, event)">${svgIcon('sparkles')} Upscaler en HD</button>`;
    const restoreSdItemHtml = v.sd_backup && !_upscaling
        ? `<button type="button" class="toolbar-dropdown-item" onclick="restoreVolumeSd(${v.id}, event, '${v.backup_kind === 'downscale' ? 'downscale' : 'upscale'}')">${svgIcon('undo')} ${v.backup_kind === 'downscale' ? 'Restaurer l\'original' : 'Restaurer la version SD'}</button>`
        : '';
    // Réduction d'un tome trop lourd (pages trop grandes ou trop lourdes) : toujours affichée,
    // grisée avec la raison en info-bulle quand le tome ne peut pas l'être.
    const _downscaleBlocked = _upscaling ? '' : _volumeDownscaleBlocked(v);
    const downscaleItemHtml = _upscaling ? ''
        : _downscaleBlocked
            ? `<button type="button" class="toolbar-dropdown-item is-disabled" aria-disabled="true" data-tooltip="${escapeHtml(_downscaleBlocked)}" onclick="event.stopPropagation()">${svgIcon('minimize-2')} Réduire le fichier</button>`
            : `<button type="button" class="toolbar-dropdown-item" onclick="downscaleVolume(${v.id}, event, ${_side})">${svgIcon('minimize-2')} Réduire le fichier</button>`;
    // « ajoute un bouton lu pour un album » : bascule lu / non lu pour le compte courant.
    const markReadItemHtml = _volumeReadMenuItemHtml(v);
    // Permet de rechercher une meilleure source pour un tome DÉJÀ possédé (pas seulement
    // manquant) et de le remplacer - réutilise exactement le même flux que la recherche
    // d'un tome manquant (searchMissingVolume), le remplacement lui-même n'a besoin
    // d'aucune logique dédiée: une fois le fichier téléchargé et réimporté, la comparaison
    // de qualité déjà faite à l'import (is_better_volume, cbz > cbr/rar > pdf)
    // remplace automatiquement l'ancien fichier si le nouveau est meilleur.
    // Pas de numéro connu (ex: intégrale/HS listée sans numéro sur Bédéthèque) -> recherche
    // par titre de série seul plutôt que de désactiver l'action (searchMissingVolume gère
    // ce cas: volumeNumber null/0 = recherche sans filtre de numéro, jamais bloquée)
    const searchAgainNumber = v.volume_number ?? v.integral_number ?? v.hs_number ?? v.episode_number ?? 'null';
    const searchAgainItemHtml = `<button type="button" class="toolbar-dropdown-item" onclick="searchMissingVolume(currentSeriesDetail.title, ${searchAgainNumber}, {seriesId: currentSeriesDetail.id, isIntegral: ${!!v.is_integral}, isHs: ${!!v.is_hs}, isEpisode: ${!!v.is_episode}, currentVolumeId: ${v.id}})">${svgIcon('radar')} Rechercher un remplacement</button>`;
    const autoAcquireAgainItemHtml = (searchAgainNumber !== 'null')
        ? `<button type="button" class="toolbar-dropdown-item" onclick="runSeriesAutoAcquire(currentSeriesDetail.id, {volumeNumber: ${searchAgainNumber}, isIntegral: ${!!v.is_integral}, isHs: ${!!v.is_hs}, isEpisode: ${!!v.is_episode}, seriesTitle: currentSeriesDetail.title, buttonEl: this})">${svgIcon('radar')} Remplacement automatique</button>`
        : '';
    // Envoi manuel d'un fichier directement pour CE tome, DÉJÀ possédé ("pour ajouter un
    // fichier c'est sur un volume manquant. pour un volume existant renomme a remplacer
    // le fichier") - le tome cible étant déjà connu (celui dont on ouvre le menu), le
    // numéro est transmis d'avance à triggerSeriesFileUpload pour sauter la confirmation
    // de tome qu'un envoi depuis le header (one-shot) doit sinon demander. Remplace le
    // fichier existant si le nouveau est meilleur (même comparaison qualité qu'un import
    // normal, is_better_volume) - utile pour glisser une meilleure source trouvée
    // manuellement sans repasser par le pipeline d'import classique. Pendant homologue
    // pour un tome MANQUANT (pas encore de fichier): buildVolumeMissingActionsGearHtml,
    // libellé "Ajouter un fichier" là où il n'y a rien à remplacer.
    const uploadFileItemHtml = `<button type="button" class="toolbar-dropdown-item" onclick="triggerSeriesFileUpload(currentSeriesDetail.id, {volume: ${v.volume_number ?? 'null'}, is_integral: ${!!v.is_integral}, integral_number: ${v.integral_number ?? 'null'}, is_hs: ${!!v.is_hs}, hs_number: ${v.hs_number ?? 'null'}})">${svgIcon('upload')} Remplacer le fichier</button>`;
    const refreshItemHtml = `<button type="button" class="toolbar-dropdown-item" onclick="refreshVolumeFromDisk(${v.id}, event)">${svgIcon('refresh-cw')} Actualiser</button>`;
    const downloadItemHtml = `<button type="button" class="toolbar-dropdown-item" onclick="window.location.href='/api/volumes/${v.id}/download'">${svgIcon('download')} Télécharger le fichier</button>`;
    const deleteVolumeLabel = v.filename || `Tome ${v.volume_number != null ? v.volume_number : '?'}`;
    const deleteItemHtml = `<button type="button" class="toolbar-dropdown-item toolbar-dropdown-item-danger" onclick="deleteVolume(${v.id}, currentSeriesDetail.id, '${escapeForAttribute(deleteVolumeLabel)}')">${svgIcon('trash-2')} Supprimer le fichier</button>`;
    // Actions regroupées derrière une icône molette (au lieu d'icônes séparées par tome):
    // même pattern que le menu "⚙️ Actions" de la toolbar série, avec positionnement
    // fixe ancré au bouton (voir toggleToolbarDropdown) pour ne pas être coupé par le
    // scroll de .content
    const menuId = `volume-actions-menu-${v.id}`;
    return `
        <div class="toolbar-dropdown">
            <button type="button" class="volume-link-icon" id="volume-actions-gear-${v.id}" onclick="toggleToolbarDropdown('${menuId}', this)" title="Actions sur ce tome" aria-label="Actions sur ce tome">${svgIcon('settings')}</button>
            <div class="toolbar-dropdown-menu toolbar-dropdown-menu-autoclose" id="${menuId}" style="display: none;">
                ${markReadItemHtml}
                <div class="toolbar-dropdown-separator" role="separator"></div>
                ${updateMetadataItemHtml}
                ${refreshItemHtml}
                ${editManuallyItemHtml}
                <div class="toolbar-dropdown-separator" role="separator"></div>
                ${convertCbrItemHtml}
                ${upscaleItemHtml}
                ${downscaleItemHtml}
                ${restoreSdItemHtml}
                <div class="toolbar-dropdown-separator" role="separator"></div>
                ${searchAgainItemHtml}
                ${autoAcquireAgainItemHtml}
                ${uploadFileItemHtml}
                <div class="toolbar-dropdown-separator" role="separator"></div>
                ${downloadItemHtml}
                <div class="toolbar-dropdown-separator" role="separator"></div>
                ${deleteItemHtml}
            </div>
        </div>
        ${buildVolumeReadIconHtml(v)}
        ${buildVolumeBuyItemsHtml(v)}
    `;
}

// Version combinée liens (🔗) + actions (⚙️), utilisée par la carte volume (vue Aperçu) -
// voir buildVolumeActionsGearHtml pour le détail des actions et buildVolumeLinksIconHtml
// pour le détail des liens.
function buildVolumeActionIconsHtml(v) {
    return `${buildVolumeLinksIconHtml(v)}${buildVolumeActionsGearHtml(v)}`;
}

// Numéro affiché d'un tome (Tome N / INT N / HS N / OS), même logique de priorité que le
// label de progression envoyé par le serveur pendant l'écriture ComicInfo en masse (voir
// _write_series_volumes_metadata_async côté Flask) - gardée en un seul endroit pour que
// buildVolumeItemHtml et les toasts de MAJ métadonnées (série+tomes ET tome seul)
// affichent exactement le même format.
// "the name should not be INT1 for file that in bedetheque is INTFL1" / "I want the same
// album as bedetheque" - INT1/INTFL1/INTTL peuvent partager le même integral_number (voir
// _parse_int_hs_prefix, scraper.py, qui les distingue toutes comme integral_number=1) tout
// en étant des ALBUMS DIFFÉRENTS pour Bédéthèque - reconstruire "INT {integral_number}"
// depuis le seul numéro affichait donc le MÊME badge pour deux éditions distinctes (INT1
// possédée ET INTFL1 pas possédée confondues visuellement). Le code brut Bédéthèque, capturé
// en tête du titre ("INTFL1 . Tomes 1 et 2"), est la seule chose qui les distingue
// réellement - même segment que _displayVolumeTitle juste en dessous retire à l'affichage,
// extrait ici au lieu d'être retiré. Repli sur l'ancienne reconstruction "INT N"/"HS N"
// seulement si le titre n'a pas (encore) ce préfixe (classification manuelle sans passage
// par Bédéthèque, par exemple).
function _bedethequeCodePrefix(v) {
    const ci = v.comicinfo || {};
    const title = ci.title || '';
    const m = title.match(/^([^.]{1,20}?)\.\s/);
    return m ? m[1].trim() : null;
}

function volumeNumberLabel(v, isOneshot) {
    let numberLabel = isOneshot ? 'OS' : (v.volume_number != null ? v.volume_number : '—');
    if (v.is_bis && v.volume_number != null) {
        numberLabel = `${v.volume_number} ${v.bis_suffix || ''}`.trim();
    } else if (v.is_integral) {
        numberLabel = _bedethequeCodePrefix(v) || (v.integral_number != null ? `INT ${v.integral_number}` : 'INT');
    } else if (v.is_hs) {
        numberLabel = _bedethequeCodePrefix(v) || (v.hs_number != null ? `HS ${v.hs_number}` : 'HS');
    } else if (v.is_episode) {
        numberLabel = v.episode_number != null ? `ÉP ${v.episode_number}` : 'ÉP';
    } else if (v.is_special && !isOneshot) {
        numberLabel = v.special_label || '—';
    }
    return numberLabel;
}

// Le titre stocké (ci.title) pour une intégrale/HS/spécial garde le code brut Bédéthèque
// en tête ("INTFL1 . Tomes I, II & III", "COF . Kookaburra Universe") - déjà redondant
// avec le badge numberLabel affiché juste à côté ("INT 1", "COF"). Retiré uniquement à
// l'affichage (jamais dans comicinfo/la base - "MAJ métadonnées" doit garder le code
// brut pour re-matcher Bédéthèque). Un tome classique/épisode n'a jamais ce préfixe, rien
// à faire pour eux.
function _displayVolumeTitle(v) {
    const ci = v.comicinfo || {};
    let title = ci.title || '';
    if (title && (v.is_integral || v.is_hs || v.is_special)) {
        title = title.replace(/^[^.]{1,20}?\.\s*/, '');
    }
    return title;
}

const SPECIAL_CODE_LABELS = {
    // Tirages
    TT: 'Tirage de Tête', TL: 'Tirage de Luxe', TS: 'Tirage Spécial', HC: 'Hors Commerce',
    NUM: 'Numéroté', SIGN: 'Signé',
    // "0 = tome 0 (préquel, pilote, album introductif...) HC = édition Hors Commerce de
    // ce tome" - clé composée (comme 'COF INT1' plus bas) plutôt que le seul "HC": "0 HC"
    // ne matche pas le pattern lettres+chiffres-finaux de _volumeNumberBadgeTooltip (un
    // chiffre EN TÊTE, pas à la fin), sans quoi HC seul ne serait jamais trouvé pour ce
    // code précis.
    '0 HC': 'Tome 0 (préquel/pilote/album introductif) - Hors Commerce',
    // Formats
    POC: 'Poche', POCHE: 'Poche', FAC: 'Fac-similé', COL: 'Couleur', MINI: 'Petit format', MAXI: 'Grand format',
    // Provenance
    FL: 'France Loisirs', COF: 'Coffret', PIR: 'Collection Pirate', CLUB: 'Édition Club', CANAL: 'Édition Canal BD',
    // Éditions spéciales
    ES: 'Édition spéciale', ANNIV: 'Anniversaire', VAR: 'Couverture variante', ALT: 'Couverture alternative',
    COLL: 'Collector', LUXE: 'Luxe',
    // Collections particulières
    SP: 'Service Presse', EO: 'Édition Originale', TLHC: 'Tirage Luxe Hors Commerce', TTHC: 'Tirage de Tête Hors Commerce',
    // Prépublication/formats de parution (codes réels observés sur cette bibliothèque,
    // fournis par l'utilisateur)
    PRE: 'Prépublication', HCOURTE: 'Histoire courte',
    // Partenariats magazine/enseigne, compilations, novelisations (codes réels observés
    // sur cette bibliothèque - "je sépare ce qui est certain, très probable et à
    // vérifier", niveaux de confiance élevés uniquement, le reste laissé sans traduction
    // plutôt que deviner - "je préfère ne pas inventer")
    MBD: 'Le Monde de la BD', QUICK: 'Édition promotionnelle Quick', QUICKBO: 'Bonus Quick',
    LIDL: 'Édition Lidl', LECLERC: 'Édition E.Leclerc', PUB: 'Édition publicitaire',
    'PUB QUICK': 'Publicitaire Quick', 'PUB CITR': 'Publicité Citroën',
    BO: 'Bonus', BOBD: 'Bonus BD', COMPIL: 'Compilation', BESTOF: 'Best Of',
    TOTAL: 'Édition "Total" (station-service)', ROMAN: 'Roman / Novélisation',
    CAT: 'Catalogue', JDR: 'Jeu de rôle', JEU: 'Jeu',
    'COF INT1': "Coffret contenant l'intégrale 1",
    TIMBRE: 'Timbre', TIMBRE1TL: 'Album avec timbre + tirage luxe', SUPP: 'Supplément',
    DP: 'Dossier de presse',
    '3D': 'Album 3D', ART: 'Artbook', CC: 'Coffret Collector', CDV: 'Cahier de vacances',
    FLD: 'Feuillet / Flyer de libraire (ou Fascicule Ludique Dérivé)', LIV: 'Livre',
    MR: 'Mini-récit', POR: 'Portfolio', SCO: 'Scolaire',
    // Confiance plus faible (fournies par l'utilisateur malgré tout, pas devinées par moi)
    TH: 'Tirage spécial / édition festival', FOL: 'Folio', GEO: 'Édition GEO',
    GP: 'Grands Personnages / Grand Public (selon la collection)', PARO: 'Parodie', PF: 'Petit Format',
    // F1-F5/J1-J5: sous-numérotations propres à une série précise (I.R.$./Méta-Barons),
    // pas des codes BEL génériques - volontairement PAS ajoutés ici (voir _volumeNumberBadgeTooltip,
    // "F"/"J" seuls seraient beaucoup trop génériques pour ne matcher QUE ces deux séries).
};

function _volumeNumberBadgeTooltip(v) {
    if (!v.is_special) return '';
    const ci = v.comicinfo || {};
    const rawTitle = ci.title || '';
    const label = v.special_label || '';
    const m = label.match(/^([A-Za-zÀ-ÿ&]+)(\d*)$/);
    const codeBase = m ? m[1].toUpperCase() : label.toUpperCase();
    const codeNum = m ? m[2] : '';
    const known = SPECIAL_CODE_LABELS[codeBase] || (codeBase === 'R' && codeNum ? 'Recueil' : null);
    if (known) {
        return `${known}${codeNum ? ' ' + codeNum : ''} — ${rawTitle}`;
    }
    // Code non documenté: pas de traduction possible, le titre complet reste le seul
    // contexte disponible (déjà mieux que le code brut seul).
    return rawTitle;
}

function _volumeTitleSuffix(title, seriesTitle) {
    if (!title) return '';
    if (seriesTitle && normalizeForSearch(title.trim()) === normalizeForSearch(seriesTitle.trim())) return '';
    return ` - ${title}`;
}

// Label "Tome N - Titre" (titre omis s'il n'est pas encore connu localement) pour le
// toast de MAJ métadonnées d'un tome seul - même format "Tome N - Titre" que celui déjà
// affiché par le toast de MAJ "série + tomes" (voir pollMetadataWriteProgress), pour que
// les deux affichages restent cohérents entre eux.
function volumeProgressLabel(v, isOneshot) {
    if (!v) return null;
    const ci = v.comicinfo || {};
    const label = `Tome ${volumeNumberLabel(v, isOneshot)}`;
    return ci.title ? `${label} - ${ci.title}` : label;
}

// Construit une carte volume, en privilégiant les métadonnées ComicInfo.xml (embarquées
// dans le cbz/cbr par Komga ou un autre outil de tag) quand elles sont disponibles,
// avec repli sur les infos extraites du nom de fichier.
//
// Un tome "placeholder" (ajouté depuis Bédéthèque, sans fichier - v.filepath NULL, voir
// add_series_from_bedetheque côté Flask) a sa propre carte, plus simple: couverture/titre
// Bédéthèque déjà en base, pas de menu d'actions fichier (rien à convertir/renommer/
// éditer), un bouton "Chercher une source" à la place - fusionné directement dans cette
// liste plutôt que dans une grille "volumes manquants" séparée, pour que tous les tomes
// (possédés ou non) apparaissent triés ensemble au même endroit.
// Un chemin en base ne prouve pas qu'un fichier existe encore. La vérification
// filesystem conserve le chemin pour récupération, mais les vues de possession doivent
// utiliser cette présence physique quand elle est connue.
function hasVolumeFile(v) {
    // SQLite expose 0/1 in JSON; absence is therefore either false or 0.
    // null/undefined means an older unchecked row and stays backward-compatible.
    return !!v.filepath && v.filesystem_present !== false && v.filesystem_present !== 0;
}

// Tome possédé : son propre fichier, ou coché « contenu » dans le fichier d'un autre
// tome (contained_in, voir _with_ownership côté Flask).
function isVolumeOwnedOrContained(v) {
    return hasVolumeFile(v) || v.contained_in !== undefined;
}

function _volumeContainedBadgeHtml(v, compact) {
    const label = v.contained_in_label || 'un autre tome';
    // Vue tableau : colonne étroite, libellé court « Dans T1 ».
    const text = compact && v.contained_in != null ? `Dans T${v.contained_in}` : `Dans le ${label}`;
    return `<span class="badge badge-success volume-contained-badge" data-tooltip="Ce tome est inclus dans le fichier du ${escapeHtml(label)} (Éditer ce tome)">${svgIcon('package')} ${escapeHtml(text)}</span>`;
}

function _parseContainedVolumes(v) {
    try {
        const list = typeof v.contains_volumes === 'string' ? JSON.parse(v.contains_volumes) : (v.contains_volumes || []);
        return Array.isArray(list) ? list.map(n => Number(n)).filter(n => Number.isFinite(n)) : [];
    } catch (e) {
        return [];
    }
}

function buildVolumeItemHtml(v, isOneshot, seriesTitle, seriesId) {
    const ci = v.comicinfo || {};
    const coverHtml = v.cover_path
        ? `<img class="volume-cover" src="/${v.cover_path}" alt="${escapeHtml(ci.title || v.filename || '')}" loading="lazy">`
        : `<div class="volume-cover volume-cover-placeholder">📖</div>`;

    const numberLabel = volumeNumberLabel(v, isOneshot);

    if (!hasVolumeFile(v)) {
        return `
            <div class="volume-item volume-item-placeholder">
                <div class="volume-number${v.is_integral ? ' volume-number-integral' : ''}${v.is_hs ? ' volume-number-hs' : ''}${v.is_episode ? ' volume-number-episode' : ''}${v.is_special ? ' volume-number-special' : ''}"${v.is_special ? ` data-tooltip="${escapeHtml(_volumeNumberBadgeTooltip(v))}"` : ''}>${numberLabel}</div>
                <div class="volume-cover-wrapper">
                    ${coverHtml}
                </div>
                <div class="volume-details">
                    <div class="volume-filename-row">
                        <div class="volume-filename">${escapeHtml(_displayVolumeTitle(v) || `Tome ${numberLabel}`)}</div>
                        ${buildVolumeLinksIconHtml(v)}${buildVolumeMissingActionsGearHtml(v)}
                    </div>
                    <div class="volume-file-detail">
                        ${v.contained_in !== undefined ? _volumeContainedBadgeHtml(v) : `<span class="badge badge-missing volume-missing-badge-clickable"
                              data-series-id="${seriesId || ''}"
                              data-series-title="${encodeURIComponent(seriesTitle || '')}"
                              data-volume-number="${v.volume_number != null ? v.volume_number : (v.integral_number != null ? v.integral_number : (v.hs_number != null ? v.hs_number : (v.episode_number != null ? v.episode_number : '')))}"
                              data-is-integral="${v.is_integral ? '1' : ''}"
                              data-is-hs="${v.is_hs ? '1' : ''}"
                              data-is-episode="${v.is_episode ? '1' : ''}"
                              title="Rechercher ce tome sur EBDZ/Prowlarr">${svgIcon('search')} Non possédé</span>`}
                        ${ci.year ? ` <span class="volume-date"${_volumeDateTooltipAttr(v)}>${svgIcon('calendar')}${escapeHtml(_volumeDateLabel(v))}</span>` : ''}
                    </div>
                    <div class="volume-meta">
                        ${ci.writer ? `<span class="badge meta-chip" title="Auteur">${svgIcon('pen-line')}${escapeHtml(ci.writer)}</span>` : ''}
                        ${ci.publisher ? `<span class="badge meta-chip" title="Éditeur">${svgIcon('building')}${escapeHtml(ci.publisher)}</span>` : ''}
                        ${ci.genre && !/^\s*(genre\s+)?non\s+d[ée]fini\s*$/i.test(ci.genre) ? `<span class="badge meta-chip" title="Genre">${svgIcon('tag')}${escapeHtml(ci.genre)}</span>` : ''}
                    </div>
                    ${buildTruncatedHtml(ci.summary, 200, 'volume-summary')}
                </div>
            </div>
        `;
    }

    // "dans la bibliothèque il n'y a pas moyen de sélectionner plusieurs volumes pour les
    // actualiser / supprimer etc" - la sélection multiple + barre d'actions groupées
    // n'existait jusqu'ici qu'en vue TABLEAU (selectedVolumeIds/toggleVolumeTableRowSelection/
    // updateVolumeBulkActionsBar, voir plus bas) ; réutilisée telle quelle ici plutôt qu'un
    // second mécanisme de sélection - la case en surimpression du badge numéro (position
    // relative posée en inline, la grille CSS de .volume-item ne prévoit pas de 4e colonne)
    // coche/décoche le même id dans le même Set, la barre d'actions groupées répond donc
    // déjà quelle que soit la vue active.
    const cardCheckboxHtml = `<input type="checkbox" class="volume-table-row-checkbox" data-volume-id="${v.id}" ${selectedVolumeIds.has(v.id) ? 'checked' : ''} onchange="toggleVolumeTableRowSelection(${v.id}, this.checked)" style="position:absolute; top:-8px; left:-8px; width:16px; height:16px; cursor:pointer; margin:0;" title="Sélectionner" onclick="event.stopPropagation()">`;

    return `
        <div class="volume-item">
            <div class="volume-number${v.is_integral ? ' volume-number-integral' : ''}${v.is_hs ? ' volume-number-hs' : ''}${v.is_episode ? ' volume-number-episode' : ''}${v.is_special ? ' volume-number-special' : ''}" style="position:relative;"${v.is_special ? ` data-tooltip="${escapeHtml(_volumeNumberBadgeTooltip(v))}"` : ''}>
                ${cardCheckboxHtml}
                ${numberLabel}
            </div>
            <div class="volume-cover-wrapper">
                <div class="volume-cover-frame">
                    ${coverHtml}
                    ${buildVolumeCoverReadingHtml(v)}
                </div>
                ${buildVolumeCoverQualityHtml(v)}
            </div>
            <div class="volume-details">
                <div class="volume-filename-row">
                    <div class="volume-filename">${escapeHtml(_displayVolumeTitle(v) || v.filename)}${buildVolumeUpscaledBadgeHtml(v)}${buildVolumeReadingBadgeHtml(v)}</div>
                    ${buildVolumeActionIconsHtml(v)}
                </div>
                ${ci.title ? `<div class="volume-file-detail volume-file-name" title="${escapeHtml(v.filename)}">${escapeHtml(v.filename)}</div>` : ''}
                <div class="volume-file-detail volume-file-stats">
                    ${buildVolumeFileDetailHtml(v)}
                </div>
                ${buildVolumeCreditsHtml(v)}
                <div class="volume-meta">
                    ${buildVolumeMetaBadgesHtml(v)}
                </div>
                ${buildTruncatedHtml(ci.summary, 200, 'volume-summary')}
            </div>
        </div>
    `;
}

function setVolumesViewMode(mode) {
    volumesViewMode = mode;
    localStorage.setItem('volumesViewMode', mode);
    // Re-rendu local depuis les données déjà en mémoire (currentSeriesDetail) - pas de
    // fetch réseau ni de reconstruction du header/toolbar (voir buildVolumesSectionHtml):
    // avant, basculer de vue rappelait renderSeriesDetail au complet, perceptible comme
    // un rechargement de page (spinner, position de scroll perdue...) pour un simple
    // changement d'affichage local.
    const section = document.getElementById('series-volumes-section');
    if (currentSeriesDetail && section) {
        cleanupDetachedDropdownMenus();
        section.innerHTML = buildVolumesSectionHtml(currentSeriesDetail);
        renderVolumeTableColumnsMenu();
        initClearableSearchInputs(section);
    }
}

// Tri de la vue tableau au clic sur un en-tête de colonne (voir buildVolumesTableHtml):
// même colonne recliquée -> inverse le sens, nouvelle colonne -> tri ascendant. Re-rendu
// local depuis currentSeriesDetail, même principe que setVolumesViewMode ci-dessus.
function setVolumesTableSort(column) {
    if (volumesTableSort.column === column) {
        volumesTableSort.direction = volumesTableSort.direction === 'asc' ? 'desc' : 'asc';
    } else {
        volumesTableSort.column = column;
        volumesTableSort.direction = 'asc';
    }
    const section = document.getElementById('series-volumes-section');
    if (currentSeriesDetail && section) {
        cleanupDetachedDropdownMenus();
        section.innerHTML = buildVolumesSectionHtml(currentSeriesDetail);
        renderVolumeTableColumnsMenu();
        initClearableSearchInputs(section);
    }
}

function _isBlackAndWhiteVolume(v) {
    const name = String(v.filename || (v.comicinfo || {}).title || '');
    const normalized = name.normalize('NFKD').replace(/[̀-ͯ]/g, '').toLowerCase();
    return /\bn[\s._&+-]*b\b/.test(normalized)
        || /\bnoir\s*(?:&|et)\s*blanc\b/.test(normalized.replace(/[_-]+/g, ' '));
}

const VOLUME_TABLE_OPTIONAL_COLUMNS = [
    { key: 'author', label: 'Auteur', icon: '✍️', header: 'Auteur', render: v => (v.comicinfo || {}).writer || v.author || '—' },
    { key: 'publisher', label: 'Éditeur', icon: '🏢', header: 'Éditeur', render: v => (v.comicinfo || {}).publisher || '—' },
    { key: 'genre', label: 'Genre', icon: '🏷️', header: 'Genre', render: v => (v.comicinfo || {}).genre || '—' },
    { key: 'pages', label: 'Pages', icon: '📄', header: 'Pages', filterType: 'text', render: v => v.page_count || '—' },
    { key: 'summary', label: 'Résumé', icon: '📝', header: 'Résumé', filterType: 'text', render: v => (v.comicinfo || {}).summary || '—' },
    // "parse les notes des volumes bedetheque pour recuperer la note / nb review. a
    // ajouter dans les metadatas et dans le tableau volume" - communityrating/
    // communityratingcount viennent du ComicInfo (CommunityRating/CommunityRatingCount,
    // voir build_comicinfo_fields côté comicinfo_writer.py), clés en minuscules comme
    // tout champ comicinfo (LibraryScanner.read_comicinfo). Texte brut volontairement
    // (pas de ⭐ ici): ce render() passe par le même pipeline que les autres colonnes
    // optionnelles, qui échappe la valeur retournée (voir le bug corrigé sur les
    // colonnes Matching EBDZ/Komga, CLAUDE.md) - un caractère plein comme "★" reste un
    // caractère de texte normal, contrairement à une balise HTML.
    { key: 'rating', label: 'Note Bédéthèque', icon: '⭐', header: 'Note', render: v => {
        const ci = v.comicinfo || {};
        if (!ci.communityrating) return '—';
        return `${ci.communityrating}/5${ci.communityratingcount ? ` (${ci.communityratingcount} votes)` : ''}`;
    } },
    { key: 'quality', label: 'Qualité', icon: '🖼️', header: 'Qualité', filterType: 'text', render: v => _volumeQualityLabel(v) || '—' },
    { key: 'releaser', label: 'Releaser', icon: '📀', header: 'Releaser', filterType: 'text', render: v => v.release_group || '—' },
    // ISBN de l'album d'après le catalogue Bédéthèque en cache (get_series_volumes).
    { key: 'isbn', label: 'ISBN', icon: '🔢', header: 'ISBN', filterType: 'text', render: v => v.isbn || '—' },
    { key: 'blackAndWhite', label: 'Noir & Blanc', icon: '◐', header: 'N&B', render: v => _isBlackAndWhiteVolume(v) ? 'Oui' : 'Non' },
];

// Valeur "Date" (année de publication) d'un tome - colonne par défaut de la vue tableau,
// factorisée ici puisque lue à la fois par buildVolumeTableRowHtml (affichage) et
// _volumeTableSortValue (tri).
// Date de parution d'un album: jour/mois/année quand on les connaît (ComicInfo, rempli depuis
// Bédéthèque), sinon mois/année ou l'année seule. Bédéthèque date au 1er du mois les albums dont
// il ne connaît que le mois du dépôt légal: un « 1 » est donc affiché comme mois/année.
function _volumeDateParts(v) {
    const ci = v.comicinfo || {};
    const year = parseInt(ci.year || v.year, 10) || null;
    const month = year ? (parseInt(ci.month, 10) || null) : null;
    const day = month ? (parseInt(ci.day, 10) || null) : null;
    return { year, month, day: day === 1 ? null : day };
}

// Affiché: mois/année (ou l'année seule); la date complète, quand le jour est connu, est
// donnée en infobulle (voir _volumeDateTooltipAttr).
function _volumeDateLabel(v) {
    const { year, month } = _volumeDateParts(v);
    if (!year) return '—';
    return month ? `${String(month).padStart(2, '0')}/${year}` : String(year);
}

function _volumeDateTooltipAttr(v) {
    const { year, month, day } = _volumeDateParts(v);
    if (!year || !month || !day) return '';
    const pad = n => String(n).padStart(2, '0');
    return ` data-tooltip="Parution le ${pad(day)}/${pad(month)}/${year}"`;
}

function _volumeDateSortKey(v) {
    const { year, month, day } = _volumeDateParts(v);
    if (!year) return null;
    return `${year}-${String(month || 0).padStart(2, '0')}-${String(day || 0).padStart(2, '0')}`;
}

let visibleVolumeTableColumns = new Set(JSON.parse(localStorage.getItem('volumeTableVisibleColumns') || '[]'));

function toggleVolumeTableColumn(key) {
    if (visibleVolumeTableColumns.has(key)) {
        visibleVolumeTableColumns.delete(key);
    } else {
        visibleVolumeTableColumns.add(key);
    }
    localStorage.setItem('volumeTableVisibleColumns', JSON.stringify([...visibleVolumeTableColumns]));
    const section = document.getElementById('series-volumes-section');
    if (currentSeriesDetail && section) {
        cleanupDetachedDropdownMenus();
        section.innerHTML = buildVolumesSectionHtml(currentSeriesDetail);
        renderVolumeTableColumnsMenu();
        initClearableSearchInputs(section);
    }
}

function renderVolumeTableColumnsMenu() {
    const menu = document.getElementById('volume-table-columns-menu');
    if (!menu) return;
    menu.innerHTML = VOLUME_TABLE_OPTIONAL_COLUMNS.map(col => `
        <button class="toolbar-dropdown-item${visibleVolumeTableColumns.has(col.key) ? ' active' : ''}"
                onclick="toggleVolumeTableColumn('${col.key}')">${col.icon} ${col.label}</button>
    `).join('');
}

// Valeur comparable d'un tome pour une colonne triable donnée - null/'' pour une donnée
// absente (ex: taille/format d'un tome non possédé), toujours envoyée en fin de liste par
// _compareVolumesForSort quel que soit le sens du tri.
// Qualité d'un tome : taille réelle des pages (mesurée dans le fichier, voir page_size.py),
// avec une étiquette tirée du plus grand côté, sinon la qualité lue dans le nom de fichier.
// « Basse déf. » suit le seuil réglable de l'upscaling (Configuration > Upscaling, 1600 px
// par défaut), le même que le bouton HD du lecteur et la page Upscaling.
function _lowDefMaxSide() {
    return typeof bullarrLowDefMaxSide === 'function' ? bullarrLowDefMaxSide() : 1600;
}

function _volumeQualityTier(v) {
    const side = Math.max(v.page_width || 0, v.page_height || 0);
    if (!side) return '';
    if (side <= _lowDefMaxSide()) return 'Basse déf.';
    if (side < 2500) return 'Standard';
    return 'HD';
}

function _volumeQualityLabel(v) {
    if (v.page_width && v.page_height) return `${v.page_width}×${v.page_height} · ${_volumeQualityTier(v)}`;
    return v.resolution ? String(v.resolution) : '';
}

// Tome passé en HD sur le serveur : « Real-ESRGAN rapide, le 13/11/2026 ».
function _volumeUpscaledText(v) {
    if (!v.upscaled) return '';
    const date = v.upscaled.at ? new Date(String(v.upscaled.at).replace(' ', 'T') + (String(v.upscaled.at).includes('Z') ? '' : 'Z')) : null;
    const when = date && !isNaN(date) ? `le ${date.toLocaleDateString('fr-FR')}` : '';
    return ['Upscalé', v.upscaled.model ? `avec ${v.upscaled.model}` : '', when].filter(Boolean).join(' ');
}

// « je veux voir les albums qui ont été upscalés dans la liste, aperçu et tableau » :
// étiquette à côté du titre du tome, modèle et date en infobulle.
function buildVolumeUpscaledBadgeHtml(v, iconOnly = false) {
    if (!v.upscaled) return '';
    // Tableau : icône devant le nom, qui est coupé par « … » quand il est long.
    if (iconOnly) return `<span class="volume-upscaled-badge volume-upscaled-badge-icon" data-tooltip="${escapeHtml(_volumeUpscaledText(v))}" aria-label="Upscalé">${svgIcon('sparkles')}</span>`;
    return ` <span class="volume-upscaled-badge" data-tooltip="${escapeHtml(_volumeUpscaledText(v))}">${svgIcon('sparkles')} Upscalé</span>`;
}

function _volumeTableSortValue(v, column) {
    const ci = v.comicinfo || {};
    switch (column) {
        case 'number':
            return v.volume_number ?? v.integral_number ?? v.hs_number ?? v.episode_number ?? null;
        case 'name':
            return (ci.title || v.filename || '').toLowerCase();
        case 'date':
            return _volumeDateSortKey(v);
        case 'format':
            return (v.format || '').toLowerCase();
        case 'size':
            return v.file_size ?? null;
        case 'path':
            return (v.filepath || '').toLowerCase();
        case 'quality':
            return Math.max(v.page_width || 0, v.page_height || 0) || null;
        default: {
            const col = VOLUME_TABLE_OPTIONAL_COLUMNS.find(c => c.key === column);
            return col ? col.render(v) : null;
        }
    }
}

function _volumeNumberSortTier(v) {
    if (v.volume_number !== null && v.volume_number !== undefined) return 0;
    if (v.is_integral) return 1;
    if (v.is_hs) return 2;
    if (v.is_episode) return 3;
    if (v.is_special) return 4;
    return 5;
}

function _compareVolumesForSort(a, b, column, direction) {
    if (column === 'number') {
        const tierA = _volumeNumberSortTier(a);
        const tierB = _volumeNumberSortTier(b);
        if (tierA !== tierB) return tierA - tierB;
        // « 13bis ca devrait etre apres 13 » : même numéro, la variante Bis vient après.
        if (tierA === 0 && a.volume_number !== b.volume_number) {
            const diff = Number(a.volume_number) - Number(b.volume_number);
            if (!Number.isNaN(diff)) return direction === 'asc' ? diff : -diff;
        }
        if (tierA === 0 && !!a.is_bis !== !!b.is_bis) {
            const bisCmp = a.is_bis ? 1 : -1;
            return direction === 'asc' ? bisCmp : -bisCmp;
        }

        const la = volumeNumberLabel(a);
        const lb = volumeNumberLabel(b);
        const cmp = String(la).localeCompare(String(lb), 'fr', { numeric: true, sensitivity: 'base' });
        return direction === 'asc' ? cmp : -cmp;
    }

    const va = _volumeTableSortValue(a, column);
    const vb = _volumeTableSortValue(b, column);
    const aEmpty = va === null || va === undefined || va === '';
    const bEmpty = vb === null || vb === undefined || vb === '';
    if (aEmpty && bEmpty) return 0;
    if (aEmpty) return 1;
    if (bEmpty) return -1;

    const cmp = (typeof va === 'number' && typeof vb === 'number')
        ? va - vb
        : String(va).localeCompare(String(vb), 'fr', { numeric: true, sensitivity: 'base' });
    return direction === 'asc' ? cmp : -cmp;
}

// Vue "tableau" de la liste des tomes (nom/format/taille/emplacement), alternative à la
// vue "aperçu" en cartes (buildVolumeItemHtml) - même esprit que le bascule Aperçu/Tableau
// déjà existant pour la liste des séries sur la page bibliothèque (seriesViewMode), mais
// c'est un état/bascule séparé (volumesViewMode): les deux listes n'ont aucun rapport.
// Un tome "placeholder" (voir buildVolumeItemHtml) n'a ni format/taille/emplacement réels
// (rien sur disque) - ligne visuellement distincte (badge "Non possédé"), pas de menu
// ⚙️ Actions (rien à convertir/renommer/éditer sans fichier), juste le lien Bédéthèque
// s'il existe déjà (buildVolumeLinksIconHtml, même logique que la carte). Pour un tome
// possédé, la colonne "Actions" ne contient QUE le menu ⚙️ (buildVolumeActionsGearHtml) -
// "Non possédé" cliquable en vue tableau (recherche EBDZ/Prowlarr directement depuis le
// badge - référence currentSeriesDetail au clic plutôt que d'encoder le titre dans
// l'attribut, pas de risque de casser l'onclick sur un titre avec une apostrophe). Seule
// action de recherche pour un placeholder en vue tableau: l'icône 📡 séparée qui
// existait ici a été retirée, redondante avec ce badge déjà cliquable.
function buildVolumeTableMissingBadgeHtml(v) {
    const volNum = v.volume_number ?? v.integral_number ?? v.hs_number ?? v.episode_number ?? 'null';
    return `<span class="badge badge-missing" style="cursor:pointer;" onclick="event.stopPropagation(); searchMissingVolume(currentSeriesDetail.title, ${volNum}, {seriesId: currentSeriesDetail.id, isIntegral: ${!!v.is_integral}, isHs: ${!!v.is_hs}, isEpisode: ${!!v.is_episode}})" title="Rechercher ce tome sur EBDZ/Prowlarr">${svgIcon('search')} Non possédé</span>`;
}

// pas le bouton 🔗 Liens, qui n'est pas une action mais une consultation externe.
// Étiquette « Basse déf. » à côté du titre de la fiche, comme dans la Bibliothèque.
function _seriesDetailLowDefChipHtml(data) {
    const owned = (data.volumes || []).filter(hasVolumeFile);
    const low = owned.filter(v => _volumeQualityTier(v) === 'Basse déf.');
    if (!low.length) return '';
    const minSide = Math.min(...low.map(v => Math.max(v.page_width, v.page_height)));
    const count = owned.length > 1 ? ` ${low.length}/${owned.length}` : '';
    return `<span class="series-detail-chip series-detail-chip-lowdef" data-tooltip="${low.length} album${low.length > 1 ? 's' : ''} en basse définition (pages de ${minSide} px au plus)">${svgIcon('image')} Basse déf.${count}</span>`;
}

// Définition des pages sur la couverture (vue Aperçu des albums), façon « 1080p / FULL HD » :
// plus grand côté des pages en haut, catégorie dans le bandeau coloré.
function buildVolumeCoverQualityHtml(v) {
    const tier = _volumeQualityTier(v);
    if (!tier) return '';
    const side = Math.max(v.page_width, v.page_height);
    const cls = { 'Basse déf.': 'low', 'Standard': 'standard', 'HD': 'high' }[tier];
    const label = side >= 3500 ? 'Ultra HD' : { low: 'Basse déf', standard: 'Standard', high: 'HD' }[cls];
    return `<span class="volume-cover-quality volume-cover-quality-${cls}" data-tooltip="${escapeHtml(tier)} : pages de ${v.page_width}×${v.page_height} px" aria-label="${escapeHtml(tier)}"><span class="volume-cover-quality-size">${side}p</span><span class="volume-cover-quality-label">${label}</span></span>`;
}

// Sur la couverture (vue Aperçu des albums) : pastille ✓ pour un tome lu, barre de
// progression pour un tome commencé.
function buildVolumeCoverReadingHtml(v) {
    if (!v.komga_book_id && !v.komga_read_completed && !v.komga_read_page) return '';
    if (v.komga_read_completed) {
        return '<span class="volume-cover-read" title="Lu (Komga)" aria-label="Lu">✓</span>';
    }
    const pages = v.komga_pages_count || v.page_count;
    if (v.komga_read_page && pages) {
        const percent = Math.min(100, Math.round(100 * v.komga_read_page / pages));
        return `<span class="volume-cover-progress" title="Page ${v.komga_read_page}/${pages} (Komga)"><span style="width:${percent}%"></span></span>`;
    }
    return '';
}

// État de lecture d'un tome dans Komga : « ✓ Lu » ou la page atteinte (« p. 12/48 »).
function buildVolumeReadingBadgeHtml(v) {
    if (!v.komga_book_id && !v.komga_read_completed && !v.komga_read_page) return '';
    if (v.komga_read_completed) {
        return ' <span class="volume-reading-badge volume-reading-badge-done" title="Lu (Komga)">✓ Lu</span>';
    }
    if (v.komga_read_page) {
        const pages = v.komga_pages_count || v.page_count;
        return ` <span class="volume-reading-badge" title="En cours de lecture (Komga)">p. ${v.komga_read_page}${pages ? '/' + pages : ''}</span>`;
    }
    return '';
}

function buildVolumeTableRowHtml(v, isOneshot) {
    const ci = v.comicinfo || {};
    const numberLabel = volumeNumberLabel(v, isOneshot);
    const name = _displayVolumeTitle(v) || v.filename || `Tome ${numberLabel}`;
    const isPlaceholder = !hasVolumeFile(v);
    const actionsHtml = isPlaceholder
        ? `${buildVolumeLinksIconHtml(v)}${buildVolumeMissingActionsGearHtml(v)}`
        : buildVolumeActionIconsHtml(v);

    // Colonnes optionnelles bornées en largeur (voir .series-table-optional-cell,
    // réutilisée ici) - même raison que pour la liste des séries: un résumé/genre un peu
    // long ne doit pas élargir tout le tableau au-delà de son conteneur.
    const optionalCellsHtml = VOLUME_TABLE_OPTIONAL_COLUMNS
        .filter(col => visibleVolumeTableColumns.has(col.key))
        .map(col => {
            const value = String(col.render(v));
            // Colonne "rating": cellule cliquable -> modale des avis (voir
            // openBedethequeReviewsModal). Le rendu de la colonne reste du texte échappé
            // (voir commentaire de VOLUME_TABLE_OPTIONAL_COLUMNS plus haut, pas de HTML
            // dans col.render) - le onclick est ajouté sur le <td> lui-même, pas dans la
            // valeur, donc aucun contournement de l'échappement.
            const clickable = col.key === 'rating' && value !== '—';
            const clickAttrs = clickable ? ` onclick="openBedethequeReviewsModal(${v.id})" style="cursor: pointer;"` : '';
            return `<td class="series-table-optional-cell" data-label="${escapeHtml(col.header)}" title="${escapeHtml(value)}"${clickAttrs}>${escapeHtml(value)}</td>`;
        }).join('');

    // Case à cocher pour la sélection multiple - absente sur un placeholder (pas encore
    // possédé): aucune des actions groupées (supprimer/convertir/éditer/MAJ métadonnées)
    // n'a de sens sur un tome sans fichier, voir buildVolumeActionsGearHtml/
    // buildVolumeMissingActionsGearHtml qui font déjà cette même distinction.
    const selectCellHtml = isPlaceholder
        ? '<td class="volume-table-select-cell"></td>'
        : `<td class="volume-table-select-cell"><input type="checkbox" class="volume-table-row-checkbox" data-volume-id="${v.id}" ${selectedVolumeIds.has(v.id) ? 'checked' : ''} onchange="toggleVolumeTableRowSelection(${v.id}, this.checked)"></td>`;

    // data-group + visibilité initiale posée directement dans le HTML (pas dans un second
    // passage après insertion): filterVolumesTableRows reste la SEULE fonction qui décide
    // ensuite de row.style.display (filtre de colonne ET groupe replié combinés, voir son
    // commentaire) - poser l'état initial ici évite un flash "tout visible" avant qu'un
    // premier filtre ne tourne.
    const groupKey = _volumeGroupKey(v, isOneshot);
    const groupHiddenStyle = _isVolumeGroupCollapsed(groupKey) ? ' style="display:none;"' : '';

    return `
        <tr class="volume-table-row${isPlaceholder ? ' volume-table-row-placeholder' : ' volume-table-row-owned'}" data-group="${groupKey}"${groupHiddenStyle}>
            ${selectCellHtml}
            <td${v.is_special ? ` data-tooltip="${escapeHtml(_volumeNumberBadgeTooltip(v))}"` : ''}>${numberLabel}</td>
            <td class="volume-table-name" ${v.cover_path ? `data-cover="${escapeHtml('/' + v.cover_path)}"` : `data-tooltip="${escapeHtml(name)}"`} data-cover-title="${escapeHtml(name)}">${buildVolumeUpscaledBadgeHtml(v, true)}${escapeHtml(name)}${buildVolumeReadingBadgeHtml(v)}</td>
            <td style="white-space:nowrap;"${_volumeDateTooltipAttr(v)}>${escapeHtml(String(_volumeDateLabel(v)))}</td>
            <td>${isPlaceholder ? '—' : escapeHtml((v.format || '?').toUpperCase())}</td>
            <td style="white-space:nowrap;" data-raw-size="${v.file_size || 0}">${isPlaceholder ? '—' : formatBytes(v.file_size)}</td>
            <td class="volume-table-path" data-tooltip="${escapeHtml(v.filepath || '')}">${hasVolumeFile(v) ? escapeHtml(v.filepath) : (v.contained_in !== undefined ? _volumeContainedBadgeHtml(v, true) : buildVolumeTableMissingBadgeHtml(v))}</td>
            ${optionalCellsHtml}
            <td class="volume-table-actions"><div class="volume-table-actions-inner">${actionsHtml}</div></td>
        </tr>
    `;
}

// En-tête de colonne triable (voir setVolumesTableSort/_compareVolumesForSort): clic pour
// trier, avec flèche indiquant la colonne/le sens actifs. "Actions" n'a volontairement
// pas de tri, ce n'est pas une donnée du tome.
// filterCol/colIndex optionnels: fusionne le contrôle de filtre (voir
// _volumeTableFilterColumns) directement dans l'en-tête triable, sur la même ligne que
// le libellé plutôt qu'une <tr> de filtre séparée - même pattern/mêmes classes
// .th-filterable-* que _seriesTableHeaderHtml (liste des séries), voir son commentaire
// ("change toutes les filtre des tableaux avec le filter sur la meme ligne style hoover").
function _volumeTableHeaderHtml(column, label, filterCol, colIndex) {
    const active = volumesTableSort.column === column;
    const arrow = active ? (volumesTableSort.direction === 'asc' ? ' ↑' : ' ↓') : ' ↕';
    const filterHtml = filterCol ? `
        <span class="th-filterable-filter" onclick="event.stopPropagation()">
            <span class="th-filterable-icon" onclick="this.nextElementSibling.focus()">${svgIcon('filter')}</span>
            ${filterCol.type === 'select'
                ? `<select id="volume-table-filter-${column}" aria-label="Filtrer par ${escapeHtml(label)}" class="volume-table-filter-select th-filterable-control" data-col-index="${colIndex}" onchange="_syncFilterControlActive(this); filterVolumesTableRows()">
                       <option value="">Tous</option>
                       ${filterCol.values.map(v => `<option value="${escapeHtml(v)}">${escapeHtml(v)}</option>`).join('')}
                   </select>`
                : filterCol.type === 'size-bucket'
                // "le fitre taille change pour une echelle de selection style moins de
                // 100 mb, etc" - une échelle fixe (SEARCH_SIZE_BUCKETS, déjà utilisée par
                // le tableau de résultats de recherche, voir search-results-table.js) au
                // lieu d'un texte libre comparé au libellé formaté ("12,3 Mo") de la
                // cellule, jamais pratique à taper à la main pour trouver une plage.
                ? `<select id="volume-table-filter-${column}" aria-label="Filtrer par ${escapeHtml(label)}" class="volume-table-filter-select th-filterable-control" data-col-index="${colIndex}" data-size-bucket="1" onchange="_syncFilterControlActive(this); filterVolumesTableRows()">
                       ${SEARCH_SIZE_BUCKETS.map(b => `<option value="${b.value}">${escapeHtml(b.label)}</option>`).join('')}
                   </select>`
                : `<input type="text" id="volume-table-filter-${column}" aria-label="Filtrer par ${escapeHtml(label)}" class="volume-table-filter-input th-filterable-control" data-col-index="${colIndex}"
                           placeholder="Filtrer..." oninput="_syncFilterControlActive(this); filterVolumesTableRows()">`}
        </span>
    ` : '';
    return `
        <th class="volume-table-sortable${active ? ' volume-table-sort-active' : ''}" onclick="setVolumesTableSort('${column}')">
            <div class="th-filterable-row">
                <span class="th-filterable-label">${label}${arrow}</span>
                ${filterHtml}
            </div>
        </th>
    `;
}

// Une entrée par colonne filtrable de la vue tableau des tomes, dans le même ordre que
// les <td> produits par buildVolumeTableRowHtml (colonne Actions exclue) - même principe
// que _tableFilterColumns pour la liste des séries (voir son commentaire), demandé
// explicitement pour que la vue tableau des tomes ait les mêmes filtres/options que celle
// de la bibliothèque.
function _volumeTableFilterColumns(volumes) {
    const optional = VOLUME_TABLE_OPTIONAL_COLUMNS.filter(col => visibleVolumeTableColumns.has(col.key));
    const cols = [
        { label: '#', type: 'text' },
        { label: 'Nom', type: 'text' },
        // Filtre par année: une date complète par album rendrait la liste du filtre inutilisable.
        { label: 'Date', type: 'select', getValue: v => String(_volumeDateParts(v).year || '—') },
        { label: 'Format', type: 'select', getValue: v => hasVolumeFile(v) ? (v.format || '?').toUpperCase() : '—' },
        { label: 'Taille', type: 'size-bucket' },
        { label: 'Emplacement', type: 'text' },
        ...optional.map(col => ({
            label: col.header,
            type: col.filterType || 'select',
            getValue: col.render,
        })),
    ];
    for (const col of cols) {
        if (col.type === 'select') {
            col.values = [...new Set(volumes.map(col.getValue))].sort((a, b) => a.localeCompare(b, 'fr'));
        }
    }
    return cols;
}

// Filtre la vue tableau des tomes colonne par colonne - même logique que
// filterSeriesTableRows (liste des séries): correspondance exacte pour un filtre
// "select", sous-chaîne insensible à la casse pour un filtre "text".
function filterVolumesTableRows() {
    const controls = document.querySelectorAll('.volume-table-filter-input, .volume-table-filter-select');
    const active = [...controls]
        .map(el => ({
            colIndex: parseInt(el.dataset.colIndex),
            isSelect: el.tagName === 'SELECT',
            isSizeBucket: el.dataset.sizeBucket === '1',
            value: el.value.trim(),
        }))
        .filter(f => f.value);

    document.querySelectorAll('.volume-table-row').forEach(row => {
        const matches = active.every(f => {
            const cell = row.children[f.colIndex];
            if (!cell) return false;
            // Échelle Taille (voir _volumeTableFilterColumns/_volumeTableHeaderHtml): la
            // valeur brute en octets vit dans data-raw-size, jamais dans le texte formaté
            // ("12,3 Mo") de la cellule, sur lequel _searchResultMatchesSizeBucket ne
            // pourrait rien comparer.
            if (f.isSizeBucket) return _searchResultMatchesSizeBucket({ size: Number(cell.dataset.rawSize || 0) }, f.value);
            const text = cell.textContent.trim();
            return f.isSelect ? text === f.value : normalizeForSearch(text).includes(normalizeForSearch(f.value));
        });
        // Section repliable (voir toggleVolumeGroupSection): une ligne reste visible
        // seulement si elle correspond ET que son groupe n'est pas replié - seule fonction
        // qui décide de row.style.display, pour que filtre de colonnes et repli de section
        // composent correctement plutôt que de s'écraser l'un l'autre.
        row.style.display = (matches && !_isVolumeGroupCollapsed(row.dataset.group)) ? '' : 'none';
    });
}

function buildVolumesTableHtml(volumes, isOneshot) {
    // Reconstruction complète du tableau (nouvelle série, changement de filtre/vue/
    // colonnes) - la sélection précédente ne référence plus forcément les mêmes lignes,
    // voir le commentaire sur selectedVolumeIds.
    selectedVolumeIds.clear();

    const sortedVolumes = volumesTableSort.column
        ? [...volumes].sort((a, b) => _compareVolumesForSort(a, b, volumesTableSort.column, volumesTableSort.direction))
        : volumes;

    // Colonnes fixes + optionnelles, dans le même ordre que _volumeTableFilterColumns
    // (zippées par index ci-dessous) pour associer le bon filtre à chaque en-tête.
    // colIndex décalé de +1 (i + 1): row.children[0] est désormais la case à cocher, pas
    // la première colonne de données (voir filterVolumesTableRows, qui indexe row.children
    // par cet index pour retrouver le texte de la bonne cellule à filtrer).
    const fixedColumns = [
        { column: 'number', label: '#' },
        { column: 'name', label: 'Nom' },
        { column: 'date', label: 'Date' },
        { column: 'format', label: 'Format' },
        { column: 'size', label: 'Taille' },
        { column: 'path', label: 'Emplacement' },
    ];
    const optionalColumns = VOLUME_TABLE_OPTIONAL_COLUMNS
        .filter(col => visibleVolumeTableColumns.has(col.key))
        .map(col => ({ column: col.key, label: col.header }));

    const filterCols = _volumeTableFilterColumns(volumes);
    const headersHtml = [...fixedColumns, ...optionalColumns]
        .map((col, i) => _volumeTableHeaderHtml(col.column, col.label, filterCols[i], i + 1))
        .join('');

    // Sections repliables par type (voir _groupVolumesByType/toggleVolumeGroupSection) -
    // une <tr> d'en-tête par groupe (colspan sur toute la largeur), sautée si un seul type
    // est présent (cas courant, rien à distinguer). Le tri par colonne (sortedVolumes)
    // reste appliqué D'ABORD, _groupVolumesByType partitionne ensuite en préservant l'ordre
    // relatif au sein de chaque groupe.
    const totalColCount = 1 + fixedColumns.length + optionalColumns.length + 1;
    const bodyHtml = _groupVolumesByType(sortedVolumes, currentSeriesDetail && currentSeriesDetail.is_oneshot).map(g => {
        const rowsHtml = g.items.map(v => buildVolumeTableRowHtml(v, isOneshot)).join('');
        const collapsed = _isVolumeGroupCollapsed(g.key);
        return `
            <tr class="volume-group-header-row${collapsed ? ' volume-group-collapsed' : ''}" onclick="toggleVolumeGroupSection('${g.key}', this)">
                <td colspan="${totalColCount}">
                    <span class="volume-group-toggle">${svgIcon('chevron-down')}</span>
                    <strong>${escapeHtml(g.label)}</strong>
                    <span class="part-count">${_volumeGroupCountLabel(g.items)}</span>
                </td>
            </tr>
            ${rowsHtml}
        `;
    }).join('');

    return `
        <div class="volumes-table-wrapper">
            <table class="volumes-table">
                <thead>
                    <tr>
                        <th class="volume-table-select-cell"><input type="checkbox" id="volume-table-select-all" onchange="toggleAllVolumeTableSelection(this.checked)" title="Tout sélectionner (tomes visibles)"></th>
                        ${headersHtml}
                        <th>Actions</th>
                    </tr>
                </thead>
                <tbody>
                    ${bodyHtml}
                </tbody>
            </table>
        </div>
    `;
}

let volumesOwnershipFilter = 'all'; // 'all' | 'owned' | 'missing'

let selectedVolumeIds = new Set();

function buildVolumesViewSwitcherHtml() {
    // Bouton "⚙️ Colonnes" (voir VOLUME_TABLE_OPTIONAL_COLUMNS/toggleVolumeTableColumn) -
    // uniquement affiché en vue tableau, rien à configurer pour la vue aperçu en cartes.
    const columnsButtonHtml = volumesViewMode === 'table' ? `
            <div class="toolbar-dropdown" id="volume-table-columns-section">
                <button class="toolbar-btn toolbar-btn-icon-only" id="volume-table-columns-btn" onclick="toggleToolbarDropdown('volume-table-columns-menu', this)" title="Colonnes du tableau">
                    <span class="toolbar-btn-icon">${svgIcon('settings')}</span>
                </button>
                <div class="toolbar-dropdown-menu toolbar-dropdown-menu-right" id="volume-table-columns-menu" style="display: none;"></div>
            </div>` : '';
    return `
        <div class="view-switcher" style="margin-bottom: 12px;">
            <button class="view-switch-btn${volumesViewMode === 'overview' ? ' active' : ''}" onclick="setVolumesViewMode('overview')" title="Vue aperçu" aria-label="Vue aperçu">${svgIcon('list')} Aperçu</button>
            <button class="view-switch-btn${volumesViewMode === 'table' ? ' active' : ''}" onclick="setVolumesViewMode('table')" title="Vue tableau" aria-label="Vue tableau">${svgIcon('table')} Tableau</button>
            ${columnsButtonHtml}
            <span style="width:1px; align-self:stretch; background:var(--color-border); margin:0 4px;"></span>
            <button class="view-switch-btn view-switch-btn-icon-only${volumesOwnershipFilter === 'all' ? ' active' : ''}" onclick="setVolumesOwnershipFilter('all')" title="Tous les tomes" aria-label="Tous les tomes">${svgIcon('layout-list')}</button>
            <button class="view-switch-btn view-switch-btn-icon-only${volumesOwnershipFilter === 'owned' ? ' active' : ''}" onclick="setVolumesOwnershipFilter('owned')" title="Seulement les tomes déjà sur disque" aria-label="Seulement les tomes déjà sur disque">${svgIcon('check-check')}</button>
            <button class="view-switch-btn view-switch-btn-icon-only${volumesOwnershipFilter === 'missing' ? ' active' : ''}" onclick="setVolumesOwnershipFilter('missing')" title="Seulement les tomes manquants" aria-label="Seulement les tomes manquants">${svgIcon('x')}</button>
        </div>
    `;
}

function setVolumesOwnershipFilter(filter) {
    volumesOwnershipFilter = filter;
    // Même principe que setVolumesViewMode: re-rendu local depuis currentSeriesDetail,
    // pas de fetch réseau.
    const section = document.getElementById('series-volumes-section');
    if (currentSeriesDetail && section) {
        cleanupDetachedDropdownMenus();
        section.innerHTML = buildVolumesSectionHtml(currentSeriesDetail);
        renderVolumeTableColumnsMenu();
        initClearableSearchInputs(section);
    }
}

function _matchesVolumesOwnershipFilter(v) {
    if (volumesOwnershipFilter === 'owned') return isVolumeOwnedOrContained(v);
    if (volumesOwnershipFilter === 'missing') return !isVolumeOwnedOrContained(v);
    return true;
}

// "peux tu mettre un separateur entre volume normal et special / integrales / HS... le
// separateur peut close chaque section... fait la meme chose pour aperçu" - regroupement
// par TYPE de tome (à ne pas confondre avec data.parts, un regroupement par arc narratif
// indépendant), en sections repliables individuellement, appliqué aux deux vues (Aperçu
// ET Tableau). Ordre volontairement "normal d'abord": c'est ce qu'on vient chercher en
// premier sur une fiche série, les à-côtés (HS/intégrales/épisodes) ensuite.
// "il y a un volume COF. ce n'est pas un volume, c'est un spécial... same for everything
// that is not a volume, no all in volumes as there are not" - dernière section, fourre-
// tout pour tout ce qui n'est ni un tome classique ni INT/HS/Épisode (coffrets, tirages,
// rééditions promotionnelles... voir _parse_special_prefix, blueprints/bedetheque/
// scraper.py - pas de vocabulaire fermé possible côté Bédéthèque).
const VOLUME_GROUP_ORDER = ['volume', 'episode', 'integral', 'hs', 'special'];
const VOLUME_GROUP_LABELS = { volume: 'Volumes', integral: 'Intégrales', hs: 'Hors-série', episode: 'Épisodes', special: 'Spéciaux' };
const VOLUME_GROUP_TOOLTIPS = {
    special: 'Coffrets, tirages spéciaux, rééditions promotionnelles, recueils... tout ce qui n\'est ni un tome classique, ni une intégrale/hors-série/épisode. Le code affiché (ex. "COF", "TT") vient directement de Bédéthèque.'
};

function _volumeGroupKey(v, isOneshot = false) {
    // Un one-shot reste un volume dans l'interface, même si une ancienne ligne
    // de base porte encore is_special=1.
    if (isOneshot && !v.is_integral && !v.is_hs && !v.is_episode) return 'volume';
    if (v.is_integral) return 'integral';
    if (v.is_hs) return 'hs';
    if (v.is_episode) return 'episode';
    if (v.is_special) return 'special';
    // Un album non numéroté mais non marqué spécial reste un volume (notamment un
    // one-shot dont la série a ensuite été repassée en mode normal). La catégorie
    // "Spéciaux" est réservée aux lignes explicitement marquées is_special=1.
    return 'volume';
}

// Un seul tome (série sans HS/intégrale du tout, cas de très loin le plus courant): pas
// la peine d'afficher un unique en-tête "Volumes" qui ne sépare jamais rien - les sections
// ne servent qu'à distinguer plusieurs types coexistants.
function _groupVolumesByType(volumes, isOneshot = false) {
    const buckets = {};
    for (const v of volumes) {
        const key = _volumeGroupKey(v, isOneshot);
        (buckets[key] = buckets[key] || []).push(v);
    }
    return VOLUME_GROUP_ORDER.filter(key => buckets[key] && buckets[key].length)
        .map(key => ({ key, label: VOLUME_GROUP_LABELS[key], items: buckets[key] }));
}

function _volumeGroupCountLabel(items) {
    const owned = items.filter(v => isVolumeOwnedOrContained(v)).length;
    return `${owned} / ${items.length}`;
}

// Replié/déplié persisté (localStorage, même mécanique que les groupes de la sidebar -
// voir nav.js) - propre à chaque type, PAS à la série: "Hors-série" replié une fois reste
// replié en ouvrant une autre fiche série, cohérent avec le fait que ce sont les mêmes 4
// types partout dans l'app.
function _isVolumeGroupCollapsed(key) {
    try { return localStorage.getItem('volumeGroupCollapsed_' + key) === 'true'; } catch (e) { return false; }
}

function toggleVolumeGroupSection(key, headerEl) {
    const collapsed = !_isVolumeGroupCollapsed(key);
    try { localStorage.setItem('volumeGroupCollapsed_' + key, String(collapsed)); } catch (e) { /* ignore */ }

    // Aperçu: la classe vit sur le wrapper englobant (.volume-group-section), dont le CSS
    // masque la .volume-list ET fait pivoter le chevron par sélecteur descendant. Tableau:
    // pas de wrapper autour des <tr> (une <tr> d'en-tête ne peut pas en contenir d'autres) -
    // la classe est donc posée directement sur headerEl (la <tr> cliquée elle-même) pour
    // que son propre chevron pivote ; ses lignes de données, elles, sont masquées à part
    // via filterVolumesTableRows ci-dessous (seule fonction qui décide de row.style.display,
    // pour ne jamais laisser ce mécanisme et le filtre de colonnes se marcher dessus).
    const section = headerEl.closest('.volume-group-section');
    (section || headerEl).classList.toggle('volume-group-collapsed', collapsed);

    if (typeof filterVolumesTableRows === 'function' && document.querySelector('.volume-table-row')) {
        filterVolumesTableRows();
    }
}

// Une section repliable (vue Aperçu) - même habillage visuel que .part-section/.part-header
// (regroupement par arc narratif, déjà existant) pour rester cohérent, avec en plus le
// repli/dépli (voir toggleVolumeGroupSection).
function _volumeGroupSectionHtml(g, data) {
    const collapsed = _isVolumeGroupCollapsed(g.key);
    return `
        <div class="volume-group-section part-section${collapsed ? ' volume-group-collapsed' : ''}">
            <div class="part-header volume-group-header" onclick="toggleVolumeGroupSection('${g.key}', this)"${VOLUME_GROUP_TOOLTIPS[g.key] ? ` data-tooltip="${escapeHtml(VOLUME_GROUP_TOOLTIPS[g.key])}"` : ''}>
                <span class="volume-group-title">
                    <span class="volume-group-toggle">${svgIcon('chevron-down')}</span>
                    <h3>${escapeHtml(g.label)}</h3>
                </span>
                <span class="part-count">${_volumeGroupCountLabel(g.items)}</span>
            </div>
            <div class="volume-list">
                ${g.items.map(v => buildVolumeItemHtml(v, data.is_oneshot, data.title, data.id)).join('')}
            </div>
        </div>
    `;
}

function buildVolumesSectionHtml(data) {
    let volumesHtml = '';
    let volumesViewSwitcherHtml = '';

    const filteredVolumes = (data.volumes || []).filter(_matchesVolumesOwnershipFilter);

    // Vue "tableau" (nom/format/taille/emplacement): à plat, ignore volontairement le
    // regroupement par partie (data.parts) - un tableau reste lisible sans sections,
    // contrairement à la vue aperçu où le regroupement aide à s'y retrouver visuellement
    if ((data.volumes || []).length > 0) {
        volumesViewSwitcherHtml = buildVolumesViewSwitcherHtml();
    }

    // Barre d'actions groupées, repliée (display:none) tant qu'aucun tome n'est
    // sélectionné - voir updateVolumeBulkActionsBar/toggleVolumeTableRowSelection. Existe
    // maintenant dans les deux vues ("dans la bibliothèque il n'y a pas moyen de
    // sélectionner plusieurs volumes... vue aperçu" - la case à cocher en vue cartes,
    // voir buildVolumeItemHtml, alimente le même Set selectedVolumeIds que la vue tableau).
    let volumeBulkActionsBarHtml = ((data.volumes || []).length > 0)
        ? `<div id="volume-bulk-actions-bar" class="volume-bulk-actions-bar" style="display:none;"></div>`
        : '';

    if (volumesViewMode === 'table' && (data.volumes || []).length > 0) {
        volumesHtml = buildVolumesTableHtml(filteredVolumes, false);
    } else if (data.has_parts && data.parts) {
        const partNumbers = Object.keys(data.parts).sort((a, b) => parseInt(a) - parseInt(b));

        if (partNumbers.length > 0) {
            volumesHtml = partNumbers.map(partNum => {
                const part = data.parts[partNum];
                const partVolumes = part.volumes.filter(_matchesVolumesOwnershipFilter);
                if (partVolumes.length === 0) return '';
                return `
                    <div class="part-section">
                        <div class="part-header">
                            <h3>📖 ${escapeHtml(part.name)}</h3>
                            <span class="part-count">${partVolumes.length} ${pluralize(partVolumes.length, 'volume')}</span>
                        </div>
                        <div class="volume-list">
                            ${partVolumes.map(v => buildVolumeItemHtml(v, false, data.title, data.id)).join('')}
                        </div>
                    </div>
                `;
            }).join('');
        }
    }

    // Un one-shot est présenté comme une série de plusieurs albums: même tableau, mêmes cartes.
    if (!volumesHtml) {
        volumesHtml = _groupVolumesByType(filteredVolumes, data.is_oneshot).map(g => _volumeGroupSectionHtml(g, data)).join('');
    }

    if (!volumesHtml && (data.volumes || []).length > 0) {
        volumesHtml = '<p class="help-text" style="padding:12px 0;">Aucun tome ne correspond à ce filtre.</p>';
    }

    return `${volumesViewSwitcherHtml}${volumeBulkActionsBarHtml}${volumesHtml}`;
}


function toggleVolumeTableRowSelection(volumeId, checked) {
    if (checked) selectedVolumeIds.add(volumeId); else selectedVolumeIds.delete(volumeId);
    updateVolumeBulkActionsBar();
}

// "Tout sélectionner": seulement les lignes actuellement VISIBLES (respecte un filtre de
// colonne déjà actif, voir filterVolumesTableRows) - sélectionner en plus des lignes
// masquées par le filtre courant surprendrait plus qu'autre chose.
function toggleAllVolumeTableSelection(checked) {
    document.querySelectorAll('.volume-table-row').forEach(row => {
        if (row.style.display === 'none') return;
        const checkbox = row.querySelector('.volume-table-row-checkbox');
        if (!checkbox) return;
        checkbox.checked = checked;
        const id = parseInt(checkbox.dataset.volumeId, 10);
        if (checked) selectedVolumeIds.add(id); else selectedVolumeIds.delete(id);
    });
    updateVolumeBulkActionsBar();
}

function clearVolumeTableSelection() {
    selectedVolumeIds.clear();
    document.querySelectorAll('.volume-table-row-checkbox').forEach(cb => { cb.checked = false; });
    const selectAll = document.getElementById('volume-table-select-all');
    if (selectAll) selectAll.checked = false;
    updateVolumeBulkActionsBar();
}

function updateVolumeBulkActionsBar() {
    const bar = document.getElementById('volume-bulk-actions-bar');
    if (!bar) return;
    const count = selectedVolumeIds.size;
    if (count === 0) {
        bar.style.display = 'none';
        bar.innerHTML = '';
        return;
    }
    bar.style.display = 'flex';
    bar.innerHTML = `
        <span class="volume-bulk-actions-count">${count} ${pluralize(count, 'tome')} ${pluralize(count, 'sélectionné')}</span>
        <button class="btn-neutral-sm" onclick="bulkEditSelectedVolumes()">${svgIcon('pencil')} Éditer</button>
        <button class="btn-neutral-sm" onclick="bulkDownloadSelectedVolumes()">${svgIcon('download')} Télécharger</button>
        <button class="btn-neutral-sm" onclick="bulkConvertSelectedVolumes()">${svgIcon('package')} Convertir en cbz</button>
        <button class="btn-neutral-sm" onclick="bulkRefreshSelectedVolumes()">${svgIcon('refresh-cw')} Actualiser</button>
        <button class="btn-neutral-sm" onclick="bulkUpdateMetadataSelectedVolumes()">${svgIcon('tag')} MAJ métadonnées</button>
        <button class="btn-danger-sm" onclick="bulkDeleteSelectedVolumes()">${svgIcon('trash-2')} Supprimer</button>
        <button class="btn-neutral-sm" onclick="clearVolumeTableSelection()">Annuler la sélection</button>
    `;
}

// Résout les ids sélectionnés en objets tome complets depuis currentSeriesDetail (déjà en
// mémoire, pas de fetch) - filtre les ids qui ne s'y retrouvent plus (course avec un
// rafraîchissement entretemps) plutôt que de planter sur un undefined.
function _selectedVolumesData() {
    const all = (currentSeriesDetail && currentSeriesDetail.volumes) || [];
    return [...selectedVolumeIds].map(id => all.find(v => v.id === id)).filter(Boolean);
}

// Pattern "sélection groupée" commun aux 3 actions ci-dessous (voir aussi le même
// pattern sur /verification, CLAUDE.md): traitement SÉQUENTIEL (jamais Promise.all - les
// écritures Bédéthèque sont déjà limitées côté serveur par un délai anti-bot, les
// paralléliser ne les accélérerait pas, juste plus de requêtes en vol à la fois), un seul
// toast mis à jour au fil de la progression, échecs individuels collectés pour une seule
// alerte récapitulative à la fin plutôt qu'une popup par échec.
async function _runBulkVolumeAction(volumes, toastId, verbFn, actionFn) {
    const failures = [];
    for (let i = 0; i < volumes.length; i++) {
        const v = volumes[i];
        showToast(toastId, `${verbFn(i + 1, volumes.length)}`);
        try {
            const response = await actionFn(v);
            const data = await response.json();
            if (!data.success) failures.push(`${v.filename || v.id}: ${data.error || 'erreur inconnue'}`);
        } catch (error) {
            failures.push(`${v.filename || v.id}: ${error.message}`);
        }
    }
    showToast(toastId, failures.length ? `Terminé avec ${failures.length} ${pluralize(failures.length, 'erreur')}` : 'Terminé', { icon: failures.length ? 'triangle-alert' : 'check', autoHideMs: 4000 });
    if (failures.length) alert('❌ Échecs:\n' + failures.join('\n'));
    clearVolumeTableSelection();
    if (currentSeriesDetail) await renderSeriesDetail(currentSeriesDetail.id);
}

async function bulkDeleteSelectedVolumes() {
    const volumes = _selectedVolumesData();
    if (volumes.length === 0) return;
    if (!confirm(`Supprimer le fichier de ${volumes.length} ${pluralize(volumes.length, 'tome')} ?\n\nLes tomes resteront suivis comme manquants (leur fiche n'est pas retirée).`)) return;

    await _runBulkVolumeAction(
        volumes, 'bulk-delete-volumes',
        (i, n) => `Suppression... (${i}/${n})`,
        v => fetch(`/api/volumes/${v.id}`, { method: 'DELETE' })
    );
}

async function bulkConvertSelectedVolumes() {
    const volumes = _selectedVolumesData();
    const convertible = volumes.filter(v => ['cbr', 'pdf', 'zip'].includes((v.format || '').toLowerCase()));
    const skipped = volumes.length - convertible.length;
    if (convertible.length === 0) {
        alert("Aucun tome sélectionné n'est dans un format convertible (cbr/pdf/zip).");
        return;
    }
    if (!confirm(`Convertir ${convertible.length} ${pluralize(convertible.length, 'tome')} en cbz ?${skipped ? ` (${skipped} ${pluralize(skipped, 'tome')} déjà dans un autre format ${pluralize(skipped, 'sera', 'seront')} ${pluralize(skipped, 'ignoré')})` : ''}`)) return;

    const toastId = 'bulk-convert-volumes';
    try {
        const response = await fetch('/api/bedetheque/convert-volumes-batch', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ volume_ids: convertible.map(v => v.id) })
        });
        const data = await response.json();
        if (!data.success) {
            showToast(toastId, `❌ Erreur: ${data.error || 'erreur inconnue'}`, { icon: 'triangle-alert', autoHideMs: 6000 });
            return;
        }
        showToast(toastId, `Conversion... (${convertible.length} ${pluralize(convertible.length, 'tome')})`, { icon: 'loader-circle', autoHideMs: 4000 });
        clearVolumeTableSelection();
    } catch (error) {
        showToast(toastId, `❌ Erreur de connexion: ${error.message}`, { icon: 'triangle-alert', autoHideMs: 6000 });
    }
}

async function bulkRefreshSelectedVolumes() {
    const volumes = _selectedVolumesData();
    if (volumes.length === 0) return;

    await _runBulkVolumeAction(
        volumes, 'bulk-refresh-volumes',
        (i, n) => `Actualisation... (${i}/${n})`,
        v => fetch(`/api/volumes/${v.id}/refresh`, { method: 'POST' })
    );
}

async function bulkUpdateMetadataSelectedVolumes() {
    const volumes = _selectedVolumesData();
    if (volumes.length === 0) return;
    if (!confirm(`Mettre à jour les métadonnées Bédéthèque de ${volumes.length} ${pluralize(volumes.length, 'tome')} ?`)) return;

    await _runBulkVolumeAction(
        volumes, 'bulk-update-metadata-volumes',
        (i, n) => `Mise à jour des métadonnées... (${i}/${n})`,
        v => fetch(`/api/bedetheque/update-metadata/volume/${v.id}`, { method: 'POST' })
    );
    showToast('komga-scan', 'Scan Komga demandé', { icon: 'radio', autoHideMs: 4000 });
}

function bulkEditSelectedVolumes() {
    const ids = [...selectedVolumeIds];
    if (ids.length === 0 || !currentSeriesDetail) return;
    startBulkEditQueue(currentSeriesDetail.id, ids);
}

// "Télécharger" en sélection groupée: un seul tome sélectionné -> téléchargement direct
// du fichier (même route qu'un tome isolé, voir buildVolumeActionsGearHtml), plusieurs
// tomes -> zip généré à la volée côté serveur (download_volumes_zip, blueprints/library/
// routes.py). fetch + blob comme downloadSeriesZip plus haut - une requête POST (le
// choix de tomes est arbitraire, pas juste un id dans l'URL) ne permet pas la simple
// navigation window.location.href utilisée pour un seul fichier.
async function bulkDownloadSelectedVolumes() {
    const volumes = _selectedVolumesData();
    if (volumes.length === 0) return;
    if (volumes.length === 1) {
        window.location.href = `/api/volumes/${volumes[0].id}/download`;
        return;
    }

    const toastId = 'bulk-download-volumes';
    showToast(toastId, `Préparation de l'archive (${volumes.length} ${pluralize(volumes.length, 'tome')})...`);
    try {
        const response = await fetch('/api/volumes/download-zip', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ ids: volumes.map(v => v.id) })
        });
        if (!response.ok) {
            const data = await response.json().catch(() => ({}));
            dismissToast(toastId);
            alert('❌ ' + (data.error || 'Erreur lors du téléchargement'));
            return;
        }
        const blob = await response.blob();
        const disposition = response.headers.get('Content-Disposition') || '';
        const match = disposition.match(/filename="?([^"]+)"?/);
        const filename = match ? match[1] : 'tomes-selection.zip';
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        a.remove();
        URL.revokeObjectURL(url);
        showToast(toastId, 'Terminé', { icon: 'check', autoHideMs: 4000 });
    } catch (error) {
        showToast(toastId, 'Erreur', { icon: 'circle-x', autoHideMs: 4000 });
        alert('❌ Erreur de connexion: ' + error.message);
    }
}

// "toutes ces series font parties du meme univers [...] on creera une entrée dans la
// base données pour univers" - chargé à part (pas dans data/bd du GET série principal):
// la grande majorité des séries n'appartiennent à aucun univers (pas de "Séries liées"
// sur Bédéthèque), autant ne pas alourdir la réponse principale pour ce cas courant.
// N'affiche rien (section vide) si universe est null.
async function loadSeriesUniverse(seriesId) {
    const container = document.getElementById(`series-universe-section-${seriesId}`);
    if (!container) return;
    try {
        const response = await fetch(`/api/bedetheque/universe/${seriesId}`);
        const data = await response.json();
        if (!data.success || !data.universe) return;

        const otherMembers = data.universe.members.filter(m => m.series_id !== seriesId);
        if (otherMembers.length === 0) return;

        const membersHtml = otherMembers.map(m => m.series_id
            ? `<a href="/series/${m.series_id}" class="universe-member-chip">${escapeHtml(m.title)}</a>`
            : `<span class="universe-member-chip universe-member-chip-external-wrap">
                   <a href="${escapeHtml(m.bedetheque_url)}" target="_blank" rel="noopener" class="universe-member-chip-external" data-tooltip="Pas encore dans votre bibliothèque"><img src="/static/img/bedetheque-logo.png" alt="">${escapeHtml(m.title)}</a>
                   <button type="button" class="universe-member-add-btn" onclick="addUniverseMemberSeries('${escapeForAttribute(m.bedetheque_url)}', ${data.universe.library_id}, ${seriesId}, '${escapeForAttribute(m.title)}', this)" data-tooltip="Ajouter cette série à la bibliothèque">+</button>
               </span>`
        ).join('');

        container.innerHTML = `
            <div class="series-detail-universe">
                <span class="series-detail-universe-label">
                    🌐 Univers <strong>${escapeHtml(data.universe.name || '')}</strong>
                    <button type="button" class="btn-icon-only" style="vertical-align:middle;" onclick="renameUniverse(${data.universe.id}, '${escapeForAttribute(data.universe.name || '')}', ${seriesId})" data-tooltip="Renommer cet univers">${svgIcon('pencil')}</button>
                </span>
                <div class="series-detail-universe-members">${membersHtml}</div>
            </div>
        `;
    } catch (error) {
        // Best-effort, section purement informative - une erreur ne doit pas gêner le
        // reste de la fiche série déjà affichée.
    }
}

async function addUniverseMemberSeries(bedethequeUrl, libraryId, viewingSeriesId, title, button) {
    button.disabled = true;
    showToast('universe-add-series', `⏳ Ajout de « ${title} »...`, { icon: 'loader-circle' });
    try {
        const response = await fetch('/api/bedetheque/add-series', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url: bedethequeUrl, library_id: libraryId })
        });
        const data = await response.json();
        if (!data.success) {
            showToast('universe-add-series', `❌ « ${title} » : ${data.error || 'erreur inconnue'}`, { icon: 'circle-x', autoHideMs: 5000 });
            button.disabled = false;
            return;
        }
        showToast('universe-add-series', `✅ « ${title} » ajoutée`, { icon: 'check', autoHideMs: 4000, href: `/series/${data.series_id}` });
        loadSeriesUniverse(viewingSeriesId);
    } catch (error) {
        showToast('universe-add-series', `❌ « ${title} » : ${error.message}`, { icon: 'circle-x', autoHideMs: 5000 });
        button.disabled = false;
    }
}

async function renameUniverse(universeId, currentName, viewingSeriesId) {
    const newName = prompt('Nouveau nom de l\'univers:', currentName);
    if (!newName || !newName.trim() || newName.trim() === currentName) return;

    showToast('universe-rename', `⏳ Renommage de l'univers...`, { icon: 'loader-circle' });
    try {
        const response = await fetch(`/api/bedetheque/universe/${universeId}/name`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name: newName.trim() })
        });
        const data = await response.json();
        if (!data.success) {
            showToast('universe-rename', `❌ ${data.error || 'Erreur inconnue'}`, { icon: 'circle-x', autoHideMs: 5000 });
            return;
        }
        if (data.errors && data.errors.length > 0) {
            showToast('universe-rename', `⚠️ Renommé, mais ${data.errors.length} déplacement(s) en échec`, { icon: 'triangle-alert', autoHideMs: 6000 });
        } else {
            showToast('universe-rename', `✅ Univers renommé « ${data.name} »`, { icon: 'check', autoHideMs: 4000 });
        }
        loadSeriesUniverse(viewingSeriesId);
    } catch (error) {
        showToast('universe-rename', `❌ ${error.message}`, { icon: 'circle-x', autoHideMs: 5000 });
    }
}

// Charge et affiche les détails d'une série dans le conteneur #modal-body de la page
// courante. Utilisé au chargement de series-detail.html, et pour rafraîchir la vue en
// place après une action (scan, renommage, toggle one-shot, enrichissement...)
// Série précédente/suivante (ordre alphabétique de la bibliothèque, comme la liste de la
// page bibliothèque) pour la navigation ◀/▶ du bandeau d'actions - extrait de
// renderSeriesDetail (qui mélangeait ce fetch/cette logique avec la construction du
// template) pour rester isolément lisible/modifiable sans toucher au reste de la fonction.
async function _computeAdjacentSeriesNav(seriesId, libraryId) {
    try {
        const librarySeriesResponse = await fetch(`/api/library/${libraryId}/series`);
        const librarySeries = await librarySeriesResponse.json();
        const currentIndex = librarySeries.findIndex(s => s.id === seriesId);
        return {
            prev: currentIndex > 0 ? librarySeries[currentIndex - 1] : null,
            next: (currentIndex >= 0 && currentIndex < librarySeries.length - 1) ? librarySeries[currentIndex + 1] : null
        };
    } catch (error) {
        console.error('Erreur chargement séries adjacentes:', error);
        return { prev: null, next: null };
    }
}

// Taille totale de la collection (somme des fichiers) - pas exposée telle quelle par
// l'API, calculée côté client à partir des volumes déjà chargés.
function _computeSeriesTotalSize(volumes) {
    return (volumes || []).filter(hasVolumeFile).reduce((sum, v) => sum + (v.file_size || 0), 0);
}

let seriesPathCorrectionId = null;
let seriesPathCorrectionSelectedPath = null;
let seriesPathCorrectionSearchTimer = null;
let seriesPathCorrectionSearchQuery = '';
let seriesPathCorrectionRequestId = 0;

async function openSeriesPathCorrection(seriesId) {
    let data = currentSeriesDetail;
    if (!data || data.id !== Number(seriesId) || !data.path) {
        try {
            const response = await fetch(`/api/series/${seriesId}`);
            data = await response.json();
            if (!response.ok || !data || !data.id || !data.path) {
                throw new Error(data?.error || 'Série ou emplacement introuvable');
            }
            currentSeriesDetail = data;
        } catch (error) {
            alert(`❌ Impossible de charger la série : ${error.message}`);
            return;
        }
    }
    seriesPathCorrectionId = Number(seriesId);
    seriesPathCorrectionSelectedPath = null;
    seriesPathCorrectionSearchQuery = '';
    let modal = document.getElementById('series-path-correction-modal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'series-path-correction-modal';
        modal.className = 'modal';
        document.body.appendChild(modal);
    }
    modal.innerHTML = `
        <div class="modal-content" style="max-width:720px; min-height:min(760px, 86vh);">
            <span class="close-modal" onclick="closeSeriesPathCorrection()">×</span>
            <h2>Corriger l'emplacement</h2>
            <p>Choisis le dossier réel dans la bibliothèque. Bullarr modifiera uniquement ses chemins enregistrés ; aucun fichier ne sera déplacé ni renommé.</p>
            <div id="series-path-correction-browser" style="margin-top:14px;"></div>
            <p id="series-path-correction-selection" style="margin:12px 0;color:var(--text-secondary,#6b7280);">Aucun dossier sélectionné</p>
            <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:18px;">
                <button class="btn-neutral" onclick="closeSeriesPathCorrection()">Annuler</button>
                <button id="series-path-correction-apply" class="btn" disabled onclick="applySeriesPathCorrection()">Appliquer</button>
            </div>
        </div>`;
    modal.classList.add('active');
    loadSeriesPathCorrectionFolders();
}

async function loadSeriesPathCorrectionFolders(path = null, search = '') {
    const browser = document.getElementById('series-path-correction-browser');
    if (!browser || !seriesPathCorrectionId) return;
    if (path) seriesPathCorrectionSearchQuery = '';
    const requestId = ++seriesPathCorrectionRequestId;
    const previousSearchInput = browser.querySelector('#series-path-correction-folder-search');
    const searchWasFocused = document.activeElement === previousSearchInput;
    const previousResults = browser.querySelector('.series-path-folder-results');
    if (previousResults) previousResults.innerHTML = '<p class="series-path-folder-empty">Recherche…</p>';
    else browser.textContent = 'Chargement des dossiers…';
    try {
        const params = new URLSearchParams();
        if (path) params.set('path', path);
        if (search) params.set('search', search);
        const query = params.size ? `?${params}` : '';
        const response = await fetch(`/api/series/${seriesPathCorrectionId}/path-correction/folders${query}`);
        const result = await response.json();
        if (requestId !== seriesPathCorrectionRequestId || search !== seriesPathCorrectionSearchQuery) return;
        if (!response.ok || !result.success) throw new Error(result.error || 'Dossiers indisponibles');
        const searching = !!result.search;
        const parent = result.parent_path
            ? `<button type="button" class="btn-neutral-sm series-path-folder-parent">← Dossier parent</button>` : '';
        const options = result.folders.map(folder =>
            `<button type="button" class="toolbar-dropdown-item series-path-folder-option" data-path="${escapeHtml(folder.path)}" data-action="${searching ? 'select' : 'navigate'}">${svgIcon('folder')} ${escapeHtml(folder.name)}</button>`
        ).join('') || `<p class="series-path-folder-empty">${searching ? 'Aucun dossier correspondant.' : 'Aucun sous-dossier.'}</p>`;
        browser.innerHTML = `<div><code>${escapeHtml(searching ? 'Recherche dans la bibliothèque' : result.path)}</code></div><div class="series-path-picker-row">${parent}<div class="toolbar-dropdown series-path-folder-dropdown"><span class="series-path-folder-label">Dossier de destination</span><button type="button" class="toolbar-btn" id="series-path-correction-folder-trigger" aria-haspopup="listbox">${svgIcon('folder')}<span class="series-path-folder-trigger-label">Choisir un dossier</span><span class="series-path-folder-trigger-chevron">${svgIcon('chevron-down')}</span></button><div class="toolbar-dropdown-menu series-path-folder-dropdown-menu" id="series-path-correction-folder-menu" style="display:none;"><input type="search" id="series-path-correction-folder-search" class="series-path-folder-search" value="${escapeHtml(search)}" placeholder="Rechercher un dossier…" autocomplete="off"><button type="button" class="toolbar-dropdown-item series-path-folder-current" data-path="${escapeHtml(result.path)}">${svgIcon('check')} Sélectionner ce dossier</button><div class="toolbar-dropdown-separator"></div><div class="series-path-folder-results" role="listbox">${options}</div></div></div></div>`;
        if (parent) browser.querySelector('.series-path-folder-parent').onclick = () => loadSeriesPathCorrectionFolders(result.parent_path);
        if (!searching && result.folders.length === 0) selectSeriesPathCorrectionFolder(result.path);
        const trigger = browser.querySelector('#series-path-correction-folder-trigger');
        const menu = browser.querySelector('#series-path-correction-folder-menu');
        const searchInput = browser.querySelector('#series-path-correction-folder-search');
        trigger.onclick = event => { event.stopPropagation(); toggleToolbarDropdown(menu.id); setTimeout(() => searchInput.focus(), 0); };
        if (searchWasFocused) {
            menu.style.display = 'block';
            searchInput.focus();
            searchInput.setSelectionRange(searchInput.value.length, searchInput.value.length);
        }
        searchInput.oninput = event => {
            seriesPathCorrectionSearchQuery = event.target.value;
            clearTimeout(seriesPathCorrectionSearchTimer);
            seriesPathCorrectionSearchTimer = setTimeout(() => loadSeriesPathCorrectionFolders(null, event.target.value), 180);
        };
        browser.querySelector('.series-path-folder-current').onclick = event => selectSeriesPathCorrectionFolder(event.currentTarget.dataset.path);
        browser.querySelectorAll('.series-path-folder-option').forEach(button => {
            button.onclick = event => {
                const target = event.currentTarget;
                if (target.dataset.action === 'select') selectSeriesPathCorrectionFolder(target.dataset.path);
                else loadSeriesPathCorrectionFolders(target.dataset.path);
            };
        });
    } catch (error) {
        browser.innerHTML = `<div class="error-message">${escapeHtml(error.message)}</div>`;
    }
}

function selectSeriesPathCorrectionFolder(path) {
    seriesPathCorrectionSelectedPath = path;
    const selection = document.getElementById('series-path-correction-selection');
    const apply = document.getElementById('series-path-correction-apply');
    if (selection) selection.innerHTML = `Dossier sélectionné : <code>${escapeHtml(path)}</code>`;
    if (apply) apply.disabled = false;
}

function closeSeriesPathCorrection() {
    const modal = document.getElementById('series-path-correction-modal');
    if (modal) modal.classList.remove('active');
    seriesPathCorrectionSelectedPath = null;
    seriesPathCorrectionId = null;
}

async function applySeriesPathCorrection() {
    if (!seriesPathCorrectionId || !seriesPathCorrectionSelectedPath) return;
    if (!confirm('Mettre à jour les chemins enregistrés dans Bullarr ? Le dossier sera validé avant écriture et aucun fichier ne sera déplacé.')) return;
    const response = await fetch(`/api/series/${seriesPathCorrectionId}/path-correction`, {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({path: seriesPathCorrectionSelectedPath, confirm: true})
    });
    const result = await response.json();
    if (!response.ok || !result.success) {
        alert(`Erreur: ${result.error || 'Correction impossible'}`);
        return;
    }
    const seriesId = seriesPathCorrectionId;
    document.dispatchEvent(new CustomEvent('seriesPathCorrectionApplied', { detail: { seriesId } }));
    closeSeriesPathCorrection();
    renderSeriesDetail(seriesId);
}

// Aperçu : quelques pages du début du premier tome possédé, lues dans le fichier lui-même
// (GET /api/series/<id>/preview-pages, vignettes en cache côté serveur). Chargé après
// l'affichage de la fiche pour ne pas la ralentir ; rien n'apparaît sans fichier.
let _seriesPreviewGallery = null;

async function loadSeriesPreviewPages(seriesId) {
    const slot = document.getElementById(`series-preview-pages-${seriesId}`);
    if (!slot) return;
    _seriesPreviewGallery = null;
    try {
        const response = await fetch(`/api/series/${seriesId}/preview-pages`);
        const data = await response.json();
        if (!response.ok || !data.success || !(data.pages || []).length) return;
        const label = data.volume_number != null ? `Tome ${data.volume_number}` : 'Premier tome';
        // Galerie : la couverture de la fiche, puis les pages (navigation dans la visionneuse).
        const cover = document.querySelector('.series-detail-cover.clickable-cover');
        const items = [];
        if (cover) items.push({ url: cover.currentSrc || cover.src, title: cover.alt || 'Couverture' });
        const firstPage = items.length;
        // Vrai numéro de la page dans l'album (couverture = page 1), pas son rang dans l'aperçu.
        const pageNumbers = data.pages.map((_, index) => (data.page_numbers || [])[index] ?? index + 1);
        data.pages.forEach((url, index) => items.push({ url, title: `${label} - page ${pageNumbers[index]}` }));
        _seriesPreviewGallery = { seriesId, items };
        slot.replaceChildren();
        data.pages.forEach((url, index) => {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'series-preview-page';
            button.setAttribute('aria-label', `${label}, page ${pageNumbers[index]} : agrandir`);
            // Sur mobile, seule la première vignette est visible, avec le nombre de pages en plus.
            if (index === 0 && data.pages.length > 1) button.dataset.more = `+${data.pages.length - 1}`;
            const img = document.createElement('img');
            img.src = url;
            img.alt = '';
            img.loading = 'lazy';
            button.appendChild(img);
            button.addEventListener('click', () => openCoverModal(url, items[firstPage + index].title,
                { items, index: firstPage + index }));
            slot.appendChild(button);
        });
        slot.hidden = false;
        // Série de plusieurs albums : « Lire » ouvre le tome de l'aperçu (premier tome possédé).
        const readSlot = document.getElementById(`series-read-slot-${seriesId}`);
        if (readSlot && data.volume_id) {
            const read = document.createElement('button');
            read.type = 'button';
            read.className = 'series-read-btn';
            read.setAttribute('aria-label', `Lire ${label.toLowerCase()}`);
            read.dataset.tooltip = `Lire ${label.toLowerCase()}`;
            read.innerHTML = `${svgIcon('play')} Lire`;
            read.addEventListener('click', () => openComicReader(Number(data.volume_id)));
            readSlot.replaceWith(read);
        }
    } catch (error) {
        console.warn('Aperçu des pages indisponible:', error);
    }
}

async function renderSeriesDetail(seriesId, { silent = false } = {}) {
    const modalBody = document.getElementById('modal-body');
    // silent : mise à jour sur place (« Recharger les albums ») - pas de spinner qui vide
    // la fiche, et la position de défilement est gardée.
    const keepScroll = silent ? { win: window.scrollY, body: modalBody ? modalBody.scrollTop : 0 } : null;

    // Donnée préchargée depuis la fiche précédente (voir prefetchAdjacentSeries) - si
    // présente et fraîche, on saute complètement le fetch ET le spinner: la navigation
    // ⬅️/➡️ arrive alors vraiment instantanée au lieu d'afficher un chargement pendant
    // l'aller-retour réseau qu'on vient justement d'éviter.
    const prefetched = _consumeSeriesPrefetch(seriesId);
    let data;

    if (prefetched) {
        data = prefetched;
    } else {
        if (!silent) modalBody.innerHTML = '<div class="loading"><div class="spinner"></div><p>Chargement des détails...</p></div>';

        try {
            const response = await fetch(`/api/series/${seriesId}`);

            // "quand une série a été supprimé ca fait l'erreur... change pour quelque
            // chose de mieux" - un lien/retour arrière/onglet resté ouvert vers une série
            // depuis supprimée (ou fusionnée dans une autre) tombait sur le message
            // d'erreur générique ci-dessous, affichant le JSON brut de la réponse Flask
            // ("Erreur serveur 404: {"error":"Série introuvable"}") - un cas suffisamment
            // fréquent et normal (pas un vrai problème serveur) pour son propre message,
            // avec un lien pour repartir vers la bibliothèque plutôt qu'une page bloquée.
            if (response.status === 404) {
                modalBody.innerHTML = `
                    <div class="no-data">
                        <span class="no-data-icon">🗑️</span>
                        <h2>Série introuvable</h2>
                        <p>Cette série n'existe plus - elle a probablement été supprimée ou fusionnée avec une autre depuis.</p>
                        <a href="/" class="series-detail-back-link">← Retour à la bibliothèque</a>
                    </div>
                `;
                return;
            }

            if (!response.ok) {
                const text = await response.text();
                throw new Error(`Erreur serveur ${response.status}: ${text.substring(0, 200)}`);
            }

            data = await response.json();
        } catch (error) {
            console.error('Erreur chargement série:', error);
            modalBody.innerHTML = `
                <div class="no-results">
                    <h2>❌ Erreur</h2>
                    <p>${escapeHtml(error.message)}</p>
                </div>
            `;
            return;
        }
    }

    try {
        // Sauvegarder le titre de la série pour la recherche
        currentSeriesTitle = data.title;
        currentSeriesDetail = data;

        adjacentSeriesNav = await _computeAdjacentSeriesNav(seriesId, data.library.id);
        prefetchAdjacentSeries();

        const totalSize = _computeSeriesTotalSize(data.volumes);

        // Liens directs Komga/Bédéthèque de la série, affichés à côté du titre (même
        // traitement que pour chaque volume): Komga = série matchée, Bédéthèque = match
        // persisté au niveau série (series.bedetheque_url, voir openBedethequeMatchModal),
        // avec repli sur le lien trouvé dans le ComicInfo d'un tome pour les séries
        // enrichies avant l'ajout de ce champ dédié
        const seriesBedethequeUrl = data.bedetheque.url || (data.volumes || [])
            .map(v => v.comicinfo && v.comicinfo.web)
            .find(web => web && /bedetheque\.com/i.test(web)) || null;
        const seriesKomgaLinkHtml = data.komga.url
            ? `<a href="${escapeHtml(data.komga.url)}" target="_blank" rel="noopener" class="volume-link-icon" title="Ouvrir sur Komga"><img src="/static/img/komga-logo.svg" alt="Komga"></a>`
            : '';
        const seriesBedethequeLinkHtml = seriesBedethequeUrl
            ? `<a href="${escapeHtml(seriesBedethequeUrl)}" target="_blank" rel="noopener" class="volume-link-icon" title="Ouvrir sur Bédéthèque"><img src="/static/img/bedetheque-logo.png" alt="Bédéthèque"></a>`
            : '';

        const oneshotFile = (data.is_oneshot && (data.volumes || []).length > 0)
            ? (data.volumes.find(v => hasVolumeFile(v)) || data.volumes[0])
            : null;
        const oneshotSearchNumber = oneshotFile
            ? (oneshotFile.volume_number ?? oneshotFile.integral_number ?? oneshotFile.hs_number ?? 'null')
            : 'null';
        const oneshotQualityText = oneshotFile && _volumeQualityLabel(oneshotFile)
            ? `🖼️ ${escapeHtml(_volumeQualityLabel(oneshotFile))}` : '';
        const oneshotReleaserText = oneshotFile && oneshotFile.release_group
            ? `📀 ${escapeHtml(String(oneshotFile.release_group))}` : '';
        const oneshotExtraParts = [oneshotReleaserText, oneshotQualityText].filter(Boolean);
        const oneshotExtraSuffix = oneshotExtraParts.length ? ` • ${oneshotExtraParts.join(' . ')}` : '';
        const oneshotMetaHtml = oneshotFile
            ? `<div class="volume-file-detail">
                <span>${buildVolumeFileDetailHtml(oneshotFile)}${oneshotExtraSuffix}</span>
              </div>`
            : '';

        let completenessIconHtml = '';
        if (data.bedetheque_complete != null) {
            const complete = !!data.bedetheque_complete;
            const label = complete ? 'Série complète' : 'Série incomplète';
            completenessIconHtml = `<span class="series-detail-chip ${complete ? 'series-detail-chip-complete' : 'series-detail-chip-incomplete'}" data-tooltip="${escapeHtml(label)} - ${escapeHtml(data.bedetheque_complete_reason || '')}">${svgIcon(complete ? 'check' : 'alert-triangle')} ${complete ? 'Complète' : 'Incomplète'}</span>`;
        }

        // Mise en page façon Sonarr: couverture en colonne de gauche occupant toute la
        // hauteur du bloc, titre + navigation précédent/suivant en haut à droite, puis
        // emplacement/taille du fichier et liens externes (révélés au survol pour ne pas
        // surcharger l'en-tête), et enfin le résumé
        const { prev: prevSeries, next: nextSeries } = adjacentSeriesNav;
        const navHtml = `
            <div class="series-detail-nav">
                <button class="series-nav-arrow" ${prevSeries ? `onclick="navigateToSeriesInPage(${prevSeries.id})"` : 'disabled'} data-tooltip="${prevSeries ? 'Précédent: ' + escapeHtml(prevSeries.title) : 'Aucune série précédente'}">‹</button>
                <button class="series-nav-arrow" ${nextSeries ? `onclick="navigateToSeriesInPage(${nextSeries.id})"` : 'disabled'} data-tooltip="${nextSeries ? 'Suivant: ' + escapeHtml(nextSeries.title) : 'Aucune série suivante'}">›</button>
            </div>
        `;

        const seriesEbdzLinkHtml = data.ebdz.thread_url
            ? `<a href="${escapeHtml(data.ebdz.thread_url)}" target="_blank" rel="noopener" class="volume-link-icon" title="Ouvrir sur EBDZ"><img src="/static/img/ebdz-logo.png" alt="EBDZ"></a>`
            : '';

        // Un seul et unique bloc de liens externes, quel que soit le type de série
        // (one-shot, intégrale ou album classique): les cartes/actions par tome
        // (buildVolumeActionIconsHtml) n'affichent plus Komga/Bédéthèque pour éviter
        // tout doublon avec ce bloc.
        //
        // Ouvert au clic (comme le menu ⚙️ Actions) plutôt qu'au survol avec une
        // animation max-width: cette ligne (.series-detail-stats) est en flex-wrap, donc
        // avec une fenêtre large tous les éléments tiennent sur une seule ligne sans
        // laisser de place à droite du déclencheur pour que les icônes s'y déploient -
        // elles se retrouvaient coupées/à moitié hors champ. Un menu détaché en
        // position:fixed (voir toggleToolbarDropdown) n'a plus ce problème: il s'affiche
        // par-dessus, sans dépendre de l'espace disponible dans la ligne.
        const seriesLinksMenuId = `series-links-menu-${seriesId}`;
        // États des listes personnelles (libellés des actions dans le menu Actions)
        const readLaterOn = !!data.to_read_later;
        const favoriteOn = !!data.is_favorite;
        // « bouton lu pour une série » : tous les tomes possédés.

        // Tags de la série (série.tags): popup à côté du menu Liens, sur le même modèle
        const seriesTagsMenuId = `series-tags-menu-${seriesId}`;
        const seriesTags = data.tags || [];
        const seriesTagsHtml = `
                <div class="toolbar-dropdown series-detail-tags">
                    <span class="series-detail-links-trigger" id="series-tags-trigger-${seriesId}" onclick="toggleToolbarDropdown('${seriesTagsMenuId}', this)" title="Éditer les tags de la série">${svgIcon('tag')} Tags (${seriesTags.length})</span>
                    <div class="toolbar-dropdown-menu series-detail-tags-menu" id="${seriesTagsMenuId}" style="display: none;">
                        <div class="series-detail-tags-list">
                            ${_seriesTagChipsHtml(seriesId, seriesTags)}
                        </div>
                        <div class="series-tag-add">
                            <input type="text" id="series-tag-input-${seriesId}" class="series-tag-input" placeholder="Nouveau tag" autocomplete="off" onclick="event.stopPropagation()" onkeydown="if(event.key==='Enter'){event.preventDefault();addSeriesTag(${seriesId}, event);}">
                            <button type="button" class="series-tag-add-btn" onclick="addSeriesTag(${seriesId}, event)" data-tooltip="Ajouter ce tag" aria-label="Ajouter ce tag">+</button>
                        </div>
                        <button type="button" class="series-tag-ai-btn" id="series-tag-ai-btn-${seriesId}" onclick="suggestSeriesTagsWithAi(${seriesId}, event)" data-tooltip="L'IA propose des tags à partir du résumé, des auteurs et du genre (Configuration → IA)">${svgIcon('sparkles')}<span>Proposer avec l'IA</span></button>
                        <div class="series-tag-ai-result" id="series-tag-ai-result-${seriesId}" hidden></div>
                    </div>
                </div>
            `;

        const seriesLinkCount = [seriesKomgaLinkHtml, seriesEbdzLinkHtml, seriesBedethequeLinkHtml].filter(Boolean).length;
        const seriesLinksHtml = (seriesKomgaLinkHtml || seriesEbdzLinkHtml || seriesBedethequeLinkHtml)
            ? `
                <div class="toolbar-dropdown series-detail-links">
                    <span class="series-detail-links-trigger" onclick="toggleToolbarDropdown('${seriesLinksMenuId}', this)" title="Liens externes">${svgIcon('link')} Liens (${seriesLinkCount})</span>
                    <div class="toolbar-dropdown-menu series-detail-links-menu" id="${seriesLinksMenuId}" style="display: none;">
                        <div class="series-detail-links-icons">
                            ${seriesKomgaLinkHtml}
                            ${seriesEbdzLinkHtml}
                            ${seriesBedethequeLinkHtml}
                        </div>
                    </div>
                </div>
            `
            : '';

        // Couverture: le local (extrait des fichiers) prime, avec repli sur les
        // métadonnées Bédéthèque - indispensable pour une série ajoutée depuis la
        // recherche Bédéthèque, qui n'a encore aucun fichier
        const bd = data.bedetheque || {};
        const detailCoverPath = data.local_cover_path || bd.cover_path
            || (data.komga && data.komga.cover_path) || null;
        // Résumé: Bédéthèque prime sur le local (contrairement à la couverture ci-dessus)
        // - Bédéthèque est la source de référence pour le texte descriptif (voir
        // CLAUDE.md), alors que local_summary vient du tag <Summary> du ComicInfo.xml
        // des tomes, souvent renseigné par un uploader avec des notes d'édition plutôt
        // Technical rationale retained for maintainability.
        // lieu du résumé Bédéthèque pourtant disponible pour cette série). manual_summary
        // (édition manuelle, voir openManualEditModal) reste prioritaire sur tout le reste
        // s'il a été explicitement saisi.
        const detailSummary = data.manual_summary || bd.description || data.local_summary || null;

        // "click on author will open a modal for other album from the same author"
        // (item #25 improvement.txt) - un nom cliquable seulement s'il existe une URL de
        // fiche auteur connue pour lui (bd.author_links, voir get_series_details côté
        // Flask): un nom sans URL (auteur sans fiche dédiée sur Bédéthèque) reste du texte
        // brut plutôt qu'un lien mort. Plusieurs noms possibles par cellule ("Untel,
        // Machin"), chacun cliquable indépendamment - même séparateur ", " que le join()
        // qui a produit cette chaîne côté serveur (voir update_series_bedetheque_info).
        const authorLinks = bd.author_links || {};
        function _authorNamesHtml(namesString) {
            if (!namesString) return '';
            return namesString.split(', ').map(name => {
                const url = authorLinks[name];
                return url
                    // lgtm [js/incomplete-html-attribute-sanitization] values are escaped for the exact HTML/JavaScript context before this fixed template is inserted.
                    ? `<span class="author-photo-slot" data-author-url="${escapeHtml(url)}"></span><a href="javascript:void(0)" style="cursor:pointer;" data-tooltip="Voir les autres albums de ${escapeHtml(name)}" onclick="openAuthorAlbumsModal('${escapeForAttribute(url)}', '${escapeForAttribute(name)}')">${escapeHtml(name)}</a>`
                    : escapeHtml(name);
            }).join(', ');
        }

        // Métadonnées Bédéthèque de la série (auteurs, éditeur, genre, statut, tomes
        // parus), affichées en grille "façon console" (voir .series-detail-meta-grid) -
        // scénariste et dessinateur sur une seule cellule "Auteur" quand c'est la même
        // personne (cas le plus courant), sinon deux cellules distinctes. Valeurs déjà
        // échappées/construites en HTML sûr ICI (voir _authorNamesHtml ci-dessus pour les
        // cellules auteur) - le rendu final ci-dessous n'échappe plus une seconde fois.
        const metaCells = [];
        if (bd.scenaristes && bd.dessinateurs && bd.dessinateurs !== bd.scenaristes) {
            metaCells.push(['Scénario', _authorNamesHtml(bd.scenaristes)]);
            metaCells.push(['Dessin', _authorNamesHtml(bd.dessinateurs)]);
        } else if (bd.scenaristes || bd.dessinateurs) {
            metaCells.push(['Auteur', _authorNamesHtml(bd.scenaristes || bd.dessinateurs)]);
        }
        if (bd.editeurs) metaCells.push(['Éditeur', escapeHtml(bd.editeurs)]);
        if (bd.genre) metaCells.push(['Genre', genreLinksHtml(bd.genre, data.library?.id ?? data.library_id ?? null)]);
        if (bd.status) {
            const years = bd.year_start ? ` (${bd.year_start}${bd.year_end && bd.year_end !== bd.year_start ? '-' + bd.year_end : ''})` : '';
            metaCells.push(['Statut', escapeHtml(`${bd.status}${years}`)]);
        }
        if (bd.total_volumes) metaCells.push(['Parus', escapeHtml(`${bd.total_volumes} tome${bd.total_volumes > 1 ? 's' : ''}`)]);
        if (bd.origin) metaCells.push(['Origine', bedethequeOriginHtml(bd.origin, true)]);
        const bdMetaHtml = metaCells.length
            ? `<div class="series-detail-meta-grid">${metaCells.map(([k, v]) =>
                `<div class="series-detail-meta-cell"><span class="k">${escapeHtml(k)}</span><span class="v">${v}</span></div>`
              ).join('')}</div>`
            : '';

        const detailCoverUrl = detailCoverPath ? `/${detailCoverPath}` : null;

        const headerHtml = `
            <a href="/" class="settings-back-link series-detail-back-link">← Retour à la bibliothèque</a>
            <div class="series-detail-header">
                <div class="series-detail-cover-col">
                    <div class="series-cover-stack">
                    ${detailCoverPath
                        ? `<img class="series-detail-cover clickable-cover" src="${escapeHtml(detailCoverUrl)}" alt="${escapeHtml(data.title)}" tabindex="0" role="button" title="Afficher la couverture">`
                        : `<div class="series-detail-cover series-detail-cover-placeholder">📚</div>`}
                    <div class="series-preview-pages" id="series-preview-pages-${seriesId}" hidden></div>
                    </div>
                    <span class="series-read-slot" id="series-read-slot-${seriesId}"></span>
                </div>
                <div class="series-detail-info">
                    <div class="series-detail-title-row">
                        <div class="series-detail-title-with-icon">
                            <h2 class="series-detail-title">${escapeHtml(data.title)}</h2>
                            ${completenessIconHtml}
                            ${_seriesDetailLowDefChipHtml(data)}
                            ${data.to_read_later ? `<span class="series-detail-chip series-detail-chip-read-later" data-tooltip="Dans ta liste à lire">${svgIcon('bookmark')} À lire</span>` : ''}
                            ${data.is_favorite ? `<span class="series-detail-chip series-detail-chip-favorite" data-tooltip="Dans tes favoris">${svgIcon('heart')} Favori</span>` : ''}
                        </div>
                        ${navHtml}
                    </div>
                    <div class="series-detail-stats">
                        <span>📖 ${data.total_volumes} ${pluralize(data.total_volumes, 'volume')}${
                            // Une intégrale (badge déjà affiché ci-dessus, avec son numéro)
                            // n'est pas un "vrai" one-shot au sens propre (une œuvre jamais
                            // découpée en tomes, alors qu'une intégrale en compile plusieurs):
                            // on n'affiche donc "One-shot" que si ce n'en est pas une. Un
                            // hors-série, lui, reste un one-shot valide (une parution spéciale
                            // publiée seule n'est pas contradictoire) : il ne supprime pas ce
                            // libellé
                            ''
                        }${data.has_parts ? ' • arcs/parties' : ''}</span>
                        <span>💾 ${formatBytes(totalSize)}</span>
                        <span class="series-location-tooltip" data-tooltip="${escapeHtml(data.path)}" tabindex="0">📁 ${escapeHtml(data.path)} <button type="button" class="btn-icon-only" style="vertical-align:middle;" data-tooltip="Corriger l'emplacement enregistré" aria-label="Corriger l'emplacement enregistré" onclick="openSeriesPathCorrection(${seriesId})">${svgIcon('pencil')}</button></span>
                        <div class="series-detail-menus">
                            ${seriesLinksHtml}
                            ${seriesTagsHtml}
                        </div>
                    </div>
                    ${bdMetaHtml}
                    <div id="series-universe-section-${seriesId}"></div>
                    ${detailSummary ? `<p class="series-detail-summary">${escapeHtml(detailSummary)}</p>` : ''}
                </div>
                <!--series-toolbar-->
            </div>
        `;

        // Bandeau d'actions façon Sonarr (icône + libellé), avec le statut de matching
        // EBDZ/Komga directement dans la toolbar (à côté de leur bouton respectif) et la
        // navigation vers la série précédente/suivante de la bibliothèque. MAJ
        // métadonnées/Renommer restent toujours ici, y compris pour un one-shot/
        // intégrale: la zone sous le titre (oneshotMetaHtml) n'affiche plus que les
        // liens externes pour ces séries, ces deux actions ne sont donc jamais doublées
        const oneshotDropdownItemHtml = (data.total_volumes <= 1 || data.is_oneshot) ? `
                            <button class="toolbar-dropdown-item" id="oneshot-btn-${seriesId}" onclick="toggleOneshot(${seriesId})" title="${data.is_oneshot ? 'Série marquée one-shot (pas de numérotation de tomes)' : 'Marquer cette série comme one-shot'}">${data.is_oneshot ? svgIcon('check') : svgIcon('star')} ${data.is_oneshot && oneshotFile && oneshotFile.is_integral ? 'Intégrale' : 'One-shot'}</button>
        ` : '';

        const toolbarHtml = `
            <div class="detail-toolbar">
                <div class="detail-toolbar-actions">
                    <div class="toolbar-dropdown">
                        <button class="toolbar-btn" id="series-actions-gear-${seriesId}" onclick="toggleToolbarDropdown('series-actions-menu-${seriesId}', this)" data-tooltip="Autres actions sur cette série">
                            <span class="toolbar-btn-icon">${svgIcon('settings')}</span><span class="toolbar-btn-label">Actions</span>
                        </button>
                        <div class="toolbar-dropdown-menu toolbar-dropdown-menu-autoclose" id="series-actions-menu-${seriesId}" style="display: none;">
                            <button class="toolbar-dropdown-item" onclick="scanSeries(${seriesId})" title="Scan rapide: ne retraite que les fichiers nouveaux/modifiés" aria-label="Scan rapide: ne retraite que les fichiers nouveaux/modifiés">${svgIcon('refresh-cw')} Actualiser</button>
${(data.bedetheque && data.bedetheque.url && !data.is_oneshot) ? `
                            <button class="toolbar-dropdown-item" onclick="reloadSeriesAlbumsFromBedetheque(${seriesId}, this)" title="Relit la liste des albums sur Bédéthèque et ajoute ceux qui manquent, sans rien changer d'autre" aria-label="Relit la liste des albums sur Bédéthèque et ajoute ceux qui manquent, sans rien changer d'autre">${svgIcon('refresh-cw')} Recharger les albums</button>
                            ` : ''}
                            <button class="toolbar-dropdown-item" onclick="updateSeriesMetadataFromBedetheque(${seriesId}, this)" title="Rafraîchit les infos de la série (résumé, couverture, statut...) ET écrit le ComicInfo.xml de tous les tomes (cbz uniquement)" aria-label="Rafraîchit les infos de la série (résumé, couverture, statut...) ET écrit le ComicInfo.xml de tous les tomes (cbz uniquement)">${svgIcon('tag')} MAJ métadonnées (série + tomes)</button>
                            <div class="toolbar-dropdown-separator" role="separator"></div>
                            <button class="toolbar-dropdown-item" onclick="openManualEditModal(${seriesId})" title="Éditer à la main le résumé/genre/statut/auteur/année de la série et le ComicInfo.xml de chaque tome, sans passer par Bédéthèque" aria-label="Éditer à la main le résumé/genre/statut/auteur/année de la série et le ComicInfo.xml de chaque tome, sans passer par Bédéthèque">${svgIcon('pencil')} Éditer manuellement</button>
                            ${oneshotDropdownItemHtml}
                            ${!data.is_oneshot ? `
                            <button class="toolbar-dropdown-item" onclick="toggleSeriesCompleteOverride(${seriesId})" title="${data.manual_complete_override ? 'Le calcul automatique (Terminé/Incomplet/En cours) reprendra la main' : 'Force le statut \'Terminé\' quel que soit le calcul automatique - utile si un mix d\'intégrales/albums le trompe'}">${data.manual_complete_override ? svgIcon('x') : svgIcon('check')} ${data.manual_complete_override ? 'Retirer la déclaration "complète"' : 'Déclarer cette série complète'}</button>
                            ` : ''}
                            <div class="toolbar-dropdown-separator" role="separator"></div>
                            <button class="toolbar-dropdown-item" onclick="openMergeSeriesModal(${seriesId})" title="Fusionner cette série dans une autre (déplace tous ses tomes, cette fiche disparaît)" aria-label="Fusionner cette série dans une autre (déplace tous ses tomes, cette fiche disparaît)">${svgIcon('git-merge')} Fusionner</button>
                            <button class="toolbar-dropdown-item" onclick="openMoveSeriesDialog([{id: ${seriesId}, title: currentSeriesDetail.title, library_id: currentSeriesDetail.library_id}])" title="Déplace le dossier de la série sur le disque vers une autre bibliothèque">${svgIcon('folder-input')} Déplacer vers une autre bibliothèque</button>
                            <div class="toolbar-dropdown-separator" role="separator"></div>
                            ${_seriesReadMenuItemHtml(data)}
                            <button class="toolbar-dropdown-item" data-reading-list="to_read_later" onclick="setSeriesReadingList(${seriesId}, 'to_read_later', ${!readLaterOn})">${svgIcon('bookmark')} ${readLaterOn ? 'Retirer de « À lire plus tard »' : 'Ajouter à « À lire plus tard »'}</button>
                            <button class="toolbar-dropdown-item" data-reading-list="is_favorite" onclick="setSeriesReadingList(${seriesId}, 'is_favorite', ${!favoriteOn})">${svgIcon('heart')} ${favoriteOn ? 'Retirer des favoris' : 'Ajouter aux favoris'}</button>
                            <div class="toolbar-dropdown-separator" role="separator"></div>
                            ${_seriesUpscaleMenuItemsHtml(data, seriesId)}
                            <div class="toolbar-dropdown-separator" role="separator"></div>
                            ${(data.total_volumes > 1 && !data.is_oneshot) ? `
                            <button class="toolbar-dropdown-item" onclick="downloadSeriesZip(${seriesId})" title="Télécharge tous les tomes possédés de cette série dans une seule archive zip" aria-label="Télécharge tous les tomes possédés de cette série dans une seule archive zip">${svgIcon('download')} Télécharger la série (zip)</button>
                            ` : ''}
                            <div class="toolbar-dropdown-separator" role="separator"></div>
                            <button class="toolbar-dropdown-item toolbar-dropdown-item-danger" onclick="deleteSeries(${seriesId})" title="Supprimer définitivement cette série et son dossier du disque" aria-label="Supprimer définitivement cette série et son dossier du disque">${svgIcon('trash-2')} Supprimer la série</button>
                        </div>
                    </div>
                    ${oneshotFile ? `
                    <button class="toolbar-btn" onclick="searchMissingVolume(currentSeriesDetail.title, ${oneshotSearchNumber}, {seriesId: ${seriesId}, isIntegral: ${!!oneshotFile.is_integral}, isHs: ${!!oneshotFile.is_hs}${oneshotFile.filepath ? `, currentVolumeId: ${oneshotFile.id}` : ''}})" data-tooltip="Rechercher ${oneshotFile.filepath ? 'un remplacement' : 'une source'} sur EBDZ/Prowlarr">
                        <span class="toolbar-btn-icon">${svgIcon('search')}</span><span class="toolbar-btn-label">Rechercher</span>
                    </button>` : `
                    <button class="toolbar-btn" onclick="searchSeriesInSearchTab(${seriesId})" data-tooltip="Rechercher cette série dans l'onglet Recherche">
                        <span class="toolbar-btn-icon">${svgIcon('search')}</span><span class="toolbar-btn-label">Rechercher</span>
                    </button>`}
                    <!-- "recherche auto should be available in any case. does not matter what
                         is the condition" - n'exige plus (data.missing_volumes || []).length > 0:
                         le serveur (run_auto_acquire_for_series) sait déjà répondre "Aucun tome
                         manquant à chercher" via un toast quand il n'y a rien à faire (voir
                         runSeriesAutoAcquire, search-results-table.js) - inutile de deviner côté
                         client si ça vaut le coup avant même d'essayer. Seul is_oneshot reste un
                         vrai garde-fou (pas un calcul incertain): un one-shot a son propre bouton
                         dédié juste en dessous (volumeNumber/oneshot), les deux ne doivent
                         jamais coexister. -->
                    <!-- "recherche auto change l'icône pour moderne. toutes les autres en gris
                         celle ci en couleur" - svgIcon('radar') (même icône que le bouton
                         équivalent de la liste des séries/menu ⚙️ d'un tome, voir
                         bulkAutoAcquireSelectedSeries) au lieu de l'emoji 🔎, et
                         toolbar-btn-accent (voir style-library-search.css,
                         .detail-toolbar-actions) pour ressortir en couleur d'accent parmi les
                         icônes neutres des boutons voisins. -->
                    ${!data.is_oneshot ? `
                    <button class="toolbar-btn toolbar-btn-accent" onclick="runSeriesAutoAcquire(${seriesId}, {seriesTitle: currentSeriesDetail.title, buttonEl: this})" data-tooltip="Cherche et télécharge directement chaque tome manquant trouvé avec confiance, sans recherche manuelle">
                        <span class="toolbar-btn-icon">${svgIcon('radar')}</span><span class="toolbar-btn-label">Recherche auto</span>
                    </button>` : ''}
                    ${data.is_oneshot ? (oneshotSearchNumber !== 'null' ? `
                    <button class="toolbar-btn toolbar-btn-accent" onclick="runSeriesAutoAcquire(${seriesId}, {volumeNumber: ${oneshotSearchNumber}, seriesTitle: currentSeriesDetail.title, buttonEl: this})" data-tooltip="Cherche et télécharge directement une source trouvée avec confiance, sans recherche manuelle">
                        <span class="toolbar-btn-icon">${svgIcon('radar')}</span><span class="toolbar-btn-label">Recherche auto</span>
                    </button>` : `
                    <button class="toolbar-btn toolbar-btn-accent" onclick="runSeriesAutoAcquire(${seriesId}, {oneshot: true, seriesTitle: currentSeriesDetail.title, buttonEl: this})" data-tooltip="Cherche et télécharge directement une source trouvée avec confiance (vérifiée par similarité de titre), sans recherche manuelle">
                        <span class="toolbar-btn-icon">${svgIcon('radar')}</span><span class="toolbar-btn-label">Recherche auto</span>
                    </button>`) : ''}
                    <button class="toolbar-btn" id="monitor-btn-${seriesId}" onclick="toggleSeriesMonitor(${seriesId}, ${data.monitored ? 'true' : 'false'})" data-tooltip="${data.monitored ? 'Série surveillée: recherche EBDZ/Prowlarr des tomes manquants active' : 'Activer la surveillance de cette série (recherche EBDZ/Prowlarr des tomes manquants)'}">
                        <span class="toolbar-btn-icon">${data.monitored ? svgIcon('eye') : svgIcon('eye-off')}</span><span class="toolbar-btn-label">${data.monitored ? 'Surveillé' : 'Surveiller'}</span>
                    </button>
                    <div class="toolbar-dropdown">
                        <button class="toolbar-btn" onclick="toggleToolbarDropdown('series-metadata-menu-${seriesId}', this)" data-tooltip="Sources de métadonnées: Bédéthèque, EBDZ, Komga">
                            <span class="toolbar-btn-icon">${svgIcon('database')}</span><span class="toolbar-btn-label">Métadonnées</span>
                        </button>
                        <div class="toolbar-dropdown-menu series-metadata-menu toolbar-dropdown-menu-autoclose" id="series-metadata-menu-${seriesId}" style="display: none;">
                            <button class="toolbar-btn" onclick="openBedethequeMatchModal(${seriesId}, () => renderSeriesDetail(${seriesId}))" data-tooltip="Changer le match Bédéthèque de cette série">
                                <img src="/static/img/bedetheque-logo.png" alt="" class="toolbar-btn-logo"><span class="toolbar-btn-label">Bédéthèque</span>
                            </button>
                            ${enabledIntegrations.ebdz ? `<div class="toolbar-group" id="ebdz-toolbar-group-${seriesId}">
                                ${buildEbdzToolbarButtonHtml(seriesId, data.ebdz.thread_url)}
                                <span id="ebdz-status-modal-${seriesId}" class="toolbar-status">${buildEbdzStatusHtml({
                                    seriesId: seriesId, context: 'modal', ownedCount: data.total_volumes, ebdzCount: data.ebdz.volumes_count,
                                    missingVolumes: data.ebdz.missing_volumes, threadUrl: data.ebdz.thread_url, threadId: data.ebdz.thread_id,
                                    matchStatus: data.ebdz.match_status, matchedTitle: data.ebdz.matched_title, isOneshot: data.is_oneshot
                                })}</span>
                            </div>` : ''}
                            ${enabledIntegrations.komga ? `<div class="toolbar-group" id="komga-toolbar-group-${seriesId}">
                                ${buildKomgaToolbarButtonHtml(seriesId, data.komga.url)}
                                <span id="komga-status-modal-${seriesId}" class="toolbar-status">${buildKomgaStatusHtml({
                                    seriesId: seriesId, context: 'modal', matchStatus: data.komga.match_status, matchedTitle: data.komga.matched_title,
                                    komgaUrl: data.komga.url
                                })}</span>
                            </div>` : ''}
                        </div>
                    </div>
                    ${(data.bedetheque && data.bedetheque.url) ? `
                    <button class="toolbar-btn" onclick="openReadAlsoModal(${seriesId}, '${escapeForAttribute(data.title)}')" data-tooltip="Séries recommandées par Bédéthèque">
                        <span class="toolbar-btn-icon">${svgIcon('book-open')}</span><span class="toolbar-btn-label">À lire aussi</span>
                    </button>` : ''}
                    <button class="toolbar-btn" onclick="openSeriesHistoryModal(${seriesId}, '${escapeForAttribute(data.title)}')" data-tooltip="Historique de cette série: imports, téléchargements, renommages, suppressions">
                        <span class="toolbar-btn-icon">${svgIcon('history')}</span><span class="toolbar-btn-label">Historique</span>
                    </button>
                    <span id="series-buy-slot"></span>
                </div>
            </div>
        `;

        cleanupDetachedDropdownMenus();
        // lgtm [js/bad-code-sanitization] values are escaped for the exact HTML/JavaScript context before this fixed template is inserted.
        // Le bandeau d'actions est dans le cadre de la série, sous la couverture et les infos.
        modalBody.innerHTML = `
            ${headerHtml.replace('<!--series-toolbar-->', toolbarHtml)}
            <div id="series-volumes-section">
                ${buildVolumesSectionHtml(data)}
            </div>
        `;
        // Panier inséré après coup, hors du gabarit de l'en-tête (qui contient des
        // gestionnaires onclick): ses liens échappés n'y transitent plus.
        const buyVolume = _seriesBuyVolume(data);
        const buySlot = document.getElementById('series-buy-slot');
        if (buyVolume && buySlot) buySlot.outerHTML = buildVolumeBuyItemsHtml(buyVolume, true);
        const detailCover = modalBody.querySelector('.series-detail-cover.clickable-cover');
        if (detailCover) {
            const showDetailCover = event => {
                event.preventDefault();
                event.stopPropagation();
                // Avec l'aperçu des pages chargé, la couverture ouvre la galerie (couverture puis pages).
                const gallery = _seriesPreviewGallery && _seriesPreviewGallery.seriesId === seriesId
                    ? { items: _seriesPreviewGallery.items, index: 0 } : null;
                openCoverModal(detailCover.currentSrc || detailCover.src, detailCover.alt, gallery);
            };
            detailCover.addEventListener('click', showDetailCover);
            detailCover.addEventListener('keydown', event => {
                if (event.key === 'Enter' || event.key === ' ') showDetailCover(event);
            });
        }
        renderVolumeTableColumnsMenu();
        initClearableSearchInputs(modalBody);
        loadSeriesUniverse(seriesId);
        loadSeriesAuthorPhotos(authorLinks);
        loadSeriesPreviewPages(seriesId);

        // Attacher écouteurs au badge "Non possédé" cliquable des tomes placeholder de la
        // liste principale (voir buildVolumeItemHtml) - évite des handlers inline cassés
        // par des apostrophes
        modalBody.querySelectorAll('.volume-missing-badge-clickable').forEach(btn => {
            btn.addEventListener('click', (e) => {
                e.stopPropagation();
                const title = decodeURIComponent(btn.getAttribute('data-series-title'));
                const volAttr = btn.getAttribute('data-volume-number');
                const vol = volAttr ? parseInt(volAttr) : null;
                const seriesId = btn.getAttribute('data-series-id') || null;
                const isIntegral = btn.getAttribute('data-is-integral') === '1';
                const isHs = btn.getAttribute('data-is-hs') === '1';
                const isEpisode = btn.getAttribute('data-is-episode') === '1';
                searchMissingVolume(title, vol, { seriesId, isIntegral, isHs, isEpisode });
            });
        });

        if (keepScroll) {
            if (modalBody) modalBody.scrollTop = keepScroll.body;
            window.scrollTo({ top: keepScroll.win, behavior: 'instant' });
        }

        // La file de validation manuelle ouvre directement la même recherche que depuis
        // la fiche série, via ?review_volume=...; le contrôle reste entièrement manuel.
        const reviewParams = new URLSearchParams(window.location.search);
        if (reviewParams.has('review_id')) {
            const reviewVolumeRaw = reviewParams.get('review_volume');
            const reviewVolume = reviewVolumeRaw === '' ? null : parseInt(reviewVolumeRaw, 10);
            const reviewLabel = reviewParams.get('review_label') || '';
            const reviewOptions = {
                seriesId,
                isIntegral: /^Intégrale/i.test(reviewLabel),
                isHs: /^(?:HS|Hors-série)/i.test(reviewLabel),
                isEpisode: /^Épisode/i.test(reviewLabel),
            };
            setTimeout(() => searchMissingVolume(data.title, Number.isNaN(reviewVolume) ? null : reviewVolume, reviewOptions), 0);
        }
    } catch (error) {
        modalBody.innerHTML = `<div class="no-data"><h3>Erreur</h3><p>${escapeHtml(String(error.message))}</p></div>`;
    }
}

// Démarre l'écriture des métadonnées Bedetheque (résumé, auteurs, éditeur, genre,
// date...) dans le ComicInfo.xml de tous les tomes cbz d'une série (s'assure d'abord
// qu'un match Bedetheque existe). L'écriture elle-même se fait en arrière-plan côté
// serveur (une requête réseau par tome, volontairement espacée par Bédéthèque - voir
// _write_series_volumes_metadata_async côté Flask): cette fonction ne fait donc que
// démarrer le traitement, pas attendre qu'il finisse - pour une grosse série ça peut
// prendre plusieurs minutes, largement au-delà d'un timeout HTTP raisonnable.
function updateSeriesMetadataFromBedetheque(seriesId, buttonEl) {
    return _updateSeriesMetadataFromBedetheque(seriesId, buttonEl, 'all');
}

// "MAJ métadonnées (série uniquement)": rafraîchit résumé/couverture/statut/titre depuis
// Bédéthèque sans réécrire le ComicInfo.xml des tomes (voir scope=series côté Flask) -
// plus rapide qu'une MAJ complète quand on veut juste resynchroniser la fiche série
function updateSeriesOnlyMetadataFromBedetheque(seriesId, buttonEl) {
    return _updateSeriesMetadataFromBedetheque(seriesId, buttonEl, 'series');
}

// « Recharger les albums » : relit la liste des albums de la fiche Bédéthèque et ajoute
// les nouveaux comme tomes manquants ; rien n'est modifié s'il n'y en a pas.
function reloadSeriesAlbumsFromBedetheque(seriesId, buttonEl) {
    return _updateSeriesMetadataFromBedetheque(seriesId, buttonEl, 'albums');
}

async function _updateSeriesMetadataFromBedetheque(seriesId, buttonEl, scope) {
    const button = buttonEl;
    const originalHtml = button.innerHTML;
    button.disabled = true;
    button.innerHTML = '<span class="toolbar-btn-icon">⏳</span><span class="toolbar-btn-label">En cours...</span>';
    setSeriesActionsGearBusy(seriesId, true);
    const toastId = `metadata-series-${seriesId}`;
    showToast(toastId, scope === 'albums' ? 'Lecture des albums sur Bédéthèque...' : 'Mise à jour des métadonnées...');
    let keepToastAlive = false;

    try {
        const response = await fetch(`/api/bedetheque/update-metadata/series/${seriesId}`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ scope })
        });
        const data = await response.json();

        if (data.success && Array.isArray(data.new_albums)) {
            const added = data.new_albums;
            keepToastAlive = true;
            showToast(toastId, added.length
                ? `${added.length} album${added.length > 1 ? 's' : ''} ajouté${added.length > 1 ? 's' : ''} : ${added.join(', ')}`
                : 'Aucun nouvel album sur Bédéthèque', { icon: added.length ? 'check' : 'info', autoHideMs: 6000 });
            button.innerHTML = originalHtml;
            button.disabled = false;
            setSeriesActionsGearBusy(seriesId, false);
            if (added.length && currentSeriesDetail && currentSeriesDetail.id === seriesId) await renderSeriesDetail(seriesId, { silent: true });
        } else if (data.success && data.already_running) {
            // Une écriture était déjà en cours pour cette série (voir la garde dans
            // _align_title_and_start_metadata_write): pas de nouveau thread lancé pour
            // éviter une double écriture concurrente des mêmes cbz, on se contente de
            // reprendre le sondage de la progression déjà en cours
            keepToastAlive = true;
            pollMetadataWriteProgress(seriesId, toastId);
            setSeriesActionsGearBusy(seriesId, false);
        } else if (data.success && data.started) {
            // L'écriture des tomes continue en arrière-plan côté serveur bien après
            // cette réponse (voir _write_series_volumes_metadata_async) - c'est aussi ce
            // thread qui déclenche le rescan Komga une fois terminé. Le toast reste affiché
            // et se met à jour tome par tome (voir pollMetadataWriteProgress) au lieu
            // d'être fermé ici avec le reste du bloc try/finally.
            // Pas d'alert() ici (bloquant: gèle tout le JS de la page, y compris le
            // setInterval du sondage de progression, et empêche même de changer de page
            // tant qu'on ne clique pas sur OK) - le toast persistant suffit à informer
            // que l'opération est en cours et se termine tout seul quand elle finit
            keepToastAlive = true;
            pollMetadataWriteProgress(seriesId, toastId);
            setSeriesActionsGearBusy(seriesId, false);
            // Ne recharge la page série que si l'utilisateur la consulte encore - une
            // navigation AJAX (précédent/suivant) entretemps ne doit pas écraser une
            // autre série que l'utilisateur est en train de regarder
            if (currentSeriesDetail && currentSeriesDetail.id === seriesId) await renderSeriesDetail(seriesId);
        } else if (data.success) {
            // scope=series: pas de thread d'écriture lancé, tout est déjà à jour
            setSeriesActionsGearBusy(seriesId, false);
            if (currentSeriesDetail && currentSeriesDetail.id === seriesId) await renderSeriesDetail(seriesId);
        } else if (data.error === 'Impossible de trouver la série sur Bedetheque') {
            // Pas de match auto: laisser l'utilisateur choisir/coller une fiche Bedetheque,
            // puis relancer automatiquement cette même mise à jour une fois le match fait
            button.innerHTML = originalHtml;
            button.disabled = false;
            setSeriesActionsGearBusy(seriesId, false);
            openBedethequeMatchModal(seriesId, () => _updateSeriesMetadataFromBedetheque(seriesId, button, scope));
        } else {
            alert('❌ Erreur: ' + (data.error || 'Erreur inconnue'));
            button.innerHTML = originalHtml;
            button.disabled = false;
            setSeriesActionsGearBusy(seriesId, false);
        }
    } catch (error) {
        alert('❌ Erreur de connexion: ' + error.message);
        button.innerHTML = originalHtml;
        button.disabled = false;
        setSeriesActionsGearBusy(seriesId, false);
    } finally {
        if (!keepToastAlive) dismissToast(toastId);
    }
}

// pollMetadataWriteProgress vit maintenant dans nav.js (chargé sur toutes les pages, pas
// seulement ici) - une navigation vers une autre page pendant le sondage peut ainsi le
// reprendre au lieu de laisser le toast persisté figé sur son dernier message connu.

// Écrit les métadonnées Bedetheque dans le ComicInfo.xml d'un seul tome (bouton à côté
// du nom de fichier, voir buildVolumeItemHtml)
async function updateVolumeMetadataFromBedetheque(volumeId, evt) {
    const button = evt.currentTarget;
    const originalHtml = button.innerHTML;
    button.disabled = true;
    button.innerHTML = '⏳';
    setVolumeActionsGearBusy(volumeId, true);

    // Capturée maintenant, avant tout await: currentSeriesDetail est un global partagé
    // que la navigation AJAX précédent/suivant (navigateToSeriesInPage) peut réécrire
    // PENDANT que cette requête est en vol si l'utilisateur change de série entretemps -
    // sans cette capture, le code après le fetch relisait currentSeriesDetail.id et
    // pouvait se retrouver à agir sur la mauvaise série (ou aucune), laissant le toast de
    // progression sans son message final et donc jamais correctement "terminé" à l'écran.
    const targetSeriesId = currentSeriesDetail ? currentSeriesDetail.id : null;

    // Même format "Tome N - Titre" que le toast de MAJ "série + tomes" (voir
    // volumeProgressLabel / pollMetadataWriteProgress) - sans ça ce toast-ci était le
    // seul à ne pas nommer le tome concerné, incohérent avec l'autre affichage. Le titre
    // local (avant MAJ) est souvent vide au tout premier match, d'où la mise à jour du
    // toast avec le titre fraîchement récupéré une fois la réponse arrivée (voir plus bas)
    const toastId = `metadata-volume-${volumeId}`;
    const isOneshot = currentSeriesDetail && currentSeriesDetail.is_oneshot;
    const localVolume = currentSeriesDetail
        ? (currentSeriesDetail.volumes || []).find(v => v.id === volumeId)
        : null;
    const progressLabel = volumeProgressLabel(localVolume, isOneshot);
    const toastMessage = progressLabel
        ? `Mise à jour des métadonnées... (${progressLabel})`
        : 'Mise à jour des métadonnées...';
    showToast(toastId, toastMessage);
    let keepToastAlive = false;

    try {
        const response = await fetch(`/api/bedetheque/update-metadata/volume/${volumeId}`, { method: 'POST' });
        const data = await response.json();

        if (data.success) {
            button.innerHTML = '✅';
            showToast('komga-scan', 'Scan Komga demandé', { icon: 'radio', autoHideMs: 4000 });

            // Ne rafraîchit/ne relit currentSeriesDetail que si l'utilisateur est
            // toujours sur la série d'origine - sinon il pointe désormais vers une autre
            // série (navigation AJAX entretemps) et la recharger ici écraserait ce que
            // l'utilisateur est en train de consulter
            const stillOnSameSeries = currentSeriesDetail && currentSeriesDetail.id === targetSeriesId;
            if (stillOnSameSeries) {
                await renderSeriesDetail(targetSeriesId);
            } else {
                // Pas de re-rendu (autre série affichée entretemps) donc ce bouton précis
                // ne sera jamais remplacé par un tout neuf - le remettre à son état normal
                // explicitement, sinon il resterait bloqué sur ✅ si l'utilisateur revenait
                // un jour sur cette série sans rechargement complet de page.
                button.innerHTML = originalHtml;
                button.disabled = false;
                setVolumeActionsGearBusy(volumeId, false);
            }

            // Le nom affiché vient de la base (currentSeriesDetail rechargé par
            // renderSeriesDetail ci-dessus, pas de data.comicinfo renvoyé tel quel par la
            // requête de MAJ) - c'est la valeur persistée qui fait foi, pas l'aller-retour
            // fichier de la réponse HTTP. Souvent la première fois qu'on connaît ce titre
            // pour ce tome (voir commentaire plus haut) - montrer le toast final avec ce
            // nom plutôt que de le faire disparaître silencieusement
            const updatedVolume = stillOnSameSeries
                ? (currentSeriesDetail.volumes || []).find(v => v.id === volumeId)
                : null;
            const updatedLabel = volumeProgressLabel(updatedVolume, isOneshot);
            // Toujours montrer un message final (même générique si on ne peut plus
            // retrouver le titre à jour) - le point critique est que ce toast passe par
            // showToast avec autoHideMs pour être sûr de se refermer tout seul, jamais le
            // laisser dans son état "Mise à jour..." indéfiniment
            keepToastAlive = true;
            showToast(toastId, updatedLabel ? `Métadonnées mises à jour (${updatedLabel})` : 'Métadonnées mises à jour', { icon: 'check', autoHideMs: 3000 });
        } else if (data.error === 'Impossible de trouver la série sur Bedetheque') {
            button.innerHTML = originalHtml;
            button.disabled = false;
            setVolumeActionsGearBusy(volumeId, false);
            if (targetSeriesId) {
                openBedethequeMatchModal(targetSeriesId, () => updateVolumeMetadataFromBedetheque(volumeId, evt));
            } else {
                alert('❌ Erreur: ' + data.error);
            }
        } else {
            alert('❌ Erreur: ' + (data.error || 'Erreur inconnue'));
            button.innerHTML = originalHtml;
            button.disabled = false;
            setVolumeActionsGearBusy(volumeId, false);
        }
    } catch (error) {
        alert('❌ Erreur de connexion: ' + error.message);
        button.innerHTML = originalHtml;
        button.disabled = false;
        setVolumeActionsGearBusy(volumeId, false);
    } finally {
        if (!keepToastAlive) dismissToast(toastId);
    }
}

// "telecharger toute la serie" (molette ⚙️ Actions de la fiche série, voir
// buildSeriesToolbar) - contrairement au téléchargement d'un seul tome
// (window.location.href='/api/volumes/<id>/download'), une simple navigation ne permet
// pas d'afficher l'erreur JSON renvoyée par download_series quand la série n'a aucun
// fichier (le navigateur tenterait de "télécharger" le corps JSON tel quel) - fetch +
// blob pour pouvoir distinguer les deux cas.
async function downloadSeriesZip(seriesId) {
    try {
        const response = await fetch(`/api/series/${seriesId}/download`);
        if (!response.ok) {
            const data = await response.json().catch(() => ({}));
            alert('❌ ' + (data.error || 'Erreur lors du téléchargement'));
            return;
        }
        const blob = await response.blob();
        const disposition = response.headers.get('Content-Disposition') || '';
        const match = disposition.match(/filename="?([^"]+)"?/);
        const filename = match ? match[1] : `serie-${seriesId}.zip`;
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        a.remove();
        URL.revokeObjectURL(url);
    } catch (error) {
        alert('❌ Erreur de connexion: ' + error.message);
    }
}

// Convertit un tome cbr/pdf/zip en cbz (bouton dédié affiché uniquement sur ces formats,
// voir buildVolumeActionsGearHtml) - action indépendante de la mise à jour des métadonnées
// Bedetheque. Une route Flask distincte par format source (voir convert-cbr/convert-pdf/
// convert-zip dans blueprints/bedetheque/routes.py, toutes dérivées de _convert_volume_to_cbz).
async function convertVolumeToCbz(volumeId, evt, format) {
    const button = evt.currentTarget;
    if (!confirm(`Convertir ce tome ${format} en cbz ? Le fichier ${format} original sera remplacé.`)) return;

    const originalHtml = button.innerHTML;
    button.disabled = true;
    button.innerHTML = '⏳';
    setVolumeActionsGearBusy(volumeId, true);

    try {
        const response = await fetch(`/api/bedetheque/convert-${format}/${volumeId}`, { method: 'POST' });
        const data = await response.json();

        if (data.success) {
            button.innerHTML = '✅';
            const seriesId = currentSeriesDetail ? currentSeriesDetail.id : null;
            if (seriesId) {
                await renderSeriesDetail(seriesId);
            } else {
                // Voir le commentaire équivalent dans updateVolumeMetadataFromBedetheque:
                // pas de re-rendu possible ici, remettre ce bouton précis à son état normal
                button.innerHTML = originalHtml;
                button.disabled = false;
                setVolumeActionsGearBusy(volumeId, false);
            }
        } else {
            alert('❌ Erreur: ' + (data.error || 'Erreur inconnue'));
            button.innerHTML = originalHtml;
            button.disabled = false;
            setVolumeActionsGearBusy(volumeId, false);
        }
    } catch (error) {
        alert('❌ Erreur de connexion: ' + error.message);
        button.innerHTML = originalHtml;
        button.disabled = false;
        setVolumeActionsGearBusy(volumeId, false);
    }
}

async function refreshVolumeFromDisk(volumeId, evt) {
    const button = evt.currentTarget;
    const originalHtml = button.innerHTML;
    button.disabled = true;
    button.innerHTML = '⏳';
    setVolumeActionsGearBusy(volumeId, true);

    try {
        const response = await fetch(`/api/volumes/${volumeId}/refresh`, { method: 'POST' });
        const data = await response.json();

        if (data.success) {
            button.innerHTML = '✅';
            const seriesId = currentSeriesDetail ? currentSeriesDetail.id : null;
            if (seriesId) {
                await renderSeriesDetail(seriesId);
            } else {
                button.innerHTML = originalHtml;
                button.disabled = false;
                setVolumeActionsGearBusy(volumeId, false);
            }
        } else {
            alert('❌ Erreur: ' + (data.error || 'Erreur inconnue'));
            button.innerHTML = originalHtml;
            button.disabled = false;
            setVolumeActionsGearBusy(volumeId, false);
        }
    } catch (error) {
        alert('❌ Erreur de connexion: ' + error.message);
        button.innerHTML = originalHtml;
        button.disabled = false;
        setVolumeActionsGearBusy(volumeId, false);
    }
}

// Renseigné par les boutons "Bédéthèque/EBDZ/Komga" de la modale "Éditer manuellement"
// (voir renderManualEditModal): permet au bouton "← Retour à l'édition" de ces trois
// modales de matching de rouvrir la modale d'édition là où l'utilisateur l'avait
// laissée, plutôt que de simplement se fermer. null quand une de ces modales est ouverte
// depuis ailleurs (fiche série classique, hub de la grille bibliothèque...), auquel cas
// aucun bouton retour n'a de sens - un seul et même flag pour les trois car une seule de
// ces modales peut être ouverte à la fois.
let matchModalReturnToEdit = null;

function _matchModalBackButtonHtml() {
    return matchModalReturnToEdit
        ? `<button class="btn-neutral" onclick="backToManualEditFromMatch()" style="margin-bottom:12px;">← Retour à l'édition</button>`
        : '';
}

function backToManualEditFromMatch() {
    const returnTo = matchModalReturnToEdit;
    if (!returnTo) return;
    closeBedethequeMatchModal();
    closeEbdzMatchModal();
    closeKomgaMatchModal();
    openManualEditModal(returnTo.seriesId, returnTo.volumeId);
}

// ===== MATCHING MANUEL BEDETHEQUE (recherche par titre ou URL directe de la fiche) =====
// Ouvert quand une mise à jour de métadonnées échoue faute de correspondance automatique;
// `onMatched` est rappelée une fois le match enregistré, pour relancer l'action en attente
async function openBedethequeMatchModal(seriesId, onMatched, returnToEdit = null) {
    const s = resolveSeriesForModal(seriesId);
    const modal = document.getElementById('bedetheque-match-modal');
    const body = document.getElementById('bedetheque-match-modal-body');
    modal.classList.add('active');
    modal.dataset.seriesId = seriesId;
    modal._onMatched = onMatched || null;
    matchModalReturnToEdit = returnToEdit;

    body.innerHTML = buildMatchModalBodyHtml({
        logoSrc: '/static/img/bedetheque-logo.png',
        title: 'Matcher manuellement sur Bedetheque',
        helpText: "Cherchez par titre ou collez directement l'URL de la fiche série Bedetheque.",
        queryId: 'bedetheque-match-query',
        queryPlaceholder: 'Entrez le nom de série ou adresse Bedetheque...',
        prefillValue: s ? s.title : '',
        resultsId: 'bedetheque-match-results',
        searchOnclick: `searchBedethequeMatchCandidates(${seriesId})`,
        autoSearch: true,
        backButtonHtml: _matchModalBackButtonHtml(),
    });

    wireMatchModalEnterKeys('bedetheque-match-query', () => searchBedethequeMatchCandidates(seriesId));
    initClearableSearchInputs(body);

    // Recherche automatique à l'ouverture, comme EBDZ/Komga - même si Bédéthèque est
    // scrapé avec un anti-bot rate-limit (~2s/requête), un utilisateur qui ouvre cette
    // modale veut voir des résultats tout de suite plutôt que de devoir cliquer
    // "Rechercher" une première fois pour le titre déjà pré-rempli (il reste libre
    // d'ajuster le titre et de relancer une recherche ensuite).
    await searchBedethequeMatchCandidates(seriesId);
}

function closeBedethequeMatchModal() {
    document.getElementById('bedetheque-match-modal').classList.remove('active');
    matchModalReturnToEdit = null;
}

async function searchBedethequeMatchCandidates(seriesId) {
    const resultsEl = document.getElementById('bedetheque-match-results');
    const query = document.getElementById('bedetheque-match-query').value.trim();

    if (!query) {
        resultsEl.innerHTML = '';
        return;
    }

    resultsEl.innerHTML = '<div class="loading"><div class="spinner"></div></div>';

    try {
        const response = await fetch(`/api/bedetheque/search?q=${encodeURIComponent(query)}`);
        const data = await response.json();

        if (!data.success) {
            resultsEl.innerHTML = matchModalErrorHtml(data.error || 'Erreur inconnue');
            return;
        }
        if (!data.results || data.results.length === 0) {
            resultsEl.innerHTML = matchModalNoResultsHtml('Aucune série trouvée sur Bedetheque');
            return;
        }

        resultsEl.innerHTML = data.results.map((r, index) => bedethequeMatchCandidateCardHtml(
            `selectBedethequeMatchCandidate(${seriesId}, '${escapeForAttribute(r.url)}')`,
            r.title, escapeHtml(r.genre || ''), index, 'bedetheque-match'
        )).join('');
        loadBedethequeMatchCandidateCovers(data.results, 'bedetheque-match');
    } catch (error) {
        resultsEl.innerHTML = matchModalErrorHtml(error.message);
    }
}

function selectBedethequeMatchCandidate(seriesId, url) {
    confirmBedethequeMatch(seriesId, url);
}

// Enregistre le match choisi (candidat cliqué ou URL collée) puis relance l'action qui
// avait échoué faute de correspondance (mise à jour de métadonnées série ou volume)
async function confirmBedethequeMatch(seriesId, url) {
    const resultsEl = document.getElementById('bedetheque-match-results');
    resultsEl.innerHTML = '<div class="loading"><div class="spinner"></div><p>Enregistrement du match...</p></div>';

    try {
        const response = await fetch(`/api/bedetheque/enrich/${seriesId}`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ search_by: 'url', value: url })
        });
        const data = await response.json();

        if (!data.success) {
            alert('❌ ' + (data.error || "Cette URL ne correspond à aucune série Bedetheque"));
            resultsEl.innerHTML = '';
            return;
        }

        const modal = document.getElementById('bedetheque-match-modal');
        const onMatched = modal._onMatched;
        closeBedethequeMatchModal();

        if (onMatched) await onMatched();

    } catch (error) {
        alert('❌ Erreur de connexion: ' + error.message);
    }
}

// Recherche un tome manquant sur EBDZ ET Prowlarr (réutilise l'endpoint combiné déjà
// utilisé par /missing-monitor plutôt que le blueprint `search` qui ne couvre que EBDZ
// et ne prenait pas en charge Prowlarr depuis la fiche série) - voir plan-sonarr-monitoring.md
// Recherche une seule source (EBDZ, Prowlarr ou Telegram) - voir searchMissingVolumeSource
// (search-results-table.js, chargé par cette page ET par Découvrir): point d'entrée
// unique, pas une fonction propre à cette page, pour que la fiche série et Découvrir
// cherchent exactement de la même façon.

function _renderNoSearchResults(seriesTitle, displayLabel, hasNumber, options, volumeNumber) {
    const searchModalBody = document.getElementById('search-modal-body');
    // Même langage que la fenêtre Éditer (openSeriesEditModal) : en-tête icône + titre,
    // actions en rangées, champ arrondi, bouton Fermer en contour. La fenêtre se resserre
    // (voir .search-empty dans modals.css) au lieu de garder la largeur du tableau.
    searchModalBody.innerHTML = `
        <div class="search-empty">
            <div class="search-empty-head">
                <span class="search-empty-icon">${svgIcon('search')}</span>
                <div>
                    <h2 class="lib-create-title">Aucun résultat</h2>
                    <p class="search-empty-sub"><strong>${escapeHtml(seriesTitle)}</strong> · ${escapeHtml(displayLabel)}<br>Rien trouvé sur EBDZ, Prowlarr ou Telegram.</p>
                    ${options && options.annasPending ? `<p class="search-empty-sub" id="search-annas-pending">🔄 Anna's Archive (Shelfmark) en cours…</p>` : ''}
                </div>
            </div>
            ${hasNumber ? `
            <div class="series-edit-group">
                <h3 class="series-edit-group-title">Essayer plus large</h3>
                <button type="button" class="series-edit-action" id="search-retry-whole-series-btn">
                    <span class="series-edit-action-icon">${svgIcon('library')}</span>
                    <span class="series-edit-action-text"><strong>Rechercher la série entière</strong><small>Tous les tomes de « ${escapeHtml(seriesTitle)} », sans numéro</small></span>
                    <span class="series-edit-action-chevron">${svgIcon('chevron-right')}</span>
                </button>
            </div>` : ''}
            <div class="series-edit-group">
                <h3 class="series-edit-group-title">Autre recherche</h3>
                <div class="search-empty-form">
                    <div class="lib-input-icon search-empty-input">${svgIcon('search')}<input type="text" id="search-retry-custom-title" value="${escapeHtml(seriesTitle)}" placeholder="Titre, auteur, autre orthographe…" aria-label="Autre terme de recherche"></div>
                    <button type="button" class="lib-btn lib-btn-primary" id="search-retry-custom-btn">Rechercher</button>
                </div>
            </div>
            <div class="lib-create-actions">
                <button type="button" class="lib-btn lib-btn-ghost" onclick="closeSearchModal()">Fermer</button>
            </div>
        </div>
    `;
    if (hasNumber) {
        document.getElementById('search-retry-whole-series-btn').addEventListener('click', () => {
            searchMissingVolume(seriesTitle, null, options);
        });
    }
    const customInput = document.getElementById('search-retry-custom-title');
    const retryCustom = () => {
        const customTitle = customInput.value.trim();
        if (customTitle) searchMissingVolume(customTitle, volumeNumber != null ? volumeNumber : null, options);
    };
    document.getElementById('search-retry-custom-btn').addEventListener('click', retryCustom);
    customInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') retryCustom(); });
}

// Numéro de la recherche affichée dans la fenêtre: les réponses tardives d'une recherche
// précédente (fenêtre fermée, autre tome, autre terme) sont ignorées au lieu de réécrire
// la fenêtre de la recherche en cours.
let _searchModalGeneration = 0;

async function searchMissingVolume(seriesTitle, volumeNumber, options = {}) {
    const { seriesId = null, isIntegral = false, isHs = false, isEpisode = false, currentVolumeId = null } = options;

    // Tome actuellement possédé qu'on cherche à remplacer (voir "📡 Rechercher un
    // remplacement" dans buildVolumeActionIconsHtml) - récupéré par id plutôt que passé
    // en argument pour éviter d'inliner un nom de fichier potentiellement piégeux (guillemets)
    // dans l'attribut onclick qui déclenche cette fonction. null pour une recherche de tome
    // manquant (rien à comparer, pas encore possédé).
    const currentFile = currentVolumeId
        ? (currentSeriesDetail?.volumes || []).find(v => v.id === currentVolumeId) || null
        : null;

    // Pas de numéro connu (tome sans numéro sur Bédéthèque, ex: intégrale non numérotée) ->
    // recherche par titre de série seul plutôt que de bloquer: la recherche reste toujours
    // possible, elle est juste moins précise (results non filtrés par numéro de tome)
    const hasNumber = volumeNumber != null && volumeNumber > 0;
    const displayLabel = !hasNumber
        ? (isIntegral ? 'Intégrale' : (isHs ? 'Hors-série' : (isEpisode ? 'Épisode' : 'Série entière')))
        : (isIntegral ? `Intégrale ${volumeNumber}` : (isHs ? `HS ${volumeNumber}` : (isEpisode ? `Épisode ${volumeNumber}` : `Volume ${volumeNumber}`)));

    if (typeof logSearchHistoryEvent === 'function') logSearchHistoryEvent(seriesTitle, displayLabel, seriesId);

    const searchModal = document.getElementById('search-ed2k-modal');
    const searchModalBody = document.getElementById('search-modal-body');

    searchModal.classList.add('active');
    searchModalBody.innerHTML = '<div class="loading"><div class="spinner"></div><p>Recherche en cours...</p></div>';

    // EBDZ (base locale, quasi instantané) affiché dès qu'il répond ; Prowlarr (recherche
    // web) et Telegram (recherche plein texte via Telethon, "je ne vois pas telegram dans
    // ... rechercher dans le volume") sont plus lents et lancés en parallèle, chacun
    // complétant la liste dès qu'il répond, au lieu d'un appel combiné qui attend
    // systématiquement le plus lent des trois avant de montrer quoi que ce soit.
    let combined = [];
    let prowlarrDone = false;
    let telegramDone = false;
    let fourtouticiDone = false;
    let annasArchiveDone = false;
    let vkDone = false;
    let renderedOnce = false;
    const generation = ++_searchModalGeneration;
    const allSlowSourcesDone = () => prowlarrDone && telegramDone && fourtouticiDone && annasArchiveDone && vkDone;
    // Anna's Archive passe par Shelfmark (jusqu'à ~1 min quand il doit repasser
    // DDoS-Guard) : le « Aucun résultat » des autres sources s'affiche sans l'attendre,
    // avec une mention qui disparaît (ou laisse place aux résultats) à sa réponse.
    const otherSourcesDone = () => prowlarrDone && telegramDone && fourtouticiDone && vkDone;
    let noResultsShown = false;
    const render = () => {
        if (generation !== _searchModalGeneration) return;
        if (combined.length > 0) {
            // seriesId/currentVolumeId: connus dès qu'on arrive ici depuis une fiche série
            // (voir CLAUDE.md "le volume/album doit être matché si le clic vient d'une
            // fiche série") - currentVolumeId n'est non-null que pour une recherche de
            // REMPLACEMENT (voir "📡 Rechercher un remplacement"): le nouveau fichier
            // téléchargé prendra la place de ce même tome, donc le même volume_id
            // s'applique déjà au téléchargement lui-même. Un tome MANQUANT (pas encore
            // possédé) n'a par définition pas encore de ligne `volumes` en base à cet
            // instant - seriesId seul reste transmis dans ce cas.
            displaySearchResults(seriesTitle, volumeNumber, combined, displayLabel, currentFile, !allSlowSourcesDone(), seriesId, currentVolumeId, { isIntegral, isHs, isEpisode, preserveFilters: renderedOnce });
            renderedOnce = true;
        } else if (otherSourcesDone()) {
            if (noResultsShown) {
                // Seule la mention Anna's Archive change : ne pas réécrire la fenêtre
                // (un terme en cours de saisie dans « Autre recherche » serait perdu).
                if (annasArchiveDone) document.getElementById('search-annas-pending')?.remove();
            } else {
                _renderNoSearchResults(seriesTitle, displayLabel, hasNumber, { seriesId, isIntegral, isHs, isEpisode, annasPending: !annasArchiveDone }, volumeNumber);
                noResultsShown = true;
            }
        }
    };

    const ebdzPromise = searchMissingVolumeSource('ebdz', seriesTitle, volumeNumber, seriesId, isIntegral, isHs, isEpisode)
        .then(results => { combined = [...combined, ...results]; render(); });
    const prowlarrPromise = searchMissingVolumeSource('prowlarr', seriesTitle, volumeNumber, seriesId, isIntegral, isHs, isEpisode)
        .then(results => { combined = [...combined, ...results]; prowlarrDone = true; render(); });
    const telegramPromise = searchMissingVolumeSource('telegram', seriesTitle, volumeNumber, seriesId, isIntegral, isHs, isEpisode)
        .then(results => { combined = [...combined, ...results]; telegramDone = true; render(); });
    const fourtouticiPromise = searchMissingVolumeSource('fourtoutici', seriesTitle, volumeNumber, seriesId, isIntegral, isHs, isEpisode)
        .then(results => { combined = [...combined, ...results]; fourtouticiDone = true; render(); });
    const annasArchivePromise = searchMissingVolumeSource('annas_archive', seriesTitle, volumeNumber, seriesId, isIntegral, isHs, isEpisode)
        .then(results => { combined = [...combined, ...results]; annasArchiveDone = true; render(); });

    const vkPromise = (enabledIntegrations.vk ? searchMissingVolumeSource('vk', seriesTitle, volumeNumber, seriesId, isIntegral, isHs, isEpisode) : Promise.resolve([]))
        .then(results => { combined = [...combined, ...results]; vkDone = true; render(); });

    await Promise.all([ebdzPromise, prowlarrPromise, telegramPromise, fourtouticiPromise, annasArchivePromise, vkPromise]);
}

// Bouton EBDZ de la toolbar de la page de détail: lien direct vers le thread quand la
// série est matchée, sinon ouvre directement le matching manuel (pas de tentative
// d'automatch silencieuse: l'utilisateur choisit le thread lui-même). Reconstruit après
// chaque match/unmatch (voir refreshEbdzToolbarButton) pour ne pas rester figé sur l'un
// ou l'autre état après une action
function buildEbdzToolbarButtonHtml(seriesId, threadUrl) {
    if (threadUrl) {
        // Icône seule, pas de libellé: le lien "Ouvrir sur EBDZ" en toutes lettres existe
        // déjà dans le bloc "🔗 Liens" du header - doublon ici, mais l'icône reste un
        // repère visuel rapide (matché/pas matché) dans ce menu Métadonnées
        return `
            <a class="toolbar-btn toolbar-btn-icon-only" href="${escapeHtml(threadUrl)}" target="_blank" rel="noopener" data-tooltip="Ouvrir sur EBDZ">
                <img src="/static/img/ebdz-logo.png" alt="EBDZ" class="toolbar-btn-logo">
            </a>
        `;
    }
    return `
        <button class="toolbar-btn" onclick="openEbdzMatchModal(${seriesId}, 'modal')" data-tooltip="Matcher manuellement avec EBDZ">
            <img src="/static/img/ebdz-logo.png" alt="" class="toolbar-btn-logo"><span class="toolbar-btn-label">EBDZ</span>
        </button>
    `;
}

// Reconstruit le bouton EBDZ de la toolbar (voir buildEbdzToolbarButtonHtml) après un
// match/unmatch, pour qu'il devienne/cesse d'être un lien direct sans recharger la page
function refreshEbdzToolbarButton(seriesId, threadUrl) {
    const groupEl = document.getElementById(`ebdz-toolbar-group-${seriesId}`);
    if (!groupEl) return;
    const btnEl = groupEl.querySelector('.toolbar-btn');
    if (btnEl) btnEl.outerHTML = buildEbdzToolbarButtonHtml(seriesId, threadUrl).trim();
}

// Construit le HTML du statut de matching EBDZ (icône matché/non matché + actions)
// et, si matché, le badge "possédé/EBDZ" + volumes manquants + lien vers EBDZ.
// Réutilisé pour l'affichage permanent (données stockées en base) et la mise à jour après clic
function buildEbdzStatusHtml({ seriesId, context, ownedCount, ebdzCount, missingVolumes, threadUrl, threadId, matchStatus, matchedTitle, isOneshot }) {
    if (matchStatus === 'unmatched') {
        return `
            <span class="badge badge-warning" title="Aucun match EBDZ non-ambigu trouvé automatiquement">❌</span>
            <span class="toolbar-status-actions">
                <button class="btn" onclick="checkEbdzVolumes(${seriesId}, '${context}')" style="padding: 4px 8px; font-size: 0.75em;" title="Réessayer un matching automatique" aria-label="Réessayer un matching automatique">${svgIcon('refresh-cw')}</button>
                <button class="btn" onclick="openEbdzMatchModal(${seriesId}, '${context}')" style="padding: 4px 8px; font-size: 0.75em; background: #8b5cf6;" title="Matcher manuellement sur EBDZ" aria-label="Matcher manuellement sur EBDZ">${svgIcon('search')}</button>
            </span>
        `;
    }

    if (ebdzCount === null || ebdzCount === undefined) {
        return '';
    }

    // Le bouton EBDZ de la toolbar est maintenant le lien direct vers le thread (quand il
    // existe): le rafraîchissement du matching se fait ici, dans les actions au survol
    const rematchHtml = `
        <span class="toolbar-status-actions">
            <button class="btn" onclick="checkEbdzVolumes(${seriesId}, '${context}')" style="padding: 4px 8px; font-size: 0.75em;" title="Recomparer avec EBDZ" aria-label="Recomparer avec EBDZ">${svgIcon('refresh-cw')}</button>
            <button class="btn" onclick="openEbdzMatchModal(${seriesId}, '${context}')" style="padding: 4px 8px; font-size: 0.75em;" title="Changer le match EBDZ" aria-label="Changer le match EBDZ">${svgIcon('pencil')}</button>
            <button class="btn" onclick="unmatchEbdzSeries(${seriesId}, '${context}')" style="padding: 4px 8px; font-size: 0.75em; background: #ef4444;" title="Retirer le match EBDZ" aria-label="Retirer le match EBDZ">${svgIcon('ban')}</button>
        </span>
    `;

    // Le badge ratio possédé/EBDZ ouvre une modale listant les fichiers ed2k trouvés sur
    // le thread EBDZ matché (uniquement possible dans le contexte "modal" de la page de
    // détail, où cette modale existe dans le DOM, et si un thread est bien identifié)
    const canBrowseFiles = context === 'modal' && threadId;
    const clickAttr = canBrowseFiles ? ` style="cursor: pointer;" onclick="openEbdzFilesModal(${seriesId}, ${threadId})"` : '';

    if (ebdzCount === 0) {
        return `<span class="badge"${clickAttr} title="${matchedTitle ? escapeHtml(matchedTitle) : ''}${canBrowseFiles ? ' — cliquer pour voir les fichiers EBDZ' : ''}"><img src="/static/img/ebdz-logo.png" alt="" class="badge-logo"> ${ownedCount}/0</span> ${rematchHtml}`;
    }

    // Sur un one-shot, "manquant/complet vs EBDZ" n'a pas de sens (pas de numérotation
    // de tomes à comparer): le ratio seul suffit
    const hasMissing = !isOneshot && missingVolumes && missingVolumes.length > 0;
    const ratioTitle = (matchedTitle ? escapeHtml(matchedTitle) : 'Série matchée sur EBDZ')
        + (hasMissing ? ` — ${pluralize(missingVolumes.length, 'manquant')}: ${missingVolumes.join(', ')}` : '')
        + (canBrowseFiles ? ' — cliquer pour voir les fichiers EBDZ' : '');

    return `<span class="badge ${hasMissing ? 'badge-warning' : 'badge-success'}"${clickAttr} title="${ratioTitle}"><img src="/static/img/ebdz-logo.png" alt="" class="badge-logo"> ${ownedCount}/${ebdzCount}</span> ${rematchHtml}`;
}

// Compare les volumes possédés d'une série au nombre d'entrées uniques trouvées sur EBDZ,
// persiste le résultat en base et affiche le badge (icône ratio + volumes manquants)
// dans le conteneur ciblé
async function checkEbdzVolumes(seriesId, context) {
    const containerId = context === 'modal' ? `ebdz-status-modal-${seriesId}` : `ebdz-status-card-${seriesId}`;
    const container = document.getElementById(containerId);
    if (!container) return;

    container.innerHTML = '<span class="badge">⏳ Comparaison EBDZ...</span>';

    try {
        const response = await fetch(`/api/series/${seriesId}/ebdz-enrich`, { method: 'POST' });
        const data = await response.json();

        if (!data.success) {
            container.innerHTML = `<span class="badge badge-warning">❌ ${escapeHtml(data.error || 'Erreur inconnue')}</span>`;
            return;
        }

        container.innerHTML = buildEbdzStatusHtml({
            seriesId, context, ownedCount: data.owned_count, ebdzCount: data.ebdz_count,
            missingVolumes: data.missing_volumes, threadUrl: data.ebdz_thread_url, threadId: data.ebdz_thread_id,
            matchStatus: data.match_status, matchedTitle: data.matched_title, isOneshot: isSeriesOneshot(seriesId)
        });
        if (context === 'modal') refreshEbdzToolbarButton(seriesId, data.ebdz_thread_url);

        // Garder le cache local en phase avec la valeur persistée en base,
        // pour que les re-rendus (filtres, tri) affichent toujours le dernier résultat
        updateCachedEbdzStatus(seriesId, data);
    } catch (error) {
        container.innerHTML = `<span class="badge badge-warning">❌ ${escapeHtml(error.message)}</span>`;
    }
}

// Met à jour le cache local seriesData avec le dernier statut EBDZ connu pour une série
function updateCachedEbdzStatus(seriesId, data) {
    const cached = seriesData.find(item => item.id === seriesId);
    if (!cached) return;
    cached.ebdz_volumes_count = data.ebdz_count ?? null;
    cached.ebdz_missing_volumes = data.missing_volumes || [];
    cached.ebdz_thread_url = data.ebdz_thread_url ?? null;
    cached.ebdz_match_status = data.match_status ?? null;
    cached.ebdz_matched_title = data.matched_title ?? null;
    cached.ebdz_thread_id = data.ebdz_thread_id ?? null;
    refreshSeriesItem(seriesId);
}

// seriesData (grille de library.html) n'est pas peuplé sur la page dédiée
// series-detail.html: on retombe alors sur currentSeriesDetail, déjà chargé pour la
// série affichée, pour ne pas laisser le champ de recherche vide dans ce contexte.
// Partagé par les modales de matching manuel EBDZ et Komga
function resolveSeriesForModal(seriesId) {
    return seriesData.find(item => item.id === seriesId)
        || (currentSeriesDetail && currentSeriesDetail.id === seriesId ? currentSeriesDetail : null);
}

// Modale "hub" façon Sonarr (bouton clé à molette de l'overlay au survol d'une affiche):
// point d'entrée unique vers les 3 actions d'édition d'une série plutôt que de dupliquer
// leurs boutons directement dans l'overlay, qui n'a la place que pour quelques icônes
// "dans one-shot met supprimer le fichier avant supprime. renomme le dernier supprimer
// par supprimer la série" - cette modale "hub" (grille/affiches) n'avait jusqu'ici QUE
// "Supprimer" (deleteSeries, fichier + fiche en un seul geste irréversible), contrairement
// au menu ⚙️ complet de la fiche série qui distingue déjà "Supprimer le fichier"
// (deleteVolume, garde la fiche comme tome manquant) de "Supprimer" (la série entière) -
// voir son commentaire ("2 étapes distinctes") plus bas dans ce fichier. Cette modale
// n'a que la liste légère seriesData/currentSeriesDetail (sans le détail des tomes) - un
// aller simple sur /api/series/<id> UNIQUEMENT pour un one-shot (jamais pour une série à
// plusieurs tomes, qui n'a pas besoin de cette distinction ici) retrouve le fichier unique
// à proposer séparément.
async function openSeriesEditModal(seriesId) {
    const s = resolveSeriesForModal(seriesId);
    const title = s ? s.title : '';

    let oneshotFile = null;
    if (s && s.is_oneshot) {
        try {
            const detail = await (await fetch(`/api/series/${seriesId}`)).json();
            oneshotFile = (detail.volumes || []).find(v => hasVolumeFile(v)) || null;
        } catch (e) { /* best-effort - repli sur "Supprimer la série" seule */ }
    }

    document.getElementById('series-edit-modal')?.remove();
    const modal = document.createElement('div');
    modal.id = 'series-edit-modal';
    modal.className = 'modal active';

    // Une rangée = icône, libellé, explication courte. data-action est lu par le
    // gestionnaire de clic plus bas (pas de onclick en ligne avec le titre de la série).
    const row = (action, icon, label, hint, extra = '') => `
        <button type="button" class="series-edit-action${extra}" data-action="${action}">
            <span class="series-edit-action-icon">${svgIcon(icon)}</span>
            <span class="series-edit-action-text"><strong>${label}</strong><small>${hint}</small></span>
            <span class="series-edit-action-chevron">${svgIcon('chevron-right')}</span>
        </button>`;
    const coverHtml = s ? buildCoverHtml(s, 'series-edit-modal-cover', 'series-edit-modal-cover-placeholder') : '';

    modal.innerHTML = `
        <div class="modal-content lib-create-modal series-edit-modal-content" role="dialog" aria-modal="true" aria-labelledby="series-edit-title">
            <button type="button" class="lib-create-close" aria-label="Fermer" data-close>${svgIcon('x')}</button>
            <div class="series-edit-modal-header">
                ${coverHtml}
                <div class="series-edit-modal-header-text">
                    <h2 class="lib-create-title" id="series-edit-title">Éditer</h2>
                    <p class="series-edit-modal-subtitle">${escapeHtml(title)}</p>
                </div>
            </div>
            <div class="series-edit-group">
                <h3 class="series-edit-group-title">Rechercher</h3>
                ${row('auto-search', 'radar', 'Recherche automatique', 'Cherche et télécharge les tomes manquants trouvés avec confiance')}
                ${row('search', 'search', 'Rechercher', 'Ouvre la recherche manuelle sur toutes les sources')}
            </div>
            <div class="series-edit-group">
                <h3 class="series-edit-group-title">Organiser</h3>
                ${row('rename', 'pencil', 'Renommer', 'Renomme le dossier et les fichiers de la série')}
                ${row('merge', 'git-merge', 'Fusionner', 'Réunit cette série avec une autre')}
                ${row('move', 'folder-input', 'Déplacer vers une autre bibliothèque', 'Déplace le dossier sur le disque')}
            </div>
            <div class="series-edit-group">
                <h3 class="series-edit-group-title">Supprimer</h3>
                ${oneshotFile ? row('delete-file', 'file-x', 'Supprimer le fichier', 'La fiche reste, comme tome manquant', ' series-edit-action-danger') : ''}
                ${row('delete', 'trash-2', 'Supprimer la série', 'Supprime la fiche et tous ses fichiers du disque', ' series-edit-action-danger')}
            </div>
            <div class="lib-create-actions">
                <button type="button" class="lib-btn lib-btn-ghost" data-close>Fermer</button>
            </div>
        </div>`;

    const actions = {
        'auto-search': button => runSeriesAutoAcquire(seriesId, { seriesTitle: title, buttonEl: button }),
        'search': () => searchSeriesInSearchTab(seriesId),
        'rename': () => openRenameModal(seriesId, title),
        'merge': () => openMergeSeriesModal(seriesId),
        'move': () => openMoveSeriesDialog(s ? [s] : [{ id: seriesId, title }]),
        'delete-file': () => deleteVolume(oneshotFile.id, seriesId, title),
        'delete': () => deleteSeries(seriesId),
    };
    modal.addEventListener('click', event => {
        if (event.target === modal || event.target.closest('[data-close]')) { closeSeriesEditModal(); return; }
        const button = event.target.closest('[data-action]');
        if (!button) return;
        closeSeriesEditModal();
        actions[button.dataset.action]?.(button);
    });
    modal.addEventListener('keydown', event => { if (event.key === 'Escape') closeSeriesEditModal(); });
    document.body.appendChild(modal);
    modal.querySelector('[data-action]')?.focus();
}

function closeSeriesEditModal() {
    document.getElementById('series-edit-modal')?.remove();
}

// Builds the series history section from cached server URLs and the current series ID.
// The ownership state is recalculated when the series page loads.
function closeReadAlsoModal() {
    const modal = document.getElementById('bedetheque-read-also-modal');
    if (modal) modal.classList.remove('active');
}

async function openReadAlsoModal(seriesId, seriesTitle) {
    const modal = document.getElementById('bedetheque-read-also-modal');
    const body = document.getElementById('bedetheque-read-also-modal-body');
    let items = (currentSeriesDetail && currentSeriesDetail.id === seriesId
        ? (currentSeriesDetail.bedetheque?.read_also || []) : []);
    if (!modal || !body) return;

    // Les séries matchées avant l'introduction du cache n'ont pas encore de liste.
    // On la récupère uniquement au clic, puis l'API la persiste pour les fois suivantes.
    if (!items.length && currentSeriesDetail?.bedetheque?.url) {
        modal.classList.add('active');
        body.innerHTML = '<div class="loading"><div class="spinner"></div><p>Chargement des recommandations...</p></div>';
        try {
            const response = await fetch('/api/bedetheque/read-also/' + seriesId);
            const data = await response.json();
            if (!response.ok || !data.success) throw new Error(data.error || 'Erreur de chargement');
            items = data.items || [];
            currentSeriesDetail.bedetheque.read_also = items;
        } catch (error) {
            body.innerHTML = '<div class="error-box">Erreur : ' + escapeHtml(error.message) + '</div>';
            return;
        }
    }

    body.innerHTML = `
        <h2 class="modal-title modal-title-with-logo">
            <img src="/static/img/bedetheque-logo.png" alt="" class="modal-title-logo">
            À lire aussi
        </h2>
        <p class="modal-help-text">Sélection de Bédéthèque pour les lecteurs de « ${escapeHtml(seriesTitle)} ».</p>
        <div class="author-albums-list read-also-list">
            ${items.length ? items.map((item, index) => `
                <div class="overview-row author-album-row${item.series_id ? ' author-album-row-owned' : ''}" data-read-also-index="${index}">
                    ${(() => {
                        // « si je clique sur l'album ça devrait m'envoyer à sa page si je l'ai »
                        const cover = item.cover_url
                            ? `<img class="cover-thumb-overview" src="${escapeHtml(item.cover_url)}" alt="" loading="lazy" onerror="this.style.display='none'">`
                            : '<span class="cover-thumb-overview poster-placeholder-mini">📚</span>';
                        return item.series_id ? `<a href="/series/${item.series_id}" class="read-also-link" tabindex="-1" aria-hidden="true">${cover}</a>` : cover;
                    })()}
                    <div class="overview-info">
                        <div class="overview-title">${item.series_id
                            ? `<a href="/series/${item.series_id}" class="read-also-link" data-tooltip="Ouvrir dans la bibliothèque">${escapeHtml(item.title)}</a>`
                            : escapeHtml(item.title)}</div>
                        <div class="overview-tags">
                            ${item.series_id
                                ? `<span class="overview-tag author-album-owned-tag">${svgIcon('check')} En bibliothèque</span>`
                                : '<span class="overview-tag">Pas dans la bibliothèque</span>'}
                        </div>
                    </div>
                    <div class="overview-actions">
                        <a href="${escapeHtml(item.url)}" target="_blank" rel="noopener" class="poster-action-btn poster-action-btn-light" data-tooltip="Voir sur Bédéthèque"><img src="/static/img/bedetheque-logo.png" alt="Bédéthèque" style="width:16px;height:16px;vertical-align:middle;"></a>
                        ${item.series_id ? '' /* le titre et la couverture ouvrent déjà la série */
                                : `<button type="button" class="btn-icon-only series-add-btn read-also-add-btn" onclick="addReadAlsoSeries(${index}, ${seriesId}, this)" data-tooltip="Ajouter la série et ses albums (téléchargés si « Télécharger automatiquement à l&#39;ajout » est activé)" aria-label="Ajouter ${escapeForAttribute(item.title)} et la télécharger">${svgIcon('book-plus')}</button>`}
                    </div>
                </div>
            `).join('') : '<div class="no-data"><p>Aucune recommandation trouvée sur cette fiche Bédéthèque.</p></div>'}
        </div>
    `;
    modal.classList.add('active');
}

async function addReadAlsoSeries(itemIndex, viewingSeriesId, button) {
    const items = currentSeriesDetail?.bedetheque?.read_also || [];
    const item = items[itemIndex];
    if (!item || !button) return;
    button.disabled = true;
    // Retour immédiat sur le bouton lui-même (le toast peut être masqué par la modale).
    const originalHtml = button.innerHTML;
    button.innerHTML = svgIcon('loader-circle', 'icon-spin');
    button.classList.add('read-also-busy');
    button.setAttribute('data-tooltip', 'Ajout en cours…');
    showToast('read-also-add', `Ajout de « ${item.title} »…`, { icon: 'loader-circle' });
    try {
        const response = await fetch('/api/bedetheque/add-series', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url: item.url, library_id: currentSeriesDetail.library.id })
        });
        const data = await response.json();
        if (!data.success) throw new Error(data.error || 'Erreur lors de l’ajout');
        item.series_id = data.series_id;
        // Après le rerendu, la ligne affiche « En bibliothèque » et son titre ouvre la série.
        item.read_also_added = true;
        showToast('read-also-add', `« ${item.title} » est maintenant dans la bibliothèque`, { icon: 'check', autoHideMs: 4500, href: `/series/${data.series_id}` });
        if (data.auto_acquire_started) {
            showToast('read-also-auto-acquire', `« ${item.title} » : recherche et téléchargement des tomes manquants lancés`, { icon: 'search', autoHideMs: 6000 });
        } else if (!data.already_exists) {
            showToast('read-also-auto-acquire', `« ${item.title} » : rien n'est téléchargé (option « Télécharger automatiquement à l'ajout » désactivée)`, { icon: 'info', autoHideMs: 7000 });
        }
        openReadAlsoModal(viewingSeriesId, currentSeriesDetail.title);
    } catch (error) {
        button.disabled = false;
        button.innerHTML = originalHtml;
        button.classList.remove('read-also-busy');
        button.setAttribute('data-tooltip', "Ajouter la série et ses albums (téléchargés si « Télécharger automatiquement à l'ajout » est activé)");
        showToast('read-also-add', `« ${item.title} » : ${error.message}`, { icon: 'circle-x', autoHideMs: 5000 });
    }
}

// /history générale (imports, téléchargements, actions - voir mapHistoryResponsesToEvents/
// historyEventRowHtml, history-shared.js), filtrées à cette seule série côté serveur
// (?series_id=) plutôt qu'une vue/un rendu spécifique à réinventer ("dans l'historique
// utilise bien le meme style UI/couleur que l'application").
async function openSeriesHistoryModal(seriesId, seriesTitle) {
    let modal = document.getElementById('series-history-modal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'series-history-modal';
        modal.className = 'modal';
        document.body.appendChild(modal);
    }
    modal.innerHTML = `
        <div class="modal-content" style="max-width: 900px;">
            <span class="close-modal" onclick="closeSeriesHistoryModal()">×</span>
            <h2 class="modal-title">${svgIcon('history')} Historique</h2>
            <p class="modal-subtitle">${escapeHtml(seriesTitle)}</p>
            <div id="series-history-body"><div class="loading"><div class="spinner"></div></div></div>
        </div>
    `;
    modal.classList.add('active');

    try {
        const [importResp, downloadResp, actionResp, aiResp] = await Promise.all([
            fetch(`/api/import/history?limit=100&series_id=${seriesId}`).then(r => r.json()).catch(() => ({ history: [] })),
            fetch(`/api/missing-monitor/history?limit=100&series_id=${seriesId}`).then(r => r.json()).catch(() => ({ history: [] })),
            fetch(`/api/actions/history?limit=100&series_id=${seriesId}`).then(r => r.json()).catch(() => ({ history: [] })),
            fetch(`/api/ai/history?series_id=${encodeURIComponent(seriesId)}`).then(r => r.json()).catch(() => ({ entries: [] }))
        ]);
        const events = mapHistoryResponsesToEvents(importResp, downloadResp, actionResp, aiResp, seriesId);
        const body = document.getElementById('series-history-body');
        if (!body) return;
        if (events.length === 0) {
            body.innerHTML = '<p class="help-text">Aucun historique pour cette série.</p>';
            return;
        }
        body.innerHTML = `
            <div class="series-list series-table-wrapper">
                <table class="series-table series-table-compact">
                    <thead>
                        <tr>
                            <th style="white-space:nowrap;">Date</th>
                            <th style="text-align:center;">Type</th>
                            <th>Détails</th>
                            <th style="text-align:center;">Statut</th>
                        </tr>
                    </thead>
                    <tbody>${events.map((e, i) => historyEventRowHtml(e, i, 'series-history-row', true)).join('')}</tbody>
                </table>
            </div>
        `;
    } catch (error) {
        const body = document.getElementById('series-history-body');
        if (body) body.innerHTML = `<p class="help-text">Erreur : ${escapeHtml(error.message)}</p>`;
    }
}

function closeSeriesHistoryModal() {
    const modal = document.getElementById('series-history-modal');
    if (modal) modal.classList.remove('active');
}

async function loadSeriesAuthorPhotos(authorLinks) {
    const urls = [...new Set(Object.values(authorLinks || {}).filter(Boolean))];
    if (urls.length === 0) return;
    try {
        const qs = urls.map(u => 'url=' + encodeURIComponent(u)).join('&');
        const data = await (await fetch('/api/bedetheque/authors/photos?' + qs)).json();
        if (!data.success) return;
        const photos = data.photos || {};
        document.querySelectorAll('.author-photo-slot').forEach(slot => {
            const path = photos[slot.dataset.authorUrl];
            if (path) slot.innerHTML = `<img src="/${path}" alt="" class="author-photo-avatar">`;
        });
    } catch (e) { /* best-effort - une photo manquante n'affecte que l'affichage */ }
}

// ===== FUSION DE SÉRIES =====
// Fusionne une série (source) dans une autre de la même bibliothèque: tous ses tomes
// sont déplacés dans le dossier de la série cible et la fiche source disparaît (la
// cible garde ses propres matchings EBDZ/Komga/Bédéthèque). Utile quand un
// import a créé deux séries pour la même œuvre (variantes de nommage des dossiers).
async function openMergeSeriesModal(seriesId) {
    let modal = document.getElementById('merge-series-modal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'merge-series-modal';
        modal.className = 'modal';
        document.body.appendChild(modal);
    }
    modal.innerHTML = '<div class="modal-content"><div class="loading"><div class="spinner"></div></div></div>';
    modal.classList.add('active');

    try {
        const source = await (await fetch(`/api/series/${seriesId}`)).json();
        const seriesList = await (await fetch(`/api/library/${source.library.id}/series`)).json();
        const candidates = seriesList.filter(s => s.id !== seriesId);

        modal.innerHTML = `
            <div class="modal-content" style="max-width: 700px;">
                <span class="close-modal" onclick="closeMergeSeriesModal()">×</span>
                <h2 class="modal-title" style="margin-bottom: 10px;">🔀 Fusionner la série</h2>
                <p class="modal-subtitle">Tous les tomes de <strong>${escapeHtml(source.title)}</strong> seront déplacés
                    dans la série choisie ci-dessous, puis la fiche « ${escapeHtml(source.title)} » sera supprimée
                    (la série choisie garde ses matchings).</p>
                <input type="text" id="merge-series-filter" class="search-box" placeholder="Filtrer les séries..."
                       style="width: 100%; margin-bottom: 12px;">
                <div id="merge-series-candidates" style="max-height: 50vh; overflow-y: auto;"></div>
            </div>
        `;

        const candidatesEl = document.getElementById('merge-series-candidates');
        const filterInput = document.getElementById('merge-series-filter');

        const renderCandidates = () => {
            // "les filtres de l'application ne devrait pas avoir a différencier les
            // accents" - navNormalizeSearch (nav.js) plutôt qu'un simple toLowerCase().
            const needle = navNormalizeSearch(filterInput.value.trim());
            const matches = candidates.filter(c => navNormalizeSearch(c.title).includes(needle)).slice(0, 50);
            candidatesEl.innerHTML = matches.length ? matches.map(c => `
                <div class="series-card" style="cursor: pointer; margin-bottom: 8px;"
                     onclick="confirmMergeSeries(${seriesId}, '${escapeForAttribute(source.title)}', ${c.id}, '${escapeForAttribute(c.title)}')">
                    <div class="series-title">${escapeHtml(c.title)}</div>
                    <div class="series-info">${c.total_volumes || 0} album${(c.total_volumes || 0) > 1 ? 's' : ''}</div>
                </div>
            `).join('') : '<div class="no-data"><p>😕 Aucune série ne correspond</p></div>';
        };

        filterInput.addEventListener('input', renderCandidates);

        // Pré-filtre avec le début du titre source: les doublons à fusionner sont
        // presque toujours des variantes de nommage de la même œuvre, la cible remonte
        // donc directement. Si ce pré-filtre ne remonte rien, on liste tout.
        const prefix = source.title.split(/[(,\-]/)[0].trim().split(/\s+/).slice(0, 2).join(' ');
        filterInput.value = prefix;
        if (!candidates.some(c => navNormalizeSearch(c.title).includes(navNormalizeSearch(prefix)))) {
            filterInput.value = '';
        }
        renderCandidates();
        filterInput.focus();
    } catch (error) {
        modal.innerHTML = `
            <div class="modal-content">
                <span class="close-modal" onclick="closeMergeSeriesModal()">×</span>
                <div class="no-data"><p>❌ ${escapeHtml(error.message)}</p></div>
            </div>
        `;
    }
}

function closeMergeSeriesModal() {
    const modal = document.getElementById('merge-series-modal');
    if (modal) modal.classList.remove('active');
}

async function confirmMergeSeries(sourceId, sourceTitle, targetId, targetTitle) {
    if (!confirm(`Fusionner "${sourceTitle}" dans "${targetTitle}" ?\n\n` +
                 `Tous les tomes seront déplacés dans le dossier de "${targetTitle}" ` +
                 `et la série "${sourceTitle}" sera supprimée. Cette action ne peut pas être annulée.`)) {
        return;
    }

    const candidatesEl = document.getElementById('merge-series-candidates');
    candidatesEl.innerHTML = '<div class="loading"><div class="spinner"></div><p>Fusion en cours...</p></div>';

    try {
        const response = await fetch(`/api/series/${sourceId}/merge`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ target_series_id: targetId })
        });
        const data = await response.json();

        if (!data.success) {
            alert('❌ ' + (data.error || 'Erreur inconnue'));
            closeMergeSeriesModal();
            return;
        }

        alert(`✅ ${data.moved} ${pluralize(data.moved, 'tome')} ${pluralize(data.moved, 'déplacé')} dans "${targetTitle}"`);
        // La série source n'existe plus: on navigue vers la fiche de la série cible
        window.location.href = `/series/${targetId}`;
    } catch (error) {
        alert('❌ Erreur de connexion: ' + error.message);
        closeMergeSeriesModal();
    }
}

async function openMoveVolumeModal(seriesId, volumeId, volumeLabel) {
    let modal = document.getElementById('move-volume-modal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'move-volume-modal';
        modal.className = 'modal';
        document.body.appendChild(modal);
    }
    modal.innerHTML = '<div class="modal-content"><div class="loading"><div class="spinner"></div></div></div>';
    modal.classList.add('active');

    try {
        const source = await (await fetch(`/api/series/${seriesId}`)).json();
        const seriesList = await (await fetch(`/api/library/${source.library.id}/series`)).json();
        const candidates = seriesList.filter(s => s.id !== seriesId);

        modal.innerHTML = `
            <div class="modal-content" style="max-width: 700px;">
                <span class="close-modal" onclick="closeMoveVolumeModal()">×</span>
                <h2 class="modal-title" style="margin-bottom: 10px;">🔀 Déplacer ce tome</h2>
                <p class="modal-subtitle"><strong>${escapeHtml(volumeLabel)}</strong> sera déplacé dans le dossier de la
                    série choisie ci-dessous et rattaché à sa fiche (« ${escapeHtml(source.title)} » garde ses autres tomes).</p>
                <input type="text" id="move-volume-filter" class="search-box" placeholder="Filtrer les séries..."
                       style="width: 100%; margin-bottom: 12px;">
                <div id="move-volume-candidates" style="max-height: 50vh; overflow-y: auto;"></div>
            </div>
        `;

        const candidatesEl = document.getElementById('move-volume-candidates');
        const filterInput = document.getElementById('move-volume-filter');

        const renderCandidates = () => {
            // "les filtres de l'application ne devrait pas avoir a différencier les
            // accents" - navNormalizeSearch (nav.js) plutôt qu'un simple toLowerCase().
            const needle = navNormalizeSearch(filterInput.value.trim());
            const matches = candidates.filter(c => navNormalizeSearch(c.title).includes(needle)).slice(0, 50);
            candidatesEl.innerHTML = matches.length ? matches.map(c => `
                <div class="series-card" style="cursor: pointer; margin-bottom: 8px;"
                     onclick="chooseMoveVolumeSlot(${volumeId}, '${escapeForAttribute(volumeLabel)}', ${seriesId}, ${c.id}, '${escapeForAttribute(c.title)}')">
                    <div class="series-title">${escapeHtml(c.title)}</div>
                    <div class="series-info">${c.total_volumes || 0} album${(c.total_volumes || 0) > 1 ? 's' : ''}</div>
                </div>
            `).join('') : '<div class="no-data"><p>😕 Aucune série ne correspond</p></div>';
        };

        filterInput.addEventListener('input', renderCandidates);
        renderCandidates();
        filterInput.focus();
    } catch (error) {
        modal.innerHTML = `
            <div class="modal-content">
                <span class="close-modal" onclick="closeMoveVolumeModal()">×</span>
                <div class="no-data"><p>❌ ${escapeHtml(error.message)}</p></div>
            </div>
        `;
    }
}

function closeMoveVolumeModal() {
    const modal = document.getElementById('move-volume-modal');
    if (modal) modal.classList.remove('active');
}

// Seconde étape du déplacement: choix du tome que l'album prend dans la série cible
// (« Même numéro » par défaut; les tomes déjà possédés sont grisés).
let _moveVolumeSlots = [];

async function chooseMoveVolumeSlot(volumeId, volumeLabel, sourceSeriesId, targetSeriesId, targetTitle) {
    const content = document.querySelector('#move-volume-modal .modal-content');
    if (!content) return;
    content.innerHTML = '<div class="loading"><div class="spinner"></div></div>';
    try {
        const response = await fetch(`/api/series/${targetSeriesId}/volumes`);
        const volumes = await response.json();
        if (!response.ok || !Array.isArray(volumes)) throw new Error('Tomes de la série cible indisponibles');
        _moveVolumeSlots = volumes;
        const options = volumes.map((v, index) => {
            const owned = !!v.is_owned;
            return `<option value="${index}"${owned ? ' disabled' : ''}>${escapeHtml(buildVolumeOptionLabel(v, { preferBedethequeTitle: true, showOwned: true }))}${owned ? ' (déjà possédé)' : ''}</option>`;
        }).join('');
        content.innerHTML = `
            <span class="close-modal" onclick="closeMoveVolumeModal()">×</span>
            <h2 class="modal-title" style="margin-bottom: 10px;">🔀 Déplacer ce tome</h2>
            <p class="modal-subtitle"><strong>${escapeHtml(volumeLabel)}</strong> va dans « ${escapeHtml(targetTitle)} ».
                Choisissez le tome qu'il prend dans cette série.</p>
            <select id="move-volume-slot" class="search-box" style="width: 100%; margin-bottom: 14px;">
                <option value="">Même numéro que dans la série actuelle</option>
                ${options}
            </select>
            <div style="display:flex; gap:8px; justify-content:flex-end;">
                <button type="button" class="btn-neutral-sm" onclick="openMoveVolumeModal(${sourceSeriesId}, ${volumeId}, '${escapeForAttribute(volumeLabel)}')">Retour</button>
                <button type="button" class="btn btn-success" onclick="confirmMoveVolumeFromSlot(${volumeId}, '${escapeForAttribute(volumeLabel)}', ${sourceSeriesId}, ${targetSeriesId}, '${escapeForAttribute(targetTitle)}')">Déplacer</button>
            </div>`;
    } catch (error) {
        content.innerHTML = `<span class="close-modal" onclick="closeMoveVolumeModal()">×</span><div class="no-data"><p>❌ ${escapeHtml(error.message)}</p></div>`;
    }
}

function confirmMoveVolumeFromSlot(volumeId, volumeLabel, sourceSeriesId, targetSeriesId, targetTitle) {
    const value = document.getElementById('move-volume-slot').value;
    const slot = value === '' ? null : _moveVolumeSlots[parseInt(value, 10)];
    return confirmMoveVolume(volumeId, volumeLabel, sourceSeriesId, targetSeriesId, targetTitle, slot);
}

async function confirmMoveVolume(volumeId, volumeLabel, sourceSeriesId, targetSeriesId, targetTitle, targetSlot = null) {
    if (!confirm(`Déplacer "${volumeLabel}" vers "${targetTitle}" ?`)) return;

    const content = document.querySelector('#move-volume-modal .modal-content');
    if (content) content.innerHTML = '<div class="loading"><div class="spinner"></div><p>Déplacement en cours...</p></div>';

    try {
        const payload = { target_series_id: targetSeriesId };
        if (targetSlot) {
            payload.target_volume = {
                volume_number: targetSlot.volume_number, is_integral: !!targetSlot.is_integral,
                integral_number: targetSlot.integral_number, is_hs: !!targetSlot.is_hs, hs_number: targetSlot.hs_number,
                is_episode: !!targetSlot.is_episode, episode_number: targetSlot.episode_number
            };
        }
        const response = await fetch(`/api/volumes/${volumeId}/move-to-series`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        const data = await response.json();

        if (!data.success) {
            alert('❌ ' + (data.error || 'Erreur inconnue'));
            closeMoveVolumeModal();
            return;
        }

        closeMoveVolumeModal();
        closeManualEditModal();
        // Le tome vient de quitter la série actuellement affichée - rafraîchit sa fiche
        // (même garde "modal-body existe" que deleteVolume/toggleOneshot ci-dessous).
        if (document.getElementById('modal-body') && currentSeriesDetail && currentSeriesDetail.id === sourceSeriesId) {
            await renderSeriesDetail(sourceSeriesId);
        }
        if (typeof loadLibraryData === 'function') loadLibraryData();
    } catch (error) {
        alert('❌ Erreur de connexion: ' + error.message);
        closeMoveVolumeModal();
    }
}

// Rafraîchit la fiche série ouverte (#modal-body n'existe que sur la page de détail) ou,
// si ce hub a été ouvert depuis l'overlay au survol d'une affiche de la grille, la grille
// elle-même - même garde que scanSeries pour éviter l'erreur "Cannot set properties of
// null" quand ce callback est déclenché depuis la grille plutôt que la fiche détail
function refreshSeriesView(seriesId) {
    if (document.getElementById('modal-body')) {
        renderSeriesDetail(seriesId);
    } else if (typeof loadLibraryData === 'function') {
        loadLibraryData();
    }
}

// Ouvre la modale de matching manuel EBDZ pour une série, pré-remplie avec son titre
async function openEbdzMatchModal(seriesId, context, returnToEdit = null) {
    const s = resolveSeriesForModal(seriesId);
    const modal = document.getElementById('ebdz-match-modal');
    const body = document.getElementById('ebdz-match-modal-body');
    modal.classList.add('active');
    modal.dataset.seriesId = seriesId;
    modal.dataset.context = context;
    matchModalReturnToEdit = returnToEdit;

    body.innerHTML = buildMatchModalBodyHtml({
        logoSrc: '/static/img/ebdz-logo.png',
        title: 'Matcher manuellement sur EBDZ',
        queryId: 'ebdz-match-query',
        queryPlaceholder: 'Titre à rechercher sur EBDZ, ou URL directe du thread...',
        prefillValue: s ? s.title : '',
        resultsId: 'ebdz-match-results',
        searchOnclick: `searchEbdzMatchCandidates(${seriesId})`,
        autoSearch: true,
        backButtonHtml: _matchModalBackButtonHtml(),
    });

    wireMatchModalEnterKeys('ebdz-match-query', () => searchEbdzMatchCandidates(seriesId));
    initClearableSearchInputs(body);

    await searchEbdzMatchCandidates(seriesId);
}

function closeEbdzMatchModal() {
    document.getElementById('ebdz-match-modal').classList.remove('active');
    matchModalReturnToEdit = null;
}

// Recherche des threads EBDZ candidats pour la série en cours de matching et les affiche.
// Un seul champ pour titre ET URL directe ("je n'ai besoin que d'une seule entrée (nom et
// URL)") - même principe que le champ Bédéthèque (openBedethequeMatchModal), qui n'a
// jamais eu de second champ séparé: si la saisie ressemble à une URL, on confirme
// directement le match plutôt que de la chercher comme un titre (remplace l'ancien champ
// urlFallback + submitEbdzMatchUrl).
async function searchEbdzMatchCandidates(seriesId) {
    const resultsEl = document.getElementById('ebdz-match-results');
    const query = document.getElementById('ebdz-match-query').value.trim();

    if (/^https?:\/\//i.test(query)) {
        await confirmEbdzMatch(seriesId, { thread_url: query });
        return;
    }

    resultsEl.innerHTML = '<div class="loading"><div class="spinner"></div></div>';

    try {
        const params = query ? `?q=${encodeURIComponent(query)}` : '';
        const response = await fetch(`/api/series/${seriesId}/ebdz-candidates${params}`);
        const data = await response.json();

        if (!data.success) {
            resultsEl.innerHTML = matchModalErrorHtml(data.error || 'Erreur inconnue');
            return;
        }

        if (data.candidates.length === 0) {
            resultsEl.innerHTML = matchModalNoResultsHtml('Aucun thread EBDZ trouvé pour cette recherche');
            return;
        }

        resultsEl.innerHTML = data.candidates.map(c => matchCandidateCardHtml(
            `selectEbdzCandidate(${seriesId}, ${c.thread_id})`,
            c.thread_title,
            `📁 ${escapeHtml(c.forum_category || '')} • ${c.file_count} ${pluralize(c.file_count, 'fichier')}${c.volumes.length ? ` • Volumes: ${c.volumes.join(', ')}` : ''}`
        )).join('');
    } catch (error) {
        resultsEl.innerHTML = matchModalErrorHtml(error.message);
    }
}

// Confirme le matching manuel d'une série avec un thread EBDZ précis choisi par l'utilisateur
function selectEbdzCandidate(seriesId, threadId) {
    return confirmEbdzMatch(seriesId, { thread_id: threadId });
}

// Confirme le matching manuel d'une série avec un thread EBDZ précis, identifié soit par
// son thread_id (candidat cliqué dans les résultats de recherche) soit par thread_url
// (URL collée directement, voir submitEbdzMatchUrl)
async function confirmEbdzMatch(seriesId, payload) {
    const modal = document.getElementById('ebdz-match-modal');
    const context = modal.dataset.context || 'card';

    try {
        const response = await fetch(`/api/series/${seriesId}/ebdz-match`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        const data = await response.json();

        if (!data.success) {
            alert('❌ Erreur: ' + (data.error || 'Erreur inconnue'));
            return;
        }

        closeEbdzMatchModal();
        updateCachedEbdzStatus(seriesId, data);
        if (data.live_scraped) {
            // Sujet relu en direct (jamais scrapé, ou liens ajoutés après coup).
            const found = data.links_found || 0;
            showToast('ebdz-live-thread', found
                ? `Sujet EBDZ relu : ${found} lien${found > 1 ? 's' : ''} ed2k trouvé${found > 1 ? 's' : ''}.`
                : 'Sujet EBDZ relu : aucun lien ed2k visible pour le moment (la série est rapprochée, les liens viendront avec le sujet).',
                { icon: found ? 'check' : 'info', autoHideMs: 8000 });
        }

        // context 'modal' = fiche série (soit via son propre menu Métadonnées, soit via
        // les boutons Matcher de "Éditer manuellement") - un rafraîchissement complet
        // plutôt qu'un patch ciblé du seul badge de statut: matcher/rematcher EBDZ peut
        // aussi changer les volumes manquants détectés, pas seulement l'icône de statut
        if (context === 'modal') {
            await renderSeriesDetail(seriesId);
            return;
        }

        const container = document.getElementById(`ebdz-status-card-${seriesId}`);
        if (container) {
            container.innerHTML = buildEbdzStatusHtml({
                seriesId, context, ownedCount: data.owned_count, ebdzCount: data.ebdz_count,
                missingVolumes: data.missing_volumes, threadUrl: data.ebdz_thread_url, threadId: data.ebdz_thread_id,
                matchStatus: data.match_status, matchedTitle: data.matched_title, isOneshot: isSeriesOneshot(seriesId)
            });
        }
    } catch (error) {
        alert('❌ Erreur de connexion: ' + error.message);
    }
}

// Retire le matching EBDZ d'une série (repasse en état "non matché")
async function unmatchEbdzSeries(seriesId, context) {
    if (!confirm('Retirer le match EBDZ de cette série ?')) return;

    try {
        const response = await fetch(`/api/series/${seriesId}/ebdz-unmatch`, { method: 'POST' });
        const data = await response.json();

        if (!data.success) {
            alert('❌ Erreur: ' + (data.error || 'Erreur inconnue'));
            return;
        }

        const containerId = context === 'modal' ? `ebdz-status-modal-${seriesId}` : `ebdz-status-card-${seriesId}`;
        const container = document.getElementById(containerId);
        if (container) {
            container.innerHTML = buildEbdzStatusHtml({
                seriesId, context, matchStatus: 'unmatched'
            });
            if (context === 'modal') refreshEbdzToolbarButton(seriesId, null);
        }
        updateCachedEbdzStatus(seriesId, { match_status: 'unmatched', ebdz_count: null, missing_volumes: [], ebdz_thread_url: null, matched_title: null });
    } catch (error) {
        alert('❌ Erreur de connexion: ' + error.message);
    }
}

// ===== ÉDITION MANUELLE DES MÉTADONNÉES (série + tomes) =====
// Alternative à un match/MAJ Bédéthèque quand la série n'existe pas sur le site (ou que
// la fiche trouvée est incomplète/fausse): édite directement le résumé/genre/statut/
// auteur/année de la série (colonnes manual_*, jamais recalculées par un scan - voir
// _add_series_manual_metadata_columns côté Flask) et le ComicInfo.xml de chaque tome
// (même écrivain que la MAJ Bédéthèque, update_volume_comicinfo, donc cbz uniquement).
// Un seul modal pour les deux, contrairement au reste de l'app qui sépare "série" et
// "tome" en actions distinctes: ici l'utilisateur corrige typiquement plusieurs champs
// à la fois sur plusieurs tomes d'affilée, une modale par tome serait trop de
// va-et-vient pour ce cas d'usage précis.
// focusVolumeId (optionnel): ouvre la modale directement dépliée + scrollée sur ce tome
// précis (voir le bouton "📝 Éditer ce tome" du menu ⚙️ par tome) - sans ça l'utilisateur
// devait rouvrir la modale depuis "Actions" de la série puis chercher la bonne ligne dans
// une liste potentiellement longue.
// Liste fusionnée Bédéthèque (tomes possédés + connus mais pas encore téléchargés) de la
// série en cours d'édition - chargée une fois à l'ouverture de la modale, alimente le
// dropdown "Numéro / type de tome" (voir buildManualEditVolumeRenumberHtml). Module-level
// plutôt que passée en paramètre à travers renderManualEditModal(SingleVolume)/
// buildManualEditVolumeFieldsHtml: ces fonctions sont déjà appelées depuis plusieurs
// endroits (ex: après un renommage réussi) sans repasser systématiquement cette liste.
let _manualEditAllVolumes = [];

// File d'attente d'ids de tomes restant à revoir pour un "Éditer" groupé depuis la vue
// tableau (voir bulkEditSelectedVolumes/startBulkEditQueue/bulkEditNext plus haut) - la
// modale reste centrée sur un seul tome à la fois (voir commentaire ci-dessus), ce
// parcours "un par un avec bouton Suivant" est la seule façon d'appliquer "Éditer" à une
// sélection multiple sans fusionner des champs de tomes différents dans un seul formulaire.
let _bulkEditQueue = [];
let _bulkEditSeriesId = null;

function startBulkEditQueue(seriesId, volumeIds) {
    _bulkEditSeriesId = seriesId;
    _bulkEditQueue = [...volumeIds];
    bulkEditNext();
}

function bulkEditNext() {
    const nextId = _bulkEditQueue.shift();
    if (nextId == null) {
        _bulkEditSeriesId = null;
        closeManualEditModal();
        return;
    }
    openManualEditModal(_bulkEditSeriesId, nextId, true);
}

// _isBulkStep: true uniquement quand appelée par bulkEditNext ci-dessus - tout autre
// appel (menu ⚙️ d'un tome, "Éditer manuellement" de la toolbar série, "← Voir toute la
// série"...) n'est pas un parcours groupé et doit donc annuler une éventuelle file
// laissée en cours par un "Éditer" groupé précédent que l'utilisateur aurait interrompu.
async function openManualEditModal(seriesId, focusVolumeId, _isBulkStep = false) {
    if (!_isBulkStep) {
        _bulkEditQueue = [];
        _bulkEditSeriesId = null;
    }
    let modal = document.getElementById('manual-edit-modal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'manual-edit-modal';
        modal.className = 'modal';
        document.body.appendChild(modal);
    }
    modal.innerHTML = '<div class="modal-content manual-edit-modal-content"><div class="loading"><div class="spinner"></div></div></div>';
    modal.classList.add('active');

    try {
        const [response, volumesResponse] = await Promise.all([
            fetch(`/api/series/${seriesId}`),
            fetch(`/api/series/${seriesId}/volumes`).catch(() => null)
        ]);
        const data = await response.json();
        try {
            _manualEditAllVolumes = volumesResponse ? await volumesResponse.json() : [];
        } catch (e) {
            _manualEditAllVolumes = [];
        }
        if (data.error) {
            modal.innerHTML = `<div class="modal-content"><span class="close-modal" onclick="closeManualEditModal()">×</span><div class="no-data"><p>❌ ${escapeHtml(data.error)}</p></div></div>`;
            return;
        }
        renderManualEditModal(data, focusVolumeId);
    } catch (error) {
        modal.innerHTML = `<div class="modal-content"><span class="close-modal" onclick="closeManualEditModal()">×</span><div class="no-data"><p>❌ Erreur de connexion: ${escapeHtml(error.message)}</p></div></div>`;
    }
}

function closeManualEditModal() {
    const modal = document.getElementById('manual-edit-modal');
    if (modal) modal.classList.remove('active');
    // Fermer la modale annule un "Éditer" groupé en cours (voir _bulkEditQueue) - repartir
    // de zéro plutôt que de reprendre une file à moitié oubliée à la prochaine ouverture.
    _bulkEditQueue = [];
    _bulkEditSeriesId = null;
}

// Contenu des champs d'un tome (Titre/Année/Scénariste/Dessinateur/Coloriste/Éditeur/
// Genre/Résumé + actions Renommer/Charger Bédéthèque/Enregistrer), factorisé pour être
// affiché soit replié dans la liste complète des tomes (vue série entière), soit seul et
// toujours déplié dans la vue "un seul tome" (voir renderManualEditModalSingleVolume).
// Libellé complet (mot entier, pas la forme compacte de volumeNumberLabel) d'un tome de
// la liste fusionnée Bédéthèque (GET /api/series/<id>/volumes) - même format que
// _bdVolumeOptionLabel côté import.js, dupliqué ici plutôt que partagé entre les deux
// fichiers (import.js n'est pas chargé sur la page /series).
// Libellé partagé, voir buildVolumeOptionLabel (nav.js). preferBedethequeTitle: "le
// dropdown de changer le numéro doit etre le vrai nom des volumes de bedetheque pas les
// noms des volumes modifié" - un comicinfo.title local peut être erroné/périmé (ex:
// "Musiques" mal étiqueté "Chasse & Pêche" après une renumérotation ratée), c'est
// justement la référence Bédéthèque fiable qu'on veut voir ici pour choisir/vérifier un
// numéro, pas la donnée locale potentiellement fausse.
// Construit le champ "Univers" de la modale "Éditer manuellement" (rename-section
// Série): un <select> listant tous les univers connus + "Aucun univers" pour retirer
// l'appartenance. Absent du payload si l'utilisateur ne le touche pas n'était pas
// souhaitable ici (contrairement aux autres champs manuels, vides = "inchangé côté
// scraping"): un univers vide EST un état valide et voulu (série indépendante), donc
// ce champ envoie toujours sa valeur (voir buildManualSeriesMetadataBody).
function buildManualUniverseFieldHtml(universes, currentUniverseId) {
    const options = (universes || []).map(u => {
        const selected = currentUniverseId != null && String(u.id) === String(currentUniverseId) ? 'selected' : '';
        return `<option value="${u.id}" ${selected}>${escapeHtml(u.name)}</option>`;
    }).join('');
    const noneSelected = currentUniverseId == null ? 'selected' : '';
    return `
        <label class="manual-edit-field-block">Univers
            <select id="manual-series-universe">
                <option value="" ${noneSelected}>Aucun univers</option>
                ${options}
            </select>
        </label>
    `;
}

function _manualEditVolumeOptionLabel(v) {
    return buildVolumeOptionLabel(v, { preferBedethequeTitle: true });
}

function buildManualEditVolumeRenumberHtml(v, seriesId) {
    const others = (_manualEditAllVolumes || []).filter(ov => !(ov.id != null && ov.id === v.id));
    const currentType = v.is_integral ? 'integral' : v.is_hs ? 'hs' : v.is_episode ? 'episode' : 'volume';
    const currentNumber = v.is_integral ? v.integral_number : v.is_hs ? v.hs_number : v.is_episode ? v.episode_number : v.volume_number;
    // L'option "actuel" doit elle aussi afficher le vrai titre Bédéthèque de CE numéro
    // (pas le comicinfo.title local de `v`, potentiellement faux) - retrouvée dans
    // _manualEditAllVolumes (même id) qui porte déjà bedetheque_title (voir
    // get_series_volumes); repli sur `v` lui-même si absent de cette liste (série pas
    // matchée sur Bédéthèque, ou tome pas encore présent dans le cache des albums).
    const selfEntry = (_manualEditAllVolumes || []).find(ov => ov.id === v.id) || v;
    const optionsHtml = others.map(ov => {
        const type = ov.is_integral ? 'integral' : ov.is_hs ? 'hs' : ov.is_episode ? 'episode' : 'volume';
        const number = ov.is_integral ? ov.integral_number : ov.is_hs ? ov.hs_number : ov.is_episode ? ov.episode_number : ov.volume_number;
        const value = `${type}:${number != null ? number : ''}${type === 'volume' && ov.is_bis && ov.bis_suffix ? `:${ov.bis_suffix}` : ''}`;
        const owned = hasVolumeFile(ov) ? ' (en bibliothèque)' : '';
        return `<option value="${escapeHtml(value)}">${escapeHtml(_manualEditVolumeOptionLabel(ov))}${owned}</option>`;
    }).join('');

    return `
        <div class="manual-edit-renumber-section">
            <label>Numéro / type de tome
                <select id="manual-vol-renumber-slot-${v.id}" onchange="updateManualVolRenumberFields(${v.id})">
                    <option value="current:${currentNumber != null ? currentNumber : ''}" data-current-type="${currentType}" disabled selected style="color:#999;">${escapeHtml(_manualEditVolumeOptionLabel(selfEntry))} (actuel)</option>
                    ${optionsHtml}
                    <option value="manual">Autre (préciser)</option>
                </select>
            </label>
            <div id="manual-vol-renumber-manual-${v.id}" style="display:none; margin-top:6px;">
                <select id="manual-vol-renumber-type-${v.id}">
                    <option value="volume">Tome numéroté</option>
                    <option value="integral">Intégrale</option>
                    <option value="hs">Hors-série</option>
                    <option value="episode">Épisode</option>
                </select>
                <input type="number" id="manual-vol-renumber-number-${v.id}" placeholder="Numéro (laisser vide si non numéroté)">
                <input type="text" id="manual-vol-renumber-bis-${v.id}" placeholder="Suffixe : Bis, TL… (facultatif)" maxlength="20" style="margin-top:6px;">
            </div>
            <div class="manual-edit-actions-row" style="margin-top:6px;">
                <button class="btn-neutral-sm" id="manual-vol-renumber-btn-${v.id}" disabled onclick="changeVolumeNumber(${v.id}, ${seriesId})">${svgIcon('tag')} Changer le numéro</button>
                <span class="manual-edit-save-feedback" id="manual-vol-renumber-feedback-${v.id}"></span>
            </div>
        </div>
    `;
}

// « Ce fichier contient aussi les tomes » : un fichier Tome 1 qui regroupe en réalité
// les tomes 1, 2 et 3. Les tomes cochés comptent comme possédés (manquants, complétude,
// surveillance, Nouveautés) - voir PUT /api/volumes/<id>/contains.
function buildManualEditVolumeContainsHtml(v, seriesId) {
    if (v.is_integral || v.is_hs || v.is_episode) return '';
    const checked = new Set(_parseContainedVolumes(v));
    // Seuls les tomes sans fichier sont proposés (plus ceux déjà cochés) : un tome déjà
    // en bibliothèque n'a pas à être couvert par ce fichier.
    const numbers = new Set(checked);
    (_manualEditAllVolumes || []).forEach(ov => {
        if (ov.id === v.id || ov.is_integral || ov.is_hs || ov.is_episode || ov.is_special) return;
        if (ov.volume_number != null && ov.volume_number !== v.volume_number && !hasVolumeFile(ov)) numbers.add(Number(ov.volume_number));
    });
    if (!numbers.size) return '';
    const pills = [...numbers].sort((a, b) => a - b).map(n => `
        <label class="manual-vol-contains-pill">
            <input type="checkbox" class="manual-vol-contains-${v.id}" value="${n}"${checked.has(n) ? ' checked' : ''} onchange="saveVolumeContains(${v.id}, ${seriesId})">
            <span>T${n}</span>
        </label>`).join('');
    return `
        <div class="manual-edit-renumber-section manual-edit-contains-section">
            <div class="manual-edit-contains-title">Tomes inclus dans ce fichier
                <span class="manual-edit-save-feedback" id="manual-vol-contains-feedback-${v.id}"></span>
            </div>
            <div class="manual-edit-contains-pills">${pills}</div>
            <div class="manual-edit-contains-hint">Un tome coché ne compte plus comme manquant.</div>
        </div>
    `;
}

async function saveVolumeContains(volumeId, seriesId) {
    const feedback = document.getElementById(`manual-vol-contains-feedback-${volumeId}`);
    const numbers = [...document.querySelectorAll(`.manual-vol-contains-${volumeId}`)]
        .filter(box => box.checked).map(box => Number(box.value));
    if (feedback) feedback.textContent = '…';
    try {
        const response = await fetch(`/api/volumes/${volumeId}/contains`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ numbers })
        });
        const data = await response.json();
        if (!response.ok || !data.success) {
            if (feedback) feedback.innerHTML = `<span style="color:#dc2626;">${escapeHtml(data.error || 'Erreur')}</span>`;
            return;
        }
        const own = (_manualEditAllVolumes || []).find(ov => ov.id === volumeId);
        if (own) own.contains_volumes = JSON.stringify(data.numbers);
        if (feedback) feedback.textContent = '✓ Enregistré';
        if (currentSeriesDetail && currentSeriesDetail.id === seriesId) renderSeriesDetail(seriesId);
    } catch (error) {
        if (feedback) feedback.innerHTML = `<span style="color:#dc2626;">${escapeHtml(error.message)}</span>`;
    }
}

// L'option "(actuel)" du dropdown est desactivee (voir buildManualEditVolumeRenumberHtml)
// - on ne peut pas la re-selectionner une fois qu'on a choisi autre chose, donc pas besoin
// de renvoyer au serveur une soumission "meme numero qu'avant" (elle etait auparavant
// rejetee avec une erreur cote backend - inutile si le dropdown ne permet plus ce choix).
// Le bouton reste desactive tant que la selection est encore sur cette option "actuel".
// Lit le choix du sélecteur « Numéro / type » : { type, number, bis_suffix }.
// Valeur d'option « type:numéro[:suffixe] » (ex. volume:13:Bis) ou saisie libre.
function _readManualVolRenumber(volumeId) {
    const slotEl = document.getElementById(`manual-vol-renumber-slot-${volumeId}`);
    if (slotEl.value === 'manual') {
        const raw = document.getElementById(`manual-vol-renumber-number-${volumeId}`).value.trim();
        const type = document.getElementById(`manual-vol-renumber-type-${volumeId}`).value;
        const bis = (document.getElementById(`manual-vol-renumber-bis-${volumeId}`)?.value || '').trim();
        return { type, number: raw === '' ? null : parseInt(raw, 10), bis_suffix: type === 'volume' && bis ? bis : null };
    }
    const [rawType, rawNumber = '', ...rest] = slotEl.value.split(':');
    const type = rawType === 'current' ? slotEl.options[slotEl.selectedIndex].getAttribute('data-current-type') : rawType;
    const bis = rest.join(':').trim();
    return { type, number: rawNumber === '' ? null : parseInt(rawNumber, 10), bis_suffix: bis || null };
}

function updateManualVolRenumberFields(volumeId) {
    const slot = document.getElementById(`manual-vol-renumber-slot-${volumeId}`).value;
    document.getElementById(`manual-vol-renumber-manual-${volumeId}`).style.display = slot === 'manual' ? 'block' : 'none';
    document.getElementById(`manual-vol-renumber-btn-${volumeId}`).disabled = slot.startsWith('current:');
}

async function changeVolumeNumber(volumeId, seriesId) {
    const slotEl = document.getElementById(`manual-vol-renumber-slot-${volumeId}`);
    const feedback = document.getElementById(`manual-vol-renumber-feedback-${volumeId}`);
    const slot = slotEl.value;

    const { type, number, bis_suffix } = _readManualVolRenumber(volumeId);

    feedback.textContent = '⏳ Enregistrement...';
    try {
        const response = await fetch(`/api/volumes/${volumeId}/renumber`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ type, number, bis_suffix })
        });
        const data = await response.json();

        if (data.success) {
            // "donc ne pas ecraser par défaut. il suffira que l'utilisateur supprime
            // manuelement le volume mal numéroté" - le backend ne remplace/supprime plus
            // jamais l'autre tome tout seul: s'il portait déjà ce numéro, duplicate_filename
            // le signale ici en simple avertissement (pas une confirmation), à régler à la
            // main (bouton "Supprimer le fichier" de l'autre tome) une fois la chaîne de
            // renumérotations terminée.
            feedback.innerHTML = data.duplicate_filename
                ? `✅ Numéro changé - ⚠️ « ${escapeHtml(data.duplicate_filename)} » a aussi ce numéro, supprimez celui qui est en trop`
                : '✅ Numéro changé';
            if (currentSeriesDetail) await renderSeriesDetail(currentSeriesDetail.id);
            setTimeout(closeManualEditModal, data.duplicate_filename ? 2500 : 900);
            return;
        }

        feedback.innerHTML = `<span style="color:#dc2626;">❌ ${escapeHtml(data.error || 'Erreur inconnue')}</span>`;
    } catch (error) {
        feedback.innerHTML = `<span style="color:#dc2626;">❌ Erreur de connexion: ${escapeHtml(error.message)}</span>`;
    }
}

function buildManualEditVolumeFieldsHtml(v, seriesId, seriesTitle, renameModalVolumeLabel) {
    const ci = v.comicinfo || {};
    const isPlaceholder = !hasVolumeFile(v);
    const writable = !isPlaceholder && (v.format || '').toLowerCase() === 'cbz';
    const volumeLabel = v.filename || `Tome ${v.volume_number != null ? v.volume_number : '?'}`;
    const deleteButtonHtml = `<button class="btn-danger-sm" onclick="deleteVolume(${v.id}, ${seriesId}, '${escapeForAttribute(volumeLabel)}', ${isPlaceholder})" title="${isPlaceholder ? 'Retire ce tome de la liste de suivi' : 'Supprime le fichier - le tome reste suivi comme manquant'}">${svgIcon('trash-2')} ${isPlaceholder ? 'Retirer ce tome' : 'Supprimer le fichier'}</button>`;
    const moveButtonHtml = `<button class="btn-neutral-sm" onclick="openMoveVolumeModal(${seriesId}, ${v.id}, '${escapeForAttribute(volumeLabel)}')" title="Déplace ce tome vers une autre série existante (même bibliothèque)" aria-label="Déplace ce tome vers une autre série existante (même bibliothèque)">${svgIcon('git-merge')} Déplacer vers une autre série</button>`;

    if (isPlaceholder) {
        // Tome "placeholder" (ajouté depuis Bédéthèque, sans fichier - voir
        // add_series_from_bedetheque): rien à éditer, mais on peut toujours le retirer
        // de la liste des tomes à suivre
        return `
            <p class="help-text">Tome non possédé (ajouté depuis Bédéthèque) - rien à éditer tant qu'aucun fichier n'a été importé pour ce numéro.</p>
            <div class="manual-edit-actions-row">${moveButtonHtml}${deleteButtonHtml}</div>
        `;
    }
    // Le numéro/type peut être corrigé même sur un format non convertible en cbz (rien
    // à écrire dans un ComicInfo.xml pour ça, ce sont des colonnes DB séparées - voir
    // renumber_volume côté Flask) - affiché avant le repli "convertissez en cbz" plutôt
    // que bloqué par lui.
    const renumberHtml = buildManualEditVolumeRenumberHtml(v, seriesId) + buildManualEditVolumeContainsHtml(v, seriesId);
    if (!writable) {
        return `
            ${renumberHtml}
            <p class="help-text">Convertissez ce tome en cbz (menu du tome) pour pouvoir éditer son ComicInfo.xml.</p>
            <div class="manual-edit-actions-row">${moveButtonHtml}${deleteButtonHtml}</div>
        `;
    }
    return `
        ${renumberHtml}
        <div class="manual-edit-field-row" style="align-items:flex-end;">
            <label style="flex:2;">Titre <input type="text" id="manual-vol-title-${v.id}" value="${escapeHtml(ci.title || '')}"></label>
            <label class="manual-vol-date-label">Parution
                <span class="manual-vol-date-wrap">
                    <input type="text" id="manual-vol-date-${v.id}" value="${escapeHtml(_manualVolumeDateValue(ci.year, ci.month, ci.day))}" placeholder="JJ/MM/AAAA">
                    <button type="button" class="manual-vol-date-picker-btn" onclick="openManualVolumeDatePicker(${v.id})" data-tooltip="Choisir dans le calendrier" aria-label="Choisir la date de parution dans le calendrier">${svgIcon('calendar')}</button>
                    <input type="date" class="manual-vol-date-picker" id="manual-vol-date-picker-${v.id}" tabindex="-1" aria-hidden="true" onchange="applyManualVolumeDatePicker(${v.id})">
                </span>
            </label>
            <button class="btn-neutral-sm" id="manual-vol-load-bd-btn-${v.id}" onclick="loadBedethequeIntoVolumeForm(${v.id}, this)" style="margin-bottom:10px;">
                <img src="/static/img/bedetheque-logo.png" alt="" style="width:14px;height:14px;">Métadonnées
            </button>
        </div>
        <div class="manual-edit-field-row">
            <label>Scénariste <input type="text" id="manual-vol-writer-${v.id}" value="${escapeHtml(ci.writer || '')}"></label>
            <label>Dessinateur <input type="text" id="manual-vol-penciller-${v.id}" value="${escapeHtml(ci.penciller || '')}"></label>
        </div>
        <div class="manual-edit-field-row">
            <label>Coloriste <input type="text" id="manual-vol-colorist-${v.id}" value="${escapeHtml(ci.colorist || '')}"></label>
            <label>Éditeur <input type="text" id="manual-vol-publisher-${v.id}" value="${escapeHtml(ci.publisher || '')}"></label>
            <label>Genre <input type="text" id="manual-vol-genre-${v.id}" value="${escapeHtml(ci.genre || '')}"></label>
        </div>
        <div class="manual-edit-field-row">
            <label>Qualité <input type="text" id="manual-vol-resolution-${v.id}" value="${escapeHtml(v.resolution || '')}" placeholder="ex: 1400x2150"></label>
            <label>Releaser <input type="text" id="manual-vol-release-group-${v.id}" value="${escapeHtml(v.release_group || '')}"></label>
        </div>
        <label class="manual-edit-field-block">Résumé <textarea id="manual-vol-summary-${v.id}" rows="6">${escapeHtml(ci.summary || '')}</textarea></label>
        <div class="manual-edit-actions-row">
            <button class="btn-neutral-sm" onclick="closeManualEditModal(); openRenameModal(${seriesId}, '${escapeForAttribute(seriesTitle)}', ${v.id}, false, {seriesId: ${seriesId}, volumeId: ${v.id}}, '${escapeForAttribute(renameModalVolumeLabel || '')}')" title="Renomme ce fichier au format standard configuré (Paramètres > Format)" aria-label="Renomme ce fichier au format standard configuré (Paramètres > Format)">${svgIcon('pencil')} Renommer ce fichier</button>
            <button class="btn" onclick="saveManualVolumeMetadata(${v.id}, this)">${svgIcon('save')} Enregistrer ce tome</button>
            ${moveButtonHtml}
            ${deleteButtonHtml}
            <span class="manual-edit-save-feedback" id="manual-vol-feedback-${v.id}"></span>
        </div>
    `;
}

// En-tête replié d'un tome dans « Éditer manuellement » : pastille du numéro (absente
// quand le tome n'en a pas), titre sans le code Bédéthèque, puis nom du fichier en gris.
function _manualEditVolumeHeaderHtml(v, isOneshot, seriesTitle) {
    const number = String(volumeNumberLabel(v, isOneshot));
    let title = _displayVolumeTitle(v);
    if (title && seriesTitle && normalizeForSearch(title.trim()) === normalizeForSearch(seriesTitle.trim())) title = '';
    const badge = number && number !== '—' ? `<span class="manual-edit-volume-number">${escapeHtml(number)}</span>` : '';
    const label = title || (badge ? '' : (v.filename || 'Tome sans numéro'));
    return `${badge}<span class="manual-edit-volume-label">${escapeHtml(label)}</span>
                    <span class="manual-edit-volume-file">${escapeHtml(v.filename || (hasVolumeFile(v) ? '' : 'Manquant'))}</span>`;
}

function renderManualEditModal(data, focusVolumeId) {
    if (focusVolumeId) {
        renderManualEditModalSingleVolume(data, focusVolumeId);
        return;
    }

    const modal = document.getElementById('manual-edit-modal');
    const isOneshot = data.is_oneshot;

    // Pré-remplissage: manual_* est vide tant que personne n'a encore rien édité à la
    // main, mais la série a souvent déjà un résumé/genre/auteur connu via Bédéthèque (ou,
    // à défaut, extrait localement des fichiers) - sans ce repli, ouvrir "Éditer
    // manuellement" sur une série déjà documentée affichait des champs vides, comme si
    // rien n'était connu, alors que la fiche en affiche déjà la moitié juste au-dessus.
    const bd = data.bedetheque || {};
    // Bédéthèque prime sur local_summary (voir le même repli dans renderSeriesDetail
    // ci-dessus pour le pourquoi - local_summary vient du <Summary> ComicInfo des tomes,
    // pas toujours un vrai synopsis)
    const effectiveSummary = data.manual_summary || bd.description || data.local_summary || '';
    const effectiveGenre = data.manual_genre || bd.genre || data.local_genre || '';
    const effectiveStatus = data.manual_status || bd.status || '';
    const effectiveAuthor = data.manual_author || data.local_author
        || [bd.scenaristes, bd.dessinateurs].filter(Boolean).join(', ');
    const effectiveYearStart = data.manual_year_start || bd.year_start || data.local_year || '';
    const effectiveYearEnd = data.manual_year_end || bd.year_end || '';

    const volumesHtml = data.volumes.map(v => {
        const ci = v.comicinfo || {};
        const rawLabel = `${volumeNumberLabel(v, isOneshot)}${_volumeTitleSuffix(ci.title, data.title)}`;
        return `
            <div class="manual-edit-volume-row" id="manual-edit-volume-${v.id}">
                <div class="manual-edit-volume-header" onclick="toggleManualEditVolume(${v.id})">
                    <span class="manual-edit-volume-toggle" id="manual-edit-volume-toggle-${v.id}">▸</span>
                    ${_manualEditVolumeHeaderHtml(v, isOneshot, data.title)}
                </div>
                <div class="manual-edit-volume-fields" id="manual-edit-volume-fields-${v.id}" style="display:none;">
                    ${buildManualEditVolumeFieldsHtml(v, data.id, data.title, rawLabel)}
                </div>
            </div>
        `;
    }).join('');

    // Statut de matching + accès direct au matching manuel pour chaque source, absent
    // du reste de cette modale (voir demande utilisateur) - repris du menu "🗂️
    // Métadonnées" du header de la fiche série mais en version compacte, alignée avec
    // les boutons Renommer sur une seule rangée (plutôt que deux rangées pleine taille,
    // qui prenaient trop de place pour des actions consultées une fois par visite).
    // Toujours la modale de matching manuel dédiée à la source (jamais un simple lien
    // "ouvrir", même déjà matché: on veut pouvoir CHANGER le match depuis ici) - la
    // modale d'édition se ferme d'abord (même logique que les boutons Renommer) et
    // chaque modale de matching reçoit returnToEdit pour afficher son propre bouton
    // "← Retour à l'édition" (voir _matchModalBackButtonHtml/backToManualEditFromMatch).
    const bdLogo = '/static/img/bedetheque-logo.png';
    const editReturnCtx = `{seriesId: ${data.id}, volumeId: null}`;
    const oneshotRenameVolume = data.is_oneshot ? (data.volumes || []).find(v => hasVolumeFile(v)) : null;
    const oneshotRenameFileLabel = oneshotRenameVolume ? (oneshotRenameVolume.filename || '') : '';
    const manualUniverseFieldHtml = buildManualUniverseFieldHtml(data.universes || [], data.universe ? data.universe.id : null);
    const topActionsHtml = `
        <div class="manual-edit-top-actions">
            <button class="btn-neutral-sm" onclick="closeManualEditModal(); openBedethequeMatchModal(${data.id}, () => renderSeriesDetail(${data.id}), ${editReturnCtx})">
                <img src="${bdLogo}" alt="" style="width:14px;height:14px;">Bédéthèque ${bd.url ? '✅' : '❌'}
            </button>
            <button class="btn-neutral-sm" onclick="closeManualEditModal(); openEbdzMatchModal(${data.id}, 'modal', ${editReturnCtx})">
                <img src="/static/img/ebdz-logo.png" alt="" style="width:14px;height:14px;">EBDZ ${data.ebdz.thread_url ? '✅' : '❌'}
            </button>
            <button class="btn-neutral-sm" onclick="closeManualEditModal(); openKomgaMatchModal(${data.id}, 'modal', ${editReturnCtx})">
                <img src="/static/img/komga-logo.svg" alt="" style="width:14px;height:14px;">Komga ${data.komga.url ? '✅' : '❌'}
            </button>
            <span style="width:1px; align-self:stretch; background:#e5e7eb;"></span>
            <button class="btn-neutral-sm" onclick="closeManualEditModal(); openRenameModal(${data.id}, '${escapeForAttribute(data.title)}', null, false, {seriesId: ${data.id}, volumeId: null})" title="Renomme le dossier de la série au format standard configuré (Paramètres > Format)" aria-label="Renomme le dossier de la série au format standard configuré (Paramètres > Format)">${svgIcon('pencil')} Renommer dossier</button>
            <button class="btn-neutral-sm" onclick="closeManualEditModal(); openRenameModal(${data.id}, '${escapeForAttribute(data.title)}', null, true, {seriesId: ${data.id}, volumeId: null}, '${escapeForAttribute(oneshotRenameFileLabel)}')" title="Renomme tous les fichiers de tomes au format standard configuré (jamais le dossier)" aria-label="Renomme tous les fichiers de tomes au format standard configuré (jamais le dossier)">${svgIcon('pencil')} Renommer tomes</button>
        </div>
    `;

    modal.innerHTML = `
        <div class="modal-content rename-modal-content manual-edit-modal-content">
            <span class="close-modal" onclick="closeManualEditModal()">×</span>
            <div class="rename-modal-header">
                <h2>📝 Éditer manuellement</h2>
                <p class="rename-modal-subtitle">
                    Série: <strong>${escapeHtml(data.title)}</strong>
                    <button class="btn-neutral-sm" id="manual-series-load-bd-btn" data-url="${escapeHtml(bd.url || '')}" onclick="loadBedethequeIntoSeriesForm(this)" style="margin-left:8px;" ${bd.url ? '' : 'disabled title="Matchez d\'abord la série sur Bédéthèque (bouton ci-dessus)"'}>
                        <img src="${bdLogo}" alt="" style="width:14px;height:14px;">Métadonnées
                    </button>
                </p>
                ${data.path ? `<code class="manual-edit-path">${escapeHtml(data.path)}</code>` : ''}
            </div>

            <div class="rename-modal-body">
                ${topActionsHtml}
                <div class="rename-section">
                    <h3>Série</h3>
                    <div class="manual-edit-field-row">
                        <label style="flex:2;">Titre <input type="text" id="manual-series-title" value="${escapeHtml(data.title || '')}"></label>
                    </div>
                    <div class="manual-edit-field-row">
                        <label>Genre <input type="text" id="manual-series-genre" value="${escapeHtml(effectiveGenre)}"></label>
                        <label>Statut <input type="text" id="manual-series-status" value="${escapeHtml(effectiveStatus)}"></label>
                    </div>
                    <div class="manual-edit-field-row manual-edit-field-row-author">
                        <label>Auteur(s) <input type="text" id="manual-series-author" value="${escapeHtml(effectiveAuthor)}"></label>
                        <label>Année début <input type="text" inputmode="numeric" id="manual-series-year-start" value="${escapeHtml(effectiveYearStart)}"></label>
                        <label>Année fin <input type="text" inputmode="numeric" id="manual-series-year-end" value="${escapeHtml(effectiveYearEnd)}"></label>
                    </div>
                    <label class="manual-edit-field-block">Résumé <textarea id="manual-series-summary" rows="6">${escapeHtml(effectiveSummary)}</textarea></label>
                    ${manualUniverseFieldHtml}
                    <div class="manual-edit-actions-row">
                        <button class="btn" onclick="saveManualSeriesMetadata(${data.id}, this)">${svgIcon('save')} Enregistrer la série</button>
                        <span class="manual-edit-save-feedback" id="manual-series-feedback"></span>
                    </div>
                </div>

                <div class="rename-section">
                    <h3>Tomes (${data.volumes.length})</h3>
                    <div class="manual-edit-volumes-list">
                        ${volumesHtml || '<p class="help-text">Aucun tome.</p>'}
                    </div>
                </div>
            </div>
        </div>
    `;
}

// Vue "un seul tome" (voir le bouton "📝 Éditer ce tome" du menu ⚙️ par tome): pas de
// champs série ici, seulement ce tome - éditer un tome précis n'a pas besoin d'exposer
// les réglages de toute la série au passage (voir demande utilisateur). Un lien "Voir
// toute la série" reste disponible pour rebasculer sur la vue complète si besoin.
function renderManualEditModalSingleVolume(data, focusVolumeId) {
    const modal = document.getElementById('manual-edit-modal');
    const v = data.volumes.find(vol => vol.id === focusVolumeId);

    if (!v) {
        modal.innerHTML = `<div class="modal-content"><span class="close-modal" onclick="closeManualEditModal()">×</span><div class="no-data"><p>❌ Tome introuvable.</p></div></div>`;
        return;
    }

    const label = volumeNumberLabel(v, data.is_oneshot);
    const rawLabel = `${label}${_volumeTitleSuffix((v.comicinfo || {}).title, data.title)}`;

    // "Suivant" du parcours "Éditer" groupé (voir bulkEditSelectedVolumes/
    // startBulkEditQueue tout en haut de ce fichier) - uniquement affiché quand cette
    // ouverture fait partie d'une telle file, jamais pour une édition d'un seul tome.
    const bulkNextHtml = _bulkEditQueue.length > 0
        ? `<button class="btn-neutral-sm" onclick="bulkEditNext()" style="margin-bottom:12px; float:right;">Suivant (${_bulkEditQueue.length} restant${_bulkEditQueue.length > 1 ? 's' : ''}) →</button>`
        : '';

    modal.innerHTML = `
        <div class="modal-content rename-modal-content manual-edit-modal-content">
            <span class="close-modal" onclick="closeManualEditModal()">×</span>
            <div class="rename-modal-header">
                ${bulkNextHtml}
                <button class="btn-neutral-sm" onclick="openManualEditModal(${data.id})" style="margin-bottom:12px;">← Voir toute la série</button>
                <h2>📝 Éditer ${label}</h2>
                <p class="rename-modal-subtitle">Série: <strong>${escapeHtml(data.title)}</strong></p>
                ${v.filename ? `<code class="manual-edit-path">${escapeHtml(v.filename)}</code>` : ''}
            </div>

            <div class="rename-modal-body">
                <div class="rename-section">
                    ${buildManualEditVolumeFieldsHtml(v, data.id, data.title, rawLabel)}
                </div>
            </div>
        </div>
    `;
}

function toggleManualEditVolume(volumeId) {
    const fields = document.getElementById(`manual-edit-volume-fields-${volumeId}`);
    const toggle = document.getElementById(`manual-edit-volume-toggle-${volumeId}`);
    const expanded = fields.style.display !== 'none';
    fields.style.display = expanded ? 'none' : 'block';
    toggle.textContent = expanded ? '▸' : '▾';
}

// Remplit les champs SÉRIE du formulaire avec les valeurs actuelles de Bédéthèque
// (résumé/genre/statut/auteur/année), sans rien enregistrer - juste GET /bedetheque/info
// sur l'URL déjà matchée (voir data-url posé sur ce bouton), pour partir de données
// fraîches plutôt que de celles chargées à l'ouverture de la modale (qui peuvent dater
// si la série vient d'être rematchée). L'utilisateur ajuste puis clique "Enregistrer
// la série" séparément.
async function loadBedethequeIntoSeriesForm(buttonEl) {
    const button = buttonEl;
    const url = button.dataset.url;
    if (!url) return;

    const originalHtml = button.innerHTML;
    button.disabled = true;
    button.innerHTML = '⏳ Chargement...';

    try {
        const response = await fetch(`/api/bedetheque/info?url=${encodeURIComponent(url)}`);
        const data = await response.json();

        if (!data.success) {
            alert('❌ ' + (data.error || 'Erreur inconnue'));
            return;
        }

        const info = data.info;
        document.getElementById('manual-series-genre').value = info.genre || '';
        document.getElementById('manual-series-status').value = info.status || '';
        document.getElementById('manual-series-author').value = [info.scenaristes, info.dessinateurs].filter(Boolean).join(', ');
        document.getElementById('manual-series-year-start').value = info.year_start || '';
        document.getElementById('manual-series-year-end').value = info.year_end || '';
        document.getElementById('manual-series-summary').value = info.description || '';
    } catch (error) {
        alert('❌ Erreur de connexion: ' + error.message);
    } finally {
        button.disabled = false;
        button.innerHTML = originalHtml;
    }
}

// Même principe pour un tome précis: GET /bedetheque/volume-preview/<id> (lecture seule,
// n'écrit rien - voir preview_volume_bedetheque_metadata côté Flask) puis remplit les
// champs de CE tome sans les enregistrer.
// Date de parution du formulaire d'édition: JJ/MM/AAAA, MM/AAAA ou AAAA selon ce qui est
// connu (balises ComicInfo Year/Month/Day) - un simple champ « Année » perdait le mois et
// le jour à chaque enregistrement.
function _manualVolumeDateValue(year, month, day) {
    if (!year) return '';
    const pad = n => String(parseInt(n, 10)).padStart(2, '0');
    if (!parseInt(month, 10)) return String(year);
    return parseInt(day, 10) ? `${pad(day)}/${pad(month)}/${year}` : `${pad(month)}/${year}`;
}

// Calendrier du champ Parution: un <input type="date"> caché, ouvert sur la date déjà saisie
// (ou le 1er du mois / 1er janvier pour une date partielle). Le champ texte reste la source:
// on peut toujours y taper MM/AAAA ou AAAA quand le jour n'est pas connu.
function openManualVolumeDatePicker(volumeId) {
    const text = document.getElementById(`manual-vol-date-${volumeId}`).value.trim();
    const picker = document.getElementById(`manual-vol-date-picker-${volumeId}`);
    const m = text.match(/^(?:(\d{1,2})\/)?(?:(\d{1,2})\/)?(\d{4})$/);
    let iso = '';
    if (m) {
        const [day, month] = m[2] ? [m[1], m[2]] : [null, m[1]];
        const pad = n => String(parseInt(n, 10) || 1).padStart(2, '0');
        iso = `${m[3]}-${pad(month)}-${pad(day)}`;
    }
    picker.value = iso;
    if (typeof picker.showPicker === 'function') {
        try { picker.showPicker(); return; } catch (e) { /* navigateur sans showPicker: focus */ }
    }
    picker.focus();
    picker.click();
}

function applyManualVolumeDatePicker(volumeId) {
    const iso = document.getElementById(`manual-vol-date-picker-${volumeId}`).value;
    if (!iso) return;
    const [year, month, day] = iso.split('-');
    document.getElementById(`manual-vol-date-${volumeId}`).value = `${day}/${month}/${year}`;
}

async function loadBedethequeIntoVolumeForm(volumeId, buttonEl) {
    const button = buttonEl;
    const originalHtml = button.innerHTML;
    button.disabled = true;
    button.innerHTML = '⏳ Chargement...';

    try {
        const response = await fetch(`/api/bedetheque/volume-preview/${volumeId}`);
        const data = await response.json();

        if (!data.success) {
            alert('❌ ' + (data.error || 'Erreur inconnue'));
            return;
        }

        const f = data.fields;
        if ('Title' in f) document.getElementById(`manual-vol-title-${volumeId}`).value = f.Title || '';
        if ('Year' in f) document.getElementById(`manual-vol-date-${volumeId}`).value = _manualVolumeDateValue(f.Year, f.Month, f.Day);
        if ('Writer' in f) document.getElementById(`manual-vol-writer-${volumeId}`).value = f.Writer || '';
        if ('Penciller' in f) document.getElementById(`manual-vol-penciller-${volumeId}`).value = f.Penciller || '';
        if ('Colorist' in f) document.getElementById(`manual-vol-colorist-${volumeId}`).value = f.Colorist || '';
        if ('Publisher' in f) document.getElementById(`manual-vol-publisher-${volumeId}`).value = f.Publisher || '';
        if ('Genre' in f) document.getElementById(`manual-vol-genre-${volumeId}`).value = f.Genre || '';
        if ('Summary' in f) document.getElementById(`manual-vol-summary-${volumeId}`).value = f.Summary || '';
    } catch (error) {
        alert('❌ Erreur de connexion: ' + error.message);
    } finally {
        button.disabled = false;
        button.innerHTML = originalHtml;
    }
}

// Lit les champs de la section "Série" de la modale "Éditer manuellement" et construit
// le body PUT /api/series/<id>/manual-metadata. Univers séparé des autres champs
// (isolé pour être testable indépendamment, voir tests/test_manual_universe_ui.py):
// select vide ("Aucun univers") -> null explicite (retire l'appartenance), jamais omis
// (voir buildManualUniverseFieldHtml pourquoi ce champ n'a pas d'état "inchangé").
function buildManualSeriesMetadataBody() {
    const universeSelect = document.getElementById('manual-series-universe');
    const universeValue = universeSelect ? universeSelect.value : '';
    return {
        title: document.getElementById('manual-series-title').value,
        summary: document.getElementById('manual-series-summary').value,
        genre: document.getElementById('manual-series-genre').value,
        status: document.getElementById('manual-series-status').value,
        author: document.getElementById('manual-series-author').value,
        year_start: document.getElementById('manual-series-year-start').value,
        year_end: document.getElementById('manual-series-year-end').value,
        universe_id: universeValue ? parseInt(universeValue, 10) : null,
    };
}

async function saveManualSeriesMetadata(seriesId, buttonEl) {
    const button = buttonEl;
    // innerHTML (pas textContent): le bouton contient une icône SVG inline (voir
    // svgIcon), dont le texte serait perdu si on capturait/restaurait via textContent
    // (les <svg> n'ont pas de noeud texte)
    const originalHtml = button.innerHTML;
    button.disabled = true;
    button.textContent = '⏳ Enregistrement...';
    const feedback = document.getElementById('manual-series-feedback');
    feedback.textContent = '';

    const body = buildManualSeriesMetadataBody();

    try {
        const response = await fetch(`/api/series/${seriesId}/manual-metadata`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body)
        });
        const data = await response.json();

        if (data.success) {
            feedback.textContent = '✅ Enregistré';
            await renderSeriesDetail(seriesId);
            // Petit délai pour laisser voir le "✅ Enregistré" avant la fermeture
            // automatique (voir aussi saveManualVolumeMetadata) plutôt que de fermer
            // instantanément sans retour visuel
            setTimeout(closeManualEditModal, 700);
        } else {
            feedback.innerHTML = `<span style="color:#dc2626;">❌ ${escapeHtml(data.error || 'Erreur inconnue')}</span>`;
        }
    } catch (error) {
        feedback.innerHTML = `<span style="color:#dc2626;">❌ Erreur de connexion: ${escapeHtml(error.message)}</span>`;
    } finally {
        button.disabled = false;
        button.innerHTML = originalHtml;
    }
}

async function saveManualVolumeMetadata(volumeId, buttonEl) {
    const button = buttonEl;
    // innerHTML (pas textContent): voir commentaire équivalent dans
    // saveManualSeriesMetadata ci-dessus
    const originalHtml = button.innerHTML;
    button.disabled = true;
    button.textContent = '⏳ Enregistrement...';
    const feedback = document.getElementById(`manual-vol-feedback-${volumeId}`);
    feedback.textContent = '';

    const body = {
        title: document.getElementById(`manual-vol-title-${volumeId}`).value,
        summary: document.getElementById(`manual-vol-summary-${volumeId}`).value,
        writer: document.getElementById(`manual-vol-writer-${volumeId}`).value,
        penciller: document.getElementById(`manual-vol-penciller-${volumeId}`).value,
        colorist: document.getElementById(`manual-vol-colorist-${volumeId}`).value,
        publisher: document.getElementById(`manual-vol-publisher-${volumeId}`).value,
        genre: document.getElementById(`manual-vol-genre-${volumeId}`).value,
        date: document.getElementById(`manual-vol-date-${volumeId}`).value,
        resolution: document.getElementById(`manual-vol-resolution-${volumeId}`).value,
        release_group: document.getElementById(`manual-vol-release-group-${volumeId}`).value,
    };

    try {
        // Le sélecteur type/numéro fait partie de cette même fiche. Auparavant, le bouton
        // principal « Enregistrer ce tome » ignorait silencieusement sa valeur: il fallait
        // deviner qu'un second bouton « Changer le numéro » devait être cliqué séparément.
        // Appliquer d'abord la renumérotation éventuelle, puis les métadonnées saisies.
        const renumberSlotEl = document.getElementById(`manual-vol-renumber-slot-${volumeId}`);
        let renumberDuplicateFilename = renumberSlotEl?.dataset.appliedDuplicateFilename || null;
        if (renumberSlotEl && !renumberSlotEl.value.startsWith('current:')) {
            const { type: renumberType, number: renumberNumber, bis_suffix: renumberBis } = _readManualVolRenumber(volumeId);
            const renumberKey = `${renumberType}:${renumberNumber ?? ''}:${renumberBis || ''}`;
            // Une renumérotation peut réussir puis l'écriture ComicInfo échouer. Garder
            // cette réussite dans la modale afin qu'un clic Réessayer ne renvoie pas la
            // même mutation (que le backend rejetterait comme « déjà ce numéro »).
            if (renumberSlotEl.dataset.appliedRenumberKey !== renumberKey) {
                const renumberResponse = await fetch(`/api/volumes/${volumeId}/renumber`, {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ type: renumberType, number: renumberNumber, bis_suffix: renumberBis })
                });
                const renumberData = await renumberResponse.json();
                if (!renumberData.success) {
                    feedback.innerHTML = `<span style="color:#dc2626;">❌ ${escapeHtml(renumberData.error || 'Erreur de changement de type')}</span>`;
                    return;
                }
                renumberSlotEl.dataset.appliedRenumberKey = renumberKey;
                renumberDuplicateFilename = renumberData.duplicate_filename || null;
                renumberSlotEl.dataset.appliedDuplicateFilename = renumberDuplicateFilename || '';
            }
        }

        const response = await fetch(`/api/volumes/${volumeId}/manual-metadata`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body)
        });
        const data = await response.json();

        if (data.success) {
            if (renumberDuplicateFilename) {
                feedback.innerHTML = `✅ Enregistré - ⚠️ « ${escapeHtml(renumberDuplicateFilename)} » a aussi ce numéro, supprimez celui qui est en trop`;
            } else {
                feedback.textContent = data.filename ? `✅ Enregistré - renommé en « ${data.filename} »` : '✅ Enregistré';
            }
            if (currentSeriesDetail) await renderSeriesDetail(currentSeriesDetail.id);
            // L'avertissement de doublon exige une action manuelle: le laisser visible
            // plus longtemps que le simple accusé de sauvegarde.
            setTimeout(closeManualEditModal, renumberDuplicateFilename ? 2500 : 700);
        } else {
            feedback.innerHTML = `<span style="color:#dc2626;">❌ ${escapeHtml(data.error || 'Erreur inconnue')}</span>`;
        }
    } catch (error) {
        feedback.innerHTML = `<span style="color:#dc2626;">❌ Erreur de connexion: ${escapeHtml(error.message)}</span>`;
    } finally {
        button.disabled = false;
        button.innerHTML = originalHtml;
    }
}

// Supprime définitivement un tome (fichier + fiche, voir DELETE /api/volumes/<id> côté
// Flask) - un tome "placeholder" (voir buildManualEditVolumeFieldsHtml) n'a pas de
// fichier à supprimer, seule sa ligne part. Ferme la modale d'édition et rafraîchit la
// fiche série ensuite (le tome supprimé ne doit plus y apparaître) ainsi que la grille
// bibliothèque si elle est chargée (même pattern que toggleOneshot).
// "quand je delete un volume ca retire le fichier... pas retiré la fiche du volume. tu
// peux retirer la fiche du volume quand je ne le possède pas" - un tome possédé perd son
// fichier mais reste suivi comme manquant (voir delete_volume côté Flask, réduit à un
// placeholder plutôt que retiré) ; un placeholder déjà vide, lui, voit sa fiche
// réellement retirée - message de confirmation différent selon le cas.
async function deleteVolume(volumeId, seriesId, label, isPlaceholder = false) {
    const confirmMessage = isPlaceholder
        ? `Retirer "${label}" de la liste de suivi ?`
        : `Supprimer le fichier de "${label}" ?\n\nLe tome restera suivi comme manquant (sa fiche n'est pas retirée).`;
    if (!confirm(confirmMessage)) return;

    try {
        const response = await fetch(`/api/volumes/${volumeId}`, { method: 'DELETE' });
        const data = await response.json();

        if (!data.success) {
            alert('❌ Erreur: ' + (data.error || 'Erreur inconnue'));
            return;
        }

        closeManualEditModal();
        if (currentSeriesDetail && currentSeriesDetail.id === seriesId) {
            await renderSeriesDetail(seriesId);
        }
        setTimeout(() => {
            if (typeof loadLibraryData === 'function') {
                loadLibraryData();
            }
        }, 500);
    } catch (error) {
        alert('❌ Erreur de connexion: ' + error.message);
    }
}

// ===== FICHIERS EBDZ D'UNE SÉRIE MATCHÉE =====
// Liste des fichiers ed2k trouvés sur le thread EBDZ matché à la série, affichée dans la
// modale ouverte en cliquant sur le badge ratio possédé/EBDZ (📊 x/y)
async function openEbdzFilesModal(seriesId, threadId) {
    const modal = document.getElementById('ebdz-files-modal');
    const body = document.getElementById('ebdz-files-modal-body');
    modal.classList.add('active');
    modal.dataset.seriesId = seriesId;

    body.innerHTML = `
        <h2 class="modal-title modal-title-with-logo" style="margin-bottom: 15px;"><img src="/static/img/ebdz-logo.png" alt="" class="modal-title-logo"> Fichiers trouvés sur EBDZ</h2>
        <div id="ebdz-files-results"><div class="loading"><div class="spinner"></div></div></div>
    `;

    // Récupère les tomes manquants déjà calculés pour cette série (comparaison
    // possédés/EBDZ), pour surligner dans le tableau les fichiers non possédés
    let missingVolumes = [];
    try {
        const seriesResponse = await fetch(`/api/series/${seriesId}`);
        const seriesData = await seriesResponse.json();
        missingVolumes = seriesData.ebdz?.missing_volumes || [];
    } catch (error) {
        // Best-effort: en cas d'échec, le tableau s'affiche simplement sans surlignage
    }

    await loadEbdzThreadFiles(threadId, missingVolumes);
}

function closeEbdzFilesModal() {
    document.getElementById('ebdz-files-modal').classList.remove('active');
}

async function openBedethequeReviewsModal(volumeId) {
    const modal = document.getElementById('bedetheque-reviews-modal');
    const body = document.getElementById('bedetheque-reviews-modal-body');
    modal.classList.add('active');
    body.innerHTML = `
        <h2 class="modal-title" style="margin-bottom: 15px;">⭐ Avis des lecteurs (Bédéthèque)</h2>
        <div id="bedetheque-reviews-results"><div class="loading"><div class="spinner"></div></div></div>
    `;

    try {
        const response = await fetch(`/api/bedetheque/reviews/volume/${volumeId}`);
        const data = await response.json();
        const resultsEl = document.getElementById('bedetheque-reviews-results');
        if (!resultsEl) return; // modale refermée entre-temps

        if (!data.success) {
            resultsEl.innerHTML = `<div class="no-data"><p>😕 ${escapeHtml(data.error || 'Avis introuvables')}</p></div>`;
            return;
        }
        if (!data.reviews || data.reviews.length === 0) {
            resultsEl.innerHTML = `
                <div class="no-data"><p>Aucun avis publié pour ce tome.</p></div>
                <p style="text-align: center;"><a href="${escapeHtml(data.album_url)}" target="_blank" rel="noopener">Voir la page sur Bédéthèque ↗</a></p>
            `;
            return;
        }

        const reviewsHtml = data.reviews.map(r => `
            <div style="border-bottom: 1px solid #e5e7eb; padding: 12px 0;">
                <div style="display: flex; justify-content: space-between; align-items: baseline; gap: 10px;">
                    <strong>${escapeHtml(r.author || 'Anonyme')}</strong>
                    <span style="color: #6b7280; font-size: 0.85em; white-space: nowrap;">
                        ${r.rating != null ? `${'★'.repeat(r.rating)}${'☆'.repeat(5 - r.rating)} • ` : ''}${r.date ? escapeHtml(r.date) : ''}
                    </span>
                </div>
                <p style="white-space: pre-wrap; margin: 6px 0 0;">${escapeHtml(r.text || '')}</p>
            </div>
        `).join('');

        resultsEl.innerHTML = `
            <div style="max-height: 60vh; overflow-y: auto;">${reviewsHtml}</div>
            <p style="text-align: center; margin-top: 12px;"><a href="${escapeHtml(data.album_url)}" target="_blank" rel="noopener">Voir la page sur Bédéthèque ↗</a></p>
        `;
    } catch (error) {
        const resultsEl = document.getElementById('bedetheque-reviews-results');
        if (resultsEl) resultsEl.innerHTML = `<div class="no-data"><p>😕 Erreur lors du chargement des avis</p></div>`;
    }
}

function closeBedethequeReviewsModal() {
    document.getElementById('bedetheque-reviews-modal').classList.remove('active');
}

// Construit le libellé de la colonne "Volume" à partir des champs parsés côté serveur
// (voir LibraryScanner.parse_filename): numéro de tome si trouvé, sinon tag intégrale/HS/épisode
// (avec son propre numéro s'il existe pour HS/INT/épisode), sinon "?" si rien n'a pu être déterminé
function buildEbdzVolumeLabel(f) {
    const volume = f.volume || f.parsed_volume;
    if (volume) return String(volume);
    if (f.is_integral) return f.integral_number ? `📦 INT ${f.integral_number}` : '📦 INT';
    if (f.is_hs) return f.hs_number ? `✨ HS ${f.hs_number}` : '✨ HS';
    if (f.is_episode) return f.episode_number ? `🎬 Ép ${f.episode_number}` : '🎬 Ép';
    return '?';
}

// Récupère tous les fichiers ed2k scrapés pour ce thread EBDZ (pas de filtre "volume":
// on veut la liste complète) et les affiche sous forme de tableau (une ligne par fichier,
// une colonne par métadonnée parsée) pour une lecture rapide, avec un bouton pour ajouter
// chaque fichier à eMule
async function loadEbdzThreadFiles(threadId, missingVolumes) {
    const resultsEl = document.getElementById('ebdz-files-results');
    // This modal is opened from a known series. Persist that identity when adding
    // its EBDZ file, rather than relying on filename matching after download.
    const seriesId = Number(document.getElementById('ebdz-files-modal')?.dataset.seriesId) || null;
    resultsEl.innerHTML = '<div class="loading"><div class="spinner"></div></div>';
    const missingSet = new Set(missingVolumes || []);

    try {
        const response = await fetch(`/api/search?thread_id=${encodeURIComponent(threadId)}`);
        const data = await response.json();
        const files = (data.results || []).slice().sort(
            (a, b) => (a.volume || a.parsed_volume || 0) - (b.volume || b.parsed_volume || 0)
        );

        if (files.length === 0) {
            resultsEl.innerHTML = `<div class="no-data"><p>😕 Aucun fichier trouvé sur EBDZ pour ce thread</p></div>`;
            return;
        }

        const rowsHtml = files.map(f => {
            const decodedFilename = decodeFilename(f.filename);
            const volume = f.volume || f.parsed_volume;
            // Values injected into the inline handler must be literal primitives:
            // an inline onclick runs in window scope, not this map callback's scope.
            const volumeForAdd = Number.isFinite(Number(volume)) ? Number(volume) : null;
            const isMissing = volume && missingSet.has(volume);
            const rowStyle = isMissing
                ? 'border-bottom: 1px solid var(--color-border);'
                : 'border-bottom: 1px solid var(--color-border);';
            // Fichier retiré du sujet (relecture du sujet) : gardé dans la liste, grisé, sans bouton.
            const removed = !!f.removed_at;
            const removedDate = removed ? new Date(String(f.removed_at).replace(' ', 'T') + 'Z').toLocaleDateString('fr-FR') : '';
            const removedStyle = removed ? ' opacity: 0.55;' : '';
            const removedNote = removed
                ? `<div style="font-size: 0.85em; color: #c0392b;">Retiré du sujet le ${escapeHtml(removedDate)}</div>` : '';
            return `
                <tr class="${isMissing && !removed ? 'ebdz-modal-missing-row' : ''}" style="${rowStyle}${removedStyle}">
                    <td class="${isMissing ? 'ebdz-modal-missing-cell' : ''}" style="padding: 8px; text-align: center; white-space: nowrap; ${isMissing ? 'font-weight: 600;' : ''}">${escapeHtml(buildEbdzVolumeLabel(f))}${isMissing ? ' ❌' : ''}</td>
                    <td style="padding: 8px; word-break: break-word;${removed ? ' text-decoration: line-through;' : ''}">${escapeHtml(decodedFilename)}${removedNote}</td>
                    <td style="padding: 8px; white-space: nowrap;">${f.resolution ? escapeHtml(f.resolution) : '-'}</td>
                    <td style="padding: 8px; white-space: nowrap;">${f.year || '-'}</td>
                    <td style="padding: 8px; white-space: nowrap;">${f.format ? escapeHtml(f.format.toUpperCase()) : '-'}</td>
                    <td style="padding: 8px; white-space: nowrap;">${formatBytes(parseInt(f.filesize, 10) || 0)}</td>
                    <td style="padding: 8px; white-space: nowrap; text-align: center;">
                        ${removed ? '<span style="font-size: 0.85em;">Retiré</span>' : `<button class="btn" onclick="addToEmule('${escapeForAttribute(f.link)}', this, '${escapeForAttribute(decodedFilename)}', ${seriesId ?? 'null'}, null, ${volumeForAdd ?? 'null'})">${svgIcon('plus')} Ajouter</button>`}
                    </td>
                </tr>
            `;
        }).join('');

        resultsEl.innerHTML = `
            ${missingSet.size > 0 ? `<p class="ebdz-modal-missing-hint" style="margin: 0 0 10px 0; font-size: 0.9em;">🟡 Surligné = tome absent de votre collection</p>` : ''}
            <div style="overflow-x: auto;">
                <table style="width: 100%; border-collapse: collapse; font-size: 14px;">
                    <thead>
                        <tr class="ebdz-modal-header-row">
                            <th style="padding: 8px; text-align: center; font-weight: 600;">Vol.</th>
                            <th style="padding: 8px; text-align: left; font-weight: 600;">Fichier</th>
                            <th style="padding: 8px; text-align: left; font-weight: 600;">Résolution</th>
                            <th style="padding: 8px; text-align: left; font-weight: 600;">Année</th>
                            <th style="padding: 8px; text-align: left; font-weight: 600;">Format</th>
                            <th style="padding: 8px; text-align: left; font-weight: 600;">Taille</th>
                            <th style="padding: 8px; text-align: center; font-weight: 600;">Action</th>
                        </tr>
                    </thead>
                    <tbody>${rowsHtml}</tbody>
                </table>
            </div>
        `;
    } catch (error) {
        resultsEl.innerHTML = `<div class="no-data"><p>❌ ${escapeHtml(error.message)}</p></div>`;
    }
}

// ===== KOMGA =====
const KOMGA_STATUS_LABELS = { ONGOING: 'En cours', ENDED: 'Terminée', ABANDONED: 'Abandonnée', HIATUS: 'En pause' };

// Bouton Komga de la toolbar: même principe que buildEbdzToolbarButtonHtml (lien direct
// si matché, sinon déclenche une tentative de matching automatique)
function buildKomgaToolbarButtonHtml(seriesId, komgaUrl) {
    if (komgaUrl) {
        // Icône seule, pas de libellé: le lien "Ouvrir sur Komga" en toutes lettres
        // existe déjà dans le bloc "🔗 Liens" du header - doublon ici, mais l'icône reste
        // un repère visuel rapide (matché/pas matché) dans ce menu Métadonnées
        return `
            <a class="toolbar-btn toolbar-btn-icon-only" href="${escapeHtml(komgaUrl)}" target="_blank" rel="noopener" data-tooltip="Ouvrir sur Komga">
                <img src="/static/img/komga-logo.svg" alt="Komga" class="toolbar-btn-logo">
            </a>
        `;
    }
    return `
        <button class="toolbar-btn" onclick="checkKomgaMetadata(${seriesId}, 'modal')" data-tooltip="Matcher">
            <img src="/static/img/komga-logo.svg" alt="" class="toolbar-btn-logo"><span class="toolbar-btn-label">Komga</span>
        </button>
    `;
}

// Reconstruit le bouton Komga de la toolbar après un match/unmatch
function refreshKomgaToolbarButton(seriesId, komgaUrl) {
    const groupEl = document.getElementById(`komga-toolbar-group-${seriesId}`);
    if (!groupEl) return;
    const btnEl = groupEl.querySelector('.toolbar-btn');
    if (btnEl) btnEl.outerHTML = buildKomgaToolbarButtonHtml(seriesId, komgaUrl).trim();
}

// Construit le HTML du statut de matching Komga (icône matché/non matché + actions) -
// plus de rendu de métadonnées Komga (tomes/statut/auteurs), Bédéthèque est la seule
// source de métadonnées descriptives de l'appli
function buildKomgaStatusHtml({ seriesId, context, matchStatus, matchedTitle, komgaUrl, komgaStatus, totalVolumes, authors, localCoverPath, localSummary }) {
    if (matchStatus === 'unmatched') {
        return `
            <span class="badge badge-warning" title="Aucun match Komga non-ambigu trouvé automatiquement">❌</span>
            <span class="toolbar-status-actions">
                <button class="btn" onclick="checkKomgaMetadata(${seriesId}, '${context}')" style="padding: 4px 8px; font-size: 0.75em;" title="Réessayer un matching automatique" aria-label="Réessayer un matching automatique">${svgIcon('refresh-cw')}</button>
                <button class="btn" onclick="openKomgaMatchModal(${seriesId}, '${context}')" style="padding: 4px 8px; font-size: 0.75em; background: #06b6d4;" title="Matcher manuellement sur Komga" aria-label="Matcher manuellement sur Komga">${svgIcon('search')}</button>
            </span>
        `;
    }

    if (!matchStatus) {
        return '';
    }

    if (context === 'modal') {
        // Contrôle discret: pas d'infos Komga (tomes/statut/auteurs/résumé/couverture)
        // affichées ici, seulement le statut de matching et les actions pour le gérer
        // (la couverture/résumé locaux sont déjà affichés en haut de la page). Le bouton
        // Komga de la toolbar est maintenant le lien direct: le rafraîchissement du
        // matching se fait ici, dans les actions au survol
        return `
            <span class="badge badge-success" title="${matchedTitle ? escapeHtml(matchedTitle) : 'Série matchée sur Komga'}">✅</span>
            <span class="toolbar-status-actions">
                <button class="btn" onclick="checkKomgaMetadata(${seriesId}, '${context}')" style="padding: 4px 8px; font-size: 0.75em;" title="Rafraîchir les métadonnées Komga" aria-label="Rafraîchir les métadonnées Komga">${svgIcon('refresh-cw')}</button>
                <button class="btn" onclick="openKomgaMatchModal(${seriesId}, '${context}')" style="padding: 4px 8px; font-size: 0.75em;" title="Changer le match Komga" aria-label="Changer le match Komga">${svgIcon('pencil')}</button>
                <button class="btn" onclick="unmatchKomgaSeries(${seriesId}, '${context}')" style="padding: 4px 8px; font-size: 0.75em; background: #ef4444;" title="Retirer le match Komga" aria-label="Retirer le match Komga">${svgIcon('ban')}</button>
            </span>
        `;
    }

    // context 'card': plus de rendu détaillé ici - le conteneur cible
    // (komga-status-card-*, voir buildHiddenStatusAnchorsHtml) est en permanence
    // display:none, ce HTML n'est donc jamais vu par personne.
    return '';
}

// Récupère les métadonnées Komga d'une série (match direct si déjà matchée, sinon
// tentative d'auto-match par titre), persiste le résultat et affiche le statut
async function checkKomgaMetadata(seriesId, context) {
    const containerId = context === 'modal' ? `komga-status-modal-${seriesId}` : `komga-status-card-${seriesId}`;
    const container = document.getElementById(containerId);
    if (!container) return;

    container.innerHTML = '<span class="badge">⏳ Récupération Komga...</span>';

    try {
        const response = await fetch(`/api/series/${seriesId}/komga-enrich`, { method: 'POST' });
        const data = await response.json();

        if (!data.success) {
            container.innerHTML = `<span class="badge badge-warning">❌ ${escapeHtml(data.error || 'Erreur inconnue')}</span>`;
            return;
        }

        container.innerHTML = buildKomgaStatusHtml({
            seriesId, context, matchStatus: data.match_status, matchedTitle: data.matched_title,
            komgaUrl: data.komga_url
        });
        if (context === 'modal') refreshKomgaToolbarButton(seriesId, data.komga_url);

        updateCachedKomgaStatus(seriesId, data);
    } catch (error) {
        container.innerHTML = `<span class="badge badge-warning">❌ ${escapeHtml(error.message)}</span>`;
    }
}

// Met à jour le cache local seriesData avec le dernier statut Komga connu pour une série
function updateCachedKomgaStatus(seriesId, data) {
    const cached = seriesData.find(item => item.id === seriesId);
    if (!cached) return;
    cached.komga_match_status = data.match_status ?? null;
    cached.komga_matched_title = data.matched_title ?? null;
    cached.komga_series_id = data.komga_series_id ?? null;
    cached.komga_url = data.komga_url ?? null;
    cached.komga_cover_path = data.komga_cover_path ?? null;
    refreshSeriesItem(seriesId);
}

// Ouvre la modale de matching manuel Komga pour une série, pré-remplie avec son titre
async function openKomgaMatchModal(seriesId, context, returnToEdit = null) {
    const s = resolveSeriesForModal(seriesId);
    const modal = document.getElementById('komga-match-modal');
    const body = document.getElementById('komga-match-modal-body');
    modal.classList.add('active');
    modal.dataset.seriesId = seriesId;
    modal.dataset.context = context;
    matchModalReturnToEdit = returnToEdit;

    body.innerHTML = buildMatchModalBodyHtml({
        logoSrc: '/static/img/komga-logo.svg',
        title: 'Matcher manuellement sur Komga',
        queryId: 'komga-match-query',
        queryPlaceholder: 'Titre à rechercher sur Komga, ou URL directe de la fiche série...',
        prefillValue: s ? s.title : '',
        resultsId: 'komga-match-results',
        searchOnclick: `searchKomgaMatchCandidates(${seriesId})`,
        autoSearch: true,
        backButtonHtml: _matchModalBackButtonHtml(),
    });

    wireMatchModalEnterKeys('komga-match-query', () => searchKomgaMatchCandidates(seriesId));
    initClearableSearchInputs(body);

    await searchKomgaMatchCandidates(seriesId);
}

function closeKomgaMatchModal() {
    document.getElementById('komga-match-modal').classList.remove('active');
    matchModalReturnToEdit = null;
}

// Recherche des séries Komga candidates pour la série en cours de matching et les affiche.
// Un seul champ pour titre ET URL directe ("je n'ai besoin que d'une seule entrée (nom et
// URL)") - même principe que searchEbdzMatchCandidates ci-dessus (et que le champ
// Bédéthèque, qui n'a jamais eu de second champ séparé): si la saisie ressemble à une
// URL, on confirme directement le match plutôt que de la chercher comme un titre
// (remplace l'ancien champ urlFallback + submitKomgaMatchUrl).
async function searchKomgaMatchCandidates(seriesId) {
    const resultsEl = document.getElementById('komga-match-results');
    const query = document.getElementById('komga-match-query').value.trim();

    if (/^https?:\/\//i.test(query)) {
        await confirmKomgaMatch(seriesId, { komga_url: query });
        return;
    }

    resultsEl.innerHTML = '<div class="loading"><div class="spinner"></div></div>';

    try {
        const params = query ? `?q=${encodeURIComponent(query)}` : '';
        const response = await fetch(`/api/series/${seriesId}/komga-candidates${params}`);
        const data = await response.json();

        if (!data.success) {
            resultsEl.innerHTML = matchModalErrorHtml(data.error || 'Erreur inconnue');
            return;
        }

        if (data.candidates.length === 0) {
            resultsEl.innerHTML = matchModalNoResultsHtml('Aucune série Komga trouvée pour cette recherche');
            return;
        }

        resultsEl.innerHTML = data.candidates.map(c => matchCandidateCardHtml(
            `selectKomgaCandidate(${seriesId}, '${c.komga_series_id}')`,
            c.title || '(sans titre)',
            `📖 ${c.total_volumes ?? '?'} ${pluralize(c.total_volumes, 'album')}${c.status ? ` • ${escapeHtml(KOMGA_STATUS_LABELS[c.status] || c.status)}` : ''}`
        )).join('');
    } catch (error) {
        resultsEl.innerHTML = matchModalErrorHtml(error.message);
    }
}

// Confirme le matching manuel d'une série avec une série Komga précise choisie par
// l'utilisateur dans les résultats de recherche
function selectKomgaCandidate(seriesId, komgaSeriesId) {
    return confirmKomgaMatch(seriesId, { komga_series_id: komgaSeriesId });
}

// Confirme le matching manuel d'une série avec une série Komga précise, identifiée soit
// par komga_series_id (candidat cliqué) soit par komga_url (URL collée, voir
// submitKomgaMatchUrl)
async function confirmKomgaMatch(seriesId, payload) {
    const modal = document.getElementById('komga-match-modal');
    const context = modal.dataset.context || 'card';

    try {
        const response = await fetch(`/api/series/${seriesId}/komga-match`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        const data = await response.json();

        if (!data.success) {
            alert('❌ Erreur: ' + (data.error || 'Erreur inconnue'));
            return;
        }

        closeKomgaMatchModal();
        updateCachedKomgaStatus(seriesId, data);

        // context 'modal' = fiche série (soit via son propre menu Métadonnées, soit via
        // les boutons Matcher de "Éditer manuellement") - rafraîchissement complet
        // plutôt qu'un patch ciblé du seul badge de statut (voir confirmEbdzMatch)
        if (context === 'modal') {
            await renderSeriesDetail(seriesId);
            return;
        }

        const container = document.getElementById(`komga-status-card-${seriesId}`);
        if (container) {
            container.innerHTML = buildKomgaStatusHtml({
                seriesId, context, matchStatus: data.match_status, matchedTitle: data.matched_title,
                komgaUrl: data.komga_url
            });
        }
    } catch (error) {
        alert('❌ Erreur de connexion: ' + error.message);
    }
}

// Retire le matching Komga d'une série (repasse en état "non matché")
async function unmatchKomgaSeries(seriesId, context) {
    if (!confirm('Retirer le match Komga de cette série ?')) return;

    try {
        const response = await fetch(`/api/series/${seriesId}/komga-unmatch`, { method: 'POST' });
        const data = await response.json();

        if (!data.success) {
            alert('❌ Erreur: ' + (data.error || 'Erreur inconnue'));
            return;
        }

        const containerId = context === 'modal' ? `komga-status-modal-${seriesId}` : `komga-status-card-${seriesId}`;
        const container = document.getElementById(containerId);
        if (container) {
            container.innerHTML = buildKomgaStatusHtml({ seriesId, context, matchStatus: 'unmatched' });
            if (context === 'modal') refreshKomgaToolbarButton(seriesId, null);
        }
        updateCachedKomgaStatus(seriesId, {
            match_status: 'unmatched', komga_series_id: null, komga_url: null,
            komga_cover_path: null, matched_title: null
        });
    } catch (error) {
        alert('❌ Erreur de connexion: ' + error.message);
    }
}

// Scoring/tri/rendu des lignes du tableau de résultats (detectResultFormat,
// detectResultResolution, compareSearchResults, buildSearchResultRowHtml,
// buildSearchResultsTableHtml) vivent maintenant dans static/js/search-results-table.js,
// partagé avec la page Recherche (search.js) qui affiche le même tableau - voir ce fichier
// pour l'implémentation, series-detail.html doit charger ce script avant celui-ci.

let _searchModalRetryContext = null;

function _searchModalManualRetry() {
    const input = document.getElementById('search-modal-manual-title');
    const customTitle = input.value.trim();
    if (!customTitle || !_searchModalRetryContext) return;
    const ctx = _searchModalRetryContext;
    searchMissingVolume(customTitle, ctx.volumeNumber, {
        seriesId: ctx.seriesId, isIntegral: ctx.isIntegral, isHs: ctx.isHs, isEpisode: ctx.isEpisode,
        currentVolumeId: ctx.volumeId
    });
}

function displaySearchResults(seriesTitle, volumeNumber, results, displayLabel, currentFile, prowlarrPending = false, seriesId = null, volumeId = null, searchOptions = {}) {
    const searchModalBody = document.getElementById('search-modal-body');
    _searchModalRetryContext = {
        volumeNumber, seriesId, volumeId,
        isIntegral: !!searchOptions.isIntegral, isHs: !!searchOptions.isHs, isEpisode: !!searchOptions.isEpisode
    };

    // Pas de .search-header ici volontairement (grosse bannière dégradée avec un h2 à
    // 1.8em) - juste un titre compact, pour rester cohérent avec l'objectif "tableau
    // synthétique" plutôt que de garder une grosse en-tête au-dessus d'un tableau serré
    //
    // prowlarrPending: EBDZ (base locale) répond quasi instantanément, Prowlarr
    // (recherche web) est plus lent - les résultats EBDZ s'affichent dès qu'ils arrivent
    // plutôt que d'attendre les deux sources (voir searchMissingVolume), ce indicateur
    // signale que Prowlarr est encore en train de charger et complètera la liste
    // "Formats de recherche" n'exclut plus aucun résultat, seulement un ordre de
    // préférence (voir search-results-table.js) - le compte affiché est donc le compte
    // brut, identique au nombre de lignes réellement affichées dans le tableau.
    const visibleCount = results.length;
    let html = `
        <div style="margin-bottom:12px; display:flex; align-items:flex-start; justify-content:space-between; gap:16px; flex-wrap:wrap;">
            <div>
                <h3 style="margin:0;">🔍 ${escapeHtml(seriesTitle)} - ${escapeHtml(displayLabel || `Volume ${volumeNumber}`)}</h3>
                <p style="color:#666; margin-top:4px; font-size:0.85em;">${visibleCount} ${pluralize(visibleCount, 'résultat')}${visibleCount > 0 ? ' - triés par pertinence' : ''}${prowlarrPending ? ' · 🔄 Recherche en cours...' : ''}</p>
            </div>
            <div style="display:flex; gap:6px; align-items:center; margin-right:64px;">
                <input type="text" id="search-modal-manual-title" value="${escapeHtml(seriesTitle)}" placeholder="Autre terme de recherche" style="max-width:220px;" onkeydown="if(event.key==='Enter') _searchModalManualRetry();">
                <button class="btn-neutral-sm" onclick="_searchModalManualRetry()">${svgIcon('search')} Rechercher</button>
            </div>
        </div>
    `;

    // Tome actuellement possédé (recherche de remplacement uniquement, voir
    // searchMissingVolume) - même ligne que le tableau de résultats juste en dessous
    // (mêmes colonnes Format/Résolution/Taille) pour comparer directement au lieu de
    // devoir rouvrir la fiche série pour se souvenir de ce qu'on a déjà.
    if (currentFile) {
        const currentFormat = (currentFile.format || '?').toUpperCase();
        const currentResolution = currentFile.resolution ? String(currentFile.resolution).match(/\d{3,4}/) : null;
        html += `
            <div class="replace-current-file">
                <div class="replace-current-file-label">📁 Actuellement possédé</div>
                <table class="replace-results-table">
                    <tbody>
                        <tr>
                            <td class="replace-results-filename" title="${escapeHtml(currentFile.filename || '')}">${escapeHtml(currentFile.filename || '')}</td>
                            <td>${escapeHtml(currentFormat)}</td>
                            <td>${currentResolution ? `${currentResolution[0]}px` : (currentFile.resolution ? escapeHtml(String(currentFile.resolution)) : '—')}</td>
                            <td style="white-space:nowrap;">${formatBytes(currentFile.file_size)}</td>
                        </tr>
                    </tbody>
                </table>
            </div>
        `;
    }

    const isReplacementSearch = !!(currentFile && currentFile.filepath);
    const tableHtml = buildSearchResultsTableHtml(results, volumeNumber, seriesId, volumeId, !!searchOptions.preserveFilters, isReplacementSearch);
    if (!tableHtml) {
        html += `
            <div class="no-data">
                <h3>😕 Aucun résultat</h3>
                <p>Aucun lien trouvé pour ce volume sur EBDZ, Prowlarr ou Telegram</p>
            </div>
        `;
    } else {
        html += tableHtml;
    }

    html += `
        <div style="text-align: center; margin-top: 20px;">
            <button class="btn" onclick="closeSearchModal()">Fermer</button>
        </div>
    `;

    // lgtm [js/bad-code-sanitization] values are escaped for the exact HTML/JavaScript context before this fixed template is inserted.
    // This is application-generated markup: every external value is escaped while the
    // fixed markup deliberately contains inline controls (filter onchange, row downloads,
    // retry and close). The generic sanitizer removes every on* attribute, leaving the
    // modal visually rendered but all controls inert.
    // Chaque source qui répond reconstruit la fenêtre: garder la position de défilement et
    // le champ en cours de saisie (et son curseur), sinon la fenêtre « saute » en haut et le
    // filtre perd le focus à chaque arrivée de résultats.
    const scrollers = [searchModalBody, searchModalBody.closest('.modal-content')].filter(Boolean);
    const scrollPositions = scrollers.map(el => el.scrollTop);
    const active = document.activeElement;
    const focusKey = active && searchModalBody.contains(active)
        ? (active.id ? `#${CSS.escape(active.id)}` : (active.getAttribute('aria-label') ? `[aria-label="${CSS.escape(active.getAttribute('aria-label'))}"]` : null))
        : null;
    const selection = focusKey && typeof active.selectionStart === 'number' ? [active.selectionStart, active.selectionEnd] : null;
    searchModalBody.innerHTML = html;
    initClearableSearchInputs(searchModalBody);
    bindSearchResultsTableControls(searchModalBody);
    _updateSearchBatchDownloadToolbar();
    scrollers.forEach((el, i) => { el.scrollTop = scrollPositions[i]; });
    if (focusKey) {
        const again = searchModalBody.querySelector(focusKey);
        if (again) {
            again.focus({ preventScroll: true });
            if (selection && typeof again.setSelectionRange === 'function') again.setSelectionRange(selection[0], selection[1]);
        }
    }

    // Vérifier si aMule est activé pour afficher/cacher les boutons "Ajouter à eMule"
    checkEmuleStatus();
}

// Voir la copie commentée côté static/js/history-shared.js (même logique, gardée en
// synchro manuellement - ce fichier n'est jamais chargé avec history-shared.js dans un
// ordre garanti côté /history et /import, voir templates concernés).
function decodeFilename(filename) {
    if (!filename) return filename;
    let decoded = filename;
    try {
        decoded = decodeURIComponent(decoded);
    } catch (e) {
        // %-encoding invalide - on garde la chaîne telle quelle
    }
    return decoded.replace(/&amp;|&lt;|&gt;|&quot;|&#0?39;|&apos;/g, m => ({
        '&amp;': '&', '&lt;': '<', '&gt;': '>', '&quot;': '"', '&#39;': "'", '&#039;': "'", '&apos;': "'"
    }[m]));
}

function escapeForAttribute(text) {
    return String(text ?? '').replace(/&/g, '&amp;').replace(/\\/g, '\\\\').replace(/'/g, "\\'").replace(/\r/g, '\\r').replace(/\n/g, '\\n').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

async function copyLink(link, button) {
    try {
        await navigator.clipboard.writeText(link);
        button.textContent = '✓ Copié!';
        button.classList.add('copied');
        setTimeout(() => {
            button.textContent = '📋 Copier';
            button.classList.remove('copied');
        }, 2000);
    } catch (error) {
        alert('Erreur lors de la copie: ' + error);
    }
}

async function confirmReplacementBeforeDownload(seriesId, volumeId, volumeNumber, title, forceReplace) {
    if (!Number.isInteger(Number(seriesId))) return !!forceReplace;
    try {
        const response = await fetch('/api/import/replacement-required', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({series_id: Number(seriesId), volume_id: volumeId, volume_number: volumeNumber, title})
        });
        const data = await response.json();
        if (!data.success || !data.existing || !data.has_file) return false;
        return window.confirm('Cet album existe déjà dans Bullarr. Voulez-vous remplacer son fichier existant ?') ? true : null;
    } catch (error) {
        console.warn('Impossible de vérifier le conflit de remplacement:', error);
        return false;
    }
}

// État d'un bouton « Ajouter » après l'envoi. Un bouton avec texte (« + Ajouter »,
// fenêtre EBDZ) affiche seulement « ✓ Ajouté » au lieu de « + Ajouter Ajouté ». Un
// bouton icône seule (tableau des sources) garde son icône suivie du mot.
function _addButtonStateHtml(originalHtml, word) {
    const probe = document.createElement('span');
    probe.innerHTML = originalHtml;
    if (probe.textContent.trim()) {
        return `${svgIcon(word === 'Ajouté' ? 'check' : 'x')} ${word}`;
    }
    // Icône seule : pas de mot ajouté, la cellule Actions du tableau est trop étroite.
    return `<span title="${word}" aria-label="${word}">${svgIcon(word === 'Ajouté' ? 'check' : 'x')}</span>`;
}

// Pendant l'envoi : « ⏳ Envoi... » pour un bouton avec texte, un sablier seul pour un
// bouton icône (sinon le mot déborde du bouton dans le tableau des sources).
function _addButtonBusyHtml(originalHtml) {
    const probe = document.createElement('span');
    probe.innerHTML = originalHtml;
    return probe.textContent.trim() ? '⏳ Envoi...' : svgIcon('loader-circle', 'icon-spin');
}

async function addToEmule(link, button, title, seriesId = null, volumeId = null, volumeNumber = null, source = 'ebdz', sourceLink = null, forceReplace = false) {
    forceReplace = await confirmReplacementBeforeDownload(seriesId, volumeId, volumeNumber, title, forceReplace);
    if (forceReplace === null) return;

    const originalHtml = button.innerHTML;
    button.innerHTML = _addButtonBusyHtml(originalHtml);
    button.disabled = true;

    try {
        const response = await fetch('/api/emule/add', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({link: link, title: title, series_id: seriesId, volume_id: volumeId, volume_number: volumeNumber, source, source_link: sourceLink, force_replace: forceReplace})
        });

        const data = await response.json();

        if (data.success) {
            // Reste affiché en permanence (pas de retour à l'état initial): dans une
            // longue liste (ex: tableau de fichiers EBDZ), c'est ce qui permet de
            // retrouver au scroll ce qui a déjà été ajouté. Le bouton reste désactivé
            // volontairement, un ré-ajout n'ayant pas d'intérêt une fois l'envoi réussi.
            // Persisté aussi sur le résultat (voir _markSearchResultAdded,
            // search-results-table.js) - "quand je rajoute un fichier a télécharger et
            // appuie sur l'ordre je perds le bouton just added": un tri de colonne
            // reconstruit tout le tableau depuis les résultats, cet état purement DOM ne
            // survivrait pas sinon.
            if (typeof _markSearchResultAdded === 'function') _markSearchResultAdded(link, 'amule');
            button.innerHTML = _addButtonStateHtml(originalHtml, 'Ajouté');
            button.classList.add('add-button-added');
        } else {
            throw new Error(data.error || 'Erreur inconnue');
        }
    } catch (error) {
        button.innerHTML = _addButtonStateHtml(originalHtml, 'Erreur');
        button.classList.add('add-button-error');
        alert('Erreur: ' + error.message);
        setTimeout(() => {
            button.innerHTML = originalHtml;
            button.disabled = false;
            button.classList.remove('add-button-error');
        }, 3000);
    }
}

async function checkEmuleStatus() {
    try {
        const response = await fetch('/api/emule/config');
        const config = await response.json();

        // .result-action-emule uniquement (voir buildSearchResultRowHtml) - ne touche pas
        // aux boutons qBittorrent qui partageaient auparavant la même classe .add-button,
        // ce qui les cachait aussi à tort quand aMule était désactivé
        const addButtons = document.querySelectorAll('.result-action-emule');
        addButtons.forEach(button => {
            button.style.display = config.enabled ? 'inline-block' : 'none';
        });
    } catch (error) {
        console.error('Erreur lors de la vérification du statut aMule:', error);
    }
}

function closeModal() {
    document.getElementById('series-modal').classList.remove('active');
}

function closeSearchModal() {
    _searchModalGeneration++;
    document.getElementById('search-ed2k-modal').classList.remove('active');
}

function formatBytes(bytes) {
    if (!bytes) return 'N/A';
    const b = parseInt(bytes);
    if (b === 0) return '0 B';
    const k = 1024;
    const sizes = ['B', 'KB', 'MB', 'GB', 'TB'];
    const i = Math.floor(Math.log(b) / Math.log(k));
    return Math.round(b / Math.pow(k, i) * 100) / 100 + ' ' + sizes[i];
}

function escapeHtml(text) {
    if (!text) return '';
    const map = {
        '&': '&amp;',
        '<': '&lt;',
        '>': '&gt;',
        '"': '&quot;',
        "'": '&#039;'
    };
    return String(text).replace(/[&<>"']/g, m => map[m]);
}

// Construit un paragraphe tronqué avec un bouton "Lire plus"/"Réduire" quand le texte
// dépasse maxLength, pour éviter d'afficher de longs résumés en entier d'un coup
function buildTruncatedHtml(text, maxLength, className) {
    if (!text) return '';
    if (text.length <= maxLength) {
        return `<p class="${className}">${escapeHtml(text)}</p>`;
    }
    const truncated = text.slice(0, maxLength).trim() + '…';
    return `
        <p class="${className} truncated-text" data-full="${escapeHtml(text)}" data-truncated="${escapeHtml(truncated)}">
            <span class="truncated-text-content">${escapeHtml(truncated)}</span>
            <button type="button" class="truncated-text-toggle" onclick="event.stopPropagation(); toggleTruncatedText(this)">Lire plus</button>
        </p>
    `;
}

function toggleTruncatedText(btn) {
    const container = btn.closest('.truncated-text');
    const contentEl = container.querySelector('.truncated-text-content');
    const expanded = container.classList.toggle('expanded');
    contentEl.textContent = expanded ? container.dataset.full : container.dataset.truncated;
    btn.textContent = expanded ? 'Réduire' : 'Lire plus';
}

// ===== qBITTORRENT =====
// Ajouter un torrent à qBittorrent avec la catégorie par défaut
async function addTorrentToQbittorrent(torrentUrl, button, title, seriesId = null, volumeId = null, volumeNumber = null, sourceLink = null, forceReplace = false) {
    forceReplace = await confirmReplacementBeforeDownload(seriesId, volumeId, volumeNumber, title, forceReplace);
    if (forceReplace === null) return;

    const originalHtml = button.innerHTML;
    button.innerHTML = _addButtonBusyHtml(originalHtml);
    button.disabled = true;

    try {
        // Charger la config pour obtenir la catégorie par défaut
        const configResponse = await fetch('/api/qbittorrent/config');
        const config = await configResponse.json();

        const payload = {
            torrent_url: torrentUrl,
            title: title,
            series_id: seriesId,
            volume_id: volumeId,
            volume_number: volumeNumber,
            source: 'prowlarr',
            source_link: sourceLink,
            force_replace: forceReplace
        };

        // Ajouter la catégorie par défaut si elle est configurée
        if (config.default_category) {
            payload.category = config.default_category;
        }

        const response = await fetch('/api/qbittorrent/add', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(payload)
        });

        const data = await response.json();

        if (data.success) {
            // Reste affiché en permanence (pas de retour à l'état initial): permet de
            // retrouver au scroll ce qui a déjà été ajouté dans une longue liste. Persisté
            // aussi sur le résultat (voir _markSearchResultAdded), même raison que addToEmule.
            if (typeof _markSearchResultAdded === 'function') _markSearchResultAdded(torrentUrl, 'qbittorrent');
            button.innerHTML = _addButtonStateHtml(originalHtml, 'Ajouté');
            button.classList.add('add-button-added');
        } else {
            throw new Error(data.error || 'Erreur inconnue');
        }
    } catch (error) {
        button.innerHTML = _addButtonStateHtml(originalHtml, 'Erreur');
        button.classList.add('add-button-error');
        alert('Erreur: ' + error.message);
        setTimeout(() => {
            button.innerHTML = originalHtml;
            button.disabled = false;
            button.classList.remove('add-button-error');
        }, 3000);
    }
}

// rTorrent/Deluge - même comportement que addTorrentToQbittorrent ci-dessus, sans la
// logique de catégorie (pas de notion équivalente câblée côté rTorrent/Deluge pour
// l'instant)
async function addTorrentToClient(clientName, clientLabel, torrentUrl, button, title, seriesId = null, volumeId = null, volumeNumber = null, sourceLink = null, forceReplace = false) {
    forceReplace = await confirmReplacementBeforeDownload(seriesId, volumeId, volumeNumber, title, forceReplace);
    if (forceReplace === null) return;

    const originalHtml = button.innerHTML;
    button.innerHTML = _addButtonBusyHtml(originalHtml);
    button.disabled = true;

    try {
        const response = await fetch(`/api/${clientName}/add`, {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            // source fixe 'prowlarr': rTorrent/Deluge ne sont proposés que pour un
            // résultat Prowlarr (voir search-results-table.js).
            body: JSON.stringify({ torrent_url: torrentUrl, title: title, series_id: seriesId, volume_id: volumeId, volume_number: volumeNumber, source: 'prowlarr', source_link: sourceLink, force_replace: forceReplace })
        });

        const data = await response.json();

        if (data.success) {
            // Persisté sur le résultat (voir _markSearchResultAdded) - clientName
            // ('rtorrent'/'deluge') correspond exactement à la clé attendue par
            // buildSearchResultRowHtml (added.rtorrent/added.deluge).
            if (typeof _markSearchResultAdded === 'function') _markSearchResultAdded(torrentUrl, clientName);
            button.innerHTML = _addButtonStateHtml(originalHtml, 'Ajouté');
            button.classList.add('add-button-added');
        } else {
            throw new Error(data.error || 'Erreur inconnue');
        }
    } catch (error) {
        button.innerHTML = _addButtonStateHtml(originalHtml, 'Erreur');
        button.classList.add('add-button-error');
        alert('Erreur: ' + error.message);
        setTimeout(() => {
            button.innerHTML = originalHtml;
            button.disabled = false;
            button.classList.remove('add-button-error');
        }, 3000);
    }
}

function addTorrentToRtorrent(torrentUrl, button, title, seriesId = null, volumeId = null, volumeNumber = null, sourceLink = null, forceReplace = false) {
    return addTorrentToClient('rtorrent', 'rTorrent', torrentUrl, button, title, seriesId, volumeId, volumeNumber, sourceLink, forceReplace);
}

function addTorrentToDeluge(torrentUrl, button, title, seriesId = null, volumeId = null, volumeNumber = null, sourceLink = null, forceReplace = false) {
    return addTorrentToClient('deluge', 'Deluge', torrentUrl, button, title, seriesId, volumeId, volumeNumber, sourceLink, forceReplace);
}

// Télécharge un résultat Telegram via la session connectée directement dans un répertoire
// d'import surveillé (voir /api/telegram-channels/download côté serveur) - MANQUAIT
// jusqu'ici sur cette page: buildSearchResultRowHtml (search-results-table.js, partagé
// avec cette page) appelle déjà downloadTelegramFile() pour un résultat Telegram depuis la
// fiche série, mais seul static/js/search.js la définissait - un clic sur ce bouton depuis
// la modale de recherche d'une fiche série levait donc une ReferenceError silencieuse
// (bouton visuellement présent mais totalement inopérant). Même comportement que
// search.js, plus seriesId/volumeId (voir addToEmule ci-dessus).
async function downloadTelegramFile(channel, messageId, button, channelTitle, filename, seriesId = null, volumeId = null, volumeNumber = null, sourceLink = null, forceReplace = false) {
    forceReplace = await confirmReplacementBeforeDownload(seriesId, volumeId, volumeNumber, filename, forceReplace);
    if (forceReplace === null) return;

    const originalHtml = button.innerHTML;
    button.innerHTML = '⏳';
    button.disabled = true;

    try {
        const response = await fetch('/api/telegram-channels/download', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            // source fixe 'telegram': ce bouton n'est jamais rendu pour une autre source.
            body: JSON.stringify({
                channel, message_id: messageId, channel_title: channelTitle, filename,
                series_id: seriesId, volume_id: volumeId, volume_number: volumeNumber,
                source: 'telegram', source_link: sourceLink, force_replace: forceReplace
            })
        });
        const data = await response.json();
        if (!data.success) throw new Error(data.error || 'Erreur inconnue');

        if (typeof _markTelegramResultAdded === 'function') _markTelegramResultAdded(channel, messageId);
        button.innerHTML = `${svgIcon('download')} <span style="font-size:0.85em;">Ajouté</span>`;
        button.classList.add('add-button-added');
        button.setAttribute('data-tooltip', 'Téléchargement démarré - voir sa progression sur la page Import');
        showToast('telegram-dl-' + messageId, `📥 Téléchargement démarré - voir la page Import`, { icon: 'download', autoHideMs: 5000 });
    } catch (error) {
        button.innerHTML = `${svgIcon('download')} <span style="font-size:0.85em;">Erreur</span>`;
        button.classList.add('add-button-error');
        alert('Erreur: ' + error.message);
        setTimeout(() => {
            button.innerHTML = originalHtml;
            button.disabled = false;
            button.classList.remove('add-button-error');
        }, 3000);
    }
}

// Voir downloadFourtoutici dans search.js pour le raisonnement complet - même
// implémentation, dupliquée ici comme downloadTelegramFile juste au-dessus (search.js
// n'est pas chargé sur la fiche série).
async function downloadFourtoutici(fileId, button, filename, seriesId = null, volumeId = null, volumeNumber = null, downloadUrl = null, forceReplace = false) {
    forceReplace = await confirmReplacementBeforeDownload(seriesId, volumeId, volumeNumber, filename, forceReplace);
    if (forceReplace === null) return;

    const originalHtml = button.innerHTML;
    button.innerHTML = '⏳';
    button.disabled = true;

    try {
        const response = await fetch('/api/fourtoutici/download', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            // source fixe 'fourtoutici': ce bouton n'est jamais rendu pour une autre source.
            body: JSON.stringify({
                file_id: fileId, filename, series_id: seriesId, volume_id: volumeId, volume_number: volumeNumber,
                source: 'fourtoutici', force_replace: forceReplace
            })
        });
        const data = await response.json();
        if (!data.success) throw new Error(data.error || 'Erreur inconnue');

        if (downloadUrl && typeof _markSearchResultAdded === 'function') _markSearchResultAdded(downloadUrl, 'fourtoutici');
        button.innerHTML = `${svgIcon('download')} <span style="font-size:0.85em;">Ajouté</span>`;
        button.classList.add('add-button-added');
        button.setAttribute('data-tooltip', 'Téléchargement démarré - voir sa progression sur la page Import');
        showToast('fourtoutici-dl-' + fileId, `📥 Téléchargement démarré - voir la page Import`, { icon: 'download', autoHideMs: 5000 });
    } catch (error) {
        button.innerHTML = `${svgIcon('download')} <span style="font-size:0.85em;">Erreur</span>`;
        button.classList.add('add-button-error');
        alert('Erreur: ' + error.message);
        setTimeout(() => {
            button.innerHTML = originalHtml;
            button.disabled = false;
            button.classList.remove('add-button-error');
        }, 3000);
    }
}

window.onclick = function(event) {
    const modal = document.getElementById('series-modal');
    const searchModal = document.getElementById('search-ed2k-modal');
    if (event.target == modal) {
        closeModal();
    }
    if (event.target == searchModal) {
        closeSearchModal();
    }
}


let currentRenameSeriesId = null;
let currentRenameVolumeId = null;
let currentRenameAllVolumes = false;
let customNameDebounceTimer = null;
// Renseigné par les boutons "Renommer..." de la modale "Éditer manuellement" (voir
// renderManualEditModal): permet au bouton "← Retour" de la modale de renommage de
// rouvrir la modale d'édition exactement là où l'utilisateur l'avait laissée (même tome
// déplié) plutôt que de simplement se fermer - null quand la modale de renommage est
// ouverte depuis ailleurs (ex: le hub "Éditer" de la grille bibliothèque), auquel cas
// aucun bouton retour n'a de sens.
let renameModalReturnToEdit = null;

// Ouvre le modal d'aperçu/confirmation de renommage. Sans volumeId ni allVolumes: le
// dossier de la série uniquement. Avec volumeId: un seul tome, jamais le dossier
// (accessible via la modale "Éditer manuellement", pas de menu ⚙️ par tome dédié - voir
// renderManualEditModal). Avec allVolumes: tous les tomes de la série en une seule action,
// toujours pas le dossier (bouton "Renommer les tomes" de la toolbar) - trois actions
// distinctes, jamais combinées
async function openRenameModal(seriesId, seriesTitle, volumeId = null, allVolumes = false, returnToEdit = null, volumeLabel = null) {
    currentRenameSeriesId = seriesId;
    currentRenameVolumeId = volumeId;
    currentRenameAllVolumes = allVolumes;
    renameModalReturnToEdit = returnToEdit;

    let renameModal = document.getElementById('rename-modal');
    if (!renameModal) {
        renameModal = document.createElement('div');
        renameModal.id = 'rename-modal';
        renameModal.className = 'modal rename-modal';
        document.body.appendChild(renameModal);
    }

    const customNameHtml = (allVolumes && !volumeLabel) ? '' : `
                <div class="rename-section">
                    <h3>Nom personnalisé ${(volumeId || allVolumes) ? 'du fichier' : 'du dossier'}</h3>
                    <input type="text" id="rename-custom-name" class="form-control" placeholder="Laisser vide pour utiliser le format automatique (voir ci-dessus)" oninput="onCustomNameInput()">
                </div>
    `;

    // Case à cocher uniquement pour le renommage du dossier de série (pas pour un tome
    // seul, ni pour "tous les tomes" qui la propose déjà implicitement): permet de
    // renommer aussi tous les tomes dans la même action, sans avoir à rouvrir le menu
    // Actions séparément - reste décoché par défaut, ce sont deux actions distinctes
    const alsoRenameVolumesHtml = (!volumeId && !allVolumes) ? `
                <div class="rename-section">
                    <label style="display: flex; align-items: center; gap: 8px; cursor: pointer;">
                        <input type="checkbox" id="rename-also-volumes" checked onchange="updateRenamePreview()">
                        <span>Renommer aussi tous les tomes de cette série</span>
                    </label>
                </div>
    ` : '';

    const modalTitle = allVolumes ? 'tous les tomes' : (volumeId ? 'ce tome' : 'la série');

    const backButtonHtml = returnToEdit
        ? `<button class="btn-neutral" onclick="backToManualEditFromRename()" style="margin-bottom:12px;">← Retour à l'édition</button>`
        : '';

    renameModal.innerHTML = `
        <div class="modal-content rename-modal-content">
            <span class="close-modal" onclick="closeRenameModal()">×</span>
            <div class="rename-modal-header">
                ${backButtonHtml}
                <h2>✏️ Renommer ${modalTitle}</h2>
                <p class="rename-modal-subtitle">Série: <strong>${escapeHtml(seriesTitle)}</strong></p>
                ${volumeLabel ? `<p class="rename-modal-subtitle">Tome: <strong>${escapeHtml(volumeLabel)}</strong></p>` : ''}
                <p class="rename-help-text" id="rename-format-help">Format: <em>chargement...</em></p>
            </div>

            <div class="rename-modal-body">
                ${customNameHtml}
                ${alsoRenameVolumesHtml}
                <div class="rename-section">
                    <h3>Aperçu du renommage</h3>
                    <div id="rename-preview-container" class="rename-preview-container">
                        <div class="loading" style="padding: 20px;">
                            <div class="spinner"></div>
                            <p>Calcul de l'aperçu...</p>
                        </div>
                    </div>
                </div>

                <div style="display: flex; gap: 10px; justify-content: flex-end; margin-top: 20px;">
                    <button onclick="closeRenameModal()" class="btn-neutral">Annuler</button>
                    <button id="rename-execute-btn" onclick="executeRename()" class="btn" style="background: #10b981;" disabled>${svgIcon('check')} Appliquer le renommage</button>
                </div>
            </div>
        </div>
    `;

    renameModal.classList.add('active');
    loadRenameFormatHelp(volumeId, allVolumes);
    await updateRenamePreview();
}

// Debounce: on ne relance l'aperçu (appel serveur) qu'une fois l'utilisateur arrêté de
// taper, sinon chaque frappe déclencherait un aller-retour réseau
function onCustomNameInput() {
    clearTimeout(customNameDebounceTimer);
    customNameDebounceTimer = setTimeout(() => updateRenamePreview(), 400);
}

// Affiche le format actuellement configuré (Paramètres > Bibliothèque) plutôt qu'un
// texte figé, pour que le modal reflète toujours le format réellement appliqué
async function loadRenameFormatHelp(volumeId, allVolumes = false) {
    const help = document.getElementById('rename-format-help');
    if (!help) return;
    try {
        const response = await fetch('/api/settings/rename');
        const config = await response.json();
        // Actions distinctes avec leurs propres paramètres (voir Paramètres >
        // Bibliothèque): renommer un/tous les tome(s) ne touche que ce(s) fichier(s),
        // renommer la série ne touche que son dossier - jamais combiné - donc une seule
        // ligne pertinente à la fois ici, pas les deux.
        const line = (volumeId || allVolumes)
            ? `📄 Nom des fichiers (tomes): <code>${escapeHtml(config.volume_template)}</code>`
            : `📁 Nom du dossier (série): <code>${escapeHtml(config.series_template)}</code>`;
        help.innerHTML = `<div>${line}</div>`;
    } catch (error) {
        help.textContent = '';
    }
}

function closeRenameModal() {
    const modal = document.getElementById('rename-modal');
    if (modal) {
        modal.classList.remove('active');
    }
    currentRenameAllVolumes = false;
    currentRenameSeriesId = null;
    currentRenameVolumeId = null;
    renameModalReturnToEdit = null;
}

// Bouton "← Retour à l'édition" (voir backButtonHtml dans openRenameModal): ne rouvre la
// modale d'édition manuelle que si elle a bien été quittée pour arriver ici (voir
// renameModalReturnToEdit) - une nouvelle requête GET plutôt qu'un état restauré, pour
// repartir sur des données à jour si un renommage vient d'être appliqué entre-temps.
function backToManualEditFromRename() {
    const returnTo = renameModalReturnToEdit;
    if (!returnTo) return;
    closeRenameModal();
    openManualEditModal(returnTo.seriesId, returnTo.volumeId);
}

// Appelle l'aperçu de renommage et retourne le JSON, ou { error } sur échec HTTP/réseau -
// factorisé car updateRenamePreview doit parfois faire deux appels (dossier + tomes,
// voir la case "Renommer aussi tous les tomes")
async function fetchRenamePreview(requestBody) {
    try {
        const response = await fetch(`/api/series/${currentRenameSeriesId}/rename/preview`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(requestBody)
        });
        if (!response.ok) {
            const text = await response.text();
            return { error: `Erreur serveur ${response.status}: ${text.substring(0, 200)}` };
        }
        return await response.json();
    } catch (error) {
        return { error: `Erreur de connexion: ${error.message}` };
    }
}

async function updateRenamePreview() {
    const previewContainer = document.getElementById('rename-preview-container');
    const executeBtn = document.getElementById('rename-execute-btn');

    try {
        const customNameInput = document.getElementById('rename-custom-name');
        const customName = customNameInput ? customNameInput.value.trim() : '';
        const alsoVolumesCheckbox = document.getElementById('rename-also-volumes');
        const alsoVolumes = alsoVolumesCheckbox ? alsoVolumesCheckbox.checked : false;

        const requestBody = {
            ...(currentRenameAllVolumes ? { all_volumes: true } : (currentRenameVolumeId ? { volume_id: currentRenameVolumeId } : {})),
            ...(customName ? { custom_name: customName } : {})
        };

        const data = await fetchRenamePreview(requestBody);

        if (data.error) {
            previewContainer.innerHTML = `<div class="error-message">❌ ${escapeHtml(data.error)}</div>`;
            executeBtn.disabled = true;
            return;
        }

        // Case "Renommer aussi tous les tomes" cochée (dossier de série uniquement, voir
        // openRenameModal): deuxième appel pour prévisualiser aussi le renommage des
        // tomes, fusionné avec l'aperçu du dossier ci-dessus dans la même liste
        if (alsoVolumes) {
            const volumesData = await fetchRenamePreview({ all_volumes: true });
            if (!volumesData.error) {
                data.files = volumesData.files || [];
            }
        }

        // Le champ "Nom personnalisé" (dossier ou fichier) reste vide par défaut, jamais
        // pré-rempli avec le nom actuel: l'utilisateur ne veut pas voir l'ancien nom
        // recopié dedans, que ce soit pour un dossier ou un tome.

        const changedFiles = (data.files || []).filter(f => f.changed);
        const folderChanged = data.folder && data.folder.changed;

        const folderHtml = folderChanged ? `
            <div class="rename-preview-item rename-preview-folder">
                <div class="rename-preview-old">
                    <span class="rename-preview-label">📁 Dossier avant:</span>
                    <code>${escapeHtml(data.folder.old_path)}</code>
                </div>
                <div class="rename-preview-arrow">→</div>
                <div class="rename-preview-new">
                    <span class="rename-preview-label">📁 Dossier après:</span>
                    <code>${escapeHtml(data.folder.new_path)}</code>
                </div>
            </div>
        ` : (data.folder && data.folder.error) ? `
            <div class="error-message">⚠️ Dossier non renommable: ${escapeHtml(data.folder.error)}</div>
        ` : '';

        const filesHtml = (data.files || []).map(item => `
            <div class="rename-preview-item${item.changed ? '' : ' rename-preview-unchanged'}">
                <div class="rename-preview-old">
                    <span class="rename-preview-label">Avant:</span>
                    <code>${escapeHtml(item.old_name)}</code>
                </div>
                <div class="rename-preview-arrow">${item.changed ? '→' : '='}</div>
                <div class="rename-preview-new">
                    <span class="rename-preview-label">Après:</span>
                    <code>${escapeHtml(item.new_name)}</code>
                </div>
            </div>
        `).join('');

        if (changedFiles.length === 0 && !folderChanged) {
            previewContainer.innerHTML = `
                ${folderHtml}
                <p style="color: #999; text-align: center; padding: 20px;">
                    Déjà au format standard, rien à renommer
                </p>
            `;
            executeBtn.disabled = true;
        } else {
            previewContainer.innerHTML = `<div class="rename-preview-list">${folderHtml}${filesHtml}</div>`;
            executeBtn.disabled = false;
        }
    } catch (error) {
        previewContainer.innerHTML = `<div class="error-message">❌ Erreur: ${escapeHtml(error.message)}</div>`;
        executeBtn.disabled = true;
    }
}

// Appelle l'exécution du renommage et retourne le JSON, ou lève une erreur sur échec
// HTTP/réseau - factorisé car executeRename doit parfois faire deux appels (tomes puis
// dossier, voir la case "Renommer aussi tous les tomes")
async function executeRenameRequest(requestBody) {
    const response = await fetch(`/api/series/${currentRenameSeriesId}/rename/execute`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(requestBody)
    });
    if (!response.ok) {
        const text = await response.text();
        throw new Error(`Erreur serveur ${response.status}: ${text.substring(0, 200)}`);
    }
    return await response.json();
}

async function executeRename() {
    const alsoVolumesCheckbox = document.getElementById('rename-also-volumes');
    const alsoVolumes = alsoVolumesCheckbox ? alsoVolumesCheckbox.checked : false;

    const confirmMessage = currentRenameAllVolumes
        ? 'Êtes-vous sûr de vouloir renommer tous les tomes de cette série ?\n\nCette action ne peut pas être annulée.'
        : (currentRenameVolumeId
            ? 'Êtes-vous sûr de vouloir renommer ce fichier ?\n\nCette action ne peut pas être annulée.'
            : (alsoVolumes
                ? 'Êtes-vous sûr de vouloir renommer le dossier de cette série ET tous ses tomes ?\n\nCette action ne peut pas être annulée.'
                : 'Êtes-vous sûr de vouloir renommer le dossier de cette série ?\n\nCette action ne peut pas être annulée.'));
    if (!confirm(confirmMessage)) {
        return;
    }

    const btn = document.getElementById('rename-execute-btn');
    btn.disabled = true;
    btn.textContent = '⏳ Renommage en cours...';
    showToast('rename', 'Renommage en cours...');

    try {
        const customNameInput = document.getElementById('rename-custom-name');
        const customName = customNameInput ? customNameInput.value.trim() : '';

        const requestBody = {
            ...(currentRenameAllVolumes ? { all_volumes: true } : (currentRenameVolumeId ? { volume_id: currentRenameVolumeId } : {})),
            ...(customName ? { custom_name: customName } : {})
        };

        // Renomme d'abord les tomes (nouveaux noms de fichiers), puis le dossier: le
        // dossier utilise déjà les noms de fichiers à jour en base pour recalculer
        // volumes.filepath, donc cet ordre garantit une base cohérente à chaque étape
        let data;
        if (alsoVolumes) {
            const volumesData = await executeRenameRequest({ all_volumes: true });
            if (volumesData.error) {
                alert(`Erreur: ${volumesData.error}`);
                btn.disabled = false;
                btn.innerHTML = `${svgIcon('check')} Appliquer le renommage`;
                return;
            }
            const folderData = await executeRenameRequest(requestBody);
            data = { ...folderData, files: volumesData.files };
        } else {
            data = await executeRenameRequest(requestBody);
        }

        if (data.error) {
            alert(`Erreur: ${data.error}`);
            btn.disabled = false;
            btn.innerHTML = `${svgIcon('check')} Appliquer le renommage`;
            return;
        }

        const renamedFiles = (data.files || []).filter(f => f.success && !f.skipped).length;
        const failedFiles = (data.files || []).filter(f => !f.success).length;

        let resultMessage = '✅ Renommage terminé !';
        if (currentRenameVolumeId || currentRenameAllVolumes || alsoVolumes) {
            resultMessage += `\n\n${renamedFiles} ${pluralize(renamedFiles, 'fichier')} ${pluralize(renamedFiles, 'renommé')}`;
            if (failedFiles > 0) {
                resultMessage += `\n⚠️ ${failedFiles} ${pluralize(failedFiles, 'erreur')} sur des fichiers`;
            }
        }
        if (data.folder) {
            if (data.folder.success && data.folder.changed) {
                resultMessage += `\n📁 Dossier de la série renommé`;
            } else if (!data.folder.success) {
                resultMessage += `\n⚠️ Dossier non renommé: ${data.folder.error}`;
            }
        }

        showToast('komga-scan', 'Scan Komga demandé', { icon: 'radio', autoHideMs: 4000 });
        alert(resultMessage);

        // Fermer le modal de renommage et recharger la vue de détail pour voir les
        // nouveaux noms (et le nouveau chemin si le dossier a été renommé)
        const seriesId = currentRenameSeriesId;
        closeRenameModal();
        renderSeriesDetail(seriesId);

    } catch (error) {
        alert(`Erreur: ${error.message}`);
        btn.disabled = false;
        btn.innerHTML = `${svgIcon('check')} Appliquer le renommage`;
    } finally {
        dismissToast('rename');
    }
}

// Fermer le modal de renommage quand on clique en dehors
document.addEventListener('click', function(event) {
    const renameModal = document.getElementById('rename-modal');
    if (renameModal && event.target == renameModal) {
        closeRenameModal();
    }
    const coverModal = document.getElementById('cover-image-modal');
    if (coverModal && event.target === coverModal) {
        closeCoverModal();
    }
});

document.addEventListener('keydown', function(event) {
    const coverModal = document.getElementById('cover-image-modal');
    if (!coverModal || !coverModal.classList.contains('active')) return;
    if (event.key === 'Escape') {
        closeCoverModal();
    } else if (_coverGallery && (event.key === 'ArrowLeft' || event.key === 'ArrowRight')) {
        event.preventDefault();
        stepCoverGallery(event.key === 'ArrowLeft' ? -1 : 1);
    }
});

// Ne charger les données que si on est sur la page de détails d'une bibliothèque
if (libraryId) {
    window.addEventListener('load', async function() {
        // "make sure that if komga or ebdz is not configured they dont show up in the
        // table" - attendu ici (pas juste laissé tourner en fond côté nav.js) car
        // renderTableColumnsMenu (juste en dessous) doit déjà filtrer les colonnes
        // "Matching EBDZ"/"Matching Komga" dès le tout premier rendu, pas seulement à
        // partir du rechargement suivant une fois le fetch de nav.js arrivé.
        await refreshEnabledIntegrations();
        restoreFilterState();
        updateViewSwitcherButtons();
        renderTableColumnsMenu();
        loadLibraryInfo();
        loadLibraryData();
        startLibraryFreshnessPolling();
    });
}
// Navigation clavier ←/→ entre séries adjacentes (fiche série uniquement, voir
// adjacentSeriesNav rempli par renderSeriesDetail) - même destination que les boutons
// ⬅️/➡️ du bandeau d'actions, juste un raccourci en plus. Ignoré si un modal est ouvert
// (les flèches doivent alors se comporter normalement, ex: déplacer le curseur dans un
// champ) ou si le focus est déjà dans un champ de saisie.
document.addEventListener('keydown', (e) => {
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
    if (!currentSeriesDetail) return; // pas sur une fiche série

    const active = document.activeElement;
    if (active && (active.tagName === 'INPUT' || active.tagName === 'TEXTAREA'
                   || active.tagName === 'SELECT' || active.isContentEditable)) return;
    if (document.querySelector('.modal.active, .modal.show')) return;

    const target = e.key === 'ArrowLeft' ? adjacentSeriesNav.prev : adjacentSeriesNav.next;
    if (target) navigateToSeriesInPage(target.id);
});

// ----- Upscaling hors ligne d'un tome sur le serveur (molette du tome) -----
// Le tome cbz en basse définition est agrandi x2 sur le serveur puis remplacé par sa version
// HD ; l'original est gardé (« Restaurer la version SD »). Le calcul prend de quelques minutes
// à plus d'une heure : on suit l'avancement par un toast, la page reste utilisable.
const _volumeUpscalePolls = {};

// Fenêtre de choix du modèle avant un upscaling lancé depuis une molette (tome ou série) :
// le modèle par défaut (Actions → Upscaling) est présélectionné. Résout le modèle choisi,
// ou null si on annule.
async function pickUpscaleModel(title, text) {
    let config;
    try {
        config = await (await fetch('/api/settings/upscale')).json();
    } catch (e) {
        config = null;
    }
    if (!config || !config.success) { alert('❌ Configuration de l\'upscaling indisponible'); return null; }
    if (!config.runtime) { alert('❌ Le moteur d\'upscaling (onnxruntime) n\'est pas disponible sur ce serveur'); return null; }
    const order = (config.order || Object.keys(config.catalog || {})).filter(key => config.models?.[key]?.present !== false);
    document.getElementById('upscale-model-picker')?.remove();
    const modal = document.createElement('div');
    modal.className = 'modal active upscale-picker-modal';
    modal.id = 'upscale-model-picker';
    modal.innerHTML = `
        <div class="modal-content" role="dialog" aria-modal="true" aria-labelledby="upscale-picker-title">
            <span class="close-modal" data-pick-cancel aria-label="Fermer">×</span>
            <h2 id="upscale-picker-title">${svgIcon('sparkles')} ${escapeHtml(title)}</h2>
            <p class="upscale-picker-text">${escapeHtml(text)}</p>
            <div class="upscale-picker-models" role="radiogroup" aria-label="Modèle">${order.map(key => {
                const spec = config.catalog[key];
                const family = key.startsWith('cugan') ? 'Real-CUGAN' : 'Real-ESRGAN';
                return `<label class="upscale-picker-model${key === config.model ? ' active' : ''}">
                    <input type="radio" name="upscale-picker-model" value="${key}"${key === config.model ? ' checked' : ''}>
                    <span><strong>${escapeHtml(spec.label)}</strong>${key === config.model ? '<em>par défaut</em>' : ''}<small class="upscale-picker-family">${family}</small><small>${escapeHtml(spec.detail)}</small></span>
                </label>`;
            }).join('')}</div>
            <p class="upscale-picker-hint">Pas sûr ? <a href="/upscaling#compare">Comparez les modèles</a> sur une de vos pages.</p>
            <div class="upscale-picker-actions">
                <button type="button" class="btn btn-secondary" data-pick-cancel>Annuler</button>
                <button type="button" class="btn btn-primary" data-pick-ok>${svgIcon('sparkles')} Upscaler</button>
            </div>
        </div>`;
    document.body.appendChild(modal);
    modal.querySelectorAll('input[name="upscale-picker-model"]').forEach(input => input.addEventListener('change', () => {
        modal.querySelectorAll('.upscale-picker-model').forEach(label => label.classList.toggle('active', label.contains(input) && input.checked));
    }));
    modal.querySelector('[data-pick-ok]').focus();
    return new Promise(resolve => {
        const close = value => {
            document.removeEventListener('keydown', onKey, true);
            modal.remove();
            resolve(value);
        };
        const onKey = event => {
            if (event.key === 'Escape') { event.stopPropagation(); close(null); }
        };
        document.addEventListener('keydown', onKey, true);
        modal.addEventListener('click', event => {
            if (event.target === modal || event.target.closest('[data-pick-cancel]')) close(null);
            else if (event.target.closest('[data-pick-ok]')) close(modal.querySelector('input[name="upscale-picker-model"]:checked')?.value || config.model);
        });
    });
}

async function upscaleVolume(volumeId, evt) {
    evt?.stopPropagation();
    const model = await pickUpscaleModel('Upscaler ce tome en HD',
        'Les pages sont agrandies x2 sur le serveur, puis le fichier est remplacé par sa version HD. L\'original est gardé et peut être restauré depuis la molette.');
    if (!model) return;
    try {
        const response = await fetch(`/api/volumes/${volumeId}/upscale`, {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ model })
        });
        const data = await response.json();
        if (!data.success) throw new Error(data.error || 'Erreur inconnue');
        showToast(`volume-upscale-${volumeId}`, 'Upscaling HD en file d\'attente…', { icon: 'sparkles' });
        _pollVolumeUpscale(volumeId, currentSeriesDetail ? currentSeriesDetail.id : null);
        if (currentSeriesDetail) await renderSeriesDetail(currentSeriesDetail.id);
    } catch (error) {
        alert('❌ ' + error.message);
    }
}

async function downscaleVolume(volumeId, evt, side) {
    evt?.stopPropagation();
    const options = await pickDownscaleOptions('Réduire ce tome',
        'Les pages plus grandes que la définition choisie sont réduites sur le serveur, et les pages lourdes (PNG…) réencodées en JPEG de bonne qualité. Le fichier n\'est remplacé que si la version réduite est plus légère.', side);
    if (!options) return;
    try {
        const response = await fetch(`/api/volumes/${volumeId}/downscale`, {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(options)
        });
        const data = await response.json();
        if (!data.success) throw new Error(data.error || 'Erreur inconnue');
        showToast(`volume-upscale-${volumeId}`, 'Réduction en file d\'attente…', { icon: 'minimize-2' });
        _pollVolumeUpscale(volumeId, currentSeriesDetail ? currentSeriesDetail.id : null);
        if (currentSeriesDetail) await renderSeriesDetail(currentSeriesDetail.id);
    } catch (error) {
        alert('❌ ' + error.message);
    }
}

async function cancelVolumeUpscale(volumeId, evt) {
    evt?.stopPropagation();
    await fetch(`/api/volumes/${volumeId}/upscale`, { method: 'DELETE' }).catch(() => null);
    showToast(`volume-upscale-${volumeId}`, 'Traitement annulé, le tome est inchangé.', { autoHideMs: 4000 });
    if (currentSeriesDetail) await renderSeriesDetail(currentSeriesDetail.id);
}

async function restoreVolumeSd(volumeId, evt, kind) {
    evt?.stopPropagation();
    const reduced = kind === 'downscale';
    if (!confirm(reduced ? 'Remettre le fichier d\'origine de ce tome ? La version réduite sera supprimée.'
        : 'Remettre la version SD d\'origine de ce tome ? La version HD sera supprimée.')) return;
    setVolumeActionsGearBusy(volumeId, true);
    try {
        const response = await fetch(`/api/volumes/${volumeId}/upscale/restore`, { method: 'POST' });
        const data = await response.json();
        if (!data.success) throw new Error(data.error || 'Erreur inconnue');
        showToast(`volume-upscale-${volumeId}`, reduced ? 'Fichier d\'origine remis en place.' : 'Version SD remise en place.', { autoHideMs: 4000 });
        if (currentSeriesDetail) await renderSeriesDetail(currentSeriesDetail.id);
    } catch (error) {
        alert('❌ ' + error.message);
        setVolumeActionsGearBusy(volumeId, false);
    }
}

function _pollVolumeUpscale(volumeId, seriesId) {
    clearTimeout(_volumeUpscalePolls[volumeId]);
    _volumeUpscalePolls[volumeId] = setTimeout(async () => {
        let job = null;
        try {
            const data = await (await fetch('/api/upscale/jobs')).json();
            job = (data.jobs || []).find(item => item.volume_id === volumeId) || null;
        } catch (e) { /* nouvel essai plus tard */ }
        const toastId = `volume-upscale-${volumeId}`;
        const reduce = _isDownscaleModel(job?.model);
        if (job && ['queued', 'running'].includes(job.status)) {
            const what = reduce ? 'Réduction' : 'Upscaling HD';
            const text = job.status === 'queued' ? `${what} en file d'attente…`
                : `${what} : page ${job.page || 0}/${job.total || '?'}`;
            showToast(toastId, text, { icon: reduce ? 'minimize-2' : 'sparkles' });
            _pollVolumeUpscale(volumeId, seriesId);
            return;
        }
        if (job?.status === 'done') {
            showToast(toastId, reduce
                ? `Tome réduit (${job.upscaled} pages réduites).${String(job.model).endsWith(':drop') ? ' Original supprimé.' : ' Original gardé.'}`
                : `Tome remplacé par sa version HD (${job.upscaled} pages agrandies). Original gardé.`, { autoHideMs: 6000 });
        } else if (job?.status === 'error') {
            showToast(toastId, `${reduce ? 'Réduction' : 'Upscaling'} impossible : ${job.error}`, { autoHideMs: 8000 });
        }
        if (seriesId && currentSeriesDetail && currentSeriesDetail.id === seriesId) renderSeriesDetail(seriesId);
    }, 4000);
}
