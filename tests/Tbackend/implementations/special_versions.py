from contextlib import closing
from sqlite3 import connect
from types import SimpleNamespace
from typing import Optional, cast
from unittest import TestCase
from unittest.mock import patch

from backend.base.definitions import IssueData, SearchResultData, SpecialVersion, VolumeData
from backend.base.file_extraction import extract_filename_data
from backend.implementations.matching import check_search_result_match, parse_run_release
from backend.implementations.volumes import (_refresh_special_versions,
                                            determine_special_version)


class SpecialVersionsTest(TestCase):
    def setUp(self):
        self.volume = self.enterContext(patch('backend.implementations.volumes.Volume')).return_value
        self.enterContext(patch('backend.implementations.matching.blocklist_contains', return_value=False))

    def classify(self, title, *, issue_title=None, description=None, date: Optional[str]='2026-09-23'):
        data = SimpleNamespace(title=title, description=description, alt_title=None,
                               year=2026, volume_number=1)
        issue = SimpleNamespace(title=issue_title, date=date, calculated_issue_number=1.0)
        self.volume.get_data.return_value = data
        self.volume.get_issues.return_value = [issue]
        data.special_version = determine_special_version(1)
        return data, issue

    def test_older_numbered_releases_match_their_own_series(self):
        for title, date in (
            ('Infernal Hulk vs. Fantastic Four', '2026-10-14'),
            ('Infernal Hulk vs. Wolverine', '2026-09-23'),
            ('Punisher Showdowns: Black Widow', '2026-10-21'),
        ):
            with self.subTest(title=title):
                volume, issue = self.classify(title, date=date)
                self.assertEqual(volume.special_version, SpecialVersion.NORMAL)
                results = {
                    '#001': (True, None),
                    '#002': (False, "Issue numbers don't match"),
                    'TPB': (False, 'Special version conflict'),
                }
                for suffix, (match, reason) in results.items():
                    release = extract_filename_data(f'{title} {suffix} (2026).cbz', assume_volume_number=False)
                    release['link'] = 'https://example.invalid/release'
                    self.assertEqual(check_search_result_match(release, volume, [issue], {1.0: 2026}, 1.0),
                                     {'match': match, 'match_issue': reason})

    def test_explicit_format_labels_still_classify(self):
        for title, issue_title, description, expected in (
            ('Collected Adventures (TPB)', None, None, SpecialVersion.TPB),
            ('Collected Adventures', 'Trade Paperback', None, SpecialVersion.TPB),
            ('Collected Adventures', None, '<p>A <b>trade paperback</b> which reprints earlier issues.</p>', SpecialVersion.TPB),
            ('Collected Adventures', None, '<p>Trade paperback collecting earlier issues.</p>', SpecialVersion.TPB),
            ('Adventure Special One-Shot', None, None, SpecialVersion.ONE_SHOT),
            ('Collected Adventures', 'HC', None, SpecialVersion.HARD_COVER),
            ('Collected Adventures', None, '<p>Omnibus edition collecting the original series.</p>', SpecialVersion.OMNIBUS),
            ('Collected Adventures', 'Volume 1', None, SpecialVersion.VOLUME_AS_ISSUE),
        ):
            with self.subTest(title=title, issue=issue_title, description=description):
                volume, _ = self.classify(title, issue_title=issue_title, description=description)
                self.assertEqual(volume.special_version, expected)

    def test_undated_issue_uses_nearby_same_volume_years(self):
        volume, issue = self.classify('Wonder Woman', date=None)
        volume.year = 2023
        issue.calculated_issue_number = 39.0
        release = cast(SearchResultData, {**extract_filename_data('Wonder Woman #039 (2026).cbz', assume_volume_number=False),
                                          'link': 'https://example.invalid/release'})
        volume_data, issue_data = cast(VolumeData, volume), [cast(IssueData, issue)]
        self.assertEqual((release['issue_number'], release['year']), (39.0, 2026))
        for years, expected in (
            ({38.0: 2026, 39.0: None}, True),
            ({38.0: 2025, 39.0: None, 40.0: 2026}, True),
            ({37.0: 2026, 38.0: None, 39.0: None}, True),
            ({36.0: 2026, 39.0: None}, False),
            ({39.0: None, 40.0: 2026}, False),
            ({38.0: 2026, 39.0: None, 40.0: 2025}, False),
            ({38.0: 2023, 39.0: None}, False),
            ({38.0: 2026, 39.0: 2026}, True),
        ):
            with self.subTest(years=years):
                self.assertEqual(check_search_result_match(release, volume_data, issue_data, years, 39.0)['match'], expected)
        years = {38.0: 2026, 39.0: None}
        self.assertFalse(check_search_result_match(release, volume_data, issue_data, years, 38.0)['match'])
        release['year'] = None
        self.assertFalse(check_search_result_match(release, volume_data, issue_data, years, 39.0)['match'])
        self.assertIsNone(issue.date)

    def test_fantastic_four_2099_undated_catalog_matches_only_1996_releases(self):
        volume, issue = self.classify('Fantastic Four 2099', date=None)
        volume.year, volume.special_version = 1996, SpecialVersion.NORMAL
        volume_data, issues = cast(VolumeData, volume), [cast(IssueData, issue)]
        years: dict[float, Optional[int]] = {float(number): None for number in range(1, 9)}
        for number in range(1, 9):
            for title in (f'Fantastic Four 2099 {number:03} (1996) (digital) (Marika-Empire)',
                          f'Fantastic.Four.2099.{number:03}.1996.digital.Marika-Empire'):
                with self.subTest(title=title):
                    release = cast(SearchResultData, {**parse_run_release(title, volume_data), 'link': 'fixture'})
                    self.assertTrue(check_search_result_match(release, volume_data, issues, years)['match'])
                    self.assertTrue(check_search_result_match(release, volume_data, issues, years, number)['match'])
                    self.assertFalse(check_search_result_match(release, volume_data, issues, years, number + 1)['match'])
        for title in ('Fantastic Four 2099 #1 (2019)', 'Fantastic Four 2099 001 (2020)',
                      'Fantastic Four 2099 001 (1997)', 'Fantastic Four 2099 01',
                      'Fantastic Four 2099 009 (1996)', 'Fantastic Four – Doom 2099 Omnibus (2025)'):
            with self.subTest(title=title):
                release = cast(SearchResultData, {**parse_run_release(title, volume_data), 'link': 'fixture'})
                self.assertFalse(check_search_result_match(release, volume_data, issues, years)['match'])

    def test_ka_zar_sibling_rivalry_matches_only_the_1997_flashback(self):
        volume, issue = self.classify('Ka-Zar', date=None)
        volume.comicvine_id, volume.year, volume.volume_number = 6006, 1997, 3
        volume.special_version = SpecialVersion.NORMAL
        issue.calculated_issue_number = -1.0
        years = {-1.0: None, 1.0: None}
        title = 'Ka-Zar - Sibling Rivalry -001 (1997) (Digital) (Shadowcat-Empire)'
        for filename, target, expected in (
            (title, -1.0, True), (title, None, True), (title, 1.0, False),
            (title.replace('-001', '001'), -1.0, False),
            (title.replace('(1997)', '(1998)'), -1.0, False),
            (title.replace('(1997)', ''), -1.0, False),
            (title.replace('Ka-Zar', 'Ka-Zar v2'), -1.0, False),
            (title.replace('Sibling Rivalry', 'Savage Land'), -1.0, False),
        ):
            with self.subTest(filename=filename, target=target):
                release = {**parse_run_release(filename, volume), 'link': 'fixture'}
                self.assertEqual(check_search_result_match(release, volume, [issue], years, target)['match'], expected)
        release = {**parse_run_release(title, volume), 'link': 'fixture'}
        with patch('backend.implementations.matching.blocklist_contains', return_value=True):
            self.assertEqual(check_search_result_match(release, volume, [issue], years, -1.0)['match_issue'],
                             'Link is blocklisted')
        volume.comicvine_id = 2692
        self.assertFalse(check_search_result_match(release, volume, [issue], years, -1.0)['match'])

    def test_incidental_format_references_do_not_classify(self):
        for description in (
            '<p>Originally released as a single issue and included in the <a href="/book/">trade paperback</a>.</p>',
            '<p>This issue is included in the upcoming hardcover.</p>',
            '<p>One-shot collections include this story.</p>',
            '<p>A trade paperback of the preceding series is also available.</p>',
        ):
            with self.subTest(description=description):
                volume, _ = self.classify('Uncollected Adventures', description=description)
                self.assertEqual(volume.special_version, SpecialVersion.NORMAL)

    def test_refresh_preserves_locked_formats_and_linked_collections(self):
        with closing(connect(':memory:')) as db:
            db.executescript('''
                CREATE TABLE volumes (id INTEGER PRIMARY KEY, special_version TEXT, special_version_locked INTEGER);
                CREATE TABLE issues (id INTEGER PRIMARY KEY, volume_id INTEGER);
                CREATE TABLE issues_files (issue_id INTEGER);
                CREATE TABLE volume_files (volume_id INTEGER);
                INSERT INTO volumes VALUES (1, 'tpb', 0), (2, 'tpb', 1),
                    (3, 'tpb', 0), (4, 'hard-cover', 0), (5, NULL, 0), (6, 'tpb', 0);
                INSERT INTO issues VALUES (31, 3);
                INSERT INTO issues_files VALUES (31);
                INSERT INTO volume_files VALUES (4);
            ''')
            with patch('backend.implementations.volumes.get_db', return_value=db):
                _refresh_special_versions({1: SpecialVersion.NORMAL, 2: SpecialVersion.NORMAL,
                                           3: SpecialVersion.NORMAL, 4: SpecialVersion.OMNIBUS,
                                           5: SpecialVersion.TPB})
            expected = [(1, None), (2, 'tpb'), (3, 'tpb'), (4, 'hard-cover'), (5, 'tpb'), (6, 'tpb')]
            self.assertEqual(db.execute('SELECT id, special_version FROM volumes ORDER BY id').fetchall(), expected)
            self.assertEqual(db.execute('SELECT * FROM issues_files').fetchall(), [(31,)])
            self.assertEqual(db.execute('SELECT * FROM volume_files').fetchall(), [(4,)])
