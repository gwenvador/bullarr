import unittest

from blueprints.library.routes import bare_volume_after_title, volume_possession_status


def owned(**extra):
    base = {'volumes': set(), 'integrals': set(), 'hs': set(), 'episodes': set()}
    base.update(extra)
    return base


class BareVolumeAfterTitleTest(unittest.TestCase):
    def test_number_right_after_title(self):
        name = "Le.Linceul.04.L'Agitateur.Public.Bidot.FR.[PDF]-NOTAG"
        self.assertEqual(bare_volume_after_title(name, ['Le linceul']), 4)

    def test_year_or_no_number_is_ignored(self):
        self.assertIsNone(bare_volume_after_title('Le.Linceul.2023.FR', ['Le linceul']))
        self.assertIsNone(bare_volume_after_title('Le.Linceul.Integrale.FR', ['Le linceul']))
        self.assertIsNone(bare_volume_after_title('Autre.Serie.04', ['Le linceul']))


class PossessionTest(unittest.TestCase):
    def test_bare_number_is_compared(self):
        sig = owned(volumes={1, 2, 3, 4}, titles={'Le linceul'}, any=True)
        self.assertTrue(volume_possession_status(sig, filename='Le.Linceul.04.L.Agitateur'))
        self.assertFalse(volume_possession_status(sig, filename='Le.Linceul.05.Suite'))

    def test_owned_oneshot_without_number(self):
        name = 'Comics.FR.-.Loterie (La) (Edition 2026).cbz'
        self.assertTrue(volume_possession_status(
            owned(titles={'La loterie'}, oneshot=True, any=True), filename=name))
        self.assertFalse(volume_possession_status(
            owned(titles={'La loterie'}, oneshot=True), filename=name))
        self.assertIsNone(volume_possession_status(owned(titles={'X'}), filename=name))


if __name__ == '__main__':
    unittest.main()
