from contextlib import closing
from pathlib import Path
from sqlite3 import connect
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from backend.base.helpers import Singleton
from backend.internals.db import DBConnection, commit, get_db, setup_db
from backend.internals.server import Server
from backend.internals.settings import Settings


class LibraryFiltersTest(TestCase):
    def test_presets_are_shared_durable_and_do_not_follow_reused_root_ids(self):
        route = '/api/library/filters'
        with TemporaryDirectory() as temp, patch.object(Singleton, '_instances', {}), \
                patch.object(DBConnection, 'default_file', str(Path(temp) / 'test.db')):
            app = Server().app

            def startup():
                with app.app_context():
                    setup_db()
                    return {'api_key': Settings().sv.api_key}

            auth = startup()
            # Emulate upgrading an existing library before this additive schema.
            with app.app_context():
                db = get_db()
                db.execute('DROP TRIGGER library_filters_root_removed')
                db.execute('DROP TABLE library_filters')
                db.execute("INSERT INTO root_folders VALUES (1, '/original/')")
                db.execute("INSERT INTO volumes (id, comicvine_id, title, root_folder) VALUES (1, 101, 'Alpha', 1)")
                commit()
            self.assertEqual(startup(), auth)
            client = app.test_client()
            self.assertEqual(client.get(route).status_code, 401)
            self.assertEqual(client.get(route, query_string=auth).json['result'], [])
            preset = {'name': '  Missing Alpha  ', 'builtin': 'monitored', 'criteria': {
                'publisher': '  Example  ', 'year': 2020, 'root': 1, 'missing': True}}
            response = client.post(route, json=preset, query_string=auth)
            self.assertEqual(response.status_code, 201, response.json)
            saved = response.json['result']
            self.assertEqual(saved, {'id': saved['id'], 'name': 'Missing Alpha', 'builtin': 'monitored',
                                     'criteria': {'publisher': 'Example', 'year': 2020, 'root': 1, 'missing': True}})
            path = f"{route}/{saved['id']}"
            self.assertEqual(app.test_client().get(route, query_string=auth).json['result'], [saved])
            cases = [([], 'criteria'), ({**preset, 'name': 'missing alpha'}, 'name'),
                     ({**preset, 'criteria': {'year': True}}, 'year'),
                     ({**preset, 'criteria': {'root': 2}}, 'root'),
                     ({**preset, 'criteria': {'missing': 'false'}}, 'missing'),
                     ({**preset, 'criteria': {'extra': 'wanted'}}, 'criteria'),
                     ({**preset, 'builtin': 'unknown'}, 'builtin'),
                     ({'name': 'Empty', 'criteria': {}}, 'criteria')]
            for payload, field in cases:
                with self.subTest(field=field, payload=payload):
                    rejected = client.post(route, json=payload, query_string=auth)
                    self.assertEqual(rejected.status_code, 400)
                    self.assertEqual(rejected.json['result']['key'], field)
            self.assertEqual(client.get(route, query_string=auth).json['result'], [saved])
            renamed = client.put(path, json={**saved, 'name': 'Renamed'}, query_string=auth).json['result']
            self.assertEqual(renamed, {**saved, 'name': 'Renamed'})
            self.assertEqual(startup(), auth)
            with closing(connect(DBConnection.default_file)) as disk, disk:
                self.assertEqual(disk.execute('SELECT id, name FROM library_filters').fetchall(), [(saved['id'], 'Renamed')])
                self.assertEqual(disk.execute('SELECT title FROM volumes').fetchall(), [('Alpha',)])
                disk.execute('DELETE FROM volumes WHERE id=1')
                disk.execute('DELETE FROM root_folders WHERE id=1')
                reused = disk.execute("INSERT INTO root_folders (folder) VALUES ('/replacement/')").lastrowid
                self.assertEqual(reused, 1)
            orphan, = client.get(route, query_string=auth).json['result']
            self.assertEqual(orphan['criteria']['root'], -1)
            repaired = {**orphan, 'criteria': {**orphan['criteria'], 'root': reused}}
            self.assertEqual(client.put(path, json=repaired, query_string=auth).json['result'], repaired)
            self.assertEqual(client.delete(path, query_string=auth).status_code, 200)
            self.assertEqual(client.delete(path, query_string=auth).status_code, 404)
            self.assertEqual(client.put(path, json=preset, query_string=auth).status_code, 404)
            self.assertEqual(client.get(route, query_string=auth).json['result'], [])
