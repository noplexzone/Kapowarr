"""Exercise recovery over real HTTP after restarting a seeded app."""
from contextlib import closing
from io import BytesIO
from json import dumps, loads
from os import environ, killpg
from pathlib import Path
from signal import SIGKILL
from socket import socket
from sqlite3 import connect
from subprocess import Popen, TimeoutExpired
from sys import executable
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest import TestCase
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zipfile import ZipFile


class QueueRecoveryTest(TestCase):
    def test_paused_restart_keeps_completed_bytes_and_allows_manual_import(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            staging = root / 'staging'
            staging.mkdir()
            library = root / 'library'
            library.mkdir()
            volume = library / 'Fixture'
            volume.mkdir()
            db = root / 'Kapowarr.db'
            comic = BytesIO()
            with ZipFile(comic, 'w') as z:
                z.writestr('001.jpg', b'fixture page data')
            archive = staging / 'Fixture 001 (2020).cbz'
            archive.write_bytes(comic.getvalue())
            with socket() as sock:
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
            base = f'http://127.0.0.1:{port}/api'
            args = [executable, 'Kapowarr.py', '-d', folder, '-t', str(staging), '-o', '127.0.0.1', '-p', str(port)]
            env = {**environ, 'KAPOWARR_PAUSE_QUEUE': '1'}
            log = root / 'run.log'

            def start():
                with log.open('ab') as out:
                    proc = Popen(args, env=env, stdout=out, stderr=out, start_new_session=True)
                try:
                    until = monotonic() + 15
                    while monotonic() < until and proc.poll() is None:
                        try:
                            with urlopen(base + '/public', timeout=1) as response:
                                if response.status == 200:
                                    return proc
                        except (URLError, TimeoutError):
                            sleep(.1)
                    self.fail(log.read_text(errors='replace'))
                except BaseException:
                    stop(proc)
                    raise

            def stop(proc):
                if proc.poll() is None:
                    proc.terminate()
                try:
                    proc.wait(8)
                except TimeoutExpired:
                    killpg(proc.pid, SIGKILL)
                    proc.wait()

            stop(start())
            with closing(connect(db)) as c, c:
                key = c.execute("SELECT value FROM config WHERE key='api_key'").fetchone()[0]
                c.execute('INSERT INTO root_folders VALUES (1, ?)', (str(library),))
                c.execute("INSERT INTO volumes (id, comicvine_id, title, root_folder, folder, year, monitored) VALUES (1, 101, 'Fixture', 1, ?, 2020, 1)", (str(volume),))
                c.execute("INSERT INTO issues (id, volume_id, comicvine_id, issue_number, calculated_issue_number, date, monitored) VALUES (1, 1, 201, '1', 1, '2020-01-01', 1)")
                c.executemany("""INSERT INTO download_queue
                    (id, volume_id, client_type, covered_issues, source_type, source_name, download_link, needs_import)
                    VALUES (?, 1, 'direct', '1', 'GetComics', 'Fixture', ?, ?)""",
                    [(1, 'http://127.0.0.1:1/protected', 0), (2, 'http://127.0.0.1:1/incomplete', 0), (3, 'http://127.0.0.1:1/import', 1)])

            def api(path, payload=None, method=None, *, authorized=True, content_type='application/json'):
                if isinstance(payload, dict):
                    payload = dumps(payload).encode()
                request = Request(base+path+('?api_key='+key if authorized else ''), payload,
                                  {'Content-Type': content_type}, method=method)
                try:
                    with urlopen(request, timeout=10) as response:
                        return response.status, loads(response.read())['result']
                except HTTPError as error:
                    return error.code, None

            proc = start()
            try:
                recovery = '/activity/queue/recovery'
                def queued():
                    status, rows = api(recovery)
                    self.assertEqual(status, 200)
                    assert isinstance(rows, list)
                    return [row['id'] for row in rows]
                self.assertEqual(api(recovery, authorized=False)[0], 401)
                self.assertEqual(queued(), [1, 2, 3])
                self.assertEqual(api('/activity/queue'), (200, []))
                self.assertEqual(api('/activity/folder', method='DELETE')[0], 409)
                self.assertEqual(api('/system/tasks', {'cmd': 'auto_search', 'volume_id': 1})[0], 409)
                self.assertEqual(api('/issues/1/download', {'link': 'fixture', 'indexer_id': 1, 'force_match': False})[0], 409)
                self.assertEqual(api(recovery, {'incomplete_ids': [2], 'protected_ids': [1]})[0], 409)
                self.assertEqual(api(recovery, {'incomplete_ids': [2, 3], 'protected_ids': [1]})[0], 409)
                self.assertEqual(queued(), [1, 2, 3])
                self.assertEqual(api(recovery, {'incomplete_ids': [2], 'protected_ids': [1, 3]}),
                                 (200, {'removed_ids': [2], 'protected_ids': [1, 3]}))
                self.assertEqual(queued(), [1, 3])
                body = (b'--fixture\r\nContent-Disposition: form-data; name="files"; filename="Fixture 001 (2020).cbz"\r\n'
                        b'Content-Type: application/octet-stream\r\n\r\n' + archive.read_bytes() + b'\r\n--fixture--\r\n')
                self.assertEqual(api('/volumes/1/import-files', body, content_type='multipart/form-data; boundary=fixture')[0], 201)
                status, entries = api('/activity/bundle-imports')
                self.assertEqual(status, 200)
                assert isinstance(entries, list)
                entry, = entries
                self.assertEqual(entry['issue_id'], 1)
                self.assertEqual(api(f'/activity/bundle-imports/{entry["id"]}', {'action': 'import', 'token': entry['token']})[0], 200)
                self.assertEqual(queued(), [1, 3])
                self.assertEqual(archive.read_bytes(), comic.getvalue())
                with closing(connect(db)) as c:
                    path, = c.execute('SELECT filepath FROM files JOIN issues_files ON file_id=files.id WHERE issue_id=1').fetchone()
                    self.assertEqual(Path(path).read_bytes(), comic.getvalue())
                    self.assertEqual(c.execute('SELECT COUNT(*) FROM blocklist').fetchone()[0], 0)
            finally:
                stop(proc)
            self.assertNotIn('Loading downloads', log.read_text(errors='replace'))
