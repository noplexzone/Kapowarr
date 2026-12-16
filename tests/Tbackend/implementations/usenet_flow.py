"""Exercise manual Usenet grab and import, with and without a process restart."""
from collections import OrderedDict
from contextlib import nullcontext
from os import _exit, link
from pathlib import Path
from sqlite3 import connect
from subprocess import run
from sys import executable
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest import TestCase
from unittest.mock import Mock, call, patch
from zipfile import ZipFile

from backend.base.custom_exceptions import ClientNotWorking, EnqueuingDownloadFailure
from backend.base.definitions import (BrokenClientReason, EnqueuingDownloadFailureReason,
                                      SearchResultData, SpecialVersion, VolumeData)
from backend.base.file_extraction import extract_filename_data
from backend.base.helpers import Singleton
from backend.features.download_queue import DownloadHandler
from backend.features.search_full import auto_search
from backend.features.tasks import AutoSearchIssue, TaskHandler
from backend.implementations.download_clients.SABnzbd import SABnzbdDownload
from backend.implementations.external_client_manager import ExternalClients
from backend.implementations.indexer_client_manager import IndexerClients
from backend.implementations.matching import check_search_result_match
from backend.implementations.query_builder_manager import QueryBuilders
from backend.internals.db import DBConnection, commit, get_db, setup_db
from backend.internals.server import Server
from backend.internals.settings import Settings
from tests.Tbackend.implementations.newznab import FEED, newznab_fixture
from tests.Tbackend.implementations.sabnzbd import UUID_JOB, sab_fixture

INTERRUPTED_IMPORT = 73
UNPACK_FAILURE = 'SABnzbd could not unpack the download. Check SABnzbd History for details.'
ALTERNATE_RELEASE = b'''<item><title>Alpha #1 (2020) (Alternate).cbz</title>
<guid>alternate-release</guid><enclosure url="/download?apikey=fixture-key" /></item>'''


def wait_for(predicate, timeout: float = 5) -> None:
    deadline = monotonic() + timeout
    while not predicate():
        if monotonic() >= deadline:
            raise AssertionError('Timed out waiting for the queue state')
        sleep(.02)


def publish_then_exit(staged: Path, destination: Path) -> None:
    link(staged, destination)
    _exit(INTERRUPTED_IMPORT)


def check_block_after_restart(db_file: str, blocked_link: str) -> None:
    DBConnection.default_file = db_file
    app = Server().app
    with app.app_context():
        setup_db()
        IndexerClients.trigger_client_registration()
        QueryBuilders.trigger_builder_registration()
        auth = {'api_key': Settings().sv.api_key}
    with app.test_client() as api:
        assert api.get('/api/activity/queue', query_string=auth).json['result'] == []
        blocked, = api.get('/api/blocklist', query_string=auth).json['result']
        assert (blocked['download_link'], blocked['issue_id'], blocked['download_service']) == (blocked_link, 1, 'Usenet')
        assert blocked['reason'] == 'download_failed'
        assert blocked['web_link'] is None and 'fixture-key' not in str(blocked)

        selection = {'indexer_id': 4, 'link': blocked_link, 'force_match': False}
        rejected = api.post('/api/issues/1/download', query_string=auth, json=selection)
        assert rejected.status_code == 400 and rejected.json['result']['reason'] == 'release_blocklisted'

        def search():
            response = api.get('/api/issues/1/manualsearch', query_string=auth)
            assert response.status_code == 200, response.json
            return {release['link']: release for release in response.json['result']}

        releases = search()
        assert releases[blocked_link]['search_only'] and releases[blocked_link]['match_issue'] == 'Link is blocklisted'
        alternate, = [release for identity, release in releases.items() if identity != blocked_link]
        assert alternate['match'] and not alternate['search_only']
        assert api.delete(f"/api/blocklist/{blocked['id']}", query_string=auth).status_code == 200
        assert api.get('/api/blocklist', query_string=auth).json['result'] == []
        restored = search()[blocked_link]
        assert restored['match'] and not restored['search_only']


def import_after_restart(db_file: str, queue_id: str, job_id: str, mode: str) -> None:
    """Run in a fresh interpreter against the database left by the grab."""
    DBConnection.default_file = db_file
    app = Server().app
    with app.app_context():
        setup_db()
        auth = {'api_key': Settings().sv.api_key}
        handler = DownloadHandler()
        persisted, = get_db().execute('SELECT id, external_job_id, needs_import, source_name FROM download_queue').fetchall()
        assert tuple(persisted)[:3] == (int(queue_id), job_id, mode == 'manual')
    interrupt = nullcontext()
    if mode == 'before-copy':
        interrupt = patch('backend.features.completed_usenet._copy_into_library',
                          side_effect=lambda *_: _exit(INTERRUPTED_IMPORT))
    elif mode == 'after-publish':
        interrupt = patch('backend.features.completed_usenet.link', side_effect=publish_then_exit)
    try:
        with interrupt:
            loader = handler.load_downloads()
            loader.join(5)
            assert not loader.is_alive()
            if mode != 'manual':
                with app.test_client() as api:
                    def queue():
                        return api.get('/api/activity/queue', query_string=auth).json['result']

                    if mode == 'expect-conflict':
                        wait_for(lambda: [row['status'] for row in queue()] == ['needs import'])
                        blocked, = queue()
                        assert str(blocked['id']) == queue_id
                        assert 'Nothing was overwritten' in blocked['import_message']
                        assert blocked['mapping_blocked'] is False
                    else:
                        wait_for(lambda: queue() == [])
                        assert mode == 'automatic', 'Expected the injected process exit'
                return
        restored, = handler.queue
        assert isinstance(restored, SABnzbdDownload)
        assert str(restored.id) == queue_id and restored.external_id == job_id
        with app.test_client() as api:
            pending = api.get('/api/activity/queue', query_string=auth)
            assert [item['status'] for item in pending.json['result']] == ['needs import']
            assert pending.json['result'][0]['source_name'] == persisted['source_name']
            assert 'Remote Path Mapping' in pending.json['result'][0]['import_message']
            assert pending.json['result'][0]['mapping_blocked'] is True
            imported = api.post(f'/api/activity/queue/{queue_id}/import', query_string=auth)
            assert imported.status_code == 200, imported.json
            assert api.get('/api/activity/queue', query_string=auth).json['result'] == []
    finally:
        handler.stop_handle()


class BatchGrabTest(TestCase):
    def test_failed_release_does_not_abort_remaining_grabs(self):
        attempts = [
            ('first-fixture-release', 4, 1, None, False),
            ('blocked-fixture-release', 4, 1, None, False),
            ('last-fixture-release', 4, 1, None, False),
        ]
        handler = Mock()
        handler.add.side_effect = [
            ClientNotWorking(BrokenClientReason.FAILED_PROCESSING_RESPONSE),
            EnqueuingDownloadFailure(EnqueuingDownloadFailureReason.RELEASE_BLOCKLISTED),
            [{'id': 1}],
        ]
        with patch('backend.features.download_queue.sleep'), patch('backend.features.download_queue.commit'), \
                self.assertLogs(level='WARNING') as logs:
            self.assertEqual(DownloadHandler.add_multiple(handler, iter(attempts)), 2)

        self.assertEqual(handler.add.call_args_list, [call(*entry) for entry in attempts])
        output = '\n'.join(logs.output)
        self.assertIn('Could not queue selection 1', output)
        self.assertIn('Could not queue selection 2', output)
        self.assertNotIn('fixture-release', output)

    def test_batch_releases_writer_before_waiting_after_each_grab(self):
        with TemporaryDirectory() as folder:
            db_file = Path(folder) / 'queue.db'
            owner, importer = connect(db_file), connect(db_file, timeout=0)
            try:
                owner.execute('PRAGMA journal_mode=WAL')
                owner.execute('CREATE TABLE writes (selection TEXT)')
                handler = Mock()

                def grab(selection, *_):
                    owner.execute('INSERT INTO writes VALUES (?)', (selection,))
                    if selection == 'blocked':
                        raise EnqueuingDownloadFailure(EnqueuingDownloadFailureReason.NO_WORKING_LINKS)

                def write_during_wait(_):
                    with importer:
                        importer.execute("INSERT INTO writes VALUES ('import')")

                handler.add.side_effect = grab
                with patch('backend.features.download_queue.commit', side_effect=owner.commit), \
                        patch('backend.features.download_queue.sleep', side_effect=write_during_wait):
                    self.assertEqual(DownloadHandler.add_multiple(handler, (
                        (key, 4, 1, None, False) for key in ('queued', 'blocked', 'last')
                    )), 1)
                self.assertEqual([r[0] for r in importer.execute('SELECT selection FROM writes ORDER BY rowid')],
                                 ['queued', 'import', 'blocked', 'import', 'last', 'import'])
            finally:
                importer.close()
                owner.close()


class UsenetFlowTest(TestCase):
    def test_moon_knight_2006_rejects_bracketed_older_years(self):
        volume = VolumeData(1, 101, 'Moon Knight', None, 2006, 5, '', '', None,
                            True, True, 1, '/library/Moon Knight', False,
                            SpecialVersion.NORMAL, False, 0)
        with patch('backend.implementations.matching.blocklist_contains', return_value=None):
            for year in (1981, 1982, 1983, 2006):
                title = f'Moon Knight 003 [{year}] [Digital]'
                release: SearchResultData = {
                    **extract_filename_data(title, assume_volume_number=False),
                    'display_title': title, 'link': 'fixture', 'size': 1,
                    'indexer_id': 1, 'indexer_title': 'Fixture'
                }
                result = check_search_result_match(release, volume, [], {3.0: 2006}, 3.0)
                self.assertEqual(result, {'match': year == 2006,
                                          'match_issue': None if year == 2006 else "Year doesn't match"})

    def test_explicit_auto_search_grabs_deadpool_eight(self):
        self._check_grab_and_import(restart=False, automatic=True, variant='deadpool')

    def test_same_number_issue_search_and_sab_import_preserve_the_owned_issue(self):
        self._check_grab_and_import(restart=False, automatic=True, variant='same-number')

    def test_annual_matches_and_imports(self):
        self._check_grab_and_import(restart=False, automatic=True, variant='annual')

    def test_confirmed_mismatch_keeps_strict_import(self):
        self._check_grab_and_import(restart=False, automatic=True, variant='unmatched')

    def test_blocklist_from_needs_import_archives_exact_sab_job_and_keeps_source(self):
        self._check_grab_and_import(restart=False, automatic=True, variant='unmatched', block_held=True)

    def test_force_download_targets_selected_issue_across_restart(self):
        self._check_grab_and_import(restart=True, variant='forced')

    def test_completed_job_imports_automatically_without_sab_cleanup(self):
        self._check_grab_and_import(restart=False, automatic=True)

    def test_completed_job_imports_without_mapping_at_same_path(self):
        self._check_grab_and_import(restart=False, automatic=True, same_path=True)

    def test_manual_grab_tracks_uuid_and_imports_from_category_job_folder(self):
        self._check_grab_and_import(restart=False)

    def test_completed_sab_job_survives_process_restart_without_resubmission(self):
        self._check_grab_and_import(restart=True)

    def test_active_sab_job_resumes_and_auto_imports_after_process_restart(self):
        self._check_grab_and_import(restart=True, automatic=True)

    def test_manual_prowlarr_grab_keeps_exact_indexer_after_restart_and_import(self):
        self._check_grab_and_import(restart=True, prowlarr=True)

    def test_auto_search_prowlarr_grab_keeps_exact_indexer(self):
        self._check_grab_and_import(restart=False, automatic=True, prowlarr=True)

    def test_automatic_import_resumes_after_abrupt_exit_before_copy(self):
        self._check_grab_and_import(restart=True, automatic=True, interrupt='before-copy')

    def test_exit_after_publish_preserves_archive_and_reports_conflict(self):
        self._check_grab_and_import(restart=True, automatic=True, interrupt='after-publish')

    def test_sab_outage_and_missing_job_are_distinct_from_terminal_failure(self):
        self._check_grab_and_import(restart=False, failure=True)

    def test_failed_release_block_survives_restart_and_is_reversible(self):
        self._check_grab_and_import(restart=True, failure=True, alternate_release=True)

    def test_terminal_failure_automatically_searches_and_chooses_alternate_release(self):
        self._check_grab_and_import(restart=False, failure=True, alternate_release=True)

    def test_sab_unpack_write_warning_stays_pollable_and_can_complete(self):
        self._check_grab_and_import(restart=False, automatic=True, warning=True)

    def test_auto_import_recovers_if_sab_recheck_is_unavailable(self):
        self._check_grab_and_import(restart=False, automatic=True, recheck_outage=True)

    def _check_grab_and_import(self, *, restart: bool, automatic: bool = False, interrupt: str = '',
                               failure: bool = False, warning: bool = False, recheck_outage: bool = False,
                               alternate_release: bool = False, same_path: bool = False, variant: str = '',
                               block_held: bool = False, prowlarr: bool = False):
        restart_while_active = restart and automatic
        published = interrupt == 'after-publish'
        published_snapshot = None
        filename = {'deadpool': 'Wade Wilson-Deadpool 008 [2026] [Digital] [Kileko-Empire].cbz',
                    'annual': 'Deathlok v1 Annual 001 (1992).cbz',
                    'unmatched': 'Wrong Series #99 (1990).cbz',
                    'forced': 'Wrong Series #99 (1990).cbz'}.get(variant, 'Alpha #1 (2020).cbz')
        series, year = ('Deathlok Annual', 1992) if variant == 'annual' else ('Alpha', 2020)
        number = 1
        if variant == 'deadpool':
            series, year, number = 'Wade Wilson: Deadpool', 2026, 8
        if variant == 'same-number':
            series, year, number = 'Batwoman', 2011, 0
            filename = 'Batwoman #0 (2011).cbz'
        source_name = 'altFixture' if prowlarr else 'Fixture'

        async def prowlarr_fetch(url, token, resource, params=None):
            if resource == 'indexer':
                return [{'id': 9, 'name': source_name, 'enable': True, 'protocol': 'usenet',
                         'capabilities': {'categories': [{'id': 7030}]}}]
            self.assertEqual(resource, 'search')
            return [{'guid': 'prowlarr-fixture', 'title': filename, 'protocol': 'usenet',
                     'indexerId': 9, 'downloadUrl': '/download?apikey=fixture-key'}]

        imported_name = f'{series.replace(":", " -")} ({year}) #{number:03d}.cbz'
        owned_name = imported_name
        if variant == 'same-number':
            imported_name = f'{imported_name[:-4]} [CV 201].cbz'
        feed_body = FEED.replace(b'https://indexer.invalid/?apikey=fixture-key',
                                 b'/download?apikey=fixture-key')
        feed_body = feed_body.replace(b'Alpha #1 (2020).cbz', filename.encode())
        if variant == 'deadpool':
            feed_body = feed_body.replace(filename.encode(), filename[:-4].encode())
        if variant == 'annual':
            feed_body = feed_body.replace(b'</channel>', b'''<item><title>Deathlok v1 Annual 002 (1992)</title>
<guid>other-annual</guid><enclosure url="/download?apikey=fixture-key" /></item>
<item><title>Deathlok v1 001 (1992)</title><guid>regular-issue</guid>
<enclosure url="/download?apikey=fixture-key" /></item></channel>''')
        if variant == 'same-number':
            feed_body = feed_body.replace(b'</channel>', b'''<item><title>Batwoman #0 (2012).cbz</title>
<guid>owned-issue</guid><enclosure url="/download?apikey=fixture-key" /></item>
<item><title>Batwoman #0.cbz</title><guid>ambiguous-issue</guid>
<enclosure url="/download?apikey=fixture-key" /></item></channel>''')
        if alternate_release:
            feed_body = feed_body.replace(b'</channel>', ALTERNATE_RELEASE + b'</channel>')
        queue = (200, {'queue': {'slots': []}})
        history = (200, {'history': {'slots': [{
            'nzo_id': UUID_JOB, 'status': 'Completed', 'category': 'comics',
            'storage': '/sab/complete/comics/job'
        }]}})
        accepted = (200, {'status': True, 'nzo_ids': [UUID_JOB]})
        may_complete = Event()
        may_recover = Event()
        import_started, may_import = Event(), Event()
        verify_import_state = automatic and not restart and variant != 'unmatched'

        def sab_responses():
            yield accepted
            if failure:
                yield (503, {})
                assert may_complete.wait(5)
                yield queue
                yield (200, {'history': {'slots': []}})
                assert may_recover.wait(5)
                yield queue
                yield (200, {'history': {'slots': [{
                    'nzo_id': UUID_JOB, 'status': 'Failed',
                    'fail_message': 'Unpacking failed: https://fixture.invalid/?apikey=not-for-activity'
                }]}})
                return
            if restart_while_active:
                yield (200, {'queue': {'slots': [{
                    'nzo_id': UUID_JOB, 'status': 'Downloading', 'percentage': '30', 'mb': '2'
                }]}})
            if warning:
                yield queue
                yield (200, {'history': {'slots': [{
                    'nzo_id': UUID_JOB, 'status': 'Failed',
                    'fail_message': 'Unpacking failed, write error or disk is full?'
                }]}})
                assert may_recover.wait(5)
            yield queue
            # Let the test capture the handler before the completion can remove it.
            assert may_complete.wait(5)
            yield history
            if recheck_outage:
                yield (503, {})  # Completion was seen; the pre-copy recheck fails.
                assert may_recover.wait(5)
                yield queue
                yield history
            if verify_import_state:
                yield queue
                import_started.set()
                assert may_import.wait(5)
                yield history
                return
            rechecks = 4 if not automatic and not restart else 3 if interrupt or not automatic else 1
            yield from [queue, history] * rechecks

        with TemporaryDirectory() as temp, patch.object(Singleton, '_instances', {}), \
                patch.object(DownloadHandler, 'queue', []), \
                patch.object(ExternalClients, 'instances', {}), \
                patch.object(DBConnection, 'default_file', str(Path(temp) / 'test.db')), \
                (patch('backend.features.download_queue.Constants.EXTERNAL_CLIENT_UPDATE_INTERVAL', .05)
                 if failure or warning or recheck_outage else nullcontext()), \
                (patch('backend.implementations.indexer_clients.usenet.Prowlarr._fetch', prowlarr_fetch)
                 if prowlarr else nullcontext()), \
                newznab_fixture(feed_body) as (feed, indexer_calls), \
                sab_fixture(sab_responses(), completed_folder=lambda: completed_root,
                            archive_completed=lambda _: (200, {'status': True})) as (sab, sab_calls):
            base = Path(temp).resolve()
            volume = base / 'library' / 'Alpha'
            volume.mkdir(parents=True)
            source = base / 'completed' / 'comics' / 'job' / filename
            completed_root = str(source.parent.parent) if same_path else '/sab/complete/comics'
            if same_path:
                history[1]['history']['slots'][0]['storage'] = str(source.parent)
            source.parent.mkdir(parents=True)
            downloads = base / 'downloads'
            downloads.mkdir()
            with ZipFile(source, 'w') as comic:
                comic.writestr('001.png', b'fixture page')
            # Model SAB's completed output after unpacking but retaining the RAR parts.
            for part in (1, 2):
                (source.parent / f'packed.part{part:02d}.rar').write_bytes(bytes([part]))
            originals = {p.name: p.read_bytes() for p in source.parent.iterdir()}
            app = Server().app
            with app.app_context():
                setup_db()
                IndexerClients.trigger_client_registration()
                QueryBuilders.trigger_builder_registration()
                issue_format = '{series_name} ({year}) #{issue_number}'
                Settings().update({'download_folder': str(downloads), 'file_naming': issue_format,
                                   'file_naming_empty': issue_format,
                                   'write_comic_info': variant == 'same-number'})
                auth = {'api_key': Settings().sv.api_key}
                db = get_db()
                db.execute('UPDATE indexer_clients SET enabled=0')
                db.execute("""INSERT INTO indexer_clients
                    (id, download_type, client_type, enabled, title, url, api_token)
                    VALUES (4, 3, ?, 1, ?, ?, 'fixture-key')""",
                    ('Prowlarr', 'Prowlarr', feed) if prowlarr else ('Newznab', 'Fixture', feed))
                db.execute("""INSERT INTO external_download_clients
                    (id, download_type, client_type, enabled, title, base_url, api_token, category)
                    VALUES (4, 3, 'SABnzbd', 1, 'Fixture', ?, 'fixture-key', 'comics')""", (sab,))
                db.execute('INSERT INTO root_folders VALUES (1, ?)', (str(volume.parent),))
                db.execute("""INSERT INTO volumes (id, comicvine_id, title, root_folder, folder, year, monitored)
                    VALUES (1, 101, ?, 1, ?, ?, 1)""", (series, str(volume), year))
                db.execute("""INSERT INTO issues
                    (id, volume_id, comicvine_id, issue_number, calculated_issue_number, date, monitored)
                    VALUES (1, 1, 201, ?, ?, ?, 1)""", (str(number), number, f'{year}-01-01'))
                if variant == 'same-number':
                    db.execute("INSERT INTO issues VALUES (2,1,202,'0',0,'Interlude','2012-11-01',NULL,1)")
                    owned = volume / owned_name
                    owned.write_bytes(b'owned issue')
                    db.execute('INSERT INTO files (id, filepath, size) VALUES (5, ?, ?)',
                               (str(owned), owned.stat().st_size))
                    db.execute('INSERT INTO issues_files (file_id, issue_id, forced) VALUES (5, 2, 1)')
                commit()
            handler = DownloadHandler()
            try:
                with app.test_client() as api:
                    mapping_data = {
                        'external_download_client_id': 4, 'remote_path': '/sab/complete/comics',
                        'local_path': str(base / 'completed' / 'comics')
                    }
                    if automatic and not same_path:
                        mapping = api.post('/api/remotemapping', query_string=auth, json=mapping_data)
                        self.assertLess(mapping.status_code, 300, mapping.json)
                    scope = '/api/volumes/1' if variant == 'forced' else '/api/issues/1'
                    search = api.get(f'{scope}/manualsearch', query_string=auth)
                    self.assertEqual(search.status_code, 200)
                    release, = [row for row in search.json['result']
                                if row['display_title'] == (filename[:-4] if variant == 'deadpool' else filename)]
                    self.assertEqual(release['match'], variant not in ('unmatched', 'forced'), release)
                    if variant == 'annual':
                        reasons = {row['display_title']: row['match_issue'] for row in search.json['result']}
                        self.assertEqual(reasons['Deathlok v1 Annual 002 (1992)'], "Issue numbers don't match")
                        self.assertEqual(reasons['Deathlok v1 001 (1992)'], 'Annual conflict')
                    if variant == 'same-number':
                        held = [row for row in search.json['result'] if row != release]
                        self.assertEqual(len(held), 2)
                        self.assertTrue(all(not row['match'] for row in held), held)
                    self.assertFalse(release['search_only'])
                    self.assertEqual(release['indexer_title'], source_name)
                    self.assertNotIn('fixture-key', str(release))
                    selection = {key: release[key] for key in ('link', 'indexer_id')}
                    selection['force_match'] = False
                    if variant in ('unmatched', 'forced'):
                        with app.app_context():
                            counts = len(indexer_calls), len(sab_calls)
                            self.assertEqual(auto_search(1, 1), [])
                            self.assertEqual((len(indexer_calls), len(sab_calls)), counts)
                        rejected = api.post(f'{scope}/download', query_string=auth, json=selection)
                        self.assertEqual(rejected.json['result']['reason'], 'no_matches')
                        if variant == 'forced':
                            selection['force_match'] = True
                            rejected = api.post(f'{scope}/download', query_string=auth, json=selection)
                            self.assertEqual(rejected.status_code, 400, rejected.json)
                            selection['target_issue_id'] = 1
                        else:
                            selection['allow_unmatched'] = True
                        block = api.post('/api/blocklist', query_string=auth, json={
                            'download_link': release['link'], 'download_service': 'Usenet',
                            'web_title': filename, 'volume_id': 1, 'reason_id': 4,
                        })
                        self.assertEqual(block.status_code, 201, block.json)
                        self.assertIsNone(block.json['result']['web_link'])
                        rejected = api.post(f'{scope}/download', query_string=auth, json=selection)
                        self.assertEqual(rejected.json['result']['reason'], 'release_blocklisted')
                        block_id = block.json['result']['id']
                        self.assertEqual(api.delete(f'/api/blocklist/{block_id}', query_string=auth).status_code, 200)
                        self.assertEqual((len(indexer_calls), len(sab_calls)), counts)
                    if variant in ('deadpool', 'same-number') or (prowlarr and automatic):
                        with app.app_context(), patch(
                            'backend.implementations.indexer_clients.usenet.Newznab._releases', OrderedDict()
                        ):
                            downloads = AutoSearchIssue(1, 1).run()
                            self.assertEqual(downloads, [(release['link'], release['indexer_id'], 1, 1)])
                            handler.add_multiple((*item, False) for item in downloads)
                            commit()
                    else:
                        grab = api.post(f'{scope}/download', query_string=auth, json=selection)
                        self.assertEqual(grab.status_code, 201, grab.json)
                    download, = handler.queue
                    assert isinstance(download, SABnzbdDownload)
                    queued, = api.get('/api/activity/queue', query_string=auth).json['result']
                    self.assertEqual(queued['source_name'], source_name)
                    remove_route = f'/api/activity/queue/{download.id}'
                    self.assertEqual(download.external_id, UUID_JOB)
                    if variant == 'forced':
                        with app.app_context():
                            row = get_db().execute('SELECT force_original_name, sab_target_issue_id FROM download_queue').fetchone()
                            self.assertEqual(tuple(row), (True, 1))
                    worker = download.download_thread
                    assert worker is not None
                    if restart_while_active:
                        wait_for(lambda: download.state.value == 'downloading')
                        active, = api.get('/api/activity/queue', query_string=auth).json['result']
                        self.assertEqual((active['id'], active['status']), (download.id, 'downloading'))
                        handler.stop_handle()
                        self.assertFalse(worker.is_alive())
                        self.assertFalse((volume / filename).exists())
                        self.assertEqual([params['mode'] for method, _, params in sab_calls if method == 'GET'], [['queue']])
                    if failure:
                        wait_for(lambda: download.state.value == 'status unavailable')
                        self.assertEqual(api.get('/api/activity/history', query_string=auth).json['result'], [])
                        may_complete.set()
                        wait_for(lambda: download.state.value == 'not found in sabnzbd')
                        missing, = api.get('/api/activity/queue', query_string=auth).json['result']
                        self.assertEqual(missing['id'], download.id)
                        self.assertIsNone(missing['failure_message'])
                        self.assertEqual(api.get('/api/activity/history', query_string=auth).json['result'], [])
                        self.assertEqual(api.delete(remove_route, query_string=auth,
                                                     json={'blocklist': True}).status_code, 400)
                        self.assertEqual(api.get('/api/blocklist', query_string=auth).json['result'], [])
                        self.assertFalse(TaskHandler().queue)
                        queued_grabs = []
                        # Run the real indexer search without submitting the replacement to SAB.
                        with patch.object(handler, 'add_multiple', side_effect=lambda items, *, on_skip=None: queued_grabs.extend(items) or 0):
                            may_recover.set()
                            worker.join(5)
                            self.assertFalse(worker.is_alive())
                            wait_for(lambda: not TaskHandler().queue)
                        if alternate_release:
                            alternate, = [row for row in search.json['result'] if row['link'] != release['link']]
                            self.assertEqual(queued_grabs, [(alternate['link'], alternate['indexer_id'], 1, 1, False)])
                        else:
                            self.assertEqual(queued_grabs, [])
                    if warning:
                        wait_for(lambda: download.state.value == 'warning')
                        flagged, = api.get('/api/activity/queue', query_string=auth).json['result']
                        self.assertIn('free space', flagged['warning_message'])
                        self.assertIsNone(flagged['failure_message'])
                        self.assertEqual(api.get('/api/activity/history', query_string=auth).json['result'], [])
                        self.assertEqual(api.post(f'/api/activity/queue/{download.id}/import',
                                                  query_string=auth).status_code, 409)
                        self.assertEqual(api.delete(remove_route, query_string=auth,
                                                    json={'blocklist': True}).status_code, 400)
                        may_recover.set()
                    may_complete.set()
                    if recheck_outage:
                        wait_for(lambda: download.state.value == 'status unavailable')
                        with app.app_context():
                            pending, = get_db().execute('SELECT needs_import, import_message FROM download_queue').fetchall()
                            self.assertEqual(tuple(pending), (False, None))
                        self.assertEqual(api.get('/api/activity/history', query_string=auth).json['result'], [])
                        self.assertEqual(list(volume.iterdir()), [])
                        may_recover.set()
                    if verify_import_state:
                        self.assertTrue(import_started.wait(5))
                        with app.app_context():
                            row, = get_db().execute('SELECT needs_import, import_message FROM download_queue').fetchall()
                            self.assertEqual(tuple(row), (False, None))
                        importing, = api.get('/api/activity/queue', query_string=auth).json['result']
                        self.assertEqual(importing['status'], 'importing')
                        may_import.set()
                    if not restart_while_active:
                        worker.join(5)
                        self.assertFalse(worker.is_alive())
                    if failure:
                        self.assertEqual(api.get('/api/activity/queue', query_string=auth).json['result'], [])
                        blocked, = api.get('/api/blocklist', query_string=auth).json['result']
                        self.assertEqual((blocked['download_link'], blocked['issue_id'], blocked['reason']),
                                         (release['link'], 1, 'download_failed'))
                    elif variant == 'unmatched':
                        pending, = api.get('/api/activity/queue', query_string=auth).json['result']
                        self.assertEqual(pending['status'], 'needs import')
                        self.assertIn('filename does not unambiguously match', pending['import_message'])
                        self.assertEqual(list(volume.iterdir()), [])
                        self.assertEqual([p for p, _ in indexer_calls].count('/download'), 1)
                        self.assertEqual(len([1 for method, _, _ in sab_calls if method == 'POST']), 1)
                        if block_held:
                            counts = len(indexer_calls), len(sab_calls)
                            removed = api.delete(remove_route, query_string=auth, json={'blocklist': True})
                            self.assertEqual(removed.status_code, 200, removed.json)
                            self.assertEqual(api.get('/api/activity/queue', query_string=auth).json['result'], [])
                            blocked_release, = api.get('/api/blocklist', query_string=auth).json['result']
                            self.assertEqual(blocked_release['download_link'], release['link'])
                            self.assertEqual(len(indexer_calls), counts[0])
                            (method, _, params), = sab_calls[counts[1]:]
                            self.assertEqual(method, 'POST')
                            self.assertEqual({k: params[k] for k in ('mode', 'name', 'value', 'del_files', 'archive')},
                                             {'mode': ['history'], 'name': ['delete'], 'value': [UUID_JOB],
                                              'del_files': ['0'], 'archive': ['1']})
                        self.assertEqual(source.read_bytes(), originals[filename])
                        return
                    elif automatic:
                        if not restart_while_active:
                            self.assertEqual(api.get('/api/activity/queue', query_string=auth).json['result'], [])
                    else:
                        pending = api.get('/api/activity/queue', query_string=auth).json['result']
                        with app.app_context():
                            row = get_db().execute('SELECT external_job_id, needs_import, import_message FROM download_queue').fetchone()
                            self.assertEqual(tuple(row)[:2], (UUID_JOB, 1))
                            self.assertIn('Remote Path Mapping', row['import_message'])
                        self.assertEqual([item['status'] for item in pending], ['needs import'])
                        self.assertIn('Remote Path Mapping', pending[0]['import_message'])
                        self.assertIs(pending[0]['mapping_blocked'], True)
                        duplicate = api.post(f'{scope}/download', query_string=auth, json=selection)
                        self.assertEqual(duplicate.json['result'], [])
                        route = f'/api/activity/queue/{download.id}/import'
                        blocked = api.post(route, query_string=auth)
                        self.assertEqual(blocked.status_code, 409, blocked.json)
                        self.assertIn('Remote Path Mapping', blocked.json['result']['message'])
                        self.assertIs(blocked.json['result']['mapping_blocked'], True)
                        self.assertFalse((volume / filename).exists())
                        if not restart:
                            wrong_folder = base / 'wrong-mapping'
                            wrong_folder.mkdir()
                            mapping = api.post('/api/remotemapping', query_string=auth,
                                               json={**mapping_data, 'local_path': str(wrong_folder)})
                            self.assertLess(mapping.status_code, 300, mapping.json)
                            still_blocked = api.post(route, query_string=auth)
                            self.assertEqual(still_blocked.status_code, 409, still_blocked.json)
                            self.assertIs(still_blocked.json['result']['mapping_blocked'], True)
                            self.assertIn('missing or unreadable', still_blocked.json['result']['message'])
                            mapping_id = mapping.json['result']['id']
                            fixed = api.put(f'/api/remotemapping/{mapping_id}', query_string=auth,
                                            json={'local_path': mapping_data['local_path']})
                            self.assertEqual(fixed.status_code, 201, fixed.json)
                            waiting, = api.get('/api/activity/queue', query_string=auth).json['result']
                            self.assertEqual((waiting['id'], waiting['status']), (download.id, 'needs import'))
                            self.assertFalse((volume / filename).exists())
                        else:
                            mapping = api.post('/api/remotemapping', query_string=auth, json=mapping_data)
                            self.assertLess(mapping.status_code, 300, mapping.json)
                    if not failure and not automatic and not restart:
                        route = f'/api/activity/queue/{download.id}/import'
                        imported = api.post(route, query_string=auth)
                        self.assertEqual(imported.status_code, 200, imported.json)
                        self.assertEqual(api.get('/api/activity/queue', query_string=auth).json['result'], [])
                        self.assertEqual(api.post(route, query_string=auth).status_code, 404)
                if failure and restart:
                    restored = run([
                        executable, '-c',
                        'from tests.Tbackend.implementations.usenet_flow import check_block_after_restart; '
                        'import sys; check_block_after_restart(*sys.argv[1:])',
                        DBConnection.default_file, release['link'],
                    ], capture_output=True, text=True, timeout=15)
                    self.assertEqual(restored.returncode, 0, restored.stderr)
                elif restart:
                    handler.stop_handle()
                    child = [
                        executable, '-c',
                        'from tests.Tbackend.implementations.usenet_flow import import_after_restart; '
                        'import sys; import_after_restart(*sys.argv[1:])',
                        DBConnection.default_file, str(download.id), UUID_JOB,
                    ]
                    if interrupt:
                        stopped = run([*child, interrupt], capture_output=True, text=True, timeout=15)
                        self.assertEqual(stopped.returncode, INTERRUPTED_IMPORT, stopped.stderr)
                        if published:
                            destination = volume / imported_name
                            self.assertEqual(destination.read_bytes(), originals[filename])
                            staged, = volume.glob('.kapowarr-import-*')
                            self.assertTrue(staged.samefile(destination))
                            published_snapshot = (destination.stat().st_ino, staged.name)
                        else:
                            self.assertEqual(list(volume.iterdir()), [])
                        with app.app_context():
                            db = get_db()
                            row, = db.execute('SELECT id, external_job_id, needs_import, import_message FROM download_queue').fetchall()
                            self.assertEqual(tuple(row), (download.id, UUID_JOB, False, None))
                            self.assertIsNone(db.execute('SELECT 1 FROM download_history').fetchone())
                    recovery_mode = 'expect-conflict' if published else 'automatic' if automatic else 'manual'
                    restored = run([*child, recovery_mode],
                                   capture_output=True, text=True, timeout=15)
                    self.assertEqual(restored.returncode, 0, restored.stderr)
                    if restart_while_active:
                        self.assertEqual([params['mode'] for method, _, params in sab_calls
                                          if method == 'GET' and params['mode'] != ['get_config']],
                                         [['queue']] + [['queue'], ['history']] * (4 if interrupt else 2))
                cleaned = not failure and not published
                leftovers = {name: content for name, content in originals.items() if not cleaned or name != filename}
                self.assertEqual({p.name: p.read_bytes() for p in source.parent.iterdir()}, leftovers)
                self.assertEqual([path for path, _ in indexer_calls].count('/download'), 1)
                writes = [params for method, _, params in sab_calls if method == 'POST']
                archived = cleaned or failure
                self.assertEqual(len(writes), 2 if archived else 1)
                self.assertEqual((writes[0]['mode'], writes[0]['cat']), (['addfile'], ['comics']))
                if archived:
                    self.assertEqual({k: writes[1][k] for k in ('mode', 'name', 'value', 'del_files', 'archive')},
                                     {'mode': ['history'], 'name': ['delete'], 'value': [UUID_JOB],
                                      'del_files': ['0'], 'archive': ['1']})
                self.assertTrue(all(params['nzo_ids'] == [UUID_JOB] for method, _, params in sab_calls
                                    if method == 'GET' and params['mode'] != ['get_config']))
                if same_path:
                    config_calls = [params for method, _, params in sab_calls
                                    if method == 'GET' and params['mode'] == ['get_config']]
                    self.assertEqual([call['section'] for call in config_calls], [['categories']])
                with app.app_context():
                    db = get_db()
                    if same_path:
                        self.assertIsNone(db.execute('SELECT 1 FROM remote_mappings').fetchone())
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM blocklist').fetchone()[0], int(failure and not restart))
                    if failure:
                        row, = db.execute('SELECT issue_id, success, failure_message FROM download_history').fetchall()
                        self.assertEqual(tuple(row), (1, False, UNPACK_FAILURE))
                        self.assertIsNone(db.execute('SELECT 1 FROM download_queue').fetchone())
                        self.assertIsNone(db.execute('SELECT 1 FROM issues_files').fetchone())
                        self.assertEqual([params['mode'] for method, _, params in sab_calls if method == 'GET'],
                                         [['queue'], ['queue'], ['history'], ['queue'], ['history']])
                    elif published:
                        row, = db.execute('SELECT id, external_job_id, needs_import, import_message FROM download_queue').fetchall()
                        self.assertEqual(tuple(row)[:3], (download.id, UUID_JOB, True))
                        self.assertIn('Nothing was overwritten', row['import_message'])
                        self.assertIsNone(db.execute('SELECT 1 FROM download_history').fetchone())
                        self.assertIsNone(db.execute('SELECT 1 FROM issues_files').fetchone())
                    else:
                        result, = db.execute('SELECT issue_id, success FROM download_history').fetchall()
                        self.assertEqual(tuple(result), (1, True))
                        linked, = db.execute('SELECT issue_id, filepath FROM issues_files JOIN files ON file_id=id WHERE issue_id=1').fetchall()
                        self.assertEqual(tuple(linked), (1, str(volume / imported_name)))
                        self.assertIsNone(db.execute('SELECT 1 FROM download_queue').fetchone())
                if cleaned:
                    with app.test_client() as api:
                        history_row, = api.get('/api/activity/history', query_string=auth).json['result']
                        self.assertEqual(history_row['source'], source_name)
                if failure:
                    self.assertEqual(list(volume.iterdir()), [])
                elif published:
                    assert published_snapshot is not None
                    published_inode, staged_name = published_snapshot
                    self.assertEqual((volume / imported_name).stat().st_ino, published_inode)
                    self.assertEqual(sorted(p.name for p in volume.iterdir()), sorted((imported_name, staged_name)))
                    self.assertEqual((volume / imported_name).read_bytes(), originals[filename])
                else:
                    expected = {imported_name: originals[filename]}
                    if variant == 'same-number':
                        from xml.etree.ElementTree import fromstring
                        with ZipFile(volume / imported_name) as archive:
                            info = fromstring(archive.read('ComicInfo.xml'))
                            self.assertEqual(info.findtext('Series'), 'Batwoman (2011)')
                            self.assertEqual(info.findtext('Number'), '0')
                            self.assertIn('4000-201/', info.findtext('Web'))
                            self.assertEqual(archive.read('001.png'), b'fixture page')
                        self.assertEqual(sorted(p.name for p in volume.iterdir()), sorted((owned_name, imported_name)))
                        expected[imported_name] = (volume / imported_name).read_bytes()
                        expected[owned_name] = b'owned issue'
                        with app.app_context():
                            self.assertEqual([tuple(row) for row in get_db().execute(
                                'SELECT issue_id, forced, filepath FROM issues_files JOIN files ON file_id=files.id ORDER BY issue_id'
                            )], [(1, 1, str(volume / imported_name)), (2, 1, str(volume / owned_name))])
                    self.assertEqual({p.name: p.read_bytes() for p in volume.iterdir()}, expected)
            finally:
                may_recover.set()
                may_complete.set()
                may_import.set()
                handler.stop_handle()
