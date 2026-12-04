"""Demandes de BD (page /demandes des lecteurs, section « Demandes » de /validation).

Un lecteur cherche une série sur Bédéthèque et la demande. Par défaut la demande attend
la décision d'un administrateur dans la page Validation (notification « Demande de BD ») ;
avec « Valider automatiquement les demandes » (Configuration → Login → Utilisateurs et
rôles), elle est ajoutée tout de suite. Une série validée entre dans la bibliothèque
choisie au moment de la demande (la bibliothèque par défaut si le lecteur y a accès,
sinon la première qui lui est permise) et la recherche automatique des tomes est lancée,
comme un ajout fait par un administrateur.

Statuts : pending (à valider), adding (validée, ajout Bédéthèque en cours en arrière-plan),
added, already (déjà dans la bibliothèque), error, rejected (refusée, motif dans error),
cancelled (annulée par le lecteur).

Demande d'un tome : POST /api/requests {series_id, volume_id} pour un tome manquant (ligne
sans fichier) d'une série déjà dans la bibliothèque. volume_id / volume_label sont alors
renseignés. Validée, elle lance la recherche automatique de ce tome (comme « Rechercher »
sur la fiche) et passe à « searching » ; elle s'affiche « added » une fois le fichier arrivé.

La validation rend la main tout de suite : la lecture de la fiche Bédéthèque (plusieurs
secondes, parfois plus d'une minute) se fait dans un fil à part. En cas d'échec la demande
revient « à valider » avec le message d'erreur, l'administrateur peut réessayer."""
import json
import re
import sqlite3
import threading
import unicodedata

from flask import current_app, jsonify, redirect, render_template, request, session

from blueprints.auth.activity import log_activity
from blueprints.auth.roles import current_user_key, is_reader
from . import library_bp

STATUS_PENDING = 'pending'
STATUS_ADDING = 'adding'
STATUS_SEARCHING = 'searching'
MAX_PENDING_PER_USER = 30
BEDETHEQUE_PREFIX = 'https://www.bedetheque.com/'


def _connect():
    conn = sqlite3.connect(current_app.config['DATABASE'], timeout=60.0)
    conn.row_factory = sqlite3.Row
    return conn


def _owned(total, missing_json):
    if not total:
        return 0
    try:
        missing = json.loads(missing_json or '[]')
    except (TypeError, ValueError):
        missing = []
    return max(total - len(missing), 0)


def _target_library(conn):
    """Bibliothèque par défaut si le compte y a accès, sinon la première qui lui est permise."""
    from blueprints.auth.roles import library_visible
    for row in conn.execute('SELECT id, name FROM libraries ORDER BY COALESCE(is_default, 0) DESC, name'):
        if library_visible(row['id']):
            return row
    return None


def auto_approve_enabled():
    from blueprints.auth.config_store import load_oidc_config
    return bool(load_oidc_config().get('auto_approve_requests'))


def pending_requests_count():
    conn = _connect()
    try:
        return conn.execute('SELECT COUNT(*) FROM book_requests WHERE status = ?', (STATUS_PENDING,)).fetchone()[0]
    finally:
        conn.close()


def _add_series(url, library_id):
    """Ajoute la série comme le bouton « Ajouter » de Bédéthèque. -> (status, series_id, title, error)"""
    from blueprints.bedetheque.routes import add_series_from_bedetheque
    payload = {'url': url, 'library_id': library_id, 'force_auto_acquire': True}
    with current_app.test_request_context(json=payload):
        response = add_series_from_bedetheque()
    if isinstance(response, tuple):
        response = response[0]
    result = response.get_json() or {}
    if result.get('success'):
        return ('already' if result.get('already_exists') else 'added'), result.get('series_id'), result.get('title'), None
    return 'error', None, None, result.get('error') or 'Erreur inconnue'


def _in_background(fn, *args):
    """Lance fn dans un fil avec le contexte de l'application (en ligne pendant les tests)."""
    app = current_app._get_current_object()

    def run():
        with app.app_context():
            try:
                fn(*args)
            except Exception:  # pragma: no cover - le fil ne doit jamais tuer le serveur
                app.logger.exception('Ajout de série demandée')

    if app.config.get('TESTING'):
        run()
    else:
        threading.Thread(target=run, daemon=True, name='book-request-add').start()


def _finish_adding(url, library_id, library_name, actor_key, actor_name, requester_key, requester_name, label):
    """Ajoute la série puis met à jour toutes les demandes « adding » de cette fiche."""
    status, series_id, title, error = _add_series(url, library_id)
    conn = _connect()
    try:
        if status == 'error':
            conn.execute('UPDATE book_requests SET status = ?, error = ?, decided_at = NULL, decided_by = NULL '
                         'WHERE bedetheque_url = ? AND status = ? AND volume_id IS NULL',
                         (STATUS_PENDING, f"Échec de l'ajout : {error}", url, STATUS_ADDING))
        else:
            conn.execute('UPDATE book_requests SET status = ?, series_id = ?, error = NULL, title = COALESCE(?, title) '
                         'WHERE bedetheque_url = ? AND status = ? AND volume_id IS NULL',
                         (status, series_id, title, url, STATUS_ADDING))
        conn.commit()
    finally:
        conn.close()
    detail = error if status == 'error' else f"Demandée par {requester_name or '?'} · {library_name}"
    log_activity('request_approved', target_key=requester_key, target_name=title or label, series_id=series_id,
                 detail=detail, success=status != 'error', actor_key=actor_key, actor_name=actor_name)


def _cover_url(row):
    path = row['local_cover_path'] or row['bedetheque_cover_path'] or row['komga_cover_path']
    return f'/{path}' if path else None


_COVER_COLUMNS = 's.local_cover_path, s.bedetheque_cover_path, s.komga_cover_path'


def _session_user():
    from blueprints.auth.roles import request_user
    user = request_user() or {}
    return current_user_key(), user.get('name') or user.get('email')


def _notify_pending(user_name, title, url):
    try:
        from notifications import send_notification
        send_notification(f"{user_name or 'Un lecteur'} demande « {title or url} ».\n"
                          "À valider dans la page Validation.",
                          kind='book_request', title='Demande de BD', icon='📮', tags=['books'])
    except Exception as exc:  # pragma: no cover - notification non bloquante
        print(f"Notification demande de BD : {exc}")


@library_bp.route('/demandes')
def requests_page():
    # Les administrateurs traitent les demandes dans Validation (pas de page à part).
    if not is_reader():
        return redirect('/validation#demandes')
    return render_template('requests.html')


def _request_dict(row):
    status = row['status']
    # Tome demandé puis recherché : « ajouté » dès que son fichier est là.
    if row['volume_id'] and status == STATUS_SEARCHING and row['volume_filepath']:
        status = 'added'
    return {
        'kind': 'volume' if row['volume_id'] else 'series',
        'volume_id': row['volume_id'], 'volume_label': row['volume_label'],
        'id': row['id'], 'user_name': row['user_name'], 'url': row['bedetheque_url'],
        'title': row['series_title'] or row['title'],
        'series_id': row['series_id'] if row['series_title'] else None,
        'status': status, 'error': row['error'], 'created_at': row['created_at'],
        'decided_at': row['decided_at'], 'decided_by': row['decided_by'],
        'library_id': row['library_id'], 'library_name': row['library_name'],
        # Même compte que la fiche série : tomes attendus moins tomes manquants.
        'owned': _owned(row['total'], row['missing_json']), 'total': row['total'],
        'cover_url': _cover_url(row) if row['series_title'] else None,
    }


_LIST_SQL = ('SELECT r.*, s.title AS series_title, s.total_volumes AS total, s.missing_volumes AS missing_json, '
             f'{_COVER_COLUMNS}, '
             'l.name AS library_name, v.filepath AS volume_filepath '
             'FROM book_requests r LEFT JOIN series s ON s.id = r.series_id '
             'LEFT JOIN libraries l ON l.id = r.library_id '
             'LEFT JOIN volumes v ON v.id = r.volume_id ')


@library_bp.route('/api/requests', methods=['GET'])
def list_requests():
    status = (request.args.get('status') or '').strip()
    clauses, params = [], []
    if is_reader():
        clauses.append('r.user_key = ?')
        params.append(current_user_key())
    if status:
        clauses.append('r.status = ?')
        params.append(status)
    where = ('WHERE ' + ' AND '.join(clauses) + ' ') if clauses else ''
    conn = _connect()
    try:
        rows = conn.execute(_LIST_SQL + where + 'ORDER BY r.created_at DESC, r.id DESC LIMIT 300', params).fetchall()
    finally:
        conn.close()
    return jsonify({'success': True, 'mine_only': is_reader(), 'auto_approve': auto_approve_enabled(),
                    'requests': [_request_dict(row) for row in rows]})


@library_bp.route('/api/requests/lookup', methods=['POST'])
def lookup_requests():
    """État de résultats Bédéthèque pour ce compte : déjà dans la bibliothèque, déjà demandé."""
    data = request.get_json(silent=True) or {}
    urls = [u for u in (data.get('urls') or []) if isinstance(u, str) and u.startswith(BEDETHEQUE_PREFIX)][:60]
    if not urls:
        return jsonify({'success': True, 'items': {}})
    marks = ','.join('?' * len(urls))
    items = {}
    conn = _connect()
    try:
        for row in conn.execute(f'SELECT s.id, s.bedetheque_url, s.total_volumes, s.missing_volumes, {_COVER_COLUMNS} '
                                f'FROM series s WHERE s.bedetheque_url IN ({marks})', urls):
            items[row['bedetheque_url']] = {'state': 'library', 'series_id': row['id'], 'cover_url': _cover_url(row),
                                            'owned': _owned(row['total_volumes'], row['missing_volumes']),
                                            'total': row['total_volumes']}
        for row in conn.execute(f'SELECT bedetheque_url, status FROM book_requests WHERE user_key = ? AND volume_id IS NULL '
                                f"AND status IN ('pending', 'adding', 'rejected') AND bedetheque_url IN ({marks}) "
                                f'ORDER BY id', (current_user_key(), *urls)):
            if items.get(row['bedetheque_url'], {}).get('state') != 'library':
                items[row['bedetheque_url']] = {'state': 'pending' if row['status'] == STATUS_ADDING else row['status']}
    finally:
        conn.close()
    return jsonify({'success': True, 'items': items})


_SERIE_ID = re.compile(r'/serie-(\d+)-')
_ALBUM_NUMBER = re.compile(r'^(\d+)\s*\.\s+(.*)$')


def _norm_album(text):
    text = unicodedata.normalize('NFKD', text or '').encode('ascii', 'ignore').decode().lower()
    return re.sub(r'[^a-z0-9]+', '', text)


def _clean_url(url):
    return (url or '').split('#')[0].split('?')[0].strip()


@library_bp.route('/api/requests/albums', methods=['POST'])
def lookup_albums():
    """Extension Bédéthèque : état d'une série et de ses albums affichés sur la page.

    Corps : {series_url, albums: [{url, name}]} (name = libellé Bédéthèque, « 3. Titre »,
    « BO1. Best of : Daddy cool »). Réponse : la série (dans la bibliothèque ou demandée) et,
    pour chaque album reconnu, son tome Bullarr : possédé, manquant, déjà demandé."""
    data = request.get_json(silent=True) or {}
    series_url = _clean_url(data.get('series_url'))
    if not series_url.startswith(BEDETHEQUE_PREFIX) or not _SERIE_ID.search(series_url):
        return jsonify({'success': False, 'error': 'Fiche série Bédéthèque attendue'}), 400
    albums = [a for a in (data.get('albums') or []) if isinstance(a, dict)][:400]
    return jsonify(_albums_state(series_url, albums))


@library_bp.route('/api/requests/album', methods=['POST'])
def request_album():
    """Extension Bédéthèque : « Ajouter à Bullarr » sur un album d'une série déjà présente.
    Corps : {series_url, url, name}. Si la fiche Bullarr ne connaît pas encore l'album
    (nouveauté), la liste des albums est relue sur Bédéthèque (« Recharger les albums ») ;
    l'album devient un tome manquant, puis il est demandé comme POST /api/requests
    {series_id, volume_id} (recherche lancée tout de suite pour un admin)."""
    data = request.get_json(silent=True) or {}
    series_url = _clean_url(data.get('series_url'))
    album = {'url': _clean_url(data.get('url')), 'name': str(data.get('name') or '')[:300]}
    if not series_url.startswith(BEDETHEQUE_PREFIX) or not _SERIE_ID.search(series_url) \
            or not album['url'].startswith(BEDETHEQUE_PREFIX):
        return jsonify({'success': False, 'error': 'Album Bédéthèque attendu'}), 400
    state = _albums_state(series_url, [album])
    if state['series']['state'] != 'library':
        return jsonify({'success': False, 'error': 'Série absente de Bullarr : ajoutez d’abord la série'}), 404
    info = state['albums'].get(album['url'])
    if info is None:
        from blueprints.bedetheque.routes import reload_series_albums
        payload, status = reload_series_albums(state['series']['series_id'])
        if status >= 400:
            return jsonify({'success': False, 'error': payload.get('error') or 'Relecture Bédéthèque impossible'}), status
        info = _albums_state(series_url, [album])['albums'].get(album['url'])
    if info is None:
        return jsonify({'success': False, 'error': 'Album introuvable dans la fiche Bédéthèque de la série'}), 404
    return _create_volume_request({'series_id': state['series']['series_id'], 'volume_id': info['volume_id']})


def _albums_state(series_url, albums):
    from blueprints.auth.roles import library_visible
    match = _SERIE_ID.search(series_url)
    key = current_user_key()
    result = {'success': True, 'can_add': (not is_reader()) or auto_approve_enabled(), 'reader': is_reader(),
              'series': None, 'albums': {}}
    conn = _connect()
    try:
        series = None
        for row in conn.execute('SELECT id, title, library_id, total_volumes, missing_volumes, bedetheque_url '
                                'FROM series WHERE bedetheque_url LIKE ? ORDER BY id',
                                (f'%/serie-{match.group(1)}-%',)):
            if _SERIE_ID.search(row['bedetheque_url'] or '') and \
                    _SERIE_ID.search(row['bedetheque_url']).group(1) == match.group(1) and library_visible(row['library_id']):
                series = row
                break
        if series is None:
            pending = conn.execute(
                "SELECT status FROM book_requests WHERE user_key IS ? AND volume_id IS NULL AND bedetheque_url LIKE ? "
                "AND status IN ('pending', 'adding', 'rejected') ORDER BY id DESC LIMIT 1",
                (key, f'%/serie-{match.group(1)}-%')).fetchone()
            result['series'] = {'state': ('pending' if pending['status'] == STATUS_ADDING else pending['status'])
                                if pending else 'absent'}
            return result
        result['series'] = {'state': 'library', 'series_id': series['id'], 'title': series['title'],
                            'owned': _owned(series['total_volumes'], series['missing_volumes']),
                            'total': series['total_volumes']}
        volumes = conn.execute(
            'SELECT id, filepath, volume_number, is_integral, integral_number, is_hs, hs_number, is_episode, '
            'episode_number, is_special, special_label, is_bis, bis_suffix, comicinfo FROM volumes WHERE series_id = ?',
            (series['id'],)).fetchall()
        requested = {row['volume_id']: row['status'] for row in conn.execute(
            'SELECT volume_id, status FROM book_requests WHERE user_key IS ? AND series_id = ? AND volume_id IS NOT NULL '
            'AND status IN (?, ?)', (key, series['id'], STATUS_PENDING, STATUS_SEARCHING))}
    finally:
        conn.close()

    by_url, by_title, by_number = {}, {}, {}
    for vol in volumes:
        try:
            info = json.loads(vol['comicinfo'] or '{}') or {}
        except (TypeError, ValueError):
            info = {}
        web = _clean_url(info.get('web'))
        if '/BD-' in web:
            by_url.setdefault(web, vol)
        title = _norm_album(info.get('title'))
        if title:
            by_title.setdefault(title, []).append(vol)
        if vol['volume_number'] is not None and not (vol['is_integral'] or vol['is_hs'] or vol['is_episode']
                                                     or vol['is_special'] or vol['is_bis']):
            by_number.setdefault(float(vol['volume_number']), []).append(vol)

    for album in albums:
        url = _clean_url(album.get('url'))
        if not url.startswith(BEDETHEQUE_PREFIX):
            continue
        name = re.sub(r'\s+', ' ', str(album.get('name') or '')).strip()
        number_match = _ALBUM_NUMBER.match(name)
        vol = by_url.get(url)
        if vol is None and name:
            keys = {_norm_album(name)} | ({_norm_album(number_match.group(2))} if number_match else set())
            found = [v for k in keys if k for v in by_title.get(k, [])]
            if number_match:
                # « 3. Titre » : le titre seul est souvent commun (« Intégrale »), le numéro départage.
                numbered = [v for v in found if v['volume_number'] is not None
                            and float(v['volume_number']) == float(number_match.group(1))]
                found = numbered or found
            unique = {v['id']: v for v in found}
            if len(unique) == 1:
                vol = next(iter(unique.values()))
        if vol is None and number_match:
            same = by_number.get(float(number_match.group(1)), [])
            if len(same) == 1:
                vol = same[0]
        if vol is None:
            continue
        result['albums'][url] = {'volume_id': vol['id'], 'label': _volume_label(vol), 'owned': bool(vol['filepath']),
                                 'requested': requested.get(vol['id'])}
    return result


def _volume_label(vol):
    if vol['is_integral']:
        label = f"Intégrale {vol['integral_number'] or ''}".strip()
    elif vol['is_hs']:
        label = f"HS {vol['hs_number'] or ''}".strip()
    elif vol['is_episode']:
        label = f"Épisode {vol['episode_number'] or ''}".strip()
    elif vol['is_special'] and vol['special_label']:
        label = vol['special_label']
    elif vol['volume_number'] is not None:
        number = vol['volume_number']
        number = int(number) if float(number).is_integer() else number
        label = f"Tome {number}" + (f" {vol['bis_suffix']}" if vol['is_bis'] and vol['bis_suffix'] else '')
    else:
        label = 'One-shot'
    return label


_VOLUME_SQL = ('SELECT v.id, v.series_id, v.filepath, v.volume_number, v.is_integral, v.integral_number, v.is_hs, '
               'v.hs_number, v.is_episode, v.episode_number, v.is_special, v.special_label, v.is_bis, v.bis_suffix, '
               's.title AS series_title, s.bedetheque_url, s.library_id, s.is_oneshot '
               'FROM volumes v JOIN series s ON s.id = v.series_id WHERE v.id = ?')


def _start_volume_search(vol):
    """Recherche automatique de ce seul tome, comme « Rechercher » sur la fiche série."""
    from blueprints.bedetheque.routes import run_auto_acquire_now
    payload = {'series_id': vol['series_id']}
    if vol['is_integral']:
        payload.update(volume_number=vol['integral_number'], is_integral=True)
    elif vol['is_hs']:
        payload.update(volume_number=vol['hs_number'], is_hs=True)
    elif vol['is_episode']:
        payload.update(volume_number=vol['episode_number'], is_episode=True)
    elif vol['volume_number'] is not None:
        payload['volume_number'] = vol['volume_number']
    else:
        payload['oneshot'] = True
    with current_app.test_request_context(json=payload):
        response = run_auto_acquire_now()
    if isinstance(response, tuple):
        response = response[0]
    result = response.get_json() or {}
    return bool(result.get('success')), result.get('error')


def _create_volume_request(data):
    from blueprints.auth.roles import library_visible
    try:
        volume_id = int(data.get('volume_id'))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'volume_id invalide'}), 400
    key, name = _session_user()
    conn = _connect()
    try:
        vol = conn.execute(_VOLUME_SQL, (volume_id,)).fetchone()
        if vol is None or (data.get('series_id') and str(vol['series_id']) != str(data.get('series_id'))) \
                or not library_visible(vol['library_id']):
            return jsonify({'success': False, 'error': 'Tome introuvable'}), 404
        label = _volume_label(vol)
        base = {'success': True, 'series_id': vol['series_id'], 'volume_id': volume_id, 'volume_label': label,
                'title': vol['series_title']}
        if vol['filepath']:
            return jsonify({**base, 'status': 'already'})
        duplicate = conn.execute('SELECT id, status FROM book_requests WHERE volume_id = ? AND user_key IS ? '
                                 'AND status IN (?, ?)', (volume_id, key, STATUS_PENDING, STATUS_SEARCHING)).fetchone()
        if duplicate:
            return jsonify({**base, 'status': duplicate['status'], 'id': duplicate['id'], 'duplicate': True})
        pending_mine = conn.execute('SELECT COUNT(*) FROM book_requests WHERE user_key IS ? AND status = ?',
                                    (key, STATUS_PENDING)).fetchone()[0]
    finally:
        conn.close()

    immediate = (not is_reader()) or auto_approve_enabled()
    if not immediate and pending_mine >= MAX_PENDING_PER_USER:
        return jsonify({'success': False, 'error': 'Trop de demandes en attente : patientez qu’elles soient traitées'}), 429
    status, error = STATUS_PENDING, None
    if immediate:
        ok, error = _start_volume_search(vol)
        status = STATUS_SEARCHING if ok else STATUS_PENDING
        error = None if ok else f"Échec de la recherche : {error or 'erreur inconnue'}"
    conn = _connect()
    try:
        cursor = conn.execute(
            'INSERT INTO book_requests (user_key, user_name, bedetheque_url, title, series_id, status, error, library_id, '
            'volume_id, volume_label, decided_at, decided_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '
            "CASE WHEN ? = 'pending' THEN NULL ELSE CURRENT_TIMESTAMP END, ?)",
            (key, name, vol['bedetheque_url'] or '', vol['series_title'], vol['series_id'], status, error,
             vol['library_id'], volume_id, label, status,
             None if status == STATUS_PENDING else ('auto' if is_reader() else name)))
        request_id = cursor.lastrowid
        conn.commit()
    finally:
        conn.close()
    full_title = f"{vol['series_title']} — {label}"
    log_activity('request_created', target_name=full_title, series_id=vol['series_id'],
                 detail='Recherche du tome lancée' if status == STATUS_SEARCHING else 'En attente de validation')
    if status == STATUS_PENDING and not error:
        _notify_pending(name, full_title, vol['bedetheque_url'])
    return jsonify({**base, 'status': status, 'id': request_id, 'error': error})


@library_bp.route('/api/requests', methods=['POST'])
def create_request():
    data = request.get_json(silent=True) or {}
    if data.get('volume_id') is not None:
        return _create_volume_request(data)
    url = (data.get('url') or '').strip()
    title = (data.get('title') or '').strip()[:300] or None
    if not url.startswith(BEDETHEQUE_PREFIX):
        return jsonify({'success': False, 'error': 'Choisissez une série Bédéthèque'}), 400
    key, name = _session_user()

    conn = _connect()
    try:
        existing = conn.execute('SELECT id, title FROM series WHERE bedetheque_url = ? LIMIT 1', (url,)).fetchone()
        library = _target_library(conn)
        duplicate = conn.execute('SELECT id FROM book_requests WHERE bedetheque_url = ? AND user_key IS ? AND status = ? '
                                 'AND volume_id IS NULL',
                                 (url, key, STATUS_PENDING)).fetchone()
        pending_mine = conn.execute('SELECT COUNT(*) FROM book_requests WHERE user_key IS ? AND status = ?',
                                    (key, STATUS_PENDING)).fetchone()[0]
    finally:
        conn.close()
    if library is None:
        return jsonify({'success': False, 'error': 'Aucune bibliothèque'}), 400
    if duplicate and not existing:
        return jsonify({'success': True, 'status': STATUS_PENDING, 'id': duplicate['id'], 'title': title,
                        'duplicate': True})

    immediate = (not is_reader()) or auto_approve_enabled()
    if existing:
        status, series_id, error, title = 'already', existing['id'], None, existing['title']
    elif immediate:
        status, series_id, error = STATUS_ADDING, None, None
    else:
        if pending_mine >= MAX_PENDING_PER_USER:
            return jsonify({'success': False, 'error': 'Trop de demandes en attente : patientez qu’elles soient traitées'}), 429
        status, series_id, error = STATUS_PENDING, None, None

    conn = _connect()
    try:
        cursor = conn.execute(
            'INSERT INTO book_requests (user_key, user_name, bedetheque_url, title, series_id, status, error, library_id, '
            'decided_at, decided_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '
            "CASE WHEN ? = 'pending' THEN NULL ELSE CURRENT_TIMESTAMP END, ?)",
            (key, name, url, title, series_id, status, error, library['id'], status,
             None if status == STATUS_PENDING else ('auto' if is_reader() else name)))
        request_id = cursor.lastrowid
        conn.commit()
    finally:
        conn.close()

    detail = {'pending': 'En attente de validation', 'adding': f"Ajout dans {library['name']}",
              'already': 'Déjà dans la bibliothèque'}.get(status)
    if status == STATUS_ADDING and is_reader():
        detail += ' (validation automatique)'
    log_activity('request_created', target_name=title or url, series_id=series_id, detail=detail)
    if status == STATUS_PENDING:
        _notify_pending(name, title, url)
    if status == STATUS_ADDING:
        _in_background(_finish_adding, url, library['id'], library['name'], key if not is_reader() else None,
                       name if not is_reader() else 'Validation automatique', key, name, title or url)
        conn = _connect()
        try:
            status = conn.execute('SELECT status FROM book_requests WHERE id = ?', (request_id,)).fetchone()['status']
            series_id = conn.execute('SELECT series_id FROM book_requests WHERE id = ?', (request_id,)).fetchone()[0]
        finally:
            conn.close()
    return jsonify({'success': True, 'status': status, 'id': request_id, 'series_id': series_id, 'title': title,
                    'library': library['name']})


def _pending_row(conn, request_id):
    return conn.execute('SELECT * FROM book_requests WHERE id = ?', (request_id,)).fetchone()


@library_bp.route('/api/requests/<int:request_id>/approve', methods=['POST'])
def approve_request(request_id):
    """Valide une demande : ajoute la série (bibliothèque choisie, sinon celle de la demande)."""
    data = request.get_json(silent=True) or {}
    conn = _connect()
    try:
        row = _pending_row(conn, request_id)
        library_id = data.get('library_id') or (row['library_id'] if row else None)
        library = conn.execute('SELECT id, name FROM libraries WHERE id = ?', (library_id,)).fetchone() if library_id else None
        if library is None:
            library = conn.execute('SELECT id, name FROM libraries ORDER BY COALESCE(is_default, 0) DESC, name LIMIT 1').fetchone()
    finally:
        conn.close()
    if row is None:
        return jsonify({'success': False, 'error': 'Demande introuvable'}), 404
    if row['status'] != STATUS_PENDING:
        return jsonify({'success': False, 'error': 'Cette demande a déjà été traitée'}), 409
    if row['volume_id']:
        return _approve_volume_request(row)
    if library is None:
        return jsonify({'success': False, 'error': 'Aucune bibliothèque'}), 400

    key, name = _session_user()
    conn = _connect()
    try:
        # Toutes les demandes en attente de la même série sont satisfaites ensemble ; la demande
        # quitte Validation tout de suite, l'ajout Bédéthèque se fait en arrière-plan.
        claimed = conn.execute('UPDATE book_requests SET status = ?, error = NULL, library_id = ?, '
                               'decided_at = CURRENT_TIMESTAMP, decided_by = ? WHERE bedetheque_url = ? AND status = ? '
                               'AND volume_id IS NULL',
                               (STATUS_ADDING, library['id'], name, row['bedetheque_url'], STATUS_PENDING)).rowcount
        conn.commit()
    finally:
        conn.close()
    if not claimed:
        return jsonify({'success': False, 'error': 'Cette demande a déjà été traitée'}), 409
    _in_background(_finish_adding, row['bedetheque_url'], library['id'], library['name'], key, name,
                   row['user_key'], row['user_name'], row['title'] or row['bedetheque_url'])
    return jsonify({'success': True, 'status': STATUS_ADDING, 'title': row['title'], 'library': library['name']})


def _approve_volume_request(row):
    """Demande de tome validée : recherche automatique de ce tome ; toutes les demandes en
    attente du même tome sont satisfaites ensemble."""
    key, name = _session_user()
    conn = _connect()
    try:
        vol = conn.execute(_VOLUME_SQL, (row['volume_id'],)).fetchone()
    finally:
        conn.close()
    if vol is None:
        return jsonify({'success': False, 'error': 'Ce tome n’existe plus dans la bibliothèque'}), 404
    label = row['volume_label'] or _volume_label(vol)
    if vol['filepath']:
        status, error = 'already', None
    else:
        ok, error = _start_volume_search(vol)
        if not ok:
            return jsonify({'success': False, 'error': f"Échec de la recherche : {error or 'erreur inconnue'}"}), 502
        status = STATUS_SEARCHING
    conn = _connect()
    try:
        conn.execute('UPDATE book_requests SET status = ?, error = NULL, decided_at = CURRENT_TIMESTAMP, decided_by = ? '
                     'WHERE volume_id = ? AND status = ?', (status, name, row['volume_id'], STATUS_PENDING))
        conn.commit()
    finally:
        conn.close()
    log_activity('request_approved', target_key=row['user_key'], target_name=f"{vol['series_title']} — {label}",
                 series_id=vol['series_id'], detail=f"Demandé par {row['user_name'] or '?'}"
                 + (' · déjà disponible' if status == 'already' else ' · recherche lancée'),
                 actor_key=key, actor_name=name)
    return jsonify({'success': True, 'status': status, 'title': vol['series_title'], 'volume_label': label,
                    'series_id': vol['series_id']})


def volume_request_states(conn, series_id, user_key):
    """{volume_id: statut} de la dernière demande de tome de ce compte pour cette série
    (pending, searching, rejected) - affiché « Demandé » sur la fiche."""
    states = {}
    try:
        for row in conn.execute("SELECT volume_id, status FROM book_requests WHERE series_id = ? AND user_key IS ? "
                                "AND volume_id IS NOT NULL AND status IN ('pending', 'searching', 'rejected') "
                                'ORDER BY id', (series_id, user_key)):
            states[row[0]] = row[1]
    except sqlite3.OperationalError:
        pass
    return states


@library_bp.route('/api/requests/<int:request_id>/reject', methods=['POST'])
def reject_request(request_id):
    data = request.get_json(silent=True) or {}
    reason = (data.get('reason') or '').strip()[:300] or None
    _key, name = _session_user()
    conn = _connect()
    try:
        row = _pending_row(conn, request_id)
        if row is None:
            return jsonify({'success': False, 'error': 'Demande introuvable'}), 404
        if row['status'] != STATUS_PENDING:
            return jsonify({'success': False, 'error': 'Cette demande a déjà été traitée'}), 409
        conn.execute('UPDATE book_requests SET status = ?, error = ?, decided_at = CURRENT_TIMESTAMP, decided_by = ? '
                     'WHERE id = ?', ('rejected', reason, name, request_id))
        conn.commit()
    finally:
        conn.close()
    log_activity('request_rejected', target_key=row['user_key'], target_name=row['title'] or row['bedetheque_url'],
                 detail=f"Demandée par {row['user_name'] or '?'}" + (f' · {reason}' if reason else ''))
    return jsonify({'success': True})


@library_bp.route('/api/requests/<int:request_id>', methods=['DELETE'])
def cancel_request(request_id):
    """Un lecteur annule sa propre demande encore en attente (un admin : n'importe laquelle)."""
    conn = _connect()
    try:
        row = _pending_row(conn, request_id)
        if row is None or (is_reader() and row['user_key'] != current_user_key()):
            return jsonify({'success': False, 'error': 'Demande introuvable'}), 404
        if row['status'] != STATUS_PENDING:
            return jsonify({'success': False, 'error': 'Cette demande a déjà été traitée'}), 409
        conn.execute("UPDATE book_requests SET status = 'cancelled', decided_at = CURRENT_TIMESTAMP WHERE id = ?",
                     (request_id,))
        conn.commit()
    finally:
        conn.close()
    log_activity('request_cancelled', target_name=row['title'] or row['bedetheque_url'])
    return jsonify({'success': True})


@library_bp.route('/api/requests/pending-count', methods=['GET'])
def requests_pending_count():
    """Pour la cloche de l'en-tête : demandes de BD et demandes de compte à valider."""
    from blueprints.auth import accounts
    books = pending_requests_count()
    try:
        account_count = accounts.pending_count()
    except Exception:
        account_count = 0
    return jsonify({'success': True, 'books': books, 'accounts': account_count, 'total': books + account_count})


@library_bp.route('/api/requests/settings', methods=['PUT'])
def set_requests_settings():
    """Valider automatiquement les demandes des lecteurs (sinon : page Validation)."""
    from blueprints.auth.config_store import load_oidc_config, save_oidc_config
    data = request.get_json(silent=True) or {}
    config = load_oidc_config()
    config['auto_approve_requests'] = bool(data.get('auto_approve'))
    if not save_oidc_config(config):
        return jsonify({'success': False, 'error': 'Erreur de sauvegarde'}), 500
    log_activity('settings_changed', detail='Validation automatique des demandes : '
                 + ('activée' if config['auto_approve_requests'] else 'désactivée'))
    return jsonify({'success': True})
