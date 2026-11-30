"""Discovery of comics from their public series pages, including independent publications."""
import json
import re
import urllib.error
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from itertools import zip_longest
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from storage import canonical


DOMAINS = {'tapas': 'tapas.io', 'canvas': 'webtoons.com', 'comix': 'comix.to'}


def series_page(url):
    """Canonical series URL and identity. Never follow chapter, collection or reader links."""
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme != 'https':
        return None
    host, path = parts.netloc.lower(), parts.path.rstrip('/')
    if host in ('tapas.io', 'm.tapas.io'):
        match = re.fullmatch(r'/series/([a-zA-Z0-9_-]+)(?:/info)?', path)
        if match:
            slug = match[1]
            return 'tapas', slug, f'https://tapas.io/series/{slug}/info'
    if host in ('www.webtoons.com', 'm.webtoons.com', 'webtoons.com'):
        number = parse_qs(parts.query).get('title_no', [])
        if re.fullmatch(r'/[a-z]{2,7}/canvas/[\w.%-]+/list', path) and len(number) == 1 and re.fullmatch(r'[0-9]+', number[0]):
            return 'canvas', number[0], f'https://www.webtoons.com{path}?title_no={number[0]}'
    if host == 'comix.to':
        match = re.fullmatch(r'/title/([a-z0-9]+)(?:-[a-zA-Z0-9_%.-]+)?', path)
        if match:
            return 'comix', match[1], 'https://comix.to' + path
    return None


class PageFields(HTMLParser):
    """Read only the metadata and labelled series fields used by the three platforms."""
    classes = {'description__body', 'tags__item', 'creator__item', 'genre-btn', 'schedule-label',
               'genre', 'day_info', 'stats__row', '_challengeTitle'}
    void = {'br', 'img', 'meta', 'link', 'hr', 'input', 'source', 'wbr', 'area', 'base', 'embed', 'param', 'track', 'col'}

    def __init__(self):
        super().__init__()
        self.meta = {}
        self.values = defaultdict(list)
        self.stack = []

    def handle_starttag(self, tag, attrs):
        data = dict(attrs)
        if tag == 'meta':
            self.meta[data.get('property')] = data.get('content', '')
        if tag == 'br':
            self.handle_data(' ')
        if tag in self.void:
            return
        fields = self.classes.intersection((data.get('class') or '').split())
        if tag == 'script' and data.get('id') == 'initial-data' and data.get('type') == 'application/json':
            fields = {'initial-data'}
        self.stack.append((tag, fields, []))

    def handle_data(self, data):
        for _, fields, chunks in reversed(self.stack):
            if fields:
                chunks.append(data)
                break

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                for _, fields, chunks in self.stack[index:]:
                    for field in fields:
                        value = ''.join(chunks).strip()
                        if value and value not in self.values[field]:
                            self.values[field].append(value)
                del self.stack[index:]
                break


def parse_series(page, html):
    source, key, url = page
    doc = PageFields()
    doc.feed(html)
    fields = doc.values
    cover = doc.meta.get('og:image')
    if source == 'comix':
        state = json.loads(next(iter(fields['initial-data']), '{}'))
        record = (state.get('queries') or {}).get(json.dumps(['manga', 'detail', key], separators=(',', ':'))) or {}
        if record.get('hid') != key or record.get('type') not in ('manga', 'manhwa', 'manhua', 'other'):
            return None
        row = {'title': record['title'], 'aliases': record.get('altTitles') or [], 'language': record.get('originalLanguage'),
               'synopsis': record.get('synopsis'), 'status': {'on_hiatus': 'HIATUS', 'discontinued': 'CANCELLED'}.get(record.get('status'), record.get('status')),
               'genres': [g['title'] for g in record.get('genres') or []],
               'tags': [{'name': t['title']} for t in record.get('tags') or []],
               'creators': [a['title'] for a in (record.get('authors') or []) + (record.get('artists') or [])]}
        if record.get('ratedAvg') and record.get('ratedCount'):
            row['rating'] = f"{record['ratedAvg']}/10 ({record['ratedCount']} votes)"
        poster = (record.get('poster') or {}).get('medium')
        if poster and poster.startswith('/images/covers/'):
            cover = urljoin(url, poster)
    else:
        canonical_page = series_page(doc.meta.get('og:url'))
        if not canonical_page or canonical_page[:2] != page[:2]:
            return None
        if source == 'tapas':
            if 'Comic' not in fields['stats__row']:
                return None
            heading = re.fullmatch(r'Read (.+) \| Tapas(?: Web Community| Comics)?', doc.meta.get('og:title', ''))
            if not heading:
                return None
            row = {'title': heading[1], 'synopsis': next(iter(fields['description__body']), ''),
                   'creators': fields['creator__item'], 'genres': fields['genre-btn'],
                   'tags': [{'name': t.lstrip('#')} for t in fields['tags__item']],
                   'status': 'FINISHED' if 'Completed series' in fields['schedule-label'] else ''}
        else:
            if not fields['_challengeTitle']:
                return None
            status = ' '.join(fields['day_info']).upper()
            row = {'title': doc.meta.get('og:title'), 'synopsis': doc.meta.get('og:description'),
                   'creators': [doc.meta.get('com-linewebtoon:webtoon:author')], 'genres': fields['genre'],
                   'status': 'FINISHED' if re.search(r'COMPLETED|TERMINÉ', status) else ''}
    if not row.get('title') or not row.get('synopsis'):
        return None
    base_title = re.sub(r'\s*(?:[-–~]\s*GL|\[GL\]|\(GL\))\s*$', '', row['title'], flags=re.I).strip()
    if base_title and base_title != row['title']:
        row.setdefault('aliases', []).append(base_title)
    result = canonical(source, dict(row, id=key, url=url))
    if cover and urlsplit(cover).scheme == 'https' and urlsplit(cover).hostname in (
            'us-a.tapas.io', 'webtoon-phinf.pstatic.net', 'shared-comic.pstatic.net', 'comix.to'):
        result['fields']['cover_url'] = cover
    return result


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def load_html(url):
    request = urllib.request.Request(url, headers={'User-Agent': 'RecoLecture/1.0', 'Accept-Language': 'en'})
    with urllib.request.build_opener(NoRedirect()).open(request, timeout=7) as response:
        raw = response.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError('Fiche trop volumineuse.')
        return raw.decode('utf-8', errors='replace')


def load_series(page):
    return parse_series(page, load_html(page[2]))


class SearchResults(HTMLParser):
    def __init__(self, url):
        super().__init__()
        self.url = url
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            data = dict(attrs)
            if data.get('href') and (data.get('data-series-id') or '_card_item' in (data.get('class') or '').split()):
                self.links.append(urljoin(self.url, data['href']))


def native_search(platform, keyword):
    if platform == 'tapas':
        url = 'https://tapas.io/search?' + urlencode({'q': keyword, 't': 'TAG'})
    else:
        url = 'https://www.webtoons.com/en/search/canvas?' + urlencode({'keyword': keyword})
    html = load_html(url)
    results = SearchResults(url)
    results.feed(html)
    return results.links


def discover(response, platforms, store, keyword, loader=None, search=None):
    """Take URLs from the search provider, and all candidate facts from the actual pages."""
    by_source = {name: [] for name in platforms}
    seen = set()

    def collect(url):
        page = series_page(url)
        if page and page[0] in by_source and page[:2] not in seen:
            seen.add(page[:2])
            by_source[page[0]].append(page)

    loader = loader or load_series
    search = search or native_search
    output = response.get('output', [])
    calls = [item for item in output if item.get('type') == 'web_search_call' and item.get('status') == 'completed']
    for item in output:
        for part in item.get('content', []) if item.get('type') == 'message' else []:
            for annotation in part.get('annotations', []):
                if calls and annotation.get('type') == 'url_citation':
                    collect(annotation.get('url'))
    for call in calls:
        for ref in call.get('action', {}).get('sources', []):
            collect(ref.get('url'))
    works, unreadable = {}, []
    with ThreadPoolExecutor(max_workers=3) as pool:
        missing = [name for name in by_source if name in ('canvas', 'tapas') and not by_source[name]]
        lookups = {name: pool.submit(search, name, keyword) for name in missing}
        for name, future in lookups.items():
            try:
                for url in future.result():
                    collect(url)
            except (OSError, ValueError):
                unreadable.append(DOMAINS[name])
        pages = [p for group in zip_longest(*by_source.values()) for p in group if p][:9]
        pending = [(page, pool.submit(loader, page)) for page in pages]
        for page, future in pending:
            try:
                source = future.result()
            except (OSError, ValueError, KeyError, TypeError):
                source = None
            if source:
                work = store.register(source)
                works[work['id']] = work
            else:
                unreadable.append(page[2])
    return list(works.values()), unreadable
