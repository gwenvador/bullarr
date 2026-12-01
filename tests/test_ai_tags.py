"""IA (blueprints/ai) : configuration, normalisation et création des tags, modèle simulé."""
import json
import os
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

from flask import Flask

from config import Config
from encryption import ensure_encryption_key


class AiTagsTestCase(unittest.TestCase):
    def setUp(self):
        ensure_encryption_key()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = os.path.join(self.tmp.name, 'bullarr.db')
        conn = sqlite3.connect(self.db_path)
        conn.execute('''CREATE TABLE series (
            id INTEGER PRIMARY KEY, library_id INTEGER, title TEXT, tags TEXT,
            manual_author TEXT, bedetheque_scenaristes TEXT, bedetheque_dessinateurs TEXT,
            local_author TEXT, komga_authors TEXT, manual_summary TEXT, local_summary TEXT,
            bedetheque_description TEXT, komga_summary TEXT, manual_year_start TEXT,
            bedetheque_year_start TEXT, local_year TEXT, manual_genre TEXT, bedetheque_genre TEXT,
            local_genre TEXT, bedetheque_origin TEXT)''')
        rows = [
            (1, 1, 'Gaulle 1', ['de-gaulle', 'politique']),
            (2, 1, 'Gaulle 2', ['charles-de-gaulle']),
            (3, 1, 'Gaulle 3', ['general de gaulle', 'de-gaulle']),
            (4, 2, 'Sans tags', []),
            (5, 1, 'Autre', ['humour']),
        ]
        for sid, lib, title, tags in rows:
            conn.execute('INSERT INTO series (id, library_id, title, tags, bedetheque_description) VALUES (?, ?, ?, ?, ?)',
                         (sid, lib, title, json.dumps(tags), f'Résumé de {title}'))
        conn.commit()
        conn.close()

        self.app = Flask(__name__)
        self.app.config['DATABASE'] = self.db_path
        self.app.config['AI_CONFIG'] = dict(Config.AI_CONFIG)
        self.app.config['AI_CONFIG_FILE'] = os.path.join(self.tmp.name, 'ai_config.json')
        from blueprints.ai import ai_bp
        self.app.register_blueprint(ai_bp, url_prefix='/api/ai')
        self.client = self.app.test_client()

    def tags(self, series_id):
        conn = sqlite3.connect(self.db_path)
        try:
            raw = conn.execute('SELECT tags FROM series WHERE id = ?', (series_id,)).fetchone()[0]
        finally:
            conn.close()
        return json.loads(raw)

    def provider(self, provider_id):
        public = self.client.get('/api/ai/config').get_json()
        return next(p for p in public['providers'] if p['id'] == provider_id)

    def enable(self):
        response = self.client.post('/api/ai/config', json={
            'enabled': True, 'provider': 'anthropic', 'api_key': 'sk-ant-test-123456789',
            'model': 'claude-haiku-5-5'})
        self.assertEqual(response.status_code, 200)

    def wait_history(self, count=1):
        for _ in range(100):
            entries = self.client.get('/api/ai/history').get_json()['entries']
            if len(entries) >= count:
                return entries
            time.sleep(0.02)
        self.fail('historique IA non écrit')

    def wait_job(self):
        for _ in range(100):
            job = self.client.get('/api/ai/job').get_json()
            if job['status'] != 'running':
                return job
            time.sleep(0.05)
        self.fail('Le traitement IA ne se termine pas')

    def test_config_key_is_encrypted_and_masked(self):
        self.enable()
        with open(self.app.config['AI_CONFIG_FILE'], encoding='utf-8') as handle:
            stored = json.load(handle)
        self.assertNotIn('sk-ant-test', json.dumps(stored))
        public = self.provider('anthropic')
        self.assertEqual(public['api_key'], '****')
        self.assertEqual(public['model'], 'claude-haiku-5-5')
        self.assertTrue(public['has_api_key'])
        # Renvoyer le masque garde la clé enregistrée
        self.client.post('/api/ai/config', json={'api_key': '****', 'enabled': True})
        self.assertTrue(self.provider('anthropic')['has_api_key'])

    def test_enabling_without_key_is_refused(self):
        response = self.client.post('/api/ai/config', json={'enabled': True, 'provider': 'anthropic',
                                                             'api_key': ''})
        self.assertEqual(response.status_code, 400)

    def test_unknown_model_is_refused(self):
        response = self.client.post('/api/ai/config', json={'model': 'gpt-4'})
        self.assertEqual(response.status_code, 400)

    def test_jobs_require_enabled_ai(self):
        self.assertEqual(self.client.post('/api/ai/tags/normalize').status_code, 400)
        self.assertEqual(self.client.post('/api/ai/tags/generate', json={}).status_code, 400)

    def test_normalize_proposals_keep_only_existing_tags(self):
        self.enable()
        answer = {'groups': [
            {'canonical': 'Charles de Gaulle', 'reason': 'Même personne',
             'variants': ['de-gaulle', 'charles-de-gaulle', 'general de gaulle', 'inexistant']},
            {'canonical': 'humour', 'reason': 'Rien à fusionner', 'variants': ['humour']},
        ]}
        with mock.patch('blueprints.ai.service.call_json', return_value=answer) as call:
            self.assertEqual(self.client.post('/api/ai/tags/normalize').status_code, 200)
            job = self.wait_job()
        self.assertEqual(job['status'], 'done', job)
        sent = call.call_args.args[2]
        self.assertIn('de-gaulle (2)', sent)
        groups = job['result']['groups']
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]['canonical'], 'charles-de-gaulle')
        self.assertEqual([v['tag'] for v in groups[0]['variants']],
                         ['de-gaulle', 'charles-de-gaulle', 'general de gaulle'])
        # Rien n'est modifié avant validation
        self.assertEqual(self.tags(3), ['general de gaulle', 'de-gaulle'])

    def test_apply_normalization_merges_and_dedupes(self):
        response = self.client.post('/api/ai/tags/normalize/apply', json={'groups': [{
            'canonical': 'Charles de Gaulle',
            'variants': ['de-gaulle', 'charles-de-gaulle', 'general de gaulle']}]})
        data = response.get_json()
        self.assertTrue(data['success'], data)
        self.assertEqual(data['changed'], 2)
        self.assertEqual(self.tags(1), ['charles-de-gaulle', 'politique'])
        self.assertEqual(self.tags(2), ['charles-de-gaulle'])
        self.assertEqual(self.tags(3), ['charles-de-gaulle'])
        self.assertEqual(self.tags(5), ['humour'])

    def test_apply_without_groups_is_refused(self):
        response = self.client.post('/api/ai/tags/normalize/apply', json={'groups': []})
        self.assertEqual(response.status_code, 400)

    def test_generate_adds_tags_to_untagged_series_only(self):
        self.enable()

        def fake(cfg, system, user, schema, **kwargs):
            payload = json.loads(user.split('\n', 1)[1])
            self.assertEqual([item['id'] for item in payload], [4])
            self.assertIn('de-gaulle', system)  # vocabulaire existant (tag employé 2 fois)
            self.assertTrue(kwargs.get('cache_system'))
            return {'series': [{'id': 4, 'tags': ['Science Fiction', 'espace']},
                               {'id': 1, 'tags': ['intrus']}]}

        with mock.patch('blueprints.ai.routes.call_json', side_effect=fake):
            self.assertEqual(self.client.post('/api/ai/tags/generate', json={'scope': 'untagged'}).status_code, 200)
            job = self.wait_job()
        self.assertEqual(job['status'], 'done', job)
        self.assertEqual(job['result'], {'changed': 1, 'added': 2, 'total': 1})
        self.assertEqual(self.tags(4), ['science-fiction', 'espace'])
        self.assertEqual(self.tags(1), ['de-gaulle', 'politique'])

    def test_generate_all_keeps_existing_tags(self):
        self.enable()

        def fake(cfg, system, user, schema, **kwargs):
            payload = json.loads(user.split('\n', 1)[1])
            return {'series': [{'id': item['id'], 'tags': ['politique', 'histoire']} for item in payload]}

        with mock.patch('blueprints.ai.routes.call_json', side_effect=fake):
            self.client.post('/api/ai/tags/generate', json={'scope': 'all'})
            job = self.wait_job()
        self.assertEqual(job['status'], 'done', job)
        self.assertEqual(self.tags(1), ['de-gaulle', 'politique', 'histoire'])
        self.assertEqual(self.tags(5), ['humour', 'politique', 'histoire'])

    def test_model_error_is_reported_in_job(self):
        self.enable()
        from blueprints.ai.service import AiError
        with mock.patch('blueprints.ai.service.call_json', side_effect=AiError('Clé API refusée par Anthropic')):
            self.client.post('/api/ai/tags/normalize')
            job = self.wait_job()
        self.assertEqual(job['status'], 'error')
        self.assertEqual(job['message'], 'Clé API refusée par Anthropic')


    def test_each_provider_keeps_its_own_key_and_model(self):
        self.enable()
        response = self.client.post('/api/ai/config', json={
            'provider': 'gemini', 'api_key': 'AIza-gemini-key-123456', 'model': 'models/gemini-3.5-flash'})
        self.assertEqual(response.status_code, 200, response.get_json())
        public = self.client.get('/api/ai/config').get_json()
        self.assertEqual(public['provider'], 'gemini')
        gemini = self.provider('gemini')
        self.assertEqual(gemini['model'], 'gemini-3.5-flash')
        self.assertEqual(gemini['api_key_hint'], '…3456')
        self.assertEqual(self.provider('anthropic')['api_key_hint'], '…6789')
        with open(self.app.config['AI_CONFIG_FILE'], encoding='utf-8') as handle:
            self.assertNotIn('AIza', handle.read())

    def test_switching_to_provider_without_key_cannot_enable(self):
        self.enable()
        response = self.client.post('/api/ai/config', json={'provider': 'gemini', 'enabled': True})
        self.assertEqual(response.status_code, 400)

    def test_legacy_single_key_config_is_read_as_claude(self):
        from encryption import encrypt
        with open(self.app.config['AI_CONFIG_FILE'], 'w', encoding='utf-8') as handle:
            json.dump({'enabled': True, 'api_key': encrypt('sk-ant-legacy-987654321'),
                       'model': 'claude-sonnet-5-5'}, handle)
        anthropic_cfg = self.provider('anthropic')
        self.assertTrue(anthropic_cfg['has_api_key'])
        self.assertEqual(anthropic_cfg['model'], 'claude-sonnet-5-5')

    def test_gemini_schema_conversion(self):
        from blueprints.ai.service import NORMALIZE_SCHEMA, gemini_schema
        converted = gemini_schema(NORMALIZE_SCHEMA)
        self.assertEqual(converted['type'], 'OBJECT')
        self.assertEqual(converted['properties']['groups']['items']['properties']['variants']['type'], 'ARRAY')
        self.assertNotIn('additionalProperties', json.dumps(converted))

    def _gemini_response(self, payload, finish='STOP'):
        response = mock.Mock(status_code=200, ok=True)
        response.json.return_value = {'candidates': [{
            'finishReason': finish,
            'content': {'parts': [{'text': 'réflexion', 'thought': True}, {'text': json.dumps(payload)}]},
        }]}
        return response

    def test_gemini_call_sends_key_header_and_schema(self):
        self.client.post('/api/ai/config', json={
            'enabled': True, 'provider': 'gemini', 'api_key': 'AIza-gemini-key-123456',
            'model': 'gemini-3.5-flash-lite'})
        answer = {'groups': [{'canonical': 'charles-de-gaulle', 'reason': 'Même personne',
                              'variants': ['de-gaulle', 'charles-de-gaulle']}]}
        with mock.patch('blueprints.ai.service.requests.request',
                        return_value=self._gemini_response(answer)) as request:
            self.client.post('/api/ai/tags/normalize')
            job = self.wait_job()
        self.assertEqual(job['status'], 'done', job)
        self.assertEqual(job['result']['groups'][0]['canonical'], 'charles-de-gaulle')
        method, url = request.call_args.args
        self.assertEqual(method, 'POST')
        self.assertTrue(url.endswith('/models/gemini-3.5-flash-lite:generateContent'))
        kwargs = request.call_args.kwargs
        self.assertEqual(kwargs['headers']['x-goog-api-key'], 'AIza-gemini-key-123456')
        self.assertNotIn('key=', url)
        config = kwargs['json']['generationConfig']
        self.assertEqual(config['responseMimeType'], 'application/json')
        self.assertEqual(config['responseSchema']['type'], 'OBJECT')

    def test_gemini_truncated_answer_is_an_error(self):
        self.client.post('/api/ai/config', json={
            'enabled': True, 'provider': 'gemini', 'api_key': 'AIza-gemini-key-123456'})
        with mock.patch('blueprints.ai.service.requests.request',
                        return_value=self._gemini_response({}, finish='MAX_TOKENS')):
            self.client.post('/api/ai/tags/normalize')
            job = self.wait_job()
        self.assertEqual(job['status'], 'error')
        self.assertIn('tronquée', job['message'])

    def test_gemini_invalid_key_message(self):
        self.client.post('/api/ai/config', json={
            'provider': 'gemini', 'api_key': 'AIza-bad-key-0000000'})
        bad = mock.Mock(status_code=400, ok=False, text='')
        bad.json.return_value = {'error': {'message': 'API key not valid',
                                           'details': [{'reason': 'API_KEY_INVALID'}]}}
        with mock.patch('blueprints.ai.service.requests.request', return_value=bad):
            response = self.client.post('/api/ai/test', json={'provider': 'gemini'})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()['error'], 'Clé API refusée par Google')

    def test_gemini_model_list_keeps_text_models(self):
        self.client.post('/api/ai/config', json={
            'provider': 'gemini', 'api_key': 'AIza-gemini-key-123456'})
        listing = mock.Mock(status_code=200, ok=True)
        listing.json.return_value = {'models': [
            {'name': 'models/gemini-3.5-flash-lite', 'displayName': 'Gemini 3.5 Flash-Lite',
             'supportedGenerationMethods': ['generateContent']},
            {'name': 'models/text-embedding-004', 'supportedGenerationMethods': ['embedContent']},
        ]}
        with mock.patch('blueprints.ai.service.requests.request', return_value=listing):
            data = self.client.post('/api/ai/models', json={'provider': 'gemini'}).get_json()
        self.assertTrue(data['success'], data)
        self.assertEqual([m['id'] for m in data['models']], ['gemini-3.5-flash-lite'])


    def test_stats_count_untagged_series(self):
        self.assertEqual(self.client.get('/api/ai/stats').get_json(),
                         {'total': 5, 'untagged': 1, 'auto_pending': 0})
        self.assertEqual(self.client.get('/api/ai/stats?library_id=2').get_json()['total'], 1)

    def test_history_records_generated_tags(self):
        self.enable()
        with mock.patch('blueprints.ai.routes.call_json',
                        return_value={'series': [{'id': 4, 'tags': ['espace']}]}):
            self.client.post('/api/ai/tags/generate', json={'scope': 'untagged'})
            self.wait_job()
            entry = self.wait_history()[0]
        self.assertEqual(entry['kind'], 'generate')
        self.assertEqual(entry['status'], 'done')
        self.assertEqual(entry['scope'], 'untagged')
        self.assertEqual(entry['provider'], 'anthropic')
        self.assertEqual(entry['model'], 'claude-haiku-5-5')
        self.assertEqual(entry['details'], [{'series_id': 4, 'title': 'Sans tags', 'added': ['espace']}])
        self.assertEqual(self.client.get('/api/ai/job').get_json()['history_id'], entry['id'])
        self.assertEqual(self.client.get('/api/ai/stats').get_json()['untagged'], 0)

    def test_history_records_errors_and_merges(self):
        self.enable()
        from blueprints.ai.service import AiError
        with mock.patch('blueprints.ai.service.call_json', side_effect=AiError('Quota dépassé')):
            self.client.post('/api/ai/tags/normalize')
            self.wait_job()
            self.wait_history()
        self.client.post('/api/ai/tags/normalize/apply', json={'groups': [{
            'canonical': 'charles-de-gaulle', 'variants': ['de-gaulle', 'charles-de-gaulle']}]})
        entries = self.wait_history(2)
        self.assertEqual(entries[0]['kind'], 'apply')
        self.assertEqual(entries[0]['details'], [{'canonical': 'charles-de-gaulle', 'variants': ['de-gaulle']}])
        self.assertEqual(entries[1]['status'], 'error')
        self.assertEqual(entries[1]['message'], 'Quota dépassé')
        self.assertEqual(self.client.delete('/api/ai/history').status_code, 200)
        self.assertEqual(self.client.get('/api/ai/history').get_json()['entries'], [])


    def queue(self, *ids, age=600):
        from blueprints.ai.auto_tag import ensure_table, queue_new_series
        conn = sqlite3.connect(self.db_path)
        ensure_table(conn)
        with self.app.app_context():
            queue_new_series(conn.cursor(), ids)
        conn.execute('UPDATE ai_autotag_queue SET queued_at = queued_at - ?', (age,))
        conn.commit()
        rows = [row[0] for row in conn.execute('SELECT series_id FROM ai_autotag_queue')]
        conn.close()
        return rows

    def test_new_series_not_queued_when_option_off(self):
        self.enable()
        self.assertEqual(self.queue(4), [])

    def test_new_series_tagged_automatically(self):
        self.enable()
        self.client.post('/api/ai/config', json={'auto_tag_new': True})
        self.assertTrue(self.client.get('/api/ai/config').get_json()['auto_tag_new'])
        self.assertEqual(self.queue(4), [4])
        self.assertEqual(self.client.get('/api/ai/stats').get_json()['auto_pending'], 1)
        from blueprints.ai.routes import run_auto_tag_tick
        with mock.patch('blueprints.ai.routes.call_json',
                        return_value={'series': [{'id': 4, 'tags': ['espace']}]}):
            with self.app.test_request_context():
                self.assertIsNone(run_auto_tag_tick())
            self.wait_job()
            entry = self.wait_history()[0]
        self.assertEqual(self.tags(4), ['espace'])
        self.assertEqual(entry['kind'], 'auto')
        self.assertEqual(entry['details'][0]['added'], ['espace'])
        self.assertEqual(self.client.get('/api/ai/stats').get_json()['auto_pending'], 0)

    def test_recent_series_wait_before_tagging(self):
        self.enable()
        self.client.post('/api/ai/config', json={'auto_tag_new': True})
        self.queue(4, age=0)
        from blueprints.ai.routes import run_auto_tag_tick
        with mock.patch('blueprints.ai.routes.call_json') as call:
            with self.app.test_request_context():
                run_auto_tag_tick()
        call.assert_not_called()
        self.assertEqual(self.client.get('/api/ai/stats').get_json()['auto_pending'], 1)

    def test_failed_auto_tagging_is_retried_then_dropped(self):
        self.enable()
        self.client.post('/api/ai/config', json={'auto_tag_new': True})
        self.queue(4)
        from blueprints.ai.routes import run_auto_tag_tick
        from blueprints.ai.service import AiError
        with mock.patch('blueprints.ai.routes.call_json', side_effect=AiError('Quota dépassé')):
            for attempt in range(3):
                with self.app.test_request_context():
                    run_auto_tag_tick()
                self.assertEqual(self.wait_job()['status'], 'error')
                self.wait_history(attempt + 1)
            with self.app.test_request_context():
                run_auto_tag_tick()
        self.assertEqual(self.client.get('/api/ai/stats').get_json()['auto_pending'], 0)

    def _age_queue(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute('UPDATE ai_autotag_queue SET queued_at = queued_at - 1000')
        conn.commit()
        conn.close()

    def test_series_left_without_tags_is_retried_then_gets_its_genre(self):
        # « pourquoi 0 tags » : l'IA lancée avant la fiche Bédéthèque ne rend rien.
        self.enable()
        self.client.post('/api/ai/config', json={'auto_tag_new': True})
        conn = sqlite3.connect(self.db_path)
        conn.execute('UPDATE series SET bedetheque_genre = ? WHERE id = 4', ('Humour, Aventure',))
        conn.commit()
        conn.close()
        self.queue(4)
        from blueprints.ai.routes import run_auto_tag_tick
        with mock.patch('blueprints.ai.routes.call_json', return_value={'series': [{'id': 4, 'tags': []}]}):
            for attempt in range(3):
                with self.app.test_request_context():
                    run_auto_tag_tick()
                self.wait_job()
                self.wait_history(attempt + 1)
                if attempt < 2:
                    self.assertEqual(self.tags(4), [])
                    self.assertEqual(self.client.get('/api/ai/stats').get_json()['auto_pending'], 1)
                    # nouvel essai seulement après le délai
                    with self.app.test_request_context():
                        self.assertIsNone(run_auto_tag_tick())
                    self._age_queue()
        self.assertEqual(self.tags(4), ['humour', 'aventure'])
        self.assertEqual(self.client.get('/api/ai/stats').get_json()['auto_pending'], 0)

    def test_series_tagged_on_second_try(self):
        self.enable()
        self.client.post('/api/ai/config', json={'auto_tag_new': True})
        self.queue(4)
        from blueprints.ai.routes import run_auto_tag_tick
        answers = [{'series': []}, {'series': [{'id': 4, 'tags': ['espace']}]}]
        with mock.patch('blueprints.ai.routes.call_json', side_effect=answers):
            for attempt in range(2):
                with self.app.test_request_context():
                    run_auto_tag_tick()
                self.wait_job()
                self.wait_history(attempt + 1)
                self._age_queue()
        self.assertEqual(self.tags(4), ['espace'])
        self.assertEqual(self.client.get('/api/ai/stats').get_json()['auto_pending'], 0)

    def test_series_dropped_after_errors_gets_its_genre(self):
        self.enable()
        self.client.post('/api/ai/config', json={'auto_tag_new': True})
        conn = sqlite3.connect(self.db_path)
        conn.execute('UPDATE series SET bedetheque_genre = ? WHERE id = 4', ('Science-fiction',))
        conn.commit()
        conn.close()
        self.queue(4)
        conn = sqlite3.connect(self.db_path)
        conn.execute('UPDATE ai_autotag_queue SET attempts = 3 WHERE series_id = 4')
        conn.commit()
        conn.close()
        from blueprints.ai.routes import run_auto_tag_tick
        with self.app.test_request_context():
            run_auto_tag_tick()
        self.assertEqual(self.tags(4), ['science-fiction'])

    def _clear_description(self, series_id):
        conn = sqlite3.connect(self.db_path)
        conn.execute('UPDATE series SET bedetheque_description = NULL WHERE id = ?', (series_id,))
        conn.commit()
        conn.close()

    def test_series_without_description_waits_for_one(self):
        self.enable()
        self.client.post('/api/ai/config', json={'auto_tag_new': True})
        self._clear_description(4)
        self.queue(4)
        from blueprints.ai.routes import run_auto_tag_tick
        with mock.patch('blueprints.ai.routes.call_json') as call:
            with self.app.test_request_context():
                self.assertIsNone(run_auto_tag_tick())
        call.assert_not_called()
        self.assertEqual(self.client.get('/api/ai/stats').get_json()['auto_pending'], 1)
        conn = sqlite3.connect(self.db_path)
        self.assertEqual(conn.execute('SELECT attempts FROM ai_autotag_queue').fetchone()[0], 0)
        conn.execute('UPDATE series SET bedetheque_description = ? WHERE id = 4', ('Une histoire spatiale',))
        conn.commit()
        conn.close()
        with mock.patch('blueprints.ai.routes.call_json', return_value={'series': [{'id': 4, 'tags': ['espace']}]}):
            with self.app.test_request_context():
                run_auto_tag_tick()
            self.wait_job()
        self.assertEqual(self.tags(4), ['espace'])

    def test_series_without_description_leaves_queue_after_a_day(self):
        self.enable()
        self.client.post('/api/ai/config', json={'auto_tag_new': True})
        conn = sqlite3.connect(self.db_path)
        conn.execute('UPDATE series SET bedetheque_description = NULL, bedetheque_genre = ? WHERE id = 4', ('Humour',))
        conn.commit()
        conn.close()
        self.queue(4, age=25 * 3600)
        from blueprints.ai.routes import run_auto_tag_tick
        with mock.patch('blueprints.ai.routes.call_json') as call:
            with self.app.test_request_context():
                run_auto_tag_tick()
        call.assert_not_called()
        self.assertEqual(self.client.get('/api/ai/stats').get_json()['auto_pending'], 0)
        self.assertEqual(self.tags(4), [])

    def test_disabling_option_empties_queue(self):
        self.enable()
        self.client.post('/api/ai/config', json={'auto_tag_new': True})
        self.queue(4)
        self.client.post('/api/ai/config', json={'auto_tag_new': False})
        from blueprints.ai.routes import run_auto_tag_tick
        with self.app.test_request_context():
            run_auto_tag_tick()
        self.assertEqual(self.client.get('/api/ai/stats').get_json()['auto_pending'], 0)


    def enable_openai(self):
        response = self.client.post('/api/ai/config', json={
            'enabled': True, 'provider': 'openai', 'api_key': 'sk-proj-openai-key-123456',
            'model': 'gpt-5-mini'})
        self.assertEqual(response.status_code, 200, response.get_json())

    def _openai_response(self, content, finish='stop', refusal=None):
        response = mock.Mock(status_code=200, ok=True)
        response.json.return_value = {'choices': [{
            'finish_reason': finish,
            'message': {'role': 'assistant', 'content': content, 'refusal': refusal},
        }]}
        return response

    def test_openai_call_sends_bearer_key_and_strict_schema(self):
        self.enable_openai()
        answer = {'groups': [{'canonical': 'charles-de-gaulle', 'reason': 'Même personne',
                              'variants': ['de-gaulle', 'charles-de-gaulle']}]}
        with mock.patch('blueprints.ai.service.requests.request',
                        return_value=self._openai_response(json.dumps(answer))) as request:
            self.client.post('/api/ai/tags/normalize')
            job = self.wait_job()
        self.assertEqual(job['status'], 'done', job)
        self.assertEqual(job['result']['groups'][0]['canonical'], 'charles-de-gaulle')
        method, url = request.call_args.args
        self.assertEqual((method, url), ('POST', 'https://api.openai.com/v1/chat/completions'))
        kwargs = request.call_args.kwargs
        self.assertEqual(kwargs['headers']['Authorization'], 'Bearer sk-proj-openai-key-123456')
        body = kwargs['json']
        self.assertEqual(body['model'], 'gpt-5-mini')
        self.assertEqual(body['messages'][0]['role'], 'system')
        self.assertTrue(body['response_format']['json_schema']['strict'])
        self.assertIn('max_completion_tokens', body)
        with open(self.app.config['AI_CONFIG_FILE'], encoding='utf-8') as handle:
            self.assertNotIn('sk-proj', handle.read())

    def test_openai_refusal_and_truncation_are_errors(self):
        self.enable_openai()
        for response, expected in ((self._openai_response(None, refusal='Non'), 'refusé'),
                                   (self._openai_response('{', finish='length'), 'tronquée')):
            with mock.patch('blueprints.ai.service.requests.request', return_value=response):
                self.client.post('/api/ai/tags/normalize')
                job = self.wait_job()
            self.assertEqual(job['status'], 'error')
            self.assertIn(expected, job['message'])

    def test_openai_errors_are_explained(self):
        self.client.post('/api/ai/config', json={'provider': 'openai', 'api_key': 'sk-proj-bad-0000000'})
        for status, code, expected in ((401, 'invalid_api_key', 'Clé API refusée par OpenAI'),
                                       (429, 'insufficient_quota', 'Crédit OpenAI épuisé')):
            bad = mock.Mock(status_code=status, ok=False, text='')
            bad.json.return_value = {'error': {'message': 'x', 'code': code}}
            with mock.patch('blueprints.ai.service.requests.request', return_value=bad) as request:
                response = self.client.post('/api/ai/test', json={'provider': 'openai'})
            self.assertEqual(response.status_code, 400)
            self.assertIn(expected, response.get_json()['error'])
            self.assertEqual(request.call_count, 1)  # pas de nouvel essai

    def test_openai_model_list_keeps_chat_models(self):
        self.client.post('/api/ai/config', json={'provider': 'openai', 'api_key': 'sk-proj-openai-key-123456'})
        listing = mock.Mock(status_code=200, ok=True)
        listing.json.return_value = {'data': [
            {'id': 'gpt-5-mini'}, {'id': 'gpt-5'}, {'id': 'o4-mini'}, {'id': 'text-embedding-3-small'},
            {'id': 'gpt-4o-audio-preview'}, {'id': 'gpt-image-1'}, {'id': 'dall-e-3'},
        ]}
        with mock.patch('blueprints.ai.service.requests.request', return_value=listing):
            data = self.client.post('/api/ai/models', json={'provider': 'openai'}).get_json()
        self.assertTrue(data['success'], data)
        self.assertEqual([m['id'] for m in data['models']], ['o4-mini', 'gpt-5-mini', 'gpt-5'])

    def enable_openrouter(self):
        response = self.client.post('/api/ai/config', json={
            'enabled': True, 'provider': 'openrouter', 'api_key': 'sk-or-v1-test-123456',
            'model': 'anthropic/claude-haiku-5.5'})
        self.assertEqual(response.status_code, 200, response.get_json())

    def test_openrouter_call_requires_structured_output_providers(self):
        self.enable_openrouter()
        answer = {'groups': []}
        with mock.patch('blueprints.ai.service.requests.request',
                        return_value=self._openai_response('```json\n' + json.dumps(answer) + '\n```')) as request:
            self.client.post('/api/ai/tags/normalize')
            job = self.wait_job()
        self.assertEqual(job['status'], 'done', job)
        method, url = request.call_args.args
        self.assertEqual((method, url), ('POST', 'https://openrouter.ai/api/v1/chat/completions'))
        kwargs = request.call_args.kwargs
        self.assertEqual(kwargs['headers']['Authorization'], 'Bearer sk-or-v1-test-123456')
        body = kwargs['json']
        self.assertEqual(body['model'], 'anthropic/claude-haiku-5.5')
        self.assertEqual(body['provider'], {'require_parameters': True})
        self.assertTrue(body['response_format']['json_schema']['strict'])
        with open(self.app.config['AI_CONFIG_FILE'], encoding='utf-8') as handle:
            self.assertNotIn('sk-or-v1', handle.read())

    def test_openrouter_rejects_bad_model_ids_and_explains_errors(self):
        response = self.client.post('/api/ai/config', json={'provider': 'openrouter', 'model': 'pas un modèle'})
        self.assertEqual(response.status_code, 400)
        self.client.post('/api/ai/config', json={'provider': 'openrouter', 'api_key': 'sk-or-v1-bad-000000'})
        for status, expected in ((401, 'Clé API refusée par OpenRouter'), (402, 'Crédit OpenRouter insuffisant')):
            bad = mock.Mock(status_code=status, ok=False, text='')
            bad.json.return_value = {'error': {'message': 'x', 'code': status}}
            with mock.patch('blueprints.ai.service.requests.request', return_value=bad) as request:
                response = self.client.post('/api/ai/test', json={'provider': 'openrouter'})
            self.assertEqual(response.status_code, 400)
            self.assertIn(expected, response.get_json()['error'])
            self.assertEqual(request.call_count, 1)

    def test_suggest_tags_for_one_series_does_not_save(self):
        self.enable_openai()
        conn = sqlite3.connect(self.db_path)
        series_id = conn.execute('SELECT id FROM series ORDER BY id LIMIT 1').fetchone()[0]
        conn.execute('UPDATE series SET tags = ? WHERE id = ?', (json.dumps(['western']), series_id))
        conn.commit()
        answer = {'series': [{'id': series_id, 'tags': ['Western', 'far-west', 'far-west', 'humour']}]}
        with mock.patch('blueprints.ai.service.requests.request',
                        return_value=self._openai_response(json.dumps(answer))):
            data = self.client.post(f'/api/ai/series/{series_id}/suggest').get_json()
        self.assertTrue(data['success'], data)
        self.assertEqual(data['tags'], ['far-west', 'humour'])
        tags = conn.execute('SELECT tags FROM series WHERE id = ?', (series_id,)).fetchone()[0]
        conn.close()
        self.assertEqual(json.loads(tags), ['western'])
        history = self.client.get('/api/ai/history').get_json()
        entries = history.get('entries', history) if isinstance(history, dict) else history
        self.assertEqual(entries[0]['kind'], 'series')

    def test_suggest_tags_requires_enabled_ai(self):
        response = self.client.post('/api/ai/series/1/suggest')
        self.assertEqual(response.status_code, 400)
        self.assertIn('Configuration', response.get_json()['error'])

    def test_openrouter_free_model_without_structured_output_gets_schema_in_prompt(self):
        from blueprints.ai import service
        service._openrouter_catalog_cache.update(at=0.0, models=None)
        self.client.post('/api/ai/config', json={
            'enabled': True, 'provider': 'openrouter', 'api_key': 'sk-or-v1-test-123456',
            'model': 'google/gemma-4-31b-it:free'})
        listing = mock.Mock(status_code=200, ok=True)
        listing.json.return_value = {'data': [
            {'id': 'google/gemma-4-31b-it:free', 'name': 'Google: Gemma 4 31B (free)',
             'architecture': {'output_modalities': ['text']}, 'supported_parameters': ['response_format'],
             'pricing': {'prompt': '0', 'completion': '0'}}]}
        answer = self._openai_response('Voici : {"groups": []} Bonne journée')
        with mock.patch('blueprints.ai.service.requests.request', side_effect=[listing, answer]) as request:
            self.client.post('/api/ai/tags/normalize')
            job = self.wait_job()
        self.assertEqual(job['status'], 'done', job)
        body = request.call_args.kwargs['json']
        self.assertEqual(body['response_format'], {'type': 'json_object'})
        self.assertIn('schéma JSON', body['messages'][0]['content'])
        service._openrouter_catalog_cache.update(at=0.0, models=None)

    def test_openrouter_model_list_keeps_structured_text_models(self):
        self.client.post('/api/ai/config', json={'provider': 'openrouter', 'api_key': 'sk-or-v1-test-123456'})
        listing = mock.Mock(status_code=200, ok=True)
        text = {'output_modalities': ['text']}
        listing.json.return_value = {'data': [
            {'id': 'openai/gpt-5-mini', 'name': 'OpenAI: GPT-5 Mini', 'architecture': text,
             'supported_parameters': ['response_format', 'structured_outputs']},
            {'id': 'openai/gpt-5-mini:batch', 'name': 'batch', 'architecture': text,
             'supported_parameters': ['structured_outputs']},
            {'id': 'anthropic/claude-haiku-5.5', 'name': 'Anthropic: Claude Haiku 5.5', 'architecture': text,
             'supported_parameters': ['structured_outputs']},
            {'id': 'meta/old-model', 'name': 'Old', 'architecture': text, 'supported_parameters': ['tools']},
            {'id': 'google/gemma-4-31b-it:free', 'name': 'Google: Gemma 4 31B', 'architecture': text,
             'supported_parameters': ['response_format'], 'pricing': {'prompt': '0', 'completion': '0'}},
            {'id': 'nvidia/nemotron-3.5-content-safety:free', 'name': 'Safety', 'architecture': text,
             'supported_parameters': [], 'pricing': {'prompt': '0', 'completion': '0'}},
            {'id': 'google/image-model', 'name': 'Image', 'architecture': {'output_modalities': ['image', 'text']},
             'supported_parameters': ['structured_outputs']},
        ]}
        with mock.patch('blueprints.ai.service.requests.request', return_value=listing):
            data = self.client.post('/api/ai/models', json={'provider': 'openrouter'}).get_json()
        self.assertTrue(data['success'], data)
        self.assertEqual([m['id'] for m in data['models']],
                         ['google/gemma-4-31b-it:free', 'anthropic/claude-haiku-5.5', 'openai/gpt-5-mini'])
        self.assertTrue(data['models'][0]['name'].endswith('(gratuit)'))

    # ===== aiautotagging.com =====

    def _tagging_response(self, tags, status=200):
        response = mock.Mock(status_code=status, ok=status < 400, text='')
        response.json.return_value = {'tags': tags, 'count': len(tags), 'model': '@cf/meta/llama-3-8b-instruct'}
        return response

    def no_wait(self):
        """Pas d'attente entre deux requêtes (time.sleep ne peut pas être simulé : wait_job s'en sert)."""
        from blueprints.ai import service
        service._aiautotagging_last[0] = 0.0
        return mock.patch.multiple(service, AIAUTOTAGGING_INTERVAL=0, AIAUTOTAGGING_RETRY_DELAYS=(0, 0))

    def test_aiautotagging_is_default_and_needs_no_key(self):
        public = self.client.get('/api/ai/config').get_json()
        self.assertEqual(public['provider'], 'aiautotagging')
        self.assertEqual(public['providers'][0]['id'], 'aiautotagging')
        self.assertEqual(self.provider('aiautotagging')['key'], 'none')
        response = self.client.post('/api/ai/config', json={'enabled': True})
        self.assertEqual(response.status_code, 200, response.get_json())

    def test_aiautotagging_generates_tags_one_series_at_a_time(self):
        self.client.post('/api/ai/config', json={'enabled': True})
        answers = [
            self._tagging_response([{'label': 'Politique', 'confidence': 0.9},
                                    {'label': 'Seconde Guerre mondiale', 'confidence': 0.8},
                                    {'label': 'Sans tags', 'confidence': 0.9},
                                    {'label': 'vague', 'confidence': 0.1}]),
        ]
        with mock.patch('blueprints.ai.service.requests.request', side_effect=answers) as request, \
                self.no_wait():
            self.assertEqual(self.client.post('/api/ai/tags/generate', json={'scope': 'untagged'}).status_code, 200)
            job = self.wait_job()
        self.assertEqual(job['status'], 'done', job)
        self.assertEqual(request.call_count, 1)
        args, kwargs = request.call_args
        self.assertEqual(args, ('POST', 'https://aiautotagging.com/api/tag/text'))
        self.assertIn('Résumé de Sans tags', kwargs['json']['text'])
        self.assertEqual(kwargs['json']['options']['language'], 'fr')
        self.assertNotIn('Authorization', kwargs['headers'])
        # titre retiré, confiance trop basse retirée, forme existante (« de-gaulle »…) gardée
        self.assertEqual(self.tags(4), ['politique', 'seconde-guerre-mondiale'])

    def test_aiautotagging_reuses_existing_tag_spelling(self):
        from blueprints.ai.service import aiautotag_series
        with mock.patch('blueprints.ai.service.requests.request',
                        return_value=self._tagging_response([{'label': 'Héroïc Fantasy', 'confidence': 0.9}])), \
                self.no_wait():
            data = aiautotag_series([{'id': 7, 'titre': 'X', 'auteurs': ''}], ['heroic-fantasy'])
        self.assertEqual(data, {'series': [{'id': 7, 'tags': ['heroic-fantasy']}]})

    def test_aiautotagging_rate_limit_is_retried_then_explained(self):
        self.client.post('/api/ai/config', json={'enabled': True})
        limited = self._tagging_response([], status=429)
        with mock.patch('blueprints.ai.service.requests.request', return_value=limited) as request, \
                self.no_wait():
            data = self.client.post('/api/ai/series/4/suggest').get_json()
        self.assertFalse(data['success'])
        self.assertIn('500 par jour', data['error'])
        self.assertEqual(request.call_count, 3)

    def test_aiautotagging_cannot_normalize(self):
        self.client.post('/api/ai/config', json={'enabled': True})
        response = self.client.post('/api/ai/tags/normalize')
        self.assertEqual(response.status_code, 400)
        self.assertIn('modèle de langage', response.get_json()['error'])

    # ===== LLM local =====

    def enable_local(self, **extra):
        response = self.client.post('/api/ai/config', json={
            'enabled': True, 'provider': 'local', 'model': 'qwen3:8b',
            'base_url': 'http://192.168.1.20:11434/v1/', **extra})
        self.assertEqual(response.status_code, 200, response.get_json())

    def test_local_llm_needs_no_key_and_keeps_its_address(self):
        self.enable_local()
        local = self.provider('local')
        self.assertEqual(local['base_url'], 'http://192.168.1.20:11434/v1')
        self.assertEqual(local['key'], 'optional')
        bad = self.client.post('/api/ai/config', json={'provider': 'local', 'base_url': 'ftp://x'})
        self.assertEqual(bad.status_code, 400)
        self.client.post('/api/ai/config', json={'provider': 'local', 'base_url': ''})
        self.assertEqual(self.provider('local')['base_url'], 'http://host.docker.internal:11434/v1')

    def test_local_llm_call_without_key_then_schema_in_prompt_fallback(self):
        self.enable_local()
        refused = mock.Mock(status_code=400, ok=False, text='response_format unsupported')
        refused.json.return_value = {'error': {'message': 'response_format unsupported'}}
        answer = {'series': [{'id': 4, 'tags': ['aventure']}]}
        ok = self._openai_response('<think>hmm</think>\n```json\n' + json.dumps(answer) + '\n```')
        with mock.patch('blueprints.ai.service.requests.request', side_effect=[refused, ok]) as request:
            data = self.client.post('/api/ai/series/4/suggest').get_json()
        self.assertTrue(data['success'], data)
        self.assertEqual(data['tags'], ['aventure'])
        first, second = request.call_args_list
        self.assertEqual(first.args, ('POST', 'http://192.168.1.20:11434/v1/chat/completions'))
        self.assertNotIn('Authorization', first.kwargs['headers'])
        self.assertIn('response_format', first.kwargs['json'])
        self.assertNotIn('response_format', second.kwargs['json'])
        self.assertIn('schéma JSON', second.kwargs['json']['messages'][0]['content'])

    def test_local_llm_sends_optional_key(self):
        self.enable_local(api_key='local-secret-123456')
        answer = {'series': [{'id': 4, 'tags': ['aventure']}]}
        with mock.patch('blueprints.ai.service.requests.request',
                        return_value=self._openai_response(json.dumps(answer))) as request:
            self.client.post('/api/ai/series/4/suggest')
        self.assertEqual(request.call_args.kwargs['headers']['Authorization'], 'Bearer local-secret-123456')

    def test_local_llm_models_and_unreachable_server(self):
        import requests as real_requests
        self.enable_local()
        listing = mock.Mock(status_code=200, ok=True)
        listing.json.return_value = {'data': [{'id': 'qwen3:8b'}, {'id': 'nomic-embed-text'}, {'id': 'Llama3.1:8B'}]}
        with mock.patch('blueprints.ai.service.requests.request', return_value=listing):
            data = self.client.post('/api/ai/models', json={'provider': 'local'}).get_json()
            self.assertEqual([m['id'] for m in data['models']], ['Llama3.1:8B', 'qwen3:8b'])
            test = self.client.post('/api/ai/test', json={'provider': 'local', 'model': 'mistral'}).get_json()
            self.assertFalse(test['success'])
            self.assertIn('absent', test['error'])
        with mock.patch('blueprints.ai.service.requests.request',
                        side_effect=real_requests.ConnectionError('refused')):
            test = self.client.post('/api/ai/test', json={'provider': 'local'}).get_json()
        self.assertFalse(test['success'])
        self.assertIn('Impossible de joindre le LLM local', test['error'])

    # ===== Groq =====

    def enable_groq(self, model='openai/gpt-oss-20b'):
        response = self.client.post('/api/ai/config', json={
            'enabled': True, 'provider': 'groq', 'api_key': 'gsk_test-key-123456', 'model': model})
        self.assertEqual(response.status_code, 200, response.get_json())

    def test_groq_needs_a_key(self):
        response = self.client.post('/api/ai/config', json={'enabled': True, 'provider': 'groq'})
        self.assertEqual(response.status_code, 400)

    def test_groq_call_uses_strict_schema_then_json_mode_fallback(self):
        self.enable_groq('llama-3.3-70b-versatile')
        refused = mock.Mock(status_code=400, ok=False, text='', headers={})
        refused.json.return_value = {'error': {'message': 'json_schema not supported'}}
        answer = {'series': [{'id': 4, 'tags': ['aventure']}]}
        with mock.patch('blueprints.ai.service.requests.request',
                        side_effect=[refused, self._openai_response(json.dumps(answer))]) as request:
            data = self.client.post('/api/ai/series/4/suggest').get_json()
        self.assertTrue(data['success'], data)
        first, second = request.call_args_list
        self.assertEqual(first.args, ('POST', 'https://api.groq.com/openai/v1/chat/completions'))
        self.assertEqual(first.kwargs['headers']['Authorization'], 'Bearer gsk_test-key-123456')
        self.assertFalse(first.kwargs['json']['response_format']['json_schema']['strict'])
        self.assertEqual(second.kwargs['json']['response_format'], {'type': 'json_object'})

    def test_groq_gpt_oss_is_strict_and_errors_are_explained(self):
        self.enable_groq()
        answer = {'series': [{'id': 4, 'tags': ['aventure']}]}
        with mock.patch('blueprints.ai.service.requests.request',
                        return_value=self._openai_response(json.dumps(answer))) as request:
            self.client.post('/api/ai/series/4/suggest')
        self.assertTrue(request.call_args.kwargs['json']['response_format']['json_schema']['strict'])
        bad = mock.Mock(status_code=401, ok=False, text='', headers={})
        bad.json.return_value = {'error': {'message': 'Invalid API Key'}}
        with mock.patch('blueprints.ai.service.requests.request', return_value=bad):
            test = self.client.post('/api/ai/test', json={'provider': 'groq'}).get_json()
        self.assertIn('Clé API refusée par Groq', test['error'])

    def test_groq_model_list_keeps_text_models(self):
        self.enable_groq()
        listing = mock.Mock(status_code=200, ok=True, headers={})
        listing.json.return_value = {'data': [
            {'id': 'openai/gpt-oss-20b', 'active': True}, {'id': 'whisper-large-v3', 'active': True},
            {'id': 'meta-llama/llama-guard-4-12b', 'active': True}, {'id': 'groq/compound', 'active': True},
            {'id': 'old-model', 'active': False}, {'id': 'llama-3.3-70b-versatile', 'active': True}]}
        with mock.patch('blueprints.ai.service.requests.request', return_value=listing):
            data = self.client.post('/api/ai/models', json={'provider': 'groq'}).get_json()
        self.assertEqual([m['id'] for m in data['models']], ['llama-3.3-70b-versatile', 'openai/gpt-oss-20b'])

    def _groq_error(self, status, message):
        response = mock.Mock(status_code=status, ok=False, text='', headers={})
        response.json.return_value = {'error': {'message': message}}
        return response

    def test_groq_adapts_completion_tokens_to_model_and_minute_limit(self):
        self.enable_groq('qwen/qwen3.8-27b')
        too_many = self._groq_error(400, '`max_completion_tokens` must be less than or equal to `8192`, the maximum')
        too_large = self._groq_error(413, 'Request too large for model `qwen` on tokens per minute (TPM): '
                                          'Limit 8000, Requested 8692, please reduce your message size')
        answer = {'series': [{'id': 4, 'tags': ['aventure']}]}
        from blueprints.ai import service
        with self.app.app_context(), mock.patch('blueprints.ai.service.requests.request',
                        side_effect=[too_many, too_large, self._openai_response(json.dumps(answer))]) as request:
            cfg = service.load_ai_config()
            service._groq_json(cfg, 'consigne', 'question', service.GENERATE_SCHEMA, 32000)
        sent = [call.kwargs['json']['max_completion_tokens'] for call in request.call_args_list]
        self.assertEqual(sent, [16384, 8192, 7400])

    def test_groq_request_too_large_even_with_small_answer_is_explained(self):
        self.enable_groq()
        too_large = self._groq_error(413, 'Request too large (TPM): Limit 8000, Requested 30172, please reduce')
        from blueprints.ai import service
        with self.app.app_context(), mock.patch('blueprints.ai.service.requests.request', return_value=too_large):
            cfg = service.load_ai_config()
            with self.assertRaises(service.AiError) as caught:
                service._groq_json(cfg, 'consigne', 'question', service.GENERATE_SCHEMA, 1000)
        self.assertIn('30172 tokens demandés, limite 8000', str(caught.exception))

    def test_groq_normalization_is_sent_in_chunks_of_neighbouring_tags(self):
        from blueprints.ai import service
        counts = {f'tag-{i:04d}-{"x" * 20}': 1 for i in range(600)}
        counts.update({'de-gaulle': 2, 'charles-de-gaulle': 1, 'général-de-gaulle': 1})
        chunks = service.normalize_chunks({'provider': 'groq'}, counts)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= service.GROQ_NORMALIZE_CHUNK_CHARS for chunk in chunks))
        gaulle = [chunk for chunk in chunks if 'de-gaulle (2)' in chunk][0]
        self.assertIn('charles-de-gaulle (1)', gaulle)
        self.assertIn('général-de-gaulle (1)', gaulle)
        self.assertEqual(len(service.normalize_chunks({'provider': 'openai'}, counts)), 1)


    # ===== IA de secours et reprise de la création des tags =====

    def enable_with_fallback(self):
        self.client.post('/api/ai/config', json={'provider': 'groq', 'api_key': 'gsk_test_123456789'})
        response = self.client.post('/api/ai/config', json={
            'enabled': True, 'provider': 'anthropic', 'api_key': 'sk-ant-test-123456789',
            'fallbacks': ['groq', 'anthropic', 'inconnu', 'groq', 'openai']})
        self.assertEqual(response.status_code, 200, response.get_json())

    def test_order_sets_primary_and_fallbacks_while_editing_another_ai(self):
        response = self.client.post('/api/ai/config', json={
            'enabled': True, 'provider': 'groq', 'api_key': 'gsk_test_123456789',
            'order': ['aiautotagging', 'groq', 'inconnu', 'openai']})
        self.assertEqual(response.status_code, 200, response.get_json())
        public = self.client.get('/api/ai/config').get_json()
        self.assertEqual(public['provider'], 'aiautotagging')
        self.assertEqual(public['fallbacks'], ['groq', 'openai'])
        self.assertTrue(self.provider('groq')['has_api_key'])
        self.assertEqual(self.client.post('/api/ai/config', json={'order': []}).status_code, 400)

    def test_custom_prompts_are_used_and_can_be_reset(self):
        self.enable()
        from blueprints.ai.service import GENERATE_PROMPT, NORMALIZE_SYSTEM
        public = self.client.get('/api/ai/config').get_json()
        self.assertEqual(public['prompts']['generate']['value'], GENERATE_PROMPT)
        self.assertFalse(public['prompts']['generate']['custom'])
        response = self.client.post('/api/ai/config', json={'prompts': {
            'generate': 'Uniquement des tags de genre.', 'normalize': NORMALIZE_SYSTEM}})
        self.assertEqual(response.status_code, 200, response.get_json())
        prompts = response.get_json()['config']['prompts']
        self.assertTrue(prompts['generate']['custom'])
        self.assertFalse(prompts['normalize']['custom'])  # identique à l'origine
        systems = []

        def fake(cfg, system, user, schema, **kwargs):
            systems.append(system)
            return {'series': []}

        with mock.patch('blueprints.ai.routes.call_json', side_effect=fake):
            self.client.post('/api/ai/tags/generate', json={'scope': 'untagged'})
            self.wait_job()
        self.assertTrue(systems[0].startswith('Uniquement des tags de genre.'))
        self.assertIn('Tags déjà employés dans la bibliothèque', systems[0])
        with mock.patch('blueprints.ai.service.call_json', return_value={'groups': []}) as call:
            self.client.post('/api/ai/config', json={'prompts': {'normalize': 'Fusionne les doublons.'}})
            self.client.post('/api/ai/tags/normalize')
            self.wait_job()
        self.assertEqual(call.call_args.args[1], 'Fusionne les doublons.')
        self.client.post('/api/ai/config', json={'prompts': {'generate': ''}})
        self.assertFalse(self.client.get('/api/ai/config').get_json()['prompts']['generate']['custom'])
        self.assertEqual(self.client.post('/api/ai/config', json={'prompts': {'generate': 'x' * 9000}}).status_code, 400)

    def test_history_can_be_limited_to_one_series(self):
        with self.app.app_context():
            from blueprints.ai.history import add_entry
            add_entry('generate', 'done', '2 séries modifiées', details=[
                {'series_id': 4, 'title': 'Quatre', 'added': ['espace']},
                {'series_id': 5, 'title': 'Cinq', 'added': ['drame']}])
            add_entry('apply', 'done', '1 tag fusionné', details=[{'canonical': 'sf', 'variants': ['SF']}])
        everything = self.client.get('/api/ai/history').get_json()['entries']
        self.assertEqual(len(everything), 2)
        mine = self.client.get('/api/ai/history?series_id=5').get_json()['entries']
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]['details'], [{'series_id': 5, 'title': 'Cinq', 'added': ['drame']}])
        self.assertEqual(mine[0]['details_total'], 1)
        self.assertEqual(self.client.get('/api/ai/history?series_id=99').get_json()['entries'], [])

    def test_fallbacks_are_cleaned_and_listed(self):
        self.enable_with_fallback()
        public = self.client.get('/api/ai/config').get_json()
        # Principal retiré, doublons et inconnus aussi ; OpenAI (sans clé) gardé mais pas prêt.
        self.assertEqual(public['fallbacks'], ['groq', 'openai'])
        self.assertTrue(self.provider('groq')['ready'])
        self.assertFalse(self.provider('openai')['ready'])
        with self.app.app_context():
            from blueprints.ai.service import load_ai_config, provider_chain
            self.assertEqual([c['provider'] for c in provider_chain(load_ai_config())], ['anthropic', 'groq'])

    def test_generation_switches_to_next_ai_when_one_fails(self):
        self.enable_with_fallback()
        from blueprints.ai.service import AiError
        used = []

        def fake(cfg, system, user, schema, **kwargs):
            used.append(cfg['provider'])
            if cfg['provider'] == 'anthropic':
                raise AiError('Crédit Anthropic épuisé')
            payload = json.loads(user.split('\n', 1)[1])
            return {'series': [{'id': item['id'], 'tags': ['secours']} for item in payload]}

        with mock.patch('blueprints.ai.routes.call_json', side_effect=fake):
            self.client.post('/api/ai/tags/generate', json={'scope': 'all'})
            job = self.wait_job()
        self.assertEqual(job['status'], 'done', job)
        # Anthropic essayé une fois, puis laissé de côté pour toute la suite.
        self.assertEqual(used[0], 'anthropic')
        self.assertEqual(set(used[1:]), {'groq'})
        self.assertIn('secours', self.tags(5))
        entry = self.wait_history()[0]
        self.assertEqual(entry['provider'], 'groq')
        self.assertEqual(entry['fallbacks'][0]['provider'], 'anthropic')
        self.assertIn('Crédit Anthropic épuisé', entry['fallbacks'][0]['message'])

    def test_all_ais_failing_lists_each_error(self):
        self.enable_with_fallback()
        from blueprints.ai.service import AiError

        def fake(cfg, *args, **kwargs):
            raise AiError(f'panne {cfg["provider"]}')

        with mock.patch('blueprints.ai.routes.call_json', side_effect=fake):
            self.client.post('/api/ai/tags/generate', json={'scope': 'all'})
            job = self.wait_job()
        self.assertEqual(job['status'], 'error')
        self.assertIn('Claude', job['message'])
        self.assertIn('panne anthropic', job['message'])
        self.assertIn('panne groq', job['message'])

    def test_normalization_skips_tag_only_service_for_next_ai(self):
        self.client.post('/api/ai/config', json={'provider': 'anthropic', 'api_key': 'sk-ant-test-123456789'})
        self.client.post('/api/ai/config', json={'enabled': True, 'provider': 'aiautotagging',
                                                 'fallbacks': ['anthropic']})
        with mock.patch('blueprints.ai.service.call_json', return_value={'groups': []}) as call:
            self.assertEqual(self.client.post('/api/ai/tags/normalize').status_code, 200)
            job = self.wait_job()
        self.assertEqual(job['status'], 'done', job)
        self.assertEqual(call.call_args.args[0]['provider'], 'anthropic')

    def test_suggest_uses_fallback(self):
        self.enable_with_fallback()
        from blueprints.ai.service import AiError

        def fake(cfg, *args, **kwargs):
            if cfg['provider'] == 'anthropic':
                raise AiError('Surcharge')
            return {'series': [{'id': 4, 'tags': ['espace']}]}

        with mock.patch('blueprints.ai.routes.call_json', side_effect=fake):
            data = self.client.post('/api/ai/series/4/suggest').get_json()
        self.assertTrue(data['success'], data)
        self.assertEqual(data['tags'], ['espace'])
        self.assertEqual(data['model'], 'openai/gpt-oss-20b')

    def test_interrupted_generation_resumes_where_it_stopped(self):
        self.enable()
        from blueprints.ai.service import AiError
        sent = []

        def failing(cfg, system, user, schema, **kwargs):
            payload = json.loads(user.split('\n', 1)[1])
            if sent:
                raise AiError('Quota atteint')
            sent.append([item['id'] for item in payload])
            return {'series': [{'id': item['id'], 'tags': ['lot-1']} for item in payload]}

        with mock.patch('blueprints.ai.routes.generate_batch_size', return_value=2), \
                mock.patch('blueprints.ai.routes.call_json', side_effect=failing):
            self.client.post('/api/ai/tags/generate', json={'scope': 'all'})
            job = self.wait_job()
        self.assertEqual(job['status'], 'error')
        self.assertEqual(job['resume']['done'], 2)
        self.assertEqual(job['resume']['total'], 5)
        self.assertEqual(job['resume']['scope'], 'all')

        resumed = []

        def working(cfg, system, user, schema, **kwargs):
            payload = json.loads(user.split('\n', 1)[1])
            resumed.extend(item['id'] for item in payload)
            return {'series': [{'id': item['id'], 'tags': ['lot-2']} for item in payload]}

        with mock.patch('blueprints.ai.routes.generate_batch_size', return_value=2), \
                mock.patch('blueprints.ai.routes.call_json', side_effect=working):
            self.assertEqual(self.client.post('/api/ai/tags/generate', json={'resume': True}).status_code, 200)
            job = self.wait_job()
        self.assertEqual(job['status'], 'done', job)
        self.assertEqual(sorted(resumed + sent[0]), [1, 2, 3, 4, 5])
        self.assertFalse(set(resumed) & set(sent[0]))
        self.assertEqual(job['result'], {'changed': 5, 'added': 5, 'total': 5})
        self.assertIsNone(job['resume'])
        self.assertTrue(self.wait_history(2)[0].get("resumed"))
        # Plus rien à reprendre
        self.assertEqual(self.client.post('/api/ai/tags/generate', json={'resume': True}).status_code, 400)

    def test_stopped_generation_can_be_resumed_or_abandoned(self):
        self.enable()

        def slow(cfg, system, user, schema, **kwargs):
            payload = json.loads(user.split('\n', 1)[1])
            self.client.post('/api/ai/job/stop')
            return {'series': [{'id': item['id'], 'tags': ['vu']} for item in payload]}

        with mock.patch('blueprints.ai.routes.generate_batch_size', return_value=2), \
                mock.patch('blueprints.ai.routes.call_json', side_effect=slow):
            self.client.post('/api/ai/tags/generate', json={'scope': 'all'})
            job = self.wait_job()
        self.assertEqual(job['status'], 'stopped', job)
        self.assertEqual(job['resume']['done'], 2)
        self.assertEqual(self.wait_history()[0]['status'], 'stopped')
        self.assertEqual(self.client.delete('/api/ai/tags/generate').status_code, 200)
        self.assertIsNone(self.client.get('/api/ai/job').get_json()['resume'])
        self.assertEqual(self.client.post('/api/ai/job/stop').status_code, 409)


if __name__ == '__main__':
    unittest.main()
