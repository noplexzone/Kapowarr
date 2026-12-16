from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from backend.base.helpers import Singleton
from backend.internals.db import DBConnection, commit, get_db, setup_db
from backend.internals.server import Server
from backend.internals.settings import Settings


class BlocklistSearchTest(TestCase):
    def test_search_before_pagination_and_unblock_exact_entry(self):
        route = '/api/blocklist'
        with TemporaryDirectory() as temp, patch.object(Singleton, '_instances', {}), \
                patch.object(DBConnection, 'default_file', str(Path(temp) / 'test.db')):
            app = Server().app
            with app.app_context():
                setup_db()
                auth = {'api_key': Settings().sv.api_key}
                db = get_db()
                db.execute('INSERT INTO root_folders VALUES (1, ?)', (temp,))
                db.execute("INSERT INTO volumes (id, comicvine_id, title, root_folder) VALUES (1, 101, 'Rare Series', 1)")
                db.executemany('''INSERT INTO blocklist
                    (id, volume_id, web_title, download_link, download_service, reason, added_at)
                    VALUES (?, ?, ?, ?, ?, 4, 1)''', [
                    (1, 1, 'Rare + 100%', 'https://one.invalid/a?x=1&y=2', 'Usenet'),
                    (2, 1, 'Rare + 100%', 'https://two.invalid/a', 'MediaFire'),
                    *((i, None, 'Other', f'https://other.invalid/{i}', None) for i in range(3, 55)),
                ])
                commit()

            client = app.test_client()

            def ids(**params):
                response = client.get(route, query_string={**auth, **params})
                self.assertEqual(response.status_code, 200)
                return [row['id'] for row in response.json['result']]

            self.assertNotIn(1, ids())
            self.assertEqual(ids(search='  rare + 100%  '), [2, 1])
            self.assertEqual(ids(search='rare series'), [2, 1])
            self.assertEqual(ids(search='x=1&y=2'), [1])
            self.assertEqual(ids(search='uSeNet'), [1])
            self.assertEqual(ids(search='%', offset=1), [])
            self.assertEqual(ids(search='not present'), [])
            self.assertEqual(client.get(route, query_string={**auth, 'search': 'x' * 501}).status_code, 400)
            self.assertEqual(client.delete(f'{route}/1', query_string=auth).status_code, 200)
            self.assertEqual(ids(search='Rare + 100%'), [2])
