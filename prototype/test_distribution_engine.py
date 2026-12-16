"""La bibliothèque privée survit au remplacement par une APK sans données initiales."""
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from agent import Advisor, OpenAI, format_rank, merge_advice, validate_result
from catalogue_clients import Catalogues, further_searches, translate_tags
from mobile_engine import Engine
from storage import Store, canonical


class DistributionEngineTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('publications.native_search', return_value=[]))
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

    def test_request_locks_and_schema_respects_the_selected_count(self):
        client = OpenAI('test')
        with patch.object(client, 'send') as send:
            for count, ids in [(3, ['sport', 'rivalry']), (1, []), (5, None)]:
                context = {'maximum_recommendations': count}
                if ids is not None:
                    context.update(request_locked=True, check_ids=ids)
                client.response([], context)
                payload = send.call_args.args[0]
                self.assertEqual('set_request' in [tool['name'] for tool in payload['tools']], ids is None)
                schema = payload['text']['format']['schema']
                recommendations = schema['properties']['recommendations']
                self.assertEqual(recommendations['maxItems'], count)
                checks = recommendations['items']['properties']['checks']
                self.assertEqual(checks.get('maxItems'), len(ids) if ids is not None else None)
                self.assertEqual(checks['items']['properties']['constraint_id'].get('enum'), ids or None)

    def test_local_search_uses_catalogue_equivalents_and_excludes_library(self):
        store = Store(self.runtime, data_root=self.seed)
        store.register(canonical('test', {'id': 0, 'title': 'A vampire story'}))
        work = store.register(canonical('test', {'id': 1, 'title': 'Le bal', 'tags': [
            {'name': 'Yuri'}, {'name': 'Vampire'}]}))
        for query in ('GL', "Girls' Love", 'Vampires'):
            self.assertEqual(store.candidates(query, 'discovery', limit=1)[0]['id'], work['id'])
        store.library_source_ids.add(work['id'])
        self.assertEqual(store.candidates('GL', 'discovery'), [])

    def test_translation_keeps_rare_tag_and_never_drops_an_exclusion(self):
        request = dict(tags=['GL', 'Vampire', 'Yuri'], excluded_tags=['Ghost'])
        vocab = {'tags': ["Girls' Love", 'Vampires', 'Ghosts']}
        translated = translate_tags(request, vocab, "Girls' Love")
        self.assertEqual(translated, dict(tags=["Girls' Love", 'Vampires'], excluded_tags=['Ghosts']))
        self.assertIsNone(translate_tags(request, {'tags': ['Yuri', 'Vampire']}, 'Yuri'))
        self.assertEqual(request['tags'], ['GL', 'Vampire', 'Yuri'])

    def test_unindexed_themes_try_broader_genres_while_retaining_filters(self):
        catalogues = Mock()
        catalogues.taxonomy.return_value = {'tags': [], 'genres': ['Action', 'Fantasy', 'Horror']}
        catalogues.search.return_value = []
        advisor = Advisor(None, catalogues, None)
        args = dict(source='anilist', title='', tags=['Clever Protagonist'], excluded_tags=['Horror'],
                    country='KR', finished=True, limit=15, page=1)
        job = {'cancel': threading.Event()}
        advisor.lookup_discovery_source('anilist', args, '', '', job, ['Action', 'Fantasy'])
        catalogues.search.assert_called_once_with(**dict(args, tags=['Action', 'Fantasy']))
        blocked = advisor.lookup_discovery_source('anilist', dict(args, excluded_tags=['Unknown']),
                                                   '', '', job, ['Action'])
        self.assertTrue(blocked['incompatible'])
        self.assertEqual(catalogues.search.call_count, 1)

    def test_mangaupdates_full_page_of_three_can_continue(self):
        args = dict(source='mangaupdates', tags=['Vampire'], limit=15, page=1)
        routes = list(further_searches([(args, 3)], lambda _: {'tags': ['Vampire']}))
        self.assertIn(dict(args, page=2), routes)

    def test_ranked_sample_retrieves_prominent_themes_without_filtering_main_search(self):
        store = Store(self.runtime, data_root=self.seed)
        catalogues = Catalogues(store, self.runtime)
        request = dict(source='anilist', title='', tags=['Yuri', 'Vampire'], excluded_tags=[],
                       country='', finished=False)
        with patch.object(catalogues, 'taxonomy', return_value={'genres': [], 'tags': request['tags']}), \
                patch.object(catalogues, 'fetch', return_value={'data': {'Page': {'media': []}}}) as fetch:
            catalogues.search(**request)
            self.assertNotIn('minimumTagRank', fetch.call_args.args[2]['query'])
            sample, = catalogues.comparison_searches(request, include_backlist=False)
            catalogues.search(**sample)
            query = fetch.call_args.args[2]['query']
            self.assertIn('minimumTagRank:55', query)
            self.assertIn('SCORE_DESC', query)

    def test_bad_followup_proof_gets_repaired_without_losing_previous_results(self):
        store = Store(self.runtime, data_root=self.seed)
        works = [store.register(canonical('anilist', {
            'id': n, 'title': f'Œuvre {n}', 'tags': [{'name': 'Vampire', 'rank': 95 if n else 12}],
            'synopsis': 'Two vampire sisters arrange a reunion. ' * 5})) for n in range(5)]
        def call(name, **args):
            return dict(type='function_call', call_id=name, name=name, arguments=json.dumps(args))
        def answer(indices, quote='vampire sisters'):
            choices = [dict(candidate_id=works[i]['id'], fit='strong', checks=[], personal_basis=[],
                            evidence=[dict(source_id=works[i]['id'], field='synopsis', quote=quote)]) for i in indices]
            body = dict(status='recommendation', recommendations=choices, message='Choix', reservations=['Partiel'])
            return {'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(body)}]}]}
        catalogues, client = Mock(), Mock()
        catalogues.taxonomy.return_value = {'tags': ['Vampire']}
        catalogues.comparison_searches.return_value = []
        catalogues.reviews_for_comparison.return_value = {}
        catalogues.search.side_effect = lambda **args: works if args['source'] == 'anilist' else []
        def respond(items, context, final_only=False):
            if client.response.call_count == 1:
                return {'output': [call('set_request', summary='vampires', search_tags=['Vampires'],
                                        constraints=[dict(kind='library_scope', value='discovery', user_quote='discovery')]),
                                   call('local_candidates', query='absent'),
                                   call('catalogue_search', source='anilist', title='', tags=['Vampires'])]}
            if client.response.call_count == 2:
                batch = json.loads(items[-1]['output'])['candidates']
                self.assertEqual(batch[-1]['id'], works[0]['id'])
                self.assertTrue(all(c['inspected'] for c in batch))
                return answer(range(1, 5))
            if client.response.call_count == 3:
                return answer([0], 'citation inventée')
            self.assertIn('Citation ou source invalide', items[-1]['content'])
            return answer([0])
        client.response.side_effect = respond
        job = dict(prompt='Vampires', scope='discovery', count=5, cancel=threading.Event(),
                   cost_usd=0, input_tokens=0, output_tokens=0)
        result = Advisor(store, catalogues, client).run(job, lambda _: None)
        self.assertEqual(client.response.call_count, 4)
        self.assertEqual({r['candidate_id'] for r in result['recommendations']}, {w['id'] for w in works})
        self.assertTrue(any(t['tool'] == 'validation' for t in result['trace']))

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
        def review(passages):
            self.assertTrue(all('villainess falls in love with the heroine' in p['citation'] for p in passages))
            return {'output': [{'type': 'message', 'content': [{'type': 'output_text',
                    'text': json.dumps({'supported': list(range(len(passages)))})}]}]}
        client.review_relationships.side_effect = review
        client.search_publications.return_value = {'output': [{'type': 'web_search_call', 'status': 'completed'}]}
        catalogues = Mock()
        catalogues.taxonomy.return_value = {'tags': ['Villainess', 'Fantasy', 'Romance']}
        catalogues.comparison_searches.return_value = []
        catalogues.reviews_for_comparison.return_value = {}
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

    def test_equivalent_uses_independent_routes_and_compares_both_synopses(self):
        prompt = 'je cherche un équivalent de beware the vilainess mais en gl'
        filters = ['finished', 'genre:fantasy', 'genre:romance']
        store = Store(self.runtime, data_root=self.seed, filters=filters)
        reference = store.register(canonical('fixture', {'id': 'ref', 'title': 'Beware the Villainess!',
            'synopsis': 'Melissa mocks the rules of the royal court.', 'tags': [{'name': 'Villainess'}, {'name': 'Comedy'}]}))
        works = [store.register(canonical('fixture', {'id': i, 'title': f'Récit {i}', 'status': 'FINISHED',
            'genres': ['Fantasy', 'Romance'], 'tags': [{'name': 'Yuri'}, {'name': 'Comedy'}],
            'synopsis': 'Two princesses satirize courtly etiquette and fall in love. ' * 3})) for i in range(5)]
        constraints = [{'id': 'gl', 'kind': 'topic', 'value': 'Yuri', 'description': 'Romance GL',
                        'user_quote': 'gl', 'priority': 'core'},
                       {'id': 'trope', 'kind': 'topic', 'value': 'Villainess', 'description': 'Refuse son rôle',
                        'user_quote': 'équivalent de beware the vilainess', 'priority': 'core'}]
        ref_input = {'title_quote': 'beware the vilainess', 'catalogue_title': 'Beware the Villainess!',
                     'comparison_tags': ['Villainess', 'Comedy', 'Unverified']}
        def call(name, **args):
            return dict(type='function_call', name=name, call_id=name, arguments=json.dumps(args))
        def evidence(work, field, quote):
            return {'source_id': work['id'], 'field': field, 'quote': quote}
        ref_proof = evidence(reference, 'synopsis', 'mocks the rules of the royal court')
        choices = [{'candidate_id': w['id'], 'status': 'recommendation', 'fit': 'strong', 'personal_basis': [],
                    'evidence': [], 'checks': [
                        {'constraint_id': 'gl', 'verdict': 'supported', 'explanation': 'GL', 'evidence': [evidence(w, 'tags', 'Yuri')]},
                        {'constraint_id': 'similarity', 'verdict': 'supported', 'explanation': 'Même satire des codes de cour.',
                         'evidence': [ref_proof, evidence(w, 'synopsis', 'satirize courtly etiquette')]}]} for w in works]
        client, catalogues = Mock(), Mock()
        catalogues.taxonomy.return_value = {'tags': ['Villainess', 'Comedy', 'Fantasy', 'Romance', "Girls' Love", 'Girls Love', 'Yuri']}
        catalogues.comparison_searches.return_value = []
        def search(**args):
            self.assertTrue(args['finished'])
            self.assertEqual(args['title'], '')
            self.assertFalse({'Comedy', 'Villainess'} <= set(args['tags']))
            return works if args['source'] == 'mangadex' and 'Comedy' in args['tags'] else []
        catalogues.search.side_effect = search
        answer = {'status': 'recommendation', 'message': 'Cinq récits', 'reservations': [], 'recommendations': choices}
        client.response.side_effect = [
            {'output': [call('set_request', summary=prompt, reference=ref_input, constraints=constraints, search_tags=['Yuri', 'Villainess']),
                        call('local_candidates', query='absent'), call('catalogue_search', source='anilist', title=reference['title'],
                        tags=['Villainess', 'Comedy']), *(call('inspect_work', candidate_id=w['id']) for w in works)]},
            {'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(answer)}]}]}]
        job = {'prompt': prompt, 'scope': 'discovery', 'count': 5, 'mode': 'absolute', 'filters': filters,
               'cancel': threading.Event(), 'input_tokens': 0, 'output_tokens': 0, 'cost_usd': 0}
        advisor = Advisor(store, catalogues, client)
        result = advisor.run(job, lambda _: None)
        self.assertEqual(len(result['recommendations']), 5)
        contract = result['contract']
        self.assertEqual(contract['comparison_tags'], ['Villainess', 'Comedy'])
        self.assertEqual(contract['search_tags'], ['Yuri'])
        self.assertEqual({(c['id'], c['priority']) for c in contract['constraints']}, {('gl', 'strict'), ('similarity', 'strict')})
        routes = next(t['routes'] for t in result['trace'] if t['tool'] == 'discovery_source' and t['arguments']['source'] == 'mangadex')
        self.assertEqual([r['found'] for r in routes], [0, 5, 0])
        inspected = {w['id'] for w in [*works, reference]}
        def errors(choice):
            return validate_result(choice, contract, store, 'discovery', inspected)
        self.assertFalse(errors(choices[0]))
        gl, similar = choices[0]['checks']
        self.assertTrue(errors(dict(choices[0], checks=[dict(gl, evidence=[ref_proof]), similar])))
        self.assertTrue(errors(dict(choices[0], checks=[gl, dict(similar, evidence=similar['evidence'][1:])])))
        self.assertTrue(any('propre équivalent' in m for m in errors(dict(choices[0], candidate_id=reference['id']))))
        explicit = dict(constraints[1], user_quote='une méchante qui refuse son rôle')
        request = dict(reference=ref_input, constraints=[*constraints, explicit])
        advisor.prepare_comparison(request, reference)
        self.assertIn(explicit, request['constraints'])

    def test_mangaupdates_searches_genre_and_category_then_preserves_filters_on_fallback(self):
        store = Store(self.runtime, data_root=self.seed)
        catalogues = Catalogues(store, self.runtime)
        requests = []
        def fetch(source, url, payload=None, ttl=0):
            if url.endswith('/genres'):
                return [{'genre': g} for g in ('Yuri', 'Fantasy', 'Horror')]
            requests.append(dict(payload))
            return {'results': []}
        with patch.object(catalogues, 'fetch', side_effect=fetch):
            self.assertEqual(catalogues.search('mangaupdates', '', ['Girls Love', 'Fantasy', 'Villainess'],
                                               ['Horror'], 'CN', True), [])
        self.assertEqual(requests[0]['category'], ['Villainess'])
        self.assertEqual(requests[1], {'genre': ['Yuri', 'Fantasy'], 'type': ['Manhua'], 'orderby': 'rating',
                                       'exclude_genre': ['Horror'], 'perpage': 3, 'filter': 'completed'})

    def test_reference_lookup_accepts_an_exact_alias_even_outside_requested_filters(self):
        store = Store(self.runtime, data_root=self.seed, filters=['finished'])
        catalogues, client = Mock(), Mock()
        def find(source, title, tags, excluded_tags, country, finished, limit):
            self.assertFalse(finished)
            self.assertEqual(title, 'Série citée')
            store.register(canonical(source, {'id': 'near', 'title': 'Série citée II', 'synopsis': 'Une suite.'}))
            if source == 'anilist':
                store.register(canonical(source, {'id': 'original', 'title': 'Titre original', 'aliases': [title],
                                                   'status': 'RELEASING', 'synopsis': 'Un récit de cour.'}))
        catalogues.search.side_effect = find
        ref = {'title_quote': 'Série citée', 'catalogue_title': 'Titre entièrement différent'}
        work = Advisor(store, catalogues, client).resolve_reference(ref, 'Comme Série citée')
        self.assertEqual(work['title'], 'Titre original')
        self.assertFalse(store.eligibility(work, 'discovery')[0])

    def test_parallel_sources_replace_one_of_five_even_when_a_catalogue_fails(self):
        store = Store(self.runtime, data_root=self.seed, filters=['finished'])
        works = [store.register(canonical('test', {'id': i, 'title': f'Série {i}', 'chapters': 20,
                 'status': 'FINISHED' if i < 5 else '', 'creators': ['Créatrice'],
                 'synopsis': 'A friendship grows into a romance. ' * 6})) for i in range(6)]
        incompatible = store.register(canonical('test', {'id': 42, 'title': 'En cours', 'status': 'RELEASING'}))
        gate = threading.Barrier(7, timeout=5)
        first_done = threading.Event()
        catalogues, client = Mock(), Mock()
        catalogues.taxonomy.return_value = {'tags': ['Romance']}
        catalogues.comparison_searches.return_value = []
        def verify(wid, reason, cancel, until):
            self.assertEqual(wid, works[5]['id'])
            self.assertFalse(until(works[5]))
            store.register(canonical('other', {'id': 15, 'title': 'Série 5', 'status': 'FINISHED', 'creators': ['Créatrice']}))
            self.assertTrue(until(works[5]))
        catalogues.enrich.side_effect = verify
        def find(source, **args):
            gate.wait()
            if source == 'anilist':
                first_done.set()
                return works[:5]
            if source == 'myanimelist':
                raise TimeoutError('Catalogue indisponible')
            if source == 'mangadex':
                self.assertTrue(first_done.wait(3))
                return [works[0], works[5], incompatible]
            return []
        catalogues.search.side_effect = find
        def web(query, platforms):
            self.assertEqual(platforms, ['comix'])
            gate.wait()
            return {'output': [{'type': 'web_search_call', 'status': 'completed'}]}
        client.search_publications.side_effect = web
        def native(source, keyword):
            gate.wait()
            return []
        def call(name, **args):
            return {'type': 'function_call', 'call_id': name, 'name': name, 'arguments': json.dumps(args)}
        def answer(indices):
            choices = [{'candidate_id': works[i]['id'], 'fit': 'strong', 'checks': [], 'personal_basis': [],
                        'evidence': [{'source_id': works[i]['id'], 'field': 'synopsis', 'quote': 'grows into a romance'}]}
                       for i in indices]
            body = {'status': 'recommendation', 'message': 'Choix', 'recommendations': choices, 'reservations': []}
            return {'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(body)}]}]}
        def respond(items, context, final_only=False):
            if client.response.call_count == 1:
                return {'output': [call('set_request', summary='romance', constraints=[]), call('local_candidates', query='absent'),
                                   call('catalogue_search', source='anilist', title='', tags=['Romance']),
                                   *(call('inspect_work', candidate_id=w['id']) for w in works[:5])]}
            if client.response.call_count == 2:
                pooled = json.loads(next(i['output'] for i in items if i.get('type') == 'function_call_output'
                                         and i['call_id'] == 'catalogue_search'))
                self.assertEqual(len(pooled['source_coverage']), 7)
                self.assertEqual(len(pooled['candidates']), 6)
                self.assertEqual(pooled['source_coverage']['myanimelist']['status'], 'unavailable')
                return answer(range(5))
            self.assertIn('Série 5', items[-1]['content'])
            return answer([5, 0, 1, 2, 3])
        client.response.side_effect = respond
        job = {'prompt': 'Une romance', 'scope': 'discovery', 'filters': ['finished'], 'count': 5, 'cancel': threading.Event(),
               'input_tokens': 0, 'output_tokens': 0, 'cost_usd': 0}
        with patch('publications.native_search', side_effect=native):
            result = Advisor(store, catalogues, client).run(job, lambda _: None)
        self.assertEqual([r['candidate_id'] for r in result['recommendations']], [works[i]['id'] for i in [5, 0, 1, 2, 3]])
        self.assertEqual(result['source_coverage']['mangadex']['eligible'], 2)
        self.assertEqual(result['source_coverage']['canvas']['status'], 'empty')
        catalogues.enrich.assert_called_once()

    def test_strict_gl_evidence_belongs_to_the_relationship_check(self):
        store = Store(self.runtime, data_root=self.seed)
        work = store.register(canonical('test', {'id': 8, 'title': 'Témoin', 'genres': ['Romance'],
            'synopsis': 'Un homme retrouve son épouse à la gare.'}))
        contract = {'constraints': [{'id': 'couple', 'kind': 'topic', 'description': 'Romance GL', 'value': 'Yuri', 'priority': 'strict'}]}
        def proof(field, quote):
            return {'field': field, 'quote': quote, 'source_id': work['id']}
        check = {'constraint_id': 'couple', 'verdict': 'supported', 'explanation': 'GL'}
        for field, quote in [('genres', 'Romance'), ('synopsis', 'à la gare')]:
            rec = {'status': 'recommendation', 'fit': 'strong', 'candidate_id': work['id'], 'personal_basis': [],
                   'evidence': [proof('synopsis', 'son épouse')], 'checks': [dict(check, evidence=[proof(field, quote)])]}
            self.assertTrue(any('GL' in error for error in validate_result(rec, contract, store, 'discovery', {work['id']})))

    def test_history_index_and_full_entry_after_thirty_searches(self):
        engine = Engine(self.runtime, self.seed)
        for i in range(35):
            engine.store.save_run({'id': str(i), 'prompt': f'Recherche {i}', 'scope': 'discovery', 'status': 'done',
                                   'result': {'trace': ['détails'], 'work': {'title': f'Titre {i}', 'sources': []}}})
        index = engine.request('history/index')
        self.assertEqual(len(index), 35)
        self.assertEqual(index[-1]['result']['recommendations'][0]['work']['title'], 'Titre 0')
        self.assertNotIn('trace', index[-1]['result'])
        self.assertEqual(engine.request('history/0')['result']['trace'], ['détails'])

    def test_complete_first_selection_can_lose_to_backlist_after_reading_reviews(self):
        store = Store(self.runtime, data_root=self.seed)
        catalogues, client = Catalogues(store, self.runtime), Mock()
        def manga(key, year, synopsis):
            return {'id': key, 'startDate': {'year': year}, 'title': {'english': f'Roman {key}'},
                    'siteUrl': f'https://anilist.co/manga/{key}', 'genres': ['Romance'], 'chapters': 30,
                    'description': synopsis * 5}
        recent = manga(41, 2025, 'Two strangers fall in love over one summer. ')
        older = manga(82, 2004, 'Two rivals grow closer over many winters. ')
        reviews = {'41': 'The relationship moves quickly.', '82': 'The gradual change feels earned.'}
        def fetch(source, url, payload=None, ttl=0):
            query = payload['query']
            if 'GenreCollection' in query:
                return {'data': {'GenreCollection': ['Romance'], 'MediaTagCollection': []}}
            if 'reviews(' in query:
                self.assertEqual(payload['variables']['ids'], [41, 82])
                nodes = [{'id': key, 'reviews': {'nodes': [{'id': key, 'summary': '', 'body': reviews[str(key)],
                                                            'siteUrl': f'https://anilist.co/review/{key}'}]}} for key in (82, 41)]
                return {'data': {'Page': {'media': nodes}}}
            rows = [older] if 'startDate_lesser' in query else [recent]
            return {'data': {'Page': {'media': rows}}}
        def call(name, **args):
            return {'type': 'function_call', 'name': name, 'call_id': name, 'arguments': json.dumps(args)}
        def answer(key, quote):
            item = {'candidate_id': f'anilist:{key}', 'fit': 'strong', 'checks': [], 'personal_basis': [],
                    'evidence': [{'source_id': f'anilist:{key}', 'field': 'synopsis', 'quote': quote}]}
            if key == 82:
                item['evidence'].append({'source_id': 'anilist:82', 'field': 'reader_review_82', 'quote': reviews['82']})
            result = {'status': 'recommendation', 'recommendations': [item], 'message': 'Mon choix', 'reservations': []}
            return {'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(result)}]}]}
        def reply(items, context, final_only=False):
            if client.response.call_count == 1:
                return {'output': [call('set_request', summary='romance', constraints=[]), call('local_candidates', query='rivals'),
                                   call('catalogue_search', source='anilist', title='', tags=['Romance'], excluded_tags=[],
                                        country='', finished=False), call('inspect_work', candidate_id='anilist:41')]}
            if client.response.call_count == 2:
                return answer(41, 'fall in love')
            for passage in ('many winters', 'one summer', *reviews.values()):
                self.assertIn(passage, items[-1]['content'])
            return answer(82, 'grow closer over many winters')
        client.response.side_effect = reply
        job = {'prompt': 'Une romance', 'scope': 'discovery', 'count': 1, 'cancel': threading.Event(),
               'input_tokens': 0, 'output_tokens': 0, 'cost_usd': 0}
        with patch.object(catalogues, 'fetch', side_effect=fetch):
            result = Advisor(store, catalogues, client).run(job, lambda _: None)
            any_year = list(catalogues.comparison_searches({'tags': ['Romance']}, include_backlist=False))
            self.assertTrue(all('before_year' not in q for q in any_year))
        winner, = result['recommendations']
        self.assertEqual(winner['candidate_id'], 'anilist:82')
        self.assertEqual(winner['work']['sources'][0]['fields']['publication_year'], '2004')
        self.assertEqual(winner['work']['sources'][0]['fields']['reader_review_82_url'], 'https://anilist.co/review/82')

    def test_two_choices_expand_across_catalogues_to_five_verified_series(self):
        store = Store(self.runtime, data_root=self.seed)
        works = [store.register(canonical('test', {
            'id': n, 'title': f'Œuvre {n}', 'tags': [{'name': 'Yuri'}, {'name': 'Villainess'}],
            'format': 'ONE_SHOT' if n == 5 else 'MANGA', 'chapters': 1 if n == 5 else 20,
            'synopsis': 'A villainess falls in love with the heroine. ' * 5})) for n in range(6)]
        prompt = 'GL villainess'
        constraints = [{'id': 'relationship', 'kind': 'topic', 'value': 'Yuri', 'description': 'GL',
                        'user_quote': 'GL', 'priority': 'strict'},
                       {'id': 'lead', 'kind': 'topic', 'value': 'Villainess', 'description': 'villainess',
                        'user_quote': 'villainess', 'priority': 'strict'}]
        def call(name, **args):
            return {'type': 'function_call', 'name': name, 'call_id': name, 'arguments': json.dumps(args)}
        def answer(indices):
            choices = [{'candidate_id': works[n]['id'], 'fit': 'strong', 'personal_basis': [], 'evidence': [
                        {'source_id': works[n]['id'], 'field': 'synopsis', 'quote': 'A villainess falls in love with the heroine.'}],
                        'checks': [{'constraint_id': c['id'], 'verdict': 'supported', 'evidence': [
                            {'source_id': works[n]['id'], 'field': 'tags', 'quote': c['value']}]} for c in constraints]}
                       for n in indices]
            body = {'status': 'recommendation', 'recommendations': choices, 'message': 'Choix', 'reservations': ['Partiel']}
            return {'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(body)}]}]}
        catalogues, client = Mock(), Mock()
        catalogues.comparison_searches.return_value = []
        catalogues.taxonomy.side_effect = lambda name: {'tags': ['Girls Love'] if name == 'myanimelist' else ["Girls' Love", 'Villainess']}
        def search(**args):
            if args['source'] == 'anilist' and len(args['tags']) == 2:
                return [works[0], works[1], works[5]]
            if args['source'] == 'myanimelist':
                self.assertEqual(args['tags'], ['Girls Love'])
                return [works[1], works[2]]
            if args['source'] == 'mangadex':
                return works[3:5]
            return []
        catalogues.search.side_effect = search
        initial = {'output': [call('set_request', summary=prompt, constraints=constraints),
                              call('local_candidates', query='aucune fiche en cache'),
                              call('catalogue_search', source='anilist', title='', tags=['Yuri', 'Villainess']),
                              *(call('inspect_work', candidate_id=w['id']) for w in works[:2])]}
        def reply(items, context, final_only=False):
            if client.response.call_count == 1:
                return initial
            if client.response.call_count == 2:
                return answer([0, 1])
            self.assertIn('needs_enrichment', items[-1]['content'])
            return answer([2, 3, 4])
        client.response.side_effect = reply
        job = {'prompt': prompt, 'scope': 'discovery', 'count': 5, 'mode': 'absolute', 'cancel': threading.Event(),
               'cost_usd': 0, 'input_tokens': 0, 'output_tokens': 0}
        result = Advisor(store, catalogues, client).run(job, lambda _: None)
        self.assertEqual([r['candidate_id'] for r in result['recommendations']], [w['id'] for w in works[:5]])
        self.assertEqual(catalogues.search.call_args_list[0].kwargs['limit'], 15)
        client.search_publications.assert_called_once()

    def test_format_preference_changes_replacement_without_excluding_unknown_lengths(self):
        store = Store(self.runtime, data_root=self.seed)
        row = {'id': 42, 'title': {'romaji': 'Court'}, 'format': 'ONE_SHOT', 'siteUrl': '', 'description': 'Une histoire.'}
        short = store.register(canonical('anilist', Catalogues.anilist(row)))
        series = store.register(canonical('test', {'id': 2, 'title': 'Long', 'chapters': 20, 'synopsis': 'Une histoire.'}))
        unknown = store.register(canonical('test', {'id': 3, 'title': 'Inconnu', 'chapters': 1, 'status': 'RELEASING'}))
        def choice(work):
            return {'status': 'recommendation', 'recommendations': [{'candidate_id': work['id'], 'fit': 'strong',
                    'personal_basis': [], 'checks': [], 'evidence': [{'source_id': work['id'], 'field': 'synopsis', 'quote': 'histoire'}]}]}
        for preference, expected in [('prefer_series', series), ('prefer_one_shots', short), ('any', short)]:
            contract = {'constraints': [], 'format_preference': preference}
            result = merge_advice(choice(short), choice(series), contract, store, 'discovery', {short['id'], series['id']}, set(), 1, 'guided')
            self.assertEqual(result['recommendations'][0]['candidate_id'], expected['id'])
            self.assertEqual(format_rank(unknown, preference), 1)

    def test_discovery_checks_catalogue_alias_against_latest_import_and_cache(self):
        title = "Attacking the Girls’ Dormitory of the Demon King"
        alias = "Attacking the Girls' Dormitory of Demon King"
        engine = Engine(self.runtime, self.seed)
        source = canonical('anilist', {'id': 161933, 'title': 'Gonglüe Mowang De Nüsheng Qinshi',
                                       'aliases': [alias]})
        work = engine.store.register(source)
        self.assertTrue(engine.store.eligibility(work, 'discovery')[0])
        rows = [{'titre': title, 'statut': 'À lire'}]
        engine.request('mangatime/library', {'library': rows})
        self.assertEqual(engine.request('mangatime/library'), rows)
        with patch('mobile_engine.threading.Thread.start'):
            engine.start({'prompt': 'gl villainess'}, 'test')
        self.assertEqual(engine.store.profile()['total'], 1)
        for store in (engine.store, Engine(self.runtime, self.seed).store):
            self.assertFalse(store.eligibility(store.get(work['id']), 'discovery')[0])
            self.assertEqual(store.candidates('', 'discovery'), [])
            sequel = store.register(canonical('test', {'id': 2, 'title': alias + ' II'}))
            self.assertTrue(store.eligibility(sequel, 'discovery')[0])
        engine.request('mangatime/library', {'library': []})
        reopened = Engine(self.runtime, self.seed).store
        self.assertTrue(reopened.eligibility(reopened.get(work['id']), 'discovery')[0])

    def test_refreshed_alias_excludes_previously_eligible_candidate(self):
        title = 'Chronicles of the Silver Dragon Queen'
        store = Store(self.runtime, library=[{'titre': title, 'statut': 'Terminé'}], data_root=self.seed)
        row = {'id': 123, 'title': 'Un autre nom'}
        work = store.register(canonical('test', row))
        self.assertTrue(store.eligibility(work, 'discovery')[0])
        store.register(canonical('test', dict(row, aliases=['Chronicles of Silver Dragon Queen'])))
        self.assertFalse(store.eligibility(work, 'discovery')[0])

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

    def test_snapshot_uses_export_date_and_resists_an_older_background_sync(self):
        engine = Engine(self.runtime, self.seed)
        rows = [{'titre': 'Lecture', 'statut': 'À lire'}]
        engine.mangatime.save(':lecture', {'id': 'test', 'title': 'Lecture', 'user_related': None}, False)
        with engine.mangatime.connect() as db:
            stamp = db.execute('SELECT observed_at FROM mangatime_links').fetchone()[0]
        self.assertEqual(engine.request('mangatime/library', {'library': rows, 'exported_at': stamp - 5}), [])
        self.assertEqual(engine.request('mangatime/library', {'library': rows, 'exported_at': stamp + 5}), rows)
        restarted = Engine(self.runtime, self.seed)
        self.assertEqual(restarted.request('mangatime/library', {'library': [], 'exported_at': stamp - 5}), rows)
        self.assertEqual(restarted.request('mangatime/snapshot'), {'rows': rows, 'exported_at': stamp + 5, 'has_import': True})

    def test_bad_import_keeps_last_library(self):
        engine = Engine(self.runtime, self.seed)
        with self.assertRaises(ValueError):
            engine.request('mangatime/library', {'library': [{'titre': None}]})
        self.assertEqual(Engine(self.runtime, self.seed).store.library, [])
