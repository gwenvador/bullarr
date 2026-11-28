"""Intégration Shelfmark : mot de passe chiffré, session réutilisée, recherche, Activité."""
import json
import os
import tempfile
import unittest
from unittest import mock

from flask import Flask

import encryption
from blueprints.shelfmark import client as sm_client
from blueprints.shelfmark import shelfmark_bp
from blueprints.shelfmark.routes import load_shelfmark_config, shelfmark_password


class FakeResponse:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload if payload is not None else {}
        self.content = json.dumps(self._payload).encode()

    def json(self):
        return self._payload


class FakeSession:
    instances = []

    def __init__(self):
        self.calls = []
        self.closed = False
        self.responses = []
        FakeSession.instances.append(self)

    def post(self, url, **kwargs):
        self.calls.append(('POST', url))
        return FakeResponse(200, {})

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs.get('params')))
        if self.responses:
            return self.responses.pop(0)
        return FakeResponse(200, {'releases': []})

    def close(self):
        self.closed = True


class BaseShelfmarkTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        patcher = mock.patch.object(encryption, 'ENCRYPTION_KEY_FILE', os.path.join(self.tmp, '.key'))
        patcher.start()
        self.addCleanup(patcher.stop)
        encryption.ensure_encryption_key()
        self.config_file = os.path.join(self.tmp, 'shelfmark_config.json')
        self.app = Flask(__name__)
        self.app.config['SHELFMARK_CONFIG_FILE'] = self.config_file
        self.app.config['SHELFMARK_CONFIG'] = {'enabled': True, 'base_url': 'http://sm.test', 'username': 'u', 'password': ''}
        self.app.register_blueprint(shelfmark_bp)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.addCleanup(self.ctx.pop)
        sm_client.reset_session()
        self.addCleanup(sm_client.reset_session)
        FakeSession.instances = []

    def write(self, data):
        with open(self.config_file, 'w') as f:
            json.dump(data, f)

    def saved(self):
        with open(self.config_file) as f:
            return json.load(f)


class PasswordEncryptionTests(BaseShelfmarkTest):
    def test_plaintext_password_is_migrated_on_load(self):
        self.write({'base_url': 'http://sm.test', 'username': 'u', 'password': 'pw-test'})
        config = load_shelfmark_config()
        self.assertEqual(config['password_decrypted'], 'pw-test')
        stored = self.saved()['password']
        self.assertNotEqual(stored, 'pw-test')
        self.assertTrue(encryption.looks_encrypted(stored))
        self.assertEqual(shelfmark_password(load_shelfmark_config()), 'pw-test')

    def test_get_config_never_returns_password(self):
        self.write({'base_url': 'http://sm.test', 'username': 'u', 'password': 'pw-test'})
        data = self.app.test_client().get('/api/shelfmark/config').get_json()
        self.assertIs(data['password'], True)
        self.assertNotIn('password_decrypted', data)

    def test_post_config_encrypts_new_password(self):
        self.write({'base_url': 'http://sm.test', 'username': 'u'})
        resp = self.app.test_client().post('/api/shelfmark/config', json={
            'enabled': True, 'base_url': 'http://sm.test', 'username': 'u', 'password': 'new-test'})
        self.assertTrue(resp.get_json()['success'])
        saved = self.saved()
        self.assertNotIn('password_decrypted', saved)
        self.assertEqual(encryption.decrypt(saved['password']), 'new-test')


class SessionReuseTests(BaseShelfmarkTest):
    def setUp(self):
        super().setUp()
        self.write({'base_url': 'http://sm.test', 'username': 'u', 'password': 'pw-test'})
        patcher = mock.patch.object(sm_client.requests, 'Session', FakeSession)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_login_once_for_several_calls(self):
        sm_client.clear_search_cache()
        config = load_shelfmark_config()
        sm_client.search_releases(config, 'blacksad')
        sm_client.queue_status(config)
        self.assertEqual(len(FakeSession.instances), 1)
        logins = [c for c in FakeSession.instances[0].calls if c[0] == 'POST']
        self.assertEqual(len(logins), 1)
        search = [c for c in FakeSession.instances[0].calls if c[0] == 'GET'][0]
        self.assertIn(('content', 'book_comic'), search[2])

    def test_relogin_once_on_401(self):
        config = load_shelfmark_config()
        sm_client.queue_status(config)
        FakeSession.instances[0].responses = [FakeResponse(401)]
        sm_client.queue_status(config)
        self.assertEqual(len(FakeSession.instances), 2)
        self.assertTrue(FakeSession.instances[0].closed)

    def test_cancel_404_returns_false(self):
        config = load_shelfmark_config()
        sm_client.queue_status(config)
        FakeSession.instances[0].responses = [FakeResponse(404, {'error': 'x'})]
        self.assertFalse(sm_client.cancel_download(config, 'a' * 32))


class ParseSizeTests(unittest.TestCase):
    def test_sizes(self):
        self.assertEqual(sm_client.parse_size('1KB'), 1024)
        self.assertEqual(sm_client.parse_size('56.6MB'), int(56.6 * 1024 ** 2))
        self.assertEqual(sm_client.parse_size('1,5 GB'), int(1.5 * 1024 ** 3))
        self.assertIsNone(sm_client.parse_size(None))
        self.assertEqual(sm_client.parse_size(42), 42)


class ActivityStatusTests(BaseShelfmarkTest):
    def test_status_mapping(self):
        from blueprints.activity import routes as activity_routes
        self.write({'enabled': True, 'base_url': 'http://sm.test', 'username': 'u', 'password': 'pw-test'})
        md5a, md5b, md5c = 'a' * 32, 'b' * 32, 'c' * 32
        status = {
            'downloading': {md5a: {'id': md5a, 'title': 'Tome 1', 'progress': 40, 'size': '10MB'}},
            'complete': {md5b: {'id': md5b, 'title': 'Tome 2', 'progress': 100, 'size': '5MB'}},
            'error': {md5c: {'id': md5c, 'title': 'Tome 3', 'progress': 0}},
            'queued': {},
        }
        with mock.patch.object(sm_client, 'queue_status', return_value=status):
            result = activity_routes._shelfmark_status()
        self.assertIsNone(result['error'])
        by_id = {i['id']: i for i in result['items']}
        self.assertEqual(set(by_id), {md5a, md5b})
        self.assertEqual(by_id[md5a]['progress'], 40)
        self.assertEqual(by_id[md5a]['downloaded_bytes'], 4 * 1024 ** 2)
        self.assertEqual(by_id[md5b]['progress'], 100)

    def test_disabled_returns_none(self):
        from blueprints.activity import routes as activity_routes
        self.write({'enabled': False, 'base_url': 'http://sm.test', 'username': 'u', 'password': 'pw-test'})
        self.assertIsNone(activity_routes._shelfmark_status())


class SearcherTests(BaseShelfmarkTest):
    def test_releases_mapped_to_scraper_format(self):
        from blueprints.missing_monitor.searcher import MissingVolumeSearcher
        self.write({'enabled': True, 'base_url': 'http://sm.test', 'username': 'u', 'password': 'pw-test'})
        releases = [
            {'source_id': 'D' * 32, 'title': 'Blacksad - tome 3', 'size': '52.9MB', 'format': 'pdf',
             'info_url': 'https://aa.test/md5/' + 'd' * 32},
            {'source_id': 'not-an-md5', 'title': 'x'},
        ]
        searcher = MissingVolumeSearcher.__new__(MissingVolumeSearcher)
        with mock.patch.object(sm_client, 'search_releases', return_value=releases):
            files = searcher._search_annas_via_shelfmark('blacksad')
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]['md5'], 'd' * 32)
        self.assertEqual(files[0]['format'], 'pdf')
        self.assertEqual(files[0]['size_label'], '52.9MB')
        self.assertEqual(files[0]['size'], int(52.9 * 1024 ** 2))

    def test_disabled_falls_back(self):
        from blueprints.missing_monitor.searcher import MissingVolumeSearcher
        self.write({'enabled': False, 'base_url': 'http://sm.test', 'username': 'u', 'password': 'pw-test'})
        searcher = MissingVolumeSearcher.__new__(MissingVolumeSearcher)
        self.assertIsNone(searcher._search_annas_via_shelfmark('blacksad'))

    def test_error_falls_back(self):
        from blueprints.missing_monitor.searcher import MissingVolumeSearcher
        self.write({'enabled': True, 'base_url': 'http://sm.test', 'username': 'u', 'password': 'pw-test'})
        searcher = MissingVolumeSearcher.__new__(MissingVolumeSearcher)
        with mock.patch.object(sm_client, 'search_releases', side_effect=sm_client.ShelfmarkError('down')):
            self.assertIsNone(searcher._search_annas_via_shelfmark('blacksad'))


class SearchCacheTests(unittest.TestCase):
    def setUp(self):
        sm_client.clear_search_cache()
        self.addCleanup(sm_client.clear_search_cache)

    def test_same_query_hits_shelfmark_once(self):
        calls = []
        def fake(config, query, content):
            calls.append(query)
            return [{'source_id': 'a' * 32}]
        with mock.patch.object(sm_client, '_search_releases_uncached', side_effect=fake):
            first = sm_client.search_releases({'base_url': 'http://sm.test'}, 'Thorgal')
            second = sm_client.search_releases({'base_url': 'http://sm.test'}, '  thorgal ')
        self.assertEqual(len(calls), 1)
        self.assertEqual(first, second)

    def test_errors_are_not_cached(self):
        with mock.patch.object(sm_client, '_search_releases_uncached', side_effect=sm_client.ShelfmarkError('down')):
            with self.assertRaises(sm_client.ShelfmarkError):
                sm_client.search_releases({}, 'x')
        with mock.patch.object(sm_client, '_search_releases_uncached', return_value=[]) as m:
            self.assertEqual(sm_client.search_releases({}, 'x'), [])
            self.assertEqual(m.call_count, 1)

    def test_concurrent_identical_searches_share_one_call(self):
        import threading, time
        calls = []
        def slow(config, query, content):
            calls.append(query)
            time.sleep(0.3)
            return [{'source_id': 'b' * 32}]
        results = []
        with mock.patch.object(sm_client, '_search_releases_uncached', side_effect=slow):
            threads = [threading.Thread(target=lambda: results.append(sm_client.search_releases({}, 'q'))) for _ in range(4)]
            for t in threads: t.start()
            for t in threads: t.join()
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(results), 4)


if __name__ == '__main__':
    unittest.main()
