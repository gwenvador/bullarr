"""Pack Kid Paddle : « Best of - Daddy cool » et « HS - Monsters » visent l'album précis
de la fiche (spéciaux / HS sans numéro qui partagent la même identité « vide »)."""
import json
import os
import sqlite3
import tempfile
import unittest

from flask import Flask


def _ci(title):
    return json.dumps({'title': title})


class UnnumberedAlbumTitleTest(unittest.TestCase):
    def setUp(self):
        fd, self.db = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        self.addCleanup(os.remove, self.db)
        conn = sqlite3.connect(self.db)
        conn.execute('CREATE TABLE volumes (id INTEGER PRIMARY KEY, series_id INTEGER, volume_number INTEGER, '
                     'filepath TEXT, file_size INTEGER, format TEXT, is_integral INTEGER DEFAULT 0, '
                     'integral_number INTEGER, is_hs INTEGER DEFAULT 0, hs_number INTEGER, is_episode INTEGER DEFAULT 0, '
                     'episode_number INTEGER, is_special INTEGER DEFAULT 0, special_label TEXT, is_bis INTEGER DEFAULT 0, '
                     'bis_suffix TEXT, comicinfo TEXT)')
        rows = [
            (1, 1, None, 0, None, 1, None, _ci("L'encyclo")),
            (2, 1, None, 0, None, 1, 'BO1', _ci('BO1 . Best of : Daddy cool')),
            (3, 1, None, 0, None, 1, 'BO2', _ci('BO2 . Best of : Jurassic paddle')),
            (4, 1, None, 1, None, 0, None, _ci("HS . Une semaine d'enfer !")),
            (5, 1, None, 1, None, 0, None, _ci('HS . Monsters')),
            (6, 1, None, 1, 2, 0, None, _ci('HS2 . Compil gore')),
            (7, 1, 3, 0, None, 0, None, _ci('Apocalypse Boy')),
        ]
        conn.executemany('INSERT INTO volumes (id, series_id, volume_number, is_hs, hs_number, is_special, '
                         'special_label, comicinfo) VALUES (?, ?, ?, ?, ?, ?, ?, ?)', rows)
        conn.commit()
        conn.close()
        self.app = Flask(__name__)
        self.app.config['DATABASE'] = self.db
        ctx = self.app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)

    def refine(self, parsed, filename):
        from blueprints.library.routes import refine_volume_from_album_title
        return refine_volume_from_album_title(dict(parsed), 1, filename, 'Kid Paddle')

    def find(self, parsed, filename):
        from blueprints.library.routes import _find_existing_volume_for_import
        conn = sqlite3.connect(self.db)
        try:
            row = _find_existing_volume_for_import(conn.cursor(), 1, parsed, source_name=filename)
        finally:
            conn.close()
        return row[0] if row else None

    def test_best_of_is_its_special(self):
        parsed = self.refine({'volume': None}, 'Best of - Daddy cool.pdf')
        self.assertEqual((parsed['target_volume_id'], parsed['is_special'], parsed['special_label']), (2, True, 'BO1'))
        self.assertEqual(self.find(parsed, 'Best of - Daddy cool.pdf'), 2)

    def test_unnumbered_hs_is_found_by_title(self):
        parsed = self.refine({'volume': None, 'is_hs': True}, 'HS - Monsters.pdf')
        self.assertEqual(parsed['target_volume_id'], 5)
        self.assertEqual(self.find(parsed, 'HS - Monsters.pdf'), 5)

    def test_hs_with_unknown_number_is_found_by_title(self):
        parsed = self.refine({'volume': None, 'is_hs': True, 'hs_number': 2011}, 'HS2011 - Monsters.pdf')
        self.assertEqual((parsed['target_volume_id'], parsed['hs_number']), (5, None))

    def test_known_hs_number_is_kept(self):
        parsed = self.refine({'volume': None, 'is_hs': True, 'hs_number': 2}, 'HS2 - Compil gore.pdf')
        self.assertNotIn('target_volume_id', parsed)

    def test_special_chosen_in_list_is_imported_there(self):
        parsed = {'volume': None, 'is_special': True, 'special_label': 'BO2', 'target_volume_id': 3}
        self.assertEqual(self.find(parsed, 'whatever.pdf'), 3)

    def test_hs_chosen_in_list_is_imported_there(self):
        parsed = {'volume': None, 'is_hs': True, 'hs_number': None, 'target_volume_id': 4}
        self.assertEqual(self.find(parsed, 'HS - Monsters.pdf'), 4)

    def test_unnumbered_file_with_tome_title_still_gets_its_number(self):
        parsed = self.refine({'volume': None}, 'Kid Paddle - Apocalypse Boy.pdf')
        self.assertNotIn('target_volume_id', parsed)
        self.assertEqual(parsed['volume'], 3)


if __name__ == '__main__':
    unittest.main()
