from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from backend.base.helpers import Singleton
from backend.internals.db import DBConnection, commit, get_db, setup_db
from backend.internals.server import Server
from backend.internals.settings import Settings


class DownloadHistoryTest(TestCase):
    def test_filters_before_pagination_and_preserves_legacy_entries(self):
        route = '/api/activity/history'
        with TemporaryDirectory() as temp, patch.object(Singleton, '_instances', {}), \
                patch.object(DBConnection, 'default_file', str(Path(temp) / 'test.db')):
            app = Server().app
            with app.app_context():
                setup_db()
                auth = {'api_key': Settings().sv.api_key}
                db = get_db()
                db.execute('INSERT INTO root_folders VALUES (1, ?)', (temp,))
                db.execute("INSERT INTO volumes (id, comicvine_id, title, root_folder) VALUES (1, 101, 'Alpha', 1)")
                db.execute("INSERT INTO issues (id, volume_id, comicvine_id, issue_number, calculated_issue_number) VALUES (1, 1, 201, '1', 1)")
                db.executemany('''INSERT INTO download_history
                    (file_title, downloaded_at, success, failure_message, volume_id, issue_id)
                    VALUES (?, ?, ?, ?, ?, ?)''',
                    [('legacy', 1, None, None, 1, None), ('old failure', 2, False, 'Fixture failure', 1, 1)]
                    + [(f'import {i}', 3, True, None, 1, 1) for i in range(50)]
                    + [('new failure', 4, False, None, None, None)])
                commit()

            client = app.test_client()
            self.assertEqual(client.get(route).status_code, 401)

            def history(**params):
                response = client.get(route, query_string={**auth, **params})
                self.assertEqual(response.status_code, 200, response.json)
                return [row['file_title'] for row in response.json['result']], response.json['has_more']

            first, more = history()
            self.assertTrue(more)
            self.assertEqual(first, ['new failure'] + [f'import {i}' for i in reversed(range(1, 50))])
            self.assertEqual(history(offset=1), (['import 0', 'old failure', 'legacy'], False))
            self.assertEqual(history(outcome='failed'), (['new failure', 'old failure'], False))
            self.assertEqual(history(outcome='failed', issue_id=1), (['old failure'], False))
            self.assertEqual(history(outcome='failed', volume_id=1), (['old failure'], False))
            self.assertEqual(history(outcome='success'), ([f'import {i}' for i in reversed(range(50))], False))
            self.assertEqual(history(outcome='unknown'), (['legacy'], False))
            self.assertEqual(history(outcome='unknown', issue_id=1), ([], False))
            for params in ({'outcome': 'invalid'}, {'offset': -1}, {'offset': 2**63}):
                with self.subTest(params=params):
                    self.assertEqual(client.get(route, query_string={**auth, **params}).status_code, 400)
