from hashlib import sha256
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

from PIL import Image

from tests.Tbackend.implementations import LH_duplicates as fixture
from tests.Tbackend.implementations import issue_pack_conversion as pack_fixture


BASE = '/api/library-health/scan-credits'
AUTH = {'api_key': 'fixture-only'}


def png(color):
    data = BytesIO()
    Image.new('RGB', (30, 45), color).save(data, 'PNG')
    return data.getvalue()


def comic(path, members):
    with ZipFile(path, 'w', compression=ZIP_DEFLATED) as archive:
        for name, content in members:
            archive.writestr(name, content)


class ScanCreditsTest(pack_fixture.IssuePackConversionTest):
    put = fixture.DuplicateAuditTest.put
    setup_client = fixture.DuplicateAuditTest.setup_client

    def test_read_only_review_and_exact_export(self):
        client = self.setup_client()
        ref, cover, story = png('red'), png('blue'), png('green')
        archive = self.put('Issue one.cbz', 1)
        kept = [('002.png', cover), ('011.png', story), ('notes.txt', b'retained')]
        comic(archive, [kept[0], ('Scan team.png', ref), *kept[1:], ('extras/001.png', ref)])
        unknown = self.put('No match.cbz', 2)
        comic(unknown, [('Scan team.png', png('orange')), ('002.png', cover)])
        comic(self.folder / 'Not in database.cbz', [('001.png', ref), ('002.png', cover)])
        before = {p: p.read_bytes() for p in self.folder.iterdir()}
        bindings = self.bindings()
        self.assertEqual(client.get(BASE + '/1').status_code, 401)
        self.assertEqual(client.get(BASE + '/series', query_string={**AUTH, 'query': 'SQUIRREL'}).json['result'][0]['id'], 1)
        params = {**AUTH, 'reference': sha256(ref).hexdigest()}
        rows = client.get(BASE + '/1', query_string=params).json['result']['rows']
        self.assertEqual(len(rows), 2)
        row, skipped = rows
        self.assertEqual(set(row['remove']), {'Scan team.png', 'extras/001.png'})
        self.assertEqual(row['first_retained'], '002.png')
        self.assertIsNone(skipped['token'])
        route = f'{BASE}/1/{row["id"]}'
        for index in range(3):
            with client.get(route, query_string={**params, 'token': row['token'], 'page': index}) as image:
                self.assertEqual(image.status_code, 200)
                self.assertEqual(image.mimetype, 'image/jpeg')
                self.assertEqual(Image.open(BytesIO(image.data)).size, (30, 45))
        body = {'token': row['token'], 'reference': params['reference']}
        self.assertEqual(client.post(route, query_string=AUTH, json=body).status_code, 400)
        body['confirmed'] = True
        self.assertEqual(client.post(route.replace('/1/', '/2/'), query_string=AUTH, json=body).status_code, 409)
        with client.post(route, query_string=AUTH, json=body) as response:
            self.assertEqual(response.status_code, 200)
            self.assertIn('Issue one (cleaned).cbz', response.headers['Content-Disposition'])
            with ZipFile(BytesIO(response.data)) as cleaned:
                self.assertEqual([(item, cleaned.read(item)) for item in cleaned.namelist()], kept)
        self.assertEqual(self.bindings(), bindings)
        self.assertEqual({p: p.read_bytes() for p in self.folder.iterdir()}, before)
        # Change only a retained page: the matched credit set stays the same, but the token must fail.
        comic(archive, [('002.png', png('purple')), ('Scan team.png', ref), *kept[1:], ('extras/001.png', ref)])
        self.assertEqual(client.post(route, query_string=AUTH, json=body).status_code, 409)

    def test_holds_metadata_unsafe_members_symlinks_and_all_page_removal(self):
        client = self.setup_client()
        ref, cover = png('red'), png('green')
        normal = [('001.png', ref), ('002.png', cover)]
        source = self.put('Metadata.cbz', 1)
        comic(source, [*normal, ('ComicInfo.xml', b'<ComicInfo><Pages><Page Image="0"/></Pages></ComicInfo>')])
        comic(self.put('Unsafe.cbz', 2), [*normal, ('../file.txt', b'unsafe')])
        comic(self.put('All match.cbz', 3), [('001.png', ref)])
        link = self.put('Alias.cbz', 4)
        link.unlink()
        link.symlink_to(source)
        params = {**AUTH, 'reference': sha256(ref).hexdigest()}
        rows = client.get(BASE + '/1', query_string=params).json['result']['rows']
        self.assertEqual(len(rows), 4)
        self.assertTrue(all('held' in row and 'token' not in row for row in rows))
        self.assertIn('page indexes', rows[0]['held'])
        self.assertIn('unsafe', rows[1]['held'])
        self.assertIn('No pages', rows[2]['held'])
        self.assertIn('registered series folder', rows[3]['held'])
