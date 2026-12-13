"""Traitement direct des nouveautés EBDZ/Telegram pour la surveillance."""
from flask import current_app
from urllib.parse import parse_qs, unquote, urlparse
import html as html_module
import threading
import time

BEDETHEQUE_RELOAD_COOLDOWN_SECONDS = 3600
_RECENT_BEDETHEQUE_RELOADS = {}
_RECENT_BEDETHEQUE_RELOADS_LOCK = threading.Lock()


def _claim_bedetheque_reload_slot(series_id, now=None):
    """Évite de relire la fiche Bédéthèque d'une même série en boucle (fenêtre 1 h)."""
    now = time.monotonic() if now is None else now
    with _RECENT_BEDETHEQUE_RELOADS_LOCK:
        last = _RECENT_BEDETHEQUE_RELOADS.get(series_id)
        if last is not None and (now - last) < BEDETHEQUE_RELOAD_COOLDOWN_SECONDS:
            return False
        _RECENT_BEDETHEQUE_RELOADS[series_id] = now
        return True


def _is_album_known_in_db(cursor, series_id, volume_number, typed):
    """Vrai si cet album (tome classique ou hors-série/intégrale/épisode) existe déjà
    en base pour la série (possédé, placeholder manquant ou contenu dans un autre tome)."""
    if typed is not None:
        flag, column, number, _label = typed
        if number is None:
            row = cursor.execute(
                f'SELECT 1 FROM volumes WHERE series_id = ? AND {flag} = 1 AND {column} IS NULL LIMIT 1',
                (series_id,),
            ).fetchone()
        else:
            row = cursor.execute(
                f'SELECT 1 FROM volumes WHERE series_id = ? AND {flag} = 1 AND {column} = ? LIMIT 1',
                (series_id, number),
            ).fetchone()
        return row is not None
    if volume_number is None:
        return True
    row = cursor.execute(
        'SELECT 1 FROM volumes WHERE series_id = ? AND volume_number = ? '
        'AND COALESCE(is_integral, 0) = 0 AND COALESCE(is_hs, 0) = 0 '
        'AND COALESCE(is_episode, 0) = 0 AND COALESCE(is_bis, 0) = 0 LIMIT 1',
        (series_id, volume_number),
    ).fetchone()
    if row is not None:
        return True
    from volume_coverage import contained_volume_numbers
    return volume_number in contained_volume_numbers(cursor, [series_id]).get(series_id, set())


def _rescan_series_bedetheque_if_unknown(series_id, series_title, volume_number, typed, filename, stats, log_action):
    """Relit la fiche Bédéthèque de la série lorsqu'une nouveauté porte un album encore
    inconnu en base (fiche pas à jour). Retourne True si de nouveaux albums ont été ajoutés."""
    import sqlite3
    from blueprints.library.routes import get_db_connection

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        try:
            row = cursor.execute('SELECT bedetheque_url FROM series WHERE id = ?', (series_id,)).fetchone()
        except sqlite3.Error:
            return False
        if not row or not row[0]:
            return False
        if _is_album_known_in_db(cursor, series_id, volume_number, typed):
            return False
    finally:
        conn.close()

    if not _claim_bedetheque_reload_slot(series_id):
        return False

    try:
        from blueprints.bedetheque.routes import reload_series_albums
        payload, status = reload_series_albums(series_id)
    except Exception as exc:
        print(f'  ⚠️ Relecture Bédéthèque impossible pour {series_title} (#{series_id}): {exc}')
        return False

    new_albums = payload.get('new_albums') if isinstance(payload, dict) else None
    if status < 400 and new_albums:
        stats['metadata_refreshed'] = stats.get('metadata_refreshed', 0) + 1
        new_list = ', '.join(new_albums)
        log_action(
            'metadata', series_id, series_title,
            f'Nouveauté « {filename} » non connue en base : fiche Bédéthèque relue, '
            f'nouveaux albums ajoutés ({new_list}).',
            success=True,
        )
        print(f'  ↻ Bédéthèque relue pour {series_title} (#{series_id}) : nouveaux albums {new_list}')
        return True
    return False


def _item_size_bytes(source, item):
    """Taille du fichier candidat en octets, DÉJÀ connue au moment du scrape (avant tout
    téléchargement) - un lien ed2k encode la taille dans le lien lui-même
    (ed2k://|file|nom|TAILLE|hash|/, voir MyBBScraper.parse_ed2k_link -> filesize), et un
    message Telegram porte sa taille de fichier dans ses métadonnées (scraper.py,
    'file_size'). Nécessaire pour évaluer "différence notable de taille" (option upgrade
    qualité) SANS télécharger le candidat juste pour connaître sa taille."""
    raw = item.get('filesize') if source == 'ebdz' else item.get('file_size')
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _quality_upgrade_match(owned, candidate_resolution_label, candidate_size, min_increase_percent):
    """"tu verifies que le fichier est d'abord de meilleur qualité (d'apres la db) et
    ensuite s'il y a une difference notable de taille" - deux portes dans cet ordre:

    1. Qualité: si le tome possédé a une résolution connue en base, le candidat doit en
       avoir une détectée ET strictement supérieure. Si le tome possédé n'a AUCUNE
       résolution connue (tag optionnel, souvent absent), impossible de prouver quoi que
       ce soit sur la qualité - décision produit: tout candidat passe cette porte dans ce
       cas (la porte taille ci-dessous reste le seul filtre réel).
    2. Taille: le candidat doit dépasser la taille possédée d'au moins
       min_size_increase_percent - "notable", pas juste un octet de plus.

    Retourne (True, pourcentage_augmentation) ou (False, None)."""
    from blueprints.library.scanner import LibraryScanner

    if candidate_size is None or not owned.get('file_size'):
        return False, None

    owned_resolution_value = LibraryScanner.resolution_value(owned.get('resolution'))
    if owned_resolution_value is not None:
        candidate_resolution_value = LibraryScanner.resolution_value(candidate_resolution_label)
        if candidate_resolution_value is None or candidate_resolution_value <= owned_resolution_value:
            return False, None

    owned_size = owned['file_size']
    if owned_size <= 0:
        return False, None
    increase_percent = ((candidate_size - owned_size) / owned_size) * 100
    if increase_percent < min_increase_percent:
        return False, None
    return True, increase_percent


def _canonical_ebdz_thread_id(raw_id=None, raw_url=None):
    """Retourne un ``tid`` EBDZ numérique valide, jamais une chaîne arbitraire."""
    text = str(raw_id or '').strip()
    try:
        if text.isascii() and text.isdecimal() and int(text) > 0:
            return str(int(text))
        parsed = urlparse(str(raw_url or '').strip())
        if (parsed.scheme not in ('http', 'https')
                or parsed.hostname not in ('ebdz.net', 'www.ebdz.net')
                or parsed.path.rstrip('/') != '/forum/showthread.php'):
            return None
        values = parse_qs(parsed.query).get('tid') or []
        tid = str(values[0]).strip() if values else ''
        return (str(int(tid))
                if tid.isascii() and tid.isdecimal() and int(tid) > 0 else None)
    except (TypeError, ValueError):
        return None


def _typed_identity(parsed):
    """Hors-série, intégrale ou épisode reconnu dans le nom: (colonne type, colonne numéro,
    numéro, libellé). None pour un tome classique ou un fichier sans type reconnu."""
    for flag, column, label in (('is_hs', 'hs_number', 'HS'), ('is_integral', 'integral_number', 'Intégrale'),
                                ('is_episode', 'episode_number', 'Épisode')):
        if parsed.get(flag):
            number = parsed.get(column)
            return flag, column, number, f"{label} {number}" if number is not None else label
    return None


def _missing_typed_volume(cursor, series_id, typed, filename):
    """Album manquant (sans fichier) qui correspond à ce hors-série/intégrale/épisode.
    Retourne (volume_id, ambigu): plusieurs albums manquants partagent parfois le même numéro
    (hors-séries numérotés par année) - le titre du fichier les départage, sinon ambigu."""
    from blueprints.library.routes import pick_volume_by_title
    flag, column, number, _label = typed
    if number is None:
        rows = cursor.execute(
            f"SELECT id FROM volumes WHERE series_id = ? AND {flag} = 1 AND {column} IS NULL "
            "AND (filepath IS NULL OR filepath = '')", (series_id,)).fetchall()
    else:
        rows = cursor.execute(
            f"SELECT id FROM volumes WHERE series_id = ? AND {flag} = 1 AND {column} = ? "
            "AND (filepath IS NULL OR filepath = '')", (series_id, number)).fetchall()
    ids = [row[0] for row in rows]
    if len(ids) <= 1:
        return (ids[0] if ids else None), False
    chosen = pick_volume_by_title(cursor, ids, filename)
    return chosen, chosen is None


def _review_candidate(source, item):
    """Candidat mis en validation. Pour le RSS, le lien direct du flux (download_url, lien
    Prowlarr) est gardé à côté de la page de la release : le bouton Télécharger l'envoie
    tel quel, comme la page Nouveautés, sans nouvelle recherche Prowlarr."""
    candidate = {
        'source': source, 'filename': item.get('filename'), 'link': item.get('link'),
        'thread_url': item.get('thread_url'), 'channel': item.get('channel'),
        'message_id': item.get('message_id'), 'channel_title': item.get('channel_title'),
    }
    if source == 'rss':
        direct = _rss_torrent_url({'download_links': item.get('download_links') or []})
        if direct:
            candidate['download_url'] = direct
        candidate['info_url'] = item.get('page_link') or item.get('link')
    return candidate


def _rss_torrent_url(item, series_title=None):
    """Lien de téléchargement d'une release RSS: lien direct du flux, sinon la release exacte
    retrouvée chez Prowlarr (le flux retire les liens qui contiennent une clé API). Prowlarr ne
    retrouve pas une release par son nom complet: on cherche par nom de série (lu dans le nom
    du fichier, puis celui de la bibliothèque sans sa parenthèse) et on garde le titre exact."""
    for link in item.get('download_links') or []:
        url = str(link.get('url') or '')
        probe = url.lower()
        if probe.startswith('magnet:') or (probe.startswith('http') and ('.torrent' in probe or '/download' in probe)):
            return url
    if not item.get('prowlarr_indexer_id'):
        return None
    import re
    from blueprints.library.scanner import LibraryScanner
    from blueprints.prowlarr.search import search_prowlarr_raw
    title = str(item.get('filename') or '')
    page = item.get('link')
    queries = []
    for query in (LibraryScanner.parse_filename(title).get('title'),
                  re.sub(r'\s*\([^)]*\)\s*$', '', series_title or '').strip(), series_title, title):
        if query and query.lower() not in (q.lower() for q in queries):
            queries.append(query)
    for query in queries:
        results = search_prowlarr_raw(query) or []
        # La page de la release (info_url) l'identifie sans ambiguïté : Prowlarr peut lui donner un
        # titre un peu différent de celui du flux (auteur ajouté : « …Ages.Cazenove.FR… »).
        release = next((r for r in results if r.get('info_url') == page), None) if page else None
        if not release:
            exact = [r for r in results if str(r.get('title') or '').lower() == title.lower()]
            release = next((r for r in exact if r.get('info_url') == page), None) if page else (exact[0] if len(exact) == 1 else None)
        if release and release.get('download_url'):
            return release['download_url']
    return None


def _send_monitor_download(source, item, downloader, series_title, volume_number, series_id, filename, volume_id=None):
    """Envoie le fichier d'une nouveauté au client adapté à sa source. Retourne (succès, message)."""
    if source == 'ebdz':
        return downloader.send_torrent_download(
            item.get('link'), series_title, volume_number, series_id=series_id,
            filename=filename, source='ebdz', source_link=item.get('thread_url'))
    if source == 'rss' and item.get('vk'):
        from blueprints.vk.scraper import download_vk_file_background
        url = next((str(link.get('url') or '') for link in item.get('download_links') or []), '')
        target_dir = current_app.config.get('VK_IMPORT_DIRECTORY')
        if not url or not target_dir:
            return False, f'Lien VK ou répertoire d\'import VK manquant pour {filename}'
        download_vk_file_background(
            url, filename, target_dir, app=current_app._get_current_object(), pending_title=filename,
            series_id=series_id, volume_id=volume_id, volume_number=volume_number, source_link=item.get('link'))
        return True, f'{filename} : téléchargement VK démarré'
    if source == 'rss':
        url = _rss_torrent_url(item, series_title)
        if not url:
            return False, f'Lien de téléchargement introuvable pour {filename}'
        return downloader.send_torrent_download(
            url, series_title, volume_number, series_id=series_id,
            filename=filename, source='prowlarr', source_link=item.get('link'))
    if source == 'telegram':
        from blueprints.telegram_channels.routes import _require_connected_config
        from blueprints.telegram_channels.scraper import download_channel_file_background
        config = _require_connected_config()
        target_dir = current_app.config.get('TELEGRAM_IMPORT_DIRECTORY')
        if not config or not target_dir:
            raise RuntimeError('Telegram non connecté ou répertoire non configuré')
        download_channel_file_background(
            config['api_id'], config['api_hash_decrypted'], config['session_decrypted'],
            item['channel'], item['message_id'], target_dir,
            channel_title=item.get('channel_title'), app=current_app._get_current_object(),
            pending_title=filename, series_id=series_id, volume_number=volume_number, volume_id=volume_id)
        return True, f'{filename} envoyé à Telegram'
    raise ValueError(f'Source non prise en charge: {source}')


def _has_missing_regular_volume(series_id):
    """Vrai si la série a encore un tome numéroté sans fichier (hors-séries, intégrales,
    épisodes et spéciaux exclus)."""
    from blueprints.library.routes import get_db_connection
    conn = get_db_connection()
    try:
        return conn.execute(
            "SELECT 1 FROM volumes WHERE series_id = ? AND (filepath IS NULL OR filepath = '') "
            "AND COALESCE(is_integral, 0) = 0 AND COALESCE(is_hs, 0) = 0 AND COALESCE(is_episode, 0) = 0 "
            "AND COALESCE(is_special, 0) = 0 LIMIT 1", (series_id,)).fetchone() is not None
    finally:
        conn.close()


def _process_typed_monitor_file(source, item, filename, parsed, typed, match, series_id, thread_match, hint,
                                bedetheque_url_by_series, action, downloader, stats, log_action):
    """Nouveau fichier hors-série/intégrale/épisode d'une série surveillée: téléchargé s'il
    correspond à un album manquant identifié sans ambiguïté, sinon envoyé en validation."""
    from blueprints.library.routes import _normalize_title_for_match, get_db_connection
    from blueprints.bedetheque.auto_acquire import queue_manual_review

    label = typed[3]
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        volume_id, ambiguous = _missing_typed_volume(cursor, series_id, typed, filename)
        pending = cursor.execute(
            f"SELECT 1 FROM active_downloads WHERE series_id = ? AND status IN ('pending', 'completed', 'importing') "
            f"AND {typed[0]} = 1 AND {typed[1]} IS ?", (series_id, typed[2])).fetchone()
    finally:
        conn.close()
    if typed[0] == 'is_integral' and not _has_missing_regular_volume(series_id):
        # Une intégrale réunit des tomes déjà tous possédés: ce n'est pas un album manquant,
        # inutile de la télécharger ou de la proposer en validation.
        stats['skipped_complete'] = stats.get('skipped_complete', 0) + 1
        return
    candidate = _review_candidate(source, item)
    if ambiguous:
        queue_manual_review(series_id, match[3], None, label, [candidate],
                            f"Plusieurs albums manquants portent le numéro « {label} » - le titre du fichier "
                            f"ne permet pas de choisir lequel, à valider.", force_candidates=True)
        stats['queued_for_review'] += 1
        return
    if volume_id is None:
        normalized_parsed_title = _normalize_title_for_match(parsed.get('title', ''))
        is_exact_title_match = _normalize_title_for_match(match[3]) == normalized_parsed_title
        is_hint_confirmed = bool(hint) and (bedetheque_url_by_series.get(series_id) or '').strip().rstrip('/') == hint
        is_thread_confirmed = bool(thread_match) and thread_match[0] == series_id
        if (is_exact_title_match or is_hint_confirmed or is_thread_confirmed) and _rescan_series_bedetheque_if_unknown(
                series_id, match[3], None, typed, filename, stats, log_action):
            conn = get_db_connection()
            try:
                volume_id, ambiguous = _missing_typed_volume(conn.cursor(), series_id, typed, filename)
            finally:
                conn.close()
            if ambiguous:
                queue_manual_review(series_id, match[3], None, label, [candidate],
                                    f"Plusieurs albums manquants portent le numéro « {label} » - le titre du fichier "
                                    f"ne permet pas de choisir lequel, à valider.", force_candidates=True)
                stats['queued_for_review'] += 1
                return
        if volume_id is None:
            return
    if pending:
        stats['skipped_pending'] += 1
        return

    normalized_parsed_title = _normalize_title_for_match(parsed.get('title', ''))
    is_exact_title_match = _normalize_title_for_match(match[3]) == normalized_parsed_title
    is_hint_confirmed = bool(hint) and (bedetheque_url_by_series.get(series_id) or '').strip().rstrip('/') == hint
    is_thread_confirmed = bool(thread_match) and thread_match[0] == series_id
    if not (is_exact_title_match or is_hint_confirmed or is_thread_confirmed):
        queue_manual_review(series_id, match[3], None, label, [candidate],
                            f"Titre détecté « {parsed.get('title')} » proche mais pas identique à « {match[3]} » - "
                            f"correspondance de série non confirmée, à valider.", force_candidates=True)
        stats['queued_for_review'] += 1
        return

    stats['matched_missing'] += 1
    if action == 'notify':
        from notifications import send_notification, series_cover_path, album_card
        card = album_card(series_id, volume_id=volume_id, extra_lines=[f"Fichier : {filename}"])
        if card:
            success, errors = send_notification(
                card['message'], kind='monitor', icon='🔔', title=card['title'], tags=['books'],
                action='Disponible, à télécharger',
                click=card['click'], photo_path=card['photo_path'])
        else:
            success, errors = send_notification(
                f"Fichier : {filename}",
                kind='monitor', icon='🔔', title=f"{match[3]} - {label}", tags=['books'],
                action='Disponible, à télécharger',
                photo_path=series_cover_path(series_id))
        if success:
            stats['notifications_sent'] += 1
        else:
            stats['errors'].append('; '.join(errors) or 'Échec notification')
        return

    success, message = _send_monitor_download(source, item, downloader, match[3], None, series_id, filename, volume_id=volume_id)

    if success:
        stats['downloads_sent'] += 1
    else:
        stats['errors'].append(message)
    log_action('missing_volume_match', series_id, match[3],
               f"{label} : nouveau fichier « {filename} » détecté, correspond à un album manquant d'une série "
               f"surveillée - téléchargement automatique " + ("déclenché." if success else f"en échec : {message}"),
               success=success, error=None if success else message)
    print(f"  {'✓' if success else '✗'} {message}")


def _placeholder_missing_volumes(cursor, series_ids):
    """{série: numéros des tomes sans fichier} - fiches d'albums connus mais pas possédés."""
    if not series_ids:
        return {}
    placeholders = ','.join('?' for _ in series_ids)
    cursor.execute(f'''
        SELECT series_id, volume_number FROM volumes
        WHERE series_id IN ({placeholders}) AND volume_number IS NOT NULL
          AND COALESCE(is_integral, 0) = 0 AND COALESCE(is_hs, 0) = 0 AND COALESCE(is_episode, 0) = 0
          AND COALESCE(filepath, '') = ''
    ''', list(series_ids))
    missing = {}
    for series_id, number in cursor.fetchall():
        missing.setdefault(series_id, set()).add(number)
    return missing


def _drop_contained_volumes(cursor, series_ids, missing_by_series):
    """Retire les tomes cochés « contenus » dans le fichier d'un autre tome."""
    from volume_coverage import contained_volume_numbers
    for series_id, numbers in contained_volume_numbers(cursor, series_ids).items():
        if series_id in missing_by_series:
            missing_by_series[series_id] -= numbers


def _drop_volumes_covered_by_completion(cursor, series_ids, missing_by_series):
    """Retire des tomes manquants ceux qu'une série complète couvre déjà.

    « Trent » : les 3 intégrales possédées couvrent les 8 tomes parus, mais les fiches
    des albums 1 à 8 restaient sans fichier et passaient pour manquantes. Les albums
    simples T01-T08 sortis sur RSS ont alors tous été téléchargés en double.
    - Complète cochée à la main : plus aucun tome manquant.
    - Complète par ses intégrales : les tomes jusqu'au nombre de tomes parus
      (bedetheque_total_volumes) sont couverts. Un tome paru depuis reste manquant.
    """
    if not series_ids:
        return
    placeholders = ','.join('?' for _ in series_ids)
    cursor.execute(f'''
        SELECT id, COALESCE(manual_complete_override, 0), COALESCE(bedetheque_complete, 0),
               COALESCE(bedetheque_complete_reason, ''), COALESCE(bedetheque_total_volumes, 0)
        FROM series WHERE id IN ({placeholders})
    ''', list(series_ids))
    for series_id, manual_complete, complete, reason, total in cursor.fetchall():
        missing = missing_by_series.get(series_id)
        if not missing:
            continue
        if manual_complete:
            missing.clear()
        elif complete and 'intégrale' in reason and total:
            missing.difference_update({n for n in missing if n <= total})


def _load_missing_for_series(cursor, series_ids):
    """{série: numéros des tomes manquants} en combinant missing_volumes, placeholders et complétude."""
    if not series_ids:
        return {}
    import json
    placeholders = ','.join('?' for _ in series_ids)
    cursor.execute(f'SELECT id, missing_volumes FROM series WHERE id IN ({placeholders})', list(series_ids))
    missing_by_series = {row[0]: set(json.loads(row[1] or '[]')) for row in cursor.fetchall()}
    # La colonne missing_volumes n'est recalculée qu'au rafraîchissement des statistiques de
    # la série: un tome ajouté depuis (nouvel album Bédéthèque) n'y figurait pas, et sa
    # sortie n'était jamais téléchargée (« Chroniques Diplomatiques » T03). Les fiches sans
    # fichier comptent donc aussi comme tomes manquants.
    for missing_series_id, numbers in _placeholder_missing_volumes(cursor, series_ids).items():
        missing_by_series.setdefault(missing_series_id, set()).update(numbers)
    _drop_contained_volumes(cursor, series_ids, missing_by_series)
    _drop_volumes_covered_by_completion(cursor, series_ids, missing_by_series)
    return missing_by_series


def process_new_monitor_files(source, items):
    """Télécharge les nouveaux fichiers qui correspondent à un tome manquant surveillé -
    ou, si l'option "upgrade qualité" est activée, à un tome DÉJÀ possédé d'une série
    surveillée dont ce nouveau fichier serait une meilleure version (voir
    _quality_upgrade_match).

    Cette voie ne lance aucune recherche: ``items`` contient exclusivement les lignes
    réellement insérées pendant le scrape courant.

    La série n'est pas recherchée ici : c'est le matching de Nouveautés
    (series_identity.match_new_items, appelé par chaque source juste avant) qui l'a trouvée.
    La surveillance vérifie seulement que la série est surveillée et que le tome manque ;
    une série trouvée par le repli approximatif part en validation.
    """
    from blueprints.library.action_history import log_action
    from blueprints.library.routes import (
        _normalize_title_for_match,
        get_db_connection,
    )
    from blueprints.library.scanner import LibraryScanner
    from blueprints.missing_monitor.downloader import (
        MissingVolumeDownloader,
        get_pending_download_state_for_series,
    )
    from blueprints.missing_monitor.routes import load_monitor_config

    stats = {'new_files': len(items), 'matched_missing': 0, 'matched_quality_upgrade': 0,
             'downloads_sent': 0, 'quality_upgrades_sent': 0, 'notifications_sent': 0,
             'skipped_pending': 0, 'queued_for_review': 0, 'metadata_refreshed': 0, 'errors': []}
    monitor_config_data = load_monitor_config()
    missing_config = monitor_config_data.get('monitor_missing_volumes', {})
    missing_enabled = missing_config.get('enabled', True)
    quality_config = monitor_config_data.get('quality_upgrade', {})
    quality_enabled = quality_config.get('enabled', False)
    if not missing_enabled and not quality_enabled:
        return stats
    action = missing_config.get('action', 'download')
    min_increase_percent = quality_config.get('min_size_increase_percent', 20)

    conn = get_db_connection()
    cursor = conn.cursor()
    # Même forme de ligne que _resolve_auto_import_series_match (routes.py) - le contrat
    # documenté par _match_series_for_auto_import ((id, library_id, library_path, title,
    # is_oneshot, library_name)) est un point d'entrée UNIQUE partagé par les deux
    # appelants ; bedetheque_url est nécessaire ici pour le repli par hint (voir plus bas)
    # mais n'a rien à voir avec ce contrat de ligne, donc récupéré séparément plutôt que
    # de réutiliser silencieusement l'index 5 pour autre chose que library_name.
    # "s.missing_volumes != '[]'" retiré du WHERE (présent à l'origine, quand cette
    # requête ne servait qu'au matching de tomes manquants): une série surveillée déjà
    # complète doit rester éligible à l'upgrade qualité de ses tomes déjà possédés.
    cursor.execute('''
        SELECT s.id, s.library_id, l.path, s.title, s.is_oneshot, l.name
        FROM series s
        JOIN libraries l ON s.library_id = l.id
        JOIN missing_volume_monitor mm ON mm.series_id = s.id
        WHERE mm.enabled = 1
    ''')
    monitored_series = cursor.fetchall()
    series_ids = [row[0] for row in monitored_series]
    placeholders = ','.join('?' for _ in series_ids)
    if series_ids:
        missing_by_series = _load_missing_for_series(cursor, series_ids)
        # Uniquement nécessaire pour l'upgrade qualité - tomes déjà possédés (tome
        # "plain", même périmètre que le matching manquant ci-dessous qui ne gère lui
        # aussi que volume_number, pas intégrale/HS/épisode).
        owned_volume_by_series_number = {}
        if quality_enabled:
            cursor.execute(f'''
                SELECT series_id, volume_number, id, file_size, resolution
                FROM volumes
                WHERE series_id IN ({placeholders}) AND volume_number IS NOT NULL AND filepath IS NOT NULL
            ''', series_ids)
            owned_volume_by_series_number = {
                (row[0], row[1]): {'id': row[2], 'file_size': row[3], 'resolution': row[4]}
                for row in cursor.fetchall()
            }
    else:
        missing_by_series = {}
        owned_volume_by_series_number = {}
    conn.close()
    monitored_by_id = {row[0]: row for row in monitored_series}
    if items:
        from series_identity import match_new_items
        match_new_items(source, items)  # sans effet si la source l'a déjà fait

    scanner = LibraryScanner()
    downloader = MissingVolumeDownloader()
    handled = set()

    for item in items:
        try:
            filename = html_module.unescape(unquote(item.get('filename') or ''))
            parsed = scanner.parse_filename(filename)
            volume_number = parsed.get('volume')
            # Hors-séries, intégrales et épisodes: ils n'ont pas de numéro de tome classique
            # mais restent des albums manquants à surveiller (ils étaient ignorés jusqu'ici).
            typed = _typed_identity(parsed) if volume_number is None else None
            if volume_number is None and typed is None:
                continue

            normalized_parsed_title = _normalize_title_for_match(parsed.get('title', ''))
            series_id = item.get('nouveautes_series_id')
            if not series_id:
                continue
            from series_identity import SURE_MATCHES
            is_sure = item.get('nouveautes_match') in SURE_MATCHES

            # Série trouvée par Nouveautés ; si elle n'est pas surveillée, on relit quand même
            # sa fiche Bédéthèque lorsque l'album est encore inconnu en base, sans télécharger.
            match = monitored_by_id.get(series_id)
            if not match:
                conn = get_db_connection()
                try:
                    row = conn.execute('SELECT title, bedetheque_url FROM series WHERE id = ?', (series_id,)).fetchone()
                finally:
                    conn.close()
                if row and row[1]:
                    series_title = row[0] or ''
                    if is_sure or _normalize_title_for_match(series_title) == normalized_parsed_title:
                        _rescan_series_bedetheque_if_unknown(
                            series_id, series_title, volume_number, typed, filename, stats, log_action
                        )
                continue

            if typed is not None:
                handled_key = (series_id, typed[0], typed[2], filename)
                if handled_key in handled:
                    continue
                handled.add(handled_key)
                _process_typed_monitor_file(source, item, filename, parsed, typed, match, series_id,
                                            match if is_sure else None, '', {}, action,
                                            downloader, stats, log_action)
                continue
            is_missing = volume_number in missing_by_series.get(series_id, set())
            if not is_missing:
                is_exact_title_match = _normalize_title_for_match(match[3]) == normalized_parsed_title
                if (is_exact_title_match or is_sure) and _rescan_series_bedetheque_if_unknown(
                        series_id, match[3], volume_number, None, filename, stats, log_action):
                    conn = get_db_connection()
                    try:
                        missing_by_series[series_id] = _load_missing_for_series(
                            conn.cursor(), [series_id]
                        ).get(series_id, set())
                    finally:
                        conn.close()
                    is_missing = volume_number in missing_by_series.get(series_id, set())
            quality_increase_percent = None
            if not is_missing:
                if not quality_enabled:
                    continue
                owned = owned_volume_by_series_number.get((series_id, volume_number))
                if not owned:
                    continue
                is_upgrade, quality_increase_percent = _quality_upgrade_match(
                    owned, parsed.get('resolution'), _item_size_bytes(source, item), min_increase_percent
                )
                if not is_upgrade:
                    continue

            identity = (series_id, volume_number)
            if identity in handled:
                continue
            handled.add(identity)

            is_exact_title_match = _normalize_title_for_match(match[3]) == normalized_parsed_title
            # Sujet lié, correction manuelle, lien Bédéthèque ou clé exacte : sûr. Le repli
            # approximatif de Nouveautés reste en validation.
            if not is_exact_title_match and not is_sure:
                from blueprints.bedetheque.auto_acquire import queue_manual_review
                candidate = _review_candidate(source, item)
                review_reason = f"Titre détecté « {parsed.get('title')} » proche mais pas identique à « {match[3]} » - correspondance de série non confirmée, à vérifier manuellement."
                if not is_missing:
                    review_reason += " (candidat upgrade qualité pour un tome déjà possédé)"
                queue_manual_review(
                    series_id, match[3], volume_number, f'Tome {volume_number}', [candidate],
                    review_reason,
                    force_candidates=True
                )
                stats['queued_for_review'] += 1
                continue

            if is_missing:
                stats['matched_missing'] += 1
            else:
                stats['matched_quality_upgrade'] += 1

            has_pack, pending_numbers = get_pending_download_state_for_series(series_id)
            if has_pack or volume_number in pending_numbers:
                stats['skipped_pending'] += 1
                continue

            # L'action "notifier au lieu de télécharger" ne s'applique qu'aux tomes
            # manquants (monitor_missing_volumes.action) - l'upgrade qualité n'a pas
            # d'équivalent "notify", elle télécharge directement dès que les deux portes
            # de _quality_upgrade_match passent (voir sa docstring).
            if is_missing and action == "notify":
                from notifications import send_notification, series_cover_path, album_card
                source_label = {"ebdz": "EBDZ", "rss": "RSS"}.get(source, "Telegram")
                source_url = (item.get("thread_url") if source == "ebdz" else item.get("link") if source == "rss" else
                              f"https://t.me/{item.get("channel", "").lstrip("@")}/{item.get("message_id")}")
                card = album_card(series_id, volume_number=volume_number, extra_lines=[
                    f"Fichier : {filename}",
                    f"Source : {source_url}" if source_url else ""])
                if card:
                    success, errors = send_notification(
                        card["message"], kind="monitor", icon="🔔", title=card["title"], tags=["books"],
                        action=f"Disponible sur {source_label}, à télécharger",
                        click=source_url or card["click"], photo_path=card["photo_path"])
                else:
                    message = f"Fichier : {filename}"
                    success, errors = send_notification(
                        message, kind="monitor", icon="🔔", title=f"{match[3]} - Tome {volume_number}", tags=["books"],
                        action=f"Disponible sur {source_label}, à télécharger",
                        click=source_url or None, photo_path=series_cover_path(series_id))
                if success:
                    stats["notifications_sent"] += 1
                    print(f"  ✓ Notification envoyée pour {match[3]} tome {volume_number}")
                else:
                    error = "; ".join(errors) or "Échec notification"
                    stats["errors"].append(error)
                    print(f"  ✗ Notification: {error}")
                continue

            success, message = _send_monitor_download(source, item, downloader, match[3], volume_number, series_id, filename)

            if success:
                stats['downloads_sent'] += 1
            else:
                stats['errors'].append(message)

            # "meme s'il y a pas d'upgrade de qualité rajoute qu'un fichier a ete mis en
            # download parce que manquant et surveillé" - même traitement que la branche
            # upgrade qualité ci-dessous (journalisé au moment du déclenchement du
            # téléchargement, succès ou échec), pour que le tableau de bord Historique
            # explique le "pourquoi" de CHAQUE téléchargement déclenché par Surveillance,
            # pas seulement les upgrades qualité.
            if is_missing:
                detail = (
                    f"Tome {volume_number} : nouveau fichier « {filename} » détecté, correspond à un tome "
                    f"manquant d'une série surveillée - téléchargement automatique déclenché."
                    if success else
                    f"Tome {volume_number} : nouveau fichier « {filename} » détecté pour un tome manquant "
                    f"d'une série surveillée, mais échec du déclenchement du téléchargement : {message}"
                )
                log_action('missing_volume_match', series_id, match[3], detail, success=success,
                            error=None if success else message)
            else:
                if success:
                    stats['quality_upgrades_sent'] += 1
                detail = (
                    f"Tome {volume_number} : nouveau fichier « {filename} » détecté comme meilleure qualité "
                    f"que le fichier possédé (+{quality_increase_percent:.0f}% de taille) - "
                    f"téléchargement automatique déclenché selon les critères de surveillance (upgrade qualité)."
                    if success else
                    f"Tome {volume_number} : candidat upgrade qualité détecté (« {filename} », "
                    f"+{quality_increase_percent:.0f}% de taille) mais échec du déclenchement du téléchargement : {message}"
                )
                log_action('quality_upgrade', series_id, match[3], detail, success=success,
                            error=None if success else message)

            print(f"  {'✓' if success else '✗'} {message}")
        except Exception as exc:
            message = f"{item.get('filename', 'fichier')}: {exc}"
            stats['errors'].append(message)
            print(f"  ✗ {message}")

    return stats
