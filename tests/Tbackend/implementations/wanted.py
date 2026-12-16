from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from backend.base.helpers import Singleton
from backend.internals.db import DBConnection, commit, get_db, setup_db
from backend.internals.server import Server
from backend.internals.settings import Settings


class WantedTest(TestCase):
    def test_library_wanted_uses_monitored_progress_without_changing_the_missing_page(self):
        route = '/api/wanted/missing'
        with TemporaryDirectory() as temp, patch.object(Singleton, '_instances', {}), \
                patch.object(DBConnection, 'default_file', str(Path(temp) / 'test.db')):
            app = Server().app
            with app.app_context():
                setup_db()
                auth = {'api_key': Settings().sv.api_key}
                db = get_db()
                db.execute('INSERT INTO root_folders VALUES (1, ?)', (temp,))
                db.executemany('INSERT INTO volumes (id, comicvine_id, title, root_folder, monitored) VALUES (?, ?, ?, 1, ?)',
                               [(1, 101, 'Alpha', True), (2, 102, 'Beta', False), (3, 103, 'Gamma', True),
                                (4, 104, 'Undated Annual', True), (5, 105, 'Complete', True),
                                (6, 106, 'No Catalog Issues', True),
                                (7, 107, 'Holiday Magazine', True), (8, 108, 'No Monitored Issues', True)])
                rows = [(i, 1, i + 1000, str(i), i, '2020-01-01', True) for i in range(1, 51)]
                for i, volume, date, monitored in [
                    (51, 1, datetime.now(timezone.utc).date().isoformat(), True),
                    (52, 2, '2020-01-01', True), (53, 3, '2020-01-01', False),
                    (54, 3, '9999-01-01', True), (55, 3, None, True),
                    (56, 3, '2020-02-30', True), (57, 3, '2020-01-01', True),
                    (58, 4, None, True), (59, 5, '2020-01-01', True),
                    (60, 7, '2011-01-01', True), (61, 7, '2011-01-01', False),
                    (62, 8, '2011-01-01', False)
                ]:
                    rows.append((i, volume, i + 1000, str(i), i, date, monitored))
                db.executemany('INSERT INTO issues (id, volume_id, comicvine_id, issue_number, calculated_issue_number, date, monitored) VALUES (?, ?, ?, ?, ?, ?, ?)', rows)
                db.execute("INSERT INTO files VALUES (1, '/fixture.cbz', 1)")
                db.execute('INSERT INTO issues_files (file_id, issue_id) VALUES (1, 57), (1, 59), (1, 60)')
                commit()

            client = app.test_client()
            self.assertEqual(client.get(route).status_code, 401)
            self.assertEqual(client.get(route, query_string={**auth, 'offset': -1}).status_code, 400)
            first = client.get(route, query_string=auth).json['result']
            self.assertEqual([row['id'] for row in first['issues']], [51, *range(1, 50)])
            self.assertTrue(first['has_more'])
            last = client.get(route, query_string={**auth, 'offset': 1}).json['result']
            self.assertEqual([(row['id'], row['volume_id']) for row in last['issues']], [(50, 1)])
            self.assertFalse(last['has_more'])
            recent = client.get(route, query_string={**auth, 'recent': 'true'}).json['result']
            self.assertEqual([row['id'] for row in recent['issues']], [51])
            self.assertFalse(recent['has_more'])
            self.assertEqual((first['total'], last['total'], recent['total']), (51, 51, 1))
            for query, expected, total in (
                ({'search': ' aLpHa #50 '}, [50], 1),
                ({'search': '#50', 'recent': 'true'}, [], 0),
                ({'search': 'alpha', 'offset': 2}, [], 51),
                ({'search': '%'}, [], 0),
                ({'search': 'Complete'}, [], 0),
            ):
                result = client.get(route, query_string={**auth, **query}).json['result']
                self.assertEqual(([row['id'] for row in result['issues']], result['total']), (expected, total))
                self.assertFalse(result['has_more'])
            self.assertEqual(client.get(route, query_string={**auth, 'search': 'x' * 301}).status_code, 400)
            self.assertEqual(client.get(route, query_string={**auth, 'recent': 'yes'}).status_code, 400)
            library = client.get('/api/volumes', query_string={**auth, 'filter': 'wanted'}).json['result']
            self.assertEqual([(row['id'], row['missing_issues']) for row in library],
                             [(1, 51), (2, 1), (3, 4), (4, 1)])
            all_volumes = client.get('/api/volumes', query_string=auth).json['result']
            gamma = next(row for row in all_volumes if row['id'] == 3)
            self.assertEqual((gamma['missing_issues'], gamma['issue_count_monitored'], gamma['issues_downloaded_monitored']), (4, 4, 1))
            holiday = next(row for row in all_volumes if row['id'] == 7)
            self.assertEqual((holiday['missing_issues'], holiday['issue_count_monitored'], holiday['issues_downloaded_monitored']), (1, 1, 1))
            wanted_sort = client.get('/api/volumes', query_string={**auth, 'sort': 'wanted'}).json['result']
            self.assertEqual([row['id'] for row in wanted_sort[:4]], [1, 2, 3, 4])

            with app.app_context():
                get_db().execute('INSERT INTO issues_files (file_id, issue_id) VALUES (1, 51)')
                commit()
            updated = client.get(route, query_string=auth).json['result']
            self.assertEqual(len(updated['issues']), 50)
            self.assertFalse(updated['has_more'])
