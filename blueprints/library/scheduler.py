"""
Gestionnaire du scraping automatique pour l'importation de fichiers
"""
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger
import json
import os
import re
import time
from datetime import datetime
from flask import current_app


AUTO_IMPORT_FALLBACK_INTERVAL_SECONDS = 30

MAX_AUTO_IMPORT_FAILURES = 1

AUTO_IMPORT_CORRUPTION_RETRY_DELAYS = (5, 10, 30)
# Nombre de nouvelles tentatives après le premier échec. Après ce budget (~20 minutes
# cumulées) épuisé, un fichier n'est plus retenté qu'au rythme, bien plus espacé, de
# AUTO_IMPORT_CORRUPTION_COOLDOWN_SECONDS ci-dessous plutôt que jamais - voir sa
# Technical rationale retained for maintainability.
MAX_AUTO_IMPORT_CORRUPTION_RETRIES = len(AUTO_IMPORT_CORRUPTION_RETRY_DELAYS)
# "add a manual rescan. why the import automatic was triggered if the file was not
# good. a lot of error in the logs" - une fois le budget de tentatives rapprochées
# ci-dessus épuisé, self._failure_counts restait élevé POUR TOUJOURS (aucun code ne le
# remettait à zéro), excluant le fichier de tout passage automatique suivant jusqu'à un
# redémarrage complet de l'app. Un fichier encore recopié sur un montage réseau/lent
# finit pourtant presque toujours par devenir lisible - retenté ici automatiquement,
# mais à un rythme bien plus espacé (une fois toutes les 30 min) pour ne pas revenir au
# bruit de logs d'origine sur un fichier réellement corrompu qui, lui, échouera pour
# toujours à ce rythme réduit. Une "Fichier corrompu" est le SEUL type d'échec à
# bénéficier de ce filet de sécurité additionnel (voir is_corruption plus bas) -
# jamais appliqué à une permission refusée ou une série introuvable, causes stables qui
# gardent le budget d'1 seul essai (MAX_AUTO_IMPORT_FAILURES) sans ce filet.
AUTO_IMPORT_CORRUPTION_COOLDOWN_SECONDS = 30 * 60

STALE_PART_FILE_MINUTES = 10


def is_transient_import_error(error):
    """Échec qui peut disparaître tout seul : archive corrompue OU fichier encore incomplet
    (IncompleteFileError, « début du PDF vide » d'une copie réseau/Syncthing pas finie).
    Ces fichiers sont retentés (délais rapprochés puis toutes les 30 min) au lieu d'être
    abandonnés dès le premier essai."""
    s = error or ''
    return (s.startswith('Fichier corrompu') or 'IncompleteFileError' in s
            or s.startswith('Fichier incomplet') or s.startswith('Fichier vide'))


def _should_skip_auto_import_path(filepath, manual_override_filepaths, in_progress_filepaths, finalized_import_filepaths):
    'Return whether a scanner path must not be auto-imported again.'
    return filepath in (
        manual_override_filepaths
        | in_progress_filepaths
        | finalized_import_filepaths
    )


PART_CLEANUP_INTERVAL_SECONDS = 600


CLIENT_SYNC_INTERVAL_SECONDS = 60
# Filet de sécurité: si un client ne signale jamais la fin d'un téléchargement, ses fichiers
# sont tout de même cherchés sur le disque, mais seulement toutes les 10 minutes.
PENDING_FALLBACK_WALK_SECONDS = 600


def _sync_download_clients():
    """Interroge les clients qui ont des téléchargements en attente et enregistre ceux qui
    sont terminés (même logique que le suivi d'activité affiché dans /import)."""
    try:
        from blueprints.missing_monitor.downloader import get_pending_downloads, mark_download_completed
        # Tous les téléchargements en attente, y compris ceux envoyés sans série (recherche
        # Prowlarr avant d'ajouter la série) : sinon ils restaient « En attente… » pour
        # toujours alors que le client les avait finis.
        if not any(r.get('status') == 'pending' and r.get('client') in ('amule', 'qbittorrent', 'rtorrent', 'deluge')
                   for r in get_pending_downloads()):
            return
        from blueprints.activity.routes import activity_status
        data = activity_status().get_json() or {}
        for tracking_id in data.get('completed_pending_ids') or []:
            mark_download_completed(tracking_id)
    except Exception as exc:
        print(f"Erreur vérification des clients de téléchargement: {exc}")


def _auto_import_has_work(include_pending=True):
    """True s'il y a un fichier susceptible d'être importé: un téléchargement suivi terminé
    ou en cours d'import, ou (include_pending, filet de sécurité) encore en attente. Aussi True
    si la notification Telegram « nouveau fichier disponible » est active (elle surveille tous
    les fichiers)."""
    from blueprints.missing_monitor.downloader import get_trackable_active_downloads
    rows = get_trackable_active_downloads()
    if any(r.get('download_status') in ('completed', 'importing') for r in rows):
        return True
    if include_pending and rows:
        return True
    try:
        from notifications import notification_wanted
        return notification_wanted('import_available')
    except Exception:
        return False


def _cleanup_stale_part_files(import_directories):
    """Supprime tout fichier .part dont la dernière écriture remonte à plus de
    STALE_PART_FILE_MINUTES - voir la constante ci-dessus pour le raisonnement complet.
    Best-effort par fichier (une suppression ratée n'empêche pas les autres)."""
    now = datetime.now().timestamp()
    threshold_seconds = STALE_PART_FILE_MINUTES * 60
    for import_path in import_directories:
        if not os.path.exists(import_path):
            continue
        for root, dirs, files in os.walk(import_path):
            dirs[:] = [d for d in dirs if d not in ('_uploads',)]
            for filename in files:
                if not filename.endswith('.part'):
                    continue
                part_path = os.path.join(root, filename)
                try:
                    if now - os.path.getmtime(part_path) > threshold_seconds:
                        os.remove(part_path)
                        print(f"🧹 Fichier .part abandonné supprimé: {part_path}")
                except OSError as e:
                    print(f"Erreur nettoyage .part abandonné ({part_path}): {e}")


def _load_notified_files(state_file):
    """Fichiers d'import déjà signalés par une notification "import disponible" (voir
    _check_new_files_available) - persisté pour ne notifier qu'une fois par fichier tant
    qu'il reste dans le répertoire surveillé (pas à chaque tick du planificateur)."""
    if not os.path.exists(state_file):
        return set()
    try:
        with open(state_file, 'r') as f:
            return set(json.load(f).get('known_files', []))
    except Exception:
        return set()


def _save_notified_files(state_file, known_files):
    try:
        with open(state_file, 'w') as f:
            json.dump({'known_files': sorted(known_files)}, f, indent=2)
    except Exception as e:
        print(f"Erreur sauvegarde état notification import: {e}")


class LibraryImportScheduler:
    """Gestionnaire de l'import automatique de fichiers"""

    def __init__(self, app=None):
        self.scheduler = None
        self.app = app
        self.job_id = 'library_auto_import'
        self.stalled_telegram_job_id = 'retry_stalled_telegram'
        self.completed_reconcile_job_id = 'reconcile_completed_imports'
        self._file_size_history = {}
        self._last_part_cleanup_at = 0.0
        self._last_client_sync_at = 0.0
        self._last_pending_walk_at = 0.0
        self._failure_counts = {}
        # Dernier message d'erreur ('Erreur interne' côté _execute_import_batch) par fichier -
        # "l'échec n'est pas expliqué": le compteur seul ne dit pas POURQUOI ça échoue,
        # affiché à côté du compteur dans _repeated_failure_skip_reason (routes.py).
        self._failure_last_error = {}
        # Horodatage du dernier échec, utilisé pour ne pas retenter une archive
        # réseau à chaque tick de 5 secondes avant l'expiration de son backoff.
        self._failure_last_at = {}

    def init_app(self, app):
        """Initialiser le scheduler avec l'app Flask"""
        self.app = app

    def start(self):
        """Démarrer le scheduler"""
        if self.scheduler is None:
            self.scheduler = BackgroundScheduler(daemon=True)
            self.scheduler.start()
            print("✓ Scheduler d'import automatique démarré")

    def stop(self):
        """Arrêter le scheduler"""
        if self.scheduler and self.scheduler.running:
            self.scheduler.shutdown(wait=False)
            self.scheduler = None
            print("✓ Scheduler d'import automatique arrêté")

    def add_job(self, interval_value, interval_unit):
        """Ajouter une tâche d'import automatique"""
        self.start()

        # Supprimer la tâche existante si elle existe
        if self.scheduler.get_job(self.job_id):
            self.scheduler.remove_job(self.job_id)

        # Ajouter la nouvelle tâche
        self.scheduler.add_job(
            func=self._auto_import,
            trigger=IntervalTrigger(**{interval_unit: interval_value}),
            id=self.job_id,
            name='Library Auto Import',
            replace_existing=True
        )

        print(f"✓ Tâche d'import automatique programmée: tous les {interval_value} {interval_unit}")

    def remove_job(self):
        """Supprimer la tâche d'import automatique"""
        if self.scheduler and self.scheduler.get_job(self.job_id):
            self.scheduler.remove_job(self.job_id)
            print("✓ Tâche d'import automatique supprimée")

    def _retry_stalled_telegram_tick(self):
        """Technical rationale and compatibility constraints for this code path."""
        if not self.app:
            return
        with self.app.app_context():
            try:
                from blueprints.missing_monitor.downloader import retry_stalled_telegram_downloads
                retry_stalled_telegram_downloads()
            except Exception as e:
                print(f"Erreur lors de la relance des téléchargements Telegram bloqués: {e}")

    def _reconcile_completed_imports_tick(self):
        if not self.app:
            return
        with self.app.app_context():
            try:
                from blueprints.missing_monitor.downloader import reconcile_completed_download_files
                reconcile_completed_download_files()
            except Exception as exc:
                print(f"Erreur réconciliation des imports terminés: {exc}")

    def add_stalled_telegram_job(self):
        """Programme _retry_stalled_telegram_tick - TOUJOURS appelée au démarrage (voir
        app.py), sans condition contrairement à add_job/sync_auto_import_schedule (voir
        la docstring de _retry_stalled_telegram_tick pour pourquoi). Intervalle aligné sur
        TELEGRAM_RETRY_AFTER_STALLED_MINUTES (downloader.py, 1 minute) pour détecter un
        blocage dans un délai comparable, pas des minutes plus tard."""
        self.start()
        if not self.scheduler.get_job(self.stalled_telegram_job_id):
            self.scheduler.add_job(
                func=self._retry_stalled_telegram_tick,
                trigger=IntervalTrigger(seconds=30),
                id=self.stalled_telegram_job_id,
                name='Retry Stalled Telegram Downloads',
                replace_existing=True
            )
            print("✓ Tâche de relance des téléchargements Telegram bloqués programmée: toutes les 30s")
        if not self.scheduler.get_job(self.completed_reconcile_job_id):
            self.scheduler.add_job(
                func=self._reconcile_completed_imports_tick,
                trigger=IntervalTrigger(minutes=5),
                id=self.completed_reconcile_job_id,
                name='Reconcile completed imports',
                replace_existing=True,
                # Sans délai de grâce (1 s par défaut), un déclenchement tombé pendant qu'un import
                # occupait le planificateur était simplement sauté: un pack terminé restait affiché
                # « Traité — clôture automatique » pendant des heures.
                misfire_grace_time=240,
                coalesce=True,
                max_instances=1,
            )

    def _check_new_files_available(self, all_relpaths):
        """Notification Telegram best-effort ("notification pour... import disponible")
        quand de nouveaux fichiers apparaissent dans les répertoires surveillés depuis le
        dernier tick - piggybacke sur le planning de l'Import Automatique plutôt qu'un
        planificateur dédié (ne tourne donc que si l'import automatique est activé, voir
        Settings). all_relpaths: chemins relatifs (racine d'import incluse) de TOUS les
        fichiers supportés actuellement présents, pas seulement ceux auto-assignables -
        un fichier qui ne peut pas être auto-assigné (titre non reconnu) est justement le
        cas où l'utilisateur a le plus besoin d'être prévenu pour aller l'assigner
        manuellement, contrairement à un fichier auto-importé qui déclenche de toute
        façon la notification "import effectué" séparément."""
        state_file = current_app.config['IMPORT_NOTIFY_STATE_FILE']
        known = _load_notified_files(state_file)
        new_files = all_relpaths - known

        if new_files:
            try:
                from notifications import notification_wanted, send_notification
                # Le suivi des fichiers "déjà connus" continue même si la notification est
                # décochée dans Settings > Telegram (voir _save_notified_files plus bas,
                # inconditionnel) - sans ça, ré-activer plus tard renverrait d'un coup tout
                # le backlog accumulé pendant que c'était désactivé.
                if notification_wanted('import_available'):
                    sample = sorted(new_files)[:5]
                    message = "\n".join(sample)
                    if len(new_files) > len(sample):
                        message += f"\n… et {len(new_files) - len(sample)} autre(s)"
                    send_notification(
                        message, kind='import_available', icon='📥', tags=['inbox_tray'],
                        action='Prêt à importer', title=f"{len(new_files)} fichier(s)")
            except Exception as e:
                print(f"Erreur notification (import disponible): {e}")

        # Baseline = l'état courant du répertoire, qu'il y ait eu de nouveaux fichiers ou
        # non : un fichier déjà connu qui reste sur place ne doit pas re-notifier au tick
        # suivant, et un fichier importé/retiré depuis disparaît naturellement de
        # all_relpaths donc de cette baseline sans traitement particulier.
        _save_notified_files(state_file, all_relpaths)

    def _auto_import(self):
        """Fonction appelée par le scheduler pour importer automatiquement les fichiers"""
        if not self.app:
            print("Erreur: App Flask non initialisée")
            return

        with self.app.app_context():
            try:
                # Le nettoyage des .part abandonnés parcourt tous les dossiers d'import: au
                # plus une fois toutes les PART_CLEANUP_INTERVAL_SECONDS, pas à chaque passage.
                if time.time() - self._last_part_cleanup_at >= PART_CLEANUP_INTERVAL_SECONDS:
                    self._last_part_cleanup_at = time.time()
                    try:
                        _cleanup_stale_part_files(current_app.config['IMPORT_DIRECTORIES'])
                    except Exception as e:
                        print(f"Erreur lors du nettoyage des fichiers .part abandonnés: {e}")

                # Import local pour éviter les boucles circulaires (current_app est déjà
                # importé au niveau du module, voir le haut de ce fichier - une seconde
                # importation locale ici rendait le nom local pour TOUTE la fonction,
                # cassant toute référence à current_app plus haut dans le corps de
                # _auto_import, y compris celle du nettoyage de .part ajouté juste avant)
                from . import routes
                from .scanner import LibraryScanner

                # Charger la configuration d'import
                config = routes.load_library_import_config()
                auto_import_enabled = config.get('auto_import_enabled', False)
                if routes.import_control.is_paused():
                    return


                # Répertoires d'import surveillés (toujours scannés ensemble)
                import_directories = current_app.config['IMPORT_DIRECTORIES']

                # Clôtures de packs différées parce qu'ils recevaient encore des fichiers
                routes.retry_deferred_pack_finalizations()

                # « l'import automatique devrait être fait uniquement quand il y a des fichiers
                # prêts à importer » - seuls les fichiers d'un téléchargement suivi peuvent être
                # importés automatiquement. Sans aucun téléchargement suivi en cours (et sans la
                # notification « nouveau fichier disponible », qui a besoin du parcours), il n'y a
                # rien à chercher: on ne parcourt pas les dossiers.
                # Les clients (aMule, qBittorrent...) disent quand un téléchargement est fini:
                # vérifiés en tâche de fond (et plus seulement quand une page est ouverte).
                if time.time() - self._last_client_sync_at >= CLIENT_SYNC_INTERVAL_SECONDS:
                    self._last_client_sync_at = time.time()
                    _sync_download_clients()
                walk_pending = time.time() - self._last_pending_walk_at >= PENDING_FALLBACK_WALK_SECONDS
                if not _auto_import_has_work(include_pending=walk_pending):
                    self._file_size_history = {}
                    return
                if walk_pending:
                    self._last_pending_walk_at = time.time()
                print(f"\n[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 📦 Import automatique en cours...")

                # Scanner les fichiers à importer
                scanner = LibraryScanner()
                supported_extensions = set(config.get(
                    'monitored_extensions', ['.cbz', '.cbr', '.zip', '.rar', '.tar', '.pdf']
                ))

                files_to_import = []
                all_relpaths = set()
                # Reconstruit à chaque passage à partir de self._file_size_history (voir
                # __init__) - un fichier disparu depuis le dernier passage (déjà importé,
                # supprimé...) ne doit pas s'y accumuler indéfiniment.
                new_size_history = {}

                # Chargé une seule fois pour tout le scan plutôt qu'une requête
                # active_downloads par fichier (voir même correctif côté
                # scan_import_directory, routes.py - "pourquoi ca met scanner en loading").
                from blueprints.missing_monitor.downloader import (
                    get_trackable_active_downloads, prepare_trackable_downloads_for_matching,
                )
                trackable_downloads = prepare_trackable_downloads_for_matching(
                    get_trackable_active_downloads()
                )

                # Même raisonnement que trackable_downloads ci-dessus: un seul appel groupé
                # à l'API qBittorrent pour tout le tick (voir get_qbittorrent_torrent_names,
                # find_active_download_destination_by_torrent_name, routes.py).
                from blueprints.qbittorrent.routes import get_qbittorrent_torrent_names
                qbittorrent_hashes = {
                    d['client_item_id'] for d in trackable_downloads
                    if d.get('client') == 'qbittorrent' and d.get('client_item_id')
                }
                torrent_names_by_hash = get_qbittorrent_torrent_names(qbittorrent_hashes)

                # Liste exacte des fichiers de chaque téléchargement, donnée par le client
                # (même index que /import, voir routes.index_recorded_download_files): ces
                # fichiers sont rattachés à leur téléchargement sans comparer de noms, et les
                # téléchargements indexés ne servent plus au matching par nom.
                from blueprints.missing_monitor.downloader import (
                    get_recorded_download_files, record_missing_download_files,
                )
                record_missing_download_files(trackable_downloads)
                recorded_index = routes.index_recorded_download_files(
                    trackable_downloads,
                    get_recorded_download_files([d['id'] for d in trackable_downloads]),
                    [root for root in import_directories if os.path.isdir(root)],
                    supported_extensions,
                )
                name_match_downloads = [
                    d for d in trackable_downloads if d['id'] not in recorded_index['downloads']
                ]
                tracked_download_folder_names = set()
                for download in trackable_downloads:
                    tracked_download_folder_names.update(
                        routes._download_folder_identities(download, torrent_names_by_hash)
                    )

                # Même correctif, jamais appliqué ici jusqu'à présent: find_auto_assign_
                # destination rouvrait sa PROPRE connexion et refetchait TOUTES les séries
                # de la base (jointes à libraries) pour CHAQUE fichier candidat, à CHAQUE
                # passage de ce tick de 5s - le genre de coût qui passe inaperçu avec
                # quelques dizaines de séries mais se voit avec plusieurs centaines.
                # Aucun matching flou global : les fichiers non suivis ne sont jamais
                # auto-associés à une série existante.

                # Fichiers assignés/corrigés à la main sur /import ("si jai a faire
                # manuelement un matching alors met un flag pas dimport automayique pour
                # ce vokume. import manuel seulement") - ne doivent plus jamais être
                # repris par CE scheduler automatique, seul un clic explicite sur
                # "Importer" doit les finaliser avec la correction humaine.
                from .import_history import (
                    get_finalized_import_source_times,
                    get_manual_override_filepaths,
                    get_in_progress_filepaths,
                )
                manual_override_filepaths = get_manual_override_filepaths()
                from .import_history import get_manual_override_destinations
                user_manual_filepaths = set(get_manual_override_destinations())
                auto_held_filepaths = manual_override_filepaths - user_manual_filepaths
                in_progress_filepaths = get_in_progress_filepaths()
                finalized_import_times = get_finalized_import_source_times()

                routes.add_missing_download_extensions(
                    import_directories, trackable_downloads, supported_extensions
                )

                for import_path in import_directories:
                    if not os.path.exists(import_path):
                        print(f"⚠️ Répertoire d'import introuvable, ignoré: {import_path}")
                        continue

                    # Parcourir le répertoire
                    for root, dirs, files in os.walk(import_path):
                        # Ignorer les répertoires spéciaux
                        dirs[:] = [d for d in dirs if d not in ['_uploads']]

                        for filename in files:
                            ext = os.path.splitext(filename)[1].lower()

                            if ext in supported_extensions:
                                filepath = os.path.join(root, filename)
                                # Chemin relatif à la racine d'import concernée (préfixé
                                # par cette racine pour rester unique entre plusieurs
                                # répertoires surveillés) - identité stable d'un tick à
                                # l'autre pour _check_new_files_available, contrairement
                                # au chemin absolu qui suffirait aussi mais est moins
                                # lisible dans le message Telegram.
                                all_relpaths.add(os.path.join(
                                    os.path.basename(os.path.normpath(import_path)),
                                    os.path.relpath(filepath, import_path)
                                ))
                                # Assigné/corrigé à la main sur /import: jamais repris par
                                # ce scheduler, quel que soit ce que find_active_download_
                                # destination/can_auto_assign en déduiraient - seul un clic
                                # explicite sur "Importer" doit le finaliser (voir plus
                                # haut). La notification "nouveau fichier disponible" reste
                                # inchangée (all_relpaths déjà mis à jour ci-dessus), seule
                                # l'éligibilité à l'import AUTOMATIQUE est court-circuitée ici.
                                # Seules les assignations faites à la main (qui enregistrent leur
                                # destination) bloquent définitivement: une mise de côté décidée
                                # par ce planificateur lui-même est réévaluée à chaque passage.
                                if _should_skip_auto_import_path(
                                    filepath, user_manual_filepaths,
                                    in_progress_filepaths, set()
                                ):
                                    continue

                                # Déjà réclamé par un batch d'import en cours (voir
                                # get_in_progress_filepaths ci-dessus) - ne pas le
                                # reproposer ici, l'opération en cours s'en charge déjà.
                                if filepath in in_progress_filepaths:
                                    continue

                                recorded_id = routes.recorded_download_id_for_path(recorded_index, filepath)
                                recorded_entry = recorded_index['by_path'].get(os.path.realpath(filepath))
                                if recorded_id is None and routes.path_in_recorded_download_folder(
                                        recorded_index, import_path, filepath):
                                    # Dans le dossier d'un téléchargement dont on connaît la
                                    # liste exacte, mais absent de cette liste : pas à lui.
                                    continue

                                try:
                                    current_size = os.path.getsize(filepath)
                                except OSError:
                                    continue
                                previous_size = self._file_size_history.get(filepath)
                                new_size_history[filepath] = current_size
                                if recorded_entry is not None and recorded_entry['expected_size'] is not None:
                                    # Taille attendue connue: le fichier est complet quand il
                                    # l'atteint, inutile d'attendre un second passage.
                                    if current_size != recorded_entry['expected_size']:
                                        routes.note_pack_transfer_activity(import_path, filepath)
                                        continue
                                elif previous_size != current_size:
                                    routes.note_pack_transfer_activity(import_path, filepath)
                                    continue

                                # Fichier encore incomplet (copie Syncthing/qBittorrent pas
                                # finie) : simplement attendre le prochain passage, sans
                                # tentative d'import, sans échec compté ni historique.
                                from .import_worker import download_incomplete_reason
                                if download_incomplete_reason(filepath):
                                    routes.note_pack_transfer_activity(import_path, filepath)
                                    continue

                                parsed = scanner.parse_filename(filename)
                                relative_path = os.path.relpath(filepath, import_path)
                                parent_dir = os.path.dirname(relative_path)
                                folder_name = os.path.basename(parent_dir) if parent_dir else None
                                root_folder_name = relative_path.split(os.sep)[0] if os.sep in relative_path else None

                                # Any tracked torrent folder containing subdirectories is
                                # ambiguous by construction. Hold every child for manual
                                # validation, including files directly at the pack root.
                                if root_folder_name:
                                    root_folder_path = os.path.join(import_path, root_folder_name)
                                    normalized_root_name = root_folder_name.strip().lower()
                                    # qBittorrent appends `.2`, `.3`, ... when a previous
                                    # download left the original directory behind. Strip
                                    # that collision suffix before deciding whether this is
                                    # a tracked torrent pack; otherwise the nested-folder
                                    # safety gate is bypassed for the duplicate directory.
                                    normalized_root_base = re.sub(r'\.\d+$', '', normalized_root_name)
                                    tracked_pack = (
                                        normalized_root_name in tracked_download_folder_names
                                        or normalized_root_base in tracked_download_folder_names
                                    )
                                    if tracked_pack and routes._folder_has_subdirectories(root_folder_path):
                                        if filepath not in auto_held_filepaths:
                                            from .import_history import mark_import_file_manual
                                            mark_import_file_manual(filepath)
                                        continue

                                # Priorité à la série connue au moment du téléchargement
                                # (voir find_active_download_destination - "get the volume
                                # number and album name not from a matching but from when
                                # the file was added") plutôt qu'à la re-dérivation depuis
                                # le nom de fichier parsé, qui reste le repli pour un
                                # fichier déposé sans être passé par cette app (aucune
                                # ligne active_downloads à retrouver).
                                recorded_info = recorded_index['downloads'].get(recorded_id) if recorded_id is not None else None
                                if recorded_info is not None:
                                    # Fichier de la liste du client: son téléchargement est
                                    # connu, aucun matching par nom.
                                    if recorded_info['nested']:
                                        if filepath not in auto_held_filepaths:
                                            from .import_history import mark_import_file_manual
                                            mark_import_file_manual(filepath)
                                        continue
                                    destination = routes._destination_from_download(recorded_info['download'])
                                else:
                                    destination = routes.find_active_download_destination(filename, name_match_downloads)
                                # "il ne faut pas que l'import automatique soit activé" sans
                                # numéro de tome connu nulle part (order.md) - une série
                                # connue avec certitude ne suffit pas à elle seule, voir
                                # apply_tracked_volume_and_gate (complète aussi parsed
                                # depuis le tome suivi si le nom de fichier ne l'a pas).
                                if destination and not routes.apply_tracked_volume_and_gate(parsed, destination):
                                    destination = None
                                # Repli par nom de torrent (voir même ordre côté
                                # scan_import_directory) avant le repli le plus faible par
                                # nom de dossier/fichier reparsé.
                                # Membre d'un téléchargement à plusieurs fichiers: même
                                # vérification du titre qu'un fichier trouvé par son dossier.
                                matched_by_torrent_container = bool(
                                    recorded_info is not None and destination
                                    and (recorded_info['multi'] or recorded_entry is None)
                                )
                                if recorded_info is None and not destination and folder_name:
                                    destination = routes.find_active_download_destination_by_torrent_name(
                                        folder_name, name_match_downloads, torrent_names_by_hash
                                    )
                                    matched_by_torrent_container = bool(destination)
                                    if destination and not routes.apply_tracked_volume_and_gate(parsed, destination):
                                        destination = None
                                # Repli supplémentaire par dossier RACINE (voir root_folder_name
                                # ci-dessus) quand le parent direct ne matche rien: cas d'un
                                # fichier niché dans un sous-dossier du pack ("Hors série/",
                                # "Bonus/"), où seul le nom du dossier racine correspond au
                                # vrai nom du torrent.
                                if recorded_info is None and not destination and root_folder_name and root_folder_name != folder_name:
                                    destination = routes.find_active_download_destination_by_torrent_name(
                                        root_folder_name, name_match_downloads, torrent_names_by_hash
                                    )
                                    matched_by_torrent_container = bool(destination)
                                    if destination and not routes.apply_tracked_volume_and_gate(parsed, destination):
                                        destination = None
                                if recorded_info is None and not destination:
                                    destination = routes.find_active_download_destination_by_torrent_name(
                                        filename, name_match_downloads, torrent_names_by_hash
                                    )
                                    if destination and not routes.apply_tracked_volume_and_gate(parsed, destination):
                                        destination = None
                                # Every auto-import, regardless of client or whether it was
                                # found by a direct filename or a torrent-folder fallback, must
                                # prove that its parsed series title is the tracked series. A
                                # download association establishes provenance, never identity.
                                # Le titre d'album (Bédéthèque) contenu dans le nom donne le bon
                                # numéro quand le téléchargement ne fixe pas déjà le tome.
                                if destination and destination.get('volume_number') is None and destination.get('series_id'):
                                    routes.refine_volume_from_album_title(
                                        parsed, destination['series_id'], filename, destination.get('series_title'))
                                # Un numéro de tome qui n'existe pas dans la série n'est jamais
                                # importé automatiquement: la personne le vérifie à la main.
                                if destination and routes._unknown_volume_hold_reason(parsed, destination):
                                    if filepath not in auto_held_filepaths:
                                        from .import_history import mark_import_file_manual
                                        mark_import_file_manual(filepath)
                                    destination = None
                                elif matched_by_torrent_container and destination and not routes._pack_file_matches_destination(parsed, destination):
                                    if filepath not in auto_held_filepaths:
                                        from .import_history import mark_import_file_manual
                                        mark_import_file_manual(filepath)
                                    destination = None
                                elif destination and filepath in auto_held_filepaths:
                                    # La raison de la mise de côté ne tient plus (règle corrigée,
                                    # série renommée...): le fichier redevient importable.
                                    from .import_history import unmark_import_file_manual
                                    unmark_import_file_manual(filepath)
                                # Sécurité : l’auto-import ne devine jamais une série à
                                # partir d’un titre ou d’un dossier local. Seuls les fichiers
                                # rattachés à un téléchargement suivi (nom de fichier ou nom
                                # de torrent) peuvent être importés automatiquement ; le reste
                                # reste disponible pour un matching manuel dans /import.

                                last_error = self._failure_last_error.get(filepath) or ''
                                failure_count = self._failure_counts.get(filepath, 0)
                                is_corruption = is_transient_import_error(last_error)
                                if is_corruption:
                                    # Le premier échec est immédiat; les suivants sont
                                    # espacés selon AUTO_IMPORT_CORRUPTION_RETRY_DELAYS.
                                    # Le scheduler tourne toujours toutes les 5s, mais ne
                                    # relance donc pas inutilement un fichier encore copié
                                    # sur le réseau. Budget rapproché épuisé (voir
                                    # AUTO_IMPORT_CORRUPTION_COOLDOWN_SECONDS): pas
                                    # d'exclusion permanente, un passage est retenté
                                    # toutes les COOLDOWN secondes indéfiniment plutôt que
                                    # plus jamais.
                                    if failure_count > MAX_AUTO_IMPORT_CORRUPTION_RETRIES:
                                        last_failed_at = self._failure_last_at.get(filepath, 0)
                                        if time.time() - last_failed_at < AUTO_IMPORT_CORRUPTION_COOLDOWN_SECONDS:
                                            destination = None
                                    elif failure_count:
                                        last_failed_at = self._failure_last_at.get(filepath, 0)
                                        retry_delay = AUTO_IMPORT_CORRUPTION_RETRY_DELAYS[
                                            min(failure_count - 1, len(AUTO_IMPORT_CORRUPTION_RETRY_DELAYS) - 1)
                                        ]
                                        if time.time() - last_failed_at < retry_delay:
                                            destination = None
                                elif failure_count >= MAX_AUTO_IMPORT_FAILURES:
                                    destination = None

                                # Une archive qui regroupe plusieurs albums n'est jamais un tome:
                                # elle attend l'empaquetage par dossier depuis /import (même
                                # règle que l'affichage, voir routes._is_container_archive).
                                if destination and routes._is_container_archive(filepath, ext, destination):
                                    destination = None
                                # Déjà importé/ignoré: seulement repris s'il s'agit d'un
                                # retéléchargement (téléchargement lancé après cet import).
                                finished_at = finalized_import_times.get(filepath)
                                if finished_at is not None and not (
                                        destination and routes.download_created_after(destination.get('tracking_id'), finished_at)):
                                    continue

                                if destination:
                                    files_to_import.append({
                                        'filename': filename,
                                        'filepath': filepath,
                                        'import_root': import_path,
                                        'file_size': os.path.getsize(filepath),
                                        'parsed': parsed,
                                        'destination': destination
                                    })

                self._file_size_history = new_size_history
                self._check_new_files_available(all_relpaths)

                if not auto_import_enabled:
                    print("⚠️ Import automatique désactivé (notification seule)")
                    return

                if not files_to_import:
                    print("ℹ️ Aucun fichier à auto-importer trouvé")
                    return

                print(f"📦 {len(files_to_import)} fichier(s) trouvé(s) pour import automatique")

                # Exécuter l'import
                from . import routes as lib_routes
                success, stats = lib_routes.execute_auto_import(files_to_import)

                failed_errors = {f['filepath']: f.get('error') for f in stats.get('failures', []) if f.get('filepath')}
                for file_data in files_to_import:
                    filepath = file_data['filepath']
                    if filepath in failed_errors:
                        self._failure_counts[filepath] = self._failure_counts.get(filepath, 0) + 1
                        self._failure_last_error[filepath] = failed_errors[filepath]
                        self._failure_last_at[filepath] = time.time()
                    else:
                        self._failure_counts.pop(filepath, None)
                        self._failure_last_error.pop(filepath, None)
                        self._failure_last_at.pop(filepath, None)

                if success:
                    print(f"✓ Import automatique complété: {stats['imported_count']} importés")
                else:
                    print(f"✗ Erreur lors de l'import automatique")

            except Exception as e:
                print(f"✗ Erreur lors de l'import automatique: {e}")
                import traceback
                traceback.print_exc()


# Instance globale du scheduler
library_import_scheduler = LibraryImportScheduler()


def sync_auto_import_schedule():
    ""
    from . import routes
    from notifications import notification_wanted

    import_config = routes.load_library_import_config()

    auto_import_enabled = import_config.get('auto_import_enabled', False)
    notify_available = notification_wanted('import_available')

    if auto_import_enabled or notify_available:
        library_import_scheduler.add_job(AUTO_IMPORT_FALLBACK_INTERVAL_SECONDS, 'seconds')
    else:
        library_import_scheduler.remove_job()
