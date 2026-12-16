from asyncio import run

from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
from json import dumps
from socket import AF_INET, SOCK_STREAM
from threading import Thread
from unittest import TestCase
from unittest.mock import call, patch
from urllib.parse import parse_qs, urlsplit
from urllib3.response import HTTPResponse

from backend.base.custom_exceptions import ClientNotWorking, CredentialInvalid
from backend.base.definitions import SearchQuery
from backend.implementations.indexer_clients.usenet.Prowlarr import ProwlarrIndexer
from tests.Tbackend.implementations.newznab import newznab_fixture


class ProwlarrTests(TestCase):
    def test_grab_follows_public_https_redirects_without_configuration(self):
        module = ProwlarrIndexer.fetch_nzb.__module__
        with newznab_fixture(redirect='https://upstream.example/nzb?signature=first') as (feed, calls), \
                patch.dict('os.environ', KAPOWARR_NEWZNAB_REDIRECT_HOSTS=''), \
                patch(f'{module}.getaddrinfo', side_effect=[
                    [(AF_INET, SOCK_STREAM, 6, '', ('1.1.1.1', 443))],
                    [(AF_INET, SOCK_STREAM, 6, '', ('8.8.8.8', 443))],
                ]) as resolver, patch(f'{module}.HTTPSConnectionPool') as pool:
            request = pool.return_value.__enter__.return_value.urlopen
            request.side_effect = [
                HTTPResponse(body=BytesIO(), status=302, preload_content=False,
                             headers={'Location': 'https://cdn.example/file?token=second'}),
                HTTPResponse(body=BytesIO(b'<nzb/>'), status=200, preload_content=False),
            ]
            client = object.__new__(ProwlarrIndexer)
            client._url = feed
            self.assertEqual(client.fetch_nzb('/redirect?apikey=fixture-key'), b'<nzb/>')

            self.assertEqual(calls, [('/redirect', {'apikey': ['fixture-key']})])
            self.assertEqual(resolver.call_args_list, [call(host, 443, type=SOCK_STREAM)
                                                      for host in ('upstream.example', 'cdn.example')])
            for connection, fetch, ip, host, path in zip(
                pool.call_args_list, request.call_args_list, ('1.1.1.1', '8.8.8.8'),
                ('upstream.example', 'cdn.example'), ('/nzb?signature=first', '/file?token=second')
            ):
                self.assertEqual(connection.args, (ip,))
                self.assertEqual(connection.kwargs['server_hostname'], host)
                self.assertEqual(connection.kwargs['assert_hostname'], host)
                self.assertEqual(connection.kwargs['cert_reqs'], 'CERT_REQUIRED')
                self.assertEqual(fetch, call('GET', path, headers={'Host': host}, redirect=False,
                                             retries=False, preload_content=False))

    def test_grab_blocks_nonpublic_later_hop_and_caps_redirect_loops(self):
        module = ProwlarrIndexer.fetch_nzb.__module__
        upstream = 'https://upstream.example/nzb'
        public = [(AF_INET, SOCK_STREAM, 6, '', ('1.1.1.1', 443))]
        mixed = public + [(AF_INET, SOCK_STREAM, 6, '', ('192.168.1.1', 443))]
        for addresses, location, requests, allowed in (
            ([mixed], '', 0, ''),
            ([], '', 0, 'other.example'),
            ([public, mixed], 'https://other.example/nzb', 1, ''),
            ([public], 'http://other.example/nzb', 1, ''),
            ([public] * 3, '/nzb', 3, ''),
        ):
            with self.subTest(location=location, allowed=allowed), \
                    newznab_fixture(redirect=upstream) as (feed, _), \
                    patch.dict('os.environ', KAPOWARR_NEWZNAB_REDIRECT_HOSTS=allowed), \
                    patch(f'{module}.getaddrinfo', side_effect=addresses), \
                    patch(f'{module}.HTTPSConnectionPool') as pool:
                request = pool.return_value.__enter__.return_value.urlopen
                request.side_effect = [HTTPResponse(body=BytesIO(), status=302, preload_content=False,
                                                    headers={'Location': location})
                                       for _ in range(requests)]
                client = object.__new__(ProwlarrIndexer)
                client._url = feed
                with self.assertRaises(ClientNotWorking):
                    client.fetch_nzb('/redirect?apikey=fixture-key')
                self.assertEqual(pool.call_count, requests)

    def test_one_connection_searches_multiple_indexers_and_fetches_nzb(self):
        calls = []
        release = dict(guid='shared', title='Moon Knight 001 [2006]', protocol='usenet',
                       indexer='First', indexerId=4, size=42,
                       downloadUrl='/prowlarr/4/download?apikey=test-key')
        releases = [release, dict(release, protocol=1, indexer=' ', indexerId=9),
                    dict(release, protocol='torrent'),
                    dict(release, indexer='https://elsewhere.invalid/?token=test-key',
                         indexerId=10, downloadUrl='https://elsewhere.invalid/file'),
                    dict(release, indexerId=99)]
        comics = {'categories': [{'id': 7000, 'subCategories': [{'id': 7030}]}]}
        indexers = [dict(id=id_, enable=True, protocol='usenet', supportsSearch=True, capabilities=comics)
                    for id_ in (4, 9, 10)] + [dict(id=99, enable=False, protocol='usenet'),
                                             dict(id=66, enable=True, protocol='torrent'),
                                             dict(id=77, enable=True, protocol='usenet', supportsSearch=False, capabilities=comics),
                                             dict(id=88, enable=True, protocol='usenet', supportsSearch=True)]
        indexers[1]['name'] = ' Second '

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                uri = urlsplit(self.path)
                params = parse_qs(uri.query)
                auth = self.headers.get('X-Api-Key')
                calls.append((uri.path, params, auth))
                if uri.path == '/prowlarr/4/download' and params == {'apikey': ['test-key']}:
                    status, body = 200, b'<nzb/>'
                elif auth != 'test-key':
                    status, body = 401, b''
                elif uri.path == '/prowlarr/api/v1/indexer':
                    status, body = 200, dumps(indexers).encode()
                elif uri.path == '/prowlarr/api/v1/search':
                    selected = params.get('indexerIds') == ['4', '9', '10']
                    status, body = 200, dumps(releases if selected else []).encode()
                else:
                    status, body = 404, b''
                self.send_response(status)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        with HTTPServer(('127.0.0.1', 0), Handler) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                client = object.__new__(ProwlarrIndexer)
                client._url = f'http://127.0.0.1:{server.server_port}/prowlarr'
                client._api_token, client._id, client._title = 'test-key', 12, 'Prowlarr'
                with self.assertRaises(CredentialInvalid):
                    client.test(client._url, api_token='incorrect')
                client.test(client._url, api_token='test-key')
                query: SearchQuery = {'query': 'Moon Knight', 'page': 2, 'total_available_variations': 1}
                results = run(client.search(query)).results
                self.assertEqual(calls[-1], ('/prowlarr/api/v1/search', {
                    'query': ['Moon Knight'], 'type': ['search'], 'categories': ['7030'],
                    'limit': ['50'], 'offset': ['50'], 'indexerIds': ['4', '9', '10']}, 'test-key'))
                self.assertEqual([row['indexer_title'] for row in results], ['First', 'Second', 'Prowlarr'])
                self.assertEqual(len({row['link'] for row in results}), 3)
                self.assertTrue(all(row['indexer_id'] == 12 and row['year'] == 2006 for row in results))
                self.assertNotIn('_nzb_url', results[2])
                self.assertEqual(client.fetch_nzb(results[0]['_nzb_url']), b'<nzb/>')
                discovery_calls = sum(path.endswith('/indexer') for path, _, _ in calls)
                self.assertFalse(run(client.search(query)).next_page_available)
                self.assertEqual(sum(path.endswith('/indexer') for path, _, _ in calls), discovery_calls)
            finally:
                server.shutdown()
                thread.join()
