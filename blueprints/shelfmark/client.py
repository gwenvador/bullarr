"""Client Shelfmark partagé : une session HTTP réutilisée par processus.

Shelfmark (https://github.com/calibrain/shelfmark) passe lui-même la protection
DDoS-Guard d'Anna's Archive avec son navigateur interne. Bullarr lui délègue donc la
recherche (GET /api/releases), la mise en file (POST /api/releases/download), le suivi
(GET /api/status) et l'annulation (DELETE /api/download/<id>/cancel).

La connexion (POST /api/auth/login) n'est faite qu'une fois : le cookie de session est
gardé et une seule reconnexion est tentée si Shelfmark répond 401/403.
"""
import re
import threading
import time

import requests

SEARCH_TIMEOUT = 120  # le premier passage du défi DDoS-Guard prend ~30 s
DEFAULT_TIMEOUT = 15

# Statuts Shelfmark (clés de /api/status) encore en cours côté Shelfmark.
ACTIVE_STATUSES = ('queued', 'resolving', 'locating', 'downloading')
STATUS_LABELS = {
    'queued': 'En file',
    'resolving': 'Résolution',
    'locating': 'Recherche du fichier',
    'downloading': 'En téléchargement',
    'complete': 'Terminé',
    'error': 'Erreur',
    'cancelled': 'Annulé',
}


class ShelfmarkError(Exception):
    pass


_lock = threading.Lock()
_cache = {'session': None, 'key': None}

# Une recherche Shelfmark coûte jusqu'à ~1 min quand il doit relancer son navigateur
# pour passer DDoS-Guard ; la même requête (nom de série) revient pour chaque tome.
SEARCH_CACHE_TTL = 30 * 60
SEARCH_CACHE_MAX = 200
_search_cache_lock = threading.Lock()
_search_cache = {}
_search_inflight = {}


def parse_size(value):
    """'56.6MB' -> octets (int) ; None si illisible."""
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value or '')
    factor = {'B': 1, 'KB': 1024, 'MB': 1024 ** 2, 'GB': 1024 ** 3, 'TB': 1024 ** 4}
    for match in re.finditer(r'\d+(?:[.,]\d+)?', text):
        rest = text[match.end():].lstrip()
        unit = rest[:2].upper() if rest[1:2].isalpha() else rest[:1].upper()
        if unit in factor and not rest[len(unit):len(unit) + 1].isalnum():
            return int(float(match.group(0).replace(',', '.')) * factor[unit])
    return None


def _credentials(config):
    from blueprints.shelfmark.routes import shelfmark_password
    base_url = str(config.get('base_url') or '').strip().rstrip('/')
    username = str(config.get('username') or '').strip()
    password = shelfmark_password(config)
    if not base_url or not username or not password:
        raise ShelfmarkError('Shelfmark n’est pas configuré')
    return base_url, username, password


def _login(base_url, username, password):
    session = requests.Session()
    try:
        response = session.post(
            f'{base_url}/api/auth/login',
            json={'username': username, 'password': password, 'remember_me': True},
            timeout=DEFAULT_TIMEOUT,
        )
    except requests.RequestException as exc:
        session.close()
        raise ShelfmarkError('Shelfmark inaccessible') from exc
    if response.status_code >= 400:
        session.close()
        raise ShelfmarkError(f'Connexion Shelfmark refusée (HTTP {response.status_code})')
    return session


def reset_session():
    with _lock:
        if _cache['session'] is not None:
            _cache['session'].close()
        _cache['session'] = None
        _cache['key'] = None


def _session_for(config):
    base_url, username, password = _credentials(config)
    key = (base_url, username, password)
    with _lock:
        if _cache['session'] is None or _cache['key'] != key:
            if _cache['session'] is not None:
                _cache['session'].close()
            _cache['session'] = _login(base_url, username, password)
            _cache['key'] = key
        return _cache['session'], base_url


def _request(config, method, path, **kwargs):
    kwargs.setdefault('timeout', DEFAULT_TIMEOUT)
    for attempt in range(2):
        session, base_url = _session_for(config)
        try:
            response = session.request(method, f'{base_url}{path}', **kwargs)
        except requests.RequestException as exc:
            reset_session()
            raise ShelfmarkError('Shelfmark inaccessible') from exc
        if response.status_code in (401, 403) and attempt == 0:
            reset_session()  # session expirée : une seule reconnexion
            continue
        return response
    return response


def _error_detail(response, fallback):
    try:
        detail = response.json().get('error')
    except ValueError:
        detail = None
    return str(detail or fallback)[:300]


def clear_search_cache():
    with _search_cache_lock:
        _search_cache.clear()


def search_releases(config, query, content='book_comic'):
    """Recherche directe Anna's Archive via Shelfmark, mise en cache SEARCH_CACHE_TTL.
    Deux recherches identiques simultanées n'interrogent Shelfmark qu'une fois."""
    key = (str(config.get('base_url') or ''), ' '.join(str(query or '').lower().split()), content or '')
    while True:
        with _search_cache_lock:
            hit = _search_cache.get(key)
            if hit and time.monotonic() - hit[0] < SEARCH_CACHE_TTL:
                return list(hit[1])
            event = _search_inflight.get(key)
            if event is None:
                event = threading.Event()
                _search_inflight[key] = event
                owner = True
            else:
                owner = False
        if owner:
            break
        event.wait(SEARCH_TIMEOUT + 5)
        with _search_cache_lock:
            hit = _search_cache.get(key)
        if hit:
            return list(hit[1])
        # la recherche concurrente a échoué : on réessaie nous-mêmes
    try:
        releases = _search_releases_uncached(config, query, content)
        with _search_cache_lock:
            if len(_search_cache) >= SEARCH_CACHE_MAX:
                oldest = min(_search_cache, key=lambda k: _search_cache[k][0])
                _search_cache.pop(oldest, None)
            _search_cache[key] = (time.monotonic(), releases)
        return list(releases)
    finally:
        with _search_cache_lock:
            _search_inflight.pop(key, None)
        event.set()


def _search_releases_uncached(config, query, content):
    params = [('source', 'direct_download'), ('query', query)]
    if content:
        params.append(('content', content))
    response = _request(config, 'GET', '/api/releases', params=params, timeout=SEARCH_TIMEOUT)
    if response.status_code >= 400:
        raise ShelfmarkError(_error_detail(response, f'Recherche Shelfmark en échec (HTTP {response.status_code})'))
    data = response.json()
    releases = data.get('releases') if isinstance(data, dict) else data
    return [r for r in (releases or []) if isinstance(r, dict)]


def queue_release(config, release):
    response = _request(config, 'POST', '/api/releases/download', json=release)
    if response.status_code >= 400:
        raise ShelfmarkError(_error_detail(response, f'Shelfmark a refusé la release (HTTP {response.status_code})'))
    return response.json() if response.content else {}


def queue_status(config):
    """{statut: {task_id: tâche}} tel que renvoyé par GET /api/status."""
    response = _request(config, 'GET', '/api/status')
    if response.status_code >= 400:
        raise ShelfmarkError(_error_detail(response, f'Statut Shelfmark illisible (HTTP {response.status_code})'))
    data = response.json()
    return data if isinstance(data, dict) else {}


def cancel_download(config, task_id):
    response = _request(config, 'DELETE', f'/api/download/{requests.utils.quote(str(task_id), safe="")}/cancel')
    if response.status_code == 404:
        return False
    if response.status_code >= 400:
        raise ShelfmarkError(_error_detail(response, f'Annulation Shelfmark refusée (HTTP {response.status_code})'))
    return True
