"""Exercise the real library page and query API without running any bulk task."""
import os
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

from backend.base.helpers import Singleton
from backend.internals.db import DBConnection, commit, get_db, setup_db
from backend.internals.server import Server


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def exercise(base):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.getenv('CHROMIUM_EXECUTABLE'))
        page = browser.new_page(viewport={'width': 430, 'height': 850})
        writes, errors = [], []
        page.on('pageerror', lambda error: errors.append(str(error)))
        dialogs = []
        accept_dialog = False

        def handle_dialog(dialog):
            dialogs.append(dialog.message)
            (dialog.accept if accept_dialog else dialog.dismiss)()

        page.on('dialog', handle_dialog)

        def route(request_route):
            request = request_route.request
            if not request.url.startswith(base + '/'):
                return request_route.abort()
            if request.url.startswith(base + '/api/socket.io/'):
                return request_route.continue_()
            if request.method == 'POST' and request.url.endswith(('/api/masseditor', '/api/system/tasks')):
                writes.append(request.post_data_json)
                return request_route.fulfill(json={'error': None, 'result': None})
            if (request.method != 'GET' and request.url != base + '/api/auth'
                    and not request.url.startswith(base + '/api/library/volumes/query?')):
                errors.append(f'Unexpected request method: {request.method}')
                return request_route.abort()
            return request_route.continue_()

        page.route('**/*', route)
        page.goto(base + '/')
        status = page.locator('#library-page-status')
        expect(status).to_have_text('Page 1 of 2 · 60 series')
        rows = page.locator('#table-library tr')
        expect(rows).to_have_count(50)
        page.locator('#massedit-button').click()
        page.get_by_role('checkbox', name='Select this page').check()
        selected = page.locator('#selection-count')
        expect(selected).to_have_text('50 selected (50 on this page)')
        page.get_by_role('button', name='Next', exact=True).click()
        expect(status).to_have_text('Page 2 of 2 · 60 series')
        expect(rows).to_have_count(10)
        expect(selected).to_have_text('50 selected (0 on this page)')
        rows.first.get_by_role('checkbox').check()
        expect(selected).to_have_text('51 selected (1 on this page)')
        page.locator('.action-bar [data-action="delete"]').click()
        assert 'Remove 51 selected series' in dialogs[-1]
        assert writes == [], 'Cancelling deletion must not submit anything'
        page.locator('.action-bar [data-action="monitor"]').click()
        expect(selected).to_have_text('0 selected (0 on this page)')
        assert writes == [{'action': 'monitor', 'args': {}, 'volume_ids': list(range(1, 52))}], writes

        page.locator('#search-input').fill('Sample')
        page.locator('#search-input').press('Enter')
        expect(status).to_have_text('Page 1 of 2 · 55 series')
        all_matches = page.get_by_role('button', name='Select all 55 matches')
        with page.expect_event('dialog'):
            all_matches.click()
        expect(all_matches).to_be_enabled()
        assert 'Select all 55 matching series across all pages?' == dialogs[-1]
        expect(selected).to_have_text('0 selected (0 on this page)')
        accept_dialog = True
        all_matches.click()
        expect(selected).to_have_text('55 selected (50 on this page)')
        page.get_by_role('button', name='Next', exact=True).click()
        expect(selected).to_have_text('55 selected (5 on this page)')
        expect(page.get_by_role('button', name='Next', exact=True)).to_be_disabled()
        rows.last.get_by_role('checkbox').uncheck()
        page.get_by_role('button', name='Update Selected (54)').click()
        expect(page.locator('#library-action-status')).to_have_text('Refresh queued for 54 series.')
        assert len(writes) == 2 and writes[1] == {'cmd': 'update_volumes', 'volume_ids': list(range(1, 55))}, writes
        assert errors == [], errors
        browser.close()


if __name__ == '__main__':
    with TemporaryDirectory(prefix='kapowarr-library-page-') as temp, patch.object(Singleton, '_instances', {}), \
            patch.object(DBConnection, 'default_file', str(Path(temp) / 'test.db')):
        app = Server().app
        with app.app_context():
            setup_db()
            db = get_db()
            db.execute('INSERT INTO root_folders VALUES (1, ?)', (temp,))
            db.executemany('INSERT INTO volumes (id, comicvine_id, title, root_folder) VALUES (?, ?, ?, 1)',
                           [(i, i + 100, f"{'Sample' if i <= 55 else 'Zebra'} {i:03}") for i in range(1, 61)])
            cover = Path('frontend/static/img/getcomics.png').read_bytes()
            db.executemany('INSERT INTO volumes_covers VALUES (?, ?)', [(i, cover) for i in range(1, 61)])
            commit()
        server = make_server('127.0.0.1', 0, app, threaded=True, request_handler=QuietHandler)
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            exercise(f'http://127.0.0.1:{server.server_port}')
        finally:
            server.shutdown()
            worker.join()
            server.server_close()
    print('Library Chromium smoke passed: pagination, cancelled delete, exact cross-page bulk and refresh scope.')
