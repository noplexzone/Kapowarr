"""Exercise SAB's HTTP contract without talking to a live download client."""

from contextlib import closing, contextmanager
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, HTTPServer
from json import dumps
from sqlite3 import connect
from threading import Thread
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from backend.base.custom_exceptions import ClientNotWorking, CredentialInvalid
from backend.base.definitions import DownloadState, DownloadType
from backend.implementations.external_client_manager import ExternalClients
from backend.implementations.external_clients.usenet.SABnzbd import SABnzbd
from backend.internals.db_migration import (_migrate_sab_category, _migrate_sab_failure_message,
                                             _migrate_sab_import_message,
                                             _migrate_sab_queue_tracking)

JOB = 'SABnzbd_nzo_test'
UUID_JOB = '12345678-abcd-4123-8123-123456789abc'


@contextmanager
def sab_fixture(responses, *, completed_folder=None, archive_completed=None):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            params = parse_qs(url.query)
            if self.headers.get_content_type() == 'multipart/form-data':
                body = self.rfile.read(int(self.headers['Content-Length']))
                message = BytesParser(policy=policy.default).parsebytes(
                    f'Content-Type: {self.headers["Content-Type"]}\r\n\r\n'.encode() + body)
                for part in message.iter_parts():
                    name = part.get_param('name', header='content-disposition')
                    assert isinstance(name, str)
                    params[name] = [part.get_content()]
            calls.append((self.command, url.path, params))
            if (completed_folder is not None and self.command == 'GET'
                    and params.get('mode') == ['get_config'] and params.get('section') == ['categories']):
                status, data = 200, {'config': {'categories': [{'name': 'comics', 'dir': completed_folder()}]}}
            elif (archive_completed is not None and self.command == 'POST'
                  and params.get('mode') == ['history'] and params.get('name') == ['delete']):
                status, data = archive_completed(params)
            else:
                status, data = next(responses, (500, {}))
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            if status == 302:
                self.send_header('Location', '/redirect?secret=fixture')
            self.end_headers()
            self.wfile.write(dumps(data).encode())

        do_POST = do_GET

        def log_message(self, format, *args):
            pass

    with HTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01})
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/sab', calls
        finally:
            server.shutdown()
            thread.join()


def client_for(base_url, category=None):
    with patch('backend.implementations.external_client_manager.get_db') as db:
        db.return_value.execute.return_value.fetchone.return_value = {
            'enabled': True, 'title': 'Fixture', 'base_url': base_url,
            'username': None, 'password': None, 'api_token': 'fixture-key',
            'category': category,
        }
        return SABnzbd(1)


class SABnzbdTest(TestCase):
    def test_failure_message_migration_preserves_queue_and_history(self):
        with closing(connect(':memory:')) as db:
            db.execute('CREATE TABLE download_queue (needs_import BOOL NOT NULL, import_message TEXT)')
            db.execute("INSERT INTO download_queue VALUES (1, 'Blocked')")
            db.execute('CREATE TABLE download_history (success BOOL)')
            db.execute('INSERT INTO download_history VALUES (1), (0)')
            with patch('backend.internals.db_migration.get_db', return_value=db):
                _migrate_sab_failure_message()
                _migrate_sab_failure_message()
            self.assertEqual(db.execute('SELECT * FROM download_queue').fetchall(), [(1, 'Blocked', None)])
            self.assertEqual(db.execute('SELECT * FROM download_history').fetchall(), [(1, None), (0, None)])

    def test_import_message_migration_keeps_existing_blocked_jobs(self):
        with closing(connect(':memory:')) as db:
            db.execute('CREATE TABLE download_queue (id INTEGER PRIMARY KEY, needs_import BOOL NOT NULL)')
            db.execute('INSERT INTO download_queue VALUES (1, 1)')
            with patch('backend.internals.db_migration.get_db', return_value=db):
                _migrate_sab_import_message()
                _migrate_sab_import_message()
            self.assertEqual(db.execute('SELECT * FROM download_queue').fetchall(), [(1, 1, None)])

    def test_category_migration_preserves_existing_default(self):
        with closing(connect(':memory:')) as db:
            db.execute('CREATE TABLE external_download_clients (id INTEGER PRIMARY KEY)')
            db.execute('INSERT INTO external_download_clients VALUES (1)')
            with patch('backend.internals.db_migration.get_db', return_value=db):
                _migrate_sab_category()
                _migrate_sab_category()
            self.assertEqual(db.execute('SELECT * FROM external_download_clients').fetchall(), [(1, None)])

    def test_category_validation_and_submission(self):
        queue = (200, {'queue': {'slots': []}})
        config = (200, {'config': {'categories': [{'name': '*'}, {'name': 'comics'}]}})
        accepted = (200, {'status': True, 'nzo_ids': [JOB]})
        with sab_fixture(iter([queue, config, queue, config, accepted, accepted])) as (base, calls):
            check = lambda category: ExternalClients.test(DownloadType.USENET, 'SABnzbd', base,
                                                          None, None, 'fixture-key', category)
            self.assertTrue(check(' comics ')['success'])
            self.assertEqual(check('missing')['description'], 'category_not_found')
            client = client_for(base, 'comics')
            self.assertEqual(client.add_nzb(b'<nzb/>', 'Comic'), JOB)
            self.assertEqual(client.add_download('https://fixture.invalid/nzb', '', None), JOB)
        self.assertEqual(calls[1][2]['section'], ['categories'])
        self.assertEqual([call[2]['cat'] for call in calls[-2:]], [['comics'], ['comics']])

    def test_queue_migration_keeps_existing_downloads(self):
        with closing(connect(':memory:')) as db:
            db.execute('CREATE TABLE download_queue (id INTEGER PRIMARY KEY, client_type TEXT)')
            db.execute("INSERT INTO download_queue VALUES (1, 'torrent')")
            with patch('backend.internals.db_migration.get_db', return_value=db):
                _migrate_sab_queue_tracking()
                _migrate_sab_queue_tracking()
            self.assertEqual(db.execute('SELECT * FROM download_queue').fetchall(),
                             [(1, 'torrent', None, 0)])

    def test_upload_posts_nzb_and_validates_acknowledgement(self):
        nzb = b'<nzb/>'
        with sab_fixture(iter([(200, {'status': True, 'nzo_ids': [JOB]}),
                               (200, {'status': True, 'nzo_ids': ['all']})])) as (base, calls):
            client = client_for(base)
            self.assertEqual(client.add_nzb(nzb, 'Alpha'), JOB)
            with self.assertRaises(ClientNotWorking):
                client.add_nzb(nzb, 'Alpha')
        self.assertEqual(calls[0], ('POST', '/sab/api', {
            'mode': ['addfile'], 'apikey': ['fixture-key'], 'output': ['json'],
            'nzbname': ['Alpha'], 'nzbfile': [nzb],
        }))

    def test_connection_dispatch_uses_auth_and_preserves_url_base(self):
        with sab_fixture(iter([(200, {'queue': {'slots': []}})])) as (base, calls):
            result = ExternalClients.test(DownloadType.USENET, 'SABnzbd', base,
                                          None, None, 'fixture-key')
        self.assertTrue(result['success'])
        self.assertEqual(calls, [('GET', '/sab/api', {
            'mode': ['queue'], 'apikey': ['fixture-key'], 'output': ['json'],
            'limit': ['1']
        })])

    def test_add_poll_and_history_use_the_exact_sab_id(self):
        unrelated = {'nzo_id': 'SABnzbd_nzo_other', 'status': 'Completed'}
        queue_slot = {'nzo_id': UUID_JOB, 'status': 'Downloading',
                      'percentage': '30', 'mb': '2'}
        path = '/sab-complete/Comic'
        history_slot = {'nzo_id': UUID_JOB, 'status': 'Completed',
                        'storage': path, 'bytes': 2097152}
        with sab_fixture(iter([
            (200, {'status': True, 'nzo_ids': [UUID_JOB]}),
            (200, {'queue': {'slots': [unrelated, queue_slot], 'kbpersec': '12'}}),
            (200, {'queue': {'slots': []}}),
            (200, {'history': {'slots': [unrelated, history_slot]}}),
        ])) as (base, calls):
            client = client_for(base)
            link = 'https://indexer.invalid/download?guid=abc&apikey=indexer-key'
            self.assertEqual(client.add_download(link, '/not-a-sab-path', 'Comic'), UUID_JOB)
            self.assertEqual(client.get_download(UUID_JOB), {
                'state': DownloadState.DOWNLOADING_STATE, 'progress': 30.0,
                'size': 2097152, 'speed': 12288, 'completed_path': None,
            })
            completed = client.get_download(UUID_JOB)
        assert completed is not None
        self.assertEqual(completed['state'], DownloadState.IMPORTING_STATE)
        self.assertEqual(completed['completed_path'], path)
        self.assertEqual(calls[0][0], 'POST')
        self.assertEqual(calls[0][2]['name'], [link])
        self.assertEqual(calls[0][2]['nzbname'], ['Comic'])
        self.assertTrue(all(call[2]['nzo_ids'] == [UUID_JOB] for call in calls[1:]))
        self.assertTrue(all('del_files' not in call[2] for call in calls))

    def test_invalid_key_and_redirect_are_not_silently_accepted(self):
        with sab_fixture(iter([
            (200, {'status': False, 'error': 'API Key Incorrect'}), (302, {})
        ])) as (base, calls):
            with self.assertRaises(CredentialInvalid):
                SABnzbd.test(base, api_token='wrong')
            with self.assertRaises(ClientNotWorking):
                SABnzbd.test(base, api_token='fixture-key')
        self.assertEqual(len(calls), 2)

    def test_delete_without_files_never_accepts_bulk_selectors(self):
        with sab_fixture(iter([
            (200, {'queue': {'slots': []}}),
            (200, {'history': {'slots': [{'nzo_id': JOB, 'status': 'Completed'}]}}),
            (200, {'status': True}),
        ])) as (base, calls):
            client = client_for(base)
            for selector in ('all', f'{UUID_JOB},all', f'{JOB},all'):
                with self.assertRaises(ClientNotWorking):
                    client.delete_download(selector, True)
            self.assertFalse(calls)
            client.delete_download(JOB, False)
        method, _, params = calls[-1]
        self.assertEqual(method, 'POST')
        self.assertEqual(params['mode'], ['history'])
        self.assertEqual(params['value'], [JOB])
        self.assertEqual(params['del_files'], ['0'])

    def test_api_failure_is_not_a_missing_job(self):
        with sab_fixture(iter([(200, {'queue': {'slots': []}}), (200, {})])) as (base, _):
            with self.assertRaises(ClientNotWorking):
                client_for(base).get_download(JOB)

    def test_deleted_slots_are_not_active_or_importable(self):
        deleted = {'nzo_id': JOB, 'status': 'Deleted', 'storage': '/sab/old'}
        with sab_fixture(iter([(200, {'queue': {'slots': [deleted]}}),
                               (200, {'history': {'slots': [deleted]}})])) as (base, calls):
            self.assertIsNone(client_for(base).get_download(JOB))
        self.assertEqual([params['mode'] for _, _, params in calls], [['queue'], ['history']])
