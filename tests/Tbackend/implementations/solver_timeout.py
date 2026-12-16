from asyncio import run
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest import TestCase
from unittest.mock import patch
from json import loads

from backend.base.definitions import Constants, EnqueuingDownloadFailureReason
from backend.base.custom_exceptions import EnqueuingDownloadFailure
from backend.implementations.flaresolverr import FlareSolverr, FlareSolverrUnavailable
from backend.implementations.download_preppers.ddl import GetComics


class SolverTimeoutTests(TestCase):
    def test_solver_error_is_attempted_once_per_call(self):
        attempts = []

        class Solver(BaseHTTPRequestHandler):
            def do_POST(self):
                attempts.append(loads(self.rfile.read(int(self.headers['Content-Length']))))
                self.send_response(500)
                self.end_headers()

            def log_message(self, format, *args):
                pass

        with ThreadingHTTPServer(('127.0.0.1', 0), Solver) as server:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            solver = object.__new__(FlareSolverr)
            solver.base_url = f'http://127.0.0.1:{server.server_port}'
            solver.proxy_data = None
            solver.session_semaphore = None
            url = 'https://example.invalid/release'
            headers: dict[str, str] = dict([Constants.CF_CHALLENGE_HEADER])
            try:
                with self.assertRaises(FlareSolverrUnavailable):
                    solver.handle_cf_block(url, headers)
                self.assertEqual(len(attempts), 1)
                with self.assertRaises(FlareSolverrUnavailable):
                    run(solver.handle_cf_block_async(url, headers))
                self.assertEqual(len(attempts), 2)
                self.assertEqual([x['maxTimeout'] for x in attempts], [30_000, 30_000])
            finally:
                server.shutdown()
                worker.join()

    def test_provider_failure_is_not_reported_as_broken_release(self):
        with patch.object(GetComics, 'Session') as session:
            session.return_value.__enter__.return_value.get.side_effect = FlareSolverrUnavailable
            prepper = GetComics.GetComicsPrepper('https://example.invalid/release', 1, 1, None, False)
            with self.assertRaises(EnqueuingDownloadFailure) as error:
                prepper.get_downloads()
            self.assertEqual(error.exception.reason, EnqueuingDownloadFailureReason.PROVIDER_UNAVAILABLE)
