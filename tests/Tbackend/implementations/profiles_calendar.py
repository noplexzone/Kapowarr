from pathlib import Path
from re import search
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import cast
from unittest import TestCase
from unittest.mock import patch

from bs4 import BeautifulSoup

from backend.base.definitions import DownloadType, GCDownloadService, QueryResult, SearchResultData
from backend.base.file_extraction import extract_filename_data
from backend.base.helpers import Singleton
from backend.features.search_full import auto_search, manual_search
from backend.implementations.download_preppers.ddl.GetComics import GetComicsPrepper
from backend.implementations.indexer_client_manager import IndexerClients
from backend.implementations.query_builder_manager import QueryBuilders
from backend.internals.db import DBConnection, commit, get_db, setup_db
from backend.internals.server import Server, WebSocket
from backend.internals.settings import Settings


class ProfilesCalendarTest(TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(Singleton, '_instances', {}))
        self.enterContext(patch.object(DBConnection, 'default_file', str(Path(temp) / 'test.db')))
        self.app = Server().app
        self.client = self.app.test_client()
        QueryBuilders.trigger_builder_registration()
        with self.app.app_context():
            setup_db()
            self.auth = {'api_key': Settings().sv.api_key}
            db = get_db()
            db.execute('INSERT INTO root_folders VALUES (1, ?)', (temp,))
            db.execute("INSERT INTO volumes (id, comicvine_id, title, root_folder, folder, monitored, year) VALUES (1, 101, 'Moon Knight', 1, ?, 1, 2006)", (temp,))
            db.executemany('''INSERT INTO issues
                (id, volume_id, comicvine_id, issue_number, calculated_issue_number, date, monitored)
                VALUES (?, 1, ?, ?, ?, ?, ?)''',
                [(i, 200 + i, str(i), i, day, monitored)
                 for i, day, monitored in [(1, '2006-02-01', True), (2, '2006-02-02', False),
                                            (3, '2006-02-03', True), (4, '2006-02-30', True),
                                            (5, None, True), (6, '2006-03-01', True)]])
            db.execute("INSERT INTO files VALUES (1, '/fixture.cbz', 1)")
            db.execute('INSERT INTO issues_files (file_id, issue_id) VALUES (1, 3)')
            commit()

    def test_calendar_bounds_filter_and_file_status(self):
        route = '/api/calendar'
        self.assertEqual(self.client.get(route).status_code, 401)
        args = {**self.auth, 'start': '2006-02-01', 'end': '2006-03-01'}
        for bad in ({'start': '20060201'}, {'end': '2006-02-30'}, {'end': '2007-02-01'},
                    {'end': args['start']}, {'monitored': 'bad'}):
            self.assertEqual(self.client.get(route, query_string={**args, **bad}).status_code, 400)
        result = self.client.get(route, query_string=args).json['result']
        self.assertEqual(result['date_type'], 'cover_date')
        self.assertEqual([(r['id'], r['downloaded']) for r in result['issues']], [(1, 0), (3, 1)])
        result = self.client.get(route, query_string={**args, 'monitored': 'false'}).json['result']
        self.assertEqual([(r['id'], r['monitored']) for r in result['issues']], [(1, 1), (2, 0), (3, 1)])

    def test_profiles_persist_rank_and_fall_back(self):
        route = '/api/quality-profiles'
        volume = '/api/volumes/1'
        self.assertEqual(self.client.get(route).status_code, 401)
        payload = {'name': 'Digital first', 'protocol': 'usenet', 'rules': [
            {'kind': 'provider', 'text': 'nzbgeek', 'points': 15},
            {'kind': 'phrase', 'text': '[Digital]', 'points': 100},
            {'kind': 'phrase', 'text': '[c2c]', 'points': -25},
        ]}
        bad = {**payload, 'rules': [*payload['rules'], {'kind': 'phrase', 'text': '[digital]', 'points': True}]}
        self.assertEqual(self.client.post(route, query_string=self.auth, json=bad).status_code, 400)
        created = self.client.post(route, query_string=self.auth, json=payload)
        self.assertEqual(created.status_code, 201)
        profile_id = created.json['result']['id']
        self.assertEqual(self.client.post(route, query_string=self.auth, json=payload).status_code, 400)
        self.assertEqual(self.client.put(volume, query_string=self.auth, json={'quality_profile_id': True}).status_code, 400)
        self.assertEqual(self.client.put(volume, query_string=self.auth, json={'quality_profile_id': profile_id}).status_code, 200)
        self.assertEqual(self.client.get(volume, query_string=self.auth).json['result']['quality_profile_id'], profile_id)

        def release(link, suffix, provider, year=2006, **kwargs):
            title = f'Moon Knight 001 [{year}] {suffix}'
            return {**extract_filename_data(title, assume_volume_number=False), 'display_title': title,
                    'link': link, 'size': 1, 'indexer_id': 1, 'indexer_title': provider, **kwargs}

        def indexer(protocol, results, failed=False):
            async def search(_):
                return QueryResult([cast(SearchResultData, dict(row)) for row in results], False, failed)

            async def shutdown():
                pass

            return SimpleNamespace(download_type=protocol, search=search, shutdown=shutdown,
                                   title='Fixture indexer',
                                   get_indexer_data=lambda: {'enabled': True})

        ddl = indexer(DownloadType.DDL, [release('ddl', '[Digital]', 'GetComics')])
        usenet = indexer(DownloadType.USENET, [
            release('scan', '[c2c]', 'NZBgeek', usenet=True, search_only=True, _nzb_url='https://fixture.invalid/scan'),
            release('digital', '[digital] [Digital]', 'NZBgeek', usenet=True, search_only=True, _nzb_url='https://fixture.invalid/digital'),
            release('wrong', '[Digital]', 'NZBgeek', 1981, usenet=True, search_only=True),
        ])
        with patch.object(IndexerClients, 'get_all_clients', return_value=[ddl, usenet]), self.app.app_context():
            self.assertEqual([(row['link'], row.get('quality_score')) for row in manual_search(1, 1)],
                             [('digital', 115), ('scan', -10), ('ddl', 100), ('wrong', 115)])
            self.assertEqual([row['link'] for row in auto_search(1, 1)], ['ddl'])
            with patch('backend.features.search_full.ExternalClients.get_least_used_client'):
                self.assertEqual([row['link'] for row in auto_search(1, 1, include_usenet=True)], ['digital'])

        route_search = '/api/issues/1/manualsearch'
        args = {**self.auth, 'details': 'true', 'search_id': 'a' * 32}
        with patch.object(IndexerClients, 'get_all_clients', return_value=[usenet, indexer(DownloadType.USENET, [], True)]), \
                patch.object(WebSocket, 'emit') as emit:
            result = self.client.get(route_search, query_string=args).json['result']
            self.assertEqual((result['indexer_count'], result['match_count'], result['failed_indexers']), (2, 2, ['Fixture indexer']))
            self.assertEqual([rule['points'] for rule in result['releases'][0]['score_rules']], [15, 100])
            self.assertNotIn('_nzb_url', result['releases'][0])
            self.assertEqual(emit.call_args.args[0].get_body(), {'search_id': 'a' * 32, 'phase': 'issues'})
            self.assertIsInstance(self.client.get(route_search, query_string=self.auth).json['result'], list)

        self.assertEqual(self.client.put(f'{route}/{profile_id}', query_string=self.auth,
                                        json={**payload, 'protocol': 'ddl'}).status_code, 200)
        with patch.object(IndexerClients, 'get_all_clients', return_value=[ddl, usenet]), self.app.app_context():
            self.assertEqual(manual_search(1, 1)[0]['link'], 'ddl')
        order = ['torrent', 'usenet', 'ddl']
        profile_url = f'{route}/{profile_id}'
        self.assertEqual(self.client.put(profile_url, query_string=self.auth, json={
            **payload, 'download_order': ['torrent', 'ddl', 'ddl'],
        }).status_code, 400)
        self.assertEqual(self.client.put(profile_url, query_string=self.auth, json={
            **payload, 'download_order': order,
        }).status_code, 200)
        profiles = self.client.get(route, query_string=self.auth).json['result']
        self.assertEqual(next(p for p in profiles if p['id'] == profile_id)['download_order'], order)
        cards = self.client.get('/api/volumes', query_string=self.auth).json['result']
        self.assertEqual(cards[0]['quality_profile_name'], payload['name'])

        with patch.object(IndexerClients, 'get_all_clients', return_value=[ddl, usenet]), self.app.app_context():
            self.assertEqual([r['link'] for r in manual_search(1, 1) if r['match']], ['digital', 'scan', 'ddl'])

        links = {GCDownloadService.GETCOMICS: ['direct'], GCDownloadService.GETCOMICS_TORRENT: ['torrent']}
        config = {'gc_service_preference': [s.value for s in GCDownloadService], 'gc_avoid_large_downloads': False}
        prepper = GetComicsPrepper('https://fixture.invalid/article', 1, 1)
        module = GetComicsPrepper.__module__
        with (patch.object(IndexerClients, 'get_client', return_value=SimpleNamespace(get_indexer_data=lambda: config)),
              patch(f'{module}._extract_button_links', return_value=[{'links': links, 'size': 1}]),
              patch(f'{module}._extract_list_links', return_value=[]), self.app.app_context()):
            groups = prepper._GetComicsPrepper__get_download_groups(BeautifulSoup(
                '<section class="post-contents"></section>', 'html.parser'))
            self.assertEqual(list(groups[0]['links']), [GCDownloadService.GETCOMICS_TORRENT, GCDownloadService.GETCOMICS])
        self.assertEqual(self.client.delete(f'{route}/1', query_string=self.auth).status_code, 400)
        self.assertEqual(self.client.delete(f'{route}/{profile_id}', query_string=self.auth).status_code, 200)
        self.assertEqual(self.client.get(volume, query_string=self.auth).json['result']['quality_profile_id'], 1)

    def test_auto_search_distinguishes_no_indexers_from_no_matches(self):
        indexer = SimpleNamespace(download_type=DownloadType.DDL, title='Fixture',
                                  get_indexer_data=lambda: {'enabled': True})

        async def query(_):
            return QueryResult([], next_page_available=False, failed=True)

        async def shutdown():
            pass

        indexer.search, indexer.shutdown = query, shutdown
        for indexers, expected in (
            ([], 'No eligible indexers available for this search'),
            ([indexer], 'No releases selected · 0 unique results reviewed · 1 indexer reported errors'),
        ):
            with self.subTest(indexers=len(indexers)), self.app.app_context(), \
                    patch.object(IndexerClients, 'get_all_clients', return_value=indexers):
                progress = []
                self.assertEqual(auto_search(1, 1, progress=progress.append), [])
                self.assertEqual(progress[-1], expected)

    def test_volume_auto_search_falls_back_to_missing_monitored_issues(self):
        def release(issues: str) -> SearchResultData:
            title = f'Moon Knight {issues} (2006) [Digital]'
            return {**extract_filename_data(title, assume_volume_number=False), 'display_title': title,
                    'link': issues, 'size': 1, 'indexer_id': 1, 'indexer_title': 'Fixture',
                    'search_only': True, 'usenet': True, '_nzb_url': 'https://fixture.invalid/release'}

        for bulk, expected, issue_queries in (
            (None, ['001'], [1, 4, 5, 6]),
            ('missing', ['006'], [1, 4, 5, 6]),  # Three misses must not skip #6.
            ('001-006', ['001', '006'], [1, 4, 5, 6]),  # Pack includes owned #3 and unmonitored #2.
            ('004-006', ['004-006', '001'], [1]),
        ):
            with self.subTest(bulk=bulk):
                queries = []
                progress = []

                async def query(q):
                    term = q['query']
                    self.assertIn(f'Round {len(queries) + 1}:', progress[-1])
                    queries.append(term)
                    number = search(r'#(\d+)', term)
                    if not number:
                        rows = [release(bulk)] if bulk and bulk != 'missing' else []
                    elif (number[1] == '1' and bulk != 'missing'
                          or number[1] == '6' and bulk is not None):
                        rows = [release(number[1].zfill(3))]
                    else:
                        rows = []
                    return QueryResult(rows, next_page_available=False)

                async def shutdown():
                    pass

                indexer = SimpleNamespace(download_type=DownloadType.USENET, search=query, shutdown=shutdown,
                                          get_indexer_data=lambda: {'enabled': True})
                with self.app.app_context(), patch.object(IndexerClients, 'get_all_clients', return_value=[indexer]), \
                        patch('backend.features.search_full.ExternalClients.get_least_used_client'):
                    selected = auto_search(1, include_usenet=True, progress=progress.append)
                self.assertIn('4 missing monitored issues', progress[0])
                self.assertIn('checking volume packs on 1 indexer', progress[1])
                self.assertTrue(any('checking #6' in message for message in progress)
                                or bulk == '004-006')
                self.assertIn('Selecting releases:', progress[-1])
                self.assertTrue(all('fixture.invalid' not in message for message in progress))
                self.assertEqual(sorted(row['link'] for row in selected), sorted(expected))
                self.assertTrue(all('_nzb_url' not in row for row in selected))
                self.assertEqual(queries[0], 'Moon Knight (2006)')
                actual = [int(m[1]) for term in queries if (m := search(r'#(\d+)', term))]
                self.assertEqual(list(dict.fromkeys(actual)), issue_queries)
                self.assertEqual(len(actual), len(set(term for term in queries if '#' in term)))