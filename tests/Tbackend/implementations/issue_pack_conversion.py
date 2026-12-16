from dataclasses import replace
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo

from flask import Flask

from backend.base.files import archive_contains_issues
from backend.base.helpers import CommaList, Singleton
from backend.implementations.conversion import mass_convert
from backend.implementations.converters import ConvertersManager
from backend.implementations.file_matching import scan_files
from backend.internals.db import DB_SCHEMA, DBConnection, close_db, get_db
from backend.internals.settings import Settings, SettingsValues


class IssuePackConversionTest(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.folder = root / 'The Unbeatable Squirrel Girl (2015)'
        self.folder.mkdir()
        database = patch.object(DBConnection, 'default_file', str(root / 'test.db'))
        database.start()
        self.addCleanup(database.stop)
        app = Flask(__name__)
        app.teardown_appcontext(close_db)
        ctx = app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        self.db = get_db()
        self.db.executescript(DB_SCHEMA)
        self.db.execute('INSERT INTO root_folders VALUES (1, ?)', (str(root),))
        self.db.execute('''INSERT INTO volumes
            (id, comicvine_id, title, root_folder, folder, custom_folder, year)
            VALUES (1, 101, 'The Unbeatable Squirrel Girl', 1, ?, 1, 2015)''',
            (str(self.folder),))
        self.db.executemany('''INSERT INTO issues
            (id, volume_id, comicvine_id, issue_number, calculated_issue_number, date)
            VALUES (?, 1, ?, ?, ?, '2015-01-01')''',
            [(n, 200 + n, str(n), n) for n in range(1, 9)])
        settings = SettingsValues(
            convert=True, extract_issue_ranges=True, format_preference=CommaList('cbz')
        )
        settings_mock = patch.dict(Singleton._instances, {
            'backend.internals.settings.Settings': Settings.__new__(Settings)
        })
        settings_mock.start()
        self.addCleanup(settings_mock.stop)
        self.settings = settings
        getter = patch.object(Settings, 'get_settings', side_effect=lambda: self.settings)
        getter.start()
        self.addCleanup(getter.stop)

    def issue_bytes(self, number, label='packed'):
        content = BytesIO()
        with ZipFile(content, 'w') as comic:
            # Use fixed ZIP timestamps so identical payloads compare byte-for-byte.
            comic.writestr(ZipInfo('001.jpg'), f'{label} issue {number}')
            comic.writestr(ZipInfo('assets.cbz/'), b'')  # A directory, not a nested issue
        return content.getvalue()

    def make_pack(self, extension):
        self.pack = self.folder / f'The Unbeatable Squirrel Girl 001 - 008 (2015).{extension}'
        with ZipFile(self.pack, 'w') as pack:
            for n in range(1, 9):
                pack.writestr(f'GetComics.INFO/The Unbeatable Squirrel Girl {n:03} (2015) GetComics.INFO.cbz',
                              self.issue_bytes(n))
        scan_files(1)
        self.assertEqual(self.bindings(), [(i, str(self.pack)) for i in range(1, 9)])

    def bindings(self):
        return [tuple(r) for r in self.db.execute('''
            SELECT issue_id, filepath FROM issues_files JOIN files ON id = file_id
            ORDER BY issue_id, filepath''')]

    def test_existing_cbz_pack_splits_into_eight_distinct_issue_files(self):
        self.make_pack('cbz')
        # Reuse an incoming member basename to test the move collision, not
        # just the subsequent normalization of the library filenames.
        existing = self.folder / 'The Unbeatable Squirrel Girl 001 (2015) GetComics.INFO.cbz'
        existing.write_bytes(self.issue_bytes(1, 'existing'))
        scan_files(1)

        paths = mass_convert(1, filepath_filter=[str(self.pack)], process_individual_files=False)
        self.assertEqual(len(set(paths)), 8)
        self.assertFalse(self.pack.exists())
        self.assertEqual(existing.read_bytes(), self.issue_bytes(1, 'existing'))
        self.assertIn((1, str(existing)), self.bindings())
        imported = [(n, p) for n, p in self.bindings() if p != str(existing)]
        self.assertEqual([n for n, _ in imported], list(range(1, 9)))
        self.assertEqual(set(paths), {p for _, p in imported})
        for n, p in imported:
            self.assertEqual(Path(p).read_bytes(), self.issue_bytes(n))
            self.assertFalse(archive_contains_issues(p))

    def test_zip_pack_extracts_before_cbz_preference_when_enabled(self):
        self.make_pack('zip')
        proposal = ConvertersManager.select_converter(str(self.pack))
        assert proposal is not None
        self.assertEqual(proposal.target_format, 'folder')

    def test_extraction_is_still_optional(self):
        self.make_pack('zip')
        self.settings = replace(self.settings, extract_issue_ranges=False)
        proposal = ConvertersManager.select_converter(str(self.pack))
        assert proposal is not None
        self.assertEqual(proposal.target_format, 'cbz')
