"""Stage issue packs outside the library; resolve each issue independently."""
from collections import Counter, defaultdict
from datetime import date
from hashlib import sha256
from json import dumps, loads
import os
from os import fsync, link
from pathlib import Path, PurePosixPath
from re import compile, IGNORECASE
from shutil import copyfileobj, rmtree
from stat import S_ISLNK, S_ISREG
from tempfile import NamedTemporaryFile, mkdtemp
from uuid import uuid4
from zipfile import BadZipFile, ZipFile, is_zipfile
from zlib import error as ZlibError

from backend.base.definitions import Constants, FileConstants, FileDate, SpecialVersion
from backend.base.file_extraction import extract_filename_data
from backend.base.files import set_file_date
from backend.base.helpers import run_rar
from backend.base.logging import LOGGER
from backend.base.partial_release import ONLY_IMPORT_REASON, marked_partial
from backend.base.sevenzip import (SEVEN_ZIP_EXTENSIONS, SevenZipBlocked, SevenZipBudget,
                                  is_7z, repack_7z)
from backend.features.comic_metadata import MetadataBlocked, catalog_fields, tag_staged_comic
from backend.features.cover_preview import MAX_ARCHIVE_BYTES, comic_cover_thumbnail
from backend.features.import_matching import (ImportRunEvidence, ReviewRecommendations, comic_info_confirms_run,
                                              is_scoped_review_scan, review_issue_number)
from backend.implementations.matching import match_release_title
from backend.implementations.naming import issue_import_stem
from backend.implementations.volumes import Volume
from backend.internals.db import ImportWriterBusy, begin_import_write, commit, get_db
from backend.internals.db_models import FilesDB
from backend.internals.settings import Settings

EXTENSIONS = {'.zip', '.cbz', '.rar', '.cbr'} | SEVEN_ZIP_EXTENSIONS
MAX_BYTES = 4 * 1024**3
MAX_MEMBERS = 2000
UPLOAD_EXTENSIONS = {'.cbz', '.cbr'}
_COVER_ONLY = compile(r'\bcovers?[\s_-]+only\b', IGNORECASE)
_MANUAL_SERIES_REASON = 'Choose an issue before importing.'
_BULK_MATCHED_REASON = 'Matched in the selected volume. Review and import.'
_BULK_UNMATCHED_REASON = 'No unique issue match in the selected volume. Choose an issue before importing.'


class BundleBlocked(Exception):
    pass


class BundleBusy(BundleBlocked):
    pass


def _begin_publish(cursor):
    try:
        begin_import_write(cursor)
    except ImportWriterBusy as exc:
        raise BundleBusy(str(exc)) from None


def _source_identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _stage_root():
    db_path = get_db().execute('PRAGMA database_list').fetchone()[2]
    return Path(db_path).resolve().parent / 'bundle-imports'


def _member_name(name):
    path = PurePosixPath(name)
    if (path.is_absolute() or '..' in path.parts or '\\' in name
            or not path.name or any(ord(ch) < 32 for ch in name)):
        raise BundleBlocked('The archive contains an unsafe member name.')
    return path.name


def _rar_members(source):
    listing = run_rar(['lt', '-p-', str(source)])
    if listing.returncode:
        raise BundleBlocked('Could not list the RAR archive.')
    records = []
    for line in listing.stdout.splitlines():
        key, _, value = line.strip().partition(': ')
        if key == 'Name':
            records.append({key: value})
        elif records and key in ('Type', 'Size', 'Target', 'Flags'):
            records[-1][key] = value
    names = []
    size = 0
    for record in records:
        name = _member_name(record['Name'])
        if record.get('Type') == 'Directory':
            continue
        if (record.get('Type') != 'File' or not record.get('Size', '').isdigit()
                or 'Target' in record or 'encrypted' in record.get('Flags', '').lower()):
            raise BundleBlocked('The RAR archive contains unsupported members.')
        names.append(name)
        size += int(record['Size'])
    if (not names or len(records) > MAX_MEMBERS or size > MAX_BYTES
            or len(set(n.casefold() for n in names)) != len(names)):
        raise BundleBlocked('The RAR archive is empty, exceeds the import limits, or contains overlapping entries.')
    return names


def _rar_extract(source, folder):
    names = _rar_members(source)
    result = run_rar(['e', '-p-', '-o-', '-ol-', '-oh-', str(source), str(folder) + '/'])
    files = list(folder.iterdir())
    if (result.returncode or {p.name for p in files} != set(names)
            or any(not S_ISREG(p.lstat().st_mode) for p in files)):
        raise BundleBlocked('Could not safely extract the RAR archive.')
    if sum(p.stat().st_size for p in files) > MAX_BYTES:
        raise BundleBlocked('The RAR archive exceeds the import limit.')


def _prepare_comic(path, seven_zip_budget, *, convert_rar=None):
    if is_zipfile(path):
        with ZipFile(path) as comic:
            entries = comic.infolist()
            if (len(entries) > MAX_MEMBERS or sum(i.file_size for i in entries) > MAX_BYTES
                    or not any(not i.is_dir() and Path(i.filename).suffix.lower() in FileConstants.IMAGE_EXTENSIONS
                               for i in entries)
                    or any(S_ISLNK(i.external_attr >> 16) or i.flag_bits & 1 for i in entries)):
                raise BundleBlocked('A bundle member is not a supported comic ZIP.')
            for i in entries:
                _member_name(i.filename)
            if comic.testzip() is not None:
                raise BundleBlocked('A comic failed its archive integrity check.')
        target = path.with_suffix('.cbz')
        path.rename(target)
        return target

    if is_7z(path):
        target = path.with_suffix('.cbz')
        repack_7z(path, target, budget=seven_zip_budget, max_entries=MAX_MEMBERS)
        path.unlink()
        return target

    if not _is_rar(path):
        raise BundleBlocked('A bundle member is not a supported comic archive.')
    if convert_rar is None:
        convert_rar = next(iter(Settings().sv.format_preference), None) == 'cbz'
    if not convert_rar:
        target = path.with_suffix('.cbr')
        names = _rar_members(path)
        if (not any(Path(n).suffix.lower() in FileConstants.IMAGE_EXTENSIONS for n in names)
                or run_rar(['t', '-p-', str(path)]).returncode):
            raise BundleBlocked('A comic failed its RAR integrity check.')
        path.rename(target)
        return target
    # Convert without entering the library or colliding with an existing CBZ.
    folder = Path(mkdtemp(dir=path.parent))
    try:
        _rar_extract(path, folder)
        pages = sorted(p for p in folder.iterdir() if p.suffix.lower() in FileConstants.IMAGE_EXTENSIONS)
        if not pages:
            raise BundleBlocked('A bundle member did not contain comic pages.')
        with ZipFile(path.with_suffix('.cbz'), 'w') as comic:
            for p in sorted(folder.iterdir()):
                comic.write(p, p.name)
        path.unlink()
        return path.with_suffix('.cbz')
    finally:
        rmtree(folder)


def _is_rar(path):
    with path.open('rb') as f:
        return f.read(6) == b'Rar!\x1a\x07'


def _match(name, volume, issues, covered, *, allow_cover_year=False, evidence=None, uploaded_comic=None):
    data = extract_filename_data(name, assume_volume_number=False, fix_year=True)
    n = data['issue_number']
    if (not isinstance(n, (int, float)) or data['special_version'] is not None
            or not match_release_title(volume.title, volume.alt_title, data['series'], data['annual'])
            or data['volume_number'] not in (None, volume.volume_number)
            or (isinstance(covered, tuple) and not covered[0] <= n <= covered[1])
            or (not isinstance(covered, tuple) and covered is not None and n != covered)):
        return None
    matches = [i for i in issues if i.calculated_issue_number == n]
    if len(matches) != 1:
        return None
    issue = matches[0]
    # A release may use the series' start year or the issue's publication year.
    year = int(issue.date[:4]) if issue.date and issue.date[:4].isdigit() else None
    if data['year'] is not None and data['year'] not in (volume.year, year):
        # A November/December on-sale issue can carry the next year's cover date.
        try:
            day = date.fromisoformat(issue.date)
        except (TypeError, ValueError):
            day = None
        if not ((allow_cover_year and day and day.month >= 11 and data['year'] == day.year + 1)
                or (evidence is not None and evidence.accepts(issue, data['year']))
                or (not issue.date and uploaded_comic is not None
                    and comic_info_confirms_run(uploaded_comic, volume, n, data['year']))):
            return None
    return issue.id


def stage_comic_uploads(volume_id, files, *, completed_title=None, on_staged=None):
    """Validate and stage copies for explicit Queue review."""
    completed = completed_title is not None
    extensions = EXTENSIONS if completed else UPLOAD_EXTENSIONS
    if not 0 < len(files) <= Constants.COMIC_UPLOAD_MAX_FILES:
        raise BundleBlocked(f'Select between 1 and {Constants.COMIC_UPLOAD_MAX_FILES} comic files.')
    names = [file.filename or '' for file in files]
    if any(not name or len(name.encode('utf-8')) > 255 or _member_name(name) != name
           or Path(name).suffix.lower() not in extensions for name in names):
        raise BundleBlocked('A completed file has an unsupported name or extension.' if completed else
                            'Only plain .cbz and .cbr filenames are accepted.')

    volume = Volume(volume_id)
    data = volume.get_data()
    issues = volume.get_issues(_skip_files=True)
    settings = Settings().sv
    convert = settings.convert and next(iter(settings.format_preference), None) == 'cbz'
    root = _stage_root()
    root.mkdir(mode=0o700, exist_ok=True)
    if root.is_symlink():
        raise BundleBlocked('The import staging directory must not be a symlink.')
    folder = Path(mkdtemp(prefix='pack-sab-review-' if completed else 'pack-upload-', dir=root))
    cursor = get_db()
    staged = False
    rows = []
    remaining = Constants.COMIC_UPLOAD_MAX_BYTES
    seven_zip_budget = SevenZipBudget(remaining) if completed else None
    try:
        for name, file in zip(names, files):
            path = folder / (uuid4().hex + '.part')
            with path.open('xb') as output:
                while chunk := file.stream.read(1024**2):
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise BundleBlocked(f'Uploads are limited to {Constants.COMIC_UPLOAD_MAX_GIB} GiB per batch.')
                    output.write(chunk)
                output.flush()
                fsync(output.fileno())

            # Do not treat archives with unreadable content as merely unmatched.
            issue = None
            try:
                if not completed and not (is_zipfile(path) or _is_rar(path)):
                    raise BundleBlocked('This file is not a readable ZIP or RAR comic archive.')
                path = _prepare_comic(path, seven_zip_budget, convert_rar=convert)
            except (BundleBlocked, SevenZipBlocked, BadZipFile, RuntimeError, EOFError, ZlibError) as e:
                reason = str(e) if isinstance(e, (BundleBlocked, SevenZipBlocked)) else 'Could not verify this comic archive.'
            else:
                if not completed and not _COVER_ONLY.search(Path(name).stem):
                    issue = (issues[0].id if len(files) == len(issues) == 1 else
                             _match(name, data, issues, None, allow_cover_year=True, uploaded_comic=path))
                reason = (_BULK_UNMATCHED_REASON if completed else
                          'Ready for manual import.' if issue is not None else 'No unambiguous issue match.')
            rows.append([volume_id, completed_title if completed else data.title, name, issue, str(path.relative_to(root)), reason])

        _begin_publish(cursor)
        counts = Counter(row[3] for row in rows if row[3] is not None)
        for row in rows:
            if row[3] is not None and counts[row[3]] > 1:
                row[3] = None
                row[5] = 'Multiple uploaded files matched the same issue. Choose which file to import.'
            elif row[3] is not None and _existing(cursor, row[3]):
                row[5] = 'An issue file already exists.'
        cursor.executemany('''INSERT INTO bundle_imports(volume_id, title, name, issue_id, staged_path, reason)
                              VALUES (?, ?, ?, ?, ?, ?)''', rows)
        if on_staged is not None:
            on_staged(cursor)
        cursor.connection.commit()
        staged = True
        return _review_group(folder.name)
    finally:
        if not staged:
            cursor.connection.rollback()
            rmtree(folder)


def stage_bundle(source, volume_id, covered, title, on_staged=lambda: None):
    """Return staged IDs, or None for an ordinary archive. No library writes."""
    source = Path(source)
    if not source.is_file():
        return None
    volume = Volume(volume_id)
    data = volume.get_data()
    issues = volume.get_issues(_skip_files=True)
    evidence = ImportRunEvidence(get_db(), data, issues, title, covered)
    root = _stage_root()
    root.mkdir(mode=0o700, exist_ok=True)
    if root.is_symlink():
        raise BundleBlocked('The bundle staging directory must not be a symlink.')
    folder = Path(mkdtemp(prefix='pack-', dir=root))
    rows = []
    staged = False
    skipped = False
    skip_covers = Settings().sv.discard_cover_only_downloads
    seven_zip_budget = SevenZipBudget(MAX_BYTES)

    def add(name, stream):
        path = folder / (uuid4().hex + '.part')
        with path.open('xb') as output:
            copyfileobj(stream, output)
            output.flush()
            fsync(output.fileno())
        cover = bool(_COVER_ONLY.search(Path(name).stem))
        issue = (_match(name, data, issues, covered, allow_cover_year=True, evidence=evidence)
                 if data.special_version == SpecialVersion.NORMAL and not marked_partial(name) else None)
        error = ''
        try:
            path = _prepare_comic(path, seven_zip_budget)
        except (BundleBlocked, SevenZipBlocked, BadZipFile, RuntimeError, NotImplementedError) as e:
            error = str(e) if isinstance(e, (BundleBlocked, SevenZipBlocked)) else 'Could not verify this comic archive.'
        rows.append([volume_id, title, name, issue, str(path.relative_to(root)),
                     error or ('Marked cover-only in the filename.' if cover else
                               ONLY_IMPORT_REASON if marked_partial(name) else '')])

    normalized = None
    try:
        if is_7z(source):
            normalized = folder / 'outer.zip'
            try:
                repack_7z(source, normalized, budget=SevenZipBudget(MAX_BYTES),
                          max_entries=MAX_MEMBERS, require_pages=False)
            except SevenZipBlocked as e:
                raise BundleBlocked(str(e)) from None
        if normalized is not None or is_zipfile(source):
            with ZipFile(normalized or source) as archive:
                members = [m for m in archive.infolist() if not m.is_dir()
                           and PurePosixPath(m.filename).suffix.lower() in EXTENSIONS]
                if not members:
                    if normalized is None:
                        return None
                    if not any(m.file_size and PurePosixPath(m.filename).suffix.lower()
                               in FileConstants.IMAGE_EXTENSIONS for m in archive.infolist()):
                        raise BundleBlocked('The 7z download contains neither comic archives nor comic pages.')
                    if skip_covers and _COVER_ONLY.search(source.stem):
                        skipped = True
                    else:
                        with normalized.open('rb') as stream:
                            add(source.name, stream)
                if (len(members) > MAX_MEMBERS or sum(m.file_size for m in members) > MAX_BYTES
                        or any(S_ISLNK(m.external_attr >> 16) or m.flag_bits & 1 for m in members)):
                    raise BundleBlocked('Bundle exceeds the import limits or contains linked/encrypted files.')
                for m in members:
                    name = _member_name(m.filename)
                    if skip_covers and _COVER_ONLY.search(Path(name).stem):
                        skipped = True
                        continue
                    with archive.open(m) as stream:
                        add(name, stream)
        elif _is_rar(source):
            listing = run_rar(['lb', '-p-', str(source)])
            if listing.returncode or not any(PurePosixPath(n).suffix.lower() in EXTENSIONS
                                            for n in listing.stdout.splitlines()):
                return None
            extracted = folder / 'extract'
            extracted.mkdir()
            try:
                _rar_extract(source, extracted)
                for path in sorted(extracted.iterdir()):
                    if path.suffix.lower() in EXTENSIONS:
                        if skip_covers and _COVER_ONLY.search(path.stem):
                            skipped = True
                            continue
                        with path.open('rb') as stream:
                            add(path.name, stream)
            finally:
                rmtree(extracted)
        if normalized is not None:
            normalized.unlink()
        if not rows and not skipped:
            return None
        if not rows:
            folder.rmdir()
        counts = Counter(row[3] for row in rows)
        cursor = get_db()
        ids = []
        for row in rows:
            if not row[5]:
                if row[3] is None:
                    row[5] = 'No unambiguous issue match.'
                elif counts[row[3]] > 1:
                    # A user can explicitly select one, but none should win by archive order.
                    row[5] = 'More than one downloaded file matches this issue.'
                elif _existing(cursor, row[3]):
                    row[5] = 'An issue file already exists.'
            cursor.execute('''INSERT INTO bundle_imports(volume_id, title, name, issue_id, staged_path, reason)
                              VALUES (?, ?, ?, ?, ?, ?)''', row)
            ids.append(cursor.lastrowid)
        on_staged()
        commit()
        staged = True
        return ids
    finally:
        # A failed staging pass must not leave partial database rows or files.
        if not staged:
            if rows or skipped:
                get_db().connection.rollback()
            if folder.exists():
                rmtree(folder)


def _existing(cursor, issue_id):
    return [tuple(row) for row in cursor.execute('''SELECT f.id, f.filepath FROM files f
        JOIN issues_files b ON b.file_id=f.id WHERE b.issue_id=? ORDER BY f.id''', (issue_id,))]


def _signature(existing, row):
    def identity(p):
        try:
            s = Path(p).lstat()
            return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_mode
        except FileNotFoundError:
            return None
    return sha256(dumps([row['staged_path'], row['volume_id'], row['issue_id'],
                         [(i, p, identity(p)) for i, p in existing]]).encode()).hexdigest()


def pending_bundle_count():
    rows = get_db().execute('SELECT staged_path FROM bundle_imports').fetchall()
    return len({PurePosixPath(row['staged_path']).parent for row in rows})


def _review_group(folder):
    return sha256(str(folder).encode()).hexdigest()


def _is_completed_review(folder):
    return folder.name.startswith('pack-sab-review-')


def _can_recommend(row):
    # Revisit previously unmatched scan names only for the exact selected run.
    return (row['issue_id'] is None
            and (row['reason'] != _BULK_UNMATCHED_REASON or is_scoped_review_scan(row['name']))
            and row['staged_path'].endswith(('.cbz', '.cbr'))
            and not _COVER_ONLY.search(Path(row['name']).stem))


class _QueueRecommendations(ReviewRecommendations):
    def __init__(self, cursor, rows=None):
        super().__init__(cursor)
        self.rows = rows
        self.claims = None
        self.guarded_issues = set()
        self.claim_by_row = {}

    def candidate(self, row):
        return self.for_file(row['name'], row['volume_id'], restrict_volume=row['reason'] == _MANUAL_SERIES_REASON)

    def has_guarded_conflict(self, issue_id):
        if self.claims is None:
            rows = self.rows if self.rows is not None else self.cursor.execute('SELECT * FROM bundle_imports').fetchall()
            self.claims = Counter()
            for row in rows:
                candidate = self.candidate(row) if _can_recommend(row) else None
                if (issue := (candidate or row)['issue_id']) is not None:
                    self.claims[issue] += 1
                    self.claim_by_row[row['id']] = issue
                    if row['reason'] == _BULK_MATCHED_REASON or (candidate and candidate.get('guard_competing_copies')):
                        self.guarded_issues.add(issue)
        return issue_id in self.guarded_issues and self.claims[issue_id] > 1


def _review_target(row, recommender):
    if not _can_recommend(row):
        return None
    recommendations = recommender()
    target = recommendations.candidate(row)
    if target and target.get('guard_competing_copies') and (
            recommendations.has_guarded_conflict(target['issue_id'])
            or _existing(recommendations.cursor, target['issue_id'])):
        return None
    return target


def _review_token(existing, row, target):
    if target is None:
        return _signature(existing, row)
    # Bind the pending row as well as the displayed match and replacement snapshot.
    matched = dict(row, volume_id=target['volume_id'], issue_id=target['issue_id'])
    return sha256(dumps([_signature([], row), row['reason'], _signature(existing, matched)]).encode()).hexdigest()


def pending_bundle_imports():
    cursor = get_db()
    rows = cursor.execute('''SELECT b.*, i.issue_number, v.title AS volume_title, v.year AS volume_year FROM bundle_imports b
        LEFT JOIN issues i ON i.id=b.issue_id LEFT JOIN volumes v ON v.id=b.volume_id
        ORDER BY b.id''').fetchall()
    result = []
    recommender = None

    def get_recommender():
        nonlocal recommender
        if recommender is None:
            recommender = _QueueRecommendations(cursor, rows)
        return recommender

    # Build the conflict index before rendering any saved match that precedes its alternate.
    targets = [_review_target(row, get_recommender) for row in rows]
    if bulk_match := next((row for row in rows if row['reason'] == _BULK_MATCHED_REASON), None):
        get_recommender().has_guarded_conflict(bulk_match['issue_id'])
    for row, target in zip(rows, targets):
        match = target or row
        existing = _existing(cursor, match['issue_id'])
        competing_copy = bool(recommender and recommender.claims is not None
                              and recommender.has_guarded_conflict(recommender.claim_by_row.get(row['id'])))
        folder = PurePosixPath(row['staged_path']).parent
        verified = row['staged_path'].endswith(('.cbz', '.cbr'))
        completed = _is_completed_review(folder)
        result.append(dict(id=row['id'], group=_review_group(folder), uploaded=folder.name.startswith('pack-upload-'),
                           completed_review=completed,
                           volume_id=match['volume_id'], volume_title=match['volume_title'],
                           volume_year=match['volume_year'],
                           title=row['title'], name=row['name'],
                           issue_id=match['issue_id'], issue_number=match['issue_number'],
                           verified=verified,
                           competing_copy=competing_copy,
                           existing=[Path(p).name for _, p in existing],
                           token=_review_token(existing, row, target), reason=(None if target else row['reason']) or
                           ('An issue file already exists.' if existing else 'Ready for manual import.'),
                           can_import=match['issue_number'] is not None and verified and not (completed and existing)))
    return result


def _stage_path(row):
    root = _stage_root()
    path = root / row['staged_path']
    if (root.is_symlink() or path.resolve() != path or path.parent.parent != root
            or not path.parent.name.startswith('pack-')):
        raise BundleBlocked('The staged comic path is no longer valid.')
    return path


def staged_cover(entry_id):
    if not 0 < entry_id < 2**63:
        return None
    row = get_db().execute('SELECT staged_path FROM bundle_imports WHERE id=?', (entry_id,)).fetchone()
    if row is None:
        return None
    try:
        source = _stage_path(row)
        if source.suffix not in ('.cbz', '.cbr') or not S_ISREG(source.lstat().st_mode):
            return None
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        with os.fdopen(os.open(source, flags), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if S_ISREG(info.st_mode) and info.st_size <= MAX_ARCHIVE_BYTES:
                return comic_cover_thumbnail(stream)
    except (BundleBlocked, OSError, RuntimeError):
        return None
    return None


def _editable_review_row(cursor, entry_id, token, recommender):
    row = cursor.execute('SELECT * FROM bundle_imports WHERE id=?', (entry_id,)).fetchone()
    if row is None:
        raise BundleBlocked('This review changed. Refresh the queue and try again.')
    target = _review_target(row, recommender)
    if token != _review_token(_existing(cursor, (target or row)['issue_id']), row, target):
        raise BundleBlocked('This review changed. Refresh the queue and try again.')
    source = _stage_path(row)
    if source.suffix not in ('.cbz', '.cbr') or not source.is_file() or source.with_suffix('.publish').exists():
        raise BundleBlocked('There is no verified comic available to match.')
    return row


def match_bundle_import(entry_id, volume_id, issue_id, token):
    cursor = get_db()
    _begin_publish(cursor)
    try:
        _editable_review_row(cursor, entry_id, token, lambda: _QueueRecommendations(cursor))
        if not cursor.execute('SELECT 1 FROM volumes WHERE id=?', (volume_id,)).fetchone():
            raise BundleBlocked('The selected series is no longer in the library.')
        if issue_id is not None and not cursor.execute(
                'SELECT 1 FROM issues WHERE id=? AND volume_id=?', (issue_id, volume_id)).fetchone():
            raise BundleBlocked('The selected issue does not belong to that series.')
        # An edited row must stay manual even across a restart.
        reason = 'Manually matched. Review and import.' if issue_id is not None else _MANUAL_SERIES_REASON
        cursor.execute('UPDATE bundle_imports SET volume_id=?, issue_id=?, reason=? WHERE id=?',
                       (volume_id, issue_id, reason, entry_id))
        cursor.connection.commit()
    except BaseException:
        cursor.connection.rollback()
        raise


def rematch_bundle_volume(volume_id, entries):
    """Update only the reviewed files, atomically, without importing any."""
    cursor = get_db()
    _begin_publish(cursor)
    try:
        volume = cursor.execute('SELECT title FROM volumes WHERE id=?', (volume_id,)).fetchone()
        if volume is None:
            raise BundleBlocked('The selected volume is no longer in the library.')
        by_number = defaultdict(list)
        for issue_id, number in cursor.execute(
                'SELECT id, calculated_issue_number FROM issues WHERE volume_id=?', (volume_id,)):
            by_number[number].append(issue_id)
        recommender = None

        def get_recommender():
            nonlocal recommender
            if recommender is None:
                recommender = _QueueRecommendations(cursor)
            return recommender

        updates = []
        for entry_id, token in entries:
            row = _editable_review_row(cursor, entry_id, token, get_recommender)
            name = row['name']
            issue_id = None
            if not _COVER_ONLY.search(Path(name).stem):
                if is_scoped_review_scan(name):
                    target = get_recommender().for_file(name, volume_id, restrict_volume=True)
                    if target:
                        issue_id = target['issue_id']
                else:
                    candidates = by_number.get(review_issue_number(name, volume[0]), ())
                    if len(candidates) == 1:
                        issue_id = candidates[0]
            reason = _BULK_MATCHED_REASON if issue_id is not None else _BULK_UNMATCHED_REASON
            updates.append((volume_id, issue_id, reason, entry_id))
        cursor.executemany('UPDATE bundle_imports SET volume_id=?, issue_id=?, reason=? WHERE id=?', updates)
        cursor.connection.commit()
    except BaseException:
        cursor.connection.rollback()
        raise


def _recover_publish(journal):
    data = loads(journal.read_text())
    destination, temp = (Path(data[key]) for key in ('destination', 'temp'))
    backups = [(Path(original), Path(backup)) for original, backup in data['backups']]
    if get_db().execute('SELECT 1 FROM bundle_imports WHERE id=?', (data['id'],)).fetchone():
        # The DB transaction didn't commit. Only remove our own published inode.
        if temp.exists() and destination.exists() and destination.samefile(temp):
            destination.unlink()
        for original, backup in reversed(backups):
            if backup.exists():
                if not original.exists():
                    link(backup, original)
                if not original.samefile(backup):
                    raise BundleBlocked('An original path now contains a different file; the backup was retained.')
                backup.unlink()
    else:
        for _, backup in backups:
            backup.unlink(missing_ok=True)
        journal.with_suffix('.' + data['extension']).unlink(missing_ok=True)
    temp.unlink(missing_ok=True)
    journal.unlink()


def recover_bundle_imports():
    root = _stage_root()
    if root.is_symlink():
        return
    for journal in root.glob('pack-*/*.publish'):
        if journal.resolve() != journal:
            continue
        try:
            _recover_publish(journal)
        except (BundleBlocked, OSError, ValueError, KeyError) as e:
            LOGGER.warning('Could not recover bundle import %s: %s', journal, e)


def resolve_bundle_import(entry_id, action, token=None):
    cursor = get_db()
    journal = None
    temp = None
    acquired = False
    try:
        row = cursor.execute('SELECT * FROM bundle_imports WHERE id=?', (entry_id,)).fetchone()
        if row is None:
            raise BundleBlocked('This file is no longer awaiting review.')
        if action == 'auto' and marked_partial(row['name']):
            raise BundleBlocked(ONLY_IMPORT_REASON)
        source = _stage_path(row)
        journal_path = source.with_suffix('.publish')
        if journal_path.exists():
            raise BundleBlocked('This import has an unresolved recovery backup. Nothing was replaced.')
        original_row = tuple(row)
        if action != 'discard':
            target = _review_target(row, lambda: _QueueRecommendations(cursor)) if action == 'import' else None
            existing = _existing(cursor, (target or row)['issue_id'])
            if existing and _is_completed_review(source.parent):
                raise BundleBlocked('This issue already has a library file. Nothing was replaced.')
            if action == 'auto' and (existing or row['reason']):
                return False
            if action == 'import' and token != _review_token(existing, row, target):
                raise BundleBlocked('The match or existing files changed. Refresh the queue and review again.')
            reviewed_row = row
            if target is not None:
                row = dict(row, volume_id=target['volume_id'], issue_id=target['issue_id'])
            issue = cursor.execute('SELECT calculated_issue_number, date FROM issues WHERE id=? AND volume_id=?',
                                   (row['issue_id'], row['volume_id'])).fetchone()
            if issue is None or source.suffix not in ('.cbz', '.cbr') or not source.is_file():
                raise BundleBlocked('There is no verified comic and matching issue to import.')
            data = Volume(row['volume_id']).get_data()
            root = Path(cursor.execute('SELECT folder FROM root_folders WHERE id=?', (data.root_folder,)).fetchone()[0]).resolve(strict=True)
            folder = Path(data.folder)
            if folder == root or not folder.is_relative_to(root) or folder.resolve() != folder:
                raise BundleBlocked('The volume folder is not safely inside its library root.')
            folder.mkdir(parents=True, exist_ok=True)
            original_source = _source_identity(source.stat())
            with NamedTemporaryFile(dir=folder, prefix='.bundle-new-', delete=False) as f:
                temp = Path(f.name)
                with source.open('rb') as incoming:
                    copyfileobj(incoming, f)
                f.flush()
                fsync(f.fileno())
            tagged_binding = None
            if Settings().sv.write_comic_info and source.suffix == '.cbz':
                selected = Volume(row['volume_id']).get_issue(row['issue_id']).get_data()
                try:
                    tagged_binding = (selected.comicvine_id, catalog_fields(data, selected))
                    tag_staged_comic(temp, data, selected)
                except (MetadataBlocked, BadZipFile, RuntimeError, NotImplementedError, ZlibError) as exc:
                    raise BundleBlocked(f'Automatic ComicInfo tagging needs review: {exc}') from None
            _begin_publish(cursor)
            acquired = True
            current = cursor.execute('SELECT * FROM bundle_imports WHERE id=?', (entry_id,)).fetchone()
            current_folder = cursor.execute('SELECT v.folder, v.root_folder, r.folder FROM volumes v '
                                            'JOIN root_folders r ON r.id=v.root_folder WHERE v.id=?',
                                            (row['volume_id'],)).fetchone()
            current_issue = cursor.execute('SELECT calculated_issue_number, date FROM issues WHERE id=? AND volume_id=?',
                                           (row['issue_id'], row['volume_id'])).fetchone()
            if (current is None or tuple(current) != original_row or journal_path.exists()
                    or _stage_path(current) != source or _source_identity(source.stat()) != original_source
                    or folder.resolve() != folder or current_folder is None
                    or tuple(current_folder)[:2] != (str(folder), data.root_folder)
                    or Path(current_folder[2]).resolve(strict=True) != root
                    or current_issue is None or tuple(current_issue) != tuple(issue)
                    or _existing(cursor, row['issue_id']) != existing):
                raise BundleBlocked('The staged file or its destination changed. Refresh the queue and review again.')
            if target is not None and target != _review_target(current, lambda: _QueueRecommendations(cursor)):
                raise BundleBlocked('The suggested match changed. Refresh the queue and review again.')
            selected_issue = Volume(row['volume_id']).get_issue(row['issue_id']).get_data()
            if tagged_binding is not None:
                current_volume = Volume(row['volume_id']).get_data()
                if (current_volume.comicvine_id != data.comicvine_id or tagged_binding !=
                        (selected_issue.comicvine_id, catalog_fields(current_volume, selected_issue))):
                    raise BundleBlocked('The ComicInfo source metadata changed during import. Retry it.')
            stem = issue_import_stem(data, selected_issue, Path(row['name']).stem, Settings().sv.rename_downloaded_files)
            if not stem or Path(stem).name != stem:
                raise BundleBlocked('The naming format did not produce a plain filename.')
            destination = folder / (stem + source.suffix)
            paths = {Path(p) for _, p in existing}
            for ext in EXTENSIONS:
                p = folder / (stem + ext)
                if p not in paths and (p.exists() or p.is_symlink() or cursor.execute(
                        'SELECT 1 FROM files WHERE filepath=?', (str(p),)).fetchone()):
                    raise BundleBlocked('The destination is occupied by a file not assigned to this issue.')
            # A file added outside Kapowarr may not have been picked up by a scan yet.
            if folder.exists():
                candidates = Volume(row['volume_id']).get_issues(_skip_files=True)
                release = extract_filename_data(row['title'], assume_volume_number=False, fix_year=True)
                evidence = ImportRunEvidence(cursor, data, candidates, row['title'], release['issue_number'])
                for p in folder.rglob('*'):
                    if (p not in paths and p.suffix.lower() in EXTENSIONS and p.is_file()
                            and _match(p.name, data, candidates, issue[0], allow_cover_year=True,
                                       evidence=evidence) == row['issue_id']):
                        raise BundleBlocked('Another comic file matches this issue. Scan the volume before replacing it.')
            for file_id, p in existing:
                p = Path(p)
                if (not p.is_relative_to(folder) or p.resolve() != p or not p.is_file()
                        or cursor.execute('SELECT count(*) FROM issues_files WHERE file_id=?', (file_id,)).fetchone()[0] != 1
                        or cursor.execute('SELECT 1 FROM volume_files WHERE file_id=?', (file_id,)).fetchone()):
                    raise BundleBlocked('An existing file is missing, unsafe, or shared with another issue. Nothing was replaced.')
            if action == 'import' and token != _review_token(existing, reviewed_row, target):
                raise BundleBlocked('The existing files changed while preparing the import. Review again.')
            settings = Settings().sv
            temp.chmod((int(settings.chmod_folder, 8) & 0o666) if settings.chmod_folder else 0o644)
            if settings.change_file_date != FileDate.NONE and issue[1]:
                set_file_date(str(temp), issue[1])
            backups = [(Path(p), Path(p).parent / ('.bundle-replaced-' + uuid4().hex + '.bak'))
                       for _, p in existing]
            with NamedTemporaryFile(mode='w', dir=source.parent, delete=False) as f:
                try:
                    f.write(dumps(dict(id=entry_id, destination=str(destination), temp=str(temp),
                                       extension=source.suffix[1:], backups=[(str(p), str(b)) for p, b in backups])))
                    f.flush()
                    fsync(f.fileno())
                    link(f.name, journal_path)
                    journal = journal_path
                finally:
                    Path(f.name).unlink()
            for (file_id, _), (p, backup) in zip(existing, backups):
                p.rename(backup)
                cursor.execute('DELETE FROM issues_files WHERE file_id=?', (file_id,))
                cursor.execute('DELETE FROM files WHERE id=?', (file_id,))
            link(temp, destination)
            file_id = FilesDB.add_file(str(destination))
            cursor.execute('INSERT INTO issues_files (file_id, issue_id, forced) VALUES (?, ?, 1)',
                           (file_id, row['issue_id']))
        else:
            _begin_publish(cursor)
            acquired = True
            current = cursor.execute('SELECT * FROM bundle_imports WHERE id=?', (entry_id,)).fetchone()
            if current is None or tuple(current) != original_row or journal_path.exists():
                raise BundleBlocked('The staged file changed. Refresh the queue and review again.')
        cursor.execute('DELETE FROM bundle_imports WHERE id=?', (entry_id,))
        cursor.connection.commit()
    except BaseException:
        if acquired:
            cursor.connection.rollback()
        if journal is not None:
            _recover_publish(journal)
        elif temp is not None:
            temp.unlink(missing_ok=True)
        raise
    # Once the new file and its DB binding are committed, clean up only exact paths.
    try:
        if journal is not None:
            _recover_publish(journal)
        else:
            source.unlink(missing_ok=True)
    except OSError:
        LOGGER.warning('Could not remove resolved bundle import artifacts for %s', entry_id)
    try:
        source.parent.rmdir()
    except OSError:
        pass  # Other members may still be waiting in the same staging directory.
    return True


def auto_import_bundle(ids):
    for entry_id in ids:
        try:
            resolve_bundle_import(entry_id, 'auto')
        except (BundleBlocked, OSError, ValueError) as e:
            LOGGER.warning('Bundle import %s left for review: %s', entry_id, e)
            if isinstance(e, BundleBlocked) and not isinstance(e, BundleBusy):
                get_db().execute("UPDATE bundle_imports SET reason=? WHERE id=? AND reason=''", (str(e), entry_id))
                commit()
