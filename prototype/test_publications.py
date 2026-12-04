import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agent import Advisor, OpenAI
from publications import discover, parse_series, series_page
from storage import Store

TAPAS = 'https://tapas.io/series/knight/info'
CANVAS = 'https://www.webtoons.com/en/canvas/knight-gl/list?title_no=42'
COMIX = 'https://comix.to/title/abc-knight'
DESCRIPTION = ('A knight enters a tournament to marry the woman she loves. '
               'A mage helps her navigate the enchanted forest and prepare for the challenges. '
               'The knight discovers who she wants to become along the way.')


def tapas(status='Completed series', kind='Comic'):
    return f'''<meta property="og:url" content="{TAPAS}">
    <meta property="og:title" content="Read Knight | Tapas Web Community">
    <a class="stats__row">{kind}</a><span class="description__body">{DESCRIPTION}</span>
    <a class="creator__item">Artist A</a><a class="genre-btn">Romance</a>
    <a class="genre-btn">Fantasy</a><a class="tags__item">#magic</a>
    <span class="schedule-label">{status}</span>'''


def feed(*urls):
    return {'output': [{'type': 'web_search_call', 'status': 'completed',
                        'action': {'sources': [{'url': url} for url in urls]}}]}


class PublicationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name), library=[], filters=['finished', 'genre:romance', 'genre:fantasy'])

    def test_rejects_reader_pages_unrelated_hosts_and_novels(self):
        for url in [TAPAS + '/chapter-1', 'https://tapas.io@elsewhere.com/series/knight',
                    CANVAS.replace('/canvas/', '/fantasy/'), COMIX + '/chapter-42']:
            self.assertIsNone(series_page(url))
        page = series_page(TAPAS)
        self.assertIsNone(parse_series(page, tapas(kind='Novel')))
        self.assertIsNone(parse_series(page, tapas().replace('knight/info', 'unrelated/info')))
        work = self.store.register(parse_series(page, tapas(status='Updates Fridays')))
        self.assertFalse(self.store.eligibility(work, 'discovery')[0])

    def test_native_canvas_and_tapas_resolve_one_work_and_retain_history_identity(self):
        canvas = f'''<meta property="og:url" content="{CANVAS}"><meta property="og:title" content="Knight - GL">
        <meta property="og:description" content="{DESCRIPTION}">
        <meta property="com-linewebtoon:webtoon:author" content="Artist A">
        <h3 class="_challengeTitle">Knight - GL</h3><p class="genre">Fantasy</p>
        <p class="genre">Romance</p><p class="day_info"><span>END</span>COMPLETED</p>'''
        def load(page):
            return parse_series(page, tapas() if page[0] == 'tapas' else canvas)
        search = Mock(return_value=[CANVAS, CANVAS + '&page=2'])
        works, unreadable = discover(feed(TAPAS, TAPAS), ['tapas', 'canvas'], self.store, 'witch', loader=load, search=search)
        search.assert_called_once_with('canvas', 'witch')
        self.assertEqual(unreadable, [])
        self.assertEqual(len(works), 1)
        work = works[0]
        self.assertEqual({s['id'] for s in work['sources']}, {'canvas:42', 'tapas:knight'})
        self.assertTrue(self.store.eligibility(work, 'discovery')[0])
        self.store.remember({'status': 'done', 'result': {'status': 'recommendation', 'candidate_id': work['id'],
                                                        'work': self.store.card(work)}})
        self.assertFalse(self.store.eligibility(work, 'discovery')[0])

    def test_failed_web_search_still_uses_native_pages_and_updates_status(self):
        source = parse_series(series_page(TAPAS), tapas(status='Updates Fridays'))
        work = self.store.register(source)
        self.assertFalse(self.store.eligibility(work, 'discovery')[0])
        works, _ = discover({}, ['tapas', 'comix'], self.store, 'witch', search=lambda p, q: [TAPAS],
                            loader=lambda page: parse_series(page, tapas()))
        self.assertEqual([w['id'] for w in works], [work['id']])
        self.assertTrue(self.store.eligibility(work, 'discovery')[0])

    def test_comix_accepts_only_matching_detail_record_and_rating_with_votes(self):
        row = {'hid': 'abc', 'title': 'Knight', 'type': 'manhwa', 'status': 'finished', 'originalLanguage': 'ko',
               'synopsis': DESCRIPTION, 'genres': [{'title': 'Romance'}, {'title': 'Fantasy'}],
               'authors': [{'title': 'Artist A'}], 'ratedAvg': 8.6, 'ratedCount': 310}
        html = '<script type="application/json" id="initial-data">' + json.dumps(
            {'queries': {'["manga","detail","abc"]': row}}) + '</script>'
        source = parse_series(series_page(COMIX), html)
        self.assertEqual(source['fields']['community_rating'], '8.6/10 (310 votes)')
        self.assertEqual((source['country'], source['status']), ('KR', 'FINISHED'))
        self.assertIsNone(parse_series(series_page(COMIX.replace('abc-', 'other-')), html))

    def test_advisor_can_choose_creator_only_work_and_accounts_for_web_search(self):
        def call(name, **kwargs):
            return {'type': 'function_call', 'name': name, 'call_id': name, 'arguments': json.dumps(kwargs)}
        item = {'candidate_id': 'tapas:knight', 'message': 'Knight', 'why_this': 'Une chevalière et un mage.',
                'checks': [], 'personal_basis': [], 'reservations': [], 'fit': 'strong',
                'evidence': [{'source_id': 'tapas:knight', 'field': 'synopsis', 'quote': 'A mage helps her'}]}
        final = {'status': 'recommendation', 'message': 'Knight', 'recommendations': [item], 'reservations': []}
        client = Mock()
        client.search_publications.return_value = dict(feed(TAPAS), usage={'input_tokens': 100, 'output_tokens': 20})
        client.response.side_effect = [
            {'output': [call('set_request', summary='GL fantasy', constraints=[]), call('local_candidates', query='witch'),
                        call('publication_search', query='finished GL fantasy comics', keyword='witch', platforms=['tapas'])]},
            {'output': [call('inspect_work', candidate_id='tapas:knight')]},
            {'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(final)}]}]}]
        job = {'prompt': 'GL fantasy', 'scope': 'discovery', 'count': 1, 'cancel': threading.Event(),
               'cost_usd': 0, 'input_tokens': 0, 'output_tokens': 0}
        catalogues = Mock()
        catalogues.search.return_value = []
        catalogues.taxonomy.return_value = {'tags': ['Fantasy', 'Romance']}
        with patch('publications.load_html', return_value=tapas()), patch('publications.native_search',
                side_effect=lambda source, keyword: [TAPAS] if source == 'tapas' else []):
            result = Advisor(self.store, catalogues, client).run(job, lambda _: None)
        self.assertEqual(result['recommendations'][0]['work']['sources'][0]['url'], TAPAS)
        self.assertEqual(job['web_search_calls'], 1)
        self.assertEqual(job['cost_usd'], 0.0104)
        with patch.object(OpenAI, 'send') as send:
            OpenAI('test').search_publications('witch', ['tapas', 'comix'])
        self.assertEqual(send.call_args.args[0]['tools'][0]['filters']['allowed_domains'], ['tapas.io', 'comix.to'])
