from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from backend.base.helpers import run_rar
from backend.features.library_health import audit_library, maintain_library
from backend.internals.db_models import FilesDB
from tests.Tbackend.implementations import issue_pack_conversion as fixture


class LibraryHealthTest(fixture.IssuePackConversionTest):
    def bind(self, name, issue):
        path = self.folder / name
        path.write_bytes(self.issue_bytes(issue))
        file_id = FilesDB.add_file(str(path))
        self.db.execute('INSERT INTO issues_files (file_id, issue_id, forced) VALUES (?, ?, 1)', (file_id, issue))
        self.db.connection.commit()
        return path, file_id

    def test_selected_conversion_preserves_forced_match_and_skips_corruption(self):
        self.settings = replace(self.settings, convert=False)
        source, file_id = self.bind('Unparseable.cbr', 1)
        source.unlink()
        page = self.folder.parent / '001.jpg'
        page.write_bytes(b'RAR page')
        self.assertEqual(run_rar(['a', '-ep', str(source), str(page)]).returncode, 0)
        untouched, _ = self.bind('Other.zip', 2)
        corrupt, _ = self.bind('Corrupt.cbr', 3)
        corrupt.write_bytes(b'not an archive')
        rows = {r['before']: r for r in audit_library('convert')['rows']}
        self.assertEqual(set(rows), {str(source), str(untouched), str(corrupt)})
        with patch('backend.features.library_health._volumes', side_effect=AssertionError('Full audit')):
            results = list(maintain_library('convert', [rows[str(p)] for p in (source, corrupt)]))
        self.assertEqual([r['status'] for r in results], ['updated', 'failed'])
        self.assertIn('not a supported comic archive', results[1]['message'])
        self.assertFalse(source.exists())
        self.assertTrue(untouched.exists())
        self.assertEqual(corrupt.read_bytes(), b'not an archive')
        target = source.with_suffix('.cbz')
        with ZipFile(target) as comic:
            self.assertEqual(comic.read('001.jpg'), b'RAR page')
        self.assertEqual(tuple(self.db.execute('''SELECT filepath, forced, size FROM files
            JOIN issues_files ON file_id = id WHERE id=?''', (file_id,)).fetchone()),
            (str(target), 1, target.stat().st_size))

    def test_naming_rejects_stale_preview_and_leaves_other_files_alone(self):
        self.db.execute('UPDATE volumes SET custom_folder=0 WHERE id=1')
        source, _ = self.bind('Incorrect.cbz', 1)
        other, _ = self.bind('Other.cbz', 2)
        row = next(r for r in audit_library('rename')['rows'] if r['before'] == str(source))
        target = Path(row['after'])
        self.assertEqual(target.parent, self.folder)
        source.write_bytes(self.issue_bytes(1, 'changed since preview'))
        self.assertEqual(list(maintain_library('rename', [row]))[0]['status'], 'skipped')
        row = next(r for r in audit_library('rename')['rows'] if r['before'] == str(source))
        self.assertEqual(list(maintain_library('rename', [row]))[0]['status'], 'updated')
        self.assertEqual(target.read_bytes(), self.issue_bytes(1, 'changed since preview'))
        self.assertFalse(source.exists())
        self.assertTrue(other.exists())
        self.assertEqual(self.bindings(), [(1, str(target)), (2, str(other))])
        self.assertEqual(self.db.execute('SELECT folder FROM volumes').fetchone()[0], str(self.folder))

    def test_conversion_rejects_unlinked_or_occupied_files(self):
        source, file_id = self.bind('Source.zip', 1)
        row = next(r for r in audit_library('convert')['rows'] if r['before'] == str(source))
        target = Path(row['after'])
        target.write_bytes(b'do not overwrite')
        self.assertEqual(list(maintain_library('convert', [row]))[0]['status'], 'skipped')
        self.assertEqual(target.read_bytes(), b'do not overwrite')
        target.unlink()
        self.db.execute('DELETE FROM issues_files WHERE file_id=?', (file_id,))
        self.assertEqual(list(maintain_library('convert', [row]))[0]['status'], 'skipped')
        self.assertTrue(source.exists())
        self.assertFalse(target.exists())

    def test_unlinked_audit_separates_known_volumes_from_unimported_folders(self):
        self.bind('Linked.cbz', 1)
        orphan = self.folder / 'Unknown.cbz'
        orphan.write_bytes(self.issue_bytes(2))
        other = self.folder.parent / 'Other [Series]'
        other.mkdir()
        (other / '001.cbz').write_bytes(self.issue_bytes(3))
        (self.folder / 'Ignore.cbz').symlink_to(orphan)
        root_file = self.folder.parent / 'Loose.cbz'
        root_file.write_bytes(self.issue_bytes(4))
        rows = {r['before']: r for r in audit_library('unlinked')['rows']}
        self.assertEqual(set(rows), {str(orphan), str(other), str(root_file)})
        self.assertEqual(rows[str(orphan)]['volume_id'], 1)
        self.assertEqual(rows[str(other)]['count'], 1)
        self.assertTrue(rows[str(root_file)]['root_file'])
        self.assertEqual(len(self.bindings()), 1)
