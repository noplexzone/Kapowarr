from dataclasses import replace
from io import BytesIO
from json import dumps
from os import link
from pathlib import Path
from shutil import copyfileobj
from sqlite3 import connect
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree.ElementTree import fromstring
from zipfile import ZipFile, ZipInfo

from flask import current_app
from werkzeug.datastructures import FileStorage

from backend.base.definitions import Constants, DownloadState
from backend.base.helpers import run_rar
from backend.features.bundle_import import (BundleBlocked, auto_import_bundle,
                                            match_bundle_import, pending_bundle_imports, recover_bundle_imports,
                                            resolve_bundle_import, stage_bundle, stage_comic_uploads)
from backend.features.import_matching import ReviewRecommendations
from backend.features.post_processing import PostProcessor
from backend.implementations.file_matching import scan_files
from frontend.api import api
from tests.sevenzip_fixture import sevenzip_bytes
from tests.Tbackend.implementations import issue_pack_conversion as fixture


class BundleImportTest(fixture.IssuePackConversionTest):
    def test_explicit_upload_disambiguates_same_number_without_touching_owned_file(self):
        series = 'The Unbeatable Squirrel Girl'
        self.db.execute("UPDATE issues SET issue_number='0', calculated_issue_number=0 WHERE id IN (1, 2)")
        stem = f'{series} (2015) #000'
        naming = '{series_name} ({year}) #{issue_number}'
        self.settings = replace(self.settings, rename_downloaded_files=True, write_comic_info=True,
                                file_naming=naming, file_naming_empty=naming)
        existing = self.folder / (stem + '.cbz')
        original, incoming = self.issue_bytes(0, 'Interlude'), self.issue_bytes(0, 'Beyond a Shadow')
        existing.write_bytes(original)
        self.db.execute('INSERT INTO files (id, filepath, size) VALUES (5, ?, ?)', (str(existing), len(original)))
        self.db.execute('INSERT INTO issues_files (file_id, issue_id, forced) VALUES (5, 2, 1)')
        self.db.connection.commit()
        stage_comic_uploads(1, [FileStorage(BytesIO(incoming), filename=f'{series} #0 (2015).cbz')])
        entry, = pending_bundle_imports()
        self.assertEqual(self.bindings(), [(2, str(existing))])
        match_bundle_import(entry['id'], 1, 1, entry['token'])
        entry, = pending_bundle_imports()
        resolve_bundle_import(entry['id'], 'import', entry['token'])
        destination = self.folder / (stem + ' [CV 201].cbz')
        self.assertEqual(self.bindings(), [(1, str(destination)), (2, str(existing))])
        self.assertEqual(existing.read_bytes(), original)
        with ZipFile(destination) as tagged, ZipFile(BytesIO(incoming)) as source:
            info = fromstring(tagged.read('ComicInfo.xml'))
            self.assertEqual(info.findtext('Number'), '0')
            self.assertEqual(info.findtext('Series'), f'{series} (2015)')
            self.assertIn('4000-201/', info.findtext('Web'))
            self.assertEqual({n: tagged.read(n) for n in source.namelist()},
                             {n: source.read(n) for n in source.namelist()})
        scan_files(1)
        self.assertEqual(self.bindings(), [(1, str(destination)), (2, str(existing))])

    def test_metadata_preview_compares_exact_links_and_holds_shared_archives(self):
        from backend.features.scan_credits import metadata_preview_page

        single = self.folder / 'single.cbz'
        shared = self.folder / 'shared.cbz'
        original = self.issue_bytes(1)
        for file_id, path in enumerate((single, shared), 1):
            path.write_bytes(original)
            self.db.execute('INSERT INTO files (id, filepath, size) VALUES (?, ?, ?)',
                            (file_id, str(path), len(original)))
        self.db.executemany('INSERT INTO issues_files (file_id, issue_id) VALUES (?, ?)',
                            ((1, 1), (2, 1), (2, 2)))
        preview = metadata_preview_page(1, 0)
        self.assertEqual([r['status'] for r in preview['files']], ['missing', 'held'])
        self.assertEqual(preview['files'][0]['issue_cv_id'], 201)
        self.assertEqual(preview['files'][0]['changes']['Number']['after'], '1')
        self.assertIn('exactly one issue', preview['files'][1]['reason'])
        self.assertIsNone(preview['after'])
        self.assertEqual((single.read_bytes(), shared.read_bytes()), (original, original))

    def test_mixed_pack_auto_imports_complete_files_and_holds_only_member(self):
        pack = self.folder.parent / 'incoming.zip'
        with ZipFile(pack, 'w') as z:
            z.writestr('The Unbeatable Squirrel Girl 001 (2015) (Story ONLY).cbz', self.issue_bytes(1))
            z.writestr('The Unbeatable Squirrel Girl 002 (2015).cbz', self.issue_bytes(2))
        ids = stage_bundle(pack, 1, (1, 2), 'Fixture')
        # The final gate also protects earlier staged entries with a blank reason.
        self.db.execute("UPDATE bundle_imports SET reason='', issue_id=1 WHERE id=?", (ids[0],))
        self.db.connection.commit()
        auto_import_bundle(ids)
        self.assertEqual([n for n, _ in self.bindings()], [2])
        hold, = pending_bundle_imports()
        self.assertIn('word ONLY', hold['reason'])
        self.assertTrue(hold['verified'])
        self.assertTrue(hold['can_import'])
        resolve_bundle_import(hold['id'], 'import', hold['token'])
        self.assertEqual([n for n, _ in self.bindings()], [1, 2])

    def test_original_direct_filename_is_checked_before_generated_name(self):
        from requests import Response
        from backend.implementations.download_clients.base import BaseDirectDownload

        response = Response()
        response.status_code = 200
        response.url = 'https://fixture.invalid/download.cbz'
        response.headers['Content-Disposition'] = "attachment; filename*=UTF-8''Issue%20%28Story-only%29.cbz"
        direct = BaseDirectDownload.__new__(BaseDirectDownload)
        direct._pure_link = response.url
        self.assertTrue(direct._is_partial_response(response))
        response.headers['Content-Disposition'] = 'attachment; filename="Lonely #1.cbz"'
        self.assertFalse(direct._is_partial_response(response))
        pack = self.folder.parent / 'clean-generated-name.cbz'
        pack.write_bytes(self.issue_bytes(1))
        download = SimpleNamespace(id=14, files=[str(pack)], volume_id=1, issue_id=1,
                                   partial_source_name=True, covered_issues=1., title='Fixture',
                                   source_name='GetComics', web_link=None, web_title=None,
                                   web_sub_title=None, state=DownloadState.IMPORTING_STATE)
        PostProcessor(download).success()
        self.assertTrue(pack.is_file())
        self.assertEqual(self.bindings(), [])
        self.assertIn('word ONLY', self.db.execute('SELECT failure_message FROM download_history').fetchone()[0])

    def test_unsplit_pack_and_torrent_copy_do_not_publish_only_files(self):
        from backend.features.post_processing import PostProcessorTorrentsCopy

        self.settings = replace(self.settings, extract_issue_ranges=False)
        pack = self.folder.parent / 'pack.cbz'
        with ZipFile(pack, 'w') as z:
            z.writestr('nested/Issue 001 Story.Only.cbz', self.issue_bytes(1))
        download = SimpleNamespace(id=14, files=[str(pack)], volume_id=1, issue_id=1,
                                   covered_issues=1., title='Fixture', source_name='GetComics',
                                   web_link=None, web_title=None, web_sub_title=None,
                                   state=DownloadState.IMPORTING_STATE)
        PostProcessor(download).success()
        self.assertTrue(pack.is_file())
        self.assertEqual(self.bindings(), [])
        torrent = self.folder.parent / 'torrent'
        torrent.mkdir()
        partial = torrent / 'Issue 001 POTA_ONLY.cbz'
        partial.write_bytes(self.issue_bytes(1))
        download.files = [str(torrent)]
        pp = PostProcessorTorrentsCopy(download)
        pp.seeding()
        pp.success()
        self.assertTrue(partial.is_file())
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertEqual(self.bindings(), [])

    def issue_bytes(self, number, label='packed'):
        content = BytesIO()
        with ZipFile(content, 'w') as comic:
            comic.writestr(ZipInfo('001.jpg'), f'{label} issue {number}')
        return content.getvalue()

    def pack(self, rar=False):
        bundle = self.folder.parent / 'incoming.zip'
        with ZipFile(bundle, 'w') as z:
            for n in range(1, 5):
                payload = self.issue_bytes(n)
                if rar and n == 1:
                    page = self.folder.parent / '001.jpg'
                    page.write_bytes(b'RAR page')
                    nested = page.with_suffix('.cbr')
                    self.assertEqual(run_rar(['a', '-ep', str(nested), str(page)]).returncode, 0)
                    payload = nested.read_bytes()
                z.writestr(f'GetComics.INFO/The Unbeatable Squirrel Girl {n:03} (2015).' +
                           ('cbr' if rar and n == 1 else 'cbz'), payload)
        return bundle

    def existing(self, *nums):
        paths = []
        for n in nums:
            p = self.folder / f'The Unbeatable Squirrel Girl {n:03} (2015).cbz'
            p.write_bytes(self.issue_bytes(n, 'original'))
            paths.append(p)
        scan_files(1)
        self.db.connection.commit()
        return paths

    def test_ddl_imports_missing_and_holds_existing_for_both_actions(self):
        old1, old2 = self.existing(1, 2)
        pack = self.pack(rar=True)
        download = SimpleNamespace(id=14, files=[str(pack)], volume_id=1, issue_id=None,
                                   covered_issues=(1, 4), title='Example bundle', source_name='GetComics',
                                   web_link=None, web_title=None, web_sub_title=None, state=DownloadState.IMPORTING_STATE)
        PostProcessor(download).success()
        self.assertFalse(pack.exists())
        self.assertEqual([n for n, _ in self.bindings()], [1, 2, 3, 4])
        self.assertEqual(old1.read_bytes(), self.issue_bytes(1, 'original'))
        self.assertEqual(old2.read_bytes(), self.issue_bytes(2, 'original'))
        hold1, hold2 = pending_bundle_imports()
        self.assertEqual([hold1['issue_number'], hold2['issue_number']], ['1', '2'])

        self.assertTrue(hold1['can_import'], hold1)
        resolve_bundle_import(hold1['id'], 'import', hold1['token'])
        resolve_bundle_import(hold2['id'], 'discard')
        self.assertEqual(pending_bundle_imports(), [])
        self.assertEqual(old2.read_bytes(), self.issue_bytes(2, 'original'))
        issue1 = Path(self.bindings()[0][1]); self.assertEqual(issue1.suffix, '.cbz')
        with ZipFile(issue1) as z:
            self.assertEqual(z.read('001.jpg'), b'RAR page')
        self.assertEqual([n for n, _ in self.bindings()], [1, 2, 3, 4])

    def test_pack_repacks_7z_by_signature_without_relaxing_issue_matching(self):
        pages = [('chapter/001.png', b'page data'), ('ComicInfo.xml', b'<ComicInfo/>')]
        seven = sevenzip_bytes(pages)
        corrupt = seven[:24]
        pack = self.folder.parent / 'incoming.7z'
        pack.write_bytes(sevenzip_bytes([
            ('nested/The Unbeatable Squirrel Girl 001 (2015).cbz', seven),
            ('nested/The Unbeatable Squirrel Girl 002 (2015).cb7', seven),
            ('Different Series 003 (2015).cbz', seven),
            ('The Unbeatable Squirrel Girl 004 (2015).cbz', corrupt),
        ]))
        download = SimpleNamespace(id=14, files=[str(pack)], volume_id=1, issue_id=None,
                                   covered_issues=(1, 4), title='7z bundle', source_name='GetComics',
                                   web_link=None, web_title=None, web_sub_title=None, state=DownloadState.IMPORTING_STATE)
        PostProcessor(download).success()
        self.assertFalse(pack.exists())
        self.assertEqual([number for number, _ in self.bindings()], [1, 2])
        for _, path in self.bindings():
            self.assertEqual(Path(path).suffix, '.cbz')
            with ZipFile(path) as comic:
                self.assertIsNone(comic.testzip())
                self.assertEqual({n: comic.read(n) for n in comic.namelist()}, dict(pages))
        unmatched, invalid = pending_bundle_imports()
        self.assertTrue(unmatched['verified'])
        self.assertIsNone(unmatched['issue_id'])
        self.assertFalse(invalid['verified'])
        self.assertIn('7z', invalid['reason'])
        staged = self.db.execute('SELECT staged_path FROM bundle_imports WHERE id=?', (invalid['id'],)).fetchone()[0]
        self.assertEqual((self.folder.parent / 'bundle-imports' / staged).read_bytes(), corrupt)

    def test_standalone_7z_in_cbz_download_is_imported_as_zip(self):
        comic = self.folder.parent / 'The Unbeatable Squirrel Girl 001 (2015).cbz'
        comic.write_bytes(sevenzip_bytes([('001.jpg', b'page')]))
        auto_import_bundle(stage_bundle(comic, 1, 1, 'Single issue'))
        (issue, path), = self.bindings()
        self.assertEqual(issue, 1)
        with ZipFile(path) as result:
            self.assertEqual(result.read('001.jpg'), b'page')

    def test_replacement_refuses_stale_or_shared_file_and_rolls_back_io_failure(self):
        old, = self.existing(1)
        ids = stage_bundle(self.pack(), 1, (1, 4), 'Example bundle')
        auto_import_bundle(ids)
        hold, = pending_bundle_imports()
        old.write_bytes(self.issue_bytes(1, 'changed'))
        with self.assertRaisesRegex(BundleBlocked, 'changed'):
            resolve_bundle_import(hold['id'], 'import', hold['token'])
        hold, = pending_bundle_imports()
        with patch('backend.features.bundle_import.FilesDB.add_file', side_effect=OSError('test')):
            with self.assertRaises(OSError):
                resolve_bundle_import(hold['id'], 'import', hold['token'])
        self.assertEqual(old.read_bytes(), self.issue_bytes(1, 'changed'))
        self.assertEqual(pending_bundle_imports(), [hold])
        self.db.execute('INSERT INTO issues_files(file_id, issue_id) SELECT id, 8 FROM files WHERE filepath=?', (str(old),))
        self.db.connection.commit()
        with self.assertRaisesRegex(BundleBlocked, 'shared'):
            resolve_bundle_import(hold['id'], 'import', hold['token'])
        self.assertEqual(old.read_bytes(), self.issue_bytes(1, 'changed'))

    def test_manual_import_copies_without_writer_then_retries_busy_publish(self):
        ids = stage_bundle(self.pack(), 1, (1, 4), 'Example bundle')
        hold = pending_bundle_imports()[0]
        self.assertEqual(hold['id'], ids[0])
        self.db.execute('PRAGMA busy_timeout=1')
        path = self.db.execute('PRAGMA database_list').fetchone()[2]
        writer = connect(path, timeout=0)
        self.addCleanup(writer.close)

        def copy_with_writer(incoming, output):
            writer.execute('BEGIN IMMEDIATE')  # Must succeed while import does its large copy.
            copyfileobj(incoming, output)

        with patch('backend.features.bundle_import.copyfileobj', side_effect=copy_with_writer), \
                patch('backend.internals.db.sleep', side_effect=lambda _: writer.rollback()) as backoff:
            self.assertTrue(resolve_bundle_import(hold['id'], 'import', hold['token']))
        backoff.assert_called_once()
        self.assertEqual([i for i, _ in self.bindings()], [1])

        hold = pending_bundle_imports()[0]
        writer.execute('BEGIN IMMEDIATE')
        try:
            with patch('backend.internals.db.sleep') as backoff:
                with self.assertRaisesRegex(BundleBlocked, 'database is busy'):
                    resolve_bundle_import(hold['id'], 'import', hold['token'])
            self.assertEqual(backoff.call_count, 2)
            self.assertEqual(pending_bundle_imports()[0], hold)
            self.assertFalse(list(self.folder.glob('.bundle-new-*')))
        finally:
            writer.rollback()
        self.assertTrue(resolve_bundle_import(hold['id'], 'import', hold['token']))
        self.assertEqual([i for i, _ in self.bindings()], [1, 2])

    def test_activity_api_reviews_each_file_and_requires_auth(self):
        old1, old2 = self.existing(1, 2)
        auto_import_bundle(stage_bundle(self.pack(), 1, (1, 4), 'Example bundle'))
        self.settings = replace(self.settings, api_key='bundle-fixture')
        current_app.register_blueprint(api, url_prefix='/api')
        path = '/api/activity/bundle-imports'
        count_path = '/api/activity/queue/count'
        auth = {'api_key': self.settings.api_key}
        with current_app.test_client() as client:
            self.assertEqual(client.get(path).status_code, 401)
            self.assertEqual(client.get(count_path).status_code, 401)
            baseline = client.get('/api/activity/queue', query_string=auth).json['result']
            first, second = client.get(path, query_string=auth).json['result']
            self.assertEqual(client.get(count_path, query_string=auth).json['result'], len(baseline) + 1)
            first_url = f"{path}/{first['id']}"
            self.assertEqual(client.post(first_url, json={'action': 'discard'}).status_code, 401)
            self.assertEqual(client.post(first_url, query_string=auth,
                                         json={'action': 'import', 'token': 'stale'}).status_code, 409)
            self.assertEqual(client.post(first_url, query_string=auth,
                                         json={'action': 'import', 'token': first['token']}).status_code, 200)
            self.assertEqual(client.post(f"{path}/{second['id']}", query_string=auth,
                                         json={'action': 'discard'}).status_code, 200)
            self.assertEqual(client.get(path, query_string=auth).json['result'], [])
            self.assertEqual(client.get(count_path, query_string=auth).json['result'], len(baseline))
        replacement = Path(self.bindings()[0][1])
        self.assertFalse(old1.exists() and old1 != replacement)
        self.assertEqual(replacement.read_bytes(), self.issue_bytes(1))
        self.assertEqual(old2.read_bytes(), self.issue_bytes(2, 'original'))

    def test_browser_upload_suggests_matches_then_requires_explicit_import(self):
        old, = self.existing(3)
        self.settings = replace(self.settings, api_key='bundle-fixture', rename_downloaded_files=True)
        current_app.register_blueprint(api, url_prefix='/api')
        auth = {'api_key': self.settings.api_key}
        upload = '/api/volumes/1/import-files'
        queue = '/api/activity/bundle-imports'
        page = self.folder.parent / '001.jpg'
        page.write_bytes(b'RAR fixture page')
        archive = page.with_suffix('.cbr')
        self.assertEqual(run_rar(['a', '-ep', str(archive), str(page)]).returncode, 0)
        rar = archive.read_bytes()
        with current_app.test_client() as client:
            def post(files, **kwargs):
                return client.post(upload, content_type='multipart/form-data',
                                   data={'files': [(BytesIO(body), name) for name, body in files]}, **kwargs)

            self.assertEqual(post([('issue.cbz', self.issue_bytes(1))]).status_code, 401)
            self.assertEqual(post([('../unsafe.cbz', self.issue_bytes(1))], query_string=auth).status_code, 400)
            over = post([('issue.cbz', self.issue_bytes(1))] * (Constants.COMIC_UPLOAD_MAX_FILES + 1),
                        query_string=auth)
            self.assertEqual(over.status_code, 413, over.json)
            self.assertEqual(pending_bundle_imports(), [])
            response = post([
                ('The Unbeatable Squirrel Girl #001 (2015) [upload].cbr', rar),
                ('mystery.cbz', self.issue_bytes(2)),
                ('The Unbeatable Squirrel Girl #003 (2015).cbz', self.issue_bytes(3)),
                ('The Unbeatable Squirrel Girl #004 (2015).cbz', self.issue_bytes(4)),
                ('The Unbeatable Squirrel Girl #004 (2015) [alt].cbz', self.issue_bytes(4)),
                ('broken.cbz', b'not an archive'),
            ], query_string=auth)
            self.assertEqual(response.status_code, 201, response.json)
            group = response.json['result']['group']
            self.assertEqual(self.bindings(), [(3, str(old))])
            files = client.get(queue, query_string=auth).json['result']
            self.assertTrue(all(f['uploaded'] and f['group'] == group for f in files))
            self.assertEqual([f['issue_id'] for f in files], [1, None, 3, 4, 4, None])
            first, mystery, conflict, _, _, broken = files
            self.assertEqual(conflict['existing'], [old.name])
            self.assertFalse(broken['verified'])

            def action(file, verb, **fields):
                return client.post(f"{queue}/{file['id']}", query_string=auth,
                                   json=dict(action=verb, token=file['token'], **fields))

            self.assertEqual(action(broken, 'match', volume_id=1, issue_id=5).status_code, 409)
            self.assertEqual(action(mystery, 'import').status_code, 409)
            self.assertEqual(action(mystery, 'match', volume_id=1, issue_id=2).status_code, 200)
            self.assertEqual(action(mystery, 'import').status_code, 409)  # Pre-edit review is stale.
            mystery = next(f for f in pending_bundle_imports() if f['id'] == mystery['id'])
            self.assertEqual(action(first, 'import').status_code, 200)
            self.assertEqual(action(mystery, 'import').status_code, 200)
            one, two, three = self.bindings()
            self.assertEqual([one[0], two[0], three[0]], [1, 2, 3])
            target = Path(one[1])
            self.assertEqual(target.suffix, '.cbz')
            self.assertNotIn('[upload]', target.name)
            self.assertIn('Squirrel Girl', target.name)
            with ZipFile(target) as converted:
                self.assertEqual(converted.read('001.jpg'), page.read_bytes())
            self.assertEqual(Path(two[1]).read_bytes(), self.issue_bytes(2))
            self.assertEqual(old.read_bytes(), self.issue_bytes(3, 'original'))
            self.assertEqual(len(pending_bundle_imports()), 4)

    def test_undated_upload_uses_comicinfo_to_confirm_the_run(self):
        self.db.execute('UPDATE issues SET date=NULL WHERE volume_id=1')
        self.db.connection.commit()
        self.settings = replace(self.settings, api_key='bundle-fixture')
        current_app.register_blueprint(api, url_prefix='/api')

        def comic(series='The Unbeatable Squirrel Girl', number='001', run='2015', year=''):
            content = BytesIO()
            with ZipFile(content, 'w') as archive:
                archive.writestr('001.jpg', b'page')
                archive.writestr('nested/ComicInfo.xml', f'<ComicInfo><Series>{series}</Series>'
                                 f'<Number>{number}</Number><Volume>{run}</Volume><Year>{year}</Year></ComicInfo>')
            content.seek(0)
            return content

        files = [
            (comic(), 'The Unbeatable Squirrel Girl 001 (2016).cbz'),
            (comic(run='2016', number='2'), 'The Unbeatable Squirrel Girl 002 (2016).cbz'),
            (comic(number='2'), 'The Unbeatable Squirrel Girl 003 (2016).cbz'),
            (comic(series='Other Series', number='4'), 'The Unbeatable Squirrel Girl 004 (2016).cbz'),
            (comic(number='2', year='2017'), 'The Unbeatable Squirrel Girl 002 (2016) (Variant).cbz'),
            (comic(), 'Other Series 001 (2016).cbz'),
        ]
        with current_app.test_client() as client:
            response = client.post('/api/volumes/1/import-files', data={'files': files},
                                   query_string={'api_key': self.settings.api_key})
        self.assertEqual(response.status_code, 201, response.json)
        self.assertEqual([r[0] for r in self.db.execute('SELECT issue_id FROM bundle_imports ORDER BY id')],
                         [1, None, None, None, None, None])
        self.assertEqual(self.bindings(), [])

    def test_one_upload_matches_the_only_issue_but_requires_import(self):
        self.db.execute('DELETE FROM issues WHERE id != 8')
        self.db.connection.commit()
        self.settings = replace(self.settings, api_key='bundle-fixture')
        current_app.register_blueprint(api, url_prefix='/api')
        auth = {'api_key': self.settings.api_key}
        with current_app.test_client() as client:
            response = client.post('/api/volumes/1/import-files', query_string=auth,
                                   data={'files': [(BytesIO(self.issue_bytes(8)), 'random.cbz')]})
            self.assertEqual(response.status_code, 201, response.json)
            row, = pending_bundle_imports()
            self.assertEqual((row['issue_id'], row['can_import']), (8, True))
            auto_import_bundle([row['id']])
            self.assertEqual(self.bindings(), [])
            response = client.post(f"/api/activity/bundle-imports/{row['id']}", query_string=auth,
                                   json=dict(action='import', token=row['token']))
            self.assertEqual(response.status_code, 200, response.json)
            response = client.post('/api/volumes/1/import-files', query_string=auth,
                                   data={'files': [(BytesIO(b'invalid'), 'broken.cbz')]})
            self.assertEqual(response.status_code, 201, response.json)
        broken, = pending_bundle_imports()
        self.assertIsNone(broken['issue_id'])
        self.assertFalse(broken['can_import'])
        (issue, path), = self.bindings()
        self.assertEqual(issue, 8)
        self.assertEqual(Path(path).read_bytes(), self.issue_bytes(8))

    def test_manual_recovery_import_preserves_download_source_and_queue(self):
        pack = self.pack()
        original = pack.read_bytes()
        self.db.execute('''INSERT INTO download_queue(id, volume_id, client_type, download_link, source_type, source_name)
                           VALUES (14, 1, 'getcomics', 'fixture', 'GetComics', 'GetComics')''')
        self.db.connection.commit()
        queued = tuple(self.db.execute('SELECT * FROM download_queue WHERE id=14').fetchone())
        self.settings = replace(self.settings, api_key='bundle-fixture')
        current_app.register_blueprint(api, url_prefix='/api')
        auth = {'api_key': self.settings.api_key}
        with current_app.test_client() as client, ZipFile(pack) as archive:
            member = archive.namelist()[0]
            expected = archive.read(member)
            with archive.open(member) as stream:
                upload = client.post('/api/volumes/1/import-files', query_string=auth,
                                     data={'files': [(stream, Path(member).name)]})
            self.assertEqual(upload.status_code, 201, upload.json)
            self.assertEqual(self.bindings(), [])
            row, = pending_bundle_imports()
            self.assertEqual(row['issue_id'], 1)
            result = client.post(f"/api/activity/bundle-imports/{row['id']}", query_string=auth,
                                 json={'action': 'import', 'token': row['token']})
            self.assertEqual(result.status_code, 200, result.json)
        (issue_id, path), = self.bindings()
        self.assertEqual(issue_id, 1)
        self.assertEqual(Path(path).read_bytes(), expected)
        self.assertEqual(pack.read_bytes(), original)
        self.assertEqual(tuple(self.db.execute('SELECT * FROM download_queue WHERE id=14').fetchone()), queued)

    def test_upload_accepts_maximum_file_count(self):
        self.db.connection.commit()
        self.settings = replace(self.settings, api_key='bundle-fixture')
        current_app.register_blueprint(api, url_prefix='/api')
        files = [(BytesIO(self.issue_bytes(1)), f'Unmatched {i}.cbz')
                 for i in range(Constants.COMIC_UPLOAD_MAX_FILES)]
        with current_app.test_client() as client:
            response = client.post('/api/volumes/1/import-files', data={'files': files},
                                   query_string={'api_key': self.settings.api_key})
        self.assertEqual(response.status_code, 201, response.json)
        self.assertEqual(len(pending_bundle_imports()), Constants.COMIC_UPLOAD_MAX_FILES)

    def test_interrupted_replacement_restores_original_and_keeps_review(self):
        old, = self.existing(1)
        auto_import_bundle(stage_bundle(self.pack(), 1, (1, 4), 'Example bundle'))
        hold, = pending_bundle_imports()
        staged = self.folder.parent / 'bundle-imports' / self.db.execute(
            'SELECT staged_path FROM bundle_imports WHERE id=?', (hold['id'],)).fetchone()[0]
        # File state after publishing but before committing the DB transaction.
        backup = old.with_name('.bundle-replaced-test.bak')
        temp = old.with_name('.bundle-new-test')
        journal = staged.with_suffix('.publish')
        journal.write_text(dumps(dict(id=hold['id'], temp=str(temp), destination=str(old),
                                     extension='cbz', backups=[(str(old), str(backup))])))
        old.rename(backup)
        temp.write_bytes(staged.read_bytes())
        link(temp, old)
        recover_bundle_imports()
        self.assertEqual(old.read_bytes(), self.issue_bytes(1, 'original'))
        self.assertEqual(pending_bundle_imports(), [hold])
        self.assertTrue(staged.exists())
        self.assertFalse(any(p.exists() for p in (journal, temp, backup)))

    def test_punisher_cover_year_and_optional_skip(self):
        self.db.execute("UPDATE volumes SET title='The Punisher', year=2011 WHERE id=1")
        self.db.execute("UPDATE issues SET date='2011-11-16' WHERE id=5")
        self.db.execute("UPDATE issues SET date='2011-12-07' WHERE id=6")
        self.db.connection.commit()
        poster = 'The Omega Effect (2012) (Adi Granov Variant Cover Poster Join) (ScanDog & theProletariat-DCP).cbr'
        covers = ['The Punisher 005 (2012) (Cover ONLY).cbz', 'The Omega Effect (2012) (Covers ONLY).cbz']
        pack = self.folder.parent / 'punisher.zip'
        with ZipFile(pack, 'w') as archive:
            for n in (5, 6):
                archive.writestr(f'The Punisher {n:03} (2012) (Digital) (Zone-Empire).cbr', self.issue_bytes(n))
            for name in [poster, *covers]:
                archive.writestr(name, self.issue_bytes(0))
        ids = stage_bundle(pack, 1, (1, 8), 'Punisher pack')
        assert ids is not None
        self.assertEqual(len(ids), 5)
        self.assertTrue(all(not row['can_import'] for row in pending_bundle_imports() if row['name'] in covers))
        for id_ in ids:
            resolve_bundle_import(id_, 'discard')
        self.settings = replace(self.settings, discard_cover_only_downloads=True)
        auto_import_bundle(stage_bundle(pack, 1, (1, 8), 'Punisher pack'))
        self.assertEqual([n for n, _ in self.bindings()], [5, 6])
        remaining, = pending_bundle_imports()
        self.assertEqual(remaining['name'], poster)
        self.assertIsNone(remaining['issue_id'])
        with ZipFile(pack, 'w') as archive:
            archive.writestr(covers[0], self.issue_bytes(5))
        self.assertEqual(stage_bundle(pack, 1, None, 'Covers'), [])
        self.assertEqual(len(pending_bundle_imports()), 1)

    def test_undated_issues_use_anchored_pack_and_same_run_dates(self):
        self.db.execute("UPDATE volumes SET title='Silver Surfer', year=1968 WHERE id=1")
        self.db.execute('UPDATE issues SET date=NULL')
        self.db.execute("UPDATE issues SET date='1969-07-08' WHERE id=8")
        self.db.execute("INSERT INTO issues VALUES (18,1,218,'18',18,'Last','',NULL,1)")
        self.db.execute("INSERT INTO volumes (id,comicvine_id,title,year,root_folder) VALUES (2,102,'The Silver Surfer',1987,1)")
        self.db.execute("INSERT INTO issues VALUES (19,2,219,'18',18,'Reboot','1989-01-01',NULL,1)")
        self.db.connection.commit()
        pack = self.folder.parent / 'surfer.zip'
        with ZipFile(pack, 'w') as archive:
            for name in ('Silver Surfer 004 (1969)', 'Silver Surfer 018 (1970)',
                         'Silver Surfer 007 (1987)', 'Silver Surfer Annual 005 (1969)'):
                archive.writestr(name + '.cbz', self.issue_bytes(name))
        title = 'The Silver Surfer 004 - 018 (1968)'
        ids = stage_bundle(pack, 1, (4, 18), 'Unknown pack')
        self.assertTrue(all(row[0] is None for row in self.db.execute('SELECT issue_id FROM bundle_imports')))
        for id_ in ids:
            resolve_bundle_import(id_, 'discard')
        self.db.execute("UPDATE volumes SET year=1969 WHERE id=2")
        self.db.execute('UPDATE issues SET date=NULL WHERE id=19')
        self.db.connection.commit()
        ids = stage_bundle(pack, 1, (4, 18), title)
        self.assertEqual([row[0] for row in self.db.execute('SELECT issue_id FROM bundle_imports ORDER BY id')],
                         [4, None, None, None])
        for id_ in ids:
            resolve_bundle_import(id_, 'discard')
        self.db.execute("UPDATE volumes SET year=1987 WHERE id=2")
        self.db.connection.commit()
        auto_import_bundle(stage_bundle(pack, 1, (4, 18), title))
        self.assertEqual([n for n, _ in self.bindings()], [4, 18])
        self.assertEqual(len(pending_bundle_imports()), 2)

    def test_annual_parent_year_requires_parent_evidence_and_first_issue(self):
        self.db.execute("UPDATE volumes SET title='The New Mutants Annual', year=1984 WHERE id=1")
        self.db.execute('UPDATE issues SET date=NULL WHERE id IN (2,3,5,6,7)')
        self.db.execute("UPDATE issues SET date='1984-10-02' WHERE id=1")
        self.db.execute("UPDATE issues SET date='1988-05-03' WHERE id=4")
        self.db.execute("UPDATE issues SET date='1992-04-01' WHERE id=8")
        self.db.connection.commit()
        pack = self.folder.parent / 'annuals.zip'
        with ZipFile(pack, 'w') as archive:
            for n, year in ((1, 1983), (2, 1986), (3, 1987), (4, 1987), (5, 1989), (6, 1990), (7, 1991), (8, 1991)):
                archive.writestr(f'New Mutants Annual {n:02} ({year}).cbz', self.issue_bytes(n))
        title = 'The New Mutants Annual 001 - 008 (1984)'
        ids = stage_bundle(pack, 1, (1, 8), title)
        self.assertIsNone(self.db.execute('SELECT issue_id FROM bundle_imports ORDER BY id').fetchone()[0])
        for id_ in ids:
            resolve_bundle_import(id_, 'discard')
        self.db.execute("INSERT INTO volumes (id,comicvine_id,title,year,root_folder) VALUES (2,102,'The New Mutants',1983,1)")
        self.db.execute("INSERT INTO issues VALUES (9,2,209,'1',1,'Parent','1983-03-01',NULL,1)")
        self.db.execute("INSERT INTO issues VALUES (10,2,210,'2',2,'Parent','1984-04-01',NULL,1)")
        self.db.connection.commit()
        auto_import_bundle(stage_bundle(pack, 1, (1, 8), title))
        self.assertEqual([n for n, _ in self.bindings()], [1, 2, 3, 5, 6, 7])
        self.assertEqual([r[0] for r in self.db.execute('SELECT issue_id FROM bundle_imports ORDER BY id')], [None, None])

    def test_spectre_underscore_issue_and_single_issue_edit_are_review_only(self):
        self.db.execute("UPDATE volumes SET title='The Spectre', year=1992 WHERE id=1")
        self.db.execute('UPDATE issues SET date=NULL WHERE volume_id=1')
        self.db.connection.commit()
        stems = ('The Spectre, 1993-10-00 (_01) An (First-Credit) rip, and (Second-Credit) (digital-TPB- single issue edit)',
                 'The Spectre, 1993-11-00 (_02) (Second-Credit) (digital-TPB- single issue edit)',
                 'The Spectre, 1993-12-00 (_03) (digital) (Third-Credit)')
        bundle = self.folder.parent / 'spectre.zip'
        with ZipFile(bundle, 'w') as archive:
            for n, stem in enumerate(stems, 1):
                archive.writestr(stem + '.cbz', self.issue_bytes(n))
        ids = stage_bundle(bundle, 1, (1, 3), 'The Spectre 001 - 003 (1992)')
        auto_import_bundle(ids)
        self.assertEqual(self.bindings(), [])
        self.assertEqual([row[0] for row in self.db.execute('SELECT issue_id FROM bundle_imports ORDER BY id')],
                         [None, None, None])
        self.assertEqual([(row['issue_number'], row['can_import']) for row in pending_bundle_imports()],
                         [('1', True), ('2', True), ('3', True)])
        recommend = ReviewRecommendations(self.db)
        stem = 'The Spectre, 1993-10-00 '
        for suffix in ('(_01) (TPB)', '(_01) (Volume 2)', '(_01-_03) (digital)',
                       '(_01) (Omnibus) (digital-TPB- single issue edit)',
                       '(_01) An (TPB) rip, and (Second-Credit) (digital-TPB- single issue edit)'):
            with self.subTest(suffix=suffix):
                self.assertIsNone(recommend.for_file(stem + suffix + '.cbr', 1))

    def test_adventure_story_credits_are_review_only_and_competing_copies_stay_unselected(self):
        self.db.execute("UPDATE volumes SET title='Adventure Comics', year=1938 WHERE id=1")
        self.db.execute('UPDATE issues SET issue_number=CAST(id+230 AS TEXT), calculated_issue_number=id+230, date=NULL')
        self.db.connection.commit()
        stem = 'Adventure Comics {}-Superboy, Aquaman, GA'
        def staged(number, tag=' ctc (12-1956)'):
            return stage_comic_uploads(1, [FileStorage(BytesIO(self.issue_bytes(number)),
                                                      filename=stem.format(number) + tag + '.cbz')])

        staged(231)
        staged(232, ' w_Speedy 1st DC ctc (01-1957)')
        staged(233, ' ctc 36p (02-1957)')
        first, second, third = pending_bundle_imports()
        self.assertEqual([r['issue_number'] for r in (first, second, third)], ['231', '232', '233'])
        ids = [r['id'] for r in (first, second, third)]
        auto_import_bundle(ids)
        self.assertEqual(self.bindings(), [])
        self.assertEqual([r[0] for r in self.db.execute('SELECT issue_id FROM bundle_imports ORDER BY id')],
                         [None, None, None])

        staged(232)
        stage_comic_uploads(1, [FileStorage(BytesIO(self.issue_bytes(233)), filename='Adventure Comics 233 (alt).cbz')])
        rows = pending_bundle_imports()
        self.assertEqual([r['issue_number'] for r in rows], ['231', None, None, None, '233'])
        self.assertFalse(any(r['can_import'] for r in rows[1:4]))
        self.assertTrue(rows[4]['competing_copy'])
        with self.assertRaisesRegex(BundleBlocked, 'changed'):
            resolve_bundle_import(second['id'], 'import', second['token'])
        self.assertEqual(self.bindings(), [])
        resolve_bundle_import(first['id'], 'import', first['token'])
        staged(231)
        self.assertIsNone(pending_bundle_imports()[-1]['issue_id'])

        recommend = ReviewRecommendations(self.db)
        for name in (stem.format('231-232') + ' ctc (12-1956).cbz',
                     stem.format(231) + ' ctc (12-1956) (TPB).cbz',
                     stem.format(231) + ' ctc (12-1956) (Volume 2).cbz',
                     stem.format(231) + ' ctc ONLY (12-1956).cbz',
                     'Another Series 231-Superboy, Aquaman, GA ctc (12-1956).cbz'):
            with self.subTest(name=name):
                self.assertIsNone(recommend.for_file(name, 1))

    def test_adventure_story_credit_variants_require_a_single_issue_in_the_selected_run(self):
        self.db.execute("UPDATE volumes SET title='Adventure Comics', year=1938 WHERE id=1")
        self.db.execute('UPDATE issues SET issue_number=CAST(id+290 AS TEXT), calculated_issue_number=id+290, date=NULL WHERE volume_id=1')
        self.db.execute("INSERT INTO volumes (id,comicvine_id,title,year,root_folder) VALUES (2,102,'Adventure Comics',2009,1)")
        self.db.execute("INSERT INTO issues VALUES (9,2,209,'291',291,'Other run','2009-12-01',NULL,1)")
        self.db.connection.commit()
        recommend = ReviewRecommendations(self.db)
        credits = ('Superboy, Aquaman, Congorilla ctc (07-1960)',
                   'Superboy, Aquaman, GA 35p (08-1959)',
                   'Superboy, Congorilla ctc (02-1961)',
                   'Superboy & the Legion of Super-Heroes, Aquaman ctc (03-1961)',
                   'Superboy & the Legion of Super-Heroes, Bizarro ctc +(R) (11-1961)',
                   'Superboy & the Legion of Super-Heroes, Bizarro ctc 36p (alt brighter)(02-1962)',
                   'Superboy, Aquaman, GA ctc 36p (alt) (11-1958)',
                   'Superboy, Bizarro (04-1962)')
        for issue_id, tail in enumerate(credits, 1):
            with self.subTest(tail=tail):
                name = f'Adventure Comics {290 + issue_id}-{tail}.cbr'
                target = recommend.for_file(name, 1)
                self.assertIsNotNone(target)
                self.assertEqual((target['issue_id'], target['volume_id'], target['guard_competing_copies']), (issue_id, 1, True))
                self.assertIsNone(recommend.for_file(name, 2))

        for tail in ('Superboy, Bizarro ONLY (04-1962)', 'Superboy, Bizarro TPB (04-1962)',
                     'Superboy, Bizarro (Vol 2) (04-1962)', 'Superboy, Bizarro (facsimile) (04-1962)',
                     'Superboy, Bizarro 295 (04-1962)', 'Superboy, Bizarro (alt complete run) (04-1962)'):
            with self.subTest(tail=tail):
                self.assertIsNone(recommend.for_file(f'Adventure Comics 291-{tail}.cbr', 1))

    def test_teen_titans_vol05_is_review_only_and_does_not_pick_competing_copies(self):
        self.db.execute("UPDATE volumes SET comicvine_id=75697, title='Teen Titans', year=2014, volume_number=1 WHERE id=1")
        self.db.execute("UPDATE issues SET date='2014-07-16' WHERE id=1")
        self.db.execute("UPDATE issues SET date='2015-01-21' WHERE id=6")
        self.db.connection.commit()
        template = 'Teen Titans Vol05 {} ({}) (Digital) (HD) (Thornn-Empire).cbz'
        first = template.format('001', 2014)
        sixth = template.format('006', 2014).replace(' (HD)', '')
        recommender = ReviewRecommendations(self.db)
        for bad in (template.format('001', 2015), template.format('025', 2016),
                    first.replace('001', '001-002'), first.replace('(HD)', '(TPB)')):
            self.assertIsNone(recommender.for_file(bad, 1))
        self.assertIsNone(recommender.for_file(first, 2))
        for number, name in ((1, first), (6, sixth)):
            stage_comic_uploads(1, [FileStorage(BytesIO(self.issue_bytes(number)), filename=name)])
        rows = pending_bundle_imports()
        self.assertEqual([r['issue_id'] for r in rows], [1, 6])
        self.assertEqual([r[0] for r in self.db.execute('SELECT issue_id FROM bundle_imports ORDER BY id')], [None, None])
        auto_import_bundle([r['id'] for r in rows])
        self.assertEqual(self.bindings(), [])
        stage_comic_uploads(1, [FileStorage(BytesIO(self.issue_bytes(1)), filename='Teen Titans 001 (2014).cbz')])
        first_copy, other_issue, second_copy = pending_bundle_imports()
        self.assertTrue(first_copy['competing_copy'] and second_copy['competing_copy'])
        self.assertIsNone(first_copy['issue_id'])
        self.assertEqual(other_issue['issue_id'], 6)
        with self.assertRaisesRegex(BundleBlocked, 'changed'):
            resolve_bundle_import(rows[0]['id'], 'import', rows[0]['token'])

    def test_batman_legends_scan_requires_original_run_and_holds_competing_copies(self):
        self.db.execute("UPDATE volumes SET comicvine_id=4200, title='Legends of the Dark Knight', year=1989 WHERE id=1")
        self.db.execute('UPDATE issues SET date=NULL WHERE id=1')
        self.db.connection.commit()
        name = 'Batman_-_Legends_of_the_Dark_Knight_001_(1989)_(digital-Empire).cbz'
        recommender = ReviewRecommendations(self.db)
        self.assertIsNone(recommender.for_file(name, 2))
        for bad in (name.replace('001', '037'), name.replace('001', '001-002'),
                    name.replace('1989', '1993'), name.replace('digital-Empire', 'TPB')):
            self.assertIsNone(recommender.for_file(bad, 1, restrict_volume=True))

        stage_comic_uploads(1, [FileStorage(BytesIO(self.issue_bytes(1)), filename=name)])
        row, = pending_bundle_imports()
        self.assertEqual((row['volume_id'], row['issue_id']), (1, 1))
        self.assertIsNone(self.db.execute('SELECT issue_id FROM bundle_imports').fetchone()[0])
        auto_import_bundle([row['id']])
        self.assertEqual(self.bindings(), [])

        stage_comic_uploads(1, [FileStorage(BytesIO(self.issue_bytes(1)),
                                            filename='Legends of the Dark Knight 001 (1989).cbz')])
        copies = pending_bundle_imports()
        self.assertEqual(len(copies), 2)
        self.assertTrue(all(copy['competing_copy'] for copy in copies))
        with self.assertRaisesRegex(BundleBlocked, 'changed'):
            resolve_bundle_import(row['id'], 'import', row['token'])

    def test_space_odyssey_scan_preserves_numeric_title_in_manual_review(self):
        self.db.execute("UPDATE volumes SET comicvine_id=2854, title='2001, A Space Odyssey', "
                        'year=1976, volume_number=1 WHERE id=1')
        self.db.execute('UPDATE issues SET date=NULL WHERE id=2')
        self.db.connection.commit()
        first = '2001 - A Space Odyssey v1 01.cbz'
        second = '2001 - A Space Odyssey v1 02.cbz'
        recommend = ReviewRecommendations(self.db)
        self.assertIsNone(recommend.for_file(first, 2))
        self.assertIsNone(recommend.for_file(first, None))
        for bad in (first.replace('v1', 'v2'), first.replace('01.cbz', '00.cbz'),
                    first.replace('01.cbz', '11.cbz'), first.replace('01.cbz', '01-02.cbz'),
                    first.replace('01.cbz', '01 (TPB).cbz')):
            self.assertIsNone(recommend.for_file(bad, 1))
        for number, name in ((1, first), (2, second)):
            stage_comic_uploads(1, [FileStorage(BytesIO(self.issue_bytes(number)), filename=name)])
        rows = pending_bundle_imports()
        self.assertEqual([r['issue_id'] for r in rows], [1, 2])
        self.assertEqual([r[0] for r in self.db.execute('SELECT issue_id FROM bundle_imports ORDER BY id')], [None, None])
        auto_import_bundle([r['id'] for r in rows])
        self.assertEqual(self.bindings(), [])
        stage_comic_uploads(1, [FileStorage(BytesIO(self.issue_bytes(1, 'variant')), filename=first)])
        self.assertEqual(sum(row['competing_copy'] for row in pending_bundle_imports()), 2)
        with self.assertRaisesRegex(BundleBlocked, 'changed'):
            resolve_bundle_import(rows[0]['id'], 'import', rows[0]['token'])
        self.db.execute('UPDATE issues SET calculated_issue_number=2 WHERE id=3')
        self.assertIsNone(recommend.for_file(second, 1))

    def test_milestone_ordinal_is_not_the_issue_and_does_not_cross_xombi_runs(self):
        self.db.execute("UPDATE volumes SET comicvine_id=5455, title='Xombi', year=1994, volume_number=1 WHERE id=1")
        self.db.execute("UPDATE volumes SET comicvine_id=39362, title='Xombi', year=2011, volume_number=1 WHERE id=2")
        self.db.connection.commit()
        old = '174 Xombi 001 (1994) (820am-DCP).cbz'
        new = '195 Xombi 01 (2011) (Minutemen-TewSaxony).cbr'
        recommend = ReviewRecommendations(self.db)
        for bad in (old.replace('001', '001-002'), old.replace('(820am-DCP)', '(TPB)'),
                    old.replace('(1994)', '(2011)'), new):
            self.assertIsNone(recommend.for_file(bad, 1))
        self.assertIsNone(recommend.for_file(old, 2))
        self.assertIsNone(recommend.for_file('195 Xombi 01.cbr', 2))
        self.assertIsNone(recommend.for_file(old, None))
        stage_comic_uploads(1, [FileStorage(BytesIO(self.issue_bytes(1)), filename=old)])
        row, = pending_bundle_imports()
        self.assertEqual((row['volume_id'], row['issue_id'], row['issue_number']), (1, 1, '1'))
        self.assertIsNone(self.db.execute('SELECT issue_id FROM bundle_imports').fetchone()[0])
        auto_import_bundle([row['id']])
        self.assertEqual(self.bindings(), [])
        stage_comic_uploads(1, [FileStorage(BytesIO(self.issue_bytes(1, 'variant')), filename=old)])
        self.assertTrue(all(r['competing_copy'] and not r['can_import'] for r in pending_bundle_imports()))
        with self.assertRaisesRegex(BundleBlocked, 'changed'):
            resolve_bundle_import(row['id'], 'import', row['token'])

    def test_milestone_title_alias_and_exact_miniseries_totals(self):
        for catalog_id, title, year, name, bad in (
            (25359, 'Heroes', 1996, '231 The World Needs Heroes 001 (1996) (Mart-DCP).cbr', '001-006'),
            (24145, 'Static Shock: Rebirth of the Cool', 2001, '265 Static Shock - Rebirth of the Cool 001 (2001) of4.cbr', '001-004'),
            (31371, 'Milestone Forever', 2010, '269 Milestone Forever 001 (of 2) (2010).cbr', '001-002'),
        ):
            with self.subTest(title=title):
                self.db.execute('UPDATE volumes SET comicvine_id=?, title=?, year=?, volume_number=1 WHERE id=1',
                                (catalog_id, title, year))
                recommend = ReviewRecommendations(self.db)
                self.assertEqual(recommend.for_file(name, 1)['issue_id'], 1)
                self.assertIsNone(recommend.for_file(name.replace('001', bad), 1))
                self.assertIsNone(recommend.for_file(name, 2))
                wrong_total = name.replace('of4', 'of5').replace('of 2', 'of 3')
                if wrong_total != name:
                    self.assertIsNone(recommend.for_file(wrong_total, 1))
                self.db.execute('UPDATE volumes SET comicvine_id=99999 WHERE id=1')
                self.assertIsNone(ReviewRecommendations(self.db).for_file(name, 1))

    def test_legion_glorith_scans_recommend_exact_missing_issues_in_manual_review_only(self):
        self.db.execute("UPDATE volumes SET comicvine_id=4201, title='Legion of Super-Heroes', year=1989, volume_number=4 WHERE id=1")
        self.db.execute("UPDATE volumes SET comicvine_id=3310, title='Legion of Super-Heroes', year=1984, volume_number=3 WHERE id=2")
        self.db.execute("UPDATE issues SET issue_number='0', calculated_issue_number=0, date=NULL WHERE id=2")
        self.db.connection.commit()
        names = ('Legion of Super-Heroes 1989-09-00 ( 01) (digital) (Glorith-Novus-HD).cbz',
                 'Legion of Super-Heroes 1994-08-00 ( 00) (digital) (Glorith-Novus).cbz')
        recommend = ReviewRecommendations(self.db)
        for name in names:
            self.assertIsNone(recommend.for_file(name, 2))
            self.assertIsNone(recommend.for_file(name, None))
        for bad in (names[0].replace('1989', '2019'), names[0].replace('-09-00', '-13-00'),
                    names[0].replace(' 01)', ' 01-02)'), names[0].replace('(digital)', '(TPB)')):
            self.assertIsNone(recommend.for_file(bad, 1))
        for issue, name in enumerate(names, 1):
            stage_comic_uploads(1, [FileStorage(BytesIO(self.issue_bytes(issue)), filename=name)])
        rows = pending_bundle_imports()
        self.assertEqual({r['name']: r['issue_id'] for r in rows}, dict(zip(names, (1, 2))))
        self.assertEqual([r[0] for r in self.db.execute('SELECT issue_id FROM bundle_imports ORDER BY id')], [None, None])
        auto_import_bundle([r['id'] for r in rows])
        self.assertEqual(self.bindings(), [])
        stage_comic_uploads(1, [FileStorage(BytesIO(self.issue_bytes(1, 'variant')), filename=names[0])])
        self.assertEqual(sum(r['competing_copy'] for r in pending_bundle_imports()), 2)
        first = next(r for r in rows if r['issue_id'] == 1)
        with self.assertRaisesRegex(BundleBlocked, 'changed'):
            resolve_bundle_import(first['id'], 'import', first['token'])

    def test_ka_zar_v4_scan_targets_only_1997_run_in_manual_review(self):
        self.db.execute("UPDATE volumes SET comicvine_id=6006, title='Ka-Zar', year=1997, volume_number=3 WHERE id=1")
        self.db.execute("UPDATE volumes SET comicvine_id=2692, title='Ka-Zar', year=1974, volume_number=2 WHERE id=2")
        self.db.execute('UPDATE issues SET date=NULL WHERE id=1')
        self.db.connection.commit()
        self._assert_ka_zar_scan('Ka-Zar v4  ', '001', ('000', '021', '-001', '001-002', '001 (TPB)'))

    def test_ka_zar_hidden_jungle_scan_targets_only_1974_run_in_manual_review(self):
        self.db.execute("UPDATE volumes SET comicvine_id=2692, title='Ka-Zar', year=1974, volume_number=2 WHERE id=1")
        self.db.execute("UPDATE volumes SET comicvine_id=6006, title='Ka-Zar', year=1997, volume_number=3 WHERE id=2")
        self.db.execute('UPDATE issues SET date=NULL WHERE id=1')
        self.db.connection.commit()
        self._assert_ka_zar_scan('Ka-Zar Lord of the Hidden Jungle ', '01', ('00', '21', '-01', '01-02', '01 (TPB)'))

    def _assert_ka_zar_scan(self, prefix, number, invalid):
        name = f'{prefix}{number}.cbz'
        recommend = ReviewRecommendations(self.db)
        self.assertIsNone(recommend.for_file(name, 2))
        self.assertIsNone(recommend.for_file(name, None))
        for issue in invalid:
            self.assertIsNone(recommend.for_file(f'{prefix}{issue}.cbr', 1))
        stage_comic_uploads(1, [FileStorage(BytesIO(self.issue_bytes(1)), filename=name)])
        row, = pending_bundle_imports()
        self.assertEqual((row['volume_id'], row['issue_id']), (1, 1))
        self.assertIsNone(self.db.execute('SELECT issue_id FROM bundle_imports').fetchone()[0])
        auto_import_bundle([row['id']])
        self.assertEqual(self.bindings(), [])
        stage_comic_uploads(1, [FileStorage(BytesIO(self.issue_bytes(1, 'variant')), filename=name)])
        self.assertEqual(sum(copy['competing_copy'] for copy in pending_bundle_imports()), 2)
        with self.assertRaisesRegex(BundleBlocked, 'changed'):
            resolve_bundle_import(row['id'], 'import', row['token'])
        self.db.execute('UPDATE issues SET calculated_issue_number=1 WHERE id=2')
        self.assertIsNone(recommend.for_file(name, 1))

    def test_adventure_later_scanner_notes_preserve_issue_identity(self):
        self.db.execute("UPDATE volumes SET title='Adventure Comics', year=1938 WHERE id=1")
        examples = (
            (304, ' ctc 36p (1963)', '1963-01-01'),
            (329, '-Bizarro Legion of Super-Heroe', None),
            (390, '-Supergirl-2 stories, DC Giant G-69 ctc (04-1970)', '1970-04-01'),
            (428, '-Black Orchid, Dr. 013 ctc (08-1973)', None),
            (467, '-Starman 2, Plastic Man (01-1980)', '1980-01-01'),
            (488, '-Dial H for Hero 2 stories ctc (12-1981)', None),
            (492, ' (remix)(10-1982)', None),
            (501, ' (remix)(07-1983)', None),
        )
        for issue_id, (number, suffix, date) in enumerate(examples, 1):
            self.db.execute('UPDATE issues SET issue_number=?, calculated_issue_number=?, date=? WHERE id=?',
                            (str(number), number, date, issue_id))
        self.db.connection.commit()
        recommend = ReviewRecommendations(self.db)
        for issue_id, (number, suffix, _) in enumerate(examples, 1):
            with self.subTest(number=number):
                result = recommend.for_file(f'Adventure Comics {number}{suffix}.cbr', 1)
                self.assertEqual((result['issue_id'], result['issue_number']), (issue_id, str(number)))
        for tail in ('492 (remix)(11-1982)', '488 (remix)(12-1981)', '390-Supergirl-2 stories ONLY',
                     '390-391', '390 (TPB)', '390 (Volume 2)', '390-Supergirl (2009)', '390-Supergirl (1980)'):
            with self.subTest(tail=tail):
                self.assertIsNone(recommend.for_file(f'Adventure Comics {tail}.cbr', 1))
        self.db.execute("UPDATE issues SET calculated_issue_number=390 WHERE id=4")
        self.assertIsNone(recommend.for_file('Adventure Comics 390-Supergirl (1970).cbr', 1))

    def test_adventure_plain_competing_copies_are_held(self):
        self.db.execute("UPDATE volumes SET title='Adventure Comics', year=1938 WHERE id=1")
        self.db.execute("UPDATE issues SET issue_number='349', calculated_issue_number=349 WHERE id=1")
        self.db.connection.commit()
        stage_comic_uploads(1, [FileStorage(BytesIO(self.issue_bytes(1)), filename=f'Adventure Comics 349 {tag}.cbz')
                                for tag in ('27p (alt)', 'ctc 36p')])
        rows = pending_bundle_imports()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r['competing_copy'] and not r['can_import'] for r in rows))
        self.assertTrue(all(r['issue_id'] is None for r in rows))

    def test_dated_filenames_recommend_distinct_issues_without_auto_import(self):
        self.db.execute("UPDATE volumes SET title='The Legion', year=2001 WHERE id=1")
        self.db.execute("UPDATE issues SET date='2003-12-17' WHERE id=1")
        self.db.execute("UPDATE issues SET date=NULL WHERE id=2")
        self.db.connection.commit()
        bundle = self.folder.parent / 'dated.zip'
        with ZipFile(bundle, 'w') as archive:
            for n in (1, 2):
                archive.writestr(f'The Legion, 2003-11-00 ( {n:02}) (digital) (Glorith-HD).cbz', self.issue_bytes(n))
        ids = stage_bundle(bundle, 1, (1, 2), 'The Legion 001 - 002 (2001)')
        auto_import_bundle(ids)
        first, second = pending_bundle_imports()
        self.assertEqual([row['issue_id'] for row in (first, second)], [1, 2])
        self.assertTrue(all(row['can_import'] and not row['existing'] for row in (first, second)))
        self.assertEqual([row[0] for row in self.db.execute('SELECT issue_id FROM bundle_imports ORDER BY id')],
                         [None, None])
        self.assertEqual(self.bindings(), [])
        resolve_bundle_import(second['id'], 'import', second['token'])
        (issue_id, path), = self.bindings()
        self.assertEqual(issue_id, 2)
        self.assertEqual(Path(path).read_bytes(), self.issue_bytes(2))
        self.assertEqual([row['id'] for row in pending_bundle_imports()], [first['id']])

    def test_dated_filename_recommendations_still_require_an_unambiguous_issue(self):
        self.db.execute("UPDATE volumes SET title='The Legion', year=2001 WHERE id=1")
        self.db.execute("UPDATE issues SET date='2003-12-17' WHERE id=1")
        self.db.execute("INSERT INTO volumes (id,comicvine_id,title,year,root_folder) VALUES (2,102,'The Legion',2003,1)")
        self.db.execute("INSERT INTO issues VALUES (9,2,209,'1',1,'Another run','2003-07-01',NULL,1)")
        self.db.connection.commit()
        recommend = ReviewRecommendations(self.db)
        self.assertIsNone(recommend.for_file('The Legion, 2003-11-00 ( 01).cbz', 1))
        for name in ('The Legion, 2003-11-00 (01-02).cbz', 'The Legion, 2003-11-00 (01) (TPB).cbz',
                     'The Legion, 2003-11-00 (01) (02).cbz', 'The Legion Annual, 2003-11-00 (01).cbz',
                     'Legionnaires, 2003-11-00 (01).cbz', 'The Legion, 2003-11-00 (88).cbz'):
            with self.subTest(name=name):
                self.assertIsNone(recommend.for_file(name, 1))

    def test_manual_match_can_change_series_and_requires_fresh_confirmation(self):
        destination = self.folder.parent / 'Hulk (2014)'
        self.db.execute("INSERT INTO volumes (id,comicvine_id,title,year,root_folder,folder) VALUES (2,102,'Hulk',2014,1,?)",
                        (str(destination),))
        self.db.execute("INSERT INTO issues VALUES (9,2,209,'9',9,'Test','2014-12-03',NULL,1)")
        self.db.connection.commit()
        bundle = self.folder.parent / 'unmatched.zip'
        with ZipFile(bundle, 'w') as archive:
            archive.writestr('001 - Hulk 009(2015)(Digital)(TLK-EMPIRE-HD).cbr', self.issue_bytes(9))
        auto_import_bundle(stage_bundle(bundle, 1, None, 'Unmatched Hulk'))
        row, = pending_bundle_imports()
        self.assertTrue(row['verified'])
        self.assertTrue(row['can_import'])
        self.assertEqual((row['volume_id'], row['volume_title'], row['issue_id']), (2, 'Hulk', 9))
        self.assertEqual(self.bindings(), [])
        self.settings = replace(self.settings, api_key='bundle-fixture')
        current_app.register_blueprint(api, url_prefix='/api')
        get = '/api/activity/bundle-imports'
        with current_app.test_client() as client:
            url = f"{get}/{row['id']}"
            auth = {'api_key': self.settings.api_key}
            data = dict(action='match', volume_id=2, issue_id=1, token=row['token'])
            self.assertEqual(client.post(url, json=data).status_code, 401)
            preview, = client.get(get, query_string=auth).json['result']
            self.assertEqual(preview, row)
            self.assertEqual(client.post(url, query_string=auth, json=data).status_code, 409)
            self.assertEqual(client.post(url, query_string=auth, json={**data, 'issue_id': 9}).status_code, 200)
            auto_import_bundle([row['id']])
            self.assertEqual(self.bindings(), [])
            saved, = client.get(get, query_string=auth).json['result']
            self.assertEqual((saved['volume_id'], saved['issue_id']), (2, 9))
            self.assertTrue(saved['can_import'])
            self.assertEqual(client.post(url, query_string=auth,
                                         json=dict(action='import', token=row['token'])).status_code, 409)
            self.assertEqual(client.post(url, query_string=auth,
                                         json=dict(action='import', token=saved['token'])).status_code, 200)
        (issue, path), = self.bindings()
        self.assertEqual(issue, 9)
        self.assertEqual(Path(path).parent, destination)
        self.assertEqual(Path(path).read_bytes(), self.issue_bytes(9))

    def test_bulk_volume_rematches_selected_files_without_importing(self):
        self.db.execute("INSERT INTO volumes (id,comicvine_id,title,year,root_folder) VALUES (2,102,'Hulk',2014,1)")
        self.db.executemany("INSERT INTO issues VALUES (?,2,?,?,?,'Test',NULL,NULL,1)",
                            [(9, 209, '1', 1), (10, 210, '2', 2), (11, 211, '3', 3), (12, 212, '3', 3)])
        self.db.connection.commit()
        self.settings = replace(self.settings, api_key='bundle-fixture')
        current_app.register_blueprint(api, url_prefix='/api')
        queue = '/api/activity/bundle-imports'
        auth = {'api_key': self.settings.api_key}
        names = ['001 - Wrong Title #002.cbz', 'Wrong Title #001.cbz', 'Wrong Title #003.cbz',
                 'Wrong Title #002-003.cbz', 'Wrong Title Annual #001.cbz', 'Wrong Title #004.cbz']
        with current_app.test_client() as client:
            uploaded = client.post('/api/volumes/1/import-files', query_string=auth, data={
                'files': [(BytesIO(self.issue_bytes(i)), name) for i, name in enumerate(names)]})
            self.assertEqual(uploaded.status_code, 201, uploaded.json)

            def reviews():
                return {row['name']: row for row in client.get(queue, query_string=auth).json['result']}

            before = reviews()
            files = [{key: before[name][key] for key in ('id', 'token')} for name in names[:-1]]
            payload = {'volume_id': 2, 'files': files}
            url = f'{queue}/volume'
            self.assertEqual(client.post(url, json=payload).status_code, 401)
            self.assertEqual(client.post(url, query_string=auth, json={**payload, 'files': [files[0]] * 2}).status_code, 400)
            stale = [*files[:-1], dict(files[-1], token='0' * 64)]
            self.assertEqual(client.post(url, query_string=auth, json={**payload, 'files': stale}).status_code, 409)
            self.assertEqual(reviews(), before)
            result = client.post(url, query_string=auth, json=payload)
            self.assertEqual(result.status_code, 200, result.json)
            after = reviews()
            self.assertEqual([(after[name]['volume_id'], after[name]['issue_id']) for name in names[:-1]],
                             [(2, 10), (2, 9), (2, None), (2, None), (2, None)])
            self.assertEqual(after[names[-1]], before[names[-1]])
            auto_import_bundle([file['id'] for file in files])
            self.assertEqual(self.bindings(), [])
            self.assertEqual(reviews(), after)
            self.assertEqual(client.post(url, query_string=auth, json=payload).status_code, 409)

    def test_bulk_volume_matches_52_by_issue_and_holds_competing_copies(self):
        self.db.execute("INSERT INTO volumes (id,comicvine_id,title,year,volume_number,root_folder) "
                        "VALUES (2,18053,'52',2006,1,1)")
        self.db.executemany("INSERT INTO issues VALUES (?,2,?,?,?,'Test',NULL,NULL,1)",
                            [(100 + n, 1805300 + n, str(n), n) for n in range(1, 53)])
        self.db.connection.commit()
        self.settings = replace(self.settings, api_key='bundle-fixture')
        current_app.register_blueprint(api, url_prefix='/api')
        queue = '/api/activity/bundle-imports'
        auth = {'api_key': self.settings.api_key}
        week = '52 Week 002 (2006) (Digital-HD) (Monafekk-Empire).cbz'
        dated = 'Uncatalogued, 2007-05-01 (#052).cbz'
        alternate = 'Unknown scan #002.cbz'
        names = [week, dated, alternate, '52 Week.cbz', '52 Week 003-004.cbz',
                 '52, 2006-06-01 (#004) (TPB).cbz', '52 Week 053.cbz']
        with current_app.test_client() as client:
            for volume, batch in ((2, names[:1]), (1, names[1:])):
                upload = client.post(f'/api/volumes/{volume}/import-files', query_string=auth, data={
                    'files': [(BytesIO(self.issue_bytes(i)), name) for i, name in enumerate(batch)]})
                self.assertEqual(upload.status_code, 201, upload.json)

            def reviews():
                return {row['name']: row for row in client.get(queue, query_string=auth).json['result']}

            before = reviews()
            self.assertEqual(before[week]['issue_id'], 102)
            self.assertIsNone(self.db.execute('SELECT issue_id FROM bundle_imports WHERE name=?', (week,)).fetchone()[0])
            self.assertIsNone(before[dated]['issue_id'])
            files = [{key: before[name][key] for key in ('id', 'token')} for name in names]
            result = client.post(f'{queue}/volume', query_string=auth, json={'volume_id': 2, 'files': files})
            self.assertEqual(result.status_code, 200, result.json)
            after = reviews()
            self.assertEqual([(after[name]['volume_id'], after[name]['issue_id']) for name in names],
                             [(2, 102), (2, 152), (2, 102), (2, None), (2, None), (2, None), (2, None)])
            self.assertEqual({name for name in names if after[name]['competing_copy']}, {week, alternate})
            auto_import_bundle([file['id'] for file in files])
            self.assertEqual(self.bindings(), [])
            self.assertEqual(reviews(), after)

    def test_review_revisits_confidential_and_brave_scan_names_without_auto_import(self):
        self.db.executemany('INSERT INTO volumes (id,comicvine_id,title,year,volume_number,root_folder) VALUES (?,?,?,?,?,1)',
                            [(2,18444,'Superman Confidential',2007,1), (3,1683,'The Brave and the Bold',1955,1),
                             (4,18207,'The Brave and the Bold',2007,3)])
        self.db.executemany("INSERT INTO issues VALUES (?,?,?,?,?,'Test',?,NULL,1)",
                            [(21,2,108239,'1',1,'2007-01-01'), (28,3,4699,'28',28,'1960-03-01'),
                             (38,4,1820728,'28',28,'2009-12-31')])
        self.db.connection.commit()
        self.settings = replace(self.settings, api_key='bundle-fixture')
        current_app.register_blueprint(api, url_prefix='/api')
        auth = {'api_key': self.settings.api_key}
        queue = '/api/activity/bundle-imports'
        superman = 'Superman - Confidential 2C 2006-11-00 ( 01) (digital) (Glorith-Novus-HD).cbz'
        brave = 'The Brave and the Bold v1 028-Justice League (1st Appearance) ctc 36p (03-1960) flattermann.cbz'
        with current_app.test_client() as client:
            for volume, name in ((2, superman), (3, brave)):
                response = client.post(f'/api/volumes/{volume}/import-files', query_string=auth,
                                       data={'files': (BytesIO(self.issue_bytes(volume)), name)})
                self.assertEqual(response.status_code, 201, response.json)
            self.db.execute("UPDATE bundle_imports SET issue_id=NULL, "
                            "reason='No unique issue match in the selected volume. Choose an issue before importing.'")
            self.db.connection.commit()
            rows = client.get(queue, query_string=auth).json['result']
            self.assertEqual([r['issue_id'] for r in rows], [21, 28])
            self.assertTrue(all(r['can_import'] for r in rows))
            auto_import_bundle([r['id'] for r in rows])
            self.assertEqual(self.bindings(), [])
            self.assertEqual([r[0] for r in self.db.execute('SELECT issue_id FROM bundle_imports ORDER BY id')], [None, None])
            rec = ReviewRecommendations(self.db)
            for name, volume in ((brave, 4), (brave.replace('1960', '1970'), 3),
                                 (brave.replace('028-', '028-029-'), 3),
                                 (brave.replace('Justice League', 'Justice League Collection'), 3),
                                 (superman.replace('(digital)', '(TPB)'), 2)):
                self.assertIsNone(rec.for_file(name, volume))
            old = self.folder / 'existing-28.cbz'
            old.write_bytes(self.issue_bytes(28, 'original'))
            file_id = self.db.execute('INSERT INTO files(filepath, size) VALUES (?, ?)',
                                      (str(old), old.stat().st_size)).lastrowid
            self.db.execute('INSERT INTO issues_files(file_id, issue_id) VALUES (?, 28)', (file_id,))
            self.db.connection.commit()
            self.assertIsNone(client.get(queue, query_string=auth).json['result'][1]['issue_id'])
            self.assertTrue(old.is_file())
            response = client.post('/api/volumes/2/import-files', query_string=auth,
                                   data={'files': (BytesIO(self.issue_bytes(6)), superman)})
            self.assertEqual(response.status_code, 201, response.json)
            rows = client.get(queue, query_string=auth).json['result']
            self.assertEqual([(r['issue_id'], r['competing_copy'], r['can_import']) for r in rows if r['volume_id'] == 2],
                             [(None, True, False), (21, True, True)])
            brave_row = rows[1]
            response = client.post(f'{queue}/volume', query_string=auth, json={
                'volume_id': 3, 'files': [{k: brave_row[k] for k in ('id', 'token')}]})
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(client.get(queue, query_string=auth).json['result'][1]['issue_id'], 28)
            self.assertEqual(self.bindings(), [(28, str(old))])

    def test_more_fun_fiche_and_early_title_are_review_only(self):
        self.db.executemany('INSERT INTO volumes (id,comicvine_id,title,year,volume_number,root_folder) VALUES (?,?,?,?,?,1)',
                            [(2, 19320, 'More Fun Comics', 1936, 1), (3, 19321, 'More Fun Comics', 1936, 1)])
        self.db.executemany("INSERT INTO issues VALUES (?,?,?,?,?,'Test',?,NULL,1)",
                            [(107, 2, 193207, '7', 7, '1936-01-01'), (111, 2, 193211, '11', 11, '1936-07-01'),
                             (121, 2, 193221, '21', 21, '1937-06-01'), (128, 2, 193228, '28', 28, '1938-01-01'),
                             (200, 2, 193300, '100', 100, '1944-11-01'),
                             (207, 3, 193307, '7', 7, '1936-01-01')])
        self.db.connection.commit()
        self.settings = replace(self.settings, api_key='bundle-fixture')
        current_app.register_blueprint(api, url_prefix='/api')
        auth = {'api_key': self.settings.api_key}
        upload, queue = '/api/volumes/2/import-files', '/api/activity/bundle-imports'
        early = 'More Fun 007F (1936)_(c2c)_(Darkmark-DCP).cbz'
        short = 'More Fun 011 (1936)_(c2c)_(DCIndexer).cbz'
        later = 'More Fun Comics 021F (1937) (Oldwayne, AP Scan, rolster Edits).cbz'
        boundary = 'More Fun Comics 028F (1937) (c2c) (Darkmark-DCP).cbz'
        rec = ReviewRecommendations(self.db)
        for name, volume in ((early, 3), (early.replace('1936', '1937'), 2),
                             (early.replace('007F', '007-008F'), 2),
                             (later.replace('Oldwayne, AP Scan, rolster Edits', 'Preview'), 2),
                             (later.replace('021F', '021FF'), 2)):
            self.assertIsNone(rec.for_file(name, volume))
        self.assertIsNone(rec.for_file(early, None))
        self.assertEqual(rec.for_file(boundary, 2)['issue_id'], 128)
        late = 'More Fun Comics 100F (1944) (c2c) (AP scans, Snard Edits).cbz'
        self.assertEqual(rec.for_file(late, 2)['issue_id'], 200)
        self.assertIsNone(rec.for_file('More Fun Comics 100R (1944) (Millenium Edition).cbz', 2))
        with current_app.test_client() as client:
            def stage(*names):
                response = client.post(upload, query_string=auth,
                                       data={'files': [(BytesIO(self.issue_bytes(7)), name) for name in names]})
                self.assertEqual(response.status_code, 201, response.json)
            def review():
                return client.get(queue, query_string=auth).json['result']
            stage(early, short, later)
            self.assertEqual([r[0] for r in self.db.execute('SELECT issue_id FROM bundle_imports')], [None] * 3)
            self.db.execute("UPDATE bundle_imports SET reason="
                            "'No unique issue match in the selected volume. Choose an issue before importing.' WHERE name=?",
                            (early,))
            self.db.connection.commit()
            rows = review()
            self.assertEqual([r['issue_id'] for r in rows], [107, 111, 121])
            self.assertTrue(all(r['can_import'] for r in rows))
            auto_import_bundle([r['id'] for r in rows])
            self.assertEqual(self.bindings(), [])
            old = self.folder / 'existing-11.cbz'
            old.write_bytes(self.issue_bytes(11, 'original'))
            file_id = self.db.execute('INSERT INTO files(filepath, size) VALUES (?, ?)',
                                      (str(old), old.stat().st_size)).lastrowid
            self.db.execute('INSERT INTO issues_files(file_id, issue_id) VALUES (?, 111)', (file_id,))
            self.db.connection.commit()
            stage(early)
            self.assertEqual([(r['issue_id'], r['competing_copy']) for r in review()],
                             [(None, True), (None, False), (121, False), (None, True)])
            stale = client.post(f'{queue}/{rows[0]["id"]}', query_string=auth,
                                json={'action': 'import', 'token': rows[0]['token']})
            self.assertEqual(stale.status_code, 409)
            self.assertEqual(self.bindings(), [(111, str(old))])

    def test_review_matches_undated_issue_but_not_ambiguous_reboots_or_unrelated_numbers(self):
        self.settings = replace(self.settings, discard_cover_only_downloads=False)
        self.db.execute('UPDATE issues SET date=NULL WHERE volume_id=1')
        self.db.executemany('INSERT INTO volumes (id,comicvine_id,title,year,root_folder) VALUES (?,?,?,?,1)',
                            [(2,102,'Hulk',2014), (3,103,'Hulk',2015)])
        self.db.executemany("INSERT INTO issues VALUES (?,?,?,'9',9,'Test',?,NULL,1)",
                            [(9,2,209,'2015-01-01'), (10,3,210,None)])
        self.db.connection.commit()
        bundle = self.folder.parent / 'mixed.zip'
        with ZipFile(bundle, 'w') as archive:
            for name in ('The Unbeatable Squirrel Girl 002 (2016).cbz', '001 - Hulk 009 (2015).cbz',
                         '005 - Uncatalogued 002 (2016).cbz', '001 - Hulk.cbz',
                         'The Unbeatable Squirrel Girl 003-004 (2016).cbz',
                         'The Unbeatable Squirrel Girl 004 (2016) (Cover Only).cbz'):
                archive.writestr(name, self.issue_bytes(2))
        auto_import_bundle(stage_bundle(bundle, 1, None, 'Mixed review'))
        held = pending_bundle_imports()
        self.assertEqual(len(held), 6)
        self.assertEqual([r['issue_id'] for r in held], [2, None, None, None, None, None])
        self.assertEqual([r['can_import'] for r in held], [True, False, False, False, False, False])
        self.assertEqual(self.bindings(), [])
        old, = self.existing(2)
        with self.assertRaises(BundleBlocked):
            resolve_bundle_import(held[0]['id'], 'import', held[0]['token'])
        self.assertEqual(self.bindings(), [(2, str(old))])
        self.assertEqual(pending_bundle_imports()[0]['existing'], [old.name])
        fresh = pending_bundle_imports()[0]
        self.assertTrue(resolve_bundle_import(fresh['id'], 'import', fresh['token']))
        self.assertEqual(len(pending_bundle_imports()), 5)
