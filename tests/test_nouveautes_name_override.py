import os
import sqlite3
import tempfile
import unittest

from flask import Flask

import series_identity as si


class NouveautesNameOverrideTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, 'bullarr.db')
        conn = sqlite3.connect(self.db)
        conn.executescript('''
            CREATE TABLE series (
                id INTEGER PRIMARY KEY, title TEXT, ebdz_thread_id TEXT,
                ebdz_thread_url TEXT, bedetheque_url TEXT
            );
            CREATE TABLE telegram_title_overrides (
                normalized_title TEXT PRIMARY KEY, series_id INTEGER
            );
        ''')
        conn.execute("INSERT INTO series VALUES (1, 'Japon', NULL, NULL, 'https://www.bedetheque.com/serie-1.html')")
        conn.commit()
        conn.close()
        self.app = Flask(__name__)
        self.app.config['DATABASE'] = self.db
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.addCleanup(self.ctx.pop)

    def test_name_override_detaches_wrong_library_match_for_all_sources(self):
        si.save_nouveautes_name_override('rss:https://ex/1', 'Autre Série', 'https://www.bedetheque.com/serie-999.html')
        si.save_nouveautes_name_override('ebdz:12345', 'Autre Série EBDZ', 'https://www.bedetheque.com/serie-888.html')
        si.save_nouveautes_name_override('telegram:japon', 'Japon 1 an après', 'https://www.bedetheque.com/serie-777.html')

        conn = sqlite3.connect(self.db)
        matcher = si.NouveautesMatcher(conn.cursor())
        conn.close()

        self.assertEqual(matcher.series_for('rss', {'link': 'https://ex/1', 'title': 'Japon T01'}), (None, None))
        self.assertEqual(matcher.series_for('ebdz', {'thread_id': '12345', 'thread_title': 'Japon'}), (None, None))
        self.assertEqual(matcher.series_for('telegram', {'filename': 'Japon T01.cbz'}), (None, None))

        self.assertEqual(si.get_nouveautes_name_override('rss', {'link': 'https://ex/1'})['title'], 'Autre Série')
        self.assertEqual(si.get_nouveautes_name_override('ebdz', {'thread_id': '12345'})['title'], 'Autre Série EBDZ')
        self.assertEqual(si.get_nouveautes_name_override('telegram', {'filename': 'Japon T01.cbz'})['title'], 'Japon 1 an après')

    def test_clear_name_override_restores_library_match(self):
        si.save_nouveautes_name_override('rss:https://ex/2', 'Autre', '')
        si.clear_nouveautes_name_override('rss:https://ex/2')
        self.assertIsNone(si.get_nouveautes_name_override('rss', {'link': 'https://ex/2'}))


if __name__ == '__main__':
    unittest.main()
