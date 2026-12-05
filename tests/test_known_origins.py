"""Nouveautés : le genre déjà connu des fiches Bédéthèque est renvoyé avec les nouveautés."""
import unittest
from unittest import mock

from blueprints.bedetheque import origins

URL = 'https://www.bedetheque.com/serie-51752-BD-Adoption-Une-histoire-d-adoption.html'
OTHER = 'https://www.bedetheque.com/serie-2-BD-Inconnue.html'


class KnownOriginsTest(unittest.TestCase):
    def test_known_fiches_only_and_no_fetch(self):
        payload = [{'title': 'A', 'bedetheque_url': URL}, {'links': [{'bedetheque_url': OTHER}]}, {'title': 'B'}]
        with mock.patch.object(origins, 'resolve_origins', return_value=({URL: 'Europe'}, 1)) as resolve, \
                mock.patch.object(origins, 'series_meta', return_value={URL: {'genre': 'Tranche de vie'}}):
            result = origins.known_origins_for('db', payload)
        self.assertEqual(result, {URL: {'origin': 'Europe', 'kind': origins.origin_kind('Europe'),
                                        'meta': {'genre': 'Tranche de vie'}}})
        _args, kwargs = resolve.call_args
        self.assertIsNone(kwargs['fetch_page'])
        self.assertEqual(sorted(resolve.call_args[0][1]), sorted([URL, OTHER]))

    def test_errors_return_nothing(self):
        with mock.patch.object(origins, 'resolve_origins', side_effect=RuntimeError('db')):
            self.assertEqual(origins.known_origins_for('db', [{'bedetheque_url': URL}]), {})


if __name__ == '__main__':
    unittest.main()
