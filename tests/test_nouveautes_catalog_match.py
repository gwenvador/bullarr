"""Nouveautés : un matching approximatif est tranché par la fiche Bédéthèque la plus précise
(« Japon.1.An.Apres… » n'est pas la série « Japon »), comme « Créer une nouvelle série »."""
import sqlite3
import unittest
from unittest import mock

from flask import Flask

CATALOG = [
    {'title': 'Japon', 'url': 'https://www.bedetheque.com/serie-12699-BD-Japon.html'},
    {'title': 'Japon 1 an après', 'url': 'https://www.bedetheque.com/serie-32801-BD-Japon-1-an-apres.html'},
    {'title': 'Undertaker', 'url': 'https://www.bedetheque.com/serie-45299-BD-Undertaker.html'},
    {'title': 'Undertaker (en portugais)', 'url': 'https://www.bedetheque.com/serie-73176-BD-Undertaker-en-portugais.html'},
    {'title': 'Natacha', 'url': 'https://www.bedetheque.com/serie-204-BD-Natacha.html'},
    {'title': 'Natacha (Intégrale)', 'url': 'https://www.bedetheque.com/serie-1-BD-Natacha-Integrale.html'},
    {'title': "Adoption (L') / Une histoire d'adoption", 'url': 'https://www.bedetheque.com/serie-51752-BD-Adoption-Une-histoire-d-adoption.html'},
]


def fake_catalog(query, limit=30):
    words = query.lower().split()
    return [r for r in CATALOG if words and words[0][:4] in r['title'].lower()]


class CatalogArbitrationTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.execute('CREATE TABLE series (id INTEGER PRIMARY KEY, title TEXT, ebdz_thread_id TEXT, '
                          'ebdz_thread_url TEXT, bedetheque_url TEXT)')
        self.conn.executemany('INSERT INTO series (id, title, bedetheque_url) VALUES (?, ?, ?)', [
            (1, 'Japon', CATALOG[0]['url']),
            (2, 'Undertaker', CATALOG[2]['url']),
            (3, 'Natacha', CATALOG[4]['url']),
            (4, 'Natacha (Intégrale)', CATALOG[5]['url']),
            (5, "L'adoption / Une histoire d'adoption", CATALOG[6]['url']),
        ])
        self.app = Flask(__name__)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.addCleanup(self.ctx.pop)

    def match(self, title, catalog=fake_catalog):
        from series_identity import NouveautesMatcher
        with mock.patch('blueprints.bedetheque.catalog_index.search_catalog_index', side_effect=catalog), \
                mock.patch('blueprints.ebdz.routes._load_rss_match_overrides', return_value={}):
            return NouveautesMatcher(self.conn.cursor()).series_for('rss', {'title': title})

    def test_more_precise_fiche_not_in_library(self):
        self.assertEqual(self.match('Japon.1.An.Apres.8.Regards.Sur.Le.Drame.Collectif.2012.FR.[CBZ]-NOTAG'),
                         (None, None))

    def test_fiche_with_words_missing_from_the_name_is_ignored(self):
        series_id, _how = self.match('Undertaker.Dorison.Meyer.T02.2015.FR.[CBZ]-TONER')
        self.assertEqual(series_id, 2)

    def test_more_precise_fiche_in_library(self):
        self.assertEqual(self.match('Natacha.Walthery.Integrale.T06.2020.FR.[CBZ]-PRiNTER'), (4, 'exact'))

    def test_no_title_match_but_fiche_of_an_owned_series(self):
        # Titre de la bibliothèque introuvable dans le nom, mais la fiche Bédéthèque est la sienne.
        self.assertEqual(self.match('Adoption.Une.Histoire.D.Adoption.T03.Wajdi.Zidrou.Monin.2021.FR.[CBZ]'),
                         (5, 'catalog'))

    def test_without_local_index_the_title_match_stays(self):
        series_id, how = self.match('Japon.1.An.Apres.8.Regards.Sur.Le.Drame.Collectif.2012.FR.[CBZ]-NOTAG',
                                    catalog=lambda q, limit=30: None)
        self.assertEqual((series_id, how), (1, 'approx'))


if __name__ == '__main__':
    unittest.main()
