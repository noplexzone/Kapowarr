"""HTTP-only Chromium smoke against a disposable Kapowarr at /qa.

Run with: python qa/add_volume_browser.py http://127.0.0.1:5656/qa
Only the catalog and root-folder responses are fixtures. No provider calls,
library writes, external assets or Socket.IO delivery are part of this test.
"""
from os import environ
from sys import argv
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import expect, sync_playwright


def smoke(base):
    url = urlsplit(base)
    if url.scheme != 'http' or url.hostname != '127.0.0.1' or url.path != '/qa' or url.query or url.fragment:
        raise ValueError('Expected a disposable loopback app at /qa')
    origin = f'{url.scheme}://{url.netloc}'
    query = 'Batman & Robin #2 + 100% é'
    publisher = 'Fixture "Press"'
    seen, pending, page_errors, writes = [], [], [], []
    root_folders = [{'id': 1, 'folder': '/fixture'}]
    fixture_status = 200

    def result(title):
        return dict(title=title, year=2020, translated=False, volume_number=1,
                    publisher=publisher, issue_count=3, is_tpb=False, already_added=None,
                    aliases=[], description='', comicvine_id=1, cover_link='', site_url='https://example.invalid/')

    def route_request(route):
        request = route.request
        target = urlsplit(request.url)
        if request.redirected_from or f'{target.scheme}://{target.netloc}' != origin:
            return route.abort()
        path = target.path
        if path.endswith('/socket.io.min.js'):
            return route.abort()
        if path == '/qa/api/volumes/search' and request.method == 'GET':
            term = parse_qs(target.query)['query'][0]
            seen.append(term)
            if term == 'Unreachable':
                return route.abort('internetdisconnected')
            if term.startswith('Pending'):
                pending.append(route)
                return
            rows = [] if term == 'Empty' else [result(term)]
            return route.fulfill(status=fixture_status, json={'result': rows, 'error': None})
        if path == '/qa/api/rootfolder' and request.method == 'GET':
            return route.fulfill(json={'result': root_folders, 'error': None})
        if request.method == 'GET' or (request.method == 'POST' and path == '/qa/api/auth'):
            return route.continue_()
        writes.append((request.method, path))
        return route.abort()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=environ.get('CHROMIUM_EXECUTABLE'),
                                             args=['--disable-gpu'])
        context = browser.new_context(viewport={'width': 390, 'height': 844}, service_workers='block')
        context.route('**/*', route_request)
        page = context.new_page()
        page.set_default_timeout(5000)
        page.on('pageerror', lambda error: page_errors.append(str(error)))
        page.clock.install()
        page.goto(f'{base}/add?{urlencode(dict(q=query, p=publisher, tpb="hide"))}')
        field = page.get_by_role('textbox', name='Search term')
        loading = page.locator('#search-loading')
        error = page.locator('#search-error-message')
        results = page.locator('#search-results .search-entry:visible')
        retry = page.get_by_role('button', name='Retry search')
        expect(results).to_have_count(1)
        expect(results.first).to_have_accessible_name(f'{query} (2020)')
        expect(page.locator('#filter-publisher')).to_have_value(publisher)
        expect(page.locator('#filter-tpb')).to_have_value('hide')
        assert seen == [query], seen

        def submit(term):
            field.fill(term)
            field.press('Enter')

        fixture_status = 503
        submit(query)
        expect(error).to_contain_text('Could not search Comic Vine')
        expect(loading).to_be_hidden()
        expect(field).to_have_value(query)
        fixture_status = 200
        retry.click()
        expect(results).to_have_count(1)
        expect(page.locator('#filter-publisher')).to_have_value(publisher)
        assert seen[-2:] == [query, query], seen

        fixture_status = 400
        submit(query)
        expect(error).to_contain_text('Comic Vine API key')
        fixture_status = 509
        retry.click()
        expect(page.locator('#search-rate-limited')).to_be_visible()
        expect(loading).to_be_hidden()
        fixture_status = 200
        submit('Unreachable')
        expect(error).to_contain_text('Could not search Comic Vine')
        submit('Empty')
        expect(page.locator('#search-empty')).to_be_visible()
        assert seen[-2:] == ['Unreachable', 'Empty'], seen

        def submit_pending(term):
            with page.expect_request(lambda request: request.url.endswith(f'query={term}')):
                submit(term)
            expect(loading).to_be_visible()

        submit_pending('Pending-timeout')
        page.clock.fast_forward(21000)
        expect(error).to_contain_text('The search timed out')
        expect(loading).to_be_hidden()
        pending[-1].fulfill(json={'result': [], 'error': None})

        submit_pending('Pending-stale')
        submit('Latest')
        expect(results.first).to_have_accessible_name('Latest (2020)')
        pending[-1].fulfill(json={'result': [result('Stale response')], 'error': None})
        expect(results.first).to_have_accessible_name('Latest (2020)')

        submit_pending('Pending-clear')
        page.get_by_role('button', name='Clear search').click()
        expect(page.locator('#search-explain')).to_be_visible()
        pending[-1].fulfill(json={'result': [result('Unexpected response')], 'error': None})
        expect(loading).to_be_hidden()
        expect(field).to_have_value('')
        expect(results).to_have_count(0)
        assert not urlsplit(page.url).query

        # Test browser history without revisiting the pending fixture.
        submit(query)
        expect(results.first).to_have_accessible_name(f'{query} (2020)')
        page.locator('#filter-publisher').select_option(publisher)
        submit('Latest')
        expect(results.first).to_have_accessible_name('Latest (2020)')
        page.go_back()
        expect(results.first).to_have_accessible_name(f'{query} (2020)')
        expect(page.locator('#filter-publisher')).to_have_value(publisher)
        page.go_forward()
        expect(results.first).to_have_accessible_name('Latest (2020)')

        root_folders.clear()
        before = len(seen)
        page.goto(f'{base}/add?q=No+root+deep+link')
        expect(page.locator('#search-blocked')).to_be_visible()
        assert len(seen) == before, seen
        assert not (page_errors or writes), (page_errors, writes)
        context.close()
        browser.close()
    print('Chromium Add Volume smoke passed: failure, retry, quota, network error, timeout, cancellation, history and no-root state.')


if __name__ == '__main__':
    smoke(argv[1])
