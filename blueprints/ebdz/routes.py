"""
Routes pour le scraper ebdz.net
"""
from flask import request, jsonify, current_app
from . import ebdz_bp
import functools
import json
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from encryption import encrypt, decrypt
from blueprints.settings.rss import fetch_feed, load_feeds, feed_cache_key, load_genres
from blueprints.prowlarr.config_store import load_prowlarr_config

# Durée max entre deux liens pour qu'ils soient considérés comme faisant
# partie du même scrape (un scrape isolé ne dure jamais aussi longtemps,
# et le prochain scrape programmé arrive bien plus tard)
SCRAPE_SESSION_GAP = timedelta(minutes=30)

# État du scraping manuel déclenché depuis /ebdz-nouveautes ou /settings (POST /scrape,
# voir plus bas) - un simple dict module-level suffit (process unique, threaded=True mais
# le GIL protège ces assignations simples, voir app.py) plutôt qu'une table dédiée : ce
# n'est qu'un statut éphémère consulté par polling, pas une donnée à conserver entre deux
# redémarrages. Existe pour que le bouton "🔄" de /ebdz-nouveautes puisse retrouver l'état
# "scraping en cours" même après un changement de page + retour, ou une simple réouverture
# du navigateur - un scrape POST est une requête HTTP synchrone qui continue de tourner
# côté serveur même si le client abandonne la connexion (navigation, fermeture d'onglet),
# donc l'état visible côté client ne doit pas dépendre de la session JS qui l'a démarré.
_manual_scrape_state = {'running': False, 'forums_total': 0, 'forums_done': 0}


def load_ebdz_config():
    """Charge la configuration ebdz"""
    config_file = current_app.config['EBDZ_CONFIG_FILE']
    
    if os.path.exists(config_file):
        with open(config_file, 'r') as f:
            config = json.load(f)
            # Déchiffrer le mot de passe s'il est chiffré
            if config.get('password'):
                config['password_decrypted'] = decrypt(config.get('password'))
            return config
    
    default_config = current_app.config['EBDZ_CONFIG'].copy()
    if default_config.get('password'):
        default_config['password_decrypted'] = decrypt(default_config.get('password'))
    return default_config


def is_ebdz_configured():
    """"make sure that if komga or ebdz is not configured they dont show up in the
    table or the settings with matching" - point d'entrée unique pour cette question.
    Contrairement à Komga (bascule "enabled" dédiée), EBDZ n'a pas d'interrupteur:
    "configuré" veut dire identifiants renseignés, exactement le même test que /scrape
    plus bas ("Identifiants non configurés") - sans ça un scrape/matching n'a de toute
    façon aucune chance d'aboutir."""
    config = load_ebdz_config()
    return bool(config.get('username')) and bool(config.get('password'))


def save_ebdz_config(config):
    """Sauvegarde la configuration ebdz"""
    config_file = current_app.config['EBDZ_CONFIG_FILE']
    
    try:
        # Préparer une copie pour la sauvegarde
        config_to_save = config.copy()
        
        # Chiffrer le mot de passe avant la sauvegarde
        if config_to_save.get('password'):
            # Enlever le flag _decrypted temporaire aux fins de sauvegarde
            if 'password_decrypted' in config_to_save:
                # Utiliser le mot de passe déchiffré pour le chiffrer à nouveau
                config_to_save['password'] = encrypt(config_to_save['password_decrypted'])
                del config_to_save['password_decrypted']
            else:
                # Le mot de passe est déjà en clair, le chiffrer
                config_to_save['password'] = encrypt(config_to_save['password'])
        
        with open(config_file, 'w') as f:
            json.dump(config_to_save, f, indent=4)
        os.chmod(config_file, 0o600)
        return True
    except Exception as e:
        print(f"Erreur sauvegarde config : {e}")
        return False


def mark_ebdz_scrape_completed():
    """Persiste l'heure de fin d'un scrape (manuel OU automatique) dans ebdz_config.json -
    "a chaque fois que l'on redemarre le docker le rescanne est deplacé d'un jour": le
    scheduler (voir EBDZScheduler.add_job) n'avait jusqu'ici AUCUNE mémoire du dernier
    scrape réellement effectué - à chaque redémarrage du container, IntervalTrigger
    recalculait "prochain scrape = maintenant + intervalle" à partir de l'instant du
    redémarrage, pas du dernier scrape réel. Un redémarrage fréquent (ou simplement pas
    exactement 24h après le précédent) décale donc le planning un peu plus à chaque fois,
    au lieu de suivre un rythme fixe. Appelée après CHAQUE scrape réussi, manuel ou
    planifié, pour que les deux se recalent sur la même horloge."""
    try:
        config = load_ebdz_config()
        config['last_scrape_at'] = datetime.now().isoformat()
        save_ebdz_config(config)
    except Exception as e:
        print(f"Erreur enregistrement heure de dernier scrape EBDZ: {e}")


@ebdz_bp.route('/config', methods=['GET', 'POST'])
def ebdz_config():
    """Configuration ebdz.net"""
    
    if request.method == 'GET':
        config = load_ebdz_config()
        
        return jsonify({
            'username': config.get('username', ''),
            'password': '****' if config.get('password') else '',
            'forums': config.get('forums', [])
        })
    
    else:  # POST
        try:
            data = request.get_json(silent=True) or {}
            config = load_ebdz_config()
            
            config['username'] = data.get('username', '').strip()
            
            # Ne met à jour le mot de passe que s'il n'est pas masqué
            new_password = data.get('password', '')
            if new_password and new_password != '****':
                config['password_decrypted'] = new_password
            
            # Validation des forums - plus de "max_pages" (voir scraper.py get_thread_links:
            # la pagination s'arrête d'elle-même dès qu'elle retrouve un thread déjà connu
            # et inchangé, un réglage manuel de nombre de pages n'a plus lieu d'être)
            forums = []
            for f in data.get('forums', []):
                fid = f.get('fid')
                if fid is not None:
                    forums.append({
                        'fid': int(fid),
                        'category': f.get('category', '').strip() or f'Forum {fid}',
                    })
            
            config['forums'] = forums
            
            if save_ebdz_config(config):
                return jsonify({'success': True})
            else:
                return jsonify({'success': False, 'error': 'Erreur de sauvegarde'}), 500
        
        except Exception as e:
            return jsonify({'success': False, 'error': 'Erreur interne'}), 500


@ebdz_bp.route('/scrape', methods=['POST'])
def scrape():
    """Lance le scraper ebdz.net"""
    global _manual_scrape_state

    if _manual_scrape_state['running']:
        return jsonify({'success': False, 'error': 'Un scraping est déjà en cours', 'already_running': True}), 409

    try:
        config = load_ebdz_config()
        username = config.get('username', '')
        password = config.get('password_decrypted', '')  # Utiliser le mot de passe déchiffré
        all_forums = config.get('forums', [])

        if not username or not password:
            return jsonify({'success': False, 'error': 'Identifiants non configurés'}), 400

        if not all_forums:
            return jsonify({'success': False, 'error': 'Aucun forum configuré'}), 400

        # Filtrer par les fid envoyés depuis le front
        data = request.get_json(silent=True) or {}
        requested_fids = data.get('fids', [])

        if requested_fids:
            forums = [f for f in all_forums if f.get('fid') in requested_fids]
            if not forums:
                return jsonify({'success': False, 'error': 'Aucun forum correspondant'}), 400
        else:
            forums = all_forums

        # Import dynamique du scraper
        from .scraper import MyBBScraper

        total_links = 0
        forums_scraped = 0

        # État consulté par GET /scrape/status (voir _manual_scrape_state plus haut) - le
        # scrape continue de tourner même si le client qui l'a déclenché a changé de page
        # ou fermé son onglet, donc ce statut doit être vrai côté serveur, pas déduit d'un
        # état JS local qui disparaît avec la navigation.
        _manual_scrape_state.update({'running': True, 'forums_total': len(forums), 'forums_done': 0})
        # Une seule connexion pour le comptage post-scrape de tous les forums, plutôt
        # qu'une ouverture/fermeture par forum - le scraping lui-même (I/O réseau) domine
        # largement le temps total, mais autant ne pas réouvrir une connexion SQLite à
        # chaque itération pour une simple requête COUNT.
        count_conn = sqlite3.connect(current_app.config['DB_FILE'])
        try:
            for forum_cfg in forums:
                fid = forum_cfg['fid']
                category = forum_cfg['category']

                forum_url = f"https://ebdz.net/forum/forumdisplay.php?fid={fid}"

                print(f"\n� Scraping forum fid={fid} catégorie='{category}'...")

                scraper = MyBBScraper(
                    base_url=forum_url,
                    db_file=current_app.config['DB_FILE'],
                    username=username,
                    password=password,
                    forum_category=category
                )

                scraper.run()
                forums_scraped += 1
                _manual_scrape_state['forums_done'] = forums_scraped

                # Compter les liens
                cursor = count_conn.cursor()
                cursor.execute('SELECT COUNT(*) FROM ed2k_links WHERE forum_category = ?', (category,))
                total_links += cursor.fetchone()[0]
        finally:
            count_conn.close()
            _manual_scrape_state['running'] = False

        mark_ebdz_scrape_completed()

        return jsonify({
            'success': True,
            'forums_scraped': forums_scraped,
            'total_links': total_links
        })

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': 'Erreur interne'}), 500


@ebdz_bp.route('/scrape/status', methods=['GET'])
def scrape_status():
    """Statut du scraping manuel en cours (voir _manual_scrape_state) - consulté par
    polling depuis n'importe quelle page (pollEbdzScrapeStatus dans nav.js), pour retrouver
    l'état "scraping en cours" même après un changement de page ou une réouverture."""
    return jsonify({'success': True, **_manual_scrape_state})


@ebdz_bp.route('/auto-scrape/config', methods=['GET', 'POST'])
def auto_scrape_config():
    """Configuration du scraping automatique EBDZ"""
    
    if request.method == 'GET':
        config = load_ebdz_config()
        return jsonify({
            'auto_scrape_enabled': config.get('auto_scrape_enabled', False),
            'auto_scrape_interval': config.get('auto_scrape_interval', 60),
            'auto_scrape_interval_unit': config.get('auto_scrape_interval_unit', 'minutes')
        })
    
    else:  # POST
        try:
            data = request.get_json(silent=True) or {}
            config = load_ebdz_config()
            
            # Mettre à jour la configuration
            enabled = data.get('auto_scrape_enabled', False)
            interval = int(data.get('auto_scrape_interval', 60))
            interval_unit = data.get('auto_scrape_interval_unit', 'minutes')
            
            if interval < 1:
                return jsonify({'success': False, 'error': 'L\'intervalle doit être >= 1'}), 400
            
            if interval_unit not in ['minutes', 'hours', 'days']:
                return jsonify({'success': False, 'error': 'Unité de temps invalide'}), 400
            
            config['auto_scrape_enabled'] = enabled
            config['auto_scrape_interval'] = interval
            config['auto_scrape_interval_unit'] = interval_unit
            
            if save_ebdz_config(config):
                # Gérer le scheduler
                if enabled:
                    from .scheduler import ebdz_scheduler
                    ebdz_scheduler.add_job(interval, interval_unit)
                else:
                    from .scheduler import ebdz_scheduler
                    ebdz_scheduler.remove_job()
                
                return jsonify({'success': True})
            else:
                return jsonify({'success': False, 'error': 'Erreur de sauvegarde'}), 500
        
        except Exception as e:
            return jsonify({'success': False, 'error': 'Erreur interne'}), 500


@functools.lru_cache(maxsize=50000)
def _cached_title_match_key(title):
    """Clé de rapprochement d'un titre (normalisation, article final...). Fonction pure: mémorisée, car les
    mêmes titres de la bibliothèque et des sujets étaient renormalisés plusieurs fois à chaque ouverture
    de Nouveautés (2 500 appels, ~0,14 s)."""
    from blueprints.search.routes import normalize_search_text, ebdz_core_title
    from blueprints.library.scanner import LibraryScanner
    return normalize_search_text(LibraryScanner.unscramble_trailing_article(ebdz_core_title(title)))


def _build_nouveautes_title_match_index(series_rows, title_match_key):
    """Indexe les séries locales par clé de titre, sans jamais choisir entre deux
    candidates. Les nouveautés peuvent alors ouvrir une fiche et son lien Bédéthèque
    lorsque le titre correspond de façon certaine, même si le sujet EBDZ précis n'a pas
    encore été attaché à la série. Aucun champ de la base n'est modifié ici. Même règle
    d'identification que RSS, Telegram et l'import automatique (series_title_match).
    """
    from series_title_match import index_series_by_title
    candidates = index_series_by_title(series_rows, lambda row: row[3], title_match_key)
    return {
        key: (matches[0][0], matches[0][2], matches[0][3])
        if len({match[0] for match in matches}) == 1 else None
        for key, matches in candidates.items()
    }


@ebdz_bp.route('/latest', methods=['GET'])
def latest_scrape():
    """Retourne l'historique des scrapes (fichiers ajoutés à chaque session), la plus
    récente en premier, borné aux `days` derniers jours (défaut 15 - "limite à 15 jours")
    plutôt que l'historique complet à chaque chargement (table `ed2k_links` non purgée,
    62k+ lignes et en croissance continue). `?days=N` élargit la fenêtre ("je peux charger
    plus s'il le faut", voir loadLatestEbdz côté JS qui rappelle avec un N plus grand).
    has_more indique s'il existe des données plus anciennes que la fenêtre actuelle.
    Chaque session est en plus bornée à MAX_LINKS_PER_SESSION liens pour éviter un
    payload énorme si un scrape isolé (import initial du catalogue) en contient des
    dizaines de milliers."""
    MAX_LINKS_PER_SESSION = 150
    try:
        days = request.args.get('days', 15, type=int)
        if not days or days <= 0:
            days = 15
        # utcnow(), pas now(): comparé plus bas à ed2k_links.date_scraped, un
        # CURRENT_TIMESTAMP SQLite - toujours UTC quel que soit le fuseau du conteneur
        # (voir TZ=Europe/Paris, docker-compose.yml). now() aurait décalé cette fenêtre
        # "N derniers jours" de 1-2h par rapport aux dates réellement en base.
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime('%Y-%m-%d %H:%M:%S')
        older_than_days = request.args.get('older_than_days', type=int)
        upper_cutoff = (
            (datetime.now(timezone.utc) - timedelta(days=older_than_days)).strftime('%Y-%m-%d %H:%M:%S')
            if older_than_days is not None else None
        )
        limit = request.args.get('limit', type=int)

        db_file = current_app.config['DB_FILE']
        conn = sqlite3.connect(db_file, timeout=30.0)
        # sqlite3.Row + accès par nom de colonne plutôt qu'un tuple-unpack positionnel
        # row[0]..row[16] loin de son SELECT (17 colonnes) - une colonne insérée ailleurs
        # qu'en toute fin de la liste décalerait silencieusement tous les champs suivants,
        # même raisonnement que get_pending_downloads (downloader.py).
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='ed2k_links'")
        if cursor.fetchone() is None:
            conn.close()
            return jsonify({'success': True, 'sessions': [], 'has_more': False})

        # Titres locaux normalisés, pour signaler dans les résultats les threads qui
        # correspondent à une série déjà présente dans une bibliothèque (voir already_in_library)
        # ou à une série sous surveillance active (voir already_monitored, missing_volume_monitor).
        # La table series vit dans la base bibliothèque (DATABASE), pas dans celle du
        # scraper EBDZ (DB_FILE) sur laquelle `conn` est ouverte ci-dessus: connexion séparée
        from blueprints.search.routes import normalize_search_text, ebdz_core_title
        from blueprints.library.scanner import LibraryScanner
        # "dans nouveautés telegram et ebdz non pas le meme format. pas les memes infos
        # sur les volumes dans les 2" - même helper que Telegram (voir plus bas et
        # blueprints/telegram_channels/routes.py) pour un libellé "Tome N"/"Intégrale N"/
        # "HS N"/"Épisode N" cohérent, au lieu du seul numéro brut de tome (`volume`
        # ci-dessous), qui restait "—" pour une intégrale/HS/épisode alors que le scraper
        # avait bien identifié son propre numéro (is_integral/integral_number/etc., déjà
        # utilisés ici pour already_owned mais jamais renvoyés au frontend).
        from blueprints.missing_monitor.searcher import MissingVolumeSearcher

        _title_match_key = _cached_title_match_key

        library_conn = sqlite3.connect(current_app.config['DATABASE'], timeout=30.0)
        library_cursor = library_conn.cursor()
        from series_title_match import title_keys
        library_cursor.execute("SELECT title FROM series")
        local_titles = set().union(*(title_keys(row[0], _title_match_key) for row in library_cursor.fetchall() if row[0]))
        library_cursor.execute('''
            SELECT s.title FROM series s
            JOIN missing_volume_monitor mm ON mm.series_id = s.id
            WHERE mm.enabled = 1
        ''')
        monitored_titles = set().union(*(title_keys(row[0], _title_match_key) for row in library_cursor.fetchall() if row[0]))
        library_cursor.execute("SELECT id, ebdz_thread_id, bedetheque_url, title FROM series")
        all_series_rows = library_cursor.fetchall()
        # Le matching de Nouveautés (le même que reprend la surveillance) : series_identity.
        from series_identity import NouveautesMatcher
        nouveautes_matcher = NouveautesMatcher(library_cursor)
        series_info_by_id = {row[0]: (row[0], row[2], row[3]) for row in all_series_rows}
        thread_to_series_ids = {}
        for series_id, thread_id, bedetheque_url, series_title in all_series_rows:
            if thread_id is None:
                continue
            thread_to_series_ids.setdefault(str(thread_id), []).append(series_id)
        matched_thread_ids = set(thread_to_series_ids.keys())

        # "compares les volumes existants avec ceux nouveau et si ceux de nouveautés sont
        # manquants ou non de la série" - une fois un thread identifié (déjà_matched_thread
        # ci-dessus), comparer en plus CHAQUE fichier du thread aux tomes/intégrales/HS/
        # épisodes déjà possédés (voir get_owned_volume_signatures), pas seulement dire que
        # la série existe. Un thread_id partagé par plusieurs séries (ex: "Avant + L'Incal
        # + Final") fusionne les signatures possédées des séries concernées (union) plutôt
        # que de n'en retenir qu'une arbitrairement.
        from blueprints.library.routes import get_owned_volume_signatures, volume_possession_status
        all_matched_series_ids = [sid for ids in thread_to_series_ids.values() for sid in ids]
        owned_by_series = get_owned_volume_signatures(all_matched_series_ids, conn=library_conn)
        owned_by_thread = {}
        for tid, series_ids in thread_to_series_ids.items():
            merged = {'volumes': set(), 'integrals': set(), 'hs': set(), 'episodes': set()}
            for sid in series_ids:
                for key, values in owned_by_series[sid].items():
                    if isinstance(values, bool):
                        merged[key] = merged.get(key, False) or values
                    else:
                        merged[key] = merged.get(key, set()) | values
            owned_by_thread[tid] = merged
        library_conn.close()

        # is_new_thread a besoin de la date de première apparition de CHAQUE thread sur
        # tout l'historique, pas seulement dans la fenêtre `days` - sinon un sujet déjà vu
        # avant cette fenêtre mais qui reçoit un nouveau tome dedans serait à tort compté
        # "nouveau". Agrégation SQL (MIN groupé, utilise l'index sur thread_id) plutôt
        # qu'un passage Python sur toutes les lignes.
        cursor.execute('SELECT thread_id, MIN(date_scraped) FROM ed2k_links GROUP BY thread_id')
        first_seen_at = dict(cursor.fetchall())

        cursor.execute('SELECT EXISTS(SELECT 1 FROM ed2k_links WHERE date_scraped < ?)', (cutoff,))
        has_more = bool(cursor.fetchone()[0])

        # limit (voir plus haut) porte sur les LIENS bruts, pas les sujets/articles déjà
        # groupés plus bas - une approximation suffisante pour un premier rendu rapide,
        # remplacé par le second appel sans limite qui suit en arrière-plan côté frontend.
        limit_sql = ' LIMIT ?' if limit else ''
        cursor.execute('''
            SELECT thread_id, thread_title, thread_url, forum_category, cover_image,
                   link, filename, filesize, volume, description, date_scraped,
                   is_integral, integral_number, is_hs, hs_number, is_episode, episode_number
            FROM ed2k_links
            WHERE date_scraped >= ?
        ''' + (' AND date_scraped < ?' if upper_cutoff else '') + __import__('blueprints.ebdz.removed', fromlist=['active_and']).active_and(cursor) + '''
            ORDER BY date_scraped DESC
        ''' + limit_sql, tuple(
            [cutoff] + ([upper_cutoff] if upper_cutoff else []) + ([limit] if limit else [])
        ))
        rows = cursor.fetchall()
        conn.close()

        if not rows:
            return jsonify({'success': True, 'sessions': [], 'has_more': has_more})

        # Découpe l'ensemble des liens en sessions de scrape successives :
        # tant que l'écart entre deux dates de scrape consécutives reste
        # inférieur à SCRAPE_SESSION_GAP, elles appartiennent à la même session
        sessions_rows = []
        current_session = []
        previous_ts = None
        for row in rows:
            try:
                # fromisoformat plutôt que strptime: même résultat pour ce format
                # ('YYYY-MM-DD HH:MM:SS', sortie de CURRENT_TIMESTAMP), mêmes exceptions
                # (ValueError/TypeError) donc même comportement sur une valeur corrompue,
                # mais ~35x plus rapide en pratique sur cette table (mesuré : 0.5s vs
                # 0.014s pour 62k lignes) - strptime réinterprète la chaîne de format à
                # chaque appel, fromisoformat est un parseur C dédié. Cette boucle tourne
                # sur l'historique complet à chaque chargement de /ebdz-nouveautes.
                ts = datetime.fromisoformat(row['date_scraped'])
            except (ValueError, TypeError):
                continue
            if previous_ts is not None and (previous_ts - ts) > SCRAPE_SESSION_GAP:
                sessions_rows.append(current_session)
                current_session = []
            current_session.append(row)
            previous_ts = ts
        if current_session:
            sessions_rows.append(current_session)

        sessions = []
        for session_rows in sessions_rows:
            grouped = {}
            order = []
            for row in session_rows[:MAX_LINKS_PER_SESSION]:
                thread_id = row['thread_id']
                ts = row['date_scraped']
                if thread_id not in grouped:
                    # _title_match_key (voir plus haut): même fonction que celle qui a
                    # construit local_titles/monitored_titles, appliquée ici au
                    # thread_title EBDZ - sans elle, un thread comme "Grand vide, Le
                    # [Murawiec]" ne matchait jamais la série locale "Le grand vide
                    # (Murawiec)" (article en fin + suffixe différent des deux côtés).
                    normalized_core_title = _title_match_key(row['thread_title'] or '')
                    # Le lien explicite de sujet EBDZ est prioritaire. Sans ce lien, un
                    # titre local unique (Carthago [auteurs] -> Carthago) est suffisamment
                    # sûr pour exposer les actions UI, mais n'écrit jamais ebdz_thread_id:
                    # l'utilisateur peut corriger le match depuis la fiche si nécessaire.
                    identified, _how = nouveautes_matcher.series_for('ebdz', row)
                    matched_series_id, matched_bedetheque_url, matched_series_title = series_info_by_id.get(
                        identified, (None, None, None))
                    grouped[thread_id] = {
                        'thread_id': thread_id,
                        'title': row['thread_title'],
                        'url': row['thread_url'],
                        'category': row['forum_category'],
                        'cover_image': row['cover_image'],
                        'description': row['description'],
                        'already_in_library': normalized_core_title in local_titles,
                        'already_monitored': normalized_core_title in monitored_titles,
                        'already_matched_thread': str(thread_id) in matched_thread_ids,
                        'matched_series_id': matched_series_id,
                        'matched_bedetheque_url': matched_bedetheque_url,
                        # "sur nouveautés met en tooltip le nom de la serie sur la petit
                        # validation" - voir checkTooltip, ebdz-latest.js
                        'matched_series_title': matched_series_title,
                        'links': [],
                        '_min_ts': ts,
                    }
                    order.append(thread_id)
                elif ts < grouped[thread_id]['_min_ts']:
                    grouped[thread_id]['_min_ts'] = ts
                # already_owned: True/False/None (voir volume_possession_status) - None
                # (thread non matché, ou fichier sans numéro identifiable) reste distinct
                # de False (numéro identifié, mais absent de la série - manquant) pour ne
                # pas afficher "manquant" à tort là où on ne peut simplement rien affirmer.
                owned = owned_by_thread.get(str(thread_id))
                already_owned = (
                    volume_possession_status(
                        owned, volume=row['volume'], is_integral=bool(row['is_integral']),
                        integral_number=row['integral_number'], is_hs=bool(row['is_hs']),
                        hs_number=row['hs_number'], is_episode=bool(row['is_episode']),
                        episode_number=row['episode_number'], filename=row['filename']
                    ) if owned is not None else None
                )
                grouped[thread_id]['links'].append({
                    'link': row['link'],
                    'filename': row['filename'],
                    'filesize': row['filesize'],
                    'volume': row['volume'],
                    'parsed_volume': MissingVolumeSearcher._parsed_volume_label(row['filename']),
                    'already_owned': already_owned
                })

            # is_new_thread: le tout premier lien jamais scrapé pour ce sujet tombe dans
            # CETTE session - un sujet dont on a déjà vu un tome lors d'une session
            # précédente n'est "que" une mise à jour (nouveau tome), pas un nouveau sujet.
            # missing_links_count: nombre de fichiers de CETTE session identifiés comme
            # manquants (already_owned is False) - résumé au niveau du thread pour ne pas
            # avoir à déplier chaque sujet pour savoir s'il y a quelque chose à récupérer
            # ("compares les volumes existants avec ceux nouveau et si ceux de nouveautés
            # sont manquants ou non de la série").
            for tid in order:
                grouped[tid]['is_new_thread'] = (grouped[tid].pop('_min_ts') == first_seen_at.get(tid))
                grouped[tid]['missing_links_count'] = sum(1 for l in grouped[tid]['links'] if l['already_owned'] is False)

            sessions.append({
                'scraped_at': session_rows[0][10],
                'total_new_links': len(session_rows),
                'total_new_threads': len({r[0] for r in session_rows}),
                'truncated': len(session_rows) > MAX_LINKS_PER_SESSION,
                'results': [grouped[tid] for tid in order]
            })

        # Sujet non rattaché à une série locale: fiche Bédéthèque du catalogue pour
        # Détails, comme une ligne RSS.
        from series_identity import load_nouveautes_name_overrides, get_nouveautes_name_override
        name_overrides = load_nouveautes_name_overrides()
        for session in sessions:
            for thread in session['results']:
                if thread.get('matched_series_id'):
                    continue
                name_ov = get_nouveautes_name_override('ebdz', thread, name_overrides)
                if name_ov:
                    thread['bedetheque_title'] = name_ov.get('title')
                    if name_ov.get('bedetheque_url'):
                        thread['bedetheque_url'] = name_ov.get('bedetheque_url')
                    continue
                if thread.get('matched_bedetheque_url'):
                    continue
                catalog = bedetheque_catalog_match(thread.get('title'))
                if catalog:
                    thread['bedetheque_title'] = catalog.get('title')
                    thread['bedetheque_url'] = catalog.get('url')

        from blueprints.ebdz.exclusions import load_normalized_exclusions, is_entry_excluded
        _excl = load_normalized_exclusions(current_app.config.get('DATABASE'))
        if _excl:
            for session in sessions:
                session['results'] = [t for t in session['results'] if not is_entry_excluded(t, _excl)]
            sessions = [s for s in sessions if s['results']]

        from blueprints.bedetheque.origins import known_origins_for
        return jsonify({
            'success': True,
            'total_sessions': len(sessions),
            'sessions': sessions,
            'has_more': has_more,
            'origins': known_origins_for(current_app.config.get('DATABASE'), sessions),
        })

    except Exception as e:
        return jsonify({'success': False, 'error': 'Erreur interne'}), 500


def _parse_since_utc(since):
    """`since` (ISO du navigateur, ex. 2026-11-28T10:00:00.000Z) en datetime UTC, ou None."""
    try:
        value = datetime.fromisoformat(str(since).strip().replace('Z', '+00:00'))
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _rss_linked_new_count(since_utc):
    """Releases RSS (flux activés) parues après `since_utc` et rattachées à une série de la
    bibliothèque par l'annotation de Nouveautés. Les autres (journaux, .nfo, séries absentes)
    ne comptent pas : les flux en remontent des centaines par jour. Une release pas encore
    annotée compte dès que son annotation est faite."""
    cache_path = _rss_persistent_cache_path()
    if not os.path.exists(_rss_db_path(cache_path)):
        return 0
    feed_keys = [feed_cache_key(feed) for feed in _prepared_rss_feeds()]
    if not feed_keys:
        return 0
    # Préfiltre SQL large (la veille, dates ISO avec décalage), comparaison exacte ensuite.
    floor = (since_utc - timedelta(days=1)).strftime('%Y-%m-%d')
    conn = _rss_db_connect(cache_path)
    try:
        rows = conn.execute(
            'SELECT entry_key, date, annotated_json FROM rss_entries WHERE annotated_json IS NOT NULL '
            'AND date >= ? AND feed_key IN (%s)' % ','.join('?' * len(feed_keys)),
            (floor, *feed_keys)).fetchall()
    finally:
        conn.close()
    linked = set()
    for entry_key, date, annotated_json in rows:
        if entry_key in linked:
            continue
        published = _parse_since_utc(date)
        if published is None or published <= since_utc:
            continue
        try:
            if json.loads(annotated_json).get('series_id'):
                linked.add(entry_key)
        except (ValueError, AttributeError):
            continue
    return len(linked)


@ebdz_bp.route('/nouveautes/new-count', methods=['GET'])
def nouveautes_new_count():
    """Nombre de nouveautés apparues depuis `?since=<ISO datetime>` (dernière visite de la page
    Nouveautés, gardée par le navigateur) : badge du lien « Nouveautés » de la sidebar (voir
    initNouveautesBadge, nav.js). Compte les sujets EBDZ ayant reçu un lien, les fichiers
    Telegram et les releases RSS liées à une série de la bibliothèque. Approximatif par rapport
    aux lignes groupées de la page, qui reste la source de vérité pour le détail."""
    try:
        since_utc = _parse_since_utc(request.args.get('since', ''))
        if since_utc is None:
            return jsonify({'success': True, 'count': 0})
        # date_scraped (EBDZ) et message_date (Telegram) sont en UTC, au format
        # « AAAA-MM-JJ HH:MM:SS » : comparer au même format, pas à l'ISO « …T…Z » du
        # navigateur (l'espace passe avant le « T », un album du jour même n'était jamais compté).
        since_sql = since_utc.strftime('%Y-%m-%d %H:%M:%S')

        db_file = current_app.config['DB_FILE']
        conn = sqlite3.connect(db_file, timeout=30.0)
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='ed2k_links'")
        ebdz_count = 0
        from blueprints.ebdz.exclusions import load_normalized_exclusions, is_text_excluded
        _nc_excl = load_normalized_exclusions(current_app.config.get('DATABASE'))
        if cursor.fetchone():
            if _nc_excl:
                cursor.execute('SELECT DISTINCT thread_id, thread_title FROM ed2k_links WHERE date_scraped > ?', (since_sql,))
                ebdz_count = sum(1 for _tid, _title in cursor.fetchall() if not is_text_excluded(_title, _nc_excl))
            else:
                cursor.execute('SELECT COUNT(DISTINCT thread_id) FROM ed2k_links WHERE date_scraped > ?', (since_sql,))
                ebdz_count = cursor.fetchone()[0] or 0
        conn.close()

        telegram_count = 0
        try:
            from blueprints.telegram_channels.scraper import _connect_db
            tg_conn = _connect_db()
            tg_cursor = tg_conn.cursor()
            tg_cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='telegram_files'")
            if tg_cursor.fetchone():
                if _nc_excl:
                    tg_cursor.execute('SELECT filename, channel_title FROM telegram_files WHERE message_date > ?', (since_sql,))
                    telegram_count = sum(1 for _fn, _ch in tg_cursor.fetchall() if not is_text_excluded(f'{_fn or ""} {_ch or ""}', _nc_excl))
                else:
                    tg_cursor.execute('SELECT COUNT(*) FROM telegram_files WHERE message_date > ?', (since_sql,))
                    telegram_count = tg_cursor.fetchone()[0] or 0
            tg_conn.close()
        except Exception:
            pass

        rss_count = 0
        try:
            rss_count = _rss_linked_new_count(since_utc)
        except Exception as exc:
            logging.getLogger(__name__).warning('Badge Nouveautés, RSS ignoré : %s', exc)

        return jsonify({'success': True, 'count': ebdz_count + telegram_count + rss_count})
    except Exception as e:
        return jsonify({'success': False, 'error': 'Erreur interne'}), 500


@ebdz_bp.route('/auto-scrape/status', methods=['GET'])
def auto_scrape_status():
    """Récupérer le statut du scraping automatique"""
    try:
        from .scheduler import ebdz_scheduler
        
        is_running = False
        next_run = None
        
        if ebdz_scheduler.scheduler and ebdz_scheduler.scheduler.running:
            is_running = True
            job = ebdz_scheduler.scheduler.get_job(ebdz_scheduler.job_id)
            if job:
                next_run = job.next_run_time.isoformat() if job.next_run_time else None
        
        return jsonify({
            'success': True,
            'is_running': is_running,
            'next_run': next_run
        })
    except Exception as e:
        return jsonify({'success': False, 'error': 'Erreur interne'}), 500

def _rss_library_fingerprint():
    """Empreinte de l'état de la bibliothèque dont dépendent les annotations RSS
    (série reconnue, tome possédé, téléchargement actif). Une annotation persistée avec une
    autre empreinte est périmée et recalculée - sinon une release annotée avant l'ajout de
    sa série (ou l'import de son tome) restait « absente » indéfiniment."""
    conn = sqlite3.connect(current_app.config['DATABASE'], timeout=30.0)
    try:
        series = conn.execute('SELECT COUNT(*), COALESCE(MAX(id), 0) FROM series').fetchone()
        owned = conn.execute("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM volumes WHERE filepath IS NOT NULL AND filepath != ''").fetchone()
        active = conn.execute('SELECT COUNT(*), COALESCE(MAX(id), 0), COALESCE(SUM(LENGTH(status)), 0) FROM active_downloads').fetchone()
        return '|'.join(str(v) for v in (*series, *owned, *active))
    finally:
        conn.close()


_CATALOG_MATCH_CACHE = {}


def bedetheque_catalog_match(title):
    """Série du catalogue Bédéthèque local (index de recherche) qui correspond sans
    ambiguïté au titre d'une release, ou None. Même règle pour les lignes RSS, EBDZ et
    Telegram de Nouveautés: elle ne sert qu'à afficher la fiche Bédéthèque dans Détails,
    jamais à rattacher la release à une série locale. Résultats de l'index mis en cache
    par requête (cache partagé entre les sources)."""
    from blueprints.library.scanner import LibraryScanner
    from blueprints.bedetheque.catalog_index import search_catalog_index
    from blueprints.bedetheque.scraper import BedethequeScraper, matching_query_variants

    parsed = LibraryScanner.parse_filename(str(title or '')).get('title') or str(title or '')
    for query in matching_query_variants(parsed):
        if query in _CATALOG_MATCH_CACHE:
            candidates = _CATALOG_MATCH_CACHE[query]
        else:
            candidates = search_catalog_index(query, limit=30) or []
            _CATALOG_MATCH_CACHE[query] = candidates
        confident = [
            candidate for candidate in candidates
            if BedethequeScraper._is_confident_series_match(
                query, candidate['title'], BedethequeScraper._match_score(query, candidate['title']))
        ]
        if confident:
            return max(confident, key=lambda candidate: BedethequeScraper._match_score(query, candidate['title']))
    return None


def _annotate_rss_entries(events):
    """Ajoute aux entrées RSS les mêmes repères locaux que Nouveautés EBDZ/Telegram.

    Le RSS ne fournit pas d'identité de série persistée : on utilise uniquement une
    correspondance de titre locale non ambiguë, sans créer ni modifier de série. Le statut
    downloaded vient de l'historique des téléchargements réussis (source_link de la page
    RSS ou titre normalisé) et des téléchargements encore actifs.
    """
    from blueprints.search.routes import normalize_search_text, ebdz_core_title
    from blueprints.library.scanner import LibraryScanner
    from blueprints.bedetheque.catalog_index import search_catalog_index
    from blueprints.bedetheque.scraper import BedethequeScraper, matching_query_variants

    def query_variants(title):
        parsed = LibraryScanner.parse_filename(str(title or '')).get('title') or str(title or '')
        return matching_query_variants(parsed)

    def keys(title):
        raw = str(title or '').strip()
        parsed = LibraryScanner.parse_filename(raw).get('title') or raw
        variants = [raw, parsed]
        words = parsed.split()
        for suffix_count in range(1, len(words)):
            variants.append(' '.join(words[:-suffix_count]))
        return {
            normalize_search_text(LibraryScanner.unscramble_trailing_article(ebdz_core_title(value)))
            for value in variants if value
        }

    conn = sqlite3.connect(current_app.config['DATABASE'], timeout=30.0)
    rows = conn.execute('SELECT id, title, bedetheque_url FROM series').fetchall()
    monitored = {row[0] for row in conn.execute(
        'SELECT series_id FROM missing_volume_monitor WHERE enabled = 1'
    ).fetchall()}
    successful = conn.execute(
        'SELECT title, source_link FROM missing_volume_downloads WHERE success = 1'
    ).fetchall()
    active = conn.execute(
        "SELECT title, series_id, volume_number, is_integral, integral_number, is_hs, hs_number, is_episode, episode_number FROM active_downloads WHERE status NOT IN ('failed', 'cancelled')"
    ).fetchall()
    series_meta = {
        int(series_id): {'is_oneshot': bool(is_oneshot), 'title': title,
                         'total': max(int(total or 0), int(bedetheque_total or 0)) or None}
        for series_id, is_oneshot, total, bedetheque_total, title in conn.execute(
            'SELECT id, is_oneshot, total_volumes, bedetheque_total_volumes, title FROM series').fetchall()
    }
    # Séries dont le catalogue (Bédéthèque, placeholders compris) contient une intégrale.
    series_with_integrals = {
        int(row[0]) for row in conn.execute(
            'SELECT DISTINCT series_id FROM volumes WHERE COALESCE(is_integral, 0) = 1').fetchall()
    }
    owned_volume_rows = conn.execute(
        'SELECT series_id, volume_number, is_integral, integral_number, is_hs, hs_number, is_episode, episode_number '
        "FROM volumes WHERE filepath IS NOT NULL AND filepath != ''"
    ).fetchall()
    # Séries dont tous les tomes réguliers du catalogue (hors intégrales, HS, spéciaux)
    # sont possédés: une intégrale n'y apporte aucun album manquant.
    complete_regular_series = {
        int(row[0]) for row in conn.execute('''
            SELECT series_id FROM volumes
            WHERE COALESCE(is_integral, 0) = 0 AND COALESCE(is_hs, 0) = 0 AND COALESCE(is_special, 0) = 0
            GROUP BY series_id
            HAVING SUM(CASE WHEN filepath IS NULL OR filepath = '' THEN 1 ELSE 0 END) = 0
        ''').fetchall()
    }
    # Le matching de Nouveautés (le même que reprend la surveillance) : series_identity.
    from series_identity import NouveautesMatcher
    nouveautes_matcher = NouveautesMatcher(conn.cursor())
    conn.close()


    # Le statut de téléchargement ne doit jamais reposer sur une variante de titre
    # raccourcie (par exemple "le"), sinon toute release commençant par cet article
    # devient un faux positif. L'historique est donc comparé uniquement au nom exact de
    # la release (avec sa forme parsée complète), puis au volume réellement possédé de
    # la série locale déjà matchée.
    def exact_keys(title):
        # Le titre de série seul ne suffit pas à identifier une release: « Chroniques
        # Diplomatiques T03 » passait pour « déjà téléchargé » parce que le T01 de la même
        # série l'avait été. Le titre lu est donc toujours accompagné du tome.
        raw = str(title or '').strip()
        info = LibraryScanner.parse_filename(raw)
        parsed = info.get('title') or raw
        identity = '|'.join(str(info.get(key)) for key in (
            'volume', 'is_integral', 'integral_number', 'is_hs', 'hs_number', 'is_episode', 'episode_number'))
        keys = {normalize_search_text(LibraryScanner.unscramble_trailing_article(raw))} if raw else set()
        if parsed:
            keys.add(normalize_search_text(LibraryScanner.unscramble_trailing_article(parsed)) + '|' + identity)
        return keys

    downloaded_links = {link for _title, link in successful if link}
    downloaded_titles = set().union(*(exact_keys(title) for title, _link in successful)) if successful else set()
    active_records = list(active)
    # Clés exactes des téléchargements actifs calculées UNE fois (parse_filename est coûteux):
    # les recalculer pour chaque release RSS donnait ~100 000 appels par affichage.
    active_exact_keys = [exact_keys(row[0]) for row in active_records]

    def volume_signature(parsed):
        if parsed.get('is_integral'):
            return ('integral', parsed.get('integral_number'))
        if parsed.get('is_hs'):
            return ('hs', parsed.get('hs_number'))
        if parsed.get('is_episode'):
            return ('episode', parsed.get('episode_number'))
        if parsed.get('volume') is not None:
            return ('volume', parsed.get('volume'))
        return None

    owned_by_series = {}
    for row in owned_volume_rows:
        series_id, volume_number, is_integral, integral_number, is_hs, hs_number, is_episode, episode_number = row
        signatures = owned_by_series.setdefault(int(series_id), set())
        if is_integral:
            signatures.add(('integral', integral_number))
        elif is_hs:
            signatures.add(('hs', hs_number))
        elif is_episode:
            signatures.add(('episode', episode_number))
        elif volume_number is not None:
            signatures.add(('volume', volume_number))
        elif series_meta.get(int(series_id), {}).get('is_oneshot'):
            signatures.add(('oneshot', None))

    def event_volume_signature(event, series_id):
        if series_id is None:
            return None
        title = str(event.get('title') or '')
        parsed = LibraryScanner.parse_filename(title)
        signature = volume_signature(parsed)
        if signature is None or signature == ('integral', None):
            # Pack « Europa (T01-T03) », « [T01.T31] », « T1 à T5 » (lu comme intégrale sans
            # numéro): possédé si tous ses tomes le sont.
            tome_range = LibraryScanner._parse_integral_tome_range(title)
            if tome_range:
                return ('range', tome_range)
        if signature is None:
            from blueprints.library.routes import bare_volume_after_title
            bare = bare_volume_after_title(title, [series_meta.get(int(series_id), {}).get('title')])
            if bare is not None:
                return ('volume', bare)
        if signature is None and series_meta.get(int(series_id), {}).get('is_oneshot'):
            return ('oneshot', None)
        return signature

    def is_active_volume_download(event, series_id):
        signature = event_volume_signature(event, series_id)
        if signature is None:
            return False
        for row in active_records:
            _title, active_series_id, volume_number, is_integral, integral_number, is_hs, hs_number, is_episode, episode_number = row
            if active_series_id is None or int(active_series_id) != int(series_id):
                continue
            active_signature = (
                ('integral', integral_number) if is_integral else
                ('hs', hs_number) if is_hs else
                ('episode', episode_number) if is_episode else
                ('volume', volume_number) if volume_number is not None else
                ('oneshot', None) if series_meta.get(int(series_id), {}).get('is_oneshot') else None
            )
            if active_signature == signature:
                return True
        return False

    series_by_id = {int(series_id): (series_id, title, url) for series_id, title, url in rows}

    catalog_match = bedetheque_catalog_match

    fingerprint = _rss_library_fingerprint()
    annotated = []
    for event in events:
        identified, _how = nouveautes_matcher.series_for('rss', event)
        match = series_by_id.get(int(identified)) if identified is not None else None
        catalog = catalog_match(event.get('title')) if match is None else None
        exact_event_keys = exact_keys(event.get('title'))
        signature = event_volume_signature(event, match[0]) if match else None
        owned_signatures = owned_by_series.get(int(match[0]), set()) if match else set()
        if signature is not None and signature[0] == 'range':
            start, end = signature[1]
            already_owned = all(('volume', number) in owned_signatures for number in range(start, end + 1))
        elif (signature == ('integral', None) and match
              and int(match[0]) not in series_with_integrals
              and series_meta.get(int(match[0]), {}).get('total')):
            # « Intégrale » sans numéro d'une série sans intégrale au catalogue: c'est le
            # regroupement de ses tomes, possédé si la série est complète
            # (« La.Derniere.Ombre…Integrale » = tomes 1 et 2).
            total = series_meta[int(match[0])]['total']
            already_owned = all(('volume', number) in owned_signatures for number in range(1, total + 1))
        elif (signature is not None and signature[0] == 'integral' and match
              and signature not in owned_signatures
              and int(match[0]) in complete_regular_series):
            # Intégrale d'une série dont tous les tomes réguliers sont déjà là (Kenya:
            # T1-T5 possédés, l'« Intégrale » du catalogue ne contient rien de plus).
            total = (series_meta.get(int(match[0])) or {}).get('total')
            regular_owned = sum(1 for kind, _number in owned_signatures if kind in ('volume', 'episode'))
            already_owned = not total or regular_owned >= total
        else:
            already_owned = signature in owned_signatures if signature is not None else None
        downloaded = (
            event.get('link') in downloaded_links
            or bool(exact_event_keys & downloaded_titles)
            or already_owned is True
            or any(
                bool(exact_event_keys & row_keys)
                or (match and match[0] == row[1] and is_active_volume_download(event, match[0]))
                for row, row_keys in zip(active_records, active_exact_keys)
            )
        )
        from series_identity import get_nouveautes_name_override
        name_ov = None if match else get_nouveautes_name_override('rss', event)
        annotated.append({
            **event,
            'already_in_library': match is not None,
            'already_owned': already_owned,
            'already_monitored': bool(match and match[0] in monitored),
            'series_id': match[0] if match else None,
            'series_title': match[1] if match else (name_ov.get('title') if name_ov else (catalog.get('title') if catalog else None)),
            'bedetheque_title': (name_ov.get('title') if name_ov else (catalog.get('title') if catalog else (match[1] if match else None))),
            'bedetheque_url': match[2] if match else ((name_ov.get('bedetheque_url') or None) if name_ov else (catalog.get('url') if catalog else None)),
            'downloaded': downloaded,
            '_rss_annotation_version': RSS_ANNOTATION_VERSION,
            '_library_fingerprint': fingerprint,
        })
    return annotated


_rss_persistent_cache_lock = threading.Lock()
RSS_PERSISTENT_CACHE_TTL_SECONDS = 300
RSS_PERSISTENT_CACHE_MAX_ENTRIES = 500
RSS_ANNOTATION_VERSION = 9


def _rss_persistent_cache_path():
    config_path = current_app.config['RSS_CONFIG_FILE']
    return os.path.join(os.path.dirname(config_path), 'rss_entries_cache.json')


def _rss_db_path(path):
    """Base SQLite du cache RSS, à côté du chemin historique en .json (data/rss_entries_cache.db)."""
    return os.path.splitext(path)[0] + '.db'


def _rss_db_connect(path):
    conn = sqlite3.connect(_rss_db_path(path), timeout=30.0)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('CREATE TABLE IF NOT EXISTS rss_feeds (feed_key TEXT PRIMARY KEY, fetched_at REAL NOT NULL)')
    # Une ligne par release et par flux, dans l'ordre du flux (position); l'annotation calculée
    # (série reconnue, tome possédé, origine...) est rangée sur la même ligne.
    conn.execute('''CREATE TABLE IF NOT EXISTS rss_entries (
        feed_key TEXT NOT NULL, position INTEGER NOT NULL, entry_key TEXT NOT NULL, date TEXT,
        entry_json TEXT NOT NULL, annotated_json TEXT, PRIMARY KEY (feed_key, position))''')
    conn.execute('CREATE INDEX IF NOT EXISTS rss_entries_key ON rss_entries (feed_key, entry_key)')
    return conn


def _read_rss_db(conn):
    cache = {}
    for feed_key, fetched_at in conn.execute('SELECT feed_key, fetched_at FROM rss_feeds'):
        cache[feed_key] = {'fetched_at': fetched_at, 'entries': []}
    annotated = {}
    for feed_key, entry_json, annotated_json in conn.execute(
            'SELECT feed_key, entry_json, annotated_json FROM rss_entries ORDER BY feed_key, position'):
        feed = cache.setdefault(feed_key, {'fetched_at': 0, 'entries': []})
        feed['entries'].append(json.loads(entry_json))
        if annotated_json:
            annotated.setdefault(feed_key, []).append(json.loads(annotated_json))
    for feed_key, items in annotated.items():
        cache[feed_key]['annotated_entries'] = items
    return cache


def _write_rss_feed(conn, feed_key, feed):
    annotated_by_key = {}
    for item in feed.get('annotated_entries') or []:
        if isinstance(item, dict):
            annotated_by_key.setdefault(_rss_entry_key(item), item)
    conn.execute('DELETE FROM rss_entries WHERE feed_key = ?', (feed_key,))
    conn.execute('INSERT OR REPLACE INTO rss_feeds (feed_key, fetched_at) VALUES (?, ?)',
                 (feed_key, float(feed.get('fetched_at') or 0)))
    rows = []
    used = set()
    for position, entry in enumerate(feed.get('entries') or []):
        if not isinstance(entry, dict):
            continue
        entry_key = _rss_entry_key(entry)
        annotation = annotated_by_key.get(entry_key) if entry_key not in used else None
        used.add(entry_key)
        rows.append((feed_key, position, entry_key, str(entry.get('date') or ''),
                     json.dumps(entry, ensure_ascii=False),
                     json.dumps(annotation, ensure_ascii=False) if annotation is not None else None))
    conn.executemany('INSERT INTO rss_entries (feed_key, position, entry_key, date, entry_json, annotated_json) '
                     'VALUES (?, ?, ?, ?, ?, ?)', rows)


def _migrate_rss_json(path, conn):
    """Reprend l'ancien fichier JSON dans la base, une seule fois, puis le met de côté."""
    if not os.path.exists(path) or conn.execute('SELECT 1 FROM rss_feeds LIMIT 1').fetchone():
        return
    try:
        with open(path, encoding='utf-8') as handle:
            legacy = json.load(handle)
    except (OSError, ValueError, TypeError):
        return
    if isinstance(legacy, dict):
        for feed_key, feed in legacy.items():
            if isinstance(feed, dict):
                _write_rss_feed(conn, feed_key, feed)
        conn.commit()
    try:
        os.replace(path, path + '.migrated')
    except OSError:
        pass


def _load_rss_persistent_cache(path):
    try:
        conn = _rss_db_connect(path)
        try:
            _migrate_rss_json(path, conn)
            return _read_rss_db(conn)
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return {}


def _update_rss_persistent_cache(path, update):
    """Merge against the latest cache in one write transaction (thread and process safe)."""
    with _rss_persistent_cache_lock:
        conn = _rss_db_connect(path)
        try:
            conn.execute('BEGIN IMMEDIATE')
            _migrate_rss_json(path, conn)
            before = _read_rss_db(conn)
            cache = json.loads(json.dumps(before))
            update(cache)
            for feed_key in set(before) - set(cache):
                conn.execute('DELETE FROM rss_entries WHERE feed_key = ?', (feed_key,))
                conn.execute('DELETE FROM rss_feeds WHERE feed_key = ?', (feed_key,))
            for feed_key, feed in cache.items():
                if isinstance(feed, dict) and before.get(feed_key) != feed:
                    _write_rss_feed(conn, feed_key, feed)
            conn.commit()
            return cache
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


_rss_feed_locks = {}


def _rss_entry_key(entry):
    """Return a stable identity for one release across successive RSS polls."""
    indexer = str(entry.get('prowlarr_indexer_id') or '')
    link = next((str(entry.get(field) or '').strip() for field in
                 ('link', 'page_link', 'comments_link') if entry.get(field)), '')
    if link:
        return f'{indexer}\x1f{link}'
    return '\x1f'.join((indexer, str(entry.get('title') or '').strip(),
                        str(entry.get('date') or '').strip()))


def _merge_rss_snapshot(previous, fresh_entries, fetched_at=None):
    """Merge a provider's recent window into the cache without reprocessing history.

    Prowlarr/Newznab cannot reliably query "since this publication".  We therefore
    read its bounded recent window, identify releases already seen, retain older cached
    rows, and carry forward their annotations.  Only genuinely new rows remain
    unannotated for ``rss_latest`` to process.
    """
    previous = previous if isinstance(previous, dict) else {}
    merged = []
    seen = set()
    for entry in list(fresh_entries or []) + list(previous.get('entries') or []):
        if not isinstance(entry, dict):
            continue
        key = _rss_entry_key(entry)
        if not key or key in seen:
            continue
        seen.add(key)
        merged.append(entry)
    merged.sort(key=lambda item: item.get('date', ''), reverse=True)
    merged = merged[:RSS_PERSISTENT_CACHE_MAX_ENTRIES]

    old_annotations = {
        _rss_entry_key(entry): entry
        for entry in previous.get('annotated_entries') or []
        if isinstance(entry, dict)
        and entry.get('_rss_annotation_version') == RSS_ANNOTATION_VERSION
    }
    preserved_annotations = []
    for entry in merged:
        annotated = old_annotations.get(_rss_entry_key(entry))
        if annotated is not None:
            # Provider fields may change while the release identity stays stable.
            preserved_annotations.append({**annotated, **entry})
    return {
        'fetched_at': time.time() if fetched_at is None else fetched_at,
        'entries': merged,
        'annotated_entries': preserved_annotations,
    }


def _refresh_rss_persistent_feed(feed, path):
    # Errors propagate to the response: never relabel stale data as freshly fetched.
    entries = fetch_feed(feed, force_refresh=True)
    key = feed_cache_key(feed)
    snapshot = None

    def merge(cache):
        nonlocal snapshot
        snapshot = _merge_rss_snapshot(cache.get(key), entries)
        cache[key] = snapshot

    _update_rss_persistent_cache(path, merge)
    return snapshot


_rss_refreshing = set()
_rss_refreshing_lock = threading.Lock()


def _rss_refresh_in_progress(feed, path):
    with _rss_refreshing_lock:
        return (path, feed_cache_key(feed)) in _rss_refreshing


def _refresh_rss_in_background(feed, path, app):
    """Actualise un flux dont le cache est périmé sans faire attendre la page : Prowlarr peut
    mettre plusieurs secondes (voire dizaines) à répondre, alors que les données déjà
    en cache suffisent à afficher Nouveautés immédiatement."""
    key = (path, feed_cache_key(feed))
    with _rss_refreshing_lock:
        if key in _rss_refreshing:
            return
        _rss_refreshing.add(key)

    def run():
        try:
            with app.app_context():
                _read_rss_feed(feed, path, force_refresh=True)
        except Exception as exc:
            logging.getLogger(__name__).warning('RSS %s : actualisation en arrière-plan impossible : %s', feed.get('name'), exc)
        finally:
            with _rss_refreshing_lock:
                _rss_refreshing.discard(key)

    threading.Thread(target=run, daemon=True).start()


def _load_rss_feed_state(path, key):
    """État d'un seul flux (date de dernière lecture), sans charger ses lignes: {} si le flux est inconnu."""
    try:
        conn = _rss_db_connect(path)
        try:
            _migrate_rss_json(path, conn)
            row = conn.execute('SELECT fetched_at FROM rss_feeds WHERE feed_key = ?', (key,)).fetchone()
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return {}
    return {'fetched_at': row[0], 'entries': []} if row else {}


def _rss_latest_rows(path, key, limit, blocked_extensions):
    """Les `limit` releases visibles les plus récentes d'un flux et leurs annotations, lues directement en
    base (une ligne par release, triée par date): plus besoin de relire et décoder tout le cache pour en
    garder 100."""
    entries, annotated = [], {}
    conn = _rss_db_connect(path)
    try:
        cursor = conn.execute('SELECT entry_json, annotated_json FROM rss_entries WHERE feed_key = ? '
                              'ORDER BY date DESC, position ASC', (key,))
        for entry_json, annotated_json in cursor:
            entry = json.loads(entry_json)
            if not _visible_rss_entries([entry], blocked_extensions):
                continue
            entries.append(entry)
            if annotated_json:
                item = json.loads(annotated_json)
                if item.get('_rss_annotation_version') == RSS_ANNOTATION_VERSION:
                    annotated[_rss_entry_key(entry)] = item
            if len(entries) >= limit:
                break
    finally:
        conn.close()
    return entries, annotated


def _read_rss_feed(feed, path, force_refresh=False, allow_stale=False, app=None, light=False):
    key = feed_cache_key(feed)
    requested_at = time.time()
    with _rss_persistent_cache_lock:
        lock = _rss_feed_locks.setdefault((path, key), threading.Lock())
    # Lecture légère (page Nouveautés) : si une actualisation tient déjà le verrou du flux
    # (Prowlarr peut mettre des dizaines de secondes à répondre, voire expirer), on répond
    # tout de suite avec les données en base au lieu d'attendre la fin de l'actualisation.
    if not lock.acquire(blocking=not (light and allow_stale and not force_refresh)):
        cached = _load_rss_feed_state(path, key)
        if isinstance(cached.get('entries'), list):
            return feed, cached, None
        lock.acquire()
    try:
        # light: seule la date de lecture est nécessaire (rss_latest relit ensuite ses lignes en SQL).
        cached = (_load_rss_feed_state(path, key) if light else _load_rss_persistent_cache(path).get(key)) or {}
        fetched_at = float(cached.get('fetched_at') or 0)
        usable = isinstance(cached.get('entries'), list)
        # Concurrent requests share the successful refresh that completed while waiting.
        if usable and ((not force_refresh and time.time() - fetched_at < RSS_PERSISTENT_CACHE_TTL_SECONDS)
                       or fetched_at >= requested_at):
            return feed, cached, None
        if usable and allow_stale and not force_refresh and app is not None:
            # Cache périmé mais utilisable : on répond tout de suite, la mise à jour suit.
            _refresh_rss_in_background(feed, path, app)
            return feed, cached, None
        try:
            return feed, _refresh_rss_persistent_feed(feed, path), None
        except Exception as exc:
            # Do not expose provider URLs/API credentials in client-visible exceptions;
            # the real cause goes to the server log only.
            logging.getLogger(__name__).warning('RSS %s : %s', feed.get('name') or feed.get('provider'), exc)
            return feed, cached if usable else {'entries': []}, 'Actualisation RSS impossible; dernières données disponibles conservées.'
    finally:
        lock.release()


def _rss_match_overrides_path():
    return os.path.join(os.path.dirname(_rss_persistent_cache_path()), 'rss_series_matches.json')


def _load_rss_match_overrides():
    try:
        with open(_rss_match_overrides_path(), encoding='utf-8') as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else {}
    except (FileNotFoundError, OSError, ValueError, TypeError):
        return {}


def _visible_rss_entries(entries, blocked_extensions):
    """Apply the search format exclusions to cached RSS releases at display time."""
    from blueprints.missing_monitor.searcher import _blocked_extension_pattern

    patterns = [_blocked_extension_pattern(ext) for ext in blocked_extensions]
    if not patterns:
        return entries
    return [entry for entry in entries if not any(
        pattern.search(str(entry.get(field) or ''))
        for field in ('filename', 'title') for pattern in patterns
    )]


@ebdz_bp.route('/nouveautes/match', methods=['POST'])
@ebdz_bp.route('/nouveautes/name-override', methods=['POST'])
def nouveautes_match():
    """Point d'entrée unique de Nouveautés (EBDZ, RSS/VK, Telegram, entrée unique ou groupe) :
    - avec `series_id` : rattache toutes les entrées à une série de la bibliothèque ;
    - sans `series_id` (avec `title` et éventuellement `bedetheque_url`) : associe un nom
      et/ou une fiche Bédéthèque sans créer de série sur le serveur."""
    from series_identity import save_nouveautes_name_override, clear_nouveautes_name_override
    from blueprints.missing_monitor.new_file_handler import _canonical_ebdz_thread_id
    from blueprints.library.routes import get_db_connection, _normalize_title_for_match
    from blueprints.library.scanner import LibraryScanner

    data = request.get_json(silent=True) or {}
    raw_series_id = data.get('series_id')
    series_id = None
    if raw_series_id is not None and raw_series_id != '':
        try:
            series_id = int(raw_series_id)
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': 'series_id invalide'}), 400

    title = str(data.get('title') or '').strip()
    bedetheque_url = str(data.get('bedetheque_url') or '').strip().rstrip('/')
    if series_id is None and not title:
        return jsonify({'success': False, 'error': 'Série ou nom requis'}), 400

    if series_id is not None:
        conn = get_db_connection()
        try:
            row = conn.execute('SELECT id, title, bedetheque_url FROM series WHERE id = ?', (series_id,)).fetchone()
        finally:
            conn.close()
        if not row:
            return jsonify({'success': False, 'error': 'Série introuvable'}), 404
        title = row[1] or title
        bedetheque_url = (row[2] or '').strip().rstrip('/') or bedetheque_url

    raw_items = data.get('items') if isinstance(data.get('items'), list) else [data]
    rss_overrides = None
    rss_changed = False
    touched_rss = False
    updated = 0

    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        source = str(entry.get('source') or entry.get('type') or '').strip().lower()
        if source == 'rss':
            link = str(entry.get('link') or '').strip()
            item_title = str(entry.get('item_title') or entry.get('title') or '').strip()
            identity = link or item_title
            if not identity:
                continue
            touched_rss = True
            if rss_overrides is None:
                rss_overrides = _load_rss_match_overrides()
            if series_id is not None:
                clear_nouveautes_name_override(f'rss:{identity}')
                if link:
                    clear_nouveautes_name_override(f'rss:{link}')
                if item_title:
                    clear_nouveautes_name_override(f'rss:{item_title}')
                rss_overrides[identity] = series_id
                rss_changed = True
            else:
                for k in (link, item_title):
                    if k and k in rss_overrides:
                        del rss_overrides[k]
                        rss_changed = True
                save_nouveautes_name_override(f'rss:{identity}', title, bedetheque_url)
            updated += 1
        elif source == 'telegram':
            filename = str(entry.get('filename') or '').strip()
            if not filename:
                continue
            parsed = LibraryScanner.parse_filename(filename).get('title', '')
            norm = _normalize_title_for_match(parsed)
            if series_id is not None:
                if not norm:
                    continue
                clear_nouveautes_name_override(f'telegram:{norm}')
                clear_nouveautes_name_override(f'telegram_file:{filename}')
                conn = get_db_connection()
                try:
                    conn.execute(
                        'INSERT INTO telegram_title_overrides (normalized_title, series_id) VALUES (?, ?) '
                        'ON CONFLICT(normalized_title) DO UPDATE SET series_id = excluded.series_id',
                        (norm, series_id),
                    )
                    conn.commit()
                finally:
                    conn.close()
            else:
                key = f'telegram:{norm}' if norm else f'telegram_file:{filename}'
                if norm:
                    conn = get_db_connection()
                    try:
                        conn.execute('DELETE FROM telegram_title_overrides WHERE normalized_title = ?', (norm,))
                        conn.commit()
                    finally:
                        conn.close()
                save_nouveautes_name_override(key, title, bedetheque_url)
            updated += 1
        elif source == 'ebdz':
            thread_url = str(entry.get('thread_url') or entry.get('url') or '').strip()
            thread = _canonical_ebdz_thread_id(entry.get('thread_id'), thread_url)
            if not thread:
                continue
            if series_id is not None:
                clear_nouveautes_name_override(f'ebdz:{thread}')
                url_val = thread_url or f'https://www.ebdz.net/forum/showthread.php?tid={thread}'
                conn = get_db_connection()
                try:
                    conn.execute(
                        'UPDATE series SET ebdz_thread_id = ?, ebdz_thread_url = ? WHERE id = ?',
                        (thread, url_val, series_id),
                    )
                    conn.commit()
                finally:
                    conn.close()
            else:
                conn = get_db_connection()
                try:
                    conn.execute(
                        'UPDATE series SET ebdz_thread_id = NULL, ebdz_thread_url = NULL WHERE ebdz_thread_id = ?',
                        (thread,),
                    )
                    conn.commit()
                finally:
                    conn.close()
                save_nouveautes_name_override(f'ebdz:{thread}', title, bedetheque_url)
            updated += 1

    if not updated:
        return jsonify({'success': False, 'error': 'Aucune entrée valide à associer'}), 400

    if rss_changed and rss_overrides is not None:
        path = _rss_match_overrides_path()
        temp = path + '.tmp'
        with open(temp, 'w', encoding='utf-8') as handle:
            json.dump(rss_overrides, handle, ensure_ascii=False)
        os.replace(temp, path)

    if touched_rss:
        cache_path = _rss_persistent_cache_path()
        def invalidate(cache):
            for cached in cache.values():
                if isinstance(cached, dict):
                    cached.pop('annotated_entries', None)
        _update_rss_persistent_cache(cache_path, invalidate)

    if series_id is None and bedetheque_url:
        try:
            from blueprints.bedetheque.origins import prefetch_origins_async
            prefetch_origins_async(current_app.config.get('DATABASE'), [bedetheque_url])
        except Exception:
            pass

    return jsonify({
        'success': True, 'updated': updated, 'series_id': series_id,
        'title': title, 'bedetheque_url': bedetheque_url,
    })


@ebdz_bp.route('/rss/match-override', methods=['POST'])
def rss_match_override():
    data = request.get_json(silent=True) or {}
    identity = str(data.get('link') or data.get('title') or '').strip()
    try:
        series_id = int(data.get('series_id'))
    except (TypeError, ValueError):
        series_id = None
    if not identity or series_id is None:
        return jsonify({'success': False, 'error': 'Lien/titre et série requis'}), 400
    from series_identity import clear_nouveautes_name_override
    clear_nouveautes_name_override(f'rss:{identity}')
    overrides = _load_rss_match_overrides()
    overrides[identity] = series_id
    path = _rss_match_overrides_path()
    temp = path + '.tmp'
    with open(temp, 'w', encoding='utf-8') as handle:
        json.dump(overrides, handle, ensure_ascii=False)
    os.replace(temp, path)
    # Invalider les annotations persistées : le prochain rendu doit refléter
    # immédiatement le nouveau rattachement manuel.
    cache_path = _rss_persistent_cache_path()
    def invalidate(cache):
        for cached in cache.values():
            if isinstance(cached, dict):
                cached.pop('annotated_entries', None)
    _update_rss_persistent_cache(cache_path, invalidate)
    return jsonify({'success': True})


def _prepared_rss_feeds():
    """Flux RSS activés, avec les indexeurs Prowlarr configurés appliqués."""
    prepared_feeds = []
    for feed in load_feeds(current_app.config['RSS_CONFIG_FILE']):
        if not feed.get('enabled', True):
            continue
        if feed.get('provider') == 'prowlarr' and feed.get('indexer_ids') is None:
            configured = load_prowlarr_config()
            configured_ids = configured.get('rss_indexers')
            if configured_ids is not None:
                feed = {**feed, 'indexer_ids': configured_ids, 'category_ids': configured.get('selected_categories') or {}}
        prepared_feeds.append(feed)
    return prepared_feeds


RSS_MONITOR_FIRST_RUN_DAYS = 2
RSS_MONITOR_SEEN_MAX = 5000
# Une release dont le téléchargement a échoué (lien introuvable, client injoignable...) est
# retentée aux passages suivants, au plus ce nombre de fois.
RSS_MONITOR_MAX_RETRIES = 4


def poll_rss_for_monitoring():
    """Lit les flux RSS (en respectant le cache de RSS_PERSISTENT_CACHE_TTL_SECONDS) et passe
    les releases jamais vues à la surveillance des séries (même traitement que les nouveautés
    EBDZ et Telegram: tome manquant d'une série surveillée -> téléchargement automatique).
    Au tout premier passage, seules les releases des RSS_MONITOR_FIRST_RUN_DAYS derniers jours
    sont prises en compte. Retourne les statistiques de la surveillance (ou None)."""
    from datetime import datetime as _dt
    from blueprints.missing_monitor.new_file_handler import process_new_monitor_files

    cache_path = _rss_persistent_cache_path()
    state_path = os.path.join(os.path.dirname(cache_path), 'rss_monitor_seen.json')
    try:
        with open(state_path, encoding='utf-8') as handle:
            state = json.load(handle)
        seen, retries = list(state['seen']), dict(state.get('retries') or {})
        first_run = False
    except (OSError, ValueError, TypeError, KeyError):
        seen, retries, first_run = [], {}, True
    seen_set = set(seen)
    cutoff = time.time() - RSS_MONITOR_FIRST_RUN_DAYS * 86400
    new_items = []
    for feed in _prepared_rss_feeds():
        _feed, cached, _error = _read_rss_feed(feed, cache_path)
        for entry in cached.get('entries') or []:
            key = _rss_entry_key(entry)
            if not key or key in seen_set:
                continue
            seen_set.add(key)
            if first_run and key not in retries:
                try:
                    published = _dt.fromisoformat(str(entry.get('date') or '').replace('Z', '+00:00')).timestamp()
                except ValueError:
                    published = 0
                if published < cutoff:
                    seen.append(key)
                    continue
            new_items.append((key, {
                'filename': entry.get('filename') or entry.get('title') or '', 'title': entry.get('title') or '',
                'link': entry.get('link') or entry.get('page_link') or '',
                'download_links': entry.get('download_links') or [],
                'prowlarr_indexer_id': entry.get('prowlarr_indexer_id'),
                'vk': bool(entry.get('vk')),
            }))
    totals = None
    # Une release à la fois: on sait ainsi laquelle a échoué, pour la retenter plus tard.
    nouveautes_matcher = None
    if new_items:
        from series_identity import NouveautesMatcher
        from blueprints.library.routes import get_db_connection
        matcher_conn = get_db_connection()
        try:
            nouveautes_matcher = NouveautesMatcher(matcher_conn.cursor())
        finally:
            matcher_conn.close()
    for key, item in new_items:
        from series_identity import match_new_items
        stats = process_new_monitor_files('rss', match_new_items('rss', [item], nouveautes_matcher)) or {}
        if stats.get('errors') and retries.get(key, 0) + 1 < RSS_MONITOR_MAX_RETRIES:
            retries[key] = retries.get(key, 0) + 1
        else:
            retries.pop(key, None)
            seen.append(key)
        totals = totals or {'downloads_sent': 0, 'queued_for_review': 0, 'errors': []}
        totals['downloads_sent'] += stats.get('downloads_sent', 0)
        totals['queued_for_review'] += stats.get('queued_for_review', 0)
        totals['errors'] += stats.get('errors') or []
    temp_path = state_path + '.tmp'
    with open(temp_path, 'w', encoding='utf-8') as handle:
        json.dump({'seen': seen[-RSS_MONITOR_SEEN_MAX:], 'retries': retries}, handle)
    os.replace(temp_path, state_path)
    try:
        _annotate_latest_rss(cache_path, _prepared_rss_feeds())
    except Exception as exc:
        logging.getLogger(__name__).warning('RSS : préparation des annotations impossible : %s', exc)
    return totals


RSS_LATEST_PREPARED = 100


def _annotate_latest_rss(cache_path, feeds):
    """Calcule, juste après l'actualisation programmée, les annotations (série reconnue, tome
    possédé...) des releases que Nouveautés affiche : la page les lit toutes prêtes au lieu
    de lancer ce calcul à l'ouverture."""
    from blueprints.library.routes import load_library_import_config

    blocked = load_library_import_config().get('blocked_search_extensions', [])
    fingerprint = _rss_library_fingerprint()
    for feed in feeds:
        key = feed_cache_key(feed)
        rows, annotated = _rss_latest_rows(cache_path, key, RSS_LATEST_PREPARED, blocked)
        todo = [entry for entry in rows
                if _rss_entry_key(entry) not in annotated
                or annotated[_rss_entry_key(entry)].get('_library_fingerprint') != fingerprint]
        if not todo:
            continue
        name = feed.get('name') or 'RSS'
        fetched_at = _load_rss_feed_state(cache_path, key).get('fetched_at')
        new_annotations = _annotate_rss_entries([{**entry, 'type': 'rss', 'feed_name': name} for entry in todo])
        _save_rss_annotations(cache_path, key, fetched_at, new_annotations)
        try:
            from blueprints.bedetheque.origins import prefetch_origins_async
            prefetch_origins_async(current_app.config.get('DATABASE'), new_annotations)
        except Exception:
            pass


_rss_reannotating = set()
_rss_reannotating_lock = threading.Lock()


def _save_rss_annotations(cache_path, key, fetched_at, new_annotations):
    """Enregistre des annotations dans le cache persistant du flux (base de la page Nouveautés).
    Les anciennes annotations restent en place tant qu'elles ne sont pas remplacées: elles servent
    d'affichage immédiat pendant qu'un recalcul tourne."""
    def save(latest):
        current = latest.get(key)
        # Le flux a pu être actualisé pendant le calcul (ouvrir Nouveautés lance les deux en même
        # temps, et l'actualisation finit d'ordinaire la première) : on garde quand même les
        # annotations des releases toujours présentes, sans jamais réintroduire d'anciennes lignes.
        # Exiger le même fetched_at jetait tout le calcul, et les séries n'apparaissaient jamais.
        if isinstance(current, dict):
            combined = {
                _rss_entry_key(item): item
                for item in current.get('annotated_entries') or []
                if isinstance(item, dict) and item.get('_rss_annotation_version') == RSS_ANNOTATION_VERSION
            }
            combined.update({_rss_entry_key(item): item for item in new_annotations})
            current['annotated_entries'] = [
                {**combined[_rss_entry_key(entry)], **entry}
                for entry in current.get('entries') or []
                if _rss_entry_key(entry) in combined
            ]
    _update_rss_persistent_cache(cache_path, save)


def _rss_reannotation_in_progress():
    with _rss_reannotating_lock:
        return bool(_rss_reannotating)


def _reannotate_rss_in_background(app, cache_path, key, name, fetched_at, entries):
    """Recalcule en arrière-plan les annotations périmées (la bibliothèque a changé depuis): la page
    affiche tout de suite les dernières annotations connues, sans attendre le recalcul."""
    marker = (cache_path, key)
    with _rss_reannotating_lock:
        if marker in _rss_reannotating:
            return
        _rss_reannotating.add(marker)

    def run():
        try:
            with app.app_context():
                new_annotations = _annotate_rss_entries([{**entry, 'type': 'rss', 'feed_name': name} for entry in entries])
                _save_rss_annotations(cache_path, key, fetched_at, new_annotations)
        except Exception as exc:
            logging.getLogger(__name__).warning('RSS %s : recalcul des annotations impossible : %s', name, exc)
        finally:
            with _rss_reannotating_lock:
                _rss_reannotating.discard(marker)

    threading.Thread(target=run, daemon=True).start()


# « Actualiser » : les releases qui viennent d'arriver (jamais calculées) sont rattachées à leur
# série et à leur fiche Bédéthèque dans la réponse même (~0,1 s chacune), au lieu d'apparaître
# sans série en attendant le calcul en arrière-plan. Au-delà, le reste suit en arrière-plan.
RSS_SYNC_ANNOTATE_MAX = 30


@ebdz_bp.route('/rss/latest', methods=['GET'])
def rss_latest():
    from blueprints.library.routes import load_library_import_config

    blocked_extensions = load_library_import_config().get('blocked_search_extensions', [])
    feeds = _prepared_rss_feeds()
    cache_path = _rss_persistent_cache_path()
    force_refresh = request.args.get('refresh') == '1'
    limit = min(max(request.args.get('limit', default=100, type=int), 1), 500)
    events, errors, feed_states = [], [], []
    app = current_app._get_current_object()

    def read(feed):
        if not force_refresh:
            # Affichage seul : uniquement les données en base, jamais d'interrogation des flux. Le
            # planificateur (poll_rss_for_monitoring) les actualise et prépare leurs annotations ;
            # « Actualiser » (refresh=1) force une lecture immédiate.
            return feed, _load_rss_feed_state(cache_path, feed_cache_key(feed)) or {'entries': []}, None
        return _read_rss_feed(feed, cache_path, force_refresh, allow_stale=True, app=app, light=True)
    with ThreadPoolExecutor(max_workers=min(5, max(1, len(feeds)))) as executor:
        snapshots = list(executor.map(read, feeds))
    # `limit` s'applique à l'ensemble des flux (les `limit` releases les plus récentes), pas à chacun:
    # trois flux renvoyaient 3 x limit lignes. Les lignes retenues sont choisies AVANT toute annotation.
    visible_by_feed, annotations_by_feed = [], []
    for feed, cached, error in snapshots:
        rows, annotations = _rss_latest_rows(cache_path, feed_cache_key(feed), limit, blocked_extensions)
        visible_by_feed.append(rows)
        annotations_by_feed.append(annotations)
    newest = sorted((entry for visible in visible_by_feed for entry in visible),
                    key=lambda item: item.get('date', ''), reverse=True)[:limit]
    selected = {id(entry) for entry in newest}
    fingerprint = _rss_library_fingerprint()
    for (feed, cached, error), visible, annotated_by_key in zip(snapshots, visible_by_feed, annotations_by_feed):
        name = feed.get('name') or 'RSS'
        key = feed_cache_key(feed)
        if error:
            errors.append({'name': name, 'error': error})
        feed_states.append({'name': name, 'fetched_at': cached.get('fetched_at'), 'stale': bool(error)})
        requested_entries = [entry for entry in visible if id(entry) in selected]
        # Tout vient de la base: annotations déjà calculées (même périmées) affichées tout de suite.
        # Les releases jamais annotées sont renvoyées telles quelles (annotation_pending) et, comme celles
        # dont l'annotation date d'avant un changement de la bibliothèque, calculées en arrière-plan: la
        # page ne attend jamais ce calcul, elle se complète au rafraîchissement suivant.
        to_annotate = [entry for entry in requested_entries
                       if _rss_entry_key(entry) not in annotated_by_key
                       or annotated_by_key[_rss_entry_key(entry)].get('_library_fingerprint') != fingerprint]
        never = [entry for entry in to_annotate if _rss_entry_key(entry) not in annotated_by_key]
        if force_refresh and never:
            try:
                done = _annotate_rss_entries([{**entry, 'type': 'rss', 'feed_name': name}
                                              for entry in never[:RSS_SYNC_ANNOTATE_MAX]])
                _save_rss_annotations(cache_path, key, cached.get('fetched_at'), done)
                done_keys = set()
                for item in done:
                    annotated_by_key[_rss_entry_key(item)] = item
                    done_keys.add(_rss_entry_key(item))
                to_annotate = [entry for entry in to_annotate if _rss_entry_key(entry) not in done_keys]
            except Exception as exc:
                logging.getLogger(__name__).warning('RSS %s : annotation immédiate impossible : %s', name, exc)
        if to_annotate:
            _reannotate_rss_in_background(app, cache_path, key, name, cached.get('fetched_at'), to_annotate)
        events.extend(
            {**annotated_by_key[_rss_entry_key(entry)], **entry, 'type': 'rss', 'feed_name': name}
            if _rss_entry_key(entry) in annotated_by_key
            else {**entry, 'type': 'rss', 'feed_name': name, 'annotation_pending': True}
            for entry in requested_entries)
    from blueprints.ebdz.exclusions import load_normalized_exclusions, is_entry_excluded
    _rss_excl = load_normalized_exclusions(current_app.config.get('DATABASE'))
    if _rss_excl:
        events = [e for e in events if not is_entry_excluded(e, _rss_excl)]
    events.sort(key=lambda item: item.get('date', ''), reverse=True)
    # refreshing : un flux est en cours d'actualisation en arrière-plan (la page redemande bientôt).
    refreshing = _rss_reannotation_in_progress() or any(e.get('annotation_pending') for e in events) or any(
        _rss_refresh_in_progress(feed, cache_path) for feed, _cached, _error in snapshots)
    from blueprints.bedetheque.origins import known_origins_for
    return jsonify({'success': True, 'entries': events, 'errors': errors, 'feeds': feed_states,
                    'origins': known_origins_for(current_app.config.get('DATABASE'), events),
                    'refreshing': refreshing,
                    'genres': load_genres(current_app.config['RSS_CONFIG_FILE'])})
