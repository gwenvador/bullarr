"""Badge Nouveautés : dates comparées en UTC, RSS compté seulement s il est lié à une série."""
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

from blueprints.ebdz import routes


class ParseSinceTests(unittest.TestCase):
    def test_browser_iso(self):
        self.assertEqual(routes._parse_since_utc("2026-11-28T10:00:00.000Z"),
                         datetime(2026, 11, 28, 10, tzinfo=timezone.utc))

    def test_invalid(self):
        self.assertIsNone(routes._parse_since_utc("hier"))


class RssLinkedCountTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cache = os.path.join(self.tmp, "rss_entries_cache.json")
        conn = routes._rss_db_connect(self.cache)
        rows = [
            ("f", 0, "a", "2026-11-28T12:00:00+00:00", {"series_id": 7}),
            ("f", 1, "a", "2026-11-28T12:00:00+00:00", {"series_id": 7}),   # doublon
            ("f", 2, "b", "2026-11-28T12:00:00+00:00", {"series_id": None}),  # Le Parisien
            ("f", 3, "c", "2026-11-28T09:00:00+00:00", {"series_id": 8}),   # avant la visite
            ("old", 0, "d", "2026-11-28T12:00:00+00:00", {"series_id": 9}),  # flux désactivé
        ]
        for feed, pos, key, date, ann in rows:
            conn.execute("INSERT INTO rss_entries VALUES (?,?,?,?,?,?)", (feed, pos, key, date, "{}", json.dumps(ann)))
        conn.commit()
        conn.close()

    def test_counts_only_linked_new_releases(self):
        with mock.patch.object(routes, "_rss_persistent_cache_path", return_value=self.cache), \
             mock.patch.object(routes, "_prepared_rss_feeds", return_value=[{"k": "f"}]), \
             mock.patch.object(routes, "feed_cache_key", side_effect=lambda feed: feed["k"]):
            count = routes._rss_linked_new_count(datetime(2026, 11, 28, 10, tzinfo=timezone.utc))
        self.assertEqual(count, 1)


if __name__ == "__main__":
    unittest.main()
