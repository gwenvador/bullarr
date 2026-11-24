import sqlite3
import unittest

from volume_coverage import contained_volume_numbers, parse_contained_numbers
from blueprints.missing_monitor.new_file_handler import _drop_contained_volumes, _placeholder_missing_volumes


class VolumeContainsTest(unittest.TestCase):
    """Un fichier Tome 1 qui regroupe les tomes 1 à 3 : les tomes 2 et 3 sont possédés."""

    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.cur = self.conn.cursor()
        self.cur.execute('''CREATE TABLE volumes (id INTEGER PRIMARY KEY, series_id INTEGER, volume_number INTEGER,
            filepath TEXT, filesystem_present INTEGER, is_integral INTEGER DEFAULT 0, is_hs INTEGER DEFAULT 0,
            is_episode INTEGER DEFAULT 0, contains_volumes TEXT)''')
        self.cur.executemany('INSERT INTO volumes (series_id, volume_number, filepath, contains_volumes) VALUES (?,?,?,?)', [
            (1, 1, '/BD/s/T01.cbz', '[2, 3]'),
            (1, 2, None, None),
            (1, 3, None, None),
            (1, 4, None, None),
        ])

    def test_parse_ignores_invalid_values(self):
        self.assertEqual(parse_contained_numbers('[2, "3", "x"]'), {2, 3})
        self.assertEqual(parse_contained_numbers('oops'), set())
        self.assertEqual(parse_contained_numbers(None), set())

    def test_contained_numbers_need_a_present_file(self):
        self.assertEqual(contained_volume_numbers(self.cur, [1]), {1: {2, 3}})
        self.cur.execute('UPDATE volumes SET filesystem_present = 0 WHERE volume_number = 1')
        self.assertEqual(contained_volume_numbers(self.cur, [1]), {})

    def test_surveillance_only_keeps_the_real_missing_tome(self):
        missing = _placeholder_missing_volumes(self.cur, [1])
        _drop_contained_volumes(self.cur, [1], missing)
        self.assertEqual(missing, {1: {4}})

    def test_database_without_column(self):
        cur = sqlite3.connect(':memory:').cursor()
        cur.execute('CREATE TABLE volumes (id INTEGER, series_id INTEGER)')
        self.assertEqual(contained_volume_numbers(cur, [1]), {})


if __name__ == '__main__':
    unittest.main()
