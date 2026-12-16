"""Manual comic searches against a Newznab feed, including Prowlarr."""
from asyncio import run
from collections import OrderedDict
from datetime import datetime
from hashlib import sha256
from ipaddress import ip_address
from os import getenv
from socket import SOCK_STREAM, getaddrinfo
from threading import Lock
from time import monotonic
from typing import Any, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit
from xml.etree.ElementTree import Element, ParseError, TreeBuilder, XMLParser, fromstring

from aiohttp import ClientError, ClientSession, ClientTimeout
import requests
from urllib3 import HTTPSConnectionPool
from urllib3.exceptions import HTTPError

from backend.base.custom_exceptions import ClientNotWorking, CredentialInvalid
from backend.base.definitions import (BrokenClientReason, Constants, DownloadType,
                                      IndexerClientField as ICF, QueryResult,
                                      SearchQuery, SearchResultData)
from backend.base.file_extraction import extract_filename_data
from backend.implementations.indexer_client_manager import (BaseIndexerClient,
                                                            IndexerClients)

_NS = '{http://www.newznab.com/DTD/2010/feeds/attributes/}'
_PAGE_SIZE = 50
_MAX_FEED_BYTES = 4 * 1024 * 1024
_MAX_NZB_BYTES = 16 * 1024 * 1024
_REDIRECT_CODES = (301, 302, 303, 307, 308)
_RELEASE_TTL = 30 * 60
_MAX_RELEASES = 2048
_releases: OrderedDict[Tuple[int, Optional[int], int, str], Tuple[float, str, str, bool, str]] = OrderedDict()
_release_lock = Lock()


def remember_release(volume_id: int, issue_id: Optional[int], indexer_id: int,
                     release_id: str, title: str, url: str, matched: bool, source_name: str) -> None:
    key = (volume_id, issue_id, indexer_id, release_id)
    with _release_lock:
        _releases[key] = (monotonic() + _RELEASE_TTL, title, url, matched, source_name)
        _releases.move_to_end(key)
        while len(_releases) > _MAX_RELEASES:
            _releases.popitem(last=False)


def find_release(volume_id: int, issue_id: Optional[int], indexer_id: int,
                 release_id: str) -> Optional[Tuple[str, str, bool, str]]:
    with _release_lock:
        entry = _releases.get((volume_id, issue_id, indexer_id, release_id))
        if entry and entry[0] > monotonic():
            return entry[1:]
    return None


def _release_url(feed_url: str, link: str) -> Optional[str]:
    try:
        base = _endpoint(feed_url)
        url = urljoin(base, link)
        feed = urlsplit(base)
        release = urlsplit(url)
        def origin(parts):
            return (parts.scheme, parts.hostname,
                    parts.port or (443 if parts.scheme == 'https' else 80))
        if (link and origin(feed) == origin(release) and
                not (release.username or release.password or release.fragment)):
            return url
    except (ValueError, ClientNotWorking):
        pass
    return None


class _NoDoctype(TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ParseError('DTD not accepted')


def _int(value, default=0):
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _endpoint(url: str) -> str:
    try:
        parts = urlsplit(url)
        if (parts.scheme in ('http', 'https') and parts.hostname and
                not any((parts.username, parts.password, parts.query, parts.fragment))):
            return url if parts.path.endswith('/api') else f'{url}/api'
    except ValueError:
        pass
    raise ClientNotWorking(BrokenClientReason.CONNECTION_ERROR)


def _read_nzb(chunks, deadline: float) -> bytes:
    body = bytearray()
    for chunk in chunks:
        body.extend(chunk)
        if len(body) > _MAX_NZB_BYTES or monotonic() > deadline:
            raise ClientNotWorking(BrokenClientReason.FAILED_PROCESSING_RESPONSE)
    return bytes(body)


def _redirected_nzb(location: str, deadline: float, max_redirects: int) -> bytes:
    configured_hosts = getenv('KAPOWARR_NEWZNAB_REDIRECT_HOSTS', '').strip()
    allowed = {host.strip().lower() for host in configured_hosts.split(',') if host.strip()}
    if not max_redirects and allowed:
        max_redirects = 1
    current_url = ''
    for _ in range(max_redirects):
        if not location or '\\' in location or any(ord(char) <= 32 or ord(char) == 127 for char in location):
            break
        current_url = urljoin(current_url, location)
        target = urlsplit(current_url)
        host = target.hostname
        if (target.scheme != 'https' or not host or (configured_hosts and host not in allowed) or
                target.netloc.lower() not in (host, f'{host}:443') or
                target.fragment or target.path.startswith('//')):
            break

        addresses = [ip_address(entry[4][0]) for entry in getaddrinfo(host, 443, type=SOCK_STREAM)]
        if not addresses or any(not ip.is_global or ip.is_multicast or ip.is_reserved or
                                getattr(ip, 'is_site_local', False) for ip in addresses):
            break
        timeout = deadline - monotonic()
        if timeout <= 0:
            raise ClientNotWorking(BrokenClientReason.CONNECTION_ERROR)

        # Use the checked address and verify TLS for the hostname. Only the redirect's
        # own URL is used; no headers, cookies, or query from the Prowlarr request are copied.
        path = target.path or '/'
        if target.query:
            path += '?' + target.query
        with HTTPSConnectionPool(str(addresses[0]), server_hostname=host, assert_hostname=host,
                                 cert_reqs='CERT_REQUIRED', timeout=timeout) as pool:
            with pool.urlopen('GET', path, headers={'Host': host}, redirect=False,
                              retries=False, preload_content=False) as response:
                if response.status == 200:
                    return _read_nzb(response.stream(65536, decode_content=True), deadline)
                if response.status not in _REDIRECT_CODES:
                    break
                location = response.headers.get('Location', '')
    raise ClientNotWorking(BrokenClientReason.FAILED_PROCESSING_RESPONSE)


async def _fetch(url: str, token: Optional[str], **params: Any) -> Element:
    if not token:
        raise CredentialInvalid()
    endpoint = _endpoint(url)
    try:
        async with ClientSession(timeout=ClientTimeout(total=Constants.REQUEST_TIMEOUT)) as session:
            async with session.get(endpoint, params={**params, 'apikey': token},
                                   allow_redirects=False) as response:
                if response.status == 401:
                    raise CredentialInvalid()
                if response.status == 403:
                    raise ClientNotWorking(BrokenClientReason.ACCESS_DENIED)
                if response.status != 200:
                    raise ClientNotWorking(BrokenClientReason.CONNECTION_ERROR)
                body = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    body.extend(chunk)
                    if len(body) > _MAX_FEED_BYTES:
                        raise ClientNotWorking(BrokenClientReason.FAILED_PROCESSING_RESPONSE)
    except (ClientError, TimeoutError, ValueError):
        raise ClientNotWorking(BrokenClientReason.CONNECTION_ERROR) from None
    try:
        root = fromstring(bytes(body), parser=XMLParser(target=_NoDoctype()))
    except ParseError:
        raise ClientNotWorking(BrokenClientReason.FAILED_PROCESSING_RESPONSE) from None
    if root.tag == 'error':
        if root.get('code') in ('100', '101', '102'):
            raise CredentialInvalid()
        raise ClientNotWorking(BrokenClientReason.FAILED_PROCESSING_RESPONSE)
    channel = root.find('channel')
    if root.tag != 'rss' or channel is None:
        raise ClientNotWorking(BrokenClientReason.NOT_CLIENT_INSTANCE)
    return channel


@IndexerClients.register_client(
    DownloadType.USENET, 'Newznab', (ICF.TITLE, ICF.ENABLED, ICF.URL, ICF.API_TOKEN),
    allow_multiple_instances=True
)
class NewznabIndexer(BaseIndexerClient):
    _public_nzb_redirects = 0

    def fetch_nzb(self, link: str) -> bytes:
        url = _release_url(self._url, link)
        if url is None:
            raise ClientNotWorking(BrokenClientReason.FAILED_PROCESSING_RESPONSE)
        deadline = monotonic() + Constants.REQUEST_TIMEOUT
        try:
            with requests.get(url, timeout=Constants.REQUEST_TIMEOUT,
                              stream=True, allow_redirects=False) as response:
                if response.status_code == 200:
                    body = _read_nzb(response.iter_content(65536), deadline)
                elif response.status_code in _REDIRECT_CODES:
                    body = _redirected_nzb(response.headers.get('Location', ''), deadline,
                                           self._public_nzb_redirects)
                else:
                    raise ClientNotWorking(BrokenClientReason.FAILED_PROCESSING_RESPONSE)
        except (requests.RequestException, HTTPError, OSError, ValueError):
            raise ClientNotWorking(BrokenClientReason.CONNECTION_ERROR) from None
        try:
            if fromstring(body).tag.rsplit('}', 1)[-1] == 'nzb':
                return body
        except ParseError:
            pass
        raise ClientNotWorking(BrokenClientReason.FAILED_PROCESSING_RESPONSE)

    @classmethod
    def test(cls, url: str, **extra_fields: Any) -> None:
        # A real search validates authentication; an RSS feed with no hits is valid.
        run(_fetch(url, extra_fields.get('api_token'), t='search', cat='7030', limit=1))

    async def search(self, query: SearchQuery) -> QueryResult:
        offset = (query['page'] - 1) * _PAGE_SIZE
        try:
            channel = await _fetch(self._url, self._api_token, t='search', cat='7030',
                                   q=query['query'], offset=offset, limit=_PAGE_SIZE,
                                   extended=1)
        except (ClientNotWorking, CredentialInvalid):
            # The exception logs a credential-free reason. Keep other indexers working.
            return QueryResult([], next_page_available=False, failed=True)
        items = channel.findall('item')
        results: List[SearchResultData] = []
        for item in items:
            title = (item.findtext('title') or '').strip()
            enclosure = item.find('enclosure')
            identity = item.findtext('guid') or (enclosure.get('url') if enclosure is not None else None)
            if not title or not identity:
                continue
            sizes = item.findall(f'{_NS}attr')
            size = next((attr.get('value') for attr in sizes if attr.get('name') == 'size'), None)
            if size is None and enclosure is not None:
                size = enclosure.get('length')
            link = (enclosure.get('url') if enclosure is not None else None) or item.findtext('link')
            results.append(self._make_result(title, identity, size, link))
        pagination = channel.find(f'{_NS}response')
        next_page = bool(items and pagination is not None and
                         _int(pagination.get('offset'), offset) == offset and
                         offset + _PAGE_SIZE < _int(pagination.get('total')))
        return QueryResult(results, next_page_available=next_page)

    def _make_result(self, title: str, identity: str, size: Any,
                     link: Optional[str], provider: Optional[str] = None) -> SearchResultData:
        nzb = _release_url(self._url, link) if link else None
        opaque_id = sha256(f'{self.id}:{identity}'.encode()).hexdigest()
        result: SearchResultData = {
            **extract_filename_data(title, assume_volume_number=False, fix_year=True),
            'display_title': title, 'size': _int(size, -1),
            'link': f'newznab:{opaque_id}', 'indexer_id': self.id,
            'indexer_title': provider or self.title, 'search_only': True, 'usenet': True
        }
        if nzb:
            result['_nzb_url'] = nzb
        return result

    async def discover(self, last_check: datetime) -> List[SearchResultData]:
        return []  # Usenet grabs require an explicit search action.

    async def shutdown(self) -> None:
        pass
