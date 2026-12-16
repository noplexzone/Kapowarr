"""Read-only library audits and explicitly selected file maintenance."""

import os
from collections import Counter
from contextlib import ExitStack
from hashlib import sha256
from os import link, walk
from pathlib import Path
from shutil import copy2
from sqlite3 import Error as DatabaseError
from stat import S_ISREG
from tempfile import TemporaryDirectory
from uuid import uuid4
from zipfile import BadZipFile

from backend.base.definitions import FileConstants
from backend.base.logging import LOGGER
from backend.base.sevenzip import SEVEN_ZIP_EXTENSIONS
from backend.features.bundle_import import BundleBlocked, _prepare_comic
from backend.features.cover_preview import MAX_ARCHIVE_BYTES, comic_cover_thumbnail
from backend.implementations.converters import ConvertersManager
from backend.implementations.naming import preview_mass_rename
from backend.implementations.volumes import Volume
from backend.internals.db import commit, get_db
from backend.internals.settings import Settings

ACTIONS = ('convert', 'rename')
MAX_SELECTION_BYTES = 16 * 1024 * 1024
DUPLICATE_COVER_EXTENSIONS = {'.cbz', '.cbr', '.zip', '.rar'} | SEVEN_ZIP_EXTENSIONS


def _safe(path, folder):
    path = Path(path)
    try:
        return path != folder and path.is_relative_to(folder) and path.resolve() == path
    except (OSError, RuntimeError):
        return False


def _token(before, after):
    try:
        st = Path(before).stat()
    except OSError:
        return None
    return sha256(repr((before, after, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)).encode()).hexdigest()


def _proposals(action, volume_id, folder, linked):
    files = {p for p in linked if _safe(p, folder) and Path(p).is_file()}
    if not files:
        return
    if action == 'convert':
        pairs = ((p, c.new_filepath) for p in sorted(files)
                 if (c := ConvertersManager.select_converter(p, extract_ranges=False)))
    else:
        pairs = preview_mass_rename(volume_id, filepath_filter=sorted(files), keep_volume_folder=True)[0].items()
    for before, after in pairs:
        if (after and before != after and _safe(after, folder) and not Path(after).exists()
                and not get_db().execute('SELECT 1 FROM files WHERE filepath = ?', (after,)).fetchone()
                and (token := _token(before, after))):
            yield before, after, token


VOLUME_QUERY = '''SELECT v.id, v.title, v.folder, r.folder AS root
    FROM volumes v JOIN root_folders r ON r.id = v.root_folder'''


def _volumes():
    return get_db().execute(VOLUME_QUERY + ' ORDER BY v.title COLLATE NOCASE, v.id').fetchall()


def _publish_conversion(before, after, token):
    source = Path(before)
    with TemporaryDirectory(prefix='.health-', dir=source.parent) as directory:
        staged = Path(directory) / ('comic' + source.suffix)
        copy2(before, staged)
        if Path(after).suffix == '.cbz':
            converted = _prepare_comic(staged, None, convert_rar=True)
        else:
            converter = ConvertersManager.select_converter(str(staged), extract_ranges=False)
            converted = staged.with_suffix(Path(after).suffix)
            if (not converter or converter.new_filepath != str(converted)
                    or converter.perform_conversion() != [str(converted)] or not converted.is_file()):
                raise BundleBlocked('The converter did not produce the reviewed format.')
        if _token(before, after) != token:
            return False
        link(converted, after)
    return True


def _unlinked(volumes, linked):
    known = {Path(v['folder']): v for v in volumes}
    extensions = {ext.lower() for ext in FileConstants.CONTENT_EXTENSIONS}
    roots = [Path(row[0]) for row in get_db().execute('SELECT folder FROM root_folders')]
    rows, warnings = [], []
    for root in sorted(set(roots)):
        if not root.is_dir() or root.resolve() != root:
            warnings.append(str(root))
            continue
        outside = Counter()
        for parent, dirs, files in walk(root, onerror=lambda err: warnings.append(err.filename or str(root))):
            folder = Path(parent)
            dirs[:] = sorted(d for d in dirs if not d.startswith('.') and not (folder / d).is_symlink()
                             and folder / d not in roots)
            volume = next((known[d] for d in (folder, *folder.parents) if d in known), None)
            for name in sorted(files):
                path = folder / name
                if (name.startswith('.') or path.suffix.lower() not in extensions or str(path) in linked
                        or path.is_symlink() or not path.is_file()):
                    continue
                if volume:
                    rows.append(dict(volume_id=volume['id'], title=volume['title'], before=str(path)))
                elif folder == root:
                    rows.append(dict(before=str(path), root_file=True))
                else:
                    outside[str(root / folder.relative_to(root).parts[0])] += 1
        rows.extend(dict(before=folder, count=count) for folder, count in sorted(outside.items()))
    return rows, warnings


def _stat_key(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _duplicates(issue_id=None, *, include_stat=False):
    """Separate paths linked to the same catalog issue, not duplicate issue numbers across runs."""
    scope = 'WHERE issue_id = ?' if issue_id is not None else ''
    candidates = get_db().execute('''WITH overlap AS (
        SELECT issue_id FROM issues_files ''' + scope + ''' GROUP BY issue_id HAVING COUNT(*) > 1
    )
    SELECT i.id AS issue_id, i.issue_number, i.volume_id, v.title, v.year,
           v.folder, r.folder AS root, f.filepath, f.id AS file_id, p.file_id AS preferred_file_id,
           (SELECT COUNT(*) FROM issues_files c WHERE c.file_id = f.id) AS issue_count
    FROM overlap JOIN issues i ON i.id = overlap.issue_id
    JOIN volumes v ON v.id = i.volume_id JOIN root_folders r ON r.id = v.root_folder
    JOIN issues_files l ON l.issue_id = i.id JOIN files f ON f.id = l.file_id
    LEFT JOIN issue_preferred_files p ON p.issue_id = i.id

    ORDER BY v.title COLLATE NOCASE, v.year, v.id, i.calculated_issue_number, i.id, f.filepath''',
    (issue_id,) if issue_id is not None else ()).fetchall()
    groups, inspected, warnings = {}, {}, set()
    for item in candidates:
        path = Path(item['filepath'])
        folder = Path(item['folder'])
        key = (path, folder)
        if key not in inspected:
            try:
                if not _safe(folder, Path(item['root'])) or not _safe(path, folder):
                    raise OSError('Unsafe path')
                info = path.stat()
                if not S_ISREG(info.st_mode):
                    raise OSError('Not a regular file')
                inspected[key] = _stat_key(info)
            except OSError:
                inspected[key] = None
                warnings.add(str(path))
        info = inspected[key]
        if info is None:
            continue
        entry = groups.setdefault(item['issue_id'], {k: item[k] for k in
                                  ('issue_id', 'issue_number', 'volume_id', 'title', 'year')})
        entry.setdefault('files', []).append(dict(id=item['file_id'], path=str(path), size=info[2],
            issue_count=item['issue_count'], preferred=item['file_id'] == item['preferred_file_id'],
            cover=path.suffix.lower() in DUPLICATE_COVER_EXTENSIONS and info[2] <= MAX_ARCHIVE_BYTES,
            _stat=info))
    rows = []
    for entry in groups.values():
        files = entry['files']
        if len(files) < 2:
            continue
        snapshot = tuple((f['id'], f['path'], f['_stat'], f['issue_count'], f['preferred']) for f in files)
        if not include_stat:
            for f in files:
                del f['_stat']
        token = sha256(repr((entry['issue_id'], snapshot)).encode()).hexdigest()
        rows.append(dict(entry, before=files[0]['path'], token=token))
    return rows, sorted(warnings)


def _open_parent(path, stack):
    # Do not follow symlinks in any path component, even after the audit.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(path.anchor, flags)
    stack.callback(os.close, parent)
    for part in path.parts[1:-1]:
        parent = os.open(part, flags, dir_fd=parent)
        stack.callback(os.close, parent)
    return parent


def duplicate_cover(issue_id, file_id, token):
    rows, _ = _duplicates(issue_id, include_stat=True)
    if not rows or rows[0]['token'] != token:
        return None
    file = next((f for f in rows[0]['files'] if f['id'] == file_id and f['cover']), None)
    if not file:
        return None
    path = Path(file['path'])
    try:
        # Traverse using descriptors so replacing any parent with a symlink
        # between audit and open cannot redirect this read outside the library.
        with ExitStack() as stack:
            parent = _open_parent(path, stack)
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if (S_ISREG(info.st_mode) and info.st_size <= MAX_ARCHIVE_BYTES
                        and _stat_key(info) == file['_stat']):
                    return comic_cover_thumbnail(stream)
    except (OSError, RuntimeError):
        pass
    return None


def save_duplicate_preference(issue_id, file_id, token):
    """Save which linked file is listed first, without altering any binding or file."""
    cursor = get_db()
    cursor.execute('BEGIN IMMEDIATE')
    try:
        rows, _ = _duplicates(issue_id)
        if (not rows or rows[0]['token'] != token
                or not any(f['id'] == file_id for f in rows[0]['files'])):
            return None
        cursor = get_db()
        cursor.execute('''INSERT INTO issue_preferred_files (issue_id, file_id) VALUES (?, ?)
            ON CONFLICT (issue_id) DO UPDATE SET file_id = excluded.file_id''', (issue_id, file_id))
        result, _ = _duplicates(issue_id)
        if not result or not any(f['id'] == file_id and f['preferred'] for f in result[0]['files']):
            return None
        commit()
        return result[0]
    finally:
        if cursor.connection.in_transaction:
            cursor.connection.rollback()


def _duplicate_removal(issue_id, keep_id, remove_id=None):
    rows, _ = _duplicates(issue_id, include_stat=True)
    files = {f['id']: f for f in rows[0]['files']} if rows else {}
    if keep_id not in files or (remove_id is not None and (remove_id not in files or remove_id == keep_id)):
        raise BundleBlocked('The linked files changed. Refresh the scan and compare again.')
    keeper = files[keep_id]
    if not keeper['size'] or Path(keeper['path']).suffix.lower() not in DUPLICATE_COVER_EXTENSIONS:
        raise BundleBlocked('Choose a non-empty comic archive to keep.')
    cursor = get_db()
    coverage = {file_id: tuple(r[0] for r in cursor.execute(
        'SELECT issue_id FROM issues_files WHERE file_id = ? ORDER BY issue_id', (file_id,)))
        for file_id in files}
    keep_issues = set(coverage[keep_id])
    removals, protected = [], []
    for file_id, file in files.items():
        if file_id == keep_id or (remove_id is not None and file_id != remove_id):
            continue
        reason = None
        if cursor.execute('SELECT 1 FROM volume_files WHERE file_id = ?', (file_id,)).fetchone():
            reason = 'This file is also linked at volume level and cannot be removed here.'
        elif not keep_issues.issuperset(coverage[file_id]):
            reason = 'The chosen keeper does not cover every issue linked to this file.'
        if reason:
            if remove_id is not None:
                raise BundleBlocked(reason)
            protected.append(dict(id=file_id, path=file['path'], reason=reason))
        else:
            removals.append(file)
    comparison = rows[0]['token']
    reviewed = sha256(repr((comparison, keep_id, remove_id, coverage,
                            tuple(f['id'] for f in removals))).encode()).hexdigest()
    return comparison, reviewed, keeper, removals, protected


def preview_duplicate_removal(issue_id, keep_id, remove_id, token):
    comparison, reviewed, keeper, removals, protected = _duplicate_removal(issue_id, keep_id, remove_id)
    if token != comparison:
        raise BundleBlocked('The linked files changed. Refresh the scan and compare again.')
    if remove_id is not None:
        removed = removals[0]
        return dict(token=reviewed, keep=keeper['path'], remove=removed['path'], issue_count=removed['issue_count'])
    return dict(token=reviewed, keep=keeper['path'], protected=protected,
                removals=[dict(id=file['id'], path=file['path']) for file in removals])


def remove_duplicate(issue_id, keep_id, remove_id, token):
    """Remove only the reviewed set, with issue coverage retained by the keeper alone."""
    cursor = get_db()
    cursor.execute('BEGIN IMMEDIATE')
    try:
        _, reviewed, keeper, removals, _ = _duplicate_removal(issue_id, keep_id, remove_id)
        if token != reviewed or not removals:
            raise BundleBlocked('No reviewed removals are available. Refresh the scan and compare again.')
        with ExitStack() as stack:
            def open_reviewed(file):
                path = Path(file['path'])
                parent = _open_parent(path, stack)
                info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                if not S_ISREG(info.st_mode) or _stat_key(info) != file['_stat']:
                    raise BundleBlocked('The selected files changed. Refresh the scan and compare again.')
                return path, parent

            keep_path, keep_parent = open_reviewed(keeper)
            sources = [(file, *open_reviewed(file)) for file in removals]
            staged = []
            try:
                for file, path, parent in sources:
                    holding = '.health-remove-' + uuid4().hex
                    os.mkdir(holding, mode=0o700, dir_fd=parent)
                    staged.append((path, parent, holding, None))
                    quarantine = os.open(holding, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                    stack.callback(os.close, quarantine)
                    os.rename(path.name, path.name, src_dir_fd=parent, dst_dir_fd=quarantine)
                    staged[-1] = (path, parent, holding, quarantine)
                    held = os.stat(path.name, dir_fd=quarantine, follow_symlinks=False)
                    # Rename changes ctime (including on hard-linked copies).
                    if not S_ISREG(held.st_mode) or _stat_key(held)[:4] != file['_stat'][:4]:
                        raise BundleBlocked('A selected file changed during removal.')
                retained = os.stat(keep_path.name, dir_fd=keep_parent, follow_symlinks=False)
                if not S_ISREG(retained.st_mode) or _stat_key(retained)[:4] != keeper['_stat'][:4]:
                    raise BundleBlocked('The kept file changed during removal.')
                cursor.executemany('DELETE FROM files WHERE id = ?', [(file['id'],) for file in removals])
                cursor.execute('''INSERT INTO issue_preferred_files (issue_id, file_id) VALUES (?, ?)
                    ON CONFLICT (issue_id) DO UPDATE SET file_id = excluded.file_id''', (issue_id, keep_id))
                commit()
            except BaseException:
                for path, parent, holding, quarantine in reversed(staged):
                    try:
                        if quarantine is not None:
                            os.link(path.name, path.name, src_dir_fd=quarantine, dst_dir_fd=parent, follow_symlinks=False)
                            os.unlink(path.name, dir_fd=quarantine)
                        os.rmdir(holding, dir_fd=parent)
                    except OSError:
                        LOGGER.exception('Could not restore duplicate from %s/%s', path.parent, holding)
                raise
            cleanup_ok = True
            for path, parent, holding, quarantine in staged:
                try:
                    os.unlink(path.name, dir_fd=quarantine)
                    os.rmdir(holding, dir_fd=parent)
                except OSError:
                    LOGGER.exception('Could not finish duplicate removal cleanup: %s/%s', path.parent, holding)
                    cleanup_ok = False
            if not cleanup_ok:
                return dict(removed=False, message='The library links were removed, but disk cleanup did not finish. Check the logs.')
        message = 'Duplicate removed.' if len(removals) == 1 else f'{len(removals)} duplicates removed.'
        return dict(removed=True, message=f'{message} The selected copy was kept.')
    finally:
        if cursor.connection.in_transaction:
            cursor.connection.rollback()


def audit_library(action):
    if action == 'duplicates':
        rows, warnings = _duplicates()
        return dict(rows=rows, warnings=warnings, formats=[])
    volumes = _volumes()
    rows, warnings = [], []
    if action == 'unlinked':
        linked = {row[0] for row in get_db().execute('''SELECT filepath FROM files f
            WHERE EXISTS (SELECT 1 FROM issues_files WHERE file_id=f.id)
               OR EXISTS (SELECT 1 FROM volume_files WHERE file_id=f.id)''')}
        rows, warnings = _unlinked(volumes, linked)
    else:
        for v in volumes:
            folder = Path(v['folder'])
            if not folder.is_dir() or not _safe(folder, Path(v['root'])):
                continue
            linked = (f['filepath'] for f in Volume(v['id']).get_all_files())
            rows.extend(dict(volume_id=v['id'], title=v['title'], before=before, after=after, token=token)
                        for before, after, token in _proposals(action, v['id'], folder, linked))
    return dict(rows=rows, warnings=warnings, formats=list(Settings().sv.format_preference))


def _linked_file_id(before, volume_id):
    row = get_db().execute('''SELECT f.id FROM files f WHERE f.filepath = ? AND (
        EXISTS (SELECT 1 FROM issues_files l JOIN issues i ON i.id = l.issue_id
                WHERE l.file_id = f.id AND i.volume_id = ?)
        OR EXISTS (SELECT 1 FROM volume_files l WHERE l.file_id = f.id AND l.volume_id = ?))''',
        (before, volume_id, volume_id)).fetchone()
    return row[0] if row else None


def _apply(action, before, after, token, volume_id, folder):
    cursor = get_db()
    file_id = _linked_file_id(before, volume_id)
    if (not file_id or not _safe(before, folder) or not _safe(after, folder)
            or _token(before, after) != token or Path(after).exists() or Path(after).is_symlink()):
        return 'skipped', 'The file or destination changed after review.'

    published = False
    try:
        if action == 'convert':
            if not _publish_conversion(before, after, token):
                return 'skipped', 'The source changed during conversion.'
        else:
            Path(after).parent.mkdir(parents=True, exist_ok=True)
            link(before, after)  # Never overwrite a destination that appeared after review.
        published = True
        if _linked_file_id(before, volume_id) != file_id:
            raise OSError('File link changed during maintenance')
        cursor.execute('UPDATE files SET filepath=?, size=? WHERE id=? AND filepath=?',
                       (after, Path(after).stat().st_size, file_id, before))
        if cursor.rowcount != 1:
            raise OSError('File record changed during maintenance')
        commit()
    except (OSError, ValueError, RuntimeError, BundleBlocked, BadZipFile, DatabaseError) as exc:
        cursor.connection.rollback()
        if published:
            try:
                Path(after).unlink()
            except OSError:
                LOGGER.exception('Could not remove uncommitted output: %s', after)
        LOGGER.exception('Unable to %s library file: %s', action, before)
        return 'failed', str(exc) if isinstance(exc, BundleBlocked) else 'Could not update this file. Check the logs for details.'

    try:
        Path(before).unlink()
    except OSError:
        LOGGER.exception('Could not remove old library file: %s', before)
        return 'updated', 'Updated and linked, but the original could not be removed.'
    return 'updated', ''


def maintain_library(action, selection):
    """Revalidate selected files and yield a result for each, preserving bindings."""
    volumes = {}
    names = {}
    for item in selection:
        volume_id, before, token = item['volume_id'], item['before'], item['token']
        if volume_id not in volumes:
            volume = get_db().execute(VOLUME_QUERY + ' WHERE v.id = ?', (volume_id,)).fetchone()
            folder = Path(volume['folder']) if volume else None
            volumes[volume_id] = folder if folder and folder.is_dir() and _safe(folder, Path(volume['root'])) else None

        folder = volumes[volume_id]
        candidate = None
        if folder is not None and _linked_file_id(before, volume_id):
            if action == 'convert':
                candidate = next(((after, stamp) for _, after, stamp in
                                  _proposals(action, volume_id, folder, (before,))), None)
            else:
                # Naming collisions depend on all files in this series, not the whole library.
                if volume_id not in names:
                    linked = (f['filepath'] for f in Volume(volume_id).get_all_files())
                    names[volume_id] = {source: (after, stamp) for source, after, stamp in
                                        _proposals(action, volume_id, folder, linked)}
                candidate = names[volume_id].get(before)
        if candidate is None or candidate[1] != token:
            yield dict(token=token, before=before, status='skipped',
                       message='No longer matches the reviewed change. Refresh the scan before retrying.')
            continue
        after = candidate[0]
        status, message = _apply(action, before, after, token, volume_id, folder)
        yield dict(token=token, before=before, after=after, status=status, message=message)
