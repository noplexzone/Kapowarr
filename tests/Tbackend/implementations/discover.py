from asyncio import run
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from backend.base.helpers import Singleton
from backend.features import discover
from backend.implementations.comicvine import ComicVine
from backend.internals.db import DBConnection, commit, get_db, setup_db
from backend.internals.server import Server
from backend.internals.settings import Settings


class DiscoverTest(TestCase):
    def setUp(self):
        self.temp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(Singleton, '_instances', {}))
        self.enterContext(patch.object(DBConnection, 'default_file', str(Path(self.temp) / 'test.db')))
        self.enterContext(patch.object(discover, '_pending', {}))
        self.app = Server().app
        self.client = self.app.test_client()
        with self.app.app_context():
            setup_db()
            self.auth = {'api_key': Settings().sv.api_key}

    def test_provider_pages_groups_and_uses_true_first_issue(self):
        def issue(i, number, day, volume=301):
            return {'id': i, 'issue_number': number, 'store_date': day,
                    'cover_date': '2026-12-02', 'volume': {'id': volume, 'name': 'Series'}}

        async def response(_self, _session, path, params):
            if path == '/volumes':
                self.assertEqual(params['filter'], 'id:301|302')
                return {'status_code': 1, 'results': [
                    {'id': 301, 'name': 'Series', 'first_issue': {'id': 1},
                     'publisher': {'name': 'Publisher'}, 'start_year': 2026},
                    {'id': 302, 'first_issue': {'id': 777}},
                ]}
            self.assertEqual(params['filter'], 'store_date:2026-11-04|2026-12-04')
            self.assertEqual(params['sort'], 'store_date:desc,id:desc')
            if params.get('offset') == 100:
                return {'status_code': 1, 'results': [issue(1, '0', '2026-12-01'), issue(3, '1', '2026-12-02', 302)]}
            return {'status_code': 1, 'number_of_total_results': 102, 'results': [
                issue(2, '2', '2026-12-02'), issue(2, '2', '2026-12-02'),
                issue(4, '4', '2026-12-04'), issue(5, '5', None), issue(6, '6', '2026-11-03'),
            ]}

        with self.app.app_context(), patch.object(ComicVine, '_ComicVine__call_api', autospec=True, side_effect=response):
            async def fetch():
                return await ComicVine('fixture-key').discover_releases(date(2026, 11, 4), date(2026, 12, 4))
            cards, partial = run(fetch())
        self.assertTrue(partial)
        self.assertEqual(cards[0]['publisher'], 'Publisher')
        self.assertEqual(cards[0]['year'], 2026)
        self.assertEqual([(i['comicvine_id'], i['first_issue']) for i in cards[0]['issues']], [(2, False), (1, True)])
        self.assertFalse(cards[1]['issues'][0]['first_issue'])

    def test_discover_excludes_manga_imprints_without_filtering_titles(self):
        cards = [
            {'comicvine_id': i, 'title': title, 'publisher': publisher, 'issues': []}
            for i, (title, publisher) in enumerate([
                ('Naruto', 'VIZ Media'),
                ('Blue Lock', 'Kodansha Comics'),
                ('Soul Eater', '  SQUARE ENIX – Manga & Books '),
                ('Series', 'Seven Seas Entertainment'),
                ('Manga-inspired superhero special', 'Marvel'),
                ('Comic from a mixed publisher', 'Dark Horse Comics'),
                ('Unknown publisher', None),
            ], 1)
        ]
        with patch.object(discover, '_fetch', new_callable=AsyncMock, return_value=(cards, False)) as fetch:
            for _ in range(2):
                feed = self.client.get('/api/discover', query_string=self.auth).json['result']
                self.assertEqual([card['comicvine_id'] for card in feed['series']], [5, 6, 7])
            self.assertEqual(fetch.await_count, 1)

    def test_cache_stale_and_live_library_membership(self):
        self.assertEqual(self.client.get('/api/discover').status_code, 401)
        cards = [{'comicvine_id': 301, 'issues': []}]
        with patch.object(discover, '_fetch', new_callable=AsyncMock, return_value=(cards, False)) as fetch, \
             patch.object(discover, 'time', return_value=1_800_000_000) as clock:
            def get():
                return self.client.get('/api/discover', query_string=self.auth)

            self.assertIsNone(get().json['result']['series'][0]['library_id'])
            with self.app.app_context():
                db = get_db()
                self.assertEqual(db.execute('SELECT count(*) FROM volumes').fetchone()[0], 0)
                db.execute('INSERT INTO root_folders VALUES (1, ?)', (self.temp,))
                db.execute("INSERT INTO volumes (id, comicvine_id, title, root_folder) VALUES (5, 301, 'Series', 1)")
                commit()
            self.assertEqual(get().json['result']['series'][0]['library_id'], 5)
            self.assertEqual(fetch.await_count, 1)
            clock.return_value += discover._FRESH_FOR
            started, finish = Event(), Event()

            async def fail_later(*args):
                started.set()
                if not finish.wait(5):
                    raise AssertionError('Warm request waited on the provider')
                raise TimeoutError

            fetch.side_effect = fail_later
            stale = get().json['result']
            self.assertTrue(stale['stale'])
            self.assertTrue(stale['refreshing'])
            pending, = (done for _, done in discover._pending.values())
            try:
                self.assertTrue(started.wait(3))
                self.assertEqual(stale['series'][0]['library_id'], 5)
                self.assertTrue(get().json['result']['refreshing'])
                self.assertEqual(fetch.await_count, 2)
            finally:
                finish.set()
                self.assertTrue(pending.wait(3))
            stale = get().json['result']
            self.assertTrue(stale['stale'])
            self.assertFalse(stale['refreshing'])
            self.assertEqual(fetch.await_count, 2)
            fetch.side_effect = TimeoutError
            clock.return_value += discover._KEEP_FOR
            self.assertEqual(get().status_code, 503)
            self.assertEqual(get().json['error'], 'DiscoverUnavailable')
            self.assertEqual(fetch.await_count, 3)

    def test_older_windows_share_a_persistent_cache_and_spend_no_budget_on_hits(self):
        windows = []

        async def fetch(start, end, debit):
            windows.append((start, end))
            debit()
            return [], False

        def get(**params):
            return self.client.get('/api/discover', query_string={**self.auth, **params})

        with patch.object(discover, '_fetch', side_effect=fetch) as provider, \
             patch.object(discover, '_BUDGET', 21), patch.object(discover, 'time', return_value=1_800_000_000) as clock:
            first = get().json['result']
            archive = get(before=first['older_before']).json['result']
            self.assertEqual(windows[0][0], windows[1][1])
            self.assertEqual(windows[1][1] - windows[1][0], timedelta(days=30))
            self.assertEqual(get(before='not-a-date').status_code, 400)
            self.assertEqual(get(before=date.today().isoformat()).status_code, 400)
            # Clear process-only coordination; snapshots and accounting come from disk.
            with patch.object(discover, '_pending', {}):
                self.assertEqual(get(before=first['older_before']).json['result'], archive)
                blocked = get(before=archive['older_before'])
                self.assertEqual(blocked.status_code, 503)
                self.assertEqual(blocked.json['result']['retry_at'], discover._iso(clock.return_value + 3600))
                self.assertEqual(provider.await_count, 2)
                clock.return_value += 3600
                self.assertEqual(get(before=archive['older_before']).status_code, 200)
                self.assertEqual(provider.await_count, 3)
