"""Adaptateurs bornés aux API publiques, cache local et limitation de débit."""
import hashlib
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from storage import RUNTIME, canonical, norm, narrative_quality, theme_key

CATALOGUES = ('anilist', 'mangadex', 'myanimelist', 'mangaupdates')

FIELDS = '''id format startDate{year} title{romaji english native} synonyms countryOfOrigin status chapters genres
averageScore stats{scoreDistribution{amount}}
tags{name rank isMediaSpoiler isGeneralSpoiler} description(asHtml:false) siteUrl
staff(perPage:8){edges{node{name{full}}}}'''


GL_LABELS = {'myanimelist': 'Girls Love', 'anilist': 'Yuri', 'mangadex': "Girls' Love"}


def translate_tags(request, vocab, gl_label):
    known = {norm(t): t for t in [*vocab.get('genres', []), *vocab['tags']]}
    equivalents = {theme_key(t): t for t in known.values()}
    translated = dict(request)
    for field in ('tags', 'excluded_tags'):
        labels = []
        for tag in request.get(field, []):
            key = theme_key(tag)
            preferred = gl_label if key == 'girlslove' else tag
            match = known.get(norm(preferred)) or equivalents.get(key)
            if match and match not in labels:
                labels.append(match)
            if not match and field == 'excluded_tags':
                return None
        translated[field] = labels
    if request.get('tags') and not translated['tags'] and not request.get('title'):
        return None
    return translated


def further_searches(searches, taxonomy):
    """Translate a thematic search to each index, paginate, then relax retrieval tags."""
    if not searches:
        return
    # Prefer the original theme over follow-up lookups for individual titles.
    base = next((args for args, _ in searches if not args.get('title')), searches[0][0])
    base = dict({'title': '', 'tags': [], 'excluded_tags': [], 'country': '',
                 'finished': False, 'limit': 8, 'page': 1}, **base)
    def alternatives():
        for source, label in GL_LABELS.items():
            if source == base['source']:
                continue
            request = dict(base, source=source, page=1)
            if base['tags'] or base['excluded_tags']:
                try:
                    vocab = taxonomy(source)
                except (OSError, ValueError, RuntimeError):
                    continue
                request = translate_tags(request, vocab, label)
                if request is None:
                    continue
            yield request
    other = alternatives()
    first = next(other, None)
    if first:
        yield first
    for args, n in reversed(searches):
        page_size = args.get('limit', 6)
        if args['source'] == 'mangaupdates':
            page_size = min(3, page_size)
        if n >= page_size and args.get('page', 1) < 100:
            following = dict(args, page=args.get('page', 1) + 1)
            if not any(previous == following for previous, _ in searches):
                yield following
    yield from other
    if len(base['tags']) > 1:
        for i in reversed(range(len(base['tags']))):
            yield dict(base, tags=base['tags'][:i] + base['tags'][i+1:], page=1)
        if len(base['tags']) > 2:
            for tag in base['tags']:
                yield dict(base, tags=[tag], page=1)


class Catalogues:
    def __init__(self, store=None, runtime=RUNTIME):
        self.store = store
        self.cache = runtime / 'catalogue-cache'
        self.cache.mkdir(parents=True, exist_ok=True)
        self.locks = {s: threading.Lock() for s in ('anilist', 'mangadex', 'mangaupdates', 'myanimelist')}
        self.last = {s: 0 for s in self.locks}

    @staticmethod
    def same_identity(left, right):
        def aliases(work):
            return {norm(work['title'])} | {norm(a) for s in work['sources'] for a in s['aliases'] if norm(a)}
        def authors(work):
            return {''.join(sorted(re.findall(r'\w+', name.casefold()))) for s in work['sources'] for name in s['creators'] if name}
        return bool(aliases(left) & aliases(right) and authors(left) & authors(right))

    def enrich(self, candidate_id, reason, cancel=None, until=None):
        """Cherche les alias dans les catalogues complémentaires, avec contrôle d'identité."""
        work = self.store.get(candidate_id)
        if not work:
            raise ValueError('Œuvre inconnue.')
        titles = list(dict.fromkeys([work['title']] + [a for s in work['sources'] for a in s['aliases'] if a]))
        # Une variante latine et une variante native : ne pas rester prisonnier d'un seul titre.
        native = next((a for a in titles[1:] if any(ord(c) > 0x3000 for c in a)), None)
        alternative = next((a for a in titles[1:] if norm(a) != norm(titles[0])), None)
        queries = list(dict.fromkeys([titles[0]] + ([native or alternative] if native or alternative else [])))
        existing = {s['catalogue'] for s in work['sources']}
        catalogues = ('anilist', 'mangadex', 'mangaupdates', 'myanimelist') if until else ('mangaupdates', 'anilist', 'mangadex')
        targets = [s for s in catalogues if s not in existing]
        if not targets:
            targets = ['mangaupdates', 'anilist']
        attempts, confirmed, unconfirmed = [], [], []
        for source in targets:
            if until and until(work):
                break
            matched = False
            for title in queries:
                if cancel is not None and cancel.is_set():
                    raise InterruptedError('Enrichissement annulé.')
                try:
                    found = self.search(source, title, [], [], '', False, 2)
                    if isinstance(found, dict):
                        attempts.append({'source': source, 'title': title, 'error': found.get('error', 'Recherche échouée')})
                        continue
                    attempts.append({'source': source, 'title': title, 'results': len(found)})
                    for other in found:
                        if other['id'] == work['id'] or self.same_identity(work, other):
                            self.store.attach_verified_sources(work, other)
                            confirmed.extend(s['id'] for s in other['sources'])
                            matched = True
                        else:
                            unconfirmed.append({'id': other['id'], 'title': other['title'], 'reason': 'Identité non confirmée : titre et créateur doivent correspondre.'})
                    if matched:
                        break
                except Exception as error:
                    attempts.append({'source': source, 'title': title, 'error': str(error)[:350]})
        return {'candidate_id': candidate_id, 'reason': reason, 'attempts': attempts,
                'confirmed_sources': list(dict.fromkeys(confirmed)), 'unconfirmed_matches': unconfirmed[:6],
                'quality': narrative_quality(work), 'work': self.store.card(work, full=True),
                'note': 'Pas de résultat ne prouve pas l’absence de l’œuvre. Les tags et titres seuls ne décrivent pas tout un univers.'}

    def fetch(self, source, url, payload=None, ttl=86400):
        key = hashlib.sha256(json.dumps([url, payload], sort_keys=True).encode()).hexdigest()
        file = self.cache / (source + '-' + key + '.json')
        if file.exists() and time.time() - file.stat().st_mtime < ttl:
            return json.loads(file.read_text(encoding='utf-8'))
        with self.locks[source]:
            interval = {'anilist': 2.2, 'mangadex': 0.7, 'mangaupdates': 1.3, 'myanimelist': 1.1}[source]
            time.sleep(max(0, interval - (time.monotonic() - self.last[source])))
            for attempt in range(2):
                self.last[source] = time.monotonic()
                request = urllib.request.Request(url, data=json.dumps(payload).encode() if payload is not None else None,
                    headers={'Content-Type': 'application/json', 'User-Agent': 'RecoLecture-personal-prototype/0.1'})
                try:
                    with urllib.request.urlopen(request, timeout=7 if source == 'myanimelist' else 25) as response:
                        data = json.load(response)
                    if isinstance(data, dict) and data.get('errors'):
                        raise ValueError('Erreur GraphQL : ' + str(data['errors'])[:500])
                    file.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
                    return data
                except urllib.error.HTTPError as error:
                    if error.code in (429, 500, 502, 503, 504) and attempt == 0 and source != 'myanimelist':
                        retry = error.headers.get('Retry-After', '8')
                        time.sleep(min(20, int(retry) if retry.isdigit() else 8))
                        continue
                    raise ValueError(f'{source} indisponible (HTTP {error.code}).') from None

    def taxonomy(self, source):
        if source == 'myanimelist':
            data = self.fetch(source, 'https://api.jikan.moe/v4/genres/manga', ttl=604800)
            return {'tags': {x['name']: x['mal_id'] for x in data['data']}}
        if source == 'anilist':
            data = self.fetch(source, 'https://graphql.anilist.co', {'query': '{GenreCollection MediaTagCollection{name category}}'}, 604800)['data']
            return {'genres': data['GenreCollection'], 'tags': [x['name'] for x in data['MediaTagCollection']]}
        if source == 'mangadex':
            data = self.fetch(source, 'https://api.mangadex.org/manga/tag', ttl=604800)
            return {'tags': {x['attributes']['name']['en']: x['id'] for x in data['data']}}
        if source == 'mangaupdates':
            rows = self.fetch(source, 'https://api.mangaupdates.com/v1/genres', ttl=604800)
            return {'genres': [row['genre'] for row in rows], 'tags': [], 'information': 'Les autres thèmes sont des catégories.'}
        return {'error': 'Catalogue inconnu.'}

    def reviews_for_comparison(self, candidate_ids):
        """One AniList request for the shortlist. Fall back to an identified MAL record."""
        reports, anilist, mal = {}, {}, {}
        for wid in candidate_ids:
            work = self.store.get(wid)
            for source in work['sources'] if work else ():
                if source['catalogue'] == 'anilist' and source['catalogue_id'].isdigit():
                    anilist.setdefault(wid, source)
                if source['catalogue'] == 'myanimelist':
                    mal.setdefault(wid, source)
            reports[wid] = {'fields': {}} if wid in anilist or wid in mal else {'error': 'Aucune fiche compatible pour les avis.'}

        def attach(wid, source, entries):
            fields = {}
            for review_id, url, body in entries[:2]:
                field = 'reader_review_' + str(review_id)
                excerpt = body.strip()
                fields[field] = excerpt if len(excerpt) <= 1400 else excerpt[:800] + '\n[…]\n' + excerpt[-580:]
                fields[field + '_url'] = url
            if fields:
                source['fields'].update(fields)
                reports[wid] = {'source_id': source['id'], 'fields': fields}

        if anilist:
            query = ('query($ids:[Int]){Page(perPage:5){media(id_in:$ids,type:MANGA){id '
                     'reviews(perPage:3,sort:RATING_DESC){nodes{id summary body(asHtml:false) siteUrl}}}}}')
            ids = sorted({int(s['catalogue_id']) for s in anilist.values()})
            try:
                payload = {'query': query, 'variables': {'ids': ids}}
                rows = self.fetch('anilist', 'https://graphql.anilist.co', payload)['data']['Page']['media']
                by_id = {str(r['id']): r for r in rows}
                for wid, source in anilist.items():
                    media = by_id.get(source['catalogue_id'])
                    if media:
                        attach(wid, source, [(r['id'], r['siteUrl'], (r.get('summary') or '') + '\n' + r['body'])
                               for r in media['reviews']['nodes'] if r and r.get('siteUrl') and r.get('body')
                               and '~!' not in r['body']])
            except (OSError, ValueError, KeyError) as error:
                for wid in anilist:
                    reports[wid] = {'error': str(error)[:200]}
        for wid, source in mal.items():
            if reports[wid].get('fields'):
                continue
            try:
                data = self.fetch('myanimelist', 'https://api.jikan.moe/v4/manga/' + source['catalogue_id'] + '/reviews')
                attach(wid, source, [(r['mal_id'], r['url'], r['review']) for r in data['data']
                       if not r.get('is_spoiler') and r.get('review') and r.get('url')])
            except (OSError, ValueError, KeyError) as error:
                reports[wid] = {'error': str(error)[:200]}
        return reports

    def reader_reviews(self, candidate_id):
        return self.reviews_for_comparison([candidate_id])[candidate_id]

    def cover_url(self, source_id):
        """Retrouve la jaquette de l'identifiant exact, avec le cache des catalogues."""
        catalog, _, key = source_id.partition(':')
        if catalog in ('tapas', 'canvas', 'comix'):
            work = self.store.get(self.store.source_index.get(source_id))
            if work:
                return next((s['fields'].get('cover_url') for s in work['sources'] if s['id'] == source_id), None)
            return None
        if catalog == 'myanimelist' and re.fullmatch(r'[0-9]+', key):
            row = self.fetch(catalog, 'https://api.jikan.moe/v4/manga/' + key)['data']
            if str(row['mal_id']) == key:
                return (row.get('images', {}).get('jpg') or {}).get('image_url')
        if catalog == 'mangaupdates' and re.fullmatch(r'[0-9]+', key):
            row = self.fetch(catalog, 'https://api.mangaupdates.com/v1/series/' + key)
            if str(row.get('series_id')) == key:
                urls = (row.get('image') or {}).get('url') or {}
                return urls.get('original') or urls.get('thumb')
        elif catalog == 'anilist' and re.fullmatch(r'[0-9]+', key):
            payload = {'query': 'query($id:Int!){Media(id:$id,type:MANGA){id coverImage{large medium}}}',
                       'variables': {'id': int(key)}}
            row = self.fetch(catalog, 'https://graphql.anilist.co', payload)['data'].get('Media') or {}
            if str(row.get('id')) == key:
                image = row.get('coverImage') or {}
                return image.get('large') or image.get('medium')
        elif catalog == 'mangadex' and re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', key):
            row = self.fetch(catalog, 'https://api.mangadex.org/manga/' + key + '?includes%5B%5D=cover_art')['data']
            if row.get('id') == key:
                for relation in row.get('relationships', []):
                    name = (relation.get('attributes') or {}).get('fileName', '')
                    if relation.get('type') == 'cover_art' and re.fullmatch(r'[\w.-]+\.(?:jpg|jpeg|png|webp)', name, re.I):
                        return f'https://uploads.mangadex.org/covers/{key}/{name}.256.jpg'
        return None

    def comparison_searches(self, request, include_backlist):
        """Independent samples of well-rated works, including an older publication window."""
        base = dict({'title': '', 'excluded_tags': [], 'country': '', 'finished': False}, **request)
        base.update(source='anilist', page=1, limit=8)
        vocab = self.taxonomy('anilist')
        query = translate_tags(base, vocab, 'Yuri')
        if query:
            # Keep the main popularity search broad. This independent sample
            # surfaces highly rated stories where the themes are prominent.
            if any(t in vocab['tags'] for t in query['tags']):
                query.update(minimum_tag_rank=55, limit=20)
            yield dict(query, by_score=True)
            if include_backlist:
                yield dict(query, by_score=True, limit=8, before_year=date.today().year - 9)

    def search(self, source, title, tags, excluded_tags, country, finished, limit=6, page=1,
               by_score=False, before_year=None, minimum_tag_rank=None):
        limit = max(1, min(20, int(limit)))
        if type(page) is not int or page < 1 or page > 100:
            return {'error': 'Page de catalogue invalide.'}
        if len(tags) > 5 or len(excluded_tags) > 5:
            return {'error': 'Cinq thèmes inclus et cinq exclus maximum par recherche.'}
        if source == 'anilist':
            taxonomy = self.taxonomy(source)
            genre_names = set(taxonomy['genres'])
            allowed = set(taxonomy['tags']) | genre_names
            if any(t not in allowed for t in tags + excluded_tags):
                return {'error': 'Thème AniList inconnu : consulter taxonomy.',
                        'unknown': [t for t in tags + excluded_tags if t not in allowed], 'genres': taxonomy['genres']}
            genres = [t for t in tags if t in genre_names]
            excluded_genres = [t for t in excluded_tags if t in genre_names]
            tags = [t for t in tags if t not in genre_names]
            excluded_tags = [t for t in excluded_tags if t not in genre_names]
            args = ['type:MANGA', 'format_in:[MANGA,ONE_SHOT]', 'sort:[SCORE_DESC]' if by_score else 'sort:[POPULARITY_DESC]']
            variables, declarations = {}, []
            if minimum_tag_rank is not None and tags:
                args.append(f'minimumTagRank:{int(minimum_tag_rank)}')
            if before_year is not None:
                declarations.append('$before:FuzzyDateInt')
                args.append('startDate_lesser:$before')
                variables['before'] = before_year * 10000 + 101
            for name, value, kind, argument in [('q', title, 'String', 'search'), ('tags', tags, '[String]', 'tag_in'),
                ('excluded', excluded_tags, '[String]', 'tag_not_in'), ('genres', genres, '[String]', 'genre_in'),
                ('excluded_genres', excluded_genres, '[String]', 'genre_not_in'), ('country', country, 'CountryCode', 'countryOfOrigin')]:
                if value:
                    declarations.append('$' + name + ':' + kind)
                    args.append(argument + ':$' + name)
                    variables[name] = value
            if finished:
                args.append('status:FINISHED')
            declaration = '(' + ','.join(declarations) + ')' if declarations else ''
            query = 'query' + declaration + '{Page(page:' + str(page) + ',perPage:' + str(limit) + '){media(' + ','.join(args) + '){' + FIELDS + '}}}'
            rows = self.fetch(source, 'https://graphql.anilist.co', {'query': query, 'variables': variables})['data']['Page']['media']
            records = [self.anilist(x) for x in rows]
        elif source == 'mangadex':
            taxonomy = self.taxonomy(source)['tags']
            if any(t not in taxonomy for t in tags + excluded_tags):
                return {'error': 'Thème MangaDex inconnu : consulter taxonomy.'}
            params = [('limit', limit), ('offset', (page - 1) * limit), ('includes[]', 'author'), ('includes[]', 'artist')]
            params += [('contentRating[]', x) for x in ('safe', 'suggestive', 'erotica', 'pornographic')]
            if title:
                params += [('title', title), ('order[relevance]', 'desc')]
            else:
                params.append(('order[followedCount]', 'desc'))
            params += [('includedTags[]', taxonomy[t]) for t in tags]
            params += [('excludedTags[]', taxonomy[t]) for t in excluded_tags]
            if country:
                lang = {'KR': 'ko', 'JP': 'ja', 'CN': 'zh'}.get(country)
                if not lang:
                    return {'error': 'Pays MangaDex pris en charge : KR, JP, CN.'}
                params.append(('originalLanguage[]', lang))
            if finished:
                params.append(('status[]', 'completed'))
            rows = self.fetch(source, 'https://api.mangadex.org/manga?' + urllib.parse.urlencode(params))['data']
            records = [self.mangadex(x) for x in rows]
        elif source == 'myanimelist':
            taxonomy = self.taxonomy(source)['tags'] if tags or excluded_tags else {}
            if any(tag not in taxonomy for tag in tags + excluded_tags):
                return {'error': 'Thème MyAnimeList inconnu : consulter taxonomy.'}
            params = {'limit': limit, 'page': page}
            if title:
                params['q'] = title
            else:
                params.update(order_by='score', sort='desc')
            if tags:
                params['genres'] = ','.join(str(taxonomy[t]) for t in tags)
            if excluded_tags:
                params['genres_exclude'] = ','.join(str(taxonomy[t]) for t in excluded_tags)
            if finished:
                params['status'] = 'complete'
            if country:
                params['type'] = {'JP': 'manga', 'KR': 'manhwa', 'CN': 'manhua'}[country]
            rows = self.fetch(source, 'https://api.jikan.moe/v4/manga?' + urllib.parse.urlencode(params))['data']
            records = [self.myanimelist(row) for row in rows if row.get('type') in ('Manga', 'Manhwa', 'Manhua', 'One-shot', 'Doujinshi')]
        elif source == 'mangaupdates':
            payload = {'perpage': min(limit, 3)}
            if title:
                payload['search'] = title
            else:
                payload['orderby'] = 'rating'
            if country:
                payload['type'] = [{'JP': 'Manga', 'KR': 'Manhwa', 'CN': 'Manhua'}[country]]
            if finished:
                payload['filter'] = 'completed'
            if tags or excluded_tags:
                genres = {norm(t): t for t in self.taxonomy(source)['genres']}
                def label(tag):
                    return 'Yuri' if theme_key(tag) == 'girlslove' else tag
                for tag in tags:
                    name = label(tag)
                    genre = genres.get(norm(name))
                    payload.setdefault('genre' if genre else 'category', []).append(genre or name)
                for tag in excluded_tags:
                    genre = genres.get(norm(label(tag)))
                    if not genre:
                        return {'error': 'Catégorie exclue non prise en charge par MangaUpdates.'}
                    payload.setdefault('exclude_genre', []).append(genre)
            if page > 1:
                payload['page'] = page
            data = self.fetch(source, 'https://api.mangaupdates.com/v1/series/search', payload)
            if not data.get('results') and payload.get('genre') and payload.pop('category', None):
                data = self.fetch(source, 'https://api.mangaupdates.com/v1/series/search', payload)
            records = []
            for entry in data.get('results', [])[:3]:
                row = entry['record']
                if row.get('type') in ('Novel', 'Artbook'):
                    continue
                detail = self.fetch(source, 'https://api.mangaupdates.com/v1/series/' + str(row['series_id']))
                records.append(self.mangaupdates(detail))
        else:
            return {'error': 'Catalogue inconnu.'}
        return [self.store.register(canonical(source, x)) for x in records]

    @staticmethod
    def myanimelist(row):
        score, votes = row.get('score'), row.get('scored_by')
        return {'id': row['mal_id'], 'title': row['title'], 'url': row['url'], 'format': row.get('type'),
                'year': ((row.get('published') or {}).get('prop', {}).get('from') or {}).get('year'),
                'aliases': [t['title'] for t in row.get('titles', [])],
                'country': {'Manga': 'JP', 'Manhwa': 'KR', 'Manhua': 'CN'}.get(row.get('type')),
                'status': {'Finished': 'FINISHED', 'Publishing': 'RELEASING',
                           'On Hiatus': 'HIATUS', 'Discontinued': 'CANCELLED'}.get(row.get('status')),
                'genres': [g['name'] for g in row.get('genres', []) + row.get('explicit_genres', [])],
                'tags': [{'name': t['name']} for t in row.get('themes', []) + row.get('demographics', [])],
                'creators': [a['name'] for a in row.get('authors', [])], 'chapters': row.get('chapters'),
                'synopsis': row.get('synopsis'), 'rating': f'{score}/10 ({votes} votes)' if score and votes else ''}

    @staticmethod
    def anilist(row):
        votes = sum(x['amount'] for x in (row.get('stats') or {}).get('scoreDistribution') or [])
        return {'id': row['id'], 'format': row.get('format'), 'year': (row.get('startDate') or {}).get('year'),
                'chapters':row.get('chapters'), 'title': row['title'], 'aliases': list(row['title'].values()) + row.get('synonyms', []),
                'rating': f"{row['averageScore']}/100 ({votes} votes)" if row.get('averageScore') and votes else '',
                'url': row['siteUrl'], 'country': row.get('countryOfOrigin'), 'status': row.get('status'),
                'tags': row.get('tags', []), 'genres': row.get('genres', []), 'synopsis': row.get('description'),
                'creators': [x['node']['name']['full'] for x in row.get('staff', {}).get('edges', [])]}

    @staticmethod
    def mangadex(row):
        a = row['attributes']
        return {'id': row['id'], 'title': a['title'], 'year': a.get('year'),
                'aliases': list(a['title'].values()) + [v for x in a.get('altTitles', []) for v in x.values()],
                'url': 'https://mangadex.org/title/' + row['id'], 'language': a.get('originalLanguage'),
                'status': a.get('status'), 'synopsis_en': a.get('description', {}).get('en'),
                'synopsis_fr': a.get('description', {}).get('fr'),
                'tags': [{'name': x['attributes']['name']['en']} for x in a.get('tags', [])],
                'creators': [x.get('attributes', {}).get('name') for x in row.get('relationships', []) if x['type'] in ('author', 'artist')]}

    @staticmethod
    def mangaupdates(row):
        return {'id': row['series_id'], 'title': row['title'], 'url': row['url'],
                'rating': f"{row['bayesian_rating']}/10 ({row['rating_votes']} votes, moyenne bayésienne)" if row.get('bayesian_rating') and row.get('rating_votes') else '',
                'aliases': [row['title']] + [x['title'] for x in row.get('associated', [])],
                'type': row.get('type'), 'completed': row.get('completed'), 'status': row.get('status'),
                'genres': [x['genre'] for x in row.get('genres', [])],
                'tags': [{'category': x['category']} for x in row.get('categories', [])],
                'synopsis': row.get('description'), 'creators': [x['name'] for x in row.get('authors', [])]}
