"""Extension Chrome Bédéthèque : POST /api/requests/albums donne l'état de la série et de
chaque album affiché (possédé, manquant, demandé), pour un admin comme pour un lecteur."""
import json
import os
import sqlite3
import tempfile
import unittest

from config import Config

SERIE = 'https://www.bedetheque.com/serie-910-BD-Kid-Paddle.html'
T1 = 'https://www.bedetheque.com/BD-Kid-Paddle-Tome-1-Jeux-de-vilains-3971.html'
T21 = 'https://www.bedetheque.com/BD-Kid-Paddle-Tome-21-Zombie-or-not-to-be-527588.html'
BO1 = 'https://www.bedetheque.com/BD-Kid-Paddle-BO1-Best-of-Daddy-cool-450000.html'


def ci(title, web):
    return json.dumps({'title': title, 'web': web})


class ExtensionAlbumsTest(unittest.TestCase):
    def setUp(self):
        os.makedirs('data', exist_ok=True)
        fd, self.db_path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        fd, self.oidc_path = tempfile.mkstemp(suffix='.json')
        os.close(fd)
        Config._init_database(self.db_path)
        from blueprints.library.scanner import LibraryScanner
        LibraryScanner(self.db_path)
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO libraries (id, name, path, is_default) VALUES (1, 'BD', '/BD', 1)")
        conn.execute("INSERT INTO series (id, library_id, title, path, bedetheque_url, total_volumes, missing_volumes) "
                     "VALUES (10, 1, 'Kid Paddle', '/BD/KP', ?, 3, '[21]')", (SERIE,))
        conn.execute("INSERT INTO volumes (id, series_id, volume_number, filename, filepath, comicinfo) "
                     "VALUES (100, 10, 1, 'a.cbz', '/BD/KP/a.cbz', ?)", (ci('Jeux de vilains', T1),))
        conn.execute("INSERT INTO volumes (id, series_id, volume_number, comicinfo) VALUES (101, 10, 21, ?)",
                     (ci('Zombie or not to be', T21),))
        conn.execute("INSERT INTO volumes (id, series_id, is_special, special_label, comicinfo) "
                     "VALUES (102, 10, 1, 'BO1', ?)", (ci('BO1 . Best of : Daddy cool', SERIE),))
        conn.commit()
        conn.close()
        from app import create_app
        self.app = create_app()
        self.app.config.update(DATABASE=self.db_path, TESTING=True, OIDC_CONFIG_FILE=self.oidc_path)
        with open(self.oidc_path, 'w') as handle:
            json.dump({'mode': 'oidc', 'issuer': 'https://id.example', 'client_id': 'x',
                       'admin_group': 'bullarr-admins'}, handle)
        self.client = self.app.test_client()

    def tearDown(self):
        os.remove(self.db_path)
        os.remove(self.oidc_path)

    def login(self, sub, groups=()):
        user = {'sub': sub, 'name': sub.title(), 'groups': list(groups), 'auth_method': 'oidc'}
        with self.app.test_request_context():
            from blueprints.auth.roles import record_login
            record_login(user)
        with self.client.session_transaction() as sess:
            sess['user'] = user
            sess['csrf_token'] = 'tok'

    def lookup(self, series_url=SERIE, albums=()):
        return self.client.post('/api/requests/albums', headers={'X-CSRF-Token': 'tok'},
                                json={'series_url': series_url, 'albums': list(albums)})

    def test_albums_owned_missing_and_special(self):
        self.login('alice', ['bullarr-admins'])
        data = self.lookup(SERIE.replace('.html', '__10000.html'), [
            {'url': T1, 'name': '1. Jeux de vilains'},
            {'url': T21 + '#x', 'name': '21. Zombie or not to be'},
            {'url': BO1, 'name': 'BO1. Best of : Daddy cool'},
            {'url': 'https://www.bedetheque.com/BD-Kid-Paddle-Tome-99-X-1.html', 'name': '99. Inconnu'},
        ]).get_json()
        self.assertEqual(data['series']['series_id'], 10)
        # total_volumes = possédés (3) ; le bandeau affiche possédés / (possédés + manquants).
        self.assertEqual((data['series']['owned'], data['series']['total']), (3, 4))
        self.assertTrue(data['can_add'])
        self.assertEqual(data['albums'][T1]['owned'], True)
        self.assertEqual((data['albums'][T21]['volume_id'], data['albums'][T21]['owned']), (101, False))
        self.assertEqual(data['albums'][BO1]['volume_id'], 102)
        self.assertEqual(len(data['albums']), 3)

    def test_reader_sees_requested_volume(self):
        self.login('bob')
        created = self.client.post('/api/requests', headers={'X-CSRF-Token': 'tok'},
                                   json={'series_id': 10, 'volume_id': 101}).get_json()
        self.assertEqual(created['status'], 'pending')
        data = self.lookup(albums=[{'url': T21, 'name': '21. Zombie or not to be'}]).get_json()
        self.assertFalse(data['can_add'])
        self.assertEqual(data['albums'][T21]['requested'], 'pending')

    def test_unknown_series_and_pending_request(self):
        self.login('bob')
        other = 'https://www.bedetheque.com/serie-59-BD-Asterix.html'
        self.assertEqual(self.lookup(other).get_json()['series'], {'state': 'absent'})
        self.client.post('/api/requests', headers={'X-CSRF-Token': 'tok'}, json={'url': other, 'title': 'Astérix'})
        self.assertEqual(self.lookup(other).get_json()['series'], {'state': 'pending'})

    def test_rejects_non_bedetheque_url(self):
        self.login('alice', ['bullarr-admins'])
        self.assertEqual(self.lookup('https://example.com/serie-1-x.html').status_code, 400)

    def test_new_album_is_reloaded_then_searched(self):
        from unittest import mock
        self.login('alice', ['bullarr-admins'])
        t22 = 'https://www.bedetheque.com/BD-Kid-Paddle-Tome-22-Ice-scream-543576.html'

        def reload(series_id):
            conn = sqlite3.connect(self.db_path)
            conn.execute("INSERT INTO volumes (id, series_id, volume_number, comicinfo) VALUES (103, ?, 22, ?)",
                         (series_id, ci('Ice scream', t22)))
            conn.commit()
            conn.close()
            return {'success': True, 'new_albums': ['22']}, 200

        with mock.patch('blueprints.bedetheque.routes.reload_series_albums', side_effect=reload) as reloaded, \
                mock.patch('blueprints.library.book_requests._start_volume_search', return_value=(True, None)) as search:
            data = self.client.post('/api/requests/album', headers={'X-CSRF-Token': 'tok'},
                                    json={'series_url': SERIE, 'url': t22, 'name': '22. Ice scream'}).get_json()
        self.assertEqual((data['status'], data['volume_id']), ('searching', 103))
        reloaded.assert_called_once_with(10)
        search.assert_called_once()

    def test_known_album_is_requested_without_reload(self):
        from unittest import mock
        self.login('bob')
        with mock.patch('blueprints.bedetheque.routes.reload_series_albums') as reloaded:
            data = self.client.post('/api/requests/album', headers={'X-CSRF-Token': 'tok'},
                                    json={'series_url': SERIE, 'url': T21, 'name': '21. Zombie or not to be'}).get_json()
        self.assertEqual((data['status'], data['volume_id']), ('pending', 101))
        reloaded.assert_not_called()


if __name__ == '__main__':
    unittest.main()
