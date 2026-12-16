"""Review exact scanner-credit matches and build downloadable CBZs, without library writes."""
import os
from contextlib import ExitStack, contextmanager
from copy import copy
from hashlib import sha256
from pathlib import Path, PurePosixPath, PureWindowsPath
from re import split
from stat import S_IFDIR, S_IFMT, S_IFREG, S_ISREG
from tempfile import TemporaryFile
from threading import BoundedSemaphore
from xml.etree import ElementTree
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile, _EndRecData
from zlib import error as ZlibError

from PIL import Image

from backend.features.cover_preview import (FORMATS, MAX_ARCHIVE_BYTES, MAX_ENTRIES,
                                            MAX_PAGE_BYTES, MAX_SCAN_BYTES, page_thumbnail)
from backend.features.library_health import _open_parent, _safe, _stat_key
from backend.internals.db import get_db

REFERENCES = frozenset({  # Xero (1997), issues #1 and #4. Confirm visually in the UI.
    'f1a33daa04960d4024635c5d0589dfc2c5486c6b5f14f63791dde808ad9a4c96',
    'cccdbe30b1b7a5d757c1e4e07f63126d1c3e019e8bb7d062532573a90a4cfd1a',
})
PAGE_SIZE = 12
MAX_CREDIT_PAGES = 16
_SLOT = BoundedSemaphore(1)


class CreditReviewBlocked(ValueError):
    pass


_FAILURES = (BadZipFile, OSError, ValueError, RuntimeError, EOFError, ZlibError,
             ElementTree.ParseError, Image.DecompressionBombError)


@contextmanager
def credit_work():
    if not _SLOT.acquire(blocking=False):
        raise CreditReviewBlocked('A scanner-credit request is already running. Try again shortly.')
    try:
        yield
    finally:
        _SLOT.release()


_FILES = '''SELECT DISTINCT f.id, f.filepath, v.folder, r.folder AS root
    FROM volumes v JOIN root_folders r ON r.id = v.root_folder
    JOIN issues i ON i.volume_id = v.id JOIN issues_files l ON l.issue_id = i.id
    JOIN files f ON f.id = l.file_id
    WHERE v.id = ? AND substr(lower(f.filepath), -4) = '.cbz' '''


def credit_series(query):
    return [dict(row) for row in get_db().execute('''SELECT id, title, year FROM volumes v
        WHERE instr(lower(v.title), lower(?)) > 0 AND EXISTS (
            SELECT 1 FROM issues i JOIN issues_files l ON l.issue_id = i.id
            JOIN files f ON f.id = l.file_id WHERE i.volume_id = v.id
            AND substr(lower(f.filepath), -4) = '.cbz')
        ORDER BY v.title COLLATE NOCASE, v.year, v.id LIMIT 30''', (query,))]


def metadata_preview_page(volume_id, after):
    from backend.features.comic_metadata import MetadataBlocked, preview_metadata
    from backend.implementations.volumes import Volume

    volume = Volume(volume_id)
    data = volume.get_data()
    issues = {issue.id: issue for issue in volume.get_issues(_skip_files=True)}
    candidates = get_db().execute(_FILES + 'AND f.id > ? ORDER BY f.id LIMIT 21',
                                  (volume_id, after)).fetchall()
    results = []
    with credit_work():
        for row in candidates[:20]:
            linked = get_db().execute('SELECT issue_id FROM issues_files WHERE file_id = ? LIMIT 2',
                                      (row['id'],)).fetchall()
            result = {'name': Path(row['filepath']).name}
            try:
                if len(linked) != 1 or linked[0][0] not in issues:
                    raise MetadataBlocked('Archive is not linked to exactly one issue in this series.')
                issue = issues[linked[0][0]]
                result.update(issue_number=issue.issue_number, issue_cv_id=issue.comicvine_id)
                with _open_cbz(row) as (archive, _):
                    _members(archive)
                    preview = preview_metadata(archive, data, issue)
                result.update(preview)
            except (MetadataBlocked, CreditReviewBlocked) as error:
                result.update(status='held', reason=str(error))
            except _FAILURES + (NotImplementedError,):
                result.update(status='held', reason='Archive could not be safely read.')
            results.append(result)
    return {'series_cv_id': data.comicvine_id, 'files': results,
            'after': candidates[19]['id'] if len(candidates) > 20 else None}


def _members(archive):
    members = archive.infolist()
    if len(members) > MAX_ENTRIES or sum(item.file_size for item in members) > MAX_SCAN_BYTES:
        raise CreditReviewBlocked('Archive exceeds review limits.')
    names = set()
    for item in members:
        name = item.orig_filename
        canonical = name.rstrip('/').casefold()
        if (name != item.filename or len(name) > 1024 or '\\' in name or PureWindowsPath(name).drive
                or any(p in {'', '.', '..'} for p in name.rstrip('/').split('/'))
                or any(ord(c) < 32 for c in name) or item.flag_bits & 1
                or item.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
                or S_IFMT(item.external_attr >> 16) not in (0, S_IFDIR if item.is_dir() else S_IFREG)
                or (item.is_dir() and item.file_size) or canonical in names):
            raise CreditReviewBlocked('Archive has an unsafe, unsupported, or duplicate member.')
        names.add(canonical)
    return members


def _metadata_safe(archive, members):
    for item in members:
        if PurePosixPath(item.filename).name.casefold() != 'comicinfo.xml':
            continue
        if not 0 < item.file_size <= 256 * 1024:
            raise CreditReviewBlocked('ComicInfo.xml needs manual review.')
        data = archive.read(item)
        if b'<!' in data or b'\0' in data:
            raise CreditReviewBlocked('ComicInfo.xml needs manual review.')
        root = ElementTree.fromstring(data)
        if any(tag.tag.rsplit('}', 1)[-1].casefold() in {'pages', 'pagecount'} for tag in root.iter()):
            raise CreditReviewBlocked('ComicInfo.xml contains page indexes or counts. No copy was made.')


def _page_key(item):
    path = PurePosixPath(item.filename)
    if (item.is_dir() or path.suffix[1:].lower() not in FORMATS
            or any(p.startswith('.') or p.casefold() == '__macosx' for p in path.parts)):
        return None
    return tuple((len(p.lstrip('0')), p.lstrip('0')) if i % 2 else p
                 for i, p in enumerate(split(r'([0-9]+)', item.filename.casefold())))


def _digest(archive, member, output=None):
    result = sha256()
    with archive.open(member) as source:
        for block in iter(lambda: source.read(128 * 1024), b''):
            result.update(block)
            if output is not None:
                output.write(block)
    return result.hexdigest()


@contextmanager
def _open_cbz(row):
    path, folder, root = (Path(row[k]) for k in ('filepath', 'folder', 'root'))
    if not path.is_absolute() or not _safe(folder, root) or not _safe(path, folder):
        raise CreditReviewBlocked('Archive is not inside the registered series folder.')
    with ExitStack() as stack:
        parent = _open_parent(path, stack)
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(fd)
            if not S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_ARCHIVE_BYTES:
                raise CreditReviewBlocked('Archive is not a bounded regular CBZ.')
            before = _stat_key(info)
            # Bound central-directory allocation before ZipFile constructs entry objects.
            # These are the ZIP EOCD fields (disk, start disk, counts, size, offset).
            end = _EndRecData(stream)
            if (not end or end[1] or end[2] or end[3] != end[4] or end[4] > MAX_ENTRIES
                    or not 0 <= end[5] <= 512 * 1024 or not 0 <= end[6] <= info.st_size):
                raise CreditReviewBlocked('Invalid ZIP directory or archive exceeds review limits.')
            with ZipFile(stream) as archive:
                yield archive, before
            if (before != _stat_key(os.fstat(fd))
                    or before != _stat_key(path.lstat())):
                raise CreditReviewBlocked('Archive changed during review. Scan again.')


def _review(archive, row, identity, references):
    members = _members(archive)
    images = [(key, item) for item in members if (key := _page_key(item)) is not None]
    images.sort(key=lambda entry: entry[0])
    if not images or any(not 0 < item.file_size <= MAX_PAGE_BYTES for _, item in images):
        raise CreditReviewBlocked('Archive contains no reviewable pages, or a page exceeds review limits.')
    removed, retained = [], None
    for _, item in images:
        if _digest(archive, item) in references:
            removed.append(item)
        elif retained is None:
            retained = item
    if removed:
        if not retained or len(removed) > MAX_CREDIT_PAGES:
            raise CreditReviewBlocked('No pages would remain, or too many pages matched for manual review.')
        _metadata_safe(archive, members)
    filenames = [item.filename for item in removed]
    token = sha256(repr((row['id'], row['filepath'], identity, sorted(references), filenames)).encode()).hexdigest()
    return filenames, retained, token


def scan_credit_page(volume_id, after, references):
    candidates = get_db().execute(_FILES + 'AND f.id > ? ORDER BY f.id LIMIT ?',
                                  (volume_id, after, PAGE_SIZE + 1)).fetchall()
    rows = []
    with credit_work():
        for row in candidates[:PAGE_SIZE]:
            result = dict(id=row['id'], name=Path(row['filepath']).name)
            try:
                with _open_cbz(row) as (archive, identity):
                    removed, first, token = _review(archive, row, identity, references)
                result.update(remove=removed, first_retained=first.filename,
                              token=token if removed else None)
            except _FAILURES as error:
                result['held'] = str(error) if isinstance(error, CreditReviewBlocked) else 'Archive could not be safely read.'
            rows.append(result)
    return dict(rows=rows, next=rows[-1]['id'] if len(candidates) > PAGE_SIZE else None)


def reviewed_credit_file(volume_id, file_id, references, token, page=None):
    row = get_db().execute(_FILES + 'AND f.id = ?', (volume_id, file_id)).fetchone()
    if not row:
        raise CreditReviewBlocked('The reviewed CBZ is no longer linked. Scan again.')
    output = None
    try:
        with credit_work(), _open_cbz(row) as (archive, identity):
            removed, first, current = _review(archive, row, identity, references)
            if not removed or current != token:
                raise CreditReviewBlocked('The reviewed CBZ changed. Scan again.')
            if page is not None:
                if not 0 <= page <= len(removed):
                    raise CreditReviewBlocked('Page is not part of this review.')
                name = removed[page] if page < len(removed) else first.filename
                image = page_thumbnail(name, archive.read(name))
            else:
                output = TemporaryFile()
                names = set(removed)
                expected = []
                with ZipFile(output, 'w') as cleaned:
                    cleaned.comment = archive.comment
                    for item in archive.infolist():
                        if item.filename not in names:
                            with cleaned.open(copy(item), 'w') as target:
                                expected.append((item.filename, _digest(archive, item, target)))
                with ZipFile(output) as check:
                    actual = [(item.filename, _digest(check, item)) for item in check.infolist()]
                    if actual != expected:
                        raise CreditReviewBlocked('Cleaned CBZ failed verification.')
                output.seek(0)
        if page is not None:
            return image
        return output, Path(row['filepath']).stem + ' (cleaned).cbz'
    except BaseException as error:
        if output is not None:
            output.close()
        if isinstance(error, _FAILURES) and not isinstance(error, CreditReviewBlocked):
            raise CreditReviewBlocked('Archive could not be safely read or exported.') from error
        raise
