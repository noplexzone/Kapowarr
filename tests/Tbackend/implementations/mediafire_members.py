from asyncio import run
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import Mock, patch

from backend.base.custom_exceptions import DownloadLinkBroken, EnqueuingDownloadFailure
from backend.base.definitions import GCDownloadService
from backend.features import mediafire_members as mf
from backend.implementations.download_clients.MediaFire import MediaFireDownload
from backend.implementations.download_preppers.ddl import GetComics as gc


VOLUME = NS(title='The Mighty World of Marvel', alt_title=None, volume_number=1, year=1972, monitored=True)
TITLE = 'The Mighty World of Marvel #1 – 9 (1972-1974)'
ISSUES = [NS(id=i, calculated_issue_number=float(i), date=None) for i in range(1, 10)]


def member(number, stamp='', *, public=True, key=None, title=VOLUME.title):
    return f'{title} #{number:03} {stamp}.cbz', f'https://www.mediafire.com/file/{key or number}/fixture/file', public


class MediaFireMemberTests(TestCase):
    def test_only_member_does_not_grab_or_make_complete_copy_ambiguous(self):
        files = [member(1, '(07-10-1972)'), member(2, '(POTA_Only)'),
                 member(3, '(POTA ONLY)'), member(3)]
        rows = mf.plan_members(files, VOLUME, ISSUES, (1, 9), TITLE, {2, 3})
        self.assertEqual([(r[0], r[2]) for r in rows], [(3, member(3)[0])])

    def test_blank_catalog_dates_require_run_evidence_and_unique_missing_matches(self):
        files = [member(1, '(07-10-1972)'), member(2, '[1973--08-11]'), member(3, '(1983-01-01)'),
                 member(4), member(4, key='duplicate'), member(5, '(1974-01-01)'), member(6, public=False),
                 member(7, '(1974-18-01)'), member(8, '(1973-01-01)', title='The Mighty World of Marvel Annual')]
        def matches(inputs, other_runs=()):
            return [row[0] for row in mf.plan_members(inputs, VOLUME, ISSUES, (1, 9), TITLE, set(range(2, 10)), other_runs)]
        self.assertEqual(matches(files), [2, 5])
        self.assertEqual(matches(files[1:]), [])
        self.assertEqual(matches(files, (1974,)), [2])

    def test_listing_is_paginated_and_constructs_only_provider_urls(self):
        def response(number, more, revision='A'):
            ctx = Mock()
            r = ctx.__enter__ = Mock(return_value=NS(status_code=200, json=lambda: {'response': {
                'result': 'Success', 'folder_content': {'folderkey': 'folderKey', 'chunk_number': str(number),
                'files': [{'filename': f'Title #{number}.cbz', 'quickkey': f'key{number}',
                           'privacy': 'public', 'password_protected': 'no',
                           'links': {'normal_download': 'https://untrusted.test/'}}],
                'revision': revision, 'more_chunks': more}}}))
            ctx.__exit__ = Mock()
            return ctx
        with patch.object(mf, 'Session') as cls:
            session = cls.return_value.__enter__.return_value
            session.get.side_effect = [response(1, 'yes'), response(2, 'no')]
            rows = mf.list_members('folderKey')
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[1][1], 'https://www.mediafire.com/file/key2/Title%20%232.cbz/file')
            self.assertEqual([call.kwargs['params']['chunk'] for call in session.get.call_args_list], [1, 2])
            session.get.side_effect = [response(1, 'yes'), response(2, 'no', revision='B')]
            self.assertIsNone(mf.list_members('folderKey'))

    def test_prepper_queues_individual_members_and_never_touches_zip_mirror(self):
        prepper = gc.GetComicsPrepper('https://example.test/source', 1, 1)
        prepper.members_only = True
        folder = 'https://www.mediafire.com/folder/folderKey/Title'
        group = {'web_sub_title': TITLE, 'info': {'issue_number': (1.0, 9.0)}, 'links': {
            GCDownloadService.GETCOMICS: ['https://example.test/full.zip'], GCDownloadService.MEDIAFIRE: [folder]}}
        with patch.object(gc, 'Volume') as vol, patch.object(gc, 'get_db') as db, \
                patch.object(gc, 'list_members') as listing, patch.object(gc, 'blocklist_contains', return_value=False), \
                patch.object(gc, '_purify_link') as purify, patch.object(gc.DownloadClients, 'get_client') as client:
            vol.return_value.get_data.return_value = VOLUME
            vol.return_value.get_open_issues.return_value = [(2, 2.0), (3, 3.0)]
            vol.return_value.get_issues.return_value = ISSUES
            db.return_value.execute.side_effect = [[], NS(fetchall=lambda: [('prior', '3.0')])]
            listing.return_value = [member(1, '(07-10-1972)'), member(2, '(1973-05-01)'), member(3)]
            client.return_value.side_effect = lambda **kw: NS(**kw)
            path = prepper._GetComicsPrepper__test_paths
            downloads = run(path([[group]], []))
            self.assertEqual([(d.covered_issues, d.download_link) for d in downloads], [(2.0, member(2)[1])])
            purify.assert_not_called()
            with self.assertRaises(EnqueuingDownloadFailure):
                run(path([[dict(group, links={GCDownloadService.GETCOMICS: ['https://example.test/full.zip']})]], []))
            purify.assert_not_called()

    def test_direct_file_share_resolves_to_vendor_download_host(self):
        client = object.__new__(MediaFireDownload)
        client._download_link = member(2)[1]
        client._ssn = Mock()
        page = Mock(is_redirect=False, ok=True)
        page.__enter__ = Mock(return_value=page)
        page.__exit__ = Mock()
        client._ssn.get.return_value = page
        page.text = '<a id="downloadButton" href="https://download123.mediafire.com/path/file.cbz">Download</a>'
        self.assertEqual(client._convert_to_pure_link(), 'https://download123.mediafire.com/path/file.cbz')
        page.text = '<a id="downloadButton" href="https://untrusted.test/file.cbz">Download</a>'
        with self.assertRaises(DownloadLinkBroken):
            client._convert_to_pure_link()
