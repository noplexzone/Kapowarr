from pathlib import Path
from sqlite3 import connect
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from backend.base.helpers import Singleton
from backend.internals.db import DBConnection, DBConnectionManager, commit, get_db, setup_db
from backend.internals.db_backup_import import create_database_copy, import_db
from backend.internals.server import Server


class PreviewRestoreTest(TestCase):
    def test_restore_swaps_a_real_backup_and_retains_previous_database(self):
        with TemporaryDirectory() as temp, patch.object(Singleton, '_instances', {}), \
                patch.object(DBConnectionManager, 'instances', {}), \
                patch.object(DBConnection, 'default_file', str(Path(temp) / 'Kapowarr.db')):
            try:
                with Server().app.app_context():
                    setup_db()
                    db = get_db()
                    db.execute('CREATE TABLE restore_marker (value TEXT)')
                    db.execute("INSERT INTO restore_marker VALUES ('backup')")
                    commit()
                    backup = create_database_copy(temp)
                    db.execute("UPDATE restore_marker SET value = 'current'")
                    commit()
                    with patch.object(Server, 'restart') as restart:
                        import_db(backup, copy_hosting_settings=True)
                    restart.assert_called_once()
            finally:
                DBConnectionManager.close_connection_of_thread()

            for filename, expected in [('Kapowarr.db', 'backup'), ('Kapowarr_original.db', 'current')]:
                from contextlib import closing
                with closing(connect(Path(temp) / filename)) as db:
                    self.assertEqual(db.execute('SELECT value FROM restore_marker').fetchone(), (expected,))
                    self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(), ('ok',))
                    self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
