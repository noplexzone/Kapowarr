"""Conservative import of a completed SABnzbd job."""
from os import R_OK, X_OK, access, fsync, link, scandir
from pathlib import Path, PurePosixPath
from re import IGNORECASE, compile as compile_pattern
from shutil import copyfileobj
from stat import S_ISLNK, S_ISREG
from tempfile import NamedTemporaryFile
from typing import Any, Dict, List, Optional
from zipfile import BadZipFile, ZipFile

from backend.base.custom_exceptions import ClientNotWorking, CredentialInvalid
from backend.base.definitions import (ApiResponse, DownloadState, FileConstants,
                                      KapowarrException, SABImportPathBlocker, SpecialVersion)
from backend.base.file_extraction import extract_filename_data
from backend.base.helpers import extract_year_from_date
from backend.features.post_processing import PostProcessingContext
from backend.implementations.download_clients.SABnzbd import SABnzbdDownload
from backend.implementations.external_client_manager import ExternalClients
from backend.implementations.external_clients.usenet.SABnzbd import SABnzbd
from backend.implementations.matching import match_title, match_year
from backend.implementations.remote_mapping import RemoteMappings
from backend.implementations.volumes import Volume
from backend.internals.db import get_db
from backend.internals.db_models import FilesDB


_MAX_ARCHIVE_BYTES = 1024 ** 3
_MAX_ARCHIVE_ENTRIES = 10_000
_RAR_PART = compile_pattern(r'.+\.part0*[1-9][0-9]*\.rar', IGNORECASE)


class CompletedImportBlocked(KapowarrException):
    def __init__(self, message: str) -> None:
        self.message = message

    @property
    def api_response(self) -> ApiResponse:
        return {'code': 409, 'error': type(self).__name__, 'result': {
            'message': self.message, 'mapping_blocked': SABImportPathBlocker.matches(self.message)
        }}


def _resolve_mapped_output(client_id: int, storage: str, *, allow_root: bool = False) -> Optional[Path]:
    remote = PurePosixPath(storage)
    if not remote.is_absolute() or '..' in remote.parts or '\\' in storage:
        raise CompletedImportBlocked('SABnzbd did not report a valid absolute completed path.')
    for entry in RemoteMappings.get_all():
        if entry['external_download_client_id'] != client_id:
            continue
        try:
            relative = remote.relative_to(PurePosixPath(entry['remote_path']))
        except ValueError:
            continue
        if not relative.parts and not allow_root:
            break  # Never scan the entire shared download directory.
        root = Path(entry['local_path']).resolve(strict=True)
        local = root.joinpath(*relative.parts)
        if local.resolve(strict=True) != local:
            raise CompletedImportBlocked('The completed path must not traverse symlinks.')
        return local
    return None


def _mapped_output(client_id: int, storage: str) -> Path:
    try:
        local = _resolve_mapped_output(client_id, storage)
    except OSError:
        raise CompletedImportBlocked(SABImportPathBlocker.UNREADABLE_OUTPUT.value) from None
    if local is None:
        raise CompletedImportBlocked(SABImportPathBlocker.MISSING_MAPPING.value)
    if not access(local, (R_OK | X_OK) if local.is_dir() else R_OK):
        raise CompletedImportBlocked(SABImportPathBlocker.UNREADABLE_OUTPUT.value)
    return local


def check_sab_import_paths() -> List[Dict[str, Any]]:
    """Read-only, on-demand diagnostic; don't create or enumerate folders."""
    results: List[Dict[str, Any]] = []
    for client in ExternalClients.get_clients():
        if not client['enabled'] or client['client_type'] != 'SABnzbd':
            continue
        try:
            remote = SABnzbd.completed_folder(client['base_url'], client['api_token'], client['category'])
        except (ClientNotWorking, CredentialInvalid):
            status = 'unverified'
        else:
            try:
                # Checking access to a mapped root is safe; scanning it to import is not.
                local = _resolve_mapped_output(client['id'], str(remote), allow_root=True)
                if local is None:
                    status = 'mapping_missing'
                elif not access(local, R_OK | X_OK):
                    status = 'unreadable'
                else:
                    with scandir(local):
                        status = 'reachable'
            except (OSError, RuntimeError, CompletedImportBlocked):
                status = 'unreadable'
        results.append({'id': client['id'], 'title': client['title'], 'status': status})
    return results


def _single_archive(output: Path) -> Path:
    if output.is_dir():
        try:
            entries = [p for p in output.iterdir() if not p.name.startswith('.')]
        except OSError:
            raise CompletedImportBlocked(SABImportPathBlocker.UNREADABLE_OUTPUT.value) from None
        if any(p.is_dir() or p.is_symlink() for p in entries):
            raise CompletedImportBlocked('The completed folder contains nested folders or links.')
        # SABnzbd can retain numbered RAR volumes after unpacking the comic.
        media = [p for p in entries if p.name.lower().endswith(FileConstants.CONTENT_EXTENSIONS)
                 and not (_RAR_PART.fullmatch(p.name) and p.is_file())]
        if len(media) != 1:
            raise CompletedImportBlocked('The completed folder must contain exactly one comic archive.')
        output = media[0]
    if not output.is_file() or output.suffix.lower() not in ('.cbz', '.zip'):
        raise CompletedImportBlocked('Only a single CBZ or ZIP comic is supported for now.')
    return output


def _validate_archive(path: Path) -> None:
    # Verify CRCs within a decompression budget without extracting anything to disk.
    try:
        with ZipFile(path) as comic:
            has_page = False
            entries = comic.infolist()
            if len(entries) > _MAX_ARCHIVE_ENTRIES or sum(i.file_size for i in entries) > _MAX_ARCHIVE_BYTES:
                raise CompletedImportBlocked('The archive exceeds the verification limit.')
            for item in entries:
                name = PurePosixPath(item.filename)
                if (name.is_absolute() or '..' in name.parts or '\\' in item.filename
                        or S_ISLNK(item.external_attr >> 16) or item.flag_bits & 1):
                    raise CompletedImportBlocked('The comic archive contains unsafe or encrypted entries.')
                if item.file_size and name.suffix.lower() in FileConstants.IMAGE_EXTENSIONS:
                    has_page = True
            if has_page and comic.testzip() is None:
                return
    except (BadZipFile, NotImplementedError):
        pass
    raise CompletedImportBlocked('The file is not a readable comic ZIP with image pages.')


def import_completed_sab(download: SABnzbdDownload, *, confirmed_status: Optional[Dict[str, Any]] = None) -> int:
    """Copy one confidently matched archive and commit its issue binding and history."""
    if download.state not in (DownloadState.IMPORTING_STATE, DownloadState.NEEDS_IMPORT_STATE):
        raise CompletedImportBlocked('Wait for SABnzbd to finish this download.')
    status = confirmed_status
    if status is None:
        try:
            status = download.external_client.get_download(download.external_id)
        except (ClientNotWorking, CredentialInvalid):
            raise CompletedImportBlocked('Could not read this job from SABnzbd. Check the client and retry.') from None
    if not status or status['state'] != DownloadState.IMPORTING_STATE:
        raise CompletedImportBlocked('The completed job is not in SABnzbd history.')
    storage = status.get('completed_path')
    if not isinstance(storage, str) or not storage:
        raise CompletedImportBlocked('SABnzbd did not report a completed path for this job.')

    try:
        return _copy_into_library(download, storage)
    except FileExistsError:
        raise CompletedImportBlocked('A destination file already exists. Nothing was overwritten.') from None
    except (OSError, ValueError, RuntimeError):
        raise CompletedImportBlocked('Could not read or copy the comic. Check the mapped folder and library permissions.') from None


def _copy_into_library(download: SABnzbdDownload, storage: str) -> int:
    source = _single_archive(_mapped_output(download.external_client.id, storage))
    volume = Volume(download.volume_id)
    data = volume.get_data()
    release = extract_filename_data(download.web_title or '', assume_volume_number=False, fix_year=True)
    comic = extract_filename_data(source.name, assume_volume_number=False, fix_year=True)
    number = comic['issue_number']
    if (data.special_version != SpecialVersion.NORMAL or comic['special_version'] is not None
            or not isinstance(number, (int, float))
            or release['issue_number'] != number
            or (download.covered_issues is not None and download.covered_issues != number)
            or not any(match_title(title, comic['series']) for title in (data.title, data.alt_title) if title)
            or (comic['volume_number'] is not None and comic['volume_number'] != data.volume_number)):
        raise CompletedImportBlocked('The comic filename does not unambiguously match the grabbed issue.')
    issues = [i for i in volume.get_issues(_skip_files=True) if i.calculated_issue_number == number]
    if len(issues) != 1 or (download.issue_id is not None and issues[0].id != download.issue_id):
        raise CompletedImportBlocked('The library does not contain exactly one matching issue.')
    issue = issues[0]
    issue_year = extract_year_from_date(issue.date)
    if not match_year(data.year, comic['year'], issue_year):
        raise CompletedImportBlocked('The comic year does not match the grabbed issue.')

    cursor = get_db()
    root_row = cursor.execute('SELECT folder FROM root_folders WHERE id=?', (data.root_folder,)).fetchone()
    root = Path(root_row[0]).resolve(strict=True)
    folder = Path(data.folder)
    if (not folder.is_absolute() or folder.resolve() != folder
            or folder == root or not _is_under(folder, root) or _is_under(source, root)):
        raise CompletedImportBlocked('The library folder must be inside its root and separate from SABnzbd.')
    _ensure_unoccupied(issue.id)
    folder.mkdir(parents=True, exist_ok=True)
    destination = folder / (source.stem + '.cbz')
    staged: Optional[Path] = None
    try:
        original_stat = source.stat()
        if not S_ISREG(original_stat.st_mode) or original_stat.st_size > _MAX_ARCHIVE_BYTES:
            raise CompletedImportBlocked('The source is not a regular comic archive within the size limit.')
        with NamedTemporaryFile(dir=folder, prefix='.kapowarr-import-', delete=False) as temp:
            staged = Path(temp.name)
            with source.open('rb') as original:
                copyfileobj(original, temp)
            temp.flush()
            fsync(temp.fileno())
        final_stat = source.stat()
        if (final_stat.st_ino, final_stat.st_size, final_stat.st_mtime_ns) != (
                original_stat.st_ino, original_stat.st_size, original_stat.st_mtime_ns):
            raise CompletedImportBlocked('The source changed during copying. Retry the import.')
        _validate_archive(staged)

        # Serialize the final checks and bookkeeping, not the potentially long copy.
        cursor.execute('BEGIN IMMEDIATE')
        published = False
        try:
            if volume.get_data().folder != data.folder or folder.resolve() != folder:
                raise CompletedImportBlocked('The volume folder changed. Retry the import.')
            _ensure_unoccupied(issue.id)
            if cursor.execute('SELECT id FROM files WHERE filepath=?', (str(destination),)).fetchone():
                raise FileExistsError(destination)
            link(staged, destination)  # Atomic publish; never overwrite another file.
            published = True
            file_id = FilesDB.add_file(str(destination))
            cursor.execute('INSERT INTO issues_files (file_id, issue_id) VALUES (?, ?)', (file_id, issue.id))
            PostProcessingContext(download).add_to_history(issue_id=issue.id)
            cursor.execute('''DELETE FROM download_queue WHERE id=? AND client_type='sabnzbd'
                AND external_client_id=? AND external_job_id=?''',
                           (download.id, download.external_client.id, download.external_id))
            if cursor.rowcount != 1:
                raise CompletedImportBlocked('The tracked queue entry changed. Retry the import.')
            cursor.connection.commit()
        except BaseException:
            cursor.connection.rollback()
            if published:
                destination.unlink()
            raise
        return issue.id
    finally:
        if staged is not None:
            staged.unlink()


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _ensure_unoccupied(issue_id: int) -> None:
    if get_db().execute('SELECT 1 FROM issues_files WHERE issue_id=? LIMIT 1', (issue_id,)).fetchone():
        raise CompletedImportBlocked('This issue already has a library file. Nothing was replaced.')
