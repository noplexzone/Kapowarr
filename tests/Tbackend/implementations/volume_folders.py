from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

from flask import Flask

from backend.base.custom_exceptions import InvalidKeyValue
from backend.base.definitions import SpecialVersion
from backend.implementations.volumes import Library, Volume
from backend.internals.db import DB_SCHEMA, DBConnection, close_db, get_db, setup_db_adapters_and_converters
from backend.internals.settings import SettingsValues
from frontend.api import api


class VolumeFolderTests(TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.root = Path(temp) / 'library'
        self.root.mkdir()
        self.enterContext(patch.object(DBConnection, 'default_file', str(Path(temp) / 'test.db')))
        app = Flask(__name__)
        app.register_blueprint(api, url_prefix='/api')
        app.teardown_appcontext(close_db)
        self.enterContext(app.app_context())
        self.http = app.test_client()
        setup_db_adapters_and_converters()
        self.db = get_db()
        self.db.executescript(DB_SCHEMA)
        self.db.execute('INSERT INTO root_folders VALUES (1, ?)', (str(self.root),))
        self.db.connection.commit()
        self.settings = Mock(sv=SettingsValues(api_key='fixture', volume_folder_naming='{series_name} ({year})',
                                               create_empty_volume_folders=False))
        self.settings.get_settings.side_effect = lambda: self.settings.sv
        for module in ('backend.implementations.naming', 'backend.implementations.volumes', 'frontend.api'):
            self.enterContext(patch(f'{module}.Settings', return_value=self.settings))
        self.metadata = self.enterContext(patch('backend.implementations.volumes.ComicVine'))
        folders = MagicMock()
        self.folders = self.enterContext(patch('backend.implementations.volumes.RootFolders', return_value=folders)).return_value
        self.folders.get_one.return_value = Mock(id=1, folder=str(self.root))
        self.folders.__getitem__.side_effect = lambda _: str(self.root)
        self.enterContext(patch('backend.implementations.volumes.mass_process_files'))

    def metadata_for(self, cv_id, number):
        async def fetch(_):
            return dict(comicvine_id=cv_id, title='Example', year=2011, volume_number=number,
                        aliases=[], publisher=None, description='', site_url='', cover=b'', issues=[])
        self.metadata.return_value.fetch_volume = fetch

    def add(self, cv_id, number, custom=None):
        self.metadata_for(cv_id, number)
        return Library.add(cv_id, 1, False, volume_folder=custom, special_version=SpecialVersion.NORMAL)

    def test_default_then_volume_number_then_catalog_id_even_without_disk_folders(self):
        first, second, third = self.add(99, 1), self.add(100, 4), self.add(101, 4)
        self.assertEqual([Path(Volume(i).get_data().folder).name for i in (first, second, third)],
                         ['Example (2011)', 'Example V4 (2011)', 'Example V4 [CV 101] (2011)'])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_does_not_adopt_an_existing_unclaimed_default_folder(self):
        folder = self.root / 'Example (2011)'
        folder.mkdir()
        (folder / 'Keep.cbz').write_bytes(b'original')
        volume = Volume(self.add(99, 2))
        self.assertEqual(volume.get_data().folder, str(self.root / 'Example V2 (2011)'))
        self.assertEqual((folder / 'Keep.cbz').read_bytes(), b'original')
        # The explicit library-import path can still adopt an unassigned folder.
        explicit = Volume(self.add(100, 1, 'Example (2011)'))
        self.assertEqual(explicit.get_data().folder, str(folder))

    def test_explicit_conflict_or_alias_rolls_back_the_entire_add(self):
        original = self.add(99, 1)
        folder = Path(Volume(original).get_data().folder)
        folder.mkdir()
        (self.root / 'alias').symlink_to(folder, target_is_directory=True)
        for path in ('example (2011)', 'alias', 'Example (2011)/Nested', '../outside', '.'):
            with self.subTest(path=path), self.assertRaises(InvalidKeyValue):
                self.add(100, 2, path)
            self.assertEqual(self.db.execute('SELECT comicvine_id FROM volumes').fetchall()[0][0], 99)
            self.assertEqual(self.db.execute('SELECT count(*) FROM volumes').fetchone()[0], 1)
            self.assertEqual(self.db.execute('SELECT count(*) FROM volumes_covers').fetchone()[0], 1)

    def test_exhausted_candidates_refuse_to_add_and_leave_originals(self):
        for name in ('Example (2011)', 'Example V4 (2011)', 'Example V4 [CV 101] (2011)'):
            (self.root / name).mkdir()
        with self.assertRaises(InvalidKeyValue):
            self.add(101, 4)
        self.assertEqual(self.db.execute('SELECT count(*) FROM volumes').fetchone()[0], 0)
        self.assertEqual(len(list(self.root.iterdir())), 3)

    def test_folder_edit_cannot_move_onto_another_claim(self):
        first, second = self.add(99, 1), self.add(100, 4)
        before = Volume(second).get_data().folder
        with self.assertRaises(InvalidKeyValue):
            Volume(second).change_volume_folder(Volume(first).get_data().folder)
        self.assertEqual(Volume(second).get_data().folder, before)

    def test_add_api_allocates_default_and_rejects_a_claimed_custom_folder(self):
        self.add(99, 1)
        self.metadata_for(100, 4)
        url = '/api/volumes?api_key=fixture'
        request = dict(comicvine_id=100, root_folder_id=1, auto_search=False)
        blocked = self.http.post(url, json={**request, 'volume_folder': 'Example (2011)'})
        self.assertEqual(blocked.status_code, 400, blocked.json)
        self.assertEqual(blocked.json['result']['key'], 'volume_folder')
        added = self.http.post(url, json=request)
        self.assertEqual(added.status_code, 201, added.json)
        self.assertEqual(added.json['result']['volume_folder'], 'Example V4 (2011)')
