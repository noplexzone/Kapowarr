from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from zipfile import ZipFile

from flask import Flask

from backend.base.definitions import DownloadService, DownloadState
from backend.features.completed_usenet import CompletedImportBlocked, import_completed_sab
from backend.implementations.download_clients.SABnzbd import SABnzbdDownload
from backend.internals.db import DB_SCHEMA, DBConnection, close_db, get_db


class CompletedUsenetTests(TestCase):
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

    def test_copy_links_exact_issue_and_preserves_source(self):
        original = self.source.read_bytes()
        self.assertEqual(import_completed_sab(self.download), 1)
        destination = self.folder / self.source.name
        self.assertEqual(destination.read_bytes(), original)
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(tuple(self.db.execute('SELECT filepath, issue_id FROM files JOIN issues_files ON id=file_id').fetchone()), (str(destination), 1))
        self.assertEqual(tuple(self.db.execute('SELECT issue_id, success FROM download_history').fetchone()), (1, True))
        self.assertIsNone(self.db.execute('SELECT id FROM download_queue').fetchone())
        self.client.get_download.assert_called_once_with('SABnzbd_nzo_test')
        self.client.delete_download.assert_not_called()

    def test_import_leaves_numbered_rar_parts_untouched(self):
        original = self.source.read_bytes()
        parts = [self.job / name for name in ('packed.part01.rar', 'packed.PART02.RAR')]
        for part in parts:
            part.write_bytes(b'packed data')

        self.assertEqual(import_completed_sab(self.download), 1)
        self.assertEqual((self.folder / self.source.name).read_bytes(), original)
        self.assertEqual(self.source.read_bytes(), original)
        for part in parts:
            self.assertEqual(part.read_bytes(), b'packed data')
        self.client.delete_download.assert_not_called()

    def test_import_never_consumes_a_different_tracked_job(self):
        self.db.execute("UPDATE download_queue SET external_job_id='SABnzbd_nzo_other' WHERE id=1")
        self.db.connection.commit()
        with self.assertRaisesRegex(CompletedImportBlocked, 'tracked queue entry changed'):
            import_completed_sab(self.download)
        self.assert_pending()
        self.assertFalse((self.folder / self.source.name).exists())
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
                with self.assertRaisesRegex(CompletedImportBlocked, 'exactly one comic archive'):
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
        with self.assertRaisesRegex(CompletedImportBlocked, 'exactly one comic archive'):
            import_completed_sab(self.download)
        self.assert_pending()
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_never_overwrites_destination(self):
        destination = self.folder / self.source.name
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
        other.write_bytes(self.source.read_bytes())
        with self.assertRaisesRegex(CompletedImportBlocked, 'exactly one comic archive'):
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
