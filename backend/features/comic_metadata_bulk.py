"""Audit and normalize registered comics without changing paths or issue bindings."""
import os
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
from sqlite3 import DatabaseError
from stat import S_IMODE
from types import SimpleNamespace
from uuid import uuid4

from backend.base.logging import LOGGER
from backend.features.comic_metadata import MetadataBlocked, SourceMemberCRCError, _proposal, write_comic_zip
from backend.features.library_health import _open_parent, _stat_key
from backend.features.scan_credits import (CreditReviewBlocked, _FAILURES, _members, _open_cbz, _page_key,
                                           credit_work)
from backend.internals.db import get_db

PAGE_SIZE = 100
_ARCHIVE_SUFFIXES = ('.cbz', '.cbr', '.zip', '.rar', '.cb7', '.cbt', '.pdf', '.tar', '.7z')
_ARCHIVES = ' OR '.join(f"substr(lower(f.filepath), -{len(suffix)}) = '{suffix}'"
                        for suffix in _ARCHIVE_SUFFIXES)
_ROWS = '''SELECT f.id, f.filepath, v.id AS volume_id, v.folder, r.folder AS root,
    v.comicvine_id AS series_cv, v.title AS series_title, v.year, v.publisher, v.volume_number,
    i.id AS issue_id, i.comicvine_id AS issue_cv, i.title AS issue_title, i.issue_number, i.date,
    EXISTS (SELECT 1 FROM issues_files l WHERE l.file_id = f.id AND l.issue_id <> i.id) AS shared,
    EXISTS (SELECT 1 FROM volume_files l WHERE l.file_id = f.id) AS volume_file
    FROM files f
    LEFT JOIN issues i ON i.id = (SELECT l.issue_id FROM issues_files l
                                  WHERE l.file_id = f.id ORDER BY l.issue_id LIMIT 1)
    LEFT JOIN volumes v ON v.id = i.volume_id
    LEFT JOIN root_folders r ON r.id = v.root_folder
'''


def _identity(row):
    if Path(row['filepath']).suffix.lower() != '.cbz':
        raise MetadataBlocked('Only CBZ is supported. Convert separately before tagging.')
    if not row['issue_id'] or not row['root'] or not row['folder'] or row['shared'] or row['volume_file']:
        raise MetadataBlocked('Archive is not linked exclusively to one issue in one series.')
    volume = SimpleNamespace(id=row['volume_id'], comicvine_id=row['series_cv'], title=row['series_title'],
                             year=row['year'], publisher=row['publisher'], volume_number=row['volume_number'] or 0)
    issue = SimpleNamespace(id=row['issue_id'], volume_id=volume.id, comicvine_id=row['issue_cv'],
                            title=row['issue_title'], issue_number=row['issue_number'], date=row['date'])
    return volume, issue


def _review(archive, stamp, row, volume, issue):
    if os.fstat(archive.fp.fileno()).st_nlink != 1:
        raise MetadataBlocked('Hard-linked archives need review.')
    members = _members(archive)
    if any(not member.is_dir() and Path(member.filename).suffix.lower() in _ARCHIVE_SUFFIXES
           for member in members):
        raise MetadataBlocked('Archive contains another book or archive.')
    if not any(member.file_size and _page_key(member) is not None for member in members):
        raise MetadataBlocked('Archive contains no readable page entries.')
    info, body, changes = _proposal(archive, volume, issue, repair_verified_number=True)
    token = sha256(repr((tuple(row), stamp, sha256(body).hexdigest())).encode()).hexdigest()
    return info, body, changes, token


def audit_comic_metadata(after, through):
    cursor = get_db()
    if through is None:
        through = cursor.execute('SELECT coalesce(max(id), 0) FROM files').fetchone()[0]
    rows = cursor.execute(_ROWS + f'WHERE f.id > ? AND f.id <= ? AND ({_ARCHIVES}) ORDER BY f.id LIMIT ?',
                          (after, through, PAGE_SIZE + 1)).fetchall()
    results = []
    # Only inspect ZIP directories and ComicInfo here; never read page payloads during audit.
    with credit_work():
        for row in rows[:PAGE_SIZE]:
            result = dict(id=str(row['id']), name=Path(row['filepath']).name, series=row['series_title'])
            try:
                volume, issue = _identity(row)
                with _open_cbz(row) as (archive, stamp):
                    info, _, changes, token = _review(archive, stamp, row, volume, issue)
                result.update(status=('missing' if info is None else 'different') if changes else 'current')
                if changes:
                    result.update(changes=changes, token=token)
            except (MetadataBlocked, CreditReviewBlocked) as exc:
                result.update(status='held', reason=str(exc))
            except _FAILURES + (NotImplementedError,):
                result.update(status='held', reason='Archive could not be safely reviewed.')
            results.append(result)
    return dict(files=results, through=str(through), after=str(rows[PAGE_SIZE - 1]['id']) if len(rows) > PAGE_SIZE else None)


class ArchiveOwnershipBlocked(MetadataBlocked):
    pass


def _copy_attributes(source, dest):
    info = os.fstat(source)
    owner = os.fstat(dest)
    if (info.st_uid, info.st_gid) != (owner.st_uid, owner.st_gid):
        try:
            os.fchown(dest, info.st_uid, info.st_gid)
        except PermissionError:
            LOGGER.exception('Cannot preserve archive ownership during metadata rewrite')
            raise ArchiveOwnershipBlocked('Kapowarr cannot preserve this archive’s owner or group. No tags were written.') from None
    os.fchmod(dest, S_IMODE(info.st_mode))
    for name in os.listxattr(source):
        os.setxattr(dest, name, os.getxattr(source, name))


def _apply(row, token, cursor):
    volume, issue = _identity(row)
    path = Path(row['filepath'])
    with ExitStack() as stack:
        # Let the bounded reader validate the path before opening it for staging.
        with _open_cbz(row) as (archive, stamp):
            info, body, changes, reviewed = _review(archive, stamp, row, volume, issue)
            if not changes or reviewed != token:
                raise MetadataBlocked('The archive, catalog metadata or issue binding changed. Review again.')
            parent = _open_parent(path, stack)
            if _stat_key(os.stat(path.name, dir_fd=parent, follow_symlinks=False)) != stamp:
                raise MetadataBlocked('The archive changed. Review again.')
            name = f'.comicinfo-{uuid4().hex}.tmp'
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
            stack.callback(_remove_stage, name, parent)
            with os.fdopen(fd, 'wb') as staged:
                write_comic_zip(archive, staged, info, body)
                _copy_attributes(archive.fp.fileno(), staged.fileno())
                os.fsync(staged.fileno())
                size = os.fstat(staged.fileno()).st_size

        # Block concurrent catalog writers only during the recheck and atomic publication.
        cursor.execute('BEGIN IMMEDIATE')
        published = False
        try:
            current = cursor.execute(_ROWS + 'WHERE f.id = ?', (row['id'],)).fetchone()
            if (current is None or tuple(current) != tuple(row)
                    or _stat_key(os.stat(path.name, dir_fd=parent, follow_symlinks=False)) != stamp
                    or _stat_key(path.lstat()) != stamp):
                raise MetadataBlocked('The file or issue binding changed during preparation. Review again.')
            cursor.execute('UPDATE files SET size = ? WHERE id = ?', (size, row['id']))
            os.replace(name, path.name, src_dir_fd=parent, dst_dir_fd=parent)
            published = True
            cursor.connection.commit()
        except BaseException:
            cursor.connection.rollback()
            if published:
                LOGGER.exception('ComicInfo was written but the file size could not be recorded')
                return 'updated', 'Tags written, but the recorded file size could not be updated. Check the log.'
            raise
    return 'updated', ''


def _remove_stage(name, parent):
    try:
        os.unlink(name, dir_fd=parent)
    except FileNotFoundError:
        pass


def maintain_comic_metadata(selection):
    cursor = get_db()
    for item in selection:
        row = cursor.execute(_ROWS + 'WHERE f.id = ?', (item['file_id'],)).fetchone()
        if row is None:
            status, message = 'skipped', 'File record no longer exists.'
        else:
            try:
                status, message = _apply(row, item['token'], cursor)
            except SourceMemberCRCError:
                status, message = 'held', 'Source archive member failed its ZIP checksum. No tags were written.'
            except ArchiveOwnershipBlocked as exc:
                status, message = 'failed', str(exc)
            except (MetadataBlocked, CreditReviewBlocked) as exc:
                status, message = 'skipped', str(exc)
            except _FAILURES + (DatabaseError, NotImplementedError):
                LOGGER.exception('Could not tag library file ID %s', row['id'])
                status, message = 'failed', 'Could not safely update this archive. Check the log.'
        yield dict(file_id=item['file_id'], token=item['token'],
                   before=Path(row['filepath']).name if row else str(item['file_id']),
                   status=status, message=message)
