// Bibliographie d'un auteur (item #25 improvement.txt: "same in the album page click on
// author will open a modal for other album from the same author") - deux présentations
// possibles selon le contexte, mais un seul appel réseau/cache/logique d'ajout partagés
// (jamais deux implémentations séparées, voir CLAUDE.md "Unify search implementations",
// même philosophie appliquée ici à un composant d'ajout plutôt qu'à une recherche):
// - openAuthorAlbumsModal: modale, pour l'auteur cliquable de la fiche série (library.js) -
//   contexte de survol rapide, pas une page dédiée à ce sujet.
// - loadAuthorAlbumsInline: tableau directement dans la page, pour l'onglet "Par auteur"
//   de /bedetheque-enrich (bedetheque-enrich.js) - "plus de fenêtre modale. uniquement un
//   tableau dans la page", cet onglet EST la page dédiée à la recherche par auteur.
//
// "in bedetheque one author can have album in different language. keep the one in
// french" - le filtre français est appliqué CÔTÉ SERVEUR (voir GET
// /api/bedetheque/authors/albums), les deux ne reçoivent donc déjà que des séries
// francophones.

let _authorAlbumsCache = [];
// Lu par _updateAuthorAlbumsBulkActionsBar (défini plus loin) au moment de construire le
// bouton "Ajouter" de la barre - la seule bibliothèque possible quand il n'y a pas de
// <select> affiché (voir soleLibraryId dans _renderAuthorAlbumsTable).
let _authorAlbumsSoleLibraryId = null;

function _ensureAuthorAlbumsModal() {
    if (document.getElementById('author-albums-modal')) return;
    const div = document.createElement('div');
    div.className = 'modal';
    div.id = 'author-albums-modal';
    div.innerHTML = `
        <div class="modal-content settings-modal-content author-albums-modal-content">
            <span class="close-modal" onclick="closeAuthorAlbumsModal()">&times;</span>
            <div class="settings-section">
                <div class="section-header">
                    <div class="author-albums-modal-heading">
                        <span id="author-albums-modal-photo" class="author-albums-modal-photo-slot"></span>
                        <!-- "le lien bedetheque est trop a droite. peu visible. met le lien
                             sur le nom de l'auteur" - le nom lui-même est le lien vers sa
                             fiche BÉDÉTHÈQUE (authorUrl), plus une flèche séparée poussée à
                             droite du titre. Rempli par openAuthorAlbumsModal ci-dessous. -->
                        <h2 id="author-albums-modal-title">Albums de <a id="author-albums-modal-bedetheque-link" href="#" target="_blank" rel="noopener" class="missing-series-link" data-tooltip="Voir la fiche auteur sur Bédéthèque"></a></h2>
                    </div>
                    <p class="section-description">Séries en français trouvées sur Bédéthèque pour cet auteur - sélectionnez celles à ajouter à votre bibliothèque.</p>
                </div>
                <div id="author-albums-modal-body"></div>
            </div>
        </div>
    `;
    document.body.appendChild(div);
}

function closeAuthorAlbumsModal() {
    const modal = document.getElementById('author-albums-modal');
    if (modal) modal.classList.remove('active');
}

async function loadAuthorAlbumsModalPhoto(authorUrl) {
    try {
        const data = await (await fetch('/api/bedetheque/authors/photos?url=' + encodeURIComponent(authorUrl))).json();
        if (!data.success) return;
        const path = (data.photos || {})[authorUrl];
        const slot = document.getElementById('author-albums-modal-photo');
        if (path && slot) slot.innerHTML = `<img src="/${path}" alt="" class="author-albums-modal-photo">`;
    } catch (e) { /* best-effort - une photo manquante n'affecte que l'affichage */ }
}

async function openAuthorAlbumsModal(authorUrl, authorName) {
    _ensureAuthorAlbumsModal();
    const bedethequeLink = document.getElementById('author-albums-modal-bedetheque-link');
    bedethequeLink.textContent = authorName;
    bedethequeLink.href = authorUrl;
    // Réinitialisé à chaque ouverture - sinon la photo du précédent auteur consulté
    // resterait affichée pendant le chargement de celui-ci (l'élément est réutilisé,
    // pas recréé, voir _ensureAuthorAlbumsModal).
    document.getElementById('author-albums-modal-photo').innerHTML = '';
    const body = document.getElementById('author-albums-modal-body');
    body.innerHTML = '<div class="loading"><div class="spinner"></div><p>Chargement de la bibliographie...</p></div>';
    document.getElementById('author-albums-modal').classList.add('active');
    loadAuthorAlbumsModalPhoto(authorUrl);

    try {
        const response = await fetch(`/api/bedetheque/authors/albums?url=${encodeURIComponent(authorUrl)}`);
        const data = await response.json();
        if (!data.success) throw new Error(data.error || 'Erreur inconnue');
        _authorAlbumsCache = data.albums || [];
        await _renderAuthorAlbumsList();
    } catch (error) {
        body.innerHTML = `<div class="error-box">Erreur: ${escapeHtml(error.message)}</div>`;
    }
}

async function _renderAuthorAlbumsList() {
    const body = document.getElementById('author-albums-modal-body');
    if (_authorAlbumsCache.length === 0) {
        body.innerHTML = '<div class="no-data"><p>Aucune série en français trouvée pour cet auteur.</p></div>';
        return;
    }

    let libraries = [];
    try {
        const response = await fetch('/api/libraries');
        const data = await response.json();
        libraries = Array.isArray(data) ? data : [];
    } catch (e) {
        libraries = [];
    }

    const librarySelectHtml = libraries.length > 1
        ? `<div class="form-group">
               <label for="author-albums-library-select">Bibliothèque</label>
               <select id="author-albums-library-select">
                   ${libraries.map(l => `<option value="${l.id}">${escapeHtml(l.name)}</option>`).join('')}
               </select>
           </div>`
        : '';
    const soleLibraryId = libraries.length === 1 ? libraries[0].id : null;

    _authorAlbumsSoleLibraryId = soleLibraryId;
    body.innerHTML = `
        <input type="text" id="author-albums-modal-search" class="search-input search-box" placeholder="Filtrer les séries..." oninput="_filterAuthorAlbumsModal(this.value)" style="width:100%; margin-bottom:12px;">
        ${librarySelectHtml}
        <label class="author-albums-select-all-row">
            <input type="checkbox" id="author-albums-modal-select-all" onchange="_toggleAllAuthorAlbums(this.checked)">
            Tout sélectionner (<span class="author-albums-selectable-count">${_authorAlbumsCache.filter(a => !a.already_in_library).length}</span>)
        </label>
        <div id="author-albums-bulk-actions-bar" class="volume-bulk-actions-bar" style="display:none; margin-bottom:10px;"></div>
        <div id="author-albums-modal-no-match" class="no-data" style="display:none;"><p>Aucune série ne correspond à ce filtre.</p></div>
        <div class="author-albums-list">
            ${_authorAlbumsCache.map((a, i) => `
                <label class="overview-row author-album-row${a.already_in_library ? ' author-album-row-owned' : ''}" data-author-album-title="${escapeHtml(a.title.toLowerCase())}">
                    <input type="checkbox" class="author-album-checkbox" data-index="${i}" onchange="_updateAuthorAlbumsBulkActionsBar()" style="width:18px; height:18px; cursor:pointer; flex-shrink:0;"${a.already_in_library ? ' disabled data-tooltip="Déjà dans votre bibliothèque"' : ''}>
                    <div class="overview-info">
                        <div class="overview-title">${a.series_id ? `<a href="/series/${a.series_id}" class="author-album-title-link" onclick="event.stopPropagation()" data-tooltip="Ouvrir dans la bibliothèque">${escapeHtml(a.title)}</a>` : escapeHtml(a.title)}</div>
                        <div class="overview-tags">
                            ${a.year_start ? `<span class="overview-tag">${a.year_start}${a.year_end && a.year_end !== a.year_start ? '–' + a.year_end : ''}</span>` : ''}
                            ${a.already_in_library ? `<span class="overview-tag author-album-owned-tag" data-tooltip="Déjà dans votre bibliothèque">${svgIcon('check')} En bibliothèque</span>` : ''}
                        </div>
                    </div>
                    <div class="overview-actions">
                        <a href="${escapeHtml(a.bedetheque_url)}" target="_blank" rel="noopener" class="poster-action-btn poster-action-btn-light" data-tooltip="Voir sur Bédéthèque" onclick="event.stopPropagation()"><img src="/static/img/bedetheque-logo.png" alt="Bédéthèque" style="width:16px; height:16px; vertical-align:middle;"></a>
                        ${_authorAlbumRowActionHtml(a, i)}
                    </div>
                </label>
            `).join('')}
        </div>
    `;
    initClearableSearchInputs(body);
}

// Filtre live de la modale "Albums de l'auteur" (_renderAuthorAlbumsList ci-dessus) -
// masque les .author-album-row dont le titre ne correspond pas, insensible à la casse.
// Ne touche pas à _authorAlbumsCache (les index data-index des cases à cocher doivent
// rester stables pour _addSelectedAuthorAlbums, qui lit par index dans le cache
// original) - un filtre display:none sur la ligne, jamais un nouveau rendu de liste.
function _filterAuthorAlbumsModal(value) {
    const needle = String(value || '').trim().toLowerCase();
    const rows = document.querySelectorAll('#author-albums-modal-body .author-album-row');
    let visibleCount = 0;
    rows.forEach(row => {
        const match = !needle || (row.dataset.authorAlbumTitle || '').includes(needle);
        row.style.display = match ? '' : 'none';
        if (match) visibleCount++;
    });
    const noMatch = document.getElementById('author-albums-modal-no-match');
    if (noMatch) noMatch.style.display = (visibleCount === 0 && rows.length > 0) ? '' : 'none';
}

async function loadAuthorAlbumsInline(authorUrl, authorName) {
    const containerEl = document.getElementById('author-albums-table-container');
    const titleEl = document.getElementById('author-albums-table-title');
    if (!containerEl) return;
    containerEl.innerHTML = '<div class="loading"><div class="spinner"></div><p>Chargement de la bibliographie...</p></div>';
    if (titleEl) titleEl.textContent = '';

    try {
        const response = await fetch(`/api/bedetheque/authors/albums?url=${encodeURIComponent(authorUrl)}`);
        const data = await response.json();
        if (!data.success) throw new Error(data.error || 'Erreur inconnue');
        _authorAlbumsCache = data.albums || [];
        await _renderAuthorAlbumsTable(containerEl, titleEl, authorName, authorUrl);
    } catch (error) {
        containerEl.innerHTML = `<div class="error-box">Erreur: ${escapeHtml(error.message)}</div>`;
    }
}

async function _renderAuthorAlbumsTable(containerEl, titleEl, authorName, authorUrl) {
    if (_authorAlbumsCache.length === 0) {
        if (titleEl) titleEl.textContent = `Aucune série en français trouvée pour ${authorName}.`;
        containerEl.innerHTML = '';
        return;
    }
    const authorLinkHtml = authorUrl
        ? ` <a href="${escapeHtml(authorUrl)}" target="_blank" rel="noopener" data-tooltip="Voir « ${escapeHtml(authorName)} » sur Bédéthèque"><img src="/static/img/bedetheque-logo.png" alt="Bédéthèque" style="width:16px; height:16px; vertical-align:middle;"></a>`
        : '';
    if (titleEl) titleEl.innerHTML = `${escapeHtml(`${_authorAlbumsCache.length} ${pluralize(_authorAlbumsCache.length, 'série')} de ${authorName} en français`)}${authorLinkHtml}`;

    let libraries = [];
    try {
        const response = await fetch('/api/libraries');
        const data = await response.json();
        libraries = Array.isArray(data) ? data : [];
    } catch (e) {
        libraries = [];
    }

    const librarySelectHtml = libraries.length > 1
        ? `<div class="form-group" style="margin-bottom:10px;">
               <label for="author-albums-library-select">Bibliothèque</label>
               <select id="author-albums-library-select">
                   ${libraries.map(l => `<option value="${l.id}">${escapeHtml(l.name)}</option>`).join('')}
               </select>
           </div>`
        : '';
    const soleLibraryId = libraries.length === 1 ? libraries[0].id : null;
    _authorAlbumsSoleLibraryId = soleLibraryId;

    window.authorAlbumsTitleFilter = '';
    window.authorAlbumsYearFilter = '';
    window.authorAlbumsOwnedFilter = '';
    const yearLabel = a => a.year_start ? `${a.year_start}${a.year_end && a.year_end !== a.year_start ? '–' + a.year_end : ''}` : '—';
    const yearOptions = [...new Set(_authorAlbumsCache.map(yearLabel))].sort((a, b) => a.localeCompare(b, 'fr', { numeric: true }));

    containerEl.innerHTML = `
        ${librarySelectHtml}
        <!-- "quand je clique checkbox dans les tableaux de enrichir ca doit ouvrir une
             nouvelle ligne au dessus du tableau pour matcher, ajouter, etc" - même pattern
             .volume-bulk-actions-bar que l'onglet "Indispensables BD"/"Matching incorrect"
             (voir bedetheque-indispensables.js/bedetheque-enrich.js): remplace le bouton
             "Ajouter la sélection" auparavant toujours visible sous le tableau. -->
        <div id="author-albums-bulk-actions-bar" class="volume-bulk-actions-bar" style="display:none; margin-bottom:12px;"></div>
        ${enrichSummaryHtml(_authorAlbumsCache, a => a.already_in_library, window.authorAlbumsOwnedFilter || '', 'séries en bibliothèque')}
        <table class="series-table series-table-compact enrich-table">
            <thead>
                <tr>
                    <th class="volume-table-select-cell"><input type="checkbox" id="author-albums-select-all" aria-label="Sélectionner tous les albums" onchange="_toggleAllAuthorAlbums(this.checked)"></th>
                    <th class="volume-table-sortable" onclick="sortAuthorAlbums('title')"><div class="th-filterable-row"><span class="th-filterable-label">Série <span class="indispensable-sort-arrow" data-sort-field="title">↕</span></span><span class="th-filterable-filter" onclick="event.stopPropagation()"><span class="th-filterable-icon" onclick="this.nextElementSibling.focus()">${svgIcon('filter')}</span><input class="series-table-filter-input th-filterable-control" type="text" placeholder="Filtrer..." aria-label="Filtrer les séries" oninput="_syncFilterControlActive(this); filterAuthorAlbumsTable('title', this.value)"></span></div></th>
                    <th class="author-album-year-cell volume-table-sortable" onclick="sortAuthorAlbums('year')"><div class="th-filterable-row"><span class="th-filterable-label">Année <span class="indispensable-sort-arrow" data-sort-field="year">↕</span></span><span class="th-filterable-filter" onclick="event.stopPropagation()"><span class="th-filterable-icon" onclick="this.nextElementSibling.focus()">${svgIcon('filter')}</span><select class="series-table-filter-select th-filterable-control" aria-label="Filtrer par année" onchange="_syncFilterControlActive(this); filterAuthorAlbumsTable('year', this.value)">
                        <option value="">Toutes</option>
                        ${yearOptions.map(y => `<option value="${escapeHtml(y)}">${escapeHtml(y)}</option>`).join('')}
                    </select></span></div></th>
                    <th class="author-album-action-cell"><div class="th-filterable-row"><span class="th-filterable-label">Action</span><span class="th-filterable-filter" onclick="event.stopPropagation()"><span class="th-filterable-icon" onclick="this.nextElementSibling.focus()">${svgIcon('filter')}</span><select class="series-table-filter-select th-filterable-control" aria-label="Filtrer par présence en bibliothèque" onchange="_syncFilterControlActive(this); filterAuthorAlbumsTable('owned', this.value)">
                        <option value="">Tous</option>
                        <option value="1">En bibliothèque</option>
                        <option value="0">Pas en bibliothèque</option>
                    </select></span></div></th>
                </tr>
            </thead>
            <tbody>
                ${_authorAlbumsCache.map((a, i) => `
                    <tr class="series-table-row${a.already_in_library ? ' author-album-row-owned' : ''}">
                        <td class="volume-table-select-cell"><input type="checkbox" class="author-album-checkbox" data-index="${i}" aria-label="Sélectionner ${escapeHtml(a.title)}" onchange="_updateAuthorAlbumsBulkActionsBar()"${a.already_in_library ? ' disabled data-tooltip="Déjà dans votre bibliothèque"' : ''}></td>
                        <td><a class="author-album-link" href="${escapeHtml(a.bedetheque_url)}" data-cover-bdt-url="${escapeHtml(a.bedetheque_url)}" target="_blank" rel="noopener">${escapeHtml(a.title)}</a><a class="indispensable-source-link" href="${escapeHtml(a.bedetheque_url)}" target="_blank" rel="noopener" data-tooltip="Voir sur Bédéthèque">${svgIcon('external-link')}</a></td>
                        <td class="author-album-year-cell">${yearLabel(a)}</td>
                        <td class="author-album-action-cell" data-owned="${a.already_in_library ? '1' : '0'}">${a.already_in_library
                            ? (a.series_id ? enrichOpenHtml(a.series_id) : `<span class="indisp-status indisp-status-ok" data-tooltip="Déjà dans votre bibliothèque">${svgIcon('check')} En bibliothèque</span>`)
                            : enrichAddButtonHtml(`addAuthorAlbum(${i}, this)`)}</td>
                    </tr>
                `).join('')}
            </tbody>
        </table>
    `;
    initClearableSearchInputs(containerEl);
    _initAuthorAlbumsCoverPreview(containerEl);
}

// « si je met la souris sur le titre ca doit mettre le cover en tooltip » : même aperçu que
// Nouveautés (classe .nouveautes-cover-tip, endpoint /api/bedetheque/series-cover), lu une
// fois par série puis gardé pour la page.
const _authorAlbumsCoverCache = new Map();
function _authorAlbumsCover(url) {
    if (!_authorAlbumsCoverCache.has(url)) {
        _authorAlbumsCoverCache.set(url, fetch(`/api/bedetheque/series-cover?url=${encodeURIComponent(url)}`)
            .then(r => r.ok ? r.json() : null)
            .then(data => {
                // Bédéthèque en pause ou budget atteint : on réessaiera au prochain survol.
                if (!data || data.limited) _authorAlbumsCoverCache.delete(url);
                return data && data.cover ? data.cover : null;
            })
            .catch(() => { _authorAlbumsCoverCache.delete(url); return null; }));
    }
    return _authorAlbumsCoverCache.get(url);
}

function _initAuthorAlbumsCoverPreview(containerEl) {
    if (!containerEl || containerEl._coverPreview) return;
    containerEl._coverPreview = true;
    const tip = document.createElement('div');
    tip.className = 'nouveautes-cover-tip';
    tip.hidden = true;
    document.body.appendChild(tip);
    let current = null;
    containerEl.addEventListener('mouseover', async event => {
        const target = event.target.closest('[data-cover-bdt-url]');
        if (!target || target === current) return;
        current = target;
        const cover = await _authorAlbumsCover(target.dataset.coverBdtUrl);
        if (current !== target || !cover) return;
        tip.innerHTML = `<img src="${escapeHtml(cover)}" alt=""><span>${escapeHtml(target.textContent.trim())}</span>`;
        const rect = target.getBoundingClientRect();
        tip.style.left = `${Math.max(8, Math.min(window.innerWidth - 162, rect.right + 12))}px`;
        tip.style.top = `${Math.max(8, Math.min(window.innerHeight - 250, rect.top - 40))}px`;
        tip.hidden = false;
    });
    containerEl.addEventListener('mouseout', event => {
        const target = event.target.closest('[data-cover-bdt-url]');
        if (!target || target.contains(event.relatedTarget)) return;
        current = null;
        tip.hidden = true;
    });
    window.addEventListener('scroll', () => { current = null; tip.hidden = true; }, { passive: true });
}

const AUTHOR_ALBUMS_SORT_COLUMNS = { title: 1, year: 2 };
function sortAuthorAlbums(field) {
    const body = document.querySelector('#author-albums-table-container tbody');
    if (!body) return;
    const rows = [...body.querySelectorAll('tr')];
    const col = AUTHOR_ALBUMS_SORT_COLUMNS[field];
    const current = document.querySelector(`#author-albums-table-container .indispensable-sort-arrow[data-sort-field="${field}"]`)?.textContent;
    const dir = current === '↑' ? -1 : 1;
    rows.sort((a, b) => dir * a.cells[col].textContent.localeCompare(b.cells[col].textContent, 'fr', { numeric: true }));
    rows.forEach(r => body.appendChild(r));
    document.querySelectorAll('#author-albums-table-container .indispensable-sort-arrow').forEach(a => a.textContent = a.dataset.sortField === field ? (dir === 1 ? '↑' : '↓') : '↕');
}

// Filtre par colonne (Série/Année/Action) - même principe ET-combiné que
// filterMissingSeriesTable/filterVolumesTableRows: une ligne reste visible seulement si
// elle correspond à TOUS les filtres actifs à la fois.
function filterAuthorAlbumsTable(field, value) {
    if (field === 'title') window.authorAlbumsTitleFilter = String(value || '');
    else if (field === 'year') window.authorAlbumsYearFilter = String(value || '');
    else if (field === 'owned') window.authorAlbumsOwnedFilter = String(value || '');
    const needle = (window.authorAlbumsTitleFilter || '').trim().toLowerCase();
    const yearFilter = window.authorAlbumsYearFilter || '';
    const ownedFilter = window.authorAlbumsOwnedFilter || '';
    document.querySelectorAll('#author-albums-table-container .series-table-row').forEach(row => {
        const title = row.querySelector('.author-album-link')?.textContent?.toLowerCase() || '';
        const year = row.querySelector('.author-album-year-cell')?.textContent?.trim() || '';
        const owned = row.querySelector('.author-album-action-cell')?.dataset.owned || '';
        row.hidden = (!!needle && !title.includes(needle))
            || (!!yearFilter && year !== yearFilter)
            || (!!ownedFilter && owned !== ownedFilter);
    });
}

// « pourquoi on peut selectionner les entrees qui sont deja dans la bibliotheque » :
// les séries déjà en bibliothèque ont une case désactivée ; « Tout sélectionner » ne
// coche que les cases actives des lignes visibles (filtre en cours respecté).
function _toggleAllAuthorAlbums(checked) {
    document.querySelectorAll('.author-album-checkbox').forEach(cb => {
        const row = cb.closest('.author-album-row, .series-table-row');
        const hidden = row && (row.hidden || row.style.display === 'none');
        cb.checked = checked && !cb.disabled && !hidden;
    });
    if (!checked) document.querySelectorAll('#author-albums-modal-select-all, #author-albums-select-all').forEach(el => { el.checked = false; });
    _updateAuthorAlbumsBulkActionsBar();
}

// Met la ligne (modale ou tableau) dans l'état « En bibliothèque » après un ajout :
// case décochée et désactivée, bouton d'ajout retiré, lien vers la fiche.
function _markAuthorAlbumAdded(index, seriesId) {
    const album = _authorAlbumsCache[index];
    if (album) { album.already_in_library = true; album.series_id = seriesId; }
    document.querySelectorAll(`.author-album-checkbox[data-index="${index}"]`).forEach(cb => {
        cb.checked = false;
        cb.disabled = true;
        cb.dataset.tooltip = 'Déjà dans votre bibliothèque';
        const row = cb.closest('.author-album-row, .series-table-row');
        if (!row || row.classList.contains('author-album-row-owned')) return;
        row.classList.add('author-album-row-owned');
        const cell = row.querySelector('.author-album-action-cell');
        if (cell) { cell.dataset.owned = '1'; cell.innerHTML = enrichOpenHtml(seriesId, 'Ajoutée'); }
        const titleEl = row.querySelector('.overview-title');
        if (titleEl && album) titleEl.innerHTML = `<a href="/series/${seriesId}" class="author-album-title-link" onclick="event.stopPropagation()" data-tooltip="Ouvrir dans la bibliothèque">${escapeHtml(album.title)}</a>`;
        const tags = row.querySelector('.overview-tags');
        if (tags && !tags.querySelector('.author-album-owned-tag')) tags.insertAdjacentHTML('beforeend', `<span class="overview-tag author-album-owned-tag">${svgIcon('check')} En bibliothèque</span>`);
        row.querySelector('.series-add-btn')?.remove();
    });
    const remaining = _authorAlbumsCache.filter(a => !a.already_in_library).length;
    document.querySelectorAll('.author-albums-selectable-count').forEach(el => { el.textContent = remaining; });
    _updateAuthorAlbumsBulkActionsBar();
}

function _updateAuthorAlbumsBulkActionsBar() {
    const bar = document.getElementById('author-albums-bulk-actions-bar');
    if (!bar) return;
    const count = document.querySelectorAll('.author-album-checkbox:checked').length;
    if (count === 0) {
        bar.style.display = 'none';
        bar.innerHTML = '';
        return;
    }
    bar.style.display = 'flex';
    bar.innerHTML = `
        <span class="volume-bulk-actions-count">${count} ${pluralize(count, 'série')} ${pluralize(count, 'sélectionnée')}</span>
        <button class="btn-neutral-sm" onclick="_addSelectedAuthorAlbums(${_authorAlbumsSoleLibraryId ?? 'null'})">${svgIcon('plus')} Ajouter la sélection</button>
        <button class="btn-neutral-sm" onclick="_toggleAllAuthorAlbums(false)">Annuler la sélection</button>
    `;
}

// Séquentiel (pas Promise.all) - même raisonnement que le pattern d'action groupée déjà
// utilisé sur /verification et les tomes d'une fiche série (voir CLAUDE.md): l'ajout
// scrape chaque fiche Bédéthèque avec son propre délai anti-bot, les lancer en parallèle
// depuis le client ne serait pas plus rapide, juste plus de requêtes en vol à la fois.
// Colonne Action : « Ajouter » pour une série absente (une ligne), « Fiche » une fois ajoutée.
// « dans lire aussi il y a un dossier et un éclair, il faut que ce soit similaire » :
// mêmes actions que la modale Lire aussi - dossier si la série est en bibliothèque,
// éclair sinon (ajoute la série ; ses albums sont téléchargés si la recherche
// automatique est activée dans les réglages).
const _AUTHOR_PLUS_TOOLTIP = "Ajouter la série et ses albums (téléchargés si « Télécharger automatiquement à l'ajout » est activé)";
function _authorAlbumRowActionHtml(a, i) {
    if (a.already_in_library) return '';
    return `<button type="button" class="btn-icon-only series-add-btn" onclick="event.preventDefault(); event.stopPropagation(); addAuthorAlbumZap(${i}, this)" data-tooltip="${_AUTHOR_PLUS_TOOLTIP}">${svgIcon('book-plus')}</button>`;
}

async function addAuthorAlbumZap(index, button) {
    const album = _authorAlbumsCache[index];
    let libraryId = _authorAlbumsSoleLibraryId;
    if (!libraryId) {
        const select = document.getElementById('author-albums-library-select');
        libraryId = select ? parseInt(select.value, 10) : null;
    }
    if (!album || !libraryId || button.disabled) {
        if (!libraryId) showToast('author-albums-add', 'Bibliothèque requise.', { icon: 'triangle-alert', autoHideMs: 4000 });
        return;
    }
    button.disabled = true;
    const original = button.innerHTML;
    button.innerHTML = svgIcon('loader-circle', 'icon-spin');
    showToast('author-albums-add', `« ${album.title} » : ajout de la série…`, { icon: 'loader-circle' });
    try {
        const response = await fetch('/api/bedetheque/add-series', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url: album.bedetheque_url, library_id: libraryId })
        });
        const data = await response.json();
        if (!data.success) throw new Error(data.error || 'Ajout impossible');
        _markAuthorAlbumAdded(index, data.series_id);
        button.remove();
        const missing = (data.missing_volumes || []).length;
        const dl = data.already_exists ? ' (déjà dans la bibliothèque)'
            : data.auto_acquire_started ? ` ; téléchargement de ${missing} tome${missing > 1 ? 's' : ''} manquant${missing > 1 ? 's' : ''} lancé.`
            : " ; rien n'est téléchargé (option « Télécharger automatiquement à l'ajout » désactivée).";
        showToast('author-albums-add', `« ${album.title} » ajoutée${dl}`, { icon: 'check', autoHideMs: 6000, href: `/series/${data.series_id}` });
    } catch (e) {
        button.disabled = false;
        button.innerHTML = original;
        showToast('author-albums-add', `❌ ${e.message}`, { icon: 'triangle-alert', autoHideMs: 5000 });
    }
}

async function addAuthorAlbum(index, button) {
    const album = _authorAlbumsCache[index];
    let libraryId = _authorAlbumsSoleLibraryId;
    if (!libraryId) {
        const select = document.getElementById('author-albums-library-select');
        libraryId = select ? parseInt(select.value, 10) : null;
    }
    if (!album || !libraryId) {
        showToast('author-albums-add', 'Bibliothèque requise.', { icon: 'triangle-alert', autoHideMs: 4000 });
        return;
    }
    button.disabled = true;
    button.innerHTML = `${svgIcon('loader-circle', 'icon-spin')}<span>Ajout…</span>`;
    try {
        const response = await fetch('/api/bedetheque/add-series', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url: album.bedetheque_url, library_id: libraryId })
        });
        const data = await response.json();
        if (!data.success) throw new Error(data.error || 'Ajout impossible');
        _markAuthorAlbumAdded(index, data.series_id);
        showToast('author-albums-add', `« ${album.title} » ajoutée.`, { icon: 'check', autoHideMs: 4000, href: `/series/${data.series_id}` });
    } catch (e) {
        button.disabled = false;
        button.innerHTML = `${svgIcon('plus')}<span>Ajouter</span>`;
        showToast('author-albums-add', `❌ ${e.message}`, { icon: 'triangle-alert', autoHideMs: 5000 });
    }
}

async function _addSelectedAuthorAlbums(soleLibraryId) {
    const checkboxes = Array.from(document.querySelectorAll('.author-album-checkbox:checked:not(:disabled)'));
    if (checkboxes.length === 0) {
        showToast('author-albums-add', 'Sélectionnez au moins une série.', { icon: 'triangle-alert', autoHideMs: 4000 });
        return;
    }
    let libraryId = soleLibraryId;
    if (!libraryId) {
        const select = document.getElementById('author-albums-library-select');
        libraryId = select ? parseInt(select.value, 10) : null;
    }
    if (!libraryId) {
        showToast('author-albums-add', 'Bibliothèque requise.', { icon: 'triangle-alert', autoHideMs: 4000 });
        return;
    }

    showToast('author-albums-add', `Ajout de ${checkboxes.length} ${pluralize(checkboxes.length, 'série')}...`, { icon: 'loader-circle' });

    let failed = 0;
    const addedSeries = [];
    let autoStarted = false;
    // Barre d'actions masquée pendant l'ajout (évite un second clic qui relancerait la même sélection).
    const bar = document.getElementById('author-albums-bulk-actions-bar');
    if (bar) { bar.style.display = 'none'; bar.innerHTML = ''; }
    // « l'icone devrait s'animer » : chaque série sélectionnée affiche le spinner sur son
    // bouton d'ajout jusqu'à son tour (ajout séquentiel), puis passe « En bibliothèque »
    // en cas de succès ou retrouve son bouton en cas d'échec.
    const pendingButtons = new Map();
    for (const cb of checkboxes) {
        const btn = cb.closest('.author-album-row, .series-table-row')?.querySelector('.series-add-btn, .enrich-add');
        if (!btn) continue;
        pendingButtons.set(cb, { btn, html: btn.innerHTML });
        btn.disabled = true;
        btn.innerHTML = btn.classList.contains('enrich-add')
            ? `${svgIcon('loader-circle', 'icon-spin')}<span>Ajout…</span>`
            : svgIcon('loader-circle', 'icon-spin');
    }
    const restoreButton = cb => {
        const p = pendingButtons.get(cb);
        if (p) { p.btn.disabled = false; p.btn.innerHTML = p.html; }
    };
    for (const cb of checkboxes) {
        const index = parseInt(cb.dataset.index, 10);
        const album = _authorAlbumsCache[index];
        if (!album || album.already_in_library) continue;
        try {
            const response = await fetch('/api/bedetheque/add-series', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ url: album.bedetheque_url, library_id: libraryId })
            });
            const data = await response.json();
            if (data.success) {
                addedSeries.push({ id: data.series_id, title: album.title });
                if (data.auto_acquire_started) autoStarted = true;
                _markAuthorAlbumAdded(index, data.series_id);
            } else { failed++; restoreButton(cb); }
        } catch (e) {
            failed++;
            restoreButton(cb);
        }
    }
    const added = addedSeries.length;
    _toggleAllAuthorAlbums(false);
    showToast(
        'author-albums-add',
        `${added} ${pluralize(added, 'série')} ${pluralize(added, 'ajoutée')}${failed ? `, ${failed} ${pluralize(failed, 'échec')}` : ''}${added ? (autoStarted ? ' ; téléchargement des tomes manquants lancé.' : " ; rien n'est téléchargé (option « Télécharger automatiquement à l'ajout » désactivée).") : '.'}`,
        {
            icon: failed ? 'triangle-alert' : 'check',
            autoHideMs: 6000,
            href: added === 1 ? `/series/${addedSeries[0].id}` : undefined
        }
    );
}
