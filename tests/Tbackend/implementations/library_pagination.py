from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from backend.base.helpers import Singleton
from backend.internals.db import DBConnection, commit, get_db, setup_db
from backend.internals.server import Server
from backend.internals.settings import Settings


class LibraryPaginationTest(TestCase):
    def test_filters_precede_paging_and_ids_share_scope(self):
        route = '/api/library/volumes/query'
        with TemporaryDirectory() as temp, patch.object(Singleton, '_instances', {}), \
                patch.object(DBConnection, 'default_file', str(Path(temp) / 'test.db')):
            app = Server().app
            with app.app_context():
                setup_db()
                auth = {'X-Api-Key': Settings().sv.api_key}
                db = get_db()
                db.execute('INSERT INTO root_folders VALUES (1, ?)', (temp,))
                db.executemany('''INSERT INTO volumes (id, comicvine_id, title, monitored, publisher, root_folder)
                    VALUES (?, ?, ?, ?, ?, 1)''',
                    [(i, 1000 + i, 'Alpha' if i < 60 else 'Žebra', i % 2, 'Example') for i in range(1, 171)])
                commit()
            client = app.test_client()
            self.assertEqual(client.post(route, json={}).status_code, 401)

            def page(payload, params=None):
                response = client.post(route, json=payload, headers=auth, query_string=params)
                self.assertEqual(response.status_code, 200)
                return response.json['result']

            rules = [{'field': 'title', 'operator': 'starts', 'value': 'ŽE'},
                     {'field': 'publisher', 'operator': 'eq', 'value': 'example'}]
            payload = {'rules': rules, 'query': 'žebra'}
            params = {'filter': 'monitored', 'sort': 'title', 'direction': 'desc'}
            first = page(payload, params)
            second = page({**payload, 'page': 2}, params)
            self.assertEqual((first['total'], first['page_size'], second['page']), (55, 50, 2))
            ids = [item['id'] for result in (first, second) for item in result['items']]
            self.assertEqual(ids, list(range(61, 170, 2)))
            self.assertEqual(page({**payload, 'ids_only': True}, params), {'ids': ids})
            self.assertEqual(page({**payload, 'page': 99}, params), second)
            self.assertEqual(page({'query': 'cv:1169'}, params)['items'][0]['id'], 169)
            self.assertEqual(page({'query': 'cv:' + '9' * 50})['total'], 0)
            for unavailable in (-1, 999):
                for operator in ('eq', 'ne'):
                    self.assertEqual(page({'rules': [{'field': 'root_folder', 'operator': operator,
                                                       'value': unavailable}]})['total'], 0)
            for invalid in ({'page': True}, {'ids_only': 'yes'}, {'rules': [{'field': 'id', 'operator': 'eq', 'value': 0}]}):
                self.assertEqual(client.post(route, json=invalid, headers=auth).status_code, 400)
            self.assertEqual(len(client.get('/api/volumes', headers=auth).json['result']), 170)
