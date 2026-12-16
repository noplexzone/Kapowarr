from asyncio import run
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, MagicMock, patch
from zipfile import ZipFile, ZipInfo

from flask import current_app
from PIL import Image

from backend.base.helpers import run_rar
from backend.features.cover_preview import comic_cover_thumbnail
from backend.features.completed_usenet import completed_sab_cover, _review_token
from backend.implementations.comicvine import ComicVine
from frontend.api import api
from tests.Tbackend.implementations import issue_pack_conversion as fixture


def picture(color, size=(100, 154)):
    data = BytesIO()
    Image.new('RGB', size, color).save(data, 'PNG')
    return data.getvalue()


def archive(entries):
    data = BytesIO()
    with ZipFile(data, 'w') as comic:
        for name, content in entries:
            comic.writestr(name, content)
    data.seek(0)
    return data


class CoverPreviewTest(TestCase):
    def assert_color(self, data, expected):
        self.assertIsNotNone(data)
        with Image.open(BytesIO(data)) as image:
            self.assertEqual(image.format, 'JPEG')
            self.assertLessEqual(max(abs(a - b) for a, b in zip(image.getpixel((0, 0)), expected)), 3)

    def test_named_cover_and_natural_order(self):
        entries = [('Pages/10.png', picture('blue')), ('Pages/2.png', picture('red')),
                   ('__MACOSX/cover.png', picture('lime')), ('../cover.png', picture('lime'))]
        self.assert_color(comic_cover_thumbnail(archive(entries)), (255, 0, 0))
        self.assert_color(comic_cover_thumbnail(archive([*entries, ('Pages/front-cover.png', picture('blue'))])), (0, 0, 255))

    def test_rejects_unusable_images_and_bounds_preview(self):
        link = ZipInfo('cover.png')
        link.create_system = 3
        link.external_attr = 0o120777 << 16
        for entries in [[(link, picture('red'))], [('cover.png', b'invalid')], [('cover.svg', b'<svg/>')]]:
            self.assertIsNone(comic_cover_thumbnail(archive(entries)))
        with patch('backend.features.cover_preview.MAX_PAGE_BYTES', 8):
            self.assertIsNone(comic_cover_thumbnail(archive([('cover.png', picture('blue'))])))
        with patch('backend.features.cover_preview.MAX_PIXELS', 20):
            self.assertIsNone(comic_cover_thumbnail(archive([('cover.png', picture('blue'))])))
        with Image.open(BytesIO(comic_cover_thumbnail(archive([('cover.png', picture('blue', (1000, 1600)))])))) as image:
            self.assertEqual(image.size, (625, 1000))

    def test_real_rar_cover(self):
        with TemporaryDirectory() as name:
            folder = Path(name)
            rar = folder / 'comic.cbr'
            page = folder / 'cover.png'
            page.write_bytes(picture('blue'))
            result = run_rar(['a', '-ep', str(rar), str(page)])
            self.assertEqual(result.returncode, 0, result.stdout)
            with rar.open('rb') as source:
                self.assert_color(comic_cover_thumbnail(source), (0, 0, 255))

    def test_completed_cover_bound_to_snapshot(self):
        with TemporaryDirectory() as name:
            source = Path(name) / 'comic.cbz'
            payload = archive([('cover.png', picture('red'))]).getvalue()
            source.write_bytes(payload)
            download = SimpleNamespace(id=1, external_id='fixture', external_client=SimpleNamespace(id=3, get_client_data=lambda: {}))
            token = _review_token(download, source, source.stat())
            with patch('backend.features.completed_usenet._completed_storage', return_value='fixture'), \
                    patch('backend.features.completed_usenet._completed_output', return_value=(source, None)):
                self.assert_color(completed_sab_cover(download, token), (255, 0, 0))
                source.write_bytes(b'changed')
                self.assertIsNone(completed_sab_cover(download, token))

    def test_provider_resolves_exact_issue_and_safe_cover(self):
        provider = ComicVine.__new__(ComicVine)
        provider._params = {'format': 'json', 'api_key': 'fixture'}
        session = MagicMock()
        session.return_value.__aenter__.return_value = session
        response = session.get.return_value.__aenter__.return_value
        response.status = 200
        cover = 'https://comicvine.gamespot.com/a/uploads/scale_small/fixture.jpg'
        response.json = AsyncMock(return_value={'status_code': 1, 'results': {'id': 203, 'image': {'small_url': cover}}})
        with patch('backend.implementations.comicvine.ClientSession', session):
            self.assertEqual(run(provider.fetch_issue_cover(203)), cover)
            self.assertTrue(session.get.call_args.args[0].endswith('/issue/4000-203/'))
            self.assertFalse(session.get.call_args.kwargs['allow_redirects'])
            self.assertIsNone(run(provider.fetch_issue_cover(204)))
            image = response.json.return_value['results']['image']
            legacy = 'https://comicvine1.cbsistatic.com/uploads/scale_small/fixture.jpg'
            image['small_url'] = legacy
            self.assertEqual(run(provider.fetch_issue_cover(203)), legacy)
            for unsafe in ('https://untrusted.invalid/a/uploads/fixture.jpg',
                           'http://comicvine.gamespot.com/a/uploads/fixture.jpg',
                           cover + '?signature=fixture', cover + '#fragment',
                           'https://comicvine.gamespot.com/a/uploads-other/fixture.jpg'):
                with self.subTest(unsafe=unsafe):
                    image['small_url'] = unsafe
                    self.assertIsNone(run(provider.fetch_issue_cover(203)))
            image['small_url'] = cover
            response.status = 429
            self.assertIsNone(run(provider.fetch_issue_cover(203)))


class CoverPreviewAPITest(TestCase):
    setUp = fixture.IssuePackConversionTest.setUp

    def test_read_only_archive_and_exact_catalog_route(self):
        self.settings = replace(self.settings, api_key='review-fixture', comicvine_api_key='metadata-fixture')
        current_app.register_blueprint(api, url_prefix='/api')
        client = current_app.test_client()
        root = self.folder.parent
        staged = root / 'bundle-imports' / 'pack-fixture'
        staged.mkdir(parents=True)
        source = staged / 'comic.cbz'
        original = archive([('cover.png', picture('red'))]).getvalue()
        source.write_bytes(original)
        (staged / 'linked.cbz').symlink_to(source)
        self.db.executemany('''INSERT INTO bundle_imports (id, volume_id, issue_id, title, name, staged_path)
            VALUES (?, 1, 2, 'Fixture', 'Comic.cbz', ?)''',
            [(1, 'pack-fixture/comic.cbz'), (2, 'pack-fixture/linked.cbz'), (3, '../outside.cbz')])
        self.db.connection.commit()
        route = '/api/activity/bundle-imports/1/cover'
        self.assertEqual(client.get(route).status_code, 401)
        query = {'api_key': 'review-fixture'}
        response = client.get(route, query_string=query)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'image/jpeg')
        self.assertIn('no-store', response.cache_control)
        for entry in (2, 3, 99):
            self.assertEqual(client.get(f'/api/activity/bundle-imports/{entry}/cover', query_string=query).status_code, 404)
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(self.db.execute('SELECT issue_id FROM bundle_imports WHERE id=1').fetchone()[0], 2)
        self.assertEqual(self.db.execute('SELECT count(*) FROM issues_files').fetchone()[0], 0)
        cover = 'https://comicvine.gamespot.com/a/uploads/scale_small/fixture.jpg'
        with patch.object(ComicVine, 'fetch_issue_cover', AsyncMock(return_value=cover)) as lookup:
            self.assertEqual(client.get('/api/issues/4/cover').status_code, 401)
            result = client.get('/api/issues/4/cover', query_string=query)
            self.assertEqual(result.json['result']['url'], cover)
            lookup.assert_awaited_once_with(204)
