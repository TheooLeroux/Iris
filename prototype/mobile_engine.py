"""Moteur embarqué Android : appels directs et SQLite, aucun serveur HTTP."""
import json
import re
import secrets
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from advice_filters import validate_filters
from agent import Advisor, Cancelled, OpenAI
from catalogues import Catalogues
from storage import Store
import reading_links
from mangatime import MangaTime


class NativeOpenAI(OpenAI):
    """HTTPS Android et certificats système, clé transmise uniquement en mémoire."""
    def __init__(self, key, transport):
        super().__init__(key)
        self.transport = transport

    def send(self, payload):
        response = json.loads(str(self.transport.post(json.dumps(payload), self._key)))
        if response.get('network_error'):
            raise OSError('Connexion à OpenAI impossible. Vérifie Internet et réessaie.')
        data = json.loads(response['body'])
        if response['status'] >= 400:
            message = str((data.get('error') or {}).get('message') or 'Requête refusée.')
            message = re.sub(r'sk-[A-Za-z0-9_.*-]+', '[clé masquée]', message.replace(self._key, '[clé masquée]'))
            raise ValueError(f"OpenAI HTTP {response['status']} : {message[:500]}")
        return data


class Engine:
    def __init__(self, runtime, data_root=None, transport=None, mangatime_transport=None):
        self.runtime = Path(runtime)
        self.data_root = Path(data_root) if data_root else Path(__file__).parent / 'seed'
        self.transport = transport
        self.runtime.mkdir(parents=True, exist_ok=True)
        database = self.runtime / 'recolecture.sqlite3'
        # Le premier lancement reprend l'historique de cette version personnelle.
        # Une mise à jour ne remplace jamais la base du téléphone.
        seed_database = self.data_root / 'recolecture.sqlite3'
        if not database.exists() and seed_database.exists():
            temporary = database.with_suffix('.import')
            shutil.copyfile(seed_database, temporary)
            temporary.replace(database)
        # La version personnelle de transition conserve son ancienne bibliothèque
        # dans les données privées avant les futures APK distribuées sans données.
        library_root = self.runtime / 'library-data'
        for relative in ('mangatime-20261119-134639-04c64935.json',
                         'recherche-catalogues/audit-complet/resultats-revus.json',
                         'recherche-catalogues/vowrune-identification.json'):
            source, target = self.data_root / relative, library_root / relative
            if not target.exists() and source.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
        self.data_root = library_root
        self.snapshot = library_root / 'last-import.json'
        snapshot = json.loads(self.snapshot.read_text(encoding='utf-8')) if self.snapshot.exists() else {}
        self.exported_at = snapshot.get('exported_at')
        self.store = Store(self.runtime, data_root=self.data_root, library=snapshot.get('rows'))
        self.imported_library = self.store.library
        self.mangatime = MangaTime(database, mangatime_transport)
        self.catalogues = Catalogues(self.store, self.runtime)
        self.jobs = {}
        self.lock = threading.Lock()
        for run in self.store.history(status='running'):
            run.update(status='error', error='Recherche interrompue à la fermeture de l’application.')
            self.store.save_run(run)

    @staticmethod
    def public(job):
        return {k: v for k, v in job.items() if k not in ('cancel', 'saved')}

    def client(self, key):
        return NativeOpenAI(key, self.transport) if self.transport else OpenAI(key)

    def background_result(self, run_id, raw_body, key, raw_export):
        try:
            self.run_background_advice(run_id, raw_body, key, raw_export)
            return ''
        except ValueError as error:
            return str(error)[:500]

    def run_background_advice(self, run_id, raw_body, key, raw_export):
        body = json.loads(raw_body)
        export = json.loads(raw_export)
        warning = None
        try:
            if export.get('data') is not None:
                date = re.match(r'^mangatime-(\d{8}-\d{6})', export.get('file') or '', re.I)
                stamp = datetime.strptime(date[1], '%Y%m%d-%H%M%S').timestamp() if date else None
                self.request('mangatime/library', {'library': json.loads(export['data']), 'exported_at': stamp})
            if export.get('error'):
                raise OSError(export['error'])
        except (ValueError, OSError):
            cached = self.request('mangatime/snapshot')
            if not cached['has_import']:
                raise ValueError('Dossier MangaTime indisponible. Vérifie le dossier des exports.')
            stamp = cached['exported_at']
            label = datetime.fromtimestamp(stamp).strftime('%d/%m/%Y') if stamp else None
            warning = ('Dossier MangaTime indisponible. Recherche avec ton export du ' + label + '.'
                       if label else 'Dossier MangaTime indisponible. Recherche avec ton dernier export enregistré.')
        self.start(body, key, run_id=run_id, warning=warning)

    def start(self, body, key, *, run_id=None, warning=None):
        if not key:
            raise ValueError('Ajoute ta clé API dans les réglages pour lancer les conseils.')
        prompt = str(body.get('prompt', '')).strip()
        count, mode, filters = body.get('count', 5), body.get('mode', 'guided'), body.get('filters', [])
        if not 3 <= len(prompt) <= 4000:
            raise ValueError('Écris une demande de 3 à 4 000 caractères.')
        validate_filters(filters)
        if type(count) is not int or not 1 <= count <= 5 or mode not in ('guided', 'absolute'):
            raise ValueError('Nombre ou mode de consigne invalide.')
        library = body.get('library')
        if library is not None:
            if not isinstance(library, list) or any(not isinstance(r, dict) or not isinstance(r.get('titre'), str)
                    or not r['titre'].strip() or not isinstance(r.get('statut'), str) for r in library):
                raise ValueError('Export MangaTime invalide.')
        with self.lock:
            if any(not job.get('saved') for job in self.jobs.values()):
                raise ValueError('Une recherche est déjà en cours.')
            library = self.mangatime.library(library if library is not None else self.imported_library, self.exported_at)
            library = [dict({'note': None, 'note_privee': None, 'listes': [], 'type': None}, **r) for r in library]
            store = Store(self.runtime, library=library, filters=filters, data_root=self.data_root)
            self.store = store
            self.catalogues.store = store
            advisor = Advisor(store, self.catalogues, self.client(key))
            job = {'id': run_id or secrets.token_hex(8), 'prompt': prompt, 'scope': 'discovery', 'count': count,
                   'mode': mode, 'filters': filters, 'status': 'running', 'step': 'Démarrage',
                   'created': time.time(), 'input_tokens': 0, 'output_tokens': 0, 'cost_usd': 0.0,
                   'cancel': threading.Event(), 'trace': []}
            self.store.save_run(self.public(job))
            self.jobs[job['id']] = job

        def work():
            try:
                result = advisor.run(job, lambda message: job.update(step=message))
                if warning:
                    result.setdefault('reservations', []).append(warning)
                if job['cancel'].is_set():
                    raise Cancelled()
                job.update(result=result, status='done', step='Recherche terminée')
            except Cancelled:
                job.update(status='cancelled', step='Recherche annulée')
            except Exception as error:
                job.update(status='error', error=str(error)[:1000], step='Recherche interrompue')
            finally:
                job['duration_seconds'] = round(time.time() - job['created'], 1)
                try:
                    store.save_run(self.public(job))
                finally:
                    job['saved'] = True
        if run_id is None:
            threading.Thread(target=work, daemon=True).start()
        else:
            work()  # Le service Android possède déjà un thread jusqu'à l'écriture en base.
        return self.public(job)

    def request(self, path, body=None, key=''):
        uri = urlsplit(path)
        route = uri.path
        query = parse_qs(uri.query)
        if route.startswith('mangatime/'):
            body = body or {}
            if route == 'mangatime/snapshot':
                with self.lock:
                    return {'rows': self.mangatime.library(self.imported_library, self.exported_at),
                            'exported_at': self.exported_at, 'has_import': self.snapshot.exists() or bool(self.imported_library)}
            if route == 'mangatime/library':
                rows = body.get('library')
                if rows is not None:
                    if not isinstance(rows, list) or any(not isinstance(r, dict)
                            or not isinstance(r.get('titre'), str) or not r['titre'].strip()
                            or not isinstance(r.get('statut'), str) for r in rows):
                        raise ValueError('Export MangaTime invalide.')
                with self.lock:
                    if rows is not None:
                        stamp = body.get('exported_at')
                        if stamp is None:
                            stamp = self.exported_at if rows == self.imported_library else time.time()
                        elif type(stamp) not in (int, float) or not 0 < stamp < 1e11:
                            raise ValueError('Date d’export invalide.')
                        if (not self.snapshot.exists() or stamp != self.exported_at or rows != self.imported_library) and (
                                body.get('selected') is True or self.exported_at is None or stamp is not None and stamp >= self.exported_at):
                            temporary = self.snapshot.with_suffix('.tmp')
                            temporary.write_text(json.dumps({'exported_at': stamp, 'rows': rows}, ensure_ascii=False), encoding='utf-8')
                            temporary.replace(self.snapshot)
                            self.imported_library, self.exported_at = rows, stamp
                    return self.mangatime.library(self.imported_library, self.exported_at)
            work = body.get('work') or {}
            if route == 'mangatime/state':
                return self.mangatime.state(work)
            if route == 'mangatime/search':
                return self.mangatime.search(work)
            if route == 'mangatime/set':
                return self.mangatime.set_planned(work, body.get('id'), body.get('added'))
        if route == 'history':
            return self.store.history()
        if route == 'history/index':
            return self.store.history(compact=True)
        if route.startswith('history/'):
            return self.store.history_entry(unquote(route[8:]))
        if route.startswith('cover/'):
            return {'url': self.catalogues.cover_url(unquote(route[6:]))}
        if route == 'reading/search':
            return reading_links.search(self.catalogues, query.get('title', [''])[0])
        if route == 'reading/chapters':
            # MangaDex reste utilisable sans clé ; la recherche Web nécessite OpenAI.
            result = reading_links.reading_links(self.catalogues, query.get('id', [''])[0],
                query.get('chapters', [''])[0], self.client(key).search_reading if key else None)
            if not key:
                result['warnings'].append('Ajoute une clé API dans les réglages pour chercher aussi sur le Web.')
            return result
        if route == 'advise':
            return self.start(body or {}, key)
        if route.startswith('jobs/'):
            job = self.jobs.get(route[5:])
            if not job:
                raise ValueError('Recherche inconnue.')
            return self.public(job)
        raise ValueError('Action inconnue.')

    def call(self, path, raw_body, key):
        try:
            return json.dumps({'data': self.request(path, json.loads(raw_body) if raw_body else None, key)}, ensure_ascii=False)
        except (ValueError, KeyError) as error:
            return json.dumps({'error': str(error)[:500]}, ensure_ascii=False)
        except OSError:
            return json.dumps({'error': 'Connexion impossible. Vérifie l’accès à Internet et réessaie.'}, ensure_ascii=False)
