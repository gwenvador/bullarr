// ===== Onglet "Sorties BDGest" (bedetheque-enrich.html) =====
// Calendrier des sorties de https://www.bdgest.com/sorties_bd?vue=liste, par catégorie et par
// mois (blueprints/bdgest/routes.py, /api/bdgest/sorties). Plusieurs mois peuvent être cochés
// (un appel par mois, fusionnés). En-têtes comme les Indispensables : tri par date, filtres Album et Éditeur.
// Colonne "En bibliothèque" (série reconnue par titre) et bouton + pour l'ajouter
// (indispensableLibraryId / notifyIndispensable viennent de bedetheque-indispensables.js).
let sortiesCategorie = 'bd';
let sortiesItems = [];
let sortiesErrors = [];
let sortiesSortDesc = false;
let sortiesAlbumQuery = '';
let sortiesPublisherQuery = '';
let sortiesSelectedMonths = [''];   // '' = « Ces jours-ci »
const sortiesCache = {};
const SORTIES_MONTHS = ['janvier', 'février', 'mars', 'avril', 'mai', 'juin', 'juillet', 'août', 'septembre', 'octobre', 'novembre', 'décembre'];
// Même plage que le serveur (SORTIES_MONTHS_BACK / _AHEAD) : l'année écoulée et deux mois à venir.
const SORTIES_MONTHS_BACK = 12;
const SORTIES_MONTHS_AHEAD = 2;

function _sortiesMonthLabel(value) {
    if (!value) return 'Ces jours-ci';
    const [m, y] = value.split('/').map(Number);
    return `${SORTIES_MONTHS[m - 1]} ${y}`;
}

function populateSortiesMonths() {
    const panel = document.getElementById('sorties-months-panel');
    if (panel.childElementCount) return;
    const now = new Date();
    let html = `<label><input type="checkbox" value="" checked> Ces jours-ci</label><div class="sorties-months-sep"></div>`;
    let lastYear = null;
    for (let offset = SORTIES_MONTHS_AHEAD; offset >= -SORTIES_MONTHS_BACK; offset--) {
        const d = new Date(now.getFullYear(), now.getMonth() + offset, 1);
        if (d.getFullYear() !== lastYear) {
            lastYear = d.getFullYear();
            html += `<div class="sorties-months-year">${lastYear}</div>`;
        }
        const value = `${String(d.getMonth() + 1).padStart(2, '0')}/${d.getFullYear()}`;
        html += `<label><input type="checkbox" value="${value}"> ${SORTIES_MONTHS[d.getMonth()]}${offset === 0 ? ' (ce mois-ci)' : ''}</label>`;
    }
    panel.innerHTML = html;
    panel.addEventListener('change', event => {
        const box = event.target;
        if (box.type !== 'checkbox') return;
        // « Ces jours-ci » et des mois précis ne se mélangent pas.
        if (box.value === '' && box.checked) {
            panel.querySelectorAll('input[value]:not([value=""])').forEach(b => { b.checked = false; });
        } else if (box.value !== '' && box.checked) {
            panel.querySelector('input[value=""]').checked = false;
        }
        const checked = [...panel.querySelectorAll('input:checked')].map(b => b.value);
        if (!checked.length) panel.querySelector('input[value=""]').checked = true;
        sortiesSelectedMonths = checked.length ? checked : [''];
        _updateSortiesMonthsLabel();
        loadSorties();
    });
    // Fermer la liste au clic ailleurs.
    document.addEventListener('click', event => {
        const details = document.getElementById('sorties-months');
        if (details && details.open && !details.contains(event.target)) details.open = false;
    });
}

function _updateSortiesMonthsLabel() {
    const label = document.getElementById('sorties-months-label');
    const months = sortiesSelectedMonths;
    label.textContent = months.length === 1 ? _sortiesMonthLabel(months[0]) : `${months.length} mois`;
    label.title = months.map(_sortiesMonthLabel).join(', ');
}

function openSortiesTab() {
    populateSortiesMonths();
    // switchTab() retire la classe active de tous les .tab, sous-onglets compris.
    document.querySelectorAll('#sorties [data-categorie]').forEach(b => b.classList.toggle('active', b.dataset.categorie === sortiesCategorie));
    loadSorties();
}

function selectSortiesCategorie(categorie, button) {
    sortiesCategorie = categorie;
    document.querySelectorAll('#sorties .indispensable-category-tabs .tab').forEach(b => b.classList.toggle('active', b === button));
    loadSorties();
}

async function _fetchSortiesMonth(mois, force) {
    const key = `${sortiesCategorie}|${mois}`;
    if (!force && sortiesCache[key]) return sortiesCache[key];
    const url = `/api/bdgest/sorties?categorie=${encodeURIComponent(sortiesCategorie)}&mois=${encodeURIComponent(mois)}` + (force ? '&refresh=1' : '');
    const data = await (await fetch(url)).json();
    if (!data.success) throw Error(data.error);
    sortiesCache[key] = data.items || [];
    return sortiesCache[key];
}

let sortiesLoadToken = 0;

async function loadSorties(force = false) {
    const token = ++sortiesLoadToken;
    const box = document.getElementById('sortiesList');
    const months = [...sortiesSelectedMonths];
    box.innerHTML = '<div class="loading"><div class="spinner"></div></div>';
    const items = [];
    const errors = [];
    // Un mois après l'autre : BDGest n'aime pas les rafales.
    for (const mois of months) {
        try {
            items.push(...await _fetchSortiesMonth(mois, force));
        } catch (e) {
            errors.push(`${_sortiesMonthLabel(mois)} : ${e.message}`);
        }
        if (token !== sortiesLoadToken) return;
    }
    const seen = new Set();
    sortiesItems = items.filter(x => {
        const key = `${x.date}|${x.url}`;
        if (seen.has(key)) return false;
        seen.add(key);
        return true;
    });
    sortiesErrors = errors;
    renderSorties();
}

async function refreshSorties(button) {
    const original = button ? button.innerHTML : null;
    if (button) { button.disabled = true; button.innerHTML = svgIcon('loader-circle', 'icon-spin'); }
    await loadSorties(true);
    if (button) { button.disabled = false; button.innerHTML = original; }
}

function _sortiesDateLabel(iso) {
    const [y, m, d] = iso.split('-').map(Number);
    const sameYear = y === new Date().getFullYear();
    return new Date(y, m - 1, d).toLocaleDateString('fr-FR', sameYear
        ? { weekday: 'short', day: 'numeric', month: 'short' }
        : { day: 'numeric', month: 'short', year: 'numeric' });
}

function _sortiesNorm(text) {
    return (text || '').normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase();
}

function filterSorties() {
    const ownedFilter = window.sortiesOwnedFilter || '';
    const albumWords = _sortiesNorm(sortiesAlbumQuery).split(/\s+/).filter(Boolean);
    const publisherWords = _sortiesNorm(sortiesPublisherQuery).split(/\s+/).filter(Boolean);
    let visible = 0;
    document.querySelectorAll('#sortiesList tbody tr').forEach(row => {
        const owned = row.querySelector('.indispensable-owned')?.dataset.owned || '';
        const album = row.dataset.search || '';
        const publisher = row.dataset.publisher || '';
        row.hidden = (!!ownedFilter && owned !== ownedFilter)
            || albumWords.some(w => !album.includes(w))
            || publisherWords.some(w => !publisher.includes(w));
        if (!row.hidden) visible += 1;
    });
    const empty = document.getElementById('sorties-no-match');
    if (empty) empty.hidden = visible > 0;
}

function toggleSortiesSort() {
    sortiesSortDesc = !sortiesSortDesc;
    renderSorties();
}

function renderSorties() {
    const box = document.getElementById('sortiesList');
    const errorsHtml = sortiesErrors.map(e => `<p class="help-text sorties-month-error">Erreur : ${escapeHtml(e)}</p>`).join('');
    if (sortiesItems.length === 0) {
        box.innerHTML = errorsHtml + (sortiesErrors.length && sortiesErrors.length === sortiesSelectedMonths.length ? ''
            : '<p class="help-text">Aucune sortie annoncée pour cette période.</p>');
        return;
    }
    const ownedFilter = window.sortiesOwnedFilter || '';
    const order = sortiesItems.map((x, i) => i).sort((a, b) => {
        const cmp = sortiesItems[a].date.localeCompare(sortiesItems[b].date) || a - b;
        return sortiesSortDesc ? -cmp : cmp;
    });
    box.innerHTML = `
        ${errorsHtml}
        ${enrichSummaryHtml(sortiesItems, x => x.already_owned, ownedFilter, 'sorties de séries possédées')}
        <table class="series-table series-table-compact series-table-with-covers enrich-table sorties-table">
            <thead>
                <tr>
                    <th class="volume-table-sortable" onclick="toggleSortiesSort()"><div class="th-filterable-row"><span class="th-filterable-label">Date <span class="indispensable-sort-arrow active">${sortiesSortDesc ? '↓' : '↑'}</span></span></div></th>
                    <th></th>
                    <th><div class="th-filterable-row"><span class="th-filterable-label">Album</span><span class="th-filterable-filter" onclick="event.stopPropagation()"><span class="th-filterable-icon" onclick="this.nextElementSibling.focus()">${svgIcon('filter')}</span><input class="series-table-filter-input th-filterable-control sorties-filter-wide${sortiesAlbumQuery ? ' active' : ''}" type="text" value="${escapeHtml(sortiesAlbumQuery)}" placeholder="Filtrer..." aria-label="Filtrer les albums" oninput="_syncFilterControlActive(this); sortiesAlbumQuery=this.value; filterSorties()"></span></div></th>
                    <th><div class="th-filterable-row"><span class="th-filterable-label">Éditeur</span><span class="th-filterable-filter" onclick="event.stopPropagation()"><span class="th-filterable-icon" onclick="this.nextElementSibling.focus()">${svgIcon('filter')}</span><input class="series-table-filter-input th-filterable-control sorties-filter-wide${sortiesPublisherQuery ? ' active' : ''}" type="text" value="${escapeHtml(sortiesPublisherQuery)}" placeholder="Filtrer..." aria-label="Filtrer par éditeur" oninput="_syncFilterControlActive(this); sortiesPublisherQuery=this.value; filterSorties()"></span></div></th>
                    <th><div class="th-filterable-row"><span class="th-filterable-label">En bibliothèque</span><span class="th-filterable-filter" onclick="event.stopPropagation()"><span class="th-filterable-icon" onclick="this.nextElementSibling.focus()">${svgIcon('filter')}</span><select class="series-table-filter-select th-filterable-control" aria-label="Filtrer par présence en bibliothèque" onchange="_syncFilterControlActive(this); window.sortiesOwnedFilter=this.value; filterSorties()">
                        <option value="">Tous</option>
                        <option value="1"${ownedFilter === '1' ? ' selected' : ''}>Oui</option>
                        <option value="0"${ownedFilter === '0' ? ' selected' : ''}>Non</option>
                    </select></span></div></th>
                    <th class="indispensable-action-head">Action</th>
                </tr>
            </thead>
            <tbody>
                ${order.map(i => {
                    const x = sortiesItems[i];
                    const titleHtml = (x.already_owned && x.series_id)
                        ? `<a class="indispensable-series-link" href="/series/${x.series_id}">${escapeHtml(x.title)}</a><a class="indispensable-source-link" href="${escapeHtml(x.url)}" target="_blank" rel="noopener" data-tooltip="Voir sur Bédéthèque">${svgIcon('external-link')}</a>`
                        : `<a class="indispensable-series-link" href="${escapeHtml(x.url)}" target="_blank" rel="noopener">${escapeHtml(x.title)}</a>`;
                    const detail = [x.volume_label, x.subtitle].filter(Boolean).join(' · ');
                    const actionHtml = x.already_owned ? enrichOpenHtml(x.series_id) : enrichAddButtonHtml(`addSortieSeries(${i}, this)`);
                    const search = _sortiesNorm([x.title, x.volume_label, x.subtitle, x.authors].filter(Boolean).join(' '));
                    return `<tr class="series-table-row${x.already_owned ? '' : ' indispensable-row-missing'}" data-search="${escapeHtml(search)}" data-publisher="${escapeHtml(_sortiesNorm(x.publisher))}">
                        <td class="theme-note-cell enrich-date-cell" data-sort="${escapeHtml(x.date)}"><span class="enrich-date">${escapeHtml(_sortiesDateLabel(x.date))}</span></td>
                        <td class="theme-cover-cell">${x.cover ? `<img src="${escapeHtml(x.cover)}" alt="" loading="lazy" class="theme-cover-thumb" onclick="openCoverModal('${escapeForAttribute(x.cover)}', '${escapeForAttribute(x.title)}')" style="cursor:pointer;">` : ''}</td>
                        <td>${titleHtml}${detail ? `<div class="enrich-sub">${escapeHtml(detail)}</div>` : ''}${x.authors ? `<p class="theme-summary">${escapeHtml(x.authors)}</p>` : ''}</td>
                        <td>${escapeHtml(x.publisher || '-')}</td>
                        <td class="indispensable-owned" data-owned="${x.already_owned ? '1' : '0'}">${enrichStatusHtml(x.already_owned)}</td>
                        <td class="pantheon-action">${actionHtml}</td>
                    </tr>`;
                }).join('')}
            </tbody>
        </table>
        <p class="help-text" id="sorties-no-match" hidden>Aucune sortie ne correspond à la recherche.</p>
    `;
    filterSorties();
}

async function addSortieSeries(index, button) {
    const libraryId = indispensableLibraryId;
    const x = sortiesItems[index];
    if (!libraryId) { notifyIndispensable('Choisis une bibliothèque.', 'error'); return; }
    if (!x || !button) return;
    const original = button.innerHTML;
    button.disabled = true;
    button.innerHTML = svgIcon('loader-circle', 'icon-spin');
    notifyIndispensable(`${x.title} : ajout en cours…`, 'info');
    try {
        const r = await fetch('/api/bedetheque/add-series', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ url: x.url, library_id: libraryId }) });
        const d = await r.json();
        if (!r.ok || !d.success) throw Error(d.error || 'Échec');
        // Toutes les sorties de la même série passent en "possédée".
        sortiesItems.forEach(item => {
            if (item.title === x.title) { item.already_owned = true; item.series_id = d.series_id || item.series_id; }
        });
        renderSorties();
        notifyIndispensable(d.already_exists ? `La série « ${x.title} » est déjà présente dans la bibliothèque.` : `La série « ${x.title} » a été ajoutée à la bibliothèque.`, 'success');
    } catch (e) {
        button.disabled = false;
        button.innerHTML = original;
        notifyIndispensable(`${x.title} : ${e.message}`, 'error');
    }
}
