"""Search all configured Comics indexers through one Prowlarr connection."""
from asyncio import run
from collections import Counter
from json import loads

from aiohttp import ClientError, ClientSession, ClientTimeout

from backend.base.custom_exceptions import ClientNotWorking, CredentialInvalid
from backend.base.definitions import (BrokenClientReason, Constants, DownloadType,
                                      IndexerClientField as ICF, QueryResult,
                                      SearchQuery)
from backend.implementations.indexer_client_manager import IndexerClients
from backend.implementations.indexer_clients.usenet.Newznab import (
    NewznabIndexer, _MAX_FEED_BYTES, _PAGE_SIZE, _endpoint
)


def _is_usenet(protocol):
    return (isinstance(protocol, str) and protocol.casefold() == 'usenet'
            or type(protocol) is int and protocol == 1)


def _supports_comics(indexer):
    categories = (indexer.get('capabilities') or {}).get('categories') or []
    return any(category.get('id') == 7030 or any(
        sub.get('id') == 7030 for sub in category.get('subCategories') or []
    ) for category in categories)


def _indexer_name(value):
    if isinstance(value, str):
        name = value.strip()
        if name.isprintable() and len(name) <= 255 and '://' not in name:
            return name
    return None


async def _fetch(url, token, resource, params=None):
    if not token:
        raise CredentialInvalid()
    base = _endpoint(url)[:-4]
    try:
        async with ClientSession(timeout=ClientTimeout(total=Constants.REQUEST_TIMEOUT)) as session:
            async with session.get(f'{base}/api/v1/{resource}', params=params,
                                   headers={'X-Api-Key': token}, allow_redirects=False) as response:
                if response.status in (401, 403):
                    raise CredentialInvalid()
                if response.status != 200:
                    raise ClientNotWorking(BrokenClientReason.CONNECTION_ERROR)
                body = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    body.extend(chunk)
                    if len(body) > _MAX_FEED_BYTES:
                        raise ValueError()
        items = loads(body)
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise ValueError()
        return items
    except (ClientError, TimeoutError):
        raise ClientNotWorking(BrokenClientReason.CONNECTION_ERROR) from None
    except ValueError:
        raise ClientNotWorking(BrokenClientReason.FAILED_PROCESSING_RESPONSE) from None


@IndexerClients.register_client(
    DownloadType.USENET, 'Prowlarr', (ICF.TITLE, ICF.ENABLED, ICF.URL, ICF.API_TOKEN),
    allow_multiple_instances=True
)
class ProwlarrIndexer(NewznabIndexer):
    _public_nzb_redirects = 3
    _search_indexers = None

    @classmethod
    def test(cls, url, **extra_fields):
        run(_fetch(url, extra_fields.get('api_token'), 'indexer'))

    async def search(self, query: SearchQuery) -> QueryResult:
        try:
            if self._search_indexers is None:
                indexers = await _fetch(self._url, self._api_token, 'indexer')
                self._search_indexers = {
                    item['id']: _indexer_name(item.get('name')) for item in indexers
                    if item.get('enable') is True and item.get('supportsSearch') is not False
                    and _is_usenet(item.get('protocol')) and _supports_comics(item)
                    and type(item.get('id')) is int and item['id'] > 0
                }
            if not self._search_indexers:
                return QueryResult([], next_page_available=False)

            # Some Prowlarr versions return no results unless concrete indexer IDs are supplied.
            items = await _fetch(self._url, self._api_token, 'search', [
                ('query', query['query']), ('type', 'search'), ('categories', '7030'),
                ('limit', _PAGE_SIZE), ('offset', (query['page'] - 1) * _PAGE_SIZE),
                *(('indexerIds', indexer_id) for indexer_id in sorted(self._search_indexers))
            ])
        except (ClientNotWorking, CredentialInvalid):
            return QueryResult([], next_page_available=False, failed=True)

        results = []
        provider_counts = Counter()
        for item in items:
            if not _is_usenet(item.get('protocol')):
                continue
            title, guid, provider_id = (item.get(key) for key in ('title', 'guid', 'indexerId'))
            if type(provider_id) is not int or provider_id not in self._search_indexers:
                continue
            provider_counts[provider_id] += 1
            if not isinstance(title, str) or not title.strip() or not isinstance(guid, str) or not guid:
                continue
            link = item.get('downloadUrl')
            provider = _indexer_name(item.get('indexer')) or self._search_indexers[provider_id]
            results.append(self._make_result(
                title.strip(), f'{provider_id}:{guid}', item.get('size'),
                link if isinstance(link, str) else None,
                provider
            ))
        return QueryResult(results, next_page_available=any(
            count >= _PAGE_SIZE for count in provider_counts.values()
        ))
