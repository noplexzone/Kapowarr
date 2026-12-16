"""SABnzbd transport. SAB owns download placement and post-processing."""

from math import isfinite
from pathlib import PurePosixPath
from re import fullmatch
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

import requests

from backend.base.custom_exceptions import ClientNotWorking, CredentialInvalid
from backend.base.definitions import (BrokenClientReason, Constants,
                                      DownloadState, DownloadType,
                                      ExternalClientField as ECF)
from backend.implementations.external_client_manager import (BaseExternalClient,
                                                            ExternalClients)


def _job_id(value: Any) -> str:
    # Never allow SAB's bulk selectors (such as 'all') into a mutation.
    legacy = r'SABnzbd_nzo_[A-Za-z0-9_-]+'
    uuid = r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}'
    if not isinstance(value, str) or not fullmatch(f'{legacy}|{uuid}', value):
        raise ClientNotWorking(BrokenClientReason.FAILED_PROCESSING_RESPONSE)
    return value


def _number(value: Any, default: float = 0.0) -> float:
    try:
        parsed = float(value)
    except (ValueError, TypeError):
        return default
    return parsed if isfinite(parsed) and parsed >= 0 else default


def _failure_message(value: Any) -> str:
    # Do not retain raw client messages: failures can contain URLs or paths.
    reason = value.strip().lower() if isinstance(value, str) else ''
    if reason.startswith('unpacking failed'):
        return 'SABnzbd could not unpack the download. Check SABnzbd History for details.'
    if reason.startswith(('repair failed', 'verification failed')):
        return 'SABnzbd could not verify or repair the download. Check SABnzbd History for details.'
    return 'SABnzbd reported a failed download. Check SABnzbd History for details.'


def _request(base_url: str, token: Optional[str], mode: str, *, write: bool = False,
             upload: Optional[bytes] = None,
             timeout: int = Constants.REQUEST_TIMEOUT,
             **params: Any) -> Dict[str, Any]:
    if not token:
        raise CredentialInvalid()
    try:
        url = urlsplit(base_url)
        valid = (url.scheme in ('http', 'https') and url.hostname and
                 not (url.username or url.password or url.query or url.fragment))
    except ValueError:
        valid = False
    if not valid:
        raise ClientNotWorking(BrokenClientReason.CONNECTION_ERROR)

    # Use requests directly: no automatic retries on submission, no redirects
    # with a key attached, and no application logging of the request URL.
    try:
        fields = {'mode': mode, 'apikey': token, 'output': 'json', **params}
        with requests.request(
            'POST' if write else 'GET', f'{base_url.rstrip("/")}/api',
            params=fields if upload is None else None,
            data=fields if upload is not None else None,
            files={'nzbfile': ('release.nzb', upload, 'application/x-nzb')}
            if upload is not None else None,
            timeout=timeout, allow_redirects=False
        ) as response:
            if response.status_code == 401:
                raise CredentialInvalid()
            if response.status_code == 403:
                raise ClientNotWorking(BrokenClientReason.ACCESS_DENIED)
            if response.status_code != 200:
                raise ClientNotWorking(BrokenClientReason.CONNECTION_ERROR)
            data = response.json()
    except requests.exceptions.JSONDecodeError:
        raise ClientNotWorking(BrokenClientReason.NOT_CLIENT_INSTANCE) from None
    except requests.exceptions.RequestException:
        raise ClientNotWorking(BrokenClientReason.CONNECTION_ERROR) from None

    if not isinstance(data, dict):
        raise ClientNotWorking(BrokenClientReason.NOT_CLIENT_INSTANCE)
    if data.get('error') or data.get('status') is False:
        error = str(data.get('error', '')).lower()
        if 'api key' in error or 'apikey' in error:
            raise CredentialInvalid()
        raise ClientNotWorking(BrokenClientReason.FAILED_PROCESSING_RESPONSE)
    return data


def _section(data: Dict[str, Any], mode: str) -> Dict[str, Any]:
    section = data.get(mode)
    if not isinstance(section, dict) or not isinstance(section.get('slots'), list):
        raise ClientNotWorking(BrokenClientReason.FAILED_PROCESSING_RESPONSE)
    return section


@ExternalClients.register_client(
    DownloadType.USENET, 'SABnzbd',
    (ECF.TITLE, ECF.ENABLED, ECF.BASE_URL, ECF.API_TOKEN, ECF.CATEGORY)
)
class SABnzbd(BaseExternalClient):
    @staticmethod
    def completed_folder(base_url: str, api_token: Optional[str],
                         category: Optional[str]) -> PurePosixPath:
        """Resolve the configured output root, not any individual job's path."""
        def config(section: str, **params: str) -> Any:
            data = _request(base_url, api_token, 'get_config', timeout=5,
                            section=section, **params).get('config')
            return data.get(section) if isinstance(data, dict) else None

        categories = config('categories')
        if not isinstance(categories, list):
            raise ClientNotWorking(BrokenClientReason.FAILED_PROCESSING_RESPONSE)
        directories = {item['name']: item.get('dir') for item in categories
                       if isinstance(item, dict) and isinstance(item.get('name'), str)}
        name = category or '*'
        directory = directories.get(name)
        if directory == '' and name != '*':
            directory = directories.get('*')
        if not isinstance(directory, str):
            raise ClientNotWorking(BrokenClientReason.FAILED_PROCESSING_RESPONSE)

        def posix_path(value: Any) -> PurePosixPath:
            if not isinstance(value, str) or any(c in value for c in ('\\', '\x00', ':')):
                raise ClientNotWorking(BrokenClientReason.FAILED_PROCESSING_RESPONSE)
            path = PurePosixPath(value)
            if path.anchor == '//' or '..' in path.parts:
                raise ClientNotWorking(BrokenClientReason.FAILED_PROCESSING_RESPONSE)
            return path

        category_path = posix_path(directory.removesuffix('*'))
        if category_path.is_absolute():
            return category_path

        misc = config('misc', keyword='complete_dir')
        base = posix_path(misc.get('complete_dir') if isinstance(misc, dict) else None)
        if not base.is_absolute():
            status = _request(base_url, api_token, 'fullstatus', timeout=5,
                              skip_dashboard=1).get('status')
            base = posix_path(status.get('completedir') if isinstance(status, dict) else None)
        if not base.is_absolute():
            raise ClientNotWorking(BrokenClientReason.FAILED_PROCESSING_RESPONSE)
        return base / category_path

    @classmethod
    def test(cls, base_url: str, username: Optional[str] = None,
             password: Optional[str] = None, api_token: Optional[str] = None,
             *, category: Optional[str] = None) -> None:
        # A protected operation also detects a restricted or incorrect API key.
        _section(_request(base_url, api_token, 'queue', limit=1), 'queue')
        if category:
            response = _request(base_url, api_token, 'get_config', section='categories')
            config = response.get('config')
            categories = config.get('categories') if isinstance(config, dict) else None
            if not isinstance(categories, list):
                raise ClientNotWorking(BrokenClientReason.FAILED_PROCESSING_RESPONSE)
            if category == '*' or not any(
                isinstance(item, dict) and item.get('name') == category for item in categories
            ):
                raise ClientNotWorking(BrokenClientReason.CATEGORY_NOT_FOUND)

    def add_download(self, download_link: str, target_folder: str,
                     download_name: Optional[str]) -> str:
        # SAB determines the completed path; target_folder is not a SAB option.
        params: Dict[str, Any] = {'name': download_link}
        if self._category:
            params['cat'] = self._category
        if download_name:
            params['nzbname'] = download_name
        data = _request(self.base_url, self.api_token, 'addurl', write=True, **params)
        return self._submitted_job(data)

    def add_nzb(self, nzb: bytes, title: str) -> str:
        category = {'cat': self._category} if self._category else {}
        data = _request(self.base_url, self.api_token, 'addfile', write=True,
                        upload=nzb, nzbname=title, **category)
        return self._submitted_job(data)

    @staticmethod
    def _submitted_job(data: Dict[str, Any]) -> str:
        ids = data.get('nzo_ids')
        if data.get('status') is not True or not isinstance(ids, list) or len(ids) != 1:
            raise ClientNotWorking(BrokenClientReason.FAILED_PROCESSING_RESPONSE)
        return _job_id(ids[0])

    def _find(self, mode: str, download_id: str):
        section = _section(_request(self.base_url, self.api_token, mode,
                                    nzo_ids=_job_id(download_id)), mode)
        for slot in section['slots']:
            if (isinstance(slot, dict) and slot.get('nzo_id') == download_id
                    and str(slot.get('status', '')).lower() != 'deleted'):
                return slot, section
        return None, section

    def get_download(self, download_id: str) -> Optional[Dict[str, Any]]:
        slot, queue = self._find('queue', download_id)
        if slot is not None:
            status = str(slot.get('status', '')).lower()
            if queue.get('paused') is True or status == 'paused':
                state = DownloadState.PAUSED_STATE
            elif status in ('downloading', 'fetching'):
                state = DownloadState.DOWNLOADING_STATE
            else:
                state = DownloadState.QUEUED_STATE
            return {
                'state': state,
                'progress': min(100.0, _number(slot.get('percentage'))),
                'size': int(_number(slot.get('mb'), -1 / 1048576) * 1048576),
                'speed': int(_number(queue.get('kbpersec')) * 1024)
                if state == DownloadState.DOWNLOADING_STATE else 0,
                'completed_path': None
            }

        slot, _ = self._find('history', download_id)
        if slot is None:
            return None
        status = str(slot.get('status', '')).lower()
        complete = status == 'completed'
        failure = slot.get('fail_message')
        # Match Sonarr's specific SAB warning, not all unpack failures.
        warning = (status == 'failed' and isinstance(failure, str)
                   and failure.strip().lower() == 'unpacking failed, write error or disk is full?')
        state = DownloadState.DOWNLOADING_STATE  # SAB may still be post-processing.
        if complete:
            state = DownloadState.IMPORTING_STATE
        elif warning:
            state = DownloadState.WARNING_STATE
        elif status == 'failed':
            state = DownloadState.FAILED_STATE
        return {
            'state': state,
            'progress': 100.0 if complete else 0.0,
            'size': int(_number(slot.get('bytes'), -1)),
            'speed': 0,
            # A remote path is not evidence of a successful local import.
            'completed_path': slot.get('storage') if complete else None,
            'failure_message': _failure_message(failure) if state == DownloadState.FAILED_STATE else None,
            'warning_message': ('SABnzbd could not unpack the download. Check free space and write permissions, '
                                'then retry the same job in SABnzbd.') if warning else None
        }

    def archive_completed_history(self, download_id: str) -> None:
        """Remove from active history, without asking SAB to delete files or queue items."""
        result = _request(self.base_url, self.api_token, 'history', write=True,
                          name='delete', value=_job_id(download_id), del_files=0, archive=1)
        if result.get('status') is not True:
            raise ClientNotWorking(BrokenClientReason.FAILED_PROCESSING_RESPONSE)

    def delete_download(self, download_id: str, delete_files: bool) -> None:
        for mode in ('queue', 'history'):
            slot, _ = self._find(mode, download_id)
            if slot is not None:
                result = _request(self.base_url, self.api_token, mode, write=True,
                                  name='delete', value=download_id, del_files=int(delete_files))
                if result.get('status') is not True:
                    raise ClientNotWorking(BrokenClientReason.FAILED_PROCESSING_RESPONSE)
                return

    def on_shutdown(self) -> None:
        pass
