# -*- coding: utf-8 -*-

from base64 import b64decode
from re import IGNORECASE, compile
from typing import Union
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag
from requests import RequestException, Response

from backend.base.custom_exceptions import DownloadLinkBroken
from backend.base.definitions import DownloadClientIdentifier, DownloadState
from backend.base.helpers import first_of_range
from backend.implementations.download_client_manager import DownloadClients
from backend.implementations.download_clients.base import BaseDirectDownload

# autopep8: off
extract_mediafire_regex = compile(r'window.location.href\s?=\s?\'https://download\d+\.mediafire.com/.*?(?=\')', IGNORECASE)
mediafire_host = compile(r'https://(?:(?:www\.)?mediafire\.com|download\d+\.mediafire\.com)/[^\s\\]*', IGNORECASE)
mediafire_payload = compile(r'https://download\d+\.mediafire\.com/[^\s\\]*', IGNORECASE)
MEDIAFIRE_FOLDER_LINK = "https://www.mediafire.com/api/1.5/file/zip.php"
# autopep8: on


@DownloadClients.register_client(DownloadClientIdentifier.MEDIAFIRE)
class MediaFireDownload(BaseDirectDownload):
    def _get_mediafire(self, url, *, payload=False, headers=None):
        allowed = mediafire_payload if payload else mediafire_host
        for _ in range(5):
            if not allowed.fullmatch(url):
                break
            response = self._ssn.get(url, headers=headers, stream=True, timeout=(5, 12), allow_redirects=False)
            if response.is_redirect:
                with response:
                    url = urljoin(url, response.headers['Location'])
                continue
            if not response.ok:
                response.close()
                break
            return response
        raise DownloadLinkBroken(self.download_link)

    def _convert_to_pure_link(self) -> str:
        with self._get_mediafire(self.download_link) as r:
            body = r.text
        result = extract_mediafire_regex.search(body)
        if result:
            return result.group(0).split("'")[-1]

        soup = BeautifulSoup(body, 'html.parser')
        button = soup.find('a', {'id': 'downloadButton'})
        if not isinstance(button, Tag):
            raise DownloadLinkBroken(self.download_link)

        href = first_of_range(button.get('href') or '')
        if isinstance(href, str) and mediafire_payload.fullmatch(href):
            return href

        data_scrambled_url = button.get('data-scrambled-url')
        if data_scrambled_url:
            try:
                decoded = b64decode(first_of_range(data_scrambled_url), validate=True).decode('utf-8')
            except (ValueError, TypeError):
                pass
            else:
                if mediafire_payload.fullmatch(decoded):
                    return decoded

        raise DownloadLinkBroken(self.download_link)

    def _fetch_pure_link(self, start_byte=None):
        headers = {'Range': f'bytes={start_byte}-'} if start_byte and self._supports_range_header else {}
        response = self._get_mediafire(self.pure_link, payload=True, headers=headers)
        if ((headers and response.status_code != 206)
                or 'text/html' in response.headers.get('Content-Type', '').lower()):
            response.close()
            raise DownloadLinkBroken(self.download_link)
        return response

    def run(self):
        try:
            super().run()
        except (RequestException, DownloadLinkBroken):
            if self.state not in (DownloadState.CANCELED_STATE, DownloadState.SHUTDOWN_STATE):
                self._state = DownloadState.FAILED_STATE


@DownloadClients.register_client(DownloadClientIdentifier.MEDIAFIRE_FOLDER)
class MediaFireFolderDownload(BaseDirectDownload):
    def _convert_to_pure_link(self) -> str:
        return self.download_link.split("/folder/")[1].split("/")[0]

    def _fetch_pure_link(self, start_byte: Union[int, None] = None) -> Response:
        headers = {}
        if start_byte is not None and self._supports_range_header:
            headers["Range"] = f"bytes={start_byte}-"

        return self._ssn.post(
            MEDIAFIRE_FOLDER_LINK,
            files={
                "keys": (None, self.pure_link),
                "meta_only": (None, "no"),
                "allow_large_download": (None, "yes"),
                "response_format": (None, "json")
            },
            headers=headers,
            stream=True
        )
