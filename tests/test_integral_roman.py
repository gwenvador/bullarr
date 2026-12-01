"""« Intégrale IV » : numéro en chiffres romains, pas un pack de toute la série (Star Wars #1594)."""
import unittest

from blueprints.library.scanner import LibraryScanner


def parse(name):
    p = LibraryScanner.parse_filename(name)
    return p.get('is_integral'), p.get('integral_number'), p.get('is_pack')


class IntegralRomanNumberTests(unittest.TestCase):
    def test_roman_number_is_a_numbered_integral(self):
        self.assertEqual(parse('Star Wars - X-Wing Rogue Squadron - Intégrale IV@9-art-bd.cbr'), (True, 4, False))
        self.assertEqual(parse('Blake - Intégrale II.cbz'), (True, 2, False))
        self.assertEqual(parse('X - INT I.cbz'), (True, 1, False))

    def test_unnumbered_integral_stays_a_pack(self):
        self.assertEqual(parse('Blake - Intégrale.cbz'), (True, None, True))
        self.assertEqual(parse('Thorgal - Integrale I a III.cbz'), (True, None, True))
        self.assertEqual(parse('Vie - Intégrale Vivre.cbz'), (True, None, True))

    def test_roman_range_in_title_is_not_a_number(self):
        self.assertEqual(parse('Star Wars - INT . Épisodes I-VI - (2007).cbz'), (True, None, False))


if __name__ == '__main__':
    unittest.main()
