import json
import os
from urllib.parse import urlparse

import requests
from flask import current_app, jsonify, request

from error_utils import error_message

from encryption import decrypt, looks_encrypted, save_encrypted_json_config

from . import shelfmark_bp


def shelfmark_password(config):
    """Mot de passe en clair pour l'appel à Shelfmark (jamais renvoyé au navigateur)."""
    if config.get('password_decrypted'):
        return config['password_decrypted']
    value = config.get('password') or ''
    if value and looks_encrypted(value):
        return decrypt(value) or ''
    return value


def save_shelfmark_config(config):
    path = current_app.config['SHELFMARK_CONFIG_FILE']
    return save_encrypted_json_config(path, config, secret_field='password', client_label='Shelfmark')


def load_shelfmark_config():
    """Défauts de config.py + fichier sauvegardé, mot de passe déchiffré dans
    `password_decrypted`. Un ancien mot de passe resté en clair dans le fichier est
    rechiffré au premier chargement."""
    path = current_app.config['SHELFMARK_CONFIG_FILE']
    config = current_app.config['SHELFMARK_CONFIG'].copy()
    if not os.path.exists(path):
        return config
    with open(path, encoding='utf-8') as handle:
        saved = json.load(handle)
    config.update(saved)
    stored = saved.get('password') or ''
    if stored and not looks_encrypted(stored):
        try:
            save_shelfmark_config(saved)
        except Exception as exc:
            print(f'Erreur chiffrement mot de passe Shelfmark: {exc}')
    password = shelfmark_password(config)
    if password:
        config['password_decrypted'] = password
    return config


@shelfmark_bp.route('/config', methods=['GET', 'POST'])
def shelfmark_config():
    if request.method == 'GET':
        config = load_shelfmark_config()
        config.pop('password_decrypted', None)
        return jsonify({**config, 'password': bool(config.get('password'))})
    data = request.get_json(silent=True) or {}
    base_url = str(data.get('base_url') or '').strip().rstrip('/')
    parsed = urlparse(base_url)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        return jsonify({'success': False, 'error': 'URL Shelfmark invalide'}), 400
    config = load_shelfmark_config()
    config['enabled'] = bool(data.get('enabled', config.get('enabled', False)))
    config['base_url'] = base_url
    config['username'] = str(data.get('username') or '').strip()
    if data.get('password'):
        config['password_decrypted'] = str(data['password'])
    if not save_shelfmark_config(config):
        return jsonify({'success': False, 'error': 'Sauvegarde impossible'}), 500
    from .client import reset_session
    reset_session()
    return jsonify({'success': True})


@shelfmark_bp.route('/test', methods=['POST'])
def shelfmark_test():
    config = load_shelfmark_config()
    data = request.get_json(silent=True) or {}
    base_url = str(data.get('base_url') or config.get('base_url') or '').strip().rstrip('/')
    username = str(data.get('username') or config.get('username') or '').strip()
    password = str(data.get('password') or shelfmark_password(config) or '')
    try:
        with requests.Session() as session:
            response = session.post(
                f'{base_url}/api/auth/login',
                json={'username': username, 'password': password, 'remember_me': False},
                timeout=15,
            )
            if response.status_code >= 400:
                return jsonify({'success': False, 'error': f'Connexion refusée (HTTP {response.status_code})'}), 400
        return jsonify({'success': True})
    except requests.RequestException:
        return jsonify({'success': False, 'error': 'Erreur interne'}), 400


@shelfmark_bp.route('/remove', methods=['POST'])
def shelfmark_remove():
    """Annule un téléchargement Shelfmark (id = identifiant de tâche, le md5 Anna)."""
    from .client import ShelfmarkError, cancel_download

    data = request.get_json(silent=True) or {}
    task_id = str(data.get('id') or '').strip()
    if not task_id:
        return jsonify({'success': False, 'error': 'id manquant'}), 400
    config = load_shelfmark_config()
    if not config.get('enabled', False):
        return jsonify({'success': False, 'error': 'Shelfmark est désactivé'}), 409
    try:
        if not cancel_download(config, task_id):
            return jsonify({'success': False, 'error': 'Téléchargement introuvable dans Shelfmark'}), 404
    except ShelfmarkError as exc:
        return jsonify({'success': False, 'error': error_message(exc)}), 502
    return jsonify({'success': True})
