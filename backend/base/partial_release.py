"""Identify files labeled as excerpts before automatic library publication."""
from pathlib import Path
from re import IGNORECASE, compile
from zipfile import ZipFile, is_zipfile

from backend.base.definitions import FileConstants
from backend.base.helpers import run_rar
from backend.base.sevenzip import SEVEN_ZIP_EXTENSIONS, is_7z


ONLY_IMPORT_REASON = 'Automatic import blocked: filename contains the word ONLY.'
_ONLY = compile(r'(?<![^\W_])only(?![^\W_])', IGNORECASE)
_ARCHIVES = frozenset(FileConstants.CONTAINER_EXTENSIONS) | SEVEN_ZIP_EXTENSIONS


def marked_partial(name: str) -> bool:
    # Underscores, hyphens and dots are filename separators, not word characters.
    basename = name.replace('\\', '/').rsplit('/', 1)[-1]
    return bool(_ONLY.search(basename))


def _partial_member(name: str) -> bool:
    return Path(name).suffix.lower() in _ARCHIVES and marked_partial(name)


def has_partial_members(source: Path) -> bool:
    """Look at comic filenames in a pack, not the names of individual page images."""
    if is_zipfile(source):
        with ZipFile(source) as archive:
            return any(not entry.is_dir() and _partial_member(entry.filename)
                       for entry in archive.infolist())
    if is_7z(source):
        try:
            from libarchive import file_reader
            from libarchive.exception import ArchiveError
        except ImportError as exc:
            raise ValueError('7z filename inspection requires libarchive.') from exc
        try:
            with file_reader(str(source), format_name='7zip', filter_name='none') as archive:
                return any(entry.isreg and _partial_member(entry.pathname) for entry in archive)
        except ArchiveError as exc:
            raise ValueError('Could not inspect 7z member names.') from exc
    with source.open('rb') as archive:
        rar = archive.read(7) == b'Rar!\x1a\x07'
    if rar:
        listing = run_rar(['lb', '-cfg-', '-p-', '-ed', str(source)])
        if listing.returncode == 0:
            return any(map(_partial_member, listing.stdout.splitlines()))
    return False
