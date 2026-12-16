"""Track an acknowledged SABnzbd job; completed imports have their own handler."""
from threading import Event
from typing import Any, Dict, Optional, Tuple, Union

from backend.base.custom_exceptions import ClientNotWorking, CredentialInvalid, IssueNotFound
from backend.base.definitions import (DownloadClientIdentifier, DownloadService,
                                      DownloadState, ExternalDownload,
                                      ExternalDownloadClient, SABImportPathBlocker)
from backend.implementations.download_client_manager import DownloadClients
from backend.implementations.download_clients.base import BaseDirectDownload
from backend.implementations.volumes import Issue


@DownloadClients.register_client(DownloadClientIdentifier.SABNZBD)
class SABnzbdDownload(ExternalDownload, BaseDirectDownload):
    def __init__(self, download_link: str, volume_id: int,
                 covered_issues: Union[float, Tuple[float, float], None],
                 download_service: DownloadService, source_name: str,
                 web_link: Optional[str], web_title: Optional[str], web_sub_title: Optional[str],
                 forced_match: bool = False, *, external_client: ExternalDownloadClient,
                 external_id: str, needs_import: bool = False, import_message: Optional[str] = None,
                 failure_message: Optional[str] = None, target_issue_id: Optional[int] = None):
        self._external_client = external_client
        self._external_id = external_id
        self.force_match = forced_match
        self.import_message = import_message
        self.failure_message = failure_message
        self.warning_message: Optional[str] = None
        self._sleep_event = Event()
        self._id = None
        self._volume_id = volume_id
        self._covered_issues = covered_issues
        self.target_issue_id = target_issue_id
        self._issue_id = target_issue_id
        if target_issue_id is None and not forced_match and isinstance(covered_issues, float):
            try:
                self._issue_id = Issue.from_volume_and_calc_number(volume_id, covered_issues).id
            except IssueNotFound:
                pass  # Keep tracking even if the library issue disappeared.
        self._download_link = self._pure_link = download_link
        self._download_service = download_service
        self._source_name = source_name
        self._web_link = web_link
        self._web_title = web_title
        self._web_sub_title = web_sub_title
        self._title = web_title or 'SABnzbd download'
        self._filename_body = ''
        self._files = []  # SAB owns these files; don't hand paths to local cleanup.
        self._download_folder = ''
        self._download_thread = None
        self._state = DownloadState.NEEDS_IMPORT_STATE if needs_import else DownloadState.QUEUED_STATE
        if failure_message:
            self._state = DownloadState.FAILED_STATE
        self._size = -1
        self._progress = 100.0 if needs_import else 0.0
        self._speed = 0.0

    @property
    def external_client(self) -> ExternalDownloadClient:
        return self._external_client

    @external_client.setter
    def external_client(self, value: ExternalDownloadClient) -> None:
        self._external_client = value

    @property
    def external_id(self) -> str:
        return self._external_id

    @property
    def sleep_event(self) -> Event:
        return self._sleep_event

    def run(self) -> None:
        # This instance only tracks a job. Restoration must never submit it again.
        pass

    def update_status(self) -> None:
        self.refresh_status()

    def refresh_status(self) -> Optional[Dict[str, Any]]:
        """Update queue state and return the same SAB response to the importer."""
        missing_state = DownloadState.SABNZBD_NOT_FOUND_STATE
        try:
            status = self.external_client.get_download(self.external_id)
        except (ClientNotWorking, CredentialInvalid):
            status = None
            missing_state = DownloadState.UNAVAILABLE_STATE
        if self.sleep_event.is_set():
            return None
        if not status:
            self._state = missing_state
            self._speed = 0.0
            self.warning_message = None
            return None
        self.warning_message = status.get('warning_message')
        self._state = status['state']
        self._size = status['size']
        self._progress = status['progress']
        self._speed = status['speed']
        self.failure_message = status.get('failure_message')
        return status

    def remove_from_client(self, delete_files: bool) -> None:
        # Removal in this slice means stopping tracking, not touching SAB.
        pass

    def stop(self, state: DownloadState = DownloadState.CANCELED_STATE) -> None:
        self._sleep_event.set()
        self._state = state

    def as_dict(self):
        return {**super().as_dict(), 'client': self.external_client.id,
                'import_message': self.import_message, 'failure_message': self.failure_message,
                'mapping_blocked': SABImportPathBlocker.matches(self.import_message),
                'warning_message': self.warning_message}

    def __repr__(self) -> str:
        return f'<SABnzbdDownload(id={self.id}, status={self.state.value})>'
