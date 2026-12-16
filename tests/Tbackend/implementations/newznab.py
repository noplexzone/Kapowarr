from asyncio import run
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
from socket import AF_INET, SOCK_STREAM
from sqlite3 import connect
from threading import Thread
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from urllib3.response import HTTPResponse

from backend.base.custom_exceptions import ClientNotWorking
from backend.base.definitions import DownloadType, SearchQuery
from backend.implementations.indexer_client_manager import IndexerClients
from backend.implementations.indexer_clients.usenet.Newznab import NewznabIndexer
from backend.internals.db_migration import _migrate_indexer_api_token

FEED = b'''<rss xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/"><channel>
<newznab:response offset="0" total="51" />
<item><title>Alpha #1 (2020).cbz</title><guid>https://indexer.invalid/?apikey=fixture-key</guid>
<enclosure url="https://indexer.invalid/?apikey=fixture-key" length="3" />
<newznab:attr name="size" value="5" /></item>
<item><title>Missing ID</title></item>
</channel></rss>'''


@contextmanager
def newznab_fixture(body=FEED, redirect=None):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            params = parse_qs(url.query)
            calls.append((url.path, params))
            response = body if params.get('apikey') == ['fixture-key'] else b'<error code="100" />'
            if url.path == '/redirect' and redirect:
                self.send_response(301)
                self.send_header('Location', redirect)
                self.end_headers()
                return
            if url.path == '/download' and params.get('apikey') == ['fixture-key']:
                response = b'<nzb xmlns="http://www.newzbin.com/DTD/2003/nzb"/>'
            self.send_response(200)
            self.send_header('Content-Type', 'application/rss+xml')
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, format, *args):
            pass

    with HTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01})
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/prowlarr/16/api', calls
        finally:
            server.shutdown()
            thread.join()


class NewznabTest(TestCase):
    def test_grab_follows_one_opt_in_https_redirect_without_forwarding_credentials(self):
        module = NewznabIndexer.__module__
        upstream = 'https://upstream.example/getnzb/file.nzb&i=1&r=signed?x=%2F'
        with newznab_fixture(redirect=upstream) as (feed, calls), \
                patch.dict('os.environ', KAPOWARR_NEWZNAB_REDIRECT_HOSTS='upstream.example'), \
                patch(f'{module}.getaddrinfo', return_value=[(AF_INET, SOCK_STREAM, 6, '', ('1.1.1.1', 443))]), \
                patch(f'{module}.HTTPSConnectionPool') as pool:
            body = b'<nzb xmlns="http://www.newzbin.com/DTD/2003/nzb"/>'
            request = pool.return_value.__enter__.return_value.urlopen
            request.return_value = HTTPResponse(body=BytesIO(body), status=200, preload_content=False)
            client = object.__new__(NewznabIndexer)
            client._url = feed
            self.assertEqual(client.fetch_nzb('/redirect?apikey=fixture-key'), body)
            self.assertEqual(calls, [('/redirect', {'apikey': ['fixture-key']})])
            self.assertEqual(pool.call_args.args, ('1.1.1.1',))
            self.assertEqual(pool.call_args.kwargs['server_hostname'], 'upstream.example')
            self.assertEqual(pool.call_args.kwargs['assert_hostname'], 'upstream.example')
            self.assertEqual(request.call_args.args, ('GET', '/getnzb/file.nzb&i=1&r=signed?x=%2F'))
            self.assertEqual(request.call_args.kwargs['headers'], {'Host': 'upstream.example'})
            self.assertFalse(request.call_args.kwargs['redirect'])
            request.return_value = HTTPResponse(body=BytesIO(), status=302, preload_content=False,
                                                   headers={'Location': upstream})
            with self.assertRaises(ClientNotWorking):
                client.fetch_nzb('/redirect?apikey=fixture-key')
            self.assertEqual(request.call_count, 2)

    def test_grab_rejects_unapproved_and_nonpublic_redirects(self):
        module = NewznabIndexer.__module__
        for target, allowed, address in (
            ('https://upstream.example/getnzb', '', '1.1.1.1'),
            ('https://upstream.example.evil/getnzb', 'upstream.example', '1.1.1.1'),
            ('http://upstream.example/getnzb', 'upstream.example', '1.1.1.1'),
            ('https://upstream.example:8443/getnzb', 'upstream.example', '1.1.1.1'),
            ('https://user@upstream.example/getnzb', 'upstream.example', '1.1.1.1'),
            ('https://upstream.example/getnzb', 'upstream.example', '127.0.0.1'),
            ('https://upstream.example/getnzb', 'upstream.example', '169.254.169.254'),
        ):
            with self.subTest(target=target, allowed=allowed, address=address), \
                    newznab_fixture(redirect=target) as (feed, _), \
                    patch.dict('os.environ', KAPOWARR_NEWZNAB_REDIRECT_HOSTS=allowed), \
                    patch(f'{module}.getaddrinfo', return_value=[(AF_INET, SOCK_STREAM, 6, '', (address, 443))]), \
                    patch(f'{module}.HTTPSConnectionPool') as pool:
                client = object.__new__(NewznabIndexer)
                client._url = feed
                with self.assertRaises(ClientNotWorking):
                    client.fetch_nzb('/redirect?apikey=fixture-key')
                pool.assert_not_called()

    def test_connection_checks_credentials_and_comic_category(self):
        with newznab_fixture() as (url, calls):
            good = IndexerClients.test(DownloadType.USENET, 'Newznab', url, api_token='fixture-key')
            bad = IndexerClients.test(DownloadType.USENET, 'Newznab', url, api_token='wrong')
        self.assertTrue(good['success'])
        self.assertEqual(bad['description'], 'invalid_credentials')
        self.assertEqual(calls[0], ('/prowlarr/16/api', {
            't': ['search'], 'cat': ['7030'], 'limit': ['1'], 'apikey': ['fixture-key']
        }))

    def test_results_do_not_expose_signed_urls_and_use_paged_search(self):
        with newznab_fixture() as (url, calls), patch('backend.implementations.indexer_client_manager.get_db') as db:
            db.return_value.execute.return_value.fetchone.return_value = {
                'enabled': True, 'title': 'Prowlarr fixture', 'url': url.removesuffix('/api'),
                'api_token': 'fixture-key', 'gc_service_preference': None, 'gc_avoid_large_downloads': None,
            }
            client = NewznabIndexer(1)
            query: SearchQuery = {'query': 'Alpha #1', 'page': 1, 'total_available_variations': 1}
            found = run(client.search(query))
            query['page'] = 2
            run(client.search(query))
        self.assertTrue(found.next_page_available)
        self.assertEqual(len(found.results), 1)
        release = found.results[0]
        self.assertEqual(release['indexer_title'], 'Prowlarr fixture')
        self.assertEqual(release['size'], 5)
        self.assertTrue(release.get('search_only'))
        self.assertNotIn('fixture-key', str(release))
        self.assertEqual(calls[0][1]['q'], ['Alpha #1'])
        self.assertEqual(calls[1][1]['offset'], ['50'])

    def test_invalid_feed_does_not_validate(self):
        for body in (b'<html/>', b'<!DOCTYPE rss><rss><channel/></rss>'):
            with self.subTest(body=body), newznab_fixture(body) as (url, _):
                result = IndexerClients.test(DownloadType.USENET, 'Newznab', url, api_token='fixture-key')
                self.assertFalse(result['success'])

    def test_migration_preserves_existing_indexer(self):
        with closing(connect(':memory:')) as db:
            db.execute('CREATE TABLE indexer_clients (id INTEGER PRIMARY KEY, title TEXT);')
            db.execute("INSERT INTO indexer_clients VALUES (1, 'GetComics');")
            with patch('backend.internals.db_migration.get_db', return_value=db):
                _migrate_indexer_api_token()
                _migrate_indexer_api_token()
            self.assertEqual(db.execute('SELECT id, title, api_token FROM indexer_clients;').fetchall(),
                             [(1, 'GetComics', None)])

    def test_multiple_indexers_load_from_a_shared_cursor(self):
        with closing(connect(':memory:')) as db:
            from sqlite3 import Row

            db.row_factory = Row
            cursor = db.cursor()
            cursor.execute('''CREATE TABLE indexer_clients (
                id INTEGER PRIMARY KEY, download_type INTEGER, client_type TEXT,
                enabled INTEGER, title TEXT, url TEXT, api_token TEXT,
                gc_service_preference TEXT, gc_avoid_large_downloads INTEGER
            );''')
            cursor.executemany('''INSERT INTO indexer_clients VALUES
                (?, ?, 'Newznab', 1, ?, 'https://indexer.invalid', 'fixture-key', NULL, NULL);''',
                [(1, DownloadType.USENET.value, 'First'), (2, DownloadType.USENET.value, 'Second')])
            with patch('backend.implementations.indexer_client_manager.get_db', return_value=cursor):
                self.assertEqual([client.id for client in IndexerClients.get_all_clients()], [1, 2])
