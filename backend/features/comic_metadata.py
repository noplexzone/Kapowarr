"""Portable ComicInfo for exact Kapowarr catalogue bindings."""
from copy import copy
from datetime import date
from os import fsync, replace
from pathlib import Path
from re import fullmatch, search
from tempfile import NamedTemporaryFile
from xml.etree import ElementTree as XML
from zipfile import BadZipFile, ZipFile

from backend.base.definitions import IssueData, VolumeData

COMIC_INFO = 'ComicInfo.xml'
MAX_XML = 512 * 1024


class MetadataBlocked(Exception):
    """The archive needs metadata review before it can be tagged."""


class SourceMemberCRCError(BadZipFile):
    """A source ZIP member did not match its recorded CRC."""


def catalog_fields(volume: VolumeData, issue: IssueData):
    if (issue.volume_id != volume.id or not volume.comicvine_id or not issue.comicvine_id
            or not volume.title.strip() or not issue.issue_number.strip()):
        raise MetadataBlocked('No exact Comic Vine volume and issue binding.')
    series = volume.title.strip()
    if volume.year and not series.endswith(f' ({volume.year})'):
        series += f' ({volume.year})'
    fields = {'Series': series, 'Volume': str(volume.volume_number) if volume.volume_number > 0 else None,
              'Publisher': (volume.publisher or '').strip() or None, 'Number': issue.issue_number.strip(),
              'Title': (issue.title or '').strip() or None}
    if issue.date:
        try:
            published = date.fromisoformat(issue.date)
        except ValueError:
            pass  # Do not fabricate precision or erase an existing date.
        else:
            fields.update(Year=str(published.year), Month=str(published.month), Day=str(published.day))
    return {k: v for k, v in fields.items() if v is not None}


def _issue_number(value):
    parsed = fullmatch(r'([0-9]+)(.*)', value.strip())
    return (str(int(parsed[1])) + parsed[2] if parsed and len(parsed[1]) <= 20 else value.strip()).casefold()


def _proposal(archive, volume, issue, *, repair_verified_number=False):
    entries = archive.infolist()
    metadata = [entry for entry in entries
                if entry.filename.replace('\\', '/').rstrip('/').rsplit('/', 1)[-1].casefold() == COMIC_INFO.casefold()]
    if len(metadata) > 1 or (metadata and ('/' in metadata[0].filename or '\\' in metadata[0].filename)):
        raise MetadataBlocked('Multiple or nested ComicInfo entries need review.')
    info = metadata[0] if metadata else None
    number_conflict = False
    if info:
        if info.file_size > MAX_XML or info.is_dir():
            raise MetadataBlocked('ComicInfo is not a bounded XML file.')
        try:
            text = archive.read(info).decode('utf-8-sig')
            if '\0' in text or '<!DOCTYPE' in text.upper() or '<!ENTITY' in text.upper():
                raise MetadataBlocked('ComicInfo contains an unsupported XML declaration.')
            parser = XML.XMLParser(target=XML.TreeBuilder(insert_comments=True, insert_pis=True))
            root = XML.fromstring(text, parser=parser)
        except (UnicodeError, XML.ParseError, RuntimeError, ValueError) as exc:
            raise MetadataBlocked('ComicInfo is unreadable.') from exc
        if root.tag != 'ComicInfo':
            raise MetadataBlocked('ComicInfo has an unexpected root element.')
        number = root.findtext('Number', '').strip()
        number_conflict = bool(number and _issue_number(number) != _issue_number(issue.issue_number))
        if number_conflict and not repair_verified_number:
            raise MetadataBlocked('ComicInfo issue number disagrees with the linked issue.')
    else:
        root = XML.Element('ComicInfo')
    fields = catalog_fields(volume, issue)
    changes = {}
    for field, desired in fields.items():
        nodes = root.findall(field)
        if len(nodes) > 1 or (nodes and (len(nodes[0]) or nodes[0].attrib)):
            raise MetadataBlocked(f'Complex or duplicate {field} field needs review.')
        node = nodes[0] if nodes else XML.SubElement(root, field)
        if node.text != desired:
            changes[field] = {'before': node.text, 'after': desired}
            node.text = desired
    links = root.findall('Web')
    if len(links) > 1 or (links and (len(links[0]) or links[0].attrib)):
        raise MetadataBlocked('Complex or duplicate Web field needs review.')
    link = links[0] if links else XML.SubElement(root, 'Web')
    current = link.text or ''
    found = False
    canonical_url = f'https://comicvine.gamespot.com/4000-{issue.comicvine_id}/'
    for url in current.split():
        match = search(r'^https?://comicvine\.gamespot\.com/(?:[^/\s]+/)*(4000|4050)-(\d+)(?:[/#?]|$)', url)
        if match and match[2] != str(issue.comicvine_id if match[1] == '4000' else volume.comicvine_id):
            raise MetadataBlocked('ComicInfo links to a different Comic Vine volume or issue.')
        if match and match[1] == '4000':
            found = True
    if number_conflict and not found:
        raise MetadataBlocked('ComicInfo issue number disagrees with the linked issue and has no matching issue URL.')
    if not found:
        link.text = ' '.join(filter(None, (current.strip(), canonical_url)))
        changes['Web'] = {'before': 'Existing links retained' if current.strip() else None, 'after': canonical_url}
    if info and info.filename != COMIC_INFO:
        changes['Entry name'] = {'before': info.filename, 'after': COMIC_INFO}
    body = XML.tostring(root, encoding='utf-8', xml_declaration=True)
    if len(body) > MAX_XML:
        raise MetadataBlocked('Generated ComicInfo exceeds the size limit.')
    return info, body, changes


def preview_metadata(archive: ZipFile, volume: VolumeData, issue: IssueData):
    info, _, changes = _proposal(archive, volume, issue)
    return {'status': ('missing' if info is None else 'different') if changes else 'current', 'changes': changes}


def write_comic_zip(archive, stream, info, body):
    with ZipFile(stream, 'w') as output:
        output.comment = archive.comment
        for entry in archive.infolist():
            if entry is info:
                continue
            with archive.open(entry) as incoming, output.open(copy(entry), 'w', force_zip64=entry.file_size >= 2**31-1) as outgoing:
                while True:
                    try:
                        chunk = incoming.read(1024 * 1024)
                    except BadZipFile as exc:
                        # zipfile uses the same exception for unrelated structural errors.
                        if str(exc).startswith('Bad CRC-32 for file '):
                            raise SourceMemberCRCError(str(exc)) from exc
                        raise
                    if not chunk:
                        break
                    outgoing.write(chunk)
        output.writestr(COMIC_INFO, body)
    stream.flush()
    fsync(stream.fileno())


def tag_staged_comic(path: Path, volume: VolumeData, issue: IssueData) -> bool:
    """Replace only a private staging file; never call on a watched archive."""
    target = None
    try:
        with ZipFile(path) as archive:
            info, body, changes = _proposal(archive, volume, issue)
            if not changes:
                return False
            with NamedTemporaryFile(dir=path.parent, prefix='.comicinfo-', delete=False) as temp:
                target = Path(temp.name)
                write_comic_zip(archive, temp, info, body)
        replace(target, path)
        return True
    finally:
        if target is not None:
            target.unlink(missing_ok=True)
