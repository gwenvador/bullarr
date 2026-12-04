"""
Point d'entrée principal de l'application Bullarr
"""
from flask import Flask, send_from_directory
from werkzeug.middleware.proxy_fix import ProxyFix
from config import config, resolve_secret_key
import os
import uuid
from encryption import ensure_encryption_key

def create_app(config_name='default'):
    """Factory pour créer l'application Flask"""

    # Initialiser la clé de chiffrement
    ensure_encryption_key()

    app = Flask(__name__)
    app.config.from_object(config[config_name])
    app.config['SECRET_KEY'] = resolve_secret_key(app.config.get('SECRET_KEY'), app.config['DATA_DIR'])
    if app.config.get('AUTH_BYPASS_LOGIN'):
        print("⚠️ BULLARR_AUTH_BYPASS_LOGIN actif: l'authentification est désactivée. "
              "Corrigez la configuration puis repassez-le à false et redémarrez.")

    # Bullarr is served behind Nginx Proxy Manager. Trust one proxy hop so
    # url_for(..., _external=True) uses the public HTTPS scheme/host for OIDC.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1)

    # Connexions SQLite restées ouvertes après une exception : fermées en fin de requête
    # (voir db_request_guard.py).
    from db_request_guard import install as install_sqlite_request_guard
    install_sqlite_request_guard(app)

    # "why telegram download is still stucked" - identifiant unique de CE démarrage du
    # process (voir active_downloads.process_instance_id, config.py/downloader.py): une
    # ligne posée par un démarrage précédent (rebuild du conteneur) a forcément perdu son
    # thread de téléchargement, quel que soit son état - permet de le détecter avec
    # certitude plutôt que de deviner depuis un simple délai.
    app.config['PROCESS_INSTANCE_ID'] = str(uuid.uuid4())

    # Initialiser l'app (créer les répertoires)
    config[config_name].init_app(app)
    
    # Route pour servir les couvertures. max_age évite au navigateur de revalider (round-trip
    # réseau) à chaque affichage de la bibliothèque; les couvertures ne changent qu'après un
    # rescan explicite, une valeur courte (1 jour) suffit donc sans risquer un cache trop périmé
    @app.route('/covers/<path:filename>')
    def serve_cover(filename):
        return send_from_directory(app.config['COVERS_DIR'], filename, max_age=86400)
    
    # Enregistrer les blueprints
    from blueprints.library import library_bp
    from blueprints.mcp import mcp_bp
    from blueprints.search import search_bp
    from blueprints.emule import emule_bp
    from blueprints.ebdz import ebdz_bp
    from blueprints.prowlarr import prowlarr_bp
    from blueprints.komga import komga_bp
    from blueprints.bedetheque import bedetheque_bp
    from blueprints.settings import settings_bp
    from blueprints.qbittorrent import qbittorrent_bp
    from blueprints.rtorrent import rtorrent_bp
    from blueprints.deluge import deluge_bp
    from blueprints.missing_monitor import missing_monitor_bp
    from blueprints.auth import auth_bp
    from blueprints.telegram import telegram_bp
    from blueprints.ntfy import ntfy_bp
    from blueprints.ai import ai_bp
    from blueprints.push import push_bp
    from blueprints.notification_events import notification_events_bp
    from blueprints.activity import activity_bp
    from blueprints.telegram_channels import telegram_channels_bp
    from blueprints.fourtoutici import fourtoutici_bp
    from blueprints.vk import vk_bp
    from blueprints.annas_archive import annas_archive_bp
    from blueprints.shelfmark import shelfmark_bp
    from blueprints.bdgest import bdgest_bp

    app.register_blueprint(library_bp)
    # « toutes les actions doivent être dans l'historique » : voir history_fallback.py
    from blueprints.library.history_fallback import init_app as init_history_fallback
    init_history_fallback(app)
    app.register_blueprint(search_bp)
    app.register_blueprint(emule_bp, url_prefix='/api/emule')
    app.register_blueprint(ebdz_bp, url_prefix='/api/ebdz')
    app.register_blueprint(prowlarr_bp, url_prefix='/api/prowlarr')
    app.register_blueprint(komga_bp, url_prefix='/api/komga')
    app.register_blueprint(bedetheque_bp, url_prefix='/api/bedetheque')
    app.register_blueprint(qbittorrent_bp)
    app.register_blueprint(rtorrent_bp)
    app.register_blueprint(deluge_bp)
    app.register_blueprint(settings_bp)
    app.register_blueprint(missing_monitor_bp, url_prefix='/api/missing-monitor')
    app.register_blueprint(auth_bp)
    app.register_blueprint(telegram_bp, url_prefix='/api/telegram')
    app.register_blueprint(ntfy_bp, url_prefix='/api/ntfy')
    app.register_blueprint(ai_bp, url_prefix='/api/ai')
    app.register_blueprint(push_bp, url_prefix='/api/push')
    app.register_blueprint(notification_events_bp, url_prefix='/api/notifications')
    app.register_blueprint(activity_bp)
    app.register_blueprint(telegram_channels_bp)
    app.register_blueprint(fourtoutici_bp)
    app.register_blueprint(vk_bp)
    app.register_blueprint(annas_archive_bp)
    app.register_blueprint(shelfmark_bp)
    app.register_blueprint(bdgest_bp, url_prefix='/api/bdgest')
    app.register_blueprint(mcp_bp)

    # "remplace par le lien bullar": adresse publique apprise des pages ouvertes dans un
    # navigateur, pour les liens des notifications (voir notifications.remember_public_url).
    @app.before_request
    def _remember_public_url():
        from flask import request
        if request.method == 'GET' and 'text/html' in (request.headers.get('Accept') or ''):
            from notifications import remember_public_url
            remember_public_url(request.url_root)
    
    # Initialiser le scheduler EBDZ
    from blueprints.ebdz.scheduler import ebdz_scheduler
    ebdz_scheduler.init_app(app)

    # Initialiser le scheduler de scraping automatique des canaux Telegram
    from blueprints.telegram_channels.scheduler import telegram_channels_scheduler
    telegram_channels_scheduler.init_app(app)
    
    # Initialiser le scheduler d'import automatique
    from blueprints.library.scheduler import library_import_scheduler
    library_import_scheduler.init_app(app)
    
    # Démarrer les schedulers et charger les configurations automatiques
    with app.app_context():
        # Initialiser/migrer le schéma de la base bibliothèque (tables + colonnes EBDZ/Bédéthèque)
        from blueprints.library.scanner import LibraryScanner
        LibraryScanner()

        from blueprints.library.scan_jobs import init_scan_jobs
        init_scan_jobs(app.config['DATABASE'])

        # Initialiser la table d'historique des imports
        from blueprints.library.import_history import init_import_history_table, cleanup_stale_operations, init_import_manual_overrides_table, init_import_in_progress_table
        init_import_history_table()
        cleanup_stale_operations()
        init_import_manual_overrides_table()
        init_import_in_progress_table()

        # Initialiser la table d'historique des renommages/suppressions
        from blueprints.library.action_history import init_action_history_table
        init_action_history_table()

        # Index de recherche FTS5 (EBDZ + Telegram) - "do the same as ebdz. this is fast.
        # why?": ni l'un ni l'autre n'était rapide (voir commentaires dans ebdz/scraper.py
        # et telegram_channels/scraper.py). Migration une seule fois au démarrage plutôt
        # qu'à chaque scrape/recherche - peuple les colonnes normalisées + l'index FTS5
        # pour les lignes déjà présentes avant l'ajout de ces colonnes (no-op quasi
        # instantané une fois déjà fait, seul le tout premier démarrage après cette
        # mise à jour fait le travail réel).
        from blueprints.ebdz.scraper import ensure_ed2k_search_index
        ensure_ed2k_search_index()
        from blueprints.telegram_channels.scraper import ensure_telegram_search_index
        ensure_telegram_search_index()

        # Suppressions en cascade (voir db_cascade.py) : après la création de toutes les
        # tables, pour que les déclencheurs couvrent chaque clé étrangère déclarée.
        try:
            from db_cascade import install_cascade_triggers
            install_cascade_triggers(app.config['DATABASE'])
        except Exception as error:
            print(f"⚠️  Déclencheurs de suppression en cascade non installés : {error}")

        from blueprints.ebdz.routes import load_ebdz_config
        ebdz_config = load_ebdz_config()
        
        if ebdz_config.get('auto_scrape_enabled', False):
            interval = ebdz_config.get('auto_scrape_interval', 60)
            interval_unit = ebdz_config.get('auto_scrape_interval_unit', 'minutes')
            ebdz_scheduler.add_job(interval, interval_unit)
            print(f"✓ Scraping automatique EBDZ activé: tous les {interval} {interval_unit}")

        from blueprints.telegram_channels.routes import load_telegram_channels_config
        telegram_channels_config = load_telegram_channels_config()

        if telegram_channels_config.get('auto_scrape_enabled', False):
            interval = telegram_channels_config.get('auto_scrape_interval', 6)
            interval_unit = telegram_channels_config.get('auto_scrape_interval_unit', 'hours')
            telegram_channels_scheduler.add_job(interval, interval_unit)
            print(f"✓ Scraping automatique Telegram (canaux) activé: tous les {interval} {interval_unit}")

        # Charger la configuration d'import automatique (+ tâche planifiée si elle-même
        # activée ou si la notification Telegram "import disponible" en a besoin, voir
        # sync_auto_import_schedule)
        from blueprints.library.scheduler import sync_auto_import_schedule, library_import_scheduler
        sync_auto_import_schedule()

        # "should i restart automatically?" - relance des téléchargements Telegram
        # bloqués, TOUJOURS active (voir add_stalled_telegram_job/
        # _retry_stalled_telegram_tick, scheduler.py) - contrairement à la tâche
        # ci-dessus, ne dépend PAS de auto_import_enabled/notify_import_available: un
        # téléchargement Telegram resté à retry_count=0 indéfiniment quand ces deux
        # réglages étaient désactivés était la conséquence directe de l'ancien piggyback
        # sur ce même planning conditionnel.
        library_import_scheduler.add_stalled_telegram_job()

        # Index local du catalogue Bédéthèque: reconstruit chaque nuit s'il est périmé.
        from blueprints.bedetheque.index_scheduler import catalog_index_scheduler
        catalog_index_scheduler.start()

        # Surveillance des séries via les flux RSS (en plus d'EBDZ et Telegram).
        from blueprints.ebdz.rss_monitor_scheduler import rss_monitor_scheduler
        rss_monitor_scheduler.start(app)

        # Notification « Mise à jour disponible » (Bullarr, application Android).
        from blueprints.settings.update_notifier import update_notifier_scheduler
        update_notifier_scheduler.start(app)

        # Avancement de lecture Komga affiché dans la bibliothèque.
        from blueprints.komga.read_progress import read_progress_scheduler
        read_progress_scheduler.start(app)

        # Sorties BDGest : relues chaque jour ; nouveaux albums des séries possédées ajoutés.
        from blueprints.bdgest.routes import sorties_scheduler
        sorties_scheduler.start(app)

        # Taille réelle des pages des tomes (colonne Qualité), mesurée peu à peu en fond.
        from blueprints.library.page_size import page_size_scheduler
        page_size_scheduler.start(app)

        # IA : tags des nouvelles séries, si l'option est cochée (Configuration → IA).
        from blueprints.ai.auto_tag import auto_tag_scheduler
        auto_tag_scheduler.start(app)

        # Upscaling sur le serveur : reprend la file (et le tome interrompu) après un redémarrage.
        if not app.config.get('TESTING'):
            from blueprints.library import upscale_volume
            upscale_volume.resume(app)

    # "toujours trop petit. on voit même pas que c'est un cover" - la modification était
    # bien déployée côté serveur (vérifié directement), donc un cache navigateur/proxy
    # côté mobile n'ayant pas revalidé malgré Cache-Control:no-cache est l'explication la
    # plus probable. `{{ asset_version('css/style.css') }}` (mtime du fichier, en secondes)
    # ajouté en `?v=` sur un lien/script force une URL différente à chaque modification
    # réelle du fichier - un cache, quel qu'il soit, n'a alors plus le choix de resservir
    # l'ancienne version puisque ce n'est plus littéralement la même URL.
    # static/ est copié dans l'image (pas monté) : les dates ne changent qu'avec un nouveau
    # conteneur, inutile de relire le disque pour chaque CSS/JS de chaque page. Relu à
    # chaque fois en mode debug, où l'on modifie les fichiers à chaud.
    asset_versions = {}

    @app.context_processor
    def inject_asset_version():
        def asset_version(filename):
            if not app.debug and filename in asset_versions:
                return asset_versions[filename]
            path = os.path.join(app.static_folder, filename)
            try:
                version = int(os.path.getmtime(path))
            except OSError:
                return 0
            asset_versions[filename] = version
            return version
        try:
            from blueprints.auth.roles import current_role
            user_role = current_role()
        except Exception:
            # En cas d'erreur (base verrouillée…), on n'accorde jamais le rôle admin par défaut.
            user_role = 'reader'
        return {'asset_version': asset_version, 'user_role': user_role,
                'app_version': app.config.get('APP_VERSION', ''),
                'source_url': app.config.get('SOURCE_URL', '')}

    return app


if __name__ == '__main__':
    # Bullarr fonctionne toujours avec la configuration de production.
    config_name = 'production'
    
    app = create_app(config_name)
    
    debug_mode = False
    
    print("=" * 60)
    print("Gestionnaire Multi-Bibliothèques BD")
    print("=" * 60)
    print(f"Mode: {config_name.upper()}")
    print("Accédez à http://localhost:5000")
    print("Écoute sur IPv4 et IPv6")
    print("=" * 60)
    
    # threaded=True: sans ça, le serveur ne traite qu'une requête à la fois (défaut
    # Werkzeug), donc un scan de bibliothèque long bloque toute l'app (même charger une
    # autre page) jusqu'à sa fin, ce qui donne l'impression que tout (y compris le scan)
    # s'est arrêté si on quitte la page en cours de scan
    app.run(debug=debug_mode, host='::', port=5000, use_reloader=False, threaded=True)
