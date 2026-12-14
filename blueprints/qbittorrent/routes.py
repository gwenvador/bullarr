"""
Routes pour l'intégration qBittorrent
"""
import logging
from flask import request, jsonify, current_app, redirect, Response
from . import qbittorrent_bp
import os
import sqlite3
import sys
import time
import requests
import hmac
import re
import unicodedata
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urljoin, urlparse
from encryption import decrypt, load_encrypted_json_config, save_encrypted_json_config
from network_safety import safe_external_get, tls_verify
from error_utils import error_message


_MAX_TORRENT_BYTES = 10 * 1024 * 1024


def _configured_prowlarr_download_url(url):
    """URL de téléchargement Prowlarr reconstruite à partir de la configuration, ou None.

    Schéma, hôte et préfixe viennent de la configuration de l'administrateur (jamais d'une
    valeur fournie par la requête), ce qui garantit que la requête sortante ne peut viser
    que son Prowlarr; seuls l'identifiant numérique et les paramètres de requête (apikey
    vérifiée, link, file...) sont repris de `url`. Un lien sans clé (lien d'un flux RSS
    Prowlarr, dont la clé est retirée avant d'atteindre le navigateur) reçoit la clé
    configurée; une clé fournie doit être exactement celle-ci.
    """
    from blueprints.prowlarr.config_store import load_prowlarr_config
    from encryption import decrypt
    config = load_prowlarr_config()
    base = (config.get('url') or '').strip()
    if not config.get('enabled') or not base:
        return None
    if not base.startswith(('http://', 'https://')):
        base = 'http://' + base
    expected = urlparse(base)
    candidate = urlparse(url)
    if (candidate.scheme != expected.scheme or candidate.netloc.lower() != expected.netloc.lower()
            or candidate.username or candidate.password or candidate.fragment):
        return None
    prefix = expected.path.rstrip('/')
    match = re.fullmatch(re.escape(prefix) + r'/(\d+)/download', candidate.path)
    if not match:
        return None
    configured_key = config.get('api_key_decrypted') or decrypt(config.get('api_key', ''))
    supplied_keys = parse_qs(candidate.query).get('apikey', [])
    if not configured_key or len(supplied_keys) > 1:
        return None
    if supplied_keys and not hmac.compare_digest(configured_key, supplied_keys[0]):
        return None
    # Les autres paramètres (link, file...) sont repris tels quels: ils ne changent pas la
    # destination, fixée ci-dessus par la configuration.
    params = [(key, value) for key, value in parse_qsl(candidate.query, keep_blank_values=True)
              if key != 'apikey']
    query = urlencode([('apikey', configured_key)] + params)
    return f"{expected.scheme}://{expected.netloc}{prefix}/{int(match.group(1))}/download?{query}"


def _is_configured_prowlarr_download(url):
    """Reconnaît uniquement un lien /<indexeur>/download du Prowlarr configuré."""
    return _configured_prowlarr_download_url(url) is not None


def _download_torrent_bytes(url, source):
    prowlarr_url = _configured_prowlarr_download_url(url) if source == 'prowlarr' else None
    if prowlarr_url is None:
        response = safe_external_get(url, timeout=30, max_bytes=_MAX_TORRENT_BYTES)
        response.raise_for_status()
        return response.content

    # Le seul hôte privé autorisé est celui configuré par l'administrateur. Ne pas
    # suivre automatiquement une redirection Prowlarr vers une autre destination.
    with requests.get(prowlarr_url, timeout=30, stream=True, allow_redirects=False) as response:
        if response.is_redirect:
            destination = urljoin(prowlarr_url, response.headers.get('Location') or '')
            redirected = safe_external_get(destination, timeout=30, max_bytes=_MAX_TORRENT_BYTES)
            redirected.raise_for_status()
            return redirected.content
        response.raise_for_status()
        if int(response.headers.get('Content-Length') or 0) > _MAX_TORRENT_BYTES:
            raise ValueError('Fichier torrent trop volumineux')
        data = bytearray()
        for chunk in response.iter_content(chunk_size=64 * 1024):
            data.extend(chunk)
            if len(data) > _MAX_TORRENT_BYTES:
                raise ValueError('Fichier torrent trop volumineux')
        return bytes(data)


_LIGATURES = str.maketrans({'œ': 'oe', 'Œ': 'OE', 'æ': 'ae', 'Æ': 'AE'})


@qbittorrent_bp.route('/torrent-file', methods=['GET'])
def download_prowlarr_torrent_file():
    """Fichier .torrent d'un lien Prowlarr (ligne RSS de Nouveautés), récupéré côté serveur.

    Les liens RSS Prowlarr sont gardés sans clé API: ouverts tels quels dans le navigateur,
    Prowlarr répondait 401. La clé configurée est ajoutée ici, sans jamais quitter le serveur.
    """
    url = request.args.get('url', '')
    prowlarr_url = _configured_prowlarr_download_url(url)
    if prowlarr_url is None:
        return jsonify({'success': False, 'error': 'Lien Prowlarr non reconnu'}), 400
    name = re.sub(r'[^\w .()\[\]-]+', '_', request.args.get('name', '')).strip(' ._')[:150] or 'release'
    # « Sœur.Marie.Thérèse… » : un en-tête HTTP n'accepte que du latin-1 (gunicorn rejetait la
    # réponse, 400). Nom ASCII de repli + nom complet encodé (RFC 6266 / 5987).
    ascii_name = unicodedata.normalize('NFKD', name.translate(_LIGATURES)).encode('ascii', 'ignore').decode().strip(' ._') or 'release'
    try:
        with requests.get(prowlarr_url, timeout=30, stream=True, allow_redirects=False) as response:
            location = response.headers.get('Location') or ''
            if response.is_redirect and location.startswith('magnet:'):
                return redirect(location)
        data = _download_torrent_bytes(url, 'prowlarr')
    except Exception as e:
        return jsonify({'success': False, 'error': error_message(e, 'Téléchargement impossible')}), 502
    return Response(data, mimetype='application/x-bittorrent', headers={
        'Content-Disposition': f'attachment; filename="{ascii_name}.torrent"; '
                               f"filename*=UTF-8''{quote(name + '.torrent')}",
    })


def load_qbittorrent_config():
    """Charge la configuration qBittorrent"""
    return load_encrypted_json_config(
        current_app.config['QBITTORRENT_CONFIG_FILE'], current_app.config['QBITTORRENT_CONFIG']
    )


def save_qbittorrent_config(config):
    """Sauvegarde la configuration qBittorrent"""
    return save_encrypted_json_config(
        current_app.config['QBITTORRENT_CONFIG_FILE'], config, client_label='qBittorrent'
    )


@qbittorrent_bp.route('/config', methods=['GET', 'POST'])
def qbittorrent_config():
    """Configuration qBittorrent"""

    if request.method == 'GET':
        config = load_qbittorrent_config()
        # Tant qu'aucune config n'a jamais été enregistrée, ne pas renvoyer les valeurs
        # de repli de QBITTORRENT_CONFIG (config.py) comme si l'utilisateur les avait
        # saisies - "par défaut ne met le texte en gris [placeholder] mais pas de valeur,
        # seulement celles qui sont entrées par l'utilisateur". Une fois un premier
        # enregistrement fait (même avec des champs vides), le fichier existe et ce qu'il
        # contient - y compris une valeur vide volontaire - fait foi.
        has_saved_config = os.path.exists(current_app.config['QBITTORRENT_CONFIG_FILE'])

        # Mot de passe masqué, comme les autres intégrations (EBDZ/Komga/Prowlarr) -
        # jamais renvoyé en clair sur un simple GET (voir docs/security audit 2026-07-10)
        return jsonify({
            'enabled': config.get('enabled', False),
            'url': config.get('url', '') if has_saved_config else '',
            'port': config.get('port') if has_saved_config else None,
            'username': config.get('username', '') if has_saved_config else '',
            'password': '****' if config.get('password_decrypted') else '',
            'default_category': config.get('default_category', '') if has_saved_config else '',
            'verify_ssl': tls_verify(config)
        })

    else:  # POST
        try:
            new_config = request.get_json(silent=True) or {}
            config = load_qbittorrent_config()

            config['enabled'] = new_config.get('enabled', False)
            config['url'] = new_config.get('url', '').strip()
            config['port'] = new_config.get('port') or ''
            config['username'] = new_config.get('username', '').strip()
            config['default_category'] = new_config.get('default_category', '').strip()
            config['verify_ssl'] = new_config.get('verify_ssl', True) is not False

            # Mettre à jour le mot de passe seulement s'il a changé - '****' signifie
            # "inchangé" (valeur masquée renvoyée par le GET ci-dessus, voir EBDZ/Komga/
            # Prowlarr pour le même pattern)
            new_password = new_config.get('password', '')
            if new_password and new_password != '****':
                config['password_decrypted'] = new_password

            if save_qbittorrent_config(config):
                return jsonify({'success': True})
            else:
                return jsonify({'success': False, 'error': 'Erreur de sauvegarde'}), 500

        except Exception as e:
            return jsonify({'success': False, 'error': 'Erreur interne'}), 500


@qbittorrent_bp.route('/test', methods=['POST', 'GET'])
def test_qbittorrent_connection():
    """Teste la connexion à qBittorrent"""
    try:
        # Utiliser la config du POST si fournie, sinon charger la config sauvegardée
        post_config = request.get_json(silent=True) if request.method == 'POST' and request.get_json(silent=True) else None

        if post_config:
            # Utiliser la configuration temporaire du formulaire pour le test
            config = post_config
            if not config.get('password_decrypted') or config.get('password_decrypted') == '****':
                config['password_decrypted'] = load_qbittorrent_config().get('password_decrypted')
        else:
            # Charger la configuration sauvegardée
            config = load_qbittorrent_config()
            if not config.get('enabled', False):
                return jsonify({'success': False, 'error': 'Intégration qBittorrent désactivée'}), 400

        if not config.get('url', '').strip():
            return jsonify({'success': False, 'error': 'URL manquante'}), 400

        # Créer une session authentifiée
        session, base_url, error = create_qbittorrent_session(config)
        if error:
            return jsonify({'success': False, 'error': f"Erreur config: Erreur interne"}), 500

        api_url = f"{base_url}/api/v2/app/webuiVersion"

        response = session.get(api_url, timeout=5)

        # Si 404 sur webuiVersion, essayer d'autres endpoints
        if response.status_code == 404:
            # Essayer /api/v2/app/preferences (indique si auth marche)
            api_url_alt = f"{base_url}/api/v2/app/preferences"
            response = session.get(api_url_alt, timeout=5)

            if response.status_code == 200:
                return jsonify({
                    'success': True,
                    'message': f"✅ Connexion réussie à qBittorrent (authentification OK)"
                })

        if response.status_code == 200:
            version = response.text.strip()
            return jsonify({
                'success': True,
                'message': f"✅ Connexion réussie à qBittorrent (Web UI Version: {version})"
            })
        elif response.status_code == 403:
            no_auth_session = requests.Session()
            no_auth_session.verify = tls_verify(config)
            no_auth_response = no_auth_session.get(api_url, timeout=5)

            if no_auth_response.status_code == 200:
                # C'était un problème d'identifiant
                return jsonify({
                    'success': False,
                    'error': "❌ Identifiants incorrects - qBittorrent est accessible mais le login a échoué.\n\nVérifiez:\n- Nom d'utilisateur correct\n- Mot de passe correct\n\nOu, si vous n'avez pas d'authentification:\n- Laissez les champs vides"
                }), 403
            else:
                # qBittorrent demande l'auth ET elle échoue
                return jsonify({
                    'success': False,
                    'error': "❌ Accès refusé (403) - Les identifiants semblent incorrects ou qBittorrent rejette votre authentification"
                }), 403
        elif response.status_code == 401:
            return jsonify({
                'success': False,
                'error': "Non authentifié (401) - Vérifiez vos identifiants"
            }), 401
        else:
            error_detail = response.text[:300] if response.text else 'Pas de détail'
            return jsonify({
                'success': False,
                'error': f"Erreur HTTP {response.status_code}: {error_detail}"
            }), response.status_code

    except requests.exceptions.Timeout:
        return jsonify({
            'success': False,
            'error': '⏱️ Timeout - Impossible de se connecter à qBittorrent.\n\nVérifiez:\n- L\'URL est correcte\n- Le port est correct (défaut: 8080)\n- qBittorrent est démarré\n- Le Web UI est activé\n- qBittorrent est accessible sur le réseau'
        }), 500
    except requests.exceptions.ConnectionError as ce:
        return jsonify({
            'success': False,
            'error': '🔌 Impossible de se connecter à qBittorrent. Vérifiez la configuration et que le service est accessible.'
        }), 500
    except Exception as e:
        logging.getLogger(__name__).warning('qbittorrent/routes: %r', e)
        return jsonify({
            'success': False,
            'error': "Erreur interne"
        }), 500


@qbittorrent_bp.route('/categories_and_tags', methods=['GET'])
def get_categories_and_tags():
    """Récupère les catégories et tags disponibles dans qBittorrent"""
    try:
        config = load_qbittorrent_config()

        if not config.get('enabled', False):
            return jsonify({
                'success': False,
                'error': 'qBittorrent n\'est pas activé',
                'categories': [],
                'tags': []
            }), 400

        # Créer une session authentifiée
        session, base_url, error = create_qbittorrent_session(config)
        if error:
            return jsonify({
                'success': False,
                'error': f"Erreur config: {error}",
                'categories': [],
                'tags': []
            }), 500

        categories = []
        tags = []

        # Récupérer les catégories
        try:
            cat_url = f"{base_url}/api/v2/torrents/categories"
            cat_response = session.get(cat_url, timeout=5)

            if cat_response.status_code == 200:
                cat_data = cat_response.json()
                if isinstance(cat_data, dict):
                    categories = list(cat_data.keys())
        except Exception as e:
            # Best-effort: catégories laissées vides plutôt que de faire échouer toute
            # la route (les tags peuvent quand même être récupérés ci-dessous), aucune
            # autre trace de cet échec sinon.
            print(f"[qBittorrent] Erreur récupération catégories: {e}", file=sys.stderr)

        # Récupérer les tags
        try:
            tag_url = f"{base_url}/api/v2/tags"
            tag_response = session.get(tag_url, timeout=5)

            if tag_response.status_code == 200:
                tags = tag_response.json()
                if not isinstance(tags, list):
                    tags = []
        except Exception as e:
            # Best-effort, voir commentaire sur les catégories ci-dessus.
            print(f"[qBittorrent] Erreur récupération tags: {e}", file=sys.stderr)

        return jsonify({
            'success': True,
            'categories': categories,
            'tags': tags
        })

    except Exception as e:
        logging.getLogger(__name__).warning('qbittorrent/routes: %r', e)
        return jsonify({
            'success': False,
            'error': "Erreur interne",
            'categories': [],
            'tags': []
        }), 500


def create_qbittorrent_session(config, for_test=False):
    """Crée une session requests authentifiée pour qBittorrent

    Args:
        config: Configuration dict avec url, port, username, password
        for_test: Si True, continue même si auth échoue (pour le diagnostic)

    Returns:
        Tuple (session, base_url, error_message)
    """
    try:
        url = config.get('url', '').strip()
        # "or 8080" (pas juste .get('port', 8080)): le port peut désormais être stocké en
        # chaîne vide volontairement (voir /config GET/POST) plutôt qu'absent de la config,
        # auquel cas .get(clé, défaut) ne retomberait jamais sur le défaut
        port = config.get('port') or 8080

        # Normaliser l'URL
        if not url.startswith('http://') and not url.startswith('https://'):
            url = 'http://' + url

        # Construire l'URL de base
        if ':' in url.split('://')[-1]:  # Port déjà présent
            base_url = url
        else:  # Port absent
            base_url = f"{url}:{port}"

        session = requests.Session()
        session.verify = tls_verify(config)

        username = config.get('username', '').strip()

        # Gérer plusieurs cas de mot de passe:
        # 1. password_decrypted: mot de passe en texte clair (du formulaire)
        # 2. password: mot de passe chiffré (de la config sauvegardée)
        password = ''
        if config.get('password_decrypted'):
            # Du formulaire (texte clair)
            password = config.get('password_decrypted')
        elif config.get('password'):
            # De la config sauvegardée (chiffré)
            try:
                password = decrypt(config.get('password'))
            except Exception as decrypt_error:
                # Best-effort: retombe sur un mot de passe vide plutôt que de faire
                # échouer toute la session, aucune autre trace de cet échec sinon.
                print(f"[qBittorrent] Erreur déchiffrement: {str(decrypt_error)}", file=sys.stderr)
                password = ''

        if username and password:
            # Essayer de se logger d'abord
            login_url = f"{base_url}/api/v2/auth/login"
            try:
                login_response = session.post(login_url,
                    data={'username': username, 'password': password},
                    timeout=5)

                # "== 200" à lui seul rejetait à tort un login pourtant réussi: certaines
                # installations qBittorrent (selon version/proxy inverse devant) renvoient
                # 204 No Content sur un login OK plutôt que 200 - le cookie de session est
                # posé sur `session` (par requests) dans les deux cas, le corps de
                # réponse n'a pas d'importance ici. Accepter toute la plage 2xx évite un
                # repli Basic Auth (et donc une authentification en double à chaque appel)
                # pour un login qui avait en réalité déjà fonctionné.
                if 200 <= login_response.status_code < 300:
                    return session, base_url, None
                else:
                    # Essayer avec Basic Auth
                    session.auth = (username, password)
                    return session, base_url, None
            except Exception as login_error:
                # Best-effort: retombe sur Basic Auth plutôt que de faire échouer toute
                # la session, aucune autre trace de cet échec sinon.
                print(f"[qBittorrent] Erreur login: {str(login_error)}", file=sys.stderr)
                session.auth = (username, password)
                return session, base_url, None

        return session, base_url, None

    except Exception as e:
        return None, None, 'Erreur interne'


def get_qbittorrent_torrent_file_count(client_item_id):
    """Nombre de fichiers du torrent (API torrents/files), ou None si qBittorrent n'est pas
    joignable ou ne connaît pas ce hash. Sert à reconnaître un pack (torrent à plusieurs
    fichiers) dès que le client le déclare terminé, avant que ses fichiers n'aient fini
    d'arriver en local."""
    if not client_item_id:
        return None
    try:
        config = load_qbittorrent_config()
        if not config.get('enabled'):
            return None
        session, base_url, error = create_qbittorrent_session(config)
        if error or not session:
            return None
        response = session.get(f"{base_url}/api/v2/torrents/files",
                               params={'hash': client_item_id}, timeout=8)
        response.raise_for_status()
        files = response.json()
        return len(files) if isinstance(files, list) and files else None
    except Exception:
        return None


def get_qbittorrent_torrent_files(client_item_id):
    """Fichiers réellement contenus dans le torrent (API torrents/files) : chemin relatif au
    dossier de sauvegarde et taille exacte, quels que soient le titre du résultat de
    recherche ou le nom des fichiers. Les fichiers désélectionnés (priorité 0) ne seront
    jamais téléchargés et sont écartés. None si qBittorrent n'est pas joignable ou ne
    connaît pas ce hash."""
    if not client_item_id:
        return None
    try:
        config = load_qbittorrent_config()
        if not config.get('enabled'):
            return None
        session, base_url, error = create_qbittorrent_session(config)
        if error or not session:
            return None
        response = session.get(f"{base_url}/api/v2/torrents/files",
                               params={'hash': client_item_id}, timeout=8)
        response.raise_for_status()
        files = response.json()
        if not isinstance(files, list) or not files:
            return None
        return [
            {'name': f['name'], 'size': f.get('size')}
            for f in files
            if f.get('name') and f.get('priority', 1) != 0
        ]
    except Exception:
        return None


def get_qbittorrent_torrent_names(hashes):
    """"can the clients api tell you the location of the files so it will be easier to
    match" / "we might need to setup a remote path mapping. check this if it is needed" -
    qBittorrent peut tourner sur un tout autre hôte que cette app (voir docker-compose.yml,
    cette app monte son propre /downloads, potentiellement synchronisé depuis ailleurs via
    Syncthing) : comparer des CHEMINS ABSOLUS renvoyés par son API (save_path) contre les
    chemins vus localement demanderait un mapping chemin distant <-> chemin local (comme
    Sonarr/Radarr) - PAS implémenté ici, volontairement. On ne demande à l'API que le NOM
    du torrent (une simple chaîne, pas un chemin) - qBittorrent l'utilise par défaut comme
    nom du dossier de sauvegarde, un signal fiable pour relier un dossier trouvé sur disque
    à SON téléchargement suivi sans dépendre du nom des fichiers extraits à l'intérieur
    (souvent sans aucun rapport avec le titre suivi/le nom de la série, voir
    find_active_download_destination_by_torrent_name, library/routes.py) - et qui ne
    nécessite donc AUCUN mapping de chemin, seulement une comparaison de nom de dossier.

    Un seul appel API pour tous les hashes demandés (voir son usage dans
    scan_import_directory: un scan porte sur des dizaines de fichiers, potentiellement
    plusieurs téléchargements suivis distincts - même raisonnement que
    find_active_downloads_by_client_item_ids, downloader.py, pour éviter un aller-retour
    par hash). Retourne un dict hash (minuscule) -> nom, vide si qBittorrent n'est pas
    configuré/joignable ou si aucun hash ne correspond (best-effort, ne doit jamais faire
    échouer le scan qui l'appelle)."""
    if not hashes:
        return {}
    try:
        config = load_qbittorrent_config()
        if not config.get('enabled'):
            return {}
        session, base_url, error = create_qbittorrent_session(config)
        if error or not session:
            return {}
        response = session.get(
            f"{base_url}/api/v2/torrents/info",
            params={'hashes': '|'.join(hashes)}, timeout=8
        )
        response.raise_for_status()
        names = {t['hash'].lower(): t['name'] for t in response.json() if t.get('hash') and t.get('name')}
        db_path = current_app.config.get('DATABASE')
        if db_path and names:
            conn = None
            try:
                conn = sqlite3.connect(db_path, timeout=10.0)
                conn.executemany(
                    "UPDATE active_downloads SET client_item_name = ? "
                    "WHERE client = 'qbittorrent' AND LOWER(client_item_id) = ?",
                    [(name, torrent_hash) for torrent_hash, name in names.items()],
                )
                conn.commit()
            except sqlite3.Error as exc:
                print(f"Erreur cache des noms qBittorrent: {exc}")
            finally:
                if conn:
                    conn.close()
        return names
    except Exception as e:
        print(f"Erreur récupération noms de torrents qBittorrent: {e}")
        return {}


@qbittorrent_bp.route('/remove', methods=['POST'])
def remove_torrent():
    """Supprime un torrent encore en téléchargement ("dans import ajoute l'option
    supprimer pour les fichiers en téléchargement") - avec ses données partielles
    (deleteFiles=true), un téléchargement abandonné ne laisse pas de fichier incomplet
    traîner sur disque."""
    data = request.get_json() or {}
    torrent_hash = data.get('id')
    if not torrent_hash:
        return jsonify({'success': False, 'error': 'id (hash) manquant'}), 400

    config = load_qbittorrent_config()
    if not config.get('enabled'):
        return jsonify({'success': False, 'error': "qBittorrent n'est pas activé"}), 400

    session, base_url, error = create_qbittorrent_session(config)
    if error or not session:
        return jsonify({'success': False, 'error': error or 'Connexion impossible'}), 500

    try:
        response = session.post(
            f"{base_url}/api/v2/torrents/delete",
            data={'hashes': torrent_hash, 'deleteFiles': 'true'},
            timeout=10
        )
        if response.status_code != 200:
            return jsonify({'success': False, 'error': f'HTTP {response.status_code}'}), 500
        from blueprints.library.action_history import log_download_removed
        log_download_removed('qBittorrent', torrent_hash, name=data.get('name'), skip_history=bool(data.get('skip_history')))
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': 'Erreur interne'}), 500


@qbittorrent_bp.route('/add', methods=['POST'])
def add_torrent():
    """Ajoute un torrent à qBittorrent

    Procédure:
    - Les magnet links sont envoyés directement
    - Les URLs de fichiers torrent sont téléchargées puis envoyées comme fichier
    """
    try:
        import tempfile

        config = load_qbittorrent_config()

        if not config.get('enabled', False):
            return jsonify({'success': False, 'error': 'qBittorrent n\'est pas activé'}), 400

        data = request.get_json(silent=True) or {}
        torrent_url = data.get('torrent_url') or data.get('url')

        if not torrent_url:
            return jsonify({'success': False, 'error': 'URL du torrent manquante'}), 400

        title = data.get('title') or torrent_url[:80]
        # Connus seulement si l'ajout part d'une fiche série (voir searchMissingVolume/
        # displaySearchResults côté library.js) - None en recherche libre (/search), voir
        # mark_download_pending.
        series_id = data.get('series_id')
        volume_id = data.get('volume_id')
        volume_number = data.get('volume_number')
        source = data.get('source')
        source_link = data.get('source_link')
        force_replace = bool(data.get('force_replace'))

        # Créer une session authentifiée
        session, base_url, error = create_qbittorrent_session(config)
        if error:
            return jsonify({'success': False, 'error': f"Erreur config: Erreur interne"}), 500

        # Ajouter le torrent
        api_url = f"{base_url}/api/v2/torrents/add"

        # Préparer le payload
        payload = {'paused': 'false'}  # String 'false' pour qBittorrent API
        files_to_send = None
        torrent_file_path = None

        # Ajouter la catégorie si fournie
        category = data.get('category', '').strip()
        if category:
            payload['category'] = category

        # Ajouter les tags si fournis
        tags = data.get('tags', [])
        if tags:
            if isinstance(tags, str):
                tags = [t.strip() for t in tags.split(',') if t.strip()]
            if tags:
                payload['tags'] = ','.join(tags)

        # "once you add the file to the client ask for its id so you can put in the db
        # and use it later" - calculé ICI plutôt que redemandé à qBittorrent après coup
        # (son API "add" ne renvoie jamais l'id de ce qu'elle vient d'ajouter): un magnet
        # contient déjà son hash, un .torrent permet de le calculer nous-mêmes une fois
        # téléchargé plus bas (voir torrent_hash.py) - stocké sur la ligne
        # active_downloads dès l'insertion (mark_download_pending), plus jamais retrouvé
        # par correspondance de nom pour ce téléchargement (voir
        # find_active_downloads_by_client_item_ids, downloader.py). None si non
        # déterminable (échec du téléchargement/parsing du .torrent) - le lien se fait
        # alors comme avant, par nom, au premier sondage.
        computed_client_item_id = None

        # Vérifier si c'est un magnet link
        if torrent_url.startswith('magnet:'):
            # Magnet link - envoyer directement comme URL
            payload['urls'] = torrent_url
            from torrent_hash import extract_magnet_btih
            computed_client_item_id = extract_magnet_btih(torrent_url)
        else:
            # C'est une URL de fichier torrent - télécharger le fichier
            try:
                # Télécharger le fichier torrent
                torrent_bytes = _download_torrent_bytes(torrent_url, source)

                # Un fichier torrent est un dictionnaire bencodé (« d… 4:info »). Une page web, un
                # message d'erreur ou un lien de fiche donnerait un « HTTP 415 » peu parlant de qBittorrent.
                if not (torrent_bytes[:1] == b'd' and b'4:info' in torrent_bytes[:200000]):
                    return jsonify({
                        'success': False,
                        'error': "Le lien n'est pas un fichier torrent (page web ou erreur de l'indexeur reçue "
                                 "à la place) : cette release n'a pas de lien de téléchargement direct."
                    }), 400

                # Créer un fichier temporaire
                temp_dir = tempfile.gettempdir()
                torrent_file_path = os.path.join(temp_dir, 'bullarr_torrent.torrent')

                # Écrire le fichier
                with open(torrent_file_path, 'wb') as f:
                    f.write(torrent_bytes)

                from torrent_hash import compute_torrent_info_hash
                computed_client_item_id = compute_torrent_info_hash(torrent_bytes)

                # Préparer le fichier à envoyer en multipart
                files_to_send = {
                    'torrents': ('torrent.torrent', open(torrent_file_path, 'rb'), 'application/x-bittorrent')
                }

            except requests.exceptions.Timeout:
                redacted = re.sub(r'(apikey=)[^&\s\'"]+', r'\1***', str(torrent_url))
                logging.getLogger(__name__).warning(
                    'qbittorrent/routes: timeout téléchargement torrent « %s » (%s)', title, redacted
                )
                return jsonify({
                    'success': False,
                    'error': 'Timeout lors du téléchargement du torrent'
                }), 500
            except requests.exceptions.ConnectionError as e:
                redacted = re.sub(r'(apikey=)[^&\s\'"]+', r'\1***', str(e))
                logging.getLogger(__name__).warning(
                    'qbittorrent/routes: erreur connexion torrent « %s » : %s', title, redacted
                )
                return jsonify({
                    'success': False,
                    'error': 'Impossible de télécharger le torrent depuis Prowlarr/ED2K'
                }), 500
            except requests.exceptions.HTTPError as e:
                resp = e.response
                status_code = resp.status_code if resp is not None else 500
                body = (resp.text or '').strip() if resp is not None else ''
                desc_match = re.search(r'description="([^"]+)"', body)
                detail = desc_match.group(1) if desc_match else body[:160]
                redacted = re.sub(r'(apikey=)[^&\s\'"]+', r'\1***', str(e))
                logging.getLogger(__name__).warning(
                    'qbittorrent/routes: échec téléchargement torrent « %s » (HTTP %s%s) : %s',
                    title, status_code, f' - {detail}' if detail else '', redacted,
                )
                return jsonify({
                    'success': False,
                    'error': f"Téléchargement du torrent refusé par la source (HTTP {status_code}"
                             + (f" : {detail})" if detail else ")")
                }), 500
            except Exception as e:
                redacted = re.sub(r'(apikey=)[^&\s\'"]+', r'\1***', repr(e))
                logging.getLogger(__name__).warning(
                    'qbittorrent/routes: erreur téléchargement torrent « %s » : %s', title, redacted
                )
                return jsonify({
                    'success': False,
                    'error': "Erreur lors du téléchargement du torrent: Erreur interne"
                }), 500

        # Convertir tous les paramètres en strings pour le form-data
        data_payload = {k: str(v) if not isinstance(v, str) else v for k, v in payload.items()}

        # Envoyer à qBittorrent
        try:
            if files_to_send:
                # Envoyer le fichier binaire avec les paramètres en data
                response = session.post(api_url, data=data_payload, files=files_to_send, timeout=10)
            else:
                # Envoyer comme URL (magnet)
                response = session.post(api_url, data=data_payload, timeout=10)
            # « envoie à qbittorrent ça marche pas » : le proxy nginx devant certains qBittorrent
            # hébergés (appbox) refuse tout envoi de plus de ~8 Ko par un 405 « Not Allowed »,
            # avant même qBittorrent - un .torrent d'intégrale dépasse souvent cette taille.
            # Repli : le lien magnet équivalent (même hash, mêmes trackers), qui reste petit.
            if files_to_send and response.status_code in (405, 413):
                from torrent_hash import torrent_to_magnet
                magnet = torrent_to_magnet(torrent_bytes)
                if magnet:
                    print(f"[qBittorrent Add] fichier refusé (HTTP {response.status_code}), envoi en magnet",
                          file=sys.stderr)
                    response = session.post(api_url, data={**data_payload, 'urls': magnet}, timeout=10)
        finally:
            # Fermer et supprimer le fichier temporaire
            if files_to_send and torrent_file_path:
                try:
                    files_to_send['torrents'][1].close()
                    if os.path.exists(torrent_file_path):
                        os.remove(torrent_file_path)
                except Exception as e:
                    # Best-effort: le fichier temporaire resterait juste orphelin sinon,
                    # aucune autre trace de cet échec.
                    print(f"[qBittorrent Add] Erreur suppression fichier temp: {e}", file=sys.stderr)

        if response.status_code in (200, 202):
            # qBittorrent's /add répond "Ok." (HTTP 200) même quand rien n'a été ajouté -
            # un .torrent invalide/inexploitable (ex: la réponse d'un tracker qui n'était
            # pas vraiment un fichier torrent) échoue silencieusement côté qBittorrent, sans
            # jamais remonter d'erreur HTTP. Confirmé sur deux téléchargements Prowlarr
            # restés bloqués "en cours" indéfiniment, absents du client - "this should have
            # warned of an error". On vérifie donc que le hash calculé apparaît bien dans
            # /torrents/info avant de déclarer un succès; qBittorrent traite l'ajout de
            # façon asynchrone, d'où quelques tentatives espacées plutôt qu'un seul essai
            # immédiat.
            if computed_client_item_id:
                added = False
                for attempt in range(4):
                    time.sleep(0.5 if attempt == 0 else 1)
                    try:
                        check = session.get(
                            f"{base_url}/api/v2/torrents/info",
                            params={'hashes': computed_client_item_id}, timeout=8
                        )
                        check.raise_for_status()
                        if any(t.get('hash', '').lower() == computed_client_item_id for t in check.json()):
                            added = True
                            break
                    except Exception:
                        pass
                if not added:
                    # 200 (pas un code d'erreur HTTP) volontairement: c'est un échec détecté
                    # côté app, pas une réponse d'erreur de qBittorrent - _post_to_client
                    # (missing_monitor/downloader.py) ne lit le message détaillé de `error`
                    # que sur un 200, un autre code perdrait ce détail au profit d'un
                    # générique "HTTP xxx".
                    return jsonify({
                        'success': False,
                        'error': "qBittorrent a répondu Ok. mais le torrent n'apparaît pas dans sa liste "
                                 "(fichier torrent invalide ou rejeté silencieusement)"
                    })

            from blueprints.missing_monitor.downloader import log_manual_download, mark_download_pending
            tracking_id = mark_download_pending(title, 'qbittorrent', series_id=series_id, volume_id=volume_id,
                                                 volume_number=volume_number, client_item_id=computed_client_item_id,
                                                 force_replace=force_replace)
            log_manual_download(title, 'qbittorrent', True, source=source, source_link=source_link, tracking_id=tracking_id)
            return jsonify({
                'success': True,
                'message': 'Torrent ajouté à qBittorrent'
            })
        elif response.status_code == 403:
            return jsonify({
                'success': False,
                'error': 'Accès refusé - Vérifiez les identifiants'
            }), 403
        elif response.status_code == 401:
            return jsonify({
                'success': False,
                'error': 'Non authentifié - Vérifiez vos identifiants'
            }), 401
        else:
            error_detail = response.text[:200] if response.text else 'Pas de détail'
            return jsonify({
                'success': False,
                'error': f"Erreur qBittorrent ({response.status_code}): {error_detail}"
            }), response.status_code

    except requests.exceptions.Timeout:
        return jsonify({
            'success': False,
            'error': 'Timeout: impossible de se connecter à qBittorrent'
        }), 500
    except requests.exceptions.ConnectionError:
        return jsonify({
            'success': False,
            'error': 'Impossible de se connecter à qBittorrent'
        }), 500
    except Exception as e:
        logging.getLogger(__name__).warning('qbittorrent/routes: %r', e)
        return jsonify({
            'success': False,
            'error': "Erreur interne"
        }), 500
