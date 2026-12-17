"""Verify snapshot sharing in real templates with controlled HTTP and live Socket.IO."""
from os import environ
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from qa.shared_shell_browser import run_fixture


def smoke(origin, ws):
    tasks = '/qa/api/system/tasks'
    metadata = '/qa/api/library-health/metadata-progress'
    socket_asset = '**/socket.io.min.js'
    task = dict(action='library_maintenance', volume_id=None, issue_id=None,
                display_title='Metadata tagging', running=True, message='')
    run = dict(state='running', total=10, processed=2, changed=1)
    queue = [task]
    requests, errors, held = [], [], []
    hold = fail = False
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=environ.get('CHROMIUM_EXECUTABLE'),
                                             args=['--disable-gpu'])
        context = browser.new_context(service_workers='block')

        def route_snapshot(route):
            request = route.request
            path = urlsplit(request.url).path
            if not request.url.startswith(origin + '/qa/'):
                return route.abort()
            if path in (tasks, metadata):
                requests.append((path, urlsplit(request.url).query))
                if path == tasks and hold:
                    held.append(route)
                    return
                if path == metadata and fail:
                    return route.fulfill(status=503)
                return route.fulfill(json={'result': queue if path == tasks else run})
            if request.method == 'GET' or path in ('/qa/api/auth', '/qa/api/socket.io/'):
                return route.continue_()
            errors.append(f'Unexpected mutation: {path}')
            return route.abort()

        context.route('**/*', route_snapshot)
        block_socket = lambda route: route.abort()
        context.route(socket_asset, block_socket)
        page = context.new_page()
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.clock.install()
        page.goto(origin + '/qa/system/tasks')
        summary = page.locator('#task-page-status')
        expect(summary).to_contain_text('1 running · 0 queued')
        expect(page.locator('#task-activity-count')).to_have_text('1')
        assert requests.count((tasks, '')) == 1 and requests.count((metadata, '')) == 1, requests

        page.evaluate("""() => {
            Object.defineProperty(document, 'hidden', {configurable: true, value: true});
            document.dispatchEvent(new Event('visibilitychange'));
        }""")
        page.clock.run_for(16000)
        assert len(requests) == 2, requests
        queue = []
        run = dict(run, state='completed', processed=10)
        page.evaluate("""() => {
            Object.defineProperty(document, 'hidden', {configurable: true, value: false});
            document.dispatchEvent(new Event('visibilitychange'));
        }""")
        expect(summary).to_contain_text('0 running · 0 queued')
        expect(page.locator('#task-activity-count')).to_have_text('0')
        queue = [task]
        page.clock.run_for(16000)
        expect(summary).to_contain_text('1 running · 0 queued')

        context.unroute(socket_asset, block_socket)
        requests.clear()
        run = dict(run, state='running', processed=2)
        with page.expect_console_message(predicate=lambda msg: msg.text == 'Connected to WebSocket'):
            page.goto(origin + '/qa/library-health#metadata')
        count = page.locator('#health-metadata-count')
        expect(count).to_contain_text('2 / 10')
        # A connection completing after the first request starts can reconcile once.
        assert (metadata, '') not in requests and 1 <= requests.count((metadata, 'details=1')) <= 2, requests
        page.locator('#task-activity-open').click()
        rows = page.locator('#task-activity-list')
        expect(rows.get_by_role('link', name='Metadata tagging')).to_have_count(1)
        link = rows.get_by_role('link', name='Metadata tagging')
        link.focus()
        fail = True
        page.evaluate("window.dispatchEvent(new Event('metadata-run-submitted'))")
        expect(page.locator('#task-activity-status')).to_contain_text('Showing last known data')
        expect(link).to_be_focused()
        expect(count).to_contain_text('2 / 10')
        fail = False

        # End the task while a stale queue read is outstanding. Its old row must not reappear.
        hold = True
        with page.expect_request(lambda request: urlsplit(request.url).path == tasks):
            page.evaluate("""() => {
                window.sawTaskEnd = false;
                socket.once('task_ended', () => { window.sawTaskEnd = true; });
                window.dispatchEvent(new Event('metadata-run-submitted'));
            }""")
        queue = []
        run = dict(run, state='completed', processed=10, held=1,
                   exceptions=[dict(file='fixture.cbz', reason='Review needed')])
        ws.server.emit('task_ended', task)
        page.wait_for_function('window.sawTaskEnd === true')
        assert len(held) == 1, len(held)
        page.locator('#task-activity-active').focus()
        rows.evaluate("""list => {
            window.sawStaleTask = false;
            new MutationObserver(() => {
                window.sawStaleTask ||= list.textContent.includes('Stale task');
            }).observe(list, {childList: true, subtree: true});
        }""")
        hold = False
        held.pop().fulfill(json={'result': [dict(task, display_title='Stale task')]})
        expect(count).to_contain_text('10 / 10')
        expect(rows).to_be_empty()
        expect(page.locator('#task-activity-status')).to_have_text('No running or queued tasks.')
        assert not page.evaluate('window.sawStaleTask')
        page.get_by_role('button', name='Recent task runs').click()
        expect(rows).to_contain_text('Completed with exceptions')
        with page.expect_console_message(predicate=lambda msg: msg.text == 'Connected to WebSocket'):
            with page.expect_request(lambda request: urlsplit(request.url).path == tasks):
                page.evaluate('() => { socket.disconnect(); socket.connect(); }')
        assert (metadata, '') not in requests, requests
        assert errors == [], errors
        browser.close()


if __name__ == '__main__':
    run_fixture(smoke)
    print('Task state Chromium smoke passed: shared reads, hidden-tab pause, fallback polling, and live reconciliation.')
