"""Envoi des notifications de Bullarr sur tous les canaux configurés.

Chaque point d'envoi de l'app indique le TYPE de notification (voir EVENTS). Telegram et
ntfy ont chacun une case par type, réglées ensemble dans le tableau « Événements » de
Configuration → Notifications (cases notify_<type> de leur configuration). Les téléphones
abonnés aux notifications instantanées de l'application Android (blueprints/push)
reçoivent tout et filtrent eux-mêmes selon les alertes cochées sur le téléphone.

Nécessite un contexte applicatif Flask (current_app), comme send_telegram_notification.
Ne lève jamais d'exception : une notification ratée ne fait pas échouer l'opération.
"""

# (type, libellé, description, coché par défaut) - l'ordre est celui du tableau.
EVENTS = (
    ('download_added', 'Téléchargement ajouté',
     "Un téléchargement est envoyé à un client (recherche, surveillance ou validation)", True),
    ('import_completed', 'Import effectué',
     "Des fichiers entrent dans la bibliothèque, avec la couverture quand l'import concerne une seule série", True),
    ('import_available', 'Import disponible',
     "De nouveaux fichiers attendent dans les répertoires surveillés", True),
    ('monitor', 'Surveillance',
     "La surveillance repère un album manquant et elle est réglée sur « Notifier »", True),
    ('review', 'Validation en attente',
     "Un résultat douteux attend votre décision dans la page Validation", False),
    ('account_request', 'Demande de compte',
     "Quelqu'un demande un compte depuis la page de connexion", True),
    ('book_request', 'Demande de BD',
     "Un lecteur demande une série ; elle attend votre décision dans la page Validation", True),
    ('update_available', 'Mise à jour disponible',
     "Une nouvelle version de Bullarr ou de l'application Android est publiée", True),
)
KINDS = tuple(event[0] for event in EVENTS)
DEFAULTS = {event[0]: event[3] for event in EVENTS}
CHAT_CHANNELS = ('telegram', 'ntfy')
# Noms attendus par l'application Android (voir Push.onMessage côté app). Un téléchargement
# ajouté y passe pour un évènement d'import (alertes « Imports »), une mise à jour pour une
# nouveauté (alertes « Nouveautés ») : l'app ignore les types qu'elle ne connaît pas.
_PUSH_KINDS = {'monitor': 'monitor_found', 'download_added': 'import_available',
               'update_available': 'monitor_found', 'account_request': 'monitor_found',
               'book_request': 'monitor_found'}


_PUBLIC_URL_FILE = 'public_url.txt'
_public_url_cache = {}


def remember_public_url(url_root):
    """Mémorise l'adresse publique de Bullarr vue par le navigateur (request.url_root,
    correct derrière le proxy grâce à ProxyFix) pour mettre un lien Bullarr dans les
    notifications, sans adresse codée en dur. Ignore localhost et les adresses IP locales
    (appels internes, tests), n'écrit le fichier que si l'adresse change."""
    try:
        import os
        from urllib.parse import urlparse
        from flask import current_app
        base = (url_root or '').rstrip('/')
        host = (urlparse(base).hostname or '').lower()
        if not host or host in ('localhost', '127.0.0.1', '::1') or host.endswith('.localhost'):
            return
        if all(part.isdigit() for part in host.split('.')):
            return
        path = os.path.join(current_app.config['DATA_DIR'], _PUBLIC_URL_FILE)
        if _public_url_cache.get(path) == base:
            return
        current = learned_public_url()
        _public_url_cache[path] = base
        if current != base:
            with open(path, 'w') as f:
                f.write(base)
    except Exception:
        pass


def public_url():
    """Adresse de Bullarr pour les liens des notifications (sans / final) : celle saisie
    dans Configuration → Notifications → ntfy, sinon celle apprise du navigateur, sinon ''."""
    return configured_public_url() or learned_public_url()


_SITE_URL_FILE = 'notifications_config.json'


def _site_url_path():
    import os
    from flask import current_app
    return os.path.join(current_app.config['DATA_DIR'], _SITE_URL_FILE)


def configured_public_url():
    """Adresse saisie dans Configuration → Notifications → Liens, ou ''. Reprend une fois
    l'ancien champ de la carte ntfy (site_url) s'il avait été rempli."""
    import json, os
    try:
        path = _site_url_path()
        if os.path.exists(path):
            with open(path, encoding='utf-8') as f:
                return (json.load(f).get('site_url') or '').strip().rstrip('/')
        from blueprints.ntfy.routes import load_ntfy_config, save_ntfy_config
        cfg = load_ntfy_config()
        legacy = (cfg.pop('site_url', '') or '').strip().rstrip('/')
        if save_configured_public_url(legacy) and legacy:
            save_ntfy_config(cfg)
        return legacy
    except Exception:
        return ''


def save_configured_public_url(value):
    import json
    try:
        with open(_site_url_path(), 'w', encoding='utf-8') as f:
            json.dump({'site_url': value or ''}, f, indent=4)
        return True
    except OSError as exc:
        print(f"Erreur sauvegarde adresse des liens : {exc}")
        return False


def learned_public_url():
    """Adresse publique apprise des pages ouvertes dans un navigateur, ou ''."""
    try:
        import os
        from flask import current_app
        path = os.path.join(current_app.config['DATA_DIR'], _PUBLIC_URL_FILE)
        if path in _public_url_cache:
            return _public_url_cache[path]
        with open(path) as f:
            value = f.read().strip().rstrip('/')
        _public_url_cache[path] = value
        return value
    except Exception:
        return ''


def bullarr_link(path):
    base = public_url()
    return f"{base}{path}" if base else ''


def channel_config(channel):
    if channel == 'telegram':
        from blueprints.telegram.routes import load_telegram_config
        return load_telegram_config()
    from blueprints.ntfy.routes import load_ntfy_config
    return load_ntfy_config()


def channel_wants(cfg, kind):
    """Case notify_<type> d'une configuration de canal (Telegram ou ntfy)."""
    return bool(cfg.get(f'notify_{kind}', DEFAULTS.get(kind, False)))


def _chat_wants(channel):
    def wants(kind):
        cfg = channel_config(channel)
        return kind in KINDS and bool(cfg.get('enabled')) and channel_wants(cfg, kind)
    return wants


def _push_wants(kind):
    from blueprints.push.routes import has_endpoints
    return has_endpoints()


def _channels(kind):
    channels = []
    for name, wants in (('telegram', _chat_wants('telegram')), ('ntfy', _chat_wants('ntfy')), ('push', _push_wants)):
        try:
            if wants(kind):
                channels.append(name)
        except Exception as exc:
            print(f"Erreur lecture configuration {name} : {exc}")
    return channels


def notification_wanted(kind):
    """True si au moins un canal activé veut ce type de notification."""
    return bool(_channels(kind))


# Icône par défaut de chaque type d'évènement (quand l'appel n'en donne pas).
_KIND_ICONS = {
    'download_added': '⬇️', 'import_completed': '✅', 'import_available': '📥',
    'monitor': '🔔', 'review': '⏳',
}


def _compose_titles(action, title, icon):
    """(en-tête Telegram, titre ntfy/push). L'action (« Téléchargement lancé », « Importé »…)
    passe en tête pour être lue d'un coup d'œil : en capitales sur sa propre ligne dans
    Telegram (texte brut, pas de gras), « Action · titre » ailleurs."""
    title = (title or '').strip()
    if not action:
        return ' '.join(part for part in (icon, title) if part), title
    heading = ' '.join(part for part in (icon, action.upper()) if part)
    if title:
        heading += f"\n{title}"
    return heading, f"{action} · {title}" if title else action


def send_notification(message, *, kind, title=None, icon=None, tags=None, click=None, photo_path=None, action=None):
    """Envoie la notification sur chaque canal qui la veut.

    `action` : ce qui s'est passé (« Téléchargement lancé », « Importé », « Prêt à importer »…),
    mis en tête du titre sur tous les canaux.

    Retourne (au moins un envoi réussi, [erreurs]). Telegram reçoit « icon title » en
    première ligne du message (et le lien `click` en dernière ligne) ; ntfy affiche `title`
    comme titre de la notification, `tags` en icônes et ouvre `click` au toucher."""
    channels = _channels(kind)
    if not channels:
        return False, ['Aucun canal de notification activé']
    icon = icon or _KIND_ICONS.get(kind)
    heading, short_title = _compose_titles(action, title, icon)
    sent = False
    errors = []
    for channel in channels:
        try:
            if channel == 'telegram':
                from blueprints.telegram.routes import send_telegram_notification
                text = f"{heading}\n{message}" if heading else message
                if click and click not in text:
                    text += f"\n{click}"
                ok, error = send_telegram_notification(text, photo_path=photo_path)
            elif channel == 'ntfy':
                from blueprints.ntfy.routes import send_ntfy_notification
                ok, error = send_ntfy_notification(message, title=short_title or None, tags=tags, click=click,
                                                   photo_path=photo_path)
            else:
                from blueprints.push.routes import send_push
                body = f"{message.strip()}\n{click}" if click and click not in message else message
                sent_count, push_errors = send_push(_PUSH_KINDS.get(kind, kind), short_title.rstrip(' :'), body)
                ok, error = bool(sent_count), '; '.join(push_errors) or 'aucun téléphone joignable'
        except Exception as exc:
            ok, error = False, str(exc)
        if ok:
            sent = True
        else:
            errors.append(f"{channel} : {error}")
    return sent, errors


def series_cover_path(series_id):
    """Couverture locale d'une série (même priorité que la bibliothèque : vignette extraite
    du fichier, puis Bédéthèque, puis Komga), ou None."""
    if not series_id:
        return None
    import os
    import sqlite3
    from flask import current_app
    conn = sqlite3.connect(current_app.config['DATABASE'], timeout=30.0)
    try:
        row = conn.execute(
            'SELECT local_cover_path, bedetheque_cover_path, komga_cover_path FROM series WHERE id = ?',
            (series_id,)).fetchone()
    except sqlite3.Error:
        row = None
    finally:
        conn.close()
    cover = next((value for value in (row or ()) if value), None)
    if not cover:
        return None
    path = os.path.join(current_app.config['DATA_DIR'], cover)
    return path if os.path.isfile(path) else None


_CLIENT_LABELS = {
    'amule': 'aMule', 'qbittorrent': 'qBittorrent', 'rtorrent': 'rTorrent', 'deluge': 'Deluge',
    'telegram': 'Telegram', 'fourtoutici': 'fourtoutici', 'vk': 'VK', 'annas_archive': "Anna's Archive",
    'shelfmark': 'Shelfmark',
}


# Téléchargement lancé depuis Nouveautés : le fichier part AVANT l'ajout de la série, qui
# est rattachée au suivi quelques secondes plus tard (attach_series_to_pending_download).
# La notification attend ce rattachement pour porter la fiche et la couverture.
_SERIES_WAIT_SECONDS = 60
_SERIES_WAIT_STEP = 3


def _wait_for_tracked_series(app, tracking_id):
    """(series_id, volume_id, volume_number) du suivi une fois sa série rattachée, sinon None."""
    import sqlite3
    import time
    deadline = time.monotonic() + _SERIES_WAIT_SECONDS
    while True:
        try:
            conn = sqlite3.connect(app.config['DATABASE'], timeout=30.0)
            try:
                row = conn.execute('SELECT series_id, volume_id, volume_number FROM active_downloads WHERE id = ?',
                                   (tracking_id,)).fetchone()
            finally:
                conn.close()
        except sqlite3.Error:
            row = None
        if row and row[0]:
            return row
        if time.monotonic() >= deadline:
            return None
        time.sleep(_SERIES_WAIT_STEP)


def notify_download_added(title, client, series_id=None, volume_number=None, tracking_id=None):
    """« Téléchargement lancé », envoyée en arrière-plan : l'ajout au client (souvent un clic
    dans l'interface) n'attend jamais Telegram, ntfy ou les téléphones."""
    try:
        if not notification_wanted('download_added'):
            return
        import threading
        from flask import current_app
        app = current_app._get_current_object()
    except Exception as exc:
        print(f"Erreur notification (téléchargement ajouté) : {exc}")
        return

    def run():
        nonlocal series_id, volume_number
        with app.app_context():
            try:
                volume_id = None
                if not series_id and tracking_id:
                    tracked = _wait_for_tracked_series(app, tracking_id)
                    if tracked:
                        series_id, volume_id, volume_number = tracked[0], tracked[1], tracked[2] if tracked[2] is not None else volume_number
                card = album_card(series_id, volume_id=volume_id, volume_number=volume_number, extra_lines=[
                    f"Client : {_CLIENT_LABELS.get(client, client)}", f"Fichier : {title}",
                ]) if series_id else None
                if card:
                    send_notification(card['message'], kind='download_added', icon='⬇️', title=card['title'],
                                      action='Téléchargement lancé',
                                      tags=['arrow_down'], click=card['click'], photo_path=card['photo_path'])
                    return
                lines = []
                if series_id:
                    import sqlite3
                    conn = sqlite3.connect(app.config['DATABASE'], timeout=30.0)
                    try:
                        row = conn.execute('SELECT title FROM series WHERE id = ?', (series_id,)).fetchone()
                    finally:
                        conn.close()
                    if row and row[0]:
                        lines.append(f"{row[0]} - Tome {volume_number}" if volume_number is not None else row[0])
                heading = lines.pop(0) if lines else title
                lines.append(f"Fichier : {title}")
                lines.append(f"Client : {_CLIENT_LABELS.get(client, client)}")
                send_notification('\n'.join(lines), kind='download_added', icon='⬇️',
                                  title=heading, action='Téléchargement lancé', tags=['arrow_down'],
                                  photo_path=series_cover_path(series_id))
            except Exception as exc:
                print(f"Erreur notification (téléchargement ajouté) : {exc}")

    threading.Thread(target=run, name='notify-download-added', daemon=True).start()


# --- Fiche album des notifications ---------------------------------------------------
# « improve les notifications » (exemple : fiche film AlloCiné) : en-tête « Série - Tome N :
# Titre (année) », genre · pages · éditeur, auteurs, note Bédéthèque, résumé, liens.

_SUMMARY_MAX = 320


def _short(text, limit=_SUMMARY_MAX):
    import re
    text = re.sub(r'\s+', ' ', str(text or '')).strip()
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(' ', 1)[0].rstrip(' ,;:.')
    return cut + '…'


def _volume_kind_label(v):
    def num(value):
        if value is None:
            return ''
        return f" {int(value)}" if float(value).is_integer() else f" {value}"
    if v.get('is_integral'):
        return f"Intégrale{num(v.get('integral_number'))}"
    if v.get('is_hs'):
        return f"HS{num(v.get('hs_number'))}"
    if v.get('is_episode'):
        return f"Épisode{num(v.get('episode_number'))}"
    if v.get('is_special'):
        return v.get('special_label') or 'Spécial'
    if v.get('volume_number') is not None:
        suffix = f" {v['bis_suffix']}" if v.get('is_bis') and v.get('bis_suffix') else ''
        return f"Tome{num(v['volume_number'])}{suffix}"
    return ''


def _match_album(albums, v, volume_number):
    """Album Bédéthèque (series.bedetheque_albums) correspondant au tome."""
    if not albums:
        return None
    number = v.get('volume_number') if v else volume_number
    is_plain = not v or not (v.get('is_integral') or v.get('is_hs') or v.get('is_episode') or v.get('is_special'))
    if number is not None and is_plain:
        bis = (v or {}).get('bis_suffix') if (v or {}).get('is_bis') else None
        for album in albums:
            try:
                same = album.get('number') is not None and float(album['number']) == float(number)
            except (TypeError, ValueError):
                same = False
            if same and (album.get('bis_suffix') or None) == (bis or None):
                return album
    title = ''
    if v:
        try:
            import json
            title = (json.loads(v.get('comicinfo') or '{}') or {}).get('title') or ''
        except Exception:
            title = ''
    if title:
        wanted = title.strip().lower()
        for album in albums:
            if (album.get('title') or '').strip().lower() == wanted:
                return album
    if len(albums) == 1:
        return albums[0]
    return None


def album_card(series_id, volume_id=None, volume_number=None, extra_lines=None, heading_prefix=''):
    """Notification « fiche album » prête à envoyer : dict(title, message, click, photo_path).

    title : « Série - Tome 3 : Titre (2015) » ; message : genre · pages · éditeur, auteurs,
    note, résumé, puis extra_lines (fichier, client, source…) et les liens Bédéthèque/Bullarr.
    None si la série est introuvable."""
    import json
    import os
    import sqlite3
    from flask import current_app
    conn = sqlite3.connect(current_app.config['DATABASE'], timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        s = conn.execute('SELECT * FROM series WHERE id = ?', (series_id,)).fetchone()
        v = None
        if s and volume_id:
            v = conn.execute('SELECT * FROM volumes WHERE id = ? AND series_id = ?', (volume_id, series_id)).fetchone()
        if s and v is None and volume_number is not None:
            v = conn.execute(
                'SELECT * FROM volumes WHERE series_id = ? AND volume_number = ? AND COALESCE(is_bis, 0) = 0 '
                'AND COALESCE(is_integral, 0) = 0 AND COALESCE(is_hs, 0) = 0 AND COALESCE(is_episode, 0) = 0 '
                'ORDER BY id DESC LIMIT 1', (series_id, volume_number)).fetchone()
    except sqlite3.Error:
        s = None
    finally:
        conn.close()
    if not s:
        return None
    s = dict(s)
    v = dict(v) if v else None
    try:
        albums = json.loads(s.get('bedetheque_albums') or '[]') or []
    except Exception:
        albums = []
    album = _match_album(albums, v, volume_number) or {}
    try:
        ci = json.loads((v or {}).get('comicinfo') or '{}') or {}
    except Exception:
        ci = {}

    kind = _volume_kind_label(v) if v else (f"Tome {volume_number}" if volume_number is not None else '')
    album_title = album.get('title') or ci.get('title') or ''
    if album_title and album_title.strip().lower() == (s.get('title') or '').strip().lower():
        album_title = ''
    year = (album.get('date_publication') or '')[:4] or str((v or {}).get('year') or ci.get('year') or '').strip()
    if s.get('is_oneshot') and not album_title:
        kind = kind or ''
    heading = s.get('title') or ''
    if kind and not s.get('is_oneshot'):
        heading += f" - {kind}"
    if album_title:
        heading += f" : {album_title}"
    if year and year.isdigit():
        heading += f" ({year})"
    heading = f"{heading_prefix}{heading}"

    genre = s.get('manual_genre') or s.get('bedetheque_genre') or s.get('local_genre') or ci.get('genre') or ''
    if genre.strip().lower() in ('non défini', 'genre non défini'):
        genre = ''
    pages = album.get('pages') or (v or {}).get('page_count')
    editor = album.get('editeur') or s.get('bedetheque_editeurs') or ''
    meta = ' · '.join(part for part in (
        genre.strip(), f"{pages} pages" if pages else '', editor.strip()) if part)

    writer = album.get('scenario') or s.get('bedetheque_scenaristes') or ''
    artist = album.get('dessin') or s.get('bedetheque_dessinateurs') or ''
    if writer and artist and writer != artist:
        authors = f"De {writer} & {artist}"
    else:
        authors = f"De {writer or artist}" if (writer or artist) else ''

    rating = album.get('rating')
    rating_line = ''
    if rating:
        count = album.get('rating_count')
        rating_line = f"★ Bédéthèque {str(round(float(rating), 1)).replace('.', ',')}/5" + (
            f" ({count} vote{'s' if count and int(count) > 1 else ''})" if count else '')

    summary = _short(album.get('description') or ci.get('summary') or s.get('manual_summary')
                     or s.get('bedetheque_description') or s.get('local_summary') or '')

    lines = [line for line in (meta, authors, rating_line) if line]
    if summary:
        lines += ['', summary]
    if extra_lines:
        lines += [''] + [line for line in extra_lines if line]
    bd_url = album.get('url') or s.get('bedetheque_url') or ''
    bullarr_url = bullarr_link(f'/series/{series_id}')
    links = [f"Bédéthèque : {bd_url}" if bd_url else '', f"Bullarr : {bullarr_url}" if bullarr_url else '']
    links = [link for link in links if link]
    if links:
        lines += [''] + links

    photo = None
    cover = (v or {}).get('cover_path')
    if cover:
        candidate = os.path.join(current_app.config['DATA_DIR'], cover)
        if os.path.isfile(candidate):
            photo = candidate
    return {
        'title': heading,
        'message': '\n'.join(lines),
        'click': bullarr_url or bd_url or None,
        'photo_path': photo or series_cover_path(series_id),
    }
