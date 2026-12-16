"""Plan individual MediaFire downloads from public folder metadata, not a ZIP."""
from collections import Counter
from datetime import date
from pathlib import PurePosixPath
from re import compile, IGNORECASE, search
from urllib.parse import quote

from requests import RequestException, Session

from backend.base.file_extraction import extract_filename_data
from backend.base.helpers import extract_year_from_date
from backend.base.partial_release import marked_partial
from backend.implementations.matching import match_release_title

_FOLDER = compile(r'https://(?:www\.)?mediafire\.com/folder/([a-z0-9]{1,64})(?:/[^\s?#]*)?(?:[?#][^\s]*)?', IGNORECASE)
_KEY = compile(r'[a-zA-Z0-9]{1,64}')
_DATE = compile(r'[\[(](?:(\d{4})--?(\d{2})-(\d{2})|(\d{2})-(\d{2})-(\d{4}))[\])]')
_EXTENSIONS = {'.cbz', '.cbr', '.zip', '.rar'}
_CONTENT = 'https://www.mediafire.com/api/1.5/folder/get_content.php'


def folder_key(url):
    match = _FOLDER.fullmatch(url)
    return match[1] if match else None


def list_members(key):
    """Read all pages of public file metadata, or fail without partial results."""
    result = {}
    revision = None
    if not _KEY.fullmatch(key):
        return None
    try:
        with Session() as session:
            for page in range(1, 11):
                with session.get(_CONTENT, params={'folder_key': key, 'content_type': 'files',
                        'response_format': 'json', 'chunk': page}, timeout=(4, 6), allow_redirects=False) as r:
                    if r.status_code != 200:
                        return None
                    response = r.json()['response']
                content = response['folder_content']
                if (response['result'] != 'Success' or content['folderkey'] != key
                        or int(content['chunk_number']) != page or not isinstance(content['files'], list)):
                    return None
                if page == 1:
                    revision = content['revision']
                elif content['revision'] != revision:
                    return None
                for item in content['files']:
                    name, member = item['filename'], item['quickkey']
                    if (not _KEY.fullmatch(member) or member in result or not name or len(name) > 255
                            or '/' in name or '\\' in name or any(ord(c) < 32 for c in name)):
                        return None
                    privacy = item.get('privacy') == 'public' and item.get('password_protected') == 'no'
                    result[member] = name, privacy
                if len(result) > 1000 or content['more_chunks'] not in ('yes', 'no'):
                    return None
                if content['more_chunks'] == 'no':
                    return tuple((name, f'https://www.mediafire.com/file/{member}/{quote(name, safe="")}/file', public)
                                 for member, (name, public) in result.items())
    except (RequestException, TypeError, ValueError, KeyError, AttributeError):
        return None
    return None


def _printed_date(name):
    matches = _DATE.findall(name)
    if len(matches) == 1:
        y, m, d, d2, m2, y2 = matches[0]
        try:
            return date(int(y or y2), int(m or m2), int(d or d2))
        except ValueError:
            pass
    return None


def plan_members(members, volume, issues, covered, source_title, wanted, competing_years=()):
    """Only infer a missing date inside an explicitly anchored run; never write dates."""
    if not isinstance(covered, tuple) or not volume.year:
        return []
    span = search(r'\((\d{4})\s*[-–—]\s*(\d{4})\)', source_title or '')
    end = int(span[2]) if span and int(span[1]) == volume.year else None
    end = min([end, *(y - 1 for y in competing_years if y > volume.year)]) if end else None
    other_earlier_run = any(y is None or y <= volume.year for y in competing_years)
    counts = Counter(i.calculated_issue_number for i in issues)
    catalog = {i.calculated_issue_number: i for i in issues if counts[i.calculated_issue_number] == 1}
    candidates = []
    for name, link, public in members:
        if marked_partial(name) or PurePosixPath(name).suffix.lower() not in _EXTENSIONS:
            continue
        data = extract_filename_data(name, assume_volume_number=False, fix_year=True)
        number = data['issue_number']
        if (not isinstance(number, float) or number not in catalog or not covered[0] <= number <= covered[1]
                or data['special_version'] is not None or data['volume_number'] not in (None, volume.volume_number)
                or not match_release_title(volume.title, volume.alt_title, data['series'], data['annual'])):
            continue
        printed = _printed_date(name)
        year = printed.year if printed else data['year']
        if year is None and _DATE.search(name):  # malformed printed date is not a dateless scan
            continue
        candidates.append((number, name, link, public, year, printed))
    first_dates = {printed for n, _, _, _, _, printed in candidates if n == 1 and printed}
    anchored = (covered[0] == 1 and not other_earlier_run and end is not None
                and len(first_dates) == 1 and next(iter(first_dates)).year == volume.year)
    selected = []
    for number, name, link, public, year, printed in candidates:
        issue = catalog[number]
        known = extract_year_from_date(issue.date)
        if known is not None:
            try:
                known_date = date.fromisoformat(issue.date)
            except (ValueError, TypeError):
                known_date = None
            if printed and printed.year != known and not (known_date and known_date.month >= 11 and printed.year == known + 1):
                continue
            if not printed and year not in (None, volume.year, known):
                continue
        elif printed:
            if not anchored or not next(iter(first_dates)) <= printed or year > end:
                continue
        elif year not in (None, volume.year) or other_earlier_run or any(y is not None and y <= (end or volume.year) for y in competing_years):
            continue
        selected.append((issue.id, number, name, link, public))
    multiplicity = Counter(row[0] for row in selected)
    return sorted((issue, number, name, link) for issue, number, name, link, public in selected
                  if public and issue in wanted and multiplicity[issue] == 1)
