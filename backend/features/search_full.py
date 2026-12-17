# -*- coding: utf-8 -*-

from asyncio import gather, run
from math import isfinite
from typing import Callable, Dict, List, Set, Tuple, TypedDict, TypeVar, Union

from backend.base.custom_exceptions import ExternalClientNotFound
from backend.base.definitions import (DownloadType, IndexerClient, IssueData,
                                      MatchedSearchResultData, QueryBuilder,
                                      QueryResult, SearchAction,
                                      SearchIterationStats, SearchQuery,
                                      SearchResultData, SpecialVersion)
from backend.base.file_extraction import refine_special_version
from backend.base.helpers import (check_overlapping_issues,
                                  extract_year_from_date, force_range)
from backend.base.logging import LOGGER
from backend.implementations.external_client_manager import ExternalClients
from backend.implementations.indexer_client_manager import IndexerClients
from backend.implementations.matching import (check_search_result_match, parse_run_release,
                                             same_number_issue_for_year)
from backend.implementations.quality_profiles import volume_profile
from backend.implementations.query_builder_manager import QueryBuilders
from backend.implementations.search_action_planner import SearchActionPlanner
from backend.implementations.volumes import Volume


INVALID_ISSUE_RANGE = 'Invalid issue number or range'


def _valid_issue_number(number) -> bool:
    def finite(value):
        # Integers from filename parsing are small; reject unusual adapter data too.
        try:
            return type(value) in (int, float) and isfinite(value)
        except OverflowError:
            return False

    if number is None:
        return True  # An unnumbered release can still be a special edition.
    if isinstance(number, tuple):
        return (len(number) == 2 and all(map(finite, number))
                and number[0] <= number[1] and finite(number[1] - number[0]))
    return finite(number)


class IndexerTeam(TypedDict):
    indexer: IndexerClient
    query_builder: QueryBuilder
    search_action_planner: SearchActionPlanner


class SearchCoordinator:
    """
    The Search Coordinator handles searching for downloads from start to
    finish, across all indexers. Initialise a coordinator per volume/issue
    search.
    """

    def __init__(
        self,
        volume_id: int,
        wanted_issues: List[int],
        include_usenet: bool = False,
        grab_usenet: bool = False,
        *,
        exhaustive_issue_fallback: bool = False,
        issue_scoped: bool = False
    ) -> None:
        """Initalise the coordinator.

        Args:
            volume_id (int): The ID of the volume to search for.
            wanted_issues (List[int]): The IDs of the issues to search for.
        """
        volume = Volume(volume_id, check_existence=False)
        self.volume_data = volume.get_data()
        self.issue_data = volume.get_issues()
        self.number_to_year: Dict[float, Union[int, None]] = {
            i.calculated_issue_number: extract_year_from_date(i.date)
            for i in self.issue_data
        }

        self.wanted_issues = wanted_issues
        self.found_results: List[MatchedSearchResultData] = []
        self.found_links: Set[str] = set()
        self.is_issue_search = len(self.wanted_issues) == 1
        self.issue_scoped = issue_scoped
        self.grab_usenet = grab_usenet
        self.open_issue_ids = set(wanted_issues) if exhaustive_issue_fallback else None
        self.profile = volume_profile(volume_id)

        self.indexers: List[IndexerTeam] = []
        self.failed_indexers: Set[str] = set()
        self.progress: Union[Callable[[str], None], None] = None
        self.auto_progress: Union[Callable[[str], None], None] = None
        self.search_round = 0
        self._phase: Union[str, None] = None
        for client in IndexerClients.get_all_clients():
            if client.download_type == DownloadType.USENET and not include_usenet:
                continue
            if not client.get_indexer_data()["enabled"]:
                continue

            self.indexers.append({
                "indexer": client,
                "query_builder": QueryBuilders.get_builder(
                    client.download_type
                )(),
                "search_action_planner": SearchActionPlanner(
                    self.volume_data,
                    self.issue_data,
                    wanted_issues,
                    exhaustive_issue_fallback=exhaustive_issue_fallback
                )
            })

        return

    def _rank_search_result(
        self,
        result: MatchedSearchResultData,
        issue_year: Union[int, None] = None,
        calculated_issue_number: Union[float, None] = None
    ) -> List[float]:
        """Give a search result a rank, to sort it on.

        Args:
            result (MatchedSearchResultData): A search result.

            issue_year (Union[int, None]], optional): The year of the issue,
                if searching for an issue and release date is known.
                Defaults to None.

            calculated_issue_number (Union[float, None], optional): The
                calculated_issue_number of the issue.
                Defaults to None.

        Returns:
            List[float]: A list of numbers which determines the ranking of the result.
        """
        if (result.get('match_issue') == INVALID_ISSUE_RANGE
                or not _valid_issue_number(result['issue_number'])):
            return [2]  # After both matches (0) and ordinary non-matches (1).

        title = self.volume_data.title
        volume_number = self.volume_data.volume_number
        year = self.volume_data.year

        rating = []

        # Prefer matches (False == 0 == higher rank)
        rating.append(not result['match'])
        rating.append(self.profile.priority(DownloadType(result.get('download_type', DownloadType.DDL.value))))
        rating.append(-result.get('quality_score', 0))

        # The more words in the search term that are present in
        # the search results' title, the higher ranked it gets
        split_title = title.split(' ')
        rating.append(len([
            word
            for word in result['series'].split(' ')
            if word not in split_title
        ]))

        # Prefer volume number or year matches, even better if both match
        vy_score = 3
        if (
            result['volume_number'] is not None
            and result['volume_number'] == volume_number
        ):
            vy_score -= 1

        if (
            issue_year is not None
            and result['year'] is not None
            and issue_year == result['year']
        ):
            # issue year direct match
            vy_score -= 2

        elif (
            year is not None
            and issue_year is not None
            and result['year'] is not None
            and year - 1 <= result['year'] <= issue_year + 1
        ):
            # fuzzy match between start year and issue year
            vy_score -= 1

        rating.append(vy_score)

        # Sort on issue number fitting
        if calculated_issue_number is not None:
            # Search was for issue
            if (
                isinstance(result['issue_number'], (int, float))
                and calculated_issue_number == result['issue_number']
            ):
                # Issue number is direct match
                rating.append(0)

            elif isinstance(result['issue_number'], tuple):
                if (
                    result['issue_number'][0]
                    <= calculated_issue_number
                    <= result['issue_number'][1]
                ):
                    # Issue number falls between range
                    rating.append(
                        1 - (1 / (
                            result['issue_number'][1] - result['issue_number'][0] + 1
                        ))
                    )

                else:
                    # Issue number falls outside so release is not useful
                    rating.append(3)

            elif result['special_version'] is not None:
                # Issue number not found but is special version
                rating.append(2)

            else:
                # No issue number found and not special version
                rating.append(3)

        else:
            # Search was for volume
            if isinstance(result['issue_number'], tuple):
                rating.append(
                    1.0
                    /
                    (result['issue_number'][1] - result['issue_number'][0] + 1)
                )

            elif isinstance(result['issue_number'], (int, float)):
                rating.append(1)
                rating.append(result["issue_number"])

        return rating

    async def _run_iteration(self) -> List[Tuple[SearchQuery, QueryResult]]:
        """Run one iteration of the searching loop for all indexers.

        Returns:
            List[Tuple[SearchQuery, QueryResult]]: The query and accompanying
                search results from the iteration.
        """
        actions = [
            team["search_action_planner"].next_action()
            for team in self.indexers
        ]

        # Remove indexers that should stop
        for idx, (action, _) in reversed(list(enumerate(actions))):
            if action == SearchAction.STOP:
                del actions[idx]
                await self.indexers[idx]["indexer"].shutdown()
                del self.indexers[idx]

        queries = [
            team["query_builder"].next_query(action, query_keys)
            for (action, query_keys), team in zip(actions, self.indexers)
        ]

        phase = ('packs' if any(action == SearchAction.SEARCH_VOLUME for action, _ in actions)
                 else 'issues' if any(action == SearchAction.SEARCH_ISSUE for action, _ in actions)
                 else self._phase)
        if self.progress and phase and phase != self._phase:
            self.progress(phase)
        self._phase = phase

        if self.auto_progress and actions:
            self.search_round += 1
            issues = list(dict.fromkeys(
                keys.issue_number for _, keys in actions if keys.issue_number is not None
            ))
            targets = ['volume packs'] if any(keys.issue_number is None for _, keys in actions) else []
            if issues:
                numbers = ', '.join(f'#{number}' for number in issues[:3])
                targets.append(numbers + (f' and {len(issues) - 3} more' if len(issues) > 3 else ''))
            indexers = 'indexer' if len(actions) == 1 else 'indexers'
            self.auto_progress(
                f'Round {self.search_round}: checking {" and ".join(targets)} on '
                f'{len(actions)} {indexers} · {len(self.found_results)} unique results reviewed'
            )

        result = await gather(*(
            team["indexer"].search(query)
            for query, team in zip(queries, self.indexers)
        ))

        return list(zip(queries, result))

    async def search(self) -> List[MatchedSearchResultData]:
        """Perform the search.

        Returns:
            List[MatchedSearchResultData]: All search results.
        """
        calculated_issue_number = None
        issue_year = None
        selected_issue_id = None
        if self.is_issue_search and self.indexers:
            issue_data = self.indexers[0][
                "search_action_planner"
            ].issue_data[
                self.wanted_issues[0]
            ]
            calculated_issue_number = issue_data.calculated_issue_number
            issue_year = extract_year_from_date(issue_data.date)
            if self.issue_scoped:
                selected_issue_id = issue_data.id
        issues_by_number = {}
        for issue in self.issue_data:
            issues_by_number.setdefault(issue.calculated_issue_number, []).append(issue)
        repeated = {number: issues for number, issues in issues_by_number.items() if len(issues) > 1}
        rejected = {}

        while self.indexers and self.wanted_issues:
            all_results = await self._run_iteration()
            if not self.indexers:
                break
            best_priority = min(self.profile.priority(team['indexer'].download_type) for team in self.indexers)

            for (indexer_query, indexer_results), team in zip(
                all_results, self.indexers
            ):
                if indexer_results.failed:
                    self.failed_indexers.add(team['indexer'].title)
                stats = SearchIterationStats(
                    result_count=len(indexer_results.results),
                    matched_count=0,
                    new_match_count=0,
                    next_page_available=indexer_results.next_page_available,
                    remaining_wanted_issues=self.wanted_issues,
                    total_available_variations=indexer_query[
                        'total_available_variations'
                    ]
                )

                for indexer_result in indexer_results.results:
                    if self.grab_usenet and indexer_result.get('_nzb_url'):
                        indexer_result['search_only'] = False
                    if indexer_result['year'] is None and indexer_result.get('display_title'):
                        parsed = parse_run_release(indexer_result['display_title'], self.volume_data)
                        if parsed['year'] is not None and parsed['year'] == self.volume_data.year:
                            indexer_result.update(series=parsed['series'], year=parsed['year'],
                                                  volume_number=parsed['volume_number'], special_version=parsed['special_version'],
                                                  issue_number=parsed['issue_number'], annual=parsed['annual'])
                    indexer_result = refine_special_version(
                        self.volume_data,
                        indexer_result
                    )

                    if not _valid_issue_number(indexer_result['issue_number']):
                        # A later valid result for the same link must still qualify.
                        entry = dict(indexer_result, issue_number=None, match=False,
                                     match_issue=INVALID_ISSUE_RANGE, search_only=True,
                                     download_type=team['indexer'].download_type.value,
                                     quality_score=0)
                        entry.pop('_nzb_url', None)
                        rejected.setdefault(entry['link'], entry)
                        continue

                    is_duplicate = indexer_result["link"] in self.found_links

                    match_result = check_search_result_match(
                        indexer_result, self.volume_data, self.issue_data,
                        self.number_to_year, calculated_issue_number
                    )
                    number = indexer_result['issue_number']
                    if match_result['match'] and repeated and number is not None:
                        start, end = force_range(number)
                        if any(start <= n <= end for n in repeated):
                            # Only issue-specific Usenet grabs carry a stable issue ID to import.
                            exact = same_number_issue_for_year(repeated.get(start, []), indexer_result['year'])
                            if (start != end or selected_issue_id is None or exact is None
                                    or exact.id != selected_issue_id
                                    or team['indexer'].download_type != DownloadType.USENET):
                                match_result = {'match': False, 'match_issue': 'Issue number is shared; review required'}
                    if match_result['match']:
                        stats.matched_count += 1

                        if (is_duplicate or indexer_result.get('search_only')
                                or self.profile.priority(team['indexer'].download_type) > best_priority):
                            # Keep the fallback candidate, but don't stop the preferred protocol's search.
                            pass

                        elif indexer_result["special_version"]:
                            self.wanted_issues.clear()
                            stats.new_match_count += 1

                        elif (
                            indexer_result["issue_number"] is not None
                        ):
                            n_start, n_end = force_range(
                                indexer_result["issue_number"]
                            )
                            covered = {issue.id for issue in self.issue_data
                                       if n_start <= issue.calculated_issue_number <= n_end
                                       and (n_start != n_end or n_start not in repeated
                                            or issue.id == selected_issue_id)}
                            # A pack containing owned or unmonitored issues is not
                            # selectable and must not suppress individual searches.
                            if ((self.open_issue_ids is None or covered <= self.open_issue_ids)
                                    and not covered.isdisjoint(self.wanted_issues)):
                                self.wanted_issues[:] = [i for i in self.wanted_issues if i not in covered]
                                stats.new_match_count += 1

                    if not is_duplicate:
                        self.found_links.add(indexer_result['link'])
                        self.found_results.append({
                            **indexer_result,
                            **match_result,
                            'download_type': team['indexer'].download_type.value,
                            'quality_score': self.profile.score(indexer_result)
                        })

                team["search_action_planner"].process_stats(stats)

        await gather(*(
            indexer['indexer'].shutdown()
            for indexer in self.indexers
        ))

        self.found_results.extend(entry for link, entry in rejected.items()
                                  if link not in self.found_links)
        self.found_results.sort(key=lambda r: self._rank_search_result(
            r, issue_year, calculated_issue_number
        ))
        return self.found_results


def manual_search(
    volume_id: int,
    issue_id: Union[int, None] = None,
    *,
    details: Union[dict, None] = None,
    progress: Union[Callable[[str], None], None] = None
) -> List[MatchedSearchResultData]:
    """Do a manual search for a volume or issue.

    Args:
        volume_id (int): The id of the volume to search for.
        issue_id (Union[int, None], optional): The ID of the issue to search for,
            in the case that you want to search for an issue instead of a volume.
            Defaults to None.

    Returns:
        List[MatchedSearchResultData]: List with search results.
    """
    volume = Volume(volume_id)
    volume_data = volume.get_data()

    if issue_id:
        wanted_issues = [issue_id]
        issue_number = volume.get_issue(issue_id).get_data().issue_number
    else:
        wanted_issues = [
            issue.id
            for issue in volume.get_issues(_skip_files=True)
        ]
        issue_number = None

    LOGGER.info(
        'Starting manual search: %s (%d) %s',
        volume_data.title, volume_data.year,
        f'#{issue_number}' if issue_number else ''
    )

    coordinator = SearchCoordinator(volume_id, wanted_issues, include_usenet=True, issue_scoped=issue_id is not None)
    coordinator.progress = progress
    indexer_count = len(coordinator.indexers)
    results = run(coordinator.search())
    if details is not None:
        details.update(indexer_count=indexer_count,
                       failed_indexers=sorted(coordinator.failed_indexers, key=str.casefold),
                       match_count=sum(result['match'] for result in results))
    # Never serialize or log signed URLs. Unmatched results require an
    # explicit override from this particular manual search.
    from backend.implementations.indexer_clients.usenet.Newznab import remember_release
    for result in results:
        nzb = result.pop('_nzb_url', None)
        if nzb and result['match_issue'] != 'Link is blocklisted':
            remember_release(volume_id, issue_id, result['indexer_id'],
                             result['link'], result['display_title'], nzb, result['match'], result['indexer_title'])
            result['search_only'] = False
    LOGGER.debug('Manual search results: %s', results)
    if details is not None:
        for result in results:
            result['score_rules'] = coordinator.profile.matching_rules(result)
    return results


SearchResultDataType = TypeVar("SearchResultDataType", bound=SearchResultData)


def choose_downloads(
    search_results: List[SearchResultDataType],
    open_issues: List[Tuple[int, float]],
    volume_issues: List[IssueData]
) -> List[SearchResultDataType]:
    """Find a combination of non-overlapping search results that download
    the most issues that aren't downloaded already.

    Args:
        search_results (List[SearchResultDataType]): The list of search results
            that match to the volume.
        open_issues (List[Tuple[int, float]]): The list of issues that aren't
            downloaded already (issue id, calculated issue number).
        volume_issues (List[IssueData]): All issues that the volume has, ordered
            based on the calculated issue numbers.

    Returns:
        List[SearchResultDataType]: The selected search results to download.
    """
    chosen_downloads: List[SearchResultDataType] = []
    searchable_issue_numbers = {i[1] for i in open_issues}

    for search_result in search_results:
        # Determine what issues the result covers
        if search_result["special_version"]:
            search_result["issue_number"] = 1.0
            covered_issues = volume_issues

        elif search_result["issue_number"] is not None:
            if isinstance(search_result["issue_number"], tuple):
                n_start, n_end = search_result["issue_number"]
            else:
                n_start, n_end = force_range(search_result["issue_number"])

            covered_issues = [
                issue
                for issue in volume_issues
                if n_start <= issue.calculated_issue_number <= n_end
            ]

        else:
            continue

        if any(
            i.calculated_issue_number not in searchable_issue_numbers
            for i in covered_issues
        ):
            # Part or all of what the result covers is already downloaded
            continue

        # Check that any other selected download doesn't already cover the issue
        for part in chosen_downloads:
            if check_overlapping_issues(
                part["issue_number"], # type: ignore
                search_result["issue_number"]
            ):
                break
        else:
            chosen_downloads.append(search_result)

    return chosen_downloads


def auto_search(
    volume_id: int,
    issue_id: Union[int, None] = None,
    *, include_usenet: bool = False,
    progress: Union[Callable[[str], None], None] = None
) -> List[MatchedSearchResultData]:
    """Search for a volume or issue and automatically choose a result.

    Args:
        volume_id (int): The ID of the volume to search for.
        issue_id (Union[int, None], optional): The ID of the issue to search for,
            in the case that you want to search for an issue instead of a volume.
            Defaults to None.

    Returns:
        List[MatchedSearchResultData]: List with chosen search results.
    """
    volume = Volume(volume_id)
    volume_data = volume.get_data()
    volume_issues = volume.get_issues(_skip_files=True)
    volume_issues.sort(key=lambda i: i.calculated_issue_number)

    LOGGER.info(
        'Starting auto search for volume %d %s',
        volume_id,
        f'issue {issue_id}' if issue_id else ''
    )

    searchable_issues: List[Tuple[int, float]] = []
    if not volume_data.monitored:
        # Volume is unmonitored so don't auto search
        pass

    elif issue_id is None:
        # Auto search volume
        # Get open issues (monitored and no file).
        searchable_issues = sorted(volume.get_open_issues(), key=lambda issue: issue[1])

    else:
        # Auto search issue
        issue = volume.get_issue(issue_id)
        issue_data = issue.get_data()
        if issue_data.monitored and not issue.get_files():
            # Issue is open
            searchable_issues = [(issue_id, issue_data.calculated_issue_number)]

    if not searchable_issues:
        # No issues to search for
        result = []
        LOGGER.debug(f'Auto search results: {result}')
        if progress:
            progress('Skipped: no missing monitored issues to search')
        return result

    if progress:
        progress(f'Preparing searches for {len(searchable_issues)} missing monitored '
                 f'issue{"" if len(searchable_issues) == 1 else "s"}')
    if include_usenet:
        try:
            ExternalClients.get_least_used_client(DownloadType.USENET)
        except ExternalClientNotFound:
            include_usenet = False

    coordinator = SearchCoordinator(
        volume_id,
        [i[0] for i in searchable_issues],
        include_usenet=include_usenet,
        grab_usenet=include_usenet,
        issue_scoped=issue_id is not None,
        exhaustive_issue_fallback=issue_id is None and volume_data.special_version == SpecialVersion.NORMAL
    )
    coordinator.auto_progress = progress
    search_results = [
        r
        for r in run(coordinator.search())
        if r["match"] and not r.get('search_only')
    ]
    failures = len(coordinator.failed_indexers)
    warning = (f' · {failures} indexer{"" if failures == 1 else "s"} reported errors'
               if failures else '')
    reviewed = len(coordinator.found_results)
    if progress and coordinator.search_round:
        progress(f'Selecting releases: {len(search_results)} eligible out of {reviewed} '
                 f'unique results reviewed{warning}')

    if issue_id is not None or volume_data.special_version not in (
        SpecialVersion.NORMAL,
        SpecialVersion.VOLUME_AS_ISSUE
    ):
        # We're searching for one "item", so just grab first search result.
        result = search_results[:1] if search_results else []
    else:
        result = choose_downloads(search_results, searchable_issues, volume_issues)
        if volume_data.special_version == SpecialVersion.NORMAL:
            # A mixed-ownership range can only be grabbed as individual folder files.
            # Do not use an ordinary mirror for a release selected on that basis.
            wanted = {number for _, number in searchable_issues}
            selected = {number for number in wanted if any(
                force_range(r['issue_number'])[0] <= number <= force_range(r['issue_number'])[1]
                for r in result)}
            for candidate in search_results:
                covered = candidate['issue_number']
                if (candidate.get('download_type') != DownloadType.DDL.value
                        or candidate in result or not isinstance(covered, tuple)
                        or not any(covered[0] <= n <= covered[1] for n in wanted - selected)):
                    continue
                indexer = IndexerClients.get_client(candidate['indexer_id'])
                if indexer.download_type == DownloadType.DDL and indexer.client_type == 'GetComics':
                    result.append(dict(candidate, _members_only=True))
                    break


    if progress and not result:
        progress(f'No releases selected · {reviewed} unique results reviewed{warning}'
                 if coordinator.search_round else 'No eligible indexers available for this search')
    return _prepare_auto_grabs(result, volume_id, issue_id)


def _prepare_auto_grabs(results: List[MatchedSearchResultData], volume_id: int,
                        issue_id: Union[int, None]) -> List[MatchedSearchResultData]:
    from backend.implementations.indexer_clients.usenet.Newznab import remember_release
    for result in results:
        nzb = result.pop('_nzb_url', None)
        if nzb:
            remember_release(volume_id, issue_id, result['indexer_id'],
                             result['link'], result['display_title'], nzb, True, result['indexer_title'])
    LOGGER.debug('Auto search results: %s', results)
    return results
