from types import SimpleNamespace
from typing import cast
from unittest import TestCase
from unittest.mock import AsyncMock, Mock, patch

from backend.base.definitions import (DownloadType, MatchedSearchResultData,
                                      QueryResult, SearchResultData, SpecialVersion)
from backend.features.search_full import SearchCoordinator, auto_search


class SearchRankingTest(TestCase):
    def setUp(self):
        self.volume = self.enterContext(patch('backend.features.search_full.Volume')).return_value
        self.volume.get_data.return_value = SimpleNamespace(
            title='Fixture Comics', alt_title=None, year=2020, volume_number=1,
            special_version=SpecialVersion.NORMAL, monitored=True)
        self.issue = SimpleNamespace(id=1, calculated_issue_number=1.5,
                                     date='2020-01-01', monitored=True)
        self.second = SimpleNamespace(id=2, calculated_issue_number=2.0, date='2020-02-01')
        self.volume.get_issues.return_value = [self.issue, self.second]
        self.volume.get_open_issues.return_value = [(1, 1.5), (2, 2.0)]
        self.volume.get_issue.return_value.get_data.return_value = self.issue
        self.volume.get_issue.return_value.get_files.return_value = []
        self.indexer = Mock(download_type=DownloadType.DDL, shutdown=AsyncMock())
        self.indexer.get_indexer_data.return_value = {'enabled': True}
        self.enterContext(patch('backend.features.search_full.IndexerClients.get_all_clients',
                                return_value=[self.indexer]))
        self.enterContext(patch('backend.features.search_full.QueryBuilders.get_builder'))
        self.enterContext(patch('backend.implementations.matching.blocklist_contains', return_value=False))
        self.profile = self.enterContext(patch('backend.features.search_full.volume_profile')).return_value
        self.profile.priority.side_effect = lambda protocol: 0 if protocol == DownloadType.DDL else 1
        self.profile.score.side_effect = lambda result: result.get('quality_score', 0)

    @staticmethod
    def release(link, number, **extra):
        return dict(series='Fixture Comics', year=2020, volume_number=1,
                    special_version=None, annual=False, link=link, issue_number=number, **extra)

    def test_mixed_provider_batch_selects_only_valid_results(self):
        for issue_id, number in ((None, (1.5, 2.0)), (1, 1.5)):
            with self.subTest(issue_id=issue_id):
                rows = [self.release('bad', (5.0, 4.0), _nzb_url='https://example.invalid/nzb'),
                        self.release('good', (6.0, 4.0)),
                        self.release('nonfinite', float('nan')),
                        self.release('good', number)]
                batch = [({'total_available_variations': 1}, QueryResult(cast(list[SearchResultData], rows), False))]
                async def run_batch(coordinator):
                    if coordinator.found_results:
                        coordinator.indexers.clear()
                        return []
                    return batch

                with patch.object(SearchCoordinator, '_run_iteration', autospec=True, side_effect=run_batch), \
                        patch.object(SearchCoordinator, '_rank_search_result', autospec=True,
                                     side_effect=SearchCoordinator._rank_search_result) as rank:
                    selected = auto_search(1, issue_id)
                self.assertEqual([entry['link'] for entry in selected], ['good'])
                reviewed = {call.args[1]['link']: call.args[1] for call in rank.call_args_list}
                self.assertEqual(set(reviewed), {'good', 'bad', 'nonfinite'})
                for link in ('bad', 'nonfinite'):
                    self.assertFalse(reviewed[link]['match'])
                    self.assertTrue(reviewed[link]['search_only'])
                    self.assertIsNone(reviewed[link]['issue_number'])
                    self.assertEqual(reviewed[link]['match_issue'], 'Invalid issue number or range')
                    self.assertNotIn('_nzb_url', reviewed[link])

    def test_ranking_keeps_protocol_quality_and_valid_issue_order(self):
        coordinator = SearchCoordinator(1, [1])
        def rank(number, *, quality=0, protocol=DownloadType.DDL, target=None):
            return coordinator._rank_search_result(
                cast(MatchedSearchResultData, self.release('fixture', number, match=True,
                     quality_score=quality, download_type=protocol.value)), calculated_issue_number=target)

        self.assertLess(rank((-2.0, 2.5)), rank(1))
        self.assertLess(rank(-1.5, target=-1.5), rank((-2.0, -1.0), target=-1.5))
        self.assertLess(rank(1, quality=1), rank((1.0, 10.0)))
        self.assertLess(rank(1), rank((1.0, 10.0), protocol=DownloadType.USENET, quality=100))
        for invalid in ((5.0, 4.0), (6.0, 4.0), (2.0,), (1.0, float('inf')),
                        float('-inf'), float('nan'), (-1e308, 1e308), True, 10**500):
            with self.subTest(invalid=invalid):
                self.assertEqual(rank(invalid), [2])
                self.assertEqual(rank(invalid, target=1.5), [2])
