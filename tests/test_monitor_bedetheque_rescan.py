import json
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from flask import Flask

from blueprints.missing_monitor import new_file_handler as handler


class MonitorBedethequeRescanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, 'bullarr.db')
        conn = sqlite3.connect(self.db)
        conn.executescript('''
            CREATE TABLE libraries (id INTEGER PRIMARY KEY, name TEXT, path TEXT);
            CREATE TABLE series (
                id INTEGER PRIMARY KEY, library_id INTEGER, title TEXT, is_oneshot INTEGER DEFAULT 0,
                missing_volumes TEXT DEFAULT '[]', bedetheque_url TEXT,
                manual_complete_override INTEGER DEFAULT 0, bedetheque_complete INTEGER DEFAULT 0,
                bedetheque_complete_reason TEXT DEFAULT '', bedetheque_total_volumes INTEGER DEFAULT 0
            );
            CREATE TABLE missing_volume_monitor (series_id INTEGER PRIMARY KEY, enabled INTEGER DEFAULT 1);
            CREATE TABLE volumes (
                id INTEGER PRIMARY KEY, series_id INTEGER, volume_number INTEGER, is_bis INTEGER DEFAULT 0,
                is_integral INTEGER DEFAULT 0, integral_number INTEGER, is_hs INTEGER DEFAULT 0, hs_number INTEGER,
                is_episode INTEGER DEFAULT 0, episode_number INTEGER, is_special INTEGER DEFAULT 0, special_label TEXT,
                filepath TEXT, file_size INTEGER, resolution TEXT, format TEXT, comicinfo TEXT,
                contained_volumes TEXT
            );
            CREATE TABLE active_downloads (
                id INTEGER PRIMARY KEY, series_id INTEGER, volume_number INTEGER, status TEXT,
                is_hs INTEGER DEFAULT 0, hs_number INTEGER, is_integral INTEGER DEFAULT 0,
                integral_number INTEGER, is_episode INTEGER DEFAULT 0, episode_number INTEGER
            );
            CREATE TABLE action_history (
                id INTEGER PRIMARY KEY, action_type TEXT, series_id INTEGER, series_title TEXT,
                detail TEXT, success INTEGER, error TEXT, files_json TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
        ''')
        conn.execute("INSERT INTO libraries (id, name, path) VALUES (1, 'BD', '/BD')")
        # Série 10 : surveillée, T01 possédé, T02 déjà connu manquant, T03 pas encore sur la fiche Bédéthèque locale
        conn.execute(
            "INSERT INTO series (id, library_id, title, missing_volumes, bedetheque_url) "
            "VALUES (10, 1, 'Lanfeust', '[2]', 'https://www.bedetheque.com/serie-10.html')"
        )
        conn.execute("INSERT INTO missing_volume_monitor (series_id, enabled) VALUES (10, 1)")
        conn.execute("INSERT INTO volumes (id, series_id, volume_number, filepath) VALUES (101, 10, 1, '/BD/Lanfeust/T01.cbz')")
        conn.execute("INSERT INTO volumes (id, series_id, volume_number, filepath) VALUES (102, 10, 2, NULL)")

        # Série 20 : NON surveillée, T01 possédé, T02 pas encore connu
        conn.execute(
            "INSERT INTO series (id, library_id, title, missing_volumes, bedetheque_url) "
            "VALUES (20, 1, 'Thorgal', '[]', 'https://www.bedetheque.com/serie-20.html')"
        )
        conn.execute("INSERT INTO volumes (id, series_id, volume_number, filepath) VALUES (201, 20, 1, '/BD/Thorgal/T01.cbz')")
        conn.commit()
        conn.close()

        handler._RECENT_BEDETHEQUE_RELOADS.clear()
        app = Flask(__name__)
        app.config['DATABASE'] = self.db
        self.ctx = app.app_context()
        self.ctx.push()
        self.addCleanup(self.ctx.pop)

    def _run(self, items, reload_side_effect):
        monitor_cfg = {
            'monitor_missing_volumes': {'enabled': True, 'action': 'download'},
            'quality_upgrade': {'enabled': False, 'min_size_increase_percent': 20},
        }
        with mock.patch('blueprints.missing_monitor.routes.load_monitor_config', return_value=monitor_cfg), \
                mock.patch('blueprints.missing_monitor.downloader.get_pending_download_state_for_series', return_value=(False, set())), \
                mock.patch('blueprints.missing_monitor.downloader.MissingVolumeDownloader.send_torrent_download', return_value=(True, 'ok')) as send_dl, \
                mock.patch('blueprints.bedetheque.routes.reload_series_albums', side_effect=reload_side_effect) as reload_mock:
            stats = handler.process_new_monitor_files('ebdz', items)
        return stats, send_dl, reload_mock

    def test_unknown_tome_on_monitored_series_rescans_and_downloads(self):
        def add_tome_3(series_id):
            conn = sqlite3.connect(self.db)
            conn.execute('INSERT INTO volumes (series_id, volume_number, filepath) VALUES (?, 3, NULL)', (series_id,))
            conn.execute("UPDATE series SET missing_volumes = '[2, 3]' WHERE id = ?", (series_id,))
            conn.commit()
            conn.close()
            return {'success': True, 'new_albums': ['T3 - Nouvel album']}, 200

        item = {
            'filename': 'Lanfeust T03.cbz',
            'link': 'ed2k://file/t3',
            'thread_url': 'https://ebdz.net/forum/showthread.php?tid=1',
            'nouveautes_series_id': 10,
            'nouveautes_match': 'exact',
        }
        stats, send_dl, reload_mock = self._run([item], add_tome_3)
        reload_mock.assert_called_once_with(10)
        send_dl.assert_called_once()
        self.assertEqual(stats['metadata_refreshed'], 1)
        self.assertEqual(stats['downloads_sent'], 1)

    def test_already_owned_tome_does_not_rescan(self):
        item = {
            'filename': 'Lanfeust T01.cbz',
            'link': 'ed2k://file/t1',
            'nouveautes_series_id': 10,
            'nouveautes_match': 'exact',
        }
        stats, send_dl, reload_mock = self._run([item], lambda sid: ({'success': True, 'new_albums': []}, 200))
        reload_mock.assert_not_called()
        send_dl.assert_not_called()
        self.assertEqual(stats['metadata_refreshed'], 0)

    def test_already_missing_tome_does_not_rescan(self):
        item = {
            'filename': 'Lanfeust T02.cbz',
            'link': 'ed2k://file/t2',
            'nouveautes_series_id': 10,
            'nouveautes_match': 'exact',
        }
        stats, send_dl, reload_mock = self._run([item], lambda sid: ({'success': True, 'new_albums': []}, 200))
        reload_mock.assert_not_called()
        send_dl.assert_called_once()
        self.assertEqual(stats['downloads_sent'], 1)

    def test_unknown_tome_absent_on_bedetheque_respects_cooldown_and_skips_download(self):
        items = [
            {'filename': 'Lanfeust T04.cbz', 'link': 'ed2k://file/t4a', 'nouveautes_series_id': 10, 'nouveautes_match': 'exact'},
            {'filename': 'Lanfeust T04 (v2).cbz', 'link': 'ed2k://file/t4b', 'nouveautes_series_id': 10, 'nouveautes_match': 'exact'},
        ]
        stats, send_dl, reload_mock = self._run(items, lambda sid: ({'success': True, 'new_albums': []}, 200))
        reload_mock.assert_called_once_with(10)
        send_dl.assert_not_called()
        self.assertEqual(stats['downloads_sent'], 0)
        self.assertEqual(stats['metadata_refreshed'], 0)

    def test_unknown_tome_on_unmonitored_series_rescans_without_downloading(self):
        def add_tome_2(series_id):
            conn = sqlite3.connect(self.db)
            conn.execute('INSERT INTO volumes (series_id, volume_number, filepath) VALUES (?, 2, NULL)', (series_id,))
            conn.execute("UPDATE series SET missing_volumes = '[2]' WHERE id = ?", (series_id,))
            conn.commit()
            conn.close()
            return {'success': True, 'new_albums': ['T2 - Suite']}, 200

        item = {
            'filename': 'Thorgal T02.cbz',
            'link': 'ed2k://file/thorgal2',
            'nouveautes_series_id': 20,
            'nouveautes_match': 'exact',
        }
        stats, send_dl, reload_mock = self._run([item], add_tome_2)
        reload_mock.assert_called_once_with(20)
        send_dl.assert_not_called()
        self.assertEqual(stats['metadata_refreshed'], 1)
        self.assertEqual(stats['downloads_sent'], 0)

    def test_unknown_hs_on_monitored_series_rescans_and_downloads(self):
        def add_hs(series_id):
            conn = sqlite3.connect(self.db)
            conn.execute(
                'INSERT INTO volumes (series_id, is_hs, hs_number, filepath, comicinfo) VALUES (?, 1, 2026, NULL, ?)',
                (series_id, json.dumps({'title': 'HS2026 . Special'})),
            )
            conn.commit()
            conn.close()
            return {'success': True, 'new_albums': ['HS2026 - Special']}, 200

        item = {
            'filename': 'Lanfeust HS2026 - Special.cbz',
            'link': 'ed2k://file/hs2026',
            'nouveautes_series_id': 10,
            'nouveautes_match': 'exact',
        }
        stats, send_dl, reload_mock = self._run([item], add_hs)
        reload_mock.assert_called_once_with(10)
        send_dl.assert_called_once()
        self.assertEqual(stats['metadata_refreshed'], 1)
        self.assertEqual(stats['downloads_sent'], 1)

    def test_unconfirmed_approx_match_does_not_rescan(self):
        item = {
            'filename': 'Autre Serie T03.cbz',
            'link': 'ed2k://file/other',
            'nouveautes_series_id': 10,
            'nouveautes_match': 'approx',
        }
        stats, send_dl, reload_mock = self._run([item], lambda sid: ({'success': True, 'new_albums': ['T3']}, 200))
        reload_mock.assert_not_called()
        send_dl.assert_not_called()


if __name__ == '__main__':
    unittest.main()
