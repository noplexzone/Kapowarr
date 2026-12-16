from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

from backend.features import comic_metadata_bulk, metadata_progress
from tests.Tbackend.implementations import LH_scan_credits as fixture

BASE = '/api/library-health/comic-info'
AUTH = fixture.AUTH


class BulkComicInfoTest(fixture.pack_fixture.IssuePackConversionTest):
    put = fixture.fixture.DuplicateAuditTest.put
    setup_client = fixture.fixture.DuplicateAuditTest.setup_client

    def test_review_and_mixed_batch_preserves_bytes_paths_and_bindings(self):
        client = self.setup_client()
        first = self.put('Existing.cbz', 1)
        stale = self.put('Changed.cbz', 2)
        failed = self.put('Write failure.cbz', 3)
        pack = self.put('Pack.cbz', 4, 5)
        unsupported = self.put('Other.cbr', 6)
        malformed = self.put('Malformed.cbz', 7)
        conflict = self.put('Conflict.cbz', 8)
        self.db.execute("UPDATE issues SET issue_number = '1' WHERE id = 2")
        pages = [('01.png', fixture.png('red')), ('02.png', fixture.png('blue')), ('note.txt', b'keep')]
        fixture.comic(first, [*pages, ('comicinfo.xml', b'<ComicInfo><Title>Old</Title><Number>99</Number>'
                      b'<Web>https://comicvine.gamespot.com/4000-201/</Web>'
                      b'<Pages><Page Image="1"/></Pages><Custom>keep</Custom></ComicInfo>')])
        fixture.comic(malformed, [*pages, ('ComicInfo.xml', b'<ComicInfo>')])
        fixture.comic(conflict, [*pages, ('ComicInfo.xml', b'<ComicInfo><Web>https://comicvine.gamespot.com/4000-201/</Web></ComicInfo>')])
        self.db.execute("UPDATE issues SET title = 'Exact title' WHERE id = 1")
        self.db.connection.commit()
        before = {p: p.read_bytes() for p in self.folder.iterdir()}
        bindings = self.bindings()
        self.assertEqual(client.get(BASE).status_code, 401)
        with patch.object(comic_metadata_bulk, 'PAGE_SIZE', 2):
            params, rows = {**AUTH}, {}
            while True:
                response = client.get(BASE, query_string=params)
                self.assertEqual(response.status_code, 200)
                result = response.json['result']
                for row in result['files']:
                    self.assertNotIn(row['name'], rows)
                    rows[row['name']] = row
                if result['after'] is None:
                    break
                params.update(after=result['after'], through=result['through'])
        self.assertEqual(len(rows), 7)
        self.assertEqual(rows[first.name]['status'], 'different')
        self.assertEqual(rows[first.name]['changes']['Number'], {'before': '99', 'after': '1'})
        self.assertEqual(rows[stale.name]['status'], 'missing')
        for path in (pack, unsupported, malformed, conflict):
            self.assertEqual(rows[path.name]['status'], 'held')
            self.assertNotIn('token', rows[path.name])
        self.assertEqual({p: p.read_bytes() for p in self.folder.iterdir()}, before)
        selected = [{k: rows[p.name][k] for k in ('id', 'token')} for p in (first, stale, failed)]
        with patch('frontend.api.TaskHandler') as handler:
            self.assertEqual(client.post(BASE, query_string=AUTH, json={'files': selected}).status_code, 400)
            self.assertEqual(client.post(BASE, query_string=AUTH, json={'confirmed': True, 'files': selected * 2}).status_code, 400)
            handler.assert_not_called()
            handler.return_value.add.return_value = 1
            response = client.post(BASE, query_string=AUTH, json={'confirmed': True, 'files': selected})
            self.assertEqual(response.status_code, 201)
            job = handler.return_value.add.call_args.args[0]
        self.db.execute('UPDATE issues SET title = ? WHERE id = 2', ('Changed after review',))
        self.db.connection.commit()
        replace = comic_metadata_bulk.os.replace

        def publish(src, dst, **kwargs):
            if dst == failed.name:
                raise OSError('fixture write failure')
            return replace(src, dst, **kwargs)

        with patch.object(comic_metadata_bulk.os, 'replace', side_effect=publish):
            job.run()
        self.assertEqual([r['status'] for r in job.snapshot()['results']], ['updated', 'skipped', 'failed'])
        with ZipFile(first) as archive:
            self.assertEqual([(name, archive.read(name)) for name in archive.namelist()[:-1]], pages)
            root = ElementTree.fromstring(archive.read('ComicInfo.xml'))
            self.assertEqual(root.findtext('Title'), 'Exact title')
            self.assertEqual(root.findtext('Number'), '1')
            self.assertEqual(root.findtext('Web'), 'https://comicvine.gamespot.com/4000-201/')
            self.assertEqual(root.findtext('Custom'), 'keep')
            self.assertEqual(root.find('Pages/Page').get('Image'), '1')
        self.assertEqual(self.db.execute('SELECT size FROM files WHERE filepath = ?', (str(first),)).fetchone()[0], first.stat().st_size)
        self.assertEqual({p: p.read_bytes() for p in self.folder.iterdir() if p != first}, {p: b for p, b in before.items() if p != first})
        self.assertEqual(self.bindings(), bindings)
        after = client.get(BASE, query_string=AUTH).json['result']['files']
        self.assertEqual(next(r for r in after if r['name'] == first.name)['status'], 'current')

    def test_metadata_run_progress_and_restart(self):
        client = self.setup_client()
        progress = '/api/library-health/metadata-progress'
        first = self.put('Tagged.cbz', 1)
        blocked = self.put('Different owner.cbz', 2)
        self.db.connection.commit()
        original = blocked.read_bytes()
        self.assertEqual(client.get(progress).status_code, 401)
        self.assertIsNone(client.get(progress, query_string=AUTH).json['result'])
        files = [{k: row[k] for k in ('id', 'token')}
                 for row in client.get(BASE, query_string=AUTH).json['result']['files']]
        body = {'confirmed': True, 'files': files, 'track_run': True}
        with patch('frontend.api.TaskHandler') as handler:
            handler.return_value.add.return_value = 1
            response = client.post(BASE, query_string=AUTH, json=body)
            self.assertEqual(response.status_code, 201)
            job = handler.return_value.add.call_args.args[0]
            self.assertEqual(client.post(BASE, query_string=AUTH, json=body).status_code, 409)
        queued = client.get(progress, query_string=AUTH).json['result']
        self.assertEqual((queued['id'], queued['state'], queued['total'], queued['processed']),
                         (job.job_id, 'queued', 2, 0))
        with patch.object(metadata_progress, '_SESSION', 'new-process'):
            self.assertEqual(client.get(progress, query_string=AUTH).json['result']['state'], 'interrupted')
        apply = comic_metadata_bulk._apply

        def apply_with_observation(row, token, cursor):
            if row['filepath'].endswith(blocked.name):
                active = metadata_progress.read_run()
                self.assertEqual((active['state'], active['processed'], active['updated']), ('running', 1, 1))
                raise comic_metadata_bulk.ArchiveOwnershipBlocked('Cannot preserve archive ownership.')
            return apply(row, token, cursor)

        with patch.object(comic_metadata_bulk, '_apply', side_effect=apply_with_observation):
            job.run()
        with patch.object(metadata_progress, '_SESSION', 'new-process'):
            end = client.get(progress, query_string={**AUTH, 'details': '1'}).json['result']
        self.assertEqual((end['state'], end['processed'], end['updated'], end['failed']), ('finished', 2, 1, 1))
        self.assertEqual(end['exceptions'], [dict(file=blocked.name, status='failed', reason='Cannot preserve archive ownership.')])
        self.assertEqual(blocked.read_bytes(), original)
        with ZipFile(first) as archive:
            self.assertIn('ComicInfo.xml', archive.namelist())

    def test_metadata_safety_stop_leaves_remaining_untouched(self):
        client = self.setup_client()
        # Unique IDs exercise the worker's stop boundary without writing archives.
        selection = [{'file_id': i, 'token': str(i)} for i in range(1, 9)]
        from backend.features.tasks import LibraryMaintenance
        job = LibraryMaintenance('comic-info', selection, track_metadata=True)
        self.assertTrue(metadata_progress.start_run(job.job_id, len(selection)))
        attempted = []

        def results(items):
            for item in items:
                file_id = item['file_id']
                attempted.append(file_id)
                yield dict(file_id=file_id, before=f'{file_id}.cbz', status='failed', message='Ownership could not be preserved.')

        with patch.object(comic_metadata_bulk, 'maintain_comic_metadata', side_effect=results):
            job.run()
        run = client.get('/api/library-health/metadata-progress', query_string={**AUTH, 'details': '1'}).json['result']
        self.assertEqual(attempted, [1, 2, 3, 4, 5])
        self.assertEqual((run['state'], run['total'], run['processed'], run['failed']), ('interrupted', 8, 5, 5))
        self.assertEqual(run['reasons'], [dict(reason='Ownership could not be preserved.', count=5)])

    def test_bad_source_checksum_holds_five_archives_and_tags_the_next(self):
        client = self.setup_client()
        bad = [self.put(f'Corrupt {n}.cbz', n) for n in range(1, 6)]
        good = self.put('After corrupt files.cbz', 6)
        payload = b'fixture-page-payload'
        for path in bad:
            with ZipFile(path, 'w') as archive:
                archive.writestr('01.png', payload)
            path.write_bytes(path.read_bytes().replace(payload, b'X' + payload[1:]))
            with ZipFile(path) as archive:
                self.assertEqual(archive.testzip(), '01.png')
        self.db.connection.commit()
        before = {path: (path.read_bytes(), path.stat().st_ino) for path in bad}
        bindings = self.bindings()
        with ZipFile(good) as archive:
            pages = [(entry, archive.read(entry)) for entry in archive.namelist()]
        rows = client.get(BASE, query_string=AUTH).json['result']['files']
        self.assertEqual([row['name'] for row in rows], [path.name for path in [*bad, good]])
        files = [{k: row[k] for k in ('id', 'token')} for row in rows]
        with patch('frontend.api.TaskHandler') as handler:
            handler.return_value.add.return_value = 1
            response = client.post(BASE, query_string=AUTH,
                                   json={'confirmed': True, 'files': files, 'track_run': True})
            self.assertEqual(response.status_code, 201)
            job = handler.return_value.add.call_args.args[0]
        job.run()
        with patch.object(metadata_progress, '_SESSION', 'new-process'):
            run = client.get('/api/library-health/metadata-progress', query_string={**AUTH, 'details': '1'}).json['result']
        self.assertEqual((run['state'], run['processed'], run['held'], run['updated'], run['failed'], run['skipped']),
                         ('finished', 6, 5, 1, 0, 0))
        self.assertEqual({(item['file'], item['status']) for item in run['exceptions']},
                         {(path.name, 'held') for path in bad})
        self.assertEqual(run['reasons'], [dict(count=5, reason='Source archive member failed its ZIP checksum. No tags were written.')])
        self.assertEqual({path: (path.read_bytes(), path.stat().st_ino) for path in bad}, before)
        self.assertEqual(self.bindings(), bindings)
        self.assertEqual(set(self.folder.iterdir()), {*bad, good})
        with ZipFile(good) as archive:
            self.assertEqual(archive.namelist(), [entry for entry, _ in pages] + ['ComicInfo.xml'])
            self.assertEqual([(entry, archive.read(entry)) for entry, _ in pages], pages)
