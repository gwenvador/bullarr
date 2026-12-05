"""
Routes pour la gestion des bibliothèques
"""
from flask import render_template, request, jsonify, current_app, redirect, url_for
from error_utils import error_message
from path_safety import UnsafePathError, resolve_within, resolve_within_any, configured_root, series_folder_conflict
from archive_utils import list_archive_members
from . import library_bp, import_control
from .scanner import LibraryScanner, COMICINFO_FIELDS, scan_import_lock
from blueprints.bedetheque.pdf_converter import convert_pdf_to_cbz, PdfConversionError
from .zip_converter import convert_zip_to_cbz, package_zip_folders_to_cbz, ZipConversionError, IMAGE_EXTENSIONS as _ZIP_IMAGE_EXTENSIONS
from .archive_converter import classify_archive, convert_mislabeled_archive_in_place
from archive_utils import is_blank_file, has_archive_signature
from blueprints.bedetheque.comicinfo_writer import write_comicinfo_cbz, build_comicinfo_fields, WRITABLE_FORMATS, derive_author_year_from_comicinfo
from blueprints.bedetheque.scraper import match_bedetheque_volume
import sqlite3
import json
import os
import re
import threading
import time
import shutil
import unicodedata
import zipfile
import rarfile
from pathlib import Path
from collections import Counter
from .import_worker import prepare_import_file, transfer_import_file, cleanup_stale_staging, ImportWorkerCancelled


# Potentially blocking filesystem work runs in a separate OS process. A Python
# thread timeout cannot interrupt a hard NFS read, and ThreadPoolExecutor.shutdown()
# waits for the blocked thread. The process boundary lets the scheduler release its
# per-file lock at the deadline even if the killed child remains briefly in kernel I/O.
IMPORT_STEP_TIMEOUT_SECONDS = 300


def _import_staging_directory():
    path = current_app.config.get(
        'IMPORT_STAGING_DIRECTORY',
        os.path.join(os.path.dirname(current_app.config['DATABASE']), 'import-staging')
    )
    os.makedirs(path, exist_ok=True)
    return path


def _sync_komga_after_import(app, unmatched_series, matched_series):
    """Best-effort Komga metadata sync after its asynchronous library scan starts."""
    time.sleep(5)
    with app.app_context():
        from blueprints.komga.client import KomgaClient, KomgaError
        try:
            client = KomgaClient()
            for series_id, title in unmatched_series:
                try:
                    _try_komga_title_match(series_id, title, client)
                except KomgaError:
                    continue
            for series_id, komga_series_id in matched_series:
                try:
                    _sync_komga_books(series_id, komga_series_id, client)
                except KomgaError:
                    continue
        except KomgaError:
            pass


# Empêche un import manuel (execute_import, requête HTTP) et l'import automatique
# (execute_auto_import, tourne sur son propre thread APScheduler - voir
# blueprints/library/scheduler.py) de s'exécuter en même temps : chacun ouvre plusieurs
# connexions SQLite successives pendant sa boucle par fichier, et les faire cohabiter a
# déjà laissé une opération bloquée sur 'started' sans aucun fichier journalisé ("pourquoi
# il y a Aucun fichier détaillé pour cet import"), les deux ayant démarré à 2 secondes
# d'écart. Un simple verrou en mémoire process suffit (les deux tournent dans le même
# process Python, threads différents) - voir son acquisition dans execute_import/
# execute_auto_import.
#
# MÊME OBJET que scan_import_lock (blueprints/library/scanner.py), pas une simple
# coïncidence de nom : scan_single_series fait un DELETE+rebuild complet des volumes
# réellement possédés d'une série depuis un instantané os.listdir(), ce qui perd
# silencieusement une ligne fraîchement écrite par un import concurrent pour cette même
# série si un fichier est renommé pile entre l'instantané et sa lecture (voir le
# Technical rationale retained for maintainability.
_import_execution_lock = scan_import_lock

# "faire un check rapide de vérification d'intégrité du fichier avant de pouvoir
# l'importer" - le test réel (_check_volume_file_validity, CRC zip/testrar/ouverture pdf)
# est fait dès le SCAN (/api/import/scan, voir _append_scanned_file), pas seulement à
# l'exécution de l'import comme le garde-fou déjà en place dans _execute_import_batch -
# "35 fichiers pret a importer" doit refléter la réalité du fichier, pas juste sa
# présence sur disque. Un scan porte sur les mêmes fichiers en boucle (Actualiser, ou le
# rattrapage automatique de loadActiveDownloads) tant qu'ils n'ont pas été importés/
# supprimés - re-tester le CRC d'un gros fichier à CHAQUE scan serait coûteux pour rien
# tant qu'il n'a pas changé sur disque. Cache mémoire (filepath, taille) -> résultat,
# même principe size-keyed que le cache de /verification (CLAUDE.md) mais pour des
# fichiers qui ne sont pas encore dans la table volumes - pas de colonne à réutiliser, un
# simple dict process suffit (ces fichiers sont transitoires: importés ou supprimés en
# quelques scans, jamais besoin de survivre à un redémarrage).
_import_file_validity_cache = {}

# "l'import automatique du fichier etait en cours donc il ne devrait pas y avoir de
# fichier corrompu" - un fichier encore activement écrit par le client de téléchargement
# n'a, PAR DÉFINITION, pas encore une archive complète à cet instant précis : le tester
# EN PLEIN TÉLÉCHARGEMENT renvoie une "corruption" qui n'est en réalité qu'un transfert pas
# terminé, affichée à tort comme si le fichier ne serait JAMAIS valide. Même philosophie de
# stabilité que self._file_size_history (scheduler.py, "toujours besoin d'au moins DEUX
# passages consécutifs à taille inchangée avant tout import") mais pour CE test-ci
# spécifiquement, qui ne la partageait pas jusqu'ici (scan_import_directory/_append_
# scanned_file, exécuté par /api/import/scan, est un chemin séparé du scheduler
# périodique). Retient la taille vue au scan PRÉCÉDENT par chemin - le vrai test CRC/testrar
# n'est lancé qu'une fois la taille identique à deux scans de suite, sinon le fichier reste
# simplement "pas encore vérifié" (validation_error=None) plutôt que faussement corrompu.
_import_file_size_history = {}

# Ces deux dicts sont lus et modifiés par les 8 threads gunicorn (scans d'import, re-test) :
# verrou pour éviter « dictionary changed size during iteration » pendant une purge, et
# plafond (les plus anciennes entrées partent d'abord) si un répertoire d'import énorme
# n'est jamais rescanné.
_import_cache_lock = threading.Lock()
_IMPORT_CACHE_MAX = 5000


def _cap_import_cache(cache):
    # Appelé verrou tenu.
    while len(cache) > _IMPORT_CACHE_MAX:
        cache.pop(next(iter(cache)))


def _check_import_file_validity_cached(filepath, fmt):
    try:
        size = os.path.getsize(filepath)
    except OSError:
        return None
    # Taille ET date de modification : un fichier préalloué (qBittorrent) garde sa taille
    # finale pendant tout le téléchargement, seule sa date change.
    try:
        mtime = os.path.getmtime(filepath)
    except OSError:
        mtime = None
    cache_key = (filepath, size, mtime)
    with _import_cache_lock:
        previous_size = _import_file_size_history.pop(filepath, None)
        _import_file_size_history[filepath] = (size, mtime)
        _cap_import_cache(_import_file_size_history)
        if previous_size != (size, mtime):
            return None
        if cache_key in _import_file_validity_cache:
            return _import_file_validity_cache[cache_key]
    from blueprints.settings.routes import _check_volume_file_validity
    error = _check_volume_file_validity(filepath, fmt)   # hors verrou : peut prendre des secondes
    with _import_cache_lock:
        _import_file_validity_cache[cache_key] = error
        _cap_import_cache(_import_file_validity_cache)
    return error

# Un pack copié par le réseau (Syncthing, NFS, ...) arrive fichier par fichier, parfois
# avec plusieurs minutes d'écart. Les premiers fichiers arrivés peuvent tous être des
# doublons: supprimés, ils laissent le dossier vide, et le pack était alors clos
# ('skipped') alors que ses derniers tomes n'étaient pas encore là - ils n'étaient plus
# jamais repris. Un pack n'est donc clos que lorsqu'aucun fichier n'est apparu ni n'a
# changé de taille depuis PACK_TRANSFER_QUIET_SECONDS (voir note_pack_transfer_activity,
# appelée par le scheduler) et qu'aucun fichier temporaire de transfert ne reste dedans.
# Tant que ce n'est pas le cas il reste 'completed' (en attente d'import) et sa clôture
# est retentée à chaque tick du scheduler (retry_deferred_pack_finalizations).
# En mémoire seulement: après un redémarrage le scheduler revoit tous les fichiers comme
# nouveaux, ce qui relance simplement la période de calme.
# Silence demandé après la dernière arrivée de fichier avant de clore/importer un pack. Les
# fichiers en cours de copie sont déjà repérés par leurs fichiers temporaires (.tmp, .part...):
# ce délai ne couvre que les courtes pauses entre deux fichiers.
PACK_TRANSFER_QUIET_SECONDS = 120
_PACK_TRANSFER_TEMP_SUFFIXES = ('.tmp', '.part', '.partial', '.!qb', '.crdownload', '.filepart')
_pack_transfer_activity = {}
_deferred_pack_finalizations = {}


def _pack_top_level_dir(import_root, filepath):
    """Dossier racine (sous l'import_root) contenant ce fichier, ou None s'il est à plat."""
    parts = os.path.relpath(filepath, import_root).split(os.sep)
    if len(parts) < 2 or parts[0] == os.pardir:
        return None
    return os.path.join(import_root, parts[0])


def note_pack_transfer_activity(import_root, filepath):
    """Un fichier vient d'apparaître ou de changer de taille dans un dossier de pack."""
    top_level_dir = _pack_top_level_dir(import_root, filepath)
    if top_level_dir:
        _pack_transfer_activity[os.path.realpath(top_level_dir)] = time.time()


def _pack_transfer_in_progress(top_level_dir):
    if not top_level_dir:
        return False
    key = os.path.realpath(top_level_dir)
    last_activity = _pack_transfer_activity.get(key)
    if last_activity is not None:
        if time.time() - last_activity < PACK_TRANSFER_QUIET_SECONDS:
            return True
        _pack_transfer_activity.pop(key, None)
    try:
        safe_dir = resolve_within_any(top_level_dir, current_app.config.get('IMPORT_DIRECTORIES', []))
    except UnsafePathError:
        return False
    if os.path.isdir(safe_dir):
        for _root, _dirs, files in os.walk(safe_dir):
            if any(name.lower().endswith(_PACK_TRANSFER_TEMP_SUFFIXES) for name in files):
                return True
    return False


def _is_pack_tracking(tracking_id):
    conn = None
    try:
        conn = sqlite3.connect(current_app.config['DATABASE'], timeout=30.0)
        row = conn.execute('SELECT is_pack FROM active_downloads WHERE id = ?', (tracking_id,)).fetchone()
        return bool(row and row[0])
    except Exception:
        return False
    finally:
        if conn:
            conn.close()


def _download_top_level_dir(source_path):
    """Dossier propre au téléchargement (premier niveau sous un répertoire d'import), ou None
    pour un fichier posé directement à la racine d'un répertoire d'import."""
    for import_root in current_app.config.get('IMPORT_DIRECTORIES', []):
        rel = os.path.relpath(source_path, import_root)
        if rel == os.pardir or rel.startswith(os.pardir + os.sep):
            continue
        parts = rel.split(os.sep)
        if len(parts) < 2:
            return None
        try:
            folder = resolve_within(os.path.join(import_root, parts[0]), import_root)
        except UnsafePathError:
            return None
        return folder if os.path.isdir(folder) else None
    return None


def _promote_download_to_pack(tracking_id):
    """Marque comme pack un téléchargement qui s'avère contenir plusieurs fichiers: regroupé
    sous une ligne repliable dans /import et clos seulement une fois tous ses fichiers traités."""
    conn = None
    try:
        conn = sqlite3.connect(current_app.config['DATABASE'], timeout=30.0)
        conn.execute('UPDATE active_downloads SET is_pack = 1 WHERE id = ? AND is_pack = 0', (tracking_id,))
        conn.commit()
    except Exception as exc:
        print(f"Erreur passage en pack du téléchargement #{tracking_id}: {exc}")
    finally:
        if conn:
            conn.close()


def _pack_has_unfinalized_files(folder_path):
    """True s'il reste dans le dossier du pack un fichier supporté sans résultat d'import
    (importé/remplacé/ignoré) dans l'historique. Les doublons déjà traités qui reviennent
    dans le dossier (resynchronisation, source en lecture seule) ne comptent pas: ils ne
    seront jamais retraités et bloqueraient sinon le pack pour toujours."""
    from .import_history import get_finalized_import_source_paths
    finalized = {os.path.realpath(path) for path in get_finalized_import_source_paths() if path}
    supported_extensions = {'.cbz', '.cbr', '.zip', '.rar', '.pdf'}
    for root, _dirs, files in os.walk(folder_path):
        for filename in files:
            if os.path.splitext(filename)[1].lower() in supported_extensions \
                    and os.path.realpath(os.path.join(root, filename)) not in finalized:
                return True
    return False


def _defer_pack_finalization(tracking_id, top_level_dir, source_path, destination, outcome, source_was_copied):
    """True si le pack reçoit encore des fichiers: il reste 'completed' et sa clôture sera retentée."""
    if not _pack_transfer_in_progress(top_level_dir) or not _is_pack_tracking(tracking_id):
        _deferred_pack_finalizations.pop(tracking_id, None)
        return False
    from blueprints.missing_monitor.downloader import mark_download_completed
    mark_download_completed(tracking_id)
    if tracking_id not in _deferred_pack_finalizations:
        print(f"⏳ Pack #{tracking_id} encore en cours de transfert, clôture différée")
    _deferred_pack_finalizations[tracking_id] = (source_path, destination, outcome, source_was_copied)
    return True


def retry_deferred_pack_finalizations():
    for source_path, destination, outcome, source_was_copied in list(_deferred_pack_finalizations.values()):
        _maybe_complete_tracking_after_move(
            source_path, destination, outcome=outcome, source_was_copied=source_was_copied
        )


_conversion_lock = threading.Lock()


def get_db_connection():
    """Retourne une connexion à la base de données"""
    conn = sqlite3.connect(current_app.config['DATABASE'], timeout=120.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def _notify_import_completed(imported_count, replaced_count, source, logs_to_record=None):
    """Notification Telegram best-effort de fin d'import ("notification pour import
    effectué") - appelée depuis execute_import (manuel) et execute_auto_import
    (planificateur). N'envoie rien si imported_count est 0 (import déclenché mais qui n'a
    au final rien importé, ex: tous les fichiers en échec/doublons), si l'utilisateur a
    décoché ce type de notification dans Settings > Telegram (notify_import_completed),
    ni si Telegram n'est pas configuré/activé (send_telegram_notification gère ce dernier
    cas silencieusement). Ne doit jamais faire échouer l'import appelant : toute erreur
    ici est avalée.

    logs_to_record: la même liste de dicts (filename/series_title/action/volume_id) déjà
    construite par l'appelant pour import_history - réutilisée ici pour afficher, par
    tome, son nom RÉEL une fois renommé (_rename_new_volumes_after_import tourne avant cet
    appel, voir son commentaire) et un lien direct vers sa fiche Bédéthèque plutôt qu'un
    simple compte de fichiers ("BD Importé: Name of the volume (the rename version), Lien
    to bedetheque")."""
    if imported_count <= 0:
        return
    try:
        from notifications import notification_wanted, send_notification, bullarr_link
        if not notification_wanted('import_completed'):
            return
        relevant_entries = [
            entry for entry in (logs_to_record or [])
            if entry.get('action') in ('imported', 'replaced')
        ]
        # Un seul album : fiche complète (titre, genre, auteurs, note, résumé, liens).
        if len(relevant_entries) == 1 and relevant_entries[0].get('series_id'):
            from notifications import album_card
            entry = relevant_entries[0]
            card = album_card(entry['series_id'], volume_id=entry.get('volume_id'))
            if card:
                replaced = entry.get('action') == 'replaced'
                success, errors = send_notification(
                    card['message'], kind='import_completed', icon='🔁' if replaced else '✅',
                    title=card['title'], tags=['books'],
                    action='Remplacé dans la bibliothèque' if replaced else 'Importé',
                    click=card['click'], photo_path=card['photo_path'])
                if errors:
                    print(f"Erreur notification (import terminé): {'; '.join(errors)}")
                return

        conn = get_db_connection()
        bedetheque_url_by_series = {}
        blocks = []
        for entry in relevant_entries:
            # volume_id: posé juste après l'INSERT/UPDATE de la ligne volumes (voir
            # _execute_import_batch) - filename y est déjà celui APRÈS renommage
            # automatique, pas le nom brut du fichier déplacé (souvent illisible, ex:
            # "...@9-art-BD.cbr").
            display_name = None
            volume_id = entry.get('volume_id')
            if volume_id:
                row = conn.execute('SELECT filename FROM volumes WHERE id = ?', (volume_id,)).fetchone()
                if row and row['filename']:
                    display_name = os.path.splitext(row['filename'])[0]
            if not display_name:
                display_name = f"{entry.get('series_title', '')} - {entry.get('filename', '')}".strip(' -')

            series_id = entry.get('series_id')
            bedetheque_url = ''
            bullarr_url = ''
            if series_id:
                if series_id not in bedetheque_url_by_series:
                    srow = conn.execute(
                        'SELECT bedetheque_url FROM series WHERE id = ?', (series_id,)
                    ).fetchone()
                    bedetheque_url_by_series[series_id] = (srow['bedetheque_url'] if srow else None) or ''
                bedetheque_url = bedetheque_url_by_series[series_id]
                # "retire le lien komga et remplace par le lien bullar"
                bullarr_url = bullarr_link(f'/series/{series_id}')

            links = '\n'.join(url for url in (bedetheque_url, bullarr_url) if url)
            blocks.append(f"{display_name}\n{links}" if links else display_name)
        conn.close()

        message = ""
        if blocks:
            sample = blocks[:10]
            message = "\n" + "\n\n".join(sample)
            if len(blocks) > len(sample):
                message += f"\n\n… et {len(blocks) - len(sample)} autre(s)"
        else:
            message = f"{imported_count} fichier(s) ajouté(s) à la bibliothèque"

        from notifications import series_cover_path
        series_ids = {entry['series_id'] for entry in relevant_entries if entry.get('series_id')}
        photo_path = series_cover_path(next(iter(series_ids))) if len(series_ids) == 1 else None
        click = bullarr_link(f'/series/{next(iter(series_ids))}') if len(series_ids) == 1 else None

        success, errors = send_notification(
            message, kind='import_completed', title=f"{len(blocks) or imported_count} BD", action='Importé',
            tags=['books'],
            click=click or None, photo_path=photo_path)
        if errors:
            print(f"Erreur notification (import terminé): {'; '.join(errors)}")
    except Exception as e:
        print(f"Erreur notification (import terminé): {e}")


# UnsafePathError, resolve_within, resolve_within_any, configured_root: voir path_safety.py


def sanitize_path_component(name, label='nom'):
    """Valide qu'une chaîne fournie par le client et destinée à devenir un unique
    composant de chemin (nom de série, nom de fichier...) ne contient ni séparateur
    ni séquence d'évasion ('..'), pour empêcher un nom comme '../../etc' de sortir
    du répertoire dans lequel il est censé être joint. Lève UnsafePathError sinon."""
    if not name or name in ('.', '..') or os.sep in name or (os.altsep and os.altsep in name):
        raise UnsafePathError(f"{label} invalide: {name!r}")
    return name


# Ordre de préférence des formats en cas de doublon (le plus petit numéro gagne)
FORMAT_PRIORITY = {'cbz': 0, 'zip': 0, 'cbr': 1, 'rar': 1, 'pdf': 2}

# "why were [file] replaced? the file was not much bigger so no need to replace" (cas
# Technical rationale retained for maintainability.
MIN_REPLACE_SIZE_MARGIN = 0.05


def get_format_priority(fmt):
    """Retourne le rang de préférence d'un format (plus petit = préféré)"""
    return FORMAT_PRIORITY.get((fmt or '').lower(), 99)


def is_better_volume(new_size, existing_size):
    """Technical rationale and compatibility constraints for this code path."""
    return new_size > existing_size * (1 + MIN_REPLACE_SIZE_MARGIN)


def _title_words(text):
    return {w for w in _normalize_title_for_match(text or '').split() if len(w) >= 3}


def _volume_matching_title(cursor, volume_ids, source_name):
    """Album (parmi volume_ids) dont le titre - Bédéthèque, ou à défaut le nom du fichier
    déjà importé - recoupe le nom source par au moins un mot distinctif, de façon unique.
    None si aucun ne correspond."""
    source_words = _title_words(source_name)
    if not source_words:
        return None
    placeholders = ','.join('?' for _ in volume_ids)
    rows = cursor.execute(
        f'SELECT v.id, v.comicinfo, v.filename, s.title FROM volumes v LEFT JOIN series s ON s.id = v.series_id '
        f'WHERE v.id IN ({placeholders})', list(volume_ids)).fetchall()
    scored = []
    for volume_id, comicinfo, filename, series_title in rows:
        try:
            title = (json.loads(comicinfo or '{}') or {}).get('title') or ''
        except (TypeError, ValueError):
            title = ''
        words = _title_words(title or os.path.splitext(filename or '')[0]) - _title_words(series_title) - {'hors', 'serie', 'int', 'integrale'}
        scored.append((len(source_words & words), volume_id))
    scored.sort(reverse=True)
    if not scored or scored[0][0] == 0 or (len(scored) > 1 and scored[0][0] == scored[1][0]):
        return None
    return scored[0][1]


def pick_volume_by_title(cursor, volume_ids, source_name):
    """Parmi plusieurs albums qui partagent un même numéro (ex. hors-séries numérotés par
    année: « HS2020 . Fais ta BD » et « HS2020/10 . La galaxie des Bizarres »), retourne l'id
    de celui dont le titre recoupe le plus le nom du fichier, ou None si aucun ne se détache."""
    source_words = _title_words(source_name)
    if not source_words or len(volume_ids) < 2:
        return None
    placeholders = ','.join('?' for _ in volume_ids)
    scored = []
    for volume_id, comicinfo in cursor.execute(
            f'SELECT id, comicinfo FROM volumes WHERE id IN ({placeholders})', list(volume_ids)).fetchall():
        try:
            title = (json.loads(comicinfo or '{}') or {}).get('title') or ''
        except (TypeError, ValueError):
            title = ''
        scored.append((len(source_words & _title_words(title)), volume_id))
    scored.sort(reverse=True)
    if not scored or scored[0][0] == 0 or (len(scored) > 1 and scored[0][0] == scored[1][0]):
        return None
    return scored[0][1]


def _find_existing_volume_for_import(cursor, series_id, parsed, single_album=False, source_name=None):
    """Technical rationale and compatibility constraints for this code path."""
    if single_album:
        cursor.execute("SELECT id, filepath, file_size, format FROM volumes WHERE series_id = ? ORDER BY (filepath IS NOT NULL), id DESC LIMIT 1", (series_id,))
        existing_volume = cursor.fetchone()

        if existing_volume:
            return existing_volume

    # Spécial rattaché par son id (téléchargement corrigé en « Spécial », voir
    # apply_tracked_volume_and_gate) : beaucoup de spéciaux n'ont pas de libellé, la
    # recherche par special_label ci-dessous ne saurait pas lequel remplir.
    # Même chose pour tout album choisi dans la liste (ou reconnu par son titre, voir
    # _refine_unnumbered_album_from_title) : HS sans numéro, spécial, one-shot…
    if parsed.get('target_volume_id'):
        if parsed.get('is_special'):
            cursor.execute(
                "SELECT id, filepath, file_size, format FROM volumes WHERE id = ? AND series_id = ? "
                "AND COALESCE(is_special, 0) = 1 AND COALESCE(special_label, '') = COALESCE(?, '')",
                (parsed['target_volume_id'], series_id, parsed.get('special_label'))
            )
        else:
            cursor.execute(
                "SELECT id, filepath, file_size, format FROM volumes WHERE id = ? AND series_id = ? "
                "AND COALESCE(is_special, 0) = 0 AND COALESCE(is_hs, 0) = ? AND COALESCE(is_integral, 0) = ? "
                "AND COALESCE(is_episode, 0) = ?",
                (parsed['target_volume_id'], series_id, int(bool(parsed.get('is_hs'))),
                 int(bool(parsed.get('is_integral'))), int(bool(parsed.get('is_episode'))))
            )
        target_row = cursor.fetchone()
        if target_row:
            return target_row

    volume_number = parsed.get('volume')
    is_integral = parsed.get('is_integral')
    integral_number = parsed.get('integral_number')
    is_hs = parsed.get('is_hs')
    hs_number = parsed.get('hs_number')
    is_episode = parsed.get('is_episode')
    episode_number = parsed.get('episode_number')

    if is_episode:
        # Numéro d'épisode jamais confondu avec volume_number: Bédéthèque numérote un
        # épisode et un tome dans le même champ (Tome 1/Épisode 1 partagent number=1,
        # série #70835 "La Bête") - voir _sync_bedetheque_placeholder_volumes.
        if episode_number is not None:
            query = 'SELECT id, filepath, file_size, format FROM volumes WHERE series_id = ? AND is_episode = 1 AND episode_number = ?'
            params = (series_id, episode_number)
        else:
            query = 'SELECT id, filepath, file_size, format FROM volumes WHERE series_id = ? AND is_episode = 1 AND episode_number IS NULL'
            params = (series_id,)
    elif volume_number is not None and parsed.get('is_bis'):
        # Variante « N Bis » choisie explicitement (recherche depuis la fiche série) :
        # jamais le tome N principal, qui garde son propre fichier.
        # Suffixe exact d'abord (« Bis », « a »), sinon une variante Bédéthèque qui commence
        # par ce suffixe suivi de chiffres (« a » -> « a1994 », jamais « b » -> « Bis »).
        query = ('SELECT id, filepath, file_size, format FROM volumes WHERE series_id = ? AND volume_number = ? '
                 'AND COALESCE(is_bis, 0) = 1 AND (LOWER(COALESCE(bis_suffix, \'\')) = LOWER(?) '
                 'OR LOWER(COALESCE(bis_suffix, \'\')) GLOB LOWER(?) || \'[0-9]*\') '
                 'ORDER BY (LOWER(COALESCE(bis_suffix, \'\')) = LOWER(?)) DESC')
        suffix = parsed.get('bis_suffix') or ''
        params = (series_id, volume_number, suffix, suffix, suffix)
    elif volume_number is not None:
        # Un fichier « tome N » doit remplir le tome principal, jamais le dernier
        # placeholder N Bis / N TL créé pour une autre édition du même numéro.
        query = 'SELECT id, filepath, file_size, format FROM volumes WHERE series_id = ? AND volume_number = ? AND COALESCE(is_bis, 0) = 0'
        params = (series_id, volume_number)
    elif is_integral:
        if integral_number is not None:
            query = 'SELECT id, filepath, file_size, format FROM volumes WHERE series_id = ? AND is_integral = 1 AND integral_number = ?'
            params = (series_id, integral_number)
        else:
            query = 'SELECT id, filepath, file_size, format FROM volumes WHERE series_id = ? AND is_integral = 1 AND integral_number IS NULL'
            params = (series_id,)
    elif is_hs:
        if hs_number is not None:
            query = 'SELECT id, filepath, file_size, format FROM volumes WHERE series_id = ? AND is_hs = 1 AND hs_number = ?'
            params = (series_id, hs_number)
        else:
            query = 'SELECT id, filepath, file_size, format FROM volumes WHERE series_id = ? AND is_hs = 1 AND hs_number IS NULL'
            params = (series_id,)
    elif parsed.get('is_special'):
        special_label = parsed.get('special_label')
        if special_label:
            query = 'SELECT id, filepath, file_size, format FROM volumes WHERE series_id = ? AND is_special = 1 AND special_label = ?'
            params = (series_id, special_label)
        else:
            query = None
            params = ()
    else:
        # One-shot (ni numéro de tome, ni intégrale, ni hors-série, ni épisode - un
        # placeholder épisode partage lui aussi volume_number NULL/is_integral=0/is_hs=0,
        # il ne doit pas être pris à tort pour "le" one-shot de la série)
        query = 'SELECT id, filepath, file_size, format FROM volumes WHERE series_id = ? AND volume_number IS NULL AND is_integral = 0 AND is_hs = 0 AND is_episode = 0 AND is_special = 0'
        params = (series_id,)

    if query is None:
        existing_volume = None
    else:
        cursor.execute(query + (', id DESC' if ' ORDER BY ' in query else ' ORDER BY id DESC'), params)
        candidates = cursor.fetchall()
        existing_volume = candidates[0] if candidates else None
        # Hors-série / intégrale / épisode SANS numéro: « HS - Le Rayon U » et « HS - Le Théâtre
        # du Mystère » ne sont pas le même album. Seul un titre qui correspond désigne l'album
        # existant; sinon c'est un nouvel album (et non un doublon à ignorer).
        unnumbered_typed = (
            (is_hs and hs_number is None) or (is_integral and integral_number is None)
            or (is_episode and episode_number is None)
        )
        if unnumbered_typed and candidates and source_name:
            chosen = _volume_matching_title(cursor, [row[0] for row in candidates], source_name)
            existing_volume = next((row for row in candidates if row[0] == chosen), None)
        # Plusieurs albums sous le même numéro: le titre du fichier départage.
        if len(candidates) > 1 and source_name:
            chosen = pick_volume_by_title(cursor, [row[0] for row in candidates], source_name)
            if chosen is not None:
                existing_volume = next(row for row in candidates if row[0] == chosen)

    if not existing_volume and not is_episode and volume_number is not None:
        # "Bellatrix - 02 - ...cbr": un fichier dont le NOM ne dit pas "Épisode" (donc
        # parsé comme un tome ordinaire ci-dessus) peut quand même viser le MÊME album
        # qu'un placeholder Bédéthèque déjà connu comme épisode - Bédéthèque numérote un
        # épisode et un tome dans le même champ (voir commentaire plus haut sur le
        # branchement is_episode), mais une release ne reprend pas toujours le mot
        # "Épisode" dans son nom de fichier. Repli sur ce placeholder SEULEMENT s'il est
        # encore vide (filepath IS NULL): un épisode déjà rempli par un vrai fichier ne
        # doit jamais être pris pour "le même tome" sur la seule foi d'un numéro qui
        # coïncide, trop fragile une fois du contenu réel en place des deux côtés.
        cursor.execute('''
            SELECT id, filepath, file_size, format FROM volumes
            WHERE series_id = ? AND is_episode = 1 AND episode_number = ? AND filepath IS NULL
            ORDER BY id DESC LIMIT 1
        ''', (series_id, volume_number))
        existing_volume = cursor.fetchone()

    if existing_volume:
        return existing_volume[0], existing_volume[1], existing_volume[2], existing_volume[3]
    return None, None, 0, None


# ========== ROUTES HTML ==========

@library_bp.route('/')
def index():
    """Technical rationale and compatibility constraints for this code path."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('SELECT id, COALESCE(is_default, 0) AS is_default FROM libraries')
    libraries = cursor.fetchall()
    conn.close()
    from blueprints.auth.roles import filter_libraries
    libraries = filter_libraries(libraries)
    if libraries and not any(lib['is_default'] for lib in libraries):
        # Lecteur sans accès à la bibliothèque par défaut : sa première bibliothèque.
        from blueprints.auth.roles import has_restrictions
        if has_restrictions() and not request.args.get('all'):
            return redirect(url_for('library.library_detail', library_id=libraries[0]['id']))

    if not request.args.get('all'):
        default = next((lib for lib in libraries if lib['is_default']), None)
        if default is None and len(libraries) == 1:
            default = libraries[0]
        if default is not None:
            return redirect(url_for('library.library_detail', library_id=default['id']))

    return render_template('index.html')


@library_bp.route('/library/<int:library_id>')
def library_detail(library_id):
    """Détails d'une bibliothèque"""
    return render_template('library.html', library_id=library_id)


@library_bp.route('/series/<int:series_id>')
def series_detail_page(series_id):
    """Page dédiée au détail d'une série (remplace l'ancienne vue modale)"""
    return render_template('series-detail.html', series_id=series_id)


@library_bp.route('/import')
def import_page():
    """Page d'import de BD"""
    return render_template('import.html')


@library_bp.route('/missing-monitor')
def missing_monitor_page():
    """Page de surveillance des volumes manquants"""
    return render_template('missing-monitor.html')


@library_bp.route('/validation')
def auto_acquire_review_page():
    """File centrale des décisions nécessitant une intervention manuelle."""
    return render_template('validation.html')


@library_bp.route('/bedetheque-enrich')
def bedetheque_enrich_page():
    """Page dédiée à l'enrichissement Bédéthèque (série unique, par lot, ou bibliothèque
    entière) - restauration de l'ancienne page /nautiljon, adaptée à Bédéthèque. Vit dans
    library_bp (et non bedetheque_bp) car ce dernier est enregistré avec le préfixe
    /api/bedetheque: une route de page ne peut pas en être exemptée individuellement."""
    return render_template('bedetheque-enrich.html')


# ========== API ==========

@library_bp.route('/api/auto-acquire/reviews', methods=['GET'])
def auto_acquire_reviews():
    from blueprints.bedetheque.auto_acquire import get_manual_reviews
    return jsonify(get_manual_reviews())


@library_bp.route('/api/auto-acquire/reviews/count', methods=['GET'])
def auto_acquire_reviews_count():
    from blueprints.bedetheque.auto_acquire import get_manual_reviews
    return jsonify({'count': len(get_manual_reviews())})


@library_bp.route('/api/auto-acquire/reviews/series-match', methods=['POST'])
def queue_series_match_review_route():
    """Record a Nouveautés item whose series resolver could not match it."""
    data = request.get_json(silent=True) or {}
    title = (data.get('series_title') or data.get('title') or '').strip()
    candidates = data.get('candidates') or []
    if not title or not candidates:
        return jsonify({'success': False, 'error': 'Titre et candidat requis'}), 400
    from blueprints.bedetheque.auto_acquire import queue_series_match_review
    queue_series_match_review(title, candidates, (data.get('reason') or '').strip() or
                              'La série n’a pas pu être associée automatiquement.')
    return jsonify({'success': True})


@library_bp.route('/api/auto-acquire/reviews/<int:review_id>/download', methods=['POST'])
def download_auto_acquire_review_candidate(review_id):
    data = request.get_json(silent=True) or {}
    from blueprints.bedetheque.auto_acquire import download_manual_review_candidate
    success, message = download_manual_review_candidate(review_id, data.get('candidate_index'))
    return jsonify({'success': success, 'message': message}), (200 if success else 400)


@library_bp.route('/api/auto-acquire/reviews/<int:review_id>/resolve', methods=['POST'])
def resolve_auto_acquire_review(review_id):
    from blueprints.bedetheque.auto_acquire import resolve_manual_review
    if not resolve_manual_review(review_id):
        return jsonify({'success': False, 'error': 'Validation introuvable ou déjà traitée'}), 404
    return jsonify({'success': True})


@library_bp.route('/api/auto-acquire/reviews/<int:review_id>/match-series', methods=['POST'])
def match_auto_acquire_review_series(review_id):
    """Rattache une ligne "Série à matcher" de /validation à une fiche Bédéthèque choisie
    manuellement - voir match_manual_review_series."""
    data = request.get_json(silent=True) or {}
    url = (data.get('url') or '').strip()
    if not url:
        return jsonify({'success': False, 'error': 'URL Bédéthèque requise'}), 400
    from blueprints.bedetheque.auto_acquire import match_manual_review_series
    success, error, series_id = match_manual_review_series(review_id, url, data.get('library_id'))
    if not success:
        return jsonify({'success': False, 'error': error}), 400
    return jsonify({'success': True, 'series_id': series_id})


@library_bp.route('/api/libraries', methods=['GET', 'POST'])
def libraries():
    """Liste ou crée des bibliothèques"""
    
    if request.method == 'GET':
        # Lister toutes les bibliothèques
        conn = get_db_connection()
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT 
                l.id,
                l.name,
                l.path,
                l.description,
                l.created_at,
                l.last_scanned,
                COALESCE(l.is_default, 0) as is_default,
                COUNT(DISTINCT s.id) as series_count,
                COUNT(v.id) as volumes_count
            FROM libraries l
            LEFT JOIN series s ON s.library_id = l.id
            LEFT JOIN volumes v ON v.series_id = s.id
            GROUP BY l.id
            ORDER BY COALESCE(l.is_default, 0) DESC, l.name
        ''')
        
        libraries = []
        for row in cursor.fetchall():
            libraries.append({
                'id': row['id'],
                'name': row['name'],
                'path': row['path'],
                'description': row['description'],
                'created_at': row['created_at'],
                'last_scanned': row['last_scanned'],
                'is_default': bool(row['is_default']),
                'series_count': row['series_count'],
                'volumes_count': row['volumes_count']
            })
        
        conn.close()
        from blueprints.auth.roles import filter_libraries
        return jsonify(filter_libraries(libraries))
    
    else:  # POST
        # Créer une nouvelle bibliothèque
        data = request.get_json(silent=True) or {}
        name = data.get('name')
        path = data.get('path')
        description = data.get('description', '')
        
        if not name or not path:
            return jsonify({'success': False, 'error': 'Nom et chemin requis'}), 400
        
        try:
            conn = get_db_connection()
            cursor = conn.cursor()
            
            cursor.execute('''
                INSERT INTO libraries (name, path, description)
                VALUES (?, ?, ?)
            ''', (name, path, description))
            
            library_id = cursor.lastrowid
            conn.commit()
            conn.close()
            
            return jsonify({'success': True, 'id': library_id})
        
        except sqlite3.IntegrityError:
            return jsonify({'success': False, 'error': 'Une bibliothèque avec ce nom existe déjà'}), 400
        except Exception as e:
            return jsonify({'success': False, 'error': error_message(e)}), 500


@library_bp.route('/api/libraries/<int:library_id>/onboard', methods=['POST'])
def start_library_onboard(library_id):
    """"I want to set up adding a new bibliothèque from existing files. it will need to
    match series and checking current comicinfo" - enchaîne scan + matching Bédéthèque
    par titre + résumé ComicInfo pour une bibliothèque qui contient déjà des fichiers
    (voir library/onboarding.py pour le raisonnement complet). Tourne en arrière-plan
    (même contrat que /api/bedetheque/update-metadata/... - démarre puis répond
    immédiatement, la progression se suit via GET .../onboard/status) : un scan +
    plusieurs recherches Bédéthèque séquentielles dépasserait le timeout d'un reverse
    proxy si on attendait la réponse HTTP directement."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('SELECT id FROM libraries WHERE id = ?', (library_id,))
    if not cursor.fetchone():
        conn.close()
        return jsonify({'success': False, 'error': 'Bibliothèque non trouvée'}), 404
    conn.close()

    from . import onboarding
    started = onboarding.start_library_onboarding(current_app._get_current_object(), library_id)
    if not started:
        return jsonify({'success': False, 'error': 'Un import est déjà en cours pour cette bibliothèque'}), 409
    return jsonify({'success': True, 'started': True})


@library_bp.route('/api/libraries/<int:library_id>/onboard/status', methods=['GET'])
def get_library_onboard_status(library_id):
    """Progression de l'import guidé démarré par POST .../onboard - voir
    library/onboarding.py. running:false + phase:'done'/'error' signale la fin (succès ou
    échec, voir error). null tant qu'aucun import n'a jamais été lancé pour cette
    bibliothèque dans ce process."""
    from . import onboarding
    status = onboarding.get_onboard_status(library_id)
    if status is None:
        return jsonify({'success': True, 'status': None})
    return jsonify({'success': True, 'status': status})


@library_bp.route('/api/libraries/<int:library_id>', methods=['GET', 'PUT', 'DELETE'])
def library_operations(library_id):
    """Récupère, renomme ou supprime une bibliothèque"""

    if request.method == 'PUT':
        # Modifie le nom et/ou la description (champs absents : inchangés). Le chemin sur
        # le disque n'est pas modifiable ici : le changer demanderait de déplacer tous
        # les fichiers et de réécrire les chemins des séries et des tomes.
        data = request.get_json(silent=True) or {}
        updates = {}
        if 'name' in data:
            name = (data.get('name') or '').strip()
            if not name:
                return jsonify({'success': False, 'error': 'Le nom est requis'}), 400
            updates['name'] = name
        if 'description' in data:
            updates['description'] = (data.get('description') or '').strip()
        make_default = data.get('is_default') if 'is_default' in data else None
        if make_default is not None:
            updates['is_default'] = 1 if make_default else 0
        if not updates:
            return jsonify({'success': False, 'error': 'Rien à modifier'}), 400

        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT id FROM libraries WHERE id = ?', (library_id,))
        if not cursor.fetchone():
            conn.close()
            return jsonify({'success': False, 'error': 'Bibliothèque non trouvée'}), 404

        try:
            if updates.get('is_default'):
                cursor.execute('UPDATE libraries SET is_default = 0 WHERE id != ?', (library_id,))
            assignments = ', '.join(f'{column} = ?' for column in updates)
            cursor.execute(f'UPDATE libraries SET {assignments} WHERE id = ?', (*updates.values(), library_id))
            conn.commit()
        except sqlite3.IntegrityError:
            conn.close()
            return jsonify({'success': False, 'error': 'Une bibliothèque avec ce nom existe déjà'}), 400
        conn.close()

        return jsonify({'success': True, **updates})

    if request.method == 'GET':
        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute('SELECT * FROM libraries WHERE id = ?', (library_id,))
        library = cursor.fetchone()
        conn.close()

        if not library:
            return jsonify({'error': 'Bibliothèque non trouvée'}), 404

        return jsonify({
            'id': library['id'],
            'name': library['name'],
            'path': library['path'],
            'description': library['description']
        })
    
    else:  # DELETE
        try:
            conn = get_db_connection()
            cursor = conn.cursor()
            
            cursor.execute('DELETE FROM libraries WHERE id = ?', (library_id,))
            if cursor.rowcount == 0:
                conn.close()
                return jsonify({'success': False, 'error': 'Bibliothèque non trouvée'}), 404
            
            conn.commit()
            conn.close()
            
            return jsonify({'success': True})
        
        except Exception as e:
            return jsonify({'success': False, 'error': error_message(e)}), 500


@library_bp.route('/api/scan/<int:library_id>', methods=['POST'])
def scan_library(library_id):
    """Start a library scan without holding the HTTP request open."""
    conn = get_db_connection()
    row = conn.execute('SELECT name, path FROM libraries WHERE id = ?', (library_id,)).fetchone()
    conn.close()
    if not row:
        return jsonify({'success': False, 'error': 'Bibliothèque non trouvée'}), 404
    if not os.path.isdir(row['path']):
        return jsonify({'success': False, 'error': f"Dossier inaccessible: {row['path']}"}), 400
    from .scan_jobs import start_scan
    force = request.args.get('force', '').lower() in ('1', 'true')
    job_id = start_scan(current_app._get_current_object(), 'library', library_id, force)
    if job_id is None:
        return jsonify({'success': False, 'error': 'Un scan est déjà en cours'}), 409
    return jsonify({'success': True, 'job_id': job_id}), 202


@library_bp.route('/api/scan/series/<int:series_id>', methods=['POST'])
def scan_series(series_id):
    """Start a series scan without holding the HTTP request open."""
    conn = get_db_connection()
    row = conn.execute('SELECT id FROM series WHERE id = ?', (series_id,)).fetchone()
    conn.close()
    if not row:
        return jsonify({'success': False, 'error': 'Série non trouvée'}), 404
    from .scan_jobs import start_scan
    force = request.args.get('force', '').lower() in ('1', 'true')
    job_id = start_scan(current_app._get_current_object(), 'series', series_id, force)
    if job_id is None:
        return jsonify({'success': False, 'error': 'Un scan est déjà en cours'}), 409
    return jsonify({'success': True, 'job_id': job_id}), 202


@library_bp.route('/api/scan/jobs/<job_id>', methods=['GET'])
def scan_job_status(job_id):
    from .scan_jobs import get_scan
    job = get_scan(current_app.config['DATABASE'], job_id)
    if job is None:
        return jsonify({'success': False, 'error': 'Scan introuvable'}), 404
    return jsonify({'success': True, 'job': job})


def _get_owned_volumes(cursor, series_id):
    """Récupère les volumes possédés d'une série (numérotés + indicateur one-shot/non numéroté)"""
    # Les fichiers one-shot / non reconnus n'ont pas de volume_number: on les compte
    # quand même comme "1 entrée possédée" plutôt que de les ignorer silencieusement
    cursor.execute('''
        SELECT DISTINCT volume_number FROM volumes
        WHERE series_id = ? AND volume_number IS NOT NULL
    ''', (series_id,))
    owned_volumes = sorted(row['volume_number'] for row in cursor.fetchall())

    cursor.execute('''
        SELECT COUNT(*) FROM volumes WHERE series_id = ? AND volume_number IS NULL
    ''', (series_id,))
    owned_has_unnumbered = cursor.fetchone()[0] > 0

    return owned_volumes, owned_has_unnumbered


def _ebdz_rows_matching_terms(ebdz_cursor, normalized_terms, active_and=''):
    """Lignes ed2k_links (volume, thread_url, thread_id, thread_title) dont le titre ou le
    nom de fichier normalisé contient l'un des termes, dans l'ordre de la table.

    Index FTS5 trigramme (ed2k_links_fts, colonnes déjà normalisées à l'écriture) pour les
    termes de 3 caractères ou plus ; instr() sur ces mêmes colonnes pour un terme plus court.
    Même résultat que `term in titre or term in fichier` sur toute la table, sans la charger.
    Renvoie None si un terme est vide (il correspondrait à toutes les lignes)."""
    terms = list(dict.fromkeys(normalized_terms))
    if any(not term for term in terms):
        return None
    clauses, params = [], []
    fts_terms = [t for t in terms if len(t) >= 3]
    if fts_terms:
        clauses.append('e.id IN (SELECT rowid FROM ed2k_links_fts WHERE ed2k_links_fts MATCH ?)')
        params.append(' OR '.join('"' + t.replace('"', '""') + '"' for t in fts_terms))
    for term in terms:
        if len(term) < 3:
            clauses.append('(instr(e.thread_title_normalized, ?) > 0 OR instr(e.filename_normalized, ?) > 0)')
            params.extend([term, term])
    if not clauses:
        return []
    ebdz_cursor.execute(
        'SELECT e.volume, e.thread_url, e.thread_id, e.thread_title FROM ed2k_links e WHERE ('
        + ' OR '.join(clauses) + ')' + active_and.replace(' removed_at', ' e.removed_at')
        + ' ORDER BY e.id', params)
    return ebdz_cursor.fetchall()


def _bulk_ebdz_autodetect(library_id):
    """Version optimisée de la détection EBDZ automatique par titre (voir
    _ebdz_enrich_series) pour TOUTES les séries non matchées d'une bibliothèque en une
    seule passe, utilisée par le scan de bibliothèque.

    _ebdz_enrich_series refait, pour chaque série, une requête SQL sur ed2k_links avec une
    fonction Python appelée pour chaque ligne (search_normalize): sur une table de
    plusieurs dizaines de milliers de lignes, ça coûte plus d'une seconde par série. Avec
    ne serait-ce que quelques dizaines de séries non matchées, la boucle finissait par
    prendre plusieurs minutes, donnant l'impression que le scan ne terminait jamais.

    Ici, la table ed2k_links est chargée et normalisée UNE SEULE FOIS en mémoire, puis
    chaque série non matchée est comparée par une simple recherche de sous-chaîne en Python
    pur (rapide, pas de traversée Python<->SQLite par ligne). Ne fait rien si aucune série
    non matchée ou si la base EBDZ n'est pas disponible (best-effort, comme l'original).
    """
    from blueprints.search.routes import normalize_search_text, ebdz_title_variants

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        'SELECT id, title, is_oneshot FROM series WHERE library_id = ? AND ebdz_thread_id IS NULL',
        (library_id,)
    )
    unmatched = cursor.fetchall()
    if not unmatched:
        conn.close()
        return

    owned_by_series = {row['id']: _get_owned_volumes(cursor, row['id']) for row in unmatched}

    ebdz_conn = sqlite3.connect(current_app.config['DB_FILE'], timeout=30.0)
    ebdz_cursor = ebdz_conn.cursor()
    ebdz_cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='ed2k_links'")
    if ebdz_cursor.fetchone() is None:
        ebdz_conn.close()
        conn.close()
        return

    from blueprints.ebdz.removed import active_and
    active_filter = active_and(ebdz_cursor)

    for series_row in unmatched:
        series_id = series_row['id']
        series_title = series_row['title']
        is_oneshot = bool(series_row['is_oneshot'])
        owned_volumes, owned_has_unnumbered = owned_by_series[series_id]

        # ebdz_title_variants: voir _ebdz_enrich_series ci-dessus pour le raisonnement
        # complet - même point d'entrée unique que le reste de l'app pour cette logique.
        normalized_terms = [normalize_search_text(term) for term in ebdz_title_variants(series_title)]

        # Index FTS plutôt qu'un parcours Python de toute la table pour chaque série.
        matching_rows = _ebdz_rows_matching_terms(ebdz_cursor, normalized_terms, active_filter)
        if matching_rows is None:
            matching_rows = ebdz_cursor.execute(
                'SELECT volume, thread_url, thread_id, thread_title FROM ed2k_links e WHERE 1=1'
                + active_filter.replace(' removed_at', ' e.removed_at') + ' ORDER BY e.id').fetchall()
        distinct_thread_ids = {row[2] for row in matching_rows if row[2] is not None}

        if len(distinct_thread_ids) == 1:
            matched_thread_id = next(iter(distinct_thread_ids))
            matched_title = next((row[3] for row in matching_rows if row[3]), None)
            ebdz_thread_url = next((row[1] for row in matching_rows if row[1]), None)
            ebdz_volumes = sorted({row[0] for row in matching_rows if row[0] is not None})
            ebdz_has_unnumbered = any(row[0] is None for row in matching_rows)

            missing_volumes = [] if is_oneshot else sorted(set(ebdz_volumes) - set(owned_volumes))
            ebdz_count = len(ebdz_volumes) + (1 if ebdz_has_unnumbered else 0)

            cursor.execute('''
                UPDATE series
                SET ebdz_volumes_count = ?, ebdz_missing_volumes = ?, ebdz_checked_at = CURRENT_TIMESTAMP,
                    ebdz_thread_url = ?, ebdz_thread_id = ?, ebdz_matched_title = ?, ebdz_match_status = 'matched'
                WHERE id = ?
            ''', (ebdz_count, json.dumps(missing_volumes), ebdz_thread_url, matched_thread_id, matched_title, series_id))
        else:
            cursor.execute('''
                UPDATE series
                SET ebdz_volumes_count = NULL, ebdz_missing_volumes = NULL, ebdz_checked_at = CURRENT_TIMESTAMP,
                    ebdz_thread_url = NULL, ebdz_thread_id = NULL, ebdz_matched_title = NULL, ebdz_match_status = 'unmatched'
                WHERE id = ?
            ''', (series_id,))

    ebdz_conn.close()
    conn.commit()
    conn.close()


def _ebdz_enrich_series(series_id):
    """Compare les volumes possédés d'une série au nombre d'entrées uniques trouvées sur EBDZ.

    Si la série est déjà matchée manuellement (ou automatiquement lors d'un précédent
    appel) à un thread EBDZ précis, la comparaison se fait directement sur ce thread
    (simple et fiable). Sinon, une détection automatique par titre est tentée: si elle
    désigne un unique thread sans ambiguïté, il est adopté comme match; sinon la série
    reste "non matchée" et les candidats trouvés sont renvoyés pour un matching manuel.

    Factorisé hors de la route pour être aussi appelable depuis un scan (matching
    automatique d'une série nouvellement créée). Lève ValueError si la série n'existe
    pas, RuntimeError si la base EBDZ n'est pas disponible.
    """
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute('SELECT title, ebdz_thread_id, is_oneshot FROM series WHERE id = ?', (series_id,))
    series_row = cursor.fetchone()

    if not series_row:
        conn.close()
        raise ValueError('Série introuvable')

    series_title = series_row['title']
    matched_thread_id = series_row['ebdz_thread_id']
    is_oneshot = bool(series_row['is_oneshot'])

    owned_volumes, owned_has_unnumbered = _get_owned_volumes(cursor, series_id)
    conn.close()

    ebdz_conn = sqlite3.connect(current_app.config['DB_FILE'], timeout=30.0)
    ebdz_cursor = ebdz_conn.cursor()

    ebdz_cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='ed2k_links'")
    if ebdz_cursor.fetchone() is None:
        ebdz_conn.close()
        raise RuntimeError('Base EBDZ non disponible')

    match_status = 'matched'
    matched_title = None
    candidates = []

    if matched_thread_id is not None:
        # Série déjà matchée à un thread précis: comparaison directe, sans recherche floue
        ebdz_cursor.execute('''
            SELECT volume, thread_url, thread_title FROM ed2k_links WHERE thread_id = ?''' + __import__('blueprints.ebdz.removed', fromlist=['active_and']).active_and(ebdz_cursor) + '''
        ''', (matched_thread_id,))
        rows = ebdz_cursor.fetchall()
        matched_title = next((row[2] for row in rows if row[2]), None)
    else:
        from blueprints.search.routes import normalize_search_text, ebdz_core_title, ebdz_title_variants
        ebdz_conn.create_function('search_normalize', 1, normalize_search_text)

        # ebdz_title_variants: même point d'entrée unique que /api/search et
        # search_ebdz_threads (search/routes.py) - gère à la fois le suffixe
        # parenthèses/crochets local ("Virus (RicardRica)") et l'article en tête/fin de
        # titre ("Le Titre" <-> "Titre, Le"/"Titre (Le)"). "Le grand vide (Murawiec)
        # could not match ebdz only if i ask about grand vide without le": cette fonction
        # ne gérait jusqu'ici que l'article en FIN de titre (get_suffix_article_variants),
        # jamais l'article en TÊTE - voir la docstring d'ebdz_title_variants pour l'
        # historique complet de cette unification.
        search_terms = ebdz_title_variants(series_title)

        normalized_terms = [f'%{normalize_search_text(term)}%' for term in search_terms]

        # En priorité: threads dont le TITRE correspond réellement à un des termes de
        # recherche. Une correspondance sur le nom de fichier seul est bien plus
        # bruitée qu'on ne s'y attend (mot du titre présent par coïncidence dans un nom
        # de fichier sans rapport, tag de collection partagé entre plusieurs séries...
        # voir "Sagesse"/"Echecs"): on ne s'y replie que si AUCUN titre ne correspond
        title_where_clause = ' OR '.join(['search_normalize(thread_title) LIKE ?'] * len(normalized_terms))
        from blueprints.ebdz.removed import active_and
        ebdz_cursor.execute(f'''
            SELECT volume, thread_url, thread_id, thread_title FROM ed2k_links
            WHERE ({title_where_clause}){active_and(ebdz_cursor)}
        ''', normalized_terms)
        all_rows = ebdz_cursor.fetchall()

        if not all_rows:
            filename_where_clause = ' OR '.join(['search_normalize(filename) LIKE ?'] * len(normalized_terms))
            ebdz_cursor.execute(f'''
                SELECT volume, thread_url, thread_id, thread_title FROM ed2k_links
                WHERE ({filename_where_clause}){active_and(ebdz_cursor)}
            ''', normalized_terms)
            all_rows = ebdz_cursor.fetchall()

        distinct_thread_ids = {row[2] for row in all_rows if row[2] is not None}

        # Un titre EBDZ est souvent suivi d'un suffixe entre parenthèses/crochets (nom
        # d'auteur(s), article déplacé pour le tri...), ex: "Echecs [Victor L. Pinel]".
        # On tente donc d'abord une correspondance stricte sur le titre nettoyé de ce
        # suffixe avant de retomber sur la détection par sous-chaîne classique
        # (plusieurs threads peuvent matcher par sous-chaîne sans être le même titre).
        normalized_series_terms = {normalize_search_text(term) for term in search_terms}
        exact_title_thread_ids = {
            row[2] for row in all_rows
            if row[2] is not None
            and normalize_search_text(ebdz_core_title(row[3] or '')) in normalized_series_terms
        }

        if len(exact_title_thread_ids) == 1:
            matched_thread_id = next(iter(exact_title_thread_ids))
            rows = [row for row in all_rows if row[2] == matched_thread_id]
            matched_title = next((row[3] for row in rows if row[3]), None)
        elif len(distinct_thread_ids) == 1:
            # Un seul thread trouvé, sans ambiguïté: on l'adopte automatiquement comme match
            matched_thread_id = next(iter(distinct_thread_ids))
            rows = all_rows
            matched_title = next((row[3] for row in rows if row[3]), None)
        else:
            match_status = 'unmatched'
            rows = []
            seen = set()
            for row in all_rows:
                thread_id = row[2]
                if thread_id is None or thread_id in seen:
                    continue
                seen.add(thread_id)
                candidates.append({'thread_id': thread_id, 'thread_title': row[3], 'thread_url': row[1]})

    ebdz_conn.close()

    ebdz_volumes = sorted({row[0] for row in rows if row[0] is not None})
    ebdz_has_unnumbered = any(row[0] is None for row in rows)
    ebdz_thread_url = next((row[1] for row in rows if row[1]), None)

    # Sur un one-shot, il n'y a pas de numérotation de tomes à comparer: le fichier
    # unique possédé EST l'oeuvre complète, même si EBDZ la référence en plusieurs
    # entrées numérotées. On ne calcule/persiste donc aucun volume "manquant"
    missing_volumes = [] if is_oneshot else sorted(set(ebdz_volumes) - set(owned_volumes))

    owned_count = len(owned_volumes) + (1 if owned_has_unnumbered else 0)
    ebdz_count = len(ebdz_volumes) + (1 if ebdz_has_unnumbered else 0)
    # Une release one-shot/non numérotée trouvée sur EBDZ mais absente de la collection
    unnumbered_missing = not is_oneshot and ebdz_has_unnumbered and not owned_has_unnumbered

    # Persister le résultat pour qu'il reste visible après un rechargement de la page
    conn = get_db_connection()
    if match_status == 'matched':
        conn.execute('''
            UPDATE series
            SET ebdz_volumes_count = ?, ebdz_missing_volumes = ?, ebdz_checked_at = CURRENT_TIMESTAMP,
                ebdz_thread_url = ?, ebdz_thread_id = ?, ebdz_matched_title = ?, ebdz_match_status = 'matched'
            WHERE id = ?
        ''', (ebdz_count, json.dumps(missing_volumes), ebdz_thread_url, matched_thread_id, matched_title, series_id))
    else:
        conn.execute('''
            UPDATE series
            SET ebdz_volumes_count = NULL, ebdz_missing_volumes = NULL, ebdz_checked_at = CURRENT_TIMESTAMP,
                ebdz_thread_url = NULL, ebdz_thread_id = NULL, ebdz_matched_title = NULL, ebdz_match_status = 'unmatched'
            WHERE id = ?
        ''', (series_id,))
    conn.commit()
    conn.close()

    return {
        'series_title': series_title,
        'match_status': match_status,
        'matched_title': matched_title,
        'ebdz_thread_id': matched_thread_id if match_status == 'matched' else None,
        'candidates': candidates,
        'owned_count': owned_count,
        'ebdz_count': ebdz_count if match_status == 'matched' else None,
        'owned_volumes': owned_volumes,
        'ebdz_volumes': ebdz_volumes if match_status == 'matched' else [],
        'missing_volumes': missing_volumes if match_status == 'matched' else [],
        'unnumbered_missing': unnumbered_missing,
        'ebdz_thread_url': ebdz_thread_url if match_status == 'matched' else None
    }


@library_bp.route('/api/series/<int:series_id>/ebdz-enrich', methods=['POST'])
def enrich_series_ebdz(series_id):
    """Compare les volumes possédés d'une série au nombre d'entrées uniques trouvées sur EBDZ
    (voir _ebdz_enrich_series pour le détail du matching automatique par titre)."""
    try:
        result = _ebdz_enrich_series(series_id)
    except ValueError as e:
        return jsonify({'success': False, 'error': error_message(e)}), 404
    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e)}), 500

    result['success'] = True
    return jsonify(result)


@library_bp.route('/api/series/<int:series_id>/ebdz-candidates', methods=['GET'])
def ebdz_match_candidates(series_id):
    """Recherche des threads EBDZ candidats pour un matching manuel.

    Par défaut recherche sur le titre de la série, mais accepte un paramètre ?q= pour
    affiner la recherche si le titre local ne correspond pas au titre EBDZ.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT title FROM series WHERE id = ?', (series_id,))
        series_row = cursor.fetchone()
        conn.close()

        if not series_row:
            return jsonify({'success': False, 'error': 'Série introuvable'}), 404

        query = request.args.get('q', '').strip() or series_row['title']

        from blueprints.search.routes import search_ebdz_threads
        try:
            candidates = search_ebdz_threads(query)
        except LookupError as e:
            return jsonify({'success': False, 'error': error_message(e)}), 500

        return jsonify({'success': True, 'candidates': candidates})

    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e)}), 500


@library_bp.route('/api/series/<int:series_id>/ebdz-match', methods=['POST'])
def ebdz_match_series(series_id):
    """Matche manuellement une série à un thread EBDZ précis (choisi par l'utilisateur, ou
    collé sous forme d'URL de thread - le tid= y est extrait, même regex que le scraper).
    Le thread doit déjà avoir été scrapé (présent dans ed2k_links): contrairement à
    Bedetheque, il n'y a pas de requête live sur une URL arbitraire."""
    try:
        data = request.get_json(silent=True) or {}
        thread_id = data.get('thread_id')
        thread_url = (data.get('thread_url') or '').strip()

        if thread_id is None and thread_url:
            tid_match = re.search(r'tid=(\d+)', thread_url)
            if not tid_match:
                return jsonify({'success': False, 'error': "Impossible de trouver le tid dans cette URL"}), 400
            thread_id = int(tid_match.group(1))

        if thread_id is None:
            return jsonify({'success': False, 'error': 'thread_id ou thread_url requis'}), 400

        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT title FROM series WHERE id = ?', (series_id,))
        series_row = cursor.fetchone()

        if not series_row:
            conn.close()
            return jsonify({'success': False, 'error': 'Série introuvable'}), 404

        owned_volumes, owned_has_unnumbered = _get_owned_volumes(cursor, series_id)
        conn.close()

        ebdz_conn = sqlite3.connect(current_app.config['DB_FILE'], timeout=30.0)
        ebdz_cursor = ebdz_conn.cursor()
        ebdz_cursor.execute('''
            SELECT volume, thread_url, thread_title FROM ed2k_links WHERE thread_id = ?''' + __import__('blueprints.ebdz.removed', fromlist=['active_and']).active_and(ebdz_cursor) + '''
        ''', (thread_id,))
        rows = ebdz_cursor.fetchall()
        ebdz_conn.close()

        # Sujet jamais scrapé, ou scrapé sans lien (liens ajoutés ensuite en modifiant le premier
        # message : le nombre de réponses n'a pas changé, le scraper ne le relit pas) : on le lit
        # en direct, on enregistre ses liens et son titre, puis on rapproche la série.
        live = None
        if not rows:
            from blueprints.ebdz.live_thread import EbdzThreadError, scrape_thread_now
            from blueprints.ebdz.routes import load_ebdz_config
            try:
                live = scrape_thread_now(thread_id, load_ebdz_config(), current_app.config['DB_FILE'])
            except EbdzThreadError as exc:
                return jsonify({'success': False, 'error': error_message(exc)}), 502
            ebdz_conn = sqlite3.connect(current_app.config['DB_FILE'], timeout=30.0)
            rows = ebdz_conn.execute('''
                SELECT volume, thread_url, thread_title FROM ed2k_links WHERE thread_id = ?''' + __import__('blueprints.ebdz.removed', fromlist=['active_and']).active_and(ebdz_conn) + '''
            ''', (thread_id,)).fetchall()
            ebdz_conn.close()

        if not rows and not live:
            return jsonify({'success': False, 'error': 'Thread EBDZ introuvable'}), 404

        matched_title = next((row[2] for row in rows if row[2]), None) or (live or {}).get('title')
        ebdz_thread_url = next((row[1] for row in rows if row[1]), None) or (live or {}).get('url')

        ebdz_volumes = sorted({row[0] for row in rows if row[0] is not None})
        ebdz_has_unnumbered = any(row[0] is None for row in rows)

        missing_volumes = sorted(set(ebdz_volumes) - set(owned_volumes))
        owned_count = len(owned_volumes) + (1 if owned_has_unnumbered else 0)
        ebdz_count = len(ebdz_volumes) + (1 if ebdz_has_unnumbered else 0)
        unnumbered_missing = ebdz_has_unnumbered and not owned_has_unnumbered

        conn = get_db_connection()
        conn.execute('''
            UPDATE series
            SET ebdz_volumes_count = ?, ebdz_missing_volumes = ?, ebdz_checked_at = CURRENT_TIMESTAMP,
                ebdz_thread_url = ?, ebdz_thread_id = ?, ebdz_matched_title = ?, ebdz_match_status = 'matched'
            WHERE id = ?
        ''', (ebdz_count, json.dumps(missing_volumes), ebdz_thread_url, thread_id, matched_title, series_id))
        conn.commit()
        conn.close()

        return jsonify({
            'success': True,
            'match_status': 'matched',
            'matched_title': matched_title,
            'ebdz_thread_id': thread_id,
            'owned_count': owned_count,
            'ebdz_count': ebdz_count,
            'missing_volumes': missing_volumes,
            'unnumbered_missing': unnumbered_missing,
            'ebdz_thread_url': ebdz_thread_url,
            # Sujet relu en direct : nombre de liens ed2k trouvés (0 = rapproché, mais sans fichier connu).
            'live_scraped': bool(live),
            'links_found': (live or {}).get('links', 0)
        })

    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e)}), 500


@library_bp.route('/api/series/<int:series_id>/ebdz-unmatch', methods=['POST'])
def ebdz_unmatch_series(series_id):
    """Retire le matching EBDZ d'une série (pour la re-matcher manuellement ensuite)"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT id FROM series WHERE id = ?', (series_id,))
        if not cursor.fetchone():
            conn.close()
            return jsonify({'success': False, 'error': 'Série introuvable'}), 404

        conn.execute('''
            UPDATE series
            SET ebdz_volumes_count = NULL, ebdz_missing_volumes = NULL, ebdz_checked_at = CURRENT_TIMESTAMP,
                ebdz_thread_url = NULL, ebdz_thread_id = NULL, ebdz_matched_title = NULL, ebdz_match_status = 'unmatched'
            WHERE id = ?
        ''', (series_id,))
        conn.commit()
        conn.close()

        return jsonify({'success': True, 'match_status': 'unmatched'})

    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e)}), 500


def _download_komga_cover(komga_series_id, client):
    """Télécharge la vignette d'une série Komga et la sauvegarde localement.
    Retourne le chemin relatif (servi via /covers/...) ou None en cas d'échec."""
    content, content_type = client.download_thumbnail(komga_series_id)
    if not content:
        return None

    ext = '.jpg'
    if content_type and 'png' in content_type:
        ext = '.png'
    elif content_type and 'webp' in content_type:
        ext = '.webp'

    covers_dir = os.path.join(current_app.config['COVERS_DIR'], 'komga')
    os.makedirs(covers_dir, exist_ok=True)
    filename = f"{komga_series_id}{ext}"
    filepath = os.path.join(covers_dir, filename)

    with open(filepath, 'wb') as f:
        f.write(content)

    return f"covers/komga/{filename}"


def _sync_komga_books(series_id, komga_series_id, client):
    """Technical rationale and compatibility constraints for this code path."""
    from blueprints.komga.client import KomgaError, KomgaSeriesNotFoundError

    def _resync_stale_match():
        conn = get_db_connection()
        row = conn.execute('SELECT title FROM series WHERE id = ?', (series_id,)).fetchone()
        conn.close()
        if row and _try_komga_title_match(series_id, row['title'], client):
            return
        _clear_komga_match(series_id)

    try:
        books = client.get_series_books(komga_series_id)
    except KomgaSeriesNotFoundError:
        _resync_stale_match()
        return
    except KomgaError:
        return

    if not books:
        # Une série avec un komga_series_id périmé (recréée sous un nouvel id côté Komga)
        # Technical rationale retained for maintainability.
        conn = get_db_connection()
        local_files = conn.execute('SELECT filename FROM volumes WHERE series_id = ?', (series_id,)).fetchall()
        conn.close()
        has_local_files = any(v['filename'] for v in local_files)
        if has_local_files:
            try:
                client.get_series(komga_series_id)
            except KomgaSeriesNotFoundError:
                _resync_stale_match()
                return
            except KomgaError:
                pass

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('SELECT id, filename FROM volumes WHERE series_id = ?', (series_id,))
    local_volumes = cursor.fetchall()

    cursor.execute(
        'UPDATE volumes SET komga_book_id = NULL, komga_book_url = NULL WHERE series_id = ?',
        (series_id,)
    )

    import os as _os
    from blueprints.bedetheque.scraper import _local_title_from_filename, BedethequeScraper

    books_by_exact_name = {}
    for book in books:
        name = (book.get('name') or '').strip()
        if name:
            books_by_exact_name.setdefault(name, book)

    for vol in local_volumes:
        if not vol['filename']:
            continue

        book = books_by_exact_name.get(_os.path.splitext(vol['filename'])[0])

        if book is None:
            if len(books) == 1:
                book = books[0]
            else:
                local_title = _local_title_from_filename(vol['filename'])
                if local_title:
                    best_book, best_score = None, 0.0
                    for candidate in books:
                        if not candidate.get('name'):
                            continue
                        score = BedethequeScraper._match_score(local_title, candidate['name'])
                        if score > best_score:
                            best_book, best_score = candidate, score
                    if best_book is not None and best_score >= 0.35:
                        book = best_book

        if book:
            cursor.execute(
                'UPDATE volumes SET komga_book_id = ?, komga_book_url = ? WHERE id = ?',
                (book['komga_book_id'], book['url'], vol['id'])
            )

    conn.commit()
    conn.close()


def _apply_komga_match(series_id, series_info, client):
    """Persiste un match Komga (identité + vignette de repli) pour une série et renvoie
    les champs Komga tels que stockés en base (source unique de vérité pour la réponse).

    Ne récupère plus le résumé/statut/auteurs de Komga (komga_summary/komga_status/
    komga_total_volumes/komga_authors) - Bédéthèque est la seule source de métadonnées
    descriptives de l'appli (voir CLAUDE.md), Komga n'est qu'un serveur de lecture en
    aval à garder synchronisé (liens "Ouvrir sur Komga", komga_book_id par tome via
    _sync_komga_books) - récupérer ses propres métadonnées par-dessus n'avait plus
    d'usage réel. La vignette (komga_cover_path) reste en repli si aucune couverture
    locale/Bédéthèque n'existe."""
    cover_path = _download_komga_cover(series_info['komga_series_id'], client)

    conn = get_db_connection()
    conn.execute('''
        UPDATE series
        SET komga_series_id = ?, komga_match_status = 'matched', komga_matched_title = ?,
            komga_url = ?, komga_cover_path = COALESCE(?, komga_cover_path), komga_checked_at = CURRENT_TIMESTAMP
        WHERE id = ?
    ''', (
        series_info['komga_series_id'], series_info['title'], series_info['url'],
        cover_path, series_id
    ))
    conn.commit()
    conn.close()

    _sync_komga_books(series_id, series_info['komga_series_id'], client)

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('''
        SELECT komga_series_id, komga_match_status, komga_matched_title, komga_url,
               komga_cover_path
        FROM series WHERE id = ?
    ''', (series_id,))
    row = cursor.fetchone()
    conn.close()

    return {
        'komga_series_id': row['komga_series_id'],
        'match_status': row['komga_match_status'],
        'matched_title': row['komga_matched_title'],
        'komga_url': row['komga_url'],
        'komga_cover_path': row['komga_cover_path']
    }


def _clear_komga_match(series_id):
    conn = get_db_connection()
    conn.execute('''
        UPDATE series
        SET komga_series_id = NULL, komga_match_status = 'unmatched', komga_matched_title = NULL,
            komga_url = NULL, komga_status = NULL, komga_total_volumes = NULL, komga_summary = NULL,
            komga_authors = NULL, komga_cover_path = NULL, komga_checked_at = CURRENT_TIMESTAMP
        WHERE id = ?
    ''', (series_id,))
    conn.execute(
        'UPDATE volumes SET komga_book_id = NULL, komga_book_url = NULL WHERE series_id = ?',
        (series_id,)
    )
    conn.commit()
    conn.close()


# Retire les suffixes entre parenthèses/crochets (auteurs, article déplacé pour le tri
# comme "[Le]"...) qui empêchent la recherche Komga d'aboutir quand ils contiennent des
# caractères que son moteur de recherche ne gère pas bien (ex: "/" entre deux auteurs)
def _strip_bracketed_suffix(title):
    stripped = re.sub(r'\s*[\(\[][^\)\]]*[\)\]]\s*', ' ', title).strip()
    return re.sub(r'\s+', ' ', stripped)


# Normalise un titre pour la comparaison de matching: ignore les mêmes suffixes que
# ci-dessus ainsi que la casse/ponctuation, pour que "Titre (Auteur A/Auteur B)" et
# "Titre (Auteur A / Auteur B)" (ou tout autre variante de ce suffixe) soient
# considérés comme le même titre
def _normalize_title_for_match(title):
    """Technical rationale and compatibility constraints for this code path."""
    if not title:
        return ''
    normalized = _strip_bracketed_suffix(title)
    normalized = unicodedata.normalize('NFKD', normalized)
    normalized = ''.join(c for c in normalized if not unicodedata.combining(c))
    normalized = normalized.lower()
    normalized = re.sub(r'[^\w\s]', ' ', normalized, flags=re.UNICODE)
    return re.sub(r'\s+', ' ', normalized).strip()


_EXTENSION_BY_SIGNATURE = (
    (b'%PDF', '.pdf'),
    (b'PK\x03\x04', '.cbz'),
    (b'Rar!\x1a\x07', '.cbr'),
)


def add_missing_download_extensions(import_directories, downloads, supported_extensions):
    """Add the real extension to a tracked download saved without one.

    A single-file torrent can name its file after the release with no extension
    (« Chagrin…[PDF]-NOTAG », a PDF): every import step filters on the extension, so it
    stayed « Téléchargé — import automatique sous peu » forever. Only a file whose name
    is exactly a tracked download's name is touched, and the format comes from its
    content, never from the name.
    """
    names = set()
    for download in downloads or []:
        for key in ('client_item_name', 'title'):
            value = (download.get(key) or '').strip()
            if value and os.path.basename(value) == value:
                names.add(value)
    renamed = []
    for import_path in import_directories or []:
        for name in names:
            filepath = os.path.join(import_path, name)
            if os.path.splitext(name)[1].lower() in supported_extensions or not os.path.isfile(filepath):
                continue
            try:
                with open(filepath, 'rb') as handle:
                    head = handle.read(8)
            except OSError:
                continue
            extension = next((ext for signature, ext in _EXTENSION_BY_SIGNATURE if head.startswith(signature)), None)
            target = filepath + extension if extension else None
            if not target or extension not in supported_extensions or os.path.exists(target):
                continue
            try:
                os.rename(filepath, target)
            except OSError as e:
                print(f"⚠️ Extension non ajoutée à {filepath}: {e}")
                continue
            print(f"📎 Extension ajoutée (format lu dans le fichier): {name} → {os.path.basename(target)}")
            renamed.append(target)
    return renamed


def _fill_missing_album_summaries(db_path, volume_ids):
    """Complete the Summary of freshly imported volumes from their Bédéthèque album page.

    The cached series catalogue (series.bedetheque_albums) has no per-album summary,
    so an imported file without its own <Summary> stayed without one until a manual
    "MAJ métadonnées". One request per volume (anti-bot delay), hence a background thread.
    """
    from blueprints.bedetheque.scraper import BedethequeScraper
    from blueprints.bedetheque.comicinfo_writer import apply_volume_comicinfo, UnsupportedFormatError

    ids = sorted({volume_id for volume_id in volume_ids if volume_id is not None})
    if not ids:
        return 0
    conn = sqlite3.connect(db_path, timeout=30.0)
    placeholders = ','.join('?' * len(ids))
    rows = conn.execute(
        f'SELECT id, filepath, format, comicinfo FROM volumes WHERE id IN ({placeholders})', ids
    ).fetchall()
    conn.close()

    scraper = None
    filled = 0
    for volume_id, filepath, file_format, comicinfo in rows:
        try:
            info = json.loads(comicinfo) if comicinfo else {}
        except (TypeError, ValueError):
            info = {}
        album_url = info.get('web') or ''
        if (info.get('summary') or '').strip() or 'bedetheque.com' not in album_url:
            continue
        if scraper is None:
            scraper = BedethequeScraper()
        summary = scraper.fetch_album_description(album_url)
        if not summary:
            continue
        try:
            apply_volume_comicinfo(db_path, volume_id, filepath, file_format, {'Summary': summary})
        except UnsupportedFormatError:
            pass  # DB already updated, only the file projection is impossible
        except Exception as e:
            print(f"⚠️ Résumé d'album non écrit pour le volume #{volume_id}: {e}")
            continue
        filled += 1
    return filled


def _start_missing_album_summaries_fill(db_path, volume_ids):
    ids = [volume_id for volume_id in volume_ids if volume_id is not None]
    if not ids:
        return
    threading.Thread(
        target=_fill_missing_album_summaries, args=(db_path, ids), daemon=True
    ).start()


def _mark_imported_volumes_present(conn, volume_ids):
    # Import has already completed its file transfer before this is called;
    # recording presence prevents a pre-import verification result from hiding it.
    ids = sorted({volume_id for volume_id in volume_ids if volume_id is not None})
    if not ids:
        return
    cursor = conn.cursor()
    placeholders = ','.join('?' * len(ids))
    cursor.execute(
        f'UPDATE volumes SET filesystem_present = 1, filesystem_checked_at = CURRENT_TIMESTAMP '
        f'WHERE id IN ({placeholders})', ids
    )
    series_ids = [row[0] for row in cursor.execute(
        f'SELECT DISTINCT series_id FROM volumes WHERE id IN ({placeholders})', ids
    ).fetchall()]
    for series_id in series_ids:
        missing = cursor.execute("""
            SELECT volume_number FROM volumes
            WHERE series_id = ? AND filepath IS NOT NULL AND filesystem_present = 0
            ORDER BY volume_number
        """, (series_id,)).fetchall()
        state = 'partial' if missing else 'present'
        # missing_volumes recense les tomes à acquérir (y compris les placeholders
        # sans fichier). Ici, on ne vérifie que la présence filesystem des fichiers
        # importés ; l'écraser avec cette liste effaçait les tomes réellement manquants.
        cursor.execute("""
            UPDATE series SET filesystem_state = ?, filesystem_missing_count = ?,
                filesystem_checked_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (state, len(missing), series_id))

def get_owned_volume_signatures(series_ids, conn=None):
    """Pour chaque série de `series_ids`, l'ensemble des numéros RÉELLEMENT POSSÉDÉS
    (filepath NOT NULL), répartis par nature - un tome classique (volume_number), une
    intégrale numérotée (integral_number), un hors-série (hs_number) ou un épisode
    (episode_number) ne partagent pas le même espace de numérotation (une intégrale et un
    tome peuvent porter le même numéro sans être le même objet - voir
    match_bedetheque_volume). Utilisé pour comparer un fichier candidat (EBDZ/Telegram,
    déjà parsé par LibraryScanner.parse_filename) à ce qui est déjà possédé, plutôt que de
    ne dire que "la série existe" (voir _nouveautesMatched côté Nouveautés,
    "compares les volumes existants avec ceux nouveaux et si ceux de nouveautés sont
    manquants ou non de la série"). Retourne {series_id: {'volumes': set, 'integrals':
    set, 'hs': set, 'episodes': set}} - une entrée par série demandée, même si vide."""
    result = {sid: {'volumes': set(), 'integrals': set(), 'hs': set(), 'episodes': set()} for sid in series_ids}
    if not series_ids:
        return result

    close_conn = False
    if conn is None:
        conn = get_db_connection()
        close_conn = True
    cursor = conn.cursor()
    placeholders = ','.join('?' * len(series_ids))
    cursor.execute(f'''
        SELECT series_id, volume_number, is_integral, integral_number, is_hs, hs_number, is_episode, episode_number
        FROM volumes
        WHERE series_id IN ({placeholders}) AND filepath IS NOT NULL
    ''', list(series_ids))
    for series_id, volume_number, is_integral, integral_number, is_hs, hs_number, is_episode, episode_number in cursor.fetchall():
        sig = result[series_id]
        sig['any'] = True
        if is_integral and integral_number is not None:
            sig['integrals'].add(integral_number)
        elif is_hs and hs_number is not None:
            sig['hs'].add(hs_number)
        elif is_episode and episode_number is not None:
            sig['episodes'].add(episode_number)
        elif volume_number is not None:
            sig['volumes'].add(volume_number)
    # Titre (numéro collé au titre, voir bare_volume_after_title) et one shot (fichier sans
    # numéro d'un one shot possédé = possédé).
    cursor.execute(f'SELECT id, title, is_oneshot FROM series WHERE id IN ({placeholders})', list(series_ids))
    for series_id, title, is_oneshot in cursor.fetchall():
        if series_id in result:
            result[series_id]['titles'] = {title} if title else set()
            if is_oneshot:
                result[series_id]['oneshot'] = True
    # Tomes cochés « contenus » dans le fichier d'un autre tome : possédés aussi.
    from volume_coverage import contained_volume_numbers
    contained = contained_volume_numbers(cursor, list(series_ids))
    for series_id, numbers in contained.items():
        result[series_id]['volumes'] |= numbers
    # 'complete': every regular album of the catalogue (no intégrale/HS/special) is owned,
    # so an intégrale of this series brings nothing missing.
    cursor.execute(f'''
        SELECT series_id, volume_number, COALESCE(filepath, '') != '' FROM volumes
        WHERE series_id IN ({placeholders})
          AND COALESCE(is_integral, 0) = 0 AND COALESCE(is_hs, 0) = 0 AND COALESCE(is_special, 0) = 0
    ''', list(series_ids))
    complete = {}
    for series_id, volume_number, has_file in cursor.fetchall():
        covered = bool(has_file) or (volume_number is not None and volume_number in contained.get(series_id, ()))
        complete[series_id] = complete.get(series_id, True) and covered
    for series_id, is_complete in complete.items():
        if is_complete:
            result[series_id]['complete'] = True
    if close_conn:
        conn.close()
    return result


_BARE_ARTICLES = {'le', 'la', 'les', 'l', 'un', 'une', 'the', 'a', 'an'}


def _ascii_words(text):
    text = unicodedata.normalize('NFKD', str(text or '')).encode('ascii', 'ignore').decode().lower()
    return re.findall(r'[a-z0-9]+', text)


def bare_volume_after_title(filename, titles):
    """Numéro de tome écrit juste après le titre, sans « T »/« Tome » :
    « Le.Linceul.04.L'Agitateur… » → 4 pour la série « Le linceul ». 1 à 3 chiffres
    (une année n'est pas un tome), None si le titre n'est pas suivi d'un numéro."""
    from urllib.parse import unquote
    words = _ascii_words(unquote(str(filename or "")))  # %20 = espace, pas un tome
    for title in titles or ():
        title_words = _ascii_words(title)
        while title_words and title_words[0] in _BARE_ARTICLES:
            title_words = title_words[1:]
        size = len(title_words)
        if not size:
            continue
        for i in range(len(words) - size):
            if words[i:i + size] != title_words:
                continue
            token = words[i + size]
            if token.isdigit() and len(token) <= 3 and int(token) > 0:
                return int(token)
    return None


def volume_possession_status(owned, volume=None, is_integral=False, integral_number=None,
                              is_hs=False, hs_number=None, is_episode=False, episode_number=None,
                              filename=None):
    """True si ce numéro (tome/intégrale/HS/épisode - un seul de ces 4 signaux doit être
    renseigné, priorité intégrale > HS > épisode > tome classique puisqu'un fichier ne
    peut être qu'une seule de ces natures à la fois) est déjà possédé dans `owned` (voir
    get_owned_volume_signatures), False si un numéro est connu mais absent de `owned`,
    None si aucun numéro n'a pu être déterminé (rien à comparer - ne pas deviner)."""
    if is_integral and integral_number is not None:
        return integral_number in owned['integrals'] or bool(owned.get('complete'))
    if is_hs and hs_number is not None:
        return hs_number in owned['hs']
    if is_episode and episode_number is not None:
        return episode_number in owned['episodes']
    if volume is None and not is_integral and not is_hs and not is_episode and filename:
        volume = bare_volume_after_title(filename, owned.get('titles'))
    if volume is not None:
        return volume in owned['volumes']
    if not is_integral and not is_hs and not is_episode and owned.get('oneshot'):
        # One shot sans numéro : le posséder, c'est posséder ce fichier.
        return bool(owned.get('any'))
    return None


@library_bp.route('/api/series/<int:series_id>/komga-candidates', methods=['GET'])
def komga_match_candidates(series_id):
    """Recherche des séries Komga candidates pour un matching manuel.

    Par défaut recherche sur le titre de la série, mais accepte un paramètre ?q= pour
    affiner la recherche si le titre local ne correspond pas au titre Komga.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT title FROM series WHERE id = ?', (series_id,))
        series_row = cursor.fetchone()
        conn.close()

        if not series_row:
            return jsonify({'success': False, 'error': 'Série introuvable'}), 404

        query = request.args.get('q', '').strip() or series_row['title']

        from blueprints.komga.client import KomgaClient, KomgaError
        try:
            client = KomgaClient()
            candidates = client.search_series(query)
        except KomgaError as e:
            return jsonify({'success': False, 'error': error_message(e)}), 400

        return jsonify({'success': True, 'candidates': candidates})

    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e)}), 500


@library_bp.route('/api/series/<int:series_id>/komga-match', methods=['POST'])
def komga_match_series(series_id):
    """Matche manuellement une série à une série Komga précise (choisie par l'utilisateur,
    identifiée soit par komga_series_id soit par komga_url - URL de la fiche série collée
    directement, même fallback que pour EBDZ/Bédéthèque, voir _simplify_series côté
    KomgaClient qui construit ces URLs sous la forme <base_url>/series/<uuid>)"""
    try:
        data = request.get_json(silent=True) or {}
        komga_series_id = data.get('komga_series_id')
        komga_url = data.get('komga_url')

        if not komga_series_id and komga_url:
            komga_series_id = komga_url.rstrip('/').rsplit('/', 1)[-1]

        if not komga_series_id:
            return jsonify({'success': False, 'error': 'komga_series_id ou komga_url requis'}), 400

        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT id FROM series WHERE id = ?', (series_id,))
        exists = cursor.fetchone()
        conn.close()
        if not exists:
            return jsonify({'success': False, 'error': 'Série introuvable'}), 404

        from blueprints.komga.client import KomgaClient, KomgaError
        try:
            client = KomgaClient()
            series_info = client.get_series(komga_series_id)
        except KomgaError as e:
            return jsonify({'success': False, 'error': error_message(e)}), 400

        result = _apply_komga_match(series_id, series_info, client)
        result['success'] = True
        return jsonify(result)

    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e)}), 500


@library_bp.route('/api/series/<int:series_id>/komga-unmatch', methods=['POST'])
def komga_unmatch_series(series_id):
    """Retire le matching Komga d'une série (pour la re-matcher manuellement ensuite)"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT id FROM series WHERE id = ?', (series_id,))
        if not cursor.fetchone():
            conn.close()
            return jsonify({'success': False, 'error': 'Série introuvable'}), 404
        conn.close()

        _clear_komga_match(series_id)
        return jsonify({'success': True, 'match_status': 'unmatched'})

    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e)}), 500


# Recherche par titre une série Komga candidate et l'adopte comme match si elle désigne
# un résultat unique (ou un résultat dont le titre est une correspondance exacte
# non-ambiguë). Utilisé pour le matching manuel (bouton "Enrichir") et pour la tentative
# de matching automatique des séries nouvellement créées par un scan.
# Retourne le dict de résultat de _apply_komga_match si matché, sinon None (avec
# candidates rempli en sortie via le paramètre out_candidates si fourni).

def _komga_title_search_queries(series_title):
    """Return title queries that preserve intent but avoid Komga punctuation limits."""
    queries = [series_title]
    stripped = _strip_bracketed_suffix(series_title)
    normalized = _normalize_title_for_match(stripped)
    for query in (stripped, normalized):
        if query and query not in queries:
            queries.append(query)
    return queries

def _try_komga_title_match(series_id, series_title, client, out_candidates=None):
    candidates = []
    for query in _komga_title_search_queries(series_title):
        candidates = client.search_series(query)
        if candidates:
            break

    if out_candidates is not None:
        out_candidates.extend(candidates)

    normalized_title = _normalize_title_for_match(series_title)
    exact_matches = [c for c in candidates if _normalize_title_for_match(c.get('title')) == normalized_title]

    chosen = None
    if len(candidates) == 1:
        chosen = candidates[0]
    elif len(exact_matches) == 1:
        chosen = exact_matches[0]

    if not chosen:
        return None
    return _apply_komga_match(series_id, chosen, client)


@library_bp.route('/api/series/<int:series_id>/komga-enrich', methods=['POST'])
def komga_enrich_series(series_id):
    """(Re)synchronise le match Komga d'une série - plus une récupération de métadonnées
    (Bédéthèque est la seule source de résumé/statut/auteurs, voir _apply_komga_match),
    juste l'identité/lien + la resynchro des komga_book_id par tome.

    Si la série est déjà matchée à une série Komga précise, la resynchro se fait
    directement par son id (simple et fiable). Sinon, une recherche par titre est
    tentée: si elle désigne un unique résultat (ou un résultat dont le titre est une
    correspondance exacte non-ambiguë), il est adopté comme match; sinon la série
    reste "non matchée" et les candidats trouvés sont renvoyés pour un matching manuel.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT title, komga_series_id FROM series WHERE id = ?', (series_id,))
        series_row = cursor.fetchone()
        conn.close()

        if not series_row:
            return jsonify({'success': False, 'error': 'Série introuvable'}), 404

        series_title = series_row['title']
        matched_id = series_row['komga_series_id']

        from blueprints.komga.client import KomgaClient, KomgaError
        try:
            client = KomgaClient()
        except KomgaError as e:
            return jsonify({'success': False, 'error': error_message(e)}), 400

        try:
            if matched_id:
                series_info = client.get_series(matched_id)
                result = _apply_komga_match(series_id, series_info, client)
                result.update({'success': True, 'candidates': []})
                return jsonify(result)

            candidates = []
            result = _try_komga_title_match(series_id, series_title, client, out_candidates=candidates)
        except KomgaError as e:
            return jsonify({'success': False, 'error': error_message(e)}), 400

        if result:
            result.update({'success': True, 'candidates': []})
            return jsonify(result)

        _clear_komga_match(series_id)
        return jsonify({'success': True, 'match_status': 'unmatched', 'candidates': candidates})

    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e)}), 500


def _synthetic_bd_volume_entry(album, **kwargs):
    """Entrée au même format qu'une ligne `volumes` réelle (voir get_series_volumes) pour
    un album Bédéthèque pas encore possédé - filepath/comicinfo vides, seul le titre de
    l'album (s'il y en a un) est passé en 'comicinfo' pour l'affichage ("Tome 4 - Les
    disparus d'Apostrophes !", voir updateVolumeOverrideVisibility/_confirmUploadVolumeSlot
    côté JS, qui savent déjà lire ce champ)."""
    entry = {
        'volume_number': None, 'is_integral': False, 'integral_number': None,
        'is_hs': False, 'hs_number': None, 'is_episode': False, 'episode_number': None,
        'filepath': None,
        'comicinfo': {'title': album.get('title')} if album.get('title') else None,
    }
    entry.update(kwargs)
    return entry


def _reader_volume(volume_id):
    """Tome lisible dans le lecteur : (ligne, None) ou (None, (réponse, code))."""
    conn = get_db_connection()
    try:
        row = conn.execute('''
            SELECT v.id, v.filepath, v.format, v.volume_number, v.is_integral, v.integral_number,
                   v.is_hs, v.hs_number, v.filename, v.comicinfo, v.komga_book_id,
                   v.page_width, v.page_height,
                   s.id AS series_id, s.title AS series_title
            FROM volumes v JOIN series s ON s.id = v.series_id WHERE v.id = ?
        ''', (volume_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        return None, (jsonify({'success': False, 'error': 'Tome introuvable'}), 404)
    if not row['filepath'] or not os.path.isfile(row['filepath']):
        return None, (jsonify({'success': False, 'error': "Ce tome n'a pas de fichier sur le disque"}), 404)
    return row, None


@library_bp.route('/api/volumes/<int:volume_id>/reader', methods=['GET'])
def get_volume_reader_info(volume_id):
    """Lecteur intégré : titre et nombre de pages d'un tome (CBZ, CBR ou PDF)."""
    from .reader import page_count
    row, error = _reader_volume(volume_id)
    if error:
        return error
    try:
        count = page_count(row['filepath'], row['format'])
    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e, 'Lecture du fichier impossible')}), 500
    try:
        comicinfo_title = (json.loads(row['comicinfo'] or '{}') or {}).get('title')
    except (ValueError, TypeError, AttributeError):
        comicinfo_title = None
    previous, following, manga = _reader_neighbours(row['series_id'], row['id'])
    resume_page, read_completed = _reader_komga_progress(row['id'])
    return jsonify({'success': True, 'volume_id': row['id'], 'series_id': row['series_id'],
                    'series_title': row['series_title'], 'label': _reader_volume_label(row),
                    'title': comicinfo_title or row['filename'], 'page_count': count,
                    # Tomes voisins (avec fichier) pour « Tome précédent / suivant », et sens de
                    # lecture par défaut : droite à gauche pour une série d'origine Asie.
                    'previous': previous, 'next': following, 'manga': manga,
                    # Page atteinte d'après Komga (tout lecteur, tout appareil) : la reprise.
                    'resume_page': resume_page, 'read_completed': read_completed,
                    # Plus grand côté des pages (scan de la bibliothèque) : au-dessus du seuil
                    # basse définition, le bouton HD du lecteur est grisé (rien à améliorer).
                    'page_side': max(row['page_width'] or 0, row['page_height'] or 0) or None})


def _reader_komga_progress(volume_id):
    """(page à reprendre, lu en entier) d'après l'avancement du compte (Komga synchronisé ou
    local, voir komga/user_link.py) ; (None, False) sans avancement connu."""
    if not volume_id:
        return None, False
    conn = get_db_connection()
    try:
        from blueprints.komga.user_link import current_progress_source
        source = current_progress_source()
        row = conn.execute(f'SELECT page, completed FROM {source.sql} p WHERE p.vol_id = ?',
                           (*source.params, volume_id)).fetchone()
    except sqlite3.Error:
        return None, False
    finally:
        conn.close()
    if not row:
        return None, False
    completed = bool(row['completed'])
    return (None if completed or not row['page'] else int(row['page'])), completed


def _reader_volume_label(row):
    if row['is_integral']:
        return f"Intégrale {row['integral_number'] or ''}".strip()
    if row['is_hs']:
        return f"HS {row['hs_number'] or ''}".strip()
    if row['volume_number'] is not None:
        return f"Tome {row['volume_number']}"
    return ''


def _reader_neighbours(series_id, volume_id):
    """(tome précédent, tome suivant, manga) : voisins parmi les tomes de la série qui ont un
    fichier présent, dans l'ordre de la fiche série (tomes, puis intégrales et hors-séries)."""
    conn = get_db_connection()
    try:
        rows = conn.execute('''
            SELECT id, volume_number, is_integral, integral_number, is_hs, hs_number, filename
            FROM volumes
            WHERE series_id = ? AND filepath IS NOT NULL AND filepath != '' AND COALESCE(filesystem_present, 1) = 1
            ORDER BY part_number, is_integral, is_hs, (volume_number IS NULL), volume_number,
                     integral_number, hs_number, filename
        ''', (series_id,)).fetchall()
        origin = conn.execute('SELECT bedetheque_origin FROM series WHERE id = ?', (series_id,)).fetchone()
    except sqlite3.Error:
        return None, None, False
    finally:
        conn.close()
    ids = [r['id'] for r in rows]
    manga = bool(origin and (origin[0] or '').strip().lower() in ('asie', 'manga'))
    if volume_id not in ids:
        return None, None, manga
    index = ids.index(volume_id)

    def describe(r):
        return {'volume_id': r['id'], 'label': _reader_volume_label(r) or os.path.splitext(r['filename'] or '')[0]}
    return (describe(rows[index - 1]) if index > 0 else None,
            describe(rows[index + 1]) if index + 1 < len(rows) else None, manga)


@library_bp.route('/api/volumes/<int:volume_id>/reader/progress', methods=['POST'])
def post_volume_reader_progress(volume_id):
    """Lecteur intégré : envoie à Komga la page lue (état de lecture du compte de la clé API).
    Sans effet (synced=false, jamais une erreur bloquante) si Komga est désactivé, si l'envoi
    est coupé dans sa configuration ou si le tome n'y est pas rattaché."""
    from blueprints.komga.client import KomgaClient, KomgaError
    from blueprints.komga.config_store import load_komga_config
    row, error = _reader_volume(volume_id)
    if error:
        return error
    data = request.get_json(silent=True) or {}
    try:
        page = int(data.get('page'))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Page invalide'}), 400
    if page < 1:
        return jsonify({'success': False, 'error': 'Page invalide'}), 400
    from blueprints.auth.roles import current_user_key, is_reader
    from blueprints.komga.user_link import progress_source, record_local_progress, record_user_progress, user_client
    config = load_komga_config()
    user_key = current_user_key()
    if user_key and progress_source(user_key, is_reader()).kind == 'local':
        # Sans compte Komga relié : avancement enregistré par Bullarr, propre au compte.
        record_local_progress(user_key, row['series_id'], row['filename'], page, bool(data.get('completed')))
        return jsonify({'success': True, 'synced': True, 'mode': 'local'})
    personal = user_client(user_key) if user_key and config.get('enabled') else None
    if personal is not None:
        # Compte Komga relié (Réglages → Intégrations de l'app) : son avancement à lui.
        if not row['komga_book_id']:
            return jsonify({'success': True, 'synced': False, 'reason': 'no_komga_book'})
        try:
            personal.update_read_progress(row['komga_book_id'], page, bool(data.get('completed')))
        except KomgaError as e:
            return jsonify({'success': True, 'synced': False, 'reason': 'komga_error', 'error': error_message(e)})
        try:
            record_user_progress(user_key, row['komga_book_id'], page, bool(data.get('completed')))
        except sqlite3.Error as e:
            print(f"Avancement de lecture local non enregistré: {e}")
        return jsonify({'success': True, 'synced': True})
    if is_reader():
        # Sans compte Komga relié : l'avancement Komga du serveur est celui de l'administrateur.
        return jsonify({'success': True, 'synced': False, 'reason': 'reader'})
    if not config.get('enabled') or config.get('sync_read_progress', True) is False:
        return jsonify({'success': True, 'synced': False, 'reason': 'disabled'})
    if not row['komga_book_id']:
        return jsonify({'success': True, 'synced': False, 'reason': 'no_komga_book'})
    try:
        KomgaClient().update_read_progress(row['komga_book_id'], page, bool(data.get('completed')))
    except KomgaError as e:
        return jsonify({'success': True, 'synced': False, 'reason': 'komga_error', 'error': error_message(e)})
    # Reflété tout de suite dans la bibliothèque, sans attendre la synchronisation périodique.
    try:
        from blueprints.komga.read_progress import record_local_progress
        record_local_progress(row['komga_book_id'], page, bool(data.get('completed')))
    except sqlite3.Error as e:
        print(f"Avancement de lecture local non enregistré: {e}")
    return jsonify({'success': True, 'synced': True})


def _set_volume_read_status(row, read):
    """« Marquer comme lu / non lu » un tome possédé, pour le compte courant, avec la même
    règle que le lecteur intégré (voir post_volume_reader_progress) : avancement local sans
    Komga relié, compte Komga relié sinon, compte Komga du serveur pour l'administrateur.
    Renvoie (synchronisé, raison)."""
    from blueprints.komga.client import KomgaClient, KomgaError
    from blueprints.komga.config_store import load_komga_config
    from blueprints.auth.roles import current_user_key, is_reader
    from blueprints.komga import user_link
    from blueprints.komga import read_progress
    config = load_komga_config()
    user_key = current_user_key()
    conn = get_db_connection()
    try:
        pc = conn.execute('SELECT page_count FROM volumes WHERE id = ?', (row['id'],)).fetchone()
    finally:
        conn.close()
    last_page = int(pc['page_count']) if pc and pc['page_count'] else 1
    if user_key and user_link.progress_source(user_key, is_reader()).kind == 'local':
        if read:
            user_link.record_local_progress(user_key, row['series_id'], row['filename'], last_page, True)
        else:
            user_link.clear_local_progress(user_key, row['series_id'], row['filename'])
        return True, 'local'
    personal = user_link.user_client(user_key) if user_key and config.get('enabled') else None
    client = personal
    if client is None:
        if is_reader():
            return False, 'reader'
        if not config.get('enabled') or config.get('sync_read_progress', True) is False:
            return False, 'disabled'
        client = KomgaClient()
    if not row['komga_book_id']:
        return False, 'no_komga_book'
    try:
        if read:
            client.update_read_progress(row['komga_book_id'], last_page, True)
        else:
            client.delete_read_progress(row['komga_book_id'])
    except KomgaError:
        return False, 'komga_error'
    try:
        if personal is not None:
            if read:
                user_link.record_user_progress(user_key, row['komga_book_id'], last_page, True)
            else:
                user_link.clear_user_progress(user_key, row['komga_book_id'])
        elif read:
            read_progress.record_local_progress(row['komga_book_id'], last_page, True)
        else:
            read_progress.clear_local_progress(row['komga_book_id'])
    except sqlite3.Error as e:
        print(f"État de lecture local non enregistré: {e}")
    return True, 'komga'


_READ_STATUS_REASONS = {
    'reader': "Reliez votre compte Komga pour garder l'état de lecture",
    'disabled': "La synchronisation de lecture Komga est désactivée",
    'no_komga_book': "Ce tome n'est pas encore rattaché à Komga",
    'komga_error': "Komga n'a pas pu enregistrer l'état de lecture",
}


@library_bp.route('/api/volumes/<int:volume_id>/read-status', methods=['POST'])
def post_volume_read_status(volume_id):
    """« Marquer comme lu / non lu » un tome (JSON {read: true|false})."""
    row, error = _reader_volume(volume_id)
    if error:
        return error
    read = bool((request.get_json(silent=True) or {}).get('read', True))
    synced, reason = _set_volume_read_status(row, read)
    if not synced:
        return jsonify({'success': False, 'error': _READ_STATUS_REASONS.get(reason, 'État de lecture non enregistré')}), 409
    return jsonify({'success': True, 'read': read})


@library_bp.route('/api/series/<int:series_id>/read-status', methods=['POST'])
def post_series_read_status(series_id):
    """« Marquer la série comme lue / non lue » : tous les tomes possédés (fichier présent)."""
    read = bool((request.get_json(silent=True) or {}).get('read', True))
    conn = get_db_connection()
    try:
        ids = [r['id'] for r in conn.execute(
            "SELECT id FROM volumes WHERE series_id = ? AND filepath IS NOT NULL AND filepath != '' "
            "AND COALESCE(filesystem_present, 1) = 1", (series_id,)).fetchall()]
    finally:
        conn.close()
    done, failed, reason, done_ids = 0, 0, None, []
    for volume_id in ids:
        row, error = _reader_volume(volume_id)
        if error:
            continue
        synced, why = _set_volume_read_status(row, read)
        if synced:
            done += 1
            done_ids.append(volume_id)
        else:
            failed += 1
            reason = reason or why
    if ids and not done:
        return jsonify({'success': False, 'error': _READ_STATUS_REASONS.get(reason, 'État de lecture non enregistré')}), 409
    return jsonify({'success': True, 'read': read, 'updated': done, 'failed': failed, 'volume_ids': done_ids})


@library_bp.route('/api/volumes/<int:volume_id>/reader/page/<int:number>', methods=['GET'])
def get_volume_reader_page(volume_id, number):
    """Lecteur intégré : image de la page `number` (à partir de 1) d'un tome."""
    from .reader import read_page
    row, error = _reader_volume(volume_id)
    if error:
        return error
    try:
        data, mimetype = read_page(row['filepath'], row['format'], number)
    except IndexError as e:
        return jsonify({'success': False, 'error': error_message(e)}), 404
    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e, 'Lecture de la page impossible')}), 500
    response = current_app.response_class(data, mimetype=mimetype)
    response.headers['Cache-Control'] = 'private, max-age=3600'
    return response


@library_bp.route('/api/volumes/<int:volume_id>/upscale/backup/info', methods=['GET'])
def upscale_backup_info(volume_id):
    """Fenêtre de comparaison : nombre de pages de l'original gardé et du fichier actuel."""
    from . import upscale_volume
    from .reader import page_index
    app = current_app._get_current_object()
    backup = upscale_volume.backups(app, {volume_id}).get(volume_id)
    row, error = _reader_volume(volume_id)
    if error:
        return error
    if not backup or not backup.get('exists'):
        return jsonify({'success': False, 'error': "Aucun original gardé pour ce tome"}), 404
    try:
        _real, original = page_index(backup['backup_path'], 'cbz')
        _real, current = page_index(row['filepath'], row['format'])
    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e, 'Lecture impossible')}), 500
    return jsonify({'success': True, 'original_pages': len(original), 'current_pages': len(current),
                    'model': backup.get('model'), 'series_title': row['series_title'], 'filename': row['filename'],
                    'original_bytes': backup.get('bytes'), 'current_bytes': os.path.getsize(row['filepath'])})


@library_bp.route('/api/volumes/<int:volume_id>/upscale/backup/page/<int:number>', methods=['GET'])
def upscale_backup_page(volume_id, number):
    """Image de la page `number` (à partir de 1) de l'original gardé d'un tome."""
    from . import upscale_volume
    from .reader import read_page
    backup = upscale_volume.backups(current_app._get_current_object(), {volume_id}).get(volume_id)
    if not backup or not backup.get('exists'):
        return jsonify({'success': False, 'error': "Aucun original gardé pour ce tome"}), 404
    try:
        data, mimetype = read_page(backup['backup_path'], 'cbz', number)
    except IndexError as e:
        return jsonify({'success': False, 'error': error_message(e)}), 404
    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e, 'Lecture de la page impossible')}), 500
    response = current_app.response_class(data, mimetype=mimetype)
    response.headers['Cache-Control'] = 'private, max-age=3600'
    return response


@library_bp.route('/api/volumes/<int:volume_id>/upscale', methods=['POST', 'DELETE'])
def upscale_volume_route(volume_id):
    """Upscaling hors ligne d'un tome sur le serveur (POST {model} : mise en file ; DELETE :
    annulation). Le CBZ est remplacé par la version HD, l'original est gardé de côté."""
    from . import upscale, upscale_volume
    app = current_app._get_current_object()
    if request.method == 'DELETE':
        cancelled = upscale_volume.cancel(volume_id)
        if cancelled:
            upscale_volume.log_cancelled(app, volume_id)
        return jsonify({'success': cancelled})
    body = request.get_json(silent=True) or {}
    model = body.get('model') or upscale.load_config()['model']
    already = (upscale_volume.job(volume_id) or {}).get('status') in ('queued', 'running')
    state, error = upscale_volume.enqueue(app, volume_id, model)
    if error:
        return jsonify({'success': False, 'error': error}), 400
    if not already:
        upscale_volume.log_queued(app, [(volume_id, model)])
    return jsonify({'success': True, 'job': state})


@library_bp.route('/api/volumes/<int:volume_id>/downscale', methods=['POST'])
def downscale_volume_route(volume_id):
    """Réduction d'un tome trop lourd (POST {target: px, keep: bool}) : pages ramenées à
    `target` px et réencodées en JPEG. keep=false supprime l'original une fois la version
    réduite vérifiée. Annulation : DELETE /api/volumes/<id>/upscale (même file)."""
    from . import upscale_volume
    app = current_app._get_current_object()
    body = request.get_json(silent=True) or {}
    try:
        target = int(body.get('target') or 0)
    except (TypeError, ValueError):
        target = 0
    model = upscale_volume.downscale_model(target, body.get('keep', True) is not False)
    already = (upscale_volume.job(volume_id) or {}).get('status') in ('queued', 'running')
    state, error = upscale_volume.enqueue(app, volume_id, model)
    if error:
        return jsonify({'success': False, 'error': error}), 400
    if not already:
        upscale_volume.log_queued(app, [(volume_id, model)])
    return jsonify({'success': True, 'job': state})


@library_bp.route('/api/upscale/batch', methods=['POST'])
def upscale_volumes_batch():
    """Page Upscaling / molette d'une série : met plusieurs tomes en file d'un coup.
    `items` = [{volume_id, model}] (un modèle par tome, sinon `model` ou celui choisi
    dans la configuration) ; `volume_ids` reste accepté. Réduction : `downscale`
    = {target, keep} pour tous les tomes."""
    from . import upscale, upscale_volume
    body = request.get_json(silent=True) or {}
    model = body.get('model') or upscale.load_config()['model']
    reduce_all = isinstance(body.get('downscale'), dict)
    if reduce_all:
        try:
            model = upscale_volume.downscale_model(int(body['downscale'].get('target') or 0),
                                                   body['downscale'].get('keep', True) is not False)
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': 'Taille cible invalide'}), 400
    items = body.get('items')
    if not isinstance(items, list):
        items = [{'volume_id': volume_id} for volume_id in body.get('volume_ids') or []]
    queued, errors, logged = [], [], []
    app = current_app._get_current_object()
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            volume_id = int(item.get('volume_id'))
        except (TypeError, ValueError):
            continue
        already = (upscale_volume.job(volume_id) or {}).get('status') in ('queued', 'running')
        chosen = model if reduce_all else (item.get('model') or model)
        state, error = upscale_volume.enqueue(app, volume_id, chosen)
        if error:
            errors.append({'volume_id': volume_id, 'error': error})
        else:
            queued.append(volume_id)
            if not already:
                logged.append((volume_id, chosen))
    upscale_volume.log_queued(app, logged)
    return jsonify({'success': bool(queued) or not errors, 'queued': queued, 'errors': errors,
                    'error': errors[0]['error'] if errors and not queued else None})


@library_bp.route('/upscaling')
def upscaling_page():
    """Page Upscaling (groupe Actions) : albums non HD à upscaler sur le serveur, file
    d'attente, et albums upscalés dont la version SD d'origine est gardée."""
    return render_template('upscaling.html')


@library_bp.route('/api/upscale/volumes', methods=['GET'])
def upscale_volumes_overview():
    """Données de la page Upscaling : tomes basse définition, versions SD gardées, file."""
    from . import upscale, upscale_volume
    app = current_app._get_current_object()
    config = upscale.load_config()
    backups = sorted(upscale_volume.backups(app).values(), key=lambda item: item.get('created_at') or '', reverse=True)
    return jsonify({
        'success': True,
        'available': upscale.available(),
        'server_enabled': bool(config.get('server_enabled')),
        'runtime': upscale.runtime_available(),
        'model': config['model'],
        'models': upscale.model_status(),
        'order': list(upscale.MODELS),
        'catalog': {key: {'label': spec['label'], 'detail': spec['detail']} for key, spec in upscale.MODELS.items()},
        'max_side': upscale.low_def_max_side(),
        'max_side_choices': list(upscale.MAX_SIDE_CHOICES),
        'downscale_choices': upscale_volume.downscale_choices(),
        'heavy_page_bytes': upscale_volume.HEAVY_PAGE_BYTES,
        'heavy': upscale_volume.heavy_volumes(app),
        'low_definition': upscale_volume.low_definition_volumes(app),
        'backups': [{k: item.get(k) for k in ('volume_id', 'series_id', 'current_series_id', 'series_title', 'filename',
                                              'bytes', 'exists', 'model', 'created_at', 'page_width', 'page_height')}
                    for item in backups],
        'backup_bytes': sum(item['bytes'] for item in backups),
        'jobs': upscale_volume.jobs(),
    })


@library_bp.route('/api/upscale/preview', methods=['GET'])
def upscale_preview():
    """Comparaison des modèles (page Upscaling) : un extrait de la page `page` du tome,
    agrandi x2 par `model` (ou 'original' pour un simple agrandissement), en JPEG."""
    from . import upscale, upscale_volume
    from .reader import read_page
    try:
        volume_id = int(request.args.get('volume_id', ''))
        number = max(1, int(request.args.get('page', 1)))
        cx = min(max(float(request.args.get('cx', 0.5)), 0.0), 1.0)
        cy = min(max(float(request.args.get('cy', 0.45)), 0.0), 1.0)
    except ValueError:
        return jsonify({'success': False, 'error': 'Paramètres invalides'}), 400
    model = request.args.get('model', 'original')
    if model != 'original' and model not in upscale.MODELS:
        return jsonify({'success': False, 'error': 'Modèle inconnu'}), 400
    if model != 'original' and not upscale.runtime_available():
        return jsonify({'success': False, 'error': 'Moteur ONNX absent du serveur'}), 503
    row = upscale_volume._volume_row(current_app._get_current_object(), volume_id)
    if not row or not row['filepath'] or not os.path.isfile(row['filepath']):
        return jsonify({'success': False, 'error': 'Tome introuvable'}), 404
    try:
        data, _mime = read_page(row['filepath'], (row['format'] or 'cbz').lower(), number)
        crop = upscale.preview_crop(data, cx, cy)
        result = upscale.preview((volume_id, number, round(cx, 3), round(cy, 3), os.path.getmtime(row['filepath'])), crop, model)
    except IndexError as e:
        return jsonify({'success': False, 'error': error_message(e, 'Page introuvable')}), 404
    except Exception as e:  # noqa: BLE001 - montré à côté de l'aperçu
        return jsonify({'success': False, 'error': error_message(e, 'Aperçu impossible')}), 500
    response = current_app.response_class(result, mimetype='image/jpeg')
    response.headers['Cache-Control'] = 'private, max-age=600'
    return response


def _low_def_side():
    """Seuil de basse définition (entier, sûr à insérer dans une requête)."""
    from . import upscale
    return int(upscale.low_def_max_side())


@library_bp.route('/api/upscale/threshold', methods=['GET'])
def upscale_threshold():
    """Seuil de basse définition (px), lu par l'interface (étiquette « Basse déf. », molettes,
    bouton HD du lecteur) et par l'application Android."""
    from . import upscale, upscale_volume
    return jsonify({'success': True, 'max_side': upscale.low_def_max_side(),
                    'choices': list(upscale.MAX_SIDE_CHOICES),
                    'downscale_choices': upscale_volume.downscale_choices(),
                    'heavy_page_bytes': upscale_volume.HEAVY_PAGE_BYTES})


@library_bp.route('/api/upscale/stop', methods=['POST'])
def upscale_stop_all():
    """Tout arrêter : annule l'album en cours et vide la file d'attente."""
    from . import upscale_volume
    app = current_app._get_current_object()
    touched = upscale_volume.cancel_all()
    for volume_id in touched:
        upscale_volume.log_cancelled(app, volume_id)
    return jsonify({'success': True, 'cancelled': len(touched)})


@library_bp.route('/api/upscale/jobs', methods=['GET'])
def upscale_jobs():
    """File d'attente de l'upscaling hors ligne (en attente, en cours, récemment terminés)."""
    from . import upscale_volume
    return jsonify({'success': True, 'jobs': upscale_volume.jobs()})


@library_bp.route('/api/volumes/<int:volume_id>/upscale/restore', methods=['POST'])
def restore_volume_sd(volume_id):
    """Remet la version SD gardée à la place de la version HD."""
    from . import upscale_volume
    try:
        error = upscale_volume.restore(current_app._get_current_object(), volume_id)
    except OSError as e:
        return jsonify({'success': False, 'error': error_message(e, 'Restauration impossible')}), 500
    if error:
        return jsonify({'success': False, 'error': error}), 400
    return jsonify({'success': True})


@library_bp.route('/api/volumes/<int:volume_id>/upscale/backup', methods=['DELETE'])
def delete_volume_sd_backup(volume_id):
    """Supprime la version SD gardée d'un tome upscalé (la version HD reste)."""
    from . import upscale_volume
    try:
        error = upscale_volume.delete_backup(current_app._get_current_object(), volume_id)
    except OSError as e:
        return jsonify({'success': False, 'error': error_message(e, 'Suppression impossible')}), 500
    if error:
        return jsonify({'success': False, 'error': error}), 400
    return jsonify({'success': True})


@library_bp.route('/api/volumes/<int:volume_id>/reader/thumb/<int:number>', methods=['GET'])
def get_volume_reader_thumbnail(volume_id, number):
    """Lecteur intégré : miniature (180x270 au plus, JPEG, en cache) de la page `number`."""
    from flask import send_file
    from .reader import thumbnail_path
    row, error = _reader_volume(volume_id)
    if error:
        return error
    try:
        path = thumbnail_path(row['filepath'], row['format'], number, current_app.config['COVERS_DIR'])
    except IndexError as e:
        return jsonify({'success': False, 'error': error_message(e)}), 404
    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e, 'Miniature impossible')}), 500
    response = send_file(path, mimetype='image/jpeg')
    response.headers['Cache-Control'] = 'private, max-age=86400'
    return response


@library_bp.route('/api/series/<int:series_id>/preview-pages', methods=['GET'])
def get_series_preview_pages(series_id):
    """Quelques pages du début du premier tome possédé (CBZ, CBR ou PDF), pour la fiche
    série. Réponse : {success, volume_id, volume_number, pages: [url…], page_numbers: [n…]}
    (numéro de chaque page dans le fichier, couverture = 1) ; pages vide si
    aucun tome n'a de fichier."""
    from .preview_pages import pick_preview_volume, extract_preview_pages
    conn = get_db_connection()
    try:
        volume = pick_preview_volume(conn.cursor(), series_id)
    finally:
        conn.close()
    if not volume:
        return jsonify({'success': True, 'volume_id': None, 'volume_number': None, 'pages': []})
    try:
        pages = extract_preview_pages(volume['filepath'], volume['format'], current_app.config['COVERS_DIR'])
    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e, "Lecture des pages impossible")}), 500
    return jsonify({'success': True, 'volume_id': volume['id'], 'volume_number': volume['volume_number'],
                    'pages': ['/' + path for path, _number in pages],
                    'page_numbers': [number for _path, number in pages]})


def _with_ownership(volumes):
    """Ajoute is_owned à chaque tome : un fichier est présent (les tomes seulement connus de
    Bédéthèque, sans fichier, ne le sont pas). Lu par les listes de choix de tome (import,
    déplacement d'un tome) pour marquer ✓ ou griser ceux qui sont déjà en bibliothèque."""
    for volume in volumes:
        volume['is_owned'] = bool((volume.get('filepath') or '').strip()) and volume.get('filesystem_present') != 0
    return _annotate_contained_volumes(volumes)


def _annotate_contained_volumes(volumes):
    """Marque contained_in sur les tomes sans fichier couverts par le fichier d'un autre tome."""
    for volume in volumes:
        if 'is_owned' not in volume:
            volume['is_owned'] = bool((volume.get('filepath') or '').strip()) and volume.get('filesystem_present') != 0
    # Tome sans fichier coché « contenu » dans le fichier d'un autre tome : contained_in
    # porte le numéro de ce tome (affiché « Dans le tome N » au lieu de « Non possédé »).
    from volume_coverage import parse_contained_numbers
    container_by_number = {}
    for volume in volumes:
        if volume['is_owned']:
            for number in parse_contained_numbers(volume.get('contains_volumes')):
                container_by_number.setdefault(number, volume.get('volume_number'))
    for volume in volumes:
        number = volume.get('volume_number')
        if (not volume['is_owned'] and number is not None and number in container_by_number
                and not volume.get('is_integral') and not volume.get('is_hs') and not volume.get('is_episode')):
            volume['contained_in'] = container_by_number[number]
            volume['contained_in_label'] = (
                f"Tome {container_by_number[number]}" if container_by_number[number] is not None else 'un autre fichier'
            )
    return volumes


@library_bp.route('/api/series/<int:series_id>/volumes', methods=['GET'])
def get_series_volumes(series_id):
    ""
    conn = get_db_connection()
    cursor = conn.cursor()

    try:
        from blueprints.komga.user_link import current_progress_source
        progress_sql, progress_params, _, _ = current_progress_source()
        cursor.execute(f'''
            SELECT v.*, p.page AS komga_read_page, p.pages_count AS komga_pages_count,
                   p.completed AS komga_read_completed, p.read_at AS komga_read_at
            FROM volumes v
            LEFT JOIN {progress_sql} p ON p.vol_id = v.id
            WHERE v.series_id = ?
            ORDER BY v.part_number, (v.volume_number IS NULL), v.volume_number, v.integral_number, v.hs_number
        ''', (*progress_params, series_id))
    except sqlite3.OperationalError:
        # Base sans l'avancement de lecture Komga (schéma pas encore migré) : tomes seuls.
        cursor.execute('''
            SELECT * FROM volumes
            WHERE series_id = ?
            ORDER BY part_number, (volume_number IS NULL), volume_number, integral_number, hs_number
        ''', (series_id,))
    owned_volumes = [dict(row) for row in cursor.fetchall()]

    cursor.execute('SELECT bedetheque_albums FROM series WHERE id = ?', (series_id,))
    series_row = cursor.fetchone()
    conn.close()

    bd_albums = json.loads(series_row[0]) if series_row and series_row[0] else []
    if not bd_albums:
        return jsonify(_with_ownership(owned_volumes))

    from blueprints.bedetheque.scraper import _index_bedetheque_volumes
    by_number, by_integral, by_hs, by_episode = _index_bedetheque_volumes(bd_albums)

    def _owned_web_url(v):
        try:
            ci = json.loads(v['comicinfo']) if v.get('comicinfo') else {}
        except (TypeError, ValueError):
            ci = {}
        return ci.get('web')

    used_owned_ids = set()

    def _find_owned(volume_number=None, is_integral=False, integral_number=None, is_hs=False, hs_number=None,
                    is_episode=False, episode_number=None, url=None):
        candidates = [
            v for v in owned_volumes
            if bool(v.get('is_integral')) == is_integral and bool(v.get('is_hs')) == is_hs
            and bool(v.get('is_episode')) == is_episode
            and v.get('volume_number') == volume_number and v.get('integral_number') == integral_number
            and v.get('hs_number') == hs_number and v.get('episode_number') == episode_number
            and v.get('id') not in used_owned_ids
        ]
        if not candidates:
            return None
        chosen = None
        if url:
            for v in candidates:
                if _owned_web_url(v) == url:
                    chosen = v
                    break
        if chosen is None:
            chosen = candidates[0]
        used_owned_ids.add(chosen['id'])
        return chosen

    # Tomes numérotés d'abord (par numéro croissant), intégrales, hors-séries puis
    # épisodes ensuite (même ordre que le tri SQL ci-dessus) - None trié en tête de son
    # propre groupe plutôt que de planter sur une comparaison int/None. Chaque bucket est
    # maintenant une LISTE d'albums (voir _index_bedetheque_volumes) - une entrée du
    # sélecteur par album réel, jamais un seul par numéro.
    # bedetheque_title: le VRAI titre Bédéthèque de cet album, distinct du comicinfo.title
    # du tome possédé (qui peut être erroné/périmé - voir renumber_volume et le cas
    # série #381 "Musiques" mal étiqueté "Chasse & Pêche") - "le dropdown de changer le
    # numéro doit etre le vrai nom des volumes de bedetheque pas les noms des volumes
    # modifié": un tome possédé garde ici quand même son propre comicinfo tel quel (pas
    # réécrit), seul ce champ supplémentaire porte la référence Bédéthèque fiable pour
    # que le sélecteur de renumérotation s'appuie dessus plutôt que sur un titre local
    # potentiellement faux.
    merged = []
    for number, albums in sorted(by_number.items()):
        for album in albums:
            entry = (_find_owned(volume_number=number, url=album.get('url'))
                     or _synthetic_bd_volume_entry(album, volume_number=number))
            entry['bedetheque_title'] = album.get('title')
            merged.append(entry)
    for number, albums in sorted(by_integral.items(), key=lambda kv: (kv[0] is None, kv[0])):
        for album in albums:
            entry = (_find_owned(is_integral=True, integral_number=number, url=album.get('url'))
                     or _synthetic_bd_volume_entry(album, is_integral=True, integral_number=number))
            entry['bedetheque_title'] = album.get('title')
            merged.append(entry)
    for number, albums in sorted(by_hs.items(), key=lambda kv: (kv[0] is None, kv[0])):
        for album in albums:
            entry = (_find_owned(is_hs=True, hs_number=number, url=album.get('url'))
                     or _synthetic_bd_volume_entry(album, is_hs=True, hs_number=number))
            entry['bedetheque_title'] = album.get('title')
            merged.append(entry)
    for number, albums in sorted(by_episode.items(), key=lambda kv: (kv[0] is None, kv[0])):
        for album in albums:
            entry = (_find_owned(is_episode=True, episode_number=number, url=album.get('url'))
                     or _synthetic_bd_volume_entry(album, is_episode=True, episode_number=number))
            entry['bedetheque_title'] = album.get('title')
            merged.append(entry)

    # "après choisir la série sélectionner l'album ça met Tome 1 mais pas de titre juste
    # le numéro" - un album Bédéthèque sans 'number' ET sans préfixe INT/HS/Ép dans son
    # titre (un vrai one-shot, ex: "Le Loup" de Rochette - un seul album sur toute la
    # fiche série) n'est indexé dans AUCUN des 4 buckets ci-dessus (voir
    # _index_bedetheque_volumes) - il tombait donc entièrement hors de cette fusion,
    # jamais matché à bedetheque_title. match_bedetheque_volume comble déjà ce même trou
    # ailleurs ("s'il n'y a qu'un seul album... c'est forcément celui-là", scraper.py) mais
    # ce repli n'était jamais répercuté ici: un one-shot déjà possédé sans ComicInfo Title
    # (placeholder jamais enrichi, ou écriture ratée) n'avait alors STRICTEMENT AUCUNE
    # source de titre dans ce dropdown - juste "Édition unique", sans nom.
    if len(bd_albums) == 1:
        indexed_ids = {id(a) for bucket in (by_number, by_integral, by_hs, by_episode) for albums in bucket.values() for a in albums}
        if id(bd_albums[0]) not in indexed_ids:
            oneshot_album = bd_albums[0]
            entry = _find_owned(url=oneshot_album.get('url')) or _synthetic_bd_volume_entry(oneshot_album)
            entry['bedetheque_title'] = oneshot_album.get('title')
            merged.append(entry)

    # Tomes possédés mais absents de la liste Bédéthèque (pas encore matchée/à jour, ou
    # tome ajouté manuellement) - ne pas les perdre du sélecteur pour autant. Dédupliqué
    # par id de tome (pas par identité number/is_integral/...): un DOUBLON volontaire
    # (deux tomes réels qui partagent le même numéro le temps que l'utilisateur règle une
    # chaîne de renumérotation, voir renumber_volume/CLAUDE.md) partage aussi la même clé
    # d'identité que celui déjà repris par _find_owned ci-dessus - le filtrer par identité
    # aurait fait disparaître silencieusement le second du sélecteur alors qu'il existe
    # bel et bien encore en base.
    for v in owned_volumes:
        if v.get('id') in used_owned_ids:
            continue
        if v.get('is_episode'):
            albums = by_episode.get(v.get('episode_number')) or []
        elif v.get('volume_number') is not None:
            albums = by_number.get(v.get('volume_number')) or []
        elif v.get('is_integral'):
            albums = by_integral.get(v.get('integral_number')) or []
        elif v.get('is_hs'):
            albums = by_hs.get(v.get('hs_number')) or []
        else:
            albums = []
        # Plusieurs albums pour ce même numéro (voir plus haut): préférer celui dont
        # l'URL correspond déjà à ce tome possédé, sinon le premier - un simple
        # affichage de secours, ce tome reste de toute façon listé tel quel.
        own_url = _owned_web_url(v)
        album = next((a for a in albums if a.get('url') == own_url), albums[0] if albums else None)
        if album:
            v['bedetheque_title'] = album.get('title')
        merged.append(v)

    return jsonify(_with_ownership(merged))


def trigger_new_series_bedetheque_fetch(series_id, series_title, bedetheque_url):
    """"normalement des qu'on crée une série ça doit être crée [avec ses métadonnées]" -
    récupère la fiche Bédéthèque complète et écrit le ComicInfo de ses tomes (aucun effet
    si la série n'en a encore aucun) en arrière-plan, sans jamais bloquer la réponse HTTP
    de l'appelant. Partagé entre execute_import (une "nouvelle série" créée pendant un
    import, avec un match Bédéthèque déjà choisi côté UI) et POST /api/series/create
    ("creer une nouveau album devrait faire un match bedetheque" - même besoin pour une
    série créée sans aucun fichier, depuis #tracking-edit-modal)."""
    import threading as _threading
    app_obj = current_app._get_current_object()

    def _fetch_and_write(series_id, series_title, bd_url, app):
        try:
            with app.app_context():
                from blueprints.bedetheque.scraper import BedethequeScraper
                from blueprints.bedetheque.routes import _align_title_and_start_metadata_write, _write_series_volumes_metadata_async
                info = BedethequeScraper().get_series_info(bd_url)
                if info:
                    # Persist the match before writing volumes. This synchronizes
                    # universe_id and reconciles a folder created at the library root
                    # during import.
                    from blueprints.bedetheque.scraper import BedethequeDatabase
                    db_manager = BedethequeDatabase(app.config['DATABASE'])
                    db_manager.update_series_bedetheque_info(series_id, info)
                    _align_title_and_start_metadata_write(series_id, series_title, info, write_volumes=False)
                    # Import must not return a series whose ComicInfo is still absent
                    # in a daemon thread that can be killed by a worker recycle. The
                    # import path performs the metadata projection synchronously; the
                    # explicit refresh endpoint remains asynchronous for large series.
                    _write_series_volumes_metadata_async(
                        app, app.config['DATABASE'], series_id, series_title, info
                    )
        except Exception as e:
            print(f"Erreur récupération métadonnées Bedetheque pour la nouvelle série #{series_id}: {e}")

    _threading.Thread(
        target=_fetch_and_write,
        args=(series_id, series_title, bedetheque_url, app_obj),
        daemon=True
    ).start()


@library_bp.route('/api/series/create', methods=['POST'])
def create_series():
    """Crée une série VIDE (dossier + ligne `series`, sans aucun fichier) - "Corriger la
    série / le tome suivis... toujours pas creer une nouvelle série. est-ce que c'est 2
    implementations différentes?": seule execute_import savait jusqu'ici créer une série,
    au moment de déplacer un premier fichier dedans (voir sa branche `is_new_series`) -
    #tracking-edit-modal (corriger un téléchargement encore EN COURS, donc sans aucun
    fichier à déplacer) ne pouvait donc jamais créer de série, seulement en choisir une
    déjà existante. Même dédoublonnage par (library_id, title) qu'execute_import (un
    second appel avec le même titre réutilise la série déjà créée plutôt que d'en insérer
    une deuxième) - une copie DÉLIBÉRÉE de cette petite partie plutôt qu'une factorisation
    avec execute_import: cette dernière reste une des routes les plus critiques/fragiles
    de l'app (transaction ouverte sur toute la boucle d'import), la retoucher pour ce cas
    plus simple n'en vaut pas le risque de régression."""
    data = request.get_json() or {}
    library_id = data.get('library_id')
    title = (data.get('title') or '').strip()
    bedetheque_url = data.get('bedetheque_url')
    if not library_id or not title:
        return jsonify({'success': False, 'error': 'Bibliothèque et titre requis'}), 400

    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT path FROM libraries WHERE id = ?', (library_id,))
        library_row = cursor.fetchone()
        if not library_row:
            conn.close()
            return jsonify({'success': False, 'error': 'Bibliothèque introuvable'}), 404
        library_path = library_row[0]

        series_title = sanitize_path_component(title, 'Nom de série')
        series_path = resolve_within(os.path.join(library_path, series_title), library_path)

        cursor.execute(
            'SELECT id FROM series WHERE library_id = ? AND (title = ? OR path = ?)',
            (library_id, series_title, series_path),
        )
        existing = cursor.fetchone()
        if existing:
            conn.close()
            return jsonify({'success': True, 'series_id': existing[0], 'title': series_title})

        import_config = load_library_import_config()
        if import_config.get('create_series_folder_on_add', True):
            os.makedirs(series_path, exist_ok=True)
        cursor.execute('''
            INSERT INTO series (library_id, title, path, total_volumes, missing_volumes, has_parts)
            VALUES (?, ?, ?, 0, '[]', 0)
        ''', (library_id, series_title, series_path))
        series_id = cursor.lastrowid
        if bedetheque_url:
            cursor.execute('UPDATE series SET bedetheque_url = ? WHERE id = ?', (bedetheque_url, series_id))
        from blueprints.ai.auto_tag import queue_new_series
        queue_new_series(cursor, [series_id])
        conn.commit()
        conn.close()
        if bedetheque_url:
            trigger_new_series_bedetheque_fetch(series_id, series_title, bedetheque_url)
        return jsonify({'success': True, 'series_id': series_id, 'title': series_title})
    except UnsafePathError as e:
        return jsonify({'success': False, 'error': error_message(e)}), 400
    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e)}), 500


def _series_last_change_dates(cursor):
    """{id de série: date (UTC) de son dernier changement}: dernier album importé ou remplacé, ou
    dernière action sur la série (renommage, conversion, suppression d'album...). Les recherches et les
    tentatives d'acquisition automatique ne changent rien à la série et ne comptent pas."""
    cursor.execute("""
        WITH changes AS (
            SELECT series_id, MAX(created_at) AS at FROM import_history_files
            WHERE series_id IS NOT NULL AND status = 'success' AND action IN ('imported', 'replaced')
            GROUP BY series_id
            UNION ALL
            SELECT series_id, MAX(created_at) FROM action_history
            WHERE series_id IS NOT NULL AND action_type NOT IN ('search', 'auto_acquire')
            GROUP BY series_id
        )
        SELECT series_id, MAX(at) FROM changes GROUP BY series_id
    """)
    return {row[0]: row[1] for row in cursor.fetchall()}


_library_series_schema_ready = set()


def _ensure_library_series_schema(conn):
    """Tables/colonnes lues par la liste des séries (upscaled_volumes, tailles de page) :
    vérifiées une fois par fichier de base et par process, plus à chaque chargement."""
    from .scanner import _database_identity
    identity = _database_identity(current_app.config['DATABASE'])
    if identity is not None and identity in _library_series_schema_ready:
        return
    from .upscale_volume import ensure_table as _ensure_upscale_tables
    from .page_size import ensure_columns as _ensure_page_size_columns
    _ensure_upscale_tables(conn)
    _ensure_page_size_columns(conn)
    if identity is not None:
        _library_series_schema_ready.add(identity)


@library_bp.route('/api/library/<int:library_id>/series')
def get_library_series(library_id):
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        _ensure_library_series_schema(conn)

        if request.args.get('view') == 'import':
            # Import n'utilise que ces champs pour les listes de séries et le lien
            # Bédéthèque. Le détail complet dépasse 1,5 Mo pour cette bibliothèque.
            cursor.execute('''
                SELECT id, title, is_oneshot, bedetheque_total_volumes,
                       bedetheque_url
                FROM series WHERE library_id = ? ORDER BY title
            ''', (library_id,))
            series_list = [
                {**dict(row), 'is_oneshot': bool(row['is_oneshot'])}
                for row in cursor.fetchall()
            ]
            conn.close()
            from blueprints.auth.roles import apply_personal_lists, filter_visible_series
            return jsonify(apply_personal_lists(filter_visible_series(series_list)))

        from blueprints.komga.user_link import current_progress_source
        progress_sql, progress_params, _, komga_only = current_progress_source()
        # Avancement local : tout tome avec fichier compte ; Komga : seulement les tomes rattachés.
        progress_scope = 'v.komga_book_id IS NOT NULL AND ' if komga_only else ''
        # Statistiques des tomes : une seule passe groupée sur les tomes de la bibliothèque
        # (vs) au lieu de 10 sous-requêtes corrélées par série.
        owned = "v.filepath IS NOT NULL AND COALESCE(v.filesystem_present, 1) = 1"
        cursor.execute(f'''
            SELECT s.id, s.title, s.path, s.total_volumes, s.missing_volumes, s.has_parts, s.last_scanned, s.added_at,
                   s.ebdz_volumes_count, s.ebdz_missing_volumes, s.ebdz_checked_at, s.ebdz_thread_url,
                   s.ebdz_thread_id, s.ebdz_matched_title, s.ebdz_match_status,
                   s.komga_series_id, s.komga_match_status, s.komga_matched_title, s.komga_url,
                   s.komga_cover_path,
                   s.bedetheque_url, s.bedetheque_cover_path, s.bedetheque_total_volumes, s.bedetheque_status,
                   s.bedetheque_editeurs, s.bedetheque_origin, s.bedetheque_language,
                   COALESCE(vs.total_size, 0) AS total_size,
                   COALESCE(vs.total_votes, 0) AS total_votes,
                   s.local_cover_path, s.local_summary, s.local_genre, s.local_author, s.is_oneshot,
                   COALESCE(NULLIF(TRIM(s.manual_genre), ''), NULLIF(TRIM(s.bedetheque_genre), ''),
                            NULLIF(TRIM(s.local_genre), '')) AS genre,
                   CAST(COALESCE(s.manual_year_start, s.bedetheque_year_start, s.local_year) AS TEXT) AS year,
                   s.volumes_without_metadata, s.oneshot_is_integral,
                   vs.min_page_side,
                   COALESCE(vs.low_def_volumes, 0) AS low_def_volumes,
                   COALESCE(up.upscaled_volumes, 0) AS upscaled_volumes,
                   s.tags, s.to_read_later, s.is_favorite,
                   s.manual_complete_override, s.bedetheque_complete, s.bedetheque_complete_reason,
                   s.filesystem_state, s.filesystem_checked_at, s.filesystem_missing_count, s.filesystem_verification_error,
                   COALESCE(vs.owned_tomes, 0) AS owned_tomes,
                   COALESCE(vs.owned_integrals, 0) AS owned_integrals,
                   COALESCE(vs.owned_hs, 0) AS owned_hs,
                   COALESCE(vs.owned_episodes, 0) AS owned_episodes,
                   COALESCE(vs.owned_specials, 0) AS owned_specials,
                   u.name AS universe_name,
                   COALESCE(rp.book_count, 0) AS komga_book_count,
                   COALESCE(rp.read_count, 0) AS komga_read_count,
                   COALESCE(rp.reading_count, 0) AS komga_reading_count,
                   COALESCE(rp.read_units, 0) AS komga_read_units
            FROM series s
            LEFT JOIN universes u ON u.id = s.universe_id
            -- Avancement de lecture Komga des tomes possédés et rattachés (voir komga/read_progress.py).
            LEFT JOIN (
                SELECT v.series_id, COUNT(*) AS book_count,
                       SUM(CASE WHEN p.completed = 1 THEN 1 ELSE 0 END) AS read_count,
                       SUM(CASE WHEN COALESCE(p.completed, 0) = 0 AND COALESCE(p.page, 0) > 0 THEN 1 ELSE 0 END) AS reading_count,
                       -- « T1 lu et T2 65/67 : tu mets 50 % » : un tome commencé compte pour sa part
                       -- de pages lues, pas pour zéro (barre de lecture des miniatures).
                       SUM(CASE WHEN p.completed = 1 THEN 1.0
                                WHEN COALESCE(p.page, 0) > 0 AND COALESCE(p.pages_count, v.page_count, 0) > 0
                                    THEN MIN(1.0, p.page * 1.0 / COALESCE(p.pages_count, v.page_count))
                                ELSE 0 END) AS read_units
                FROM volumes v LEFT JOIN {progress_sql} p ON p.vol_id = v.id
                WHERE {progress_scope}v.filepath IS NOT NULL
                GROUP BY v.series_id
            ) rp ON rp.series_id = s.id
            LEFT JOIN (
                SELECT v.series_id,
                       SUM(CASE WHEN {owned} AND v.filepath != '' THEN v.file_size END) AS total_size,
                       SUM(CASE WHEN json_valid(v.comicinfo)
                                THEN CAST(json_extract(v.comicinfo, '$.communityratingcount') AS INTEGER)
                                ELSE 0 END) AS total_votes,
                       MIN(CASE WHEN v.filepath IS NOT NULL AND v.page_width > 0
                                THEN MAX(v.page_width, v.page_height) END) AS min_page_side,
                       SUM(CASE WHEN v.filepath IS NOT NULL AND v.page_width > 0
                                 AND MAX(v.page_width, v.page_height) <= {_low_def_side()} THEN 1 ELSE 0 END) AS low_def_volumes,
                       SUM(CASE WHEN {owned} AND v.is_integral = 0 AND v.is_hs = 0
                                 AND v.is_episode = 0 AND v.is_special = 0 THEN 1 ELSE 0 END) AS owned_tomes,
                       SUM(CASE WHEN {owned} AND v.is_integral = 1 THEN 1 ELSE 0 END) AS owned_integrals,
                       SUM(CASE WHEN {owned} AND v.is_hs = 1 THEN 1 ELSE 0 END) AS owned_hs,
                       SUM(CASE WHEN {owned} AND v.is_episode = 1 THEN 1 ELSE 0 END) AS owned_episodes,
                       SUM(CASE WHEN {owned} AND v.is_special = 1 AND v.is_integral = 0
                                 AND v.is_hs = 0 AND v.is_episode = 0 THEN 1 ELSE 0 END) AS owned_specials
                FROM volumes v
                WHERE v.series_id IN (SELECT id FROM series WHERE library_id = ?)
                GROUP BY v.series_id
            ) vs ON vs.series_id = s.id
            LEFT JOIN (
                SELECT v.series_id, COUNT(*) AS upscaled_volumes
                FROM upscaled_volumes u JOIN volumes v ON v.id = u.volume_id
                WHERE v.filepath IS NOT NULL AND (u.file_size IS NULL OR v.file_size = u.file_size)
                  AND v.series_id IN (SELECT id FROM series WHERE library_id = ?)
                GROUP BY v.series_id
            ) up ON up.series_id = s.id
            WHERE s.library_id = ?
            ORDER BY s.title
        ''', (*progress_params, library_id, library_id, library_id))

        series_rows = cursor.fetchall()
        try:
            last_changes = _series_last_change_dates(cursor)
        except sqlite3.Error:
            last_changes = {}  # historique absent (base neuve): la date d'ajout fait office de dernier changement

        series_list = []
        for row in series_rows:
            try:
                tags = json.loads(row['tags']) if row['tags'] else []
            except (ValueError, TypeError):
                tags = []

            series_list.append({
                'id': row['id'],
                'title': row['title'],
                'path': row['path'],
                'total_volumes': row['total_volumes'],
                'missing_volumes': json.loads(row['missing_volumes']) if row['missing_volumes'] else [],
                'has_parts': bool(row['has_parts']),
                'last_scanned': row['last_scanned'],
                'added_at': row['added_at'],
                'last_changed_at': max(filter(None, (last_changes.get(row['id']), row['added_at'])), default=None),
                'bedetheque_status': row['bedetheque_status'],
                'bedetheque_total_volumes': row['bedetheque_total_volumes'],
                'bedetheque_url': row['bedetheque_url'],
                'bedetheque_cover_path': row['bedetheque_cover_path'],
                'ebdz_volumes_count': row['ebdz_volumes_count'],
                'ebdz_missing_volumes': json.loads(row['ebdz_missing_volumes']) if row['ebdz_missing_volumes'] else [],
                'ebdz_checked_at': row['ebdz_checked_at'],
                'ebdz_thread_url': row['ebdz_thread_url'],
                'ebdz_thread_id': row['ebdz_thread_id'],
                'ebdz_matched_title': row['ebdz_matched_title'],
                'ebdz_match_status': row['ebdz_match_status'],
                'komga_series_id': row['komga_series_id'],
                'komga_match_status': row['komga_match_status'],
                'komga_matched_title': row['komga_matched_title'],
                'komga_url': row['komga_url'],
                'komga_cover_path': row['komga_cover_path'],
                'bedetheque_editeurs': row['bedetheque_editeurs'],
                'bedetheque_origin': row['bedetheque_origin'],
                'bedetheque_language': row['bedetheque_language'],
                # Octets des tomes présents sur le disque (filtre « Taille » de l'app Android).
                'total_size': row['total_size'] or 0,
                'total_votes': row['total_votes'] or 0,
                'local_cover_path': row['local_cover_path'],
                'local_summary': row['local_summary'],
                'local_genre': row['local_genre'],
                # Genre affiché : saisi à la main, sinon Bédéthèque, sinon ComicInfo.
                'genre': row['genre'],
                'local_author': row['local_author'],
                'year': row['year'],
                'is_oneshot': bool(row['is_oneshot']),
                'oneshot_is_integral': bool(row['oneshot_is_integral']),
                'volumes_without_metadata': row['volumes_without_metadata'],
                'min_page_side': row['min_page_side'],
                'low_def_volumes': row['low_def_volumes'],
                'upscaled_volumes': row['upscaled_volumes'],
                'tags': tags,
                'to_read_later': bool(row['to_read_later']),
                'is_favorite': bool(row['is_favorite']),
                'manual_complete_override': bool(row['manual_complete_override']),
                'bedetheque_complete': row['bedetheque_complete'] if row['bedetheque_complete'] is None else bool(row['bedetheque_complete']),
                'bedetheque_complete_reason': row['bedetheque_complete_reason'],
                'filesystem_state': row['filesystem_state'],
                'filesystem_checked_at': row['filesystem_checked_at'],
                'filesystem_missing_count': row['filesystem_missing_count'],
                'filesystem_verification_error': row['filesystem_verification_error'],
                'owned_tomes': row['owned_tomes'],
                'owned_integrals': row['owned_integrals'],
                'owned_hs': row['owned_hs'],
                'owned_episodes': row['owned_episodes'],
                'owned_specials': row['owned_specials'],
                'universe_name': row['universe_name'],
                # Avancement de lecture Komga : tomes rattachés, lus, en cours.
                'komga_book_count': row['komga_book_count'],
                'komga_read_count': row['komga_read_count'],
                'komga_reading_count': row['komga_reading_count'],
                'komga_read_units': round(row['komga_read_units'] or 0, 3),
            })

        conn.close()
        from blueprints.auth.roles import apply_personal_lists, filter_visible_series
        return jsonify(apply_personal_lists(filter_visible_series(series_list)))

    except Exception as e:
        return jsonify({'error': error_message(e)}), 500

def _series_folder_conflict(conn, series_id, series_path, library_path):
    """series_folder_conflict (path_safety) avec les dossiers des autres séries en base."""
    others = [row[0] for row in conn.execute(
        'SELECT path FROM series WHERE id != ? AND path IS NOT NULL', (series_id,))]
    return series_folder_conflict(series_path, library_path, others)


def _remove_own_series_files(conn, series_id, library_path):
    """Supprime uniquement les fichiers des tomes de CETTE série (jamais un fichier aussi
    référencé par une autre série), quand son dossier ne lui appartient pas en propre."""
    removed = 0
    rows = conn.execute(
        'SELECT v.filepath FROM volumes v WHERE v.series_id = ? AND v.filepath IS NOT NULL '
        'AND NOT EXISTS (SELECT 1 FROM volumes o WHERE o.filepath = v.filepath AND o.series_id != v.series_id)',
        (series_id,)).fetchall()
    library_real = os.path.realpath(library_path)
    for (filepath,) in rows:
        try:
            safe_file = resolve_within(filepath, library_path)
        except UnsafePathError:
            continue
        if safe_file != library_real and os.path.isfile(safe_file):
            os.remove(safe_file)
            removed += 1
    return removed


@library_bp.route('/api/series/<int:series_id>', methods=['DELETE'])
def delete_series(series_id):
    """Supprime définitivement une série: supprime d'abord son dossier du disque, puis
    retire ses lignes de la base (irréversible). Le chemin est vérifié comme étant bien
    contenu dans le répertoire de la bibliothèque à laquelle appartient la série (via
    resolve_within), pour ne jamais supprimer un dossier en dehors de ce périmètre.
    L'ordre (disque avant base) garantit qu'un échec de suppression disque n'efface pas
    la série de l'app en laissant les fichiers orphelins sans possibilité de les revoir."""
    from blueprints.library.action_history import log_action

    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT s.title, s.path, s.library_id, l.path as library_path
            FROM series s JOIN libraries l ON s.library_id = l.id
            WHERE s.id = ?
        ''', (series_id,))
        row = cursor.fetchone()
        conn.close()

        if not row:
            return jsonify({'success': False, 'error': 'Série introuvable'}), 404

        series_title = row['title']
        series_path = row['path']
        library_id = row['library_id']
        library_path = row['library_path']

        conn = get_db_connection()
        volume_count = conn.execute('SELECT COUNT(*) FROM volumes WHERE series_id = ?', (series_id,)).fetchone()[0]
        folder_conflict = _series_folder_conflict(conn, series_id, series_path, library_path) \
            if series_path and os.path.isdir(series_path) else None
        conn.close()

        kept_folder_note = ''
        if series_path and os.path.isdir(series_path):
            try:
                safe_path = resolve_within(series_path, library_path)
            except UnsafePathError as e:
                log_action('delete', series_id, series_title, series_path, success=False, error=str(e))
                return jsonify({'success': False, 'error': error_message(e, 'Chemin de série invalide')}), 400
            if folder_conflict:
                # Racine de la bibliothèque ou dossier partagé : un rmtree emporterait les
                # autres séries (toute la bibliothèque pour la racine). Seuls les fichiers
                # de cette série partent, le dossier reste.
                conn = get_db_connection()
                try:
                    removed_files = _remove_own_series_files(conn, series_id, library_path)
                finally:
                    conn.close()
                kept_folder_note = f" · dossier conservé ({folder_conflict}), {removed_files} fichier(s) supprimé(s)"
            else:
                shutil.rmtree(safe_path)

        conn = get_db_connection()
        conn.execute('DELETE FROM volumes WHERE series_id = ?', (series_id,))
        conn.execute('DELETE FROM series WHERE id = ?', (series_id,))
        conn.commit()
        conn.close()

        log_action('delete', series_id, series_title, f"{volume_count} tome(s) · {series_path}{kept_folder_note}")

        return jsonify({'success': True, 'library_id': library_id})

    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e)}), 500


@library_bp.route('/api/series/<int:series_id>/merge', methods=['POST'])
def merge_series(series_id):
    """Fusionne la série source dans une autre (target_series_id dans le corps JSON):
    déplace tous ses fichiers de tomes vers le dossier de la série cible, rattache leurs
    lignes en base à la cible, puis supprime la fiche de la série source (la cible garde
    ses propres métadonnées/matchings EBDZ/Komga/Bédéthèque). Refuse en bloc,
    avant tout déplacement, au moindre conflit de nom de fichier dans la cible. Le dossier
    source n'est supprimé ensuite que s'il ne reste aucun fichier de BD dedans (fichiers
    annexes type couvertures supprimés avec lui) - sinon il est laissé tel quel."""
    data = request.get_json() or {}
    target_series_id = data.get('target_series_id')

    if not target_series_id:
        return jsonify({'success': False, 'error': 'target_series_id requis'}), 400
    if int(target_series_id) == series_id:
        return jsonify({'success': False, 'error': 'La série cible doit être différente de la série source'}), 400
    target_series_id = int(target_series_id)

    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT s.id, s.title, s.path, s.library_id, l.path AS library_path
            FROM series s JOIN libraries l ON s.library_id = l.id
            WHERE s.id IN (?, ?)
        ''', (series_id, target_series_id))
        rows = {row['id']: row for row in cursor.fetchall()}
        source = rows.get(series_id)
        target = rows.get(target_series_id)

        if not source or not target:
            conn.close()
            return jsonify({'success': False, 'error': 'Série source ou cible introuvable'}), 404

        try:
            source_dir = resolve_within(source['path'] or os.path.join(source['library_path'], source['title']),
                                        source['library_path'])
            target_dir = resolve_within(target['path'] or os.path.join(target['library_path'], target['title']),
                                        target['library_path'])
        except UnsafePathError as e:
            conn.close()
            return jsonify({'success': False, 'error': error_message(e, 'Chemin de série invalide')}), 400
        # Calculé avant la suppression de la fiche source : un dossier source qui n'est pas
        # le sien seul (racine de la bibliothèque, dossier partagé) n'est jamais supprimé.
        source_folder_conflict = _series_folder_conflict(conn, series_id, source_dir, source['library_path'])

        if not os.path.isdir(target_dir):
            try:
                os.makedirs(target_dir, exist_ok=True)
            except OSError as e:
                conn.close()
                return jsonify({'success': False, 'error': error_message(e, 'Impossible de créer le dossier de la série cible')}), 500

        cursor.execute('''
            SELECT id, filename, filepath, volume_number, is_integral, integral_number, is_hs, hs_number,
                   is_episode, episode_number
            FROM volumes WHERE series_id = ?
        ''', (series_id,))
        volumes = cursor.fetchall()

        # Les tomes "placeholder" (ajoutés depuis Bédéthèque, sans fichier - filepath
        # NULL, voir add_series_from_bedetheque) n'ont ni filename ni fichier disque:
        # aucun conflit de nom possible pour eux, on ne les inclut pas dans cette
        # vérification (os.path.join(..., None) lèverait de toute façon une TypeError)
        conflicts = [v['filename'] for v in volumes
                     if v['filepath'] and os.path.exists(os.path.join(target_dir, v['filename']))]
        if conflicts:
            conn.close()
            return jsonify({
                'success': False,
                'error': 'Fichier(s) du même nom déjà présent(s) dans la série cible: ' + ', '.join(conflicts)
            }), 409

        cursor.execute('''
            SELECT id, filename, filepath, volume_number, is_integral, integral_number, is_hs, hs_number,
                   is_episode, episode_number
            FROM volumes WHERE series_id = ?
        ''', (target_series_id,))
        target_volumes = cursor.fetchall()

        def _volume_identity(v):
            if v['is_episode']:
                return ('ep', v['episode_number'])
            if v['volume_number'] is not None:
                return ('vol', v['volume_number'])
            if v['is_integral']:
                return ('int', v['integral_number'])
            if v['is_hs']:
                return ('hs', v['hs_number'])
            return None  # one-shot informe ou album non classifié - pas d'identité fiable, jamais dédupliqué ici

        target_by_identity = {}
        for tv in target_volumes:
            key = _volume_identity(tv)
            if key is not None:
                target_by_identity.setdefault(key, []).append(tv)

        # Conflit réel seulement si LES DEUX côtés ont un vrai fichier pour le même tome -
        # un placeholder cède simplement la place (voir la boucle plus bas), rien à
        # bloquer dans ce cas.
        identity_conflicts = [
            v['filename'] for v in volumes
            if v['filepath'] and _volume_identity(v) is not None
            and any(m['filepath'] for m in target_by_identity.get(_volume_identity(v), []))
        ]
        if identity_conflicts:
            conn.close()
            return jsonify({
                'success': False,
                'error': 'Ce(s) tome(s) existent déjà (fichier réel) dans la série cible: ' + ', '.join(identity_conflicts)
            }), 409

        # Déplacement fichier par fichier, avec commit après chacun pour que la base
        # reste le reflet du disque même en cas d'échec en cours de route
        moved = 0
        for v in volumes:
            key = _volume_identity(v)
            matches = target_by_identity.get(key, []) if key is not None else []
            target_real_match = next((m for m in matches if m['filepath']), None)
            target_placeholder_match = next((m for m in matches if not m['filepath']), None)

            if v['filepath']:
                # Déjà refusé plus haut si target_real_match existe aussi - seul un
                # placeholder cible peut encore être présent ici, il cède la place.
                if target_placeholder_match:
                    cursor.execute('DELETE FROM volumes WHERE id = ?', (target_placeholder_match['id'],))
                new_path = os.path.join(target_dir, v['filename'])
                shutil.move(v['filepath'], new_path)
                cursor.execute('UPDATE volumes SET series_id = ?, filepath = ? WHERE id = ?',
                               (target_series_id, new_path, v['id']))
            elif target_real_match or target_placeholder_match:
                # Placeholder source pour un tome déjà représenté côté cible (réel ou
                # placeholder) - rien à apporter en plus, retiré plutôt que dupliqué.
                cursor.execute('DELETE FROM volumes WHERE id = ?', (v['id'],))
                conn.commit()
                continue
            else:
                # Placeholder: juste rattaché à la cible, aucun déplacement disque, pas
                # de filepath fabriqué (resterait NULL, toujours "manquant")
                cursor.execute('UPDATE volumes SET series_id = ? WHERE id = ?',
                               (target_series_id, v['id']))
            conn.commit()
            moved += 1

        cursor.execute('DELETE FROM series WHERE id = ?', (series_id,))
        # Une cible marquée one-shot qui se retrouve avec plusieurs tomes ne l'est plus
        cursor.execute('''
            UPDATE series SET is_oneshot = 0
            WHERE id = ? AND (SELECT COUNT(*) FROM volumes WHERE series_id = ?) > 1
        ''', (target_series_id, target_series_id))
        conn.commit()
        conn.close()

        # Supprime le dossier source seulement s'il ne contient plus aucun fichier de BD
        # (un fichier non scanné qui traînerait là ne doit jamais partir avec le dossier)
        source_dir_removed = False
        if os.path.isdir(source_dir) and source_dir != target_dir and not source_folder_conflict:
            comic_exts = {'.cbz', '.cbr', '.zip', '.rar', '.pdf'}
            leftover_comics = [
                f for _root, _dirs, files in os.walk(source_dir) for f in files
                if os.path.splitext(f)[1].lower() in comic_exts
            ]
            if not leftover_comics:
                shutil.rmtree(source_dir)
                source_dir_removed = True

        scanner = LibraryScanner()
        scanner.update_series_stats(target_series_id)

        from blueprints.komga.client import trigger_scan_async
        trigger_scan_async()

        from blueprints.library.action_history import log_action
        log_action('merge', target_series_id, target['title'],
                    f"Fusion de « {source['title']} » ({moved} tome(s) déplacé(s))")

        return jsonify({
            'success': True,
            'moved': moved,
            'target_series_id': target_series_id,
            'target_title': target['title'],
            'source_dir_removed': source_dir_removed
        })

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': error_message(e)}), 500


def _set_series_universe(conn, series_id, universe_id):
    """Assign a series to an existing universe, or remove its assignment.

    Keep ``series.universe_id`` and the optional Bédéthèque-backed
    ``universe_series`` membership in sync. The latter is only possible when the
    local series has a stable Bédéthèque URL.
    """
    cursor = conn.cursor()
    cursor.execute('SELECT title, bedetheque_url FROM series WHERE id = ?', (series_id,))
    series_row = cursor.fetchone()
    if not series_row:
        raise ValueError('Série introuvable')

    if universe_id is not None:
        cursor.execute('SELECT id FROM universes WHERE id = ?', (universe_id,))
        if not cursor.fetchone():
            raise ValueError('Univers introuvable')

    title, bedetheque_url = series_row[0], series_row[1]
    cursor.execute('UPDATE universe_series SET series_id = NULL WHERE series_id = ?', (series_id,))
    cursor.execute('UPDATE series SET universe_id = ? WHERE id = ?', (universe_id, series_id))

    if universe_id is not None and bedetheque_url:
        cursor.execute('''
            INSERT INTO universe_series (universe_id, bedetheque_url, title, series_id)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(bedetheque_url) DO UPDATE SET
                universe_id = excluded.universe_id,
                title = excluded.title,
                series_id = excluded.series_id
        ''', (universe_id, bedetheque_url, title, series_id))


def _list_series_path_correction_folders(conn, series_id, requested_path=None, search=None):
    """List one safe directory level, or safe matching descendants, for the path picker."""
    row = conn.execute('''
        SELECT l.path AS library_path FROM series s JOIN libraries l ON l.id = s.library_id
        WHERE s.id = ?
    ''', (series_id,)).fetchone()
    if not row:
        raise ValueError('Série introuvable')
    library_path = os.path.realpath(row['library_path'])
    selected_path = os.path.realpath(requested_path) if requested_path else library_path
    try:
        if os.path.commonpath([library_path, selected_path]) != library_path:
            raise ValueError('Dossier hors de la bibliothèque')
    except ValueError:
        raise ValueError('Dossier hors de la bibliothèque')
    if not os.path.isdir(selected_path):
        raise ValueError('Dossier introuvable')

    search = str(search or '').strip()
    if search:
        needle = unicodedata.normalize('NFKD', search).encode('ascii', 'ignore').decode().casefold()
        folders = []
        for current_path, dirnames, _filenames in os.walk(library_path, followlinks=False):
            dirnames[:] = [name for name in dirnames if not name.startswith('@')]
            for name in dirnames:
                entry_path = os.path.join(current_path, name)
                real_entry = os.path.realpath(entry_path)
                try:
                    if os.path.commonpath([library_path, real_entry]) != library_path:
                        continue
                except ValueError:
                    continue
                normalized_name = unicodedata.normalize('NFKD', os.path.relpath(entry_path, library_path)).encode('ascii', 'ignore').decode().casefold()
                if needle in normalized_name:
                    folders.append({'name': os.path.relpath(entry_path, library_path).replace(os.sep, ' / '), 'path': entry_path})
                    if len(folders) >= 100:
                        break
            if len(folders) >= 100:
                break
        folders.sort(key=lambda item: item['name'].casefold())
        return {'path': library_path, 'parent_path': None, 'folders': folders, 'search': search}

    folders = []
    for entry in os.scandir(selected_path):
        if entry.name.startswith('@') or not entry.is_dir(follow_symlinks=False):
            continue
        real_entry = os.path.realpath(entry.path)
        try:
            if os.path.commonpath([library_path, real_entry]) != library_path:
                continue
        except ValueError:
            continue
        folders.append({'name': entry.name, 'path': entry.path})
    folders.sort(key=lambda item: item['name'].casefold())
    parent_path = os.path.dirname(selected_path) if selected_path != library_path else None
    return {'path': selected_path, 'parent_path': parent_path, 'folders': folders, 'search': ''}


@library_bp.route('/api/series/<int:series_id>/path-correction/folders', methods=['GET'])
def list_series_path_correction_folders(series_id):
    conn = get_db_connection()
    try:
        return jsonify({'success': True, **_list_series_path_correction_folders(conn, series_id, request.args.get('path'), request.args.get('search'))})
    except ValueError as exc:
        return jsonify({'success': False, 'error': 'Erreur interne'}), 400
    finally:
        conn.close()


def _build_series_path_correction(conn, series_id, requested_path):
    """Preflight a DB-only series path correction without changing the filesystem."""
    if not isinstance(requested_path, str) or not requested_path.strip():
        raise ValueError('Nouvel emplacement manquant')
    cursor = conn.cursor()
    row = cursor.execute('''
        SELECT s.path, l.path AS library_path
        FROM series s JOIN libraries l ON l.id = s.library_id
        WHERE s.id = ?
    ''', (series_id,)).fetchone()
    if not row:
        raise ValueError('Série introuvable')
    old_path = os.path.abspath(row['path'])
    library_path = os.path.abspath(row['library_path'])
    new_path = os.path.abspath(requested_path.strip())
    try:
        if os.path.commonpath([library_path, new_path]) != library_path:
            raise ValueError('Le nouvel emplacement doit rester dans la bibliothèque')
    except ValueError:
        raise ValueError('Le nouvel emplacement doit rester dans la bibliothèque')
    if not os.path.isdir(new_path):
        raise ValueError("Le nouvel emplacement n'est pas un dossier existant")

    volume_updates = []
    placeholders = 0
    for volume in cursor.execute('SELECT id, filepath FROM volumes WHERE series_id = ?', (series_id,)).fetchall():
        filepath = volume['filepath']
        if not filepath:
            placeholders += 1
            continue
        filepath = os.path.abspath(filepath)
        try:
            if os.path.commonpath([old_path, filepath]) != old_path:
                raise ValueError(f'Le tome #{volume["id"]} ne dépend pas du chemin actuel')
        except ValueError:
            raise ValueError(f'Le tome #{volume["id"]} ne dépend pas du chemin actuel')
        replacement = os.path.join(new_path, os.path.relpath(filepath, old_path))
        if not os.path.isfile(replacement):
            raise ValueError(f'Fichier introuvable dans le nouvel emplacement: {os.path.basename(replacement)}')
        volume_updates.append((volume['id'], replacement))
    return {
        'old_path': old_path, 'new_path': new_path,
        'volume_updates': volume_updates, 'placeholder_count': placeholders,
    }


@library_bp.route('/api/series/<int:series_id>/path-correction/preview', methods=['POST'])
def preview_series_path_correction(series_id):
    data = request.get_json(silent=True) or {}
    conn = get_db_connection()
    try:
        plan = _build_series_path_correction(conn, series_id, data.get('path'))
        return jsonify({
            'success': True, 'old_path': plan['old_path'], 'new_path': plan['new_path'],
            'affected_volumes': len(plan['volume_updates']), 'placeholder_count': plan['placeholder_count'],
            'files': [{'volume_id': volume_id, 'new_path': new_path} for volume_id, new_path in plan['volume_updates']],
        })
    except ValueError as exc:
        return jsonify({'success': False, 'error': 'Erreur interne'}), 400
    finally:
        conn.close()


@library_bp.route('/api/series/<int:series_id>/path-correction', methods=['POST'])
def execute_series_path_correction(series_id):
    data = request.get_json(silent=True) or {}
    if data.get('confirm') is not True:
        return jsonify({'success': False, 'error': 'Confirmation explicite requise'}), 400
    conn = get_db_connection()
    try:
        plan = _build_series_path_correction(conn, series_id, data.get('path'))
        cursor = conn.cursor()
        cursor.execute('''
            UPDATE series SET path = ?, filesystem_state = 'present', filesystem_missing_count = 0,
                filesystem_checked_at = CURRENT_TIMESTAMP
            WHERE id = ?
        ''', (plan['new_path'], series_id))
        cursor.executemany('''
            UPDATE volumes SET filepath = ?, filesystem_present = 1,
                filesystem_checked_at = CURRENT_TIMESTAMP
            WHERE id = ?
        ''', [(new_path, volume_id) for volume_id, new_path in plan['volume_updates']])
        conn.commit()
        return jsonify({'success': True, 'old_path': plan['old_path'], 'new_path': plan['new_path'],
                        'affected_volumes': len(plan['volume_updates'])})
    except ValueError as exc:
        conn.rollback()
        return jsonify({'success': False, 'error': 'Erreur interne'}), 400
    finally:
        conn.close()


@library_bp.route('/api/series/<int:series_id>')
def get_series_details(series_id):
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        # Récupérer les infos de la série avec les données Bédéthèque (l.id/l.name aliasés
        # car "series" a aussi une colonne "id"/pas de "name": sans alias, l'accès par nom
        # de colonne sur la ligne serait ambigu)
        cursor.execute('''
            SELECT s.id AS id, s.title, s.path, s.total_volumes, s.missing_volumes, s.has_parts,
                   l.id AS library_id, l.name AS library_name,
                   s.is_oneshot,
                   s.ebdz_volumes_count, s.ebdz_missing_volumes, s.ebdz_checked_at, s.ebdz_thread_url,
                   s.ebdz_thread_id, s.ebdz_matched_title, s.ebdz_match_status,
                   s.komga_series_id, s.komga_match_status, s.komga_matched_title, s.komga_url,
                   s.komga_cover_path, s.komga_checked_at, s.local_cover_path, s.local_summary, s.local_genre,
                   s.local_author, s.local_year, s.bedetheque_url,
                   s.bedetheque_cover_path, s.bedetheque_description, s.bedetheque_genre,
                   s.bedetheque_status, s.bedetheque_total_volumes, s.bedetheque_scenaristes,
                   s.bedetheque_dessinateurs, s.bedetheque_editeurs, s.bedetheque_author_links,
                   s.bedetheque_read_also, s.bedetheque_origin,
                   s.bedetheque_year_start, s.bedetheque_year_end,
                   s.manual_summary, s.manual_genre, s.manual_status, s.manual_author,
                   s.manual_year_start, s.manual_year_end, s.manual_complete_override,
                   s.universe_id, u.name AS universe_name,
                   s.bedetheque_complete, s.bedetheque_complete_reason, s.tags, s.to_read_later, s.is_favorite,
                   s.filesystem_state, s.filesystem_checked_at, s.filesystem_missing_count, s.filesystem_verification_error,
                   mm.enabled AS monitor_enabled, mm.auto_download_enabled AS monitor_auto_download
                   FROM series s
                   JOIN libraries l ON s.library_id = l.id
                   LEFT JOIN missing_volume_monitor mm ON mm.series_id = s.id
                   LEFT JOIN universes u ON u.id = s.universe_id
            WHERE s.id = ?
        ''', (series_id,))

        series_row = cursor.fetchone()

        if not series_row:
            conn.close()
            return jsonify({'error': 'Série introuvable'}), 404

        missing_volumes = json.loads(series_row['missing_volumes']) if series_row['missing_volumes'] else []
        ebdz_missing_volumes = json.loads(series_row['ebdz_missing_volumes']) if series_row['ebdz_missing_volumes'] else []

        # État de lecture de chaque tome pour le compte courant (même source que
        # /api/series/<id>/volumes) : sans lui, « Marquer comme lu » revenait toujours.
        read_state = {}
        try:
            from blueprints.komga.user_link import current_progress_source
            progress_sql, progress_params, _, _ = current_progress_source()
            for p in cursor.execute(
                    f'SELECT p.vol_id, p.page, p.pages_count, p.completed FROM {progress_sql} p '
                    'JOIN volumes vv ON vv.id = p.vol_id WHERE vv.series_id = ?',
                    (*progress_params, series_id)).fetchall():
                read_state[p['vol_id']] = p
        except sqlite3.OperationalError:
            pass

        # Récupérer tous les volumes
        from .page_size import ensure_columns as _ensure_page_size_columns
        _ensure_page_size_columns(conn)
        cursor.execute('''
            SELECT id, part_number, part_name, volume_number, filename, filepath, filesystem_present, filesystem_checked_at,
                   author, year, resolution, release_group, file_size, page_count, format, comicinfo, cover_path,
                   komga_book_url, komga_book_id, is_integral, integral_number, is_hs, hs_number, is_episode, episode_number,
                   is_special, special_label, is_bis, bis_suffix, page_width, page_height, contains_volumes
            FROM volumes
            WHERE series_id = ?
            ORDER BY part_number, (volume_number IS NULL), volume_number, COALESCE(is_bis, 0), LOWER(COALESCE(bis_suffix, '')), integral_number, filename
        ''', (series_id,))

        from .upscale_volume import ensure_table as _ensure_upscale_backups
        _ensure_upscale_backups(conn)
        sd_backups = {r[0]: r[1] for r in conn.execute(
            'SELECT b.volume_id, b.model FROM upscale_backups b JOIN volumes v ON v.id = b.volume_id WHERE v.series_id = ?',
            (series_id,)).fetchall()}
        from .upscale_volume import job as _upscale_job, upscaled_map as _upscaled_map
        upscaled = _upscaled_map(conn, series_id)
        from blueprints.auth.roles import current_user_key as _current_user_key
        from .book_requests import volume_request_states as _volume_request_states
        requested = _volume_request_states(conn, series_id, _current_user_key())

        volumes = []
        for vol in cursor.fetchall():
            upscale_state = _upscale_job(vol['id'])
            volumes.append({
                'id': vol['id'],
                'sd_backup': vol['id'] in sd_backups,
                # 'downscale' : l'original gardé est celui d'une réduction (« Restaurer l'original »)
                'backup_kind': ('downscale' if str(sd_backups.get(vol['id']) or '').startswith('downscale:') else 'upscale')
                               if vol['id'] in sd_backups else None,
                'upscaled': upscaled.get(vol['id']),
                # Demande de ce tome par le compte connecté : pending / searching / rejected.
                'requested': requested.get(vol['id']) if not vol['filepath'] else None,
                'upscale_status': upscale_state['status'] if upscale_state else None,
                'upscale_model': upscale_state['model'] if upscale_state else None,
                'part_number': vol['part_number'],
                'part_name': vol['part_name'],
                'volume_number': vol['volume_number'],
                'filename': vol['filename'],
                'filepath': vol['filepath'],
                'filesystem_present': vol['filesystem_present'],
                'filesystem_checked_at': vol['filesystem_checked_at'],
                'contains_volumes': vol['contains_volumes'],
                'author': vol['author'],
                'year': vol['year'],
                'resolution': vol['resolution'],
                'page_width': vol['page_width'] or None,
                'page_height': vol['page_height'] or None,
                'release_group': vol['release_group'],
                'file_size': vol['file_size'],
                'page_count': vol['page_count'],
                'format': vol['format'],
                'comicinfo': json.loads(vol['comicinfo']) if vol['comicinfo'] else {},
                'cover_path': vol['cover_path'],
                'komga_book_url': vol['komga_book_url'],
                'is_integral': bool(vol['is_integral']),
                'integral_number': vol['integral_number'],
                'is_hs': bool(vol['is_hs']),
                'hs_number': vol['hs_number'],
                'is_episode': bool(vol['is_episode']),
                'episode_number': vol['episode_number'],
                'is_special': bool(vol['is_special']),
                'special_label': vol['special_label'],
                'is_bis': bool(vol['is_bis']),
                'bis_suffix': vol['bis_suffix'],
                'komga_book_id': vol['komga_book_id'],
                'komga_read_page': read_state[vol['id']]['page'] if vol['id'] in read_state else None,
                'komga_pages_count': read_state[vol['id']]['pages_count'] if vol['id'] in read_state else None,
                'komga_read_completed': bool(read_state[vol['id']]['completed']) if vol['id'] in read_state else False,
            })

        # ISBN de chaque album, lu dans le catalogue Bédéthèque déjà en cache (aucune requête):
        # sert aux liens « Acheter » de la fiche série.
        cursor.execute('SELECT bedetheque_albums FROM series WHERE id = ?', (series_id,))
        albums_row = cursor.fetchone()
        try:
            albums = json.loads(albums_row[0]) if albums_row and albums_row[0] else []
        except (TypeError, ValueError):
            albums = []
        isbn_by_url = {str(a.get('url') or '').rstrip('/'): a.get('isbn') for a in albums if a.get('isbn')}
        for volume in volumes:
            web = str((volume['comicinfo'] or {}).get('web') or '').rstrip('/')
            volume['isbn'] = isbn_by_url.get(web)
        # Tomes cochés « inclus » dans le fichier d'un autre tome (Éditer ce tome).
        _annotate_contained_volumes(volumes)

        # Les recommandations « À lire aussi » sont mises en cache lors du dernier
        # scraping Bédéthèque, mais l'état « déjà en bibliothèque » se vérifie à chaque
        # affichage car une série peut avoir été ajoutée depuis.
        read_also = []
        try:
            read_also = json.loads(series_row['bedetheque_read_also'] or '[]')
        except (TypeError, ValueError):
            read_also = []
        if isinstance(read_also, list) and read_also:
            read_also = [item for item in read_also if isinstance(item, dict) and item.get('url')]
            urls = [item['url'].rstrip('/') for item in read_also]
            placeholders = ','.join('?' * len(urls))
            owned_rows = cursor.execute(
                f'SELECT id, bedetheque_url FROM series WHERE rtrim(bedetheque_url, \'/\') IN ({placeholders})',
                urls
            ).fetchall()
            owned_by_url = {((row['bedetheque_url'] or '').rstrip('/')): row['id'] for row in owned_rows}
            for item in read_also:
                item['series_id'] = owned_by_url.get(item['url'].rstrip('/'))

        cursor.execute('SELECT id, name FROM universes ORDER BY name COLLATE NOCASE')
        universes = [{'id': row['id'], 'name': row['name']} for row in cursor.fetchall()]
        conn.close()

        from blueprints.auth.roles import is_reader, apply_personal_lists
        personal = apply_personal_lists([{'id': series_row['id']}])[0] if is_reader() else None
        return jsonify({
            'id': series_row['id'],
            'title': series_row['title'],
            'path': series_row['path'],
            'total_volumes': series_row['total_volumes'],
            'missing_volumes': missing_volumes,
            'has_parts': bool(series_row['has_parts']),
            'is_oneshot': bool(series_row['is_oneshot']),
            'manual_complete_override': bool(series_row['manual_complete_override']),
            'tags': json.loads(series_row['tags']) if series_row['tags'] else [],
            'to_read_later': personal['to_read_later'] if personal else bool(series_row['to_read_later']),
            'is_favorite': personal['is_favorite'] if personal else bool(series_row['is_favorite']),
            'bedetheque_complete': series_row['bedetheque_complete'] if series_row['bedetheque_complete'] is None else bool(series_row['bedetheque_complete']),
            'bedetheque_complete_reason': series_row['bedetheque_complete_reason'],
            'filesystem_state': series_row['filesystem_state'],
            'filesystem_checked_at': series_row['filesystem_checked_at'],
            'filesystem_missing_count': series_row['filesystem_missing_count'],
            'filesystem_verification_error': series_row['filesystem_verification_error'],
            'library': {
                'id': series_row['library_id'],
                'name': series_row['library_name']
            },
            'ebdz': {
                'volumes_count': series_row['ebdz_volumes_count'],
                'missing_volumes': ebdz_missing_volumes,
                'checked_at': series_row['ebdz_checked_at'],
                'thread_url': series_row['ebdz_thread_url'],
                'thread_id': series_row['ebdz_thread_id'],
                'matched_title': series_row['ebdz_matched_title'],
                'match_status': series_row['ebdz_match_status']
            },
            'komga': {
                'series_id': series_row['komga_series_id'],
                'match_status': series_row['komga_match_status'],
                'matched_title': series_row['komga_matched_title'],
                'url': series_row['komga_url'],
                'cover_path': series_row['komga_cover_path'],
                'checked_at': series_row['komga_checked_at']
            },
            'local_cover_path': series_row['local_cover_path'],
            'local_summary': series_row['local_summary'],
            'local_genre': series_row['local_genre'],
            'local_author': series_row['local_author'],
            'local_year': series_row['local_year'],
            'bedetheque': {
                'url': series_row['bedetheque_url'],
                'cover_path': series_row['bedetheque_cover_path'],
                'description': series_row['bedetheque_description'],
                'genre': series_row['bedetheque_genre'],
                'status': series_row['bedetheque_status'],
                'total_volumes': series_row['bedetheque_total_volumes'],
                'origin': series_row['bedetheque_origin'],
                'scenaristes': series_row['bedetheque_scenaristes'],
                'dessinateurs': series_row['bedetheque_dessinateurs'],
                'editeurs': series_row['bedetheque_editeurs'],
                # {nom: url fiche auteur} - item #25 improvement.txt, permet à la fiche
                # série de rendre scenaristes/dessinateurs cliquables (voir library.js,
                # buildAuthorAlbumsLink) uniquement pour les noms dont on a bien l'URL.
                'author_links': json.loads(series_row['bedetheque_author_links']) if series_row['bedetheque_author_links'] else {},
                'read_also': read_also,
                'year_start': series_row['bedetheque_year_start'],
                'year_end': series_row['bedetheque_year_end']
            },
            'manual_summary': series_row['manual_summary'],
            'manual_genre': series_row['manual_genre'],
            'manual_status': series_row['manual_status'],
            'manual_author': series_row['manual_author'],
            'manual_year_start': series_row['manual_year_start'],
            'manual_year_end': series_row['manual_year_end'],
            'universe': {
                'id': series_row['universe_id'],
                'name': series_row['universe_name']
            } if series_row['universe_id'] else None,
            'universes': universes,
            'monitored': bool(series_row['monitor_enabled']),
            'auto_download_enabled': bool(series_row['monitor_auto_download']),
            'volumes': volumes
        })

    except Exception as e:
        return jsonify({'error': error_message(e)}), 500


def _catalog_fold(text):
    """Minuscules sans accents : « etoile » trouve « Étoile »."""
    text = unicodedata.normalize('NFKD', str(text or ''))
    return ''.join(c for c in text if not unicodedata.combining(c)).casefold()


_CATALOG_SORTS = ('title', 'added', 'updated')


@library_bp.route('/api/catalog/series', methods=['GET'])
def get_catalog_series():
    """Catalogue léger et paginé des séries qui ont au moins un tome sur le disque, pour
    les clients externes (extension Mihon / Tachiyomi) : /api/library/<id>/series est
    trop lourd et sans pagination.

    Paramètres : q (titre ou auteur, sans tenir compte des accents), sort (title, added =
    séries récemment ajoutées, updated = dernier tome ajouté), page (à partir de 1),
    size (1 à 100), library_id (facultatif)."""
    from blueprints.auth.roles import SERIES_GENRE_SQL, current_restrictions, genre_blocked
    query = _catalog_fold(request.args.get('q', '')).strip()
    sort = request.args.get('sort', 'title')
    if sort not in _CATALOG_SORTS:
        sort = 'title'
    page = max(1, request.args.get('page', 1, type=int) or 1)
    size = min(100, max(1, request.args.get('size', 30, type=int) or 30))
    library_id = request.args.get('library_id', type=int)
    allowed, blocked = current_restrictions()
    try:
        conn = get_db_connection()
        try:
            rows = conn.execute(f'''
                SELECT s.id AS id, s.title AS title, s.library_id AS library_id, s.added_at AS added_at,
                       COALESCE(NULLIF(s.local_cover_path, ''), NULLIF(s.bedetheque_cover_path, ''),
                                NULLIF(s.komga_cover_path, '')) AS cover,
                       COALESCE(NULLIF(s.manual_summary, ''), NULLIF(s.bedetheque_description, ''),
                                NULLIF(s.local_summary, '')) AS summary,
                       {SERIES_GENRE_SQL} AS genre,
                       COALESCE(NULLIF(s.manual_author, ''), NULLIF(s.bedetheque_scenaristes, ''),
                                NULLIF(s.local_author, '')) AS author,
                       NULLIF(s.bedetheque_dessinateurs, '') AS artist,
                       COALESCE(NULLIF(s.manual_status, ''), NULLIF(s.bedetheque_status, '')) AS status,
                       s.is_oneshot AS is_oneshot,
                       v.owned AS owned, v.last_volume AS last_volume
                FROM series s
                JOIN (SELECT series_id, COUNT(*) AS owned, MAX(id) AS last_volume FROM volumes
                      WHERE filepath IS NOT NULL AND filepath != '' GROUP BY series_id) v
                  ON v.series_id = s.id
            ''').fetchall()
        finally:
            conn.close()
    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e)}), 500

    items = []
    for row in rows:
        if library_id is not None and row['library_id'] != library_id:
            continue
        if allowed is not None and row['library_id'] not in allowed:
            continue
        if genre_blocked(row['genre'], blocked):
            continue
        if query and query not in _catalog_fold(row['title']) and query not in _catalog_fold(row['author']):
            continue
        items.append(row)

    if sort == 'added':
        items.sort(key=lambda r: (r['added_at'] or '', r['id']), reverse=True)
    elif sort == 'updated':
        items.sort(key=lambda r: r['last_volume'] or 0, reverse=True)
    else:
        items.sort(key=lambda r: (_catalog_fold(r['title']), r['id']))

    total = len(items)
    chunk = items[(page - 1) * size:page * size]
    return jsonify({
        'success': True, 'page': page, 'size': size, 'total': total,
        'has_more': page * size < total,
        'series': [{
            'id': r['id'], 'title': r['title'], 'library_id': r['library_id'],
            'cover': ('/' + r['cover'].lstrip('/')) if r['cover'] else None,
            'summary': r['summary'], 'genre': r['genre'] or None, 'author': r['author'],
            'artist': r['artist'], 'status': r['status'], 'is_oneshot': bool(r['is_oneshot']),
            'owned_volumes': r['owned'],
        } for r in chunk],
    })


@library_bp.route('/api/series/<int:series_id>/manual-metadata', methods=['PUT'])
def update_series_manual_metadata(series_id):
    """Édite manuellement le titre + les métadonnées de référence d'une série
    (manual_summary/genre/status/author/year_start/year_end - voir
    _add_series_manual_metadata_columns pour pourquoi ce sont des colonnes séparées de
    local_*/bedetheque_*, jamais recalculées par un scan ou une MAJ Bédéthèque).

    Contrairement à un match/MAJ Bédéthèque, ceci ne touche à aucun ComicInfo.xml de
    tome (résumé/genre/statut/auteur/année de série n'ont pas d'équivalent qu'on puisse
    pousser sans risque dans CHAQUE tome - Résumé et Année en particulier sont propres à
    chaque album, les y écraser avec la valeur série corromprait des données correctes -
    décision produit, voir aussi update_volume_manual_metadata pour l'édition par tome).
    Déclenche quand même un rescan Komga en best-effort: la fiche série affichée y a
    changé même si aucun fichier n'a bougé. Body JSON, tous les champs optionnels
    (absent = inchangé, chaîne vide = effacé):
    {title, summary, genre, status, author, year_start, year_end, universe_id}
    (universe_id: null ou omis/absent = inchangé, "" ou null explicite = retire la
    série de son univers, entier = doit référencer un univers existant)"""
    data = request.get_json(silent=True) or {}

    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT id FROM series WHERE id = ?', (series_id,))
        if not cursor.fetchone():
            conn.close()
            return jsonify({'success': False, 'error': 'Série introuvable'}), 404

        updates = []
        params = []

        if 'title' in data:
            title = (data.get('title') or '').strip()
            if not title:
                conn.close()
                return jsonify({'success': False, 'error': 'Le titre ne peut pas être vide'}), 400
            updates.append('title = ?')
            params.append(title)

        field_map = {
            'summary': 'manual_summary', 'genre': 'manual_genre', 'status': 'manual_status',
            'author': 'manual_author', 'year_start': 'manual_year_start', 'year_end': 'manual_year_end',
        }
        for body_key, column in field_map.items():
            if body_key in data:
                value = data.get(body_key)
                if isinstance(value, str):
                    value = value.strip() or None
                updates.append(f'{column} = ?')
                params.append(value)

        if updates:
            params.append(series_id)
            cursor.execute(f"UPDATE series SET {', '.join(updates)} WHERE id = ?", params)
            conn.commit()

        folder_result = None
        if 'universe_id' in data:
            raw_universe_id = data.get('universe_id')
            universe_id = int(raw_universe_id) if raw_universe_id not in (None, '') else None
            try:
                _set_series_universe(conn, series_id, universe_id)
                conn.commit()
                updates.append('universe_id')
            except ValueError as e:
                conn.close()
                return jsonify({'success': False, 'error': error_message(e)}), 400

            # "assigner un univers via _set_series_universe devrait déplacer les
            # fichiers. Pourquoi c'est pas?" - INCOHÉRENCE CORRIGÉE (2026-09-03):
            # _set_series_universe() ne fait QUE poser series.universe_id, jamais de
            # déplacement disque - alors que le matching Bédéthèque
            # (_align_title_and_start_metadata_write, blueprints/bedetheque/routes.py)
            # DÉPLACE bien automatiquement le dossier vers <univers>/<série> à chaque
            # changement d'univers, via le même _rename_series_folder que le bouton
            # "Renommer la série". Deux points d'entrée qui posent universe_id, un
            # seul qui en tirait les conséquences sur le disque - repris ici à
            # l'identique (même fonction, même signature, même best-effort: un
            # renommage échoué ne fait jamais échouer l'assignation d'univers déjà
            # commitée juste au-dessus).
            try:
                from blueprints.library.routes import _fetch_series_for_rename, _rename_series_folder, _log_rename_action
                from blueprints.settings.rename_config_store import load_rename_config
                series_for_rename = _fetch_series_for_rename(cursor, series_id)
                if series_for_rename and series_for_rename['path']:
                    rename_cfg = load_rename_config()
                    folder_result = _rename_series_folder(
                        conn, series_id, series_for_rename['path'], series_for_rename['title'],
                        series_for_rename['library_path'], {}, rename_cfg['series_template'],
                        universe_name=series_for_rename['universe_name']
                    )
                    if folder_result and folder_result.get('success') and folder_result.get('changed'):
                        _log_rename_action(series_id, series_for_rename['title'], [], folder_result, series_for_rename['universe_name'])
                    elif not (folder_result and folder_result.get('success')):
                        current_app.logger.warning(
                            f"Renommage automatique du dossier échoué pour la série #{series_id} "
                            f"après changement d'univers: {folder_result}"
                        )
            except Exception as e:
                current_app.logger.warning(
                    f"Renommage automatique du dossier échoué pour la série #{series_id} "
                    f"après changement d'univers: {e}"
                )

        conn.close()

        if updates:
            from blueprints.komga.client import trigger_scan_async
            trigger_scan_async()

        return jsonify({'success': True})

    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e)}), 500


@library_bp.route('/api/volumes/<int:volume_id>/refresh', methods=['POST'])
def refresh_volume(volume_id):
    """Actualise taille/nombre de pages d'UN tome directement depuis le fichier sur
    disque, sans repasser par un scan complet de la série (scan_single_series) -
    "seuls
    volumes": un fichier corrigé/re-téléchargé après coup peut laisser volumes.file_size
    désynchronisé de la réalité tant qu'aucun scan de la série n'a eu lieu; ce bouton
    corrige ça pour CE seul tome, sans attendre/déclencher un rescan de toute la série."""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT filepath, format FROM volumes WHERE id = ?', (volume_id,))
        volume = cursor.fetchone()

        if not volume:
            conn.close()
            return jsonify({'success': False, 'error': 'Tome introuvable'}), 404

        filepath = volume['filepath']
        if not filepath or not os.path.exists(filepath):
            conn.close()
            return jsonify({'success': False, 'error': 'Fichier introuvable sur le disque'}), 404

        file_size = os.path.getsize(filepath)
        format_type = (volume['format'] or os.path.splitext(filepath)[1].lstrip('.')).lower()

        from .scanner import LibraryScanner
        page_count = LibraryScanner().get_page_count(filepath, format_type)

        cursor.execute('UPDATE volumes SET file_size = ?, page_count = ? WHERE id = ?',
                       (file_size, page_count, volume_id))
        conn.commit()
        conn.close()

        return jsonify({'success': True, 'file_size': file_size, 'page_count': page_count})
    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e)}), 500


@library_bp.route('/api/volumes/<int:volume_id>/download', methods=['GET'])
def download_volume(volume_id):
    """Télécharge le fichier d'UN tome tel quel ("ajoute une option dans la molette pour
    telecharger le fichier pour le volume") - sert le fichier depuis son emplacement réel
    sur disque (jamais un chemin fourni par le client), avec son nom de fichier d'origine
    comme nom de téléchargement."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('SELECT filename, filepath FROM volumes WHERE id = ?', (volume_id,))
    volume = cursor.fetchone()
    conn.close()

    if not volume or not volume['filepath']:
        return jsonify({'success': False, 'error': 'Tome introuvable'}), 404
    if not os.path.exists(volume['filepath']):
        return jsonify({'success': False, 'error': 'Fichier introuvable sur le disque'}), 404

    from flask import send_file
    return send_file(volume['filepath'], as_attachment=True, download_name=volume['filename'])


def _parse_manual_release_date(value):
    """« JJ/MM/AAAA », « MM/AAAA » ou « AAAA » (séparateurs / . - ou espace) -> balises
    ComicInfo Year/Month/Day. Une partie absente est effacée (chaîne vide) pour ne pas
    garder le mois d'une ancienne date. ValueError si la date est invalide."""
    parts = [p for p in re.split(r'[/.\-\s]+', (value or '').strip()) if p]
    if not parts:
        return {'Year': '', 'Month': '', 'Day': ''}
    if len(parts) > 3 or not all(p.isdigit() for p in parts):
        raise ValueError(value)
    if len(parts[0]) == 4:  # AAAA-MM-JJ
        parts = parts[::-1]
    year = int(parts[-1])
    month = int(parts[-2]) if len(parts) >= 2 else None
    day = int(parts[-3]) if len(parts) == 3 else None
    if not 1000 <= year <= 9999 or (month is not None and not 1 <= month <= 12) \
            or (day is not None and not 1 <= day <= 31):
        raise ValueError(value)
    return {'Year': str(year), 'Month': str(month) if month else '', 'Day': str(day) if day else ''}


@library_bp.route('/api/volumes/<int:volume_id>/manual-metadata', methods=['PUT'])
def update_volume_manual_metadata(volume_id):
    """Édite manuellement les métadonnées d'un tome (Title/Summary/Writer/Penciller/
    Colorist/Publisher/Genre/Year) - même mécanisme DB-first que la MAJ Bédéthèque
    (apply_volume_comicinfo: volumes.comicinfo d'abord, puis propagation dans le
    ComicInfo.xml du fichier si le format le permet) mais avec des valeurs saisies à la
    main plutôt que scrapées. Body JSON, tous les champs optionnels (absent = inchangé,
    chaîne vide = champ effacé):
    {title, summary, writer, penciller, colorist, publisher, genre, year,
    resolution, release_group}

    "add a way in editer de modify la qualite et releaser" - resolution/release_group
    sont déjà affichés partout (badges 🖼️/📀, colonnes de la vue liste) mais toujours
    auto-détectés depuis le nom de fichier (voir LibraryScanner._scan_*, qui préserve une
    valeur déjà en base lors d'un nouveau scan - le mécanisme de préservation existait
    déjà, seule la saisie manuelle manquait). Ce sont des colonnes `volumes` brutes, pas
    des balises ComicInfo.xml - mise à jour directe ici plutôt que via
    apply_volume_comicinfo, qui ne connaît que le sous-ensemble de balises XML standard."""
    from blueprints.bedetheque.comicinfo_writer import apply_volume_comicinfo, UnsupportedFormatError

    data = request.get_json(silent=True) or {}

    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT id, series_id, filepath, filename, format, resolution, release_group FROM volumes WHERE id = ?', (volume_id,))
        vol = cursor.fetchone()
        conn.close()

        if not vol:
            return jsonify({'success': False, 'error': 'Volume introuvable'}), 404

        field_map = {
            'title': 'Title', 'summary': 'Summary', 'writer': 'Writer', 'penciller': 'Penciller',
            'colorist': 'Colorist', 'publisher': 'Publisher', 'genre': 'Genre', 'year': 'Year',
        }
        fields = {tag: (data.get(key) or '').strip() for key, tag in field_map.items() if key in data}
        if 'date' in data:
            try:
                fields.update(_parse_manual_release_date(data.get('date')))
            except ValueError:
                return jsonify({'success': False, 'error': 'Date de parution invalide (JJ/MM/AAAA, MM/AAAA ou AAAA)'}), 400

        db_column_map = {'resolution': 'resolution', 'release_group': 'release_group'}
        db_updates = {
            col: ((data.get(key) or '').strip() or None)
            for key, col in db_column_map.items() if key in data
        }

        if not fields and not db_updates:
            return jsonify({'success': False, 'error': 'Aucun champ à mettre à jour'}), 400

        # DB-first (voir apply_volume_comicinfo): volumes.comicinfo est mis à jour avant
        # le fichier, qui n'en est qu'une projection - la DB reste la référence même si
        # le format ne permet pas d'écrire dans le fichier (UnsupportedFormatError)
        new_comicinfo = None
        if fields:
            new_comicinfo = apply_volume_comicinfo(current_app.config['DATABASE'], volume_id, vol['filepath'], vol['format'], fields)

        if db_updates:
            conn = get_db_connection()
            cursor = conn.cursor()
            set_clause = ', '.join(f'{col} = ?' for col in db_updates)
            cursor.execute(f'UPDATE volumes SET {set_clause} WHERE id = ?', [*db_updates.values(), volume_id])
            conn.commit()
            conn.close()

        # Titre, année, qualité, releaser... font partie du nom de fichier standard:
        # « Enregistrer » renomme le tome comme « Renommer ce fichier » (sans effet si le
        # nom est déjà le bon), par ex. après avoir complété des métadonnées manquantes.
        new_filename = None
        if vol['filepath']:
            _rename_single_volume(vol['series_id'], volume_id, 'édition du tome')
            conn = get_db_connection()
            row = conn.execute('SELECT filename FROM volumes WHERE id = ?', (volume_id,)).fetchone()
            conn.close()
            if row and row['filename'] != vol['filename']:
                new_filename = row['filename']

        scanner = LibraryScanner()
        scanner.update_series_stats(vol['series_id'])

        from blueprints.komga.client import trigger_scan_async
        trigger_scan_async()

        return jsonify({'success': True, 'comicinfo': new_comicinfo, 'filename': new_filename, **db_updates})

    except UnsupportedFormatError as e:
        return jsonify({'success': False, 'error': error_message(e)}), 400
    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e)}), 500


@library_bp.route('/api/volumes/<int:volume_id>/move-to-series', methods=['PUT'])
def move_volume_to_series(volume_id):
    """Déplace UN tome vers une autre série existante (target_series_id dans le corps
    JSON) - "can you change edit to be able to move albums to another serie", pour un
    tome mal rattaché (ex: les tomes "Mag" d'une série mère qui appartiennent en réalité
    à sa version Magazine, une série Bédéthèque séparée). Analogue à merge_series
    ci-dessus mais pour un seul tome plutôt que toute une série: même vérification de
    conflit de nom/identité côté cible, même repli "un placeholder cible cède la place",
    mais la série source elle-même n'est jamais supprimée (elle peut garder d'autres
    tomes). Restreint à la même bibliothèque que merge_series, pour la même raison:
    resolve_within vérifie chaque chemin contre le library_path de SA série, un
    déplacement inter-bibliothèques mélangerait deux racines différentes."""
    from blueprints.library.action_history import log_action

    data = request.get_json() or {}
    target_series_id = data.get('target_series_id')
    if not target_series_id:
        return jsonify({'success': False, 'error': 'target_series_id requis'}), 400
    target_series_id = int(target_series_id)
    target_volume = data.get('target_volume')

    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT id, series_id, filename, filepath, volume_number, is_integral, integral_number,
                   is_hs, hs_number, is_episode, episode_number, is_special, special_label
            FROM volumes WHERE id = ?
        ''', (volume_id,))
        vol = cursor.fetchone()
        if not vol:
            conn.close()
            return jsonify({'success': False, 'error': 'Volume introuvable'}), 404
        retarget = None
        if isinstance(target_volume, dict):
            # « Déplacer un album vers une autre série »: l'album prend la place d'un tome
            # précis de la série cible (numéro, intégrale, hors-série ou épisode), pas
            # forcément son propre numéro. Même forme que volume_override à l'import.
            def _num(key):
                value = target_volume.get(key)
                try:
                    return int(value) if value not in (None, '') else None
                except (TypeError, ValueError):
                    return None
            retarget = {
                'volume_number': _num('volume_number'),
                'is_integral': int(bool(target_volume.get('is_integral'))), 'integral_number': _num('integral_number'),
                'is_hs': int(bool(target_volume.get('is_hs'))), 'hs_number': _num('hs_number'),
                'is_episode': int(bool(target_volume.get('is_episode'))), 'episode_number': _num('episode_number'),
                'is_special': 0, 'special_label': None,
            }
            vol = {**dict(vol), **retarget}

        source_series_id = vol['series_id']
        if target_series_id == source_series_id:
            conn.close()
            return jsonify({'success': False, 'error': 'La série cible doit être différente de la série actuelle'}), 400

        cursor.execute('''
            SELECT s.id, s.title, s.path, s.library_id, l.path AS library_path
            FROM series s JOIN libraries l ON s.library_id = l.id
            WHERE s.id IN (?, ?)
        ''', (source_series_id, target_series_id))
        rows = {row['id']: row for row in cursor.fetchall()}
        source = rows.get(source_series_id)
        target = rows.get(target_series_id)

        if not source or not target:
            conn.close()
            return jsonify({'success': False, 'error': 'Série source ou cible introuvable'}), 404
        if target['library_id'] != source['library_id']:
            conn.close()
            return jsonify({'success': False, 'error': 'La série cible doit être dans la même bibliothèque'}), 400

        try:
            target_dir = resolve_within(target['path'] or os.path.join(target['library_path'], target['title']),
                                        target['library_path'])
        except UnsafePathError as e:
            conn.close()
            return jsonify({'success': False, 'error': error_message(e, 'Chemin de série invalide')}), 400

        # Même repli que merge_series: une série ajoutée depuis Bédéthèque sans aucun
        # tome possédé n'a pas encore de dossier physique.
        if not os.path.isdir(target_dir):
            try:
                os.makedirs(target_dir, exist_ok=True)
            except OSError as e:
                conn.close()
                return jsonify({'success': False, 'error': error_message(e, 'Impossible de créer le dossier de la série cible')}), 500

        if vol['filepath'] and os.path.exists(os.path.join(target_dir, vol['filename'])):
            conn.close()
            return jsonify({'success': False, 'error': f"Un fichier du même nom existe déjà dans la série cible: {vol['filename']}"}), 409

        key = _volume_row_identity(dict(vol))
        target_match = None
        if key is not None:
            cursor.execute('''
                SELECT id, filepath FROM volumes
                WHERE series_id = ? AND (
                    (? = 'ep' AND is_episode = 1 AND episode_number IS ?) OR
                    (? = 'vol' AND volume_number IS ?) OR
                    (? = 'int' AND is_integral = 1 AND integral_number IS ?) OR
                    (? = 'hs' AND is_hs = 1 AND hs_number IS ?)
                )
            ''', (target_series_id, key[0], key[1], key[0], key[1], key[0], key[1], key[0], key[1]))
            target_match = cursor.fetchone()
            if target_match and target_match['filepath']:
                conn.close()
                return jsonify({'success': False, 'error': 'Ce tome existe déjà (fichier réel) dans la série cible'}), 409

        if vol['filepath']:
            if target_match:
                # Placeholder cible pour ce même tome: cède la place plutôt que de créer
                # un doublon (même logique que merge_series).
                cursor.execute('DELETE FROM volumes WHERE id = ?', (target_match['id'],))
            new_path = os.path.join(target_dir, vol['filename'])
            shutil.move(vol['filepath'], new_path)
            cursor.execute('UPDATE volumes SET series_id = ?, filepath = ? WHERE id = ?',
                           (target_series_id, new_path, volume_id))
            if retarget:
                cursor.execute('''
                    UPDATE volumes SET volume_number = ?, is_integral = ?, integral_number = ?,
                                       is_hs = ?, hs_number = ?, is_episode = ?, episode_number = ?,
                                       is_special = ?, special_label = ?
                    WHERE id = ?
                ''', (retarget['volume_number'], retarget['is_integral'], retarget['integral_number'],
                      retarget['is_hs'], retarget['hs_number'], retarget['is_episode'],
                      retarget['episode_number'], retarget['is_special'], retarget['special_label'], volume_id))
        elif target_match:
            # Placeholder source pour un tome déjà représenté côté cible - rien à
            # apporter en plus, retiré plutôt que dupliqué.
            cursor.execute('DELETE FROM volumes WHERE id = ?', (volume_id,))
        else:
            cursor.execute('UPDATE volumes SET series_id = ? WHERE id = ?', (target_series_id, volume_id))

        cursor.execute('''
            UPDATE series SET is_oneshot = 0
            WHERE id = ? AND (SELECT COUNT(*) FROM volumes WHERE series_id = ?) > 1
        ''', (target_series_id, target_series_id))
        conn.commit()
        conn.close()

        scanner = LibraryScanner()
        scanner.update_series_stats(source_series_id)
        scanner.update_series_stats(target_series_id)

        if retarget and vol['filepath']:
            _realign_volume_after_renumber(volume_id, target_series_id, new_path, None, 'déplacement de tome')

        from blueprints.komga.client import trigger_scan_async
        trigger_scan_async()

        vol_label = _volume_identity_label({
            'is_episode': vol['is_episode'], 'episode_number': vol['episode_number'],
            'volume_number': vol['volume_number'],
            'is_integral': vol['is_integral'], 'integral_number': vol['integral_number'],
            'is_hs': vol['is_hs'], 'hs_number': vol['hs_number'],
        })
        log_action('move_volume', target_series_id, target['title'],
                    f"{vol_label} déplacé depuis « {source['title']} »")

        return jsonify({'success': True, 'target_series_id': target_series_id, 'target_title': target['title'],
                        'source_series_id': source_series_id})

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': error_message(e)}), 500


def _volume_identity_label(fields):
    """Libellé court (Tome N / Intégrale N / Hors-série N / Épisode N) d'un dict de champs
    d'identité (mêmes clés que _volume_row_identity) - utilisé pour le journal d'actions
    de renumber_volume."""
    if fields.get('is_episode'):
        return f"Épisode {fields['episode_number']}" if fields.get('episode_number') is not None else 'Épisode'
    if fields.get('volume_number') is not None:
        if fields.get('is_bis') and fields.get('bis_suffix'):
            return f"Tome {fields['volume_number']} {fields['bis_suffix']}"
        return f"Tome {fields['volume_number']}"
    if fields.get('is_integral'):
        return f"Intégrale {fields['integral_number']}" if fields.get('integral_number') is not None else 'Intégrale'
    if fields.get('is_hs'):
        return f"Hors-série {fields['hs_number']}" if fields.get('hs_number') is not None else 'Hors-série'
    return 'Édition unique'


def _volume_row_identity(row):
    """Identité d'un tome (même 4 clés que merge_series/_find_existing_volume_for_import/
    match_bedetheque_volume - voir CLAUDE.md): l'épisode est vérifié en premier et jamais
    croisé avec volume_number (un tome et un épisode peuvent partager le même numéro,
    voir _sync_bedetheque_placeholder_volumes)."""
    if row.get('is_episode'):
        return ('ep', row.get('episode_number'))
    if row.get('volume_number') is not None:
        # « 13 » et « 13 Bis » sont deux tomes distincts.
        bis = (row.get('bis_suffix') or '').strip().lower() if row.get('is_bis') else ''
        return ('vol', row.get('volume_number'), bis) if bis else ('vol', row.get('volume_number'))
    if row.get('is_integral'):
        return ('int', row.get('integral_number'))
    if row.get('is_hs'):
        return ('hs', row.get('hs_number'))
    return None


def _realign_volume_after_renumber(volume_id, series_id, filepath, file_format, caller):
    """Aligne le fichier d'un tome dont le numéro/type vient de changer sur le VRAI album
    Bédéthèque correspondant (ComicInfo, couverture), puis le renomme au format standard.
    Best-effort: un échec ici ne remet pas en cause le changement déjà enregistré."""
    if file_format is None:
        conn0 = get_db_connection()
        row0 = conn0.execute('SELECT format FROM volumes WHERE id = ?', (volume_id,)).fetchone()
        conn0.close()
        file_format = row0['format'] if row0 else None
    try:
        conn3 = get_db_connection()
        cursor3 = conn3.cursor()
        cursor3.execute('''
            SELECT v.*, s.title AS series_title, s.bedetheque_url
            FROM volumes v JOIN series s ON v.series_id = s.id
            WHERE v.id = ?
        ''', (volume_id,))
        vol_for_bd = cursor3.fetchone()
        from blueprints.bedetheque.routes import _resolve_volume_bedetheque_fields, _refresh_volume_cover
        fields, _bd_error, bd_volume = _resolve_volume_bedetheque_fields(cursor3, vol_for_bd)
        conn3.close()
        if fields:
            from blueprints.bedetheque.comicinfo_writer import apply_volume_comicinfo, UnsupportedFormatError
            try:
                apply_volume_comicinfo(current_app.config['DATABASE'], volume_id, filepath, file_format, fields)
            except UnsupportedFormatError:
                pass
        _refresh_volume_cover(volume_id, bd_volume)
    except Exception as e:
        print(f"MAJ ComicInfo après {caller} #{volume_id} échouée (non bloquant): {e}")

    # Renomme CE fichier au format standard configuré: le template de renommage utilise
    # le Titre officiel fraîchement aligné ci-dessus.
    _rename_single_volume(series_id, volume_id, caller)


def _rename_single_volume(series_id, volume_id, caller):
    """Renomme UN tome au format standard configuré - même mécanisme que "Renommer ce
    fichier" (execute_rename, volume_id) mais appelé directement. Non bloquant."""
    try:
        conn4 = get_db_connection()
        cursor4 = conn4.cursor()
        series_for_rename = _fetch_series_for_rename(cursor4, series_id)
        if series_for_rename:
            from blueprints.settings.rename_config_store import load_rename_config
            from rename_handler import FileRenamer
            rename_cfg = load_rename_config()
            volumes_for_rename = _fetch_volumes_for_rename(cursor4, series_id, volume_id)
            if volumes_for_rename:
                file_plan = FileRenamer.build_rename_plan(
                    series_for_rename['title'], volumes_for_rename, bool(series_for_rename['is_oneshot']),
                    rename_cfg['volume_template'], series_for_rename['universe_name'],
                    rename_cfg['oneshot_template']
                )
                file_results = FileRenamer.execute_rename_plan(series_for_rename['path'], file_plan)
                for r in file_results:
                    if r.get('success') and not r.get('skipped'):
                        new_path = os.path.join(series_for_rename['path'], r['new_name'])
                        cursor4.execute('UPDATE volumes SET filename = ?, filepath = ? WHERE id = ?',
                                        (r['new_name'], new_path, r['volume_id']))
                conn4.commit()
                _log_rename_action(series_id, series_for_rename['title'], file_results, None)
        conn4.close()
    except Exception as e:
        print(f"Renommage après {caller} #{volume_id} échoué (non bloquant): {e}")


@library_bp.route('/api/volumes/<int:volume_id>/contains', methods=['PUT'])
def set_volume_contains(volume_id):
    """Choisit les autres tomes contenus dans le fichier de ce tome (ex. un fichier
    Tome 1 qui regroupe les tomes 1, 2 et 3). Ces tomes comptent ensuite comme possédés
    (tomes manquants, complétude, surveillance, Nouveautés). Liste vide = aucun."""
    data = request.get_json(silent=True) or {}
    raw_numbers = data.get('numbers')
    if not isinstance(raw_numbers, list) or len(raw_numbers) > 500:
        return jsonify({'success': False, 'error': 'Liste de tomes invalide'}), 400
    try:
        numbers = sorted({int(n) for n in raw_numbers})
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Numéro de tome invalide'}), 400

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute('''
            SELECT v.series_id, v.volume_number, v.filepath, s.title
            FROM volumes v JOIN series s ON s.id = v.series_id
            WHERE v.id = ?
        ''', (volume_id,))
        row = cursor.fetchone()
        if not row:
            return jsonify({'success': False, 'error': 'Tome introuvable'}), 404
        series_id, own_number, filepath, series_title = row[0], row[1], row[2], row[3]
        if not (filepath or '').strip():
            return jsonify({'success': False, 'error': 'Ce tome n\'a pas de fichier'}), 400
        numbers = [n for n in numbers if n != own_number]
        cursor.execute('UPDATE volumes SET contains_volumes = ? WHERE id = ?',
                       (json.dumps(numbers) if numbers else None, volume_id))
        conn.commit()
    finally:
        conn.close()

    from blueprints.library.scanner import LibraryScanner
    LibraryScanner().update_series_stats(series_id)

    from blueprints.library.action_history import log_action
    own_label = f"Tome {own_number}" if own_number is not None else 'Ce fichier'
    detail = (f"{own_label} contient aussi les tomes {', '.join(str(n) for n in numbers)}"
              if numbers else f"{own_label} ne contient plus d'autres tomes")
    log_action('set_volume_contains', series_id, series_title, detail)
    return jsonify({'success': True, 'numbers': numbers})


@library_bp.route('/api/volumes/<int:volume_id>/renumber', methods=['PUT'])
def renumber_volume(volume_id):
    ""
    data = request.get_json(silent=True) or {}
    new_type = data.get('type')
    if new_type not in ('volume', 'integral', 'hs', 'episode'):
        return jsonify({'success': False, 'error': 'Type de tome invalide'}), 400

    raw_number = data.get('number')
    try:
        new_number = int(raw_number) if raw_number not in (None, '') else None
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Numéro invalide'}), 400
    # Suffixe « Bis » (ou TL, CC…) : un tome N Bis garde le numéro N, seul le suffixe
    # le distingue du tome N (voir is_bis/bis_suffix, scraper Bédéthèque).
    bis_suffix = str(data.get('bis_suffix') or '').strip()[:20] or None
    if bis_suffix and (new_type != 'volume' or new_number is None):
        return jsonify({'success': False, 'error': 'Un suffixe (Bis…) demande un tome numéroté'}), 400

    # is_special/special_label font partie du même jeu de champs mutuellement exclusifs
    # que is_integral/is_hs/is_episode (voir CLAUDE.md "is_special") mais n'étaient pas
    # réinitialisés ici: un tome d'abord classé "Spécial" (matché contre la MAUVAISE série
    # Bédéthèque, sans numéro) puis corrigé manuellement en tome numéroté normal restait
    # affiché "Spécial" indéfiniment - "MAJ métadonnées" n'y changeait rien non plus,
    # apply_volume_comicinfo (bedetheque/routes.py) n'écrit que le ComicInfo.xml, jamais
    # ces colonnes structurelles utilisées par le frontend pour le regroupement d'affichage.
    new_fields = {
        'volume_number': None, 'is_integral': 0, 'integral_number': None,
        'is_hs': 0, 'hs_number': None, 'is_episode': 0, 'episode_number': None,
        'is_special': 0, 'special_label': None, 'is_bis': 0, 'bis_suffix': None,
    }
    if new_type == 'volume':
        new_fields['volume_number'] = new_number
        if bis_suffix:
            new_fields['is_bis'] = 1
            new_fields['bis_suffix'] = bis_suffix
    elif new_type == 'integral':
        new_fields['is_integral'] = 1
        new_fields['integral_number'] = new_number
    elif new_type == 'hs':
        new_fields['is_hs'] = 1
        new_fields['hs_number'] = new_number
    else:  # episode
        new_fields['is_episode'] = 1
        new_fields['episode_number'] = new_number

    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute('SELECT * FROM volumes WHERE id = ?', (volume_id,))
        vol = cursor.fetchone()
        if not vol:
            return jsonify({'success': False, 'error': 'Tome introuvable'}), 404
        series_id = vol['series_id']

        if (vol['volume_number'] == new_fields['volume_number']
                and vol['is_integral'] == new_fields['is_integral']
                and vol['integral_number'] == new_fields['integral_number']
                and vol['is_hs'] == new_fields['is_hs']
                and vol['hs_number'] == new_fields['hs_number']
                and vol['is_episode'] == new_fields['is_episode']
                and vol['episode_number'] == new_fields['episode_number']
                and bool(vol['is_special']) == bool(new_fields['is_special'])
                and vol['special_label'] == new_fields['special_label']
                and bool(vol['is_bis']) == bool(new_fields['is_bis'])
                and (vol['bis_suffix'] or None) == new_fields['bis_suffix']):
            return jsonify({'success': False, 'error': 'Ce tome a déjà ce numéro'}), 400

        # Un placeholder (filepath NULL) qui porte déjà ce numéro cède silencieusement la
        # place - rien à perdre. Un tome RÉEL, en revanche, n'est jamais touché: voir le
        # docstring pour la raison (corriger une chaîne de tomes mal numérotés sans
        # perdre l'un des deux avant d'avoir pu le corriger à son tour) - son nom est
        # juste renvoyé en avertissement (`duplicate_filename`).
        target_identity = _volume_row_identity(new_fields)
        duplicate_filename = None
        if target_identity is not None:
            cursor.execute('SELECT * FROM volumes WHERE series_id = ? AND id != ?', (series_id, volume_id))
            for row in cursor.fetchall():
                if _volume_row_identity(dict(row)) == target_identity:
                    other = dict(row)
                    if other['filepath']:
                        duplicate_filename = other['filename']
                    else:
                        cursor.execute('DELETE FROM volumes WHERE id = ?', (other['id'],))
                    break

        cursor.execute('''
            UPDATE volumes SET volume_number = ?, is_integral = ?, integral_number = ?,
                                is_hs = ?, hs_number = ?, is_episode = ?, episode_number = ?,
                                is_special = ?, special_label = ?, is_bis = ?, bis_suffix = ?
            WHERE id = ?
        ''', (new_fields['volume_number'], new_fields['is_integral'], new_fields['integral_number'],
              new_fields['is_hs'], new_fields['hs_number'], new_fields['is_episode'], new_fields['episode_number'],
              new_fields['is_special'], new_fields['special_label'], new_fields['is_bis'], new_fields['bis_suffix'],
              volume_id))
        conn.commit()
    finally:
        conn.close()

    scanner = LibraryScanner()
    scanner.update_series_stats(series_id)

    # "quand je change de volume ca reprend pas les metadatas du nouvel album ni renommé
    # au bon titre (officiel de bedetheque)" - le nouveau numéro/type DOIT refléter le
    # VRAI album Bédéthèque désormais associé à ce tome: Titre/Résumé/Auteurs/Année/Web
    # réalignés dessus, puis le fichier renommé en conséquence. Une PREMIÈRE version avait
    # retiré cette étape après un cas de corruption (un fichier "Musiques" renuméroté vers
    # un 17 déjà utilisé par un AUTRE tome réel avait hérité du titre "Chasse & Pêche") -
    # mais la vraie cause était que l'utilisateur choisissait alors un numéro à l'aveugle
    # (titre local, potentiellement faux, affiché dans le dropdown). Le dropdown affiche
    # maintenant le VRAI nom Bédéthèque de chaque tome (voir get_series_volumes,
    # bedetheque_title) - une fois le bon numéro choisi en connaissance de cause, aligner
    # ComicInfo+nom de fichier dessus est exactement le comportement voulu. Best-effort:
    # une série non matchée sur Bédéthèque, ou le nouvel album introuvable pour cette
    # identité (_resolve_volume_bedetheque_fields ne devine/matche jamais tout seul, voir
    # CLAUDE.md), ne remet pas en cause le changement de type/numéro lui-même (déjà
    # committé ci-dessus).
    if vol['filepath']:
        _realign_volume_after_renumber(volume_id, series_id, vol['filepath'], vol['format'], 'renumber_volume')

    from blueprints.komga.client import trigger_scan_async
    trigger_scan_async()

    from blueprints.library.action_history import log_action
    conn2 = get_db_connection()
    srow2 = conn2.execute('SELECT title FROM series WHERE id = ?', (series_id,)).fetchone()
    conn2.close()
    series_title = srow2['title'] if srow2 else f'Série #{series_id}'
    detail = f"{vol['filename'] or f'Tome #{volume_id}'} → {_volume_identity_label(new_fields)}"
    if duplicate_filename:
        detail += f" (numéro déjà utilisé par {duplicate_filename} - à corriger manuellement)"
    log_action('renumber_volume', series_id, series_title, detail)

    return jsonify({'success': True, 'duplicate_filename': duplicate_filename})


@library_bp.route('/api/volumes/<int:volume_id>', methods=['DELETE'])
def delete_volume(volume_id):
    """Retire un tome possédé: supprime son fichier du disque, mais PAS sa fiche - elle
    est réduite à l'état "placeholder" (comme un tome ajouté depuis Bédéthèque et jamais
    téléchargé, voir add_series_from_bedetheque) plutôt que retirée, pour qu'il reste
    suivi comme manquant (recherche/monitoring) au lieu de disparaître purement et
    simplement de la série - "quand je delete un volume ca retire le fichier... pas
    retiré la fiche du volume. tu peux retirer la fiche du volume quand je ne le possède
    pas": un tome déjà "placeholder" (filepath NULL, rien à supprimer sur disque), lui,
    n'a plus de raison d'être gardé et voit sa fiche réellement retirée de la base.
    Recalcule les stats de la série ensuite (total_volumes/missing_volumes) et déclenche
    un rescan Komga, comme toute action qui modifie le contenu d'une série."""
    from blueprints.library.action_history import log_action

    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT v.filename, v.filepath, v.series_id, s.title AS series_title, s.path AS series_path,
                   l.path AS library_path
            FROM volumes v
            JOIN series s ON v.series_id = s.id
            JOIN libraries l ON s.library_id = l.id
            WHERE v.id = ?
        ''', (volume_id,))
        vol = cursor.fetchone()
        conn.close()

        if not vol:
            return jsonify({'success': False, 'error': 'Tome introuvable'}), 404

        series_id = vol['series_id']
        series_title = vol['series_title']
        was_placeholder = not vol['filepath']

        if vol['filepath']:
            try:
                safe_path = resolve_within(vol['filepath'], vol['library_path'])
            except UnsafePathError as e:
                log_action('delete_volume', series_id, series_title, vol['filename'] or f'#{volume_id}',
                           success=False, error=str(e))
                return jsonify({'success': False, 'error': error_message(e, 'Chemin de fichier invalide')}), 400
            if os.path.isfile(safe_path):
                os.remove(safe_path)

        conn = get_db_connection()
        if was_placeholder:
            # Rien d'autre à retirer qu'une fiche déjà vide - la garder ne servirait à rien
            conn.execute('DELETE FROM volumes WHERE id = ?', (volume_id,))
        else:
            # Redevient un placeholder: seuls les champs propres AU FICHIER supprimé sont
            # effacés (comicinfo/cover_path/author/year gardés - métadonnées Bédéthèque ou
            # descriptives, toujours valables pour ce tome même sans fichier). L'identité
            # du tome (volume_number/is_integral/.../hs_number) ne change pas.
            conn.execute('''
                UPDATE volumes SET
                    filename = NULL, filepath = NULL, format = NULL, file_size = NULL,
                    page_count = NULL, resolution = NULL, part_number = NULL, part_name = NULL,
                    komga_book_id = NULL, komga_book_url = NULL,
                    validated_size = NULL, validation_valid = NULL, validation_error = NULL
                WHERE id = ?
            ''', (volume_id,))
        conn.commit()
        conn.close()

        scanner = LibraryScanner()
        scanner.update_series_stats(series_id)

        log_action('delete_volume', series_id, series_title, vol['filename'] or f'Tome #{volume_id} (placeholder)')

        from blueprints.komga.client import trigger_scan_async
        trigger_scan_async()

        return jsonify({'success': True, 'series_id': series_id})

    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e)}), 500


@library_bp.route('/api/series/<int:series_id>/toggle-oneshot', methods=['POST'])
def toggle_series_oneshot(series_id):
    """Bascule le statut one-shot d'une série"""
    try:
        conn = sqlite3.connect(current_app.config['DATABASE'])
        cursor = conn.cursor()

        # Récupérer le statut actuel
        cursor.execute('SELECT is_oneshot FROM series WHERE id = ?', (series_id,))
        result = cursor.fetchone()
        
        if not result:
            conn.close()
            return jsonify({'error': 'Série introuvable'}), 404

        current_oneshot = result[0] or 0
        new_oneshot = 1 - current_oneshot  # Basculer entre 0 et 1

        # Bascule manuelle: update_series_stats (scanner.py) préserve désormais TOUJOURS
        # la valeur actuelle de is_oneshot tant que Bédéthèque ne dit pas explicitement
        # le contraire (voir son commentaire "one-shot is only decided by bedetheque
        # metadata") - un choix fait ici n'est donc jamais remis en cause silencieusement
        # par un scan ultérieur, sans besoin d'un flag séparé pour le protéger.
        if new_oneshot == 1:
            cursor.execute(
                'UPDATE series SET is_oneshot = ?, missing_volumes = ? WHERE id = ?',
                (new_oneshot, None, series_id)
            )
            # Vider aussi les numéros de volume pour les volumes existants
            cursor.execute('UPDATE volumes SET volume_number = NULL WHERE series_id = ?', (series_id,))
        else:
            # Si on démarque le one-shot, juste mettre à jour le statut
            cursor.execute('UPDATE series SET is_oneshot = ? WHERE id = ?', (new_oneshot, series_id))
        
        conn.commit()
        conn.close()

        return jsonify({
            'success': True,
            'is_oneshot': bool(new_oneshot),
            'message': 'One-shot marqué' if new_oneshot else 'One-shot démarqué'
        })

    except Exception as e:
        return jsonify({'error': error_message(e)}), 500


@library_bp.route('/api/series/<int:series_id>/toggle-complete-override', methods=['POST'])
def toggle_series_complete_override(series_id):
    ""
    try:
        conn = sqlite3.connect(current_app.config['DATABASE'])
        cursor = conn.cursor()

        cursor.execute('SELECT manual_complete_override FROM series WHERE id = ?', (series_id,))
        result = cursor.fetchone()
        if not result:
            conn.close()
            return jsonify({'error': 'Série introuvable'}), 404

        new_value = 1 - (result[0] or 0)
        cursor.execute('UPDATE series SET manual_complete_override = ? WHERE id = ?', (new_value, series_id))
        conn.commit()
        conn.close()

        return jsonify({
            'success': True,
            'manual_complete_override': bool(new_value),
            'message': 'Série déclarée complète' if new_value else 'Déclaration manuelle retirée'
        })

    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e)}), 500


@library_bp.route('/api/library/<int:library_id>/stats')
def get_library_stats_route(library_id):
    """Récupère les statistiques détaillées d'une bibliothèque"""
    try:
        conn = sqlite3.connect(current_app.config['DATABASE'])
        cursor = conn.cursor()

        # Nombre total de séries
        cursor.execute('''
            SELECT COUNT(*) FROM series WHERE library_id = ?
        ''', (library_id,))
        total_series = cursor.fetchone()[0]

        # Nombre total de volumes
        cursor.execute('''
            SELECT COUNT(*) 
            FROM volumes v
            JOIN series s ON v.series_id = s.id
            WHERE s.library_id = ?
        ''', (library_id,))
        total_volumes = cursor.fetchone()[0]

        # Taille totale
        cursor.execute('''
            SELECT COALESCE(SUM(v.file_size), 0)
            FROM volumes v
            JOIN series s ON v.series_id = s.id
            WHERE s.library_id = ?
        ''', (library_id,))
        total_size = cursor.fetchone()[0]

        # Moyenne de pages
        cursor.execute('''
            SELECT COALESCE(AVG(v.page_count), 0)
            FROM volumes v
            JOIN series s ON v.series_id = s.id
            WHERE s.library_id = ? AND v.page_count > 0
        ''', (library_id,))
        avg_pages = int(cursor.fetchone()[0])

        conn.close()

        return jsonify({
            'total_series': total_series,
            'total_volumes': total_volumes,
            'total_size': total_size,
            'avg_pages': avg_pages
        })

    except Exception as e:
        return jsonify({'error': error_message(e)}), 500


@library_bp.route('/api/library/<int:library_id>/last-updated')
def get_library_last_updated(library_id):
    """Marqueur léger de fraîcheur pour le sondage périodique côté frontend (voir
    pollLibraryFreshness, library.js) - "eviter d'avoir à le charger tout le temps [...]
    ca fera du polling pour rien": une requête bon marché (agrégats MAX/COUNT/SUM, pas de
    lecture ligne par ligne ni de jointure sur ComicInfo) plutôt que le fetch complet de
    la liste des séries, qui ne se redéclenche côté client que si CE marqueur a changé
    depuis le dernier sondage.

    Combine tous les horodatages "quelque chose a changé" déjà connus par série (scan,
    Bédéthèque, EBDZ, Komga) plutôt qu'une seule colonne updated_at - aucune n'existe qui
    couvre tous les cas de mise à jour dans cette base. Complété par series_count/
    volumes_count en filet de sécurité pour un ajout/suppression qui ne toucherait aucun
    de ces horodatages.

    Note: une édition manuelle pure (manual_summary/manual_genre/...) ne touche
    actuellement aucune de ces colonnes et ne fera donc pas bouger ce marqueur - lacune
    connue, pas corrigée ici (hors sujet de cette demande, qui portait sur les cas
    déclenchés par import/scan/backfill)."""
    try:
        conn = sqlite3.connect(current_app.config['DATABASE'])
        cursor = conn.cursor()
        cursor.execute('''
            SELECT MAX(last_scanned), MAX(bedetheque_updated_at), MAX(komga_checked_at),
                   MAX(ebdz_checked_at), COUNT(*), COALESCE(SUM(total_volumes), 0)
            FROM series WHERE library_id = ?
        ''', (library_id,))
        row = cursor.fetchone()
        conn.close()

        timestamps = [t for t in row[:4] if t]
        return jsonify({
            'marker': max(timestamps) if timestamps else None,
            'series_count': row[4],
            'volumes_count': row[5],
        })
    except Exception as e:
        return jsonify({'error': error_message(e)}), 500


@library_bp.route('/api/libraries/<int:library_id>')
def get_library_info(library_id):
    """Récupère les informations d'une bibliothèque spécifique"""
    try:
        conn = sqlite3.connect(current_app.config['DATABASE'])
        cursor = conn.cursor()

        cursor.execute('''
            SELECT id, name, path, description, created_at, last_scanned
            FROM libraries
            WHERE id = ?
        ''', (library_id,))
        
        result = cursor.fetchone()
        conn.close()

        if not result:
            return jsonify({'error': 'Bibliothèque introuvable'}), 404

        return jsonify({
            'id': result[0],
            'name': result[1],
            'path': result[2],
            'description': result[3],
            'created_at': result[4],
            'last_scanned': result[5]
        })

    except Exception as e:
        return jsonify({'error': error_message(e)}), 500
    
@library_bp.route('/api/series/<int:series_id>/download', methods=['GET'])
def download_series(series_id):
    """Télécharge tous les tomes possédés d'une série en une seule archive zip
    ("telecharger toute la serie" depuis la molette ⚙️ Actions de la fiche série) - un
    one-shot n'a qu'un seul fichier: préférer /api/volumes/<id>/download dans ce cas
    (voir buildSeriesToolbar côté library.js) plutôt que de zipper un seul fichier pour
    rien, cette route reste néanmoins utilisable telle quelle même sur un one-shot.

    Les fichiers sont stockés sans recompression (ZIP_STORED): un cbz/cbr est déjà une
    archive compressée, les re-compresser coûterait du temps CPU pour un gain de taille
    négligeable. Zippé dans un fichier temporaire (une série peut peser plusieurs Go,
    hors de question de tout garder en mémoire) nettoyé après l'envoi de la réponse."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('SELECT title FROM series WHERE id = ?', (series_id,))
    series = cursor.fetchone()
    if not series:
        conn.close()
        return jsonify({'success': False, 'error': 'Série introuvable'}), 404

    cursor.execute('SELECT filename, filepath FROM volumes WHERE series_id = ? AND filepath IS NOT NULL', (series_id,))
    volumes = [dict(row) for row in cursor.fetchall()]
    conn.close()

    volumes = [v for v in volumes if os.path.exists(v['filepath'])]
    if not volumes:
        return jsonify({'success': False, 'error': 'Aucun fichier à télécharger pour cette série'}), 404

    import tempfile
    from flask import send_file, after_this_request
    from blueprints.bedetheque.routes import _bedetheque_title_to_folder_name

    tmp_fd, tmp_path = tempfile.mkstemp(prefix='.series_dl_', suffix='.zip')
    os.close(tmp_fd)
    try:
        with zipfile.ZipFile(tmp_path, 'w', compression=zipfile.ZIP_STORED) as zf:
            for v in volumes:
                zf.write(v['filepath'], arcname=v['filename'])
    except Exception:
        os.remove(tmp_path)
        raise

    @after_this_request
    def _cleanup(response):
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        return response

    zip_name = f"{_bedetheque_title_to_folder_name(series['title'])}.zip"
    return send_file(tmp_path, as_attachment=True, download_name=zip_name)


@library_bp.route('/api/volumes/download-zip', methods=['POST'])
def download_volumes_zip():
    """Télécharge une sélection arbitraire de tomes en une seule archive zip - action
    groupée "Télécharger" de la vue tableau des tomes (voir bulkDownloadSelectedVolumes
    côté library.js), même logique que download_series (ZIP_STORED, fichier temporaire
    nettoyé après envoi) mais restreinte à une liste d'ids plutôt qu'à toute une série.
    Les chemins viennent de la DB (jamais du client) donc pas de risque de traversée."""
    data = request.get_json(silent=True) or {}
    ids = [int(i) for i in (data.get('ids') or []) if str(i).isdigit()]
    if not ids:
        return jsonify({'success': False, 'error': 'Aucun tome sélectionné'}), 400

    conn = get_db_connection()
    cursor = conn.cursor()
    placeholders = ','.join('?' * len(ids))
    cursor.execute(
        f'''SELECT v.filename, v.filepath, v.volume_number, s.title AS series_title
            FROM volumes v JOIN series s ON v.series_id = s.id
            WHERE v.id IN ({placeholders}) AND v.filepath IS NOT NULL''',
        ids
    )
    volumes = [dict(row) for row in cursor.fetchall()]
    conn.close()

    volumes = [v for v in volumes if os.path.exists(v['filepath'])]
    if not volumes:
        return jsonify({'success': False, 'error': 'Aucun fichier à télécharger pour cette sélection'}), 404

    import tempfile
    from flask import send_file, after_this_request
    from blueprints.bedetheque.routes import _bedetheque_title_to_folder_name

    # Nom de l'archive = nom de l'album + tomes inclus ("nome le avec le nom de l'album
    # et tous les tomes" plutôt que le générique "tomes-selection.zip") - la sélection
    # groupée se fait toujours depuis la fiche d'UNE série (vue tableau des tomes), donc
    # un seul titre en pratique; le fallback générique ne sert qu'en cas d'appel API
    # direct avec des ids de séries différentes.
    series_titles = {v['series_title'] for v in volumes}
    base_name = _bedetheque_title_to_folder_name(next(iter(series_titles))) if len(series_titles) == 1 else 'Tomes sélectionnés'
    numbers = sorted({v['volume_number'] for v in volumes if v['volume_number'] is not None})
    if numbers:
        numbers_label = f"T{numbers[0]}" if len(numbers) == 1 else f"T{numbers[0]}-T{numbers[-1]}"
        zip_name = f"{base_name} - {numbers_label}.zip"
    else:
        zip_name = f"{base_name}.zip"

    tmp_fd, tmp_path = tempfile.mkstemp(prefix='.volumes_dl_', suffix='.zip')
    os.close(tmp_fd)
    try:
        with zipfile.ZipFile(tmp_path, 'w', compression=zipfile.ZIP_STORED) as zf:
            for v in volumes:
                zf.write(v['filepath'], arcname=v['filename'])
    except Exception:
        os.remove(tmp_path)
        raise

    @after_this_request
    def _cleanup(response):
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        return response

    return send_file(tmp_path, as_attachment=True, download_name=zip_name)


###### ROUTE IMPORT ########

UPLOAD_STAGING_DIRNAME = '.bullarr-upload'


def _series_upload_dir(series_row):
    """Dossier de réception d'un fichier envoyé: un sous-dossier caché DANS le dossier de la série (même volume
    que sa destination, aucun dossier d'import ni montage en lecture seule en jeu). Retourne le dossier, ou None
    s'il n'est pas inscriptible. Le fichier y est ensuite traité sur place par l'import habituel."""
    library_path = series_row['library_path']
    series_path = series_row['path'] or os.path.join(library_path, series_row['title'])
    try:
        series_dir = resolve_within(series_path, library_path)
        upload_dir = os.path.join(series_dir, UPLOAD_STAGING_DIRNAME)
        os.makedirs(upload_dir, exist_ok=True)
    except (OSError, UnsafePathError):
        return None
    return upload_dir if os.access(upload_dir, os.W_OK) else None


def _series_upload_roots():
    """Dossiers de réception actuellement présents dans les dossiers de séries (racines d'import acceptées)."""
    database = current_app.config.get('DATABASE')
    if not database:
        return []
    try:
        conn = sqlite3.connect(database, timeout=30.0)
        try:
            paths = [row[0] for row in conn.execute("SELECT path FROM series WHERE path IS NOT NULL AND path != ''")]
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    roots = (os.path.join(path, UPLOAD_STAGING_DIRNAME) for path in paths)
    return [root for root in roots if os.path.isdir(root)]


@library_bp.route('/api/series/<int:series_id>/upload-file', methods=['POST'])
def upload_series_file(series_id):
    """Upload direct d'un fichier depuis la fiche série ("ajoute une option upload
    fichier pour mettre à jour une série") - alternative au dépôt dans un répertoire
    surveillé (aMule/torrents) suivi d'une assignation manuelle sur /import, pour un
    ajout ponctuel d'un seul tome sans attendre un téléchargement externe. Le fichier est
    déposé dans un sous-dossier _uploads/<series_id> du premier répertoire d'import
    configuré (exclu du scan normal, voir les listes d'exclusion _uploads dans
    scan_import_directory/import_pending_count/scheduler._auto_import -
    sans cette exclusion, le fichier apparaîtrait aussi comme "en attente" sur /import ou
    serait candidat à un auto-import concurrent le temps que cette requête l'assigne et
    l'exécute), puis le frontend appelle /api/import/execute avec ce fichier + la série
    courante déjà pré-assignée comme destination - réutilise tout le pipeline d'import
    existant (dédoublonnage par format, conversion cbr->cbz, écriture ComicInfo, scan
    Komga...) au lieu de dupliquer sa logique ici."""
    from werkzeug.utils import secure_filename

    max_upload_bytes = 2 * 1024 * 1024 * 1024
    if request.content_length and request.content_length > max_upload_bytes + 1024 * 1024:
        return jsonify({'success': False, 'error': 'Fichier trop volumineux (limite: 2 Go)'}), 413

    uploaded = request.files.get('file')
    if not uploaded or not uploaded.filename:
        return jsonify({'success': False, 'error': 'Aucun fichier reçu'}), 400

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('''
        SELECT series.id, series.title, series.path, series.library_id, libraries.name AS library_name,
               libraries.path AS library_path
        FROM series JOIN libraries ON libraries.id = series.library_id
        WHERE series.id = ?
    ''', (series_id,))
    series_row = cursor.fetchone()
    conn.close()
    if not series_row:
        return jsonify({'success': False, 'error': 'Série introuvable'}), 404

    import_config = load_library_import_config()
    supported_extensions = set(import_config.get(
        'monitored_extensions', ['.cbz', '.cbr', '.zip', '.rar', '.pdf']
    ))
    ext = os.path.splitext(uploaded.filename)[1].lower()
    if ext not in supported_extensions:
        return jsonify({'success': False, 'error': f"Format non supporté: {ext or '(aucune extension)'}"}), 400

    # secure_filename retire aussi les séparateurs de chemin ('../', '/'): seule défense
    # nécessaire ici puisque le nom rejoint ensuite un chemin déjà construit côté serveur
    # (upload_dir, lui-même dérivé de series_id qui est un entier, pas d'une chaîne
    # cliente) - mais resolve_within() ci-dessous reste la garde faisant foi.
    filename = secure_filename(uploaded.filename)
    if not filename:
        return jsonify({'success': False, 'error': 'Nom de fichier invalide'}), 400

    # Le fichier est reçu directement dans le dossier de la série (sous-dossier caché), puis traité sur place par
    # l'import habituel: plus de dépôt dans un dossier d'import (/downloads/amule, en lecture seule, faisait échouer
    # l'envoi en « Read-only file system »).
    upload_dir = _series_upload_dir(series_row)
    if not upload_dir:
        return jsonify({'success': False, 'error': "Le dossier de la série n'est pas inscriptible"}), 500
    import_root = upload_dir

    target_path = resolve_within(os.path.join(upload_dir, filename), import_root)
    # Évite d'écraser un envoi précédent resté en place sous le même nom (ex: un premier
    # upload jamais assigné/exécuté) plutôt que de silencieusement le remplacer
    if os.path.exists(target_path):
        base, ext2 = os.path.splitext(filename)
        target_path = resolve_within(os.path.join(upload_dir, f"{base}_{int(time.time())}{ext2}"), import_root)

    written = 0
    created = False
    try:
        with open(target_path, 'xb') as destination:
            created = True
            while chunk := uploaded.stream.read(1024 * 1024):
                written += len(chunk)
                if written > max_upload_bytes:
                    raise ValueError('Fichier trop volumineux (limite: 2 Go)')
                destination.write(chunk)
    except Exception as exc:
        if created and os.path.exists(target_path):
            os.unlink(target_path)
        if isinstance(exc, ValueError):
            return jsonify({'success': False, 'error': 'Fichier trop volumineux (limite: 2 Go)'}), 413
        raise

    scanner = LibraryScanner()
    parsed = scanner.parse_filename(os.path.basename(target_path))
    relative_path = os.path.relpath(target_path, import_root)

    file_data = {
        'filename': os.path.basename(target_path),
        'filepath': target_path,
        'import_root': import_root,
        'relative_path': relative_path,
        'folder_name': None,
        'file_size': os.path.getsize(target_path),
        'parsed': parsed,
        'destination': {
            'library_id': series_row['library_id'],
            'library_name': series_row['library_name'],
            'library_path': series_row['library_path'],
            'series_id': series_row['id'],
            'series_title': series_row['title'],
            'is_new_series': False,
            # Upload manuel explicite depuis la fiche série ("Remplacer le fichier"/
            # "Ajouter un fichier") - voir le commentaire sur force_replace dans
            # _execute_import_batch. Sans effet quand il n'y a pas de fichier existant à
            # remplacer (ajout d'un tome jusque-là manquant).
            'force_replace': True
        }
    }

    return jsonify({'success': True, 'file': file_data})


@library_bp.route('/api/import/pending-count', methods=['GET'])
def import_pending_count():
    """Compte les téléchargements en attente d'import pour le badge de la sidebar (voir
    nav.js, sondé toutes les 60s depuis n'importe quelle page). "the right way is to
    check the database... only the database is the source of truth" - comptait
    auparavant via _scan_tracked_import_files, qui marche par un LISTAGE DE DISQUE
    (répertoires surveillés, correspondance dossier/nom de fichier) - exactement le
    genre de dépendance au filesystem rejetée ailleurs dans ce fichier (voir
    _should_preserve_import_source/_execute_import_batch, CLAUDE.md "Working
    conventions").

    Un simple `COUNT(*) WHERE status='completed'` (premier correctif tenté ici) est
    revenu FAUX pour une raison différente: "an imported file should be considered
    complete only when volumes.filepath is populated" - des centaines de lignes
    active_downloads restent à 'completed' indéfiniment après un import réussi (voir
    mark_download_imported, ajouté seulement le 12/08 - tout ce qui l'a précédé n'a
    jamais pu en bénéficier, plus un gap encore actif pour les téléchargements
    redondants créés par les relances auto-acquire) - un count brut sur le statut
    seul aurait affiché ce passif entier au lieu du nombre réel de fichiers en attente.
    get_pending_downloads() (missing_monitor/downloader.py) a DÉJÀ ce garde-fou (un
    NOT EXISTS contre volumes.filepath) précisément pour ne pas réafficher un
    téléchargement déjà confirmé importé sur /import, quel que soit son status - appelée
    ici directement plutôt que dupliquer cette même requête, pour une garantie
    structurelle que badge et page affichent TOUJOURS le même nombre ("oui mais ce
    n'est pas ce que import affiche. il faut que ce soit la meme chose" - déjà la
    raison d'être de cette route avant même ce correctif)."""
    from .import_history import get_waiting_import_snapshot
    return jsonify({'success': True, **get_waiting_import_snapshot()})


def _extract_one_archive(archive_path, ext, target_dir):
    """Extract to a staging directory and never replace an existing destination."""
    import tempfile

    if os.path.islink(target_dir) or (os.path.lexists(target_dir) and not os.path.isdir(target_dir)):
        raise ValueError('Dossier de destination non autorisé')

    if ext == '.zip':
        opener = zipfile.ZipFile
    else:
        opener = rarfile.RarFile

    parent_dir = os.path.dirname(target_dir)
    staging_dir = tempfile.mkdtemp(prefix='.extract-', dir=parent_dir)
    try:
        with opener(archive_path) as archive:
            members = [m for m in archive.infolist() if not (m.is_dir() if ext == '.zip' else m.isdir())]
            if len(members) > 10000:
                raise ValueError('Archive contenant trop de fichiers')
            names = set()
            total_bytes = 0
            for member in members:
                dest_name = os.path.basename(member.filename)
                if not dest_name or dest_name in ('.', '..') or dest_name.casefold() in names:
                    raise ValueError('Archive contenant un nom de fichier vide ou dupliqué')
                names.add(dest_name.casefold())
                dest_path = os.path.join(staging_dir, dest_name)
                with archive.open(member) as src, open(dest_path, 'xb') as dst:
                    while chunk := src.read(1024 * 1024):
                        total_bytes += len(chunk)
                        if total_bytes > 10 * 1024 * 1024 * 1024:
                            raise ValueError('Archive trop volumineuse')
                        dst.write(chunk)

        if os.path.exists(target_dir):
            for name in os.listdir(staging_dir):
                if os.path.lexists(os.path.join(target_dir, name)):
                    raise FileExistsError(f'Fichier déjà présent: {name}')
            added = []
            try:
                for name in os.listdir(staging_dir):
                    destination = os.path.join(target_dir, name)
                    os.link(os.path.join(staging_dir, name), destination)
                    added.append(destination)
            except Exception:
                for destination in added:
                    os.unlink(destination)
                raise
        else:
            os.replace(staging_dir, target_dir)
            staging_dir = None
        os.remove(archive_path)
    finally:
        if staging_dir is not None:
            shutil.rmtree(staging_dir, ignore_errors=True)


def _zip_is_single_packaged_comic(archive_path):
    """True si ce .zip ne contient QUE des images (aucun .cbz/.cbr/.pdf, aucun
    autre type de fichier mélangé) - dans ce cas ce n'est pas un CONTENEUR de plusieurs
    tomes mais un album déjà empaqueté sous la mauvaise extension, que
    _extract_archive_containers ne doit pas exploser en centaines de .jpg individuels:
    voir zip_converter.convert_zip_to_cbz, la conversion cbz explicite proposée pour ce
    cas depuis /import (file.convertible == 'zip'). Best-effort: une archive illisible
    ici retombe sur le comportement précédent (traitée comme un conteneur normal, False)
    - l'échec réel sera de toute façon re-détecté proprement au moment de la conversion
    explicite demandée par l'utilisateur."""
    try:
        with zipfile.ZipFile(archive_path) as zf:
            names = _archive_page_files([n for n in zf.namelist() if not n.endswith('/')])
            if not names:
                return False
            if not all(os.path.splitext(n)[1].lower() in _ZIP_IMAGE_EXTENSIONS for n in names):
                return False
            # Des images réparties dans PLUSIEURS dossiers = un pack de plusieurs albums
            # (un dossier par tome, ex. « 01 - … », « 02 - … », « HS - … »), pas un album
            # unique: le convertir en un seul .cbz importait tout le pack comme un seul tome.
            return len({os.path.dirname(n) for n in names}) <= 1
    except Exception:
        return False


def _extract_archive_containers(import_directories):
    ""
    from .import_history import get_manual_override_filepaths
    manual_archives = get_manual_override_filepaths()
    for import_path in import_directories:
        if not os.path.exists(import_path):
            continue

        for root, dirs, files in os.walk(import_path):
            dirs[:] = [d for d in dirs if d not in ('_uploads',)]

            for filename in files:
                ext = os.path.splitext(filename)[1].lower()
                if ext not in ('.zip', '.rar'):
                    continue

                archive_path = os.path.join(root, filename)

                # Une archive de pages (un ou plusieurs albums) n'est jamais extraite d'office:
                # l'extraction met tous les fichiers à plat et mélangerait les pages de
                # plusieurs tomes. Elle passe par « Voir le contenu » / empaquetage par dossier
                # (ZIP), comme dans un dossier en lecture seule. Seules les archives qui
                # contiennent des fichiers BD (CBZ, CBR, PDF...) sont extraites ici.
                if _archive_contains_only_images(archive_path):
                    continue
                if not os.access(root, os.W_OK):
                    continue
                # Une archive mise en attente manuelle (« Voir le contenu » / empaquetage
                # dossier par dossier) ne doit pas être extraite et supprimée d'office.
                if os.path.realpath(archive_path) in manual_archives:
                    continue

                base_name = os.path.splitext(filename)[0]
                target_dir = os.path.join(root, base_name)

                try:
                    _extract_one_archive(archive_path, ext, target_dir)
                    print(f"✓ Archive extraite: {filename} -> {target_dir}")
                    try:
                        from blueprints.missing_monitor.downloader import clear_pending_download_by_title
                        clear_pending_download_by_title(filename)
                    except Exception as e:
                        print(f"✗ Erreur nettoyage téléchargement en attente pour {filename}: {e}")

                    # "automatically convert rar to cbz. this should be done yourself
                    # before imported" - voir _auto_package_extracted_images_if_unambiguous
                    # pour les conditions exactes (jamais silencieux en cas d'ambiguïté).
                    _auto_package_extracted_images_if_unambiguous(target_dir)
                except Exception as e:
                    print(f"✗ Erreur extraction archive {filename}: {e}")


def _resolve_download_folder_identity(download, torrent_names_by_hash):
    """Nom de dossier/fichier RÉEL attendu pour un téléchargement suivi - nom du torrent
    via l'API qBittorrent si connu (voir torrent_names_by_hash, get_qbittorrent_torrent_names),
    sinon son propre titre suivi (repli client-agnostique pour aMule/rTorrent/Deluge/
    Telegram, dont l'API n'est pas interrogée ici)."""
    if download.get('client') == 'qbittorrent' and download.get('client_item_id'):
        name = torrent_names_by_hash.get(download['client_item_id'].lower())
        if name:
            return name
    return download.get('title')


def _download_folder_identities(download, torrent_names_by_hash):
    """Retourne le nom suivi et le nom sans extension créé après extraction."""
    identity = _resolve_download_folder_identity(download, torrent_names_by_hash)
    if not identity:
        return []
    identities = {identity.strip().lower()}
    stem, ext = os.path.splitext(identity)
    if ext.lower() in ('.rar', '.zip', '.cbz', '.cbr', '.pdf') and stem:
        identities.add(stem.strip().lower())
    # qBittorrent appends `.2`, `.3`, ... when the original download directory
    # already exists. Treat that filesystem suffix as the same tracked torrent so
    # the nested-folder safety check still applies to the duplicate directory.
    duplicate_suffix = re.match(r'^(.*)\.(\d+)$', identity.strip().lower())
    if duplicate_suffix and int(duplicate_suffix.group(2)) >= 2:
        identities.add(duplicate_suffix.group(1).strip())
    else:
        identities.add(f"{identity.strip().lower()}.2")
    return list(identities)


_FOLDER_NAME_ONLY_HOLD_REASON = (
    "rattaché par le nom de son dossier, sans indice dans son propre nom "
    "- cliquez sur « Importer » pour valider"
)


def _hold_files_scheduler_cannot_attach(items, container_name, download, name_match_downloads,
                                        torrent_names_by_hash):
    """/import rattache un dossier à son téléchargement par son nom, quel que soit le client
    (voir _download_folder_identities). L'import automatique (library/scheduler.py), lui,
    ne retrouve un fichier non listé par le client que par son propre nom
    (match_filename_against_trackable_downloads) ou, pour qBittorrent seulement, par le nom
    exact du torrent. Un fichier que le planificateur ne peut pas rattacher ainsi restait
    affiché « Import automatique en attente », verrouillé, sans jamais être importé : il est
    signalé ici comme import manuel à valider."""
    from blueprints.missing_monitor.downloader import match_filename_against_trackable_downloads
    torrent_name = None
    if download.get('client') == 'qbittorrent':
        torrent_name = (torrent_names_by_hash or {}).get((download.get('client_item_id') or '').lower()) \
            or download.get('client_item_name')
    if torrent_name and container_name and torrent_name.strip().lower() == container_name.strip().lower():
        return
    for item in items:
        if item.get('auto_import_skip_reason'):
            continue
        match = match_filename_against_trackable_downloads(item['filename'], name_match_downloads)
        if match and match.get('series_id'):
            continue
        item['auto_import_skip_reason'] = _FOLDER_NAME_ONLY_HOLD_REASON


def _folder_has_subdirectories(folder_path):
    """Return True when a tracked download folder contains any subdirectory.

    A nested layout is ambiguous: the parent torrent name can describe a universe or
    franchise while child folders contain different series. Such packs must remain in
    manual Import review; this helper deliberately ignores hidden/upload staging dirs.
    """
    try:
        for _root, dirs, _files in os.walk(folder_path):
            dirs[:] = [d for d in dirs if d != '_uploads' and not d.startswith('.')]
            if dirs:
                return True
    except OSError:
        return False
    return False


def _series_title_forms(series_title):
    """Formes normalisées d'un titre de série, y compris la forme Bédéthèque inversée
    « Blake et Mortimer (Les Aventures de) » remise dans l'ordre « Les Aventures de Blake et
    Mortimer » (ou « Gang (Le) » -> « Le Gang »)."""
    forms = {_normalize_title_for_match(series_title)}
    match = re.match(r'^\s*(.+?)\s*\(([^()]+)\)\s*$', series_title or '')
    if match:
        forms.add(_normalize_title_for_match(f"{match.group(2)} {match.group(1)}"))
    return {form for form in forms if form}


def _pack_file_matches_destination(parsed, destination):
    """Only auto-import a pack member when its parsed series is exact, or when its title
    is exactly the title of one album of the destination series (see
    _album_volume_for_pack_title, which then also fills in parsed['volume'])."""
    parsed_title = (parsed or {}).get('title')
    series_title = (destination or {}).get('series_title')
    if not parsed_title or not series_title:
        return False
    if _normalize_title_for_match(parsed_title) in _series_title_forms(series_title):
        return True
    number = _album_volume_for_pack_title(parsed_title, (destination or {}).get('series_id'))
    if number is None:
        return False
    if parsed.get('volume') is None and not (parsed.get('is_integral') or parsed.get('is_hs') or parsed.get('is_episode')):
        parsed['volume'] = number
        parsed['volume_from_album_title'] = True
    return parsed.get('volume') == number


def _album_title_key(text):
    """Mots distinctifs d'un titre d'album, sans articles ni marque du pluriel :
    « L'enfer » et « Les enfers » donnent la même clé."""
    words = []
    for word in _normalize_title_for_match(text).split():
        if word in _ALBUM_TITLE_STOPWORDS:
            continue
        if len(word) > 3 and word[-1] in 'sx':
            word = word[:-1]
        words.append(word)
    return tuple(sorted(words))


def _album_volume_for_pack_title(parsed_title, series_id):
    """« Le reste du monde » (pack Chauzy) : fichiers nommés « <titre de l'album> - <auteur> »,
    sans numéro, que le parseur lit comme titre de série. Le numéro du tome de la série de
    destination dont le titre d'album (ComicInfo/Bédéthèque) est exactement ce titre - le
    nom entier ou la partie avant « - » - si un seul tome correspond, sinon None."""
    if not parsed_title or not series_id:
        return None
    keys = {_album_title_key(parsed_title)}
    if ' - ' in parsed_title:
        keys.add(_album_title_key(parsed_title.split(' - ', 1)[0]))
    keys.discard(())
    if not keys:
        return None
    conn = None
    try:
        conn = sqlite3.connect(current_app.config['DATABASE'], timeout=30.0)
        rows = conn.execute(
            "SELECT volume_number, comicinfo FROM volumes WHERE series_id = ? AND volume_number IS NOT NULL "
            "AND COALESCE(is_bis, 0) = 0", (series_id,)).fetchall()
    except sqlite3.Error:
        return None
    finally:
        if conn:
            conn.close()
    numbers = set()
    for volume_number, comicinfo in rows:
        try:
            title = (json.loads(comicinfo or '{}') or {}).get('title') or ''
        except (TypeError, ValueError):
            continue
        if title and _album_title_key(title) in keys:
            numbers.add(volume_number)
    return numbers.pop() if len(numbers) == 1 else None


_ALBUM_TITLE_STOPWORDS = {'le', 'la', 'les', 'l', 'de', 'du', 'des', 'd', 'et', 'un', 'une', 'a', 'au', 'aux', 'en'}


def _album_words(text):
    # « Tome 2 » et « T2 » désignent la même chose dans un titre d'album.
    normalized = re.sub(r'\btome\s+(\d+)', r't\1', _normalize_title_for_match(text or ''))
    return set(normalized.split())


def refine_volume_from_album_title(parsed, series_id, filename, series_title=None):
    """Corrige le numéro de tome quand le nom du fichier contient en entier le titre d'un
    album de la série (titres Bédéthèque): « Blake Et Mortimer-12-Les 3 Formules Du Professeur
    Sato - Tome 2 » est le tome 12 (« Les 3 Formules du Professeur Satô - Tome 2 »), pas le 2.
    Seul un album dont le titre a au moins deux mots distinctifs, tous présents dans le nom,
    et qui est le seul à ce niveau de correspondance, est retenu. Modifie et retourne parsed."""
    if (series_id and filename and parsed.get('volume') is None and not parsed.get('is_integral')
            and not parsed.get('is_episode')):
        _refine_unnumbered_album_from_title(parsed, series_id, filename, series_title)
        if parsed.get('target_volume_id'):
            return parsed
    if not series_id or not filename or parsed.get('is_integral') or parsed.get('is_hs') or parsed.get('is_episode'):
        return parsed
    file_words = _album_words(os.path.splitext(filename)[0])
    common = _album_words(series_title) | _ALBUM_TITLE_STOPWORDS
    conn = None
    try:
        conn = sqlite3.connect(current_app.config['DATABASE'], timeout=30.0)
        rows = conn.execute(
            "SELECT volume_number, comicinfo FROM volumes WHERE series_id = ? AND volume_number IS NOT NULL "
            "AND COALESCE(is_bis, 0) = 0", (series_id,)).fetchall()
    except sqlite3.Error:
        return parsed
    finally:
        if conn:
            conn.close()
    candidates = []
    for volume_number, comicinfo in rows:
        try:
            title = (json.loads(comicinfo or '{}') or {}).get('title') or ''
        except (TypeError, ValueError):
            continue
        words = _album_words(title)
        if len(words - common) >= 2 and words <= file_words:
            candidates.append((len(words), volume_number))
    if not candidates:
        number = _volume_from_main_album_title(parsed.get('volume'), rows, file_words, common)
        if number is not None and parsed.get('volume') != number:
            parsed['volume_from_album_title_replaced'] = parsed.get('volume')
            parsed['volume'] = number
        return parsed
    best = max(length for length, _ in candidates)
    numbers = {number for length, number in candidates if length == best}
    if len(numbers) == 1:
        number = numbers.pop()
        if parsed.get('volume') != number:
            parsed['volume_from_album_title_replaced'] = parsed.get('volume')
            parsed['volume'] = number
    return parsed



# « BO1 . Best of : Daddy cool », « HS . Monsters » : code Bédéthèque devant le titre.
_ALBUM_CODE_PREFIX = re.compile(r'^\s*[^\s.]{1,12}\s+\.\s+')


def _refine_unnumbered_album_from_title(parsed, series_id, filename, series_title=None):
    """Fichier sans numéro de tome (« Best of - Daddy cool », « HS - Monsters ») : rattaché à
    l'album sans numéro de la fiche (HS, spécial, one-shot) dont tout le titre est dans le nom
    du fichier. Plusieurs spéciaux / HS sans numéro partagent la même identité « vide » :
    seul l'id (target_volume_id) dit lequel remplir. Modifie et retourne parsed."""
    if parsed.get('target_volume_id'):
        return parsed
    file_words = _album_words(os.path.splitext(os.path.basename(filename))[0])
    common = _album_words(series_title) | _ALBUM_TITLE_STOPWORDS
    conn = None
    try:
        conn = sqlite3.connect(current_app.config['DATABASE'], timeout=30.0)
        rows = conn.execute(
            "SELECT id, COALESCE(is_hs, 0), hs_number, COALESCE(is_special, 0), special_label, comicinfo "
            "FROM volumes WHERE series_id = ? AND volume_number IS NULL "
            "AND COALESCE(is_integral, 0) = 0 AND COALESCE(is_episode, 0) = 0", (series_id,)).fetchall()
    except sqlite3.Error:
        return parsed
    finally:
        if conn:
            conn.close()
    hs_number = parsed.get('hs_number')
    if parsed.get('is_hs') and hs_number is not None and any(r[1] and r[2] == hs_number for r in rows):
        return parsed  # « HS 2 » : le numéro suffit
    candidates = []
    for volume_id, is_hs, row_hs_number, is_special, special_label, comicinfo in rows:
        try:
            title = (json.loads(comicinfo or '{}') or {}).get('title') or ''
        except (TypeError, ValueError):
            continue
        words = _album_words(_ALBUM_CODE_PREFIX.sub('', title))
        if words - common and words <= file_words:
            candidates.append((len(words), volume_id, is_hs, row_hs_number, is_special, special_label))
    if not candidates:
        return parsed
    best = max(c[0] for c in candidates)
    top = [c for c in candidates if c[0] == best]
    if len(top) != 1:
        return parsed
    _length, volume_id, is_hs, row_hs_number, is_special, special_label = top[0]
    parsed.update({
        'volume': None, 'is_integral': False, 'integral_number': None,
        'is_hs': bool(is_hs), 'hs_number': row_hs_number if is_hs else None,
        'is_episode': False, 'episode_number': None,
        'is_special': bool(is_special), 'special_label': special_label if is_special else None,
        'target_volume_id': volume_id,
    })
    return parsed


def _volume_from_main_album_title(volume, rows, file_words, common):
    """Repli de refine_volume_from_album_title quand aucun titre d'album n'est contenu en
    entier dans le nom: « Blake et Mortimer-25-La vallée des Immortels - T1 » (titre
    Bédéthèque « La Vallée des Immortels - Tome 1 - Menace sur Hong Kong ») avait été lu
    tome 1. Ne s'applique que si le nom ne partage AUCUN mot distinctif avec l'album du tome
    lu, et qu'un seul autre album a une partie de son titre (découpé sur « - ») d'au moins
    deux mots distinctifs entièrement présente dans le nom; « T1 »/« Tome 1 » départage deux
    parties d'un même cycle. Retourne le numéro retenu ou None."""
    def is_tome(word):
        return re.fullmatch(r't\d+', word) is not None
    titles = {}
    for volume_number, comicinfo in rows:
        try:
            titles[volume_number] = (json.loads(comicinfo or '{}') or {}).get('title') or ''
        except (TypeError, ValueError):
            titles[volume_number] = ''
    current = {w for w in _album_words(titles.get(volume)) - common if not is_tome(w)}
    if volume is None or not current or current & file_words:
        return None
    file_tomes = {w for w in file_words if is_tome(w)}
    scored = []
    for volume_number, title in titles.items():
        if volume_number == volume or not title:
            continue
        segments = [{w for w in _album_words(part) - common if not is_tome(w)}
                    for part in re.split(r'\s+-\s+', title)]
        if not any(len(part) >= 2 and part <= file_words for part in segments):
            continue
        distinctive = {w for w in _album_words(title) - common if not is_tome(w)}
        tomes = {w for w in _album_words(title) if is_tome(w)}
        scored.append(((len(distinctive & file_words), len(tomes & file_tomes)), volume_number))
    if not scored:
        return None
    best = max(score for score, _ in scored)
    numbers = {number for score, number in scored if score == best}
    return numbers.pop() if len(numbers) == 1 else None


def _existing_volume_info(destination, parsed, filename, file_size):
    """Tome visé déjà présent (avec un fichier) dans la bibliothèque: {'size', 'format',
    'will_replace'} - will_replace suit la règle de l'import (remplacement forcé, ou fichier
    plus gros de plus de 5 %), sinon le fichier sera ignoré comme doublon. None sinon."""
    if not destination or not destination.get('series_id') or destination.get('is_new_series'):
        return None
    conn = get_db_connection()
    try:
        volume_id, path, size, fmt = _find_existing_volume_for_import(
            conn.cursor(), destination['series_id'], parsed,
            single_album=bool(destination.get('is_single_album')), source_name=filename)
    except Exception:
        return None
    finally:
        conn.close()
    if not volume_id or not path:
        return None
    return {'size': size or 0, 'format': fmt,
            'will_replace': bool(destination.get('force_replace')) or is_better_volume(file_size or 0, size or 0)}


def _known_catalog_volume_numbers(series_id):
    """Numéros de tomes que la série connaît: albums du catalogue Bédéthèque et fiches
    sans fichier. None si la série n'a aucun catalogue (rien ne permet alors de juger)."""
    conn = None
    try:
        conn = sqlite3.connect(current_app.config['DATABASE'], timeout=30.0)
        row = conn.execute('SELECT bedetheque_albums FROM series WHERE id = ?', (series_id,)).fetchone()
        albums = json.loads(row[0]) if row and row[0] else []
        if not albums:
            return None
        from blueprints.bedetheque.scraper import _index_bedetheque_volumes
        known = {number for number in _index_bedetheque_volumes(albums)[0] if number is not None}
        known.update(number for (number,) in conn.execute(
            "SELECT volume_number FROM volumes WHERE series_id = ? AND volume_number IS NOT NULL "
            "AND COALESCE(filepath, '') = ''", (series_id,)))
        return known
    except (sqlite3.Error, ValueError, TypeError):
        return None
    finally:
        if conn:
            conn.close()


def _unknown_volume_hold_reason(parsed, destination):
    """Motif de mise de côté d'un tome dont le numéro n'existe pas dans la série (« Sambre
    1-17 » alors que la série en compte 8): l'import automatique ne le prend pas, la personne
    vérifie à la main. None si le numéro existe ou si rien ne permet de juger."""
    parsed = parsed or {}
    series_id = (destination or {}).get('series_id')
    volume = parsed.get('volume')
    if (not series_id or volume is None or destination.get('is_new_series') or destination.get('is_oneshot')
            or any(parsed.get(key) for key in ('is_hs', 'is_integral', 'is_episode', 'is_special'))):
        return None
    known = _known_catalog_volume_numbers(series_id)
    if known is None or volume in known:
        return None
    return (f"le tome {volume} n'existe pas dans la série « {destination.get('series_title')} » "
            f"(tomes connus : {', '.join(str(n) for n in sorted(known)) or 'aucun'}) - "
            "vérifiez puis cliquez sur « Importer »")


def _automatic_hold_reason(filepath, parsed, destination):
    """Motif d'un fichier mis de côté par l'import automatique lui-même (et non par une
    assignation faite à la main, qui enregistre toujours sa destination)."""
    if os.path.realpath(filepath).startswith(os.path.realpath(_PACKAGE_TEMP_DIR) + os.sep):
        return "fichier empaqueté depuis une archive : import manuel à valider"
    unknown_volume = _unknown_volume_hold_reason(parsed, destination)
    if unknown_volume:
        return unknown_volume
    if destination and not _pack_file_matches_destination(parsed, destination):
        return (f"titre lu dans le fichier « {(parsed or {}).get('title') or '?'} » différent de la série "
                f"« {destination.get('series_title')} » - vérifiez puis cliquez sur « Importer »")
    return "fichier d'un pack à sous-dossiers, mis de côté par prudence - vérifiez puis cliquez sur « Importer »"


_ARCHIVE_EXTENSIONS = ('.zip', '.rar', '.tar', '.gz', '.bz2', '.xz', '.7z')
_VOLUME_IDENTITY_FIELDS = ('volume_id', 'volume_number', 'is_integral', 'integral_number',
                           'is_hs', 'hs_number', 'is_episode', 'episode_number')


_archive_listing_cache = {}
_ARCHIVE_LISTING_CACHE_MAX = 512


def _archive_files_cached(filepath):
    """Fichiers (chemins internes) d'une archive, mis en cache tant que sa taille et sa date
    ne changent pas: la détection album/pack est appelée à chaque passage de l'import
    automatique et à chaque ouverture de /import, relire un gros RAR sur un montage réseau à
    chaque fois coûterait cher. None si l'archive est illisible."""
    try:
        stat = os.stat(filepath)
    except OSError:
        return None
    key = (os.path.realpath(filepath), stat.st_size, stat.st_mtime)
    if key in _archive_listing_cache:
        return _archive_listing_cache[key]
    try:
        listing = list_archive_members(filepath, limit=20000)
        files = None if listing.get('truncated') else [e['path'] for e in listing['entries'] if e['kind'] == 'file']
    except Exception:
        files = None
    if len(_archive_listing_cache) >= _ARCHIVE_LISTING_CACHE_MAX:
        _archive_listing_cache.clear()
    _archive_listing_cache[key] = files
    return files


# Fichiers annexes glissés dans les archives de pages par les groupes de release
# (contrôle .sfv, .nfo, vignettes Windows/macOS, ComicInfo.xml...) : ils ne font pas
# d'une archive d'images un pack. Une RAR de 51 pages + 1 .sfv restait « À examiner ».
_ARCHIVE_EXTRA_EXTENSIONS = {'.sfv', '.nfo', '.txt', '.md5', '.sha1', '.url', '.db', '.ini', '.xml', '.diz'}


def _archive_page_files(files):
    """Fichiers d'une archive sans ses annexes (voir _ARCHIVE_EXTRA_EXTENSIONS)."""
    kept = []
    for name in files or []:
        base = os.path.basename(name)
        if name.startswith('__MACOSX/') or base.startswith('._') or base.lower() == '.ds_store':
            continue
        if os.path.splitext(base)[1].lower() in _ARCHIVE_EXTRA_EXTENSIONS:
            continue
        kept.append(name)
    return kept


def _archive_is_single_album(filepath):
    """True pour une archive (ZIP, RAR, TAR...) qui ne contient que les pages d'un seul album:
    uniquement des images, toutes dans le même dossier. Illisible ou vide: False."""
    files = _archive_page_files(_archive_files_cached(filepath))
    if not files:
        return False
    if not all(os.path.splitext(name)[1].lower() in _ZIP_IMAGE_EXTENSIONS for name in files):
        return False
    return len({os.path.dirname(name) for name in files}) <= 1


def _archive_contains_only_images(filepath):
    """True pour une archive de pages (un ou plusieurs dossiers d'images, aucun fichier BD)."""
    files = _archive_page_files(_archive_files_cached(filepath))
    return bool(files) and all(os.path.splitext(n)[1].lower() in _ZIP_IMAGE_EXTENSIONS for n in files)


def _is_container_archive(filepath, ext, destination):
    """Une archive qui regroupe plusieurs albums (pack téléchargé comme tel, pages réparties
    en un dossier par tome, ou archive de fichiers BD) - jamais un tome unique. Une archive
    qui ne contient que les pages d'un seul album n'est PAS un conteneur, quel que soit son
    format (ZIP, RAR...): elle s'importe comme un tome, y compris quand elle fait partie d'un
    pack (un dossier qui contient une archive par album). Seul le contenu décide."""
    if ext not in _ARCHIVE_EXTENSIONS:
        return False
    return not _archive_is_single_album(filepath)


def _strip_container_identity(parsed, destination):
    """Un conteneur garde la série connue mais aucun numéro de tome: « 01 à 03 + HS »
    dans son nom ne désigne pas un hors-série, et il ne doit hériter d'aucun volume suivi
    ni déclencher de conflit de tome. Retourne la destination épurée (ou None)."""
    for key in ('volume', 'integral_number', 'hs_number', 'episode_number'):
        parsed[key] = None
    for key in ('is_integral', 'is_hs', 'is_episode', 'is_special', 'is_oneshot'):
        parsed[key] = False
    parsed['is_pack'] = True
    if not destination:
        return None
    return {key: value for key, value in destination.items() if key not in _VOLUME_IDENTITY_FIELDS}


def _tracked_download_client(tracking_id):
    """Client (qbittorrent, telegram...) d'une ligne active_downloads, None si inconnue."""
    conn = None
    try:
        conn = get_db_connection()
        row = conn.execute('SELECT client FROM active_downloads WHERE id = ?', (tracking_id,)).fetchone()
        return row[0] if row else None
    except Exception:
        return None
    finally:
        if conn:
            conn.close()


def _append_scanned_file(filepath, import_root, filename, destination, scanner,
                          manual_override_filepaths, import_config, files_found, pack_download_id=None,
                          validate_file=True, manual_destinations=None):
    """Construit et ajoute une entrée files_found - factorisé entre le fichier isolé (à
    la racine d'un répertoire surveillé) et chaque fichier trouvé dans le dossier d'un
    téléchargement (voir _collect_download_folder_files)."""
    manual_destinations = manual_destinations or {}
    manual = manual_destinations.get(filepath)
    if manual is not None:
        # « ça remet El Diablo alors que je viens de le changer en Marsupilami » : la
        # destination manuelle remplaçait celle du téléchargement suivi et perdait son
        # tracking_id - la ligne du téléchargement restait affichée à côté du fichier, avec
        # l'ancienne série. On garde le lien vers le téléchargement d'origine.
        tracked = destination or {}
        destination = dict(manual)
        for key in ('tracking_id', 'client'):
            if destination.get(key) is None and tracked.get(key) is not None:
                destination[key] = tracked[key]
        # La série d'origine du téléchargement peut avoir été supprimée entretemps
        # (_build_active_download_destination renvoie alors None) : le lien passe par
        # l'id du téléchargement qui a livré le fichier.
        if destination.get('tracking_id') is None and pack_download_id is not None:
            destination['tracking_id'] = pack_download_id
            if destination.get('client') is None:
                destination['client'] = _tracked_download_client(pack_download_id)
    relative_path = os.path.relpath(filepath, import_root)
    parsed = scanner.parse_filename(filename)
    parent_dir = os.path.dirname(relative_path)
    folder_name = os.path.basename(parent_dir) if parent_dir else None
    ext = os.path.splitext(filename)[1].lower()

    # Une intégrale téléchargée dans un dossier explicitement nommé
    # « (L'intégrale) » doit rester une intégrale, même si le fichier interne
    # s'appelle « Volume 1.pdf ». Le nom du dossier est ici le contexte fiable
    # du téléchargement ; le numéro du fichier ne doit pas créer artificiellement
    # un tome classique.
    if folder_name and re.search(r"\bint(?:e|é)grale\b", folder_name, re.IGNORECASE):
        # « INTEGRALE » est une convention de nommage de dossier pour un pack
        # contenant toute la série, pas le type d'un album INT. Seul le tag INT/INT1
        # dans le nom du fichier désigne une intégrale individuelle.
        parsed['is_pack'] = True
        parsed['is_integral'] = False
        parsed['volume'] = None
        parsed['integral_number'] = None

    # Copie superficielle: plusieurs fichiers d'un même dossier de téléchargement
    # partagent le même `destination` de départ, jamais le même objet en sortie.
    file_destination = dict(destination) if destination else None
    is_container = _is_container_archive(filepath, ext, destination)
    if is_container:
        file_destination = _strip_container_identity(parsed, file_destination)
    if (file_destination and not is_container and file_destination.get('series_id')
            and not file_destination.get('is_new_series') and file_destination.get('volume_number') is None):
        refine_volume_from_album_title(parsed, file_destination['series_id'], filename,
                                       file_destination.get('series_title'))
    gate_passed = True
    if file_destination and not is_container:
        gate_passed = apply_tracked_volume_and_gate(parsed, file_destination)
    # « ça n'a pas conservé le volume après refresh » : le tome choisi à la main est
    # enregistré (destination_json.volume_override) mais parsed était relu depuis le nom
    # du fichier à chaque scan - la liste retombait sur « auto » / un autre tome.
    manual_volume = (manual_destinations.get(filepath) or {}).get('volume_override')
    if isinstance(manual_volume, dict) and not is_container:
        for key in ('volume', 'is_integral', 'integral_number', 'is_hs', 'hs_number',
                    'is_episode', 'episode_number', 'is_special', 'special_label', 'target_volume_id'):
            if key in manual_volume:
                parsed[key] = manual_volume[key]

    # Le client suivi dans active_downloads est plus fiable qu'une recherche du nom
    # parmi tout l'historique Telegram (plus de 120 000 noms chargés par page).
    tracked_client = (file_destination or {}).get('client')
    if tracked_client == 'telegram' or import_root == current_app.config.get('TELEGRAM_IMPORT_DIRECTORY'):
        client = 'telegram'
    elif tracked_client == 'amule' or import_root == current_app.config.get('AMULE_IMPORT_DIRECTORY'):
        client = 'amule'
    elif tracked_client == 'fourtoutici' or import_root == current_app.config.get('FOURTOUTICI_IMPORT_DIRECTORY'):
        client = 'fourtoutici'
    elif tracked_client == 'shelfmark' or import_root == current_app.config.get('SHELFMARK_IMPORT_DIRECTORY'):
        client = 'shelfmark'
    elif tracked_client == 'vk' or import_root == current_app.config.get('VK_IMPORT_DIRECTORY'):
        client = 'vk'
    else:
        client = 'torrent'

    files_found.append({
        'filename': filename,
        'filepath': filepath,
        'import_root': import_root,
        'relative_path': relative_path,
        'folder_name': folder_name,
        'file_size': os.path.getsize(filepath),
        # Date d'arrivée sur disque ("tableau comme historique", qui a une colonne Date) -
        # mtime plutôt que ctime: survit à un déplacement/renommage du fichier par le
        # client de téléchargement une fois l'écriture terminée.
        'mtime': os.path.getmtime(filepath),
        'parsed': parsed,
        'client': client,
        'pack_download_id': pack_download_id,
        # "si jai a faire manuelement un matching alors met un flag pas dimport
        # automayique" - persisté en base (import_manual_overrides) plutôt qu'un simple
        # état frontend, pour survivre à un rechargement de page.
        'manual_override': filepath in manual_override_filepaths,
        # Archive regroupant plusieurs albums: affichée comme simple placeholder dépliable
        # dans /import (jamais importable telle quelle), voir _pendingPackGroupRowHtml.
        'is_container': is_container,
        # « si le tome est déjà existant il faudrait que ça se voie visuellement »
        'already_in_library': None if is_container else _existing_volume_info(
            file_destination, parsed, filename, os.path.getsize(filepath)),
        'auto_import_skip_reason': (
            _automatic_hold_reason(filepath, parsed, file_destination)
            if filepath in manual_override_filepaths and filepath not in manual_destinations
            else "assignation faite à la main - cliquez sur « Importer » pour valider"
            if filepath in manual_override_filepaths
            else "archive de plusieurs albums (pack) - à extraire puis importer album par album"
            if is_container
            else _download_incomplete_hold_reason(filepath)
            or _repeated_failure_skip_reason(filepath)
            or ("désactivé dans les paramètres" if not import_config.get('auto_import_enabled', False) else None)
            or _unknown_volume_hold_reason(parsed, file_destination)
            or (None if gate_passed else _no_volume_skip_reason(parsed, file_destination))
        ),
        # Format réel de l'archive, indépendant de l'extension annoncée. Un .cbz
        # contenant du RAR/TAR est convertible sur demande explicite.
        'archive_format': (classify_archive(filepath) if ext in ('.cbz', '.cbr', '.rar', '.zip', '.tar') else None),
        'convertible': (
            'mislabeled-' + classify_archive(filepath)
            if ext == '.cbz' and classify_archive(filepath) in ('rar', 'tar')
            else ('pdf' if ext == '.pdf' else ('zip' if ext == '.zip' else None))
        ),
        # Connue avec certitude dès l'ajout au client (voir find_active_download_destination
        # - "get the volume number and album name not from a matching but from when the
        # file was added") - jamais devinée depuis le nom de fichier.
        'destination': file_destination,
        # None si le fichier est valide (voir _check_import_file_validity_cached) - un
        # message d'erreur explicite sinon ("Fichier corrompu, import refusé"). import.js
        # exclut un fichier avec cette valeur des fichiers "prêts" et empêche sa sélection.
        # Copie/téléchargement pas fini (zones encore vides, fin d'archive absente) : la
        # ligne s'affiche « En cours de copie », jamais « Corrompu ».
        'download_incomplete': _download_incomplete_reason_safe(filepath),
        'validation_error': None if _download_incomplete_reason_safe(filepath) else (
            (f"Extension .cbz, mais contenu réel {classify_archive(filepath).upper()} : conversion en CBZ proposée"
             if validate_file and ext == '.cbz' and classify_archive(filepath) in ('rar', 'tar')
             else _check_import_file_validity_cached(filepath, parsed.get('format')))
            if validate_file else None
        )
    })


def _collect_download_folder_files(folder_path, import_root, download, destination, scanner,
                                    supported_extensions, manual_override_filepaths,
                                    import_config, files_found, incompatible_folders,
                                    validate_files=True, manual_destinations=None):
    """Ajoute à files_found/incompatible_folders tout ce qui se trouve DANS folder_path
    (récursivement - un sous-dossier "Bonus/" niché dedans reste légitime, voir
    order.md/CLAUDE.md) en le rattachant tel quel à `download`/`destination` - "you take
    all the files in the folder and they go under the placeholder no need to look at if
    this is matching the name of the placeholder. files inside the folder easy peasy":
    aucun matching de série/titre nécessaire, la seule appartenance au dossier du
    téléchargement suffit."""
    nested_pack = _folder_has_subdirectories(folder_path)
    for root, dirs, files in os.walk(folder_path):
        dirs[:] = [d for d in dirs if d not in ('_uploads',) and not d.startswith('.')]

        folder_has_supported = False
        unsupported_in_folder = []

        for filename in files:
            ext = os.path.splitext(filename)[1].lower()
            # .part: téléchargement Telegram encore en cours (voir
            # download_channel_file_background) - ni supporté ni "incompatible", juste
            # pas encore fini, ignoré entièrement ici.
            if ext == '.part':
                continue
            if ext not in supported_extensions:
                unsupported_in_folder.append(filename)
                continue
            folder_has_supported = True
            filepath = os.path.join(root, filename)
            if nested_pack:
                # A pack with child folders is never auto-imported: its parent title
                # is not reliable evidence that every child belongs to this series.
                from .import_history import mark_import_file_manual
                mark_import_file_manual(filepath)
                manual_override_filepaths.add(filepath)
            _append_scanned_file(
                filepath, import_root, filename, destination, scanner,
                manual_override_filepaths, import_config, files_found,
                pack_download_id=download['id'], validate_file=validate_files,
                manual_destinations=manual_destinations
            )

        if not folder_has_supported and len(unsupported_in_folder) >= 5:
            sample_extensions = sorted({
                os.path.splitext(f)[1].lower() or '(sans extension)'
                for f in unsupported_in_folder
            })
            incompatible_folders.append({
                'folder_name': os.path.basename(root),
                'relative_path': os.path.relpath(root, import_root),
                'folder_path': root,
                'import_root': import_root,
                'file_count': len(unsupported_in_folder),
                'sample_extensions': sample_extensions[:5],
                'pack_download_id': download['id'],
            })


def _exclude_terminal_without_manual_override(files_found):
    # Un pack clos trop tôt (ou dont des tomes sont arrivés après coup) garde ses fichiers
    # non traités visibles: les fichiers déjà finalisés sont retirés juste après par
    # _exclude_finalized_import_files, il ne reste donc que ceux qui attendent un import.
    return [
        item for item in files_found
        if item.get('manual_override')
        or (item.get('destination') or {}).get('is_pack_download')
        or (item.get('destination') or {}).get('download_status') not in ('imported', 'skipped')
    ]


def download_created_after(tracking_id, timestamp):
    """True si le téléchargement suivi a été lancé après `timestamp` (UTC, secondes): un
    fichier déjà traité qui revient sous le même nom dans un téléchargement plus récent est
    un retéléchargement (remplacement d'un fichier corrompu, album supprimé puis repris...),
    donc un nouveau fichier à importer - pas une copie revenue d'un import passé."""
    import calendar
    if tracking_id is None or timestamp is None:
        return False
    conn = None
    try:
        conn = sqlite3.connect(current_app.config['DATABASE'], timeout=30.0)
        row = conn.execute('SELECT created_at FROM active_downloads WHERE id = ?', (tracking_id,)).fetchone()
        if not row or not row[0]:
            return False
        return calendar.timegm(time.strptime(str(row[0])[:19], '%Y-%m-%d %H:%M:%S')) > timestamp
    except (sqlite3.Error, ValueError, TypeError):
        return False
    finally:
        if conn:
            conn.close()


def _finalized_times(finalized):
    """Accepte un ensemble de chemins (date inconnue: toujours considéré traité) ou un
    dictionnaire {chemin: horodatage} (voir get_finalized_import_source_times)."""
    return finalized if isinstance(finalized, dict) else {path: None for path in finalized or ()}


def _exclude_finalized_import_files(files_found, finalized):
    'Hide files already recorded as successfully imported or skipped (except re-downloads).'
    times = _finalized_times(finalized)
    kept = []
    for item in files_found:
        path = item.get('filepath')
        if path in times:
            destination = item.get('destination') or {}
            tracking_id = destination.get('tracking_id') or item.get('pack_download_id')
            if not download_created_after(tracking_id, times[path]):
                continue
        kept.append(item)
    return kept


def _exclude_finalized_pending_downloads(pending_downloads, finalized):
    'Hide pending rows whose source filename has a terminal import-history result.'
    import calendar
    latest_by_name = {}
    for path, finished_at in _finalized_times(finalized).items():
        if not path:
            continue
        name = os.path.basename(path)
        previous = latest_by_name.get(name, 0)
        latest_by_name[name] = None if finished_at is None or previous is None else max(previous, finished_at)
    kept = []
    for item in pending_downloads:
        name = os.path.basename(str(item.get('title') or ''))
        if name in latest_by_name:
            finished_at = latest_by_name[name]
            # Un téléchargement lancé après cet import est un retéléchargement: il reste visible.
            try:
                created = calendar.timegm(time.strptime(str(item.get('created_at') or '')[:19], '%Y-%m-%d %H:%M:%S'))
            except (TypeError, ValueError):
                created = None
            if finished_at is None or created is None or created <= finished_at:
                continue
        kept.append(item)
    return kept


def _terminal_download_has_finalized_sibling(path, finalized_source_paths):
    folder = os.path.realpath(path if os.path.isdir(path) else os.path.dirname(path))
    prefix = folder.rstrip(os.sep) + os.sep
    return any(os.path.realpath(source).startswith(prefix) for source in finalized_source_paths if source)


def _destination_from_download(download):
    """Destination d'un fichier connu pour appartenir à `download` (ligne
    get_trackable_active_downloads), avec le type suivi (intégrale, HS, épisode) et
    « Remplacer quand même »."""
    return _build_active_download_destination(
        download['series_id'], download.get('volume_number'), download['id'],
        force_replace=download.get('force_replace', False),
        is_integral=download.get('is_integral', False), integral_number=download.get('integral_number'),
        is_hs=download.get('is_hs', False), hs_number=download.get('hs_number'),
        is_episode=download.get('is_episode', False), episode_number=download.get('episode_number'),
    )


def _recorded_top_exists(root, top, supported_extensions):
    """Le premier élément d'un chemin enregistré est présent sous `root`, tel quel, renommé
    avec son extension (add_missing_download_extensions) ou extrait dans un dossier du même
    nom (_extract_archive_containers)."""
    path = os.path.join(root, top)
    if os.path.lexists(path):
        return True
    if any(os.path.isfile(path + ext) for ext in supported_extensions):
        return True
    stem, ext = os.path.splitext(path)
    return ext.lower() in _ARCHIVE_EXTENSIONS and os.path.isdir(stem)


def index_recorded_download_files(downloads, recorded_files, import_roots, supported_extensions):
    """Fichiers attendus de chaque téléchargement dont le client a donné la liste exacte
    (voir record_client_download_files, downloader.py) : le nom du torrent ou des fichiers
    ne sert plus à les retrouver, leur chemin relatif suffit. Partagé par /import et
    l'import automatique pour qu'ils voient exactement les mêmes fichiers.

    Un téléchargement dont aucun fichier n'est encore arrivé sous une racine d'import
    n'est pas indexé : l'ancienne recherche (dossier, nom) reste son repli.

    Retourne {
      'downloads': {id: {'download', 'import_root', 'files': [entrée], 'extracted_dirs',
                         'nested', 'multi'}},
      'by_path': {chemin réel: entrée}, 'extracted_by_dir': {dossier réel: id},
      'covered_tops': {(racine, premier élément du chemin en minuscules): id},
    }
    entrée = {'download', 'filepath', 'filename', 'import_root', 'expected_size',
              'complete', 'multi', 'nested'}."""
    index = {'downloads': {}, 'by_path': {}, 'extracted_by_dir': {}, 'covered_tops': {}}
    for download in downloads or []:
        files = recorded_files.get(download['id']) if recorded_files else None
        if not files:
            continue
        relatives = [f['relative_path'].replace('\\', '/').strip('/') for f in files]
        tops = {rel.split('/')[0] for rel in relatives if rel}
        import_root = next((
            root for root in import_roots
            if any(_recorded_top_exists(root, top, supported_extensions) for top in tops)
        ), None)
        if import_root is None:
            continue
        nested = any(len(rel.split('/')) > 2 for rel in relatives)
        multi = len(relatives) > 1
        info = {'download': download, 'import_root': import_root, 'files': [],
                'extracted_dirs': [], 'nested': nested, 'multi': multi}
        for recorded, rel in zip(files, relatives):
            if not rel:
                continue
            try:
                path = resolve_within(os.path.join(import_root, rel), import_root)
            except UnsafePathError:
                continue
            ext = os.path.splitext(path)[1].lower()
            if ext not in supported_extensions:
                # Fichier enregistré sans extension, renommé depuis (voir
                # add_missing_download_extensions) : même contenu, même taille.
                renamed = next((path + e for e in sorted(supported_extensions) if os.path.isfile(path + e)), None)
                if not renamed:
                    continue
                path, ext = renamed, os.path.splitext(renamed)[1].lower()
            if not os.path.isfile(path):
                # Archive conteneur déjà extraite dans un dossier du même nom (voir
                # _extract_archive_containers) : ce dossier appartient au téléchargement.
                stem_dir = os.path.splitext(path)[0]
                if ext in _ARCHIVE_EXTENSIONS and os.path.isdir(stem_dir):
                    real_dir = os.path.realpath(stem_dir)
                    info['extracted_dirs'].append(real_dir)
                    index['extracted_by_dir'][real_dir] = download['id']
                    if '/' not in rel:
                        index['covered_tops'][(import_root, os.path.basename(stem_dir).strip().lower())] = download['id']
                continue
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            expected = recorded.get('size')
            entry = {
                'download': download, 'filepath': path, 'filename': os.path.basename(path),
                'import_root': import_root, 'expected_size': expected,
                'complete': expected is None or size == expected,
                'multi': multi, 'nested': nested,
            }
            info['files'].append(entry)
            index['by_path'][path] = entry
            # Nom réel sur disque (peut différer du nom enregistré après un renommage).
            actual_top = os.path.relpath(path, os.path.realpath(import_root)).split(os.sep)[0]
            index['covered_tops'][(import_root, actual_top.strip().lower())] = download['id']
        for top in tops:
            index['covered_tops'][(import_root, top.strip().lower())] = download['id']
        index['downloads'][download['id']] = info
    return index


def recorded_download_id_for_path(index, filepath):
    """Id du téléchargement indexé auquel appartient `filepath` (fichier listé, ou fichier
    d'une archive extraite), sinon None."""
    real = os.path.realpath(filepath)
    entry = index['by_path'].get(real)
    if entry:
        return entry['download']['id']
    for directory, download_id in index['extracted_by_dir'].items():
        if real.startswith(directory.rstrip(os.sep) + os.sep):
            return download_id
    return None


def path_in_recorded_download_folder(index, import_root, filepath):
    """True si `filepath` se trouve sous un dossier/fichier racine d'un téléchargement
    indexé : seuls les fichiers de sa liste en font partie, le reste est ignoré."""
    top = os.path.relpath(filepath, import_root).split(os.sep)[0].strip().lower()
    return (import_root, top) in index['covered_tops']


def _scan_tracked_import_files(validate_files=True):
    """Cœur de scan_import_directory (voir sa docstring pour le principe: uniquement les
    téléchargements SUIVIS EN BASE, jamais de matching flou par titre/dossier) - factorisé
    pour être appelé aussi par GET /api/import/pending-count (badge de la sidebar). "oui
    mais ce n'est pas ce que import affiche. il faut que ce soit la meme chose" - le badge
    comptait auparavant TOUS les fichiers d'extension supportée présents sur le disque, un
    simple os.walk sans passer par cette logique de matching - un chiffre plus grand et
    incohérent avec /import, qui n'affiche QUE les fichiers rattachables à un
    active_downloads suivi. Ne fait PAS l'extraction d'archives-conteneurs
    (_extract_archive_containers) ni le nettoyage des caches de validation/taille: ce sont
    des effets de bord propres à une vraie visite de la page /import, pas souhaitables à
    chaque sondage du badge (toutes les 60s, depuis n'importe quelle page)."""
    scanner = LibraryScanner()
    import_config = load_library_import_config()
    supported_extensions = set(import_config.get(
        'monitored_extensions', ['.cbz', '.cbr', '.zip', '.rar', '.pdf']
    ))

    from blueprints.missing_monitor.downloader import (
        get_trackable_active_downloads, prepare_trackable_downloads_for_matching,
    )
    tracked_rows = get_trackable_active_downloads(include_terminal=True)
    if not tracked_rows:
        # Aucun suivi éligible en base : aucun fichier du disque ne peut devenir un
        # import. Éviter de charger l'index Telegram et de parcourir les montages.
        from .import_history import persist_discovered_import_items
        readable_roots = [root for root in current_app.config['IMPORT_DIRECTORIES'] if os.path.isdir(root)]
        persist_discovered_import_items([], scanned_roots=readable_roots)
        return [], []

    from .import_history import (
        get_finalized_import_source_paths,
        get_manual_override_filepaths,
        get_manual_override_destinations,
    )
    manual_override_filepaths = get_manual_override_filepaths()
    manual_destinations = get_manual_override_destinations()
    finalized_source_paths = get_finalized_import_source_paths()

    manually_tracked_ids = {
        destination.get('tracking_id') for destination in manual_destinations.values()
        if destination.get('tracking_id') is not None
    }
    # Les ~900 téléchargements individuels déjà importés n'ont plus de fichier à
    # découvrir. Garder les packs terminaux (un membre peut subsister) et les
    # assignations manuelles explicites, puis normaliser seulement ces candidats.
    trackable_downloads = prepare_trackable_downloads_for_matching([
        row for row in tracked_rows
        if row.get('download_status') not in ('imported', 'skipped')
        or row.get('is_pack') or row['id'] in manually_tracked_ids
    ])

    # L'affichage courant lit le nom réel du torrent conservé en base par le
    # planificateur. Une requête HTTP lente ou indisponible chez qBittorrent ne doit
    # plus bloquer la page Import lorsqu'aucun téléchargement n'est en cours.
    torrent_names_by_hash = {
        d['client_item_id'].lower(): d['client_item_name']
        for d in trackable_downloads
        if d.get('client') == 'qbittorrent' and d.get('client_item_id') and d.get('client_item_name')
    }
    if validate_files:
        from blueprints.qbittorrent.routes import get_qbittorrent_torrent_names
        qbittorrent_hashes = {
            d['client_item_id'] for d in trackable_downloads
            if d.get('client') == 'qbittorrent' and d.get('client_item_id')
        }
        torrent_names_by_hash.update(get_qbittorrent_torrent_names(qbittorrent_hashes))

    # Identité de dossier -> téléchargement suivi (voir _resolve_download_folder_identity)
    # - le plus récent gagne en cas de collision (trackable_downloads déjà trié
    # created_at DESC, voir get_trackable_active_downloads).
    downloads_by_folder_name = {}
    for d in trackable_downloads:
        for identity in _download_folder_identities(d, torrent_names_by_hash):
            downloads_by_folder_name.setdefault(identity, d)

    files_found = []
    incompatible_folders = []
    scanned_roots = []

    # Liste exacte des fichiers donnée par le client (voir index_recorded_download_files):
    # prime sur toute correspondance de dossier ou de nom pour ces téléchargements.
    from blueprints.missing_monitor.downloader import get_recorded_download_files
    recorded_index = index_recorded_download_files(
        trackable_downloads,
        get_recorded_download_files([d['id'] for d in trackable_downloads]),
        [root for root in current_app.config['IMPORT_DIRECTORIES'] if os.path.isdir(root)],
        supported_extensions,
    )
    name_match_downloads = [d for d in trackable_downloads if d['id'] not in recorded_index['downloads']]
    emitted_recorded_ids = set()

    # Un seul listage NON récursif par répertoire surveillé (pas d'os.walk global) -
    # chaque entrée est soit le dossier d'un téléchargement suivi (repli sur son
    # contenu complet, voir _collect_download_folder_files), soit un fichier isolé
    # devant matcher un téléchargement suivi PAR NOM DE FICHIER exact
    # (find_active_download_destination - aMule/Telegram ne créent pas toujours un
    # dossier conteneur). Tout le reste (dossier/fichier non rattachable à aucune
    # ligne active_downloads) est ignoré, jamais signalé.
    for import_path in current_app.config['IMPORT_DIRECTORIES']:
        if not os.path.isdir(import_path):
            continue
        try:
            entries = list(os.scandir(import_path))
        except OSError:
            continue
        scanned_roots.append(import_path)

        for entry in entries:
            if entry.name.startswith('.'):
                continue

            recorded_id = recorded_index['covered_tops'].get((import_path, entry.name.strip().lower()))
            if recorded_id is not None:
                if recorded_id in emitted_recorded_ids:
                    continue
                emitted_recorded_ids.add(recorded_id)
                info = recorded_index['downloads'][recorded_id]
                download = info['download']
                if (download.get('download_status') in ('imported', 'skipped')
                        and not _terminal_download_has_finalized_sibling(entry.path, finalized_source_paths)):
                    continue
                destination = _destination_from_download(download)
                if destination and (download.get('is_pack') or info['multi']):
                    destination['is_pack_download'] = True
                for recorded_file in info['files']:
                    # Copie locale pas finie (Syncthing...) : la ligne de téléchargement
                    # affiche déjà son avancement, le fichier n'est pas encore importable.
                    if not recorded_file['complete']:
                        continue
                    if info['nested']:
                        from .import_history import mark_import_file_manual
                        mark_import_file_manual(recorded_file['filepath'])
                        manual_override_filepaths.add(recorded_file['filepath'])
                    _append_scanned_file(
                        recorded_file['filepath'], import_path, recorded_file['filename'], destination, scanner,
                        manual_override_filepaths, import_config, files_found,
                        pack_download_id=download['id'], validate_file=validate_files,
                        manual_destinations=manual_destinations
                    )
                for extracted_dir in info['extracted_dirs']:
                    _collect_download_folder_files(
                        extracted_dir, import_path, download, destination, scanner,
                        supported_extensions, manual_override_filepaths,
                        import_config, files_found, incompatible_folders,
                        validate_files=validate_files, manual_destinations=manual_destinations
                    )
                if not info['files'] and not info['extracted_dirs'] and entry.is_dir():
                    # Liste du client sans aucun fichier importable (dossier d'images en vrac):
                    # le dossier est parcouru quand même pour être signalé comme incompatible
                    # plutôt que d'être ignoré en silence, annoncé « import automatique sous peu ».
                    _collect_download_folder_files(
                        entry.path, import_path, download, destination, scanner,
                        supported_extensions, manual_override_filepaths,
                        import_config, files_found, incompatible_folders,
                        validate_files=validate_files, manual_destinations=manual_destinations
                    )
                continue

            if entry.is_dir():
                download = downloads_by_folder_name.get(entry.name.strip().lower())
                if not download:
                    continue
                if (download.get('download_status') in ('imported', 'skipped')
                        and not _terminal_download_has_finalized_sibling(entry.path, finalized_source_paths)):
                    continue
                # Même destination que les autres chemins (type HS/intégrale/épisode suivi,
                # « Remplacer quand même ») : sans ces drapeaux, un hors-série suivi passait
                # en « Tome manquant » et un remplacement voulu était jeté comme doublon.
                destination = _destination_from_download(download)
                if destination and download.get('is_pack'):
                    destination['is_pack_download'] = True
                first_new = len(files_found)
                _collect_download_folder_files(
                    entry.path, import_path, download, destination, scanner,
                    supported_extensions, manual_override_filepaths,
                    import_config, files_found, incompatible_folders,
                    validate_files=validate_files, manual_destinations=manual_destinations
                )
                _hold_files_scheduler_cannot_attach(
                    files_found[first_new:], entry.name, download, name_match_downloads, torrent_names_by_hash)
            elif entry.is_file():
                ext = os.path.splitext(entry.name)[1].lower()
                if ext == '.part' or ext not in supported_extensions:
                    continue
                match = find_active_download_destination(entry.name, name_match_downloads)
                torrent_download = None
                if not match:
                    torrent_download = downloads_by_folder_name.get(entry.name.strip().lower())
                    if torrent_download:
                        match = _destination_from_download(torrent_download)
                if not match:
                    continue
                first_new = len(files_found)
                _append_scanned_file(
                    entry.path, import_path, entry.name, match, scanner,
                    manual_override_filepaths, import_config, files_found,
                    pack_download_id=match.get('tracking_id'),
                    validate_file=validate_files, manual_destinations=manual_destinations
                )
                if torrent_download:
                    _hold_files_scheduler_cannot_attach(
                        files_found[first_new:], entry.name, torrent_download,
                        name_match_downloads, torrent_names_by_hash)

    # CBZ créés depuis « Voir le contenu » (voir package_import_archive_folders): vivent hors
    # des répertoires d'import et ne sont listés que tant qu'ils attendent une validation
    # manuelle.
    if os.path.isdir(_PACKAGE_TEMP_DIR):
        for entry in os.scandir(_PACKAGE_TEMP_DIR):
            if (entry.is_file() and os.path.splitext(entry.name)[1].lower() in supported_extensions
                    and os.path.realpath(entry.path) in manual_override_filepaths):
                packaged_path = os.path.realpath(entry.path)
                _append_scanned_file(
                    packaged_path, _PACKAGE_TEMP_DIR, entry.name, None, scanner,
                    manual_override_filepaths, import_config, files_found,
                    pack_download_id=(manual_destinations.get(packaged_path) or {}).get('pack_download_id'),
                    validate_file=validate_files, manual_destinations=manual_destinations
                )

    files_found = _exclude_terminal_without_manual_override(files_found)
    from .import_history import get_finalized_import_source_times
    files_found = _exclude_finalized_import_files(files_found, get_finalized_import_source_times())
    from .import_history import persist_discovered_import_items
    persist_discovered_import_items(files_found, scanned_roots=scanned_roots)
    return files_found, incompatible_folders


@library_bp.route('/api/import/scan', methods=['POST'])
def scan_import_directory():
    """Scanne les téléchargements SUIVIS EN BASE (active_downloads) pour trouver les
    fichiers à importer - "scanner the files on the disk is a mess. remove it. scanner
    will only reload the database. simple as that": remplace l'ancien os.walk() global
    sur tout l'arbre + matching flou par titre/dossier (source d'une longue série de bugs
    cette session - fichiers non regroupés, dossiers imbriqués ignorés, faux
    positifs/négatifs de matching) par une lecture pilotée par la base. Pour CHAQUE
    téléchargement suivi (get_trackable_active_downloads), on résout son dossier RÉEL
    connu (voir _resolve_download_folder_identity) et on ne liste QUE ce dossier - aucune
    tentative de deviner la série d'un fichier qui n'est pas déjà rattaché à une ligne
    active_downloads. Un fichier/dossier jamais suivi par cette app n'apparaît plus du
    tout sur /import (choix explicite confirmé par l'utilisateur, conséquence assumée).

    Le scheduler périodique (blueprints/library/scheduler.py, import automatique
    aMule/qBittorrent/rTorrent/Deluge sans intervention) garde pour l'instant sa propre
    implémentation (fuzzy matching inclus) - seule CETTE route (/api/import/scan, ce que
    l'utilisateur voit réellement sur /import) est concernée par cette réécriture."""
    try:
        # Extraire tout .zip/.rar-conteneur AVANT le scan - ce qu'il contenait apparaît
        # alors comme des fichiers normaux dans files_found, pas l'archive elle-même. Ne
        # fait AUCUN matching de série - une extraction pure. Effet de bord (supprime
        # l'archive d'origine une fois extraite) volontairement absent de
        # _scan_tracked_import_files, réutilisée aussi par le badge sondé toutes les 60s
        # depuis n'importe quelle page - pas le bon endroit pour déclencher ça.
        import_directories = current_app.config.get('IMPORT_DIRECTORIES')
        if not import_directories:
            return jsonify({'success': False, 'error': 'Répertoires d’import non configurés'}), 400
        _extract_archive_containers(import_directories)

        files_found, incompatible_folders = _scan_tracked_import_files()

        # Le fichier est relié à active_downloads par destination.tracking_id. Un pack,
        # une extraction ou un renommage peut avoir un nom différent du titre suivi.
        try:
            from blueprints.missing_monitor.downloader import clear_pending_downloads_by_tracking_ids
            # Un fichier encore partiel (copie Syncthing en cours) ne termine pas le suivi :
            # sinon /import affichait le pack « Copie terminée » en plus de la ligne du
            # torrent qui télécharge encore (« 3 lignes alors qu'il y a 2 torrents »).
            tracking_ids = [(f.get('destination') or {}).get('tracking_id') for f in files_found
                            if not f.get('download_incomplete')]
            clear_pending_downloads_by_tracking_ids(tracking_ids)
        except Exception as e:
            print(f"✗ Erreur nettoyage téléchargements en attente: {e}")

        # _import_file_validity_cache (voir plus haut) n'était jamais purgé - un fichier
        # importé/supprimé, ou dont la taille change encore pendant le téléchargement,
        # laissait derrière lui une entrée orpheline pour toujours (clé (filepath, taille)
        # jamais revisitée). Un process au long cours sur un répertoire d'import actif
        # grossissait ce dict sans limite. Ce scan est le point de passage obligé pour
        # tout fichier encore surveillé - ne garder que les clés dont le filepath est
        # toujours présent dans files_found suffit à le maintenir auto-purgé.
        still_present = {f['filepath'] for f in files_found}
        with _import_cache_lock:
            for cache_key in [k for k in _import_file_validity_cache if k[0] not in still_present]:
                del _import_file_validity_cache[cache_key]
            # Même purge pour _import_file_size_history (voir son commentaire) - un fichier
            # importé/supprimé n'a plus besoin d'y garder la taille de son dernier scan.
            for path in [p for p in _import_file_size_history if p not in still_present]:
                del _import_file_size_history[path]

        return jsonify({
            'success': True,
            'files': files_found,
            'count': len(files_found),
            'incompatible_folders': incompatible_folders
        })

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': error_message(e)}), 500


@library_bp.route('/api/import/validation', methods=['GET'])
def import_validation_items():
    """Return import entries that still require a user's decision.

    This is read-only: unlike /api/import/scan it does not extract archives or
    clear pending-download rows. The Import page remains the place where the
    actual assignment, corruption override, packaging, or deletion is done.
    """
    try:
        files, incompatible_folders = _scan_tracked_import_files()
        items = []
        for file in files:
            destination = file.get('destination') or {}
            parsed = file.get('parsed') or {}
            reason = None
            kind = None
            if file.get('validation_error') and not file.get('forceImport'):
                kind, reason = 'corrupt', file['validation_error']
            elif parsed.get('tracked_volume_conflict') is not None:
                kind = 'volume_conflict'
                reason = 'Le type ou numéro du fichier ne correspond pas au volume recherché.'
            elif not destination:
                kind, reason = 'unassigned', 'Aucune série ou bibliothèque assignée.'
            elif not destination.get('volume_id') and not parsed.get('is_oneshot'):
                kind, reason = 'missing_volume', 'Série trouvée, mais tome à confirmer.'
            if kind:
                items.append({
                    'kind': kind, 'filename': file.get('filename'),
                    'client': file.get('client'), 'reason': reason,
                    'relative_path': file.get('relative_path'),
                    'import_root': file.get('import_root'),
                })
        folders = [{
            'kind': 'packaging', 'filename': folder.get('folder_name') or folder.get('relative_path'),
            'reason': 'Dossier incompatible nécessitant un choix de regroupement.',
            'relative_path': folder.get('relative_path'), 'import_root': folder.get('import_root'),
        } for folder in incompatible_folders]
        return jsonify({'success': True, 'items': items + folders})
    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e)}), 500


@library_bp.route('/api/import/progress', methods=['GET'])
def import_progress():
    """Fichiers réclamés par l'import à cet instant, pour la page /import (sondée toutes
    les 5 s). Lecture seule en base, sans scan disque ni sondage des clients : la page ne
    recharge /api/import/state que lorsque cet ensemble change (import démarré ou fini)."""
    from .import_history import get_claimed_import_filepaths, get_currently_processing_file
    return jsonify({
        'success': True,
        'importing_filepaths': get_claimed_import_filepaths(),
        'currently_processing': get_currently_processing_file(),
        'import_paused': import_control.is_paused(),
    })


def _download_source_links(tracking_ids):
    """« cliquer sur le type pour accéder à la source du téléchargement » : page d'origine
    (fiche du torrent sur l'indexeur, post Telegram, fil EBDZ...) de chaque téléchargement
    suivi, enregistrée à l'envoi dans missing_volume_downloads.source_link. Repli Telegram
    sur active_downloads.channel/message_id. Seuls les liens http(s) sont renvoyés."""
    ids = sorted({int(t) for t in tracking_ids if isinstance(t, int) or (isinstance(t, str) and t.isdigit())})
    if not ids:
        return {}
    links = {}
    try:
        conn = sqlite3.connect(current_app.config['DATABASE'], timeout=30.0)
        try:
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                marks = ','.join('?' * len(chunk))
                for tracking_id, link in conn.execute(
                        f"SELECT tracking_id, source_link FROM missing_volume_downloads "
                        f"WHERE tracking_id IN ({marks}) AND source_link IS NOT NULL AND source_link != '' "
                        f"ORDER BY id", chunk):
                    links[str(tracking_id)] = link
                for tracking_id, channel, message_id in conn.execute(
                        f"SELECT id, channel, message_id FROM active_downloads "
                        f"WHERE id IN ({marks}) AND client = 'telegram' AND channel IS NOT NULL AND message_id IS NOT NULL",
                        chunk):
                    if str(tracking_id) not in links:
                        name = str(channel).lstrip('@')
                        if name and all(c.isalnum() or c == '_' for c in name):
                            links[str(tracking_id)] = f"https://t.me/{name}/{int(message_id)}"
        finally:
            conn.close()
    except Exception as exc:
        print(f"⚠️ Liens source des téléchargements indisponibles: {exc}")
    return {k: v for k, v in links.items() if str(v).lower().startswith(('https://', 'http://'))}


_SOURCE_HOST_LABELS = {
    't.me': 'Telegram', 'ebdz.net': 'EBDZ', 'vk.com': 'VK', 'yggreborn.org': 'YGG',
    'yggtorrent': 'YGG', 'tr4ker.net': 'Tr4ker', 'c411.org': 'C411',
    'theoldschool.cc': 'TheOldSchool', 'torr9.net': 'Torr9', 'v3x.club': 'V3X',
    'gemini-tracker.org': 'Gemini', 'annas-archive': "Anna's Archive",
}


def download_source_label(url):
    """« au lieu de mettre ouvrir la source, mets le nom de la source » : nom lisible
    (YGG, Tr4ker, Telegram @canal...) déduit de l'hôte du lien source."""
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(str(url))
    except ValueError:
        return None
    host = (parts.hostname or '').lower()
    if host.startswith('www.'):
        host = host[4:]
    if not host:
        return None
    if host == 't.me':
        channel = parts.path.strip('/').split('/')[0]
        return f'Telegram @{channel}' if channel else 'Telegram'
    for key, label in _SOURCE_HOST_LABELS.items():
        if host == key or host.startswith(key + '.') or host.endswith('.' + key):
            return label
    name = host.split('.')[-2] if '.' in host else host
    return name[:1].upper() + name[1:]


def _download_client_urls():
    """« un lien pour la source et un lien pour le logiciel de download » : interface web
    de chaque client de téléchargement activé (adresse et port uniquement, jamais les
    identifiants)."""
    from urllib.parse import urlsplit
    urls = {}

    def web_url(url, port):
        url = str(url or '').strip().rstrip('/')
        if not url.lower().startswith(('http://', 'https://')):
            return None
        try:
            parts = urlsplit(url)
            port = int(port) if port else None
        except (ValueError, TypeError):
            return None
        if port and not parts.port and not (parts.scheme == 'https' and port == 443) \
                and not (parts.scheme == 'http' and port == 80):
            url = f"{parts.scheme}://{parts.hostname}:{port}{parts.path}"
        return url

    loaders = (
        ('qbittorrent', 'blueprints.qbittorrent.routes', 'load_qbittorrent_config'),
        ('deluge', 'blueprints.deluge.routes', 'load_deluge_config'),
        ('rtorrent', 'blueprints.rtorrent.routes', 'load_rtorrent_config'),
    )
    import importlib
    for client, module, loader in loaders:
        try:
            config = getattr(importlib.import_module(module), loader)() or {}
            if config.get('enabled'):
                url = web_url(config.get('url'), config.get('port'))
                if url:
                    urls[client] = url
        except Exception as exc:
            print(f"⚠️ Adresse {client} indisponible: {exc}")
    try:
        from blueprints.emule.routes import load_emule_config
        config = load_emule_config() or {}
        host = str(config.get('host') or '').strip()
        if config.get('enabled', True) and host and config.get('port'):
            url = web_url(host if '://' in host else f"http://{host}", config.get('port'))
            if url:
                urls['amule'] = url
    except Exception as exc:
        print(f"⚠️ Adresse aMule indisponible: {exc}")
    return urls


@library_bp.route('/api/import/state', methods=['GET'])
def import_state_snapshot():
    """Retourne un instantané faisant autorité pour la page /import.

    L'ancienne page assemblait dans le navigateur trois réponses indépendantes : les
    éléments en direct du client, les lignes ``active_downloads`` et un scan du système
    de fichiers mis en cache séparément. Une ligne pouvait donc afficher un pourcentage
    récent à côté d'un album ou d'un statut ancien. Cette route compose côté serveur le
    scan et l'état du client/de la base, puis les renvoie avec un seul horodatage. Le
    scan est volontairement limité aux téléchargements suivis par
    ``_scan_tracked_import_files`` ; les fichiers sans rapport présents sur le point de
    montage d'import ne sont jamais exposés.
    """
    try:
        # UI polling must never decompress archives or open PDFs. Explicit scan,
        # validation and the isolated import worker retain the integrity checks.
        files, incompatible_folders = _scan_tracked_import_files(validate_files=False)

        # La présence d'un fichier suivi sur le disque est la transition de référence
        # entre téléchargement et prêt. Utiliser l'identifiant de suivi exact fourni
        # par le scan, jamais une correspondance approximative sur le nom, et effectuer
        # cette étape avant de lire l'instantané final afin que ses lignes en attente
        # correspondent au même instant.
        tracking_ids = [
            (f.get('destination') or {}).get('tracking_id')
            for f in files
            if not f.get('download_incomplete')
        ]
        try:
            from blueprints.missing_monitor.downloader import clear_pending_downloads_by_tracking_ids
            clear_pending_downloads_by_tracking_ids(tracking_ids)
        except Exception as exc:
            print(f"✗ Erreur transition téléchargement prêt: {exc}")

        # Le scan a été effectué juste avant la transition ci-dessus ; sa copie du champ
        # destination indique donc encore ``pending``. Refléter la transition exacte dans
        # cette même réponse au lieu de faire attendre le navigateur pour un autre scan.
        for file in files:
            destination = file.get('destination') or {}
            if destination.get('download_status') == 'pending':
                destination['download_status'] = 'completed'

        from blueprints.activity.routes import activity_status
        activity_response = activity_status()
        activity_data = activity_response.get_json() or {}
        if not activity_data.get('success'):
            return jsonify({
                'success': False,
                'error': activity_data.get('error', 'Statut des téléchargements indisponible')
            }), 502

        # "even if the process is stuck I should still be able to see the current
        # download" - fichier réellement en train d'être traité par _execute_import_batch
        # à cet instant précis (voir get_currently_processing_file, import_history.py),
        # distinct du badge générique "Import en cours" déjà affiché sur tous les
        # fichiers d'un batch en vol (voir statusBadge, import.js) - celui-ci ne dit
        # jamais LEQUEL est le fichier actif ni depuis combien de temps.
        from .import_history import (
            get_claimed_import_filepaths, get_currently_processing_file,
            get_waiting_import_snapshot,
        )
        currently_processing = get_currently_processing_file()
        importing_filepaths = get_claimed_import_filepaths()
        waiting_snapshot = get_waiting_import_snapshot()

        from .import_history import get_finalized_import_source_paths
        from .import_history import get_finalized_import_source_times
        finalized_source_paths = get_finalized_import_source_times()
        pending = _exclude_finalized_pending_downloads(
            activity_data.get('pending', []), finalized_source_paths
        )
        pending_ids = {item.get('id') for item in pending}
        completed_pending_ids = [
            item_id for item_id in activity_data.get('completed_pending_ids', [])
            if item_id in pending_ids
        ]

        source_ids = [item.get('id') for item in pending]
        source_ids += [item.get('tracking_id') for client in activity_data.get('clients', [])
                       for item in client.get('items', [])]
        source_ids += [(f.get('destination') or {}).get('tracking_id') or f.get('pack_download_id') for f in files]
        source_links = _download_source_links(source_ids)

        return jsonify({
            'success': True,
            'snapshot_at': time.time(),
            'source_links': source_links,
            'source_labels': {k: download_source_label(v) for k, v in source_links.items()},
            'client_urls': _download_client_urls(),
            'clients': activity_data.get('clients', []),
            'pending': pending,
            'completed_pending_ids': completed_pending_ids,
            'files': files,
            'incompatible_folders': incompatible_folders,
            'currently_processing': currently_processing,
            'import_paused': import_control.is_paused(),
            'importing_filepaths': importing_filepaths,
            'waiting_file_count': waiting_snapshot['waiting_file_count'],
            'awaiting_discovery_count': waiting_snapshot['awaiting_discovery_count'],
        })
    except Exception as exc:
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': 'Erreur interne'}), 500


@library_bp.route('/api/import/file', methods=['DELETE'])
def delete_import_file():
    """Supprime définitivement un fichier des répertoires d'import surveillés (aMule/torrents)
    - "si dans la page import il y a des fichiers non importés clique supprimer doit
    supprimer dans le client de telechargement et les fichiers du dossier de
    telechargement" (order.md): tente D'ABORD de retrouver ce fichier chez son client
    (aMule sans ambiguïté ; 'torrent' reste partagé entre qBittorrent/rTorrent/Deluge, voir
    CLAUDE.md - les trois sont essayés) pour l'annuler, puis supprime le fichier local dans
    tous les cas (best-effort: rien à annuler côté client - déjà terminé, ou pas retrouvé -
    n'empêche jamais la suppression locale demandée)."""
    data = request.get_json() or {}
    import_root = data.get('import_root', '')
    relative_path = data.get('relative_path', '')
    filename = data.get('filename', '')
    client = data.get('client', '')

    if not import_root or not relative_path:
        return jsonify({'error': 'import_root et relative_path requis'}), 400

    import_directories = _allowed_import_roots()
    import_root = configured_root(import_root, import_directories)
    if import_root is None:
        return jsonify({'error': "Répertoire d'import non autorisé"}), 403

    try:
        filepath = resolve_within(os.path.join(import_root, relative_path), import_root)
    except UnsafePathError:
        return jsonify({'error': 'Chemin de fichier invalide'}), 403

    if not os.path.isfile(filepath):
        return jsonify({'error': 'Fichier introuvable'}), 404

    cancelled_at_client = False
    if filename and client in ('amule', 'torrent'):
        try:
            import requests
            from blueprints.activity.routes import _CLIENT_STATUS_FNS, _CLIENT_REMOVE_URLS
            from blueprints.missing_monitor.downloader import _filenames_match
            candidates = ['amule'] if client == 'amule' else ['qbittorrent', 'rtorrent', 'deluge']
            for candidate in candidates:
                status = _CLIENT_STATUS_FNS[candidate]()
                match = next((i for i in (status or {}).get('items', []) if _filenames_match(i['name'], filename)), None)
                if match and match.get('id'):
                    resp = requests.post(_CLIENT_REMOVE_URLS[candidate], json={'id': match['id']}, timeout=15)
                    if resp.status_code == 200 and resp.json().get('success'):
                        cancelled_at_client = True
                        break
        except Exception as e:
            print(f"Erreur annulation téléchargement client pour '{filename}': {e}")

    try:
        os.remove(filepath)
        cleanup_empty_directories(import_root)
        from .import_history import mark_import_item_unavailable
        mark_import_item_unavailable(filepath)
        return jsonify({'success': True, 'cancelled_at_client': cancelled_at_client})
    except OSError as e:
        return jsonify({'error': error_message(e)}), 500


@library_bp.route('/api/import/archive-content', methods=['GET'])
def list_import_archive_content():
    """Liste une archive en lecture seule (bouton « Voir le contenu » de /import), sans
    extraction ni modification."""
    import_root = request.args.get('import_root', '')
    relative_path = request.args.get('relative_path', '')
    if not import_root or not relative_path:
        return jsonify({'error': 'import_root et relative_path requis'}), 400
    roots = [d for d in current_app.config['IMPORT_DIRECTORIES'] if os.path.realpath(d) != '/downloads/torrents']
    root = configured_root(import_root, roots)
    if root is None:
        return jsonify({'error': "Répertoire d'import non autorisé"}), 403
    try:
        filepath = resolve_within(os.path.join(root, relative_path), root)
    except UnsafePathError:
        return jsonify({'error': 'Chemin de fichier invalide'}), 403
    if not os.path.isfile(filepath):
        return jsonify({'error': 'Archive introuvable'}), 404
    try:
        result = list_archive_members(filepath)
    except Exception as exc:
        return jsonify({'error': error_message(exc)}), 422
    result['filename'] = os.path.basename(filepath)
    return jsonify({'success': True, **result})


# Dans le volume de données (persistant), hors de tout répertoire d'import: un redéploiement ne doit
# pas faire perdre les CBZ empaquetés avant leur import.
_PACKAGE_TEMP_DIR = '/app/data/package-temp'


def _allowed_import_roots():
    """Répertoires d'import configurés + dossier privé des CBZ empaquetés depuis une archive
    (« Voir le contenu »): ces CBZ s'importent, se convertissent et se suppriment comme
    n'importe quel fichier d'import."""
    return list(current_app.config['IMPORT_DIRECTORIES']) + [_PACKAGE_TEMP_DIR] + _series_upload_roots()


@library_bp.route('/api/import/archive-package-folders', methods=['POST'])
def package_import_archive_folders():
    """Empaquette en CBZ les dossiers cochés dans « Voir le contenu ». Les CBZ sont écrits
    dans le système de fichiers privé du conteneur (jamais dans un répertoire d'import
    monté), la source reste intacte, et chaque CBZ est enregistré comme fichier à valider
    à la main - l'utilisateur y assigne ensuite le volume depuis /import."""
    data = request.get_json(silent=True) or {}
    roots = [d for d in current_app.config['IMPORT_DIRECTORIES'] if os.path.realpath(d) != '/downloads/torrents']
    root = configured_root(data.get('import_root', ''), roots)
    if root is None:
        return jsonify({'error': "Répertoire d'import non autorisé"}), 403
    try:
        filepath = resolve_within(os.path.join(root, data.get('relative_path', '')), root)
    except UnsafePathError:
        return jsonify({'error': 'Chemin de fichier invalide'}), 403
    if not os.path.isfile(filepath):
        return jsonify({'error': 'Archive introuvable'}), 404
    os.makedirs(_PACKAGE_TEMP_DIR, exist_ok=True)
    try:
        created = package_zip_folders_to_cbz(filepath, _PACKAGE_TEMP_DIR, data.get('folder_paths'))
    except (ZipConversionError, OSError) as exc:
        return jsonify({'error': error_message(exc)}), 422

    # La série du pack source est reprise, jamais son volume (le numéro dans le nom de
    # l'archive n'a aucun rapport avec l'album de chaque dossier).
    source_destination = None
    try:
        from blueprints.missing_monitor.downloader import get_trackable_active_downloads
        source_destination = find_active_download_destination(
            os.path.basename(filepath), get_trackable_active_downloads(include_failed=True, include_terminal=True)
        )
        if source_destination:
            # Les CBZ créés s'affichent sous le pack (décalés) sans pour autant en clôturer
            # le téléchargement quand l'un d'eux est importé: pack_download_id ≠ tracking_id.
            source_destination['pack_download_id'] = source_destination.get('tracking_id')
            for key in _VOLUME_IDENTITY_FIELDS + ('tracking_id',):
                source_destination.pop(key, None)
            source_destination['is_packaging_source'] = True
    except Exception as exc:
        print(f"Erreur matching série source de l'archive {filepath}: {exc}")

    from .import_history import mark_import_file_manual
    for item in created:
        mark_import_file_manual(item['path'], source_destination)
    return jsonify({'success': True, 'created': created, 'source_destination': source_destination})


@library_bp.route('/api/import/pack/complete', methods=['POST'])
def complete_import_pack():
    """Valide à la main qu'un pack-archive est entièrement traité (ses volumes ont été
    empaquetés puis importés): le téléchargement passe à « imported » et l'archive
    n'apparaît plus dans /import. L'archive n'est jamais supprimée du disque."""
    data = request.get_json(silent=True) or {}
    try:
        download_id = int(data.get('download_id'))
    except (TypeError, ValueError):
        return jsonify({'error': 'download_id requis'}), 400
    paths = data.get('archive_paths') or []
    if not isinstance(paths, list):
        return jsonify({'error': 'archive_paths invalide'}), 400
    try:
        safe_paths = [resolve_within_any(path, _allowed_import_roots()) for path in paths]
    except UnsafePathError:
        return jsonify({'error': 'Chemin hors des répertoires d\'import autorisés'}), 403

    conn = get_db_connection()
    row = conn.execute(
        'SELECT d.is_pack, s.title FROM active_downloads d LEFT JOIN series s ON s.id = d.series_id WHERE d.id = ?',
        (download_id,)).fetchone()
    conn.close()
    if not row:
        return jsonify({'error': 'Téléchargement introuvable'}), 404
    if not row[0]:
        return jsonify({'error': "Ce téléchargement n'est pas un pack"}), 400

    from .import_history import log_import_operation, log_import_file, update_import_operation
    from blueprints.missing_monitor.downloader import mark_download_imported
    operation_id = f'pack-validation-{download_id}-{int(time.time())}'
    log_import_operation(operation_id, 'manual_pack_validation', '', 'completed')
    for path in safe_paths:
        # Une entrée « ignoré avec succès » dans l'historique est ce qui masque un fichier
        # source de la page Import (voir get_finalized_import_source_paths).
        log_import_file(operation_id, os.path.basename(path), path, '', row[1] or '', 'skipped', 'success',
                        'Pack validé manuellement (volumes empaquetés puis importés)')
    # Compteurs de l'opération: sans eux l'historique affiche « Aucun fichier ».
    update_import_operation(operation_id, 'completed', 0, 0, len(safe_paths), 0)
    mark_download_imported(download_id)
    return jsonify({'success': True})


@library_bp.route('/api/import/incompatible-folder/files', methods=['GET'])
def list_incompatible_folder_files():
    """Liste les fichiers d'un dossier de téléchargement "incompatible" (voir
    scan_import_directory, incompatible_folders) - "je voudrais voir les noms des fichiers
    comme ca je peux estimer que faire": jusqu'ici seul un échantillon de 5 extensions
    (sample_extensions) était visible depuis /import, pas de quoi juger si le pack vaut la
    peine d'être récupéré manuellement (ex: repackagé en .cbz) ou simplement supprimé.
    Même validation de chemin que delete_incompatible_folder (lecture seule ici, mais même
    prudence: import_root/relative_path viennent du client)."""
    import_root = request.args.get('import_root', '')
    relative_path = request.args.get('relative_path', '')

    if not import_root or not relative_path:
        return jsonify({'error': 'import_root et relative_path requis'}), 400

    import_directories = current_app.config['IMPORT_DIRECTORIES']
    import_root = configured_root(import_root, import_directories)
    if import_root is None:
        return jsonify({'error': "Répertoire d'import non autorisé"}), 403

    try:
        folder_path = resolve_within(os.path.join(import_root, relative_path), import_root)
    except UnsafePathError:
        return jsonify({'error': 'Chemin de dossier invalide'}), 403
    if folder_path == import_root:
        return jsonify({'error': 'Chemin de dossier invalide'}), 403

    if not os.path.isdir(folder_path):
        return jsonify({'error': 'Dossier introuvable'}), 404

    try:
        entries = sorted(os.listdir(folder_path))
    except OSError as e:
        return jsonify({'error': error_message(e)}), 500

    # Plafonné: certains packs contiennent des centaines de pages scannées individuelles
    # (voir le cas qui a motivé cette fonctionnalité, ~370 .jpg) - au-delà, le nombre total
    # suffit à juger, la liste complète n'apporterait rien de plus qu'un payload énorme.
    LIMIT = 300
    files = [
        {'name': name, 'size': os.path.getsize(os.path.join(folder_path, name))}
        for name in entries[:LIMIT]
        if os.path.isfile(os.path.join(folder_path, name))
    ]
    return jsonify({'success': True, 'files': files, 'total_count': len(entries), 'truncated': len(entries) > LIMIT})


def _resolve_incompatible_folder_path(import_root, relative_path):
    """Valide et résout (import_root, relative_path) fournis par le client vers un chemin
    de dossier réel - factorisé pour convert-to-cbz (preview + exécution), même contrôle
    que list_incompatible_folder_files/delete_incompatible_folder ci-dessus/dessous.
    Retourne (folder_path, None) ou (None, (payload, status)) en cas d'erreur."""
    if not import_root or not relative_path:
        return None, ({'error': 'import_root et relative_path requis'}, 400)

    import_directories = current_app.config['IMPORT_DIRECTORIES']
    import_root_real = configured_root(import_root, import_directories)
    if import_root_real is None:
        return None, ({'error': "Répertoire d'import non autorisé"}, 403)

    try:
        folder_path = resolve_within(os.path.join(import_root_real, relative_path), import_root_real)
    except UnsafePathError:
        return None, ({'error': 'Chemin de dossier invalide'}, 403)
    if folder_path == import_root_real:
        return None, ({'error': 'Chemin de dossier invalide'}, 403)

    if not os.path.isdir(folder_path):
        return None, ({'error': 'Dossier introuvable'}, 404)

    return folder_path, None


# Pages scannées individuellement (.jpg/.jpeg/.png/.webp) - le cas concret qui a motivé
# "incompatible_folders" (voir scan_import_directory) et ce convertisseur : un pack qui
# n'est justement PAS déjà empaqueté en .cbz/.cbr.
_LOOSE_IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp'}

_PAGE_NUMBER_RE = re.compile(r'^(.*?)[\s_.\-]*\(?(\d{1,4})\)?[a-zA-Z]?$')

# Consolidation finale de _group_loose_images_by_album (voir son commentaire "Cubitus
# T22 - 50 couv") - PAS le critère principal de regroupement (voir _numeric_variant_clusters
# ci-dessous pour ça), seulement un signal de fusion en dernier recours entre deux groupes
# déjà formés dont le label mentionne le même numéro de tome malgré des noms différents.
_TOME_NUMBER_RE = re.compile(r'\bt(\d{1,3})\b', re.IGNORECASE)

_TOKEN_RE = re.compile(r'\d+|\D+')


def _token_skeleton(tokens):
    """Les segments non-numériques d'un nom tokenisé, dans l'ordre - deux noms avec le
    même squelette ont la même structure de mots, seuls leurs nombres diffèrent
    potentiellement. Sert de clé de bucket rapide avant la comparaison paire-à-paire
    (voir _numeric_variant_clusters) plutôt que de comparer TOUS les noms entre eux."""
    return tuple(t for t in tokens if not t.isdigit())


def _numeric_variant_clusters(stems):
    """Technical rationale and compatibility constraints for this code path."""
    tokenized = {stem: _TOKEN_RE.findall(stem) for stem in stems}
    buckets = {}
    for stem, tokens in tokenized.items():
        buckets.setdefault(_token_skeleton(tokens), []).append(stem)

    parent = {stem: stem for stem in stems}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    for bucket_stems in buckets.values():
        for i in range(len(bucket_stems)):
            for j in range(i + 1, len(bucket_stems)):
                a, b = bucket_stems[i], bucket_stems[j]
                ta, tb = tokenized[a], tokenized[b]
                if len(ta) != len(tb):
                    continue
                diff_indices = [k for k in range(len(ta)) if ta[k] != tb[k]]
                # Exactement UN token diffère, et c'est bien un nombre des deux côtés -
                # un mot différent ("GorcRip" vs "LOGiTEAM") ne doit jamais suffire à
                # rattacher deux noms au même album.
                if len(diff_indices) == 1 and ta[diff_indices[0]].isdigit() and tb[diff_indices[0]].isdigit():
                    union(a, b)

    clusters = {}
    for stem in stems:
        clusters.setdefault(find(stem), []).append(stem)

    result = {}
    for members in clusters.values():
        if len(members) == 1:
            result[members[0]] = members[0]
            continue
        tokens_list = [tokenized[m] for m in members]
        template_tokens = list(tokens_list[0])
        for k in range(len(template_tokens)):
            if len({t[k] for t in tokens_list}) > 1:
                template_tokens[k] = ''
        template = ''.join(template_tokens).strip(' _-.') or members[0]
        for m in members:
            result[m] = template
    return result


def _natural_sort_key(filename):
    """Tri naturel ("page 2" avant "page 10") - un tri alphabétique brut classerait
    "page 10" avant "page 2"."""
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r'(\d+)', filename)]


def _group_loose_images_by_album(filenames):
    """Regroupe des noms de fichiers image en albums probables ("aussi il faudra faire
    attention que les noms des fichiers ne soient pas differents albums") - retire le
    numéro de page final de chaque nom pour ne garder que le préfixe, les fichiers
    partageant le même préfixe (normalisé casse/espaces) forment un même album. Un nom
    sans préfixe reconnaissable (page purement numérotée, "001.jpg") tombe dans un groupe
    "(sans titre)" commun plutôt que de former autant de groupes à un seul fichier que de
    pages - le cas le plus courant (un seul album, pages numérotées sans titre répété)
    doit rester un seul groupe.

    Retourne une liste de {'label', 'files'} dans l'ordre de première apparition,
    `files` trié en ordre naturel de page. Best-effort, jamais un dossier vide ou une
    exception: un nom qui ne matche même pas _PAGE_NUMBER_RE et n'a aucun jumeau
    détecté par _numeric_variant_clusters forme son propre groupe par son nom complet."""
    stem_by_filename = {f: os.path.splitext(f)[0] for f in filenames}
    unmatched_stems = []
    prefix_by_filename = {}
    for filename, stem in stem_by_filename.items():
        match = _PAGE_NUMBER_RE.match(stem)
        if match:
            prefix_by_filename[filename] = match.group(1).strip(' _-.')
        else:
            unmatched_stems.append(stem)

    # "surtout parse par nom de fichier qui se ressemblent et où il y a un chiffre qui
    # varie" - pour tout ce que _PAGE_NUMBER_RE n'a pas su rattacher (le nom ne se
    # termine pas par un numéro de page), cherche un jumeau parmi les AUTRES noms non
    # reconnus dont le seul écart est un nombre (peu importe sa position/son marqueur).
    templates_by_stem = _numeric_variant_clusters(unmatched_stems) if unmatched_stems else {}
    for filename, stem in stem_by_filename.items():
        if filename not in prefix_by_filename:
            prefix_by_filename[filename] = templates_by_stem[stem].strip(' _-.')

    groups = {}
    order = []
    for filename in filenames:
        prefix = prefix_by_filename[filename]
        if prefix:
            key, label = prefix.lower(), prefix
        else:
            key, label = '__untitled__', '(sans titre)'
        if key not in groups:
            groups[key] = {'label': label, 'files': []}
            order.append(key)
        groups[key]['files'].append(filename)

    groups_by_tome = {}
    for key in order:
        tome_match = _TOME_NUMBER_RE.search(groups[key]['label'])
        if tome_match:
            groups_by_tome.setdefault(tome_match.group(1), []).append(key)
    for keys in groups_by_tome.values():
        if len(keys) < 2:
            continue
        canonical = max(keys, key=lambda k: len(groups[k]['files']))
        for key in keys:
            if key != canonical:
                groups[canonical]['files'].extend(groups[key]['files'])
                del groups[key]
                order.remove(key)

    return [
        {'label': groups[key]['label'], 'files': sorted(groups[key]['files'], key=_natural_sort_key)}
        for key in order
    ]


def _apply_folder_name_fallback(groups, folder_path):
    ""
    folder_label = os.path.basename(folder_path.rstrip(os.sep)) or 'Album'
    for group in groups:
        if group['label'] == '(sans titre)':
            group['label'] = folder_label
    return groups


def _package_loose_image_groups_as_cbz(folder_path, groups):
    """Empaquette chaque groupe d'images de `groups` (voir _group_loose_images_by_album)
    en un .cbz écrit directement dans folder_path - un fichier par groupe, jamais un
    mélange. Vérifie l'intégrité (`testzip`) avant de supprimer les images d'origine,
    jamais avant - un .cbz corrompu ne doit jamais coûter les pages originales. Partagé
    par convert_incompatible_folder_to_cbz (empaquetage manuel confirmé par
    l'utilisateur, voir sa route) et _auto_package_extracted_images_if_unambiguous
    (empaquetage automatique silencieux juste après extraction d'archive, voir
    _extract_archive_containers) - même logique d'écriture/vérification/nettoyage dans
    les deux cas plutôt que deux implémentations divergentes. Retourne (created, errors)."""
    from blueprints.bedetheque.routes import _bedetheque_title_to_folder_name

    created = []
    errors = []
    for group in groups:
        base_name = _bedetheque_title_to_folder_name(group['label']) or 'Album'
        cbz_name = f"{base_name}.cbz"
        try:
            cbz_path = resolve_within(os.path.join(folder_path, cbz_name), folder_path)
            # Un nom déjà pris (conversion relancée, ou nom d'album coïncidant avec un
            # fichier existant) suffixé plutôt qu'écrasé, même convention que
            # download_channel_file_background/upload_series_file.
            counter = 1
            while os.path.exists(cbz_path):
                cbz_path = resolve_within(os.path.join(folder_path, f"{base_name}_{counter}.cbz"), folder_path)
                counter += 1
        except UnsafePathError:
            errors.append(f"{group['label']}: nom d'album invalide")
            continue

        try:
            with zipfile.ZipFile(cbz_path, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
                for filename in group['files']:
                    zf.write(os.path.join(folder_path, filename), arcname=filename)

            with zipfile.ZipFile(cbz_path, 'r') as check:
                bad_file = check.testzip()
            if bad_file is not None:
                raise ValueError(f"Archive corrompue produite (membre invalide: {bad_file})")

            for filename in group['files']:
                try:
                    os.remove(os.path.join(folder_path, filename))
                except OSError:
                    pass

            created.append({'filename': os.path.basename(cbz_path), 'page_count': len(group['files'])})
        except Exception as e:
            if os.path.exists(cbz_path):
                try:
                    os.remove(cbz_path)
                except OSError:
                    pass
            errors.append(f"{group['label']}: {error_message(e)}")

    return created, errors


def _auto_package_extracted_images_if_unambiguous(target_dir):
    """Empaquette immédiatement en .cbz juste après extraction d'un .zip/.rar
    (_extract_archive_containers) si le contenu est SANS AMBIGUÏTÉ un album unique -
    "automatically convert rar to cbz. this should be done yourself before imported":
    jusqu'ici un .rar contenant les pages d'un seul tome (le cas le plus courant, pas un
    conteneur de plusieurs tomes) finissait juste extrait en pages en vrac, laissé comme
    dossier "incompatible" tant qu'un clic manuel "Empaqueter en .cbz" n'avait pas eu
    lieu - le tome n'était donc jamais réellement importable tout seul.

    Jamais silencieux quand il y a la moindre ambiguïté, même prudence que
    preview_convert_incompatible_folder_to_cbz (confirmation manuelle avant d'écrire) :
    - le dossier ne contient QUE des images (rien d'autre - un mélange avec des .cbz/.cbr
      déjà là, ou des sous-dossiers, indique un vrai conteneur multi-tomes plutôt qu'un
      album unique tout juste extrait, laissé pour le scan/regroupement normal) ;
    - _group_loose_images_by_album n'y détecte qu'UN SEUL groupe (plusieurs groupes =
      plusieurs albums mélangés dans la même archive, cas justement pensé pour rester
      soumis à confirmation humaine via le dossier "incompatible" habituel)."""
    try:
        entries = os.listdir(target_dir)
    except OSError:
        return
    if not entries:
        return
    if not all(
        os.path.isfile(os.path.join(target_dir, name))
        and os.path.splitext(name)[1].lower() in _LOOSE_IMAGE_EXTENSIONS
        for name in entries
    ):
        return

    groups = _apply_folder_name_fallback(_group_loose_images_by_album(entries), target_dir)
    if len(groups) != 1:
        return

    created, errors = _package_loose_image_groups_as_cbz(target_dir, groups)
    folder_label = os.path.basename(target_dir.rstrip(os.sep))
    if created:
        print(f"✓ Auto-empaqueté en cbz: {target_dir} -> {created[0]['filename']}")
    if errors:
        print(f"✗ Erreur auto-empaquetage cbz {target_dir}: {errors}")

    # "l'empaquetage devrait être dans l'historique" (même demande déjà appliquée à
    # l'empaquetage manuel, voir convert_incompatible_folder_to_cbz) - ce dossier n'est
    # rattaché à aucune série/volume en base à ce stade, series_id reste NULL.
    from blueprints.library.action_history import log_action
    if created:
        summary = ', '.join(c['filename'] for c in created)
        detail = f"{folder_label} → {summary} (auto, à l'extraction)"
    else:
        detail = folder_label
    log_action(
        'convert', None, folder_label, detail,
        success=len(errors) == 0,
        error='; '.join(errors) if errors else None,
    )


@library_bp.route('/api/import/incompatible-folder/convert-to-cbz/preview', methods=['GET'])
def preview_convert_incompatible_folder_to_cbz():
    """Calcule le regroupement par album probable d'un dossier de pages scannées en vrac
    (.jpg/.jpeg/.png/.webp), SANS RIEN ÉCRIRE - "options pour convertir une liste de
    fichier .jpg en .cbz. aussi il faudra faire attention que les noms des fichiers ne
    soient pas differents albums". Affiché à l'utilisateur pour confirmation avant
    l'exécution réelle (voir POST .../convert-to-cbz juste en dessous) plutôt que de
    créer silencieusement des .cbz sur un regroupement potentiellement faux - même
    prudence que partout ailleurs dans l'app où un matching pourrait se tromper
    (Bédéthèque, EBDZ...)."""
    import_root = request.args.get('import_root', '')
    relative_path = request.args.get('relative_path', '')

    folder_path, error = _resolve_incompatible_folder_path(import_root, relative_path)
    if error:
        payload, status = error
        return jsonify(payload), status

    try:
        entries = sorted(os.listdir(folder_path))
    except OSError as e:
        return jsonify({'error': error_message(e)}), 500

    image_files = [
        name for name in entries
        if os.path.isfile(os.path.join(folder_path, name))
        and os.path.splitext(name)[1].lower() in _LOOSE_IMAGE_EXTENSIONS
    ]
    if not image_files:
        return jsonify({'success': False, 'error': "Aucune image (.jpg/.jpeg/.png/.webp) dans ce dossier"}), 400

    groups = _apply_folder_name_fallback(_group_loose_images_by_album(image_files), folder_path)
    return jsonify({
        'success': True,
        'groups': [
            {
                'label': g['label'],
                'file_count': len(g['files']),
                # "fenetre modale d'empaquetage est trop petit pour voir quelque chose...
                # ecrit d'abord les fichiers qui se ressemblent" - échantillon élargi (8+4
                # au lieu de 3+3) maintenant que la modale affiche chaque fichier sur sa
                # propre ligne dans une zone scrollable plutôt qu'une seule ligne condensée.
                'sample_files': (g['files'][:8] + (['…'] if len(g['files']) > 12 else []) + g['files'][-4:])
                                if len(g['files']) > 12 else g['files'],
            }
            for g in groups
        ],
        'other_file_count': len(entries) - len(image_files),
    })


@library_bp.route('/api/import/incompatible-folder/convert-to-cbz', methods=['POST'])
def convert_incompatible_folder_to_cbz():
    """Empaquette les images en vrac d'un dossier "incompatible" en un .cbz par album
    détecté (voir preview ci-dessus pour le calcul du regroupement, appelé une seconde
    fois ici à l'exécution plutôt que de faire confiance à un regroupement calculé côté
    client puis renvoyé - le dossier a pu changer entre les deux appels). Un .cbz par
    groupe est écrit directement DANS ce même dossier (le scan normal le retrouvera
    ensuite comme n'importe quel pack déjà empaqueté, via le nom de fichier ou le nom du
    dossier comme indice de série) ; les images d'origine ne sont supprimées qu'après
    vérification d'intégrité de l'archive produite (`testzip`), jamais avant - un .cbz
    corrompu ne doit jamais coûter les pages originales."""
    data = request.get_json() or {}
    import_root = data.get('import_root', '')
    relative_path = data.get('relative_path', '')

    folder_path, error = _resolve_incompatible_folder_path(import_root, relative_path)
    if error:
        payload, status = error
        return jsonify(payload), status

    try:
        entries = sorted(os.listdir(folder_path))
    except OSError as e:
        return jsonify({'error': error_message(e)}), 500

    image_files = [
        name for name in entries
        if os.path.isfile(os.path.join(folder_path, name))
        and os.path.splitext(name)[1].lower() in _LOOSE_IMAGE_EXTENSIONS
    ]
    if not image_files:
        return jsonify({'success': False, 'error': "Aucune image (.jpg/.jpeg/.png/.webp) dans ce dossier"}), 400

    groups = _apply_folder_name_fallback(_group_loose_images_by_album(image_files), folder_path)

    manual_groups = data.get('manual_groups')
    if manual_groups:
        resolved_groups = []
        for manual_group in manual_groups:
            label = (manual_group.get('label') or '').strip()
            indices = manual_group.get('group_indices') or []
            files = []
            for idx in indices:
                if isinstance(idx, int) and 0 <= idx < len(groups):
                    files.extend(groups[idx]['files'])
            if files:
                resolved_groups.append({
                    'label': label or (groups[indices[0]]['label'] if indices and 0 <= indices[0] < len(groups) else 'album'),
                    'files': sorted(set(files), key=_natural_sort_key),
                })
        groups = resolved_groups

    if not groups:
        return jsonify({'success': False, 'error': "Aucun groupe à empaqueter"}), 400

    created, errors = _package_loose_image_groups_as_cbz(folder_path, groups)

    from blueprints.library.action_history import log_action
    folder_label = os.path.basename(folder_path.rstrip(os.sep)) or relative_path
    if created:
        summary = ', '.join(c['filename'] for c in created)
        detail = f"{folder_label} → {summary}"
    else:
        detail = folder_label
    log_action(
        'convert',
        None,
        folder_label,
        detail,
        success=len(errors) == 0,
        error='; '.join(errors) if errors else None,
    )

    return jsonify({'success': len(errors) == 0, 'created': created, 'errors': errors})


@library_bp.route('/api/import/incompatible-folder', methods=['DELETE'])
def delete_incompatible_folder():
    """Supprime un dossier de téléchargement "incompatible" (voir scan_import_directory,
    incompatible_folders) - un pack dont aucun fichier n'est dans un format supporté (ex:
    pages scannées en .jpg brutes au lieu de .cbz/.cbr déjà empaquetés) n'a rien à faire
    dans les répertoires surveillés, ce bouton permet de le nettoyer directement depuis
    /import plutôt que de devoir aller le supprimer à la main sur le disque."""
    data = request.get_json() or {}
    import_root = data.get('import_root', '')
    relative_path = data.get('relative_path', '')

    if not import_root or not relative_path:
        return jsonify({'error': 'import_root et relative_path requis'}), 400

    import_directories = current_app.config['IMPORT_DIRECTORIES']
    import_root = configured_root(import_root, import_directories)
    if import_root is None:
        return jsonify({'error': "Répertoire d'import non autorisé"}), 403

    try:
        folder_path = resolve_within(os.path.join(import_root, relative_path), import_root)
    except UnsafePathError:
        return jsonify({'error': 'Chemin de dossier invalide'}), 403
    # Refuse explicitement de supprimer le répertoire surveillé lui-même si relative_path
    # était vide/'.', même si un appelant buggé l'envoyait par erreur (scan_import_directory
    # ne génère jamais cette entrée pour la racine, voir "root != import_path" dans sa
    # boucle, mais mieux vaut une double garde ici vu qu'on appelle rmtree juste après).
    if folder_path == import_root:
        return jsonify({'error': 'Chemin de dossier invalide'}), 403

    if not os.path.isdir(folder_path):
        return jsonify({'success': True})

    try:
        shutil.rmtree(folder_path)
        return jsonify({'success': True})
    except OSError as e:
        return jsonify({'error': error_message(e)}), 500


def _convert_single_import_file(import_root, relative_path, force_mislabeled=False):
    """Coeur de la conversion d'un .pdf/.zip nu en .cbz, partagé par convert_import_file
    (une conversion, synchrone) et convert_import_files_batch (un lot, en arrière-plan -
    voir sa docstring). Retourne (file_dict, error_message, status_code) - file_dict est
    None en cas d'erreur, error_message est None en cas de succès."""
    if not import_root or not relative_path:
        return None, 'import_root et relative_path requis', 400

    import_directories = _allowed_import_roots()
    import_root = configured_root(import_root, import_directories)
    if import_root is None:
        return None, "Répertoire d'import non autorisé", 403

    try:
        filepath = resolve_within(os.path.join(import_root, relative_path), import_root)
    except UnsafePathError:
        return None, 'Chemin de fichier invalide', 403

    if not os.path.isfile(filepath):
        return None, 'Fichier introuvable', 404

    ext = os.path.splitext(filepath)[1].lower()
    actual = classify_archive(filepath) if ext == '.cbz' else None
    mislabeled = bool(force_mislabeled)
    if ext == '.cbz' and mislabeled:
        if actual not in ('rar', 'tar'):
            return None, 'Le fichier .cbz ne contient pas un RAR/TAR convertible', 400
        with _conversion_lock:
            try:
                new_path = convert_mislabeled_archive_in_place(filepath)
            except Exception as e:
                return None, error_message(e), 500
        return {
            'filename': os.path.basename(new_path), 'filepath': new_path,
            'relative_path': os.path.relpath(new_path, import_root),
            'file_size': os.path.getsize(new_path), 'mtime': os.path.getmtime(new_path),
            'parsed': LibraryScanner().parse_filename(os.path.basename(new_path)),
        }, None, 200
    if ext not in ('.pdf', '.zip'):
        return None, f"Conversion non supportée pour l'extension {ext}", 400

    # Voir _conversion_lock: sérialise avec toute AUTRE conversion (bouton groupé,
    # import automatique en cours) plutôt que de les laisser tourner en parallèle et
    # cumuler leur pic mémoire.
    with _conversion_lock:
        try:
            if ext == '.pdf':
                new_path = convert_pdf_to_cbz(filepath)
            else:
                new_path = convert_zip_to_cbz(filepath)
        except (PdfConversionError, ZipConversionError) as e:
            return None, error_message(e), 500

    scanner = LibraryScanner()
    new_filename = os.path.basename(new_path)

    from blueprints.library.action_history import log_action
    log_action('convert', None, new_filename, f"{os.path.basename(filepath)} → {new_filename} ({ext.lstrip('.')} → cbz)")
    return {
        # Même forme qu'une entrée de scan_import_directory (voir files_found) pour que
        # le frontend puisse remplacer l'entrée existante in-place sans reconstruire
        # toute la liste (ce qui perdrait les destinations déjà assignées aux AUTRES
        # fichiers du batch en cours).
        'filename': new_filename,
        'filepath': new_path,
        'relative_path': os.path.relpath(new_path, import_root),
        'file_size': os.path.getsize(new_path),
        'mtime': os.path.getmtime(new_path),
        'parsed': scanner.parse_filename(new_filename),
    }, None, 200


@library_bp.route('/api/import/convert', methods=['POST'])
def convert_import_file():
    """Convertit à la demande un .pdf ou un .zip nu sur le point d'être importé en
    .cbz (voir _convert_single_import_file ci-dessus) - jamais automatique, seulement
    déclenché par le bouton "Convertir en CBZ" de /import (voir file.convertible dans
    scan_import_directory). Le type de conversion est déduit de l'extension réelle du
    fichier sur disque, jamais d'un champ fourni par le client, pour ne jamais dépendre
    de ce qu'affirme l'appelant. Conservée pour une conversion unique synchrone - voir
    convert_import_files_batch pour plusieurs fichiers d'un coup, en arrière-plan."""
    data = request.get_json() or {}
    file_dict, error, status = _convert_single_import_file(data.get('import_root', ''), data.get('relative_path', ''), data.get('force_mislabeled') is True)
    if error:
        return jsonify({'error': error}), status
    return jsonify({'success': True, 'file': file_dict})


@library_bp.route('/api/import/convert-batch', methods=['POST'])
def convert_import_files_batch():
    """Version "en arrière-plan" de /api/import/convert - "convertir to pdf only works
    if i am on the same page. if i quit the page it does not go background": l'ancienne
    UI (bouton groupé "Convertir en CBZ") pilotait la séquence de conversions DEPUIS LE
    NAVIGATEUR (une boucle JS qui attend chaque fetch avant de lancer le suivant, voir
    l'ancienne bulkConvertSelectedImportFiles côté import.js) - fermer l'onglet ou
    naviguer ailleurs interrompait cette boucle JS elle-même, laissant tous les fichiers
    pas encore lancés jamais convertis (contrairement au fichier EN COURS de conversion
    au moment de la fermeture, qui lui continue bien côté serveur - Flask threaded=True,
    voir app.py, ne tue pas le thread de la requête juste parce que le client s'est
    déconnecté; seul l'envoi de la réponse finale échoue alors silencieusement). Cette
    route lance UN SEUL thread serveur qui traite toute la liste dans l'ordre, sans plus
    jamais dépendre du navigateur pour enchaîner d'un fichier au suivant - répond
    immédiatement (fire-and-forget), le résultat de chaque conversion n'est visible
    qu'au prochain scan (Actualiser) une fois le thread terminé, exactement comme pour
    n'importe quel autre fichier déjà présent sur disque."""
    data = request.get_json() or {}
    files = data.get('files') or []
    if not files:
        return jsonify({'error': 'files requis'}), 400

    app = current_app._get_current_object()

    def _run_batch():
        with app.app_context():
            for f in files:
                _, error, _ = _convert_single_import_file(f.get('import_root', ''), f.get('relative_path', ''), f.get('force_mislabeled') is True)
                if error:
                    print(f"✗ Erreur conversion en arrière-plan ({f.get('relative_path', '?')}): {error}")

    threading.Thread(target=_run_batch, daemon=True).start()
    return jsonify({'success': True, 'count': len(files)})


@library_bp.route('/api/import/replacement-required', methods=['POST'])
def import_replacement_required_route():
    """Report whether a known target album already exists in Bullarr's database."""
    data = request.get_json(silent=True) or {}
    series_id = data.get('series_id')
    if not isinstance(series_id, int):
        return jsonify({'success': True, 'existing': False})

    volume_id = data.get('volume_id')
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        if isinstance(volume_id, int):
            row = cursor.execute(
                'SELECT id, filepath FROM volumes WHERE id = ? AND series_id = ?',
                (volume_id, series_id)
            ).fetchone()
        else:
            scanner = LibraryScanner()
            parsed = scanner.parse_filename(data.get('title') or '')
            single = cursor.execute(
                'SELECT bedetheque_total_volumes FROM series WHERE id = ?', (series_id,)
            ).fetchone()
            row = _find_existing_volume_for_import(
                cursor, series_id, parsed,
                single_album=bool(single and single[0] == 1), source_name=data.get('title')
            )
        return jsonify({
            'success': True,
            # A Bédéthèque placeholder is a catalogue record, not a file to replace.
            # Ask only when its recorded library path still resolves to a real file.
            'existing': bool(row),
            'has_file': bool(row and row[1] and os.path.isfile(row[1])),
            'volume_id': row[0] if row else None,
        })
    finally:
        conn.close()


@library_bp.route('/api/import/stop', methods=['POST'])
def stop_import_route():
    """« Arrêter l'import »: le fichier en cours finit, les suivants ne sont pas pris, et
    l'import automatique reste en pause jusqu'à /api/import/resume."""
    import_control.request_stop()
    return jsonify({'success': True, 'paused': True})


@library_bp.route('/api/import/cancel', methods=['POST'])
def cancel_import_route():
    """« Annuler l'import » : interrompt le fichier en cours (voir import_control) et les
    suivants du même lot, sans mettre l'import automatique en pause. Une opération restée
    « en cours » sans import réellement actif (interrompue par un redémarrage) est close
    tout de suite. Réponse : cancelling (un import actif va s'arrêter), closed_operations
    (opérations orphelines closes), paused (état de la pause, inchangé)."""
    cancelling = import_control.request_cancel()
    from .import_history import close_orphaned_import_operations
    closed = close_orphaned_import_operations(import_control.active_operations())
    return jsonify({'success': True, 'cancelling': cancelling, 'closed_operations': closed,
                    'paused': import_control.is_paused()})


@library_bp.route('/api/import/resume', methods=['POST'])
def resume_import_route():
    import_control.resume()
    return jsonify({'success': True, 'paused': False})


@library_bp.route('/api/import/mark-manual', methods=['POST'])
def mark_import_file_manual_route():
    """Marque un fichier de /import comme assigné/corrigé manuellement ("si jai a faire
    manuelement un matching alors met un flag pas dimport automayique pour ce vokume.
    import manuel seulement") - appelé par assignDestination() (import.js) après toute
    assignation/correction manuelle réussie. L'import automatique planifié
    (scheduler.py:_auto_import) consulte ensuite cette table pour ne plus jamais
    reprendre ce fichier de lui-même tant qu'il n'a pas été réellement importé (ou
    supprimé du répertoire surveillé) - voir get_manual_override_filepaths."""
    data = request.get_json(silent=True) or {}
    filepath = data.get('filepath')
    if not filepath:
        return jsonify({'success': False, 'error': 'filepath manquant'}), 400

    # Même garde que execute_import: ne marquer que des fichiers réellement dans un
    # répertoire d'import surveillé, pas un chemin arbitraire fourni par le client.
    import_roots = _allowed_import_roots()
    try:
        resolve_within_any(filepath, import_roots)
    except UnsafePathError:
        return jsonify({'success': False, 'error': 'Chemin hors des répertoires d\'import autorisés'}), 400

    from .import_history import mark_import_file_manual
    if mark_import_file_manual(filepath, data.get('destination')):
        return jsonify({'success': True})
    return jsonify({'success': False, 'error': 'Erreur lors de l\'enregistrement'}), 500


@library_bp.route('/api/import/rescan-file', methods=['POST'])
def rescan_import_file_route():
    """Technical rationale and compatibility constraints for this code path."""
    data = request.get_json(silent=True) or {}
    filepath = data.get('filepath')
    if not filepath:
        return jsonify({'success': False, 'error': 'filepath manquant'}), 400

    import_roots = _allowed_import_roots()
    try:
        safe_filepath = resolve_within_any(filepath, import_roots)
    except UnsafePathError:
        return jsonify({'success': False, 'error': 'Chemin hors des répertoires d\'import autorisés'}), 400

    if not os.path.exists(safe_filepath):
        return jsonify({'success': False, 'error': 'Fichier introuvable sur le disque'}), 404

    from .scheduler import library_import_scheduler
    library_import_scheduler._failure_counts.pop(filepath, None)
    library_import_scheduler._failure_last_error.pop(filepath, None)
    library_import_scheduler._failure_last_at.pop(filepath, None)
    library_import_scheduler._file_size_history.pop(filepath, None)

    with _import_cache_lock:
        _import_file_size_history.pop(filepath, None)
        for key in [key for key in list(_import_file_validity_cache.keys()) if key[0] == filepath]:
            _import_file_validity_cache.pop(key, None)

    from blueprints.settings.routes import _check_volume_file_validity
    parsed = LibraryScanner().parse_filename(os.path.basename(filepath))
    error = _check_volume_file_validity(safe_filepath, parsed.get('format'))
    current_size = os.path.getsize(safe_filepath)
    current_mtime = os.path.getmtime(safe_filepath)
    with _import_cache_lock:
        _import_file_size_history[filepath] = (current_size, current_mtime)
        _import_file_validity_cache[(filepath, current_size, current_mtime)] = error
        _cap_import_cache(_import_file_size_history)
        _cap_import_cache(_import_file_validity_cache)

    return jsonify({'success': True, 'valid': error is None, 'error': error})


# Sous-ensemble de file_data['parsed'] à persister dans import_history_files.
# parsed_volume_json ("historique des imports n'indique pas le numero de volume a coté
# du nom de l'album quand c'est importé manuelement") - le numéro/type de tome
# RÉELLEMENT retenu pour cet import, y compris après une correction manuelle
# (volume_override, voir plus haut dans execute_import) que le nom de fichier seul ne
# permet justement pas de retrouver plus tard par un simple re-parsing (voir
# get_operation_details côté import_history.py).
def _volume_fields_for_history(parsed):
    return {
        k: parsed.get(k) for k in
        ('volume', 'is_integral', 'integral_number', 'is_hs', 'hs_number', 'is_episode', 'episode_number',
         'is_bis', 'bis_suffix')
    }


def _should_preserve_import_source(source_path):
    """Technical rationale and compatibility constraints for this code path."""
    try:
        return not os.access(os.path.dirname(os.path.realpath(source_path)), os.W_OK)
    except OSError:
        return True


def _maybe_complete_tracking_after_move(source_path, destination, outcome='imported', source_was_copied=False):
    """Technical rationale and compatibility constraints for this code path."""
    tracking_id = destination.get('tracking_id') if destination else None
    if not tracking_id:
        return
    try:
        from blueprints.missing_monitor.downloader import (
            mark_download_imported, mark_download_skipped, mark_download_completed,
            download_still_incomplete, reopen_download,
        )
        # Le fichier a pu être livré par un autre torrent de la même release (jumeau): si le
        # téléchargement de CETTE ligne n'est pas terminé chez le client, elle reste affichée
        # en téléchargement (le jumeau terminé est refermé par finalize_sibling_downloads).
        if not _is_pack_tracking(tracking_id) and download_still_incomplete(tracking_id):
            reopen_download(tracking_id)
            return
        finalize = mark_download_skipped if outcome == 'skipped' else mark_download_imported

        # Un téléchargement qui contient encore d'autres fichiers à traiter (ex. le même
        # album livré en CBZ et en PDF) ne doit pas être clos au premier import: il passe
        # en pack, reste ouvert et sera clos quand tous ses fichiers auront un résultat.
        if not _is_pack_tracking(tracking_id):
            sibling_dir = _download_top_level_dir(source_path)
            if sibling_dir and _pack_has_unfinalized_files(sibling_dir):
                _promote_download_to_pack(tracking_id)
                mark_download_completed(tracking_id)
                return

        # Une source en lecture seule ne peut pas être vidée par l'import. Pour une ligne
        # de suivi représentant un seul fichier, le volume enregistré dans la bibliothèque
        # est donc la preuve de fin ; attendre la disparition de la source la laisserait
        # indéfiniment bloquée dans ``importing``. Les packs restent ``completed`` jusqu'à
        # traitement de leurs autres membres : marquer la ligne partagée comme importée
        # après le premier fichier copié masquerait le reste du pack aux scans suivants.
        if source_was_copied:
            db_path = current_app.config.get('DATABASE')
            conn = sqlite3.connect(db_path, timeout=30.0) if db_path else None
            row = conn.execute(
                'SELECT is_pack FROM active_downloads WHERE id = ?', (tracking_id,)
            ).fetchone() if conn else None
            if conn:
                conn.close()
            if not row or not bool(row[0]):
                finalize(tracking_id)
            else:
                mark_download_completed(tracking_id)
            return

        import_directories = current_app.config.get('IMPORT_DIRECTORIES', [])
        top_level_dir = None
        for import_root in import_directories:
            rel = os.path.relpath(source_path, import_root)
            if rel == os.pardir or rel.startswith(os.pardir + os.sep):
                continue
            parts = rel.split(os.sep)
            if len(parts) > 1:
                try:
                    top_level_dir = resolve_within(os.path.join(import_root, parts[0]), import_root)
                except UnsafePathError:
                    top_level_dir = None
            break
        if not top_level_dir or not os.path.isdir(top_level_dir):
            # Le client torrent peut supprimer le conteneur juste après le déplacement
            # du dernier fichier. Le sort de ce fichier (importé ou reconnu doublon)
            # suffit alors à prouver que ce suivi n'a plus rien à offrir - "it should
            # have in db the all cycle... imported": marqué terminal plutôt que
            # supprimé, pour garder une trace durable de ce téléchargement suivi (mêmes
            # principe et no-expiry que 'completed'/'failed', voir get_pending_downloads)
            # au lieu de le faire disparaître silencieusement de la base.
            if _defer_pack_finalization(tracking_id, top_level_dir, source_path,
                                        destination, outcome, source_was_copied):
                return
            finalize(tracking_id)
            return

        if _pack_has_unfinalized_files(top_level_dir):
            return  # il reste au moins un tome à importer, ne rien faire

        # Dossier vide mais pack encore en cours de transfert: ne rien nettoyer ni clore.
        if _defer_pack_finalization(tracking_id, top_level_dir, source_path,
                                    destination, outcome, source_was_copied):
            return

        # Le client peut laisser le conteneur torrent vide après le déplacement du
        # dernier fichier. Nettoyer uniquement les répertoires réellement vides : un
        # fichier auxiliaire ou un tome non supporté empêche volontairement toute
        # suppression, afin de ne jamais effacer un contenu encore présent.
        for root, dirs, files in os.walk(top_level_dir, topdown=False):
            if not dirs and not files:
                try:
                    os.rmdir(root)
                except OSError:
                    pass
        if os.path.isdir(top_level_dir) and not os.listdir(top_level_dir):
            try:
                os.rmdir(top_level_dir)
            except OSError:
                pass

        finalize(tracking_id)
    except Exception as e:
        # Best-effort: un souci ici ne doit jamais faire échouer l'import lui-même,
        # seule la ligne "en attente" resterait affichée un peu plus longtemps que
        # nécessaire.
        print(f"Erreur nettoyage du téléchargement suivi #{tracking_id} après import: {e}")


def _bedetheque_cache_contains_volume(cached_albums, parsed):
    return match_bedetheque_volume(cached_albums or [], parsed) is not None


def _refresh_bedetheque_cache_for_import_if_missing(series_id, parsed):
    """Refresh the cached catalogue once when this imported volume is not cached."""
    try:
        conn = sqlite3.connect(current_app.config['DATABASE'], timeout=120.0)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT bedetheque_url, bedetheque_albums FROM series WHERE id = ?",
            (series_id,),
        ).fetchone()
        conn.close()
        if not row or not row['bedetheque_url']:
            return False
        cached = json.loads(row['bedetheque_albums'] or '[]')
        if _bedetheque_cache_contains_volume(cached, parsed):
            return False
        from blueprints.bedetheque.scraper import BedethequeDatabase, BedethequeScraper
        info = BedethequeScraper().get_series_info(row['bedetheque_url'])
        if not info or not _bedetheque_cache_contains_volume(info.get('volumes'), parsed):
            return False
        BedethequeDatabase(current_app.config['DATABASE']).update_series_bedetheque_info(series_id, info)
        return True
    except Exception as e:
        print(f"⚠️ Rafraichissement Bédéthèque impossible avant import #{series_id}: {e}")
        return False


def _unique_import_target_path(target_dir, filename):
    """Chemin libre pour `filename` dans `target_dir` : le nom tel quel, sinon nom_1, nom_2...
    Jamais un fichier existant (le transfert final remplace la cible sans prévenir)."""
    # Nom venu de la requête : le chemin doit rester dans target_dir (pas de « ../ »).
    root = os.path.realpath(target_dir)
    target_path = resolve_within(os.path.join(root, filename), root)
    base, ext = os.path.splitext(filename)
    counter = 1
    while os.path.lexists(target_path):
        target_path = resolve_within(os.path.join(root, f"{base}_{counter}{ext}"), root)
        counter += 1
    return target_path


def _execute_import_batch(files_to_import, *, operation_type, lock_timeout, strict_missing_file, notify_source):
    """Cœur partagé de l'exécution d'un import - déplace/convertit/insère chaque fichier
    de `files_to_import` vers sa destination, met à jour Historique/stats/renommage/
    Komga/EBDZ. Factorisé le 2026-07-25 ("import a été overengineered, review et
    simplifie") : execute_import (manuel, route HTTP) et execute_auto_import (planificateur
    + déclenchement immédiat Telegram) étaient ~700 lignes chacune, quasi identiques,
    copiées-collées plutôt que partagées - le bug de fuite de connexion SQLite trouvé plus
    tôt dans cette même session existait dans LES DEUX indépendamment, et plusieurs
    commentaires ("même correctif que execute_import, voir son commentaire") documentaient
    déjà le fait qu'un fix appliqué à l'un devait être pensé à recopier dans l'autre à la
    main - source directe de dérive entre les deux chemins (ex: 'parsed_volume' présent
    dans les logs Historique côté manuel mais oublié côté auto avant ce correctif).

    Différences entre les deux appelants, réduites à des paramètres explicites plutôt qu'à
    deux implémentations divergentes :
    - lock_timeout: 180s (manuel, bloque une requête HTTP interactive) vs 60s (auto, se
      représente de lui-même 5s plus tard - voir library/scheduler.py, pas la peine de
      bloquer longtemps un thread planifié).
    - strict_missing_file: un fichier disparu entre le scan et l'exécution compte comme un
      VRAI échec côté manuel (l'utilisateur a cliqué sur une sélection précise) mais est
      ignoré silencieusement côté auto (presque toujours le signe qu'un appel concurrent -
      scan périodique + déclenchement immédiat Telegram, tous deux protégés par le même
      _import_execution_lock mais avec chacun sa propre liste déjà scannée avant de
      l'acquérir - vient de l'importer avec succès entre-temps).
    - notify_source: libellé ('manuel'/'automatique') pour la notification Telegram de fin
      d'import (_notify_import_completed).

    Tout le reste (résolution de série/dossier, remplacement par priorité de format,
    détection de doublon, transformation de placeholder Bédéthèque, écriture ComicInfo
    DB-first, renommage, sync Komga/EBDZ, opération vide supprimée plutôt que gardée comme
    "réussie" sans rien dedans) est strictement identique pour les deux, y compris le
    volume_override (correction manuelle du tome) et la création de nouvelle série
    matchée Bédéthèque (new_series_with_bedetheque) - ce dernier bloc ne se déclenche
    jamais côté auto en pratique aujourd'hui (find_active_download_destination/
    find_auto_assign_destination ne posent jamais is_new_series=True), mais le garder
    commun évite justement qu'une future évolution de l'un des deux appelants ait à
    redécouvrir/recopier cette logique.

    Retourne (lock_acquired: bool, operation_id: str|None, stats: dict). stats contient
    toujours imported_count/replaced_count/skipped_count/failed_count/failures/
    cleaned_directories, plus 'error' (message, seulement en cas d'échec de l'opération
    entière) si applicable. lock_acquired=False signifie qu'aucun travail n'a été tenté du
    tout (un autre import tournait déjà) - à distinguer d'un stats['error'] (l'opération a
    démarré mais a planté en cours de route)."""
    import uuid
    from .import_history import (
        log_import_operation, log_import_file, update_import_operation, log_import_file_started,
        update_import_file, delete_import_operation, claim_import_files,
        release_import_file, release_import_files
    )
    from blueprints.missing_monitor.downloader import mark_download_importing, mark_download_completed

    # Slow preparation runs without the shared scan lock. Atomic per-file claims below
    # prevent duplicate work across scheduler/manual triggers; the shared lock is acquired
    # only for each file's short final destination/SQLite mutation.
    import_roots = current_app.config['IMPORT_DIRECTORIES']
    import_config = load_library_import_config()
    cleanup_stale_staging(_import_staging_directory())
    operation_id = None
    imported_count = 0
    replaced_count = 0
    skipped_count = 0
    failed_count = 0
    failures = []
    cleaned_dirs = 0
    any_suppressed_failure = False

    try:
        # Generate the operation row; each source path is claimed atomically immediately
        # before its own preparation and released in that iteration's finally block.
        operation_id = str(uuid.uuid4())
        # Inscrite avant sa ligne « started » : /api/import/cancel ne doit jamais la prendre
        # pour une opération orpheline (interrompue par un redémarrage).
        import_control.register_operation(operation_id)
        log_import_operation(operation_id, operation_type, ','.join(import_roots), 'started')

        # Liste pour accumuler les logs à enregistrer (pour éviter les problèmes de verrou SQLite)
        logs_to_record = []
        # Finaliser active_downloads uniquement après la validation de la transaction des
        # volumes correspondante. Appeler le suivi alors que la source a été déplacée ou
        # copiée mais avant l'écriture en base pourrait laisser une ligne ``imported`` sans
        # volume après un rollback.
        tracking_finalizations = []

        scanner = LibraryScanner()
        new_volume_ids = []
        # "normalement des qu'on crée une série ça doit être crée [avec ses métadonnées]"
        # - série_id -> titre local, pour les séries fraîchement créées par CET import qui
        # ont un bedetheque_url (déjà matchées côté UI, voir openBedethequeImportModal
        # dans import.js) : déclenche l'écriture complète du ComicInfo une fois la boucle
        # d'import terminée (voir plus bas), au lieu de laisser la série sans aucune
        # métadonnée tant que l'utilisateur ne clique pas "MAJ métadonnées" à la main.
        new_series_with_bedetheque = {}
        refreshed_bedetheque_series_ids = set()

        # Traiter chaque fichier
        for file_data in files_to_import:
            if import_control.should_stop(operation_type == 'manual_import'):
                print("⏹️ Import arrêté à la demande de l'utilisateur, fichiers restants laissés en place")
                break
            file_id = None  # défini par log_import_file_started plus bas - None si l'exception (bloc except) survient avant cette ligne
            conn = None  # ouverte plus bas (série existante/nouvelle) - voir le bloc except: fermeture/rollback garantis même si l'exception survient après le déplacement du fichier mais avant le commit
            rollback_source_path = None
            moved_target_path = None
            # The original is intentionally preserved until the destination file and
            # SQLite transaction are both durable. `source_was_copied` retains the
            # historical meaning used by tracking finalization (read-only source).
            source_was_copied = False
            original_source_path = None
            staged_source_path = None
            per_file_lock_acquired = False
            tracking_finalization = None
            old_backup_path = None
            existing_file_path = None
            try:
                original_source_path = file_data['filepath']
                if original_source_path not in claim_import_files(
                    [original_source_path], operation_id
                ):
                    continue
                source_path = original_source_path
                destination = file_data.get('destination')
                source_size = file_data.get('file_size', 0)

                if not destination:
                    failed_count += 1
                    failures.append({
                        'file': file_data.get('filename', source_path),
                        'filepath': source_path,
                        'error': 'Pas de destination définie'
                    })
                    continue

                series_id_for_refresh = destination.get('series_id')
                if series_id_for_refresh and series_id_for_refresh not in refreshed_bedetheque_series_ids:
                    _refresh_bedetheque_cache_for_import_if_missing(
                        series_id_for_refresh, file_data.get('parsed') or {}
                    )
                    refreshed_bedetheque_series_ids.add(series_id_for_refresh)

                tracking_id = destination.get('tracking_id')
                if tracking_id:
                    mark_download_importing(tracking_id)

                # Le fichier peut avoir disparu entre le scan qui a rempli files_to_import
                # et ce point précis (déjà importé automatiquement par le scheduler
                # entre-temps, ou supprimé depuis un autre onglet) - voir strict_missing_file
                # dans la docstring de cette fonction pour le traitement différent
                # manuel/auto de ce même cas.
                if not os.path.exists(source_path):
                    if strict_missing_file:
                        failed_count += 1
                        failures.append({
                            'file': file_data.get('filename', source_path),
                            'filepath': source_path,
                            'error': "Fichier introuvable - déjà importé ou supprimé depuis le dernier scan"
                        })
                    continue

                # Ligne "en cours" dès que le nom du fichier est connu, AVANT tout
                # traitement - "Import en cours... detail lequel": sans ça, file_names
                # (get_import_history) reste vide tant que l'opération tourne, puisque
                # logs_to_record n'est écrit en base qu'à la toute fin (voir plus bas).
                # Mise à jour EN PLACE (update_import_file) une fois le sort du fichier
                # connu, pas une seconde ligne.
                file_id = log_import_file_started(operation_id, file_data['filename'])

                # Correction manuelle du numéro/type de tome ("je ne peux pas ajouter le
                # volume car c'est une intégrale") - le nom de fichier ne porte pas
                # toujours l'info (ex: "Monstre - Enki Bilal.cbz" ne mentionne ni tome ni
                # INT), sans quoi ce fichier ne pouvait être assigné qu'à un numéro erroné
                # ou pas du tout. Envoyé par la modale d'assignation (voir
                # openDestinationModal/assignDestination dans import.js) uniquement si
                # l'utilisateur a explicitement corrigé le type - remplace les valeurs
                # DEVINÉES par parse_filename avant toute la suite (recherche d'un
                # placeholder existant ET écriture finale utilisent toutes deux
                # file_data['parsed'], une seule correction ici suffit pour les deux).
                # Sans effet côté auto-import: destination n'a jamais de volume_override
                # (aucune UI de correction manuelle pour un fichier auto-détecté).
                volume_override = destination.get('volume_override')
                if volume_override:
                    parsed_override_target = file_data['parsed']
                    for field in ('volume', 'is_integral', 'integral_number', 'is_hs', 'hs_number', 'is_episode', 'episode_number',
                                  # "in rugby there is a file BO4. i cannot change in the
                                  # dropdown. nor I can select it" - un bonus/promo sans
                                  # numéro (voir is_special, CLAUDE.md "Anything numbered/
                                  # typed neither as a plain tome, an intégrale, an HS, nor
                                  # an episode gets classified is_special") n'avait aucune
                                  # correction possible: les 4 types proposés ici (Tome/
                                  # Intégrale/HS/Épisode) exigent tous un numéro qui n'existe
                                  # pas pour ce genre de fichier.
                                  'is_special', 'special_label', 'target_volume_id'):
                        if field in volume_override:
                            parsed_override_target[field] = volume_override[field]

                # Le fichier source doit être physiquement dans un répertoire d'import
                # configuré: sans ce contrôle, un appel direct à cette API (sans passer par
                # l'UI) pourrait faire déplacer/écraser n'importe quel fichier accessible au
                # conteneur en fournissant un filepath arbitraire
                try:
                    # Chemin vérifié: seul lui sert aux opérations sur le disque ci-dessous;
                    # original_source_path reste la valeur d'origine (clés de suivi/historique).
                    safe_source_path = resolve_within_any(source_path, _allowed_import_roots())
                except UnsafePathError:
                    raise UnsafePathError(f"Fichier source hors des répertoires d'import autorisés: {source_path}")

                # Un CBZ/CBR qui n'est reconnu comme aucune archive (vide, ou copie encore en cours: Syncthing crée le fichier
                # à sa taille finale rempli de zéros puis écrit son contenu) ne doit jamais entrer dans la bibliothèque:
                # Sillage 20, 22 et 23 y étaient restés vides, importés avant la fin de leur copie.
                if (os.path.splitext(safe_source_path)[1].lower() in ('.cbz', '.cbr', '.zip', '.rar')
                        and (is_blank_file(safe_source_path) or not has_archive_signature(safe_source_path))):
                    raise ValueError("Fichier corrompu : archive illisible (copie inachevée ou fichier invalide)")

                if not _import_execution_lock.acquire(timeout=lock_timeout):
                    raise TimeoutError("Pré-vérification reportée: un scan/import modifie déjà la bibliothèque")
                per_file_lock_acquired = True
                if not destination.get('is_new_series'):
                    early_conn = sqlite3.connect(current_app.config['DATABASE'], timeout=120.0, check_same_thread=False)
                    try:
                        early_existing = _find_existing_volume_for_import(
                            early_conn.cursor(), destination['series_id'], file_data['parsed'],
                            single_album=bool(destination.get('is_single_album')),
                            source_name=file_data.get('filename')
                        )
                    finally:
                        early_conn.close()
                    _, early_existing_path, early_existing_size, _ = early_existing
                    if early_existing_path and os.path.exists(early_existing_path) \
                            and not destination.get('force_replace') and not is_better_volume(source_size, early_existing_size):
                        source_was_copied = _should_preserve_import_source(original_source_path)
                        if not source_was_copied and os.path.exists(safe_source_path):
                            os.remove(safe_source_path)
                        if staged_source_path and os.path.exists(staged_source_path):
                            os.remove(staged_source_path)
                            try:
                                os.rmdir(os.path.dirname(staged_source_path))
                            except OSError:
                                pass
                        tracking_finalizations.append((original_source_path, destination, 'skipped', source_was_copied))
                        action_taken = 'skipped_duplicate'
                        skipped_count += 1
                        logs_to_record.append({
                            'file_id': file_id,
                            'operation_id': operation_id,
                            'filename': file_data['filename'],
                            'source_path': original_source_path or source_path,
                            'destination_path': '',
                            'series_title': destination.get('series_title', ''),
                            'action': 'skipped',
                            'status': 'success',
                            'message': 'Doublon ignoré',
                            'parsed_volume': _volume_fields_for_history(file_data['parsed'])
                        })
                        continue

                _import_execution_lock.release()
                per_file_lock_acquired = False

                # Copy to a local atomic staging directory, optionally convert, and
                # validate in a killable subprocess. No NFS/archive/PDF work runs in the
                # Flask process. The original is untouched until the final DB commit.
                source_was_copied = _should_preserve_import_source(original_source_path)
                import_control.raise_if_cancelled()
                try:
                    preparation = prepare_import_file(
                        original_source_path,
                        file_data['parsed'].get('format'),
                        import_config.get('auto_convert_to_cbz', True),
                        _import_staging_directory(),
                        timeout=IMPORT_STEP_TIMEOUT_SECONDS,
                        cancel_check=import_control.cancel_requested,
                    )
                except ImportWorkerCancelled:
                    import_control.raise_if_cancelled()
                    raise
                import_control.raise_if_cancelled()
                staged_source_path = preparation['path']
                source_path = staged_source_path
                file_data['filename'] = preparation['filename']
                file_data['parsed']['format'] = preparation['format']
                conversion_message = preparation.get('conversion_message', '')
                integrity_error = preparation.get('validation_error')
                try:
                    _import_file_validity_cache[(
                        original_source_path, os.path.getsize(safe_source_path),
                        os.path.getmtime(safe_source_path)
                    )] = integrity_error
                except OSError:
                    pass
                if integrity_error and not file_data.get('forceImport'):
                    raise ValueError(f"Fichier corrompu, import refusé : {integrity_error}")
                elif integrity_error:
                    conversion_message = (conversion_message + ' - ' if conversion_message else '') \
                        + f"Importé malgré une corruption connue : {integrity_error}"

                # The shared scan/import lock now covers only final destination and DB
                # mutation for this one file. Slow staging/conversion/validation above
                # does not block another series scan or monopolize an entire batch.
                if not _import_execution_lock.acquire(timeout=lock_timeout):
                    raise TimeoutError("Finalisation reportée: un scan/import modifie déjà la bibliothèque")
                per_file_lock_acquired = True
                # Dernier point d'annulation : au-delà, le fichier est finalisé d'un bloc.
                import_control.raise_if_cancelled()
                rollback_source_path = original_source_path

                overridden_from = file_data['parsed'].get('tracked_volume_overridden_from')
                if overridden_from is not None:
                    conversion_message = (conversion_message + ' - ' if conversion_message else '') \
                        + f"Numéro de tome corrigé : {file_data['parsed'].get('volume')} (recherché) au lieu de {overridden_from} (nom de fichier)"

                # Récupérer ou créer la série
                conn = sqlite3.connect(current_app.config['DATABASE'], timeout=120.0, check_same_thread=False)
                cursor = conn.cursor()

                if destination.get('is_new_series'):
                    # Créer une nouvelle série
                    series_title = sanitize_path_component(destination['series_title'], 'Nom de série')
                    library_id = destination['library_id']

                    # Ne jamais faire confiance au library_path fourni par le client: on le
                    # re-résout depuis la base à partir du library_id, sans quoi un
                    # library_path arbitraire permettrait de créer/déplacer des fichiers
                    # n'importe où sur le système accessible au conteneur
                    cursor.execute('SELECT path FROM libraries WHERE id = ?', (library_id,))
                    library_row = cursor.fetchone()
                    if not library_row:
                        raise UnsafePathError(f"Bibliothèque introuvable: {library_id}")
                    library_path = library_row[0]

                    # Créer le dossier de la série DANS le dossier de la bibliothèque
                    series_path = resolve_within(os.path.join(library_path, series_title), library_path)
                    os.makedirs(series_path, exist_ok=True)

                    # Éviter les doublons: si plusieurs fichiers d'un même import sont
                    # marqués "nouvelle série" avec le même titre, réutiliser la série
                    # créée par le premier fichier plutôt que d'en insérer une deuxième.
                    # Vérifie AUSSI par path (voir create_series ci-dessus pour le
                    # contexte complet: régression réelle #Lesmémés 589/1084, un titre
                    # reformulé différemment - même dossier disque - créait une
                    # deuxième série vide) - le path est la seule identité stable,
                    # jamais le titre.
                    cursor.execute('''
                        SELECT id FROM series WHERE library_id = ? AND (title = ? OR path = ?)
                    ''', (library_id, series_title, series_path))
                    existing_series = cursor.fetchone()

                    if existing_series:
                        series_id = existing_series[0]
                    else:
                        cursor.execute('''
                            INSERT INTO series (library_id, title, path, total_volumes, missing_volumes, has_parts)
                            VALUES (?, ?, ?, 0, '[]', 0)
                        ''', (library_id, series_title, series_path))
                        series_id = cursor.lastrowid
                        from blueprints.ai.auto_tag import queue_new_series
                        queue_new_series(cursor, [series_id])

                        # Le match Bédéthèque choisi côté client au moment de créer la
                        # série ("➕ Créer une nouvelle série" + icône Bédéthèque de la
                        # modale, voir openBedethequeImportModal dans import.js) était
                        # jusqu'ici silencieusement perdu: execute_import créait bien la
                        # ligne series, mais bedetheque_url n'était jamais lu depuis
                        # destination. "normalement des qu'on crée une série ça doit être
                        # crée [avec ses métadonnées]" - le scrape complet + l'écriture
                        # ComicInfo sont maintenant déclenchés juste après la boucle
                        # d'import (voir new_series_with_bedetheque plus bas), en
                        # arrière-plan (même mécanisme que le bouton "MAJ métadonnées"):
                        # pas ici même, dans la boucle, où le fichier vient tout juste
                        # d'être déplacé et n'a pas encore sa ligne volumes committée.
                        bedetheque_url = destination.get('bedetheque_url')
                        if bedetheque_url:
                            cursor.execute('UPDATE series SET bedetheque_url = ? WHERE id = ?', (bedetheque_url, series_id))
                            new_series_with_bedetheque[series_id] = {'title': series_title, 'url': bedetheque_url}

                    # Enregistrer le series_id dans destination pour mise à jour ultérieure
                    destination['series_id'] = series_id
                    target_dir = series_path
                else:
                    # Utiliser une série existante
                    series_id = destination['series_id']
                    series_title = destination['series_title']

                    cursor.execute('SELECT path FROM series WHERE id = ?', (series_id,))
                    series_row = cursor.fetchone()
                    if not series_row or not series_row[0]:
                        raise UnsafePathError(f"Série introuvable ou sans dossier: {series_id}")
                    target_dir = series_row[0]

                    # os.path.isdir plutôt que resolve_within ici: series.path vient de
                    # la base (pas d'une entrée utilisateur à valider), mais un dossier
                    # peut avoir été supprimé/déplacé manuellement hors de l'app depuis le
                    # dernier scan - le recréer silencieusement au même endroit reste sûr
                    # et attendu (comportement identique à l'ancien code sur ce point).
                    os.makedirs(target_dir, exist_ok=True)

                # Construire le chemin de destination
                target_path = os.path.join(target_dir, file_data['filename'])

                # Vérifier si un fichier/placeholder existe déjà pour ce même tome
                existing_volume_id, existing_file_path, existing_file_size, existing_format = \
                    _find_existing_volume_for_import(cursor, series_id, file_data['parsed'], single_album=bool(destination.get('is_single_album')),
                                                     source_name=file_data.get('filename'))

                action_taken = None
                placeholder_volume_id = None
                # Comicinfo/cover du tome remplacé, capturés avant sa suppression - une
                # meilleure qualité de fichier ne doit pas faire perdre les métadonnées
                # déjà connues (Bédéthèque ou autre) du tome qu'il remplace (voir plus bas,
                # utilisé comme repli au moment de l'INSERT du nouveau fichier)
                carried_comicinfo = None
                carried_cover_path = None

                # Si un fichier existe déjà pour ce volume
                if existing_file_path and os.path.exists(existing_file_path):
                    # "I did remplacer le fichier but it did not work because got
                    # duplicate error. this should be bypassed when I click remplacer" -
                    # is_better_volume (comparaison de taille) est pensée pour un import
                    # AUTOMATIQUE sans humain dans la boucle, où un fichier plus petit/égal
                    # est très probablement un doublon sans intérêt. "Remplacer le fichier"
                    # (upload_series_file, series-detail) est une action manuelle
                    # explicite: l'utilisateur a déjà décidé que CE fichier doit remplacer
                    # l'actuel, quelle que soit sa taille (ex: remplacer un gros fichier
                    # corrompu par un plus petit mais valide) - la comparaison de taille
                    # n'a plus lieu d'être ici, voir destination['force_replace'].
                    if destination.get('force_replace') or is_better_volume(source_size, existing_file_size):
                        # Le nouveau fichier est préféré : remplacer. L'ancien fichier est
                        # supprimé directement ("remove the logic of old and doublons
                        # files [...] the safety net is not useful") - plus de copie de
                        # sauvegarde dans _old_files.
                        print(f"Remplacement: {file_data['filename']} > {os.path.basename(existing_file_path)}")
                        # Backup temporaire dans le même dossier: l'ancien fichier reste
                        # récupérable jusqu'au commit du nouveau volume.
                        old_backup_path = f"{existing_file_path}.bullarr-backup-{uuid.uuid4().hex}"
                        os.replace(existing_file_path, old_backup_path)

                        # Récupérer comicinfo/cover de l'ancien tome avant de le supprimer
                        cursor.execute('SELECT comicinfo, cover_path FROM volumes WHERE filepath = ?', (existing_file_path,))
                        carried_row = cursor.fetchone()
                        if carried_row:
                            carried_comicinfo = carried_row[0]
                            carried_cover_path = carried_row[1]

                        # Supprimer l'ancien volume de la base de données
                        cursor.execute('DELETE FROM volumes WHERE filepath = ?', (existing_file_path,))

                        # L'ancien fichier est maintenant en backup: si le nom visé existe
                        # encore, c'est le fichier d'un AUTRE tome de la série. Même suffixe
                        # que l'import normal plutôt que de l'écraser (transfer_import_file
                        # remplace la cible sans prévenir).
                        target_path = _unique_import_target_path(target_dir, file_data['filename'])

                        # Copier les fichiers dont la source n'est pas inscriptible
                        # (montage NFS en lecture seule, ex: aMule); déplacer les autres.
                        # "the reliable fix would be: after the library volumes row and
                        # import-history record are committed, always mark the tracking
                        # row imported, regardless of whether the source was moved or
                        # copied" - même correctif que le "Doublon ignoré" plus bas:
                        # appelé inconditionnellement, pas seulement dans la branche
                        # "déplacé".
                        moved_target_path = target_path
                        transfer_import_file(
                            source_path, moved_target_path, _import_staging_directory(),
                            timeout=IMPORT_STEP_TIMEOUT_SECONDS,
                        )
                        tracking_finalization = (original_source_path, destination, 'imported', source_was_copied)
                        action_taken = 'replaced'
                        replaced_count += 1
                        
                        # Ajouter à la liste de logs
                        logs_to_record.append({
                            'file_id': file_id,
                            'operation_id': operation_id,
                            'filename': file_data['filename'],
                            'source_path': original_source_path or source_path,
                            'destination_path': target_path,
                            'series_title': series_title,
                            'series_id': series_id,
                            'action': 'replaced',
                            'status': 'success',
                            'message': conversion_message,
                            'parsed_volume': _volume_fields_for_history(file_data['parsed'])
                        })

                    else:
                        # Le nouveau fichier est plus petit ou égal : pas d'intérêt à
                        # l'importer, supprimé directement ("remove the logic of old and
                        # doublons files [...] remove also the explanation when
                        # importing") - plus de copie dans _doublons ni de message détaillé
                        # (format/taille comparés) dans Historique, juste l'action.
                        # Voir le même correctif dans la vérification anticipée plus
                        # haut ("once Doublon ignoré -> state will be imported. so
                        # nothing should go after that") - le suivi doit toujours être
                        # clos ici, que la source ait été supprimée ou préservée.
                        source_was_copied = _should_preserve_import_source(original_source_path)
                        if not source_was_copied and os.path.exists(safe_source_path):
                            os.remove(safe_source_path)
                        if staged_source_path and os.path.exists(staged_source_path):
                            os.remove(staged_source_path)
                            try:
                                os.rmdir(os.path.dirname(staged_source_path))
                            except OSError:
                                pass
                        tracking_finalizations.append((original_source_path, destination, 'skipped', source_was_copied))
                        action_taken = 'skipped_duplicate'
                        skipped_count += 1

                        # Ajouter à la liste de logs
                        logs_to_record.append({
                            'file_id': file_id,
                            'operation_id': operation_id,
                            'filename': file_data['filename'],
                            'source_path': original_source_path or source_path,
                            'destination_path': '',
                            'series_title': series_title,
                            'action': 'skipped',
                            'status': 'success',
                            'message': 'Doublon ignoré',
                            'parsed_volume': _volume_fields_for_history(file_data['parsed'])
                        })

                        conn.close()
                        continue
                else:
                    # Pas de fichier existant : import normal - ou tome "placeholder"
                    # Bédéthèque (filepath NULL, voir add_series_from_bedetheque) pour
                    # ce numéro, que ce fichier transforme en tome réellement possédé
                    if existing_volume_id:
                        placeholder_volume_id = existing_volume_id

                    # Si le fichier de destination existe déjà (même nom de fichier)
                    target_path = _unique_import_target_path(target_dir, file_data['filename'])

                    # Copier les fichiers dont la source n'est pas inscriptible (montage
                    # NFS en lecture seule, ex: aMule); déplacer les autres. Même
                    # correctif que la branche "replaced" ci-dessus: le suivi est
                    # toujours clos une fois le volume réellement committé, que la
                    # source ait été déplacée ou copiée.
                    moved_target_path = target_path
                    transfer_import_file(
                        source_path, moved_target_path, _import_staging_directory(),
                        timeout=IMPORT_STEP_TIMEOUT_SECONDS,
                    )
                    tracking_finalization = (original_source_path, destination, 'imported', source_was_copied)
                    action_taken = 'imported'
                    imported_count += 1

                    # Ajouter à la liste de logs
                    logs_to_record.append({
                        'file_id': file_id,
                        'operation_id': operation_id,
                        'filename': file_data['filename'],
                        'source_path': original_source_path or source_path,
                        'destination_path': target_path,
                        'series_title': series_title,
                        'series_id': series_id,
                        'action': 'imported',
                        'status': 'success',
                        'message': conversion_message,
                        'parsed_volume': _volume_fields_for_history(file_data['parsed'])
                    })

                # Ajouter le volume à la base de données (sauf si skipped)
                if action_taken != 'skipped_duplicate':
                    parsed = file_data['parsed']
                    page_count = scanner.get_page_count(target_path, parsed.get('format'))

                    if placeholder_volume_id:
                        # Transforme le placeholder en tome possédé (UPDATE, même id) -
                        # conserve son titre/couverture Bédéthèque tant que le fichier
                        # importé n'en fournit pas lui-même (comme au scan, voir
                        # scan_directory)
                        cursor.execute('SELECT comicinfo, cover_path FROM volumes WHERE id = ?', (placeholder_volume_id,))
                        placeholder_row = cursor.fetchone()
                        placeholder_comicinfo = placeholder_row[0] if placeholder_row else None
                        placeholder_cover_path = placeholder_row[1] if placeholder_row else None
                        volume_comicinfo = scanner.read_comicinfo(target_path, parsed.get('format'))
                        volume_cover_path = scanner.extract_volume_cover(target_path, parsed.get('format'))

                        # Bédéthèque fait référence (CLAUDE.md: "Bédéthèque est la source de
                        # vérité"), donc ses champs (déjà en base sur le placeholder)
                        # doivent toujours GAGNER sur le ComicInfo.xml embarqué dans le
                        # fichier importé, pas seulement combler ce qu'il lui manque - "le
                        # comicinfo.xml doit toujours être corrigé par les métadonnées
                        # bedetheque importées de la base". Le fichier ne comble plus que
                        # les champs que Bédéthèque n'a lui-même pas fournis (ex: rien
                        # scrapé pour ce champ précis).
                        placeholder_dict = json.loads(placeholder_comicinfo) if placeholder_comicinfo else {}
                        resolved_dict = dict(volume_comicinfo or {})
                        resolved_dict.update({k: v for k, v in placeholder_dict.items() if v not in (None, '')})
                        resolved_dict = _merge_cached_bedetheque_comicinfo(
                            cursor, series_id, series_title, parsed.get('volume'), resolved_dict
                        )
                        resolved_comicinfo = json.dumps(resolved_dict) if resolved_dict else None
                        # "all the data from an album is taken from bedetheque not
                        # from the file itself. unless it is releaser and quality" -
                        # author/year suivent la même règle "Bédéthèque gagne" que le
                        # comicinfo juste au-dessus, jamais la devinette brute du nom
                        # de fichier (parsed.get('author')/('year')) - même fonction
                        # que apply_volume_comicinfo, voir derive_author_year_from_comicinfo.
                        author_value, year_value = derive_author_year_from_comicinfo(resolved_dict)

                        cursor.execute('''
                            UPDATE volumes SET
                                part_number = ?, part_name = ?, filename = ?, filepath = ?,
                                filesystem_present = 1, filesystem_checked_at = CURRENT_TIMESTAMP,
                                author = ?, year = ?, resolution = ?, release_group = ?, file_size = ?, page_count = ?,
                                format = ?, comicinfo = ?, cover_path = ?
                            WHERE id = ?
                        ''', (
                            parsed.get('part_number'), parsed.get('part_name'),
                            os.path.basename(target_path), target_path, author_value, year_value,
                            parsed.get('resolution'), parsed.get('group'), source_size, page_count, parsed.get('format'),
                            resolved_comicinfo,
                            volume_cover_path or placeholder_cover_path,
                            placeholder_volume_id
                        ))
                        new_volume_ids.append(placeholder_volume_id)
                        # "BD Importé: Name of the volume (the rename version), Lien to
                        # bedetheque" - _notify_import_completed a besoin de l'id du
                        # volume pour relire son nom APRÈS renommage (_rename_new_volumes_
                        # after_import tourne avant la notification) plutôt que le nom brut
                        # déjà périmé de logs_to_record. logs_to_record[-1] est bien
                        # l'entrée de CE fichier: un seul append par fichier par itération,
                        # toujours avant ce point.
                        logs_to_record[-1]['volume_id'] = placeholder_volume_id

                        # DB-first (voir apply_volume_comicinfo/CLAUDE.md): la DB est déjà à
                        # jour ci-dessus, on projette maintenant ces mêmes données dans le
                        # fichier qui vient d'être importé - sans ça le ComicInfo.xml du
                        # placeholder (déjà connu depuis la création de la série via
                        # Bédéthèque) ne serait jamais réellement écrit dans le fichier avant
                        # un futur "MAJ métadonnées" manuel, alors que la donnée est déjà là.
                        if resolved_comicinfo and (parsed.get('format') or '').lower() in WRITABLE_FORMATS:
                            try:
                                merged = json.loads(resolved_comicinfo)
                                title_case_fields = {
                                    field: merged[field.lower()]
                                    for field in COMICINFO_FIELDS if field.lower() in merged
                                }
                                if title_case_fields:
                                    write_comicinfo_cbz(target_path, title_case_fields)
                            except Exception as e:
                                print(f"⚠️ Écriture ComicInfo.xml impossible pour {target_path}: {e}")
                    else:
                        # Couverture extraite tout de suite plutôt que d'attendre un scan
                        # ultérieur - sinon un volume tout juste importé (série neuve, pas
                        # de placeholder à transformer) reste sans cover_path et
                        # update_series_stats() n'a rien à mettre dans local_cover_path (la
                        # fiche retombe alors sur la cover Bédéthèque/Komga jusqu'au
                        # prochain scan complet). Pas de lecture du ComicInfo.xml du fichier
                        # ici en revanche: Bédéthèque fait référence (voir CLAUDE.md), le
                        # ComicInfo est ÉCRIT depuis les données déjà en base (la série est
                        # censée avoir déjà été créée/matchée à partir de Bédéthèque en
                        # amont, voir add_series_from_bedetheque), jamais lu depuis le
                        # fichier à l'import. carried_comicinfo/carried_cover_path (non vides
                        # uniquement si ce tome remplace un fichier existant, voir plus haut)
                        # reprennent ce qui était déjà connu pour CE numéro de tome plutôt que
                        # de perdre ces métadonnées simplement parce que le fichier a changé.
                        volume_cover_path = scanner.extract_volume_cover(target_path, parsed.get('format')) or carried_cover_path
                        resolved_comicinfo = carried_comicinfo
                        title_case_fields = None

                        # Repli ultime: aucune donnée à reporter (ni placeholder, ni
                        # ancien volume remplacé) - reconstruit le ComicInfo directement
                        # depuis series.bedetheque_albums (copie DB de la fiche Bédéthèque
                        # complète, voir BedethequeDatabase.update_series_bedetheque_info)
                        # plutôt que de laisser le tome sans métadonnées jusqu'à un futur
                        # "MAJ métadonnées" manuel. Aucun appel réseau: tout vient de la DB.
                        if not resolved_comicinfo:
                            cursor.execute('''
                                SELECT bedetheque_url, bedetheque_albums, bedetheque_description,
                                       bedetheque_genre, bedetheque_scenaristes, bedetheque_dessinateurs,
                                       bedetheque_editeurs
                                FROM series WHERE id = ?
                            ''', (series_id,))
                            series_bd_row = cursor.fetchone()
                            if series_bd_row and series_bd_row[0] and series_bd_row[1]:
                                bd_albums = json.loads(series_bd_row[1])
                                local_volume_adapter = {
                                    'volume_number': parsed.get('volume'),
                                    'is_integral': parsed.get('is_integral'),
                                    'integral_number': parsed.get('integral_number'),
                                    'is_hs': parsed.get('is_hs'),
                                    'hs_number': parsed.get('hs_number'),
                                    'is_episode': parsed.get('is_episode'),
                                    'episode_number': parsed.get('episode_number'),
                                }
                                bd_volume = match_bedetheque_volume(bd_albums, local_volume_adapter)
                                if bd_volume:
                                    series_info_dict = {
                                        'url': series_bd_row[0],
                                        'description': series_bd_row[2],
                                        'genre': series_bd_row[3],
                                        'scenaristes': (series_bd_row[4] or '').split(', ') if series_bd_row[4] else [],
                                        'dessinateurs': (series_bd_row[5] or '').split(', ') if series_bd_row[5] else [],
                                        'editeurs': (series_bd_row[6] or '').split(', ') if series_bd_row[6] else [],
                                    }
                                    title_case_fields = build_comicinfo_fields(
                                        parsed.get('volume'), series_title, series_info_dict, bd_volume
                                    )
                                    if title_case_fields:
                                        resolved_comicinfo = json.dumps(
                                            {k.lower(): v for k, v in title_case_fields.items()}
                                        )

                        # "all the data from an album is taken from bedetheque not
                        # from the file itself. unless it is releaser and quality" -
                        # même règle que le site UPDATE ci-dessus: author/year ne
                        # viennent jamais de parsed.get('author')/('year') (devinette
                        # du nom de fichier), voir derive_author_year_from_comicinfo.
                        author_value, year_value = derive_author_year_from_comicinfo(
                            json.loads(resolved_comicinfo) if resolved_comicinfo else {}
                        )

                        cursor.execute('''
                            INSERT INTO volumes
                            (series_id, part_number, part_name, volume_number, filename, filepath,
                             filesystem_present, filesystem_checked_at, author, year, resolution, release_group, file_size, page_count, format,
                             is_integral, integral_number, is_hs, hs_number, is_episode, episode_number,
                             is_special, special_label, comicinfo, cover_path, is_bis, bis_suffix)
                            VALUES (?, ?, ?, ?, ?, ?, 1, CURRENT_TIMESTAMP, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ''', (
                            series_id, parsed.get('part_number'), parsed.get('part_name'), parsed.get('volume'),
                            os.path.basename(target_path), target_path, author_value, year_value,
                            parsed.get('resolution'), parsed.get('group'), source_size, page_count, parsed.get('format'),
                            int(bool(parsed.get('is_integral'))), parsed.get('integral_number'),
                            int(bool(parsed.get('is_hs'))), parsed.get('hs_number'),
                            int(bool(parsed.get('is_episode'))), parsed.get('episode_number'),
                            int(bool(parsed.get('is_special'))), parsed.get('special_label'),
                            resolved_comicinfo,
                            volume_cover_path,
                            int(bool(parsed.get('is_bis') and parsed.get('volume') is not None)),
                            (parsed.get('bis_suffix') or 'Bis') if parsed.get('is_bis') and parsed.get('volume') is not None else None
                        ))
                        new_volume_ids.append(cursor.lastrowid)
                        # Voir commentaire jumeau ci-dessus (branche placeholder->possédé).
                        logs_to_record[-1]['volume_id'] = cursor.lastrowid

                        # Projection DB-first dans le fichier (voir apply_volume_comicinfo/
                        # CLAUDE.md) - même logique que pour un placeholder transformé
                        if resolved_comicinfo and (parsed.get('format') or '').lower() in WRITABLE_FORMATS:
                            try:
                                if title_case_fields is None:
                                    merged = json.loads(resolved_comicinfo)
                                    title_case_fields = {
                                        field: merged[field.lower()]
                                        for field in COMICINFO_FIELDS if field.lower() in merged
                                    }
                                if title_case_fields:
                                    write_comicinfo_cbz(target_path, title_case_fields)
                            except Exception as e:
                                print(f"⚠️ Écriture ComicInfo.xml impossible pour {target_path}: {e}")

                conn.commit()
                conn.close()

                # Staging guaranteed that the original was untouched throughout the
                # transaction. Remove a writable source only after the destination and
                # volume row are durable; read-only/NFS sources remain preserved.
                if tracking_finalization and not source_was_copied \
                        and original_source_path and os.path.exists(safe_source_path):
                    try:
                        os.remove(safe_source_path)
                    except OSError as cleanup_error:
                        print(f"⚠️ Source importée non supprimée {original_source_path}: {cleanup_error}")

                # Mettre ceci en file uniquement après la réussite de la transaction des
                # volumes. Si une étape précédente lève une exception, le chemin d'erreur
                # restaure la source et le suivi reste réessayable au lieu d'être marqué
                # importé à tort.
                if tracking_finalization:
                    tracking_finalizations.append(tracking_finalization)

                # Le nouveau volume est maintenant durable; le backup de remplacement
                # peut être supprimé sans risque.
                if old_backup_path and os.path.exists(old_backup_path):
                    try:
                        os.remove(old_backup_path)
                    except OSError as cleanup_error:
                        print(f"⚠️ Backup temporaire non supprimé {old_backup_path}: {cleanup_error}")

            except Exception as e:
                # "database is locked" par accumulation: conn (ouverte plus haut dès
                # qu'une série existante/nouvelle a été résolue) n'était jamais fermée sur
                # ce chemin - une exception survenant APRÈS le shutil.move mais AVANT le
                # commit final laissait une transaction ouverte (parfois avec un DELETE
                # déjà exécuté dessus, cas du remplacement) livrée au ramasse-miettes
                # Python au lieu d'un rollback+close déterministe, avec pour pire
                # conséquence un fichier réellement déplacé dans la bibliothèque sans
                # aucune ligne volumes pour le représenter (orphelin jusqu'au prochain
                # scan complet). rollback() annule proprement toute écriture partielle
                # avant de fermer.
                if conn is not None:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    try:
                        conn.close()
                    except Exception:
                        pass

                # SQLite ne peut pas annuler un déplacement filesystem. Restaurer le
                # fichier source lorsque l'échec survient après shutil.move() - ou
                # simplement supprimer la copie orpheline lorsque la source a été
                # PRÉSERVÉE (source_was_copied, voir _should_preserve_import_source):
                # le fichier d'origine est toujours intact à son emplacement, rien à
                # restaurer.
                try:
                    if moved_target_path and os.path.exists(moved_target_path) and rollback_source_path:
                        # The original is always preserved until commit by the staging
                        # design, so rollback only removes the uncommitted destination.
                        os.remove(moved_target_path)
                except Exception as restore_error:
                    print(f"⚠️ Restauration du fichier importé impossible: {restore_error}")

                # Restaurer l'ancien fichier remplacé s'il existe encore en backup.
                try:
                    if old_backup_path and os.path.exists(old_backup_path):
                        if existing_file_path and not os.path.exists(existing_file_path):
                            os.replace(old_backup_path, existing_file_path)
                        else:
                            os.remove(old_backup_path)
                except Exception as restore_old_error:
                    print(f"⚠️ Restauration de l'ancien volume impossible: {restore_old_error}")

                if isinstance(e, import_control.ImportCancelled):
                    # Annulé : le fichier ne repart pas tout seul 30 s plus tard avec
                    # l'import automatique, il attend un clic sur « Importer ».
                    try:
                        from .import_history import mark_import_file_manual
                        mark_import_file_manual(file_data.get('filepath'))
                    except Exception:
                        pass
                failed_count += 1
                failures.append({
                    'file': file_data['filename'],
                    # file_data.get(...), pas la variable locale source_path: si l'exception
                    # vient de son AFFECTATION elle-même (source_path = file_data['filepath']
                    # tout en haut du bloc try), la variable ne serait pas encore définie.
                    'filepath': file_data.get('filepath'),
                    'error': str(e)
                })

                from .scheduler import library_import_scheduler, MAX_AUTO_IMPORT_CORRUPTION_RETRIES
                from .scheduler import is_transient_import_error
                is_corruption = (is_transient_import_error(str(e))
                                 or is_transient_import_error(f'{type(e).__name__}: {e}'))
                prior_failures = library_import_scheduler._failure_counts.get(file_data.get('filepath'), 0)
                just_became_exhausted = is_corruption and prior_failures == MAX_AUTO_IMPORT_CORRUPTION_RETRIES
                suppress_log = is_corruption and not just_became_exhausted
                if suppress_log:
                    any_suppressed_failure = True

                # Ce fichier précis a échoué après être passé en 'importing' plus haut -
                # revenir à 'completed' ("waiting to import") plutôt que de rester bloqué
                # en 'importing' pour de bon, pour qu'un prochain passage le reprenne.
                failed_tracking_id = (file_data.get('destination') or {}).get('tracking_id')
                if failed_tracking_id:
                    mark_download_completed(failed_tracking_id)

                if suppress_log:
                    from .import_history import delete_import_file_row
                    delete_import_file_row(file_id)
                else:
                    print(f"Erreur import {file_data['filename']}: {e}")
                    # Ajouter à la liste de logs
                    logs_to_record.append({
                        'file_id': file_id,
                        'operation_id': operation_id,
                        'filename': file_data['filename'],
                        # source_path (variable locale, pas file_data['filepath']): reflète
                        # le chemin RÉEL au moment de l'échec, y compris après une conversion
                        # cbr/pdf/zip->cbz qui l'a déjà réassigné vers un nouveau fichier -
                        # file_data['filepath'] reste figé sur le chemin D'ORIGINE, pointant
                        # vers un fichier qui n'existe alors déjà plus.
                        'source_path': original_source_path or source_path,
                        'destination_path': '',
                        # Série visée et tome lu dans le nom : l'album reste identifiable dans
                        # l'historique même quand l'import échoue (fichier corrompu…).
                        'series_title': (file_data.get('destination') or {}).get('series_title') or '',
                        'action': 'failed',
                        'status': 'error',
                        'message': str(e),
                        'parsed_volume': _volume_fields_for_history(file_data.get('parsed') or {})
                    })
                    import traceback
                    traceback.print_exc()
            finally:
                if per_file_lock_acquired:
                    _import_execution_lock.release()
                claimed_path = original_source_path or file_data.get('filepath')
                if claimed_path:
                    release_import_file(claimed_path, operation_id)
                if staged_source_path and os.path.exists(staged_source_path):
                    try:
                        os.remove(staged_source_path)
                        os.rmdir(os.path.dirname(staged_source_path))
                    except OSError:
                        pass

        # Mettre à jour EN PLACE les lignes "en cours" créées par log_import_file_started
        # (voir plus haut) avec le sort réel de chaque fichier, APRÈS la fin de la boucle
        # d'import pour éviter les problèmes de verrou SQLite - remplace l'ancien INSERT
        # différé (log_import_file) par un UPDATE sur l'id déjà connu (file_id), sauf si
        # ce fichier n'a jamais eu de ligne "en cours" (file_id absent/None, ex: log_import_file_started
        # lui-même en échec) où l'on retombe sur l'ancien comportement (nouvelle ligne).
        for log_entry in logs_to_record:
            try:
                if log_entry.get('file_id') is not None:
                    update_import_file(
                        log_entry['file_id'],
                        log_entry['source_path'],
                        log_entry['destination_path'],
                        log_entry['series_title'],
                        log_entry['action'],
                        log_entry['status'],
                        log_entry.get('message', ''),
                        log_entry.get('parsed_volume')
                    )
                    continue
                log_import_file(
                    log_entry['operation_id'],
                    log_entry['filename'],
                    log_entry['source_path'],
                    log_entry['destination_path'],
                    log_entry['series_title'],
                    log_entry['action'],
                    log_entry['status'],
                    log_entry.get('message', ''),
                    log_entry.get('parsed_volume')
                )
            except Exception as log_err:
                print(f"Erreur lors de l'enregistrement du log: {log_err}")

        tracking_id_file_counts = Counter(
            d.get('tracking_id') for _, d, _, _ in tracking_finalizations
            if d and d.get('tracking_id') is not None
        )
        if tracking_id_file_counts:
            conn = sqlite3.connect(current_app.config['DATABASE'], timeout=30.0)
            conn.executemany(
                # Un import d'un seul tome ne prouve pas qu'un pack ne contient qu'un
                # fichier. Ne jamais rétrograder un pack déjà identifié comme tel.
                "UPDATE active_downloads SET is_pack = 1 "
                "WHERE id = ? AND expected_volume_count IS NULL",
                [(tid,) for tid, count in tracking_id_file_counts.items() if count > 1]
            )
            conn.commit()
            conn.close()

        # C'est seulement maintenant, après l'écriture de la transaction des volumes et
        # de sa ligne d'historique, que le suivi du téléchargement est finalisé. Cela
        # couvre aussi les sources en lecture seule : la source peut rester sur le point
        # de montage après copy(), mais la destination est déjà un volume durable et le
        # suivi ne doit pas rester bloqué dans ``importing``.
        for source_path, destination, outcome, source_was_copied in tracking_finalizations:
            _maybe_complete_tracking_after_move(
                source_path, destination, outcome=outcome,
                source_was_copied=source_was_copied
            )
            # Les autres lignes de suivi de la même release ne doivent pas rester en attente.
            try:
                from blueprints.missing_monitor.downloader import finalize_sibling_downloads
                finalize_sibling_downloads(
                    os.path.basename(source_path or ''), (destination or {}).get('series_id'),
                    (destination or {}).get('tracking_id'), outcome
                )
            except Exception as sibling_error:
                print(f"⚠️ Fermeture des suivis jumeaux impossible pour {source_path}: {sibling_error}")

        # Mettre à jour les statistiques des séries concernées
        conn = sqlite3.connect(current_app.config['DATABASE'], timeout=120.0, check_same_thread=False)
        cursor = conn.cursor()

        # Récupérer toutes les séries uniques qui ont reçu des fichiers
        series_ids = set()
        for file_data in files_to_import:
            dest = file_data.get('destination')
            if dest and dest.get('series_id'):
                series_ids.add(dest['series_id'])

        # Mettre à jour chaque série
        for series_id in series_ids:
            scanner.update_series_stats(series_id, conn)

        # Renommer au format standard les fichiers tout juste importés (voir
        # _rename_new_volumes_after_import) - fait ici, après update_series_stats (qui
        # vient de fixer series.is_oneshot, utilisé par le gabarit de nom) et avant la
        # connexion suivante ci-dessous qui lit déjà le nom de fichier final
        _rename_new_volumes_after_import(conn, new_volume_ids)
        _mark_imported_volumes_present(conn, new_volume_ids)
        conn.commit()
        _start_missing_album_summaries_fill(current_app.config['DATABASE'], new_volume_ids)

        # Séries importées pas encore matchées à Komga - liste récupérée maintenant (avant
        # de fermer la connexion), mais le matching lui-même n'est tenté qu'à la toute fin
        # (voir plus bas): Komga doit d'abord avoir eu le temps de rescanner et de
        # connaître les fichiers qu'on vient de lui déplacer, sinon la recherche par titre
        # ne trouve rien pour une série toute neuve.
        #
        # Séries DÉJÀ matchées à Komga (komga_series_id IS NOT NULL): pas besoin de
        # matching par titre, mais chaque fichier tout juste importé/remplacé a quand même
        # besoin de son propre komga_book_id/url (_sync_komga_books, par livre) pour que
        # les liens directs "Ouvrir sur Komga" par tome existent. Rien d'autre ne rattrape
        # ça après coup: un scan complet ultérieur ne re-synchronise que les séries qu'IL
        # détecte comme changées (scanner.series_created_or_changed), et l'import écrit
        # les lignes `volumes` directement sans jamais passer par le scanner - une série
        # déjà matchée avant l'import restait donc avec des tomes fraîchement importés
        # sans aucun lien Komga, indéfiniment, jusqu'à un rescan manuel de cette série
        # Technical rationale retained for maintainability.
        unmatched_komga_series = []
        matched_komga_series = []
        touched_library_ids = set()
        if series_ids:
            placeholders = ','.join('?' * len(series_ids))
            cursor.execute(
                f'SELECT id, title FROM series WHERE id IN ({placeholders}) AND komga_series_id IS NULL',
                tuple(series_ids)
            )
            unmatched_komga_series = cursor.fetchall()
            cursor.execute(
                f'SELECT id, komga_series_id FROM series WHERE id IN ({placeholders}) AND komga_series_id IS NOT NULL',
                tuple(series_ids)
            )
            matched_komga_series = cursor.fetchall()
            cursor.execute(
                f'SELECT DISTINCT library_id FROM series WHERE id IN ({placeholders})',
                tuple(series_ids)
            )
            touched_library_ids = {row[0] for row in cursor.fetchall()}

        conn.close()

        # "normalement des qu'on crée une série ça doit être crée [avec ses métadonnées]"
        # - une série créée pendant CET import avec un bedetheque_url déjà choisi côté UI
        # récupère maintenant sa fiche complète et écrit le ComicInfo de ses tomes tout de
        # suite, plutôt que de rester sans aucune métadonnée tant que l'utilisateur ne
        # clique pas "MAJ métadonnées" à la main. Voir trigger_new_series_bedetheque_fetch
        # (même fonction réutilisée par POST /api/series/create - "creer une nouveau album
        # devrait faire un match bedetheque").
        for series_id, series_info in new_series_with_bedetheque.items():
            trigger_new_series_bedetheque_fetch(series_id, series_info['title'], series_info['url'])

        if imported_count or replaced_count:
            from blueprints.komga.client import trigger_scan_async
            trigger_scan_async()

        # Matching EBDZ automatique par titre pour les séries touchées par cet import (pas
        # de matching Bédéthèque ici: la série a déjà été créée/matchée à partir des
        # données Bédéthèque en amont, voir add_series_from_bedetheque - refaire un
        # matching ici serait redondant). Recherche locale en mémoire sur ed2k_links (voir
        # _bulk_ebdz_autodetect), pas d'appel réseau.
        for library_id in touched_library_ids:
            try:
                _bulk_ebdz_autodetect(library_id)
            except Exception:
                pass

        # Nettoyer les répertoires vides dans les répertoires d'import
        for root_dir in import_roots:
            if os.path.exists(root_dir):
                cleaned_dirs += cleanup_empty_directories(root_dir)

        if imported_count == 0 and replaced_count == 0 and skipped_count == 0 and failed_count == 0:
            delete_import_operation(operation_id)
        elif imported_count == 0 and replaced_count == 0 and skipped_count == 0 and failed_count > 0 and any_suppressed_failure:
            delete_import_operation(operation_id)
        elif imported_count == 0 and replaced_count == 0 and skipped_count == 0 and failed_count > 0:
            update_import_operation(operation_id, 'failed', imported_count, replaced_count, skipped_count, failed_count,
                                     details=f"{failures[0]['file']} : {failures[0]['error']}" if failures else None)
        else:
            update_import_operation(operation_id, 'completed', imported_count, replaced_count, skipped_count, failed_count)

        # La base et l'historique sont déjà committés. La synchronisation Komga est
        # secondaire et attend cinq secondes pour laisser démarrer son scan : ne pas
        # imposer cette attente à la requête d'import ni au cycle du planificateur.
        if unmatched_komga_series or matched_komga_series:
            threading.Thread(
                target=_sync_komga_after_import,
                args=(current_app._get_current_object(), unmatched_komga_series, matched_komga_series),
                daemon=True,
            ).start()

        print(f"✓ Import {operation_type} terminé: {imported_count} importés, {replaced_count} remplacés, {skipped_count} ignorés, {failed_count} erreurs")
        _notify_import_completed(imported_count, replaced_count, notify_source, logs_to_record)

        return True, operation_id, {
            'imported_count': imported_count,
            'replaced_count': replaced_count,
            'skipped_count': skipped_count,
            'failed_count': failed_count,
            'failures': failures,
            'cleaned_directories': cleaned_dirs
        }

    except Exception as e:
        print(f"✗ Erreur lors de l'import {operation_type}: {e}")
        import traceback
        traceback.print_exc()
        if operation_id:
            try:
                update_import_operation(operation_id, 'failed', imported_count, replaced_count, skipped_count, failed_count, details=str(e)[:500])
            except Exception as update_err:
                print(f"Erreur lors du marquage de l'opération en échec: {update_err}")
        return True, operation_id, {
            'imported_count': imported_count,
            'replaced_count': replaced_count,
            'skipped_count': skipped_count,
            'failed_count': failed_count,
            'failures': failures,
            'cleaned_directories': cleaned_dirs,
            'error': error_message(e)
        }
    finally:
        if operation_id:
            release_import_files(operation_id)
            import_control.unregister_operation(operation_id)


@library_bp.route('/api/import/execute', methods=['POST'])
def execute_import():
    """Exécute l'import (manuel) des fichiers sélectionnés depuis /import - voir
    _execute_import_batch pour le cœur partagé avec execute_auto_import."""
    data = request.json
    files_to_import = data.get('files', [])
    if not files_to_import:
        return jsonify({'error': 'Aucun fichier à importer'}), 400
    import_control.clear_stop()

    lock_acquired, operation_id, stats = _execute_import_batch(
        files_to_import, operation_type='manual_import', lock_timeout=180,
        strict_missing_file=True, notify_source='manuel'
    )
    if not lock_acquired:
        return jsonify({'error': "Un autre import est déjà en cours, réessayez dans quelques instants"}), 409
    if stats.get('error'):
        return jsonify({'error': stats['error']}), 500

    return jsonify({
        'success': True,
        'imported_count': stats['imported_count'],
        'replaced_count': stats['replaced_count'],
        'skipped_count': stats['skipped_count'],
        'failed_count': stats['failed_count'],
        'failures': stats['failures'],
        'cleaned_directories': stats['cleaned_directories']
    })


@library_bp.route('/api/series/<int:series_id>/reading-lists', methods=['PUT'])
def set_series_reading_lists(series_id):
    """Met à jour les listes personnelles d'une série: « à lire plus tard » et « favori ».
    Corps JSON partiel: seules les clés fournies sont modifiées."""
    data = request.get_json(silent=True) or {}
    columns = {'to_read_later': 'to_read_later', 'is_favorite': 'is_favorite'}
    updates = {column: 1 if data[key] else 0 for key, column in columns.items() if key in data}
    if not updates:
        return jsonify({'success': False, 'error': 'Aucune liste à modifier'}), 400

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute('SELECT 1 FROM series WHERE id = ?', (series_id,))
        if cursor.fetchone() is None:
            return jsonify({'success': False, 'error': 'Série introuvable'}), 404
        from blueprints.auth.roles import is_reader, set_personal_lists
        if is_reader():
            return jsonify({'success': True, **set_personal_lists(series_id, updates)})
        assignments = ', '.join(f'{column} = ?' for column in updates)
        cursor.execute(f'UPDATE series SET {assignments} WHERE id = ?', (*updates.values(), series_id))
        conn.commit()
        cursor.execute('SELECT to_read_later, is_favorite FROM series WHERE id = ?', (series_id,))
        row = cursor.fetchone()
        return jsonify({
            'success': True,
            'to_read_later': bool(row['to_read_later']),
            'is_favorite': bool(row['is_favorite']),
        })
    finally:
        conn.close()


@library_bp.route('/api/series/<int:series_id>/tags', methods=['GET', 'PUT'])
def manage_series_tags(series_id):
    """Récupère ou met à jour les tags d'une série"""
    
    conn = get_db_connection()
    cursor = conn.cursor()
    
    if request.method == 'GET':
        # Récupérer les tags
        cursor.execute('SELECT tags FROM series WHERE id = ?', (series_id,))
        result = cursor.fetchone()
        conn.close()
        
        if not result:
            return jsonify({'error': 'Série non trouvée'}), 404
        
        tags = []
        if result['tags']:
            try:
                tags = json.loads(result['tags'])
            except (json.JSONDecodeError, TypeError):
                tags = []
        
        return jsonify({'tags': tags})
    
    elif request.method == 'PUT':
        # Mettre à jour les tags
        data = request.get_json(silent=True) or {}
        tags = data.get('tags', [])
        
        # Valider que c'est une liste de strings
        if not isinstance(tags, list):
            conn.close()
            return jsonify({'error': 'Les tags doivent être une liste'}), 400
        
        tags_list = [str(tag).strip() for tag in tags if tag]
        
        try:
            # Mettre à jour les tags comme JSON
            cursor.execute(
                'UPDATE series SET tags = ? WHERE id = ?',
                (json.dumps(tags_list), series_id)
            )
            
            conn.commit()
            conn.close()
            
            return jsonify({
                'success': True,
                'tags': tags_list,
                'message': 'Tags mis à jour avec succès'
            })
        
        except Exception as e:
            conn.close()
            return jsonify({'error': error_message(e)}), 500

def cleanup_empty_directories(base_path):
    """
    Nettoie les répertoires vides dans le chemin d'import
    Retourne le nombre de répertoires supprimés
    """
    if not os.path.exists(base_path):
        return 0

    deleted_count = 0
    # Dossier de réception d'un envoi (voir _series_upload_dir): retiré une fois vide.
    if os.path.basename(base_path) == UPLOAD_STAGING_DIRNAME:
        try:
            os.rmdir(base_path)
            return 1
        except OSError:
            pass

    # Parcourir en ordre inverse (du plus profond au plus superficiel)
    # pour supprimer les sous-répertoires vides avant les parents
    for root, dirs, files in os.walk(base_path, topdown=False):
        # Ne pas supprimer le répertoire de base lui-même
        if root == base_path:
            continue

        # Vérifier si le répertoire est vide (pas de fichiers, pas de sous-répertoires)
        try:
            if not os.listdir(root):  # Répertoire complètement vide
                print(f"Suppression du répertoire vide: {root}")
                os.rmdir(root)
                deleted_count += 1
        except (OSError, PermissionError) as e:
            print(f"Impossible de supprimer {root}: {e}")

    return deleted_count

@library_bp.route('/api/import/cleanup', methods=['POST'])
def cleanup_import_directory():
    """Nettoie les répertoires vides des répertoires d'import surveillés (aMule et torrents)"""
    try:
        cleaned_count = 0
        for import_path in current_app.config['IMPORT_DIRECTORIES']:
            if os.path.exists(import_path):
                cleaned_count += cleanup_empty_directories(import_path)

        return jsonify({
            'success': True,
            'cleaned_directories': cleaned_count
        })

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': error_message(e)}), 500


# ========== RENOMMAGE DE FICHIERS/DOSSIER AU FORMAT CONFIGURABLE ==========
# Format par défaut (voir rename_handler.DEFAULT_VOLUME_TEMPLATE/DEFAULT_SERIES_TEMPLATE),
# personnalisable dans Paramètres > Bibliothèque (blueprints/settings/rename_config_store.py).
# Sans `volume_id` dans le corps de la requête: toute la série (tous les fichiers + le
# dossier de la série). Avec `volume_id`: un seul tome, jamais le dossier.

def _fetch_series_for_rename(cursor, series_id):
    """Récupère titre/chemin/one-shot de la série + le chemin de sa bibliothèque,
    nécessaires à la fois pour renommer les fichiers et, le cas échéant, le dossier.
    universe_name: voir BedethequeDatabase.sync_series_universe - NULL si cette série
    n'appartient à aucun univers connu, pour le tag <univers> (rename_handler.py)."""
    cursor.execute('''
        SELECT s.id, s.title, s.path, s.is_oneshot, l.path AS library_path, u.name AS universe_name
        FROM series s
        JOIN libraries l ON s.library_id = l.id
        LEFT JOIN universes u ON u.id = s.universe_id
        WHERE s.id = ?
    ''', (series_id,))
    return cursor.fetchone()


def _fetch_volumes_for_rename(cursor, series_id, volume_id=None):
    """Récupère les tomes à renommer (tous, ou un seul si `volume_id` est fourni) avec
    tous les champs nécessaires au calcul du nom standard (voir compute_volume_tokens).
    Exclut les tomes "placeholder" (ajoutés depuis Bédéthèque, sans fichier - filepath
    NULL, voir add_series_from_bedetheque): un nom de fichier vide dans le plan de
    renommage résoudrait vers le dossier de la série lui-même
    (Path(series_path) / '' == series_path) et tenterait de le renommer comme si
    c'était un fichier - il n'y a de toute façon rien à renommer pour un tome sans fichier."""
    query = '''
        SELECT id, filename, volume_number, is_integral, integral_number,
               is_hs, hs_number, year, comicinfo, resolution, release_group, is_bis, bis_suffix
        FROM volumes
        WHERE series_id = ? AND filepath IS NOT NULL
    '''
    params = [series_id]
    if volume_id is not None:
        query += ' AND id = ?'
        params.append(volume_id)
    query += ' ORDER BY part_number, (volume_number IS NULL), volume_number, integral_number, filename'

    cursor.execute(query, params)
    volumes = []
    for row in cursor.fetchall():
        volumes.append({
            'id': row['id'],
            'filename': row['filename'],
            'volume_number': row['volume_number'],
            'is_integral': bool(row['is_integral']),
            'integral_number': row['integral_number'],
            'is_hs': bool(row['is_hs']),
            'hs_number': row['hs_number'],
            'year': row['year'],
            'comicinfo': json.loads(row['comicinfo']) if row['comicinfo'] else {},
            'resolution': row['resolution'],
            'release_group': row['release_group'],
            'is_bis': bool(row['is_bis']),
            'bis_suffix': row['bis_suffix'],
        })
    return volumes


def _rename_new_volumes_after_import(conn, new_volume_ids):
    """Renomme au format standard configuré (Paramètres > Bibliothèque) les fichiers
    tout juste importés, en réutilisant exactement FileRenamer (même mécanisme que le
    bouton manuel "Renommer tous les tomes", voir execute_rename) - sans ça un fichier
    importé gardait son nom de release brut (tags de groupe, résolution, etc.) jusqu'à ce
    que l'utilisateur pense à cliquer sur ce bouton séparément pour chaque série.

    Appelé après update_series_stats, qui fixe series.is_oneshot, utilisé par le
    template. Ne renomme QUE les volumes fraîchement insérés par cet import
    (new_volume_ids), jamais les autres tomes
    déjà présents dans la série - portée volontairement limitée à ce que cet import vient
    de toucher. Best-effort: un échec de renommage n'invalide jamais l'import déjà
    effectué (fichier déjà déplacé avec succès sous son nom d'origine)."""
    if not new_volume_ids:
        return

    from blueprints.settings.rename_config_store import load_rename_config
    from rename_handler import FileRenamer

    # _fetch_series_for_rename/_fetch_volumes_for_rename accèdent aux colonnes par nom
    # (row['title']...) - row_factory doit être positionné AVANT de créer le curseur
    # utilisé ci-dessous, un curseur déjà existant ne reprend pas un row_factory changé
    # après coup
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    placeholders = ','.join('?' * len(new_volume_ids))
    cursor.execute(f'SELECT id, series_id FROM volumes WHERE id IN ({placeholders})', tuple(new_volume_ids))
    volume_ids_by_series = {}
    for row in cursor.fetchall():
        volume_ids_by_series.setdefault(row[1], []).append(row[0])

    if not volume_ids_by_series:
        return

    rename_cfg = load_rename_config()

    for series_id, volume_ids in volume_ids_by_series.items():
        try:
            series = _fetch_series_for_rename(cursor, series_id)
            if not series:
                continue
            volumes = _fetch_volumes_for_rename(cursor, series_id, None)
            volumes = [v for v in volumes if v['id'] in volume_ids]
            if not volumes:
                continue

            file_plan = FileRenamer.build_rename_plan(
                series['title'], volumes, bool(series['is_oneshot']), rename_cfg['volume_template'],
                series['universe_name'], rename_cfg['oneshot_template']
            )
            results = FileRenamer.execute_rename_plan(series['path'], file_plan)

            for r in results:
                if r.get('success') and not r.get('skipped'):
                    new_path = os.path.join(series['path'], r['new_name'])
                    cursor.execute(
                        'UPDATE volumes SET filename = ?, filepath = ? WHERE id = ?',
                        (r['new_name'], new_path, r['volume_id'])
                    )
                elif not r.get('success'):
                    print(f"⚠️ Renommage à l'import échoué pour le volume #{r['volume_id']}: {r.get('error')}")
        except Exception as e:
            print(f"❌ Erreur renommage à l'import pour la série #{series_id}: {e}")
            import traceback
            traceback.print_exc()

    conn.commit()


def _apply_custom_volume_name(file_plan, custom_name):
    """Remplace le nom calculé par le template dans un plan d'un seul fichier (tome) par
    un nom choisi manuellement par l'utilisateur - même logique que le nom de dossier
    personnalisé (voir _rename_series_folder), pour permettre de renommer un tome même
    quand il est déjà au format standard.

    Si `custom_name` n'a pas d'extension, celle du fichier d'origine est conservée:
    sans quoi taper juste un nouveau titre sans réfléchir à l'extension casserait le
    fichier (un cbz renommé sans extension ne s'ouvrirait plus comme une archive)."""
    if not file_plan:
        return file_plan
    old_name = file_plan[0]['old_name']
    ext = os.path.splitext(old_name)[1]
    has_ext = os.path.splitext(custom_name)[1] != ''
    new_name = sanitize_path_component(custom_name if has_ext else custom_name + ext, 'Nom de fichier')
    file_plan[0]['new_name'] = new_name
    file_plan[0]['changed'] = new_name != old_name
    return file_plan


def _move_series_folder_for_universe(conn, series_id):
    """Reconcile a series folder after its universe assignment changes.

    This is deliberately the same filesystem-safe folder operation used by the
    explicit rename endpoint; it updates the stored series/volume paths only after
    the directory move succeeds and leaves the files untouched.
    """
    series = _fetch_series_for_rename(conn.cursor(), series_id)
    if not series:
        return {'success': False, 'error': 'Série introuvable'}
    from blueprints.settings.rename_config_store import load_rename_config
    rename_cfg = load_rename_config()
    return _rename_series_folder(
        conn, series_id, series['path'], series['title'], series['library_path'], {},
        rename_cfg['series_template'], universe_name=series['universe_name']
    )


def _rename_series_folder(conn, series_id, series_path, series_title, library_path, final_name_by_volume, series_template=None, custom_name=None, universe_name=None):
    """Renomme le dossier de la série vers son titre assaini, puis met à jour
    series.path et volumes.filepath en conséquence dans la même connexion/commit - pour
    ne jamais laisser la base pointer vers un chemin qui n'existe plus si le re-scan
    (best-effort, tenté séparément après cet appel) venait à échouer.

    `final_name_by_volume`: dict {volume_id: nom_de_fichier_final}, calculé à partir des
    résultats du renommage de fichiers déjà effectué (la colonne volumes.filename en
    base est encore l'ancien nom tant que le re-scan n'a pas eu lieu).

    `custom_name`: si fourni, utilisé tel quel comme nom de dossier au lieu du nom
    calculé depuis le template - permet à l'utilisateur de renommer manuellement même
    quand le dossier est déjà au format standard (rien à renommer via le template).

    Un nom invalide ou une collision n'annule pas les renommages de fichiers déjà
    commités séparément: seule cette étape échoue, avec une erreur explicite.
    """
    from rename_handler import render_series_folder_name
    cursor = conn.cursor()

    try:
        raw_name = custom_name if custom_name else render_series_folder_name(series_title, series_template, universe_name)
        # "{<univers>/}<series>" (défaut depuis l'ajout du tag <univers>) rend un chemin à
        # PLUSIEURS segments ("Nordheim/Dans Les Forêts De Bambous"), pas un simple nom de
        # dossier - sanitize_path_component rejette justement tout "/" (protection anti-
        # évasion pour un nom à UN SEUL composant), donc validé ici segment par segment
        # à la place, puis rejoints. "Titre de série invalide: 'Les schtroumpfs/Les
        # schtroumpfs'" - le bug était de valider tout le chemin rendu comme un seul
        # composant au lieu de chaque dossier qu'il contient.
        folder_segments = [sanitize_path_component(part, 'Titre de série') for part in raw_name.split('/') if part]
        if not folder_segments:
            raise UnsafePathError(f"Titre de série invalide: {raw_name!r}")
        new_series_path = resolve_within(os.path.join(library_path, *folder_segments), library_path)
    except UnsafePathError as e:
        return {'success': False, 'old_path': series_path, 'error': error_message(e)}

    current_path_real = os.path.realpath(series_path)

    if current_path_real == new_series_path:
        return {'success': True, 'changed': False, 'old_path': series_path, 'new_path': series_path}

    # Déplacer un dossier qui n'appartient pas qu'à cette série (racine de la bibliothèque,
    # dossier partagé) déplacerait aussi les autres séries - toute la bibliothèque pour la
    # racine, alors que la base continuerait de pointer vers leurs anciens chemins.
    folder_conflict = _series_folder_conflict(conn, series_id, series_path, library_path)
    if folder_conflict:
        return {
            'success': False, 'old_path': series_path, 'new_path': new_series_path,
            'error': f"Dossier non renommé : {folder_conflict}. Rangez d'abord les fichiers de cette série dans leur propre dossier."
        }

    if os.path.exists(new_series_path):
        return {
            'success': False, 'old_path': series_path, 'new_path': new_series_path,
            'error': 'Un dossier existe déjà à cet emplacement'
        }

    try:
        # os.rename() ne crée pas les dossiers intermédiaires (contrairement à
        # os.makedirs) - nécessaire dès qu'un <univers> introduit un niveau de dossier
        # supplémentaire qui n'existe pas encore (première série de cet univers à être
        # renommée).
        os.makedirs(os.path.dirname(new_series_path), exist_ok=True)
        # "[Errno 22] Invalid argument: '/BD/Lanfeust de Troy' -> '/BD/Lanfeust de
        # Troy/Lanfeust de Troy'" puis "I still want to have" ce résultat quand même -
        # l'univers d'une série peut porter EXACTEMENT son propre nom (voir
        # sync_series_universe, nommé d'après la première série qui l'a détecté) : la
        # destination est alors un sous-dossier du dossier actuel lui-même, ce qu'un
        # simple os.rename() ne permet jamais en un seul appel (le noyau refuse de
        # déplacer un répertoire dans l'un de ses propres descendants). Contournement
        # classique en 2 étapes via un nom temporaire: on libère d'abord le nom actuel,
        # PUIS on recrée le dossier parent et on y déplace l'ancien contenu.
        if os.path.commonpath([current_path_real, new_series_path]) == current_path_real:
            tmp_path = current_path_real + '.rename_tmp'
            os.rename(current_path_real, tmp_path)
            try:
                os.makedirs(os.path.dirname(new_series_path), exist_ok=True)
                os.rename(tmp_path, new_series_path)
            except OSError:
                # Restaure l'état d'origine plutôt que de laisser le dossier "disparu"
                # sous un nom temporaire si la seconde étape échoue.
                os.rename(tmp_path, current_path_real)
                raise
        else:
            os.rename(current_path_real, new_series_path)
    except OSError as e:
        return {'success': False, 'old_path': series_path, 'new_path': new_series_path, 'error': error_message(e)}

    # Le dossier a bien été renommé sur disque à ce stade: la base DOIT refléter le
    # nouveau chemin, indépendamment du succès du re-scan tenté juste après
    cursor.execute('UPDATE series SET path = ? WHERE id = ?', (new_series_path, series_id))
    cursor.execute('SELECT id, filename FROM volumes WHERE series_id = ?', (series_id,))
    for row in cursor.fetchall():
        filename = final_name_by_volume.get(row['id'], row['filename'])
        # Tome "placeholder" (ajouté depuis Bédéthèque, pas encore de fichier réel - voir
        # _sync_bedetheque_placeholder_volumes) : filename/filepath restent NULL, rien à
        # recalculer. Sans ce garde, os.path.join(new_series_path, None) plantait dès
        # qu'une série avec au moins un tome manquant listé (quasi toutes, une fois
        # matchées sur Bédéthèque) était renommée - le dossier était déjà renommé sur
        # disque à ce stade (voir plus haut), mais series.path/volumes.filepath du(des)
        # tome(s) réel(s) restaient donc sur l'ancien chemin, désynchronisés.
        if filename is None:
            continue
        cursor.execute(
            'UPDATE volumes SET filepath = ? WHERE id = ?',
            (os.path.join(new_series_path, filename), row['id'])
        )
    conn.commit()

    return {'success': True, 'changed': True, 'old_path': series_path, 'new_path': new_series_path}


@library_bp.route('/api/series/<int:series_id>/rename/preview', methods=['POST'])
def preview_rename(series_id):
    """Aperçu (sans rien modifier) du renommage au format standard.

    Avec `volume_id`: renomme uniquement ce fichier (jamais le dossier). Avec
    `all_volumes`: renomme tous les tomes de la série en une seule action (toujours pas
    le dossier). Sans aucun des deux ("Renommer la série"): renomme uniquement le
    dossier de la série, jamais les fichiers qu'il contient - ce sont des actions
    distinctes avec leurs propres paramètres (voir Paramètres > Bibliothèque: format
    des tomes vs format du dossier), jamais combinées automatiquement."""
    try:
        data = request.get_json(silent=True) or {}
        volume_id = data.get('volume_id')
        all_volumes = bool(data.get('all_volumes'))
        custom_name = (data.get('custom_name') or '').strip() or None

        conn = get_db_connection()
        cursor = conn.cursor()

        series = _fetch_series_for_rename(cursor, series_id)
        if not series:
            conn.close()
            return jsonify({'error': 'Série introuvable'}), 404

        series_title = series['title']
        series_path = series['path']
        is_oneshot = bool(series['is_oneshot'])
        library_path = series['library_path']

        from blueprints.settings.rename_config_store import load_rename_config
        rename_cfg = load_rename_config()

        if all_volumes or volume_id is not None:
            volumes = _fetch_volumes_for_rename(cursor, series_id, None if all_volumes else volume_id)
            conn.close()
            if not volumes:
                return jsonify({'error': 'Aucun volume trouvé'}), 404

            from rename_handler import FileRenamer
            file_plan = FileRenamer.build_rename_plan(series_title, volumes, is_oneshot, rename_cfg['volume_template'], series['universe_name'], rename_cfg['oneshot_template'])
            if custom_name and len(file_plan) == 1:
                file_plan = _apply_custom_volume_name(file_plan, custom_name)
            return jsonify({
                'success': True, 'series_title': series_title, 'series_path': series_path,
                'files': file_plan, 'folder': None
            })

        conn.close()
        from rename_handler import render_series_folder_name
        try:
            raw_name = custom_name if custom_name else render_series_folder_name(series_title, rename_cfg['series_template'], series['universe_name'])
            folder_segments = [sanitize_path_component(part, 'Titre de série') for part in raw_name.split('/') if part]
            if not folder_segments:
                raise UnsafePathError(f"Titre de série invalide: {raw_name!r}")
            new_series_path = resolve_within(os.path.join(library_path, *folder_segments), library_path)
            folder_change = {
                'old_path': series_path,
                'new_path': new_series_path,
                'changed': os.path.realpath(series_path) != new_series_path
            }
        except UnsafePathError as e:
            folder_change = {'old_path': series_path, 'changed': False, 'error': error_message(e)}

        return jsonify({
            'success': True,
            'series_title': series_title,
            'series_path': series_path,
            'files': [],
            'folder': folder_change
        })

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': error_message(e)}), 500


@library_bp.route('/api/series/<int:series_id>/rename/execute', methods=['POST'])
def execute_rename(series_id):
    """Effectue le renommage au format standard.

    Avec `volume_id`: renomme uniquement ce fichier (jamais le dossier). Avec
    `all_volumes`: renomme tous les tomes de la série en une seule action (toujours pas
    le dossier). Sans aucun des deux ("Renommer la série"): renomme uniquement le
    dossier de la série, jamais les fichiers qu'il contient - voir preview_rename
    ci-dessus pour le détail de cette séparation volontaire en actions distinctes."""
    try:
        data = request.get_json(silent=True) or {}
        volume_id = data.get('volume_id')
        all_volumes = bool(data.get('all_volumes'))
        custom_name = (data.get('custom_name') or '').strip() or None

        conn = get_db_connection()
        cursor = conn.cursor()

        series = _fetch_series_for_rename(cursor, series_id)
        if not series:
            conn.close()
            return jsonify({'error': 'Série introuvable'}), 404

        series_title = series['title']
        series_path = series['path']
        is_oneshot = bool(series['is_oneshot'])
        library_path = series['library_path']

        from blueprints.settings.rename_config_store import load_rename_config
        rename_cfg = load_rename_config()

        file_results = []
        final_name_by_volume = {}
        if all_volumes or volume_id is not None:
            volumes = _fetch_volumes_for_rename(cursor, series_id, None if all_volumes else volume_id)
            if not volumes:
                conn.close()
                return jsonify({'error': 'Aucun volume trouvé'}), 404

            from rename_handler import FileRenamer
            file_plan = FileRenamer.build_rename_plan(series_title, volumes, is_oneshot, rename_cfg['volume_template'], series['universe_name'], rename_cfg['oneshot_template'])
            # Même condition que preview_rename ci-dessus - voir son commentaire.
            if custom_name and len(file_plan) == 1:
                file_plan = _apply_custom_volume_name(file_plan, custom_name)
            file_results = FileRenamer.execute_rename_plan(series_path, file_plan)

            # Nom de fichier final par tome (utile pour recalculer filepath après un
            # éventuel renommage de dossier): en cas d'échec sur un fichier, il garde
            # son ancien nom, donc old_name plutôt que new_name
            final_name_by_volume = {
                r['volume_id']: (r['new_name'] if r.get('success') else r['old_name'])
                for r in file_results
            }

        folder_result = None
        if volume_id is None and not all_volumes:
            folder_result = _rename_series_folder(
                conn, series_id, series_path, series_title, library_path, final_name_by_volume, rename_cfg['series_template'],
                custom_name=custom_name, universe_name=series['universe_name']
            )
        conn.commit()
        conn.close()

        # Best-effort: rescanner la série pour resynchroniser complètement la base
        # (couvertures, ComicInfo.xml, tailles...). Un échec ici ne remet pas en cause
        # les renommages de fichiers ni la mise à jour series.path/volumes.filepath déjà
        # commitée ci-dessus.
        try:
            from .scanner import LibraryScanner
            LibraryScanner().scan_single_series(series_id)
        except Exception as e:
            print(f"Erreur lors du re-scan: {e}")
            import traceback
            traceback.print_exc()

        from blueprints.komga.client import trigger_scan_async
        trigger_scan_async()

        _log_rename_action(series_id, series_title, file_results, folder_result, series['universe_name'])

        return jsonify({
            'success': True,
            'files': file_results,
            'folder': folder_result
        })

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': error_message(e)}), 500


def _log_rename_action(series_id, series_title, file_results, folder_result, universe_name=None):
    """Journalise un renommage dans l'historique (voir action_history.py) - best-effort,
    ne doit jamais faire échouer le renommage lui-même. Un seul événement par appel à
    execute_rename, qu'il ait renommé un tome, tous les tomes, ou le dossier."""
    try:
        from blueprints.library.action_history import log_action

        renamed_files = [r for r in file_results if r.get('success') and r.get('changed', True)]
        failed_files = [r for r in file_results if not r.get('success')]

        parts = []
        if file_results:
            parts.append(f"{len(renamed_files)} fichier(s) renommé(s)")
            if failed_files:
                parts.append(f"{len(failed_files)} échec(s)")
        if folder_result:
            if folder_result.get('success') and folder_result.get('changed'):
                folder_detail = f"dossier: {os.path.basename(folder_result['old_path'])} → {os.path.basename(folder_result['new_path'])}"
                if universe_name:
                    folder_detail += f" · univers: {universe_name}"
                parts.append(folder_detail)
            elif not folder_result.get('success'):
                parts.append(f"dossier: échec ({folder_result.get('error', '?')})")

        success = not failed_files and (not folder_result or folder_result.get('success'))
        error = None if success else '; '.join(
            [f.get('error', '?') for f in failed_files] +
            ([folder_result['error']] if folder_result and not folder_result.get('success') else [])
        )

        # files_json: détail fichier par fichier consulté à la demande depuis Historique
        # ("ouvrir le nom pour avoir le detail du renommage comme dans import") - `detail`
        # ci-dessus reste le résumé affiché directement dans la liste.
        files_json = json.dumps({'files': file_results, 'folder': folder_result})

        log_action('rename', series_id, series_title, ' · '.join(parts) or 'Rien à renommer', success=success, error=error, files_json=files_json)
    except Exception as e:
        print(f"Erreur lors de la journalisation du renommage (série #{series_id}): {e}")


def _merge_cached_bedetheque_comicinfo(cursor, series_id, series_title, volume_number, existing):
    """Complete an imported placeholder from the cached Bédéthèque album record.

    Placeholders historically stored only a display subset (title/authors/year).
    Import must rebuild the full ComicInfo from the cached album so Number, Series,
    date, rating and colorist are not lost when the placeholder becomes owned.
    """
    resolved = dict(existing or {})
    cursor.execute("""
        SELECT bedetheque_url, bedetheque_albums, bedetheque_description,
               bedetheque_genre, bedetheque_scenaristes, bedetheque_dessinateurs,
               bedetheque_editeurs
        FROM series WHERE id = ?
    """, (series_id,))
    row = cursor.fetchone()
    if not row or not row[0] or not row[1]:
        return resolved
    try:
        albums = json.loads(row[1])
    except (TypeError, ValueError):
        return resolved
    bd_volume = match_bedetheque_volume(albums, {
        'volume_number': volume_number,
        'is_integral': False, 'integral_number': None,
        'is_hs': False, 'hs_number': None,
        'is_episode': False, 'episode_number': None,
    })
    if not bd_volume:
        return resolved
    series_info = {
        'url': row[0], 'description': row[2], 'genre': row[3],
        'scenaristes': (row[4] or '').split(', ') if row[4] else [],
        'dessinateurs': (row[5] or '').split(', ') if row[5] else [],
        'editeurs': (row[6] or '').split(', ') if row[6] else [],
    }
    fields = build_comicinfo_fields(volume_number, series_title, series_info, bd_volume)
    resolved.update({tag.lower(): value for tag, value in fields.items() if value not in (None, '')})
    return resolved


# ========== FONCTIONS D'IMPORT AUTOMATIQUE ==========

def load_library_import_config():
    """Charge la configuration d'import automatique"""
    config_file = current_app.config['LIBRARY_IMPORT_CONFIG_FILE']
    defaults = current_app.config['LIBRARY_IMPORT_CONFIG'].copy()

    if os.path.exists(config_file):
        with open(config_file, 'r') as f:
            saved = json.load(f)
        # Fusionné PAR-DESSUS les défauts (pas juste renvoyé tel quel): un fichier déjà
        # sauvegardé avant l'ajout d'une nouvelle clé aux défauts (ex: monitored_extensions)
        # Technical rationale retained for maintainability.
        defaults.update(saved)
        return defaults

    return defaults


def save_library_import_config(config):
    """Sauvegarde la configuration d'import automatique"""
    config_file = current_app.config['LIBRARY_IMPORT_CONFIG_FILE']
    
    try:
        os.makedirs(os.path.dirname(config_file), exist_ok=True)
        with open(config_file, 'w') as f:
            json.dump(config, f, indent=4)
        return True
    except Exception as e:
        print(f"Erreur lors de la sauvegarde de la configuration d'import: {e}")
        return False


def can_auto_assign(parsed, config):
    """Détermine si un fichier peut être auto-assigné
    
    Args:
        parsed: Dictionnaire de données parsées du nom de fichier
        config: Configuration d'import
        
    Returns:
        True si le fichier peut être auto-assigné, False sinon
    """
    if not config.get('auto_assign_enabled', True):
        return False

    if not parsed.get('title'):
        return False

    return True


def _build_auto_import_series_match_index(all_series):
    """Pré-normalise les titres locaux pour les listes de centaines de résultats.

    Le matcher historique normalisait chaque série plusieurs fois pour chaque fichier,
    soit un coût fichiers × variantes × séries. L'index conserve exactement les mêmes
    règles d'unicité, y compris les titres locaux dupliqués.
    """
    from series_title_match import index_series_by_title
    return index_series_by_title(all_series, lambda row: row[3], _normalize_title_for_match)


def _match_series_for_auto_import(normalized_title, all_series, normalized_series_index=None):
    """Match une série locale avec les mêmes variantes que la recherche Bédéthèque.

    Chaque variante doit rester une correspondance exacte ou un préfixe local unique;
    une série ambiguë n'est jamais choisie automatiquement.
    """
    from blueprints.bedetheque.scraper import matching_query_variants

    for candidate in matching_query_variants(normalized_title):
        candidate_key = _normalize_title_for_match(candidate)
        if normalized_series_index is None:
            exact_matches = [row for row in all_series if _normalize_title_for_match(row[3]) == candidate_key]
            prefix_matches = [row for row in all_series if _normalize_title_for_match(row[3]) and candidate_key.startswith(_normalize_title_for_match(row[3]) + ' ')]
        else:
            exact_matches = normalized_series_index.get(candidate_key, [])
            words = candidate_key.split()
            prefix_matches = []
            for size in range(1, len(words)):
                prefix_matches.extend(normalized_series_index.get(' '.join(words[:size]), []))
        if len(exact_matches) == 1:
            return exact_matches[0]
        if len(exact_matches) > 1:
            return None
        if len(prefix_matches) == 1:
            return prefix_matches[0]
        if len(prefix_matches) > 1:
            # « XIII Mystery Van Hamme Collectif T14 » commence par « XIII » ET par « XIII
            # Mystery » : le préfixe le plus long est la série visée (sinon le release était
            # ignoré comme ambigu). Égalité de longueur = vraie ambiguïté, rien n'est choisi.
            lengths = [len(_normalize_title_for_match(row[3]).split()) for row in prefix_matches]
            longest = max(lengths)
            best = [row for row, size in zip(prefix_matches, lengths) if size == longest]
            unique_ids = {row[0] for row in best}
            return best[0] if len(unique_ids) == 1 else None
    return None


def _auto_import_has_self_numbering(parsed):
    """Un hors-série ou une intégrale numéroté(e) (hs_number/integral_number, voir
    parse_filename) porte son propre numéro indépendant de la numérotation normale des
    tomes (parsed['volume']) - ne devrait pas être traité comme "sans numéro" au même
    titre qu'un one-shot informe, qui lui exige que la série cible soit déjà marquée
    one-shot en base (voir find_auto_assign_destination/_auto_import_skip_reason).

    "import en cours mais pas sur que ca marche" - une intégrale/HS SANS numéro (ex:
    "INT - Cycle II - Edition Intégrale", l'intégrale unique d'un cycle plutôt qu'une
    parmi plusieurs numérotées INT1/INT2) exigeait jusqu'ici quand même un numéro pour
    passer ce garde-fou, alors que is_integral/is_hs SEUL est déjà un signal suffisant
    (même principe que is_oneshot juste au-dessus: le TYPE identifie le fichier, pas
    besoin d'un numéro en plus) - un tome par ailleurs déjà matché avec certitude via
    active_downloads (série connue, voir apply_tracked_volume_and_gate) restait bloqué
    indéfiniment pour cette seule raison, jamais repris par l'auto-import.

    "ca met bellatrix import en cours... ca a l'air un peu long" - is_episode manquait
    ici (le TYPE, comme is_hs/is_integral, identifie déjà le fichier sans avoir besoin
    d'un volume_number) : un fichier "Épisode N" téléchargé depuis une recherche/
    surveillance (destination connue via active_downloads mais SANS volume_number
    suivi, cas des 3 tomes Bellatrix) repassait ce garde-fou en échec à CHAQUE passage
    du scheduler (toutes les 5s), indéfiniment - jamais un vrai blocage temporaire, un
    rejet permanent qui ressemblait à un import bloqué."""
    return bool(parsed.get('is_hs') or parsed.get('is_integral') or parsed.get('is_episode'))


def _build_active_download_destination(series_id, volume_number, tracking_id, force_replace=False,
                                        is_integral=False, integral_number=None,
                                        is_hs=False, hs_number=None,
                                        is_episode=False, episode_number=None):
    """Construit le dict destination pour une série déjà identifiée avec certitude via un
    active_downloads (par nom de fichier - find_active_download_destination - ou par nom de
    torrent qBittorrent - find_active_download_destination_by_torrent_name). Retourne None si
    series_id ne pointe plus vers une série existante (série supprimée entretemps).

    force_replace: repris tel quel de la ligne active_downloads (voir mark_download_pending)
    - "Remplacer quand même", consommé par apply_tracked_volume_and_gate/
    _execute_import_batch pour faire sauter la comparaison de taille is_better_volume."""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT s.id, s.library_id, l.path, l.name, s.title, s.is_oneshot,
                   s.bedetheque_total_volumes
            FROM series s
            JOIN libraries l ON s.library_id = l.id
            WHERE s.id = ?
        ''', (series_id,))
        row = cursor.fetchone()
        if not row:
            conn.close()
            return None

        # Conserver l'état de cycle de vie enregistré avec la destination. L'interface
        # d'import ne doit pas déduire que le fichier est prêt uniquement parce qu'une
        # destination existe : un fichier suivi peut encore être téléchargé, en cours
        # d'import ou déjà terminé.
        download_status = None
        tracked_client = None
        tracked_bis_suffix = None
        tracked_special = None
        if tracking_id is not None:
            status_row = cursor.execute(
                'SELECT status, client, volume_id FROM active_downloads WHERE id = ?', (tracking_id,)
            ).fetchone()
            download_status = status_row[0] if status_row else None
            tracked_client = status_row[1] if status_row else None
            # « en fait c'est le tome 13bis » : le volume choisi dans la recherche peut être
            # une variante « N Bis » qui partage volume_number avec le tome N. Sans cette
            # identité, l'import remplissait (et écrasait) le tome N principal.
            if status_row and status_row[2] is not None and volume_number is not None:
                bis_row = cursor.execute(
                    'SELECT bis_suffix FROM volumes WHERE id = ? AND series_id = ? AND volume_number = ? '
                    'AND COALESCE(is_bis, 0) = 1', (status_row[2], series_id, volume_number)
                ).fetchone()
                if bis_row:
                    tracked_bis_suffix = (bis_row[0] or 'Bis').strip() or 'Bis'
            # Spécial choisi dans « Corriger » (voir update_active_download_tracking).
            if status_row and status_row[2] is not None and volume_number is None:
                tracked_special = cursor.execute(
                    'SELECT id, special_label FROM volumes WHERE id = ? AND series_id = ? '
                    'AND COALESCE(is_special, 0) = 1', (status_row[2], series_id)
                ).fetchone()
        conn.close()

        series_id, library_id, library_path, library_name, series_title, is_oneshot, bedetheque_total_volumes = row
        return {
            'series_id': series_id,
            'library_id': library_id,
            'library_path': library_path,
            'library_name': library_name,
            'series_title': series_title,
            'client': tracked_client,
            'is_new_series': False,
            'is_oneshot': bool(is_oneshot),
            # Bédéthèque définit parfois une série à album unique comme « Série finie »
            # plutôt que « One shot ». Un fichier téléchargé et déjà rattaché à cette
            # série peut néanmoins être importé sans numéro inventé.
            'is_single_album': bedetheque_total_volumes == 1,
            # Transmis tel quel (voir find_active_download_match) - consommé par
            # /api/activity/status pour afficher "Série - Tome N" sur une ligne de
            # téléchargement déjà EN COURS chez le client, pas seulement sur la ligne
            # "en attente" (voir get_pending_downloads, qui l'affichait déjà), et par
            # scan_import_directory/library/scheduler.py pour compléter parsed['volume']
            # quand le nom de fichier lui-même ne le fournit pas (voir order.md, étape 5-6:
            # l'import automatique ne doit jamais se faire sans numéro de tome connu).
            'volume_number': volume_number,
            'is_integral': bool(is_integral),
            'integral_number': integral_number,
            'is_hs': bool(is_hs),
            'hs_number': hs_number,
            'is_episode': bool(is_episode),
            'episode_number': episode_number,
            'is_bis': bool(tracked_bis_suffix),
            'bis_suffix': tracked_bis_suffix,
            'special_volume_id': tracked_special[0] if tracked_special else None,
            'special_label': tracked_special[1] if tracked_special else None,
            # id de la ligne active_downloads elle-même (pas item['id'] côté /api/activity/
            # status, qui reste le hash/id CLIENT) - "editer les volumes et album dans
            # l'import meme quand c'est pas terminé": nécessaire pour que le frontend
            # puisse cibler POST /api/activity/update-tracking sur CETTE ligne précise.
            'tracking_id': tracking_id,
            'download_status': download_status,
            'force_replace': bool(force_replace),
        }
    except Exception as e:
        print(f"Erreur résolution destination depuis un téléchargement suivi: {e}")
        return None


def find_active_download_destination(filename, trackable_downloads=None):
    """Destination déterministe pour un fichier qui correspond à un téléchargement suivi
    (voir mark_download_pending/find_active_download_match côté downloader.py) - "get the
    volume number and album name not from a matching but from when the file was added":
    la série était déjà connue avec certitude au moment du clic (recherche/remplacement
    depuis une fiche série, ou monitoring automatique de volumes manquants), pas besoin de
    la re-deviner ici depuis le nom de fichier parsé comme le fait
    find_auto_assign_destination (repli utilisé seulement si CETTE fonction ni
    find_active_download_destination_by_torrent_name ne trouvent rien - voir
    library/scheduler.py). Retourne None si aucun active_downloads correspondant par nom de
    fichier, ou si son series_id ne pointe plus vers une série existante.

    trackable_downloads: liste déjà chargée (voir get_trackable_active_downloads côté
    downloader.py) - à fournir quand cette fonction est appelée en boucle sur plusieurs
    fichiers (scan_import_directory, library/scheduler.py) pour ne PAS relire
    active_downloads à chaque fichier ("pourquoi ca met scanner en loading" - un scan de
    dossier d'import avec des dizaines de fichiers ouvrait autant de connexions SQLite en
    plus pour ce seul matching). None (par défaut) déclenche un chargement à la demande,
    pour un appel isolé sur un seul fichier."""
    from blueprints.missing_monitor.downloader import get_trackable_active_downloads, match_filename_against_trackable_downloads

    if trackable_downloads is None:
        trackable_downloads = get_trackable_active_downloads()
    match = match_filename_against_trackable_downloads(filename, trackable_downloads)
    if not match or not match.get('series_id'):
        return None

    return _build_active_download_destination(
        match['series_id'], match.get('volume_number'), match.get('tracking_id'),
        force_replace=match.get('force_replace', False),
        is_integral=match.get('is_integral', False), integral_number=match.get('integral_number'),
        is_hs=match.get('is_hs', False), hs_number=match.get('hs_number'),
        is_episode=match.get('is_episode', False), episode_number=match.get('episode_number'),
    )


def find_active_download_destination_by_torrent_name(folder_name, trackable_downloads, torrent_names_by_hash):
    """Repli pour "Les.Rugbymen.PDF-NoTag" et consorts: un fichier dont le NOM ne contient
    aucun indice exploitable (extrait d'un torrent multi-fichiers dont les tomes portent des
    noms sans rapport avec la série/le titre suivi) ne peut jamais matcher via
    find_active_download_destination (comparaison par nom de FICHIER). "can the clients api
    tell you the location of the files so it will be easier to match" - on demande à l'API
    qBittorrent le nom RÉEL du torrent pour chaque active_downloads suivi ayant un
    client_item_id (le hash), et on compare ce nom au nom du DOSSIER trouvé sur disque - PAS
    aux chemins absolus ("but we might need to setup a remote path mapping. check this if it
    is needed": qBittorrent tourne potentiellement sur un tout autre hôte que cette app, donc
    comparer des chemins nécessiterait un mapping chemin distant <-> local façon Sonarr/Radarr;
    comparer seulement des NOMS de dossier/torrent évite ce problème entièrement).

    torrent_names_by_hash: dict hash (minuscule) -> nom de torrent, voir
    get_qbittorrent_torrent_names (qbittorrent/routes.py) - à construire UNE SEULE FOIS par
    scan (scan_import_directory), pas par fichier, même raisonnement que trackable_downloads."""
    if not folder_name:
        return None

    folder_name_lower = folder_name.strip().lower()
    for download in trackable_downloads:
        if download.get('client') != 'qbittorrent':
            continue
        # Nom réel du torrent via l'API (par hash), à défaut celui déjà enregistré pour ce
        # suivi (client_item_name) - un suivi sans hash restait sinon introuvable.
        torrent_name = (torrent_names_by_hash or {}).get((download.get('client_item_id') or '').lower()) \
            or download.get('client_item_name')
        if torrent_name and torrent_name.strip().lower() == folder_name_lower:
            return _build_active_download_destination(
                download['series_id'], download.get('volume_number'), download['id'],
                force_replace=download.get('force_replace', False),
                is_integral=download.get('is_integral', False), integral_number=download.get('integral_number'),
                is_hs=download.get('is_hs', False), hs_number=download.get('hs_number'),
                is_episode=download.get('is_episode', False), episode_number=download.get('episode_number'),
            )
    return None


def apply_tracked_volume_and_gate(parsed, destination):
    ""
    # Spécial choisi explicitement pour ce téléchargement : il prime sur tout numéro lu
    # dans le nom du fichier (« Herr Doktor T1 » peut très bien être le spécial).
    if destination.get('special_volume_id'):
        parsed.update({
            'volume': None, 'is_integral': False, 'integral_number': None,
            'is_hs': False, 'hs_number': None, 'is_episode': False, 'episode_number': None,
            'is_bis': False, 'bis_suffix': None,
            'is_special': True, 'special_label': destination.get('special_label'),
            'target_volume_id': destination['special_volume_id'],
        })
        return True
    conflicting_type = parsed.get('is_integral') or parsed.get('is_hs') or parsed.get('is_episode')
    if conflicting_type and destination.get('volume_number') is not None:
        parsed['tracked_volume_conflict'] = destination['volume_number']
        return False

    if not conflicting_type and parsed.get('volume') is None:
        if destination.get('is_integral'):
            parsed['is_integral'] = True
            parsed['integral_number'] = destination.get('integral_number')
            return True
        if destination.get('is_hs'):
            parsed['is_hs'] = True
            parsed['hs_number'] = destination.get('hs_number')
            return True
        if destination.get('is_episode'):
            parsed['is_episode'] = True
            parsed['episode_number'] = destination.get('episode_number')
            return True

    tracked_volume = destination.get('volume_number')
    if parsed.get('volume') is None and tracked_volume is not None:
        parsed['volume'] = tracked_volume
    elif tracked_volume is not None and parsed.get('volume') is not None and parsed['volume'] != tracked_volume:
        # "I am downloading this file... but i am doing it from volume 38 search. so you
        # should match it to volume 38 not volume 2 as the title says" - un fichier peut
        # porter sa PROPRE numérotation interne, sans rapport avec la numérotation globale
        # de la collection (ex: "Gilgamesh 02" = 2e fascicule d'un diptyque thématique
        # d'une collection Hachette, alors que ce diptyque occupe le tome 38 de LA
        # COLLECTION) - le numéro suivi vient d'une action utilisateur explicite (clic sur
        # une recherche/un remplacement depuis une fiche série précise, ou d'un match
        # Surveillance déjà confirmé, voir find_active_download_destination) et prime donc
        # sur celui parsé du nom de fichier, contrairement au cas conflicting_type
        # ci-dessus (un type incohérent - intégrale/HS/épisode détecté - reste, lui, un
        # vrai signal d'ambiguïté qui bloque encore l'import automatique).
        parsed['tracked_volume_overridden_from'] = parsed['volume']
        parsed['volume'] = tracked_volume

    if (destination.get('is_bis') and tracked_volume is not None and parsed.get('volume') == tracked_volume
            and not (parsed.get('is_integral') or parsed.get('is_hs') or parsed.get('is_episode'))):
        parsed['is_bis'] = True
        parsed['bis_suffix'] = destination.get('bis_suffix') or 'Bis'

    if parsed.get('volume') is None and not destination.get('is_oneshot') and not destination.get('is_single_album') and not _auto_import_has_self_numbering(parsed):
        return False
    return True


def _load_all_series_for_auto_import():
    """SELECT s.id, s.library_id, l.path, s.title, s.is_oneshot, l.name FROM series JOIN libraries -
    factorisé hors de find_auto_assign_destination/_auto_import_skip_reason pour être
    chargé UNE SEULE FOIS par tick plutôt qu'une fois par fichier candidat (voir leur
    paramètre all_series). Même correctif que get_trackable_active_downloads pour
    active_downloads ("pourquoi ca met scanner en loading") - jamais appliqué à CETTE
    requête-ci malgré le même risque en pratique: le scheduler périodique (toutes les 5s,
    voir library/scheduler.py) rouvrait une connexion et re-fetchait les ~360+ séries de
    la base pour chaque fichier encore présent dans les répertoires surveillés, à chaque
    passage, indéfiniment."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('''
        SELECT s.id, s.library_id, l.path, s.title, s.is_oneshot, l.name
        FROM series s
        JOIN libraries l ON s.library_id = l.id
    ''')
    all_series = cursor.fetchall()
    conn.close()
    return all_series


def _resolve_auto_import_series_match(title, folder_name, all_series):
    """Technical rationale and compatibility constraints for this code path."""
    from blueprints.search.routes import get_suffix_article_variants

    def _candidates(text):
        states = [text]
        current = text
        while True:
            stripped = re.sub(r'\s*[\(\[][^\)\]]*[\)\]]\s*$', '', current).strip()
            if stripped == current:
                break
            current = stripped
            states.append(current)
        variants = list(states)
        for state in states:
            variants.extend(get_suffix_article_variants(state))
        return list(dict.fromkeys(v for v in variants if v))

    for candidate in _candidates(title):
        match = _match_series_for_auto_import(_normalize_title_for_match(candidate), all_series)
        if match:
            return match
    if folder_name:
        for candidate in _candidates(folder_name):
            match = _match_series_for_auto_import(_normalize_title_for_match(candidate), all_series)
            if match:
                return match
    return None


def find_auto_assign_destination(parsed, config, folder_name=None, all_series=None):
    """Trouve la destination automatique pour un fichier

    Args:
        parsed: Dictionnaire de données parsées du nom de fichier
        config: Configuration d'import
        folder_name: nom du dossier contenant directement le fichier (voir
            scan_import_directory) - repli si le titre parsé du FICHIER ne matche aucune
            série. Un pack multi-tomes nommé d'après la série ("Jack Palmer (CBZ)/15 Palmer
            en Bretagne.cbz") a des noms de fichiers individuels qui ne contiennent souvent
            pas le titre de la série du tout, alors que le nom du dossier, lui, le porte -
            sans ce repli ces fichiers restaient "Aucune série existante" malgré une série
            déjà bien présente en base.
        all_series: liste déjà chargée (voir _load_all_series_for_auto_import) à fournir
            quand cette fonction est appelée en boucle sur plusieurs fichiers (scheduler
            périodique) - None (par défaut) déclenche un chargement à la demande, pour un
            appel isolé sur un seul fichier (attempt_immediate_auto_import).

    Returns:
        Dictionnaire avec destination ou None
    """
    try:
        title = parsed.get('title', '').strip()

        # Rechercher une série existante avec un titre similaire - comparaison tolérante
        # (accents/ponctuation/casse ignorés, voir _normalize_title_for_match) plutôt
        # qu'une égalité SQL stricte: un nom de fichier de scan ne reproduit pas toujours
        # exactement le titre en base (ex: "recit" au lieu de "récit", tiret manquant) -
        # sans quoi un fichier par ailleurs correctement identifié n'auto-s'assignait
        # jamais. Comparaison faite en Python (pas de NFKD en SQL) sur l'ensemble des
        # séries, comme d'autres matchings de l'app (recherche EBDZ locale en mémoire).
        if all_series is None:
            all_series = _load_all_series_for_auto_import()

        result = _resolve_auto_import_series_match(title, folder_name, all_series)

        if result:
            series_id, library_id, library_path, series_title, is_oneshot, library_name = result
            # Bédéthèque peut définir une série à album unique sans la marquer
            # « one-shot ». Elle reste néanmoins une destination non ambiguë.
            conn = get_db_connection()
            single_album_row = conn.execute(
                'SELECT bedetheque_total_volumes FROM series WHERE id = ?', (series_id,)
            ).fetchone()
            conn.close()
            is_single_album = bool(single_album_row and single_album_row[0] == 1)

            # Fichier sans numéro de tome (one-shot, voir can_auto_assign): à n'auto-
            # assigner que si la série trouvée est elle-même déjà marquée one-shot en
            # base, OU si le fichier porte son propre numéro de hors-série/intégrale
            # (_auto_import_has_self_numbering) - sinon un fichier dont le numéro n'a
            # simplement pas pu être parsé (nom de fichier mal formé) pourrait
            # s'auto-importer sans tome associé dans une série numérotée normale.
            if parsed.get('volume') is None and not is_oneshot and not is_single_album and not _auto_import_has_self_numbering(parsed):
                return None

            return {
                'series_id': series_id,
                'library_id': library_id,
                'library_path': library_path,
                'library_name': library_name,
                'series_title': series_title,
                'is_new_series': False,
                'is_oneshot': bool(is_oneshot),
                'is_single_album': is_single_album
            }

        # Pas de série existante encontrée, et création auto désactivée
        return None

    except Exception as e:
        print(f"Erreur lors de la recherche de destination: {e}")
        return None


def _no_volume_skip_reason(parsed, file_destination):
    """Explique pourquoi apply_tracked_volume_and_gate a refusé ce fichier ("il faut que
    l'interface indique pourquoi l'import n'est pas possible") - avant ce correctif, un
    fichier bloqué pour cette raison précise (celle la plus fréquente en pratique: aucun
    numéro de tome trouvé nulle part, série pas one-shot) n'affichait AUCUNE explication
    sur /import, contrairement aux autres cas de blocage déjà couverts (override manuel,
    échecs répétés, import désactivé) - il restait juste "en attente" sans qu'on sache
    pourquoi, ni ce qu'il fallait faire pour le débloquer.

    file_destination peut être None (aucune destination trouvée du tout - un fichier non
    rattaché à un téléchargement suivi n'entre jamais dans cette gate, voir
    _append_scanned_file, mais le paramètre reste défensif)."""
    if parsed.get('tracked_volume_conflict') is not None:
        kind = 'une intégrale' if parsed.get('is_integral') else ('un hors-série' if parsed.get('is_hs') else 'un épisode')
        return (
            f"Conflit de tome : ce fichier est {kind} d'après son nom, mais le tome "
            f"{parsed['tracked_volume_conflict']} était attendu - assignation manuelle nécessaire"
        )
    is_oneshot = bool(file_destination and file_destination.get('is_oneshot'))
    is_single_album = bool(file_destination and file_destination.get('is_single_album'))
    if not is_oneshot and not is_single_album:
        return (
            "Aucun numéro de tome trouvé dans le nom du fichier et la série n'est pas "
            "marquée « one-shot » - marquez la série comme one-shot (Éditer manuellement) "
            "ou assignez ce fichier manuellement"
        )
    return None


def _download_incomplete_reason_safe(filepath):
    try:
        from .import_worker import download_incomplete_reason
        return download_incomplete_reason(filepath)
    except Exception:
        return None


def _download_incomplete_hold_reason(filepath):
    """Fichier dont le téléchargement/la copie n'est pas fini : affiché comme une attente,
    pas comme une erreur (voir import_worker.download_incomplete_reason)."""
    from .import_worker import download_incomplete_reason
    reason = download_incomplete_reason(filepath)
    return f"téléchargement pas encore terminé ({reason}) - importé dès qu'il sera complet" if reason else None


def _repeated_failure_skip_reason(filepath):
    """"l'import en cours ne s'arrête pas" - un fichier déjà échoué MAX_AUTO_IMPORT_FAILURES
    fois de suite (voir library/scheduler.py, self._failure_counts) n'est plus retenté par
    le scheduler - sans cette vérification, /import continuait pourtant d'afficher "⏳
    Import en cours" indéfiniment pour ce même fichier (aucune autre raison de blocage ne
    s'appliquait), laissant croire à tort qu'une importation était encore en train de se
    faire alors que le scheduler avait déjà abandonné. Vérifié EN AMONT de l'éventuel
    court-circuit "destination déjà connue via active_downloads" côté scan_import_directory:
    l'abandon s'applique quelle que soit la façon dont la destination a été résolue."""
    from .scheduler import (
        library_import_scheduler,
        MAX_AUTO_IMPORT_FAILURES,
        MAX_AUTO_IMPORT_CORRUPTION_RETRIES,
        AUTO_IMPORT_CORRUPTION_RETRY_DELAYS,
    )
    failure_count = library_import_scheduler._failure_counts.get(filepath, 0)
    last_error = library_import_scheduler._failure_last_error.get(filepath)
    from .scheduler import is_transient_import_error
    is_corruption = is_transient_import_error(last_error)
    exhausted = (
        failure_count > MAX_AUTO_IMPORT_CORRUPTION_RETRIES
        if is_corruption
        else failure_count >= MAX_AUTO_IMPORT_FAILURES
    )
    if exhausted:
        # "beaucoup trop complexe: juste met le nom du fichier et qu'il est corrompu.
        # correction manuelle nécessaire?? ben si le fichier est corrompu alors il faut
        # le retélécharger" - last_error portait le détail technique complet (CRC
        # attendu/obtenu, chemin interne à l'archive), utile pour un diagnostic profond
        # mais incompréhensible ici où l'action à faire est toujours la même et simple:
        # retélécharger le fichier. Le nom du fichier lui-même est déjà affiché juste
        # au-dessus par le frontend (voir import.js, filename dans la ligne du tableau)
        # - pas la peine de le redire non plus dans ce message.
        if (last_error or '').startswith('Fichier corrompu'):
            return "Fichier corrompu - à retélécharger"
        if is_corruption:
            return "Fichier incomplet - nouvel essai automatique toutes les 30 min"
        # "échec s'arrête a 1 essai" (MAX_AUTO_IMPORT_FAILURES=1) - "Échec répété" sous-
        # entend plusieurs tentatives, trompeur quand une seule a suffi à abandonner.
        detail = f" ({last_error})" if last_error else ""
        label = "Échec" if failure_count <= 1 else f"Échec répété ({failure_count}x)"
        return f"{label}{detail} - correction manuelle nécessaire"
    if is_corruption and failure_count:
        last_failed_at = library_import_scheduler._failure_last_at.get(filepath, 0)
        retry_delay = AUTO_IMPORT_CORRUPTION_RETRY_DELAYS[
            min(failure_count - 1, len(AUTO_IMPORT_CORRUPTION_RETRY_DELAYS) - 1)
        ]
        remaining = max(0, int(retry_delay - (time.time() - last_failed_at)))
        return f"Fichier encore en copie réseau - nouvel essai automatique dans {remaining}s"
    return None


def attempt_immediate_auto_import(filepath, import_root):
    """"tu peux directement demander une importation automatique quand le fichier est
    téléchargé et bien matché. Pas besoin de cette fréquence" - déclenché juste après un
    téléchargement Telegram terminé (download_channel_file_background, telegram_channels/
    scraper.py), qui garantit déjà (voir _download_one) que le fichier est complet à cet
    instant précis - contrairement au scheduler périodique (encore utilisé pour aMule/
    qBittorrent/rTorrent/Deluge, qui eux ne préviennent jamais l'appli quand un
    téléchargement se termine, seul un scan du répertoire peut les découvrir), pas besoin
    ici de la vérification de stabilité de taille entre deux passages (self._file_size_history
    côté scheduler.py) : ce fichier précis vient d'être vérifié complet par Telethon avant
    même d'être renommé vers son nom final.

    Reprend le même matching/gating qu'un passage du scheduler périodique (_auto_import,
    library/scheduler.py) mais pour CE seul fichier, sans attendre le prochain tick.

    Nécessite un contexte applicatif Flask actif (appelant: with app.app_context()).
    Best-effort silencieux (jamais d'exception remontée) - un échec ici ne doit jamais
    faire paraître le téléchargement Telegram lui-même en échec, et le fichier reste de
    toute façon repris par le scheduler périodique au passage suivant si cette tentative
    immédiate échoue ou si l'import automatique était désactivé à ce moment précis."""
    try:
        config = load_library_import_config()
        if not config.get('auto_import_enabled', False):
            return

        filename = os.path.basename(filepath)
        ext = os.path.splitext(filename)[1].lower()
        supported_extensions = set(config.get(
            'monitored_extensions', ['.cbz', '.cbr', '.zip', '.rar', '.pdf']
        ))
        if ext not in supported_extensions:
            return

        from .import_history import get_manual_override_filepaths, get_in_progress_filepaths
        if filepath in get_manual_override_filepaths():
            return

        # Déjà réclamé par un batch d'import en cours (scheduler périodique ou un autre
        # déclenchement immédiat) - voir init_import_in_progress_table, scan_import_lock.
        if filepath in get_in_progress_filepaths():
            return

        from .scanner import LibraryScanner
        from blueprints.missing_monitor.downloader import get_trackable_active_downloads
        scanner = LibraryScanner()
        parsed = scanner.parse_filename(filename)

        relative_path = os.path.relpath(filepath, import_root)
        relative_parts = Path(relative_path).parts
        if len(relative_parts) >= 3:
            pack_root = os.path.join(import_root, relative_parts[0])
            if _folder_has_subdirectories(pack_root):
                from .import_history import mark_import_file_manual
                mark_import_file_manual(filepath)
                return
        parent_dir = os.path.dirname(relative_path)
        folder_name = os.path.basename(parent_dir) if parent_dir else None

        trackable_downloads = get_trackable_active_downloads()
        destination = find_active_download_destination(filename, trackable_downloads)
        if destination and not apply_tracked_volume_and_gate(parsed, destination):
            destination = None
        # Même règle que le scheduler : un téléchargement terminé doit être rattaché
        # à une ligne active_downloads connue. Un fichier Telegram/aMule/qBittorrent
        # inconnu reste manuel plutôt que d’être associé par similarité de titre.

        if not destination:
            return

        success, stats = execute_auto_import([{
            'filename': filename, 'filepath': filepath, 'import_root': import_root,
            'file_size': os.path.getsize(filepath), 'parsed': parsed, 'destination': destination
        }])
        if success:
            print(f"✓ Import automatique immédiat: {filename}")
    except Exception as e:
        print(f"Erreur import automatique immédiat ({filepath}): {e}")


def execute_auto_import(files_to_import):
    """Exécute l'import automatique des fichiers (scheduler périodique, voir
    library/scheduler.py, et déclenchement immédiat Telegram, voir
    attempt_immediate_auto_import) - voir _execute_import_batch pour le cœur partagé avec
    execute_import (manuel).

    Args:
        files_to_import: Liste des fichiers à importer (chaque entrée porte son
            propre 'import_root', le répertoire d'import surveillé d'où il provient)

    Returns:
        Tuple (success: bool, stats: dict) avec les statistiques d'import
    """
    # Le même album livré dans plusieurs formats: le meilleur (CBZ, puis CBR, puis PDF) passe en
    # premier, les autres deviennent des doublons au lieu de le remplacer par une conversion.
    files_to_import = sorted(
        files_to_import,
        key=lambda f: get_format_priority(os.path.splitext(f.get('filename') or f.get('filepath') or '')[1].lstrip('.'))
    )
    lock_acquired, operation_id, stats = _execute_import_batch(
        files_to_import, operation_type='auto_import', lock_timeout=60,
        strict_missing_file=False, notify_source='automatique'
    )
    if not lock_acquired:
        print("⚠️ Import automatique reporté: un import est déjà en cours (nouvelle tentative au prochain cycle)")
        return False, {
            'operation_id': None, 'imported_count': 0, 'replaced_count': 0,
            'skipped_count': 0, 'failed_count': 0, 'failures': []
        }

    return not stats.get('error'), {
        'operation_id': operation_id,
        'imported_count': stats['imported_count'],
        'replaced_count': stats['replaced_count'],
        'skipped_count': stats['skipped_count'],
        'failed_count': stats['failed_count'],
        'failures': stats['failures']
    }

# ========== ROUTES API D'IMPORT AUTOMATIQUE ==========

@library_bp.route('/api/import/config', methods=['GET', 'POST'])
def import_config():
    """Récupère ou met à jour la configuration d'import automatique"""
    
    if request.method == 'GET':
        config = load_library_import_config()
        return jsonify(config)
    
    else:  # POST
        data = request.get_json(silent=True) or {}
        config = load_library_import_config()
        
        # Mettre à jour les champs
        if 'auto_import_enabled' in data:
            config['auto_import_enabled'] = data['auto_import_enabled']
        if 'auto_assign_enabled' in data:
            config['auto_assign_enabled'] = data['auto_assign_enabled']
        if 'auto_convert_to_cbz' in data:
            config['auto_convert_to_cbz'] = data['auto_convert_to_cbz']
        if 'create_series_folder_on_add' in data:
            config['create_series_folder_on_add'] = bool(data['create_series_folder_on_add'])
        if 'monitored_extensions' in data:
            # Toujours au moins une extension - une liste vide couperait silencieusement
            # l'import ET le badge de fichiers en attente sans aucune extension surveillée
            config['monitored_extensions'] = data['monitored_extensions'] or \
                current_app.config['LIBRARY_IMPORT_CONFIG']['monitored_extensions']
        if 'blocked_search_extensions' in data:
            # Liste vide tolérée (contrairement à monitored_extensions ci-dessus): tout
            # décocher revient juste à ne plus rien exclure de la recherche, aucun risque
            # de casser silencieusement autre chose.
            config['blocked_search_extensions'] = data['blocked_search_extensions'] or []
        if 'prioritize_black_and_white' in data:
            config['prioritize_black_and_white'] = bool(data['prioritize_black_and_white'])
        if 'auto_acquire_pack_search_enabled' in data:
            config['auto_acquire_pack_search_enabled'] = bool(data['auto_acquire_pack_search_enabled'])
        if 'auto_acquire_on_add_enabled' in data:
            # "auto search and download is not active only in the découvrir... auto
            # download button should be there and if active auto search when adding
            # from everything except découvrir" - voir add_series_from_bedetheque
            # (bedetheque/routes.py, from_discover) pour le déclenchement réel, relu à
            # chaque tome via gate_on_global_setting (auto_acquire.py).
            config['auto_acquire_on_add_enabled'] = bool(data['auto_acquire_on_add_enabled'])
        if 'auto_acquire_sources' in data:
            # Liste vide tolérée ici (contrairement à monitored_extensions ci-dessus):
            # désactiver toutes les sources revient juste à ne jamais rien trouver,
            # aucun risque de casser silencieusement autre chose.
            config['auto_acquire_sources'] = data['auto_acquire_sources'] or []

        if save_library_import_config(config):
            # Redémarrer le scheduler si nécessaire (voir sync_auto_import_schedule -
            # tient aussi compte de la notification Telegram "import disponible", pas
            # seulement de ce réglage)
            from .scheduler import sync_auto_import_schedule
            sync_auto_import_schedule()
            
            return jsonify({'success': True, 'config': config})
        else:
            return jsonify({'error': 'Erreur lors de la sauvegarde'}), 500

# ========== ROUTES API D'HISTORIQUE D'IMPORT ==========

@library_bp.route('/api/actions/log-search', methods=['POST'])
def log_search_action():
    """Journalise une recherche manuelle (EBDZ/Prowlarr/Telegram/fourtoutici) dans le
    même historique que l'acquisition automatique - "aussi ajouter une section recherche
    dans l'historique ou tu mets les recherches (manuelles et auto)". Appelé depuis le
    CLIENT (pas de choke point serveur commun: /search, /discover et la fiche série
    appellent chacun directement les 4 endpoints de recherche par source en parallèle,
    voir searchBoth/searchSources/searchMissingVolume) - un seul appel par recherche
    lancée par l'utilisateur, pas un par source interrogée, pour rester au même grain
    qu'un événement "Recherche automatique" (log_action('auto_acquire', ...),
    blueprints/bedetheque/auto_acquire.py) plutôt que 4 lignes redondantes."""
    try:
        from .action_history import log_action

        data = request.get_json() or {}
        title = data.get('title')
        if not title:
            return jsonify({'success': False, 'error': 'title requis'}), 400
        detail = data.get('detail') or ''
        series_id = data.get('series_id')

        log_action('search', series_id, title, detail, success=True)
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e)}), 500


@library_bp.route('/api/actions/history', methods=['GET'])
def actions_history():
    """Récupère l'historique des renommages/suppressions (voir action_history.py) -
    query param optionnel ?type=rename|delete pour filtrer côté serveur, sinon les deux."""
    try:
        from .action_history import get_action_history

        limit = request.args.get('limit', 50, type=int)
        action_type = request.args.get('type')
        series_id = request.args.get('series_id', type=int)
        history = get_action_history(limit, action_type, series_id)

        return jsonify({'success': True, 'history': history})
    except Exception as e:
        return jsonify({'error': error_message(e)}), 500


@library_bp.route('/api/actions/history/<int:action_id>', methods=['GET'])
def action_history_detail(action_id):
    """Détail fichier par fichier d'une action de renommage (voir action_history.py,
    colonne files_json posée par _log_rename_action) - même esprit que
    GET /api/import/history/<operation_id>, pour la ligne dépliable "renommage" de
    l'Historique ("ouvrir le nom pour avoir le detail du renommage comme dans import")."""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM action_history WHERE id = ?', (action_id,))
        row = cursor.fetchone()
        conn.close()

        if not row:
            return jsonify({'success': False, 'error': 'Action introuvable'}), 404

        action = dict(row)
        detail = json.loads(action['files_json']) if action.get('files_json') else {'files': [], 'folder': None}
        action['files'] = detail.get('files', [])
        action['folder'] = detail.get('folder')
        action['volumes'] = detail.get('volumes', [])   # entrées d'upscaling
        del action['files_json']

        return jsonify({'success': True, 'action': action})
    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e)}), 500


@library_bp.route('/api/import/history', methods=['GET'])
def import_history():
    """Récupère l'historique des imports"""
    try:
        from .import_history import get_import_history

        limit = request.args.get('limit', 50, type=int)
        series_id = request.args.get('series_id', type=int)
        history = get_import_history(limit, series_id)

        return jsonify({'success': True, 'history': history})
    except Exception as e:
        return jsonify({'error': error_message(e)}), 500


@library_bp.route('/api/import/history/<operation_id>', methods=['GET'])
def import_operation_details(operation_id):
    """Récupère les détails d'une opération d'import"""
    try:
        from .import_history import get_operation_details
        
        details = get_operation_details(operation_id)
        
        if not details:
            return jsonify({'error': 'Opération non trouvée'}), 404
        
        return jsonify({'success': True, 'details': details})
    except Exception as e:
        return jsonify({'error': error_message(e)}), 500


@library_bp.route('/api/import/history/<operation_id>/undo', methods=['POST'])
def undo_import_operation(operation_id):
    """Annule une opération d'import"""
    try:
        from .import_history import undo_import_operation as do_undo
        
        success, message, errors = do_undo(operation_id)
        
        if success:
            return jsonify({'success': True, 'message': message, 'errors': errors})
        else:
            return jsonify({'error': message}), 400
            
    except Exception as e:
        return jsonify({'error': error_message(e)}), 500
