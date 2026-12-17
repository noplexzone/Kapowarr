"""Check mobile navigation and same-origin Socket.IO on an isolated prefixed app."""
from os import environ
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from werkzeug.middleware.dispatcher import DispatcherMiddleware
from werkzeug.serving import make_server
from werkzeug.wrappers import Response

from backend.base.helpers import Singleton
from backend.internals.db import DBConnection, setup_db
from backend.internals.server import Server, WebSocket
from qa.library_pagination_browser import QuietHandler


def smoke(origin, ws):
    external, errors = [], []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=environ.get('CHROMIUM_EXECUTABLE'),
                                             args=['--disable-gpu'])
        context = browser.new_context(viewport={'width': 390, 'height': 844}, service_workers='block')

        def only_local(route):
            if not route.request.url.startswith(origin + '/qa/'):
                target = urlsplit(route.request.url)
                external.append(target.hostname)
                return route.abort()
            return route.continue_()

        context.route('**/*', only_local)
        page = context.new_page()
        page.on('pageerror', lambda error: errors.append(str(error)))
        with page.expect_console_message(predicate=lambda msg: msg.text == 'Connected to WebSocket'):
            page.goto(origin + '/qa/')
        badge = page.locator('#system-issues-badge')
        expect(badge).to_have_text('0')  # Wait for the initial HTTP snapshot before emitting.
        ws.server.emit('status_count', {'count': 7})
        expect(badge).to_have_text('7')

        toggle = page.get_by_role('button', name='Main menu', exact=True)
        nav = page.get_by_role('navigation', name='Main navigation')
        volumes = nav.get_by_role('link', name='Volumes', exact=True)
        for width in (360, 390):
            page.set_viewport_size({'width': width, 'height': 844})
            expect(toggle).to_have_attribute('aria-controls', 'nav-bar')
            expect(toggle).to_have_attribute('aria-expanded', 'false')
            expect(nav).to_have_count(0)
            toggle.focus()
            page.keyboard.press('Tab')
            expect(page.get_by_role('link', name='Go to homepage')).to_be_focused()
            toggle.focus()
            page.keyboard.press('Enter')
            expect(toggle).to_have_attribute('aria-expanded', 'true')
            expect(volumes).to_be_focused()
            page.keyboard.press('Escape')
            expect(toggle).to_be_focused()
            expect(nav).to_have_count(0)
            toggle.click()
            page.mouse.click(width - 8, 400)
            expect(toggle).to_have_attribute('aria-expanded', 'false')
            expect(toggle).to_be_focused()

        toggle.click()
        for width in (768, 1440):
            page.set_viewport_size({'width': width, 'height': 844})
            expect(toggle).to_have_count(0)
            expect(volumes).to_be_visible()
        page.set_viewport_size({'width': 390, 'height': 844})
        expect(toggle).to_have_attribute('aria-expanded', 'false')
        expect(nav).to_have_count(0)
        toggle.click()
        nav.get_by_role('link', name='Add Volume', exact=True).click()
        expect(page).to_have_url(origin + '/qa/add')
        expect(page.get_by_role('textbox', name='Search term')).to_be_visible()
        expect(nav).to_have_count(0)

        # Degraded mode: the HTTP views and navigation remain usable without the client.
        context.route('**/socket.io.min.js', lambda route: route.abort())
        page.goto(origin + '/qa/')
        expect(page.locator('#library-page-status')).to_have_text('Page 1 of 1 · 0 series')
        toggle.click()
        expect(volumes).to_be_focused()
        assert external == [], external
        assert errors == [], errors
        browser.close()


def run_fixture(exercise):
    with TemporaryDirectory(prefix='kapowarr-shell-') as temp, patch.object(Singleton, '_instances', {}), \
            patch.object(DBConnection, 'default_file', str(Path(temp) / 'test.db')), \
            patch.object(Server, 'url_base', '/qa'):
        app = Server().app
        with app.app_context():
            setup_db()
        mounted = DispatcherMiddleware(Response(status=404), {'/qa': app})
        with make_server('127.0.0.1', 0, mounted, threaded=True, request_handler=QuietHandler) as server:
            worker = Thread(target=server.serve_forever)
            worker.start()
            try:
                exercise(f'http://127.0.0.1:{server.server_port}', WebSocket())
            finally:
                server.shutdown()
                worker.join()


if __name__ == '__main__':
    run_fixture(smoke)
    print('Shared shell Chromium smoke passed: no external requests, real Socket.IO event, HTTP fallback, and keyboard navigation.')
