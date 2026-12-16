"""Exercise the real readiness endpoint against a read-only SAB HTTP fixture."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from json import dumps
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from backend.base.definitions import DownloadType, ExternalDownloadClientData
from backend.base.helpers import Singleton
from backend.features.completed_usenet import CompletedImportBlocked, _completed_output
from backend.implementations.external_client_manager import ExternalClients
from backend.internals.db import DBConnection, commit, get_db, setup_db
from backend.internals.server import Server
from backend.internals.settings import Settings


class SabImportPathsTest(TestCase):
    def test_same_path_only_accepts_readable_job_paths_inside_configured_folder(self):
        with TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            root = base / 'completed'
            sibling = base / 'completed-other'
            root.mkdir()
            sibling.mkdir()
            (root / 'job').mkdir()
            (root / 'comic.cbz').touch()
            (root / 'link').symlink_to(sibling)
            (root / 'inside-link').symlink_to(root / 'job')
            (sibling / 'job').mkdir()
            client: ExternalDownloadClientData = {
                'id': 1, 'enabled': True, 'download_type': DownloadType.USENET.value,
                'client_type': 'SABnzbd', 'required_tokens': [], 'title': 'Fixture',
                'base_url': 'http://fixture.invalid', 'username': None, 'password': None,
                'api_token': None, 'category': None,
            }
            with patch('backend.features.completed_usenet.RemoteMappings.get_all', return_value=[]), \
                    patch('backend.features.completed_usenet._completed_root', return_value=PurePosixPath(root)) as configured:
                for path in (root / 'job', root / 'comic.cbz'):
                    self.assertEqual(_completed_output(client, str(path)), (path, PurePosixPath(root)))
                for path in (root, root / 'missing', sibling / 'job', root / 'link' / 'job',
                             root / 'inside-link', root / '..' / sibling.name / 'job', 'relative/job',
                             '//' + str(root / 'job').lstrip('/')):
                    with self.subTest(path=path), self.assertRaises(CompletedImportBlocked):
                        _completed_output(client, str(path))
                configured.return_value = PurePosixPath('/')
                with self.assertRaises(CompletedImportBlocked):
                    _completed_output(client, str(root / 'job'))

    def test_on_demand_readiness_is_scoped_and_read_only(self):
        requests = []
        categories = {'*': 'default', 'comics': 'comics', 'inherit': '',
                      'absolute': '/absolute/comics', 'flat': 'comics*', 'invalid': '../invalid'}

        class Fixture(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                requests.append('unexpected write')
                self.send_error(405)

            def do_GET(self):
                url = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                token = query.pop('apikey', None)
                query.pop('output', None)
                requests.append((url.path, query))
                if token != 'fixture-key':
                    self.send_error(403)
                    return
                if query == {'mode': 'get_config', 'section': 'categories'}:
                    body = {'config': {'categories': [{'name': k, 'dir': v} for k, v in categories.items()]}}
                elif query == {'mode': 'get_config', 'section': 'misc', 'keyword': 'complete_dir'}:
                    body = {'config': {'misc': {'complete_dir': 'relative'}}}
                elif query == {'mode': 'fullstatus', 'skip_dashboard': '1'}:
                    body = {'status': {'completedir': '/fixture/output'}}
                else:
                    self.send_error(400)
                    return
                data = dumps(body).encode()
                self.send_response(200)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        route = '/api/system/status/sab-import'
        with ThreadingHTTPServer(('127.0.0.1', 0), Fixture) as sab, TemporaryDirectory() as temp, \
                patch.object(Singleton, '_instances', {}), \
                patch.object(DBConnection, 'default_file', str(Path(temp) / 'test.db')):
            thread = Thread(target=sab.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(thread.join, 5)
            self.addCleanup(sab.shutdown)
            root = Path(temp) / 'completed'
            root.mkdir()
            categories['absolute'] = str(root / 'comics')
            categories['absent'] = str(root / 'missing')
            categories['symlink'] = str(root / 'link')
            (root / 'comics').mkdir()
            (root / 'link').symlink_to(root / 'comics')
            (root / 'default').mkdir()
            (root / 'loop').symlink_to(root / 'loop')
            (root / 'not-a-folder').touch()
            app = Server().app
            with app.app_context():
                setup_db()
                ExternalClients.trigger_client_registration()
                auth = {'api_key': Settings().sv.api_key}
                db = get_db()
                rows = [(1, 1, 'comics', 'fixture-key'), (2, 1, 'absolute', 'fixture-key'),
                        (3, 1, '', 'fixture-key'), (4, 1, 'inherit', 'fixture-key'),
                        (5, 1, 'invalid', 'fixture-key'), (6, 1, 'comics', 'rejected'),
                        (7, 0, 'comics', 'fixture-key'), (8, 1, 'flat', 'fixture-key'),
                        (9, 1, 'comics', 'fixture-key'), (10, 1, 'not-configured', 'fixture-key'),
                        (11, 1, 'comics', 'fixture-key'), (12, 1, 'absent', 'fixture-key'),
                        (13, 1, 'symlink', 'fixture-key'), (14, 1, 'absolute', 'fixture-key')]
                address = f'http://127.0.0.1:{sab.server_port}'
                db.executemany('''INSERT INTO external_download_clients
                    (id, download_type, client_type, enabled, title, category, api_token, base_url)
                    VALUES (?, 3, 'SABnzbd', ?, ?, ?, ?, ?)''',
                    [(i, enabled, f'Client {i}', category, key, address) for i, enabled, category, key in rows])
                db.executemany('''INSERT INTO remote_mappings (external_download_client_id, remote_path, local_path)
                    VALUES (?, ?, ?)''', [(1, '/fixture/output', str(root)),
                    (2, str(root / 'comics-extra'), str(root)),
                    (3, '/fixture/output/default', str(root / 'missing')),
                    (4, '/fixture/output/default', str(root / 'default')),
                    (8, '/fixture/output/comics', str(root / 'comics')),
                    (9, '/fixture/output/comics', str(root / 'loop')),
                    (11, '/fixture/output/comics', str(root / 'not-a-folder')),
                    (14, str(root / 'comics'), str(root / 'missing'))])
                commit()

            def snapshot():
                with app.app_context():
                    return [get_db().execute(f'SELECT * FROM {table}').fetchall() for table in
                            ('external_download_clients', 'remote_mappings', 'download_queue', 'download_history', 'status')]

            before = snapshot()
            api = app.test_client()
            self.assertEqual(api.get(route).status_code, 401)
            self.assertEqual(api.get('/api/system/status', query_string=auth).status_code, 200)
            self.assertEqual(requests, [])
            response = api.get(route, query_string=auth)
            self.assertEqual(response.status_code, 200)
            items = response.json['result']
            self.assertTrue(all(set(item) == {'id', 'title', 'status'} for item in items))
            self.assertEqual({item['id']: item['status'] for item in items}, {
                1: 'reachable', 2: 'reachable', 3: 'unreadable', 4: 'reachable',
                5: 'unverified', 6: 'unverified', 8: 'reachable', 9: 'unreadable',
                10: 'unverified', 11: 'unreadable', 12: 'unreadable', 13: 'unreadable', 14: 'unreadable'})
            self.assertEqual(sum(query.get('section') == 'categories' for _, query in requests), 13)
            self.assertEqual(sum(query.get('mode') == 'fullstatus' for _, query in requests), 6)
            self.assertTrue(all(path == '/api' and query['mode'] in ('get_config', 'fullstatus')
                                for path, query in requests))
            self.assertEqual(snapshot(), before)
            self.assertFalse((root / 'missing').exists())
