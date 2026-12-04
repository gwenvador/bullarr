async function _fetchWithTimeout(url, options = {}, timeoutMs = 20000) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
        return await fetch(url, { ...options, signal: controller.signal });
    } finally {
        clearTimeout(timer);
    }
}

let importFiles = [];
let incompatibleFolders = [];
let currentFileIndices = [];
let allLibraries = [];
let librariesSeriesMap = {};

// Réponse JSON d'un appel de /import. Remplace response.json(): une erreur HTTP (ou une
// page d'erreur HTML au lieu de JSON) devient { success: false, error } avec un message
// lisible, que chaque appelant traite déjà comme ses autres échecs. expectArray: pour les
// listes (tomes, séries...), une erreur lève une exception avec ce message au lieu de
// laisser la suite planter sur un objet inattendu.
async function readJsonResponse(response, { expectArray = false } = {}) {
    let data;
    try {
        data = await response.json();
    } catch (e) {
        data = { success: false, error: `Réponse inattendue du serveur (HTTP ${response.status})` };
    }
    if (!response.ok && data && typeof data === 'object' && !Array.isArray(data)) {
        data.success = false;
        data.error = data.error || `Erreur serveur (HTTP ${response.status})`;
    }
    if (expectArray && !Array.isArray(data)) {
        throw new Error(data?.error || `Réponse inattendue du serveur (HTTP ${response.status})`);
    }
    return data;
}

// Messages de /import: toasts (non bloquants) au lieu de alert(). kind: 'error',
// 'warning' ou 'success'.
function importNotify(message, kind = 'error', { autoHideMs } = {}) {
    const icons = { error: 'circle-x', warning: 'triangle-alert', success: 'check' };
    showToast(`import-notify-${kind}`, message, {
        icon: icons[kind] || 'info',
        autoHideMs: autoHideMs ?? (kind === 'success' ? 5000 : 10000),
    });
}
// Distingue "le tout premier rendu de la page n'a pas encore eu lieu" de "rendu, et rien
// à montrer" - mis à true inconditionnellement dès DOMContentLoaded
// (voir plus bas), plus par un scan lui-même: "for import there should be a database of
// all the downloads... do not display what files are on disk" - il n'y a plus de scan de
// répertoire automatique au chargement, seulement le cache local + les téléchargements
// actifs/en attente en base, un scan ne se déclenche plus que via le bouton Actualiser.
let hasScannedOnce = false;
let hasCheckedActiveDownloadsOnce = false;
// Tri par en-tête cliquable ("tous les tableaux doivent pouvoir etre ordonné en cliquant
// sur leur header") - column: null revient à l'ordre par défaut (regroupement par série
// devinée puis numéro de tome, voir plus bas) plutôt qu'un tri de colonne explicite.
let importTableSort = { column: null, direction: 'asc' };
let importNameFilter = '';
let importAlbumFilter = '';
let importTypeFilter = '';
let importVolumeFilter = '';
let importExtensionFilter = '';

function _importFileExtension(file) {
    const match = /\.([a-z0-9]+)$/i.exec(file.filename || '');
    return match ? match[1].toLowerCase() : '';
}
// Select comme Type/Volume (voir leurs commentaires) - _importFileExtension renvoie
// toujours une extension en minuscules, la valeur du <option> DOIT rester dans la même
// casse que ce qui est comparé (_importExtensionMatches) pour ne pas reproduire le bug
// "ca marche pas" du tout premier essai - seul le texte affiché est mis en majuscules
// (cohérent avec le style de la cellule Ext., text-transform:uppercase).
function _importExtensionFilterHeaderHtml(availableExtensions) {
    const extensions = new Set(availableExtensions);
    if (importExtensionFilter) extensions.add(importExtensionFilter);
    const optionsHtml = [...extensions].sort((a, b) => a.localeCompare(b, 'fr'))
        .map(ext => `<option value="${escapeHtml(ext)}"${importExtensionFilter === ext ? ' selected' : ''}>${escapeHtml(ext.toUpperCase())}</option>`)
        .join('');
    return `<th><div class="th-filterable-row">` +
        `<span class="th-filterable-label">Ext.</span>` +
        `<span class="th-filterable-filter" onclick="event.stopPropagation()"><span class="th-filterable-icon" onclick="this.nextElementSibling.focus()">${svgIcon('filter')}</span>` +
        `<select class="series-table-filter-select th-filterable-control" aria-label="Filtrer par extension" onchange="_syncFilterControlActive(this); setImportExtensionFilter(this.value)"><option value="">Tous</option>${optionsHtml}</select></span>` +
        `</div></th>`;
}
function setImportExtensionFilter(value) { importExtensionFilter = value || ''; displayImportFiles(); }
function _importExtensionMatches(value) { return !importExtensionFilter || value === importExtensionFilter; }

function _importFileSortValue(file, column) {
    switch (column) {
        case 'client': return file.client || '';
        case 'name': return (file.filename || '').toLowerCase();
        case 'date': return Number(file.mtime || 0);
        case 'volume': {
            const parsed = file.parsed || {};
            const raw = parsed.volume != null ? parsed.volume : file.volume_number;
            if (raw != null && raw !== '') {
                const number = Number(raw);
                return Number.isFinite(number) ? number : String(raw);
            }
            if (parsed.is_integral) return 1000000 + Number(parsed.integral_number || 0);
            if (parsed.is_hs) return 2000000 + Number(parsed.hs_number || 0);
            if (parsed.is_episode) return 3000000 + Number(parsed.episode_number || 0);
            return 9000000;
        }
        case 'status': return file.destination ? 1 : 0;
        default: return 0;
    }
}

function _compareImportFiles(a, b, column, direction) {
    const va = _importFileSortValue(a, column);
    const vb = _importFileSortValue(b, column);
    const cmp = (typeof va === 'number' && typeof vb === 'number')
        ? va - vb
        : String(va).localeCompare(String(vb), 'fr', { numeric: true, sensitivity: 'base' });
    if (cmp !== 0) return direction === 'asc' ? cmp : -cmp;
    const nameCmp = String(a.filename || '').localeCompare(String(b.filename || ''), 'fr', { numeric: true, sensitivity: 'base' });
    return direction === 'asc' ? nameCmp : -nameCmp;
}

function _compareImportDateRows(a, b, direction) {
    const aItem = a && a.item ? a.item : a;
    const bItem = b && b.item ? b.item : b;
    const va = Date.parse(aItem?.created_at || '') || 0;
    const vb = Date.parse(bItem?.created_at || '') || 0;
    if (va !== vb) return direction === 'asc' ? va - vb : vb - va;
    return String(aItem?.name || aItem?.title || '').localeCompare(
        String(bItem?.name || bItem?.title || ''), 'fr', { numeric: true, sensitivity: 'base' }
    );
}

function _compareImportDownloadRows(a, b, direction) {
    const aItem = a && a.item ? a.item : a;
    const bItem = b && b.item ? b.item : b;
    const va = _importFileSortValue({
        parsed: { volume: aItem?.volume_number },
        filename: aItem?.name || aItem?.title || ''
    }, 'volume');
    const vb = _importFileSortValue({
        parsed: { volume: bItem?.volume_number },
        filename: bItem?.name || bItem?.title || ''
    }, 'volume');
    const cmp = (typeof va === 'number' && typeof vb === 'number')
        ? va - vb
        : String(va).localeCompare(String(vb), 'fr', { numeric: true, sensitivity: 'base' });
    if (cmp !== 0) return direction === 'asc' ? cmp : -cmp;
    const nameCmp = String(aItem?.name || aItem?.title || '').localeCompare(
        String(bItem?.name || bItem?.title || ''), 'fr', { numeric: true, sensitivity: 'base' }
    );
    return direction === 'asc' ? nameCmp : -nameCmp;
}

function setImportTableSort(column) {
    if (importTableSort.column === column) {
        importTableSort.direction = importTableSort.direction === 'asc' ? 'desc' : 'asc';
    } else {
        importTableSort.column = column;
        importTableSort.direction = 'asc';
    }
    displayImportFiles();
}

// Style en ligne plutôt que .volume-table-sortable/.volume-table-sort-active
// (style-library-search.css): import.html ne charge pas cette feuille (seulement
// style-settings.css/style.css), ces classes n'y avaient donc aucun effet (curseur
// normal, pas de surbrillance sur la colonne triée) - même traitement inline que
// history.js/ebdz-latest.js, qui ont le même besoin sur des pages sans cette feuille.
function _importTableHeaderHtml(column, label) {
    const active = importTableSort.column === column;
    const arrow = active ? (importTableSort.direction === 'asc' ? ' ↑' : ' ↓') : ' ↕';
    const style = `cursor:pointer; user-select:none;${active ? ' color:var(--color-accent); font-weight:600;' : ''}`;
    return `<th style="${style}" onclick="setImportTableSort('${column}')">${label}${arrow}</th>`;
}

function _importNameFilterHeaderHtml() {
    const active = importTableSort.column === 'name';
    const arrow = active ? (importTableSort.direction === 'asc' ? ' ↑' : ' ↓') : ' ↕';
    return `<th${active ? ' style="color:var(--color-accent); font-weight:600;"' : ''}><div class="th-filterable-row">` +
        `<span class="th-filterable-label" style="cursor:pointer; user-select:none;" onclick="setImportTableSort('name')">Nom${arrow}</span>` +
        `<span class="th-filterable-filter" onclick="event.stopPropagation()"><span class="th-filterable-icon" onclick="this.nextElementSibling.focus()">${svgIcon('filter')}</span>` +
        `<input type="text" class="series-table-filter-input import-name-filter-input th-filterable-control" value="${escapeHtml(importNameFilter)}" placeholder="Filtrer..." aria-label="Filtrer par nom" oninput="_syncFilterControlActive(this); setImportNameFilter(this.value)"></span>` +
        `</div></th>`;
}
function setImportNameFilter(value) {
    const input = document.activeElement;
    const cursor = input && input.selectionStart != null ? input.selectionStart : String(value || '').length;
    importNameFilter = value || '';
    displayImportFiles();
    requestAnimationFrame(() => {
        const next = document.querySelector('.import-files-table .import-name-filter-input');
        if (next) { next.focus(); next.setSelectionRange(cursor, cursor); }
    });
}
function _importNameMatches(value) { const q = String(importNameFilter || '').trim().toLocaleLowerCase(); return !q || String(value || '').toLocaleLowerCase().includes(q); }

// Type (client): select comme "Possédé"/"Format" dans les tableaux de la bibliothèque,
// pas un champ texte libre. "type should only display what is currently available not
// all the options in clients" - CLIENT_LABELS liste TOUS les clients supportés par l'app
// (8: qBittorrent/rTorrent/Deluge/aMule/Telegram/fourtoutici/Shelfmark/torrent partagé),
// presque toujours plus large que ce qui est réellement présent dans la file d'import à
// un instant donné - availableClientKeys (calculé par l'appelant sur importFiles/
// activeDownloads/pending, voir displayImportFiles) restreint les options à ce qui existe
// vraiment. Calculé sur les données NON filtrées par Nom/Album/Volume - un dropdown Type
// qui rétrécirait tout seul selon un AUTRE filtre actif serait déroutant. La valeur
// actuellement sélectionnée reste toujours proposée même si elle a entre-temps disparu
// des données (évite un select qui "oublie" silencieusement le filtre actif).
function _importTypeFilterHeaderHtml(availableClientKeys) {
    const active = importTableSort.column === 'client';
    const arrow = active ? (importTableSort.direction === 'asc' ? ' ↑' : ' ↓') : ' ↕';
    const keys = new Set(availableClientKeys);
    if (importTypeFilter) keys.add(importTypeFilter);
    const optionsHtml = [...keys]
        .sort((a, b) => (CLIENT_LABELS[a] || a).localeCompare(CLIENT_LABELS[b] || b, 'fr'))
        .map(key => `<option value="${escapeHtml(key)}"${importTypeFilter === key ? ' selected' : ''}>${escapeHtml(CLIENT_LABELS[key] || key)}</option>`)
        .join('');
    return `<th${active ? ' style="color:var(--color-accent); font-weight:600;"' : ''}><div class="th-filterable-row">` +
        `<span class="th-filterable-label" style="cursor:pointer; user-select:none;" onclick="setImportTableSort('client')">Type${arrow}</span>` +
        `<span class="th-filterable-filter" onclick="event.stopPropagation()"><span class="th-filterable-icon" onclick="this.nextElementSibling.focus()">${svgIcon('filter')}</span>` +
        `<select class="series-table-filter-select th-filterable-control" aria-label="Filtrer par type" onchange="_syncFilterControlActive(this); setImportTypeFilter(this.value)"><option value="">Tous</option>${optionsHtml}</select></span>` +
        `</div></th>`;
}
function setImportTypeFilter(value) { importTypeFilter = value || ''; displayImportFiles(); }
function _importTypeMatches(value) { return !importTypeFilter || value === importTypeFilter; }

// Album: pas de tri associé (aucune colonne "album" dans _importFileSortValue, le tri par
// défaut regroupe déjà par série devinée - voir fileGroupTitle/_assignStableOrder), juste
// un filtre texte comme Nom.
function _importAlbumFilterHeaderHtml() {
    return `<th><div class="th-filterable-row">` +
        `<span class="th-filterable-label">Album</span>` +
        `<span class="th-filterable-filter" onclick="event.stopPropagation()"><span class="th-filterable-icon" onclick="this.nextElementSibling.focus()">${svgIcon('filter')}</span>` +
        `<input type="text" class="series-table-filter-input import-album-filter-input th-filterable-control" value="${escapeHtml(importAlbumFilter)}" placeholder="Filtrer..." aria-label="Filtrer par album" oninput="_syncFilterControlActive(this); setImportAlbumFilter(this.value)"></span>` +
        `</div></th>`;
}
function setImportAlbumFilter(value) {
    const input = document.activeElement;
    const cursor = input && input.selectionStart != null ? input.selectionStart : String(value || '').length;
    importAlbumFilter = value || '';
    displayImportFiles();
    requestAnimationFrame(() => {
        const next = document.querySelector('.import-files-table .import-album-filter-input');
        if (next) { next.focus(); next.setSelectionRange(cursor, cursor); }
    });
}
function _importAlbumMatches(value) { const q = String(importAlbumFilter || '').trim().toLocaleLowerCase(); return !q || String(value || '').toLocaleLowerCase().includes(q); }
// Série devinée/assignée pour Album (voir albumCellHtml côté rendu de ligne, même logique):
// le destination.series_title déjà choisi prime, sinon la même série devinée depuis le
// nom de fichier/dossier qu'utilise le regroupement/tri par défaut.
function _importFileAlbumText(file) { return (file.destination && file.destination.series_title) || fileGroupTitle(file); }

function _importVolumeFilterHeaderHtml(availableVolumeLabels) {
    const active = importTableSort.column === 'volume';
    const arrow = active ? (importTableSort.direction === 'asc' ? ' ↑' : ' ↓') : ' ↕';
    const labels = new Set(availableVolumeLabels);
    if (importVolumeFilter) labels.add(importVolumeFilter);
    const optionsHtml = [...labels]
        .sort((a, b) => a.localeCompare(b, 'fr', { numeric: true, sensitivity: 'base' }))
        .map(label => `<option value="${escapeHtml(label)}"${importVolumeFilter === label ? ' selected' : ''}>${escapeHtml(label)}</option>`)
        .join('');
    return `<th${active ? ' style="color:var(--color-accent); font-weight:600;"' : ''}><div class="th-filterable-row">` +
        `<span class="th-filterable-label" style="cursor:pointer; user-select:none;" onclick="setImportTableSort('volume')">Volume${arrow}</span>` +
        `<span class="th-filterable-filter" onclick="event.stopPropagation()"><span class="th-filterable-icon" onclick="this.nextElementSibling.focus()">${svgIcon('filter')}</span>` +
        `<select class="series-table-filter-select th-filterable-control" aria-label="Filtrer par volume" onchange="_syncFilterControlActive(this); setImportVolumeFilter(this.value)"><option value="">Tous</option>${optionsHtml}</select></span>` +
        `</div></th>`;
}
function setImportVolumeFilter(value) { importVolumeFilter = value || ''; displayImportFiles(); }
function _importVolumeMatches(value) { return !importVolumeFilter || value === importVolumeFilter; }
// Même libellé que la cellule Volume affichée (_volumeCellHtml) pour un fichier détecté
// comme intégrale/HS/épisode - "Tome N" sinon, à partir du même repli parsed.volume/
// file.volume_number que _importFileSortValue('volume').
function _importFileVolumeText(file) {
    const parsed = file.parsed || {};
    return volumeTypeLabel({ ...parsed, volume_number: parsed.volume != null ? parsed.volume : file.volume_number });
}
function _importDateValue(value) {
    if (value == null || value === '') return '';
    const d = typeof value === 'number' ? new Date(value < 100000000000 ? value * 1000 : value) : parseDbUtcDate(value);
    return !d || Number.isNaN(d.getTime()) ? '' : d.toLocaleString('fr-FR', { dateStyle: 'short', timeStyle: 'short', timeZone: BULLARR_DISPLAY_TZ });
}
// Cellule Date : « 09/11/26 » puis l'heure en dessous, sans couper la date au milieu.
function _importDateCellHtml(value) {
    if (value == null || value === '') return '—';
    const d = typeof value === 'number' ? new Date(value < 100000000000 ? value * 1000 : value) : parseDbUtcDate(value);
    if (!d || Number.isNaN(d.getTime())) return '—';
    const day = d.toLocaleDateString('fr-FR', { day: '2-digit', month: '2-digit', year: '2-digit', timeZone: BULLARR_DISPLAY_TZ });
    const time = d.toLocaleTimeString('fr-FR', { hour: '2-digit', minute: '2-digit', timeZone: BULLARR_DISPLAY_TZ });
    return `<span class="import-date-day" data-tooltip="${escapeHtml(_importDateValue(value))}">${escapeHtml(day)}</span><span class="import-date-time">${escapeHtml(time)}</span>`;
}
function _importDateRawForFile(file) {
    const id = file?.destination?.tracking_id;
    const pending = id != null ? pendingDownloads.find(p => Number(p.id) === Number(id)) : null;
    return pending?.created_at || file?.mtime;
}
function _importDateRawForActive(item) {
    const pending = item?.tracking_id != null ? pendingDownloads.find(p => Number(p.id) === Number(item.tracking_id)) : null;
    return item?.created_at || pending?.created_at;
}
function _importDateForFile(file) { return _importDateValue(_importDateRawForFile(file)); }
function _importDateForPending(pending) { return _importDateValue(pending?.created_at); }
function _importDateForActive(item) { return _importDateValue(_importDateRawForActive(item)); }

const CLIENT_LOGOS = {
    qbittorrent: '/static/img/qbittorrent-logo.svg',
    rtorrent: '/static/img/rtorrent-logo.svg',
    deluge: '/static/img/deluge-logo.svg',
    amule: '/static/img/emule-logo.svg',
    telegram: '/static/img/telegram-logo.svg',
    packaged: null,
    fourtoutici: '/static/img/fourtoutici-favicon.svg',
    shelfmark: '/static/img/annas-archive-favicon.ico',
    vk: '/static/img/vk-logo.svg'
};
const CLIENT_LABELS = {
    qbittorrent: 'qBittorrent', rtorrent: 'rTorrent', deluge: 'Deluge', amule: 'aMule',
    telegram: 'Telegram', packaged: 'Empaqueté', fourtoutici: 'fourtoutici', shelfmark: 'Shelfmark', vk: 'VK',
    // '/torrents' est partagé entre qBittorrent/rTorrent/Deluge - un fichier déjà sur
    // disque ne peut pas être rattaché avec certitude à l'un des trois (voir client côté
    // serveur, scan_import_directory)
    torrent: 'Torrent'
};

// Icône seule, pas le nom du client ("pour le type met juste l'icone pas besoin du nom") -
// le nom reste consultable via le tooltip au survol.
// "dans import when it is manual process the torrent icon is strange. keep it as a
// torrent" - un fichier déjà sur disque dans le dossier '/torrents' PARTAGÉ (voir
// CLIENT_LABELS ci-dessus) tombait sur l'icône flèche générique svgIcon('download'), faute
// de logo de marque assignable à un client précis (qBittorrent/rTorrent/Deluge, tous les
// trois possibles) - une icône aimant/torrent générique (déjà définie dans icons.js,
// jusqu'ici inutilisée) est un repère bien plus clair que la flèche "téléchargement" (qui
// ne dit rien du TYPE de source) pour ce cas précis. EBDZ n'a pas
// besoin de sa propre entrée ici: un fichier EBDZ passe par eMule/aMule (client='amule',
// déjà son propre logo) - jamais un client 'ebdz' distinct à ce niveau.
// Lien vers la page d'origine de chaque téléchargement suivi (tracking_id -> URL), fourni
// par /api/import/state : « cliquer sur le type pour accéder à la source du téléchargement ».
let importSourceLinks = {};
let importSourceLabels = {};
// Interface web de chaque client de téléchargement (qBittorrent, aMule...), même réponse.
let importClientUrls = {};

function clientBadgeHtml(clientKey, trackingId = null) {
    const label = CLIENT_LABELS[clientKey] || clientKey;
    const sourceUrl = trackingId != null ? importSourceLinks[String(trackingId)] : null;
    const sourceLabel = (trackingId != null && importSourceLabels[String(trackingId)]) || 'Source du téléchargement';
    const logo = CLIENT_LOGOS[clientKey];
    const iconHtml = logo
        ? `<img src="${logo}" alt="" class="torrent-client-logo">`
        : clientKey === 'torrent' ? svgIcon('magnet')
            : clientKey === 'packaged' ? svgIcon('package')
            : svgIcon('download');
    // « un lien pour la source et un lien pour le logiciel de download » : l'icône du
    // client ouvre son interface web, la petite icône lien à côté ouvre la page d'origine.
    const clientUrl = importClientUrls[clientKey];
    const clientHtml = clientUrl && /^https?:\/\//i.test(clientUrl)
        ? `<a href="${escapeHtml(clientUrl)}" target="_blank" rel="noopener noreferrer" class="client-source-link" data-tooltip="Ouvrir ${escapeHtml(label)}" onclick="event.stopPropagation()">${iconHtml}</a>`
        : `<span data-tooltip="${escapeHtml(label)}">${iconHtml}</span>`;
    const sourceHtml = sourceUrl && /^https?:\/\//i.test(sourceUrl)
        ? `<a href="${escapeHtml(sourceUrl)}" target="_blank" rel="noopener noreferrer" class="client-source-link client-source-origin" data-tooltip="${escapeHtml(sourceLabel)}" aria-label="${escapeHtml(sourceLabel)}" onclick="event.stopPropagation()">${svgIcon('external-link')}</a>`
        : '';
    return sourceHtml ? `<span class="client-badge-links">${clientHtml}${sourceHtml}</span>` : clientHtml;
}

// Vocabulaire de statut par client - qBittorrent/Deluge/aMule renvoient des clés/mots
// bruts (souvent en anglais), rTorrent traduit déjà côté serveur (activity/routes.py)
const CLIENT_STATE_LABELS = {
    downloading: 'Téléchargement', stalledDL: 'En attente de pairs', pausedDL: 'En pause', stoppedDL: 'En pause',
    queuedDL: 'En file d’attente', checkingDL: 'Vérification', metaDL: 'Récupération métadonnées',
    error: 'Erreur', missingFiles: 'Fichiers manquants',
    Downloading: 'Téléchargement', Paused: 'En pause', Queued: 'En file d’attente',
    Checking: 'Vérification', Error: 'Erreur', Allocating: 'Allocation',
    Waiting: 'En attente', Hashing: 'Vérification'
};

let activeDownloads = [];

let selectedPendingIds = new Set();
let selectedActiveKeys = new Set();
let selectedIncompatibleFolderKeys = new Set();

function _incompatibleFolderKey(folder) {
    return `${folder.import_root}::${folder.relative_path}`;
}

let expandedPackIds = new Set();

let expandedPackSubfolders = new Set();

function togglePackSubfolder(key) {
    if (expandedPackSubfolders.has(key)) expandedPackSubfolders.delete(key);
    else expandedPackSubfolders.add(key);
    displayImportFiles();
}

function _packFolderSelectableFiles(group) {
    return group.files.filter(({ file }) => !file.validation_error || file.forceImport);
}

function _packFolderAllSelected(group) {
    const files = _packFolderSelectableFiles(group);
    return files.length > 0 && files.every(({ file }) => file.destination ? !!file.selected : !!file._bulkSelected);
}

function toggleSubfolderSelection(pendingId, subfolder, checked) {
    const group = _pendingPackGroups().find(g => g.pending.id === pendingId);
    if (!group) return;
    // Sans le placeholder-archive (is_container): il tombe dans le même groupe racine que
    // les CBZ empaquetés et était sélectionné avec eux (5 au lieu de 4).
    const bySubfolder = _groupPackMembersBySubfolder(group.fileMatches.filter(({ file }) => !file.is_container), group.folderMatches);
    const target = bySubfolder.find(([sf]) => sf === subfolder);
    if (!target) return;
    _packFolderSelectableFiles({ files: target[1].files }).forEach(({ file }) => {
        if (file.destination) file.selected = checked;
        else file._bulkSelected = checked;
    });
    displayImportFiles();
}

// "when adding a new file whatever source. it should be automatically added to import.
// then you can poll to get its status" - distinct de activeDownloads (progression réelle
// sondée en direct chez un client): pendingDownloads vient de active_downloads côté Flask
// (voir mark_download_pending), posé dès qu'un bouton "Ajouter/Télécharger" réussit, avant
// même qu'un sondage client ou un scan de fichiers n'ait eu l'occasion de le découvrir -
// couvre en particulier Telegram, qui n'a par ailleurs aucune ligne dans activeDownloads
// (pas de client à sonder, juste un thread qui tourne).
let pendingDownloads = [];

let anyImportInProgress = false;

let currentlyProcessingFile = null;
let importPaused = false;
let importingFilepaths = new Set();

async function loadActiveDownloads() {
    let volumesToRefresh = [];
    try {
        // Le serveur renvoie un instantané unique contenant la progression du client,
        // active_downloads et les fichiers suivis. Ne pas combiner dans le navigateur
        // des réponses obtenues à des instants différents.
        const response = await _fetchWithTimeout('/api/import/state', {}, 30000);
        const data = await readJsonResponse(response);
        dismissToast('activity-status-timeout');
        activeDownloads = [];
        pendingDownloads = [];
        if (data.success) {
            importSourceLinks = data.source_links || {};
            importSourceLabels = data.source_labels || {};
            importClientUrls = data.client_urls || {};
            for (const client of data.clients) {
                for (const item of client.items) {
                    activeDownloads.push({ clientKey: client.client, item });
                }
            }
            pendingDownloads = data.pending || [];

            const oldByPath = new Map(importFiles.map(file => [file.filepath, file]));
            importFiles = (data.files || []).map(file => {
                const old = oldByPath.get(file.filepath);
                if (!old) return file;
                return Object.assign(file, {
                    selected: old.selected,
                    _bulkSelected: old._bulkSelected,
                    // Préserver une association en cours de modification uniquement si
                    // le serveur n'a pas fourni une destination plus récente pour ce chemin.
                    destination: file.destination || old.destination,
                    manual_override: file.manual_override || old.manual_override,
                    // Tome corrigé à la main (liste, « Autre ») pas encore importé: un
                    // rechargement (Actualiser, début/fin d'un import) ne doit pas l'effacer.
                    ...(old.manual_override ? { parsed: old.parsed, _manualVolume: old._manualVolume } : {}),
                });
            });
            incompatibleFolders = data.incompatible_folders || [];
            currentlyProcessingFile = data.currently_processing || null;
            importPaused = !!data.import_paused;
            importingFilepaths = new Set(data.importing_filepaths || []);
            window.importWaitingFileCount = data.waiting_file_count;
            window.importAwaitingDiscoveryCount = data.awaiting_discovery_count || 0;
            document.dispatchEvent(new CustomEvent('import-state-confirmed', { detail: { waitingFileCount: data.waiting_file_count } }));
            // L'état des fichiers est déjà disponible. Les listes de tomes servent aux
            // menus d'assignation et peuvent remplir ces menus après le premier rendu.
            volumesToRefresh = importFiles.filter(file => file.destination?.series_id != null
                && !file.destination.is_new_series && !_seriesVolumesCache[file.destination.series_id]);
            hasScannedOnce = true;
        }
    } catch (error) {
        if (error.name === 'AbortError') {
            showToast('activity-status-timeout', "Statut des téléchargements lent à répondre - dernières données connues affichées", { icon: 'triangle-alert', autoHideMs: 6000 });
        }
    }
    hasCheckedActiveDownloadsOnce = true;
    displayImportFiles();
    if (volumesToRefresh.length) {
        _ensureVolumesLoadedForFiles(volumesToRefresh).then(() => displayImportFiles());
    }
}

function _renderImportPausedBanner() {
    const banner = document.getElementById('import-paused-banner');
    if (!banner) return;
    if (!importPaused) {
        banner.style.display = 'none';
        banner.innerHTML = '';
        return;
    }
    banner.innerHTML = `${svgIcon('alert-triangle')} <span class="import-banner-text">Import automatique en pause : aucun fichier n'est importé tant que vous ne le reprenez pas (l'import manuel reste possible).</span>
        <button type="button" class="btn-neutral-sm import-banner-action" onclick="resumeImport(this)">Reprendre l'import</button>`;
    banner.style.display = 'flex';
}

async function _postImportControl(url, button) {
    if (button) button.disabled = true;
    try {
        const response = await fetch(url, { method: 'POST' });
        const data = await readJsonResponse(response);
        if (!response.ok || !data.success) throw new Error(data.error || 'Action impossible');
        importPaused = !!data.paused;
        _renderImportPausedBanner();
        if (typeof displayImportFiles === 'function') displayImportFiles();
    } catch (error) {
        if (button) button.disabled = false;
        importNotify('Erreur : ' + error.message);
    }
}

function stopImport(button) {
    return _postImportControl('/api/import/stop', button);
}

function resumeImport(button) {
    return _postImportControl('/api/import/resume', button);
}

const IMPORT_STUCK_SECONDS = 300;

function _pendingVolumeLabel(pending) {
    if (pending.is_oneshot) return 'One Shot';
    return escapeHtml(volumeTypeLabel(pending, '—'));
}

// Factorisé pour être réutilisé par refreshDownloadingProgress (mise à jour EN PLACE
// toutes les 5s d'un téléchargement Telegram encore actif, sans reconstruire toute la
// ligne) - même contenu affiché, un seul endroit à faire évoluer. Voir l'équivalent côté
// activeDownloads: _activeDownloadProgressLabelHtml.
function _pendingProgressLabelHtml(pending) {
    const downloaded = pending.bytes_downloaded || 0;
    const progressPct = Math.min(100, Math.max(0, downloaded * 100 / pending.bytes_total));
    return `${progressPct.toFixed(0)}% · ${formatBytes(downloaded)} / ${formatBytes(pending.bytes_total)}`;
}

// État de la copie locale d'un téléchargement terminé chez son client (voir local_copy_state,
// downloader.py): libellé explicite au lieu d'un « Prêt » qui ne disait pas ce qu'on attend.
function _localCopyStatusHtml(pending) {
    const copy = pending.local_copy;
    if (!copy || pending.status !== 'completed') return null;
    const arrived = `${copy.files} ${pluralize(copy.files, 'fichier')} ${pluralize(copy.files, 'arrivé')}`;
    if (copy.state === 'absent') {
        return `<span style="color:#6c757d; font-weight:600;" data-tooltip="Le téléchargement est terminé chez le client (seedbox), mais ses fichiers n'ont pas encore commencé à arriver sur ce serveur (synchronisation)">${svgIcon('history')} Terminé — en attente de copie</span>`;
    }
    if (copy.state === 'copying') {
        return `<span style="color:#e67e22; font-weight:600;" data-tooltip="Les fichiers arrivent sur ce serveur (synchronisation en cours). L'import démarre une fois la copie terminée">${svgIcon('loader-circle', 'icon-spin')} Copie en cours — ${arrived}</span>`;
    }
    if (copy.state === 'settling') {
        return `<span style="color:#e67e22; font-weight:600;" data-tooltip="Plus aucun fichier n'arrive, mais la copie est très récente : l'import d'un pack attend 2 minutes sans nouvelle arrivée pour ne pas le clore avant ses derniers fichiers">${svgIcon('history')} Copie terminée — import dans quelques minutes (${arrived})</span>`;
    }
    return null;
}

// Le statut « importing » d'un téléchargement est posé au début de chaque fichier et ne
// revient à « completed » qu'à la fin du lot: il restait affiché (« Import en cours ») alors que
// plus rien ne tournait. Un import est réellement en cours seulement si un fichier est réclamé.
function _pendingImportingNow(pending) {
    return pending.status === 'importing' && (importingFilepaths.size > 0 || !!currentlyProcessingFile);
}

// Téléchargement terminé dont le contenu est un dossier de fichiers que Bullarr ne sait pas
// importer (images en vrac): il ne sera jamais repris seul. Retourne le dossier concerné, sauf si
// des fichiers importables du même téléchargement existent déjà.
function _pendingIncompatibleFolder(pending) {
    if (pending.status !== 'completed') return null;
    const folder = incompatibleFolders.find(f => f.pack_download_id === pending.id);
    if (!folder) return null;
    const hasImportable = importFiles.some(file => file.pack_download_id === pending.id
        || (file.destination && file.destination.tracking_id === pending.id));
    return hasImportable ? null : folder;
}

function _incompatibleFolderStatusHtml(folder) {
    const extensions = (folder.sample_extensions || []).join(', ') || 'fichiers inconnus';
    const label = `Dossier de ${folder.file_count || '?'} fichier(s) (${extensions})`;
    return `<span class="import-download-error" data-tooltip="${escapeHtml(label)} : non importable automatiquement - convertir en CBZ puis le placer dans le dossier d'import">${svgIcon('alert-triangle')} Non importable automatiquement</span>`;
}

// Noms venant de clients/sources qui les renvoient déjà échappés (« Tome &amp; Darasse ») :
// entités décodées pour l'affichage seulement (les appels gardent le nom brut).
function _importDisplayName(value) {
    const text = String(value ?? '');
    if (!/&(?:#\d+|#x[0-9a-f]+|[a-z]+);/i.test(text)) return text;
    const area = document.createElement('textarea');
    area.innerHTML = text;
    return area.value;
}

function _pendingDownloadRowHtml(pending) {
    const hasProgress = !!pending.bytes_total;
    const progressPct = hasProgress ? Math.min(100, Math.max(0, (pending.bytes_downloaded || 0) * 100 / pending.bytes_total)) : 0;
    const statusHtml = _pendingImportingNow(pending)
            ? `<div style="font-size:0.85em;">${svgIcon('loader-circle', 'icon-spin')} Import en cours...</div>`
            // "completed currently appears as Prêt even when not actually importable
            // automatically" - needs_volume_correction (get_pending_downloads,
            // downloader.py) distingue un fichier réellement arrivé ET dont le tome est
            // identifié d'un fichier arrivé mais dont le numéro n'a pu être ni suivi ni
            // reparsé depuis le titre - "✓ Prêt" mentait sur ce second cas, l'import
            // automatique ne pouvant de toute façon jamais s'en charger seul. Le crayon
            // (openTrackingEditModal, déjà existant) reste le seul moyen de le corriger.
            : pending.status === 'completed' && pending.needs_volume_correction && pending.needs_series_correction
            ? `<span class="import-download-error" data-tooltip="Ni la série ni le numéro de tome n'ont pu être identifiés - rattachement manuel nécessaire (crayon)">${svgIcon('alert-triangle')} Série et tome à préciser</span>`
            : pending.status === 'completed' && pending.needs_volume_correction
            ? `<span class="import-download-error" data-tooltip="Le numéro de tome n'a pas pu être identifié - correction manuelle nécessaire (crayon)">${svgIcon('alert-triangle')} Tome à préciser</span>`
            : _pendingIncompatibleFolder(pending)
            ? _incompatibleFolderStatusHtml(_pendingIncompatibleFolder(pending))
            : pending.status === 'completed' && pending.needs_series_correction
            ? `<span class="import-download-error" data-tooltip="Aucune série identifiée pour ce téléchargement - le scan automatique ne peut pas le reprendre, rattachement manuel nécessaire (crayon)">${svgIcon('alert-triangle')} Série à préciser</span>`
            : _localCopyStatusHtml(pending) && !pending.awaiting_closure
            ? _localCopyStatusHtml(pending)
            : pending.status === 'completed' && pending.awaiting_closure
            ? `<span style="color:var(--color-success); font-weight:600;" data-tooltip="Tous les fichiers de ce pack ont été traités - il disparaîtra au prochain passage de la clôture automatique (quelques minutes)">${svgIcon('check-check')} Traité — clôture automatique</span>`
            : pending.status === 'completed'
            ? `<span style="color:var(--color-success); font-weight:600;" data-tooltip="Téléchargement terminé - repris automatiquement au prochain passage de l'import (quelques secondes)">${svgIcon('check')} Téléchargé — import automatique sous peu</span>`
            : pending.exhausted
                ? `<span class="import-download-error">${svgIcon('alert-triangle')} Échec — relance manuelle</span>`
            : pending.paused
                ? `<div style="font-size:0.85em;">${svgIcon('pause')} En pause</div>`
            : hasProgress
                ? `
                    <div style="height:6px; background:var(--color-surface-alt); border:1px solid var(--color-border); border-radius:3px; overflow:hidden;">
                        <div class="pending-download-progress-fill" style="height:100%; width:${progressPct}%; background:var(--color-accent);"></div>
                    </div>
                    <div class="pending-download-progress-label" style="font-size:0.8em; margin-top:2px;">${_pendingProgressLabelHtml(pending)}</div>
                `
                : pending.client === 'telegram'
                    ? `<div style="font-size:0.85em;">${svgIcon('loader-circle', 'icon-spin')} En attente de téléchargement...</div>`
                    : `<div style="font-size:0.85em;">${svgIcon('loader-circle', 'icon-spin')} En attente...</div>`;
    return `
        <tr${hasProgress ? ` data-pending-key="${pending.id}"` : ''}>
            <td><input type="checkbox" class="import-file-select" data-pending-id="${pending.id}" ${selectedPendingIds.has(pending.id) ? 'checked' : ''} onchange="togglePendingRowSelection(${pending.id}, this.checked)" data-tooltip="Sélectionner (assigner une série, supprimer…)"></td>
            <td class="import-date-cell">${_importDateCellHtml(pending?.created_at)}</td>
            <td>${clientBadgeHtml(pending.client, pending.id)}</td>
            <td>
                <div class="import-dl-name" data-tooltip="${escapeHtml(_importDisplayName(pending.title))}">${escapeHtml(_importDisplayName(pending.title))}</div>
                ${pending.already_owned ? `<div style="font-size:0.78em; color:var(--color-text-muted);" data-tooltip="Ce tome est déjà dans la bibliothèque (autre source) : ce téléchargement le remplacera ou sera ignoré comme doublon.">déjà possédé</div>` : ''}
            </td>
            <td>${_seriesCellHtml(pending.series_id, pending.series_title)}</td>
            <td>${_pendingVolumeLabel(pending)}</td>
            <td class="import-ext-cell" style="text-align:center; text-transform:uppercase; color:var(--color-text-muted); font-size:0.85em; white-space:nowrap;">${escapeHtml(_importFileExtension({ filename: pending.title }))}</td>
            <td style="text-align:center; min-width:110px;">
                ${statusHtml}
                <div class="import-dl-actions">
                ${pending.exhausted ? `<button class="btn-icon-only" onclick="retryTelegramDownload(${pending.id}, this)" data-tooltip="Relancer manuellement (budget de tentatives automatiques épuisé)">${svgIcon('refresh-cw')}</button>` : ''}
                ${_pendingQueueButtonsHtml(pending)}
                <button class="btn-icon-only" onclick="openTrackingEditModal(${pending.id}, ${pending.series_id ?? 'null'}, ${pending.volume_number ?? 'null'}, '${escapeForAttribute(pending.title)}', {is_integral: ${!!pending.is_integral}, integral_number: ${pending.integral_number ?? 'null'}, is_hs: ${!!pending.is_hs}, hs_number: ${pending.hs_number ?? 'null'}, is_episode: ${!!pending.is_episode}, episode_number: ${pending.episode_number ?? 'null'}, special_volume_id: ${pending.is_special ? (pending.volume_id ?? 'null') : 'null'}})" data-tooltip="Corriger la série/le tome suivis pour ce téléchargement">${svgIcon('pencil')}</button>
                <button class="btn-icon-only" onclick="removePendingDownload(${pending.id}, this)" data-tooltip="Retirer et annuler le téléchargement chez le client (si retrouvé)">${svgIcon('trash-2')}</button>
                </div>
            </td>
        </tr>
    `;
}

function togglePendingRowSelection(id, checked) {
    if (checked) selectedPendingIds.add(id); else selectedPendingIds.delete(id);
    const group = _pendingPackGroups().find(g => g.pending.id === id);
    if (group) {
        group.fileMatches.forEach(({ file }) => { if (!file.is_container) file.selected = checked; });
        displayImportFiles();
        return;
    }
    updateImportStats();
}

function toggleIncompatibleFolderSelection(folderKey, checked) {
    if (checked) selectedIncompatibleFolderKeys.add(folderKey); else selectedIncompatibleFolderKeys.delete(folderKey);
    updateImportStats();
}

// Un client par clé (voir CLIENT_LABELS) - endpoint dédié par client puisque chacun a son
// propre protocole de suppression (REST/XML-RPC/JSON-RPC/CLI, voir les routes /remove
// correspondantes) ; Telegram n'a pas d'entrée ici, un téléchargement Telegram n'a pas de
// vraie progression interrogeable (juste présent/absent, voir pendingDownloads/
// _pendingDownloadRowHtml plus haut - pas un item de activeDownloads, donc jamais
// concerné par la suppression qui suppose un id de client réel).
const CLIENT_REMOVE_ENDPOINTS = {
    qbittorrent: '/api/qbittorrent/remove',
    rtorrent: '/api/rtorrent/remove',
    deluge: '/api/deluge/remove',
    amule: '/api/emule/remove',
    shelfmark: '/api/shelfmark/remove'
};

async function deleteActiveDownload(clientKey, id, trackingId, button) {
    const endpoint = CLIENT_REMOVE_ENDPOINTS[clientKey];
    if (!endpoint || !id) return;
    if (!confirm('Supprimer ce téléchargement en cours (et ses données déjà téléchargées) ?')) return;

    if (button) button.disabled = true;
    try {
        const response = await fetch(endpoint, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ id })
        });
        const data = await readJsonResponse(response);
        if (!data.success) {
            importNotify('Erreur : ' + (data.error || 'Erreur inconnue'));
            if (button) button.disabled = false;
            return;
        }
        if (trackingId != null) {
            await fetch('/api/activity/pending/remove', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ id: trackingId })
            }).catch(() => {});
        }
        await loadActiveDownloads();
    } catch (error) {
        importNotify('Erreur de connexion : ' + error.message);
        if (button) button.disabled = false;
    }
}

async function removePendingDownload(downloadId, button) {
    if (!confirm('Retirer cette ligne et annuler le téléchargement chez le client (fichiers partiels supprimés) ?')) return;
    if (button) button.disabled = true;

    try {
        const response = await fetch('/api/activity/pending/remove', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ id: downloadId })
        });
        const data = await readJsonResponse(response);
        if (!data.success) {
            importNotify('Erreur : ' + (data.error || 'Erreur inconnue'));
            if (button) button.disabled = false;
            return;
        }
        if (!data.cancelled_at_client) {
            showToast('pending-remove-' + downloadId, 'Ligne retirée - aucun téléchargement correspondant retrouvé chez le client (probablement déjà terminé/annulé)', { icon: 'info', autoHideMs: 6000 });
        }
        await loadActiveDownloads();
    } catch (error) {
        importNotify('Erreur de connexion : ' + error.message);
        if (button) button.disabled = false;
    }
}

async function _deleteImportFileRequest(file) {
    const response = await fetch('/api/import/file', {
        method: 'DELETE',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            import_root: file.import_root,
            relative_path: file.relative_path,
            filename: file.filename,
            client: file.client,
            tracking_id: file.destination?.tracking_id ?? file.pack_download_id
        })
    });
    return readJsonResponse(response);
}

async function _deleteIncompatibleFolderRequest(importRoot, relativePath) {
    const response = await fetch('/api/import/incompatible-folder', {
        method: 'DELETE',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ import_root: importRoot, relative_path: relativePath })
    });
    return readJsonResponse(response);
}

// Valide à la main qu'un pack-archive est terminé (volumes empaquetés puis importés): le
// pack disparaît de /import. L'archive n'est jamais supprimée du disque.
async function completePackGroup(downloadId, containerIndices, button) {
    const containers = containerIndices.map(i => importFiles[i]).filter(Boolean);
    const group = _pendingPackGroups().find(g => g.pending.id === downloadId);
    const remaining = group ? group.fileMatches.filter(({ file }) => !file.is_container).length : 0;
    const warning = remaining > 0
        ? `\n\n⚠️ ${remaining} volume${remaining > 1 ? 's' : ''} empaqueté${remaining > 1 ? 's' : ''} ${remaining > 1 ? 'sont' : 'est'} encore dans la liste, non importé${remaining > 1 ? 's' : ''}.`
        : '';
    if (!confirm(`Valider ce pack comme terminé ? Il disparaîtra de la page Import.${warning}`)) return;
    if (button) button.disabled = true;
    try {
        const response = await fetch('/api/import/pack/complete', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ download_id: downloadId, archive_paths: containers.map(f => f.filepath) })
        });
        const data = await readJsonResponse(response);
        if (!response.ok || !data.success) throw new Error(data.error || 'Validation impossible');
        containers.forEach(file => {
            const idx = importFiles.indexOf(file);
            if (idx !== -1) importFiles.splice(idx, 1);
        });
        expandedPackIds.delete(downloadId);
        updateImportStats();
        await loadActiveDownloads();
    } catch (error) {
        importNotify('Erreur : ' + error.message);
        if (button) button.disabled = false;
    }
}

async function removePendingPack(downloadId, fileIndices, folderIndices, button) {
    const totalItems = fileIndices.length + folderIndices.length;
    // Figés par RÉFÉRENCE ici, avant le premier await - un scan de fond
    // (refreshImportFilesQuietly, sur un minuteur indépendant) peut reconstruire
    // importFiles/incompatibleFolders pendant que cette fonction attend une réponse
    // réseau entre deux suppressions ; ré-indexer par fileIndices[i]/importFiles[index] à
    // ce moment-là supprimerait potentiellement un AUTRE fichier que celui confirmé par
    // l'utilisateur (les entrées survivantes gardent leur identité d'objet à travers un
    // merge, voir Object.assign(f, ...) dans refreshImportFilesQuietly, donc retrouver ces
    // mêmes objets par référence plus bas reste fiable même après un merge entre-temps).
    const filesToDelete = fileIndices.map(i => importFiles[i]).filter(Boolean);
    const foldersToDelete = folderIndices.map(i => incompatibleFolders[i]).filter(Boolean);
    const namesToDelete = [
        ...filesToDelete.map(f => f.filename),
        ...foldersToDelete.map(f => f.folder_name),
    ];
    if (!confirm(`Supprimer ce pack ET ${totalItems} ${pluralize(totalItems, 'fichier')}/${pluralize(totalItems, 'dossier')} déjà arrivé${pluralize(totalItems, '', 's')} sur disque ? Cette action est irréversible.\n\n${namesToDelete.join('\n')}`)) return;
    if (button) button.disabled = true;

    try {
        const response = await fetch('/api/activity/pending/remove', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ id: downloadId })
        });
        const data = await readJsonResponse(response);
        if (!data.success) {
            importNotify('Erreur : ' + (data.error || 'Erreur inconnue'));
            if (button) button.disabled = false;
            return;
        }

        const failures = [];
        for (const file of filesToDelete) {
            try {
                const fdata = await _deleteImportFileRequest(file);
                if (fdata.success) {
                    const idx = importFiles.indexOf(file);
                    if (idx !== -1) importFiles.splice(idx, 1);
                } else failures.push(file.filename);
            } catch (e) {
                failures.push(file.filename);
            }
        }
        for (const folder of foldersToDelete) {
            try {
                const fdata = await _deleteIncompatibleFolderRequest(folder.import_root, folder.relative_path);
                if (fdata.success) {
                    // incompatibleFolders est REMPLACÉ en bloc (pas fusionné par référence
                    // comme importFiles) par refreshImportFilesQuietly - indexOf peut donc
                    // ne plus retrouver cet objet précis après un scan de fond entre-temps ;
                    // rien de grave, un scan/rafraîchissement suivant réaligne l'affichage.
                    const idx = incompatibleFolders.indexOf(folder);
                    if (idx !== -1) incompatibleFolders.splice(idx, 1);
                } else failures.push(folder.relative_path);
            } catch (e) {
                failures.push(folder.relative_path);
            }
        }

        if (failures.length > 0) {
            importNotify(`Pack retiré, mais ${failures.length} ${pluralize(failures.length, 'élément')} n'${pluralize(failures.length, "a", "ont")} pas pu être ${pluralize(failures.length, 'supprimé')}:\n${failures.join('\n')}`, 'warning');
        }

        updateImportStats();
        await loadActiveDownloads();
    } catch (error) {
        importNotify('Erreur de connexion : ' + error.message);
        if (button) button.disabled = false;
    }
}

// "3-retry budget ? do something if this exceed the amount. like manual retry in
// import" - une ligne exhausted (voir get_pending_downloads/downloader.py) ne sera plus
// jamais retentée automatiquement, ce bouton est son seul recours. Repart avec un budget
// de tentatives neuf côté serveur (voir retry_telegram_download, telegram_channels/
// routes.py).
async function retryTelegramDownload(downloadId, button) {
    if (button) button.disabled = true;

    try {
        const response = await fetch(`/api/telegram-channels/retry/${downloadId}`, { method: 'POST' });
        const data = await readJsonResponse(response);
        if (!data.success) {
            importNotify('Erreur : ' + (data.error || 'Erreur inconnue'));
            if (button) button.disabled = false;
            return;
        }
        await loadActiveDownloads();
    } catch (error) {
        importNotify('Erreur de connexion : ' + error.message);
        if (button) button.disabled = false;
    }
}

function toggleActiveRowSelection(clientKey, id, checked) {
    const key = `${clientKey}:${id}`;
    if (checked) selectedActiveKeys.add(key); else selectedActiveKeys.delete(key);
    updateImportStats();
}

// Factorisé hors de _activeDownloadRowHtml pour être réutilisé par
// refreshDownloadingProgress (mise à jour EN PLACE toutes les 5s, sans reconstruire toute
// la ligne) - même contenu affiché, un seul endroit à faire évoluer.
function _activeDownloadSizeText(item) {
    return item.size_bytes
        ? `${formatBytes(item.downloaded_bytes || 0)} / ${formatBytes(item.size_bytes)}`
        : (item.downloaded_bytes ? formatBytes(item.downloaded_bytes) : null);
}

function _activeDownloadSizeLineHtml(item) {
    const sizeText = _activeDownloadSizeText(item);
    return sizeText || item.speed_bytes_s
        ? `${sizeText || ''}${item.speed_bytes_s ? `${sizeText ? ' · ' : ''}${formatBytes(item.speed_bytes_s)}/s` : ''}`
        : '';
}

function _activeDownloadProgressLabelHtml(item) {
    const stateLabel = CLIENT_STATE_LABELS[item.state] || item.state || '—';
    const progress = Math.min(100, Math.max(0, item.progress || 0));
    const etaText = formatEta(item.eta_seconds);
    const seriesValidationText = item.series_id == null ? ' · attente validation manuelle de la série' : '';
    return `${progress.toFixed(1)}% · ${escapeHtml(stateLabel)}${etaText ? ` · ${etaText}` : ''}${seriesValidationText}`;
}

function _activeDownloadKey(clientKey, item) {
    return item.id != null ? `${clientKey}:${item.id}` : null;
}

function _activeDownloadRowHtml({ clientKey, item }) {
    const progress = Math.min(100, Math.max(0, item.progress || 0));
    const deleteButtonHtml = item.id
        ? `<button class="btn-icon-only" onclick="deleteActiveDownload('${escapeForAttribute(clientKey)}', '${escapeForAttribute(String(item.id))}', ${item.tracking_id ?? 'null'}, this)" data-tooltip="Supprimer ce téléchargement">${svgIcon('trash-2')}</button>`
        : '';
    const editButtonHtml = item.tracking_id != null
        ? `<button class="btn-icon-only" onclick="openTrackingEditModal(${item.tracking_id}, ${item.series_id ?? 'null'}, ${item.volume_number ?? 'null'}, '${escapeForAttribute(item.name)}', {is_integral: ${!!item.is_integral}, integral_number: ${item.integral_number ?? 'null'}, is_hs: ${!!item.is_hs}, hs_number: ${item.hs_number ?? 'null'}, is_episode: ${!!item.is_episode}, episode_number: ${item.episode_number ?? 'null'}, special_volume_id: ${item.is_special ? (item.volume_id ?? 'null') : 'null'}})" data-tooltip="Corriger la série/le tome suivis pour ce téléchargement">${svgIcon('pencil')}</button>`
        : '';
    const activeKey = _activeDownloadKey(clientKey, item);
    const selectCheckboxHtml = activeKey
        ? `<input type="checkbox" class="import-file-select" data-active-client="${escapeForAttribute(clientKey)}" data-active-id="${escapeForAttribute(String(item.id))}" ${selectedActiveKeys.has(activeKey) ? 'checked' : ''} onchange="toggleActiveRowSelection('${escapeForAttribute(clientKey)}', '${escapeForAttribute(String(item.id))}', this.checked)" data-tooltip="Sélectionner (assigner une série, supprimer…)">`
        : '';
    // data-active-key: "make the update for the download a 5s but only for the
    // downloading files" - identifiant stable retrouvé par refreshDownloadingProgress
    // pour mettre à jour SEULEMENT la barre/le texte de progression de cette ligne
    // précise, sans reconstruire toute la ligne ni le tableau (voir son commentaire).
    return `
        <tr${activeKey ? ` data-active-key="${escapeHtml(activeKey)}"` : ''}>
            <td>${selectCheckboxHtml}</td>
            <td class="import-date-cell">${_importDateCellHtml(_importDateRawForActive(item))}</td>
            <td>${clientBadgeHtml(clientKey, item.tracking_id)}</td>
            <td>
                <div class="import-dl-name" data-tooltip="${escapeHtml(_importDisplayName(item.name))}">${escapeHtml(_importDisplayName(item.name))}</div>
                <div class="active-download-size-line" style="font-size:0.9em;">${_activeDownloadSizeLineHtml(item)}</div>
            </td>
            <td>${_seriesCellHtml(item.series_id, item.series_title)}</td>
            <td>${_pendingVolumeLabel(item)}</td>
            <td class="import-ext-cell" style="text-align:center; text-transform:uppercase; color:var(--color-text-muted); font-size:0.85em; white-space:nowrap;">${escapeHtml(_importFileExtension({ filename: item.name }))}</td>
            <td style="text-align:center; min-width:110px;">
                <div style="height:6px; background:var(--color-surface-alt); border:1px solid var(--color-border); border-radius:3px; overflow:hidden;">
                    <div class="active-download-progress-fill" style="height:100%; width:${progress}%; background:var(--color-accent);"></div>
                </div>
                <div class="active-download-progress-label" style="font-size:0.8em; margin-top:2px;">${_activeDownloadProgressLabelHtml(item)}</div>
                <div class="import-dl-actions">${_activeQueueButtonsHtml(clientKey, item)}${editButtonHtml}${deleteButtonHtml}</div>
            </td>
        </tr>
    `;
}

// « Télécharger en premier » / pause / reprise (POST /api/activity/download-control):
// Telegram (file de Bullarr), qBittorrent (file d'attente, stop/start) et aMule (priorité
// haute, pause/resume). rTorrent/Deluge: pas de bouton.
const DOWNLOAD_CONTROL_CLIENTS = new Set(['telegram', 'qbittorrent', 'amule']);
const PAUSED_CLIENT_STATES = new Set(['pausedDL', 'stoppedDL', 'Paused']);

function _downloadControlButtonsHtml(target, paused, topLabel) {
    const arg = escapeForAttribute(JSON.stringify(target));
    const pauseButton = paused
        ? `<button class="btn-icon-only" onclick="controlDownload('${arg}', 'resume', this)" data-tooltip="Reprendre le téléchargement">${svgIcon('play')}</button>`
        : `<button class="btn-icon-only" onclick="controlDownload('${arg}', 'pause', this)" data-tooltip="Mettre le téléchargement en pause">${svgIcon('pause')}</button>`;
    return `<button class="btn-icon-only" onclick="controlDownload('${arg}', 'top', this)" data-tooltip="${topLabel}">${svgIcon('arrow-up-to-line')}</button>${pauseButton}`;
}

function _pendingQueueButtonsHtml(pending) {
    if (pending.client !== 'telegram' || pending.status !== 'pending' || pending.exhausted) return '';
    return _downloadControlButtonsHtml({ client: 'telegram', tracking_id: pending.id }, pending.paused,
        'Télécharger ce fichier en premier (passe devant les autres téléchargements Telegram)');
}

function _activeQueueButtonsHtml(clientKey, item) {
    if (!DOWNLOAD_CONTROL_CLIENTS.has(clientKey) || !item.id) return '';
    const topLabel = clientKey === 'amule'
        ? 'Priorité haute dans aMule (aMule n\'a pas de file ordonnée)'
        : 'Télécharger en premier (tête de la file d\'attente qBittorrent)';
    return _downloadControlButtonsHtml({ client: clientKey, id: String(item.id), tracking_id: item.tracking_id ?? null },
        PAUSED_CLIENT_STATES.has(item.state), topLabel);
}

async function controlDownload(targetJson, action, button) {
    const target = JSON.parse(targetJson);
    if (button) button.disabled = true;
    try {
        const response = await fetch('/api/activity/download-control', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ ...target, action }),
        });
        const data = await readJsonResponse(response);
        if (!response.ok || !data.success) throw new Error(data.error || 'Action impossible');
        const labels = { top: 'Passé en premier', pause: 'Téléchargement mis en pause', resume: 'Téléchargement repris' };
        showToast('download-control', labels[action], { icon: 'check', autoHideMs: 3000 });
        await loadActiveDownloads();
    } catch (error) {
        showToast('download-control', error.message, { icon: 'circle-x', autoHideMs: 6000 });
        if (button) button.disabled = false;
    }
}

// Ordre par défaut: les téléchargements passés « en premier » tout en haut (le dernier
// remonté d'abord), puis l'ordre habituel (en attente, puis en cours chez un client).
function _prioritizedDownloadRowsHtml(pendingEntries, activeEntries) {
    const prioritized = [...pendingEntries, ...activeEntries]
        .filter(entry => entry.priority > 0)
        .sort((a, b) => b.priority - a.priority);
    const rest = [...pendingEntries, ...activeEntries].filter(entry => !(entry.priority > 0));
    return [...prioritized, ...rest].map(entry => entry.html).join('');
}

// Série par id, toutes bibliothèques confondues. Table calculée une fois et refaite
// seulement quand librariesSeriesMap change (remplacée ou séries ajoutées): appelée pour
// chaque ligne à chaque rendu, l'ancien Object.values(...).flat().find() parcourait toutes
// les séries de toutes les bibliothèques à chaque fois.
let _seriesByIdCache = { source: null, count: -1, byId: new Map() };

function _findSeriesById(seriesId) {
    if (seriesId == null || seriesId === '') return null;
    const lists = Object.values(librariesSeriesMap);
    const count = lists.reduce((total, list) => total + (list?.length || 0), 0);
    if (_seriesByIdCache.source !== librariesSeriesMap || _seriesByIdCache.count !== count) {
        const byId = new Map();
        lists.forEach(list => (list || []).forEach(series => byId.set(String(series.id), series)));
        _seriesByIdCache = { source: librariesSeriesMap, count, byId };
    }
    return _seriesByIdCache.byId.get(String(seriesId)) || null;
}

// Colonne Album de toutes les lignes de /import (fichier, en attente, en cours, pack):
// série (lien vers sa fiche) puis lien Bédéthèque (celui de la série en base, ou
// bedethequeUrl pour une nouvelle série déjà matchée), puis extraHtml (boutons).
function _seriesCellHtml(seriesId, seriesTitle, { bedethequeUrl = null, extraHtml = '' } = {}) {
    if (!seriesTitle) return '—';
    const titleHtml = seriesId
        ? `<a href="/series/${seriesId}" class="import-series-link" title="Voir la fiche de cette série">${escapeHtml(seriesTitle)}</a>`
        : escapeHtml(seriesTitle);
    const series = _findSeriesById(seriesId);
    const url = bedethequeUrl || series?.bedetheque_url;
    const bedethequeHtml = url
        ? `<a href="${escapeHtml(url)}" target="_blank" rel="noopener" class="import-bedetheque-link" onclick="event.stopPropagation()" title="Voir la fiche Bédéthèque de « ${escapeHtml(series?.title || seriesTitle)} »"><img src="/static/img/bedetheque-logo.png" alt="Bédéthèque"></a>`
        : '';
    return `<div class="import-series-cell"><span class="import-series-cell-title">${titleHtml}</span>${bedethequeHtml}${extraHtml}</div>`;
}

let trackingEditId = null;
// Spécial suivi au moment d'ouvrir la modale (voir _loadTrackingEditVolumes).
let trackingEditSpecialId = null;

function openTrackingEditModal(trackingId, seriesId, volumeNumber, filename, typeMeta = null) {
    trackingEditId = trackingId;
    document.getElementById('tracking-edit-file-name').textContent = `Fichier: ${filename}`;
    _seriesComboboxHints['tracking-edit-series-search'] = filename;
    _populateTrackingEditModal(seriesId, volumeNumber, typeMeta);
    document.getElementById('tracking-edit-modal').classList.add('active');
    _refreshLibrariesInBackground(
        'tracking-edit-modal', 'tracking-edit-library', 'tracking-edit-series',
        () => _populateTrackingEditModal(seriesId, volumeNumber, typeMeta)
    );
}

function _populateTrackingEditModal(seriesId, volumeNumber, typeMeta = null) {
    const librarySelect = document.getElementById('tracking-edit-library');
    librarySelect.innerHTML = '<option value="">-- Sélectionner une bibliothèque --</option>' +
        allLibraries.map(lib => `<option value="${lib.id}">${escapeHtml(lib.name)}</option>`).join('');
    trackingEditSpecialId = typeMeta?.special_volume_id ?? null;
    const initialType = trackingEditSpecialId != null ? 'special' : typeMeta?.is_integral ? 'integral'
        : typeMeta?.is_hs ? 'hs' : typeMeta?.is_episode ? 'episode' : 'volume';
    const initialNumber = initialType === 'integral' ? typeMeta?.integral_number
        : initialType === 'hs' ? typeMeta?.hs_number
        : initialType === 'episode' ? typeMeta?.episode_number : volumeNumber;
    document.getElementById('tracking-edit-volume').value = initialNumber != null ? initialNumber : '';
    document.getElementById('tracking-edit-type').value = initialType;
    _onTrackingEditTypeChange();

    document.getElementById('tracking-edit-library-group').style.display = allLibraries.length === 1 ? 'none' : '';

    // Pré-sélectionne la bibliothèque/série déjà suivies (si connues) - retrouve la
    // bibliothèque via librariesSeriesMap plutôt qu'un appel réseau, déjà chargé en
    // mémoire au chargement de la page (voir loadAllLibraries).
    if (seriesId != null) {
        const libraryId = Object.keys(librariesSeriesMap).find(
            libId => (librariesSeriesMap[libId] || []).some(s => s.id === seriesId)
        ) || (allLibraries.length === 1 ? String(allLibraries[0].id) : null);
        if (libraryId) {
            librarySelect.value = libraryId;
            _loadTrackingEditSeries();
            document.getElementById('tracking-edit-series').value = String(seriesId);
            syncSeriesComboboxDisplay('tracking-edit-series-search', 'tracking-edit-series');
            _loadTrackingEditVolumes();
        }
    } else if (allLibraries.length === 1) {
        librarySelect.value = allLibraries[0].id;
        _loadTrackingEditSeries();
    }
}

function closeTrackingEditModal() {
    document.getElementById('tracking-edit-modal').classList.remove('active');
    document.getElementById('tracking-edit-library').value = '';
    document.getElementById('tracking-edit-series').innerHTML = '<option value="">-- Sélectionner une série --</option>';
    document.getElementById('tracking-edit-series-search').value = '';
    _closeSeriesCombobox();
    document.getElementById('tracking-edit-new-series-name-group').style.display = 'none';
    document.getElementById('tracking-edit-new-series-name').value = '';
    document.getElementById('tracking-edit-volume-select').innerHTML = '<option value="">-- Tomes connus de la série --</option>';
    document.getElementById('tracking-edit-type').value = 'volume';
    document.getElementById('tracking-edit-volume').value = '';
    document.getElementById('tracking-edit-volume-group').style.display = '';
    trackingEditId = null;
    trackingEditSpecialId = null;
}

function _loadTrackingEditSeries() {
    const libraryId = document.getElementById('tracking-edit-library').value;
    const seriesSelect = document.getElementById('tracking-edit-series');
    const series = librariesSeriesMap[libraryId] || [];
    // "toujours pas creer une nouvelle série. est-ce que c'est 2 implementations
    // différentes?" - même option "__new__" que #select-destination-modal (voir
    // loadLibrarySeries), un téléchargement encore en cours peut très bien viser une
    // série qui n'existe pas encore.
    seriesSelect.innerHTML = '<option value="">-- Sélectionner une série --</option>' +
        '<option value="__new__">+ Créer une nouvelle série</option>' +
        series.map(s => `<option value="${s.id}">${escapeHtml(s.title)}</option>`).join('');
    document.getElementById('tracking-edit-volume-select').innerHTML = '<option value="">-- Tomes connus de la série --</option>';
    document.getElementById('tracking-edit-new-series-name-group').style.display = 'none';
    document.getElementById('tracking-edit-new-series-name').value = '';
    // seriesSelect.innerHTML vient d'être reconstruit (donc remis à '' - "Sélectionner
    // une série") - garde le champ texte visible du combobox (voir openSeriesCombobox)
    // aligné dessus, même raisonnement que loadLibrarySeries côté select-destination-modal.
    syncSeriesComboboxDisplay('tracking-edit-series-search', 'tracking-edit-series');
}

// Bascule l'affichage du champ "Nom de la nouvelle série" (voir _loadTrackingEditSeries)
// et charge les tomes connus sinon - même rôle que le onchange programmatique de
// #destination-series (loadLibrarySeries côté select-destination-modal), mais câblé en
// dur ici puisque #tracking-edit-series n'a pas besoin du reste de cette logique
// (pas de "nouvelle série de ce lot", pas de tome override).
function _onTrackingEditSeriesChange() {
    const value = document.getElementById('tracking-edit-series').value;
    const newSeriesGroup = document.getElementById('tracking-edit-new-series-name-group');
    if (value === '__new__') {
        newSeriesGroup.style.display = 'block';
        const nameInput = document.getElementById('tracking-edit-new-series-name');
        if (!nameInput.value) {
            nameInput.value = _seriesNameGuessFromFilename(_seriesComboboxHints['tracking-edit-series-search']);
            nameInput.dispatchEvent(new Event('input'));
        }
        document.getElementById('tracking-edit-volume-select').innerHTML = '<option value="">-- Tomes connus de la série --</option>';
    } else {
        newSeriesGroup.style.display = 'none';
        _loadTrackingEditVolumes();
    }
}

// Choisir un tome connu pré-remplit le type et le champ numéro libre ci-dessous (qui
// reste éditable pour un tome pas encore listé, ex: hors-série tout juste annoncé).
// Valeur d'option « type:numéro » (volume/integral/hs/episode) ou « special:<id> » :
// un spécial n'a pas de numéro, seul son id le désigne (voir saveTrackingEdit).
function _applyTrackingEditVolumeSelection() {
    const select = document.getElementById('tracking-edit-volume-select');
    if (select.value === '') return;
    const [type, value] = select.value.split(':');
    document.getElementById('tracking-edit-type').value = type;
    document.getElementById('tracking-edit-volume').value = type === 'special' ? '' : value;
    _onTrackingEditTypeChange();
}

function _onTrackingEditTypeChange() {
    const type = document.getElementById('tracking-edit-type').value;
    // Un spécial se choisit uniquement dans la liste : pas de numéro libre.
    document.getElementById('tracking-edit-volume').style.display = type === 'special' ? 'none' : '';
    const select = document.getElementById('tracking-edit-volume-select');
    if (type !== 'special' && select.value.startsWith('special:')) select.value = '';
}

function _trackingEditOptionValue(v) {
    if (v.is_special) return `special:${v.id}`;
    if (v.is_integral) return `integral:${v.integral_number ?? ''}`;
    if (v.is_hs) return `hs:${v.hs_number ?? ''}`;
    if (v.is_episode) return `episode:${v.episode_number ?? ''}`;
    return v.volume_number != null && !v.is_bis ? `volume:${v.volume_number}` : null;
}

async function _loadTrackingEditVolumes() {
    const seriesId = document.getElementById('tracking-edit-series').value;
    const select = document.getElementById('tracking-edit-volume-select');
    const group = document.getElementById('tracking-edit-volume-group');
    select.innerHTML = '<option value="">-- Tomes connus de la série --</option>';
    if (!seriesId) {
        group.style.display = '';
        return;
    }

    const series = _findSeriesById(seriesId);
    if (series && series.is_oneshot) {
        group.style.display = 'none';
        document.getElementById('tracking-edit-volume').value = '';
        return;
    }
    group.style.display = '';

    try {
        const response = await fetch(`/api/series/${seriesId}/volumes`);
        const volumes = await readJsonResponse(response, { expectArray: true });
        // « je peux pas choisir spéciaux » : tous les tomes connus (intégrales, HS,
        // épisodes et spéciaux compris), pas seulement les tomes numérotés.
        const seen = new Set();
        const options = volumes.map(v => ({ v, value: _trackingEditOptionValue(v) }))
            .filter(({ value }) => value && !seen.has(value) && seen.add(value));
        select.innerHTML = '<option value="">-- Tomes connus de la série --</option>' +
            options.map(({ v, value }) => `<option value="${escapeHtml(value)}">${escapeHtml(_bdVolumeOptionLabel(v))}</option>`).join('');
        const type = document.getElementById('tracking-edit-type').value;
        const number = document.getElementById('tracking-edit-volume').value.trim();
        const current = type === 'special'
            ? (trackingEditSpecialId != null ? `special:${trackingEditSpecialId}` : '')
            : `${type}:${number}`;
        if (current && seen.has(current)) select.value = current;
    } catch (error) {
        // Repli silencieux: le champ numéro libre reste utilisable même si la liste des
        // tomes n'a pas pu être chargée
    }
}

async function saveTrackingEdit() {
    const seriesValue = document.getElementById('tracking-edit-series').value;
    if (!trackingEditId || !seriesValue) {
        importNotify('Veuillez sélectionner une série', 'warning');
        return;
    }
    const volumeRaw = document.getElementById('tracking-edit-volume').value.trim();
    const volumeNumber = volumeRaw ? parseInt(volumeRaw) : null;
    const trackingType = document.getElementById('tracking-edit-type').value;
    const selectedOption = document.getElementById('tracking-edit-volume-select').value;
    if (trackingType === 'special' && !selectedOption.startsWith('special:')) {
        importNotify('Choisissez le spécial dans la liste des tomes connus', 'warning');
        return;
    }
    const typePayload = trackingType === 'special'
        ? { is_special: true, volume_id: parseInt(selectedOption.split(':')[1], 10) }
        : trackingType === 'integral' ? { is_integral: true, integral_number: volumeNumber }
        : trackingType === 'hs' ? { is_hs: true, hs_number: volumeNumber }
        : trackingType === 'episode' ? { is_episode: true, episode_number: volumeNumber }
        : {};

    let seriesId;
    if (seriesValue === '__new__') {
        const newTitle = document.getElementById('tracking-edit-new-series-name').value.trim();
        const libraryId = document.getElementById('tracking-edit-library').value;
        if (!newTitle || !libraryId) {
            importNotify('Veuillez indiquer le nom de la nouvelle série', 'warning');
            return;
        }
        try {
            const createResponse = await fetch('/api/series/create', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    library_id: libraryId,
                    title: newTitle,
                    bedetheque_url: getBedethequeMatchForTitle(newTitle)
                })
            });
            const createData = await readJsonResponse(createResponse);
            if (!createData.success) {
                importNotify('Erreur création série : ' + (createData.error || 'Erreur inconnue'));
                return;
            }
            seriesId = createData.series_id;
        } catch (error) {
            importNotify('Erreur de connexion : ' + error.message);
            return;
        }
    } else {
        seriesId = parseInt(seriesValue, 10);
    }

    try {
        const response = await fetch('/api/activity/update-tracking', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                tracking_id: trackingEditId, series_id: seriesId,
                volume_number: trackingType === 'volume' ? volumeNumber : null,
                ...typePayload
            })
        });
        const data = await readJsonResponse(response);
        if (!data.success) {
            importNotify('Erreur : ' + (data.error || 'Erreur inconnue'));
            return;
        }
        const trackedName = (document.getElementById('tracking-edit-file-name').textContent || '').replace(/^Fichier: /, '');
        const trackedLibrary = document.getElementById('tracking-edit-library').value;
        closeTrackingEditModal();
        if (seriesValue === '__new__') await loadAllLibraries();
        await loadActiveDownloads();
        _rememberAssignQueueChoice(trackedLibrary, seriesId, trackedName);
        _advanceAssignQueue();
    } catch (error) {
        importNotify('Erreur de connexion : ' + error.message);
    }
}

// ===== FONCTION UTILITAIRE POUR NORMALISER LES TITRES =====
// Uniquement pour la COMPARAISON (matching import <-> séries existantes), jamais pour
// l'affichage: sans retrait des accents/articles, "L'Adoption" (fichier importé, déjà mis
// dans l'ordre naturel par parse_filename côté serveur - voir scanner.py) ne matchait pas
// "Adoption" ou "l adoption" (variantes de casse/accentuation de la série déjà en
// bibliothèque), forçant une re-sélection manuelle à chaque import alors qu'une série
// correspondante existait déjà.
function normalizeTitle(title) {
    return title
        .toLowerCase()
        .normalize('NFD').replace(/[̀-ͯ]/g, '')  // Retirer les accents (é->e, à->a...)
        .replace(/[._-]/g, ' ')  // Remplacer points, underscores, tirets par espaces
        .replace(/^(le|la|les|l['’])\b\s*/, '')  // Retirer l'article de tête (apostrophe
                                                  // droite ou typographique, insensible à
                                                  // la casse via toLowerCase). \b est
                                                  // indispensable: sans lui "Légendaires"
                                                  // (-> "legendaires" après retrait des
                                                  // accents) matchait le préfixe "le" et
                                                  // devenait "gendaires"
        .replace(/\s+/g, ' ')    // Réduire espaces multiples
        .trim();
}

// Identité de groupe d'un fichier importé: le dossier qui le contient directement quand il
// y en a un (voir folder_name côté serveur - des fichiers rangés ensemble dans un même
// dossier appartiennent à la même série, peu importe leur nom de fichier), sinon le titre
// extrait de son nom de fichier. Utilisé partout où on doit reconnaître "les autres fichiers
// du même groupe qu'un fichier donné" (regroupement à l'affichage, assignation en masse,
// suppression de groupe, auto-match) - garder tous ces usages alignés sur le même critère.
function fileGroupTitle(file) {
    return file.folder_name || file.parsed.title || 'Sans titre';
}

// "when I have all the information the album will move to the bottom. keep it at its
// place" - le tri par défaut (voir displayImportFiles) regroupait par fileGroupTitle puis
// par NUMÉRO DE VOLUME recalculé à chaque rendu: corriger le tome d'un fichier (nouveau
// sélecteur, voir _volumeCellHtml) changeait donc sa position au sein de son groupe, en
// plein milieu d'une correction manuelle. Un ordre figé une seule fois, à l'arrivée du
// fichier (scan ou fusion silencieuse, voir refreshImportFilesQuietly), n'est plus jamais
// recalculé ensuite - une correction ne fait donc plus bouger la ligne. Un nouveau fichier
// pas encore vu obtient le numéro suivant (ajouté en fin de liste plutôt qu'inséré au
// milieu de son groupe), le tri live par colonne (clic sur un en-tête) reste, lui,
// entièrement dynamique et n'est pas concerné.
let _nextStableOrder = 0;

function _assignStableOrder(files) {
    const newOnes = files.filter(f => f._order == null);
    if (newOnes.length === 0) return;
    newOnes.sort((a, b) => {
        const groupCompare = fileGroupTitle(a).localeCompare(fileGroupTitle(b));
        if (groupCompare !== 0) return groupCompare;
        return (a.parsed.volume || 0) - (b.parsed.volume || 0);
    });
    newOnes.forEach(f => { f._order = _nextStableOrder++; });
}

async function loadAllLibraries() {
    try {
        const response = await fetch('/api/libraries');
        allLibraries = await readJsonResponse(response, { expectArray: true });

        // Charger les séries de toutes les bibliothèques en parallèle
        await Promise.all(allLibraries.map(async (lib) => {
            const seriesResponse = await fetch(`/api/library/${lib.id}/series?view=import`);
            librariesSeriesMap[lib.id] = await readJsonResponse(seriesResponse, { expectArray: true });
        }));
    } catch (error) {
        console.error('Erreur chargement bibliothèques:', error);
    }
}


async function scanImportDirectory() {
    const resultsSection = document.getElementById('scan-results');
    const container = document.getElementById('import-files-container');

    resultsSection.style.display = 'block';
    container.innerHTML = '<div class="loading"><div class="spinner"></div><p>Scan en cours...</p></div>';

    try {
        const response = await _fetchWithTimeout('/api/import/scan', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            }
        }, 20000);

        const data = await readJsonResponse(response);
        hasScannedOnce = true;

        if (data.success) {
            importFiles = data.files;
            incompatibleFolders = data.incompatible_folders || [];
            await autoMatchAll();
        } else {
            container.innerHTML = `
                <div class="no-data">
                    <h3>Erreur</h3>
                    <p>${escapeHtml(String(data.error || 'Erreur inconnue'))}</p>
                </div>
            `;
        }
    } catch (error) {
        hasScannedOnce = true;
        const timedOut = error.name === 'AbortError';
        container.innerHTML = `
            <div class="no-data">
                <h3>${timedOut ? 'Le scan met trop de temps' : 'Erreur de connexion'}</h3>
                <p>${timedOut
                    ? "Probablement dû à un gros lot de téléchargements en cours de traitement côté serveur. Réessayez dans quelques instants."
                    : escapeHtml(String(error.message))}</p>
                <button class="btn btn-secondary" onclick="scanImportDirectory()">${svgIcon('refresh-cw')} Réessayer</button>
            </div>
        `;
    }
}

// Rafraîchit la liste de fichiers, SANS reconstruire importFiles depuis zéro comme
// scanImportDirectory - appelée uniquement sur clic explicite "Actualiser" (voir
// refreshImportsEnCours) depuis que le sondage automatique a été retiré ("i don't want
// to have a re render instead it is manually done"). Un rescan complet écraserait les
// destinations/tomes déjà assignés à la main par l'utilisateur - on fusionne donc juste
// les nouveaux fichiers (identifiés par filepath, unique par fichier sur disque) et on
// retire ceux qui ont disparu (déjà importés/supprimés ailleurs), sans toucher aux
// entrées déjà présentes. autoMatchAll() est sûr à rappeler ici: il saute déjà les
// fichiers avec une destination existante (`if (file.destination) continue`).
async function refreshImportFilesQuietly() {
    if (!hasScannedOnce) return; // Le tout premier scan n'a pas encore eu lieu, rien à fusionner
    // La modale de destination référence les fichiers en cours d'édition par INDEX brut
    // dans importFiles (currentFileIndices, voir openDestinationModal/assignDestination) -
    // le filter()+concat() ci-dessous retire les entrées disparues et décale donc les
    // index de tout ce qui suit. Si un fichier plus tôt dans la liste disparaît
    // (auto-importé par le scheduler entre-temps) PENDANT que l'utilisateur a la modale
    // ouverte sur un fichier plus loin, valider la modale assignerait la destination
    // choisie au mauvais fichier (celui qui a glissé dans l'ancien slot). On saute donc
    // cette fusion tant que la modale est ouverte plutôt que de risquer ça - le prochain
    // appel explicite (clic "Actualiser", modale fermée entre-temps) rattrape la fusion
    // normalement.
    if (currentFileIndices.length > 0) return;

    try {
        const response = await _fetchWithTimeout('/api/import/state', {}, 30000);
        const data = await readJsonResponse(response);
        if (!data.success) return;

        importSourceLinks = data.source_links || importSourceLinks;
        importSourceLabels = data.source_labels || importSourceLabels;
        importClientUrls = data.client_urls || importClientUrls;
        const stillPresentPaths = new Set(data.files.map(f => f.filepath));
        const existingPaths = new Set(importFiles.map(f => f.filepath));
        const newFiles = data.files.filter(f => !existingPaths.has(f.filepath));
        const anyDisappeared = importFiles.some(f => !stillPresentPaths.has(f.filepath));

        // "pourquoi toujours Import en cours" alors que le réglage a changé entre-temps -
        // un fichier déjà connu (déjà présent avant ce cycle) gardait tel quel son objet
        // ENTIER d'origine, jamais rafraîchi par un scan ultérieur : auto_import_skip_reason
        // (recalculé côté serveur à CHAQUE scan) restait donc figé sur sa toute première
        // valeur indéfiniment, même après avoir désactivé l'import automatique dans les
        // paramètres. Uniquement ces champs purement diagnostiques (jamais édités
        // localement, contrairement à `destination` qui peut être une assignation
        // manuelle en cours - voir plus haut pourquoi ce fichier n'est jamais totalement
        // réécrasé) sont donc réalignés sur la réponse fraîche à chaque cycle.
        const freshByPath = new Map(data.files.map(f => [f.filepath, f]));
        importFiles = importFiles
            .filter(f => stillPresentPaths.has(f.filepath))
            .map(f => {
                const fresh = freshByPath.get(f.filepath);
                return fresh
                    ? Object.assign(f, fresh, {
                        // Préserver une association locale en cours uniquement si le
                        // serveur n'a pas renvoyé une destination plus récente pour ce chemin.
                        destination: fresh.destination || f.destination
                    })
                    : f;
            })
            .concat(newFiles);
        incompatibleFolders = data.incompatible_folders || [];
        activeDownloads = [];
        for (const client of (data.clients || [])) {
            for (const item of (client.items || [])) activeDownloads.push({ clientKey: client.client, item });
        }
        pendingDownloads = data.pending || [];

        if (newFiles.length > 0) {
            await autoMatchAll();
        } else {
            updateImportStats();
            displayImportFiles();
        }
        if (anyDisappeared) loadImportHistorySection(true);
    } catch (error) {
        // Rafraîchissement silencieux en arrière-plan: une erreur ponctuelle ne doit pas
        // interrompre la page, le prochain passage réessaiera de lui-même.
    }
}

function updateImportStats() {
    // L archive-conteneur d un pack n est qu un placeholder: jamais importable ni comptée.
    const readyFiles = importFiles.filter(f => f.destination && !f.is_container);
    const selectedCount = readyFiles.filter(_isFileSelected).length;
    const importBtn = document.getElementById('import-btn');
    const label = document.getElementById('assign-selected-count');
    // #import-btn n'existe que depuis le premier rendu de displayImportFiles() (bouton
    // rendu dans le pied du tableau, plus dans le HTML statique du template) - certains
    // appelants ("autoMatchAll" au tout premier scan) appellent updateImportStats() AVANT
    // le tout premier displayImportFiles(), donc l'élément n'existe pas encore. Sans ce
    // garde, "Cannot set properties of null (setting 'disabled')" cassait le tout premier
    // chargement de la page en permanence.
    if (importBtn) importBtn.disabled = selectedCount === 0;
    if (label) label.textContent = selectedCount > 0 ? `${selectedCount} fichier${selectedCount > 1 ? 's' : ''} sélectionné${selectedCount > 1 ? 's' : ''}` : '';

    const autoSelectable = readyFiles.filter(_hasKnownVolume);
    const autoSelectedCount = autoSelectable.filter(_isFileSelected).length;
    // _visiblePendingDownloads: une ligne "pending" masquée (voir son commentaire, fichier
    // déjà retrouvé comme vrai fichier importFiles) ne doit pas non plus compter dans
    // "tout sélectionner"/le total sélectionnable - elle n'a plus de case à cocher visible.
    const visiblePending = _visiblePendingDownloads();
    const pendingSelectedCount = visiblePending.filter(p => selectedPendingIds.has(p.id)).length;
    const selectableActiveDownloads = activeDownloads.filter(({ item }) => item.id != null);
    const activeSelectedCount = selectableActiveDownloads.filter(({ clientKey, item }) => selectedActiveKeys.has(`${clientKey}:${item.id}`)).length;
    const folderSelectedCount = incompatibleFolders.filter(f => selectedIncompatibleFolderKeys.has(_incompatibleFolderKey(f))).length;
    const totalSelectable = autoSelectable.length + visiblePending.length + selectableActiveDownloads.length + incompatibleFolders.length;
    const totalSelected = autoSelectedCount + pendingSelectedCount + activeSelectedCount + folderSelectedCount;
    const selectAll = document.getElementById('import-select-all');
    if (selectAll) {
        selectAll.checked = totalSelectable > 0 && totalSelected === totalSelectable;
        selectAll.indeterminate = totalSelected > 0 && totalSelected < totalSelectable;
    }

    // Oublier les sélections de lignes disparues (téléchargement terminé, importé ou
    // supprimé ailleurs): gardées dans ces ensembles, elles laissaient « Supprimer la
    // sélection » affiché sans aucune case cochée à l'écran.
    const presentPendingIds = new Set(pendingDownloads.map(p => p.id));
    [...selectedPendingIds].forEach(id => { if (!presentPendingIds.has(id)) selectedPendingIds.delete(id); });
    const presentActiveKeys = new Set(selectableActiveDownloads.map(({ clientKey, item }) => `${clientKey}:${item.id}`));
    [...selectedActiveKeys].forEach(key => { if (!presentActiveKeys.has(key)) selectedActiveKeys.delete(key); });

    const deleteBtn = document.getElementById('delete-selected-btn');
    if (deleteBtn) {
        // Seulement les cases cochées réellement présentes (mêmes comptes que « tout
        // sélectionner » ci-dessus).
        const selectedCount = importFiles.filter(_isFileCheckedForDeletion).length + pendingSelectedCount + activeSelectedCount + folderSelectedCount;
        deleteBtn.disabled = selectedCount === 0;
    }

    const assignPendingBtn = document.getElementById('assign-pending-selected-btn');
    if (assignPendingBtn) assignPendingBtn.disabled = pendingSelectedCount === 0;

    const convertBtn = document.getElementById('convert-selected-btn');
    if (convertBtn) {
        convertBtn.disabled = importFiles.filter(_isFileCheckedForConversion).length === 0;
    }

    // Un seul bouton pause/reprise: « Mettre en pause » dès qu'un téléchargement coché
    // tourne, « Reprendre » quand tous les cochés sont en pause.
    const controllable = _selectedControllableDownloads();
    const pauseBtn = document.getElementById('pause-selected-btn');
    if (pauseBtn) {
        const action = controllable.some(target => !target.paused) ? 'pause' : 'resume';
        pauseBtn.disabled = controllable.length === 0;
        if (pauseBtn.dataset.action !== action || !pauseBtn.dataset.tooltip) {
            pauseBtn.dataset.action = action;
            pauseBtn.innerHTML = action === 'pause'
                ? `${svgIcon('pause')} Mettre en pause`
                : `${svgIcon('play')} Reprendre`;
            pauseBtn.dataset.tooltip = action === 'pause'
                ? 'Mettre en pause les téléchargements cochés (Telegram, qBittorrent, aMule)'
                : 'Reprendre les téléchargements cochés';
        }
    }

    // Boutons du bas affichés seulement quand la sélection leur donne quelque chose à
    // faire (« uniquement quand je clique sur une checkbox ») - aucune case cochée:
    // barre vide.
    for (const id of SELECTION_ACTION_BUTTON_IDS) {
        const button = document.getElementById(id);
        if (button) button.style.display = button.disabled ? 'none' : '';
    }
}

const SELECTION_ACTION_BUTTON_IDS = ['assign-pending-selected-btn', 'delete-selected-btn', 'pause-selected-btn', 'convert-selected-btn', 'import-btn'];

// Téléchargements cochés pilotables (voir controlDownload): Telegram en attente, et les
// lignes qBittorrent/aMule en cours. paused: état actuel, pour n'envoyer que ce qui change.
function _selectedControllableDownloads() {
    const targets = [];
    for (const pending of _visiblePendingDownloads()) {
        if (!selectedPendingIds.has(pending.id)) continue;
        if (pending.client !== 'telegram' || pending.status !== 'pending' || pending.exhausted) continue;
        targets.push({ client: 'telegram', tracking_id: pending.id, paused: !!pending.paused });
    }
    for (const { clientKey, item } of activeDownloads) {
        if (item.id == null || !selectedActiveKeys.has(`${clientKey}:${item.id}`)) continue;
        if (!DOWNLOAD_CONTROL_CLIENTS.has(clientKey)) continue;
        targets.push({ client: clientKey, id: String(item.id), tracking_id: item.tracking_id ?? null, paused: PAUSED_CLIENT_STATES.has(item.state) });
    }
    return targets;
}

async function bulkControlSelectedDownloads(action, button) {
    const targets = _selectedControllableDownloads().filter(target => (action === 'pause') !== target.paused);
    if (!targets.length) return;
    if (button) button.disabled = true;
    const errors = [];
    for (const { paused, ...target } of targets) {
        try {
            const response = await fetch('/api/activity/download-control', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ ...target, action }),
            });
            const data = await readJsonResponse(response);
            if (!response.ok || !data.success) errors.push(data.error || 'Action impossible');
        } catch (error) {
            errors.push(error.message);
        }
    }
    const done = targets.length - errors.length;
    const verb = action === 'pause' ? 'mis en pause' : 'repris';
    showToast('download-control',
        errors.length
            ? `${done}/${targets.length} ${pluralize(targets.length, 'téléchargement')} ${verb}. Erreur : ${errors[0]}`
            : `${done} ${pluralize(done, 'téléchargement')} ${verb}`,
        { icon: errors.length ? 'circle-x' : 'check', autoHideMs: errors.length ? 8000 : 3000 });
    await loadActiveDownloads();
}

function _isFileCheckedForDeletion(file) {
    return file.destination ? _isFileSelected(file) : !!file._bulkSelected;
}


// Même pattern "sélection groupée séquentielle + un seul toast" que _runBulkVolumeAction
// (library.js)/le bloc Vérification (CLAUDE.md), étendu aux 4 types de lignes - chacun
// garde son propre endpoint de suppression déjà existant (deleteImportFile/
// removePendingDownload/deleteActiveDownload/deleteIncompatibleFolder) plutôt qu'un
// endpoint bulk séparé. "i want to delete with check everything but i can't select
// bonus and int" - dossiers incompatibles ajoutés comme 4e groupe.
async function bulkDeleteSelectedImportFiles() {
    const filesToDelete = importFiles.filter(_isFileCheckedForDeletion);
    const pendingToDelete = pendingDownloads.filter(p => selectedPendingIds.has(p.id));
    const activeToDelete = activeDownloads.filter(({ clientKey, item }) => item.id != null && selectedActiveKeys.has(`${clientKey}:${item.id}`));
    const foldersToDelete = incompatibleFolders.filter(f => selectedIncompatibleFolderKeys.has(_incompatibleFolderKey(f)));
    const total = filesToDelete.length + pendingToDelete.length + activeToDelete.length + foldersToDelete.length;
    if (total === 0) return;
    const namesToDelete = [
        ...filesToDelete.map(f => f.filename),
        ...pendingToDelete.map(p => p.title),
        ...activeToDelete.map(({ item }) => item.name),
        ...foldersToDelete.map(f => f.folder_name),
    ];
    if (!confirm(`Supprimer définitivement ${total} ${pluralize(total, 'élément')} ? Cette action est irréversible.\n\n${namesToDelete.join('\n')}`)) {
        return;
    }

    const toastId = 'bulk-delete-import-files';
    const failedFiles = [];
    const failureMessages = [];
    let done = 0;

    for (const file of filesToDelete) {
        done++;
        showToast(toastId, `Suppression... (${done}/${total})`);
        try {
            const response = await fetch('/api/import/file', {
                method: 'DELETE',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    import_root: file.import_root,
                    relative_path: file.relative_path,
                    filename: file.filename,
                    client: file.client,
            tracking_id: file.destination?.tracking_id ?? file.pack_download_id
                })
            });
            const data = await readJsonResponse(response);
            if (!data.success) {
                failedFiles.push(file);
                failureMessages.push(`${file.filename}: ${data.error || 'erreur inconnue'}`);
            }
        } catch (error) {
            failedFiles.push(file);
            failureMessages.push(`${file.filename}: ${error.message}`);
        }
    }

    for (const pending of pendingToDelete) {
        done++;
        showToast(toastId, `Suppression... (${done}/${total})`);
        try {
            const response = await fetch('/api/activity/pending/remove', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ id: pending.id })
            });
            const data = await readJsonResponse(response);
            if (!data.success) failureMessages.push(`${pending.title}: ${data.error || 'erreur inconnue'}`);
        } catch (error) {
            failureMessages.push(`${pending.title}: ${error.message}`);
        }
        selectedPendingIds.delete(pending.id);
    }

    for (const { clientKey, item } of activeToDelete) {
        done++;
        showToast(toastId, `Suppression... (${done}/${total})`);
        const endpoint = CLIENT_REMOVE_ENDPOINTS[clientKey];
        try {
            const response = await fetch(endpoint, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ id: item.id })
            });
            const data = await readJsonResponse(response);
            if (!data.success) failureMessages.push(`${item.name}: ${data.error || 'erreur inconnue'}`);
        } catch (error) {
            failureMessages.push(`${item.name}: ${error.message}`);
        }
        selectedActiveKeys.delete(`${clientKey}:${item.id}`);
    }

    const failedFolders = [];
    for (const folder of foldersToDelete) {
        done++;
        showToast(toastId, `Suppression... (${done}/${total})`);
        try {
            const response = await fetch('/api/import/incompatible-folder', {
                method: 'DELETE',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ import_root: folder.import_root, relative_path: folder.relative_path })
            });
            const data = await readJsonResponse(response);
            if (!data.success) {
                failedFolders.push(folder);
                failureMessages.push(`${folder.folder_name}: ${data.error || 'erreur inconnue'}`);
            }
        } catch (error) {
            failedFolders.push(folder);
            failureMessages.push(`${folder.folder_name}: ${error.message}`);
        }
        selectedIncompatibleFolderKeys.delete(_incompatibleFolderKey(folder));
    }

    // Ne retire du tableau local que ce qui a réellement été supprimé côté serveur -
    // repéré par référence d'objet (stable même si les index ont bougé entre-temps, même
    // raisonnement que toggleUnassignedSelection plus bas).
    importFiles = importFiles.filter(f => !filesToDelete.includes(f) || failedFiles.includes(f));
    incompatibleFolders = incompatibleFolders.filter(f => !foldersToDelete.includes(f) || failedFolders.includes(f));

    showToast(toastId, failureMessages.length ? `Terminé avec ${failureMessages.length} ${pluralize(failureMessages.length, 'erreur')}` : 'Terminé',
        { icon: failureMessages.length ? 'triangle-alert' : 'check', autoHideMs: 4000 });
    if (failureMessages.length) importNotify('Échecs :\n' + failureMessages.join('\n'));

    // Réinterroge les clients immédiatement (comme le fait déjà chaque suppression
    // individuelle) plutôt que d'attendre le prochain sondage périodique - rafraîchit
    // aussi bien pending/active que le tableau des fichiers (loadActiveDownloads appelle
    // displayImportFiles en interne).
    await loadActiveDownloads();

    updateImportStats();
    displayImportFiles();
}

function _isFileCheckedForConversion(file) {
    return !!file.convertible && _isFileCheckedForDeletion(file);
}

// Même pattern séquentiel + un seul toast que bulkDeleteSelectedImportFiles ci-dessus -
// une conversion pdf/zip->cbz est un travail CPU/IO non négligeable par fichier (rendu
// des pages, recompression), les lancer en parallèle depuis le client n'accélèrerait rien
// côté serveur (mono-thread de toute façon pour ce genre de traitement), juste plus de
// requêtes en vol à la fois.
// "convertir to pdf only works if i am on the same page. if i quit the page it does not
// go background" - l'ancienne version pilotait la séquence de conversions DEPUIS CETTE
// boucle JS (un fetch par fichier, le suivant attendait la réponse du précédent) :
// fermer l'onglet/naviguer ailleurs arrêtait la boucle elle-même, laissant tout fichier
// pas encore lancé jamais converti. Un seul appel à /api/import/convert-batch (qui lance
// SON PROPRE thread côté serveur pour traiter toute la liste - voir sa docstring,
// routes.py) remplace cette boucle : la page peut être fermée immédiatement après, la
// conversion continue sans elle. Pas de résultat par fichier à afficher en retour (fire-
// and-forget) - le toast persistant (pas d'autoHideMs, voir showToast/nav.js) explique
// qu'un "Actualiser" ultérieur est nécessaire pour voir les .cbz résultants, plutôt que
// de laisser croire à tort que la conversion est déjà terminée.
async function bulkConvertSelectedImportFiles() {
    const filesToConvert = importFiles.filter(_isFileCheckedForConversion);
    const total = filesToConvert.length;
    if (total === 0) return;

    const toastId = 'bulk-convert-import-files';
    try {
        const response = await fetch('/api/import/convert-batch', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                files: filesToConvert.map(f => ({ import_root: f.import_root, relative_path: f.relative_path, force_mislabeled: String(f.convertible || '').startsWith('mislabeled-') }))
            })
        });
        const data = await readJsonResponse(response);
        if (!data.success) {
            showToast(toastId, `❌ Erreur: ${data.error || 'erreur inconnue'}`, { icon: 'triangle-alert', autoHideMs: 6000 });
            return;
        }
        showToast(toastId, `Conversion... (${total} ${pluralize(total, 'fichier')})`, { icon: 'loader-circle', autoHideMs: 4000 });
    } catch (error) {
        showToast(toastId, `❌ Erreur de connexion: ${error.message}`, { icon: 'triangle-alert', autoHideMs: 6000 });
    }
}

function _incompatibleFolderRowHtml(folder, index) {
    const extensions = folder.sample_extensions.join(', ');
    const rowId = `incompatible-folder-${index}`;
    const folderKey = _incompatibleFolderKey(folder);
    return `
        <tr style="border-bottom:1px solid #f0f0f0;">
            <td><input type="checkbox" class="import-file-select" data-folder-key="${escapeForAttribute(folderKey)}" ${selectedIncompatibleFolderKeys.has(folderKey) ? 'checked' : ''} onchange="toggleIncompatibleFolderSelection('${escapeForAttribute(folderKey)}', this.checked)" data-tooltip="Sélectionner (assigner une série, supprimer…)"></td>
            <td class="import-date-cell">—</td>
            <td>${svgIcon('ban')}</td>
            <td class="import-files-table-filename">
                <div style="font-weight:600;" data-tooltip="${escapeHtml(folder.folder_name)}">${escapeHtml(folder.folder_name)}</div>
                <div class="import-auto-skip-explanation">${svgIcon('ban')} Format non compatible - ${folder.file_count} ${pluralize(folder.file_count, 'fichier')} sans extension supportée (${escapeHtml(extensions)}). Ce pack n'est pas empaqueté en .cbz/.cbr et ne peut pas être importé tel quel.</div>
            </td>
            <td>—</td>
            <td>—</td>
            <td class="import-ext-cell" style="text-align:center; text-transform:uppercase; color:var(--color-text-muted); font-size:0.85em; white-space:nowrap;">${escapeHtml(extensions)}</td>
            <td style="text-align:center;">
                <div style="color:#dc3545; font-weight:600;">${svgIcon('x')} Incompatible</div>
                <button class="btn-icon-only incompatible-folder-eye-btn" data-files-row-id="${rowId}-files" onclick="toggleIncompatibleFolderFiles('${rowId}', '${escapeForAttribute(folder.import_root)}', '${escapeForAttribute(folder.relative_path)}')" data-tooltip="Voir les fichiers de ce dossier">${svgIcon('eye')}</button>
                <button class="btn-icon-only" onclick="convertIncompatibleFolderToCbz('${escapeForAttribute(folder.import_root)}', '${escapeForAttribute(folder.relative_path)}', this)" data-tooltip="Empaqueter les images de ce dossier en .cbz (un par album détecté)">${svgIcon('package')}</button>
                <button class="btn-icon-only" onclick="deleteIncompatibleFolder('${escapeForAttribute(folder.import_root)}', '${escapeForAttribute(folder.relative_path)}', this)" data-tooltip="Supprimer ce dossier">${svgIcon('trash-2')}</button>
            </td>
        </tr>
        <tr id="${rowId}-files" style="display:none;"><td colspan="8" style="padding:0 10px 10px 30px; background:var(--color-surface-alt);"></td></tr>
    `;
}

// "options pour convertir une liste de fichier .jpg en .cbz. aussi il faudra faire
// attention que les noms des fichiers ne soient pas differents albums" - un dossier
// "incompatible" (pages scannées en vrac, voir juste au-dessus) est souvent récupérable
// en le repackageant en .cbz. Preview d'abord (regroupement par album détecté, voir
// _group_loose_images_by_album côté Flask) pour confirmation AVANT d'écrire quoi que ce
// soit - un dossier peut mélanger plusieurs albums, mieux vaut que l'utilisateur
// confirme le découpage détecté qu'un empaquetage silencieux potentiellement faux.
async function convertIncompatibleFolderToCbz(importRoot, relativePath, button) {
    const originalHtml = button.innerHTML;
    button.disabled = true;
    button.innerHTML = `<span class="btn-icon">${svgIcon('loader-circle', 'icon-spin')}</span>`;
    const resetButton = () => { button.disabled = false; button.innerHTML = originalHtml; };

    try {
        const previewResponse = await fetch(
            `/api/import/incompatible-folder/convert-to-cbz/preview?import_root=${encodeURIComponent(importRoot)}&relative_path=${encodeURIComponent(relativePath)}`
        );
        const preview = await readJsonResponse(previewResponse);
        if (!preview.success) {
            importNotify(preview.error || 'Erreur inconnue');
            resetButton();
            return;
        }

        const packaging = await openCbzPackagingModeModal(preview.groups);
        if (packaging === null) {
            resetButton();
            return;
        }

        const response = await fetch('/api/import/incompatible-folder/convert-to-cbz', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                import_root: importRoot, relative_path: relativePath,
                manual_groups: packaging.manualGroups,
            })
        });
        const data = await readJsonResponse(response);
        if (!data.success) {
            importNotify('Erreur : ' + ((data.errors || []).join('\n') || data.error || 'Erreur inconnue'));
        }
        if (data.created && data.created.length) {
            showToast('convert-jpg-cbz', `✅ ${data.created.length} ${pluralize(data.created.length, 'fichier')} .cbz ${pluralize(data.created.length, 'créé')}`, { icon: 'package', autoHideMs: 4000 });
        }
        // Le dossier "incompatible" a disparu (remplacé par des .cbz normaux) - un
        // rescan complet le fait ressortir comme des fichiers importables normaux.
        await loadActiveDownloads();
    } catch (error) {
        importNotify('Erreur de connexion : ' + error.message);
        resetButton();
    }
}

// "le mieux ce serait dans la premiere fenêtre de faire le match manuel dans un
// tableau" - un seul tableau éditable dès l'ouverture (renommer/fusionner/ignorer un
// groupe), plus de choix single/multiple/manuel séparé qui renvoyait vers une DEUXIÈME
// modale pour l'option manuelle: ce tableau couvre déjà "un seul .cbz" (bouton "Tout
// fusionner", voir mergeAllCbzManualGroups) et "un .cbz par groupe détecté" (ne rien
// toucher) sans détour. Résout en Promise<{manualGroups}|null> - null si annulé.
let _cbzPackagingModeResolve = null;
let _cbzPackagingGroups = null;

function openCbzPackagingModeModal(groups) {
    return new Promise((resolve) => {
        _cbzPackagingModeResolve = resolve;
        _cbzPackagingGroups = groups;

        document.getElementById('cbz-packaging-groups-count').textContent = groups.length > 1
            ? `${groups.length} groupes détectés :`
            : `Un seul groupe détecté (${groups[0].file_count} ${pluralize(groups[0].file_count, 'page')}) :`;

        document.getElementById('cbz-packaging-groups-toolbar').style.display = groups.length > 1 ? '' : 'none';
        document.getElementById('cbz-manual-select-all').checked = false;

        // "ecrit d'abord les fichiers qui se ressemblent avec le nom du fichier cbz
        // empaqueté. une checkbox pour pouvoir les fusionner" - chaque fichier du groupe
        // sur sa propre ligne (plus lisible qu'une liste condensée par des virgules dans
        // une modale exiguë), le nom du .cbz résultant juste au-dessus comme titre de
        // bloc, et une checkbox de sélection pour la fusion groupée (barre d'actions du
        // haut) plutôt qu'un menu déroulant par ligne à choisir une par une.
        document.getElementById('cbz-packaging-groups-list').innerHTML = groups.map((g, i) => `
            <div class="cbz-manual-group-row" data-group-index="${i}">
                <input type="checkbox" class="cbz-manual-group-select" aria-label="Sélectionner ce groupe" onchange="_updateCbzManualSelectionBar()">
                <input type="text" class="cbz-manual-group-label" value="${escapeHtml(g.label)}" aria-label="Nom du fichier .cbz">
                <span class="cbz-manual-group-count">${g.file_count} ${pluralize(g.file_count, 'page')}</span>
                <span class="cbz-manual-group-status"></span>
                <div class="cbz-manual-group-samples">${g.sample_files.map(f => escapeHtml(f)).join('<br>')}</div>
            </div>
        `).join('');

        document.getElementById('cbz-packaging-mode-modal').classList.add('active');
    });
}

function toggleAllCbzManualGroups(checked) {
    document.querySelectorAll('#cbz-packaging-groups-list .cbz-manual-group-select').forEach(cb => {
        if (!cb.closest('.cbz-manual-group-row').dataset.mergedInto) cb.checked = checked;
    });
    _updateCbzManualSelectionBar();
}

function _updateCbzManualSelectionBar() {
    const count = document.querySelectorAll('#cbz-packaging-groups-list .cbz-manual-group-select:checked').length;
    document.getElementById('cbz-manual-selected-count').textContent = count;
    document.getElementById('cbz-manual-merge-btn').disabled = count < 2;
    document.getElementById('cbz-manual-ignore-btn').disabled = count < 1;
}

// Fusionne tous les groupes cochés dans le PREMIER d'entre eux (ordre d'affichage) - son
// nom éditable fait foi, les autres sont marqués "Fusionné" et grisés (leur input reste
// tel quel mais n'est plus lu, voir confirmCbzPackagingMode) plutôt que supprimés du DOM,
// pour rester réversible en réouvrant simplement la modale (relance depuis le bouton).
function mergeCbzManualSelection() {
    const checked = [...document.querySelectorAll('#cbz-packaging-groups-list .cbz-manual-group-select:checked')];
    if (checked.length < 2) return;
    const rows = checked.map(cb => cb.closest('.cbz-manual-group-row'));
    const [targetRow, ...mergedRows] = rows;
    const targetIndex = targetRow.dataset.groupIndex;
    const targetLabel = targetRow.querySelector('.cbz-manual-group-label').value.trim();

    mergedRows.forEach(row => {
        row.dataset.mergedInto = targetIndex;
        row.querySelector('.cbz-manual-group-select').checked = false;
        row.querySelector('.cbz-manual-group-select').disabled = true;
        row.querySelector('.cbz-manual-group-label').disabled = true;
        row.querySelector('.cbz-manual-group-status').innerHTML = `${svgIcon('git-merge')} Fusionné dans « ${escapeHtml(targetLabel)} »`;
        row.classList.add('cbz-manual-group-row-merged');
    });
    targetRow.querySelector('.cbz-manual-group-select').checked = false;
    _updateCbzManualSelectionBar();
}

// Marque les groupes cochés comme à ignorer (leurs pages restent en vrac, jamais
// empaquetées) - même logique réversible que la fusion (grisé, pas supprimé).
function ignoreCbzManualSelection() {
    const checked = [...document.querySelectorAll('#cbz-packaging-groups-list .cbz-manual-group-select:checked')];
    checked.forEach(cb => {
        const row = cb.closest('.cbz-manual-group-row');
        row.dataset.ignored = '1';
        cb.checked = false;
        cb.disabled = true;
        row.querySelector('.cbz-manual-group-label').disabled = true;
        row.querySelector('.cbz-manual-group-status').innerHTML = `${svgIcon('ban')} Ignoré (non empaqueté)`;
        row.classList.add('cbz-manual-group-row-ignored');
    });
    _updateCbzManualSelectionBar();
}

// Raccourci: sélectionne tout puis fusionne, équivalent à l'ancien mode "single".
function mergeAllCbzManualGroups() {
    toggleAllCbzManualGroups(true);
    mergeCbzManualSelection();
}

function closeCbzPackagingModeModal() {
    document.getElementById('cbz-packaging-mode-modal').classList.remove('active');
    if (_cbzPackagingModeResolve) {
        const resolve = _cbzPackagingModeResolve;
        _cbzPackagingModeResolve = null;
        resolve(null);
    }
}

// Résout les fusions déclarées (data-merged-into pointe directement vers l'index cible,
// jamais de chaîne à remonter: mergeCbzManualSelection fusionne toujours DANS un groupe
// qui n'est lui-même jamais déjà fusionné ailleurs - un groupe fusionné a sa case à
// cocher désactivée, donc jamais sélectionnable comme cible d'une fusion suivante) puis
// construit la liste `manual_groups` envoyée au serveur - chaque entrée référence ses
// groupes source par INDEX (group_indices), jamais par liste de fichiers (voir
// convert_incompatible_folder_to_cbz côté Flask, qui recalcule les fichiers réels à
// l'exécution).
function confirmCbzPackagingMode() {
    const rows = [...document.querySelectorAll('#cbz-packaging-groups-list .cbz-manual-group-row')];
    const byTarget = new Map();

    rows.forEach(row => {
        const i = Number(row.dataset.groupIndex);
        if (row.dataset.ignored) return;
        const root = row.dataset.mergedInto ? Number(row.dataset.mergedInto) : i;
        if (!byTarget.has(root)) byTarget.set(root, []);
        byTarget.get(root).push(i);
    });

    const manualGroups = [...byTarget.entries()].map(([root, indices]) => ({
        label: document.querySelector(`.cbz-manual-group-row[data-group-index="${root}"] .cbz-manual-group-label`).value.trim(),
        group_indices: indices,
    }));

    if (manualGroups.length === 0) {
        importNotify('Tous les groupes sont ignorés, rien à empaqueter.', 'warning');
        return;
    }

    document.getElementById('cbz-packaging-mode-modal').classList.remove('active');
    const resolve = _cbzPackagingModeResolve;
    _cbzPackagingModeResolve = null;
    if (resolve) resolve({ manualGroups });
}

const incompatibleFolderFilesCache = {};

async function toggleIncompatibleFolderFiles(rowId, importRoot, relativePath) {
    const detailRow = document.getElementById(`${rowId}-files`);
    if (!detailRow) return;

    if (detailRow.style.display !== 'none') {
        detailRow.style.display = 'none';
        return;
    }

    const cell = detailRow.querySelector('td');
    detailRow.style.display = 'table-row';

    const cacheKey = `${importRoot}|${relativePath}`;
    if (incompatibleFolderFilesCache[cacheKey]) {
        cell.innerHTML = incompatibleFolderFilesCache[cacheKey];
        return;
    }

    cell.innerHTML = `<div style="padding:8px; color:#666;">${svgIcon('loader-circle', 'icon-spin')} Chargement des fichiers...</div>`;
    try {
        const params = new URLSearchParams({ import_root: importRoot, relative_path: relativePath });
        const response = await fetch(`/api/import/incompatible-folder/files?${params}`);
        const data = await readJsonResponse(response);
        if (!data.success) throw new Error(data.error || 'Erreur inconnue');

        const remainingCount = data.total_count - data.files.length;
        const truncatedNote = data.truncated
            ? `<div style="padding:6px 8px; font-style:italic;">… et ${remainingCount} ${pluralize(remainingCount, 'autre')} ${pluralize(remainingCount, 'fichier')} non ${pluralize(remainingCount, 'affiché')}</div>` : '';
        const html = `
            <div style="max-height:300px; overflow-y:auto;">
                <table style="width:100%; border-collapse:collapse; font-size:13px;">
                    <tbody>
                        ${data.files.map(f => `
                            <tr style="border-bottom:1px solid #eee;">
                                <td style="padding:6px 8px;">${escapeHtml(f.name)}</td>
                                <td style="padding:6px 8px; white-space:nowrap; text-align:right;">${formatBytes(f.size)}</td>
                            </tr>
                        `).join('')}
                    </tbody>
                </table>
                ${truncatedNote}
            </div>
        `;
        incompatibleFolderFilesCache[cacheKey] = html;
        cell.innerHTML = html;
    } catch (error) {
        cell.innerHTML = `<div style="padding:8px; color:#c0392b;">Erreur: ${escapeHtml(error.message)}</div>`;
    }
}

async function deleteIncompatibleFolder(importRoot, relativePath, button) {
    if (!confirm('Supprimer définitivement ce dossier et son contenu du disque ?')) return;
    if (button) button.disabled = true;

    try {
        const data = await _deleteIncompatibleFolderRequest(importRoot, relativePath);
        if (!data.success) throw new Error(data.error || 'Erreur inconnue');
        incompatibleFolders = incompatibleFolders.filter(
            f => !(f.import_root === importRoot && f.relative_path === relativePath)
        );
        displayImportFiles();
    } catch (error) {
        importNotify('Erreur : ' + error.message);
        if (button) button.disabled = false;
    }
}

// Ligne d'info pour un .pdf ou un .zip nu (voir file.convertible côté
// scan_import_directory) - "remove convertir en cbz in a tome line as there is already
// one in the multi selection": le bouton par ligne faisait doublon avec le bouton groupé
// du pied de tableau (bulkConvertSelectedImportFiles) une fois celui-ci ajouté - garde
// juste le texte explicatif (pourquoi CE fichier apparaît convertible) pour aider à
// décider quoi cocher, l'action elle-même passe désormais uniquement par la sélection +
// le bouton groupé. Le fichier reste importable tel quel sans conversion (pdf est un
// format supporté par l'import, juste pas par l'écriture ComicInfo.xml, voir
// WRITABLE_FORMATS côté serveur) - c'est une amélioration proposée, pas un blocage.


function _archiveContentActionHtml(file) {
    const ext = (file.filename || '').toLowerCase().split('.').pop();
    if (!['zip', 'rar', 'tar', 'gz', 'tgz', 'bz2', 'xz', 'zst'].includes(ext)) return '';
    return `<button type="button" class="btn-icon-only" onclick="viewArchiveContent('${escapeForAttribute(file.import_root)}', '${escapeForAttribute(file.relative_path)}')" data-tooltip="Voir les dossiers et fichiers de l’archive">${svgIcon('folder-open')} Voir le contenu</button>`;
}


function renderArchiveEntryTree(entries) {
    const root = {dirs: {}, files: []};
    for (const entry of entries || []) {
        const parts = entry.path.split('/').filter(Boolean);
        if (entry.kind === 'directory') continue;
        let node = root;
        parts.forEach((part, i) => {
            if (i === parts.length - 1) node.files.push({name: part, entry});
            else node = node.dirs[part] ||= {dirs: {}, files: []};
        });
    }
    const render = (node, prefix = '') => Object.entries(node.dirs).sort().map(([name, child]) => {
        const path = prefix ? `${prefix}/${name}` : name;
        return `<details><summary><label onclick="event.stopPropagation()"><input type="checkbox" class="archive-folder-select" data-folder-path="${escapeHtml(path)}" onchange="updateArchiveFolderSelection(this)"> 📁</label> ${escapeHtml(name)}</summary><div style="padding-left:14px;">${render(child, path)}</div></details>`;
    }).join('') + node.files.map(({entry}) => `<div style="padding:3px 8px; border-bottom:1px solid var(--color-border, #eee); overflow-wrap:anywhere;">📄 ${escapeHtml(entry.path)} <span style="color:var(--color-text-muted);">(${formatBytes(entry.size)})</span></div>`).join('');
    return render(root);
}

function updateArchiveFolderSelection(changedCheckbox) {
    if (changedCheckbox) {
        const details = changedCheckbox.closest('details');
        if (details) details.querySelectorAll(':scope .archive-folder-select').forEach(cb => {
            if (cb !== changedCheckbox) cb.checked = changedCheckbox.checked;
        });
    }
    document.querySelectorAll('#archive-content-list details').forEach(details => {
        const own = details.querySelector(':scope > summary .archive-folder-select');
        const children = [...details.querySelectorAll(':scope > div .archive-folder-select')];
        if (own && children.length) {
            const checked = children.filter(cb => cb.checked).length;
            own.indeterminate = checked > 0 && checked < children.length;
            if (checked === children.length) own.checked = true;
            if (checked === 0) own.checked = false;
        }
    });
    const count = document.querySelectorAll('#archive-content-list .archive-folder-select:checked').length;
    const button = document.getElementById('archive-package-selected');
    if (button) { button.disabled = count === 0; button.textContent = `📦 Empaqueter les dossiers cochés (${count})`; }
}

async function viewArchiveContent(importRoot, relativePath) {
    const modal = document.getElementById('archive-content-modal');
    const title = document.getElementById('archive-content-title');
    const summary = document.getElementById('archive-content-summary');
    const list = document.getElementById('archive-content-list');
    modal.classList.add('active');
    modal.dataset.importRoot = importRoot;
    modal.dataset.relativePath = relativePath;
    title.textContent = relativePath.split('/').pop();
    summary.textContent = 'Lecture de la table des matières…';
    document.getElementById('archive-content-actions').innerHTML = '';
    list.innerHTML = `<div style="padding:10px;">${svgIcon('loader-circle', 'icon-spin')} Chargement…</div>`;
    try {
        const params = new URLSearchParams({import_root: importRoot, relative_path: relativePath});
        const response = await fetch(`/api/import/archive-content?${params}`);
        const data = await readJsonResponse(response);
        if (!response.ok || !data.success) throw new Error(data.error || 'Archive illisible');
        summary.textContent = `${data.format.toUpperCase()} · ${data.total_count} entrée(s)${data.truncated ? ' · liste plafonnée' : ''}`;
        if (data.format === 'zip') {
            document.getElementById('archive-content-actions').innerHTML = `<button type="button" class="btn btn-sm" id="archive-package-selected" onclick="packageArchiveAsCbz()" disabled>📦 Empaqueter les dossiers cochés (0)</button>`;
        }
        list.innerHTML = renderArchiveEntryTree(data.entries) || '<p>Aucune entrée.</p>';
    } catch (error) {
        summary.textContent = 'Erreur';
        list.innerHTML = `<div style="padding:10px; color:#dc3545;">${svgIcon('circle-x')} ${escapeHtml(error.message)}</div>`;
    }
}

async function packageArchiveAsCbz() {
    const modal = document.getElementById('archive-content-modal');
    const actions = document.getElementById('archive-content-actions');
    try {
        const folderPaths = [...document.querySelectorAll('#archive-content-list .archive-folder-select:checked')].map(cb => cb.dataset.folderPath);
        if (!folderPaths.length) throw new Error('Cochez au moins un dossier à empaqueter');
        const body = {import_root: modal.dataset.importRoot, relative_path: modal.dataset.relativePath, folder_paths: folderPaths};
        const packageButton = document.getElementById('archive-package-selected');
        if (packageButton) {
            packageButton.disabled = true;
            packageButton.style.backgroundColor = '#fd7e14';
            packageButton.style.borderColor = '#fd7e14';
            packageButton.style.color = '#fff';
            packageButton.innerHTML = `${svgIcon('loader-circle', 'icon-spin')} Empaquetage en cours…`;
        }
        const response = await fetch('/api/import/archive-package-folders', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
        const data = await readJsonResponse(response);
        if (!response.ok || !data.success) throw new Error(data.error || 'Empaquetage impossible');
        const count = data.created.length;
        // Les CBZ créés sont enregistrés comme fichiers à revue manuelle. Recharge-les
        // immédiatement puis relance le matching normal: la série Bédéthèque trouvée doit
        // être visible dans la ligne sans obliger l'utilisateur à actualiser la page.
        await loadActiveDownloads();
        if (data.source_destination) {
            const createdPaths = new Set(data.created.map(item => item.path));
            for (const file of importFiles) {
                if (createdPaths.has(file.filepath)) {
                    file.destination = { ...data.source_destination };
                    file.auto_import_skip_reason = 'fichier empaqueté : import manuel à valider';
                }
            }
        }
        await autoMatchAll();
        actions.innerHTML = `<span style="color:#198754; font-weight:600;">✓ ${count} CBZ créé(s), série source affichée automatiquement. Les sources sont conservées.</span>`;
    } catch (error) {
        actions.innerHTML = `<span style="color:#dc3545; font-weight:600;">${svgIcon('circle-x')} ${escapeHtml(error.message)}</span>`;
    }
}

function closeArchiveContentModal() { document.getElementById('archive-content-modal')?.classList.remove('active'); }

function _convertActionHtml(file) {
    if (!file.convertible) return '';
    const label = file.convertible === 'pdf'
        ? 'PDF - convertis en CBZ pour permettre l\'écriture des métadonnées Bédéthèque'
        : "Ce fichier n'est pas un CBZ : il sera converti en CBZ pendant l'import";
    return `
        <div class="import-auto-skip-explanation">
            ${svgIcon('refresh-cw')} ${escapeHtml(label)}
        </div>
    `;
}

// Extrait de _importFileRowHtml pour être réutilisable par displayImportFiles (voir
// _isFileImportingNow plus bas et son usage dans fileEntries): "quand tu importes un
// fichier en cours il est rajouté en bout de tableau [...] tout en bas du tableau c'est
// pas tres bien" - un fichier "Import en cours" reste ENCORE calculé ici avec la même
// formule exacte (une seule source de vérité), mais n'est plus forcément affiché comme
// une ligne de CE tableau - voir plus bas.
function _isFileImportingNow(file) {
    // Le statut « importing » est partagé par tous les tomes d'un pack. La réclamation
    // de CE chemin identifie le seul fichier réellement traité à cet instant.
    return importingFilepaths.has(file.filepath);
}

// Ligne d'un fichier prêt à importer (déjà scanné sur disque, voir scan_import_directory) -
// extrait de displayImportFiles pour être réutilisable: une ligne "pack" en attente (voir
// _pendingPackGroupRowHtml plus bas) a besoin d'afficher ces mêmes fichiers, avec toutes
// leurs actions (destination/tome/suppression), imbriqués sous sa propre ligne dépliante
// plutôt qu'en tête de tableau.
function _importFileRowHtml(file, index) {
    const hasDestination = file.destination;
    const hasKnownVolume = _hasKnownVolume(file);
    const hasDatabaseVolume = !!file.destination?.volume_id;
    // "en import en cours je ne devrais plus rien changer. c'est uniquement en mode
    // import manuel" - calculé une seule fois ici (avant albumCellHtml/_volumeCellHtml/
    // statusBadge, qui en ont tous besoin) plutôt que recalculé séparément à chaque
    // Seul un fichier réellement réclamé par l'import verrouille ses actions et porte
    // le badge « Import en cours ». Les autres membres du pack restent visibles.
    const isImportingNow = _isFileImportingNow(file);
    // « quand il y a Prêt — import automatique on sait pas trop ce qui se passe. il faudrait
    // que la ligne ne soit pas modifiable » - un fichier que l'import automatique va
    // reprendre tout seul est verrouillé comme un import en cours (mêmes critères que le
    // badge « Prêt — import automatique » plus bas). « Reprendre la main » le repasse en
    // import manuel si besoin.
    const awaitingAutoImport = !!hasDestination && hasKnownVolume && !hasDatabaseVolume && !isImportingNow
        && !file.validation_error && file.parsed.tracked_volume_conflict == null
        && ['completed', 'importing'].includes(file.destination.download_status)
        && !file.auto_import_skip_reason && !file.manual_override;
    const isLocked = isImportingNow || awaitingAutoImport;
    // Colonne Album: même rendu que les lignes de téléchargement (_seriesCellHtml), pour que
    // la ligne ne change pas d'aspect entre téléchargement et import. Sans destination,
    // bouton d'assignation et lien Bédéthèque deviné d'après le titre (mis en cache sur le
    // fichier: parcourt toutes les séries de toutes les bibliothèques).
    const albumCellHtml = hasDestination
        ? _seriesCellHtml(
            file.destination.is_new_series ? null : file.destination.series_id,
            file.destination.series_title,
            {
                bedethequeUrl: file.destination.bedetheque_url,
                extraHtml: (file.destination.is_new_series ? ' · nouvelle série' : '') + (isLocked ? '' : `
                    <button class="btn-icon-only" onclick="openDestinationModal(${index})" data-tooltip="Modifier">${svgIcon('pencil')}</button>
                    <button class="btn-icon-only" onclick="removeDestination(${index})" data-tooltip="Retirer l'assignation">${svgIcon('x')}</button>`),
            })
        : `<div class="import-series-cell"><button class="btn-icon-only" onclick="openDestinationModal(${index})" data-tooltip="Assigner une destination (série existante ou nouvelle, avec matching Bédéthèque)">${svgIcon('pin')}</button>${file._bedethequeLinkHtml ?? (file._bedethequeLinkHtml = buildBedethequeLinkHtml(fileGroupTitle(file)))}</div>`;
    const trackedConflictVolume = file.parsed.tracked_volume_conflict;
    // « pourquoi ça met encore En copie, c'est fini depuis longtemps » : un fichier incomplet
    // qui ne bouge plus depuis 30 min n'est plus en copie, son téléchargement s'est arrêté
    // avant la fin (torrent retiré du client, par exemple) - il ne se complétera pas seul.
    const incompleteStale = file.download_incomplete && file.mtime
        && (Date.now() / 1000 - Number(file.mtime)) > 30 * 60;
    const statusBadge = incompleteStale && !file.validation_error
        ? `<div class="import-status-stack"><span class="import-status-pill import-status-warn" data-tooltip="Fichier incomplet (${escapeHtml(file.download_incomplete)}) et plus aucune progression depuis ${escapeHtml(_importDateValue(file.mtime))} : le téléchargement s'est arrêté avant la fin. À retélécharger ou supprimer.">${svgIcon('triangle-alert')} Interrompu</span><div class="import-status-actions"><button type="button" class="btn-icon-only" ${file._rescanning ? 'disabled' : ''} onclick="retryAutoImportFile(${index})" data-tooltip="Revérifier maintenant" aria-label="Revérifier maintenant">${svgIcon(file._rescanning ? 'loader-circle' : 'refresh-cw', file._rescanning ? 'icon-spin' : '')}</button></div></div>`
        : file.download_incomplete && !file.validation_error
        ? `<span class="import-status-pill import-status-wait" data-tooltip="Téléchargement ou copie pas encore terminé (${escapeHtml(file.download_incomplete)}) : importé automatiquement dès qu'il sera complet">${svgIcon('loader-circle', 'icon-spin')} En copie</span>`
        : file.validation_error
        ? (file.forceImport
            ? `<span class="import-status-pill import-status-warn" data-tooltip="${escapeHtml(file.validation_error)} — import forcé malgré la corruption">${svgIcon('triangle-alert')} Corrompu (forcé)</span>`
            : `<div class="import-status-stack"><span class="import-status-pill import-status-error" data-tooltip="${escapeHtml(file.validation_error)}">${svgIcon('circle-x')} Corrompu</span><div class="import-status-actions"><button type="button" class="btn-icon-only" ${file._rescanning ? 'disabled' : ''} onclick="rescanCorruptedFile(${index})" data-tooltip="Revérifier maintenant" aria-label="Revérifier maintenant">${svgIcon(file._rescanning ? 'loader-circle' : 'refresh-cw', file._rescanning ? 'icon-spin' : '')}</button>${file.convertible && String(file.convertible).startsWith('mislabeled-') ? `<button type="button" class="btn-icon-only" onclick="convertMislabeledImportFile(${index})" data-tooltip="Convertir en CBZ" aria-label="Convertir en CBZ">${svgIcon('file-cog')}</button>` : ''}<button type="button" class="btn-icon-only" onclick="forceImportCorruptedFile(${index})" data-tooltip="Importer quand même" aria-label="Importer quand même">${svgIcon('file-check')}</button></div></div>`)
        : trackedConflictVolume != null
        ? `<span style="color:#e67e22; font-weight:600;" data-tooltip="Le tome ${escapeHtml(String(trackedConflictVolume))} était attendu (recherché), mais ce fichier est en réalité ${file.parsed.is_integral ? 'une intégrale' : file.parsed.is_hs ? 'un hors-série' : file.parsed.is_episode ? 'un épisode' : 'un one-shot'} - à vérifier avant de valider">${svgIcon('triangle-alert')} Tome inattendu</span>`
        : isImportingNow
            ? `<span style="color:#e67e22; font-weight:600;">${svgIcon('loader-circle', 'icon-spin')} Import en cours</span>`
        : file.destination?.download_status === 'pending'
            ? `<span style="color:#6c757d; font-weight:600;">${svgIcon('loader-circle', 'icon-spin')} Téléchargement...</span>`
        : hasDatabaseVolume
            ? `<span style="color:#e67e22; font-weight:600;" data-tooltip="Cet album existe déjà dans la base Bullarr. Choisissez explicitement si le nouveau fichier doit le remplacer.">${svgIcon('triangle-alert')} Fichier existant — choix manuel</span>`
        // Un autre fichier du même téléchargement est en cours d'import: celui-ci attend son tour.
        : awaitingAutoImport && file.destination.download_status === 'importing'
            ? `<span style="color:#e67e22; font-weight:600;" data-tooltip="Un autre fichier de ce téléchargement est en cours d'import - celui-ci suit automatiquement">${svgIcon('history')} En file d'attente — import automatique</span>`
        // Sans numéro de tome, rien ne peut être importé (ni automatiquement ni à la main).
        : hasDestination && !hasKnownVolume
            ? `<span style="color:#e67e22; font-weight:600;" data-tooltip="Choisissez le tome dans la colonne Volume avant d'importer">${svgIcon('triangle-alert')} Tome manquant</span>`
        : file.destination?.download_status === 'completed'
            ? (file.auto_import_skip_reason
                ? `<span style="color:var(--color-success); font-weight:600;" data-tooltip="L'import automatique ne prendra pas ce fichier (voir raison ci-dessus) - cliquez sur « Importer » pour le valider manuellement">${svgIcon('check')} Import manuel à valider</span>`
                : file.manual_override
                    ? `<span style="color:var(--color-success); font-weight:600;" data-tooltip="Assignation faite à la main - cliquez sur « Importer » pour valider, l'import automatique ne le reprendra pas tout seul">${svgIcon('check')} Import manuel à valider</span>`
                    : `<span style="color:var(--color-success); font-weight:600;" data-tooltip="Aucune action nécessaire - importé automatiquement dans les secondes qui suivent">${svgIcon('check')} Import automatique en attente</span>`)
        // "au lieu de Pret met une information sur ce qu'il faut faire. attente
            // d'import manuelle, etc..." - cette branche n'est atteinte QUE quand
            // isImportingNow est false alors que hasDestination && hasKnownVolume sont
            // vrais: par construction (voir _isFileImportingNow plus haut), ça veut dire
            // soit manual_override (assignation faite à la main, voir "si jai a faire
            // manuelement un matching alors met un flag pas dimport automayique"), soit
            // auto_import_skip_reason (déjà expliqué dans son propre bandeau juste
            // au-dessus, voir "Pas repris par l'import automatique") - dans les DEUX cas,
            // le scheduler planifié ne le reprendra JAMAIS tout seul: "✓ Prêt" nu
            // laissait croire à tort qu'aucune action n'était nécessaire, alors qu'un
            // clic sur "Importer" (ou la sélection groupée) est la SEULE façon de le
            // finaliser.
            : hasDestination && hasKnownVolume
                ? `<span style="color:var(--color-success); font-weight:600;" data-tooltip="${file.auto_import_skip_reason ? "L'import automatique ne prendra pas ce fichier (voir raison ci-dessus) - cliquez sur « Importer » pour le valider manuellement" : 'Assignation faite à la main - cliquez sur « Importer » pour valider, l\'import automatique ne le reprendra pas tout seul'}">${svgIcon('check')} Import manuel à valider</span>`
                : hasDestination
                    ? `<span style="color:#e67e22; font-weight:600;">${svgIcon('triangle-alert')} Tome manquant</span>`
                    : `<span style="color:#dc3545; font-weight:600;">${svgIcon('triangle-alert')} Action requise</span>`;

    const owned = file.already_in_library;
    const ownedHtml = owned
        ? `<div class="import-auto-skip-explanation" data-tooltip="Ce tome a déjà un fichier dans la bibliothèque (${escapeHtml((owned.format || '').toUpperCase())}, ${formatBytes(owned.size)})">${owned.will_replace
            ? `${svgIcon('file-replace')} Déjà en bibliothèque (${formatBytes(owned.size)}) — ce fichier plus gros le remplacera`
            : `${svgIcon('check')} Déjà en bibliothèque (${formatBytes(owned.size)}) — ce fichier sera ignoré (doublon)`}</div>`
        : '';
    return `
        <tr class="${owned ? 'volume-table-row-owned' : ''}" style="border-bottom:1px solid #f0f0f0;">
            <td>${hasDestination ? `
                <input type="checkbox" class="import-file-select" data-import-file-index="${index}"
                       ${_isFileSelected(file) ? 'checked' : ''}${isLocked ? ' disabled' : ''}
                       onchange="toggleFileSelection(${index}, this.checked)"
                       data-tooltip="${(file.validation_error && !file.forceImport) ? 'Fichier corrompu - sélectionnable pour réassignation, import bloqué jusqu’au rescan' : 'Sélectionner pour importer ou assigner plusieurs fichiers à une même série'}">
            ` : `
                <input type="checkbox" class="import-file-select" data-import-file-index="${index}"
                       ${file._bulkSelected ? 'checked' : ''}
                       onchange="toggleUnassignedSelection(${index}, this.checked)"
                       data-tooltip="${(file.validation_error && !file.forceImport) ? 'Fichier corrompu - sélectionnable pour réassignation, import bloqué jusqu’au rescan' : 'Sélectionner pour assigner plusieurs fichiers à la même série d\'un coup'}">
            `}</td>
            <td class="import-date-cell">${_importDateCellHtml(_importDateRawForFile(file))}</td>
            <td>${clientBadgeHtml(file.client, file.destination?.tracking_id ?? file.pack_download_id)}</td>
            <td class="import-files-table-filename">
                <div style="font-weight:600;" data-tooltip="${escapeHtml(file.filename)}">${escapeHtml(file.filename)}</div>
                <div style="font-size:0.9em;">${formatBytes(file.file_size)}</div>
                ${ownedHtml}
                ${file.auto_import_skip_reason && !file.download_incomplete ? `<div class="import-auto-skip-explanation">${svgIcon('ban')} Pas repris par l'import automatique : ${escapeHtml(file.auto_import_skip_reason)}${/^(Échec|Fichier)/.test(file.auto_import_skip_reason) ? `<button type="button" class="btn-neutral-sm" style="margin-left:6px;" ${file._rescanning ? 'disabled' : ''} onclick="retryAutoImportFile(${index})" data-tooltip="Oublie l'échec et relance l'import automatique de ce fichier maintenant (utile si le fichier n'était pas encore complètement arrivé)">${svgIcon('refresh-cw')} ${file._rescanning ? 'Vérification…' : 'Réessayer'}</button>` : ''}</div>` : ''}
                ${_convertActionHtml(file)}
                ${hasDatabaseVolume ? `<div class="import-auto-skip-explanation">⚠️ Album déjà enregistré dans Bullarr.<button type="button" class="btn-neutral-sm" style="margin-left:6px;" onclick="openDestinationModal(${index})">Remplacer le fichier existant</button></div>` : ''}
                ${_archiveContentActionHtml(file)}
            </td>
            <td>${albumCellHtml}</td>
            <td>${_volumeCellHtml(file, index, isLocked)}</td>
            <td class="import-ext-cell" style="text-align:center; text-transform:uppercase; color:var(--color-text-muted); font-size:0.85em; white-space:nowrap;">${escapeHtml(_importFileExtension(file))}</td>
            <td style="text-align:center;">
                <div>${statusBadge}</div>
                ${awaitingAutoImport ? `<button type="button" class="btn-neutral-sm" onclick="takeManualControl(${index})" data-tooltip="Empêche l'import automatique et rend la ligne modifiable">Reprendre la main</button>` : ''}
                ${isLocked ? '' : `<button class="btn-icon-only" onclick="deleteImportFile(${index})" data-tooltip="Supprimer définitivement ce fichier du disque">${svgIcon('trash-2')}</button>`}
            </td>
        </tr>
    `;
}

// Repasse une ligne verrouillée (« Prêt — import automatique ») en import manuel: le
// fichier est marqué côté serveur pour que l'import automatique ne le reprenne plus.
async function takeManualControl(index) {
    const file = importFiles[index];
    if (!file) return;
    // La ligne se déverrouille tout de suite; l'enregistrement côté serveur suit, et la ligne
    // est reverrouillée avec un message si il échoue.
    const previous = file.manual_override;
    file.manual_override = true;
    displayImportFiles();
    try {
        const response = await fetch('/api/import/mark-manual', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ filepath: file.filepath, destination: file.destination })
        });
        const data = await readJsonResponse(response);
        if (!response.ok || !data.success) throw new Error(data.error || 'Impossible de reprendre la main');
    } catch (error) {
        file.manual_override = previous;
        displayImportFiles();
        importNotify('Erreur : ' + error.message);
    }
}

function _visiblePendingDownloads() {
    const trackingIdsWithRealFile = new Set(
        importFiles.map(f => f.destination && f.destination.tracking_id).filter(id => id != null)
    );
    const liveTrackingIds = new Set(activeDownloads.map(a => a.item.tracking_id).filter(id => id != null));
    const packGroupsById = new Map(_pendingPackGroups().map(g => [g.pending.id, g]));
    return pendingDownloads.filter(p => {
        const group = packGroupsById.get(p.id);
        const hasMatchedItems = group && (group.fileMatches.length > 0 || group.folderMatches.length > 0);
        if (group && hasMatchedItems) return true;
        if (trackingIdsWithRealFile.has(p.id)) return false;
        if (p.is_pack && liveTrackingIds.has(p.id)) return false;
        return true;
    });
}

function _pendingPackGroups() {
    return pendingDownloads
        .map(pending => ({
            pending,
            fileMatches: importFiles
                .map((file, index) => ({ file, index }))
                .filter(({ file }) => file.pack_download_id === pending.id || (file.destination && file.destination.tracking_id === pending.id))
                .sort((a, b) => {
                    if (importTableSort.column) return _compareImportFiles(a.file, b.file, importTableSort.column, importTableSort.direction);
                    return a.file._order - b.file._order;
                }),
            folderMatches: incompatibleFolders
                .map((folder, index) => ({ folder, index }))
                .filter(({ folder }) => folder.pack_download_id === pending.id),
        }))
        // "you don't need to have pack for this behavior. check if there are more than 1
        // file" - le flag is_pack (mot-clé "PACK"/plage de tomes détecté au moment de
        // l'ajout, voir mark_download_pending) n'est plus consulté ici du tout: un
        // téléchargement de PLUSIEURS fichiers mérite un groupe dépliant qu'il ait ou non
        // été étiqueté "pack" par ce heuristique de nommage, faux-négatif inclus (ex.
        // "BDPACK" collé sans séparateur, ou un simple torrent multi-fichiers jamais
        // annoncé comme pack). Compte les fichiers RÉELS, pas le nombre d'ENTRÉES: un
        // dossier incompatible (voir incompatible_folders côté scan_import_directory)
        // compte pour un seul élément dans folderMatches mais peut contenir des centaines
        // Technical rationale retained for maintainability.
        // sans folder.file_count ici, ce cas ne dépassait jamais le seuil de 1.
        .filter(({ pending, fileMatches, folderMatches }) => {
            const totalFiles = fileMatches.length
                + folderMatches.reduce((sum, { folder }) => sum + (folder.file_count || 1), 0);
            // Un torrent à plusieurs fichiers est marqué pack par le serveur dès qu'il est
            // terminé chez le client: son groupe s'affiche dès le premier fichier arrivé, pas
            // seulement quand deux fichiers sont déjà là.
            if (pending.is_pack && totalFiles >= 1) return true;
            // Une archive-conteneur (placeholder « Voir le contenu ») forme déjà un groupe à
            // elle seule, même avant le premier empaquetage.
            return totalFiles > 1 || fileMatches.some(({ file }) => file.is_container);
        });
}

function togglePendingPackGroup(pendingId) {
    if (expandedPackIds.has(pendingId)) expandedPackIds.delete(pendingId);
    else expandedPackIds.add(pendingId);
    const detailRow = document.getElementById(`pending-pack-${pendingId}-files`);
    if (!detailRow) return;
    const isExpanded = expandedPackIds.has(pendingId);
    detailRow.style.display = isExpanded ? 'table-row' : 'none';
    if (isExpanded) {
        // Le contenu des archives-conteneurs se charge à la première ouverture.
        const group = _pendingPackGroups().find(g => g.pending.id === pendingId);
        if (group && group.fileMatches.some(({ file }) => file.is_container && !archiveContentCache.has(_archiveKey(file)))) {
            displayImportFiles();
        }
    }
    // "0 fichier prêt à importer + 1 dossier incompatible?? why i cannot see the content
    // of the dossier" - un pack qui ne contient qu'un dossier incompatible cachait son
    // contenu derrière un DEUXIÈME dépli imbriqué (l'icône œil de la propre ligne du
    // dossier, voir _incompatibleFolderRowHtml) en plus de celui-ci - ouvre directement la
    // liste des fichiers de chaque dossier incompatible nichée dès ce premier dépli,
    // seulement si elle n'est pas déjà ouverte (sinon un second clic sur le chevron du
    // pack la refermerait via .click() en plus de la rouvrir un peu plus haut).
    if (isExpanded) {
        detailRow.querySelectorAll('.incompatible-folder-eye-btn').forEach(btn => {
            const filesRow = document.getElementById(btn.dataset.filesRowId);
            if (filesRow && filesRow.style.display === 'none') btn.click();
        });
    }
}

function _packMemberSubfolder(relativePath) {
    const parts = (relativePath || '').split('/');
    return parts.slice(1, -1).join('/');
}

// Regroupe fileMatches/folderMatches d'un pack par sous-dossier d'origine (racine du
// pack d'abord, puis sous-dossiers par ordre alphabétique) - une liste plate mélangeait
// jusqu'ici des tomes normaux et des dossiers "Bonus"/"Hors série" sans distinction.
function _groupPackMembersBySubfolder(fileMatches, folderMatches) {
    const groups = new Map();
    const getGroup = (key) => {
        if (!groups.has(key)) groups.set(key, { files: [], folders: [] });
        return groups.get(key);
    };
    fileMatches.forEach(m => getGroup(_packMemberSubfolder(m.file.relative_path)).files.push(m));
    folderMatches.forEach(m => getGroup(_packMemberSubfolder(m.folder.relative_path)).folders.push(m));

    return [...groups.entries()].sort(([a], [b]) => {
        if (a === '') return -1;
        if (b === '') return 1;
        return a.localeCompare(b, 'fr', { numeric: true, sensitivity: 'base' });
    });
}

// Contenu d'une archive-conteneur affiché DANS le dépli du pack (pas de modale): liste
// chargée à la première ouverture, puis gardée en cache (le tableau est reconstruit à
// chaque rafraîchissement) avec les dossiers cochés.
const archiveContentCache = new Map();
const archiveSelectedFolders = new Map();
// Dossiers repliés par l'utilisateur ("<archive>::<dossier>"): le tableau est reconstruit à
// chaque rafraîchissement, sans cette mémoire un dossier replié se rouvrirait aussitôt.
const archiveCollapsedFolders = new Set();
const archiveExpandedFolders = new Set();

function onInlineArchiveFolderToggle(details) {
    const container = details.closest('.archive-inline');
    if (!container) return;
    const id = `${container.dataset.archiveKey}::${details.dataset.folderPath}`;
    if (details.open) { archiveCollapsedFolders.delete(id); archiveExpandedFolders.add(id); }
    else { archiveCollapsedFolders.add(id); archiveExpandedFolders.delete(id); }
}

function _archiveKey(file) { return `${file.import_root}::${file.relative_path}`; }

async function _loadArchiveContent(file) {
    const key = _archiveKey(file);
    if (archiveContentCache.has(key)) return;
    archiveContentCache.set(key, { loading: true });
    try {
        const params = new URLSearchParams({ import_root: file.import_root, relative_path: file.relative_path });
        const response = await fetch(`/api/import/archive-content?${params}`);
        const data = await readJsonResponse(response);
        if (!response.ok || !data.success) throw new Error(data.error || 'Archive illisible');
        archiveContentCache.set(key, { data });
    } catch (error) {
        archiveContentCache.set(key, { error: error.message });
    }
    displayImportFiles();
}

function _archiveInlineTreeHtml(entries, selected, key) {
    const root = { dirs: {}, files: [] };
    for (const entry of entries || []) {
        if (entry.kind === 'directory') continue;
        const parts = entry.path.split('/').filter(Boolean);
        let node = root;
        parts.forEach((part, i) => {
            if (i === parts.length - 1) node.files.push({ name: part, entry });
            else node = node.dirs[part] ||= { dirs: {}, files: [] };
        });
    }
    const renderFiles = (node) => node.files.map(({ name, entry }) =>
        `<div style="padding:2px 6px; font-size:0.85em; border-bottom:1px solid var(--color-border, #eee); overflow-wrap:anywhere;">📄 ${escapeHtml(name)} <span style="color:var(--color-text-muted);">(${formatBytes(entry.size)})</span></div>`
    ).join('');
    const render = (node, prefix = '') => Object.entries(node.dirs).sort().map(([name, child]) => {
        const path = prefix ? `${prefix}/${name}` : name;
        const hasFiles = child.files.length > 0;
        const fileCount = hasFiles ? ` <span style="color:var(--color-text-muted);">(${child.files.length} fichier${child.files.length > 1 ? 's' : ''})</span>` : '';
        // Seuls les dossiers qui contiennent eux-mêmes des images sont empaquetables. Un
        // dossier qui ne contient que des sous-dossiers (la racine du pack) offre juste un
        // « tout cocher » qui coche ses enfants, sans compter lui-même dans la sélection.
        const checkbox = hasFiles
            ? `<input type="checkbox" class="archive-inline-folder" data-folder-path="${escapeHtml(path)}"${selected.has(path) ? ' checked' : ''} onchange="toggleInlineArchiveFolder(this)">`
            : `<input type="checkbox" class="archive-inline-parent" data-tooltip="Cocher tous les dossiers qu'il contient" onchange="toggleInlineArchiveFolder(this)">`;
        // Un dossier de pages (des centaines de fichiers) démarre replié: la liste serait
        // interminable. Les dossiers parents restent ouverts pour voir les albums.
        const defaultOpen = !hasFiles;
        const id = `${key}::${path}`;
        const open = archiveCollapsedFolders.has(id) ? '' : (archiveExpandedFolders.has(id) || defaultOpen ? ' open' : '');
        return `<details${open} data-folder-path="${escapeHtml(path)}" ontoggle="onInlineArchiveFolderToggle(this)"><summary style="cursor:pointer;"><label onclick="event.stopPropagation()">${checkbox} 📁</label> ${escapeHtml(name)}${fileCount}</summary><div style="padding-left:16px;">${render(child, path)}${renderFiles(child)}</div></details>`;
    }).join('');
    return render(root) + renderFiles(root) || '<p style="margin:4px 0;">Aucune entrée.</p>';
}

function _archiveInlineHtml(file) {
    const key = _archiveKey(file);
    const entry = archiveContentCache.get(key);
    if (!entry || entry.loading) return `<div style="padding:6px 0;">${svgIcon('loader-circle', 'icon-spin')} Lecture de l'archive…</div>`;
    if (entry.error) return `<div style="padding:6px 0; color:#dc3545;">${svgIcon('circle-x')} ${escapeHtml(entry.error)}</div>`;
    const selected = archiveSelectedFolders.get(key) || new Set();
    const keyAttr = escapeForAttribute(key);
    return `
        <div class="archive-inline" data-archive-key="${escapeHtml(key)}" style="margin-top:6px;">
            <div style="font-size:0.88em; margin-bottom:6px; padding:8px 10px; border-radius:8px; background:var(--color-surface); border:1px solid var(--color-border);">${entry.data.format === 'zip'
                ? `<strong>Que faire ?</strong> Cochez le dossier de chaque album ci-dessous, puis « Empaqueter » : chaque dossier devient un fichier CBZ, qui apparaît ensuite sous « Volumes empaquetés » pour être importé.`
                : `<strong>Que faire ?</strong> Bullarr ne sait découper que les archives ZIP. Extrayez cette archive ${escapeHtml(entry.data.format.toUpperCase())} dans le dossier surveillé : ses albums apparaîtront ici pour être importés. Ensuite, validez le pack comme terminé (${svgIcon('check-check')}) ou supprimez-le.`}</div>
            <div style="color:var(--color-text-muted); font-size:0.85em; margin-bottom:4px;">${escapeHtml(entry.data.format.toUpperCase())} · ${entry.data.total_count} entrée(s)${entry.data.truncated ? ' · liste plafonnée' : ''}</div>
            ${entry.data.format === 'zip' ? `<button type="button" class="btn btn-sm archive-inline-package" ${selected.size ? '' : 'disabled'} data-import-root="${escapeHtml(file.import_root)}" data-relative-path="${escapeHtml(file.relative_path)}" onclick="packageInlineArchive(this)">📦 Empaqueter les dossiers cochés (${selected.size})</button> <span class="archive-inline-message"></span>` : ''}
            <div style="margin-top:4px; max-height:320px; overflow:auto;">${_archiveInlineTreeHtml(entry.data.entries, selected, key)}</div>
        </div>`;
}

function toggleInlineArchiveFolder(checkbox) {
    const container = checkbox.closest('.archive-inline');
    const details = checkbox.closest('details');
    if (details) details.querySelectorAll('.archive-inline-folder, .archive-inline-parent').forEach(cb => { if (cb !== checkbox) cb.checked = checkbox.checked; });
    const selected = new Set([...container.querySelectorAll('.archive-inline-folder:checked')].map(cb => cb.dataset.folderPath));
    archiveSelectedFolders.set(container.dataset.archiveKey, selected);
    const button = container.querySelector('.archive-inline-package');
    if (button) {
        button.disabled = selected.size === 0;
        button.textContent = `📦 Empaqueter les dossiers cochés (${selected.size})`;
    }
}

async function packageInlineArchive(button) {
    const container = button.closest('.archive-inline');
    const message = container.querySelector('.archive-inline-message');
    const key = container.dataset.archiveKey;
    const folderPaths = [...(archiveSelectedFolders.get(key) || [])];
    try {
        if (!folderPaths.length) throw new Error('Cochez au moins un dossier à empaqueter');
        button.disabled = true;
        button.innerHTML = `${svgIcon('loader-circle', 'icon-spin')} Empaquetage en cours…`;
        const body = { import_root: button.dataset.importRoot, relative_path: button.dataset.relativePath, folder_paths: folderPaths };
        const response = await fetch('/api/import/archive-package-folders', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
        const data = await readJsonResponse(response);
        if (!response.ok || !data.success) throw new Error(data.error || 'Empaquetage impossible');
        archiveSelectedFolders.delete(key);
        await loadActiveDownloads();
        if (data.source_destination) {
            const createdPaths = new Set(data.created.map(item => item.path));
            for (const file of importFiles) {
                if (createdPaths.has(file.filepath)) {
                    file.destination = { ...data.source_destination };
                    file.auto_import_skip_reason = 'fichier empaqueté : import manuel à valider';
                }
            }
        }
        await autoMatchAll();
        displayImportFiles();
    } catch (error) {
        button.disabled = false;
        button.textContent = '📦 Empaqueter les dossiers cochés';
        if (message) message.innerHTML = `<span style="color:#dc3545; font-weight:600;">${svgIcon('circle-x')} ${escapeHtml(error.message)}</span>`;
    }
}

function _pendingPackGroupRowHtml({ pending, fileMatches: allFileMatches, folderMatches }) {
    // L'archive-conteneur n'est qu'un placeholder (non importable): elle ne compte ni dans
    // les « prêts » ni dans les totaux, seuls les CBZ empaquetés depuis elle le font.
    const containerMatches = allFileMatches.filter(({ file }) => file.is_container);
    const fileMatches = allFileMatches.filter(({ file }) => !file.is_container);
    const rowId = `pending-pack-${pending.id}`;
    const isExpanded = expandedPackIds.has(pending.id);
    // Nombre de FICHIERS du pack sur le disque (et non de tomes annoncés dans le titre du
    // torrent: « 36/31 » mélangeait les deux - 31 tomes + 5 hors-séries = 36 fichiers).
    const total = fileMatches.length;
    const ownedCount = fileMatches.filter(({ file }) => file.already_in_library).length;
    const readyFileMatches = fileMatches.filter(({ file }) => file.destination && _hasKnownVolume(file));
    const readyCount = readyFileMatches.length;
    const autoReadyCount = readyFileMatches.filter(({ file }) => !file.auto_import_skip_reason && !file.manual_override).length;
    const packNeedsManualAction = readyCount > 0 && autoReadyCount < readyCount;
    const isImportingNow = _pendingImportingNow(pending)
        || fileMatches.some(({ file }) => _isFileImportingNow(file));
    const seriesLabel = _seriesCellHtml(pending.series_id, pending.series_title);
    return `
        <tr style="border-bottom:1px solid #f0f0f0;">
            <td><input type="checkbox" class="import-file-select" data-pending-id="${pending.id}" ${selectedPendingIds.has(pending.id) ? 'checked' : ''} onchange="togglePendingRowSelection(${pending.id}, this.checked)" data-tooltip="Sélectionner (assigner une série, supprimer…)"></td>
            <td class="import-date-cell">${_importDateCellHtml(pending?.created_at)}</td>
            <td>${clientBadgeHtml(pending.client, pending.id)}</td>
            <td class="import-files-table-filename">
                <button class="btn-icon-only" onclick="togglePendingPackGroup(${pending.id})" data-tooltip="Afficher/masquer les fichiers de ce pack" style="vertical-align:middle; margin-right:2px;">${svgIcon('chevron-down')}</button>
                <span style="font-weight:600;" data-tooltip="${escapeHtml(pending.title)}">${svgIcon('package')} ${escapeHtml(pending.series_title || pending.title)}</span>
                <div style="font-size:0.9em;">${isImportingNow
                    ? `${fileMatches.length} ${pluralize(fileMatches.length, 'fichier')} détecté${fileMatches.length > 1 ? 's' : ''} · import en cours`
                    : `${readyCount} ${pluralize(readyCount, 'fichier')} à importer${fileMatches.length !== readyCount ? ` (${fileMatches.length} au total)` : ''}${pending.expected_volume_count ? ` · ${pending.expected_volume_count} tomes annoncés` : ''}${ownedCount ? ` · ${ownedCount} déjà en bibliothèque` : ''}`}${folderMatches.length ? ` + ${folderMatches.length} ${pluralize(folderMatches.length, 'dossier incompatible', 'dossiers incompatibles')}` : ''}</div>
            </td>
            <td>${seriesLabel}</td>
            <td>—</td>
            <td class="import-ext-cell" style="text-align:center; text-transform:uppercase; color:var(--color-text-muted); font-size:0.85em; white-space:nowrap;">${escapeHtml([...new Set(fileMatches.map(({ file }) => _importFileExtension(file)))].filter(Boolean).join(', '))}</td>
            <td style="text-align:center; min-width:110px;">
                <div>${isImportingNow
                    ? `<span style="color:#e67e22; font-weight:600;">${svgIcon('loader-circle', 'icon-spin')} Import en cours</span>`
                    : _localCopyStatusHtml(pending) && !pending.awaiting_closure
                    ? _localCopyStatusHtml(pending)
                    : containerMatches.length && fileMatches.length === 0 && folderMatches.length === 0
                    ? `<span style="color:#e67e22; font-weight:600;" data-tooltip="Archive de plusieurs albums: dépliez, ouvrez « Voir le contenu » puis empaquetez les dossiers">${svgIcon('package')} À examiner</span>`
                    : total === 0
                    ? `<span style="font-size:0.85em;">${svgIcon('loader-circle', 'icon-spin')} En attente...</span>`
                    : readyCount === total && folderMatches.length === 0
                        ? (packNeedsManualAction
                            ? `<span style="color:var(--color-success); font-weight:600;" data-tooltip="Au moins un fichier de ce pack est bloqué en attente manuelle (skip_reason ou assignation à la main) - dépliez le pack pour voir lequel et cliquer sur « Importer »">${svgIcon('check')} Import manuel à valider</span>`
                            : `<span style="color:var(--color-success); font-weight:600;" data-tooltip="Tous les fichiers de ce pack seront importés automatiquement">${svgIcon('check')} Import automatique en attente</span>`)
                        : `<span style="color:#e67e22; font-weight:600;" data-tooltip="Fichiers dont la série et le tome sont identifiés, sur le nombre de fichiers du pack">${readyCount} sur ${total} ${pluralize(total, 'fichier')} importables</span>`}</div>
                ${containerMatches.length ? `<button class="btn-icon-only" onclick="completePackGroup(${pending.id}, [${containerMatches.map(m => m.index).join(',')}], this)" data-tooltip="Valider ce pack comme terminé (volumes empaquetés puis importés) : il disparaît de la page" aria-label="Valider le pack comme terminé">${svgIcon('check-check')}</button>` : ''}
                <button class="btn-icon-only" onclick="removePendingPack(${pending.id}, [${allFileMatches.map(fm => fm.index).join(',')}], [${folderMatches.map(fm => fm.index).join(',')}], this)" data-tooltip="Supprimer le pack ET ses fichiers/dossiers déjà arrivés sur disque">${svgIcon('trash-2')}</button>
            </td>
        </tr>
        <tr id="${rowId}-files" style="display:${isExpanded ? 'table-row' : 'none'};">
            <td colspan="8" style="padding:0 10px 10px 30px; background:var(--color-surface-alt);">
                <table style="width:100%; border-collapse:collapse;">
                    <tbody>
                        ${containerMatches.map(({ file }) => {
                            if (isExpanded) _loadArchiveContent(file);
                            return `
                            <tr>
                                <td colspan="8" style="padding:8px 4px; border-bottom:1px solid var(--color-border, #eee);">
                                    ${svgIcon('package')} <span style="font-weight:600; overflow-wrap:anywhere;">${escapeHtml(file.filename)}</span>
                                    <span style="color:var(--color-text-muted);">(${formatBytes(file.file_size)})</span>
                                    <div style="color:var(--color-text-muted); font-size:0.85em; margin-top:2px;">Cette archive contient plusieurs albums : elle ne s'importe pas d'un bloc.</div>
                                    ${isExpanded || archiveContentCache.has(_archiveKey(file)) ? _archiveInlineHtml(file) : ''}
                                </td>
                            </tr>`;
                        }).join('')}
                        ${_groupPackMembersBySubfolder(fileMatches, folderMatches).map(([subfolder, group]) => {
                            const subfolderKey = `${pending.id}::${subfolder || '__root__'}`;
                            const isRootFolder = !subfolder;
                            const isCollapsed = !isRootFolder && !expandedPackSubfolders.has(subfolderKey);
                            const selectableFiles = _packFolderSelectableFiles(group);
                            const allSelected = _packFolderAllSelected(group);
                            // Sous une archive-conteneur, le groupe racine ne regroupe pas « le dossier du pack »
                            // mais les volumes empaquetés depuis elle - ne pas répéter le nom du ZIP.
                            const folderLabel = isRootFolder
                                ? (containerMatches.length ? 'Volumes empaquetés' : (pending.title || 'Dossier racine'))
                                : subfolder;
                            return `
                                <tr style="cursor:pointer;" onclick="${isRootFolder ? '' : `togglePackSubfolder('${escapeForAttribute(subfolderKey)}')`}">
                                    <td colspan="8" style="padding:6px 4px; font-weight:600; font-size:0.85em; color:var(--color-text-muted);">
                                        ${selectableFiles.length ? `<input type="checkbox" class="import-file-select" style="vertical-align:middle; margin-right:6px;" ${allSelected ? 'checked' : ''} onclick="event.stopPropagation()" onchange="toggleSubfolderSelection(${pending.id}, '${escapeForAttribute(subfolder)}', this.checked)" data-tooltip="Sélectionner tous les fichiers de ce dossier">` : ''}
                                        ${isRootFolder ? '' : `<span style="display:inline-block; vertical-align:middle; transition:transform 0.15s ease;${isCollapsed ? ' transform:rotate(-90deg);' : ''}">${svgIcon('chevron-down')}</span>`} ${svgIcon('folder')} ${escapeHtml(folderLabel)}
                                    </td>
                                </tr>
                                ${isCollapsed ? '' : `
                                    ${group.files.map(({ file, index }) => _importFileRowHtml(file, index)).join('')}
                                    ${group.folders.map(({ folder, index }) => _incompatibleFolderRowHtml(folder, index)).join('')}
                                `}
                            `;
                        }).join('')}
                    </tbody>
                </table>
            </td>
        </tr>
    `;
}

function _importingBannerLabels(importingFiles, pendingPackGroups) {
    // Les fichiers d'un pack sont retirés des lignes racines du tableau. Compter
    // leur groupe une seule fois, sinon le bandeau disparaît précisément quand
    // l'import se fait à partir d'une intégrale ou répète le nom de la série.
    // Libellé « Album – Tome N » (même texte que les colonnes Album/Volume), pas seulement
    // le nom du dossier ou de la série: « 1 import en cours : Alix » ne disait pas quel tome.
    const fileLabel = (file, fallbackTitle) => {
        const title = file.destination?.series_title || fallbackTitle || fileGroupTitle(file);
        const volume = _importFileVolumeText(file);
        return volume ? `${title} – ${volume}` : title;
    };
    const labels = importingFiles.map(file => fileLabel(file));
    for (const { pending, fileMatches } of pendingPackGroups) {
        const importingInPack = fileMatches.filter(({ file }) => _isFileImportingNow(file));
        const packTitle = pending.series_title || pending.title;
        if (importingInPack.length) {
            importingInPack.forEach(({ file }) => labels.push(fileLabel(file, packTitle)));
        } else if (_pendingImportingNow(pending)) {
            const volume = _pendingVolumeLabel(pending);
            labels.push(volume && volume !== '—' ? `${packTitle} – ${volume}` : packTitle);
        }
    }
    return labels;
}

function displayImportFiles() {
    const container = document.getElementById('import-files-container');
    const resultsSection = document.getElementById('scan-results');
    const hasAnything = importFiles.length > 0 || activeDownloads.length > 0 || pendingDownloads.length > 0 || incompatibleFolders.length > 0;
    // "do not display what files are on disk... never trigger a disk walk
    // automatically" - le bouton "Actualiser" (refreshImportsEnCours) vit DANS ce
    // conteneur (voir templates/import.html): affiché dès hasScannedOnce (le tout premier
    // rendu de la page), pas seulement quand hasAnything est vrai - sinon un premier
    // chargement sans rien de connu (aucun cache, aucun téléchargement actif/en attente)
    // cachait aussi le seul bouton permettant justement de déclencher un scan.
    if (resultsSection && (hasAnything || hasScannedOnce)) {
        resultsSection.style.display = 'block';
    }

    if (!hasAnything) {
        if (!hasScannedOnce) return;
        // Voir hasCheckedActiveDownloadsOnce: la base n'a pas encore été consultée (le
        // sondage /api/activity/status du chargement de page est toujours en vol) - ne
        // PAS affirmer "aucun téléchargement" tant que ce n'est pas confirmé, un pack
        // pourtant bien présent en base n'aurait alors fait que flasher ce message avant
        // de disparaître une fois loadActiveDownloads() résolu.
        if (!hasCheckedActiveDownloadsOnce) {
            container.innerHTML = `<div class="loading"><div class="spinner"></div><p>Chargement...</p></div>`;
            return;
        }
        // "do not display what files are on disk... never trigger a disk walk
        // automatically" - rien de connu (ni cache, ni téléchargement actif/en attente en
        container.innerHTML = `
            <div class="no-data">
                <h3>Aucun téléchargement suivi pour l'instant</h3>
            </div>
        `;
        return;
    }

    // Par défaut (importTableSort.column === null): ordre figé une seule fois à l'arrivée
    // de chaque fichier (voir _assignStableOrder - "keep it at its place", une correction
    // manuelle ne doit pas faire bouger la ligne). Un clic sur un en-tête (voir
    // setImportTableSort) bascule sur un tri de colonne explicite à la place, recalculé
    // dynamiquement à chaque rendu comme avant.
    _assignStableOrder(importFiles);
    const sortedEntries = importFiles
        .map((file, index) => ({ file, index }))
        .sort((a, b) => {
            if (importTableSort.column) return _compareImportFiles(a.file, b.file, importTableSort.column, importTableSort.direction);
            return a.file._order - b.file._order;
        });

    // "for import there should be a database of all the downloads. this is the base
    // reference that should be used for display" - un pack (torrent contenant plusieurs
    // tomes d'un coup, ex: "Videur.BD.HD.PACK.2024...") reste "en attente" (voir
    // get_pending_downloads/_pendingDownloadRowHtml) même une fois ses fichiers réellement
    // arrivés sur disque - regroupé ici sous une ligne dépliante à son nom (voir
    // _pendingPackGroups) dès que le serveur (scan_import_directory) a authoritativement
    // rattaché au moins un fichier/dossier à sa ligne active_downloads.
    const pendingPackGroups = _pendingPackGroups();
    const nestedInPackIndices = pendingPackGroups.reduce((set, { fileMatches }) => {
        fileMatches.forEach(({ index }) => set.add(index));
        return set;
    }, new Set());
    const nestedInPackFolderIndices = pendingPackGroups.reduce((set, { folderMatches }) => {
        folderMatches.forEach(({ index }) => set.add(index));
        return set;
    }, new Set());

    const importingEntries = sortedEntries
        .filter(({ file, index }) => !nestedInPackIndices.has(index) && _isFileImportingNow(file));
    const importingFiles = importingEntries.map(({ file }) => file);
    const importingRowsHtml = importingEntries.map(({ file, index }) => _importFileRowHtml(file, index)).join('');

    const fileEntries = sortedEntries
        .filter(({ file, index }) => !nestedInPackIndices.has(index)
            && !_isFileImportingNow(file)
            && _importNameMatches(file.filename)
            && _importTypeMatches(file.client)
            && _importAlbumMatches(_importFileAlbumText(file))
            && _importVolumeMatches(_importFileVolumeText(file))
            && _importExtensionMatches(_importFileExtension(file)))
        .map(({ file, index }) => ({ date: Number(file.mtime || 0) * 1000, html: _importFileRowHtml(file, index) }));
    const rowsHtml = fileEntries.map(e => e.html).join('');

    // Un dossier incompatible n'a ni client/album/volume/extension unique connus (voir
    // _incompatibleFolderRowHtml, ces colonnes y affichent "—"/une liste d'extensions) -
    // dès qu'un filtre Type/Album/Volume/Ext. est actif, ces lignes disparaissent
    // naturellement (aucune valeur ne peut correspondre), cohérent avec ce que montre
    // réellement le tableau.
    const incompatibleRowsHtml = incompatibleFolders
        .map((folder, index) => ({ folder, index }))
        .filter(({ folder, index }) => !nestedInPackFolderIndices.has(index)
            && _importNameMatches(folder.folder_name || folder.name || folder.path)
            && _importTypeMatches('') && _importAlbumMatches('') && _importVolumeMatches('') && _importExtensionMatches(''))
        .map(({ folder, index }) => _incompatibleFolderRowHtml(folder, index))
        .join('');

    const activeRows = importTableSort.column === 'volume'
        ? [...activeDownloads].sort((a, b) => _compareImportDownloadRows(a, b, importTableSort.direction))
        : importTableSort.column === 'date'
            ? [...activeDownloads].sort((a, b) => _compareImportDateRows(a, b, importTableSort.direction))
        : activeDownloads;
    // "item.name || item.title" comparait auparavant le nom au mauvais niveau (activeRows
    // contient des { clientKey, item }, pas directement des objets avec .name/.title - le
    // filtre Nom ne filtrait donc jamais réellement les téléchargements actifs) -
    // déstructuré ici pour de bon en ajoutant Type/Album/Volume/Ext. au même endroit.
    const activeEntries = activeRows
        .filter(({ clientKey, item }) => _importNameMatches(item.name || item.title)
            && _importTypeMatches(clientKey)
            && _importAlbumMatches(item.series_title)
            && _importVolumeMatches(item.volume_number ? `Tome ${item.volume_number}` : '')
            && _importExtensionMatches(_importFileExtension({ filename: item.name })))
        .map(entry => ({ date: Date.parse(entry.item?.created_at || '') || 0, priority: entry.item?.priority || 0, html: _activeDownloadRowHtml(entry) }));
    const visiblePending = _visiblePendingDownloads();
    const pendingRows = importTableSort.column === 'volume'
        ? [...visiblePending].sort((a, b) => _compareImportDownloadRows(a, b, importTableSort.direction))
        : importTableSort.column === 'date'
            ? [...visiblePending].sort((a, b) => _compareImportDateRows(a, b, importTableSort.direction))
        : visiblePending;
    const pendingEntries = pendingRows
        .filter(pending => {
            const volumeText = _pendingVolumeLabel(pending);
            return _importNameMatches(pending.title)
                && _importTypeMatches(pending.client)
                && _importAlbumMatches(pending.series_title)
                && _importVolumeMatches(volumeText === '—' ? '' : volumeText)
                && _importExtensionMatches(_importFileExtension({ filename: pending.title }));
        })
        .map(pending => {
            const group = pendingPackGroups.find(g => g.pending === pending);
            return { date: Date.parse(pending.created_at || '') || 0, priority: pending.priority || 0, html: group ? _pendingPackGroupRowHtml(group) : _pendingDownloadRowHtml(pending) };
        });

    const mainRowsHtml = importingRowsHtml + (importTableSort.column === 'date'
        ? [...pendingEntries, ...activeEntries, ...fileEntries]
            .sort((a, b) => importTableSort.direction === 'asc' ? a.date - b.date : b.date - a.date)
            .map(e => e.html).join('')
        : _prioritizedDownloadRowsHtml(pendingEntries, activeEntries) + rowsHtml);

    // Options des selects Type/Volume/Ext. (voir leurs commentaires): seulement ce qui
    // est réellement présent dans les données, PAS encore réduit par les autres filtres
    // actifs (calculé sur les tableaux non filtrés ci-dessus) - un select qui rétrécirait
    // tout seul selon un autre filtre serait déroutant. Album n'a pas cet équivalent
    // (texte libre, trop de valeurs possibles pour un select).
    const availableClientKeys = new Set();
    const availableVolumeLabels = new Set();
    const availableExtensions = new Set();
    importFiles.forEach(file => {
        if (file.client) availableClientKeys.add(file.client);
        const volumeText = _importFileVolumeText(file);
        if (volumeText) availableVolumeLabels.add(volumeText);
        const ext = _importFileExtension(file);
        if (ext) availableExtensions.add(ext);
    });
    activeDownloads.forEach(({ clientKey, item }) => {
        if (clientKey) availableClientKeys.add(clientKey);
        if (item.volume_number) availableVolumeLabels.add(`Tome ${item.volume_number}`);
        const ext = _importFileExtension({ filename: item.name });
        if (ext) availableExtensions.add(ext);
    });
    visiblePending.forEach(pending => {
        if (pending.client) availableClientKeys.add(pending.client);
        const volumeText = _pendingVolumeLabel(pending);
        if (volumeText && volumeText !== '—') availableVolumeLabels.add(volumeText);
        const ext = _importFileExtension({ filename: pending.title });
        if (ext) availableExtensions.add(ext);
    });

    // Bandeau au-dessus du tableau : fichiers autonomes et groupes d'intégrale/pack.
    // Nœud séparé de `container`, mis à jour indépendamment du tableau.
    const importBanner = document.getElementById('import-in-progress-banner');
    if (importBanner) {
        const labels = _importingBannerLabels(importingFiles, pendingPackGroups);
        // Import réclamé côté serveur mais aucun fichier de la page ne correspond (fichier
        // pas encore dans la liste, ou retiré du scan pendant son traitement): le bandeau
        // doit quand même s'afficher, avec le nom du fichier traité.
        if (labels.length === 0 && (importingFilepaths.size > 0 || currentlyProcessingFile)) {
            const path = currentlyProcessingFile?.filename || [...importingFilepaths][0] || '';
            labels.push(path.split('/').pop() || 'fichier');
        }
        if (labels.length > 0) {
            const names = labels.slice(0, 5).map(escapeHtml).join(', ');
            const extra = labels.length > 5 ? ` et ${labels.length - 5} ${pluralize(labels.length - 5, 'autre')}` : '';
            // Import bloqué (fichier traité depuis plus de IMPORT_STUCK_SECONDS): signalé ici,
            // dans le même bandeau, plutôt que dans un second bandeau dédié.
            const elapsed = currentlyProcessingFile?.elapsed_seconds ?? 0;
            const stuckHtml = elapsed > IMPORT_STUCK_SECONDS
                ? ` <span class="import-banner-stuck">${svgIcon('alert-triangle')} bloqué depuis ${elapsed >= 60 ? `${Math.floor(elapsed / 60)} min` : `${elapsed} s`}</span>`
                : '';
            importBanner.classList.toggle('import-in-progress-banner-stuck', !!stuckHtml);
            importBanner.innerHTML = `${svgIcon('loader-circle', 'icon-spin')} <span class="import-banner-text">${labels.length} ${pluralize(labels.length, 'import')} en cours : ${names}${extra}${stuckHtml}</span>
                <button type="button" class="btn-danger-sm import-banner-action" onclick="stopImport(this)" data-tooltip="Termine le fichier en cours, ne prend pas les suivants et met l'import automatique en pause">${svgIcon('circle-x')} Arrêter l'import</button>`;
            importBanner.style.display = 'flex';
        } else {
            importBanner.style.display = 'none';
        }
    }
    _renderImportPausedBanner();

    const existingScroll = container.querySelector('.import-files-scroll');
    const savedScrollLeft = existingScroll ? existingScroll.scrollLeft : 0;
    const savedScrollTop = existingScroll ? existingScroll.scrollTop : 0;

    container.innerHTML = `
        <div class="import-files-scroll" style="overflow-x:auto;">
            <table class="import-files-table">
                <thead>
                    <tr>
                        <th><input type="checkbox" id="import-select-all" class="import-file-select" onchange="toggleSelectAllFiles(this.checked)" data-tooltip="Tout sélectionner / tout désélectionner"></th>
                        ${_importTableHeaderHtml('date', 'Date')}
                        ${_importTypeFilterHeaderHtml(availableClientKeys)}
                        ${_importNameFilterHeaderHtml()}
                        ${_importAlbumFilterHeaderHtml()}
                        ${_importVolumeFilterHeaderHtml(availableVolumeLabels)}
                        ${_importExtensionFilterHeaderHtml(availableExtensions)}
                        ${_importTableHeaderHtml('status', 'Statut')}
                    </tr>
                </thead>
                <tbody>
                    ${incompatibleRowsHtml}
                    ${mainRowsHtml}
                </tbody>
            </table>
        </div>
        <div class="import-files-table-footer">
            <div id="import-bulk-assign-bar" class="import-bulk-assign-bar" style="display:none;"></div>
            <span id="assign-selected-count" class="import-group-meta-text"></span>
            <button class="btn-neutral-sm" onclick="openBulkAssignPendingDownloads()" id="assign-pending-selected-btn" disabled style="display:none;" data-tooltip="Une fenêtre par téléchargement coché, l'un après l'autre">${svgIcon('pin')} Assigner une série</button>
            <button class="btn-danger-sm" onclick="bulkDeleteSelectedImportFiles()" id="delete-selected-btn" disabled style="display:none;">${svgIcon('trash-2')} Supprimer la sélection</button>
            <button class="btn-neutral-sm" onclick="bulkControlSelectedDownloads(this.dataset.action, this)" id="pause-selected-btn" data-action="pause" disabled style="display:none;">${svgIcon('pause')} Mettre en pause</button>
            <button class="btn-neutral-sm" onclick="bulkConvertSelectedImportFiles()" id="convert-selected-btn" disabled style="display:none;">${svgIcon('refresh-cw')} Convertir en CBZ</button>
            <button class="btn btn-success" onclick="executeImport()" id="import-btn" disabled style="display:none;">${svgIcon('check')} Importer</button>
        </div>
    `;

    // Réapplique la position de défilement capturée avant la reconstruction ci-dessus
    // (voir le commentaire sur savedScrollLeft/savedScrollTop) - sur le NOUVEAU noeud
    // .import-files-scroll, celui d'avant ayant été détruit par innerHTML.
    const newScroll = container.querySelector('.import-files-scroll');
    if (newScroll && (savedScrollLeft || savedScrollTop)) {
        newScroll.scrollLeft = savedScrollLeft;
        newScroll.scrollTop = savedScrollTop;
    }

    // Reconstruit à chaque rendu (voir plus haut): sans ce rappel ici, le bouton Importer
    // fraîchement recréé perdait l'état disabled/enabled calculé par le dernier appel
    // externe à updateImportStats().
    updateImportStats();
    _updateImportBulkAssignBar();

    initClearableSearchInputs(container);
}

function toggleUnassignedSelection(index, checked) {
    importFiles[index]._bulkSelected = checked;
    _updateImportBulkAssignBar();
}

function _selectedFileIndicesForBulkAssignment() {
    // La même checkbox sert à sélectionner les fichiers déjà assignés (file.selected)
    // et ceux sans destination (file._bulkSelected). Les deux doivent pouvoir être
    // réassignés en masse, quelle que soit la raison qui a conduit à la revue manuelle.
    return importFiles
        .map((f, i) => i)
        .filter(i => !importFiles[i].is_container
            && ((importFiles[i].destination && importFiles[i].selected)
            || (!importFiles[i].destination && importFiles[i]._bulkSelected)));
}

function _updateImportBulkAssignBar() {
    const bar = document.getElementById('import-bulk-assign-bar');
    if (!bar) return;
    const count = _selectedFileIndicesForBulkAssignment().length;
    if (count === 0) {
        bar.style.display = 'none';
        bar.innerHTML = '';
        return;
    }
    bar.style.display = 'flex';
    bar.innerHTML = `
        <span class="import-bulk-assign-count">${count} ${pluralize(count, 'fichier')} ${pluralize(count, 'sélectionné')}</span>
        <button class="btn-neutral-sm" onclick="openBulkAssignDestinationModal()">${svgIcon('pin')} Assigner à une série</button>
        <button class="btn-neutral-sm" onclick="clearUnassignedSelection()">Annuler la sélection</button>
    `;
}

function clearUnassignedSelection() {
    // La barre regroupe aussi les fichiers déjà assignés: réinitialiser les deux
    // formes de sélection, sinon une ligne déjà liée resterait cochée après « Annuler ».
    importFiles.forEach(f => {
        f._bulkSelected = false;
        f.selected = false;
    });
    displayImportFiles();
}

function openBulkAssignDestinationModal() {
    const indices = _selectedFileIndicesForBulkAssignment();
    if (indices.length === 0) return;
    if (indices.length === 1) return openDestinationModal(indices);
    _startAssignQueue('file', indices);
}

// « Assigner à une série » sur plusieurs éléments cochés : une fenêtre par élément, l'une
// après l'autre, titre « (i/n) ». Annuler passe au suivant, × arrête. La série choisie pour
// l'élément précédent est reprise quand le nom de série deviné est le même (T01, T02…).
let _assignQueue = null;
const _ASSIGN_QUEUE_TITLES = {
    file: ['select-destination-modal', 'Sélectionner la destination'],
    tracking: ['tracking-edit-modal', 'Corriger la série / le tome suivis'],
};

function _startAssignQueue(kind, items) {
    _assignQueue = { kind, items, pos: -1, last: null };
    _advanceAssignQueue();
}

function stopAssignQueue() {
    const queue = _assignQueue;
    _assignQueue = null;
    if (queue) _setAssignQueueTitle(queue.kind, null);
}

function _setAssignQueueTitle(kind, text) {
    const [modalId, base] = _ASSIGN_QUEUE_TITLES[kind];
    const title = document.querySelector(`#${modalId} .modal-title`);
    if (title) title.textContent = text ? `${base} ${text}` : base;
}

function _assignQueueItemName(kind, item) {
    if (kind === 'file') return importFiles[item]?.filename || '';
    return item.title || '';
}

function _rememberAssignQueueChoice(libraryId, seriesId, name) {
    if (!_assignQueue || seriesId == null || seriesId === '') return;
    _assignQueue.last = { libraryId: String(libraryId || ''), seriesId: String(seriesId), guess: normalizeTitle(_seriesNameGuessFromFilename(name)) };
}

function _advanceAssignQueue() {
    const queue = _assignQueue;
    if (!queue) return;
    queue.pos += 1;
    // Éléments disparus entre-temps (importés, supprimés) : sautés.
    while (queue.pos < queue.items.length) {
        const item = queue.items[queue.pos];
        if (queue.kind === 'file' ? importFiles[item] : pendingDownloads.some(p => p.id === item.id)) break;
        queue.pos += 1;
    }
    if (queue.pos >= queue.items.length) {
        stopAssignQueue();
        return;
    }
    const item = queue.items[queue.pos];
    _setAssignQueueTitle(queue.kind, `(${queue.pos + 1}/${queue.items.length})`);
    if (queue.kind === 'file') {
        openDestinationModal(item);
    } else {
        openTrackingEditModal(item.id, item.series_id ?? null, item.volume_number ?? null, item.title, {
            is_integral: !!item.is_integral, integral_number: item.integral_number ?? null,
            is_hs: !!item.is_hs, hs_number: item.hs_number ?? null,
            is_episode: !!item.is_episode, episode_number: item.episode_number ?? null,
            special_volume_id: item.is_special ? (item.volume_id ?? null) : null,
        });
    }
    const last = queue.last;
    const alreadyAssigned = queue.kind === 'file' ? !!importFiles[item].destination : item.series_id != null;
    if (!last || alreadyAssigned || normalizeTitle(_seriesNameGuessFromFilename(_assignQueueItemName(queue.kind, item))) !== last.guess) return;
    // Même série devinée que l'élément précédent : son choix est pré-sélectionné.
    setTimeout(() => {
        if (_assignQueue !== queue) return;
        if (queue.kind === 'file') {
            const librarySelect = document.getElementById('destination-library');
            if (last.libraryId && librarySelect.value !== last.libraryId) { librarySelect.value = last.libraryId; loadLibrarySeries(); }
            const seriesSelect = document.getElementById('destination-series');
            if (![...seriesSelect.options].some(o => o.value === last.seriesId)) return;
            seriesSelect.value = last.seriesId;
            syncSeriesComboboxDisplay();
            if (seriesSelect.onchange) seriesSelect.onchange.call(seriesSelect);
        } else {
            const librarySelect = document.getElementById('tracking-edit-library');
            if (last.libraryId && librarySelect.value !== last.libraryId) { librarySelect.value = last.libraryId; _loadTrackingEditSeries(); }
            const seriesSelect = document.getElementById('tracking-edit-series');
            if (![...seriesSelect.options].some(o => o.value === last.seriesId)) return;
            seriesSelect.value = last.seriesId;
            syncSeriesComboboxDisplay('tracking-edit-series-search', 'tracking-edit-series');
            _onTrackingEditSeriesChange();
        }
    }, 150);
}

// Bouton « Annuler » des deux fenêtres : élément suivant de la file (ou simple fermeture).
function skipAssignQueueItem(kind) {
    if (kind === 'file') closeDestinationModal(); else closeTrackingEditModal();
    _advanceAssignQueue();
}

function openBulkAssignPendingDownloads() {
    const items = _visiblePendingDownloads().filter(p => selectedPendingIds.has(p.id));
    if (!items.length) return;
    _startAssignQueue('tracking', items);
}

// Un fichier sans aucun numéro/type de tome reconnu (ni volume, ni intégrale, ni
// hors-série) n'est pas "disponible à l'import" au sens de la sélection globale ("il
// faudrait qu'elle sélectionne que ceux qui sont disponibles à l'import donc ceux qui
// n'ont pas de volumes ne sont pas checkes").
function _hasKnownVolume(file) {
    // "faire un check rapide de vérification d'intégrité du fichier avant de pouvoir
    // l'importer" - un fichier corrompu (voir validation_error, posé au scan par
    // _check_import_file_validity_cached côté routes.py) n'est jamais "prêt", quel que
    // soit son type par ailleurs reconnu - même raisonnement que tracked_volume_conflict
    // juste en dessous: un blocage qui prime sur tout le reste de cette fonction. "bypass
    // this. I want to import it anyway" - sauf si l'utilisateur a explicitement forcé le
    // passage (forceImportCorruptedFile), auquel cas ce fichier redevient un fichier
    // normal pour le reste de cette fonction.
    if (file.validation_error && !file.forceImport) {
        return false;
    }
    // Un conflit entre le tome suivi et le type réel du fichier (voir
    // tracked_volume_conflict, "⚠ Tome inattendu" ci-dessus) a besoin d'une vérification
    // humaine explicite - ne doit jamais compter comme "prêt" ni être coché par défaut,
    // même si le fichier a par ailleurs un type reconnu (intégrale/HS/one-shot).
    if (file.parsed.tracked_volume_conflict != null) {
        return false;
    }
    // is_special: "in rugby there is a file BO4. i cannot change in the dropdown. nor I
    // can select it" - un bonus/promo corrigé en "Spécial" (voir volume-override-type)
    // n'a par nature pas de numéro, mais est bel et bien prêt à être importé.
    if (file.parsed.volume != null || file.parsed.is_integral || file.parsed.is_hs || file.parsed.is_oneshot_tag || file.parsed.is_episode || file.parsed.is_special) {
        return true;
    }
    // Une destination issue de Bédéthèque peut déjà certifier qu'il s'agit d'un
    // one-shot ou d'une série à album unique, même si le nom de release ne contient
    // aucun numéro/type et que le cache des volumes n'est pas encore chargé.
    if (file.destination?.is_oneshot || file.destination?.is_single_album) {
        return true;
    }
    // "Moon River... ⚠ Tome manquant / c'est un one-shot donc pas de need d'avoir de
    // tome" - le nom de fichier lui-même n'a souvent aucun marqueur de tome pour un
    // one-shot (pas de "OS"/"HS"/numéro), mais la destination assignée le sait déjà via
    // Bédéthèque: si la série ne connaît qu'UNE seule édition, non numérotée (voir
    // _bdVolumeOptionLabel "Édition unique"), il n'y a tout simplement aucun tome à
    // trouver - ne pas exiger un numéro qui n'existera jamais.
    const seriesId = file.destination && !file.destination.is_new_series ? file.destination.series_id : null;
    const volumes = seriesId != null ? _seriesVolumesCache[seriesId] : null;
    if (volumes && volumes.length === 1 && volumes[0].volume_number == null
        && !volumes[0].is_integral && !volumes[0].is_hs && !volumes[0].is_episode) {
        return true;
    }
    return false;
}

function _isFileSelected(file) {
    return !!file.selected && !file.is_container;
}

function toggleFileSelection(fileIndex, checked) {
    importFiles[fileIndex].selected = checked;
    updateImportStats();
    _updateImportBulkAssignBar();
}


async function convertMislabeledImportFile(fileIndex) {
    const file = importFiles[fileIndex];
    if (!file || !String(file.convertible || '').startsWith('mislabeled-')) return;
    const kind = String(file.convertible).replace('mislabeled-', '').toUpperCase();
    if (!confirm(`« ${file.filename} » porte .cbz mais contient une archive ${kind}. La convertir en CBZ ? L'original sera conservé.`)) return;
    try {
        const response = await fetch('/api/import/convert', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({import_root: file.import_root, relative_path: file.relative_path, force_mislabeled: true}) });
        const result = await readJsonResponse(response);
        if (!response.ok || !result.success) { importNotify(`Conversion impossible : ${result.error || 'erreur inconnue'}`); return; }
        importNotify(`Conversion terminée : ${result.file.filename}. L'original a été conservé.`, 'success');
        await loadActiveDownloads();
    } catch (error) { importNotify(`Erreur de conversion : ${error.message}`); }
}

function forceImportCorruptedFile(fileIndex) {
    const file = importFiles[fileIndex];
    if (!confirm(`"${file.filename}" est corrompu (${file.validation_error}). L'importer quand même ?`)) return;
    file.forceImport = true;
    displayImportFiles();
}

// "add a manual rescan. why the import automatic was triggered if the file was not
// good" - un fichier "Fichier corrompu" épuise son budget de tentatives automatiques
// rapprochées et n'est plus retenté qu'au bout d'un long cooldown (voir
// AUTO_IMPORT_CORRUPTION_COOLDOWN_SECONDS, scheduler.py) - un fichier encore copié sur
// un montage réseau/lent devient pourtant souvent lisible bien avant ça. Ce bouton
// force une revérification immédiate (POST /api/import/rescan-file, qui vide tout
// l'état d'échec mémorisé pour ce fichier côté serveur) sans attendre.
async function rescanCorruptedFile(fileIndex) {
    const file = importFiles[fileIndex];
    file._rescanning = true;
    displayImportFiles();
    try {
        const response = await fetch('/api/import/rescan-file', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ filepath: file.filepath })
        });
        const result = await readJsonResponse(response);
        if (!result.success) { importNotify(result.error || 'Erreur lors de la revérification.'); return; }
        file.validation_error = result.valid ? null : result.error;
    } catch (e) {
        importNotify(`Erreur lors de la revérification : ${e.message || e}`);
    } finally {
        file._rescanning = false;
        displayImportFiles();
    }
}

// « comment je fais pour rescanner au cas où c'est parce que le fichier a mis du temps à
// arriver » : efface l'échec mémorisé côté serveur (même route que Revérifier) puis relance
// le scan, pour que l'import automatique reprenne le fichier tout de suite.
async function retryAutoImportFile(fileIndex) {
    const file = importFiles[fileIndex];
    if (!file) return;
    file._rescanning = true;
    displayImportFiles();
    try {
        const response = await fetch('/api/import/rescan-file', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ filepath: file.filepath })
        });
        const result = await readJsonResponse(response);
        if (!result.success) { importNotify(result.error || 'Erreur lors de la nouvelle vérification.'); return; }
        if (!result.valid) importNotify(`Toujours illisible : ${result.error}. Le fichier n'est peut-être pas encore complet.`);
    } catch (e) {
        importNotify(`Erreur lors de la nouvelle vérification : ${e.message || e}`);
    } finally {
        file._rescanning = false;
        scanImportDirectory();
    }
}

let _seriesVolumesCache = {};
const _seriesVolumesPending = new Map();

async function _ensureSeriesVolumesLoaded(seriesId) {
    if (seriesId == null || _seriesVolumesCache[seriesId]) return;
    if (_seriesVolumesPending.has(seriesId)) return _seriesVolumesPending.get(seriesId);
    const pending = (async () => {
        try {
            const response = await fetch(`/api/series/${seriesId}/volumes`);
            _seriesVolumesCache[seriesId] = await readJsonResponse(response, { expectArray: true });
        } catch (e) {
            _seriesVolumesCache[seriesId] = [];
        } finally {
            _seriesVolumesPending.delete(seriesId);
        }
    })();
    _seriesVolumesPending.set(seriesId, pending);
    return pending;
}

// Précharge en une fois tous les tomes des séries EXISTANTES déjà assignées parmi
// `files` ("nouvelle série" n'a par définition aucun tome existant à proposer) - appelé
// après tout ce qui peut poser de nouvelles destinations (scan, auto-assignation,
// assignation manuelle) et AVANT le rendu qui en dépend.
async function _ensureVolumesLoadedForFiles(files) {
    const seriesIds = [...new Set(
        files.filter(f => f.destination && !f.destination.is_new_series && f.destination.series_id != null)
            .map(f => f.destination.series_id)
    )];
    await Promise.all(seriesIds.map(_ensureSeriesVolumesLoaded));
}

// Un tome de la liste (voir _ensureSeriesVolumesLoaded) désigne-t-il le même tome que
// `parsed` (file.parsed, ou l'équivalent construit depuis une option choisie) ? Même
// comparaison que le repli "Autre" de la modale Modifier (updateVolumeOverrideVisibility).
function _volumeMatchesParsed(v, parsed) {
    // Album précis choisi dans la liste ou reconnu par son titre côté serveur : plusieurs
    // spéciaux / HS sans numéro partagent la même identité « vide », seul l'id les distingue
    // (sinon « Best of : Daddy cool » retombait toujours sur le premier spécial, L'encyclo).
    if (parsed.target_volume_id != null) return v.id === parsed.target_volume_id;
    return !!v.is_integral === !!parsed.is_integral && !!v.is_hs === !!parsed.is_hs
        && !!v.is_episode === !!parsed.is_episode
        // "Spécial" partage la même identité "vide" qu'un one-shot (voir même correctif
        // côté _loadTrackingEditVolumes/is_special) - sans ce champ, un fichier corrigé
        // en "Spécial" matchait à tort la première "Édition unique" de la série.
        && !!v.is_special === !!parsed.is_special
        && (v.volume_number ?? null) === (parsed.volume ?? null)
        && (v.integral_number ?? null) === (parsed.integral_number ?? null)
        && (v.hs_number ?? null) === (parsed.hs_number ?? null)
        && (v.episode_number ?? null) === (parsed.episode_number ?? null);
}

// Libellé partagé, voir buildVolumeOptionLabel (nav.js).
function _bdVolumeOptionLabel(v) {
    return buildVolumeOptionLabel(v, { showOwned: true });
}

// Cellule "Volume" d'une ligne du tableau /import - dropdown des tomes connus de la série
// assignée quand on en a une (voir _ensureVolumesLoadedForFiles), repli sur un simple champ
// numérique sinon (nouvelle série tout juste nommée, ou cache pas encore chargé).
function _volumeCellHtml(file, index, disabled = false) {
    const seriesId = file.destination && !file.destination.is_new_series ? file.destination.series_id : null;
    const volumes = seriesId != null ? _seriesVolumesCache[seriesId] : null;
    const disabledAttr = disabled ? ' disabled' : '';

    if (file.destination?.is_oneshot) {
        return `<span style="font-size:0.9em;">One Shot</span>`;
    }

    if (!volumes || volumes.length === 0) {
        // "pourquoi dans import je vois pas le numéro du volume mais pourtant dans
        // l'historique c'est bien le bon tome importé" - une intégrale/HS/épisode
        // correctement détecté (file.parsed.is_integral/is_hs/is_episode) n'a pas de
        // volume_number "brut" à mettre dans un champ numérique - cette colonne
        // n'affichait donc rien du tout pour ce cas, alors que l'import lui-même sait
        // très bien s'en servir (voir build_comicinfo_fields, comicinfo_writer.py).
        // Libellé en lecture seule (même formulation que _bdVolumeOptionLabel) tant que
        // le cache des tomes connus n'est pas chargé, plutôt qu'un champ numéro vide qui
        // ne correspond à rien pour ce type de tome.
        if (file.parsed.is_integral || file.parsed.is_hs || file.parsed.is_episode) {
            const label = volumeTypeLabel(file.parsed);
            return `<span style="font-size:0.9em;" data-tooltip="Type détecté depuis le nom du fichier">${escapeHtml(label)}</span>`;
        }
        return `<input type="number" class="import-volume-input" min="0" step="1"
                       value="${file.parsed.volume != null ? file.parsed.volume : ''}"
                       placeholder="—"
                       data-tooltip="Numéro de tome - à vérifier avant d'importer"
                       onchange="updateFileVolume(${index}, this.value)"${disabledAttr}>`;
    }

    // file._manualVolume: « Autre » choisi à la main. Sans ce drapeau, un fichier sans
    // numéro détecté (ex: « [T1-2] ») retombait sur « — » au rendu suivant et le choix
    // « Autre » ne faisait rien.
    const matchIndex = file._manualVolume ? -1 : volumes.findIndex(v => _volumeMatchesParsed(v, file.parsed));
    const isManual = !!file._manualVolume || (matchIndex === -1 && (file.parsed.volume != null || file.parsed.is_integral || file.parsed.is_hs || file.parsed.is_episode));
    const optionsHtml = volumes.map((v, i) => `<option value="${i}"${i === matchIndex ? ' selected' : ''}>${escapeHtml(_bdVolumeOptionLabel(v))}</option>`).join('');
    const selectedLabel = matchIndex !== -1
        ? _bdVolumeOptionLabel(volumes[matchIndex])
        : (isManual ? 'Autre : nouveau tome, intégrale, HS…' : '—');

    return `
        <select class="import-volume-select" title="${escapeHtml(selectedLabel)}" onchange="updateFileVolumeSlot(${index}, this.value)"${disabledAttr}>
            <option value="none"${matchIndex === -1 && !isManual ? ' selected' : ''}>—</option>
            ${optionsHtml}
            <option value="manual"${isManual ? ' selected' : ''}>Autre : nouveau tome, intégrale, HS…</option>
        </select>
        ${isManual ? _manualVolumeFieldsHtml(file, index, disabledAttr) : ''}
    `;
}

// « Autre »: type (tome/intégrale/hors-série/épisode) + numéro, posés dans file.parsed comme
// un tome choisi dans la liste (voir updateFileVolumeSlot).
function _manualVolumeType(parsed) {
    return parsed.is_integral ? 'integral' : parsed.is_hs ? 'hs' : parsed.is_episode ? 'episode' : 'volume';
}

function _manualVolumeNumber(parsed) {
    const type = _manualVolumeType(parsed);
    return type === 'integral' ? parsed.integral_number
        : type === 'hs' ? parsed.hs_number
        : type === 'episode' ? parsed.episode_number
        : parsed.volume;
}

function _manualVolumeFieldsHtml(file, index, disabledAttr) {
    const type = _manualVolumeType(file.parsed);
    const number = _manualVolumeNumber(file.parsed);
    const typeOptions = [['volume', 'Tome'], ['integral', 'Intégrale'], ['hs', 'Hors-série'], ['episode', 'Épisode']]
        .map(([value, label]) => `<option value="${value}"${value === type ? ' selected' : ''}>${label}</option>`).join('');
    return `
        <div class="import-volume-manual">
            <select class="import-volume-type" aria-label="Type de tome" onchange="updateFileManualVolume(${index}, this.value, null)"${disabledAttr}>${typeOptions}</select>
            <input type="number" class="import-volume-input" min="0" step="1"
                   value="${number != null ? number : ''}" placeholder="N°" aria-label="Numéro"
                   onchange="updateFileManualVolume(${index}, null, this.value)"${disabledAttr}>
        </div>
    `;
}

function updateFileManualVolume(fileIndex, type, rawNumber) {
    const file = importFiles[fileIndex];
    const newType = type ?? _manualVolumeType(file.parsed);
    let number = _manualVolumeNumber(file.parsed) ?? null;
    if (rawNumber != null) {
        const parsedNumber = parseInt(String(rawNumber).trim(), 10);
        number = Number.isFinite(parsedNumber) ? parsedNumber : null;
    }
    file.parsed = {
        ...file.parsed,
        volume: newType === 'volume' ? number : null,
        is_integral: newType === 'integral',
        integral_number: newType === 'integral' ? number : null,
        is_hs: newType === 'hs',
        hs_number: newType === 'hs' ? number : null,
        is_episode: newType === 'episode',
        episode_number: newType === 'episode' ? number : null,
        is_special: false,
        special_label: null,
        tracked_volume_conflict: null,
    };
    file._manualVolume = true;
    file.manual_override = true;
    file.parsed = { ...file.parsed, target_volume_id: null };
    displayImportFiles();
}

// Choix d'un tome dans le dropdown de la table - écrit directement dans file.parsed (même
// champ que updateFileVolume/executeImport lisent déjà), pas de mécanisme séparé.
function updateFileVolumeSlot(fileIndex, value) {
    const file = importFiles[fileIndex];
    file._manualVolume = value === 'manual';
    file.manual_override = true;
    if (value === 'none') {
        file.parsed = { ...file.parsed, volume: null, is_integral: false, integral_number: null, is_hs: false, hs_number: null, is_episode: false, episode_number: null, is_special: false, special_label: null, target_volume_id: null, tracked_volume_conflict: null };
    } else if (value === 'manual') {
        file.parsed = { ...file.parsed, target_volume_id: null };
    } else {
        const v = _seriesVolumesCache[file.destination.series_id][parseInt(value, 10)];
        file.parsed = {
            ...file.parsed,
            volume: v.volume_number ?? null,
            is_integral: !!v.is_integral,
            integral_number: v.integral_number ?? null,
            is_hs: !!v.is_hs,
            hs_number: v.hs_number ?? null,
            is_episode: !!v.is_episode,
            episode_number: v.episode_number ?? null,
            is_special: !!v.is_special,
            special_label: v.special_label ?? null,
            target_volume_id: v.id ?? null,
            tracked_volume_conflict: null,
        };
    }
    // "manual": rien à changer ici, juste afficher type + numéro (voir
    // _manualVolumeFieldsHtml) - posés par updateFileManualVolume au prochain changement.
    displayImportFiles();
}

function toggleSelectAllFiles(checked) {
    // Le bouton général agit uniquement sur les lignes actuellement rendues et visibles.
    // Ainsi un filtre actif ne sélectionne pas les entrées masquées par ce filtre.
    const checkboxes = [...document.querySelectorAll('#import-files-container tbody input.import-file-select')]
        .filter(cb => cb.closest('tr')?.getClientRects().length);
    checkboxes.forEach(cb => {
        const fileIndex = cb.dataset.importFileIndex;
        if (fileIndex != null) {
            const file = importFiles[Number(fileIndex)];
            if (!file || file.validation_error) return;
            if (file.destination) file.selected = checked;
            else file._bulkSelected = checked;
            return;
        }
        if (cb.dataset.pendingId != null) {
            const id = Number(cb.dataset.pendingId);
            if (checked) selectedPendingIds.add(id); else selectedPendingIds.delete(id);
            return;
        }
        if (cb.dataset.activeId != null) {
            const key = `${cb.dataset.activeClient}:${cb.dataset.activeId}`;
            if (checked) selectedActiveKeys.add(key); else selectedActiveKeys.delete(key);
            return;
        }
        if (cb.dataset.folderKey != null) {
            if (checked) selectedIncompatibleFolderKeys.add(cb.dataset.folderKey); else selectedIncompatibleFolderKeys.delete(cb.dataset.folderKey);
        }
    });
    displayImportFiles();
}

// ===== MATCHING BÉDÉTHÈQUE À L'IMPORT (nouvelles séries uniquement) =====
// Le match choisi dans la modale est mémorisé par titre saisi (normalisé) puis transmis
// à l'exécution de l'import (destination.bedetheque_url): la série est créée déjà
// matchée avec exactement la fiche choisie. Renommer le champ invalide naturellement
// le choix (la clé ne correspond plus).
const bedethequePicks = {};  // titre normalisé -> {url, title}

// Match Bédéthèque choisi pour un titre saisi (ou null): utilisé au moment de
// l'assignation pour le transmettre à l'import
function getBedethequeMatchForTitle(seriesName) {
    const pick = bedethequePicks[normalizeTitle(seriesName)];
    return pick ? pick.url : null;
}

// Met à jour l'icône/texte de statut à côté d'un champ "Nom de la nouvelle série" selon
// qu'un match Bédéthèque a déjà été choisi pour le nom actuellement saisi. Paramétré par
// id (défaut: #select-destination-modal) plutôt que codé en dur - "creer une nouveau
// album devrait faire un match bedetheque" réutilise ce même widget pour
// #tracking-edit-new-series-name (tracking-edit-modal) plutôt que d'en dupliquer un
// second, bedethequePicks lui-même étant déjà partagé (clé = titre normalisé, pas id de
// champ).
function updateNewSeriesBedethequeIndicator(inputId = 'new-series-name', btnId = 'new-series-bedetheque-btn', statusId = 'new-series-bedetheque-status') {
    const input = document.getElementById(inputId);
    const btn = document.getElementById(btnId);
    const status = document.getElementById(statusId);
    if (!input || !btn || !status) return;

    const seriesName = input.value.trim();
    const pick = seriesName ? bedethequePicks[normalizeTitle(seriesName)] : null;
    const img = btn.querySelector('img');
    if (img) {
        img.style.filter = pick ? 'none' : 'grayscale(1)';
        img.style.opacity = pick ? '1' : '.55';
    }
    status.textContent = pick ? `Matché Bédéthèque : ${pick.title || pick.url}` : '';
}

// Même fenêtre de matching manuel que sur les fiches séries (recherche par titre +
// collage d'URL directe), mais la sélection est simplement mémorisée pour ce champ de
// saisie au lieu d'être enregistrée en base (la série n'existe pas encore).
// targetInputId: id du champ texte à préremplir/mettre à jour avec le titre choisi.
// btnId/statusId: voir updateNewSeriesBedethequeIndicator - retenus sur la modale pour que
// pickBedethequeImportMatch sache quel indicateur rafraîchir après un choix, quel que soit
// le champ d'origine (#new-series-name ou #tracking-edit-new-series-name).
function openBedethequeImportModal(targetInputId, btnId = 'new-series-bedetheque-btn', statusId = 'new-series-bedetheque-status') {
    const input = document.getElementById(targetInputId);
    const seriesTitle = input ? input.value.trim() : '';

    let modal = document.getElementById('bedetheque-match-modal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'bedetheque-match-modal';
        modal.className = 'modal';
        modal.innerHTML = `
            <div class="modal-content" style="max-width: 700px;">
                <span class="close-modal" onclick="closeBedethequeImportModal()">×</span>
                <div id="bedetheque-match-modal-body"></div>
            </div>
        `;
        document.body.appendChild(modal);
    }
    modal._targetInputId = targetInputId;
    modal._btnId = btnId;
    modal._statusId = statusId;
    modal.classList.add('active');

    const body = document.getElementById('bedetheque-match-modal-body');
    body.innerHTML = buildMatchModalBodyHtml({
        logoSrc: '/static/img/bedetheque-logo.png',
        title: 'Matcher sur Bedetheque',
        helpText: "Cherchez par titre ou collez directement l'URL de la fiche série Bedetheque.",
        queryId: 'bedetheque-match-query',
        queryPlaceholder: 'Entrez le nom de série ou adresse Bedetheque...',
        prefillValue: seriesTitle,
        resultsId: 'bedetheque-match-results',
        searchOnclick: 'searchBedethequeImportCandidates()',
        autoSearch: true,
    });

    wireMatchModalEnterKeys('bedetheque-match-query', searchBedethequeImportCandidates);

    // Recherche automatique à l'ouverture, voir openBedethequeMatchModal dans library.js
    // pour la même modale côté fiche série (même changement, même raison)
    searchBedethequeImportCandidates();
}

function closeBedethequeImportModal() {
    const modal = document.getElementById('bedetheque-match-modal');
    if (modal) modal.classList.remove('active');
}

async function searchBedethequeImportCandidates() {
    const resultsEl = document.getElementById('bedetheque-match-results');
    const query = document.getElementById('bedetheque-match-query').value.trim();

    if (!query) {
        resultsEl.innerHTML = '';
        return;
    }

    resultsEl.innerHTML = '<div class="loading"><div class="spinner"></div></div>';

    try {
        const response = await fetch(`/api/bedetheque/search?q=${encodeURIComponent(query)}`);
        const data = await readJsonResponse(response);

        if (!data.success) {
            resultsEl.innerHTML = matchModalErrorHtml(data.error || 'Erreur inconnue');
            return;
        }
        if (!data.results || data.results.length === 0) {
            resultsEl.innerHTML = matchModalNoResultsHtml('Aucune série trouvée sur Bedetheque');
            return;
        }

        resultsEl.innerHTML = data.results.map((r, index) => bedethequeMatchCandidateCardHtml(
            `pickBedethequeImportMatch('${escapeForAttribute(r.url)}', '${escapeForAttribute(r.title)}')`,
            r.title, escapeHtml(r.genre || ''), index, 'import-bedetheque-match'
        )).join('');
        loadBedethequeMatchCandidateCovers(data.results, 'import-bedetheque-match');
    } catch (error) {
        resultsEl.innerHTML = matchModalErrorHtml(error.message);
    }
}

// Titre Bédéthèque -> nom de dossier de série valide: uniquement les caractères
// interdits dans un nom de fichier sont remplacés, le reste (ordre des mots/articles)
// est conservé tel quel - la fiche Bédéthèque fait référence, sans reformatage
function bedethequeTitleToSeriesName(title) {
    return title
        .replace(/[\\/:*?"<>|]/g, ' ')
        .replace(/\s+/g, ' ')
        .trim();
}

function pickBedethequeImportMatch(url, title) {
    const modal = document.getElementById('bedetheque-match-modal');
    const targetInputId = modal ? modal._targetInputId : null;
    const btnId = modal ? modal._btnId : undefined;
    const statusId = modal ? modal._statusId : undefined;
    closeBedethequeImportModal();
    if (!targetInputId) return;

    const input = document.getElementById(targetInputId);
    if (!input) return;

    // Remplit le champ avec le titre de la fiche choisie: la série sera créée sous le
    // nom Bédéthèque, aligné avec son match (URL collée sans titre: le nom saisi reste)
    if (title) {
        input.value = bedethequeTitleToSeriesName(title);
    }
    const seriesName = input.value.trim();
    if (!seriesName) return;

    bedethequePicks[normalizeTitle(seriesName)] = { url: url, title: title };
    updateNewSeriesBedethequeIndicator(targetInputId, btnId, statusId);
}

function openDestinationModal(fileIndexOrIndices) {
    currentFileIndices = Array.isArray(fileIndexOrIndices) ? fileIndexOrIndices : [fileIndexOrIndices];
    console.debug('openDestinationModal called with indices=', currentFileIndices);
    _populateDestinationModal();
    document.getElementById('select-destination-modal').classList.add('active');
    _refreshLibrariesInBackground(
        'select-destination-modal', 'destination-library', 'destination-series',
        _populateDestinationModal
    );
}

function updateForceReplaceVisibility(seriesValue) {
    const group = document.getElementById('force-replace-group');
    const forceCheckbox = document.getElementById('force-replace-existing');
    if (!group || !forceCheckbox) return;
    const show = !!seriesValue
        && seriesValue !== '__new__'
        && !seriesValue.startsWith(PENDING_SERIES_PREFIX);
    group.style.display = show ? 'block' : 'none';
    if (!show) forceCheckbox.checked = false;
}

function _populateDestinationModal() {
    const isBulk = currentFileIndices.length > 1;
    const file = importFiles[currentFileIndices[0]];
    _seriesComboboxHints['destination-series-search'] = isBulk ? null : file.filename;

    document.getElementById('force-replace-existing').checked = !isBulk && !!(file.destination && file.destination.force_replace);
    document.getElementById('file-to-assign').textContent = isBulk
        ? `${currentFileIndices.length} fichiers sélectionnés`
        : `Fichier: ${file.filename}`;

    // Remplir la liste des bibliothèques
    const librarySelect = document.getElementById('destination-library');
    librarySelect.innerHTML = '<option value="">-- Sélectionner une bibliothèque --</option>' +
        allLibraries.map(lib => `<option value="${lib.id}">${escapeHtml(lib.name)}</option>`).join('');

    // Si déjà assigné, pré-remplir (seulement pour un fichier unique: une assignation
    // groupée part toujours d'un formulaire vierge, les fichiers sélectionnés n'ayant
    // justement pas encore de destination commune à préremplir)
    if (!isBulk && file.destination) {
        librarySelect.value = file.destination.library_id;
        loadLibrarySeries();
        setTimeout(() => {
            const seriesValue = file.destination.series_id ? String(file.destination.series_id) : '__new__';
            document.getElementById('destination-series').value = seriesValue;
            syncSeriesComboboxDisplay();
            if (file.destination.is_new_series) {
                document.getElementById('new-series-name-group').style.display = 'block';
                document.getElementById('new-series-name').value = file.destination.series_title;
            }
            updateVolumeOverrideVisibility(seriesValue, file.destination.volume_override);
            updateForceReplaceVisibility(seriesValue);
        }, 100);
    } else if (allLibraries.length === 1) {
        // Une seule bibliothèque : pas besoin de faire choisir l'utilisateur
        librarySelect.value = allLibraries[0].id;
        loadLibrarySeries();
    }
}

// Rafraîchit allLibraries/librariesSeriesMap APRÈS l'ouverture d'une modale (jamais avant,
// pour ne pas retarder son affichage par cet aller-retour réseau - "ouvre la et charge en
// background"), et ne réappelle onRefreshed que si l'utilisateur n'a pas déjà commencé à
// changer la bibliothèque/série entre-temps (sans quoi on écraserait une sélection en
// cours), ni fermé la modale. Partagé entre openDestinationModal et openTrackingEditModal.
async function _refreshLibrariesInBackground(modalId, librarySelectId, seriesSelectId, onRefreshed) {
    const modal = document.getElementById(modalId);
    const librarySelect = document.getElementById(librarySelectId);
    const seriesSelect = document.getElementById(seriesSelectId);
    const libraryValueBefore = librarySelect ? librarySelect.value : null;
    const seriesValueBefore = seriesSelect ? seriesSelect.value : null;
    await loadAllLibraries();
    if (!modal || !modal.classList.contains('active')) return;
    if (librarySelect && librarySelect.value !== libraryValueBefore) return;
    if (seriesSelect && seriesSelect.value !== seriesValueBefore) return;
    onRefreshed();
}

function closeDestinationModal() {
    document.getElementById('select-destination-modal').classList.remove('active');
    document.getElementById('destination-library').value = '';
    document.getElementById('destination-series').value = '';
    document.getElementById('destination-series-search').value = '';
    _closeSeriesCombobox();
    document.getElementById('new-series-name-group').style.display = 'none';
    document.getElementById('new-series-name').value = '';
    document.getElementById('volume-override-group').style.display = 'none';
    document.getElementById('volume-override-manual-group').style.display = 'none';
    document.getElementById('volume-override-number').value = '';
    document.getElementById('volume-override-slot').value = 'auto';
    document.getElementById('force-replace-existing').checked = false;
    volumeOverrideSlots = [];
    currentFileIndices = [];
}

// Préfixe des valeurs <option> représentant une "nouvelle série" DÉJÀ posée par un autre
// fichier de ce même lot d'import (pas encore réellement créée en base - seul
// executeImport() le fait). "quand je crees une nouvelle série dans imports elle n'est
// toujours pas referencée apres": tant que l'import n'a pas tourné, retaper exactement le
// même nom pour un 2e fichier est le seul moyen de le rattacher à la même série, fragile
// (une faute de frappe crée deux séries distinctes) - lister ces séries en attente permet
// de les sélectionner directement, sans re-saisie.
const PENDING_SERIES_PREFIX = '__pending__';

function loadLibrarySeries() {
    const libraryId = document.getElementById('destination-library').value;
    const seriesSelect = document.getElementById('destination-series');

    if (!libraryId) {
        seriesSelect.innerHTML = '<option value="">-- Sélectionner une série --</option>';
        updateForceReplaceVisibility('');
        return;
    }

    const series = librariesSeriesMap[libraryId] || [];

    // Titres "nouvelle série" déjà choisis par d'AUTRES fichiers de ce lot (pas les
    // fichiers en cours d'édition eux-mêmes, voir currentFileIndices), pour la même
    // bibliothèque - dédupliqués par titre.
    const editingIndices = new Set(currentFileIndices);
    const pendingTitles = [...new Set(
        importFiles
            .filter((f, idx) => !editingIndices.has(idx) && f.destination && f.destination.is_new_series
                && String(f.destination.library_id) === String(libraryId))
            .map(f => f.destination.series_title)
    )];
    const pendingOptionsHtml = pendingTitles.map(title =>
        `<option value="${PENDING_SERIES_PREFIX}${escapeHtml(title)}">${escapeHtml(title)} (nouvelle série de ce lot, pas encore créée)</option>`
    ).join('');

    seriesSelect.innerHTML = '<option value="">-- Sélectionner une série --</option>' +
        '<option value="__new__">+ Créer une nouvelle série</option>' +
        pendingOptionsHtml +
        series.map(s => `<option value="${s.id}">${escapeHtml(s.title)}</option>`).join('');

    seriesSelect.onchange = function() {
        const newSeriesGroup = document.getElementById('new-series-name-group');
        if (this.value === '__new__') {
            newSeriesGroup.style.display = 'block';
            // Pré-remplir avec le titre parsé du premier fichier sélectionné
            const file = importFiles[currentFileIndices[0]];
            document.getElementById('new-series-name').value = fileGroupTitle(file);
            updateNewSeriesBedethequeIndicator();
        } else {
            newSeriesGroup.style.display = 'none';
        }
        updateVolumeOverrideVisibility(this.value);
        updateForceReplaceVisibility(this.value);
    };

    // seriesSelect.innerHTML vient d'être reconstruit (donc remis à '' - "Sélectionner
    // une série") - garde le champ texte visible du combobox (voir openSeriesCombobox
    // ci-dessous) aligné dessus.
    syncSeriesComboboxDisplay();
}

// ===== SÉLECTEUR DE SÉRIE FILTRABLE ("le scrolldown mais avec filter... je tape le nom
// pour trouver au lieu de chercher") =====
// Le <select> réel visé (masqué) reste l'unique source de vérité lue/écrite par le reste
// d'import.js (assignDestination, openDestinationModal, saveTrackingEdit...) - ce champ
// texte + cette liste ne sont qu'une autre façon de le remplir, plus pratique qu'un
// <select> à faire défiler dès qu'une bibliothèque a beaucoup de séries.
//
// Partagé entre #select-destination-modal (pin/pencil, fichier sur disque) et
// #tracking-edit-modal (pencil, téléchargement suivi) - "le bouton epingle et le stylo le
// choix de la série sont différents, garde epingle style pour mettre sur le stylo": ce
// dernier utilisait encore un <select> brut, seul le pin/pencil de la première modale
// avait ce combobox filtrable, une divergence purement historique plutôt que voulue.
// _activeSeriesCombobox retient QUELLE instance (quels ids) est actuellement ouverte, les
// deux modales ne pouvant de toute façon jamais être ouvertes en même temps.
//
// La liste est positionnée en fixed (comme #js-tooltip, voir nav.js) plutôt qu'en absolute
// dans le flux normal: chaque modale a son propre défilement interne (.modal-content,
// overflow-y:auto), une liste en position:absolute classique serait coupée dès qu'elle
// dépasse la zone visible du modal.
let _activeSeriesCombobox = null;
// Nom du fichier (ou du téléchargement) en cours de correction, par champ de recherche :
// les séries dont le titre figure dans ce nom sont proposées en tête de liste.
const _seriesComboboxHints = {};

function _hintWords(text) {
    return ` ${normalizeTitle(text || '').replace(/[^a-z0-9]+/g, ' ').trim()} `;
}

// Séries de la liste dont le titre apparaît dans le nom du fichier, la plus précise d'abord.
function _seriesSuggestedByName(options, hint) {
    const haystack = _hintWords(hint);
    if (haystack.trim().length < 3) return [];
    return options
        .map(o => ({ o, title: _hintWords(o.textContent).trim() }))
        .filter(({ title }) => title.length >= 3 && haystack.includes(` ${title} `))
        .sort((a, b) => b.title.length - a.title.length)
        .map(({ o }) => o);
}

// « La.Peur.Geante.[T01].La.Revolte… » -> « La Peur Geante » : nom de série deviné pour
// pré-remplir « Nom de la nouvelle série ».
function _seriesNameGuessFromFilename(name) {
    let text = String(name || '').replace(/\.(cbz|cbr|pdf|zip|rar|epub)$/i, '').replace(/[._]+/g, ' ');
    const cut = text.search(/\s*(\[|\(|\s-\s|\b(?:T|Tome|Vol|Volume|HS|Int(?:egrale|égrale)?)\s*\d|\b(?:19|20)\d\d\b|\b\d{1,3}\b)/i);
    if (cut > 0) text = text.slice(0, cut);
    return text.replace(/\s+/g, ' ').trim();
}

function syncSeriesComboboxDisplay(searchId = 'destination-series-search', selectId = 'destination-series') {
    const input = document.getElementById(searchId);
    const select = document.getElementById(selectId);
    if (!input || !select) return;
    const selected = select.options[select.selectedIndex];
    input.value = (selected && selected.value) ? selected.textContent : '';
}

function _onDocumentMousedownCloseSeriesCombobox(e) {
    if (!_activeSeriesCombobox) return;
    if (e.target.closest(`#${_activeSeriesCombobox.searchId}`) || e.target.closest(`#${_activeSeriesCombobox.listId}`)) return;
    _closeSeriesCombobox();
}

function _closeSeriesCombobox() {
    if (!_activeSeriesCombobox) return;
    const { searchId, selectId, listId, modalSelector } = _activeSeriesCombobox;
    const list = document.getElementById(listId);
    if (list) {
        list.style.display = 'none';
        list.innerHTML = '';
    }
    document.removeEventListener('mousedown', _onDocumentMousedownCloseSeriesCombobox, true);
    const modalContent = document.querySelector(modalSelector);
    if (modalContent) modalContent.removeEventListener('scroll', _closeSeriesCombobox);
    // Fermeture sans sélection (clic ailleurs après avoir tapé sans choisir dans la
    // liste): revenir à ce que le <select> réel contient déjà plutôt que de laisser un
    // texte tapé orphelin qui ne correspond à aucune sélection réelle. Sans effet quand
    // la fermeture suit déjà un choix (selectSeriesComboboxOption a déjà synchronisé
    // juste avant, ceci ne fait alors que répéter la même valeur).
    syncSeriesComboboxDisplay(searchId, selectId);
    _activeSeriesCombobox = null;
}

function openSeriesCombobox(searchId = 'destination-series-search', listId = 'destination-series-list', modalSelector = '#select-destination-modal .modal-content', selectId = 'destination-series') {
    const input = document.getElementById(searchId);
    const list = document.getElementById(listId);
    if (!input || !list) return;
    _activeSeriesCombobox = { searchId, selectId, listId, modalSelector };

    // Texte déjà présent (rouvrir "Modifier" sur un fichier/téléchargement déjà assigné)
    // sélectionné en entier: taper immédiatement remplace la sélection au lieu de
    // filtrer dessus, sans quoi la liste ne montrerait plus que la série déjà choisie
    // tant qu'on ne l'a pas effacée à la main.
    input.select();
    renderSeriesComboboxOptions('');

    const rect = input.getBoundingClientRect();
    list.style.left = `${rect.left}px`;
    list.style.top = `${rect.bottom + 4}px`;
    list.style.width = `${rect.width}px`;
    list.style.display = 'block';

    document.addEventListener('mousedown', _onDocumentMousedownCloseSeriesCombobox, true);
    // Un défilement du modal invaliderait la position figée ci-dessus (fixed, calculée
    // une seule fois à l'ouverture) - fermer plutôt que de la corriger en continu, une
    // liste qui se ferme quand on scrolle est un comportement standard de combobox.
    const modalContent = document.querySelector(modalSelector);
    if (modalContent) modalContent.addEventListener('scroll', _closeSeriesCombobox, { once: true });
}

function renderSeriesComboboxOptions(query) {
    if (!_activeSeriesCombobox) return;
    const { listId, selectId } = _activeSeriesCombobox;
    const list = document.getElementById(listId);
    const select = document.getElementById(selectId);
    if (!list || !select) return;

    const q = normalizeTitle(query || '');
    const options = [...select.options].filter(o => o.value !== '');
    let filtered = q ? options.filter(o => normalizeTitle(o.textContent).includes(q)) : options;
    const hint = _seriesComboboxHints[_activeSeriesCombobox.searchId];
    const suggested = !q && hint ? _seriesSuggestedByName(options.filter(o => !o.value.startsWith('__')), hint) : [];
    if (suggested.length) {
        const rest = filtered.filter(o => !suggested.includes(o));
        const item = o => `
        <button type="button" class="series-combobox-item${o.value === select.value ? ' active' : ''}"
                onmousedown="event.preventDefault(); selectSeriesComboboxOption('${escapeForAttribute(o.value)}')">${escapeHtml(o.textContent)}</button>`;
        list.innerHTML = '<div class="series-combobox-heading">D’après le nom du fichier</div>'
            + suggested.map(item).join('')
            + '<div class="series-combobox-heading">Toutes les séries</div>'
            + rest.map(item).join('');
        return;
    }

    if (filtered.length === 0) {
        list.innerHTML = '<div class="series-combobox-empty">Aucune série ne correspond</div>';
        return;
    }

    list.innerHTML = filtered.map(o => `
        <button type="button" class="series-combobox-item${o.value === select.value ? ' active' : ''}"
                onmousedown="event.preventDefault(); selectSeriesComboboxOption('${escapeForAttribute(o.value)}')">${escapeHtml(o.textContent)}</button>
    `).join('');
}

function selectSeriesComboboxOption(value) {
    if (!_activeSeriesCombobox) return;
    const { selectId, searchId } = _activeSeriesCombobox;
    const select = document.getElementById(selectId);
    select.value = value;
    // .value assigné directement ne déclenche pas 'change' - on invoque nous-même le
    // handler déclaré sur le <select> pour garder tout le comportement existant (case
    // "nouvelle série", sélecteur de tome...), exactement comme pour la pré-sélection
    // côté openDestinationModal/openTrackingEditModal.
    if (typeof select.onchange === 'function') select.onchange();
    syncSeriesComboboxDisplay(searchId, selectId);
    _closeSeriesCombobox();
}

let volumeOverrideSlots = [];

// existingOverride: destination.volume_override déjà enregistré pour ce fichier (voir
// openDestinationModal) - sans le restaurer, rouvrir "Modifier" sur un fichier déjà
// corrigé manuellement retombait toujours sur "Laisser tel quel", donnant l'impression
// que le choix n'avait jamais été pris en compte ("toujours pas sélectionner le volume").
async function updateVolumeOverrideVisibility(seriesValue, existingOverride) {
    const group = document.getElementById('volume-override-group');
    const isBulk = currentFileIndices.length > 1;
    const show = !isBulk && seriesValue && seriesValue !== '__new__';
    group.style.display = show ? 'block' : 'none';
    if (!show) return;

    const slotSelect = document.getElementById('volume-override-slot');
    const isPending = seriesValue.startsWith(PENDING_SERIES_PREFIX);

    if (isPending) {
        // Série pas encore créée en base (voir loadLibrarySeries/assignDestination) - pas
        // d'ID à interroger via /api/series/<id>/volumes, les seuls tomes "connus" sont
        // ceux déjà posés par les AUTRES fichiers de ce lot visant la même série en
        // attente, synthétisés dans la même forme que la réponse serveur habituelle.
        const pendingTitle = seriesValue.slice(PENDING_SERIES_PREFIX.length);
        const editingIndices = new Set(currentFileIndices);
        volumeOverrideSlots = importFiles
            .filter((f, idx) => !editingIndices.has(idx) && f.destination && f.destination.is_new_series
                && f.destination.series_title === pendingTitle)
            .map(f => ({
                volume_number: f.parsed.volume ?? null,
                is_integral: !!f.parsed.is_integral,
                integral_number: f.parsed.integral_number ?? null,
                is_hs: !!f.parsed.is_hs,
                hs_number: f.parsed.hs_number ?? null,
                is_episode: !!f.parsed.is_episode,
                episode_number: f.parsed.episode_number ?? null,
                filepath: null,
                comicinfo: null
            }));

        const slotOptionsHtml = volumeOverrideSlots.map((v, index) => {
            const label = volumeTypeLabel(v, 'Édition unique');
            return `<option value="${index}">${escapeHtml(label)} (autre fichier de ce lot)</option>`;
        }).join('');

        slotSelect.innerHTML = '<option value="auto">Laisser tel quel</option>' +
            slotOptionsHtml +
            '<option value="manual">Autre : nouveau tome, intégrale, HS…</option>';
        slotSelect.value = 'auto';
        document.getElementById('volume-override-manual-group').style.display = 'none';
        updateVolumeOverrideFields();
        return;
    }

    slotSelect.innerHTML = '<option value="auto">Laisser tel quel</option>' +
        '<option value="manual">Autre : nouveau tome, intégrale, HS…</option><option disabled>Chargement des tomes...</option>';
    slotSelect.value = 'auto';
    document.getElementById('volume-override-manual-group').style.display = 'none';

    try {
        const response = await fetch(`/api/series/${seriesValue}/volumes`);
        const volumes = await readJsonResponse(response, { expectArray: true });
        volumeOverrideSlots = volumes;

        const slotOptionsHtml = volumes.map((v, index) => `<option value="${index}">${escapeHtml(_bdVolumeOptionLabel(v))}</option>`).join('');

        slotSelect.innerHTML = '<option value="auto">Laisser tel quel</option>' +
            slotOptionsHtml +
            '<option value="manual">Autre : nouveau tome, intégrale, HS…</option>';
        slotSelect.value = 'auto';

        if (existingOverride) {
            // Cherche un tome de la liste identique à la correction déjà enregistrée -
            // sinon (ex: hors-série pas encore connu de cette série) repli sur "Autre"
            // avec le type/numéro déjà enregistrés pré-remplis.
            const matchIndex = existingOverride.target_volume_id != null
                ? volumes.findIndex(v => v.id === existingOverride.target_volume_id)
                : volumes.findIndex(v =>
                !!v.is_integral === !!existingOverride.is_integral &&
                !!v.is_hs === !!existingOverride.is_hs &&
                !!v.is_episode === !!existingOverride.is_episode &&
                // "Spécial" partage la même identité "vide" qu'un one-shot (ni tome, ni
                // intégrale, ni HS, ni épisode) - sans ce champ, un fichier corrigé en
                // "Spécial" matchait à tort la première "Édition unique" trouvée dans la
                // liste (voir is_special côté buildVolumeOverride/routes.py).
                !!v.is_special === !!existingOverride.is_special &&
                (v.volume_number ?? null) === (existingOverride.volume ?? null) &&
                (v.integral_number ?? null) === (existingOverride.integral_number ?? null) &&
                (v.hs_number ?? null) === (existingOverride.hs_number ?? null) &&
                (v.episode_number ?? null) === (existingOverride.episode_number ?? null)
            );
            if (matchIndex !== -1) {
                slotSelect.value = String(matchIndex);
            } else {
                slotSelect.value = 'manual';
                document.getElementById('volume-override-manual-group').style.display = 'block';
                const type = existingOverride.is_special ? 'special'
                    : existingOverride.is_integral ? 'integral' : existingOverride.is_hs ? 'hs' : existingOverride.is_episode ? 'episode' : 'volume';
                document.getElementById('volume-override-type').value = type;
                const number = existingOverride.is_integral ? existingOverride.integral_number
                    : existingOverride.is_hs ? existingOverride.hs_number
                    : existingOverride.is_episode ? existingOverride.episode_number
                    : existingOverride.volume;
                document.getElementById('volume-override-number').value = number != null ? number : '';
                updateVolumeOverrideFields();
            }
        }
    } catch (error) {
        // Repli silencieux sur "auto"/"manual" seuls (déjà en place ci-dessus avant le
        // fetch) si la liste des tomes n'a pas pu être chargée - la correction manuelle
        // reste possible via "Autre"
        slotSelect.innerHTML = '<option value="auto">Laisser tel quel</option>' +
            '<option value="manual">Autre : nouveau tome, intégrale, HS…</option>';
    }
    updateVolumeOverrideFields();
}

function updateVolumeOverrideFields() {
    const slot = document.getElementById('volume-override-slot').value;
    document.getElementById('volume-override-manual-group').style.display = slot === 'manual' ? 'block' : 'none';
    // "Spécial" n'a par nature pas de numéro (voir buildVolumeOverride) - le champ numéro
    // n'a donc aucun sens pour ce type, contrairement aux 4 autres.
    const type = document.getElementById('volume-override-type').value;
    document.getElementById('volume-override-number').style.display = (slot === 'manual' && type === 'special') ? 'none' : '';
}

// Construit destination.volume_override, ou undefined si laissé sur "auto" (aucune
// correction à envoyer - le fichier garde ce que parse_filename a détecté, comportement
// inchangé pour le cas courant)
function buildVolumeOverride() {
    // Assignation groupée: un même tome ne peut pas valoir pour tous les fichiers, et la liste
    // « Tome » (masquée) peut garder la valeur d'une modification précédente - lue ici, elle
    // plantait « Valider » sans aucun message.
    if (currentFileIndices.length > 1) return undefined;
    const slot = document.getElementById('volume-override-slot').value;
    if (slot === 'auto') return undefined;

    if (slot === 'manual') {
        const type = document.getElementById('volume-override-type').value;
        const rawNumber = document.getElementById('volume-override-number').value.trim();
        const number = rawNumber === '' ? null : parseInt(rawNumber, 10);

        if (type === 'volume') {
            return { volume: number, is_integral: false, integral_number: null, is_hs: false, hs_number: null, is_episode: false, episode_number: null };
        }
        if (type === 'integral') {
            return { volume: null, is_integral: true, integral_number: number, is_hs: false, hs_number: null, is_episode: false, episode_number: null };
        }
        if (type === 'hs') {
            return { volume: null, is_integral: false, integral_number: null, is_hs: true, hs_number: number, is_episode: false, episode_number: null };
        }
        if (type === 'special') {
            // "in rugby there is a file BO4. i cannot change in the dropdown. nor I can
            // select it" - un bonus/promo n'a par nature pas de numéro (voir is_special,
            // CLAUDE.md), contrairement aux 4 autres types proposés ici.
            return { volume: null, is_integral: false, integral_number: null, is_hs: false, hs_number: null, is_episode: false, episode_number: null, is_special: true, special_label: null };
        }
        // type === 'episode'
        return { volume: null, is_integral: false, integral_number: null, is_hs: false, hs_number: null, is_episode: true, episode_number: number };
    }

    // Un tome précis de la liste: on reprend tel quel son propre numéro/type (aucune
    // ambiguïté possible, contrairement à la saisie manuelle)
    const v = volumeOverrideSlots[parseInt(slot, 10)];
    if (!v) return undefined;
    return {
        volume: v.volume_number != null ? v.volume_number : null,
        is_integral: !!v.is_integral,
        integral_number: v.integral_number != null ? v.integral_number : null,
        is_hs: !!v.is_hs,
        hs_number: v.hs_number != null ? v.hs_number : null,
        is_episode: !!v.is_episode,
        episode_number: v.episode_number != null ? v.episode_number : null,
        // Voir même correctif côté type "special" ci-dessus - un tome de la liste peut
        // lui-même être déjà classé Spécial (un autre fichier "Spécial" déjà importé
        // pour cette série).
        is_special: !!v.is_special,
        special_label: v.special_label ?? null,
        target_volume_id: v.id ?? null
    };
}

// Crée la série dans la bibliothèque depuis sa fiche Bédéthèque (fiches des albums comprises) et
// la déclare dans la liste des séries de la page. Null si la création échoue: la série sera alors
// créée à l'import, comme avant.
async function _createSeriesFromBedetheque(url, libraryId) {
    const button = document.querySelector('#select-destination-modal .btn-success');
    const label = button ? button.textContent : '';
    if (button) { button.disabled = true; button.textContent = 'Création de la série…'; }
    try {
        const response = await fetch('/api/bedetheque/add-series', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            // skip_auto_acquire: créer la série ne doit lancer aucune recherche ni aucun téléchargement
            // des tomes qui lui manquent.
            body: JSON.stringify({ url, library_id: libraryId, skip_auto_acquire: true })
        });
        const data = await readJsonResponse(response);
        if (!response.ok || !data.success || !data.series_id) throw new Error(data.error || 'Création impossible');
        const detail = await readJsonResponse(await fetch(`/api/series/${data.series_id}`));
        const created = {
            id: data.series_id, title: detail.title, is_oneshot: detail.is_oneshot,
            bedetheque_total_volumes: detail.bedetheque_total_volumes
        };
        const list = librariesSeriesMap[libraryId] || librariesSeriesMap[String(libraryId)] || [];
        if (!list.some(item => parseInt(item.id) === created.id)) list.push({ ...detail, ...created });
        librariesSeriesMap[libraryId] = list;
        return created;
    } catch (error) {
        importNotify(`La série n'a pas pu être créée maintenant (${error.message}) : elle sera créée à l'import.`, 'warning');
        return null;
    } finally {
        if (button) { button.disabled = false; button.textContent = label; }
    }
}

async function assignDestination() {
    console.debug('assignDestination called, currentFileIndices=', currentFileIndices);
    const libraryId = parseInt(document.getElementById('destination-library').value);
    const seriesValue = document.getElementById('destination-series').value;

    if (!libraryId || !seriesValue) {
        importNotify('Veuillez sélectionner une bibliothèque et une série', 'warning');
        return;
    }

    let library = allLibraries.find(l => l.id === libraryId);
    if (!library) {
        // tolerate string ids
        library = allLibraries.find(l => parseInt(l.id) === libraryId);
    }
    console.debug('assignDestination: libraryId=', libraryId, 'seriesValue=', seriesValue, 'library=', library);
    let destination;

    if (seriesValue === '__new__') {
        const newSeriesName = document.getElementById('new-series-name').value.trim();
        if (!newSeriesName) {
            importNotify('Veuillez entrer un nom pour la nouvelle série', 'warning');
            return;
        }

        const bedethequeUrl = getBedethequeMatchForTitle(newSeriesName);
        // Une série reconnue sur Bédéthèque est créée tout de suite dans la bibliothèque (fiches de
        // tous ses albums comprises): la liste des tomes est alors disponible pour choisir le
        // numéro de chaque fichier, au lieu d'attendre l'import pour que la série existe.
        const created = bedethequeUrl ? await _createSeriesFromBedetheque(bedethequeUrl, libraryId) : null;
        if (created) {
            destination = {
                library_id: libraryId,
                library_name: library.name,
                library_path: library.path,
                series_id: created.id,
                series_title: created.title,
                is_new_series: false,
                is_oneshot: !!created.is_oneshot,
                is_single_album: Number(created.bedetheque_total_volumes) === 1,
                force_replace: document.getElementById('force-replace-existing').checked
            };
        } else {
            destination = {
                library_id: libraryId,
                library_name: library.name,
                library_path: library.path,
                series_id: null,
                series_title: newSeriesName,
                is_new_series: true,
                force_replace: document.getElementById('force-replace-existing').checked,
                bedetheque_url: bedethequeUrl
            };
        }
    } else if (seriesValue.startsWith(PENDING_SERIES_PREFIX)) {
        // Rattache CE fichier à une "nouvelle série" déjà posée par un autre fichier de ce
        // lot (voir loadLibrarySeries) - même forme de destination que "__new__" (rien
        // n'existe encore réellement en base), execute_import() dédoublonne déjà par
        // titre exact au moment d'exécuter l'import, donc les deux fichiers finissent
        // sur la MÊME série créée une seule fois.
        const pendingTitle = seriesValue.slice(PENDING_SERIES_PREFIX.length);
        destination = {
            library_id: libraryId,
            library_name: library.name,
            library_path: library.path,
            series_id: null,
            series_title: pendingTitle,
            is_new_series: true,
            force_replace: document.getElementById('force-replace-existing').checked,
            bedetheque_url: getBedethequeMatchForTitle(pendingTitle)
        };

        const volumeOverride = buildVolumeOverride();
        if (volumeOverride) {
            destination.volume_override = volumeOverride;
        }
    } else {
        const seriesId = parseInt(seriesValue);
        const seriesList = librariesSeriesMap[libraryId] || librariesSeriesMap[String(libraryId)] || [];
        const series = seriesList.find(s => parseInt(s.id) === seriesId);

        if (!series) {
            importNotify('Série introuvable dans la bibliothèque sélectionnée. Vérifiez la bibliothèque choisie.', 'warning');
            console.warn('assignDestination: series not found', { libraryId, seriesId, seriesList });
            return;
        }

        destination = {
            library_id: libraryId,
            library_name: library.name,
            library_path: library.path,
            series_id: seriesId,
            series_title: series.title,
            is_new_series: false,
            is_oneshot: !!series.is_oneshot,
            is_single_album: Number(series.bedetheque_total_volumes) === 1,
            force_replace: document.getElementById('force-replace-existing').checked
        };

        const volumeOverride = buildVolumeOverride();
        if (volumeOverride) {
            destination.volume_override = volumeOverride;
        }
    }

    destination.manual_override = true;

    currentFileIndices.forEach(idx => {
        importFiles[idx].destination = { ...destination };
        // "quand je valide un nouveau tome from editer il n'est pas mis a jour dans la
        // fenetre import" - le backend applique déjà volume_override au moment de
        // l'import (voir execute_import/execute_auto_import côté routes.py), mais la
        // colonne "Volume" du tableau lisait encore file.parsed.volume, jamais mis à jour
        // ici - donnant l'impression que la correction n'avait pas été prise en compte.
        // Répercuté sur file.parsed pour que la colonne (et _hasKnownVolume, donc
        // l'éligibilité à la sélection automatique) reflètent la correction elle-même.
        if (destination.volume_override) {
            const ov = destination.volume_override;
            importFiles[idx].parsed = {
                ...importFiles[idx].parsed,
                volume: ov.volume,
                is_integral: ov.is_integral,
                integral_number: ov.integral_number,
                is_hs: ov.is_hs,
                hs_number: ov.hs_number,
                is_episode: ov.is_episode,
                episode_number: ov.episode_number,
                is_special: ov.is_special,
                special_label: ov.special_label,
            };
        }

        // Persisté côté serveur (best-effort, fire-and-forget: une erreur réseau
        // ponctuelle ne doit pas bloquer l'assignation elle-même côté page, le prochain
        // passage du scheduler reste de toute façon best-effort lui aussi) pour que le
        // scheduler automatique (process séparé, ne partage pas cet état mémoire
        // navigateur) sache ne plus jamais reprendre ce fichier.
        fetch('/api/import/mark-manual', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ filepath: importFiles[idx].filepath, destination })
        }).catch(() => {});
        fetch('/api/import/check-conflict', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ filepath: importFiles[idx].filepath, destination, parsed: importFiles[idx].parsed })
        }).then(r => readJsonResponse(r)).then(result => {
            if (result.success) importFiles[idx].existing_conflict = result.existing_conflict || null;
            displayImportFiles();
        }).catch(() => {});
        // Sélection groupée "à assigner" désormais sans objet (le fichier a sa
        // destination), voir toggleUnassignedSelection/_updateImportBulkAssignBar.
        importFiles[idx]._bulkSelected = false;
    });

    // Dropdown des tomes de CETTE série disponible directement dans le tableau (voir
    // _volumeCellHtml) dès l'assignation - pas seulement au prochain scan/auto-match.
    await _ensureVolumesLoadedForFiles(currentFileIndices.map(idx => importFiles[idx]));

    updateImportStats();
    displayImportFiles();
    if (_assignQueue) {
        const chosen = document.getElementById('destination-series').value;
        if (/^\d+$/.test(chosen) || chosen.startsWith(PENDING_SERIES_PREFIX)) {
            _rememberAssignQueueChoice(document.getElementById('destination-library').value, chosen,
                importFiles[currentFileIndices[0]]?.filename);
        }
    }
    closeDestinationModal();
    _advanceAssignQueue();
}

function updateFileVolume(fileIndex, value) {
    const trimmed = value.trim();
    const parsed = trimmed === '' ? null : parseInt(trimmed, 10);
    const fileParsed = importFiles[fileIndex].parsed;
    fileParsed.volume = Number.isFinite(parsed) ? parsed : null;
    // Voir le commentaire équivalent dans updateFileVolumeSlot: une correction manuelle
    // du numéro de tome EST la vérification humaine attendue, le conflit détecté au scan
    // ne doit plus s'appliquer une fois ce champ modifié à la main.
    fileParsed.tracked_volume_conflict = null;
    // Même correctif que updateFileVolumeSlot ("ca met import en cours" mais rien ne
    // s'importe jamais): purement côté client, le scheduler automatique ne voit jamais
    // cette correction et rejettera ce fichier indéfiniment en silence - manual_override
    // évite d'afficher à tort "Import en cours" comme si aucune action n'était nécessaire.
    importFiles[fileIndex].manual_override = true;
    displayImportFiles();
}

function removeDestination(fileIndex) {
    delete importFiles[fileIndex].destination;
    updateImportStats();
    displayImportFiles();
}

// "si dans la page import il y a des fichiers non importés clique supprimer doit
// supprimer dans le client de telechargement et les fichiers du dossier de
// telechargement" (order.md) - filename/client transmis pour que le serveur tente
// D'ABORD d'annuler le téléchargement chez son client (voir delete_import_file côté
// routes.py) avant de supprimer le fichier local, qui disparaît dans tous les cas.
async function deleteImportFile(fileIndex) {
    const file = importFiles[fileIndex];
    if (!confirm(`Supprimer définitivement "${file.filename}" du disque (et annuler le téléchargement chez le client s'il est retrouvé) ? Cette action est irréversible.`)) {
        return;
    }

    try {
        const data = await _deleteImportFileRequest(file);

        if (!data.success) {
            importNotify(`Erreur : ${data.error || 'Suppression impossible'}`);
            return;
        }

        // indexOf(file), pas le fileIndex figé au moment de l'appel: un scan de fond
        // (refreshImportFilesQuietly) peut avoir réordonné/fusionné importFiles pendant
        // l'await ci-dessus - l'identité d'objet, elle, survit à ce merge (voir
        // removePendingPack un peu plus haut pour la même correction).
        const idx = importFiles.indexOf(file);
        if (idx !== -1) importFiles.splice(idx, 1);
        updateImportStats();
        displayImportFiles();
    } catch (error) {
        importNotify(`Erreur de connexion : ${error.message}`);
    }
}


function calculateSimilarity(str1, str2) {
    // Calculer la similarité entre deux chaînes
    if (str1 === str2) return 100;

    // Si une chaîne contient l'autre: signal fort de correspondance côté import (un
    // dossier/fichier est souvent nommé "Titre - T01 - Sous-titre" ou "Titre - Une
    // histoire de Titre" pour une série qui existe en bibliothèque sous le nom "Titre"
    // tout court). Pénaliser ce score au ratio de longueur (ancien calcul) le faisait
    // chuter bien en dessous des seuils d'auto-match (70/90) dès que les deux titres
    // différaient beaucoup en longueur - alors que le contenu, lui, matche parfaitement.
    // Comme ce score ne sert qu'à PRÉ-SÉLECTIONNER un choix que l'utilisateur valide ou
    // corrige manuellement (jamais d'assignation silencieuse sans confirmation), on peut
    // se permettre d'être agressif ici plutôt que de pénaliser la longueur en trop.
    const shorter = str1.length < str2.length ? str1 : str2;
    const longer = str1.length >= str2.length ? str1 : str2;

    if (shorter.length >= 3 && longer.includes(shorter)) {
        // Bonus si le plus court est en tête du plus long (motif le plus courant:
        // "Titre" vs "Titre - T01 - Suffixe") plutôt qu'ailleurs au milieu/en fin
        return longer.startsWith(shorter) ? 96 : 88;
    }

    // Calcul de distance basique (nombre de mots en commun)
    const words1 = str1.split(' ').filter(w => w.length > 2);
    const words2 = str2.split(' ').filter(w => w.length > 2);

    let commonWords = 0;
    for (const word of words1) {
        if (words2.includes(word)) {
            commonWords++;
        }
    }

    if (words1.length === 0 || words2.length === 0) return 0;

    // Score basé sur le ratio de mots communs
    const ratio = commonWords / Math.max(words1.length, words2.length);
    return ratio * 100;
}

// Cherche la meilleure série existante toutes bibliothèques confondues pour un titre
// deviné (parsé depuis un nom de fichier/dossier) donné. Partagé entre autoMatchAll
// (assignation automatique en masse) et buildBedethequeLinkHtml ci-dessous - un seul nom
// importé n'indique pas dans quelle bibliothèque chercher, donc on les compare toutes.
function findBestExistingSeriesAcrossLibraries(rawTitle) {
    const normalizedInput = normalizeTitle(rawTitle);
    let best = null; // { library, series, score }

    for (const lib of allLibraries) {
        const series = librariesSeriesMap[lib.id] || [];

        for (const s of series) {
            // Normalisé une seule fois par série pour toute la durée de vie de la page
            // ("import est très lent à s'afficher") - cette fonction est appelée pour
            // CHAQUE fichier importé (auto-assignation + lien Bédéthèque), sans ce cache
            // chaque appel refaisait le même normalizeTitle (plusieurs passes regex) pour
            // toutes les séries de toutes les bibliothèques, un coût qui grimpe vite avec
            // une grosse bibliothèque.
            if (s._normalizedTitle === undefined) s._normalizedTitle = normalizeTitle(s.title);
            const score = calculateSimilarity(normalizedInput, s._normalizedTitle);
            if (!best || score > best.score) {
                best = { library: lib, series: s, score };
            }
            if (score === 100) return best;
        }
    }

    return best;
}

function buildBedethequeLinkHtml(title) {
    // Pas de lien du tout si aucune série existante ne correspond suffisamment (ou si
    // elle n'a pas encore de fiche Bédéthèque en base) - demandé explicitement: "si ca
    // matche pas ne met pas de lien" plutôt que replier sur une recherche /discover.
    const best = findBestExistingSeriesAcrossLibraries(title);
    if (best && best.score >= 70 && best.series.bedetheque_url) {
        return `<a href="${escapeHtml(best.series.bedetheque_url)}" target="_blank" rel="noopener" class="import-bedetheque-link" onclick="event.stopPropagation()" title="Voir la fiche Bédéthèque de « ${escapeHtml(best.series.title)} »"><img src="/static/img/bedetheque-logo.png" alt="Bédéthèque"></a>`;
    }
    return '';
}

async function autoMatchAll() {
    if (allLibraries.length === 0) return;

    let matchCount = 0;

    for (let file of importFiles) {
        if (file.destination) continue; // Déjà assigné

        let best = findBestExistingSeriesAcrossLibraries(fileGroupTitle(file));

        // Repli sur le titre parsé depuis le nom de FICHIER (pas le dossier) quand le
        // score par dossier reste sous le seuil - "why now it is doing... I did not
        // change anything and the matching got lost": un pack téléchargé (torrent
        // "[COLLECTION]") extrait ses tomes dans un sous-dossier nommé d'après le
        // torrent complet (tags de release/groupe compris, voir folder_name côté
        // scan_import_directory), et ce bruit fait chuter le score de mots communs
        // sous 70% alors que file.parsed.title (extrait du nom du FICHIER lui-même par
        // parse_filename) reste propre et matcherait à ~100%. Ne remplace `best` que
        // s'il fait mieux, pour ne jamais dégrader les cas où le dossier était déjà le
        // bon signal (ex: pack d'images en vrac, voir fileGroupTitle).
        const parsedTitle = file.parsed && file.parsed.title;
        if ((!best || best.score < 70) && parsedTitle && parsedTitle !== fileGroupTitle(file)) {
            const titleBest = findBestExistingSeriesAcrossLibraries(parsedTitle);
            if (titleBest && (!best || titleBest.score > best.score)) best = titleBest;
        }

        // Assigner si correspondance >= 70%
        if (best && best.score >= 70) {
            file.destination = {
                library_id: best.library.id,
                library_name: best.library.name,
                library_path: best.library.path,
                series_id: best.series.id,
                series_title: best.series.title,
                is_new_series: false
            };
            matchCount++;
        }
    }

    if (matchCount > 0) showToast('auto-match', `✅ ${matchCount} ${pluralize(matchCount, 'fichier')} ${pluralize(matchCount, 'assigné')} automatiquement`, { icon: 'target', autoHideMs: 4000 });
    await _ensureVolumesLoadedForFiles(importFiles);
    updateImportStats();
    displayImportFiles();
}

async function executeImport() {
    const filesToImport = importFiles.filter(f => f.destination && _isFileSelected(f));

    if (filesToImport.length === 0) {
        importNotify('Aucun fichier à importer', 'warning');
        return;
    }

    if (!confirm(`Importer ${filesToImport.length} ${pluralize(filesToImport.length, 'fichier')} ?`)) {
        return;
    }

    const importBtn = document.getElementById('import-btn');
    importBtn.disabled = true;
    importBtn.innerHTML = `${svgIcon('loader-circle', 'icon-spin')} Import en cours...`;
    showToast('import', 'Import en cours...');

    anyImportInProgress = true;
    displayImportFiles();

    try {
        const response = await fetch('/api/import/execute', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({
                files: filesToImport
            })
        });

        const data = await readJsonResponse(response);

        if (data.success) {
            let message = `✅ Import terminé !\n\n`;
            message += `📥 Importés : ${data.imported_count}\n`;
            if (data.replaced_count > 0) {
                message += `🔄 Remplacés : ${data.replaced_count} (ancien fichier supprimé)\n`;
            }
            if (data.skipped_count > 0) {
                message += `⏭️ Ignorés : ${data.skipped_count} (doublon moins bon, supprimé)\n`;
            }
            if (data.failed_count > 0) {
                message += `❌ Échecs : ${data.failed_count}\n`;
                // Détail affiché directement dans l'alerte plutôt que seulement en
                // console: sans ça, l'utilisateur n'avait aucun moyen de savoir QUEL
                // fichier a échoué et pourquoi sans ouvrir les devtools
                if (data.failures && data.failures.length > 0) {
                    message += '\n' + data.failures.slice(0, 10).map(f => `  • ${f.file}: ${f.error}`).join('\n');
                    if (data.failures.length > 10) {
                        const remaining = data.failures.length - 10;
                        message += `\n  … et ${remaining} ${pluralize(remaining, 'autre')}`;
                    }
                }
            }
            if (data.cleaned_directories > 0) {
                message += `\n🧹 Répertoires vides nettoyés : ${data.cleaned_directories}\n`;
            }

            if (data.imported_count > 0 || data.replaced_count > 0) {
                showToast('komga-scan', 'Scan Komga demandé', { icon: 'radio', autoHideMs: 4000 });
            }
            importNotify(message.trim(), data.failed_count ? 'warning' : 'success', { autoHideMs: 20000 });

            // Un import réussi doit disparaître immédiatement de la liste, même si la
            // source est conservée (aMule) ou si un scan réseau répond plus tard. En cas
            // d'échec partiel, on laisse les fichiers concernés pour permettre une reprise.
            if (data.failed_count === 0) {
                const completedPaths = new Set(filesToImport.map(file => file.filepath));
                importFiles = importFiles.filter(file => !completedPaths.has(file.filepath));
                updateImportStats();
                displayImportFiles();
            }

            await loadAllLibraries();

            // Recharger le scan (cet import vient de le vider): l'historique complet est
            // désormais consultable sur sa propre page (voir /history, static/js/history.js)
            await loadActiveDownloads();
        } else {
            importNotify('Erreur : ' + (data.error || 'Erreur inconnue'));
        }
    } catch (error) {
        importNotify('Erreur de connexion : ' + error.message);
    } finally {
        importBtn.disabled = false;
        importBtn.innerHTML = `${svgIcon('check')} Importer`;
        dismissToast('import');
        // Resynchronise anyImportInProgress sur l'état RÉEL côté serveur (voir plus haut)
        // que l'import ait réussi, échoué, ou même jamais atteint le serveur (erreur
        // réseau) - sinon un échec laisserait le flag bloqué à `true` indéfiniment, et
        // TOUTES les lignes afficheraient "⏳ Import en cours" à tort après ça. Fait aussi
        // apparaître cette opération dans le résumé en bas de page tout de suite, sans
        // attendre un rechargement de la page.
        loadImportHistorySection();
    }
}

function formatBytes(bytes) {
    if (bytes === 0) return '0 B';
    const k = 1024;
    const sizes = ['B', 'KB', 'MB', 'GB', 'TB'];
    const i = Math.floor(Math.log(bytes) / Math.log(k));
    return Math.round(bytes / Math.pow(k, i) * 100) / 100 + ' ' + sizes[i];
}

function formatEta(seconds) {
    if (seconds == null || seconds < 0) return null;
    if (seconds < 60) return `${Math.round(seconds)}s restantes`;
    if (seconds < 3600) return `${Math.round(seconds / 60)} min restantes`;
    return `${(seconds / 3600).toFixed(1)} h restantes`;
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
    return text.replace(/[&<>"']/g, m => map[m]);
}

function escapeForAttribute(text) {
    return String(text ?? '').replace(/&/g, '&amp;').replace(/\\/g, '\\\\').replace(/'/g, "\\'").replace(/\r/g, '\\r').replace(/\n/g, '\\n').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

// ===== HISTORIQUE RÉCENT DES IMPORTS (résumé en bas de /import) =====
// "widget history and /history should have the same UI [...] no need to do double code
// for the same things" - le rendu (résumé, statut, détail par fichier) vit dans
// history-shared.js, chargé avant ce fichier (voir templates/import.html), et est
// PARTAGÉ à l'identique avec la page /history (static/js/history.js). Ce qui reste ici
// est spécifique au widget: scopé aux seuls imports (pas téléchargements/renommages/
// suppressions), limité aux 10 plus récents.
//
// "widget auto-refreshes every 10s. remove that. no autorefresh unless there is an
// import done [...] manual or automatic" - PAS de minuteur aveugle: rechargé uniquement
// juste après un import manuel (voir plus bas) et depuis refreshImportFilesQuietly quand
// un fichier suivi disparaît du scan (signe qu'il vient d'être importé - par ce même
// onglet, un autre onglet, ou le scheduler automatique - seul signal fiable dont dispose
// le client pour un import déclenché côté serveur sans clic ici).

let _importHistorySignature = null;

let _openImportHistoryOperationIds = new Set();

async function loadImportHistorySection(silent = false) {
    const loading = document.getElementById('import-history-loading');
    const empty = document.getElementById('import-history-empty');
    const table = document.getElementById('import-history-table');
    if (!silent) {
        loading.style.display = 'block';
        empty.style.display = 'none';
        table.style.display = 'none';
    }

    try {
        // "widget history in import is limited to 10 entry"
        const response = await fetch('/api/import/history?limit=10');
        const data = await readJsonResponse(response);
        const events = data.history || [];
        if (!silent) loading.style.display = 'none';

        const wasInProgress = anyImportInProgress;
        anyImportInProgress = events.some(e => e.status === 'started');
        if (anyImportInProgress !== wasInProgress && hasScannedOnce) displayImportFiles();

        if (events.length === 0) {
            if (silent && _importHistorySignature === '[]') return;
            _importHistorySignature = '[]';
            loading.style.display = 'none';
            empty.style.display = 'block';
            table.style.display = 'none';
            return;
        }

        const signature = JSON.stringify(events.map(h => [
            h.operation_id, h.status, h.files_imported, h.files_replaced,
            h.files_skipped, h.files_failed, h.file_names
        ]));
        if (silent && signature === _importHistorySignature) return;
        _importHistorySignature = signature;

        loading.style.display = 'none';
        table.style.display = '';
        renderImportHistorySection(events);
    } catch (error) {
        if (!silent) loading.style.display = 'none';
        console.error('Erreur lors du chargement de l\'historique des imports:', error);
    }
}

let _importHistoryRawEvents = [];
let _importHistorySearchText = '';
let _importHistorySort = { column: null, direction: 'asc' };

function filterImportHistoryBySearchText(value) {
    _importHistorySearchText = value || '';
    renderImportHistorySection(_importHistoryRawEvents);
}

function _importHistorySortValue(event, column) {
    if (column === 'date') return event.date ? (parseDbUtcDate(event.date)?.getTime() ?? 0) : 0;
    if (column === 'type') return (HISTORY_TYPE_LABELS[event.type] || event.type || '').toLowerCase();
    if (column === 'label') return (event.label || '').toLowerCase();
    if (column === 'status') return event.success ? 1 : 0;
    return 0;
}

function setImportHistorySort(column) {
    if (_importHistorySort.column === column) {
        _importHistorySort.direction = _importHistorySort.direction === 'asc' ? 'desc' : 'asc';
    } else {
        _importHistorySort = { column, direction: 'asc' };
    }
    _updateImportHistorySortIndicators();
    renderImportHistorySection(_importHistoryRawEvents);
}

function _updateImportHistorySortIndicators() {
    document.querySelectorAll('#import-history-events-wrapper [data-sort-column]').forEach(th => {
        const active = th.dataset.sortColumn === _importHistorySort.column;
        const arrow = th.querySelector('.import-history-sort-arrow');
        if (arrow) arrow.textContent = active ? (_importHistorySort.direction === 'asc' ? ' ↑' : ' ↓') : ' ↕';
        th.style.color = active ? 'var(--color-accent)' : '';
        th.style.fontWeight = active ? '600' : '';
    });
}

function renderImportHistorySection(rawEvents) {
    // mapImportHistoryToEvents/historyEventRowHtml: voir history-shared.js - même
    // gabarit que /history, idPrefix distinct ('import-history-row') pour ne pas
    // collisionner avec history.js si jamais les deux tournaient un jour sur la même page.
    _importHistoryRawEvents = rawEvents || [];
    let events = mapImportHistoryToEvents(_importHistoryRawEvents);
    const needle = navNormalizeSearch(_importHistorySearchText.trim());
    if (needle) {
        events = events.filter(e => navNormalizeSearch(`${e.label || ''} ${e.detail || ''}`).includes(needle));
    }
    if (_importHistorySort.column) {
        events = [...events].sort((a, b) => {
            const va = _importHistorySortValue(a, _importHistorySort.column);
            const vb = _importHistorySortValue(b, _importHistorySort.column);
            const cmp = (typeof va === 'number' && typeof vb === 'number')
                ? va - vb
                : String(va).localeCompare(String(vb), 'fr', { numeric: true, sensitivity: 'base' });
            return _importHistorySort.direction === 'asc' ? cmp : -cmp;
        });
    }
    const body = document.getElementById('import-history-body');
    body.innerHTML = events.map((e, index) => historyEventRowHtml(e, index, 'import-history-row')).join('');
    _updateImportHistorySortIndicators();

    // Rouvre les lignes qui l'étaient avant cette reconstruction (voir
    // _openImportHistoryOperationIds) - toggleImportFiles ouvre normalement (état
    // fraîchement "none" après le rebuild ci-dessus) et réutilise son propre cache si déjà
    // chargé, donc sans re-fetch ni "⏳ Chargement..." visible pour l'utilisateur.
    events.forEach((e, index) => {
        if (_openImportHistoryOperationIds.has(e.operationId)) {
            toggleImportFiles(`import-history-row-${index}`, e.operationId);
        }
    });
}

window.onclick = function(event) {
    const modal = document.getElementById('select-destination-modal');
    if (event.target == modal) {
        stopAssignQueue();
        closeDestinationModal();
    }
}

document.addEventListener('DOMContentLoaded', function() {
    // "why different windows different result.. is there any cache that shoud not be
    // there.. remove the cache it does not help" - un cache localStorage par fenêtre
    // affichait un état périmé différent selon quelle fenêtre l'avait écrit en dernier
    // (une fenêtre ouverte depuis longtemps montrait son propre instantané figé, une
    // fenêtre neuve n'en avait aucun) - deux fenêtres du même /import ne montraient
    // jamais la même chose. Supprimé : la base (via loadActiveDownloads ci-dessous) est
    // la seule source, à charger à chaque fois plutôt que pré-remplie d'un instantané
    // local potentiellement faux. hasScannedOnce est mis à true inconditionnellement
    // (plus jamais un scan qui le fait passer à true lui-même) pour que
    // displayImportFiles() affiche tout de suite l'état réel ("Aucun fichier trouvé"
    // invitant à Actualiser, ou le chargement en cours - voir hasCheckedActiveDownloadsOnce)
    // plutôt que de laisser indéfiniment le placeholder statique "Scan en cours..." du
    // template, qui ne correspond plus à rien.
    // Démarrer dès que le DOM est prêt : attendre window.load retarde les fichiers
    // jusqu'à la fin des images et autres ressources de la page.
    hasScannedOnce = true;
    updateImportStats();
    displayImportFiles();

    (async () => {
        await Promise.all([loadAllLibraries(), loadActiveDownloads()]);
        // Le premier rendu peut précéder la liste des séries. Recalculer seulement les
        // liens dérivés de cette liste une fois ses données légères reçues.
        importFiles.forEach(file => { delete file._bedethequeLinkHtml; });
        displayImportFiles();
        // "when you load the import page and the file is downloading completly you
        // should scan the folder to display the file itself. no need of manual action
        // here" - le scan de rattrapage lui-même vit maintenant DANS loadActiveDownloads
        // (voir hasUnscannedCompletedDownload) plutôt qu'ici uniquement: "did not trigger
        // the scan" - un téléchargement qui passe 'completed' PENDANT que la page est
        // déjà ouverte (détecté par refreshDownloadingProgress, plus bas) a besoin du
        // même rattrapage que le tout premier chargement, pas seulement celui-ci.
    })();
});

// L'historique n'a besoin ni de la liste des bibliothèques ni de l'état des clients.
// Le charger dès que son tableau existe évite d'attendre les appels réseau de /import.
document.addEventListener('DOMContentLoaded', () => loadImportHistorySection());

// "why having a schedule for re render? [...] i don't want to have a re render instead
// it is manually done" - plus de reconstruction complète périodique du tableau
// (l'ancien setInterval(loadActiveDownloads, 10000) perdait la position de défilement à
// chaque cycle, voir .import-files-scroll côté displayImportFiles): loadActiveDownloads()
// (structure - apparition/disparition/import) ne tourne plus qu'au chargement de la page
// et sur clic explicite "Actualiser" (refreshImportsEnCours ci-dessous) - idem pour
// refreshImportFilesQuietly (scan de répertoire), déjà uniquement manuel.
//
// "make the update for the download a 5s but only for the downloading files" / "still
// waiting for download status update every 5s. now it is not updating" - le premier jet
// ne touchait QUE activeDownloads (clients probés en direct: qBittorrent/rTorrent/Deluge/
// aMule), jamais un téléchargement Telegram encore actif (voir pendingDownloads,
// bytes_downloaded/bytes_total alimentés par update_download_progress côté downloader.py -
// SEULE source qui progresse réellement d'un sondage à l'autre, les autres clients
// n'apparaissent dans pendingDownloads qu'à l'état 'pending'/'completed' figé ou dans
// activeDownloads pour leur progression réelle). Les deux groupes sont mis à jour EN
// PLACE ici (jamais innerHTML du tableau entier, donc jamais de perte de défilement) - un
// vrai changement structurel (téléchargement apparu/disparu/fini) retombe sur
// loadActiveDownloads(), seul capable de refléter ça correctement (recalcule aussi les
// lignes "pending" simples/regroupées en pack) - rare comparé au tic de progression
// normal.
// Pas de court-circuit « rien en cours »: un téléchargement lancé pendant que la page est
// ouverte doit apparaître sans « Actualiser ». Son premier passage n'a encore ni
// bytes_total ni ligne avec barre de progression: il faut donc sonder aussi dans ce cas.
function _pendingStructureKey(p) {
    // Une ligne sans bytes_total s'affiche sans barre: passer à un total connu change sa
    // structure (la barre n'existe pas encore dans le tableau) et force un rendu complet.
    return `pending:${p.id}:${p.bytes_total != null ? 1 : 0}`;
}

function refreshDownloadingProgress() {
    if (document.hidden) return;
    const oldDownloadingPending = pendingDownloads.filter(p => p.status !== 'completed');
    fetch('/api/activity/status')
        .then(r => readJsonResponse(r))
        .then(data => {
            if (!data.success) return;
            const newActive = [];
            for (const client of data.clients) {
                for (const item of client.items) {
                    newActive.push({ clientKey: client.client, item });
                }
            }
            const newDownloadingPending = (data.pending || []).filter(p => p.status !== 'completed');

            const oldKeys = new Set([
                ...activeDownloads.map(a => _activeDownloadKey(a.clientKey, a.item)),
                ...oldDownloadingPending.map(_pendingStructureKey),
            ]);
            const newKeys = new Set([
                ...newActive.map(a => _activeDownloadKey(a.clientKey, a.item)),
                ...newDownloadingPending.map(_pendingStructureKey),
            ]);
            const structurallyChanged = oldKeys.size !== newKeys.size || [...oldKeys].some(k => !newKeys.has(k));
            if (structurallyChanged) {
                // Un téléchargement est apparu/a disparu/vient de finir - seul un rendu
                // complet (loadActiveDownloads, qui recalcule aussi pendingDownloads) peut
                // refléter ça correctement.
                loadActiveDownloads();
                return;
            }

            activeDownloads = newActive;
            for (const { clientKey, item } of newActive) {
                const row = document.querySelector(`[data-active-key="${CSS.escape(_activeDownloadKey(clientKey, item))}"]`);
                if (!row) continue;
                const fill = row.querySelector('.active-download-progress-fill');
                const label = row.querySelector('.active-download-progress-label');
                const sizeLine = row.querySelector('.active-download-size-line');
                if (fill) fill.style.width = `${Math.min(100, Math.max(0, item.progress || 0))}%`;
                if (label) label.innerHTML = _activeDownloadProgressLabelHtml(item);
                if (sizeLine) sizeLine.innerHTML = _activeDownloadSizeLineHtml(item);
            }

            // Remplace UNIQUEMENT les entrées encore en progression (Telegram) dans
            // pendingDownloads - les autres (packs, 'completed', sans bytes_total) restent
            // les objets déjà affichés, structurallyChanged garantit qu'aucune d'elles n'a
            // par ailleurs changé d'identité ce cycle-ci.
            const freshById = new Map(newDownloadingPending.map(p => [p.id, p]));
            pendingDownloads = pendingDownloads.map(p => freshById.get(p.id) || p);
            for (const pending of newDownloadingPending) {
                const row = document.querySelector(`[data-pending-key="${pending.id}"]`);
                if (!row) continue;
                const fill = row.querySelector('.pending-download-progress-fill');
                const label = row.querySelector('.pending-download-progress-label');
                if (fill) fill.style.width = `${Math.min(100, Math.max(0, (pending.bytes_downloaded || 0) * 100 / pending.bytes_total))}%`;
                if (label) label.innerHTML = _pendingProgressLabelHtml(pending);
            }
        })
        .catch(() => {}); // erreur réseau ponctuelle - ne pas perturber l'affichage existant
}
// 5s -> 15s: "repeated five-second polling—especially from multiple browser tabs—caused
// [aMule EC] assertions and eventual file-descriptor exhaustion" - le cache serveur
// (_amule_status, activity/routes.py) protège déjà contre ça à lui seul (au plus une
// connexion EC toutes les 20s quel que soit le nombre d'onglets), mais un aller-retour
// HTTP sur 5 tous les 5s pour rien (le cache renvoie alors la même réponse déjà vue)
// n'apportait de toute façon aucune fraîcheur réelle à l'affichage.
setInterval(refreshDownloadingProgress, 15000);

// « vérifie que l'import s'affiche bien à chaque fois que je suis sur la page » - un import
// lancé pendant que la page est ouverte (import automatique, fin d'un téléchargement)
// n'apparaissait qu'après « Actualiser »: loadActiveDownloads ne tourne qu'au chargement et
// sur changement de téléchargement. GET /api/import/progress (base seule) est sondé toutes
// les 5 s; un changement des fichiers réclamés (import démarré, fichier suivant, import fini)
// recharge l'état complet, comme « Actualiser ».
const IMPORT_PROGRESS_POLL_MS = 5000;
let importProgressPollBusy = false;

function _importingSignature(paths, processing) {
    return JSON.stringify([[...paths].sort(), processing?.file_id ?? null]);
}

async function pollImportProgress() {
    if (importProgressPollBusy || document.hidden || !hasCheckedActiveDownloadsOnce) return;
    importProgressPollBusy = true;
    try {
        const response = await fetch('/api/import/progress');
        const data = await readJsonResponse(response);
        if (!data.success) return;
        const before = _importingSignature(importingFilepaths, currentlyProcessingFile);
        const after = _importingSignature(data.importing_filepaths || [], data.currently_processing);
        const pausedChanged = !!data.import_paused !== importPaused;
        if (before !== after || pausedChanged) {
            await loadActiveDownloads();
        } else if (currentlyProcessingFile && data.currently_processing) {
            const wasStuck = (currentlyProcessingFile.elapsed_seconds ?? 0) > IMPORT_STUCK_SECONDS;
            currentlyProcessingFile = data.currently_processing;
            if (wasStuck !== ((currentlyProcessingFile.elapsed_seconds ?? 0) > IMPORT_STUCK_SECONDS)) displayImportFiles();
        }
    } catch (error) {
        /* erreur réseau ponctuelle: prochain passage */
    } finally {
        importProgressPollBusy = false;
    }
}

setInterval(pollImportProgress, IMPORT_PROGRESS_POLL_MS);
document.addEventListener('visibilitychange', () => {
    if (!document.hidden) pollImportProgress();
});

// A manual series-match review links here with the title in the query string.
// Reuse the normal Import Bédéthèque modal (the same one used by the destination
// assignment form), rather than sending the user through Discover's series-creation
// flow. The hidden field gives pickBedethequeImportMatch its normal target.
document.addEventListener('DOMContentLoaded', () => {
    const title = new URLSearchParams(window.location.search).get('bedetheque_match');
    if (!title) return;
    const input = document.createElement('input');
    input.type = 'hidden';
    input.id = 'validation-bedetheque-series-name';
    input.value = title;
    document.body.appendChild(input);
    openBedethequeImportModal('validation-bedetheque-series-name');
});

async function refreshImportsEnCours(buttonEl) {
    if (buttonEl) buttonEl.disabled = true;
    try {
        // /api/import/state contient déjà l'état de la base/du client et l'instantané du
        // système de fichiers suivi. Un second scan provoquait auparavant une course
        // avec la première réponse et pouvait réintroduire des lignes obsolètes ou
        // écraser une association manuelle.
        await loadActiveDownloads();
    } finally {
        if (buttonEl) buttonEl.disabled = false;
    }
}
