from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from backend.implementations.comicvine import ComicVine


class ComicVineSearchFormatsTest(IsolatedAsyncioTestCase):
    async def test_search_flags_explicit_tpbs_without_dropping_any_results(self):
        cases = (
            ('Hero Adventures', 24, None, None, False),
            ('Hero Adventures Annual', 1, None, 'Later reprinted in the trade paperback.', False),
            ('Hero Adventures Special', 1, None, '<p>One-shot story.</p>', False),
            ('Hero Adventures (TPB)', 1, None, None, True),
            ('Hero Adventures', 3, 'Trade paperbacks collecting the series.', None, True),
            ('Hero Adventures: Return', 1, None, '<p>A <b>trade paperback</b> that collects early issues.</p>', True),
            ('Hero Adventures: Omnibus', 1, None, 'Omnibus that includes two trade paperbacks.', False),
            ('Hero Adventures: Unlabeled', 1, None, None, False),
        )
        rows = [dict(id=i, name=title, count_of_issues=count, deck=deck, description=description,
                     image={'small_url': ''}, site_detail_url='')
                for i, (title, count, deck, description, _) in enumerate(cases, 1)]
        cv = object.__new__(ComicVine)
        cursor = self.enterContext(patch('backend.implementations.comicvine.get_db')).return_value
        cursor.execute.return_value = [(4, 42)]
        self.enterContext(patch('backend.implementations.comicvine.StatusHandlers'))
        query = self.enterContext(patch.object(cv, '_ComicVine__search_query', AsyncMock(return_value=rows)))
        results = await cv.search_volumes('Hero Adventures')
        query.assert_awaited_once_with('Hero Adventures')
        self.assertEqual([r['comicvine_id'] for r in results], list(range(1, len(cases) + 1)))
        self.assertEqual([r['is_tpb'] for r in results], [case[-1] for case in cases])
        self.assertEqual(results[3]['already_added'], 42)
