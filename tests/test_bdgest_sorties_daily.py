"""Sorties BDGest : mois lointain vide sans erreur ; mise à jour quotidienne qui relit les
séries possédées dont une sortie n'est pas encore dans la fiche."""
import json
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from flask import Flask

ALBUM_KNOWN = 'https://www.bedetheque.com/BD-Kid-Paddle-Tome-21-Zombie-or-not-to-be-527588.html'
ALBUM_NEW = 'https://www.bedetheque.com/BD-Kid-Paddle-Tome-22-Ice-scream-543576.html'


class SortiesDailyTest(unittest.TestCase):
    def setUp(self):
        fd, self.db = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        self.addCleanup(os.remove, self.db)
        conn = sqlite3.connect(self.db)
        conn.execute('CREATE TABLE series (id INTEGER PRIMARY KEY, title TEXT, bedetheque_albums TEXT)')
        conn.execute('CREATE TABLE volumes (id INTEGER PRIMARY KEY, series_id INTEGER, comicinfo TEXT)')
        conn.execute("INSERT INTO series VALUES (1, 'Kid Paddle', '[]')")
        conn.execute("INSERT INTO series VALUES (2, 'Astérix', '[]')")
        conn.execute('INSERT INTO volumes VALUES (10, 1, ?)', (json.dumps({'web': ALBUM_KNOWN}),))
        conn.commit()
        conn.close()
        self.app = Flask(__name__)
        self.app.config['DATABASE'] = self.db
        ctx = self.app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)

    def test_far_month_without_releases_is_empty_not_an_error(self):
        from blueprints.bdgest import routes
        response = mock.Mock(content=b'<html><body></body></html>')
        with mock.patch.object(routes, '_fetch_bdgest_page', return_value=response), \
                mock.patch('blueprints.bedetheque.catalog_index.get_cached_scrape', return_value=None), \
                mock.patch('blueprints.bedetheque.catalog_index.save_scrape_cache') as saved:
            self.assertEqual(routes.fetch_sorties('bd', '01/2027'), ([], False))
            saved.assert_not_called()
            with self.assertRaises(routes.EmptySortiesPage):
                routes.fetch_sorties('bd', '')

    def test_daily_update_reloads_only_series_with_unknown_album(self):
        from blueprints.bdgest import routes
        items = [{'title': 'Kid Paddle', 'url': ALBUM_KNOWN}, {'title': 'Kid Paddle', 'url': ALBUM_NEW},
                 {'title': 'Inconnue', 'url': 'https://www.bedetheque.com/BD-X-1.html'}]
        with mock.patch.object(routes, 'fetch_sorties', side_effect=lambda c, m, force_refresh=False: (items if c == 'bd' else [], False)) as fetched, \
                mock.patch('blueprints.bedetheque.routes.reload_series_albums', return_value=({'success': True, 'new_albums': ['22']}, 200)) as reload:
            self.assertEqual(routes.sorties_daily_update(), 1)
        reload.assert_called_once_with(1)
        self.assertEqual(fetched.call_count, 9)  # 3 catégories x 3 mois


class ReloadAlbumsStatsTest(unittest.TestCase):
    """Série 724 : un tome 10 ajouté par « Recharger les albums » laissait la série « complète 9/9 »."""

    def test_new_album_recomputes_series_stats(self):
        from blueprints.bedetheque import routes
        fd, db = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        self.addCleanup(os.remove, db)
        conn = sqlite3.connect(db)
        conn.execute('CREATE TABLE series (id INTEGER PRIMARY KEY, title TEXT, bedetheque_url TEXT, bedetheque_albums TEXT, '
                     'bedetheque_total_volumes INTEGER, bedetheque_updated_at TEXT)')
        conn.execute("INSERT INTO series VALUES (724, 'Le jour où', 'https://www.bedetheque.com/serie-53449-BD-Jour-ou.html', "
                     "'[]', 9, NULL)")
        conn.commit()
        conn.close()
        app = Flask(__name__)
        app.config['DATABASE'] = db
        scraper = mock.Mock()
        scraper.get_series_info.return_value = {'volumes': [{'id': '1', 'number': 10, 'title': 'Nouveau', 'url': 'u'}]}
        with app.app_context(), mock.patch.object(routes, 'BedethequeScraper', return_value=scraper), \
                mock.patch.object(routes, '_sync_bedetheque_placeholder_volumes'), \
                mock.patch('blueprints.library.scanner.LibraryScanner') as scanner:
            payload, status = routes.reload_series_albums(724)
        self.assertEqual(status, 200)
        self.assertTrue(payload['new_albums'])
        scanner.return_value.update_series_stats.assert_called_once_with(724)


if __name__ == '__main__':
    unittest.main()
