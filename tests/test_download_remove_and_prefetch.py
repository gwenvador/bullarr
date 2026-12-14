import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from flask import Flask

from blueprints.library import action_history, history_fallback
from blueprints.bedetheque import origins


class DownloadRemoveHistoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, 'bullarr.db')
        conn = sqlite3.connect(self.db)
        conn.executescript('''
            CREATE TABLE series (id INTEGER PRIMARY KEY, title TEXT, bedetheque_url TEXT);
            CREATE TABLE active_downloads (
                id INTEGER PRIMARY KEY, series_id INTEGER, title TEXT, client TEXT, client_item_id TEXT
            );
            CREATE TABLE action_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT, action_type TEXT, series_id INTEGER,
                series_title TEXT, detail TEXT, success INTEGER DEFAULT 1, error TEXT, files_json TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        ''')
        conn.execute("INSERT INTO series (id, title, bedetheque_url) VALUES (42, 'Lanfeust', 'https://www.bedetheque.com/serie-42.html')")
        conn.execute("INSERT INTO active_downloads (id, series_id, title, client, client_item_id) VALUES (7, 42, 'Lanfeust T01.cbz', 'amule', 'abc123')")
        conn.commit()
        conn.close()
        self.app = Flask(__name__)
        self.app.config['DATABASE'] = self.db

    def test_log_download_removed_uses_db_title_and_series(self):
        with self.app.test_request_context('/api/emule/remove', method='POST'):
            action_history.log_download_removed('aMule', 'ABC123')
            rows = action_history.get_action_history(limit=10)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['action_type'], 'download_remove')
        self.assertEqual(rows[0]['series_id'], 42)
        self.assertEqual(rows[0]['series_title'], 'Lanfeust')
        self.assertIn('Lanfeust T01.cbz', rows[0]['detail'])
        self.assertIn('aMule', rows[0]['detail'])

    def test_log_download_removed_prefers_explicit_name(self):
        with self.app.test_request_context('/api/qbittorrent/remove', method='POST'):
            action_history.log_download_removed('qBittorrent', 'deadbeef', name='Thorgal T02.cbz')
            rows = action_history.get_action_history(limit=10)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['detail'], 'Retiré de qBittorrent : Thorgal T02.cbz')

    def test_log_download_removed_skip_history_marks_logged_without_inserting(self):
        from flask import g
        with self.app.test_request_context('/api/emule/remove', method='POST'):
            action_history.log_download_removed('aMule', 'ABC123', skip_history=True)
            self.assertTrue(getattr(g, '_history_logged', False))
            rows = action_history.get_action_history(limit=10)
        self.assertEqual(len(rows), 0)


class OriginsPrefetchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, 'bullarr.db')
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TABLE series (id INTEGER PRIMARY KEY, title TEXT, bedetheque_url TEXT)")
        conn.execute("INSERT INTO series VALUES (10, 'Nabuchodinosaure', 'https://www.bedetheque.com/serie-1202-BD-Nabuchodinosaure.html')")
        conn.commit()
        conn.close()
        with origins._prefetch_lock:
            origins._prefetch_queue.clear()
            origins._prefetch_running = False

    def test_urls_for_new_items_collects_direct_and_series_urls(self):
        items = [
            {'bedetheque_url': 'https://www.bedetheque.com/serie-1-BD-Test.html'},
            {'nouveautes_series_id': 10, 'filename': 'Nabuchodinosaure T01.cbz'},
        ]
        urls = origins.urls_for_new_items(self.db, 'ebdz', items)
        self.assertEqual(
            urls,
            [
                'https://www.bedetheque.com/serie-1-BD-Test.html',
                'https://www.bedetheque.com/serie-1202-BD-Nabuchodinosaure.html',
            ],
        )

    def test_prefetch_origins_async_queues_unique_urls_and_starts_worker(self):
        payload = [
            {'bedetheque_url': 'https://www.bedetheque.com/serie-1-BD-Test.html'},
            {'bedetheque_url': 'https://www.bedetheque.com/serie-1-BD-Test.html'},
            {'matched_bedetheque_url': 'https://www.bedetheque.com/serie-2-BD-Autre.html'},
        ]
        with mock.patch('blueprints.bedetheque.origins.threading.Thread') as thread_cls:
            added = origins.prefetch_origins_async(self.db, payload)
        self.assertEqual(added, 2)
        thread_cls.assert_called_once()
        thread_cls.return_value.start.assert_called_once()


if __name__ == '__main__':
    unittest.main()
