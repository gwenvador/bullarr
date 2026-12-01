import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from blueprints.bedetheque import origins

PAGE = ('<ul class="bdt-ah-pastilles"><li class="bdt-ah-origine" title="Origine de la série">USA</li>'
        '<li class="bdt-ah-langue" title="Langue">Français</li></ul>')


class OriginParsingTest(unittest.TestCase):
    def test_parse_origin_and_kind(self):
        self.assertEqual(origins.parse_origin(PAGE), 'USA')
        self.assertEqual(origins.parse_origin('<li><label>Origine : </label>Asie</li>'), 'Asie')
        self.assertIsNone(origins.parse_origin('<html>rien</html>'))
        # Mise en page actuelle : une icône précède le libellé.
        self.assertEqual(origins.parse_origin(
            '<li title="Origine de la série"><i class="fa-solid bdt-ori bdt-ori-2" aria-hidden="true"></i> Manga</li>'),
            'Asie')
        self.assertEqual(origins.parse_origin(
            '<li title="Origine de la série"><i class="fa-solid bdt-ori bdt-ori-1"></i> Franco-Belge</li>'),
            'Europe')
        self.assertEqual(origins.origin_kind(origins.parse_origin(
            '<li title="Origine de la série"><i class="bdt-ori"></i> Manga</li>')), 'manga')
        self.assertEqual([origins.origin_kind(v) for v in ('Europe', 'USA', 'asie', 'Autre', None)],
                         ['bd', 'comics', 'manga', None, None])

    def test_new_bedetheque_labels_are_understood_everywhere(self):
        # La fiche affiche « Franco-Belge » / « Comics » / « Manga » : rattachement d'une
        # série, Nouveautés et bibliothèque doivent donner le même drapeau qu'avec Europe/USA/Asie.
        from blueprints.bedetheque.scraper import _canonical_origin
        self.assertEqual(_canonical_origin(' Franco-Belge '), 'Europe')
        self.assertEqual(_canonical_origin('Manga'), 'Asie')
        self.assertEqual(_canonical_origin('Autre'), 'Autre')
        self.assertIsNone(_canonical_origin(''))
        for label, kind in (('Franco-Belge', 'bd'), ('Comics', 'comics'), ('Manga', 'manga'), ('Europe', 'bd')):
            self.assertEqual(origins.origin_kind(label), kind)
        script = (Path(__file__).resolve().parents[1] / 'static/js/nav.js').read_text()
        self.assertIn("BEDETHEQUE_ORIGIN_KINDS['franco-belge']", script)

    def test_meta_of_owned_series_comes_from_the_library(self):
        import sqlite3, tempfile, os
        fd, db = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        self.addCleanup(os.remove, db)
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE series (bedetheque_url TEXT, manual_genre TEXT, bedetheque_genre TEXT, "
                     "manual_status TEXT, bedetheque_status TEXT, bedetheque_total_volumes INTEGER, "
                     "manual_year_start INTEGER, bedetheque_year_start INTEGER, manual_year_end INTEGER, "
                     "bedetheque_year_end INTEGER)")
        conn.execute("INSERT INTO series VALUES ('http://bedetheque.com/serie-12-BD-Exemple.html', 'Policier', "
                     "'Humour', NULL, 'Série finie', 4, NULL, 2001, NULL, 2009)")
        conn.commit()
        conn.close()
        url = 'https://www.bedetheque.com/serie-12-BD-Exemple.html'
        self.assertEqual(origins.series_meta(db, [url]), {url: {
            'genre': 'Policier', 'status': 'Série finie', 'total_volumes': 4,
            'year_start': 2001, 'year_end': 2009}})

    def test_meta_read_from_the_same_page(self):
        html = ('<div class="bdt-ah--serie"><h1><a>X</a></h1><span class="bdt-sh-genre">Aventure</span>'
                '<span class="bdt-sh-parution">Série en cours</span><ul class="bdt-ah-pastilles">'
                '<li title="Nombre de tomes">5 tomes</li><li title="Origine de la série">Franco-Belge</li></ul>'
                '<p class="bdt-ah-by">2019 - 2024</p></div>')
        self.assertEqual(origins.parse_series_meta(html), {'genre': 'Aventure', 'status': 'Série en cours',
                                                           'total_volumes': 5, 'year_start': 2019, 'year_end': 2024})
        self.assertEqual(origins.parse_series_meta('<html>rien</html>'), {})

    def test_only_bedetheque_series_urls(self):
        self.assertEqual(origins.normalize_series_url('http://bedetheque.com/serie-500-BD-Blacksad.html?x=1#y'),
                         'https://www.bedetheque.com/serie-500-BD-Blacksad.html')
        for bad in ('https://evil.example/serie-1-BD-X.html', 'https://www.bedetheque.com/BD-Album-1.html', '', None):
            self.assertIsNone(origins.normalize_series_url(bad))


class ResolveOriginsTest(unittest.TestCase):
    def setUp(self):
        # Catalogue d'origines isolé: un test ne doit jamais lire ce qu'un autre y a écrit.
        from blueprints.bedetheque import catalog_index
        self._catalog_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._catalog_tmp.cleanup)
        catalog_patch = patch.object(catalog_index, 'CATALOG_DB', os.path.join(self._catalog_tmp.name, 'catalog.db'))
        catalog_patch.start()
        self.addCleanup(catalog_patch.stop)
        origins._catalog_seeded_for.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, 'bullarr.db')
        conn = sqlite3.connect(self.db)
        conn.execute('CREATE TABLE series (id INTEGER, bedetheque_url TEXT, bedetheque_origin TEXT)')
        conn.execute("INSERT INTO series VALUES (1, 'https://www.bedetheque.com/serie-500-BD-Blacksad.html', 'Europe')")
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_library_then_cache_then_page(self):
        fetched = []

        def fetch(url):
            fetched.append(url)
            return PAGE

        urls = ['https://www.bedetheque.com/serie-500-BD-Blacksad.html',
                'https://www.bedetheque.com/serie-11312-BD-Walking-Dead.html']
        with patch.object(origins, 'ORIGIN_FETCH_INTERVAL_SECONDS', 0):
            result, pending = origins.resolve_origins(self.db, urls, fetch)
            self.assertEqual(result, {urls[0]: 'Europe', urls[1]: 'USA'})
            self.assertEqual((pending, fetched), (0, [urls[1]]))
            # Deuxième appel : tout vient de la bibliothèque et du cache
            result, pending = origins.resolve_origins(self.db, urls, fetch)
        self.assertEqual(result[urls[1]], 'USA')
        self.assertEqual(len(fetched), 1)

    def test_known_origin_without_tags_is_read_once(self):
        # Origine déjà en cache (ancienne lecture, sans tags) : la fiche est relue pour les tags,
        # signalée en attente tant qu'elle ne l'est pas, puis plus jamais.
        url = 'https://www.bedetheque.com/serie-77-BD-Ancienne.html'
        conn = sqlite3.connect(self.db)
        origins._ensure_cache(conn)
        conn.execute("INSERT INTO bedetheque_origin_cache (url, origin, fetched_at) VALUES (?, 'Europe', ?)", (url, time.time() - 100))
        conn.execute("INSERT INTO bedetheque_origin_cache (url, origin, fetched_at, meta_json) VALUES ('x', 'Europe', ?, '{}')", (time.time() - 50,))
        conn.commit()
        conn.close()
        waiting = set()
        result, pending = origins.resolve_origins(self.db, [url], None, meta_pending_out=waiting)
        self.assertEqual((result, pending, waiting), ({url: 'Europe'}, 1, {url}))
        fetched = []
        page = PAGE + '<li><label>Genre : </label><span class="style-serie">Humour</span></li>'
        with patch.object(origins, 'ORIGIN_FETCH_INTERVAL_SECONDS', 0):
            waiting = set()
            result, pending = origins.resolve_origins(self.db, [url], lambda u: fetched.append(u) or page, meta_pending_out=waiting)
            self.assertEqual((pending, waiting, fetched), (0, set(), [url]))
            origins.resolve_origins(self.db, [url], lambda u: fetched.append(u) or page)
        self.assertEqual(fetched, [url])

    def test_fetch_limit_leaves_pending(self):
        urls = [f'https://www.bedetheque.com/serie-{n}-BD-X{n}.html' for n in range(1, 6)]
        with patch.object(origins, 'ORIGIN_FETCH_INTERVAL_SECONDS', 0):
            result, pending = origins.resolve_origins(self.db, urls, lambda url: PAGE, fetch_limit=2)
        self.assertEqual((len(result), pending), (2, 3))
        result, pending = origins.resolve_origins(self.db, urls, None)
        self.assertEqual((len(result), pending), (2, 3))

    def test_page_without_origin_is_retried_after_a_month(self):
        url = 'https://www.bedetheque.com/serie-9-BD-Sans.html'
        calls = []
        with patch.object(origins, 'ORIGIN_FETCH_INTERVAL_SECONDS', 0):
            origins.resolve_origins(self.db, [url], lambda u: calls.append(u) or '<html></html>')
            origins.resolve_origins(self.db, [url], lambda u: calls.append(u) or '<html></html>')
            self.assertEqual(len(calls), 1)
            conn = sqlite3.connect(self.db)
            conn.execute('UPDATE bedetheque_origin_cache SET fetched_at = ?', (time.time() - 31 * 86400,))
            conn.commit()
            conn.close()
            origins.resolve_origins(self.db, [url], lambda u: calls.append(u) or PAGE)
        self.assertEqual(len(calls), 2)


if __name__ == '__main__':
    unittest.main()


class CatalogOriginsTest(unittest.TestCase):
    """Chaque origine lue est ajoutée au catalogue; celles déjà connues de la bibliothèque aussi."""

    def setUp(self):
        from blueprints.bedetheque import catalog_index
        self.catalog_index = catalog_index
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, 'bullarr.db')
        conn = sqlite3.connect(self.db)
        conn.execute('CREATE TABLE series (id INTEGER PRIMARY KEY, bedetheque_url TEXT, bedetheque_origin TEXT)')
        conn.execute("INSERT INTO series (bedetheque_url, bedetheque_origin) VALUES "
                     "('https://www.bedetheque.com/serie-1-BD-Alix.html', 'Franco-Belge')")
        conn.commit()
        conn.close()
        patcher = patch.object(catalog_index, 'CATALOG_DB', os.path.join(self.tmp.name, 'catalog.db'))
        patcher.start()
        self.addCleanup(patcher.stop)
        origins._catalog_seeded_for.clear()

    def test_library_origins_are_added_to_the_catalog(self):
        origins.resolve_origins(self.db, ['https://www.bedetheque.com/serie-1-BD-Alix.html'])
        self.assertEqual(self.catalog_index.get_catalog_origins(['https://www.bedetheque.com/serie-1-BD-Alix.html']),
                         {'https://www.bedetheque.com/serie-1-BD-Alix.html': 'Europe'})

    def test_page_read_is_added_to_the_catalog_and_not_read_twice(self):
        url = 'https://www.bedetheque.com/serie-2-BD-Akira.html'
        pages = []

        def fetch(u):
            pages.append(u)
            return '<li title="Origine de la série"><i class="x"></i> Manga</li>'

        origins.resolve_origins(self.db, [url], fetch)
        self.assertEqual(self.catalog_index.get_catalog_origins([url]), {url: 'Asie'})
        # Autre base (cache d'origines vide), même catalogue: plus aucune lecture réseau.
        other = os.path.join(self.tmp.name, 'other.db')
        conn = sqlite3.connect(other)
        conn.execute('CREATE TABLE series (id INTEGER PRIMARY KEY, bedetheque_url TEXT, bedetheque_origin TEXT)')
        conn.commit()
        conn.close()
        result, pending = origins.resolve_origins(other, [url], fetch)
        self.assertEqual((result, pending, len(pages)), ({url: 'Asie'}, 0, 1))

    def test_series_index_rebuild_keeps_the_origins(self):
        url = 'https://www.bedetheque.com/serie-3-BD-Blake.html'
        self.catalog_index.save_catalog_origins([(url, 'Europe')])
        conn = self.catalog_index._connect_db()
        conn.execute('DELETE FROM bedetheque_series')  # ce que fait la reconstruction de l\'index
        conn.commit()
        conn.close()
        self.assertEqual(self.catalog_index.get_catalog_origins([url]), {url: 'Europe'})


class SeriesCoverTests(unittest.TestCase):
    PAGE = ('<meta property="og:image" content="https://www.bedetheque.com/media/Couvertures/x01.jpg" />'
            '<li title="Origine de la série"><i class="bdt-ori-3"></i> Manga</li>')
    URL = 'https://www.bedetheque.com/serie-1-BD-X.html'

    def setUp(self):
        import tempfile, os
        from blueprints.bedetheque import origins
        self.origins = origins
        fd, self.db = tempfile.mkstemp(suffix='.db'); os.close(fd)
        conn = sqlite3.connect(self.db)
        conn.execute('CREATE TABLE series (id INTEGER PRIMARY KEY, bedetheque_url TEXT, bedetheque_origin TEXT)')
        conn.commit(); conn.close()
        origins._recent_fetches.clear()

    def tearDown(self):
        import os
        os.unlink(self.db)

    def test_reads_page_once_then_uses_local_file(self):
        from unittest import mock
        pages, downloads = [], []
        fetch = lambda url: pages.append(url) or self.PAGE
        download = lambda url: downloads.append(url) or 'covers/x01.jpg'
        with mock.patch.object(self.origins, '_save_to_catalog'), \
                mock.patch.object(self.origins, 'origin_fetch_limited', return_value=False):
            self.assertEqual(self.origins.series_cover(self.db, self.URL, fetch, download), ('covers/x01.jpg', False))
            self.assertEqual(self.origins.series_cover(self.db, self.URL, fetch, download), ('covers/x01.jpg', False))
        self.assertEqual(len(pages), 1)
        self.assertEqual(downloads, ['https://www.bedetheque.com/media/Couvertures/x01.jpg'])

    def test_origin_read_notes_cover_url(self):
        from unittest import mock
        with mock.patch.object(self.origins, '_save_to_catalog'), \
                mock.patch('blueprints.bedetheque.catalog_index.get_catalog_origins', return_value={}):
            self.origins.resolve_origins(self.db, [self.URL], lambda url: self.PAGE)
        calls = []
        path, _ = self.origins.series_cover(self.db, self.URL, lambda url: calls.append(url),
                                            lambda url: 'covers/x01.jpg')
        self.assertEqual(path, 'covers/x01.jpg')
        self.assertEqual(calls, [])

    def test_rejects_foreign_image_host(self):
        self.assertIsNone(self.origins.parse_cover('<meta property="og:image" content="https://evil.example/a.jpg">'))
        self.assertIsNone(self.origins.series_cover(self.db, 'https://evil.example/serie-1-BD-X.html')[0])
