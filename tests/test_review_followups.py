"""Suites de la revue de code : TLS, chiffrement, connexions SQLite, scanner, EBDZ."""
import json
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from flask import Flask

import encryption
from network_safety import tls_verify


class TlsVerifyTests(unittest.TestCase):
    def test_default_is_verified(self):
        self.assertTrue(tls_verify({}))
        self.assertTrue(tls_verify(None))
        self.assertTrue(tls_verify({'verify_ssl': True}))

    def test_only_explicit_false_disables(self):
        self.assertFalse(tls_verify({'verify_ssl': False}))
        self.assertTrue(tls_verify({'verify_ssl': 0}))


class EncryptedConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        key_file = os.path.join(self.tmp, '.encryption_key')
        patcher = mock.patch.object(encryption, 'ENCRYPTION_KEY_FILE', key_file)
        patcher.start()
        self.addCleanup(patcher.stop)
        encryption.ensure_encryption_key()
        self.config_file = os.path.join(self.tmp, 'client.json')

    def _saved(self):
        with open(self.config_file) as f:
            return json.load(f)

    def test_plaintext_in_decrypted_field_is_encrypted(self):
        self.assertTrue(encryption.save_encrypted_json_config(self.config_file, {'password_decrypted': 'secret'}))
        saved = self._saved()
        self.assertNotIn('password_decrypted', saved)
        self.assertEqual(encryption.decrypt(saved['password']), 'secret')
        self.assertEqual(os.stat(self.config_file).st_mode & 0o777, 0o600)

    def test_already_encrypted_value_is_not_encrypted_again(self):
        token = encryption.encrypt('secret')
        encryption.save_encrypted_json_config(self.config_file, {'password': token})
        self.assertEqual(self._saved()['password'], token)

    def test_undecryptable_token_is_kept_as_is(self):
        from cryptography.fernet import Fernet
        foreign = Fernet(Fernet.generate_key()).encrypt(b'secret').decode()
        self.assertTrue(encryption.looks_encrypted(foreign))
        encryption.save_encrypted_json_config(self.config_file, {'password': foreign})
        self.assertEqual(self._saved()['password'], foreign)

    def test_plaintext_in_secret_field_is_encrypted(self):
        self.assertFalse(encryption.looks_encrypted('hunter2'))
        encryption.save_encrypted_json_config(self.config_file, {'password': 'hunter2'})
        self.assertEqual(encryption.decrypt(self._saved()['password']), 'hunter2')

    def test_no_temp_file_left(self):
        encryption.save_encrypted_json_config(self.config_file, {'enabled': True})
        self.assertEqual(sorted(os.listdir(self.tmp)), ['.encryption_key', 'client.json'])


class SqliteRequestGuardTests(unittest.TestCase):
    def setUp(self):
        import db_request_guard
        self.guard = db_request_guard
        self.app = Flask('guard-test')
        db_request_guard.install(self.app)
        self.db = os.path.join(tempfile.mkdtemp(), 'g.db')
        self.leaked = []

        @self.app.route('/leak')
        def leak():
            conn = sqlite3.connect(self.db)
            conn.execute('CREATE TABLE IF NOT EXISTS t (x)')
            self.leaked.append(conn)
            raise RuntimeError('boom')

        @self.app.route('/clean')
        def clean():
            conn = sqlite3.connect(self.db)
            conn.close()
            self.leaked.append(conn)
            return 'ok'

    def test_connection_left_open_by_exception_is_closed(self):
        self.app.config['PROPAGATE_EXCEPTIONS'] = False
        self.app.test_client().get('/leak')
        with self.assertRaises(sqlite3.ProgrammingError):
            self.leaked[0].execute('SELECT 1')

    def test_closed_connection_is_ignored(self):
        self.assertEqual(self.app.test_client().get('/clean').status_code, 200)

    def test_outside_request_untracked(self):
        conn = sqlite3.connect(':memory:')
        self.assertIs(type(conn), sqlite3.Connection)
        conn.close()


class ScannerInitOnceTests(unittest.TestCase):
    def test_init_database_runs_once_per_file(self):
        from blueprints.library import scanner as scanner_module
        db = os.path.join(tempfile.mkdtemp(), 'lib.db')
        with mock.patch.object(scanner_module.LibraryScanner, 'init_database',
                               autospec=True, side_effect=lambda self: sqlite3.connect(self.db_path).close()) as init:
            scanner_module.LibraryScanner(db)
            scanner_module.LibraryScanner(db)
            scanner_module.LibraryScanner(db)
        self.assertEqual(init.call_count, 1)


class EbdzTermMatchTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.executescript('''
            CREATE TABLE ed2k_links (id INTEGER PRIMARY KEY, volume INTEGER, thread_url TEXT, thread_id TEXT,
                thread_title TEXT, filename TEXT, thread_title_normalized TEXT, filename_normalized TEXT, removed_at TEXT);
            CREATE VIRTUAL TABLE ed2k_links_fts USING fts5(thread_title_normalized, filename_normalized,
                content='ed2k_links', content_rowid='id', tokenize='trigram');
        ''')
        rows = [
            (1, 1, 'u1', 't1', 'Blacksad', 'blacksad 01.cbz', 'blacksad', 'blacksad 01 cbz', None),
            (2, 2, 'u1', 't1', 'Blacksad', 'blacksad 02.cbz', 'blacksad', 'blacksad 02 cbz', '2026-01-01'),
            (3, 1, 'u2', 't2', 'Le Monde de Ok', 'ok 01.cbz', 'le monde de ok', 'ok 01 cbz', None),
        ]
        self.conn.executemany('INSERT INTO ed2k_links VALUES (?,?,?,?,?,?,?,?,?)', rows)
        self.conn.execute("INSERT INTO ed2k_links_fts(ed2k_links_fts) VALUES('rebuild')")

    def _match(self, terms, active=''):
        from blueprints.library.routes import _ebdz_rows_matching_terms
        return _ebdz_rows_matching_terms(self.conn.cursor(), terms, active)

    def test_substring_match_through_fts(self):
        self.assertEqual([r[2] for r in self._match(['acksa'])], ['t1', 't1'])

    def test_removed_links_filtered(self):
        self.assertEqual(len(self._match(['blacksad'], ' AND removed_at IS NULL')), 1)

    def test_short_term_uses_substring(self):
        self.assertEqual({r[2] for r in self._match(['ok'])}, {'t2'})

    def test_empty_term_returns_none(self):
        self.assertIsNone(self._match(['']))


if __name__ == '__main__':
    unittest.main()
