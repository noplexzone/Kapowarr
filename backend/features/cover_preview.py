"""Read one page from a comic for manual review; never extract archive paths."""
from io import BytesIO
from os import SEEK_SET, lseek
from pathlib import PurePosixPath
from re import compile, split
from stat import S_ISLNK
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

from libarchive import fd_reader
from libarchive.exception import ArchiveError
from PIL import Image, ImageOps

MAX_PAGE_BYTES = 16 * 1024**2
MAX_SCAN_BYTES = 512 * 1024**2  # Sequential/solid formats may need to skip data.
MAX_ARCHIVE_BYTES = 1024**3
MAX_ENTRIES = 2000
MAX_PIXELS = 20_000_000
FORMATS = {'jpg': 'JPEG', 'jpeg': 'JPEG', 'png': 'PNG', 'webp': 'WEBP',
           'gif': 'GIF', 'bmp': 'BMP', 'tif': 'TIFF', 'tiff': 'TIFF', 'avif': 'AVIF'}
_FRONT = compile(r'^(?:\d+[ _.-]+)?(?:front[ _.-]*cover|cover[ _.-]*front|cover)(?:[ _.-]*0*1)?$')


def _page_key(name):
    if not isinstance(name, str):
        return None
    path = PurePosixPath(name)
    if (not path.parts or path.is_absolute() or '\\' in name or any(ord(c) < 32 for c in name)
            or any(part.startswith('.') or part.casefold() == '__macosx' for part in path.parts)
            or path.suffix[1:].lower() not in FORMATS):
        return None
    stem = path.stem.casefold()
    # Natural order keeps page 2 ahead of page 10. Prefer an explicit front cover.
    natural = tuple((len(part.lstrip('0')), part.lstrip('0')) if i % 2 else part
                    for i, part in enumerate(split(r'([0-9]+)', name.casefold())))
    return (not bool(_FRONT.fullmatch(stem)), natural, name)


def _zip_page(stream):
    with ZipFile(stream) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_ENTRIES:
            return None
        choices = []
        for info in entries:
            key = _page_key(info.filename)
            if key is not None and not info.is_dir() and not (info.flag_bits & 1 or S_ISLNK(info.external_attr >> 16)):
                choices.append((key, info))
        if not choices:
            return None
        _, cover = min(choices, key=lambda choice: choice[0])
        if not 0 < cover.file_size <= MAX_PAGE_BYTES:
            return None
        with archive.open(cover) as page:
            return cover.filename, page.read(MAX_PAGE_BYTES + 1)


def _sequential_page(stream, format_name):
    selected = None
    scanned = 0
    # libarchive reads the descriptor, not Python's buffered stream.
    lseek(stream.fileno(), 0, SEEK_SET)
    with fd_reader(stream.fileno(), format_name=format_name, filter_name='none') as archive:
        for index, entry in enumerate(archive):
            if index >= MAX_ENTRIES or entry.size is None or entry.size < 0:
                return None
            scanned += entry.size
            if scanned > MAX_SCAN_BYTES:
                return None
            key = _page_key(entry.pathname)
            if key is not None and entry.isreg and not entry.linkpath and (selected is None or key < selected[0]):
                selected = (key, index, entry.size)
    if selected is None or not 0 < selected[2] <= MAX_PAGE_BYTES:
        return None

    lseek(stream.fileno(), 0, SEEK_SET)
    with fd_reader(stream.fileno(), format_name=format_name, filter_name='none') as archive:
        for index, entry in enumerate(archive):
            if index == selected[1]:
                data = bytearray()
                for block in entry.get_blocks(block_size=64 * 1024):
                    if len(data) + len(block) > selected[2]:
                        return None
                    data.extend(block)
                if len(data) == selected[2]:
                    return entry.pathname, data
                return None
    return None


def page_thumbnail(name, data):
    if len(data) > MAX_PAGE_BYTES:
        return None
    with Image.open(BytesIO(data), formats=[FORMATS[PurePosixPath(name).suffix[1:].lower()]]) as image:
        if image.width * image.height > MAX_PIXELS:
            return None
        image.thumbnail((720, 1000))
        result = BytesIO()
        ImageOps.exif_transpose(image).convert('RGB').save(result, format='JPEG', quality=85)
        return result.getvalue()


def comic_cover_thumbnail(stream):
    """Return a bounded JPEG or None; the preview is not an archive integrity check."""
    try:
        magic = stream.read(8)
        stream.seek(0)
        if magic.startswith(b'Rar!\x1a\x07\x01'):
            page = _sequential_page(stream, 'rar5')
        elif magic.startswith(b'Rar!\x1a\x07\x00'):
            page = _sequential_page(stream, 'rar')
        elif magic.startswith(b'7z\xbc\xaf\x27\x1c'):
            page = _sequential_page(stream, '7zip')
        else:
            page = _zip_page(stream)
        return page_thumbnail(*page) if page else None
    except (ArchiveError, BadZipFile, Image.DecompressionBombError, OSError, ValueError,
            RuntimeError, EOFError, ZlibError):
        return None
