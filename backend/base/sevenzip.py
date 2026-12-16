"""Normalize 7z downloads to ZIP without extracting archive paths to disk."""
from dataclasses import dataclass
from os import fsync
from pathlib import Path, PurePosixPath
from zipfile import ZipFile

from backend.base.definitions import FileConstants


SEVEN_ZIP_EXTENSIONS = frozenset({'.7z', '.7zip', '.cb7'})
_MAGIC = b'7z\xbc\xaf\x27\x1c'


class SevenZipBlocked(Exception):
    pass


@dataclass
class SevenZipBudget:
    bytes_left: int


def is_7z(path: Path) -> bool:
    with path.open('rb') as source:
        return source.read(len(_MAGIC)) == _MAGIC


def repack_7z(source: Path, destination: Path, *, budget: SevenZipBudget,
              max_entries: int, require_pages: bool = True) -> None:
    """Stream validated regular entries to a new ZIP. Never alter source."""
    try:
        from libarchive import file_reader
        from libarchive.exception import ArchiveError
    except (ImportError, OSError):
        raise SevenZipBlocked('7z conversion requires libarchive.') from None

    names = set()
    has_page = False
    # Exclusive creation: on failure only remove an output we created here.
    with destination.open('x+b') as output:
        try:
            with file_reader(str(source), format_name='7zip', filter_name='none') as archive, \
                    ZipFile(output, 'w') as comic:
                for entry in archive:
                    name = entry.pathname
                    if (not isinstance(name, str) or not name or '\\' in name or ':' in name
                            or any(ord(ch) < 32 for ch in name)):
                        raise SevenZipBlocked('The 7z archive contains an unsafe member name.')
                    path = PurePosixPath(name)
                    key = path.as_posix().casefold()
                    if (path.is_absolute() or '..' in path.parts or not path.name or key in names
                            or entry.linkpath or not (entry.isdir or entry.isreg)):
                        raise SevenZipBlocked('The 7z archive contains unsafe, linked, or duplicate entries.')
                    names.add(key)
                    if len(names) > max_entries:
                        raise SevenZipBlocked('The 7z archive exceeds the entry limit.')
                    if entry.isdir:
                        continue
                    size = entry.size
                    if size is None or not 0 <= size <= budget.bytes_left:
                        raise SevenZipBlocked('The 7z archive exceeds the conversion size limit.')
                    budget.bytes_left -= size
                    written = 0
                    with comic.open(path.as_posix(), 'w', force_zip64=True) as member:
                        for block in entry.get_blocks(block_size=64 * 1024):
                            written += len(block)
                            if written > size:
                                raise SevenZipBlocked('The 7z archive did not match its declared sizes.')
                            member.write(block)
                    if written != size:
                        raise SevenZipBlocked('The 7z archive did not match its declared sizes.')
                    has_page |= bool(size and path.suffix.lower() in FileConstants.IMAGE_EXTENSIONS)
                if not names or (require_pages and not has_page):
                    raise SevenZipBlocked('The 7z archive does not contain comic pages.')
            output.flush()
            with ZipFile(output) as comic:
                if comic.testzip() is not None:
                    raise SevenZipBlocked('The converted CBZ failed verification.')
            fsync(output.fileno())
        except (ArchiveError, UnicodeError):
            output.close()
            destination.unlink(missing_ok=True)
            raise SevenZipBlocked('Could not read or verify the 7z archive. It may be corrupt or encrypted.') from None
        except BaseException:
            output.close()
            destination.unlink(missing_ok=True)
            raise
