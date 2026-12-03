import unittest
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from flask import Flask

from backend.features.tasks import UpdateVolumes
from backend.implementations.volumes import refresh_and_scan
from backend.internals.db import (DB_SCHEMA, DBConnection, close_db, get_db,
                                  set_db_location)


class ScopedLibraryRefreshTests(unittest.TestCase):
    def test_task_snapshots_and_deduplicates_ids(self):
        ids = [1, 4, 1]
        task = UpdateVolumes(ids)
        ids.append(3)
        with patch('backend.features.tasks.WebSocket'), patch(
            'backend.features.tasks.refresh_and_scan'
        ) as refresh:
            task.run()
        refresh.assert_called_once_with(
            update_websocket=True, allow_skipping=False, volume_ids=(1, 4)
        )

    def test_empty_scope_never_opens_the_db(self):
        with patch('backend.implementations.volumes.get_db') as db:
            refresh_and_scan(volume_ids=())
        db.assert_not_called()

    def test_scoped_batch_ignores_other_and_deleted_volumes(self):
        with TemporaryDirectory() as folder, patch.object(
            DBConnection, 'default_file', ''
        ):
            set_db_location(folder)
            app = Flask(__name__)
            app.teardown_appcontext(close_db)
            with app.app_context():
                db = get_db()
                db.executescript(DB_SCHEMA)
                db.execute('INSERT INTO root_folders VALUES (1, ?)', (folder,))
                db.executemany(
                    'INSERT INTO volumes (id, comicvine_id, title, root_folder) '
                    'VALUES (?, ?, ?, 1)',
                    [(1, 101, 'Selected'), (2, 102, 'Out of scope')]
                )
                with patch('backend.implementations.volumes.ComicVine') as cv, patch(
                    'backend.implementations.volumes.PortablePool'
                ) as pool, patch('backend.implementations.volumes.FilesDB') as files:
                    cv.return_value.fetch_volumes = AsyncMock(return_value=[])
                    cv.return_value.fetch_issues = AsyncMock(return_value=[])
                    refresh_and_scan(volume_ids=(1, 99), allow_skipping=False)
                    cv.return_value.fetch_volumes.assert_awaited_once_with((101,))
                    scans = pool.return_value.__enter__.return_value.starmap
                    self.assertEqual(scans.call_args.args[1], [(1, [], False, False)])
                    files.delete_unmatched_files.assert_not_called()
