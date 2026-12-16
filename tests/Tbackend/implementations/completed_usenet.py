from os import chdir, getcwd
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from zipfile import ZipFile

from flask import Flask, current_app

from backend.base.custom_exceptions import ClientNotWorking
from backend.base.definitions import BlocklistReason, BrokenClientReason, DownloadService, DownloadState
from backend.base.helpers import run_rar
from backend.features.completed_usenet import CompletedImportBlocked, import_completed_sab, review_completed_sab
from backend.features.download_queue import DownloadHandler
from backend.implementations.blocklist import blocklist_contains, get_blocklist
from backend.implementations.download_clients.SABnzbd import SABnzbdDownload
from backend.internals.db import DB_SCHEMA, DBConnection, close_db, get_db
from backend.internals.settings import SettingsValues
from frontend.api import api
from tests.sevenzip_fixture import sevenzip_bytes


class CompletedUsenetTests(TestCase):
    def test_only_filename_cannot_auto_import_but_explicit_review_can(self):
        source = self.job / 'Alpha #1 (2020) (Story oNlY).cbz'
        self.source.rename(source)
        self.source = source
        original = source.read_bytes()
        self.download.force_match = True
        with self.assertRaisesRegex(CompletedImportBlocked, 'word ONLY'):
            import_completed_sab(self.download)
        self.assert_pending()
        self.assertEqual(source.read_bytes(), original)
        self.assertFalse(self.destination.exists())
        reviewed = review_completed_sab(self.download)
        import_completed_sab(self.download, selection=(1, 1, reviewed['token']))
        self.assertEqual(self.destination.read_bytes(), original)

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        workspace = Path(temp.name).resolve()
        self.folder = workspace / 'library' / 'Alpha'
        self.folder.mkdir(parents=True)
        self.shared = workspace / 'completed'
        self.job = self.shared / 'job'
        self.job.mkdir(parents=True)
        self.source = self.job / 'Alpha #1 (2020).cbz'
        self.destination = self.folder / 'Alpha #001.cbz'
        self.settings = Mock(sv=SettingsValues(file_naming='{series_name} #{issue_number}',
                                              file_naming_empty='{series_name} #{issue_number}'))
        self.settings.get_settings.side_effect = lambda: self.settings.sv
        for module in ('backend.features.completed_usenet', 'backend.implementations.naming'):
            settings = patch(f'{module}.Settings', return_value=self.settings)
            settings.start()
            self.addCleanup(settings.stop)
        with ZipFile(self.source, 'w') as archive:
            archive.writestr('001.png', b'synthetic page')
        database = patch.object(DBConnection, 'default_file', str(workspace / 'test.db'))
        database.start()
        self.addCleanup(database.stop)
        app = Flask(__name__)
        app.teardown_appcontext(close_db)
        ctx = app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        self.db = get_db()
        self.db.executescript(DB_SCHEMA)
        self.db.execute('INSERT INTO root_folders VALUES (1, ?)', (str(self.folder.parent),))
        self.db.execute("INSERT INTO volumes (id, comicvine_id, title, root_folder, folder, year) VALUES (1, 101, 'Alpha', 1, ?, 2020)", (str(self.folder),))
        self.db.execute("INSERT INTO issues (id, volume_id, comicvine_id, issue_number, calculated_issue_number) VALUES (1, 1, 201, '1', 1)")
        self.db.execute("INSERT INTO external_download_clients (id, download_type, client_type, title, base_url) VALUES (4, 3, 'SABnzbd', 'Fixture', 'http://fixture.invalid')")
        self.db.execute("INSERT INTO remote_mappings VALUES (1, 4, '/sab/complete/', ?)", (str(self.shared),))
        self.db.execute("INSERT INTO download_queue (id, volume_id, client_type, external_client_id, external_job_id, needs_import, download_link, source_type, source_name) VALUES (1, 1, 'sabnzbd', 4, 'SABnzbd_nzo_test', 1, 'newznab:fixture', 'Usenet', 'Fixture')")
        self.db.connection.commit()
        self.client = Mock(id=4)
        self.client.get_client_data.return_value = {'id': 4, 'base_url': 'http://fixture.invalid',
                                                    'api_token': None, 'category': None}
        self.client.get_download.return_value = {'state': DownloadState.IMPORTING_STATE,
                                                 'completed_path': '/sab/complete/job'}
        root = patch('backend.features.completed_usenet._completed_root', return_value=PurePosixPath('/sab/complete'))
        self.completed_root = root.start()
        self.addCleanup(root.stop)
        self.download = SABnzbdDownload('newznab:fixture', 1, None, DownloadService.USENET,
                                        'Fixture', None, self.source.name, None,
                                        external_client=self.client, external_id='SABnzbd_nzo_test',
                                        needs_import=True)
        self.download.id = 1

    def assert_pending(self):
        self.assertIsNotNone(self.db.execute('SELECT id FROM download_queue WHERE id=1').fetchone())
        self.assertIsNone(self.db.execute('SELECT 1 FROM download_history').fetchone())
        self.assertFalse(list(self.folder.glob('.kapowarr-import-*')))
        self.client.delete_download.assert_not_called()
        self.client.archive_completed_history.assert_not_called()

    def test_exact_2004_punisher_one_shot_imports_but_1993_issue_is_held(self):
        self.db.execute("UPDATE volumes SET title='Punisher 2099', year=2004, special_version='one-shot' WHERE id=1")
        self.db.connection.commit()
        old = self.job / 'Punisher 2099 01 (1993).cbz'
        self.source.rename(old)
        self.download._web_title = 'Marvel.Knights.2099-Punisher.01.2004'
        with self.assertRaisesRegex(CompletedImportBlocked, 'one-shot'):
            import_completed_sab(self.download)
        self.assert_pending()
        old.rename(self.job / 'Marvel Knights 2099 - Punisher 01 (2004).cbz')
        self.assertEqual(import_completed_sab(self.download), 1)
        self.assertEqual(tuple(self.db.execute('SELECT volume_id, issue_id, success FROM download_history').fetchone()), (1, 1, 1))

    def test_ka_zar_flashback_import_checks_the_archive_and_exact_issue(self):
        self.db.execute("UPDATE volumes SET title='Ka-Zar', comicvine_id=6006, year=1997, volume_number=3 WHERE id=1")
        self.db.execute("UPDATE issues SET issue_number='-1', calculated_issue_number=-1 WHERE id=1")
        self.db.connection.commit()
        self.download._web_title = 'Ka-Zar - Sibling Rivalry -001 (1997) (Digital) (Shadowcat-Empire)'
        wrong = self.job / 'Ka-Zar - Sibling Rivalry -001 (1998).cbz'
        original = self.source.read_bytes()
        self.source.rename(wrong)
        with self.assertRaisesRegex(CompletedImportBlocked, 'does not unambiguously match'):
            import_completed_sab(self.download)
        self.assert_pending()
        self.assertEqual(wrong.read_bytes(), original)
        self.assertFalse(list(self.folder.iterdir()))
        wrong.rename(self.job / 'Ka-Zar - Sibling Rivalry -001 (1997).cbz')
        self.assertEqual(import_completed_sab(self.download), 1)
        path, issue_id = self.db.execute('SELECT filepath, issue_id FROM files JOIN issues_files ON files.id=issues_files.file_id').fetchone()
        self.assertEqual(issue_id, 1)
        self.assertEqual(Path(path).read_bytes(), original)

    def test_review_can_correct_series_and_issue_without_overwriting(self):
        folder = self.folder.parent / 'Beta'
        self.db.execute("INSERT INTO volumes (id, comicvine_id, title, root_folder, folder, year) VALUES (2, 102, 'Beta', 1, ?, 2021)", (str(folder),))
        self.db.execute("INSERT INTO issues (id, volume_id, comicvine_id, issue_number, calculated_issue_number) VALUES (2, 2, 202, '2', 2)")
        self.db.connection.commit()
        original = self.source.read_bytes()
        review = review_completed_sab(self.download)
        self.assertEqual(review['name'], self.source.name)
        self.assert_pending()
        with self.assertRaisesRegex(CompletedImportBlocked, 'belongs'):
            import_completed_sab(self.download, selection=(1, 2, review['token']))
        folder.mkdir()
        destination = folder / 'Beta #002.cbz'
        destination.write_bytes(b'existing')
        with self.assertRaisesRegex(CompletedImportBlocked, 'already exists'):
            import_completed_sab(self.download, selection=(2, 2, review['token']))
        self.assertEqual(destination.read_bytes(), b'existing')
        self.assertEqual(self.source.read_bytes(), original)
        self.assert_pending()
        destination.unlink()
        self.assertEqual(import_completed_sab(self.download, selection=(2, 2, review['token'])), 2)
        self.assertEqual(destination.read_bytes(), original)
        self.assertEqual(tuple(self.db.execute('SELECT issue_id, forced FROM issues_files').fetchone()), (2, 1))
        self.assertEqual(tuple(self.db.execute('SELECT volume_id, issue_id, success FROM download_history').fetchone()), (2, 2, 1))
        self.assertFalse(self.source.exists())

    def test_queue_review_api_requires_auth_and_explicit_confirmation(self):
        handler = object.__new__(DownloadHandler)
        handler.queue = [self.download]
        current_app.register_blueprint(api, url_prefix='/api')
        path = '/api/activity/queue/1/import/review'
        auth = {'api_key': 'review-fixture'}
        with (patch('frontend.api.DownloadHandler', return_value=handler),
              patch('frontend.api.Settings', return_value=Mock(sv=SettingsValues(api_key=auth['api_key']))),
              patch('backend.features.download_queue.WebSocket'), current_app.test_client() as client):
            self.assertEqual(client.get(path).status_code, 401)
            reviewed = client.get(path, query_string=auth)
            self.assertEqual(reviewed.status_code, 200)
            file = reviewed.json['result']
            self.assertEqual((file['name'], file['volume_id']), (self.source.name, 1))
            self.assert_pending()
            self.assertTrue(self.source.exists())
            self.assertEqual(client.post(path, query_string=auth, json={'token': file['token']}).status_code, 400)
            confirmed = client.post(path, query_string=auth, json={
                'token': file['token'], 'volume_id': 1, 'issue_id': 1
            })
            self.assertEqual(confirmed.status_code, 200)
            self.assertEqual(handler.queue, [])
            self.assertTrue(self.destination.is_file())
            self.assertFalse(self.source.exists())

    def test_review_rejects_changed_source_and_keeps_it(self):
        token = review_completed_sab(self.download)['token']
        self.source.write_bytes(b'changed')
        with self.assertRaisesRegex(CompletedImportBlocked, 'file changed'):
            import_completed_sab(self.download, selection=(1, 1, token))
        self.assertEqual(self.source.read_bytes(), b'changed')
        self.assert_pending()

    def test_7z_content_in_cbz_is_converted_before_publish(self):
        self.source.write_bytes(sevenzip_bytes([('chapter/001.png', b'page'), ('ComicInfo.xml', b'<ComicInfo/>')]))
        self.assertEqual(import_completed_sab(self.download), 1)
        with ZipFile(self.destination) as result:
            self.assertEqual(result.read('chapter/001.png'), b'page')
            self.assertEqual(result.read('ComicInfo.xml'), b'<ComicInfo/>')
        self.assertFalse(self.source.exists())
        self.client.archive_completed_history.assert_called_once_with('SABnzbd_nzo_test')

    def test_unsafe_7z_is_not_published_or_removed(self):
        original = sevenzip_bytes([('../escape.png', b'page')])
        self.source.write_bytes(original)
        with self.assertRaisesRegex(CompletedImportBlocked, 'unsafe'):
            import_completed_sab(self.download)
        self.assertEqual(self.source.read_bytes(), original)
        self.assertFalse(self.destination.exists())
        self.assert_pending()

    def test_undated_issue_accepts_later_filename_year_with_same_run_evidence(self):
        self.db.execute("INSERT INTO issues VALUES (2,1,202,'2',2,'Next','2021-12-01',NULL,1)")
        self.db.connection.commit()
        self.source.rename(self.job / 'Alpha #1 (2022).cbz')
        self.assertEqual(import_completed_sab(self.download), 1)
        self.assertTrue(self.destination.is_file())

    def test_undated_issue_later_year_without_same_run_evidence_stays_held(self):
        source = self.job / 'Alpha #1 (2022).cbz'
        self.source.rename(source)
        with self.assertRaisesRegex(CompletedImportBlocked, 'year'):
            import_completed_sab(self.download)
        self.assertTrue(source.is_file())
        self.assertFalse(self.destination.exists())
        self.assert_pending()

    def test_copy_links_exact_issue_and_cleans_up_only_after_commit(self):
        original = self.source.read_bytes()

        def archive(job_id):
            self.assertFalse(self.db.connection.in_transaction)
            self.assertFalse(self.job.exists())
            self.assertEqual(self.destination.read_bytes(), original)

        self.client.archive_completed_history.side_effect = archive
        self.assertEqual(import_completed_sab(self.download), 1)
        destination = self.destination
        self.assertEqual(destination.read_bytes(), original)
        self.assertTrue(self.shared.is_dir())
        self.assertEqual(tuple(self.db.execute('SELECT filepath, issue_id FROM files JOIN issues_files ON id=file_id').fetchone()), (str(destination), 1))
        self.assertEqual(tuple(self.db.execute('SELECT issue_id, success FROM download_history').fetchone()), (1, True))
        self.assertIsNone(self.db.execute('SELECT id FROM download_queue').fetchone())
        self.client.get_download.assert_called_once_with('SABnzbd_nzo_test')
        self.client.delete_download.assert_not_called()
        self.client.archive_completed_history.assert_called_once_with('SABnzbd_nzo_test')

    def test_import_leaves_numbered_rar_parts_untouched(self):
        original = self.source.read_bytes()
        parts = [self.job / name for name in ('packed.part01.rar', 'packed.PART02.RAR')]
        for part in parts:
            part.write_bytes(b'packed data')

        self.assertEqual(import_completed_sab(self.download), 1)
        self.assertEqual(self.destination.read_bytes(), original)
        self.assertFalse(self.source.exists())
        for part in parts:
            self.assertEqual(part.read_bytes(), b'packed data')
        self.client.delete_download.assert_not_called()
        self.client.archive_completed_history.assert_called_once_with('SABnzbd_nzo_test')

    def test_file_reported_directly_does_not_remove_parent(self):
        direct = self.shared / self.source.name
        self.source.rename(direct)
        self.client.get_download.return_value['completed_path'] = f'/sab/complete/{direct.name}'
        self.assertEqual(import_completed_sab(self.download), 1)
        self.assertFalse(direct.exists())
        self.assertTrue(self.shared.is_dir())
        self.client.archive_completed_history.assert_called_once_with('SABnzbd_nzo_test')

    def test_file_reported_inside_job_prunes_only_the_empty_job_directory(self):
        self.client.get_download.return_value['completed_path'] = f'/sab/complete/job/{self.source.name}'
        self.assertEqual(import_completed_sab(self.download), 1)
        self.assertFalse(self.job.exists())
        self.assertTrue(self.shared.is_dir())

    def test_category_root_reported_as_job_is_not_cleaned(self):
        self.completed_root.return_value = PurePosixPath('/sab/complete/job')
        self.assertEqual(import_completed_sab(self.download), 1)
        self.assertTrue(self.source.is_file())
        self.client.archive_completed_history.assert_called_once_with('SABnzbd_nzo_test')

    def test_changed_source_after_publish_is_not_cleaned(self):
        def changed_source(_):
            self.source.write_bytes(b'replaced')
            return PurePosixPath('/sab/complete')

        self.completed_root.side_effect = changed_source
        original = self.source.read_bytes()
        self.assertEqual(import_completed_sab(self.download), 1)
        self.assertEqual(self.destination.read_bytes(), original)
        self.assertEqual(self.source.read_bytes(), b'replaced')
        self.client.archive_completed_history.assert_called_once_with('SABnzbd_nzo_test')

    def test_read_only_source_does_not_block_history_archival(self):
        unlink = Path.unlink

        def read_only(path, *args, **kwargs):
            if path == self.source:
                raise PermissionError('read-only fixture')
            return unlink(path, *args, **kwargs)

        with patch.object(Path, 'unlink', read_only):
            self.assertEqual(import_completed_sab(self.download), 1)
        self.assertTrue(self.source.is_file())
        self.assertTrue(self.destination.is_file())
        self.client.archive_completed_history.assert_called_once_with('SABnzbd_nzo_test')

    def test_sab_history_unavailable_does_not_undo_import(self):
        self.client.archive_completed_history.side_effect = ClientNotWorking(BrokenClientReason.CONNECTION_ERROR)
        self.assertEqual(import_completed_sab(self.download), 1)
        self.assertTrue(self.destination.is_file())
        self.assertFalse(self.job.exists())
        self.assertIsNone(self.db.execute('SELECT id FROM download_queue').fetchone())

    def test_naming_can_be_disabled(self):
        self.settings.sv = SettingsValues(rename_downloaded_files=False)
        original = self.source.read_bytes()
        self.assertEqual(import_completed_sab(self.download), 1)
        self.assertEqual((self.folder / self.source.name).read_bytes(), original)
        self.assertFalse(self.destination.exists())

    def test_cbr_is_removed_only_after_successful_conversion_and_import(self):
        self.source.unlink()
        self.source = self.source.with_suffix('.CBR')
        with TemporaryDirectory() as temp:
            fixture = Path(temp)
            (fixture / 'chapter').mkdir()
            (fixture / 'chapter' / '001.jpg').write_bytes(b'synthetic page')
            (fixture / 'ComicInfo.xml').write_bytes(b'<ComicInfo/>')
            cwd = getcwd()
            try:
                chdir(fixture)
                result = run_rar(['a', '-cfg-', str(self.source), 'chapter', 'ComicInfo.xml'])
            finally:
                chdir(cwd)
            self.assertEqual(result.returncode, 0, result.stdout)
        original = self.source.read_bytes()
        destination = self.destination
        destination.write_bytes(b'existing comic')
        with self.assertRaisesRegex(CompletedImportBlocked, 'already exists'):
            import_completed_sab(self.download)
        self.assertEqual(destination.read_bytes(), b'existing comic')
        self.assertEqual(self.source.read_bytes(), original)
        self.assert_pending()
        destination.unlink()

        self.assertEqual(import_completed_sab(self.download), 1)
        with ZipFile(destination) as comic:
            self.assertEqual(comic.namelist(), ['ComicInfo.xml', 'chapter/001.jpg'])
            self.assertEqual(comic.read('chapter/001.jpg'), b'synthetic page')
            self.assertEqual(comic.read('ComicInfo.xml'), b'<ComicInfo/>')
        self.assertFalse(self.job.exists())
        self.assertEqual(list(self.folder.iterdir()), [destination])
        self.assertEqual(tuple(self.db.execute('SELECT filepath, issue_id FROM files JOIN issues_files ON id=file_id').fetchone()), (str(destination), 1))
        self.assertIsNone(self.db.execute('SELECT id FROM download_queue').fetchone())
        self.client.delete_download.assert_not_called()
        self.client.archive_completed_history.assert_called_once_with('SABnzbd_nzo_test')

    def test_invalid_cbr_stays_pending(self):
        self.source.unlink()
        cbr = self.source.with_suffix('.cbr')
        cbr.write_bytes(b'Rar!\x1a\x07not a valid RAR')
        with self.assertRaisesRegex(CompletedImportBlocked, 'not a readable RAR'):
            import_completed_sab(self.download)
        self.assert_pending()
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertEqual(cbr.read_bytes(), b'Rar!\x1a\x07not a valid RAR')

    def corrupt_archive(self, rar=False):
        page = b'synthetic page contents unique to this test'
        if rar:
            self.source.unlink()
            self.source = self.source.with_suffix('.cbr')
            cwd = getcwd()
            try:
                chdir(self.folder)
                Path('001.jpg').write_bytes(page)
                result = run_rar(['a', '-cfg-', '-m0', str(self.source), '001.jpg'])
                self.assertEqual(result.returncode, 0, result.stdout)
            finally:
                (self.folder / '001.jpg').unlink()
                chdir(cwd)
        else:
            with ZipFile(self.source, 'w') as archive:
                archive.writestr('001.jpg', page)
        data = self.source.read_bytes()
        self.assertIn(page, data)
        self.source.write_bytes(data.replace(page, b'!' + page[1:], 1))

    def test_corrupt_rar_is_blocked_then_cleaned_and_exact_issue_is_researched(self):
        self.corrupt_archive(rar=True)
        retained = self.job / 'other.txt'
        retained.write_bytes(b'not the corrupt file')
        handler = object.__new__(DownloadHandler)
        handler.queue = [self.download]

        def archive(job_id):
            self.assertFalse(self.db.connection.in_transaction)
            self.assertFalse(self.source.exists())
            self.assertTrue(blocklist_contains('newznab:fixture'))

        def search(task):
            self.assertEqual((task.action, task.volume_id, task.issue_id), ('auto_search_issue', 1, 1))
            self.assertEqual(handler.queue, [])
            self.client.archive_completed_history.assert_called_once_with('SABnzbd_nzo_test')

        self.client.archive_completed_history.side_effect = archive
        with patch('backend.features.tasks.TaskHandler') as tasks, patch('backend.features.download_queue.WebSocket'):
            tasks.return_value.add.side_effect = search
            handler.import_completed(self.download.id)
            tasks.return_value.add.assert_called_once()
        self.assertEqual(retained.read_bytes(), b'not the corrupt file')
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertIsNone(self.db.execute('SELECT 1 FROM download_queue').fetchone())
        self.assertIsNone(self.db.execute('SELECT 1 FROM issues_files').fetchone())
        entry, = get_blocklist()
        self.assertEqual((entry.issue_id, entry.reason), (1, BlocklistReason.CORRUPT_ARCHIVE))
        self.assertEqual(tuple(self.db.execute('SELECT issue_id, success, failure_message FROM download_history').fetchone()),
                         (1, False, 'The CBR failed its checksum verification.'))
        self.client.delete_download.assert_not_called()

    def test_legacy_sab_failure_requeues_volume_without_duplicating_history(self):
        self.download._issue_id = None
        self.download.state = DownloadState.FAILED_STATE
        self.download.failure_message = 'Previously recorded SABnzbd failure'
        self.db.execute('UPDATE download_queue SET failure_message=? WHERE id=1', (self.download.failure_message,))
        self.db.execute('''INSERT INTO download_history (file_title, downloaded_at, success, failure_message, volume_id)
                           VALUES ('Fixture pack', 1, 0, ?, 1)''', (self.download.failure_message,))
        self.db.connection.commit()
        handler = object.__new__(DownloadHandler)
        handler.queue = [self.download]
        original = self.source.read_bytes()
        with patch('backend.features.tasks.TaskHandler') as tasks, patch('backend.features.download_queue.WebSocket'):
            handler._DownloadHandler__poll_sab_job(self.download)
            tasks.return_value.add.assert_called_once()
            task, = tasks.return_value.add.call_args.args
            self.assertEqual((task.action, task.volume_id), ('auto_search', 1))
        self.client.get_download.assert_not_called()
        self.client.archive_completed_history.assert_called_once_with('SABnzbd_nzo_test')
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(handler.queue, [])
        self.assertIsNone(self.db.execute('SELECT 1 FROM download_queue').fetchone())
        self.assertEqual(self.db.execute('SELECT count(*) FROM download_history').fetchone()[0], 1)
        entry, = get_blocklist()
        self.assertEqual((entry.issue_id, entry.reason), (None, BlocklistReason.DOWNLOAD_FAILED))

    def test_sab_failure_rolls_back_without_search_when_history_cannot_be_written(self):
        self.download.state = DownloadState.FAILED_STATE
        handler = object.__new__(DownloadHandler)
        handler.queue = [self.download]
        with (patch('backend.features.tasks.TaskHandler') as tasks,
              patch('backend.features.download_queue.PostProcessingContext.add_to_history', side_effect=OSError),
              self.assertRaises(OSError)):
            handler._DownloadHandler__poll_sab_job(self.download)
        tasks.assert_not_called()
        self.assertEqual(handler.queue, [self.download])
        self.assert_pending()
        self.assertFalse(blocklist_contains('newznab:fixture'))
        self.client.archive_completed_history.assert_not_called()

    def test_corrupt_zip_does_not_delete_or_search_if_recording_the_failure_rolls_back(self):
        self.corrupt_archive()
        original = self.source.read_bytes()
        handler = object.__new__(DownloadHandler)
        handler.queue = [self.download]
        with (patch('backend.features.tasks.TaskHandler') as tasks,
              patch('backend.features.download_queue.PostProcessingContext.add_to_history', side_effect=OSError),
              self.assertRaises(OSError)):
            handler.import_completed(self.download.id)
        tasks.assert_not_called()
        self.assert_pending()
        self.assertEqual(self.source.read_bytes(), original)
        self.assertFalse(blocklist_contains('newznab:fixture'))

    def test_automatic_import_poll_rejects_corrupt_zip_and_queues_only_one_search(self):
        self.corrupt_archive()
        handler = object.__new__(DownloadHandler)
        handler.queue = [self.download]
        self.client.get_download.return_value.update(size=123, progress=100.0, speed=0)
        with patch('backend.features.tasks.TaskHandler') as tasks, patch('backend.features.download_queue.WebSocket'):
            getattr(handler, '_DownloadHandler__poll_sab_job')(self.download)
            task, = tasks.return_value.add.call_args.args
            self.assertEqual((task.action, task.volume_id, task.issue_id), ('auto_search_issue', 1, 1))
            tasks.return_value.add.assert_called_once()
        self.assertFalse(self.job.exists())
        self.assertEqual(handler.queue, [])
        self.assertIsNone(self.db.execute('SELECT 1 FROM download_queue').fetchone())
        self.assertTrue(blocklist_contains('newznab:fixture'))
        self.client.archive_completed_history.assert_called_once_with('SABnzbd_nzo_test')

    def test_unreadable_but_unconfirmed_archive_stays_held_in_download_queue(self):
        self.source.write_bytes(b'unknown format')
        handler = object.__new__(DownloadHandler)
        handler.queue = [self.download]
        with (patch('backend.features.tasks.TaskHandler') as tasks, patch('backend.features.download_queue.WebSocket'),
              self.assertRaisesRegex(CompletedImportBlocked, 'not a readable comic ZIP')):
            handler.import_completed(self.download.id)
        tasks.assert_not_called()
        self.assert_pending()
        self.assertTrue(self.source.is_file())
        self.assertFalse(blocklist_contains('newznab:fixture'))

    def test_import_never_consumes_a_different_tracked_job(self):
        self.db.execute("UPDATE download_queue SET external_job_id='SABnzbd_nzo_other' WHERE id=1")
        self.db.connection.commit()
        with self.assertRaisesRegex(CompletedImportBlocked, 'tracked queue entry changed'):
            import_completed_sab(self.download)
        self.assert_pending()
        self.assertFalse(list(self.folder.iterdir()))
        self.assertIsNone(self.db.execute('SELECT 1 FROM issues_files').fetchone())
        self.assertEqual(self.db.execute('SELECT external_job_id FROM download_queue').fetchone()[0],
                         'SABnzbd_nzo_other')

    def test_rar_parts_do_not_relax_other_safety_checks(self):
        part = self.job / 'packed.part01.rar'
        part.write_bytes(b'packed data')
        for other_name in ('another.rar', 'another.cbr', 'another.cbz', 'packed.partx.rar'):
            with self.subTest(other_name=other_name):
                other = self.job / other_name
                other.touch()
                with self.assertRaisesRegex(CompletedImportBlocked, 'Multiple comic archives'):
                    import_completed_sab(self.download)
                other.unlink()
        disguised_link = self.job / 'packed.part02.rar'
        disguised_link.symlink_to(part)
        with self.assertRaisesRegex(CompletedImportBlocked, 'nested folders or links'):
            import_completed_sab(self.download)
        disguised_link.unlink()
        self.source.write_bytes(b'not an archive')
        with self.assertRaisesRegex(CompletedImportBlocked, 'not a readable comic ZIP'):
            import_completed_sab(self.download)
        self.source.unlink()
        with self.assertRaisesRegex(CompletedImportBlocked, 'No comic archives'):
            import_completed_sab(self.download)
        self.assert_pending()
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_never_overwrites_destination(self):
        destination = self.destination
        destination.write_bytes(b'existing comic')
        with self.assertRaisesRegex(CompletedImportBlocked, 'already exists'):
            import_completed_sab(self.download)
        self.assertEqual(destination.read_bytes(), b'existing comic')
        self.assert_pending()

    def test_never_adds_a_second_library_file_to_an_existing_issue(self):
        self.db.execute("INSERT INTO files (id, filepath, size) VALUES (5, 'already-linked.cbz', 1)")
        self.db.execute('INSERT INTO issues_files (file_id, issue_id) VALUES (5, 1)')
        self.db.connection.commit()
        with self.assertRaisesRegex(CompletedImportBlocked, 'already has a library file'):
            import_completed_sab(self.download)
        self.assert_pending()
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_ambiguous_mismatched_and_unsafe_outputs_stay_pending(self):
        other = self.job / 'Beta #1.cbz'
        with ZipFile(other, 'w') as archive:
            archive.writestr('001.png', b'different page')
        self.assertEqual(other.stat().st_size, self.source.stat().st_size)
        with self.assertRaisesRegex(CompletedImportBlocked, 'Multiple comic archives'):
            import_completed_sab(self.download)
        self.client.get_download.return_value['completed_path'] = '/sab/complete/job/Beta #1.cbz'
        with self.assertRaisesRegex(CompletedImportBlocked, 'unambiguously match'):
            import_completed_sab(self.download)
        for location in ('/sab/complete/../secret', '/sab/complete-other/job'):
            self.client.get_download.return_value['completed_path'] = location
            with self.assertRaises(CompletedImportBlocked):
                import_completed_sab(self.download)
        self.assert_pending()
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_automatic_poll_imports_identical_numbered_duplicate_once(self):
        original = self.source.read_bytes()
        duplicate = self.source.with_suffix('.1.cbz')
        duplicate.write_bytes(original)
        handler = object.__new__(DownloadHandler)
        handler.queue = [self.download]
        self.download.state = DownloadState.DOWNLOADING_STATE
        self.client.get_download.return_value.update(size=123, progress=100.0, speed=0)
        with patch('backend.features.download_queue.WebSocket'):
            getattr(handler, '_DownloadHandler__poll_sab_job')(self.download)
        self.assertEqual(handler.queue, [])
        self.assertEqual(self.destination.read_bytes(), original)
        self.assertEqual(duplicate.read_bytes(), original)
        self.assertEqual(self.db.execute('SELECT count(*) FROM issues_files').fetchone()[0], 1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM download_history').fetchone()[0], 1)

    def test_review_api_stages_distinct_files_and_keeps_originals_on_import_and_skip(self):
        original = self.source.read_bytes()
        other = self.job / 'Beta #2.cbz'
        with ZipFile(other, 'w') as archive:
            archive.writestr('001.png', b'beta')
        other_bytes = other.read_bytes()
        handler = object.__new__(DownloadHandler)
        handler.queue = [self.download]
        current_app.register_blueprint(api, url_prefix='/api')
        path = '/api/activity/queue/1/import/review'
        bundle = '/api/activity/bundle-imports'
        auth = {'api_key': 'review-fixture'}
        with (patch('frontend.api.DownloadHandler', return_value=handler),
              patch('frontend.api.Settings', return_value=Mock(sv=SettingsValues(api_key=auth['api_key']))),
              patch('backend.features.bundle_import.Settings', return_value=self.settings),
              patch('backend.features.download_queue.WebSocket'), current_app.test_client() as client):
            review = client.get(path, query_string=auth).json['result']
            self.assertEqual({file['name'] for file in review['files']}, {self.source.name, other.name})
            self.assertEqual(client.get(bundle, query_string=auth).json['result'], [])
            self.assertEqual(client.post(path, json={'action': 'stage', 'token': review['token']}).status_code, 401)
            other.touch()
            self.assertEqual(client.post(path, query_string=auth, json={
                'action': 'stage', 'token': review['token']}).status_code, 409)
            self.assert_pending()
            self.client.archive_completed_history.assert_not_called()
            review = client.get(path, query_string=auth).json['result']
            staged = client.post(path, query_string=auth, json={'action': 'stage', 'token': review['token']})
            self.assertEqual(staged.status_code, 200, staged.json)
            self.assertEqual(handler.queue, [])
            self.assertIsNone(self.db.execute('SELECT id FROM download_queue').fetchone())
            files = {file['name']: file for file in client.get(bundle, query_string=auth).json['result']}
            self.assertEqual({file['group'] for file in files.values()}, {staged.json['result']['group']})
            self.assertTrue(all(file['completed_review'] and not file['can_import'] for file in files.values()))
            first, second = files[self.source.name], files[other.name]
            for file in (first, second):
                response = client.post(f'{bundle}/{file["id"]}', query_string=auth, json={
                    'action': 'match', 'token': file['token'], 'volume_id': 1, 'issue_id': 1})
                self.assertEqual(response.status_code, 200, response.json)
            files = {file['id']: file for file in client.get(bundle, query_string=auth).json['result']}
            first = files[first['id']]
            self.assertFalse(list(self.folder.iterdir()))
            response = client.post(f'{bundle}/{first["id"]}', query_string=auth, json={
                'action': 'import', 'token': first['token']})
            self.assertEqual(response.status_code, 200, response.json)
            second, = client.get(bundle, query_string=auth).json['result']
            self.assertFalse(second['can_import'])
            response = client.post(f'{bundle}/{second["id"]}', query_string=auth, json={
                'action': 'import', 'token': second['token']})
            self.assertNotEqual(response.status_code, 200)
            response = client.post(f'{bundle}/{second["id"]}', query_string=auth, json={
                'action': 'discard', 'token': second['token']})
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(client.get(bundle, query_string=auth).json['result'], [])
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(other.read_bytes(), other_bytes)
        self.assertEqual(self.destination.read_bytes(), original)
        self.client.delete_download.assert_not_called()
        self.client.archive_completed_history.assert_called_once_with('SABnzbd_nzo_test')

    def test_invalid_archive_and_database_failure_leave_no_library_file(self):
        valid = self.source.read_bytes()
        self.source.write_bytes(b'not an archive')
        with self.assertRaisesRegex(CompletedImportBlocked, 'not a readable comic ZIP'):
            import_completed_sab(self.download)
        self.source.write_bytes(valid)
        with patch('backend.features.completed_usenet.PostProcessingContext.add_to_history', side_effect=OSError):
            with self.assertRaises(CompletedImportBlocked):
                import_completed_sab(self.download)
        self.assert_pending()
        self.assertEqual(self.source.read_bytes(), valid)
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertIsNone(self.db.execute('SELECT id FROM files').fetchone())
