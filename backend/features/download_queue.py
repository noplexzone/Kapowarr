# -*- coding: utf-8 -*-

from __future__ import annotations

from datetime import date
from os import listdir
from os.path import basename, join
from sqlite3 import OperationalError, SQLITE_BUSY, SQLITE_LOCKED
from threading import Lock
from time import sleep
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterable, List, Tuple, Union

from typing_extensions import assert_never

from backend.base.custom_exceptions import (ClientNotWorking,
                                            DownloadLinkBroken,
                                            DownloadQueueEntryNotFound,
                                            DownloadQueueEntryUnmovable,
                                            DownloadServiceRateLimitReached,
                                            EnqueuingDownloadFailure,
                                            InvalidKeyValue, IssueNotFound)
from backend.base.definitions import (BlocklistReason, BrokenClientReason, Constants, Download,
                                      DownloadClientIdentifier,
                                      DownloadService, DownloadState, DownloadType,
                                      EnqueuingDownloadFailureReason,
                                      ExternalDownload, SeedingHandling)
from backend.base.files import create_folder, delete_file_folder
from backend.base.helpers import CommaList, Singleton
from backend.base.logging import LOGGER
from backend.features.bundle_import import auto_import_bundle, recover_bundle_imports
from backend.features.completed_usenet import (CompletedImportBlocked, CompletedImportBusy, CompletedImportCorrupt,
                                              archive_sab_history, completed_sab_cover, import_completed_sab,
                                              review_completed_sab, stage_completed_sab)
from backend.features.post_processing import (PostProcessingContext, PostProcessor,
                                              PostProcessorTorrentsComplete,
                                              PostProcessorTorrentsCopy)
from backend.features.queue_recovery import require_running_queue
from backend.implementations.blocklist import add_to_blocklist, blocklist_contains
from backend.implementations.download_client_manager import DownloadClients
from backend.implementations.download_clients.SABnzbd import SABnzbdDownload
from backend.implementations.download_prepper_manager import DownloadPreppers
from backend.implementations.external_client_manager import ExternalClients
from backend.implementations.external_clients.usenet.SABnzbd import SABnzbd
from backend.implementations.indexer_client_manager import IndexerClients
from backend.implementations.indexer_clients.usenet.Newznab import NewznabIndexer, find_release
from backend.implementations.volumes import Issue
from backend.internals.db import commit, get_db, iter_commit
from backend.internals.server import (AddedToQueueEvent, DownloadedStatusEvent, QueueStatusEvent,
                                      RemovedFromQueueEvent, Server, WebSocket)
from backend.internals.settings import Settings

if TYPE_CHECKING:
    from threading import Thread


class DownloadHandler(metaclass=Singleton):
    queue: List[Download] = []
    _usenet_grab_lock = Lock()
    _usenet_import_lock = Lock()

    def __init__(self) -> None:
        """Setup the download handler"""
        self.settings = Settings()
        create_folder(self.settings.sv.download_folder)
        return

    # region Adding
    def __prepare_downloads_for_queue(
        self,
        downloads: List[Download],
        forced_match: bool
    ) -> List[Download]:
        """Get download instances ready to be put in the queue.
        Registers them in the db if not already. Creates the download thread.
        For torrents, it chooses the client and runs the download (status) thread.

        Args:
            downloads (List[Download]): The downloads to get ready.

            forced_match (bool): The download was forced.

        Returns:
            List[Download]: The downloads, now prepared.
        """
        cursor = get_db()
        for download in downloads:
            if download.id is None:
                if isinstance(download, ExternalDownload):
                    external_client_id = download.external_client.id
                else:
                    external_client_id = None

                if isinstance(download.covered_issues, tuple):
                    covered_issues = CommaList(
                        map(str, download.covered_issues)
                    ).__str__()

                elif isinstance(download.covered_issues, float):
                    covered_issues = str(download.covered_issues)

                else:
                    covered_issues = None

                download.id = cursor.execute(
                    """
                    INSERT INTO download_queue(
                        volume_id, client_type, external_client_id, external_job_id, sab_target_issue_id,
                        download_link, covered_issues, force_original_name,
                        source_type, source_name,
                        web_link, web_title, web_sub_title
                    )
                    VALUES (
                        :volume_id, :client_type, :external_client_id, :external_job_id, :sab_target_issue_id,
                        :download_link, :covered_issues, :force_original_name,
                        :source_type, :source_name,
                        :web_link, :web_title, :web_sub_title
                    );
                    """,
                    {
                        'volume_id': download.volume_id,
                        'client_type': download.identifier.value,
                        'external_client_id': external_client_id,
                        'external_job_id': download.external_id if isinstance(download, SABnzbdDownload) else None,
                        'sab_target_issue_id': download.target_issue_id if isinstance(download, SABnzbdDownload) else None,
                        'download_link': download.download_link,
                        'covered_issues': covered_issues,
                        'force_original_name': forced_match,
                        'source_type': download.download_service.value,
                        'source_name': download.source_name,
                        'web_link': download.web_link,
                        'web_title': download.web_title,
                        'web_sub_title': download.web_sub_title
                    }
                ).lastrowid

            if isinstance(download, SABnzbdDownload):
                self.__track_sab_job(download)
                continue
            if not isinstance(download, ExternalDownload):
                download.download_thread = Server().get_db_thread(
                    target=self.__run_download,
                    args=(download,),
                    name=f'DownloadThread-{download.id}'
                )

            else:
                thread = Server().get_db_thread(
                    target=self.__run_external_download,
                    args=(download,),
                    name=f'ExternalDownloadThread-{download.id}'
                )
                download.download_thread = thread
                thread.start()

            WebSocket().emit(AddedToQueueEvent(download))
        return downloads

    def __track_sab_job(self, download: SABnzbdDownload) -> None:
        commit()
        self.queue.append(download)
        WebSocket().emit(AddedToQueueEvent(download))
        if download.state != DownloadState.NEEDS_IMPORT_STATE:
            thread = Server().get_db_thread(
                target=self.__poll_sab_job, args=(download,),
                name=f'SABnzbdTracking-{download.id}'
            )
            download.download_thread = thread
            thread.start()

    def __poll_sab_job(self, download: SABnzbdDownload) -> None:
        while not download.sleep_event.is_set():
            if download.state != DownloadState.FAILED_STATE:
                download.update_status()
            if download.sleep_event.is_set():
                return
            if download.state == DownloadState.IMPORTING_STATE:
                with self._usenet_import_lock:
                    if download.sleep_event.is_set():
                        return
                    WebSocket().emit(QueueStatusEvent(download))
                    # Confirm completion inside the lock. A changed status is
                    # handled by the poller, not persisted as an import blocker.
                    status = download.refresh_status()
                    if download.sleep_event.is_set():
                        return
                    if status is not None and download.state == DownloadState.IMPORTING_STATE:
                        try:
                            self.__import_sab_locked(download, confirmed_status=status)
                        except CompletedImportBusy:
                            LOGGER.info('Database busy during SABnzbd import %s; retrying on next poll', download.id)
                        except CompletedImportBlocked as exc:
                            LOGGER.info(f'SABnzbd queue entry {download.id} needs import: {exc.message}')
                            return
                        else:
                            return
            if download.state == DownloadState.FAILED_STATE:
                try:
                    with self._usenet_import_lock:
                        if download.sleep_event.is_set():
                            return
                        rejected = self.__reject_failed_sab(download)
                except OperationalError as exc:
                    if (getattr(exc, 'sqlite_errorcode', 0) & 0xff) not in (SQLITE_BUSY, SQLITE_LOCKED):
                        raise
                    LOGGER.info('Database busy recording SABnzbd failure %s; retrying', download.id)
                    download.sleep_event.wait(Constants.EXTERNAL_CLIENT_UPDATE_INTERVAL)
                    continue
                if rejected:
                    archive_sab_history(download)
                    self._search_replacement(download)
                return
            WebSocket().emit(QueueStatusEvent(download, warning_message=download.warning_message))
            download.sleep_event.wait(Constants.EXTERNAL_CLIENT_UPDATE_INTERVAL)

    def __reject_failed_sab(self, download: SABnzbdDownload) -> bool:
        message = download.failure_message or 'SABnzbd reported a failed download. Check SABnzbd History for details.'
        # Commit the block before the release can be grabbed again or history archived.
        with self._usenet_grab_lock, get_db() as cursor:
            removed = cursor.execute('''DELETE FROM download_queue WHERE id=? AND client_type='sabnzbd'
                AND external_client_id=? AND external_job_id=? AND download_link=?
                RETURNING failure_message;''',
                (download.id, download.external_client.id, download.external_id, download.download_link)).fetchone()
            if removed is None:
                return False
            add_to_blocklist(
                web_link=None, web_title=download.title, web_sub_title=None,
                download_link=download.download_link, download_service=DownloadService.USENET,
                volume_id=download.volume_id, issue_id=download.issue_id, reason=BlocklistReason.DOWNLOAD_FAILED
            )
            if removed[0] is None:  # Older versions already recorded history for held failures.
                PostProcessingContext(download).add_to_history(failure_message=message)
        self.queue.remove(download)
        WebSocket().emit(RemovedFromQueueEvent(download))
        return True

    def __grab_usenet(self, indexer: NewznabIndexer, link: str, volume_id: int,
                     issue_id: Union[int, None], force_match: bool,
                     target_issue_id: Union[int, None], allow_unmatched: bool) -> List[Dict[str, Any]]:
        with self._usenet_grab_lock:
            if blocklist_contains(link):
                raise EnqueuingDownloadFailure(EnqueuingDownloadFailureReason.RELEASE_BLOCKLISTED)
            release = find_release(volume_id, issue_id, indexer.id, link)
            if not release or not indexer.get_indexer_data()['enabled']:
                raise EnqueuingDownloadFailure(EnqueuingDownloadFailureReason.LINK_BROKEN)
            title, url, matched, source_name = release
            if not matched and not (force_match or allow_unmatched):
                raise EnqueuingDownloadFailure(EnqueuingDownloadFailureReason.NO_MATCHES)
            target = issue_id if issue_id is not None else target_issue_id
            if force_match and target is None:
                raise InvalidKeyValue('target_issue_id', target)
            covered = None
            if target is not None:
                issue = Issue(target, check_existence=True).get_data()
                if issue.volume_id != volume_id:
                    raise InvalidKeyValue('target_issue_id', target)
                covered = issue.calculated_issue_number
                if force_match and get_db().execute(
                        'SELECT 1 FROM issues_files WHERE issue_id=? LIMIT 1', (target,)).fetchone():
                    raise InvalidKeyValue('target_issue_id', target)
            existing = get_db().execute('SELECT id FROM download_queue WHERE client_type=? AND download_link=?;',
                                        (DownloadClientIdentifier.SABNZBD.value, link)).fetchone()
            if existing:
                return []
            client = ExternalClients.get_least_used_client(DownloadType.USENET)
            if not isinstance(client, SABnzbd):
                raise ClientNotWorking(BrokenClientReason.NOT_CLIENT_INSTANCE)
            nzb = indexer.fetch_nzb(url)
            job_id = client.add_nzb(nzb, title)
            download = SABnzbdDownload(link, volume_id, covered, DownloadService.USENET,
                                      source_name, None, title, None,
                                      forced_match=force_match, target_issue_id=target,
                                      external_client=client, external_id=job_id)
            self.__prepare_downloads_for_queue([download], forced_match=force_match)
            return [download.as_dict()]

    def add(
        self,
        link: str,
        indexer_id: int,
        volume_id: int,
        issue_id: Union[int, None] = None,
        force_match: bool = False,
        *, target_issue_id: Union[int, None] = None, allow_unmatched: bool = False, members_only: bool = False
    ) -> List[Dict[str, Any]]:
        """Add a download to the queue.

        Args:
            link (str): A link to download from.

            indexer_id (int): The ID of the indexer that the link came from.

            volume_id (int): The ID of the volume for which the download is
                intended.

            issue_id (Union[int, None], optional): The ID of the issue for which
                the download is intended.
                Defaults to None.

            force_match (bool, optional): On sources where downloads are
                filtered, allow an operator to override matching.
                Defaults to False.

            target_issue_id (int, optional): Explicit destination for a forced
                Usenet grab from a volume search.

            allow_unmatched (bool, optional): Allow a manually confirmed grab
                without overriding the importer's filename checks.

        Raises:
            EnqueuingDownloadFailure: Failed to add download to queue.

        Returns:
            List[Dict[str, Any]]: Queue entries that were added from the link.
        """
        require_running_queue()
        indexer = IndexerClients.get_client(indexer_id)
        if target_issue_id is not None and (not force_match or issue_id is not None
                                            or indexer.download_type != DownloadType.USENET):
            raise InvalidKeyValue('target_issue_id', target_issue_id)
        if indexer.download_type == DownloadType.USENET:
            if not isinstance(indexer, NewznabIndexer):
                raise InvalidKeyValue('indexer_id', indexer_id)
            return self.__grab_usenet(indexer, link, volume_id, issue_id, force_match, target_issue_id, allow_unmatched)

        LOGGER.info(
            'Adding download for ' +
            f'volume {volume_id}{f" issue {issue_id}" if issue_id else ""}: ' +
            f'{link}'
        )

        if self.link_in_queue(link):
            LOGGER.info('Download already in queue')
            return []

        PrepperClass = DownloadPreppers.get_prepper(
            indexer.download_type, indexer.client_type
        )
        prepper = PrepperClass(
            link, indexer_id,
            volume_id, issue_id,
            force_match
        )

        if members_only:
            prepper.members_only = True

        try:
            downloads = prepper.get_downloads()

        except EnqueuingDownloadFailure as e:
            if e.reason == EnqueuingDownloadFailureReason.WEBPAGE_BROKEN:
                add_to_blocklist(
                    web_link=link,
                    web_title=prepper.web_title,
                    web_sub_title=None,
                    download_link=None,
                    download_service=None,
                    volume_id=volume_id,
                    issue_id=issue_id,
                    reason=BlocklistReason.LINK_BROKEN
                )

            elif e.reason == EnqueuingDownloadFailureReason.NO_WORKING_LINKS:
                add_to_blocklist(
                    web_link=link,
                    web_title=prepper.web_title,
                    web_sub_title=None,
                    download_link=None,
                    download_service=None,
                    volume_id=volume_id,
                    issue_id=issue_id,
                    reason=BlocklistReason.NO_WORKING_LINKS
                )

            raise e

        result = self.__prepare_downloads_for_queue(
            downloads,
            forced_match=force_match
        )
        self.queue += result

        self._process_queue()
        return [r.as_dict() for r in result]

    def add_multiple(
        self,
        add_args: Iterable[Tuple[str, int, int, Union[int, None], bool]],
        *, on_skip: Union[Callable[[], None], None] = None
    ) -> int:
        """Attempt each selected release and return the number that failed."""
        failures = 0
        for selection, entry in enumerate(add_args, 1):
            try:
                added = self.add(*entry[:5], members_only=True) if len(entry) == 6 else self.add(*entry)
                if not added and on_skip:
                    on_skip()
            except (ClientNotWorking, EnqueuingDownloadFailure) as error:
                _, indexer_id, volume_id, issue_id, _ = entry[:5]
                failures += 1
                LOGGER.warning(
                    'Could not queue selection %d (volume %d, issue %s, indexer %d): %s',
                    selection, volume_id, issue_id, indexer_id, error.reason.value
                )

            # Direct grabs and expected failures can write queue/blocklist rows.
            # Release SQLite before sleeping or contacting the next provider.
            commit()
            sleep(1.0)
        return failures

    def __load_downloads(self) -> None:
        """
        Load downloads from the database and add them to the queue
        for re-downloading
        """
        cursor = get_db()
        downloads = cursor.execute("""
            SELECT
                id, volume_id, client_type, external_client_id, external_job_id, needs_import, import_message,
                failure_message, sab_target_issue_id,
                download_link, covered_issues,
                force_original_name,
                source_type, source_name,
                web_link, web_title, web_sub_title
            FROM download_queue;
        """).fetchall()

        recover_bundle_imports()
        auto_import_bundle([row[0] for row in cursor.execute("SELECT id FROM bundle_imports WHERE reason=''")])
        if downloads:
            LOGGER.info('Loading downloads')

        for download in iter_commit(downloads):
            LOGGER.debug(f'Download from database: {dict(download)}')
            if download['covered_issues'] is None:
                covered_issues = None

            elif ',' in download['covered_issues']:
                covered_issues = (
                    float(download['covered_issues'].split(',')[0]),
                    float(download['covered_issues'].split(',')[1])
                )

            else:
                covered_issues = float(download['covered_issues'])

            DownloadClient = DownloadClients.get_client(
                DownloadClientIdentifier(download['client_type'])
            )
            kwargs: Dict[str, Any] = {}
            if DownloadClient is SABnzbdDownload:
                kwargs = {
                    'external_client': ExternalClients.get_client(download['external_client_id']),
                    'external_id': download['external_job_id'],
                    'target_issue_id': download['sab_target_issue_id'],
                    'needs_import': bool(download['needs_import']),
                    'import_message': download['import_message'],
                    'failure_message': download['failure_message']
                }
            elif issubclass(
                DownloadClient,
                ExternalDownload
            ):
                kwargs = {
                    'external_client': ExternalClients.get_client(
                        download['external_client_id']
                    )
                }

            try:
                dl_instance = DownloadClient(
                    download_link=download['download_link'],
                    volume_id=download['volume_id'],
                    covered_issues=covered_issues,
                    download_service=DownloadService(download['source_type']),
                    source_name=download['source_name'],
                    web_link=download['web_link'],
                    web_title=download['web_title'],
                    web_sub_title=download['web_sub_title'],
                    forced_match=download['force_original_name'],
                    **kwargs
                )
                dl_instance.id = download['id']

            except DownloadLinkBroken:
                # Link is broken

                issue_id = None
                if isinstance(covered_issues, float):
                    issue_id = Issue.from_volume_and_calc_number(
                        download['volume_id'],
                        covered_issues
                    ).id

                add_to_blocklist(
                    web_link=download['web_link'],
                    web_title=download['web_title'],
                    web_sub_title=download['web_sub_title'],
                    download_link=download['download_link'],
                    download_service=DownloadService(download['source_type']),
                    volume_id=download['volume_id'],
                    issue_id=issue_id,
                    reason=BlocklistReason.LINK_BROKEN
                )
                cursor.execute(
                    "DELETE FROM download_queue WHERE id = ?;",
                    (download['id'],)
                )
                continue

            except (
                DownloadServiceRateLimitReached, IssueNotFound, ClientNotWorking
            ):
                cursor.execute(
                    "DELETE FROM download_queue WHERE id = ?;",
                    (download['id'],)
                )
                continue

            prepared = self.__prepare_downloads_for_queue(
                [dl_instance], forced_match=download['force_original_name']
            )
            if not isinstance(dl_instance, SABnzbdDownload):
                self.queue += prepared

        self._process_queue()
        return

    def load_downloads(self) -> Thread:
        """Load downloads from the database and add them to the queue
        for re-downloading. This is done in a separate thread.

        Returns:
            Thread: The thread that is loading the downloads.
        """
        require_running_queue()
        result = Server().get_db_thread(
            target=self.__load_downloads,
            name="DownloadImportThread"
        )
        result.start()
        return result

    # region Running Download
    def __run_download(self, download: Download) -> None:
        """Start a download. Intended to be run in a thread.

        Args:
            download (Download): The download to run.
                One of the entries in self.queue.
        """
        LOGGER.info(f'Starting download: {download.id}')

        ws = WebSocket()
        status_event = QueueStatusEvent(download)
        try:
            download.run()

        except DownloadServiceRateLimitReached as e:
            download.stop(DownloadState.FAILED_STATE)
            self._remove_all_of_service(e.service, exclude_id=download.id)

        ws.emit(status_event)
        pp = PostProcessor(download)
        if download.state == DownloadState.SHUTDOWN_STATE:
            pp.shutdown()
            return

        elif download.state == DownloadState.CANCELED_STATE:
            pp.canceled()

        elif download.state == DownloadState.FAILED_STATE:
            pp.failed()

        elif download.state == DownloadState.DOWNLOADING_STATE:
            download.state = DownloadState.IMPORTING_STATE
            ws.emit(status_event)

            # While this download is post-processing, start the next one.
            self._process_queue()

            pp.success()

        self.queue.remove(download)
        ws.emit(RemovedFromQueueEvent(download))

        self._process_queue()
        return

    def __run_external_download(self, download: ExternalDownload) -> None:
        """Start an external download. Intended to be run in a thread.

        Args:
            download (ExternalDownload): The external download to run.
                One of the entries in self.queue.
        """
        download.run()

        ws = WebSocket()
        status_event = QueueStatusEvent(download)
        seeding_handling = self.settings.sv.seeding_handling

        if seeding_handling == SeedingHandling.COMPLETE:
            pp = PostProcessorTorrentsComplete(download)

        elif seeding_handling == SeedingHandling.COPY:
            pp = PostProcessorTorrentsCopy(download)

        else:
            assert_never(seeding_handling)

        # When seeding_handling is 'copy', keep track of whether we already
        # copied the files
        files_copied = False

        while True:
            download.update_status()
            ws.emit(status_event)

            if download.state == DownloadState.CANCELED_STATE:
                download.remove_from_client(delete_files=True)
                pp.canceled()
                self.queue.remove(download)
                break

            elif download.state == DownloadState.FAILED_STATE:
                download.remove_from_client(delete_files=True)
                pp.perm_failed()
                self.queue.remove(download)
                break

            elif download.state == DownloadState.SHUTDOWN_STATE:
                break

            elif (
                seeding_handling == SeedingHandling.COPY
                and download.state == DownloadState.SEEDING_STATE
                and not files_copied
            ):
                files_copied = True
                pp.seeding()

            elif download.state == DownloadState.IMPORTING_STATE:
                if self.settings.sv.delete_completed_downloads:
                    download.remove_from_client(delete_files=False)
                pp.success()
                self.queue.remove(download)
                break

            else:
                # Queued
                # Or downloading
                # Or seeding with files copied
                # Or seeding with seeding_handling = 'complete'
                download.sleep_event.wait(
                    timeout=Constants.EXTERNAL_CLIENT_UPDATE_INTERVAL
                )

        ws.emit(RemovedFromQueueEvent(download))
        return

    # region Queue Management
    def link_in_queue(self, link: str) -> bool:
        """Check if a link is already in the queue.

        Args:
            link (str): The link to check for.

        Returns:
            bool: Whether the link is in the queue.
        """
        return any(
            link in (d.web_link, d.download_link)
            for d in self.queue
        )

    def download_for_volume_queued(self, volume_id: int) -> bool:
        """Check whether there is a download in the queue for a given volume.

        Args:
            volume_id (int): The ID of the volume to check for.

        Returns:
            bool: Whether there is a download in the queue for the given volume.
        """
        return any(
            d.volume_id == volume_id
            for d in self.queue
        )

    def _process_queue(self) -> None:
        """
        Handle the queue. In the case that there is something in the queue
        and not the max amount of downloads are active, start a download.
        This can safely be called at any point in time and with the queue in
        any state.
        """
        active_downloads = 0
        max_downloads = self.settings.sv.concurrent_direct_downloads
        for download in self.queue:
            if isinstance(download, ExternalDownload):
                continue

            if download.state == DownloadState.DOWNLOADING_STATE:
                active_downloads += 1

            elif (
                download.state == DownloadState.QUEUED_STATE
                and active_downloads < max_downloads
            ):
                if download.download_thread is not None:
                    download.download_thread.start()
                active_downloads += 1

            if active_downloads >= max_downloads:
                break

        return

    def set_queue_location(
        self,
        download_id: int,
        index: int
    ) -> None:
        """Set the location of a download in the queue.

        Args:
            download_id (int): The ID of the download to move.

            index (int): The new index of the download.

        Raises:
            DownloadQueueEntryNotFound: The ID doesn't map to any download in
                the queue.
            DownloadUnmovable: The download is not allowed to be moved.
            InvalidKeyValue: The index is out of bounds.
        """
        download = self.get_one(download_id)
        if isinstance(download, SABnzbdDownload) or download.state != DownloadState.QUEUED_STATE:
            raise DownloadQueueEntryUnmovable(download_id)

        if index < 0 or index >= len(self.queue):
            raise InvalidKeyValue('index', index)

        self.queue.remove(download)
        self.queue.insert(index, download)
        return

    # region Getting
    def get_all(self) -> List[Dict[str, Any]]:
        """Get all queue entries

        Returns:
            List[Dict[str, Any]]: All queue entries.
        """
        return [e.as_dict() for e in self.queue]

    def get_one(self, download_id: int) -> Download:
        """Get a queue entry based on it's ID.

        Args:
            download_id (int): The ID of the download to fetch.

        Raises:
            DownloadQueueEntryNotFound: The ID doesn't map to any download in
                the queue.

        Returns:
            Download: The queue entry.
        """
        for entry in self.queue:
            if entry.id == download_id:
                return entry
        raise DownloadQueueEntryNotFound(download_id)

    # region Removing and stopping
    def _get_sab_import_hold(self, download_id: int) -> SABnzbdDownload:
        download = self.get_one(download_id)
        if not isinstance(download, SABnzbdDownload):
            raise CompletedImportBlocked('This action only imports completed SABnzbd jobs.')
        if download.state == DownloadState.FAILED_STATE:
            raise CompletedImportBlocked('This download failed in SABnzbd and cannot be imported.')
        if download.state == DownloadState.WARNING_STATE:
            raise CompletedImportBlocked(download.warning_message or 'Resolve the warning in SABnzbd first.')
        if download.state != DownloadState.NEEDS_IMPORT_STATE:
            raise CompletedImportBlocked('Wait for SABnzbd to finish this download.')
        return download

    def review_completed(self, download_id: int) -> dict:
        download = self._get_sab_import_hold(download_id)
        return {**review_completed_sab(download), 'volume_id': download.volume_id, 'issue_id': download.issue_id}

    def completed_review_cover(self, download_id: int, token: str):
        return completed_sab_cover(self._get_sab_import_hold(download_id), token)

    def stage_completed_review(self, download_id: int, token: str) -> str:
        if not self._usenet_import_lock.acquire(blocking=False):
            raise CompletedImportBlocked('Another import is running. Try again shortly.')
        try:
            download = self._get_sab_import_hold(download_id)
            group = stage_completed_sab(download, token)
            self.queue.remove(download)
            WebSocket().emit(RemovedFromQueueEvent(download))
            archive_sab_history(download)
            return group
        finally:
            self._usenet_import_lock.release()

    def import_completed(self, download_id: int, selection: Union[Tuple[int, int, str], None] = None) -> None:
        if not self._usenet_import_lock.acquire(blocking=False):
            raise CompletedImportBlocked('Another import is running. Try again shortly.')
        try:
            download = self._get_sab_import_hold(download_id)
            self.__import_sab_locked(download, selection=selection)
        finally:
            self._usenet_import_lock.release()

    def __import_sab_locked(self, download: SABnzbdDownload, *,
                            confirmed_status: Union[Dict[str, Any], None] = None,
                            selection: Union[Tuple[int, int, str], None] = None) -> None:
        try:
            issue_id = import_completed_sab(download, confirmed_status=confirmed_status, selection=selection)
        except CompletedImportBusy:
            # Keep the job and source in their existing state. A manual hold
            # remains retryable; the automatic poller continues polling.
            raise
        except CompletedImportBlocked as exc:
            if selection is None and isinstance(exc, CompletedImportCorrupt) and download.download_link.startswith('newznab:'):
                self.__reject_corrupt_sab(download, exc)
                return
            get_db().execute('''UPDATE download_queue SET needs_import=1, import_message=?
                WHERE id=? AND client_type='sabnzbd' AND external_client_id=? AND external_job_id=?;''',
                             (exc.message, download.id, download.external_client.id, download.external_id))
            commit()
            download.import_message = exc.message
            download.state = DownloadState.NEEDS_IMPORT_STATE
            WebSocket().emit(QueueStatusEvent(download, import_message=exc.message))
            raise
        self.queue.remove(download)
        WebSocket().emit(RemovedFromQueueEvent(download))
        WebSocket().emit(DownloadedStatusEvent(selection[0] if selection else download.volume_id, downloaded_issues=[issue_id]))

    def __reject_corrupt_sab(self, download: SABnzbdDownload, exc: CompletedImportCorrupt) -> None:
        from backend.features.tasks import AutoSearchIssue, TaskHandler

        # The import lock is already held. Serialize with grabs until the block is durable.
        with self._usenet_grab_lock, get_db() as cursor:
            changed = cursor.execute('''DELETE FROM download_queue WHERE id=? AND client_type='sabnzbd'
                AND external_client_id=? AND external_job_id=? AND download_link=?;''',
                (download.id, download.external_client.id, download.external_id, download.download_link))
            if not changed.rowcount:
                raise CompletedImportBlocked('The tracked queue entry changed. The source was kept.')
            add_to_blocklist(
                web_link=None, web_title=download.title, web_sub_title=None,
                download_link=download.download_link, download_service=DownloadService.USENET,
                volume_id=download.volume_id, issue_id=exc.issue_id, reason=BlocklistReason.CORRUPT_ARCHIVE
            )
            PostProcessingContext(download).add_to_history(issue_id=exc.issue_id, failure_message=exc.message)

        exc.cleanup()
        self.queue.remove(download)
        WebSocket().emit(RemovedFromQueueEvent(download))
        TaskHandler().add(AutoSearchIssue(download.volume_id, exc.issue_id))

    @staticmethod
    def _search_replacement(download: Download) -> int:
        from backend.features.tasks import AutoSearchIssue, AutoSearchVolume, TaskHandler

        task = (AutoSearchIssue(download.volume_id, download.issue_id)
                if download.issue_id is not None else AutoSearchVolume(download.volume_id))
        return TaskHandler().add(task)

    def remove(self, download_id: int, blocklist: bool = False, search: bool = False) -> Union[int, None]:
        """Remove a download entry from the queue.

        Args:
            download_id (int): The ID of the download to remove from the queue.

            blocklist (bool, optional): Add the page link to the blocklist.
                Defaults to False.

            search (bool, optional): Queue a replacement search after blocklisting and removal.

        Raises:
            DownloadQueueEntryNotFound: The ID doesn't map to any download in
                the queue.
        """
        if search and not blocklist:
            raise InvalidKeyValue('search', search)
        LOGGER.info(f'Removing download with id {download_id}, {blocklist=} and {search=}')

        download = self.get_one(download_id)
        if isinstance(download, SABnzbdDownload):
            # Serialize with grab so an open search result cannot slip past
            # the block while this queue entry is being removed.
            with self._usenet_import_lock, self._usenet_grab_lock:
                if download not in self.queue:
                    if search:
                        raise DownloadQueueEntryNotFound(download_id)
                    return
                with get_db() as cursor:
                    terminal = download.state in (DownloadState.NEEDS_IMPORT_STATE, DownloadState.FAILED_STATE)
                    if blocklist:
                        if not cursor.execute(
                            '''SELECT 1 FROM download_queue WHERE id=? AND
                                (needs_import OR (? AND failure_message IS NOT NULL));''',
                            (download_id, download.state == DownloadState.FAILED_STATE)
                        ).exists():
                            raise InvalidKeyValue('blocklist', blocklist)
                        add_to_blocklist(
                            web_link=None, web_title=download.title, web_sub_title=None,
                            download_link=download.download_link, download_service=DownloadService.USENET,
                            volume_id=download.volume_id, issue_id=download.issue_id,
                            reason=BlocklistReason.ADDED_BY_USER
                        )
                    cursor.execute('DELETE FROM download_queue WHERE id=?;', (download_id,))
                download.stop()
                self.queue.remove(download)
            # The poller may be waiting for the same lock to handle completion.
            if download.download_thread is not None:
                download.download_thread.join()
            WebSocket().emit(RemovedFromQueueEvent(download))
            if terminal:
                archive_sab_history(download)
            if search:
                return self._search_replacement(download)
            return
        if not download.download_thread:
            if search:
                raise DownloadQueueEntryUnmovable(download_id)
            return

        prev_state = download.state
        was_thread_running = download.download_thread.is_alive()
        download.stop()
        WebSocket().emit(QueueStatusEvent(download))

        if (
            # DDL download
            not isinstance(download, ExternalDownload)
            and (
                # Download was queued when we stopped it
                prev_state == DownloadState.QUEUED_STATE
                or
                (
                    # Download errored out without catching it
                    prev_state == DownloadState.DOWNLOADING_STATE
                    and not was_thread_running
                )
            )
        ):
            self.queue.remove(download)
            PostProcessor(download).canceled()
            WebSocket().emit(RemovedFromQueueEvent(download))

        if blocklist:
            add_to_blocklist(
                web_link=download.web_link,
                web_title=download.web_title,
                web_sub_title=download.web_sub_title,
                download_link=download.download_link,
                download_service=download.download_service,
                volume_id=download.volume_id,
                issue_id=download.issue_id,
                reason=BlocklistReason.ADDED_BY_USER
            )

        if search:
            # Commit before waiting: cancellation can write through the worker's own connection.
            commit()
            if was_thread_running:
                download.download_thread.join()
            if download in self.queue:
                raise DownloadQueueEntryUnmovable(download_id)
            return self._search_replacement(download)

        return

    def _remove_all_of_service(
        self,
        download_service: DownloadService,
        exclude_id: int
    ) -> None:
        """Remove all downloads from the queue that are from a given download
        download service, except for the one with the id of `exclude_id`.
        That one will be handled by the download itself.

        Args:
            download_service (DownloadService): The service of which to remove
                all downloads in the queue.
            exclude_id (int): The ID of the download to not remove from the
                queue.
        """
        for download in reversed(self.queue):
            if (
                download.download_service == download_service
                and download.id != exclude_id
            ):
                self.remove(download.id)
        return

    def remove_all(self) -> None:
        """Remove all downloads from the queue"""
        for download in reversed(self.queue.copy()):
            self.remove(download.id)

        for download in self.queue:
            if download.download_thread is not None:
                download.download_thread.join()

        get_db().execute(
            "DELETE FROM download_queue;"
        )

        return

    def stop_handle(self) -> None:
        """Cancel any running download and stop the handler"""
        LOGGER.debug('Stopping download thread')

        for e in self.queue:
            e.stop(DownloadState.SHUTDOWN_STATE)

        for e in self.queue:
            if (
                e.download_thread is not None
                and e.download_thread.is_alive()
            ):
                e.download_thread.join()

        return

    def empty_download_folder(self) -> None:
        """
        Empty the download folder of files that aren't being downloaded.
        Handy in the case that a crash left half-downloaded files behind in the
        folder.
        """
        require_running_queue()
        LOGGER.info('Emptying the download folder')
        folder = self.settings.sv.download_folder

        files_in_queue = [
            basename(file)
            for download in self.queue
            for file in download.files
        ]
        files_in_folder = listdir(folder)
        ghost_files = [
            join(folder, f)
            for f in files_in_folder
            if f not in files_in_queue
        ]

        for f in ghost_files:
            delete_file_folder(f)

        return


# region Download History
HISTORY_PAGE_SIZE = 50


def get_download_history(
    volume_id: Union[int, None] = None,
    issue_id: Union[int, None] = None,
    offset: int = 0,
    outcome: Union[str, None] = None,
    *, search: str = '', source: str = '', start: str = '', end: str = ''
) -> Tuple[List[Dict[str, Any]], bool]:
    """Get one history page and whether another page exists."""
    if not 0 <= offset <= (2**63 - 1) // HISTORY_PAGE_SIZE:
        raise InvalidKeyValue('offset')

    conditions = []
    params: Dict[str, Union[int, str]] = {'limit': HISTORY_PAGE_SIZE + 1, 'offset': offset * HISTORY_PAGE_SIZE}
    if issue_id is not None:
        conditions.append('h.issue_id = :issue_id')
        params['issue_id'] = issue_id
    elif volume_id is not None:
        conditions.append('h.volume_id = :volume_id')
        params['volume_id'] = volume_id

    if outcome in ('success', 'failed'):
        conditions.append('success = :success')
        params['success'] = int(outcome == 'success')
    elif outcome == 'unknown':
        conditions.append('success IS NULL')
    elif outcome is not None:
        raise InvalidKeyValue('outcome')

    for key, value, limit in [('search', search, 300), ('source', source, 100)]:
        if len(value) > limit:
            raise InvalidKeyValue(key)
        if value.strip():
            params[key] = value.strip()
    if 'search' in params:
        conditions.append("""(instr(lower(v.title), lower(:search)) > 0
            OR instr(lower(h.web_title), lower(:search)) > 0
            OR instr(lower(h.web_sub_title), lower(:search)) > 0
            OR instr(lower(h.file_title), lower(:search)) > 0
            OR instr(lower(v.title || ' #' || i.issue_number), lower(:search)) > 0
            OR i.issue_number = ltrim(:search, '#'))""")
    if 'source' in params:
        conditions.append('instr(lower(h.source), lower(:source)) > 0')
    epoch = date(1970, 1, 1)
    for key, value in [('start', start), ('end', end)]:
        if not value:
            continue
        try:
            day = date.fromisoformat(value)
            if day.isoformat() != value:
                raise ValueError
        except ValueError:
            raise InvalidKeyValue(key) from None
        params[key] = ((day - epoch).days + (key == 'end')) * 86400
        conditions.append('h.downloaded_at >= :start' if key == 'start' else 'h.downloaded_at < :end')
    if start and end and start > end:
        raise InvalidKeyValue('end')

    where = 'WHERE ' + ' AND '.join(conditions) if conditions else ''
    rows = get_db().execute(f"""
        SELECT h.web_link, h.web_title, h.web_sub_title, h.file_title, h.volume_id, h.issue_id,
               h.source, h.downloaded_at, h.success, h.failure_message,
               v.title AS volume_title, i.issue_number
        FROM download_history h
        LEFT JOIN volumes v ON v.id = h.volume_id
        LEFT JOIN issues i ON i.id = h.issue_id AND i.volume_id = h.volume_id
        {where}
        ORDER BY h.downloaded_at DESC, h.rowid DESC
        LIMIT :limit OFFSET :offset;
        """, params).fetchalldict()
    return rows[:HISTORY_PAGE_SIZE], len(rows) > HISTORY_PAGE_SIZE


def delete_download_history() -> None:
    "Delete complete download history"
    LOGGER.info("Deleting download history")
    get_db().execute("DELETE FROM download_history;")
    return
