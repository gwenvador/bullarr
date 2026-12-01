"""Tags IA d\x27une nouvelle série : lancés quand sa description Bédéthèque est enregistrée."""
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from flask import Flask

from config import Config
from blueprints.bedetheque.scraper import BedethequeDatabase


class TagsAfterDescriptionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "bullarr.db")
        Config._init_database(self.db)
        conn = sqlite3.connect(self.db)
        conn.execute("INSERT INTO series (id, library_id, title, path) VALUES (7, 1, \x27X\x27, \x27/X\x27)")
        conn.commit()
        conn.close()
        self.app = Flask(__name__)

    def test_description_triggers_tags(self):
        with self.app.app_context(), mock.patch("blueprints.ai.auto_tag.tag_soon") as tag_soon:
            BedethequeDatabase(self.db).update_series_bedetheque_info(7, {"description": "Une histoire", "genre": "Humour"})
        tag_soon.assert_called_once()
        self.assertEqual(tag_soon.call_args[0][1], [7])

    def test_no_description_no_tags(self):
        with self.app.app_context(), mock.patch("blueprints.ai.auto_tag.tag_soon") as tag_soon:
            BedethequeDatabase(self.db).update_series_bedetheque_info(7, {"genre": "Humour"})
        tag_soon.assert_not_called()


if __name__ == "__main__":
    unittest.main()
