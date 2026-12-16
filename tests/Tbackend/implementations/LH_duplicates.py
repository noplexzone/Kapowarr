from flask import current_app
from dataclasses import replace
from io import BytesIO
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

from backend.internals.db_models import FilesDB
from backend.implementations.file_matching import scan_files
from frontend.api import api
from tests.Tbackend.implementations import issue_pack_conversion as fixture


class DuplicateAuditTest(fixture.IssuePackConversionTest):
    def put(self, name, *issues):
        path = self.folder / name
        path.write_bytes(self.issue_bytes(issues[0], name))
        file_id = FilesDB.add_file(str(path))
        self.db.executemany('INSERT INTO issues_files (file_id, issue_id) VALUES (?, ?)',
                            [(file_id, issue) for issue in issues])
        return path

    def setup_client(self):
        self.settings = replace(self.settings, api_key='fixture-only')
        current_app.register_blueprint(api, url_prefix='/api')
        return current_app.test_client()

    def test_duplicate_audit_compares_issue_links_without_writing(self):
        client = self.setup_client()
        pack = self.put('Pack.cbz', 1, 2, 3)
        single = self.put('Standalone.cbz', 1)
        other = self.put('Standalone.zip', 2)
        # An unlinked book is not treated as a same-issue copy.
        (self.folder / 'Unlinked.cbz').write_bytes(single.read_bytes())
        before = {p.name: p.read_bytes() for p in self.folder.iterdir()}
        bindings = self.bindings()
        url = '/api/library-health/duplicates'
        with patch('frontend.api.TaskHandler') as handler:
            self.assertEqual(client.get(url).status_code, 401)
            response = client.get(url, query_string={'api_key': self.settings.api_key})
            self.assertEqual(response.status_code, 200)
            blocked = client.post(url, query_string={'api_key': self.settings.api_key}, json=[])
            self.assertEqual(blocked.status_code, 400)
            handler.assert_not_called()
        result = response.json['result']
        self.assertEqual(result['warnings'], [])
        self.assertEqual([row['issue_id'] for row in result['rows']], [1, 2])
        for row, copy in zip(result['rows'], [single, other], strict=True):
            self.assertEqual(row['volume_id'], 1)
            self.assertEqual(row['year'], 2015)
            self.assertEqual([{k: v for k, v in f.items() if k in ('path', 'size', 'issue_count')}
                              for f in row['files']], [
                {'path': str(pack), 'size': pack.stat().st_size, 'issue_count': 3},
                {'path': str(copy), 'size': copy.stat().st_size, 'issue_count': 1},
            ])
        self.assertEqual(self.bindings(), bindings)
        self.assertEqual({p.name: p.read_bytes() for p in self.folder.iterdir()}, before)

    def test_stale_and_unsafe_links_do_not_count_and_same_number_is_not_same_issue(self):
        client = self.setup_client()
        first = self.put('Actual.cbz', 1)
        missing = self.put('Missing.cbz', 1)
        missing.unlink()
        alias = self.put('Alias.cbz', 1)
        alias.unlink()
        alias.symlink_to(first)
        directory = self.put('Not a file.cbz', 1)
        directory.unlink()
        directory.mkdir()
        folder = self.folder.parent / 'Another run'
        folder.mkdir()
        self.db.execute('''INSERT INTO volumes (id, comicvine_id, title, root_folder, folder, custom_folder, year)
            VALUES (2, 102, 'The Unbeatable Squirrel Girl', 1, ?, 1, 2016)''', (str(folder),))
        self.db.execute('''INSERT INTO issues (id, volume_id, comicvine_id, issue_number, calculated_issue_number)
            VALUES (9, 2, 209, '1', 1)''')
        self.folder = folder
        self.put('Actual.cbz', 9)
        response = client.get('/api/library-health/duplicates', query_string={'api_key': self.settings.api_key})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['result']['rows'], [])
        self.assertEqual(set(response.json['result']['warnings']), {str(p) for p in (missing, alias, directory)})

    def test_compare_and_save_is_issue_scoped_stale_safe_and_non_destructive(self):
        client = self.setup_client()
        auth = {'api_key': self.settings.api_key}
        root = '/api/library-health/duplicates'
        save = f'{root}/1/preference'
        first = self.put('A collection.cbz', 1, 2)
        second = self.put('Z single.cbz', 1)
        other = self.put('Other issue.cbz', 2)
        for path, color in ((first, 'red'), (second, 'blue')):
            data = BytesIO()
            Image.new('RGB', (30, 45), color).save(data, format='PNG')
            with ZipFile(path, 'w') as archive:
                archive.writestr('001.png', data.getvalue())
        self.db.execute('UPDATE issues_files SET forced=1')
        self.db.connection.commit()
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (first, second, other)}
        bindings = self.bindings()
        row = client.get(root, query_string=auth).json['result']['rows'][0]
        a, b = (f['id'] for f in row['files'])
        unrelated = FilesDB.fetch(filepath=str(other))[0]['id']
        for file_id, channel in ((a, 0), (b, 2)):
            url = f'{root}/1/files/{file_id}/cover'
            self.assertEqual(client.get(url).status_code, 401)
            response = client.get(url, query_string={**auth, 'token': row['token']})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, 'image/jpeg')
            self.assertIn('no-store', response.headers['Cache-Control'])
            self.assertGreater(Image.open(BytesIO(response.data)).getpixel((0, 0))[channel], 240)
        self.assertFalse(self.db.execute('SELECT * FROM issue_preferred_files').fetchall())
        token = row['token']
        self.assertEqual(client.get(f'{root}/1/files/{unrelated}/cover', query_string={**auth, 'token': token}).status_code, 404)
        payload = {'file_id': b, 'token': token}
        self.assertEqual(client.put(save, json=payload).status_code, 401)
        self.assertEqual(client.put(save, query_string=auth, json={**payload, 'file_id': unrelated}).status_code, 409)
        response = client.put(save, query_string=auth, json=payload)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json['result']['files'][1]['preferred'])
        self.assertEqual(client.put(save, query_string=auth, json={**payload, 'file_id': a}).status_code, 409)
        self.assertEqual(client.get(f'{root}/1/files/{b}/cover', query_string={**auth, 'token': token}).status_code, 404)
        scan_files(1)
        self.assertEqual(self.bindings(), bindings)
        self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime_ns) for p in before}, before)
        issue = client.get('/api/issues/1', query_string=auth).json['result']
        self.assertEqual([f['id'] for f in issue['files']], [b, a])
        row = client.get(root, query_string=auth).json['result']['rows'][0]
        self.assertTrue(row['files'][1]['preferred'])
        token = row['token']
        first.unlink()
        first.symlink_to(second)
        self.assertEqual(client.get(f'{root}/1/files/{a}/cover', query_string={**auth, 'token': token}).status_code, 404)
        self.assertEqual(client.put(save, query_string=auth, json={'file_id': a, 'token': token}).status_code, 409)

    def test_batch_removal_confirms_exact_plan_and_restores_all_on_commit_failure(self):
        client = self.setup_client()
        auth = {'api_key': self.settings.api_key}
        base = '/api/library-health/duplicates'
        url = f'{base}/1/removals'
        protected = self.put('Collection.cbz', 1, 2)
        keep = self.put('Keep.cbz', 1)
        first = self.put('Remove A.cbz', 1)
        second = self.put('Remove B.cbz', 1)
        self.db.connection.commit()
        before = self.bindings()
        contents = {path: path.read_bytes() for path in (protected, keep, first, second)}

        def review():
            row = client.get(base, query_string=auth).json['result']['rows'][0]
            keep_id = next(f['id'] for f in row['files'] if f['path'] == str(keep))
            preview = client.get(url, query_string={**auth, 'keep_id': keep_id, 'token': row['token']})
            self.assertEqual(preview.status_code, 200, preview.json)
            plan = preview.json['result']
            self.assertEqual([f['path'] for f in plan['removals']], [str(first), str(second)])
            self.assertEqual([f['path'] for f in plan['protected']], [str(protected)])
            self.assertEqual(self.bindings(), before)
            return {'keep_id': keep_id, 'token': plan['token']}

        approved = review()
        fresh = self.put('New Copy.cbz', 1)
        self.db.connection.commit()
        self.assertEqual(client.post(url, query_string=auth, json=approved).status_code, 409)
        self.assertTrue(all(path.read_bytes() == data for path, data in contents.items()))
        self.db.execute('DELETE FROM files WHERE filepath = ?', (str(fresh),))
        fresh.unlink()
        self.db.connection.commit()
        approved = review()
        with patch('backend.features.library_health.commit', side_effect=OSError('simulated batch commit failure')):
            self.assertEqual(client.post(url, query_string=auth, json=approved).status_code, 500)
        self.assertEqual(self.bindings(), before)
        self.assertTrue(all(path.read_bytes() == data for path, data in contents.items()))
        self.assertFalse(list(self.folder.glob('.health-remove-*')))
        result = client.post(url, query_string=auth, json=review())
        self.assertEqual(result.status_code, 200, result.json)
        self.assertTrue(result.json['result']['removed'])
        self.assertFalse(first.exists() or second.exists())
        self.assertEqual(self.bindings(), [(issue, path) for issue, path in before if path not in (str(first), str(second))])
        self.assertTrue(all(path.read_bytes() == contents[path] for path in (protected, keep)))

    def test_removal_preserves_coverage_and_rejects_stale_and_failed_commit(self):
        client = self.setup_client()
        auth = {'api_key': self.settings.api_key}
        root = '/api/library-health/duplicates'
        url = f'{root}/1/removal'
        pack = self.put('Pack.cbz', 1, 2)
        single = self.put('Single.cbz', 1)
        untouched = self.put('Unrelated.cbz', 3)
        self.db.connection.commit()
        before = self.bindings()
        original = {path: path.read_bytes() for path in (pack, single, untouched)}

        def selection():
            row = client.get(root, query_string=auth).json['result']['rows'][0]
            ids = {f['path']: f['id'] for f in row['files']}
            return dict(keep_id=ids[str(pack)], remove_id=ids[str(single)], token=row['token'])

        def review(data):
            response = client.get(url, query_string={**auth, **data})
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json['result']['keep'], str(pack))
            self.assertEqual(response.json['result']['remove'], str(single))
            return {**data, 'token': response.json['result']['token']}

        data = selection()
        reverse = {**data, 'keep_id': data['remove_id'], 'remove_id': data['keep_id']}
        blocked = client.get(url, query_string={**auth, **reverse})
        self.assertEqual(blocked.status_code, 409)
        self.assertIn('does not cover every issue', blocked.json['result']['message'])
        self.assertEqual(client.post(url, json=data).status_code, 401)
        self.assertEqual(client.post(url, query_string=auth, json=data).status_code, 409)
        approved = review(data)
        self.assertEqual(self.bindings(), before)
        self.assertEqual({p: p.read_bytes() for p in original}, original)

        self.db.execute('UPDATE issues_files SET issue_id=3 WHERE file_id=? AND issue_id=2', (data['keep_id'],))
        self.db.connection.commit()
        self.assertEqual(client.post(url, query_string=auth, json=approved).status_code, 409)
        self.db.execute('UPDATE issues_files SET issue_id=2 WHERE file_id=? AND issue_id=3', (data['keep_id'],))
        self.db.connection.commit()
        with patch('backend.features.library_health.commit', side_effect=OSError('simulated commit failure')):
            self.assertEqual(client.post(url, query_string=auth, json=review(selection())).status_code, 500)
        self.assertEqual(self.bindings(), before)
        self.assertEqual({p: p.read_bytes() for p in original}, original)
        self.assertFalse(list(self.folder.glob('.health-remove-*')))

        approved = review(selection())
        result = client.post(url, query_string=auth, json=approved)
        self.assertEqual(result.status_code, 200, result.json)
        self.assertTrue(result.json['result']['removed'])
        self.assertFalse(single.exists())
        self.assertEqual(self.bindings(), [(1, str(pack)), (2, str(pack)), (3, str(untouched))])
        self.assertEqual(pack.read_bytes(), original[pack])
        self.assertEqual(untouched.read_bytes(), original[untouched])
        self.assertFalse(list(self.folder.glob('.health-remove-*')))
        self.assertEqual(client.post(url, query_string=auth, json=approved).status_code, 409)
