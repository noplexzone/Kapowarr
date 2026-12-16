"""Conservative import of a completed SABnzbd job."""
import os
from contextlib import ExitStack
from errno import EEXIST, ENOTEMPTY
from hashlib import sha256
from os import R_OK, X_OK, access, fsync, fstat, link, scandir, stat_result
from pathlib import Path, PurePosixPath
from re import IGNORECASE, compile as compile_pattern
from shutil import copyfileobj
from stat import S_ISDIR, S_ISLNK, S_ISREG
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any, Callable, Dict, List, Optional, Tuple, cast
from zipfile import BadZipFile, ZipFile

from backend.base.custom_exceptions import ClientNotWorking, CredentialInvalid
from backend.base.definitions import (ApiResponse, Constants, DownloadState, ExternalDownloadClientData, FileConstants,
                                      KapowarrException, SABImportPathBlocker, SpecialVersion)
from backend.base.helpers import extract_year_from_date, run_rar
from backend.base.logging import LOGGER
from backend.base.partial_release import ONLY_IMPORT_REASON, has_partial_members, marked_partial
from backend.base.sevenzip import (SEVEN_ZIP_EXTENSIONS, SevenZipBlocked, SevenZipBudget,
                                  is_7z, repack_7z)
from backend.features.bundle_import import BundleBlocked, BundleBusy, stage_comic_uploads
from backend.features.cover_preview import comic_cover_thumbnail
from backend.features.import_matching import ImportRunEvidence
from backend.features.post_processing import PostProcessingContext
from backend.implementations.download_clients.SABnzbd import SABnzbdDownload
from backend.implementations.external_client_manager import ExternalClients
from backend.implementations.external_clients.usenet.SABnzbd import SABnzbd
from backend.implementations.matching import (match_release_title, match_run_release_title,
                                              match_year, parse_run_release, run_release_alias,
                                              same_number_issue_for_year)
from backend.implementations.naming import issue_import_stem
from backend.features.comic_metadata import MetadataBlocked, catalog_fields, tag_staged_comic
from backend.implementations.remote_mapping import RemoteMappings
from backend.implementations.volumes import Volume
from backend.internals.db import ImportWriterBusy, begin_import_write, get_db
from backend.internals.db_models import FilesDB
from backend.internals.settings import Settings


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


class CompletedImportBusy(CompletedImportBlocked):
    """Transient contention, not a source or match failure."""


class _CorruptArchive(CompletedImportBlocked):
    """The archive tool positively identified damage, not merely a failed import."""


class CompletedImportCorrupt(CompletedImportBlocked):
    def __init__(self, message: str, issue_id: int, cleanup: Callable[[], None]) -> None:
        super().__init__(message)
        self.issue_id = issue_id
        self.cleanup = cleanup


def _resolve_mapped_output(client_id: int, storage: str, *, allow_root: bool = False) -> Optional[Path]:
    remote = _absolute_output(storage)
    for entry in RemoteMappings.get_all():
        if entry['external_download_client_id'] != client_id:
            continue
        try:
            relative = remote.relative_to(PurePosixPath(entry['remote_path']))
        except ValueError:
            continue
        if not relative.parts and not allow_root:
            raise CompletedImportBlocked('SABnzbd reported the completed folder instead of a job path.')
        root = Path(entry['local_path']).resolve(strict=True)
        local = root.joinpath(*relative.parts)
        if local.resolve(strict=True) != local:
            raise CompletedImportBlocked('The completed path must not traverse symlinks.')
        return local
    return None


def _absolute_output(storage: str) -> PurePosixPath:
    path = PurePosixPath(storage)
    if path.anchor != '/' or '..' in path.parts or any(c in storage for c in ('\\', '\x00', ':')):
        raise CompletedImportBlocked('SABnzbd did not report a valid absolute completed path.')
    return path


def _completed_root(client: ExternalDownloadClientData) -> PurePosixPath:
    return SABnzbd.completed_folder(client['base_url'], client['api_token'], client['category'])


def _same_path_output(storage: str, root: PurePosixPath, *, allow_root: bool = False) -> Path:
    remote = _absolute_output(storage)
    if root.anchor != '/' or not root.name:
        raise CompletedImportBlocked('SABnzbd must have a dedicated completed folder for same-path imports.')
    if not remote.is_relative_to(root):
        raise CompletedImportBlocked(SABImportPathBlocker.MISSING_MAPPING.value)
    if remote == root and not allow_root:
        raise CompletedImportBlocked('SABnzbd reported the completed folder instead of a job path.')
    local = Path(remote)
    try:
        if local.resolve(strict=True) != local:
            raise CompletedImportBlocked('The completed path must not traverse symlinks.')
        if access(local, (R_OK | X_OK) if local.is_dir() else R_OK):
            return local
    except (OSError, RuntimeError):
        pass
    raise CompletedImportBlocked(SABImportPathBlocker.DIRECT_UNREADABLE_OUTPUT.value)


def _completed_output(client: ExternalDownloadClientData, storage: str) -> Tuple[Path, Optional[PurePosixPath]]:
    try:
        local = _resolve_mapped_output(client['id'], storage)
    except OSError:
        raise CompletedImportBlocked(SABImportPathBlocker.UNREADABLE_OUTPUT.value) from None
    if local is None:
        try:
            root = _completed_root(client)
        except (ClientNotWorking, CredentialInvalid):
            raise CompletedImportBlocked(
                'Could not verify the configured SABnzbd completed folder. Check the client and retry.'
            ) from None
        return _same_path_output(storage, root), root
    if not access(local, (R_OK | X_OK) if local.is_dir() else R_OK):
        raise CompletedImportBlocked(SABImportPathBlocker.UNREADABLE_OUTPUT.value)
    return local, None


def check_sab_import_paths() -> List[Dict[str, Any]]:
    """Read-only, on-demand diagnostic; don't create or enumerate folders."""
    results: List[Dict[str, Any]] = []
    for client in ExternalClients.get_clients():
        if not client['enabled'] or client['client_type'] != 'SABnzbd':
            continue
        try:
            remote = _completed_root(client)
        except (ClientNotWorking, CredentialInvalid):
            status = 'unverified'
        else:
            try:
                # Checking access to a mapped root is safe; scanning it to import is not.
                local = _resolve_mapped_output(client['id'], str(remote), allow_root=True)
                if local is None:
                    local = _same_path_output(str(remote), remote, allow_root=True)
                if not access(local, R_OK | X_OK):
                    status = 'unreadable'
                else:
                    with scandir(local):
                        status = 'reachable'
            except (OSError, RuntimeError, CompletedImportBlocked):
                status = 'unreadable'
        results.append({'id': client['id'], 'title': client['title'], 'status': status})
    return results


def _archive_candidates(output: Path) -> List[Tuple[Path, stat_result]]:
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
    else:
        media = [output]
    if not media:
        raise CompletedImportBlocked('No comic archives were found in the completed folder.')
    if len(media) > Constants.COMIC_UPLOAD_MAX_FILES:
        raise CompletedImportBlocked('The completed folder contains too many archives to review together.')
    # Prefer the ordinary filename to a numbered copy when both have identical bytes.
    candidates = [(p, p.lstat()) for p in sorted(media, key=lambda p: (len(p.name), p.name))]
    if any(not S_ISREG(info.st_mode) or info.st_size > _MAX_ARCHIVE_BYTES for _, info in candidates):
        raise CompletedImportBlocked('A source is not a regular comic archive within the size limit.')
    return candidates


def _open_candidate(path: Path, info: stat_result):
    stream = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb')
    if _file_identity(fstat(stream.fileno())) != _file_identity(info):
        stream.close()
        raise CompletedImportBlocked('A completed file changed. Open Review Import again.')
    return stream


def _candidate_digest(path: Path, info: stat_result) -> bytes:
    digest = sha256()
    with _open_candidate(path, info) as stream:
        remaining = info.st_size
        while chunk := stream.read(min(1024**2, remaining + 1)):
            remaining -= len(chunk)
            if remaining < 0:
                break
            digest.update(chunk)
    if remaining != 0 or _file_identity(path.lstat()) != _file_identity(info):
        raise CompletedImportBlocked('A completed file changed while checking for duplicates. Retry the import.')
    return digest.digest()


def _single_archive(candidates: List[Tuple[Path, stat_result]]) -> Tuple[Path, stat_result]:
    source, info = candidates[0]
    if len(candidates) > 1:
        if (any(other.st_size != info.st_size for _, other in candidates)
                or sum(other.st_size for _, other in candidates) > Constants.COMIC_UPLOAD_MAX_BYTES):
            raise CompletedImportBlocked('Multiple comic archives found. Open Review Import to choose what to import.')
        digest = _candidate_digest(source, info)
        if any(_candidate_digest(path, other) != digest for path, other in candidates[1:]):
            raise CompletedImportBlocked('Multiple comic archives found. Open Review Import to choose what to import.')
    if source.suffix.lower() not in ({'.cbz', '.zip', '.cbr'} | SEVEN_ZIP_EXTENSIONS):
        raise CompletedImportBlocked('Only a single ZIP, RAR, or 7z comic archive is supported.')
    return source, info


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
            if has_page:
                if comic.testzip() is not None:
                    raise _CorruptArchive('The comic ZIP failed its checksum verification.')
                return
    except (BadZipFile, NotImplementedError):
        pass
    raise CompletedImportBlocked('The file is not a readable comic ZIP with image pages.')


def _convert_cbr(source: Path, destination: Path, folder: Path) -> None:
    """Convert a private copy of a standalone CBR, retaining member paths."""
    flags = ['-cfg-', '-p-']
    with source.open('rb') as archive:
        signature = archive.read(8)
        if not (signature.startswith(b'Rar!\x1a\x07\x00') or signature == b'Rar!\x1a\x07\x01\x00'):
            raise CompletedImportBlocked('The CBR is not a readable RAR archive.')
    listing = run_rar(['lt', *flags, str(source)])
    if listing.returncode == 3:  # RAR's documented checksum/damaged data exit code.
        raise _CorruptArchive('The CBR contains corrupt RAR headers or data.')
    if listing.returncode:
        raise CompletedImportBlocked('The CBR is not a readable RAR archive.')
    records: List[Dict[str, str]] = []
    for line in listing.stdout.splitlines():
        key, _, value = line.lstrip().partition(': ')
        if key == 'Name':
            records.append({key: value})
        elif records and key in ('Type', 'Size', 'Target', 'Flags'):
            records[-1][key] = value

    expected = {}
    names = set()
    total_size = 0
    if len(records) > _MAX_ARCHIVE_ENTRIES:
        raise CompletedImportBlocked('The CBR exceeds the verification limit.')
    for record in records:
        name = record['Name']
        path = PurePosixPath(name)
        if (not path.name or path.is_absolute() or '..' in path.parts
                or any(c in name for c in ('\\', ':')) or any(ord(c) < 32 for c in name)
                or path.as_posix().casefold() in names):
            raise CompletedImportBlocked('The CBR contains unsafe or duplicate member names.')
        names.add(path.as_posix().casefold())
        if 'Target' in record or 'encrypted' in record.get('Flags', '').lower():
            raise CompletedImportBlocked('The CBR contains linked or encrypted entries.')
        if record.get('Type') == 'Directory':
            continue
        if record.get('Type') != 'File' or not record.get('Size', '').isdigit():
            raise CompletedImportBlocked('The CBR contains unsupported or linked entries.')
        size = int(record['Size'])
        total_size += size
        expected[path] = size
    if total_size > _MAX_ARCHIVE_BYTES:
        raise CompletedImportBlocked('The CBR exceeds the verification limit.')
    if not any(n and p.suffix.lower() in FileConstants.IMAGE_EXTENSIONS for p, n in expected.items()):
        raise CompletedImportBlocked('The CBR does not contain comic pages.')

    pages = folder / 'contents'
    pages.mkdir()
    result = run_rar(['x', *flags, '-o-', '-ol-', '-oh-', str(source), str(pages) + '/'])
    if result.returncode == 3:
        raise _CorruptArchive('The CBR failed its checksum verification.')
    if result.returncode:
        raise CompletedImportBlocked('Could not extract or verify the CBR.')
    extracted = {}
    for path in pages.rglob('*'):
        info = path.lstat()
        if S_ISDIR(info.st_mode):
            continue
        if not S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise CompletedImportBlocked('The CBR contains unsafe extracted entries.')
        extracted[PurePosixPath(path.relative_to(pages).as_posix())] = info.st_size
    if extracted != expected:
        raise CompletedImportBlocked('The extracted CBR does not match its archive listing.')
    with ZipFile(destination, 'w', strict_timestamps=False) as comic:
        for name in sorted(expected):
            comic.write(pages / name, name.as_posix())
    with destination.open('rb+') as comic:
        fsync(comic.fileno())


def _completed_storage(download: SABnzbdDownload, status: Optional[Dict[str, Any]] = None) -> str:
    if download.state not in (DownloadState.IMPORTING_STATE, DownloadState.NEEDS_IMPORT_STATE):
        raise CompletedImportBlocked('Wait for SABnzbd to finish this download.')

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
    return storage


def review_completed_sab(download: SABnzbdDownload) -> Dict[str, Any]:
    storage = _completed_storage(download)
    try:
        output, _ = _completed_output(download.external_client.get_client_data(), storage)
        candidates = _archive_candidates(output)
        if len(candidates) > 1:
            return {'files': [{'name': path.name, 'size': info.st_size} for path, info in candidates],
                    'token': _candidate_token(download, candidates)}
        source, info = _single_archive(candidates)
    except (OSError, ValueError, RuntimeError):
        raise CompletedImportBlocked('Could not read the completed comic archive.') from None
    return {'name': source.name, 'token': _review_token(download, source, info)}


def completed_sab_cover(download, token):
    storage = _completed_storage(download)
    try:
        output, _ = _completed_output(download.external_client.get_client_data(), storage)
        candidates = _archive_candidates(output)
        if len(candidates) != 1:
            return None
        source, info = candidates[0]
        if token != _review_token(download, source, info):
            return None
        with _open_candidate(source, info) as stream:
            return comic_cover_thumbnail(stream)
    except (OSError, ValueError, RuntimeError):
        return None


def _candidate_token(download, candidates):
    return sha256(''.join(_review_token(download, path, info) for path, info in candidates).encode()).hexdigest()


def stage_completed_sab(download: SABnzbdDownload, token: str) -> str:
    """Move tracking to independent review rows without modifying SAB output."""
    storage = _completed_storage(download)
    try:
        output, _ = _completed_output(download.external_client.get_client_data(), storage)
        candidates = _archive_candidates(output)
        if len(candidates) < 2 or token != _candidate_token(download, candidates):
            raise CompletedImportBlocked('The completed files changed. Open Review Import again.')
        if sum(info.st_size for _, info in candidates) > Constants.COMIC_UPLOAD_MAX_BYTES:
            raise CompletedImportBlocked('The completed archives exceed the review size limit.')

        def handoff(cursor):
            if token != _candidate_token(download, _archive_candidates(output)):
                raise CompletedImportBlocked('The completed files changed during staging. Open Review Import again.')
            cursor.execute('''DELETE FROM download_queue WHERE id=? AND client_type='sabnzbd'
                AND external_client_id=? AND external_job_id=? AND needs_import=1''',
                           (download.id, download.external_client.id, download.external_id))
            if cursor.rowcount != 1:
                raise CompletedImportBlocked('The tracked queue entry changed. Open Review Import again.')

        with ExitStack() as stack:
            from werkzeug.datastructures import FileStorage
            files = [FileStorage(stack.enter_context(_open_candidate(path, info)), filename=path.name)
                     for path, info in candidates]
            return stage_comic_uploads(download.volume_id, files, completed_title=download.web_title or 'Completed Usenet download',
                                       on_staged=handoff)
    except BundleBusy as exc:
        raise CompletedImportBusy(str(exc)) from None
    except BundleBlocked as exc:
        raise CompletedImportBlocked(str(exc)) from None
    except (OSError, ValueError, RuntimeError):
        raise CompletedImportBlocked('Could not stage the completed files. No source files were removed.') from None


def import_completed_sab(download: SABnzbdDownload, *, confirmed_status: Optional[Dict[str, Any]] = None,
                         selection: Optional[Tuple[int, int, str]] = None) -> int:
    """Import a confidently matched or explicitly reviewed comic."""
    storage = _completed_storage(download, confirmed_status)
    try:
        return _copy_into_library(download, storage, selection)
    except ImportWriterBusy as exc:
        raise CompletedImportBusy(str(exc)) from None
    except FileExistsError:
        raise CompletedImportBlocked('A destination file already exists. Nothing was overwritten.') from None
    except (OSError, ValueError, RuntimeError):
        raise CompletedImportBlocked('Could not read or copy the comic. Check the completed folder and library permissions.') from None


def _file_identity(info: stat_result) -> Tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _review_token(download: SABnzbdDownload, source: Path, info: stat_result) -> str:
    return sha256(repr((download.id, download.external_client.id, download.external_id,
                        str(source), _file_identity(info))).encode()).hexdigest()


def _oneshot_matches(data, issues, release, comic):
    # Require explicit run year on the actual file; a numbered issue with the
    # same title alone may belong to an ongoing series or a different one-shot.
    if (len(issues) != 1 or comic['year'] != data.year or data.year is None
            or comic['special_version'] not in (None, SpecialVersion.ONE_SHOT)
            or comic['volume_number'] not in (None, data.volume_number)):
        return False

    number = issues[0].calculated_issue_number
    if (release['issue_number'] != number or comic['issue_number'] != number
            or release['year'] not in (None, data.year)
            or release['special_version'] not in (None, SpecialVersion.ONE_SHOT)
            or release['volume_number'] not in (None, data.volume_number)):
        return False
    alias = run_release_alias(data)
    return all(match_release_title(data.title, alias, item['series'], item['annual']) for item in (release, comic))


def archive_sab_history(download: SABnzbdDownload) -> None:
    """Best effort for an exact terminal job, after Kapowarr commits its removal."""
    try:
        cast(SABnzbd, download.external_client).archive_completed_history(download.external_id)
    except (ClientNotWorking, CredentialInvalid):
        LOGGER.warning('Download %s: could not archive its SAB history entry.', download.id)


def _remove_sab_source(download: SABnzbdDownload, storage: str, root: Optional[PurePosixPath],
                       output: Path, source: Path, original: stat_result, parent: stat_result) -> None:
    """Best effort after commit. Never recursively delete a SAB job's output."""
    try:
        if root is None:
            root = _completed_root(download.external_client.get_client_data())
        remote = _absolute_output(storage)
        current_parent = source.parent.lstat()
        if (root.anchor != '/' or not root.name or remote == root or not remote.is_relative_to(root)
                or source.resolve(strict=True) != source or _file_identity(source.lstat()) != _file_identity(original)
                or (current_parent.st_dev, current_parent.st_ino) != (parent.st_dev, parent.st_ino)):
            LOGGER.warning('Download %s: SAB cleanup skipped because the source could not be confirmed.', download.id)
            return
        source.unlink()
        # SAB sometimes reports the file inside a job directory, rather than the
        # directory. Never prune the category root or recurse into siblings.
        in_job_directory = output == source and remote.parent.parent == root
        if output == source.parent or in_job_directory:
            try:
                source.parent.rmdir()
            except OSError as exc:
                if exc.errno not in (ENOTEMPTY, EEXIST):
                    raise
    except (OSError, RuntimeError, CompletedImportBlocked, ClientNotWorking, CredentialInvalid):
        LOGGER.warning('Download %s: SAB output cleanup did not finish. Check the completed folder.', download.id)


def _copy_into_library(download: SABnzbdDownload, storage: str,
                       selection: Optional[Tuple[int, int, str]]) -> int:
    output, completed_root = _completed_output(download.external_client.get_client_data(), storage)
    candidates = _archive_candidates(output)
    if selection is None and any(marked_partial(path.name) for path, _ in candidates):
        raise CompletedImportBlocked(ONLY_IMPORT_REASON)
    source, original_stat = _single_archive(candidates)
    if selection is None and has_partial_members(source):
        raise CompletedImportBlocked(ONLY_IMPORT_REASON)
    volume = Volume(selection[0] if selection else download.volume_id)
    data = volume.get_data()
    run_issues = volume.get_issues(_skip_files=True)
    comic_year = None
    if selection:
        matches = [i for i in run_issues if i.id == selection[1]]
        if len(matches) != 1:
            raise CompletedImportBlocked('Choose an issue that belongs to the selected comic.')
        number = matches[0].calculated_issue_number
    elif download.force_match:
        number = download.covered_issues
        if not isinstance(number, float) or download.target_issue_id is None:
            raise CompletedImportBlocked('The issue selected for Force Download is no longer available.')
    else:
        release = parse_run_release(download.web_title or '', data)
        comic = parse_run_release(source.name, data)
        comic_year = comic['year']
        number = comic['issue_number']
        if data.special_version == SpecialVersion.ONE_SHOT:
            if (not _oneshot_matches(data, run_issues, release, comic)
                    or download.covered_issues not in (None, number)):
                raise CompletedImportBlocked('The comic filename does not unambiguously match the grabbed one-shot.')
        elif (data.special_version != SpecialVersion.NORMAL or comic['special_version'] is not None
                or not isinstance(number, (int, float))
                or release['issue_number'] != number
                or (download.covered_issues is not None and download.covered_issues != number)
                or not match_run_release_title(data, comic)
                or (comic['volume_number'] is not None and comic['volume_number'] != data.volume_number)):
            raise CompletedImportBlocked('The comic filename does not unambiguously match the grabbed issue.')
    def resolve_issue(catalog):
        issues = [i for i in catalog if i.calculated_issue_number == number]
        if selection or download.force_match:
            target = selection[1] if selection else download.target_issue_id
            return next((i for i in issues if i.id == target), None)
        if len(issues) > 1:
            # Both the grabbed release and the archive must identify the same year,
            # and the queue must carry the exact issue selected at search time.
            if download.target_issue_id is None or release['year'] != comic_year:
                return None
            exact = same_number_issue_for_year(issues, comic_year)
            return exact if exact is not None and exact.id == download.target_issue_id else None
        return issues[0] if len(issues) == 1 else None

    issue = resolve_issue(run_issues)
    if issue is None or (not selection and download.issue_id is not None and issue.id != download.issue_id):
        raise CompletedImportBlocked('The library does not contain exactly one matching issue.')
    cursor = get_db()
    if not selection and not download.force_match and not match_year(data.year, comic_year, extract_year_from_date(issue.date)):
        evidence = ImportRunEvidence(cursor, data, run_issues, download.web_title or '', number)
        if not evidence.accepts(issue, comic_year):
            raise CompletedImportBlocked('The comic year does not match the grabbed issue.')
    root_row = cursor.execute('SELECT folder FROM root_folders WHERE id=?', (data.root_folder,)).fetchone()
    root = Path(root_row[0]).resolve(strict=True)
    folder = Path(data.folder)
    if (not folder.is_absolute() or folder.resolve() != folder
            or folder == root or not _is_under(folder, root) or _is_under(source, root)):
        raise CompletedImportBlocked('The library folder must be inside its root and separate from SABnzbd.')
    _ensure_unoccupied(issue.id)
    folder.mkdir(parents=True, exist_ok=True)
    rename = bool(selection) or download.force_match or Settings().sv.rename_downloaded_files
    staged: Optional[Path] = None
    try:
        parent_stat = source.parent.stat()
        if selection and selection[2] != _review_token(download, source, original_stat):
            raise CompletedImportBlocked('The completed file changed. Open Review Import again.')
        if not S_ISREG(original_stat.st_mode) or original_stat.st_size > _MAX_ARCHIVE_BYTES:
            raise CompletedImportBlocked('The source is not a regular comic archive within the size limit.')
        with NamedTemporaryFile(dir=folder, prefix='.kapowarr-import-', delete=False) as temp:
            staged = Path(temp.name)
            with _open_candidate(source, original_stat) as original:
                copyfileobj(original, temp)
            temp.flush()
            fsync(temp.fileno())
        if _file_identity(source.lstat()) != _file_identity(original_stat):
            raise CompletedImportBlocked('The source changed during copying. Retry the import.')
        def cleanup() -> None:
            _remove_sab_source(download, storage, completed_root, output, source, original_stat, parent_stat)
            archive_sab_history(download)
        converted_7z = is_7z(staged)
        if converted_7z:
            with TemporaryDirectory(dir=folder, prefix='.kapowarr-import-') as work:
                archive = Path(work) / 'source.7z'
                staged.rename(archive)
                try:
                    repack_7z(archive, staged, budget=SevenZipBudget(_MAX_ARCHIVE_BYTES),
                              max_entries=_MAX_ARCHIVE_ENTRIES)
                except SevenZipBlocked as e:
                    raise CompletedImportBlocked(str(e)) from None
        elif source.suffix.lower() == '.cbr':
            with TemporaryDirectory(dir=folder, prefix='.kapowarr-import-') as work:
                workdir = Path(work)
                cbr = workdir / 'source.cbr'
                staged.rename(cbr)
                try:
                    _convert_cbr(cbr, staged, workdir)
                except _CorruptArchive as exc:
                    raise CompletedImportCorrupt(exc.message, issue.id, cleanup) from None
            with staged.open('rb') as converted:
                fsync(converted.fileno())
        try:
            _validate_archive(staged)
        except _CorruptArchive as exc:
            if source.suffix.lower() == '.cbr' or converted_7z:
                raise CompletedImportBlocked('The converted comic failed validation. The source was kept.') from None
            raise CompletedImportCorrupt(exc.message, issue.id, cleanup) from None

        tagged_binding = None
        if Settings().sv.write_comic_info:
            try:
                tagged_binding = (issue.comicvine_id, catalog_fields(data, issue))
                tag_staged_comic(staged, data, issue)
            except (MetadataBlocked, BadZipFile, RuntimeError, NotImplementedError) as exc:
                raise CompletedImportBlocked(f'Automatic ComicInfo tagging needs review: {exc}') from None

        # Serialize the final checks and bookkeeping, not the potentially long copy.
        begin_import_write(cursor)
        published = False
        try:
            current_volume = volume.get_data()
            if current_volume.folder != data.folder or folder.resolve() != folder:
                raise CompletedImportBlocked('The volume folder changed. Retry the import.')
            current_catalog = volume.get_issues(_skip_files=True)
            current_issue = resolve_issue(current_catalog)
            if current_issue is None or current_issue.id != issue.id or current_issue.date != issue.date:
                raise CompletedImportBlocked('The issue match changed during import. Review it again.')
            if tagged_binding is not None and (current_volume.comicvine_id != data.comicvine_id or
                    tagged_binding != (current_issue.comicvine_id, catalog_fields(current_volume, current_issue))):
                raise CompletedImportBlocked('The ComicInfo source metadata changed during import. Retry it.')
            _ensure_unoccupied(issue.id)
            stem = issue_import_stem(data, current_issue, source.stem, rename)
            if not stem or Path(stem).name != stem:
                raise CompletedImportBlocked('The issue naming format did not produce a plain filename.')
            destination = folder / (stem + '.cbz')
            if cursor.execute('SELECT id FROM files WHERE filepath=?', (str(destination),)).fetchone():
                raise FileExistsError(destination)
            link(staged, destination)  # Atomic publish; never overwrite another file.
            published = True
            if hasattr(os, 'O_DIRECTORY'):
                folder_fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    fsync(folder_fd)
                finally:
                    os.close(folder_fd)
            file_id = FilesDB.add_file(str(destination))
            repeated = sum(i.calculated_issue_number == number for i in current_catalog) > 1
            cursor.execute('INSERT INTO issues_files (file_id, issue_id, forced) VALUES (?, ?, ?)',
                           (file_id, issue.id, bool(selection or repeated)))
            PostProcessingContext(download).add_to_history(issue_id=issue.id, volume_id=volume.id)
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
        cleanup()
        return issue.id
    finally:
        if staged is not None:
            try:
                staged.unlink(missing_ok=True)
            except OSError:
                LOGGER.warning('Could not remove the temporary import file for download %s.', download.id)


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _ensure_unoccupied(issue_id: int) -> None:
    if get_db().execute('SELECT 1 FROM issues_files WHERE issue_id=? LIMIT 1', (issue_id,)).fetchone():
        raise CompletedImportBlocked('This issue already has a library file. Nothing was replaced.')
