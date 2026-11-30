"""La bibliothèque privée survit au remplacement par une APK sans données initiales."""
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from agent import Advisor
from mobile_engine import Engine
from storage import Store, canonical


class DistributionEngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.seed = self.root / 'seed'
        self.seed.mkdir()
        audit = self.seed / 'recherche-catalogues/audit-complet/resultats-revus.json'
        audit.parent.mkdir(parents=True)
        audit.write_text('{"date":"2026-11-26","sources":{}}', encoding='utf-8')
        self.library = self.seed / 'mangatime-20261119-134639-04c64935.json'
        self.library.write_text('[]', encoding='utf-8')
        self.runtime = self.root / 'runtime'

    def test_discovery_saves_four_validated_titles_plus_the_single_followup(self):
        prompt = 'gl vilainess'
        filters = ['finished', 'genre:fantasy', 'genre:romance']
        store = Store(self.runtime, data_root=self.seed, filters=filters)
        works, choices = [], []
        constraints = [{'id': word, 'description': word, 'kind': 'topic', 'user_quote': word,
                        'value': word, 'priority': 'strict'} for word in prompt.split()]
        for index in range(5):
            source = canonical('anilist', {'id': index, 'title': f'Œuvre {index}', 'status': 'FINISHED',
                                           'genres': ['Romance', 'Fantasy'],
                                           'synopsis': ('The villainess falls in love with the heroine. ' * 4).strip()})
            work = store.register(source)
            works.append(work)
            choice = {'candidate_id': work['id'], 'fit': 'strong', 'personal_basis': [], 'evidence': []}
            choices.append(choice)
            choice['checks'] = [{'constraint_id': c['id'], 'verdict': 'supported', 'explanation': 'Synopsis',
                                 'evidence': [{'source_id': source['id'], 'field': 'synopsis',
                                               'quote': 'The villainess falls in love with the heroine'}]} for c in constraints]
        def tool(name, **args):
            return {'type': 'function_call', 'name': name, 'call_id': name, 'arguments': json.dumps(args)}
        def answer(choices, message):
            result = dict(status='recommendation', recommendations=choices, message=message, reservations=['Pour la dernière place.'])
            return {'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(result)}]}]}
        client = Mock()
        catalogues = Mock()
        catalogues.search.return_value = works[:4]
        client.response.side_effect = [
            {'output': [tool('set_request', summary=prompt, constraints=constraints),
                        tool('local_candidates', query='villainess'), tool('catalogue_search', source='anilist', title='', tags=['Villainess']),
                        *(tool('inspect_work', candidate_id=w['id']) for w in works[:4])]},
            answer(choices[:4], 'Quatre titres'),
            {'output': [tool('inspect_work', candidate_id=works[4]['id'])]},
            answer(choices[4:], 'Pour compléter la sélection à cinq, j’ajouterais le dernier titre.')]
        job = {'prompt': prompt, 'scope': 'discovery', 'count': 5, 'mode': 'absolute',
               'filters': filters, 'cancel': threading.Event(),
               'input_tokens': 0, 'output_tokens': 0, 'cost_usd': 0}
        with patch('agent.discover', return_value=([works[4]], [])):
            result = Advisor(store, catalogues, client).run(job, lambda _: None)
        store.save_run({'id': 'villainess-delta', 'prompt': prompt, 'scope': 'discovery', 'status': 'done', 'result': result})
        saved = next(run['result'] for run in Engine(self.runtime, self.seed).request('history') if run['id'] == 'villainess-delta')
        self.assertEqual([r['work']['id'] for r in saved['recommendations']], [w['id'] for w in works])
        self.assertNotIn('ajouterais', saved['message'])
        self.assertEqual(saved['reservations'], [])

    def test_fresh_public_install_contains_no_personal_data(self):
        engine = Engine(self.runtime, self.seed)
        self.assertEqual(engine.request('history'), [])
        self.assertEqual(engine.request('mangatime/library'), [])

    def test_bootstrap_keeps_library_and_history_across_public_update(self):
        rows = [{'titre': 'Lecture personnelle de test', 'statut': 'À lire',
                 'note': None, 'note_privee': 'Une annotation', 'type': None, 'listes': []}]
        self.library.write_text(json.dumps(rows), encoding='utf-8')
        original = Engine(self.runtime, self.seed)
        original.store.save_run({'id': 'old-run', 'status': 'done', 'scope': 'discovery', 'prompt': 'Une ancienne demande',
                                 'result': {'status': 'no_match'}})
        self.library.write_text('[]', encoding='utf-8')
        updated = Engine(self.runtime, self.seed)
        self.assertEqual(updated.store.library, rows)
        self.assertEqual(updated.request('history')[0]['id'], 'old-run')

    def test_imported_export_survives_restart_including_explicit_empty_library(self):
        engine = Engine(self.runtime, self.seed)
        rows = [{'titre': 'Une nouvelle lecture', 'statut': 'En pause'}]
        self.assertEqual(engine.request('mangatime/library', {'library': rows}), rows)
        restarted = Engine(self.runtime, self.seed)
        self.assertEqual(restarted.store.library, rows)
        restarted.request('mangatime/library', {'library': []})
        self.assertEqual(Engine(self.runtime, self.seed).store.library, [])

    def test_bad_import_keeps_last_library(self):
        engine = Engine(self.runtime, self.seed)
        with self.assertRaises(ValueError):
            engine.request('mangatime/library', {'library': [{'titre': None}]})
        self.assertEqual(Engine(self.runtime, self.seed).store.library, [])
