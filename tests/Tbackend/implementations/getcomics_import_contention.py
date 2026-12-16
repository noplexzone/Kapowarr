from asyncio import to_thread
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile

from bs4 import BeautifulSoup
from flask import current_app

from backend.base.custom_exceptions import DownloadLinkBroken
from backend.base.definitions import BlocklistReasonID, Download, DownloadState, GCDownloadService
from backend.features.bundle_import import stage_bundle
from backend.features.post_processing import PostProcessor, PostProcessorTorrentsCopy
from backend.implementations.download_preppers.ddl import GetComics as gc
from backend.internals.db import setup_db_adapters_and_converters
from frontend.api import api
from tests.Tbackend.implementations import issue_pack_conversion as fixture


class DownloadImportContentionTest(fixture.IssuePackConversionTest):
    def setUp(self):
        super().setUp()
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA busy_timeout=1')
        self.settings = replace(self.settings, api_key='getcomics-fixture')
        self.app = current_app._get_current_object()
        self.app.register_blueprint(api, url_prefix='/api')
        source = self.folder.parent / 'The Unbeatable Squirrel Girl 001 (2015).cbz'
        self.payload = self.issue_bytes(1)
        with ZipFile(source, 'w') as outer:
            outer.writestr(source.name, self.payload)
        self.assertEqual(len(stage_bundle(source, 1, 1, 'Upload fixture')), 1)
        self.db.connection.commit()

    def assert_manual_import_succeeds(self):
        path = '/api/activity/bundle-imports'
        auth = {'api_key': self.settings.api_key}
        with self.app.test_client() as client:
            pending, = client.get(path, query_string=auth).json['result']
            self.assertTrue(pending['can_import'])
            result = client.post(f"{path}/{pending['id']}", query_string=auth,
                                 json={'action': 'import', 'token': pending['token']})
            self.assertEqual(result.status_code, 200, result.json)
        (issue, filename), = self.bindings()
        self.assertEqual(issue, 1)
        self.assertEqual(Path(filename).read_bytes(), self.payload)

    def test_manual_import_finishes_while_getcomics_checks_a_slow_mirror(self):
        prepper = object.__new__(gc.GetComicsPrepper)
        prepper.link = 'https://example.test/release'
        prepper.volume_id = 1
        prepper.issue_id = None
        prepper.force_match = False
        service = GCDownloadService.GETCOMICS
        groups = [[{'web_sub_title': 'Broken mirrors', 'info': {'issue_number': 1.0},
                    'links': {service: ['https://example.test/broken', 'https://example.test/redirect']}},
                   {'web_sub_title': 'Slow mirror', 'info': {'issue_number': 2.0},
                    'links': {service: ['https://example.test/slow']}}]]
        held, release, persist = Event(), Event(), Event()
        download = SimpleNamespace()

        async def probe(_service, url):
            if url.endswith('/broken'):
                raise DownloadLinkBroken(url)
            if url.endswith('/redirect'):
                return 'https://example.test/broken-target', 'bad'
            held.set()
            if not await to_thread(release.wait, 10):
                raise AssertionError('Test never released the provider')
            return url, 'good'

        def construct(**kwargs):
            if kwargs['download_link'].endswith('/broken-target'):
                raise DownloadLinkBroken(kwargs['download_link'])
            return download

        def record(**kwargs):
            persist.set()
            return add_block(**kwargs)

        def grab():
            with self.app.app_context():
                return prepper.get_downloads()

        add_block = gc.add_to_blocklist
        with patch.object(prepper, '_GetComicsPrepper__fetch_page', return_value=BeautifulSoup('<h1>Fixture</h1>', 'html.parser')), \
                patch.object(prepper, '_GetComicsPrepper__get_download_groups'), \
                patch.object(prepper, '_GetComicsPrepper__create_link_paths', return_value=groups), \
                patch.object(gc, '_purify_link', side_effect=probe), \
                patch.object(gc.DownloadClients, 'get_client', return_value=construct), \
                patch.object(gc, 'add_to_blocklist', side_effect=record), \
                ThreadPoolExecutor(max_workers=1) as pool:
            provider = pool.submit(grab)
            try:
                self.assertTrue(held.wait(3), 'The slow mirror was never called')
                self.assert_manual_import_succeeds()
                self.assertFalse(provider.done(), 'The import must finish while the provider is still stalled')
                self.assertFalse(persist.is_set(), 'A mirror probe attempted a blocklist write')
            finally:
                release.set()
            self.assertEqual(provider.result(timeout=3), [download])
        self.assertTrue(persist.is_set())
        self.assertEqual([tuple(row) for row in self.db.execute(
            'SELECT download_link, reason FROM blocklist ORDER BY id')], [
                ('https://example.test/broken', BlocklistReasonID.LINK_BROKEN.value),
                ('https://example.test/broken-target', BlocklistReasonID.LINK_BROKEN.value),
            ])

    def assert_finishes_during_poll_after_missing_seeding_source(self, operation):
        held, release = Event(), Event()
        download = SimpleNamespace(id=1, volume_id=1, issue_id=None,
                                   files=[str(self.folder.parent / 'missing')],
                                   title='Torrent fixture', source_name='Fixture',
                                   web_link=None, web_title=None, web_sub_title=None,
                                   state=DownloadState.SEEDING_STATE)

        def poll():
            with self.app.app_context():
                PostProcessorTorrentsCopy(cast(Download, download)).seeding()
                held.set()
                if not release.wait(10):
                    raise AssertionError('Test never released the status poll')

        with ThreadPoolExecutor(max_workers=1) as pool:
            provider = pool.submit(poll)
            try:
                self.assertTrue(held.wait(3), provider.exception(timeout=0) if provider.done() else 'Poll did not start')
                operation()
                self.assertFalse(provider.done())
            finally:
                release.set()
            provider.result(timeout=3)

    def test_manual_import_finishes_during_poll_after_missing_seeding_source(self):
        self.settings = replace(self.settings, convert=False)
        self.assert_finishes_during_poll_after_missing_seeding_source(self.assert_manual_import_succeeds)

    def test_add_volume_finishes_during_poll_after_missing_seeding_source(self):
        setup_db_adapters_and_converters()
        metadata = {
            'comicvine_id': 102, 'title': 'New Fixture', 'aliases': [],
            'year': 2020, 'publisher': None, 'volume_number': 1,
            'description': None, 'site_url': 'https://example.test/volume',
            'cover': b'fixture cover', 'issues': [{
                'comicvine_id': 302, 'issue_number': '1',
                'calculated_issue_number': 1.0, 'title': 'First issue',
                'date': '2020-01-01', 'description': None,
            }],
        }

        def add_volume():
            with self.app.test_client() as client:
                result = client.post('/api/volumes',
                                     query_string={'api_key': self.settings.api_key},
                                     json={'comicvine_id': 102, 'root_folder_id': 1,
                                           'auto_search': False, 'special_version': 'auto'})
                self.assertEqual(result.status_code, 201, result.json)
            (row,) = self.db.execute('''SELECT v.title, i.issue_number
                FROM volumes v JOIN issues i ON v.id = i.volume_id
                WHERE v.comicvine_id = 102 AND i.comicvine_id = 302''')
            self.assertEqual(tuple(row), ('New Fixture', '1'))

        with patch('backend.implementations.volumes.ComicVine') as comicvine:
            comicvine.return_value.fetch_volume = AsyncMock(return_value=metadata)
            self.assert_finishes_during_poll_after_missing_seeding_source(add_volume)

    def test_auto_pack_import_finishes_during_poll_after_missing_seeding_source(self):
        source = self.folder.parent / 'download.zip'
        with ZipFile(source, 'w') as outer:
            for number in (2, 3):
                outer.writestr(f'The Unbeatable Squirrel Girl {number:03} (2015).cbz',
                               self.issue_bytes(number))
        download = SimpleNamespace(id=2, volume_id=1, issue_id=None,
                                   files=[str(source)], covered_issues=(2.0, 3.0),
                                   title='Direct pack fixture', source_name='Fixture',
                                   web_link=None, web_title=None, web_sub_title=None,
                                   state=DownloadState.IMPORTING_STATE)

        def auto_import():
            PostProcessor(cast(Download, download)).success()
            bindings = self.bindings()
            self.assertEqual([issue for issue, _ in bindings], [2, 3])
            for issue, filename in bindings:
                self.assertEqual(Path(filename).read_bytes(), self.issue_bytes(issue))
            self.assertFalse(source.exists())

        self.assert_finishes_during_poll_after_missing_seeding_source(auto_import)


def load_tests(loader, _suite, _pattern):
    # The parent module already runs the inherited conversion tests.
    return loader.suiteClass(DownloadImportContentionTest(name)
                             for name in loader.getTestCaseNames(DownloadImportContentionTest)
                             if name.startswith(('test_manual_import_', 'test_auto_pack_import_',
                                                 'test_add_volume_')))
