"""
Envoi automatique des téléchargements aux clients (qBittorrent, aMule)
"""
import logging
import os
import re
import sys
import secrets
import unicodedata
from typing import Dict, List, Optional, Tuple
from flask import current_app
from urllib.parse import urlparse
import sqlite3


def _normalize_filename(text):
    """Normalise un nom de fichier pour comparaison: accents/casse neutralisés, extension
    retirée, TOUT séparateur (espace, point, tiret, parenthèses...) supprimé plutôt que
    remplacé par un espace - deux noms du même fichier ne s'écrivent presque jamais avec
    exactement la même ponctuation ("Les.Naufrages.du.Temps.T03..." vs "Naufragés du temps
    (Les) - T03...") mais leurs caractères alphanumériques, une fois mis bout à bout,
    coïncident.

    Remplace l'ancien matching par mots + indice de Jaccard (voir historique git) - celui-ci
    exigeait un réglage de seuil fragile: un titre de suivi COURT ("Série - Volume N")
    comparé à un vrai nom de release (qui porte plein de tags génériques en plus - version,
    groupe, format...) tombait souvent sous le seuil même pour le BON fichier, ce qui
    cassait l'affichage de la progression réelle (voir activity/routes.py) et laissait la
    ligne "en attente" fantôme indéfiniment. Le nom suivi est maintenant le nom de fichier
    réel du résultat (voir mark_download_pending/downloadTelegramFile), donc une comparaison
    de chaîne stricte est à la fois plus simple et plus fiable qu'un score approximatif."""
    text = unicodedata.normalize('NFD', text.lower())
    text = ''.join(c for c in text if unicodedata.category(c) != 'Mn')
    text = re.sub(r'\.(cbz|cbr|zip|rar|pdf)$', '', text)
    return re.sub(r'[^a-z0-9]+', '', text)


def _filenames_match(a, b):
    """Est-ce que `a` et `b` désignent le même fichier ? Égalité stricte après
    normalisation, ou l'un contenu dans l'autre (une release ajoute parfois un préfixe/
    suffixe - groupe, tag de version - autour du même nom de base). Volontairement PAS un
    recouvrement partiel de mots: une chaîne alphanumérique collée (voir
    _normalize_filename) qui contient réellement l'autre est un signal beaucoup plus sûr
    qu'un score de similarité, et distingue naturellement deux tomes différents de la même
    série (le numéro fait partie de la chaîne comparée, pas un mot à part qu'un seuil
    pourrait ignorer)."""
    na, nb = _normalize_filename(a), _normalize_filename(b)
    if not na or not nb:
        return False
    return na == nb or na in nb or nb in na


def _same_release_name(a, b, min_length=12):
    """Même release ? Égalité après normalisation, ou inclusion si le plus court est assez
    long pour être spécifique (un titre court comme « Thorgal 1 » ne doit pas « contenir »
    n'importe quel fichier)."""
    na, nb = _normalize_filename(a or ''), _normalize_filename(b or '')
    if not na or not nb:
        return False
    if na == nb:
        return True
    return min(len(na), len(nb)) >= min_length and (na in nb or nb in na)


def match_pending_download_by_name(client_pending_rows, item_name):
    """Technical rationale and compatibility constraints for this code path."""
    return next(
        (p for p in client_pending_rows if not p.get('client_item_id') and _filenames_match(item_name, p['title'])),
        None
    )


def find_pending_download_duplicate(title: Optional[str], series_id: Optional[int] = None,
                                    volume_number: Optional[int] = None) -> Optional[Dict]:
    """Retourne un suivi en cours (``pending``, ou ``completed``/``importing``: fini mais pas
    encore importé) qui désigne déjà ce résultat.

    Une recherche automatique peut être relancée pendant que le client traite encore
    le même fichier. Le nom réel est le signal commun aux sources; série/tome évitent
    qu'un titre générique d'une autre série bloque la recherche.
    """
    try:
        db_path = current_app.config.get('DATABASE')
        if not db_path:
            return None
        conn = sqlite3.connect(db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, title, client, series_id, volume_number "
            "FROM active_downloads WHERE status IN ('pending', 'completed', 'importing') ORDER BY id DESC"
        ).fetchall()
        conn.close()
        for row in rows:
            row_series = row['series_id']
            if series_id is not None and row_series is not None and int(row_series) != int(series_id):
                continue
            row_title = row['title'] or ''
            if title and row_title and _filenames_match(title, row_title):
                return dict(row)
            if (not title or not row_title) and series_id is not None and row_series is not None \
                    and int(row_series) == int(series_id) and row['volume_number'] == volume_number:
                return dict(row)
        return None
    except Exception as exc:
        print(f"Erreur vérification téléchargement déjà en attente: {exc}")
        return None


def log_manual_download(title: str, client: str, success: bool, message: str = '',
                         source: Optional[str] = None, source_link: Optional[str] = None,
                         tracking_id: Optional[int] = None) -> bool:
    ""
    try:
        db_path = current_app.config.get('DATABASE')
        if not db_path:
            return False

        conn = sqlite3.connect(db_path, timeout=30.0)
        cursor = conn.cursor()

        updated = False
        if tracking_id is not None:
            cursor.execute('''
                UPDATE missing_volume_downloads SET
                    success = ?, message = ?, source = ?, source_link = ?
                WHERE tracking_id = ?
            ''', (1 if success else 0, message, source, source_link, tracking_id))
            updated = cursor.rowcount > 0

        if not updated:
            cursor.execute('''
                INSERT INTO missing_volume_downloads
                (title, volume_number, client, success, message, source, source_link, tracking_id, created_at)
                VALUES (?, NULL, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ''', (title, client, 1 if success else 0, message, source, source_link, tracking_id))

        conn.commit()
        conn.close()
        return True
    except Exception as e:
        print(f"Erreur log download manuel: {e}")
        return False


TELEGRAM_RETRY_AFTER_STALLED_MINUTES = 1
# Abandon définitif après ce nombre de relances - un message Telegram structurellement
# injoignable (supprimé, canal quitté...) ne doit pas être retenté indéfiniment toutes les
# AUTO_IMPORT_FALLBACK_INTERVAL_MINUTES pour de bon.
TELEGRAM_MAX_RETRY_ATTEMPTS = 3


def mark_download_pending(title: str, client: str, series_id: Optional[int] = None,
                           volume_id: Optional[int] = None,
                           volume_number: Optional[int] = None,
                           channel: Optional[str] = None,
                           message_id: Optional[int] = None,
                           retry_count: int = 0,
                           bytes_total: Optional[int] = None,
                           client_item_id: Optional[str] = None,
                           force_replace: bool = False) -> Optional[int]:
    """Enregistre un téléchargement tout juste lancé dans active_downloads ('pending') -
    "when adding a new file whatever source. it should be automatically added to import.
    then you can poll to get its status": contrairement à missing_volume_downloads (un
    journal d'événements finaux, voir log_manual_download), une ligne ici représente un
    téléchargement EN COURS, retirée par get_pending_downloads une fois le fichier importé
    ou expirée. Retourne l'id inséré (utile à Telegram, seule source qui peut ensuite faire
    la transition pending -> completed/failed sur CETTE même ligne via son propre thread -
    voir mark_download_completed/mark_download_failed) ou None en cas d'échec.

    title: le nom de fichier RÉEL du résultat ajouté (pas un libellé "Série - Volume N"
    reconstruit) - "the name should be the file downloaded so finding the right client
    download stats is easy": c'est ce nom qui est comparé au nom que renvoie le client
    (voir _filenames_match/activity_status), une comparaison de chaîne fiable seulement si
    les deux désignent le même fichier.

    series_id/volume_id/volume_number: identité RÉELLE déjà connue au moment du clic
    (recherche/remplacement depuis une fiche série, voir searchMissingVolume côté
    library.js, ou le monitoring automatique de volumes manquants) - None pour une
    recherche libre (/search) sans contexte série/tome. Stockés tels quels plutôt que
    re-devinés plus tard: voir find_active_download_match, qui les relit une fois le
    fichier arrivé sur disque au lieu de re-parser son nom.

    channel/message_id: identité Telegram du message source (None pour tout autre
    client) - "yes relaunch and delete the stalled download from telegram": sans ça,
    rien ne permet de redemander ce même fichier à Telegram si le téléchargement meurt en
    route (voir retry_stalled_telegram_downloads), le navigateur qui a fait le clic
    initial étant la seule autre source de cette info, jamais persistée jusqu'ici.

    retry_count: reporté tel quel par retry_stalled_telegram_downloads sur la ligne
    qu'elle recrée après une relance, pour que le compteur de tentatives survive au
    remplacement de la ligne - 0 pour un tout premier lancement normal.

    bytes_total: "dans le téléchargement amule je n'ai pas l'info de la taille du
    fichier" - amulecmd ("show dl") ne rapporte QUE des comptes de parts eD2K, jamais une
    taille réelle en octets (voir _amule_status, activity/routes.py) ; le lien ed2k lui-
    même la contient en revanche (ed2k://|file|<nom>|<taille>|<hash>|/), déjà connue au
    moment de l'ajout (voir add_to_emule, emule/routes.py) - stockée ici pour que
    activity_status() puisse la restituer plus tard sans avoir à la re-parser. None pour
    tout autre client (déjà exposée nativement par leur API respective) ou si le lien
    n'a pas pu être décodé.

    client_item_id: "once you add the file to the client ask for its id so you can put in
    the db and use it later" - l'id que le CLIENT lui-même utilisera pour ce
    téléchargement (hash BitTorrent pour qBittorrent/rTorrent/Deluge, hash eD2K pour
    aMule), connu à l'ajout plutôt que redemandé au client ensuite: un magnet le contient
    déjà tel quel, un .torrent permet de le calculer nous-mêmes (voir torrent_hash.py,
    racine du projet - SHA1 du dict "info" bencodé, la définition même du hash
    BitTorrent), un lien ed2k aussi (voir add_to_emule, emule/routes.py). Stocké dès
    l'insertion pour que find_active_downloads_by_client_item_ids le retrouve par id exact
    dès le tout premier sondage - plus aucune correspondance de nom nécessaire pour ce
    téléchargement. None quand il n'a pas pu être déterminé à l'ajout (ex: rTorrent avec
    une URL de .torrent, que rTorrent télécharge lui-même sans nous en laisser une copie) -
    le lien se fait alors comme avant, par nom, au premier sondage qui le voit.

    force_replace: "Remplacer quand même" - vient d'un clic explicite sur "Rechercher un
    remplacement" pour un tome DÉJÀ possédé (searchMissingVolume/currentVolumeId côté
    library.js), jamais d'une recherche/un monitoring de tome manquant. Stocké tel quel
    sur la ligne pour survivre jusqu'à l'import (voir _build_active_download_destination,
    library/routes.py) où il fait sauter la comparaison de taille is_better_volume - la
    même dérogation que "Remplacer le fichier" (upload manuel), mais pour un remplacement
    trouvé par recherche plutôt qu'envoyé à la main."""
    try:
        db_path = current_app.config.get('DATABASE')
        if not db_path:
            return None

        # "for import there should be a database of all the downloads. this is the base
        # reference that should be used for display" - is_pack/expected_volume_count
        # calculés ICI, une seule fois, depuis `title` (le nom de fichier/release RÉEL,
        # voir docstring plus haut) plutôt que redevinés plus tard à chaque rendu de
        # /import - même parseur que _has_pack_keyword/_detect_pack_size côté
        # bedetheque/auto_acquire.py (qui calculaient déjà cette même info puis la
        # jetaient, jamais transmise jusqu'à mark_download_pending). volume_number is
        # None est un garde-fou nécessaire: un téléchargement déjà rattaché avec
        # certitude à UN tome précis (fiche série/monitoring) ne doit jamais être
        # reclassé "pack" sur la seule coïncidence qu'un mot de son nom de release y
        # ressemble.
        from blueprints.library.scanner import LibraryScanner
        parsed_pack_info = LibraryScanner.parse_filename(title)
        tome_range = LibraryScanner._parse_integral_tome_range(title)
        detected_expected_count = (tome_range[1] - tome_range[0] + 1) if tome_range else None
        is_pack = volume_number is None and (bool(parsed_pack_info.get('is_pack')) or detected_expected_count is not None)
        expected_volume_count = detected_expected_count if is_pack else None

        conn = sqlite3.connect(db_path, timeout=30.0)
        cursor = conn.cursor()
        # Si l'appelant connaît la série et le numéro mais pas encore l'id du volume,
        # résout ici le volume canonique afin que le suivi survive au renommage du fichier.
        # On garde le volume_id fourni explicitement prioritaire.
        if volume_id is None and series_id is not None and volume_number is not None:
            resolved_volume = cursor.execute(
                "SELECT id FROM volumes WHERE series_id = ? AND volume_number = ? AND COALESCE(is_bis, 0) = 0 "
                "ORDER BY CASE WHEN filepath IS NULL OR filepath = '' THEN 0 ELSE 1 END, id DESC LIMIT 1",
                (series_id, volume_number)
            ).fetchone()
            if resolved_volume:
                volume_id = resolved_volume[0]
        # process_instance_id: voir son commentaire dans config.py - identifie le
        # démarrage du process qui a posé cette ligne, pour distinguer plus tard "encore
        # en file dans CE process" de "orpheline, son thread est mort avec un précédent
        # démarrage" (retry_stalled_telegram_downloads, downloader.py).
        process_instance_id = current_app.config.get('PROCESS_INSTANCE_ID')
        # Un même résultat ne doit pas créer plusieurs suivis si le bouton/recherche a
        # été déclenché plusieurs fois avant que le client ne réponde. Le hash client est
        # le signal le plus fiable; à défaut, le nom réel + série/tome identifient le
        # même fichier suivi. On réutilise la ligne pending existante au lieu d'en créer
        # une seconde qui polluerait Import.
        existing = cursor.execute(
            "SELECT id FROM active_downloads WHERE status = 'pending' AND client = ? "
            "AND ((client_item_id IS NOT NULL AND client_item_id = ?) "
            "OR (client_item_id IS NULL AND title = ? AND COALESCE(series_id, -1) = COALESCE(?, -1) "
            "AND COALESCE(volume_number, -1) = COALESCE(?, -1))) "
            "ORDER BY id DESC LIMIT 1",
            (client, client_item_id.lower() if client_item_id else None, title, series_id, volume_number)
        ).fetchone()
        if existing:
            conn.close()
            return existing[0]

        process_instance_id = current_app.config.get('PROCESS_INSTANCE_ID')
        cursor.execute(
            "INSERT INTO active_downloads (title, client, status, series_id, volume_id, volume_number, last_progress_at, channel, message_id, retry_count, process_instance_id, bytes_total, is_pack, expected_volume_count, client_item_id, force_replace) "
            "VALUES (?, ?, 'pending', ?, ?, ?, CURRENT_TIMESTAMP, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (title, client, series_id, volume_id, volume_number, channel, message_id, retry_count, process_instance_id, bytes_total, int(is_pack), expected_volume_count, client_item_id.lower() if client_item_id else None, int(force_replace))
        )
        download_id = cursor.lastrowid

        cursor.execute(
            "INSERT INTO missing_volume_downloads (title, volume_number, client, success, message, tracking_id, created_at) "
            "VALUES (?, ?, ?, NULL, NULL, ?, CURRENT_TIMESTAMP)",
            (title, volume_number, client, download_id)
        )
        # Ce téléchargement a sa ligne d'historique : pas de doublon générique
        # (voir blueprints/library/history_fallback.py).
        from blueprints.library.history_fallback import mark_logged
        mark_logged()

        conn.commit()
        conn.close()
        # Une relance automatique (retry_count > 0) n'est pas un nouveau téléchargement.
        if not retry_count:
            from notifications import notify_download_added
            notify_download_added(title, client, series_id=series_id, volume_number=volume_number,
                                  tracking_id=download_id)
        return download_id
    except Exception as e:
        print(f"Erreur enregistrement téléchargement en attente ({client}): {e}")
        return None


def attach_series_to_pending_download(client: str, series_id: int, link: Optional[str] = None,
                                       channel: Optional[str] = None, message_id: Optional[int] = None,
                                       title: Optional[str] = None) -> bool:
    ""
    try:
        db_path = current_app.config.get('DATABASE')
        if not db_path or not series_id:
            return False
        conn = sqlite3.connect(db_path, timeout=10.0)
        if client == 'amule' and link:
            from blueprints.emule.ed2k_stats import extract_ed2k_hash
            item_id = extract_ed2k_hash(link)
            if not item_id:
                conn.close()
                return False
            cursor = conn.execute(
                "UPDATE active_downloads SET series_id = ? WHERE client = 'amule' AND client_item_id = ? "
                "AND status IN ('pending', 'completed') AND series_id IS NULL",
                (series_id, item_id.lower())
            )
        elif client == 'telegram' and channel and message_id is not None:
            cursor = conn.execute(
                "UPDATE active_downloads SET series_id = ? WHERE client = 'telegram' AND channel = ? "
                "AND message_id = ? AND status IN ('pending', 'completed') AND series_id IS NULL",
                (series_id, channel, message_id)
            )
        elif client in ('qbittorrent', 'rtorrent', 'deluge', 'vk') and title:
            # « Ajouter et télécharger » de Nouveautés envoie le fichier AVANT d'ajouter la
            # série : la ligne en attente, sans série, est retrouvée par son titre.
            cursor = conn.execute(
                "UPDATE active_downloads SET series_id = ? WHERE id = (SELECT id FROM active_downloads "
                "WHERE client = ? AND title = ? AND status IN ('pending', 'completed') AND series_id IS NULL "
                "ORDER BY id DESC LIMIT 1)",
                (series_id, client, title)
            )
        else:
            conn.close()
            return False
        conn.commit()
        updated = cursor.rowcount > 0
        conn.close()
        return updated
    except Exception as e:
        print(f"Erreur rattachement série à un téléchargement en attente ({client}): {e}")
        return False


def get_trackable_active_downloads(include_failed=False, include_terminal=False) -> List[Dict]:
    """Technical rationale and compatibility constraints for this code path."""
    try:
        db_path = current_app.config.get('DATABASE')
        if not db_path:
            return []

        conn = sqlite3.connect(db_path, timeout=30.0)
        cursor = conn.cursor()
        if include_terminal:
            statuses = (
                "('pending', 'completed', 'importing', 'failed', 'imported', 'skipped')"
                if include_failed
                else "('pending', 'completed', 'importing', 'imported', 'skipped')"
            )
        else:
            statuses = "('pending', 'completed', 'importing', 'failed')" if include_failed else "('pending', 'completed', 'importing')"
        cursor.execute(f'''
            SELECT id, title, series_id, volume_id, volume_number, is_pack, expected_volume_count,
                   client, client_item_id, client_item_name, force_replace, status,
                   is_integral, integral_number, is_hs, hs_number, is_episode, episode_number
            FROM active_downloads
            WHERE series_id IS NOT NULL
              AND status IN {statuses}
            ORDER BY created_at DESC
        ''')
        # client/client_item_id: "can the clients api tell you the location of the files
        # so it will be easier to match" - nécessaires pour retrouver, via l'API du client
        # de téléchargement (voir get_qbittorrent_torrent_names, qbittorrent/routes.py),
        # le nom RÉEL du torrent pour ce hash - un signal fiable pour relier un dossier
        # trouvé sur disque à SON téléchargement suivi sans dépendre du nom des fichiers
        # extraits (voir find_active_download_destination_by_torrent_name, library/routes.py).
        rows = [
            {'id': row_id, 'title': title, 'series_id': series_id, 'volume_id': volume_id, 'volume_number': volume_number,
             'is_pack': bool(is_pack), 'expected_volume_count': expected_volume_count,
             'client': client, 'client_item_id': client_item_id, 'client_item_name': client_item_name,
             'force_replace': bool(force_replace), 'download_status': status,
             'is_integral': bool(is_integral), 'integral_number': integral_number,
             'is_hs': bool(is_hs), 'hs_number': hs_number,
             'is_episode': bool(is_episode), 'episode_number': episode_number}
            for row_id, title, series_id, volume_id, volume_number, is_pack, expected_volume_count, client, client_item_id, client_item_name, force_replace, status,
                is_integral, integral_number, is_hs, hs_number, is_episode, episode_number
            in cursor.fetchall()
        ]
        conn.close()
        return rows
    except Exception as e:
        print(f"Erreur lecture téléchargements suivis actifs: {e}")
        return []


def get_pending_download_state_for_series(series_id: int):
    ""
    try:
        db_path = current_app.config.get('DATABASE')
        if not db_path:
            return False, set()
        conn = sqlite3.connect(db_path, timeout=30.0)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT is_pack, volume_number FROM active_downloads WHERE series_id = ? AND status = 'pending'",
            (series_id,)
        )
        rows = cursor.fetchall()
        conn.close()
        has_pending_pack = any(is_pack for is_pack, _ in rows)
        pending_volume_numbers = {vn for _, vn in rows if vn is not None}
        return has_pending_pack, pending_volume_numbers
    except Exception as e:
        print(f"Erreur vérification téléchargements en attente pour série #{series_id}: {e}")
        return False, set()


def match_filename_against_trackable_downloads(filename: str, rows: List[Dict]) -> Optional[Dict]:
    """Matching pur Python (voir _filenames_match) contre une liste déjà chargée (voir
    get_trackable_active_downloads) - retourne {'series_id':, 'volume_id':,
    'volume_number':} ou None, sans toucher la DB."""
    normalized_filename = _normalize_filename(filename)
    if not normalized_filename:
        return None
    for row in rows:
        normalized_title = row.get('_normalized_title')
        if normalized_title is None:
            normalized_title = _normalize_filename(row['title'])
        # Le titre suivi est souvent celui du résultat de recherche (« …Int.Integrale.05… »),
        # différent du nom réel du torrent/fichier : le nom appris du client sert aussi.
        normalized_client_name = row.get('_normalized_client_item_name')
        if normalized_client_name is None:
            normalized_client_name = _normalize_filename(row.get('client_item_name') or '')
        if any(
            candidate and (
                candidate == normalized_filename
                or candidate in normalized_filename
                or normalized_filename in candidate
            )
            for candidate in (normalized_title, normalized_client_name)
        ):
            return {
                'tracking_id': row['id'], 'series_id': row['series_id'],
                'volume_id': row['volume_id'], 'volume_number': row['volume_number'],
                'force_replace': row.get('force_replace', False),
            }
    return None


def prepare_trackable_downloads_for_matching(rows: List[Dict]) -> List[Dict]:
    """Normalise chaque titre une fois avant de comparer beaucoup de fichiers.

    Le scan d'Import compare des centaines de fichiers à des centaines de lignes.
    Conserver la clé sur chaque ligne évite de la recalculer à chaque paire, tout en
    préservant l'ordre et les règles du premier match de la fonction ci-dessus.
    """
    for row in rows:
        row['_normalized_title'] = _normalize_filename(row['title'])
        row['_normalized_client_item_name'] = _normalize_filename(row.get('client_item_name') or '')
    return rows


def find_active_downloads_by_client_item_ids(client: str, client_item_ids) -> Dict[str, Dict]:
    """"you have all the information already in the database. so no need to do any
    fuzzy-matching" - une fois qu'un item client a été relié une première fois à sa ligne
    active_downloads par correspondance de nom (voir set_active_download_client_item_id,
    seul chemin qui écrit client_item_id), tous les sondages suivants le retrouvent par CET
    id exact - plus aucune comparaison de nom nécessaire pour ce téléchargement.

    Version par lot (un seul aller-retour DB pour tous les items d'un client à chaque
    appel de /api/activity/status) plutôt qu'une connexion SQLite par item - la version
    précédente ouvrait une connexion par item à chaque appel, un N+1 inutile pour un
    client qui suit plusieurs téléchargements à la fois. Retourne un dict
    client_item_id (minuscule) -> {'tracking_id':, 'series_id':, 'volume_number':,
    'series_title':}, uniquement pour les ids réellement reliés (absent du dict = jamais
    relié, cas normal du tout premier sondage après l'ajout - voir activity_status, qui
    retombe alors sur la correspondance de nom UNE fois, puis persiste ce lien).

    Comparaison insensible à la casse (normalisée en minuscules des deux côtés, voir
    set_active_download_client_item_id): qBittorrent/Deluge rapportent leurs hash en
    minuscules, rTorrent en MAJUSCULES, amulecmd en MAJUSCULES aussi - une comparaison de
    chaîne stricte aurait fait rater le lien pour rTorrent/aMule alors même que c'est
    exactement le même id."""
    result: Dict[str, Dict] = {}
    ids = [cid.lower() for cid in client_item_ids if cid]
    if not ids:
        return result
    try:
        db_path = current_app.config.get('DATABASE')
        if not db_path:
            return result
        conn = sqlite3.connect(db_path, timeout=30.0)
        cursor = conn.cursor()
        placeholders = ','.join('?' for _ in ids)
        cursor.execute(
            f"SELECT ad.client_item_id, ad.id, ad.series_id, ad.volume_number, ad.created_at, s.title, s.is_oneshot, "
            f"ad.is_integral, ad.integral_number, ad.is_hs, ad.hs_number, ad.is_episode, ad.episode_number, "
            f"sv.id, sv.special_label "
            f"FROM active_downloads ad LEFT JOIN series s ON s.id = ad.series_id "
            f"LEFT JOIN volumes sv ON sv.id = ad.volume_id AND ad.volume_number IS NULL "
            f"AND COALESCE(sv.is_special, 0) = 1 "
            f"WHERE ad.client = ? AND LOWER(ad.client_item_id) IN ({placeholders})",
            (client, *ids)
        )
        for row in cursor.fetchall():
            (client_item_id, tracking_id, series_id, volume_number, created_at, series_title, is_oneshot,
             is_integral, integral_number, is_hs, hs_number, is_episode, episode_number,
             special_volume_id, special_label) = row
            result[client_item_id.lower()] = {
                'tracking_id': tracking_id, 'priority': 0, 'series_id': series_id,
                'volume_number': volume_number, 'series_title': series_title, 'created_at': created_at,
                'is_oneshot': bool(is_oneshot),
                'is_integral': bool(is_integral), 'integral_number': integral_number,
                'is_hs': bool(is_hs), 'hs_number': hs_number,
                'is_episode': bool(is_episode), 'episode_number': episode_number,
                'is_special': special_volume_id is not None, 'volume_id': special_volume_id,
                'special_label': special_label,
            }
        if result:
            try:
                by_tracking = {entry['tracking_id']: entry for entry in result.values()}
                marks = ','.join('?' for _ in by_tracking)
                for tracking_id, priority in cursor.execute(
                    f"SELECT id, COALESCE(priority, 0) FROM active_downloads WHERE id IN ({marks})",
                    tuple(by_tracking)
                ):
                    by_tracking[tracking_id]['priority'] = priority
            except sqlite3.OperationalError:
                pass  # base sans la colonne priority (pas encore migrée)
        conn.close()
    except Exception as e:
        print(f"Erreur recherche téléchargements par id client ({client}): {e}")
    return result


def set_active_download_client_item_id(tracking_id: int, client_item_id: str) -> None:
    """Persiste l'id que le CLIENT lui-même utilise pour ce téléchargement (hash de
    torrent qBittorrent/rTorrent/Deluge, hash eD2K aMule) - voir
    find_active_downloads_by_client_item_ids, le seul lien qui permet ensuite de le
    retrouver sans ressemblance de nom. Appelée une seule fois, juste après la toute
    première correspondance de nom réussie pour ce téléchargement (activity_status).
    Normalisé en minuscules au stockage - voir find_active_downloads_by_client_item_ids."""
    try:
        db_path = current_app.config.get('DATABASE')
        if not db_path or not client_item_id:
            return
        conn = sqlite3.connect(db_path, timeout=30.0)
        conn.execute("UPDATE active_downloads SET client_item_id = ? WHERE id = ?", (client_item_id.lower(), tracking_id))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Erreur enregistrement id client pour le téléchargement suivi #{tracking_id}: {e}")


def find_active_download_match(filename: str) -> Optional[Dict]:
    """Cherche, parmi les active_downloads porteurs d'un series_id réel, celui dont le nom
    de fichier suivi désigne le même fichier que `filename` (voir _filenames_match) -
    retourne {'series_id':, 'volume_id':, 'volume_number':} ou None. Statut ignoré (pas
    seulement 'pending'): l'import automatique (scheduler.py) peut tourner AVANT que
    scan_import_directory n'ait eu l'occasion de nettoyer la ligne via
    clear_pending_downloads_by_filenames, une ligne déjà 'completed' reste donc un signal
    valable.

    "get the volume number and album name not from a matching but from when the file was
    added" - à utiliser en PRIORITÉ sur la re-dérivation par titre parsé
    (_match_series_for_auto_import côté routes.py): on connaissait déjà la bonne série (et
    le tome) avec certitude au moment du téléchargement, inutile de re-deviner depuis un nom
    de fichier de release potentiellement ambigu une fois le fichier arrivé sur disque.

    Pour un appel isolé (un seul fichier) - voir get_trackable_active_downloads/
    match_filename_against_trackable_downloads pour un appel en boucle sur plusieurs
    fichiers, qui ne doit charger cette liste qu'une seule fois."""
    return match_filename_against_trackable_downloads(filename, get_trackable_active_downloads())


def find_active_download_row_id(filename: str) -> Optional[int]:
    """Comme find_active_download_match, mais SANS filtrer sur series_id IS NOT NULL -
    une ligne active_downloads existe TOUJOURS pour un téléchargement lancé depuis cette
    app (mark_download_pending est appelé à chaque fois que log_manual_download l'est
    aussi, y compris avec series_id=None pour une recherche libre /search sans contexte
    série). Sert uniquement à retrouver l'id à corriger pour POST /api/activity/
    update-tracking quand aucune série n'était encore connue - find_active_download_match/
    _destination restent la référence pour tout le reste (série/tome déjà CONNUS avec
    certitude, qui eux exigent series_id IS NOT NULL)."""
    try:
        db_path = current_app.config.get('DATABASE')
        if not db_path:
            return None
        conn = sqlite3.connect(db_path, timeout=30.0)
        cursor = conn.cursor()
        cursor.execute('''
            SELECT id, title FROM active_downloads
            ORDER BY created_at DESC
        ''')
        rows = cursor.fetchall()
        conn.close()
        for row_id, title in rows:
            if _filenames_match(title, filename):
                return row_id
        return None
    except Exception as e:
        print(f"Erreur résolution id de suivi téléchargement: {e}")
        return None


def update_active_download_tracking(
    download_id: int, series_id: int, volume_number,
    is_integral: bool = False, integral_number=None,
    is_hs: bool = False, hs_number=None,
    is_episode: bool = False, episode_number=None,
    is_special: bool = False, special_volume_id=None,
) -> bool:
    """Corrige la série/le tome suivis pour un téléchargement encore en cours (actif chez
    un client ou juste 'pending', voir mark_download_pending) - "je voudrais pouvoir
    editer les volumes et album dans l'import meme quand c'est pas terminé": jusqu'ici
    seul un fichier déjà arrivé sur disque (importFiles) pouvait être réassigné, un
    téléchargement encore en cours gardait la série/le tome (éventuellement erronés)
    connus au moment du clic "Ajouter" jusqu'à son arrivée. volume_id repart à NULL: pas
    de tome précis en base à rattacher avec certitude tant que le fichier n'existe pas
    (même raison que mark_download_pending) - seul volume_number, relu par
    apply_tracked_volume_and_gate une fois le fichier sur disque, est corrigé ici.

    "pourquoi je ne peux pas choisir intégrale, seulement le tome normal" - le correctif
    ne proposait jusqu'ici que volume_number (tome classique), aucun moyen de marquer ce
    téléchargement encore en cours comme une Intégrale/HS/Épisode - exactement le même
    jeu de champs que volumes.is_integral/integral_number/is_hs/hs_number/is_episode/
    episode_number (voir buildVolumeOverride côté import.js pour la correction équivalente
    d'un fichier déjà arrivé). volume_id reste NULL dans ces 3 cas (pas de numéro de tome
    classique à rattacher), même raisonnement que ci-dessus."""
    try:
        db_path = current_app.config.get('DATABASE')
        if not db_path:
            return False
        conn = sqlite3.connect(db_path, timeout=30.0)
        volume_id = None
        # « Herr Doktor : je peux pas choisir spéciaux dans corriger la série » - un spécial
        # n'a ni numéro ni type propre dans active_downloads : on rattache directement son
        # id (volume_id), relu par _build_active_download_destination à l'import.
        if is_special:
            row = conn.execute(
                "SELECT id FROM volumes WHERE id = ? AND series_id = ? AND COALESCE(is_special, 0) = 1",
                (special_volume_id, series_id)
            ).fetchone()
            if not row:
                conn.close()
                return False
            conn.execute(
                "UPDATE active_downloads SET series_id = ?, volume_id = ?, volume_number = NULL, "
                "is_integral = 0, integral_number = NULL, is_hs = 0, hs_number = NULL, "
                "is_episode = 0, episode_number = NULL WHERE id = ?",
                (series_id, row[0], download_id)
            )
            conn.commit()
            conn.close()
            return True
        if series_id is not None and volume_number is not None and not (is_integral or is_hs or is_episode):
            volume_row = conn.execute(
                "SELECT id FROM volumes WHERE series_id = ? AND volume_number = ? AND COALESCE(is_bis, 0) = 0 "
                "ORDER BY CASE WHEN filepath IS NULL OR filepath = '' THEN 0 ELSE 1 END, id DESC LIMIT 1",
                (series_id, volume_number)
            ).fetchone()
            if volume_row:
                volume_id = volume_row[0]
        conn.execute(
            "UPDATE active_downloads SET series_id = ?, volume_id = ?, volume_number = ?, "
            "is_integral = ?, integral_number = ?, is_hs = ?, hs_number = ?, "
            "is_episode = ?, episode_number = ? WHERE id = ?",
            (series_id, volume_id, None if (is_integral or is_hs or is_episode) else volume_number,
             int(bool(is_integral)), integral_number, int(bool(is_hs)), hs_number,
             int(bool(is_episode)), episode_number, download_id)
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        print(f"Erreur correction du suivi téléchargement #{download_id}: {e}")
        return False


def _set_pending_download_status(download_id: int, status: str) -> None:
    if not download_id:
        return
    try:
        db_path = current_app.config.get('DATABASE')
        if not db_path:
            return
        conn = sqlite3.connect(db_path, timeout=30.0)
        conn.execute(
            "UPDATE active_downloads SET status = ?, completed_at = CURRENT_TIMESTAMP WHERE id = ?",
            (status, download_id)
        )
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Erreur mise à jour statut téléchargement #{download_id}: {e}")


def mark_download_completed(download_id: Optional[int]) -> None:
    """Transition pending -> completed pour UNE ligne précise (voir mark_download_pending)
    - utilisée par Telegram, seule source dont le thread de téléchargement connaît la fin
    réelle de l'opération (les autres clients sont fire-and-forget côté app: le fichier
    "complété" est détecté indirectement par get_pending_downloads via l'import réussi).

    Aussi utilisée pour REVENIR en arrière depuis 'importing' (voir mark_download_importing)
    quand la tentative d'import de ce fichier précis échoue - le fichier reste sur place,
    'completed' ("waiting to import") est le bon état pour qu'un prochain passage le
    reprenne, plutôt que de le laisser bloqué en 'importing' pour de bon."""
    _promote_multi_file_torrent(download_id)
    record_client_download_files(download_id)
    _set_pending_download_status(download_id, 'completed')


def _promote_multi_file_torrent(download_id: Optional[int]) -> None:
    """Un torrent qBittorrent à plusieurs fichiers est un pack, même si son nom ne l'annonce
    pas (« Sambre.1-17+HS »). Marqué au passage « terminé »: sinon le premier fichier arrivé
    par Syncthing était importé seul, comme un album unique, avant que les autres
    n'apparaissent. Best-effort: sans réponse du client, le téléchargement garde son état."""
    if download_id is None:
        return
    try:
        db_path = current_app.config.get('DATABASE')
        conn = sqlite3.connect(db_path, timeout=30.0)
        try:
            row = conn.execute(
                'SELECT status, client, client_item_id, is_pack, volume_number FROM active_downloads WHERE id = ?',
                (download_id,)).fetchone()
            if not row or row[0] != 'pending' or row[1] != 'qbittorrent' or row[3] or row[4] is not None or not row[2]:
                return
            from blueprints.qbittorrent.routes import get_qbittorrent_torrent_file_count
            count = get_qbittorrent_torrent_file_count(row[2])
            if count and count > 1:
                conn.execute('UPDATE active_downloads SET is_pack = 1 WHERE id = ?', (download_id,))
                conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        print(f"Erreur détection de pack du téléchargement #{download_id}: {exc}")


def _ensure_download_files_table(conn) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS active_download_files (
        download_id INTEGER NOT NULL,
        relative_path TEXT NOT NULL,
        size INTEGER,
        recorded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (download_id, relative_path)
    )""")


# Dernière tentative (time.time()) par téléchargement dont le client n'a pas donné sa liste
# de fichiers : ne pas réinterroger qBittorrent à chaque passage de l'import automatique.
_DOWNLOAD_FILES_RETRY_SECONDS = 600
_download_files_attempts: Dict[int, float] = {}


def record_client_download_files(download_id: Optional[int]) -> bool:
    """Enregistre la liste des fichiers que le client a réellement téléchargés pour ce suivi
    (chemin relatif au dossier de sauvegarde, taille exacte). Le nom d'un torrent ou de ses
    fichiers n'a souvent aucun rapport avec le titre suivi : avec cette liste, /import et
    l'import automatique savent quels fichiers appartiennent à ce téléchargement sans
    comparer de noms. Gardée en base parce que le torrent peut disparaître du client (seedbox
    nettoyée) avant l'import. qBittorrent seulement pour l'instant. Best-effort : False si
    rien n'a pu être enregistré."""
    import time
    if download_id is None:
        return False
    try:
        db_path = current_app.config.get('DATABASE')
        if not db_path:
            return False
        conn = sqlite3.connect(db_path, timeout=30.0)
        try:
            _ensure_download_files_table(conn)
            if conn.execute('SELECT 1 FROM active_download_files WHERE download_id = ? LIMIT 1',
                            (download_id,)).fetchone():
                return True
            row = conn.execute('SELECT client, client_item_id, title FROM active_downloads WHERE id = ?',
                               (download_id,)).fetchone()
        finally:
            conn.close()
        if not row:
            return False
        if row[0] == 'amule':
            # Un lien eD2K désigne un seul fichier, et le titre suivi est son nom exact.
            # Taille inconnue ici: l'import attend que la taille ne bouge plus.
            title = os.path.basename((row[2] or '').strip())
            if not title:
                return False
            files = [{'name': title, 'size': None}]
        elif row[0] == 'qbittorrent' and row[1]:
            _download_files_attempts[download_id] = time.time()
            from blueprints.qbittorrent.routes import get_qbittorrent_torrent_files
            files = get_qbittorrent_torrent_files(row[1])
            if not files:
                return False
        else:
            return False
        conn = sqlite3.connect(db_path, timeout=30.0)
        try:
            _ensure_download_files_table(conn)
            conn.executemany(
                'INSERT OR IGNORE INTO active_download_files (download_id, relative_path, size) VALUES (?, ?, ?)',
                [(download_id, f['name'], f.get('size')) for f in files],
            )
            conn.commit()
        finally:
            conn.close()
        _download_files_attempts.pop(download_id, None)
        return True
    except Exception as exc:
        print(f"Erreur enregistrement des fichiers du téléchargement #{download_id}: {exc}")
        return False


def record_local_download_file(download_id: Optional[int], relative_path: str, size: Optional[int]) -> None:
    """Enregistre le fichier qu'un téléchargement géré par Bullarr lui-même (Telegram) vient
    d'écrire: chemin relatif à son dossier d'import et taille exacte. Best-effort."""
    if download_id is None or not relative_path:
        return
    try:
        conn = sqlite3.connect(current_app.config['DATABASE'], timeout=30.0)
        try:
            _ensure_download_files_table(conn)
            conn.execute(
                'INSERT OR IGNORE INTO active_download_files (download_id, relative_path, size) VALUES (?, ?, ?)',
                (download_id, relative_path, size),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        print(f"Erreur enregistrement du fichier du téléchargement #{download_id}: {exc}")


def record_missing_download_files(downloads) -> None:
    """Rattrapage : enregistre la liste des fichiers des téléchargements qBittorrent terminés
    qui n'en ont pas encore (terminés avant l'existence de cette liste, ou passés à
    « terminé » sans mark_download_completed). Chaque échec attend
    _DOWNLOAD_FILES_RETRY_SECONDS avant un nouvel essai."""
    import time
    candidates = [
        d['id'] for d in downloads or []
        # aMule: le nom du fichier est connu dès l'ajout (lien eD2K), et un fichier aMule
        # peut être importé sans jamais passer par « terminé » (découvert sur le disque
        # alors que le suivi est encore en attente): enregistré quel que soit le statut.
        if (d.get('client') == 'amule' and d.get('download_status') in ('pending', 'completed', 'importing'))
        or (d.get('client') == 'qbittorrent' and d.get('client_item_id')
            and d.get('download_status') in ('completed', 'importing'))
    ]
    if not candidates:
        return
    recorded = get_recorded_download_files(candidates)
    now = time.time()
    for download_id in candidates:
        if download_id in recorded:
            continue
        if now - _download_files_attempts.get(download_id, 0) < _DOWNLOAD_FILES_RETRY_SECONDS:
            continue
        record_client_download_files(download_id)


def get_recorded_download_files(download_ids) -> Dict[int, List[Dict]]:
    """{download_id: [{'relative_path', 'size'}]} pour les suivis dont la liste des fichiers
    est connue (voir record_client_download_files). Lecture seule, sans appel au client."""
    ids = sorted({int(i) for i in (download_ids or []) if i is not None})
    if not ids:
        return {}
    try:
        db_path = current_app.config.get('DATABASE')
        if not db_path:
            return {}
        conn = sqlite3.connect(db_path, timeout=30.0)
        try:
            _ensure_download_files_table(conn)
            placeholders = ','.join('?' for _ in ids)
            rows = conn.execute(
                f'SELECT download_id, relative_path, size FROM active_download_files '
                f'WHERE download_id IN ({placeholders}) ORDER BY download_id, relative_path', ids
            ).fetchall()
        finally:
            conn.close()
    except Exception as exc:
        print(f"Erreur lecture des fichiers de téléchargements suivis: {exc}")
        return {}
    result: Dict[int, List[Dict]] = {}
    for download_id, relative_path, size in rows:
        result.setdefault(download_id, []).append({'relative_path': relative_path, 'size': size})
    return result


def mark_download_importing(download_id: Optional[int]) -> None:
    """"it should have in db the all cycle of importing: sent to client, downloading,
    waiting to import, importing and imported" - jusqu'ici active_downloads.status ne
    couvrait déjà que 'pending' (sent to client / downloading, indistincts faute de
    signal de progression fiable pour tous les clients hors Telegram - voir
    update_download_progress) et 'completed' (waiting to import: fichier confirmé sur
    disque, voir clear_pending_downloads_by_filenames/mark_download_completed), sans
    aucune trace du moment où CE fichier précis est activement en train d'être traité par
    _execute_import_batch (routes.py) - une conversion PDF peut prendre plusieurs minutes
    (CLAUDE.md) pendant lesquelles le suivi semblait juste "en attente" comme n'importe
    quel autre fichier pas encore repris. Posé juste avant le traitement réel de ce
    fichier (une fois le verrou d'import déjà tenu), remis à 'completed' si CET essai
    précis échoue (voir le bloc except de _execute_import_batch) pour ne jamais rester
    bloqué en 'importing' si le fichier doit être retenté plus tard."""
    _set_pending_download_status(download_id, 'importing')


def mark_download_imported(download_id: Optional[int]) -> None:
    """Technical rationale and compatibility constraints for this code path."""
    _set_pending_download_status(download_id, 'imported')


def mark_download_skipped(download_id: Optional[int]) -> None:
    """Pendant de mark_download_imported pour un doublon reconnu et volontairement
    ignoré (voir _maybe_complete_tracking_after_move, routes.py, paramètre outcome=
    'skipped') - "add an explicit import result state... skipped, cancelled". Avant
    cette distinction, ce cas réutilisait 'imported' par commodité (le fichier n'a
    pourtant RIEN importé de nouveau, un exemplaire équivalent ou meilleur était déjà
    possédé) - même philosophie no-expiry que 'imported'/'completed'/'failed' (voir
    get_pending_downloads): garde une trace distincte plutôt que de disparaître ou de
    se faire passer pour un import réel."""
    _set_pending_download_status(download_id, 'skipped')


def reconcile_stale_active_downloads() -> int:
    """Technical rationale and compatibility constraints for this code path."""
    try:
        from blueprints.library.scanner import LibraryScanner

        db_path = current_app.config.get('DATABASE')
        if not db_path:
            return 0
        conn = sqlite3.connect(db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        # Correspondance exacte d'abord (volume_id ou volume_number déjà renseigné, ou
        # one-shot sans numéro) - identique à l'ancienne requête SQL pure, gère la
        # majorité des cas sans avoir à reparser le moindre titre.
        cursor.execute('''
            SELECT ad.id FROM active_downloads ad
            LEFT JOIN series s ON s.id = ad.series_id
            WHERE ad.status IN ('importing')
              AND EXISTS (
                SELECT 1 FROM volumes v
                WHERE (v.id = ad.volume_id
                       OR (v.series_id = ad.series_id
                           AND (v.volume_number = ad.volume_number
                                OR (ad.volume_number IS NULL AND s.is_oneshot = 1))))
                  AND v.filepath IS NOT NULL AND v.filepath != ''
              )
        ''')
        matched_ids = {row['id'] for row in cursor.fetchall()}

        # Repli (3): candidats restants sans volume_number stocké, sur une série non
        # one-shot (déjà couverte ci-dessus) - reparse le titre avant de retenter le
        # même croisement contre volumes.
        cursor.execute('''
            SELECT ad.id, ad.title, ad.series_id FROM active_downloads ad
            LEFT JOIN series s ON s.id = ad.series_id
            WHERE ad.status IN ('importing')
              AND ad.volume_number IS NULL AND ad.volume_id IS NULL
              AND (s.is_oneshot IS NULL OR s.is_oneshot = 0)
        ''')
        for row in cursor.fetchall():
            if row['id'] in matched_ids:
                continue
            parsed = LibraryScanner.parse_filename(row['title'] or '')
            # Technical rationale retained for maintainability.
            if parsed.get('volume') is not None:
                owned = cursor.execute(
                    "SELECT 1 FROM volumes WHERE series_id = ? AND volume_number = ? "
                    "AND filepath IS NOT NULL AND filepath != ''",
                    (row['series_id'], parsed['volume'])
                ).fetchone()
            elif parsed.get('is_integral'):
                owned = cursor.execute(
                    "SELECT 1 FROM volumes WHERE series_id = ? AND is_integral = 1 "
                    "AND integral_number IS ? AND filepath IS NOT NULL AND filepath != ''",
                    (row['series_id'], parsed.get('integral_number'))
                ).fetchone()
            elif parsed.get('is_hs'):
                owned = cursor.execute(
                    "SELECT 1 FROM volumes WHERE series_id = ? AND is_hs = 1 "
                    "AND hs_number IS ? AND filepath IS NOT NULL AND filepath != ''",
                    (row['series_id'], parsed.get('hs_number'))
                ).fetchone()
            elif parsed.get('is_episode'):
                owned = cursor.execute(
                    "SELECT 1 FROM volumes WHERE series_id = ? AND is_episode = 1 "
                    "AND episode_number IS ? AND filepath IS NOT NULL AND filepath != ''",
                    (row['series_id'], parsed.get('episode_number'))
                ).fetchone()
            else:
                owned = None
            if owned:
                matched_ids.add(row['id'])

        if not matched_ids:
            conn.close()
            return 0

        cursor.executemany(
            "UPDATE active_downloads SET status = 'imported', completed_at = CURRENT_TIMESTAMP WHERE id = ?",
            [(i,) for i in matched_ids]
        )
        conn.commit()
        conn.close()
        return len(matched_ids)
    except Exception as e:
        print(f"Erreur réconciliation des téléchargements déjà importés: {e}")
        return 0


def update_download_progress(download_id: Optional[int], bytes_downloaded: int, bytes_total: Optional[int]) -> None:
    """Met à jour la progression d'un téléchargement 'pending' ("import avec telegram
    essaie de monitorer le status de telechargement") - seule source aujourd'hui:
    download_channel_file_background (telegram_channels/scraper.py) via le
    progress_callback de Telethon, appelé très fréquemment (une fois par chunk reçu) et
    déjà throttlé côté appelant avant d'arriver ici (pas la peine de re-throttler en plus
    dans cette fonction). Best-effort silencieux: une écriture de progression ratée ne
    doit jamais faire échouer le téléchargement lui-même."""
    if download_id is None:
        return
    try:
        db_path = current_app.config.get('DATABASE')
        if not db_path:
            return
        conn = sqlite3.connect(db_path, timeout=30.0)
        # last_progress_at: rafraîchi à chaque VRAIE progression (voir throttling côté
        # appelant, ~1 fois par % reçu) - le battement de cœur qui distingue "encore actif"
        # de "probablement mort", voir get_pending_downloads/config.py.
        conn.execute(
            "UPDATE active_downloads SET bytes_downloaded = ?, bytes_total = ?, last_progress_at = CURRENT_TIMESTAMP "
            "WHERE id = ? AND status = 'pending'",
            (bytes_downloaded, bytes_total, download_id)
        )
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Erreur mise à jour progression téléchargement #{download_id}: {e}")


def refresh_download_heartbeat(download_id: Optional[int]) -> None:
    """Technical rationale and compatibility constraints for this code path."""
    if download_id is None:
        return
    try:
        db_path = current_app.config.get('DATABASE')
        if not db_path:
            return
        conn = sqlite3.connect(db_path, timeout=30.0)
        conn.execute(
            "UPDATE active_downloads SET last_progress_at = CURRENT_TIMESTAMP WHERE id = ? AND status = 'pending'",
            (download_id,)
        )
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Erreur rafraîchissement téléchargement #{download_id}: {e}")


def clear_pending_downloads_by_tracking_ids(tracking_ids) -> None:
    """Marque comme terminé les suivis dont un fichier a été retrouvé par son
    ``destination.tracking_id``. Le nom local peut différer après extraction/renommage.

    Appelée en synchrone DANS /api/import/scan (voir scan_import_directory) - donc dans le
    chemin que l'utilisateur attend pour que /import s'affiche. "Import can not load" avec
    un gros lot de téléchargements en cours: un import automatique qui écrit pendant
    plusieurs minutes tient le verrou d'écriture SQLite tout du long, et ce best-effort
    (résultat jeté de toute façon en cas d'échec, voir le except ci-dessous) attendait
    jusqu'à 30s de ce même timeout avant d'abandonner - confirmé en pratique
    ("database is locked" loggé pendant un import automatique long). Le prochain scan
    (Actualiser, ou le sondage suivant) réessaiera de lui-même : un délai court fait
    échouer vite plutôt que de bloquer toute la page pour un résultat qui sera de toute
    façon ignoré."""
    ids = sorted({int(i) for i in (tracking_ids or []) if i is not None})
    if not ids:
        return
    try:
        db_path = current_app.config.get('DATABASE')
        if not db_path:
            return
        conn = sqlite3.connect(db_path, timeout=3.0)
        placeholders = ','.join('?' for _ in ids)
        conn.execute(
            f"UPDATE active_downloads SET status = 'completed', completed_at = CURRENT_TIMESTAMP "
            f"WHERE status = 'pending' AND id IN ({placeholders})", ids
        )
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Erreur nettoyage des téléchargements suivis: {e}")


def clear_pending_downloads_by_filenames(filenames: List[str]) -> None:
    """"dans import naufrage du temps alors que cest fini" - une ligne "en attente"
    (active_downloads) ne se videait jusqu'ici que par correspondance floue avec un
    fichier déjà IMPORTÉ (import_history_files, voir get_pending_downloads) - mais un
    fichier qui vient tout juste d'apparaître sur le disque (scan_import_directory) n'est
    pas forcément déjà importé, il peut attendre une assignation manuelle un bon moment.
    Pendant toute cette fenêtre, il était compté DEUX FOIS sur /import: une fois comme
    fichier normal à importer, une fois comme téléchargement "en attente" fantôme.

    Le téléchargement d'un fichier est terminé dès qu'un fichier RÉEL existe pour le
    représenter, que ce fichier ait déjà été importé ou non - appelée avec la liste
    complète des noms de fichiers vus au scan (un seul aller-retour DB pour tous, plutôt
    qu'un par fichier: cette fonction tourne à chaque scan, déclenché uniquement par un
    clic explicite "Actualiser" côté /import - plus de sondage automatique)."""
    if not filenames:
        return
    try:
        db_path = current_app.config.get('DATABASE')
        if not db_path:
            return
        # timeout court: même raisonnement que clear_pending_downloads_by_tracking_ids
        # ci-dessus - appelée depuis _extract_archive_containers, dans le chemin
        # synchrone de /api/import/scan, pour un résultat best-effort de toute façon jeté
        # en cas d'échec.
        conn = sqlite3.connect(db_path, timeout=3.0)
        cursor = conn.cursor()
        cursor.execute("SELECT id, title FROM active_downloads WHERE status = 'pending'")
        rows = cursor.fetchall()
        if not rows:
            conn.close()
            return

        for download_id, title in rows:
            matched = any(_filenames_match(title, filename) for filename in filenames)
            if matched:
                cursor.execute(
                    "UPDATE active_downloads SET status = 'completed', completed_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (download_id,)
                )
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Erreur nettoyage téléchargements en attente pour fichiers scannés: {e}")


def clear_pending_download_by_title(archive_filename: str) -> None:
    """Variante à un seul nom (voir clear_pending_downloads_by_filenames) - utilisée par
    _extract_archive_containers juste après extraction d'une archive, où il n'y a
    qu'un seul nom d'archive à comparer."""
    try:
        clear_pending_downloads_by_filenames([archive_filename])
    except Exception as e:
        print(f"Erreur nettoyage téléchargement en attente pour l'archive extraite '{archive_filename}': {e}")


def mark_download_failed(download_id: Optional[int]) -> None:
    """Voir mark_download_completed - pendant symétrique pour un échec."""
    _set_pending_download_status(download_id, 'failed')


# "il faut que les pending soient retires par leur activite naturelle, si le fichier
# est supprime ou en echec alors son etat ne doit plus etre en pending [...] je ne
# veux pas d'auto-expiration" - nombre de sondages consecutifs (voir activity_status,
# activity/routes.py) sans que le client ne rapporte plus l'item lie avant de conclure
# a un vrai abandon. Signal d'ACTIVITE reelle (le client a repondu et ne connait plus
# cet item), jamais un age: un client hors-ligne/en erreur ne compte jamais comme une
# absence (voir error is None dans activity_status) et un item qui reapparait remet le
# compteur a zero. >1 pour tolerer un sondage isole rate (redemarrage bref du client)
# sans declencher un faux abandon.
CLIENT_ABSENCE_FAILURE_THRESHOLD = 3


def reset_client_absence_streak(download_id: Optional[int]) -> None:
    """Remet a zero le compteur d'absences consecutives d'une ligne (voir
    CLIENT_ABSENCE_FAILURE_THRESHOLD) - appelee des que le client confirme a nouveau
    la presence de l'item lie, meme une seule fois apres une ou plusieurs absences."""
    if not download_id:
        return
    try:
        db_path = current_app.config.get('DATABASE')
        if not db_path:
            return
        conn = sqlite3.connect(db_path, timeout=10.0)
        conn.execute(
            "UPDATE active_downloads SET client_absence_streak = 0 WHERE id = ? AND client_absence_streak != 0",
            (download_id,)
        )
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Erreur reinitialisation compteur d'absence #{download_id}: {e}")


def increment_client_absence_streak(download_id: Optional[int]) -> int:
    """Incremente le compteur d'absences consecutives d'une ligne lors d'un sondage
    client REUSSI (le client a repondu) qui ne rapporte plus l'item lie a cette ligne -
    voir CLIENT_ABSENCE_FAILURE_THRESHOLD. Retourne la nouvelle valeur pour que
    l'appelant decide s'il doit transitionner la ligne vers 'failed'."""
    if not download_id:
        return 0
    try:
        db_path = current_app.config.get('DATABASE')
        if not db_path:
            return 0
        conn = sqlite3.connect(db_path, timeout=10.0)
        conn.execute(
            "UPDATE active_downloads SET client_absence_streak = COALESCE(client_absence_streak, 0) + 1 WHERE id = ?",
            (download_id,)
        )
        conn.commit()
        row = conn.execute("SELECT client_absence_streak FROM active_downloads WHERE id = ?", (download_id,)).fetchone()
        conn.close()
        return row[0] if row else 0
    except Exception as e:
        print(f"Erreur incrementation compteur d'absence #{download_id}: {e}")
        return 0


def retry_stalled_telegram_downloads() -> None:
    """Technical rationale and compatibility constraints for this code path."""
    try:
        db_path = current_app.config.get('DATABASE')
        if not db_path:
            return

        current_process_id = current_app.config.get('PROCESS_INSTANCE_ID')

        conn = sqlite3.connect(db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        # Deux catégories bien distinctes, jamais confondues (voir commentaires sur
        # chaque requête) - "why telegram download is still stucked" / "3-retry budget ?
        # do something if this exceed the amount".

        # 1) Orpheline: posée par un démarrage PRÉCÉDENT du process (voir
        # process_instance_id, config.py) - son thread est mort avec certitude (rebuild
        # du conteneur en plein lot/en pleine file d'attente), quel que soit
        # bytes_downloaded/retry_count/l'ancienneté. Relancée à chaque tour de scheduler
        # tant qu'elle traîne, avec un compteur de tentatives repartant de zéro: les
        # tentatives "consommées" avant un rebuild ne reflètent aucun échec réel du
        # téléchargement lui-même, les compter contre son quota serait injuste.
        cursor.execute('''
            SELECT id, title, channel, message_id, series_id, volume_id, volume_number,
                   COALESCE(priority, 0) AS priority
            FROM active_downloads
            WHERE client = 'telegram' AND status = 'pending'
              AND channel IS NOT NULL AND message_id IS NOT NULL
              AND COALESCE(paused, 0) = 0
              AND process_instance_id IS NOT NULL AND process_instance_id != ?
        ''', (current_process_id,))
        orphaned = [dict(row) for row in cursor.fetchall()]
        for row in orphaned:
            row['retry_count'] = 0
            row['_reason'] = 'orpheline (redémarrage du conteneur)'

        # 2) Réellement bloquée: a RÉELLEMENT commencé à transférer des données (mis à
        # jour par update_download_progress dès le premier octet reçu) puis s'est arrêtée
        # de progresser depuis plus d'1 minute - contrairement à une ligne encore
        # bytes_downloaded NULL, qui n'a simplement pas encore eu son tour dans la file
        # (les téléchargements Telegram sont sérialisés un par un, voir
        # _telegram_queue scraper.py) et n'a donc rien d'anormal. Avant ce filtre
        # bytes_downloaded IS NOT NULL, les deux cas étaient indiscernables (même
        # last_progress_at figé à created_at) - un lot de plusieurs tomes épuisait alors
        # ses 3 tentatives sur des tomes encore simplement en attente, jamais réellement
        # démarrés. Respecte le quota de tentatives: ici, contrairement au cas orphelin
        # ci-dessus, un blocage répété reflète potentiellement un vrai problème
        # (message supprimé, blocage réseau Telethon récurrent...).
        cursor.execute(f'''
            SELECT id, title, channel, message_id, series_id, volume_id, volume_number, retry_count,
                   COALESCE(priority, 0) AS priority
            FROM active_downloads
            WHERE client = 'telegram' AND status = 'pending'
              AND channel IS NOT NULL AND message_id IS NOT NULL
              AND COALESCE(paused, 0) = 0
              AND bytes_downloaded IS NOT NULL
              AND COALESCE(retry_count, 0) < {TELEGRAM_MAX_RETRY_ATTEMPTS}
              AND COALESCE(last_progress_at, created_at) < datetime('now', '-{TELEGRAM_RETRY_AFTER_STALLED_MINUTES} minutes')
        ''')
        from blueprints.telegram_channels.scraper import _live_telegram_downloads
        # Thread encore vivant (en file d'attente après « télécharger en premier » d'un
        # autre fichier): pas bloqué, ne pas lancer un second téléchargement.
        stalled = [dict(row) for row in cursor.fetchall() if row['id'] not in _live_telegram_downloads]
        for row in stalled:
            row['_reason'] = 'bloquée'
        conn.close()

        to_retry = orphaned + stalled
        if not to_retry:
            return

        from blueprints.telegram_channels.routes import _require_connected_config
        from blueprints.telegram_channels.scraper import download_channel_file_background

        config = _require_connected_config()
        if not config:
            print(f"⚠️ {len(to_retry)} téléchargement(s) Telegram orphelin(s)/bloqué(s), mais impossible de relancer: non connecté à Telegram")
            return

        target_dir = current_app.config.get('TELEGRAM_IMPORT_DIRECTORY')
        if not target_dir:
            return

        app = current_app._get_current_object()
        conn = sqlite3.connect(db_path, timeout=30.0)
        for row in to_retry:
            print(f"↻ Téléchargement Telegram {row['_reason']}, relance (tentative {row['retry_count'] + 1}/{TELEGRAM_MAX_RETRY_ATTEMPTS}): {row['title']}")
            # Supprimée AVANT la relance (pas après): download_channel_file_background va
            # créer sa propre nouvelle ligne 'pending' via mark_download_pending - la
            # laisser vivante en parallèle donnerait deux lignes pour le même fichier le
            # temps du nouveau téléchargement.
            conn.execute('DELETE FROM active_downloads WHERE id = ?', (row['id'],))
            conn.execute(
                "UPDATE missing_volume_downloads SET success = 0, message = ? "
                "WHERE tracking_id = ? AND success IS NULL",
                (f"Bloqué ({row['_reason']}), relancé automatiquement (tentative {row['retry_count'] + 1}/{TELEGRAM_MAX_RETRY_ATTEMPTS})", row['id'])
            )
            conn.commit()
            try:
                # retry_count transmis directement (pas de relecture/mise à jour après
                # coup): download_channel_file_background tourne dans son propre thread,
                # deviner quand sa ligne mark_download_pending a fini d'être écrite pour
                # la corriger ensuite serait une course inutile.
                download_channel_file_background(
                    config['api_id'], config['api_hash_decrypted'], config['session_decrypted'],
                    row['channel'], row['message_id'], target_dir, app=app,
                    pending_title=row['title'],
                    series_id=row['series_id'], volume_id=row['volume_id'], volume_number=row['volume_number'],
                    retry_count=row['retry_count'] + 1, priority=row['priority']
                )
            except Exception as e:
                print(f"Erreur relance téléchargement Telegram ({row['title']}): {e}")
        conn.close()
    except Exception as e:
        print(f"Erreur lors de la relance des téléchargements Telegram bloqués: {e}")


def set_download_queue_flags(download_id: Optional[int], priority: Optional[int] = None,
                              paused: Optional[bool] = None, clear_progress: bool = False) -> None:
    """Ordre (priority, la plus haute passe d'abord) et pause d'un téléchargement suivi - voir
    _TelegramQueue (telegram_channels/scraper.py). clear_progress: un transfert Telegram
    interrompu par une pause repart de zéro à la reprise, sa progression n'a plus de sens."""
    if not download_id:
        return
    sets, params = [], []
    if priority is not None:
        sets.append('priority = ?')
        params.append(int(priority))
    if paused is not None:
        sets.append('paused = ?')
        params.append(1 if paused else 0)
    if clear_progress:
        sets.append('bytes_downloaded = NULL')
    if not sets:
        return
    try:
        conn = sqlite3.connect(current_app.config['DATABASE'], timeout=30.0)
        conn.execute(f"UPDATE active_downloads SET {', '.join(sets)} WHERE id = ?", (*params, download_id))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Erreur mise à jour priorité/pause du téléchargement {download_id}: {e}")


def next_download_priority() -> int:
    """Priorité qui place un téléchargement devant tous ceux en attente (file Telegram,
    et ordre d'affichage sur /import pour tous les clients)."""
    try:
        conn = sqlite3.connect(current_app.config['DATABASE'], timeout=30.0)
        row = conn.execute(
            "SELECT MAX(COALESCE(priority, 0)) FROM active_downloads WHERE status = 'pending'"
        ).fetchone()
        conn.close()
        return int(row[0] or 0) + 1
    except Exception:
        return 1


def remove_pending_download(download_id: int) -> bool:
    """Supprime définitivement une ligne "en attente" (voir get_pending_downloads) -
    "pourquoi je peux pas supprimer" : une ligne pending peut rester bloquée indéfiniment
    (téléchargement mort côté client sans jamais atteindre 100%, ou le nom ne matchera
    jamais exactement le fichier final) sans qu'aucune action ne permette de la faire
    disparaître - active_downloads n'expire plus jamais automatiquement, c'est le seul
    moyen de s'en débarrasser. Ne touche QUE cette ligne de bookkeeping - n'annule pas le
    téléchargement lui-même chez le client
    (pas d'identifiant de torrent/hash fiable à ce stade, voir docstring de
    mark_download_pending): si le téléchargement est toujours actif, il continuera, mais ne
    réapparaîtra plus comme "en attente" fantôme une fois retiré d'ici."""
    try:
        db_path = current_app.config.get('DATABASE')
        if not db_path:
            return False
        conn = sqlite3.connect(db_path, timeout=30.0)
        conn.execute("DELETE FROM active_downloads WHERE id = ?", (download_id,))
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        print(f"Erreur suppression téléchargement en attente #{download_id}: {e}")
        return False


def remove_completed_pack_if_owned(download_id: int) -> bool:
    """Supprime le suivi d'un pack terminé lorsque tous ses tomes attendus sont
    déjà présents dans la bibliothèque.

    Le dossier source peut disparaître avant le dernier passage de l'import (client
    torrent qui nettoie son dossier, ou déplacement manuel). Dans ce cas le nettoyage
    basé uniquement sur l'existence du dossier ne peut plus retrouver le pack. La base
    des volumes est alors la preuve durable : seuls les volumes avec un filepath réel
    et un numéro distinct sont comptés, jamais les placeholders Bédéthèque.
    """
    try:
        db_path = current_app.config.get('DATABASE')
        if not db_path:
            return False
        conn = sqlite3.connect(db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT series_id, status, is_pack, expected_volume_count "
            "FROM active_downloads WHERE id = ?", (download_id,)
        ).fetchone()
        if not row or row['status'] != 'completed' or not row['is_pack']:
            conn.close()
            return False
        expected = row['expected_volume_count']
        if not expected or row['series_id'] is None:
            conn.close()
            return False
        owned = conn.execute(
            "SELECT COUNT(DISTINCT volume_number) FROM volumes "
            "WHERE series_id = ? AND volume_number IS NOT NULL "
            "AND filepath IS NOT NULL AND filepath != ''",
            (row['series_id'],)
        ).fetchone()[0]
        if owned < int(expected):
            conn.close()
            return False
        conn.execute("DELETE FROM active_downloads WHERE id = ?", (download_id,))
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        print(f"Erreur nettoyage pack terminé #{download_id}: {e}")
        return False


# Même seuil que _IN_PROGRESS_STALE_MINUTES (import_history.py) - la réclamation
# (import_in_progress) et ce statut sont censés évoluer ensemble, mais rien ne garantit
# que _execute_import_batch atteigne son bloc except pour revenir à 'completed' si le
# process meurt en plein milieu (kill, OOM, rebuild pendant une conversion PDF de
# plusieurs minutes) - sans ce filet, la ligne restait figée sur 'importing' pour
# toujours une fois la réclamation elle-même expirée, "la base est la vérité" devenant
# faux pour cette ligne précise (elle prétend qu'un import est en cours alors que plus
# rien ne le traite).
_STALE_IMPORTING_MINUTES = 30


def _revert_stale_importing_downloads() -> None:
    """Filet de sécurité pour un crash en plein 'importing' - voir _STALE_IMPORTING_MINUTES.
    Best-effort silencieux, appelée à chaque lecture de get_pending_downloads (donc à
    chaque chargement de /import et chaque sondage /api/activity/status) pour que ce cas
    se corrige de lui-même sans dépendre d'un job périodique dédié."""
    try:
        db_path = current_app.config.get('DATABASE')
        if not db_path:
            return
        conn = sqlite3.connect(db_path, timeout=30.0)
        conn.execute(f'''
            UPDATE active_downloads SET status = 'completed'
            WHERE status = 'importing'
              AND completed_at < datetime('now', '-{_STALE_IMPORTING_MINUTES} minutes')
        ''')
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Erreur réconciliation des téléchargements bloqués en 'importing': {e}")


def _reconcile_stuck_completed_download(download_status, is_pack, series_id, series_path, title, db_path):
    """Technical rationale and compatibility constraints for this code path."""
    if not (download_status == 'completed' and not is_pack and series_id is not None
            and series_path and os.path.isdir(series_path)):
        return False
    try:
        matching_paths = [
            os.path.join(series_path, name) for name in os.listdir(series_path)
            if os.path.isfile(os.path.join(series_path, name)) and _filenames_match(title, name)
        ]
    except OSError:
        matching_paths = []
    if not matching_paths:
        return False
    try:
        from blueprints.library.scanner import LibraryScanner
        LibraryScanner(db_path).scan_single_series(series_id)
    except Exception as e:
        print(f"✗ Erreur auto-résolution téléchargement bloqué (série #{series_id}): {e}")
        return False
    # Un scan réussi peut ne pas avoir retenu le fichier. Confirmer son existence dans
    # la base avant de clôturer le téléchargement suivi.
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        return conn.execute(
            f"SELECT 1 FROM volumes WHERE series_id = ? AND filepath IN ({','.join('?' for _ in matching_paths)}) LIMIT 1",
            (series_id, *matching_paths),
        ).fetchone() is not None
    finally:
        conn.close()


def incomplete_client_item_ids(clients):
    """{client: ensemble d'ids (minuscules)} des éléments que le client dit ENCORE INCOMPLETS.

    Une erreur réseau donne un ensemble vide pour ce client: on ne bloque jamais une
    fermeture de ligne sur une panne du client (comportement d'avant)."""
    result = {client: set() for client in clients}
    try:
        from blueprints.activity.routes import _CLIENT_STATUS_FNS
    except Exception as exc:
        print(f"Statut des clients indisponible: {exc}")
        return result
    for client in result:
        status_fn = _CLIENT_STATUS_FNS.get(client)
        if not status_fn:
            continue
        try:
            for item in (status_fn() or {}).get('items', []):
                progress = item.get('progress')
                if item.get('id') and progress is not None and progress < 100:
                    result[client].add(str(item['id']).lower())
        except Exception as exc:
            print(f"Lecture de l'avancement impossible ({client}): {exc}")
    return result


def download_still_incomplete(tracking_id):
    """True si le client dit que le téléchargement de CETTE ligne n'est pas terminé."""
    db_path = current_app.config.get('DATABASE')
    if not db_path or tracking_id is None:
        return False
    try:
        conn = sqlite3.connect(db_path, timeout=30.0)
        try:
            row = conn.execute('SELECT client, client_item_id FROM active_downloads WHERE id = ?', (tracking_id,)).fetchone()
        finally:
            conn.close()
        if not row or not row[0] or not row[1]:
            return False
        return str(row[1]).lower() in incomplete_client_item_ids([row[0]]).get(row[0], set())
    except Exception as exc:
        # Ce contrôle ne doit jamais empêcher de refermer une ligne: sans réponse, comportement d'avant.
        print(f"Avancement du téléchargement #{tracking_id} indisponible: {exc}")
        return False


def reopen_download(tracking_id):
    """Remet une ligne en téléchargement (pending) sans date de fin."""
    db_path = current_app.config.get('DATABASE')
    if not db_path or tracking_id is None:
        return
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        conn.execute("UPDATE active_downloads SET status = 'pending', completed_at = NULL "
                     "WHERE id = ? AND status IN ('importing', 'completed')", (tracking_id,))
        conn.commit()
    finally:
        conn.close()


def finalize_sibling_downloads(filename, series_id, tracking_id, outcome='imported'):
    """Referme les AUTRES lignes de suivi du même fichier, une fois celui-ci importé.

    Une même release peut avoir plusieurs lignes (résultat de recherche ajouté deux fois,
    deux sources...): l'import n'en referme qu'une, les autres restaient « En attente… »
    indéfiniment. Comparaison avec le nom réel du torrent (client_item_name) ou un titre
    identique au fichier, dans la même série, hors packs."""
    db_path = current_app.config.get('DATABASE')
    if not db_path or not filename or series_id is None:
        return 0
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        rows = conn.execute('''
            SELECT id, title, client_item_name, client, client_item_id FROM active_downloads
            WHERE series_id = ? AND id != ? AND is_pack = 0 AND status IN ('pending', 'completed')
        ''', (series_id, tracking_id if tracking_id is not None else -1)).fetchall()
    finally:
        conn.close()
    normalized_file = _normalize_filename(filename)
    finalize = mark_download_skipped if outcome == 'skipped' else mark_download_imported
    matched = [row for row in rows
               if _same_release_name(filename, row[2]) or (row[1] and _normalize_filename(row[1]) == normalized_file)]
    if not matched:
        return 0
    # Un jumeau dont le torrent n'est pas terminé n'a PAS livré ce fichier: il reste affiché.
    incomplete = incomplete_client_item_ids({row[3] for row in matched if row[3] and row[4]})
    closed = 0
    for row_id, _title, _client_name, client, client_item_id in matched:
        if client_item_id and str(client_item_id).lower() in incomplete.get(client, set()):
            continue
        finalize(row_id)
        closed += 1
    return closed


def reconcile_pending_downloads_with_imports():
    """Referme les lignes « en attente » dont le fichier a déjà été importé.

    Filet de sécurité pour les lignes laissées ouvertes (voir finalize_sibling_downloads):
    un import réussi (importé, remplacé ou doublon écarté) du même nom de release, dans la
    même série, APRÈS la création de la ligne, prouve que ce téléchargement est traité."""
    db_path = current_app.config.get('DATABASE')
    if not db_path:
        return 0
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        rows = conn.execute('''
            SELECT id, series_id, created_at, client_item_name, client, client_item_id FROM active_downloads
            WHERE status IN ('pending', 'completed') AND is_pack = 0 AND series_id IS NOT NULL
              AND client_item_name IS NOT NULL AND client_item_name != ''
        ''').fetchall()
        matches = []
        for row_id, series_id, created_at, client_name, client, client_item_id in rows:
            history = conn.execute('''
                SELECT filename, action FROM import_history_files
                WHERE series_id = ? AND status = 'success'
                  AND action IN ('imported', 'replaced', 'skipped') AND created_at >= ?
            ''', (series_id, created_at)).fetchall()
            actions = [action for filename, action in history if _same_release_name(filename, client_name)]
            if actions:
                matches.append((row_id, 'skipped' if all(a == 'skipped' for a in actions) else 'imported',
                                client, client_item_id))
    finally:
        conn.close()
    if not matches:
        return 0
    # Jamais refermer une ligne dont le propre téléchargement est encore en cours chez le client.
    incomplete = incomplete_client_item_ids({client for _, _, client, item_id in matches if client and item_id})
    closed = 0
    for row_id, outcome, client, client_item_id in matches:
        if client_item_id and str(client_item_id).lower() in incomplete.get(client, set()):
            continue
        (mark_download_skipped if outcome == 'skipped' else mark_download_imported)(row_id)
        closed += 1
    return closed


def reconcile_completed_download_files():
    """Repair old completed rows in the background, never during an Import page read."""
    db_path = current_app.config.get('DATABASE')
    if not db_path:
        return 0
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        rows = conn.execute('''
            SELECT ad.id, ad.status, ad.is_pack, ad.series_id, s.path, ad.title
            FROM active_downloads ad JOIN series s ON s.id = ad.series_id
            WHERE ad.status = 'completed' AND ad.is_pack = 0
        ''').fetchall()
    finally:
        conn.close()
    repaired = 0
    for download_id, status, is_pack, series_id, series_path, title in rows:
        if _reconcile_stuck_completed_download(status, is_pack, series_id, series_path, title, db_path):
            mark_download_imported(download_id)
            repaired += 1
    repaired += reconcile_pending_downloads_with_imports() + reconcile_completed_packs()
    from blueprints.library.import_history import purge_finished_import_items
    purge_finished_import_items()
    return repaired


def _folder_has_successful_imports(db_path, folder_name, since=None, expected_files=None):
    """True si l'historique contient un import réussi d'un fichier de ce dossier. Avec
    expected_files (nombre de fichiers du torrent, lu chez le client), exige autant de
    fichiers distincts traités depuis `since` (création du suivi): un dossier vidé par
    l'import d'un seul fichier alors que les autres n'ont pas encore été copiés n'est pas fini."""
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        if expected_files:
            (count,) = conn.execute(
                "SELECT COUNT(DISTINCT source_path) FROM import_history_files WHERE status = 'success' "
                "AND action IN ('imported', 'replaced', 'skipped') "
                "AND instr(source_path, '/' || ? || '/') > 0 AND created_at >= ?",
                (folder_name, since or '')).fetchone()
            return count >= expected_files
        row = conn.execute(
            "SELECT 1 FROM import_history_files WHERE status = 'success' "
            "AND action IN ('imported', 'replaced', 'skipped') "
            "AND instr(source_path, '/' || ? || '/') > 0 LIMIT 1",
            (folder_name,)
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False
    finally:
        conn.close()


_LOCAL_COPY_EXTENSIONS = ('.cbz', '.cbr', '.zip', '.rar', '.pdf', '.tar')


def local_copy_state(folder_name, import_roots):
    """État de la copie locale d'un téléchargement terminé chez son client (fichiers qui
    arrivent par Syncthing/NFS...): 'absent' (rien n'est encore arrivé), 'copying' (fichiers
    temporaires de transfert présents), 'settling' (plus rien n'arrive mais la copie est trop
    récente: un pack attend PACK_TRANSFER_QUIET_SECONDS avant son import) ou 'present'.
    Retourne {'state', 'files'} (files = nombre de fichiers BD arrivés)."""
    from blueprints.library.routes import _PACK_TRANSFER_TEMP_SUFFIXES, _pack_transfer_in_progress
    from path_safety import UnsafePathError, resolve_within

    if not folder_name or os.sep in folder_name or folder_name in ('.', '..'):
        return {'state': 'absent', 'files': 0}
    for import_root in import_roots:
        try:
            path = resolve_within(os.path.join(import_root, folder_name), import_root)
        except UnsafePathError:
            continue
        if path == os.path.realpath(import_root):
            continue
        if os.path.isfile(path):
            return {'state': 'present', 'files': 1}
        if not os.path.isdir(path):
            continue
        files, temp = 0, 0
        for _root, _dirs, names in os.walk(path):
            for name in names:
                lowered = name.lower()
                if lowered.endswith(_PACK_TRANSFER_TEMP_SUFFIXES):
                    temp += 1
                elif os.path.splitext(lowered)[1] in _LOCAL_COPY_EXTENSIONS:
                    files += 1
        if temp:
            return {'state': 'copying', 'files': files}
        if not files:
            # Dossier vide: rien n'est en copie (déjà importé et déplacé, ou pas encore arrivé).
            return {'state': 'empty', 'files': 0}
        if _pack_transfer_in_progress(path):
            return {'state': 'settling', 'files': files}
        return {'state': 'present' if files else 'absent', 'files': files}
    return {'state': 'absent', 'files': 0}


def _download_local_copy_state(download_id, db_path):
    try:
        conn = sqlite3.connect(db_path, timeout=30.0)
        try:
            row = conn.execute('SELECT client_item_name, title FROM active_downloads WHERE id = ?', (download_id,)).fetchone()
        finally:
            conn.close()
        if not row:
            return None
        import_roots = current_app.config.get('IMPORT_DIRECTORIES', [])
        state = local_copy_state((row[0] or '').strip(), import_roots)
        if state['state'] == 'absent' and row[1] and row[1] != row[0]:
            state = local_copy_state(row[1].strip(), import_roots)
        return state
    except Exception:
        return None


def _pack_awaiting_closure(download_id, db_path):
    try:
        conn = sqlite3.connect(db_path, timeout=30.0)
        try:
            row = conn.execute('SELECT client_item_name, title, client_item_id, created_at FROM active_downloads WHERE id = ?', (download_id,)).fetchone()
        finally:
            conn.close()
        if not row:
            return False
        return pack_is_finished((row[0] or row[1] or '').strip(), db_path, current_app.config.get('IMPORT_DIRECTORIES', []),
                                row[2], row[3])
    except Exception:
        return False


def _pack_transfer_in_progress_temp(path):
    from blueprints.library.routes import _PACK_TRANSFER_TEMP_SUFFIXES
    return any(name.lower().endswith(_PACK_TRANSFER_TEMP_SUFFIXES) for _r, _d, names in os.walk(path) for name in names)


def pack_is_finished(folder_name, db_path, import_roots, client_item_id=None, since=None):
    """True quand un pack 'completed' n'a plus rien à importer et peut être clos.

    - Dossier présent: plus aucun fichier sans résultat d'import, et pas de transfert en cours.
    - Pack livré en archive (un fichier, ex. un ZIP validé depuis /import): l'archive a un
      résultat d'import.
    - Ni l'un ni l'autre (torrent retiré du client, ménage côté seedbox): au moins un fichier
      du dossier a été importé ; sinon le pack attend toujours l'arrivée de ses fichiers.
    - Avec l'identifiant du torrent (client_item_id), le nombre de fichiers annoncé par
      qBittorrent doit aussi être atteint: un pack dont un seul fichier est arrivé (puis
      importé) alors que les autres sont encore en route n'est pas fini.
    """
    from blueprints.library.routes import _pack_has_unfinalized_files, _pack_transfer_in_progress
    from blueprints.library.import_history import get_finalized_import_source_paths
    from path_safety import UnsafePathError, resolve_within

    def _imports_done():
        expected = None
        if client_item_id:
            from blueprints.qbittorrent.routes import get_qbittorrent_torrent_file_count
            expected = get_qbittorrent_torrent_file_count(client_item_id)
        return _folder_has_successful_imports(db_path, folder_name, since, expected)

    if not folder_name or os.sep in folder_name or folder_name in ('.', '..'):
        return False
    for import_root in import_roots:
        try:
            path = resolve_within(os.path.join(import_root, folder_name), import_root)
        except UnsafePathError:
            continue
        if path == os.path.realpath(import_root):
            continue
        if os.path.isdir(path):
            if _pack_has_unfinalized_files(path):
                return False
            if not any(os.path.splitext(name)[1].lower() in _LOCAL_COPY_EXTENSIONS
                       for _r, _d, names in os.walk(path) for name in names) \
                    and not _pack_transfer_in_progress_temp(path):
                # Dossier vidé par l'import: terminé tout de suite s'il a déjà donné des
                # imports (sinon c'est une copie qui n'a pas encore commencé).
                return _imports_done()
            return not _pack_transfer_in_progress(path)
        if os.path.isfile(path):
            finalized = {os.path.realpath(p) for p in get_finalized_import_source_paths() if p}
            return path in finalized
    return _imports_done()


def reconcile_completed_packs():
    """Clôt les packs 'completed' dont il ne reste plus rien à importer.

    Un pack reste 'completed' tant que son dossier contient des fichiers; si tous ceux qui
    restent ont déjà un résultat d'import (doublons ignorés revenus par resynchronisation,
    sources en lecture seule...), plus aucun passage ne le clôturait et /import l'affichait
    indéfiniment « Prêt - scan automatique sous peu ». Un pack encore en cours de transfert
    (fichier récent ou temporaire, voir _pack_transfer_in_progress) n'est jamais clos ici.
    Règle détaillée: voir pack_is_finished.
    """
    db_path = current_app.config.get('DATABASE')
    import_roots = current_app.config.get('IMPORT_DIRECTORIES', [])
    if not db_path or not import_roots:
        return 0
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        rows = conn.execute('''
            SELECT id, client_item_name, title, client_item_id, created_at FROM active_downloads
            WHERE status = 'completed' AND is_pack = 1 AND series_id IS NOT NULL
        ''').fetchall()
    finally:
        conn.close()
    repaired = 0
    for download_id, client_item_name, title, client_item_id, created_at in rows:
        if pack_is_finished((client_item_name or title or '').strip(), db_path, import_roots, client_item_id, created_at):
            mark_download_imported(download_id)
            repaired += 1
    return repaired


def get_pending_downloads() -> List[Dict]:
    """Technical rationale and compatibility constraints for this code path."""
    from blueprints.library.scanner import LibraryScanner

    _revert_stale_importing_downloads()
    # "a reconciliation job should detect a successful volume row whose tracking state
    # is still completed/importing" - même cadence que le self-heal ci-dessus (chaque
    # appel de cette fonction, pas un job planifié séparé): couvre à la fois le passif
    # historique (imports réussis avant le 12/08/2026, voir reconcile_stale_active_
    # downloads) et les orphelins créés en continu par les relances auto-acquire.
    reconcile_stale_active_downloads()

    try:
        db_path = current_app.config.get('DATABASE')
        if not db_path:
            return []

        conn = sqlite3.connect(db_path, timeout=30.0)
        # sqlite3.Row + accès par nom de colonne plutôt qu'un tuple-unpack positionnel:
        # ce SELECT et la boucle qui le consomme sont à une centaine de lignes d'écart
        # (voir plus bas) - une colonne insérée ailleurs qu'en toute fin de la liste
        # décalerait silencieusement tous les champs suivants, sans la moindre erreur,
        # juste un series_id/volume_number/is_pack faux affiché sur /import (même classe
        # de bug déjà rencontrée ailleurs dans ce repo). ad.title/s.title ont le MÊME nom
        # de colonne non aliasé - alias explicite requis pour ne serait-ce que pouvoir
        # les distinguer par nom (voir get_operation_details, import_history.py, qui a le
        # même piège documenté avec f.*).
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        # priority/paused (file Telegram) ajoutées par migration: une base qui ne les a pas
        # encore ne doit pas vider toute la liste /import.
        queue_columns = {row[1] for row in cursor.execute('PRAGMA table_info(active_downloads)')}
        queue_select = (
            ("COALESCE(ad.priority, 0)" if 'priority' in queue_columns else "0") + " AS priority, "
            + ("COALESCE(ad.paused, 0)" if 'paused' in queue_columns else "0") + " AS paused "
        )

        # LEFT JOIN series: titre à jour plutôt que figé (une série peut être renommée/
        # rematchée après le lancement du téléchargement) - même raisonnement que
        # get_operation_details côté import_history.py.
        cursor.execute(
            "SELECT ad.id, ad.title, ad.client, ad.created_at, ad.series_id, ad.volume_id, "
            "ad.volume_number, s.title AS series_title, s.path AS series_path, s.is_oneshot, "
            "ad.bytes_downloaded, ad.bytes_total, "
            "ad.last_progress_at, ad.retry_count, ad.is_pack, ad.expected_volume_count, "
            "ad.client_item_id, ad.status, "
            "ad.is_integral, ad.integral_number, ad.is_hs, ad.hs_number, ad.is_episode, ad.episode_number, "
            + queue_select +
            "FROM active_downloads ad "
            "LEFT JOIN series s ON s.id = ad.series_id "
            "WHERE ad.status IN ('pending', 'completed', 'importing') "
            "ORDER BY ad.created_at DESC"
        )
        rows = cursor.fetchall()

        if not rows:
            conn.close()
            return []

        # Spécial choisi dans « Corriger » (volume_id sans numéro, voir
        # update_active_download_tracking) : libellé et état « possédé » du spécial.
        special_ids = sorted({r['volume_id'] for r in rows if r['volume_id'] is not None and r['volume_number'] is None})
        specials_by_id = {}
        if special_ids:
            cursor.execute(
                "SELECT id, special_label, filepath FROM volumes WHERE COALESCE(is_special, 0) = 1 AND id IN (%s)"
                % ','.join('?' * len(special_ids)), special_ids
            )
            specials_by_id = {r['id']: r for r in cursor.fetchall()}

        # ``volume_number`` is NULL for integrals, specials and episodes.  Keeping
        # those rows in the generic (series_id, volume_number) set makes every
        # download whose parsed number is also NULL look already owned as soon as
        # *one* integral/special/episode of the series exists.  Build separate
        # ownership sets so the Import queue compares the right kind of number.
        cursor.execute(
            "SELECT series_id, volume_number FROM volumes "
            "WHERE volume_number IS NOT NULL AND filepath IS NOT NULL AND filepath != ''"
        )
        owned_volumes = {(r['series_id'], r['volume_number']) for r in cursor.fetchall()}
        cursor.execute(
            "SELECT series_id, integral_number FROM volumes "
            "WHERE is_integral = 1 AND integral_number IS NOT NULL "
            "AND filepath IS NOT NULL AND filepath != ''"
        )
        owned_integrals = {(r['series_id'], r['integral_number']) for r in cursor.fetchall()}
        cursor.execute(
            "SELECT series_id, hs_number FROM volumes "
            "WHERE is_hs = 1 AND hs_number IS NOT NULL "
            "AND filepath IS NOT NULL AND filepath != ''"
        )
        owned_hs = {(r['series_id'], r['hs_number']) for r in cursor.fetchall()}
        cursor.execute(
            "SELECT series_id, episode_number FROM volumes "
            "WHERE is_episode = 1 AND episode_number IS NOT NULL "
            "AND filepath IS NOT NULL AND filepath != ''"
        )
        owned_episodes = {(r['series_id'], r['episode_number']) for r in cursor.fetchall()}
        cursor.execute(
            "SELECT DISTINCT v.series_id FROM volumes v JOIN series s ON s.id = v.series_id "
            "WHERE s.is_oneshot = 1 AND v.volume_number IS NULL AND v.filepath IS NOT NULL AND v.filepath != ''"
        )
        owned_oneshot_series_ids = {r['series_id'] for r in cursor.fetchall()}

        conn.close()

        pending = []
        seen_pending_keys = set()
        for row in rows:
            download_id = row['id']
            title = row['title']
            client = row['client']
            created_at = row['created_at']
            series_id = row['series_id']
            volume_id = row['volume_id']
            volume_number = row['volume_number']
            series_title = row['series_title']
            series_path = row['series_path']
            is_oneshot = row['is_oneshot']
            bytes_downloaded = row['bytes_downloaded']
            bytes_total = row['bytes_total']
            retry_count = row['retry_count']
            is_pack = row['is_pack']
            expected_volume_count = row['expected_volume_count']
            client_item_id = row['client_item_id']
            download_status = row['status']
            stored_is_integral = bool(row['is_integral'])
            stored_is_hs = bool(row['is_hs'])
            stored_is_episode = bool(row['is_episode'])

            # Un pack terminé dont tous les tomes sont déjà dans la bibliothèque ne
            # doit plus être présenté comme « Prêt », même si son dossier torrent a été
            # supprimé avant le dernier passage de nettoyage.
            if download_status == 'completed' and is_pack and remove_completed_pack_if_owned(download_id):
                continue
            # Les anciennes versions pouvaient déjà avoir créé plusieurs lignes pour le
            # même lien. Les lignes sont triées du plus récent au plus ancien: garder la
            # première évite les doublons dans Import sans supprimer l'historique en base.
            dedupe_key = (
                client,
                ('id', str(client_item_id).lower()) if client_item_id else
                ('name', _normalize_filename(title), series_id, volume_number)
            )
            if dedupe_key in seen_pending_keys:
                continue
            seen_pending_keys.add(dedupe_key)

            try:
                parsed = LibraryScanner.parse_filename(title)
                parsed_type = {
                    'is_integral': parsed.get('is_integral'), 'integral_number': parsed.get('integral_number'),
                    'is_hs': parsed.get('is_hs'), 'hs_number': parsed.get('hs_number'),
                    'is_episode': parsed.get('is_episode'), 'episode_number': parsed.get('episode_number'),
                }
                resolved_volume_number = volume_number if volume_number is not None else parsed.get('volume')
            except Exception:
                parsed_type = {}
                resolved_volume_number = volume_number
            if stored_is_integral or stored_is_hs or stored_is_episode:
                parsed_type = {
                    'is_integral': stored_is_integral, 'integral_number': row['integral_number'],
                    'is_hs': stored_is_hs, 'hs_number': row['hs_number'],
                    'is_episode': stored_is_episode, 'episode_number': row['episode_number'],
                }
                resolved_volume_number = None
            # La base fait référence: une ligne encore en téléchargement ou en attente d'import
            # reste visible même si ce tome est déjà possédé (autre source, doublon...); le
            # drapeau already_owned permet seulement de l'indiquer à l'écran.
            already_owned_flag = False
            if series_id is not None and not is_pack:
                if parsed_type.get('is_integral'):
                    already_owned = (
                        series_id, parsed_type.get('integral_number')
                    ) in owned_integrals
                elif parsed_type.get('is_hs'):
                    already_owned = (
                        series_id, parsed_type.get('hs_number')
                    ) in owned_hs
                elif parsed_type.get('is_episode'):
                    already_owned = (
                        series_id, parsed_type.get('episode_number')
                    ) in owned_episodes
                else:
                    already_owned = (
                        resolved_volume_number is not None
                        and (series_id, resolved_volume_number) in owned_volumes
                    )
                already_owned_flag = bool(
                    already_owned
                    or (resolved_volume_number is None and series_id in owned_oneshot_series_ids)
                )
            exhausted = (
                client == 'telegram' and bytes_downloaded is not None
                and (retry_count or 0) >= TELEGRAM_MAX_RETRY_ATTEMPTS
            )
            # "1. Separate download complete from ready to import... completed
            # currently appears as Prêt even when not actually importable
            # automatically" - un pack/one-shot/intégrale/HS/épisode n'a par définition
            # jamais besoin d'un numéro de tome simple pour être importable (voir
            # is_pack/is_oneshot/parsed_type ci-dessus, mêmes exclusions que
            # resolved_volume_number déjà appliquées plus haut) - needs_volume_correction
            # Technical rationale retained for maintainability.
            needs_volume_correction = (
                not is_pack and not is_oneshot and resolved_volume_number is None
                and not parsed_type.get('is_integral') and not parsed_type.get('is_hs')
                and not parsed_type.get('is_episode')
            )
            needs_series_correction = series_id is None
            special_row = specials_by_id.get(volume_id) if volume_number is None else None
            if special_row is not None:
                needs_volume_correction = False
                already_owned_flag = bool(special_row['filepath'])
            pending.append({
                'id': download_id, 'title': title, 'client': client, 'created_at': created_at,
                'series_id': series_id, 'volume_id': volume_id,
                'volume_number': None if special_row is not None else resolved_volume_number,
                'is_special': special_row is not None,
                'special_label': special_row['special_label'] if special_row is not None else None,
                'series_title': series_title,
                'bytes_downloaded': bytes_downloaded, 'bytes_total': bytes_total,
                'exhausted': exhausted,
                'is_pack': bool(is_pack), 'is_oneshot': bool(is_oneshot), 'expected_volume_count': expected_volume_count,
                'client_item_id': client_item_id,
                'status': download_status,
                'priority': row['priority'],
                'paused': bool(row['paused']),
                'needs_volume_correction': needs_volume_correction,
                'needs_series_correction': needs_series_correction,
                'already_owned': already_owned_flag,
                # Pack terminé dont la clôture automatique n'est pas encore passée: rien à faire.
                'awaiting_closure': bool(is_pack) and download_status == 'completed'
                    and _pack_awaiting_closure(download_id, db_path),
                # Fichiers d'un téléchargement terminé chez son client: encore en route vers
                # ce serveur (copie Syncthing...) ou déjà là - voir local_copy_state.
                'local_copy': _download_local_copy_state(download_id, db_path) if download_status == 'completed' else None,
                **parsed_type,
            })
        return pending
    except Exception as e:
        print(f"Erreur lecture téléchargements en attente: {e}")
        return []


class MissingVolumeDownloader:
    """Envoie les téléchargements aux clients configurés"""
    
    def __init__(self):
        self.clients = {
            'qbittorrent': self._download_to_qbittorrent,
            'amule': self._download_to_amule,
            'rtorrent': self._download_to_rtorrent,
            'deluge': self._download_to_deluge
        }
    
    def send_torrent_download(self, torrent_link: str, title: str, volume_num: int,
                             client: str = None, category: str = None,
                             series_id: Optional[int] = None,
                             filename: Optional[str] = None,
                             source: Optional[str] = None,
                             source_link: Optional[str] = None) -> Tuple[bool, str]:
        ""
        if not torrent_link:
            return False, "Lien vide"

        # Auto-détection du client si non spécifié
        if not client:
            # Déterminer le client selon le type de lien
            if torrent_link.startswith('ed2k://'):
                client = 'amule'
            else:
                # magnet:, http://, https://, etc. → qBittorrent
                client = 'qbittorrent'

        if client not in self.clients:
            return False, f"Client inconnu: {client}"

        try:
            return self.clients[client](torrent_link, title, volume_num, category, series_id, filename,
                                         source, source_link)
        except Exception as e:
            logging.getLogger(__name__).warning('missing_monitor/downloader: %r', e)
            return False, f"Erreur {client}: Erreur interne"
    
    
    def _post_to_client(self, endpoint: str, payload: dict, client_key: str, client_label: str,
                         title: str, volume_num: Optional[int], source: Optional[str],
                         source_link: Optional[str]) -> Tuple[bool, str]:
        ""
        display_label = payload.get('title') or (f"{title} - Tome {volume_num}" if volume_num is not None else title)
        print(f"[{client_label} Download] Envoi à {client_label}: {display_label}", file=sys.stderr)
        try:
            path = urlparse(endpoint).path
            # Scheduler calls this route internally without a browser session.
            # With Bullarr auth enabled, the auth middleware otherwise returns
            # HTTP 302 to /auth/login before the client route is reached.
            client = current_app.test_client()
            csrf_token = secrets.token_urlsafe(32)
            with client.session_transaction() as internal_session:
                internal_session['user'] = {'name': 'bullarr-internal', 'auth_method': 'internal'}
                internal_session['csrf_token'] = csrf_token
            response = client.post(path, json=payload, headers={'X-CSRF-Token': csrf_token})
            print(f"[{client_label} Download] Réponse HTTP: {response.status_code}", file=sys.stderr)

            if response.status_code == 200:
                result = response.get_json()
                if result.get('success'):
                    msg = f"{display_label} envoyé à {client_label}"
                    print(f"[{client_label} Download] ✅ Succès", file=sys.stderr)
                    return True, msg
                else:
                    error_msg = result.get('error', 'Erreur inconnue')
                    msg = f"Erreur {client_label}: {error_msg}"
                    print(f"[{client_label} Download] ❌ {error_msg}", file=sys.stderr)
                    return False, msg
            else:
                msg = f"Erreur {client_label}: HTTP {response.status_code}"
                print(f"[{client_label} Download] ❌ HTTP {response.status_code}: {response.get_data(as_text=True)[:200]}", file=sys.stderr)
                return False, msg

        except Exception as e:
            logging.getLogger(__name__).warning('missing_monitor/downloader: %r', e)
            msg = f"Erreur connexion {client_label}: Erreur interne"
            print(f"[{client_label} Download] ❌ Exception: {e}", file=sys.stderr)
            return False, msg

    def _download_to_qbittorrent(self, torrent_link: str, title: str,
                                volume_num: int, category: str = None,
                                series_id: Optional[int] = None,
                                filename: Optional[str] = None,
                                source: Optional[str] = None,
                                source_link: Optional[str] = None) -> Tuple[bool, str]:
        """Envoie à qBittorrent en utilisant l'endpoint /api/qbittorrent/add"""
        # Charger la catégorie par défaut si non fournie
        if not category:
            from ..qbittorrent.routes import load_qbittorrent_config
            config = load_qbittorrent_config()
            category = config.get('default_category', '')

        # filename (nom RÉEL du résultat, voir send_torrent_download) en priorité -
        # repli sur "Titre - Tome N" seulement si aucun nom réel n'est connu, pour ne
        # jamais laisser retomber sur torrent_url[:80] (voir son propre `title =
        # data.get('title') or torrent_url[:80]`), qui polluait Historique d'une ligne
        # en URL brute.
        payload = {
            'torrent_url': torrent_link,
            'title': filename or (f"{title} - Tome {volume_num}" if volume_num is not None else title),
            'series_id': series_id,
            'volume_number': volume_num,
            'source': source,
            'source_link': source_link,
        }
        if category:
            payload['category'] = category

        return self._post_to_client(
            'http://127.0.0.1:5000/api/qbittorrent/add', payload,
            'qbittorrent', 'qBittorrent', title, volume_num, source, source_link
        )

    def _download_to_amule(self, torrent_link: str, title: str,
                          volume_num: int, category: str = None,
                          series_id: Optional[int] = None,
                          filename: Optional[str] = None,
                          source: Optional[str] = None,
                          source_link: Optional[str] = None) -> Tuple[bool, str]:
        """Envoie à aMule/eMule en utilisant l'endpoint /api/emule/add"""
        # /api/emule/add préfère de toute façon le nom de fichier réel extrait du lien
        # ed2k lui-même (voir _title_from_ed2k_link côté emule/routes.py - garantie
        # d'être identique à ce qu'aMule rapportera ensuite via `amulecmd show dl`) -
        # `title` ici ne sert que de repli si cette extraction échouait.
        payload = {
            'link': torrent_link,
            'title': filename or (f"{title} - Tome {volume_num}" if volume_num is not None else title),
            'series_id': series_id,
            'volume_number': volume_num,
            'source': source,
            'source_link': source_link,
        }
        # Si on a une catégorie, on peut la passer (bien que aMule ne l'utilise pas)
        if category:
            payload['category'] = category

        return self._post_to_client(
            'http://127.0.0.1:5000/api/emule/add', payload,
            'amule', 'aMule', title, volume_num, source, source_link
        )

    def _download_to_rtorrent(self, torrent_link: str, title: str,
                             volume_num: int, category: str = None,
                             series_id: Optional[int] = None,
                             filename: Optional[str] = None,
                             source: Optional[str] = None,
                             source_link: Optional[str] = None) -> Tuple[bool, str]:
        """Envoie à rTorrent en utilisant l'endpoint /api/rtorrent/add (pas de catégorie -
        rTorrent n'a pas cette notion côté XML-RPC load.start)"""
        payload = {
            'torrent_url': torrent_link,
            'title': filename or (f"{title} - Tome {volume_num}" if volume_num is not None else title),
            'series_id': series_id,
            'volume_number': volume_num,
            'source': source,
            'source_link': source_link,
        }
        return self._post_to_client(
            'http://127.0.0.1:5000/api/rtorrent/add', payload,
            'rtorrent', 'rTorrent', title, volume_num, source, source_link
        )

    def _download_to_deluge(self, torrent_link: str, title: str,
                           volume_num: int, category: str = None,
                           series_id: Optional[int] = None,
                           filename: Optional[str] = None,
                           source: Optional[str] = None,
                           source_link: Optional[str] = None) -> Tuple[bool, str]:
        """Envoie à Deluge en utilisant l'endpoint /api/deluge/add (pas de catégorie -
        pas câblé côté core.add_torrent_url pour l'instant)"""
        payload = {
            'torrent_url': torrent_link,
            'title': filename or (f"{title} - Tome {volume_num}" if volume_num is not None else title),
            'series_id': series_id,
            'volume_number': volume_num,
            'source': source,
            'source_link': source_link,
        }
        return self._post_to_client(
            'http://127.0.0.1:5000/api/deluge/add', payload,
            'deluge', 'Deluge', title, volume_num, source, source_link
        )

    def get_download_history(self, limit: int = 50, series_id: Optional[int] = None) -> List[Dict]:
        """Récupère l'historique des téléchargements

        Args:
            limit: Nombre maximum de records à retourner
            series_id: "ajoute une fiche histoire par série" - filtre optionnel, pour la
                fiche historique d'une série précise plutôt que la page /history générale.

        Returns:
            Liste historique
        """
        try:
            db_path = current_app.config.get('DATABASE')
            if not db_path:
                return []

            conn = sqlite3.connect(db_path, timeout=30.0)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()

            cursor.execute(f'''
                SELECT md.id, md.title, md.volume_number, md.client, md.success, md.message, md.created_at, md.source, md.source_link, ad.series_id, s.title AS series_title
                FROM missing_volume_downloads md LEFT JOIN active_downloads ad ON ad.id = md.tracking_id LEFT JOIN series s ON s.id = ad.series_id
                {"WHERE ad.series_id = ?" if series_id is not None else ""}
                ORDER BY md.created_at DESC
                LIMIT ?
            ''', ((series_id, limit) if series_id is not None else (limit,)))

            history = []
            for row in cursor.fetchall():
                history.append({
                    'id': row[0],
                    'title': row[1],
                    'volume_number': row[2],
                    'client': row[3],
                    # NULL signifie que le téléchargement vient d'être lancé :
                    # préserver cet état pour que l'UI affiche "En cours", pas "Échec".
                    'success': None if row[4] is None else bool(row[4]),
                    'message': row[5],
                    'created_at': row[6],
                    'source': row[7],
                    'source_link': row[8], 'series_id': row[9], 'series_title': row[10]
                })
            
            conn.close()
            return history
        except Exception as e:
            print(f"Erreur récupération historique: {e}")
            return []
