"""Assess import evidence and recommend targets for manual review."""
from collections import defaultdict
from math import ceil
from re import IGNORECASE, compile, escape
from xml.etree.ElementTree import ParseError, fromstring
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

from backend.base.file_extraction import extract_filename_data
from backend.base.helpers import extract_year_from_date
from backend.implementations.matching import annual_suffix, match_release_title, match_title, title_match_key

_READING_ORDER_PREFIX = compile(r'^\s*[0-9]{1,4}\s+[-–—]\s+')
_DATED_ISSUE_FILENAME = compile(
    r'(?P<series>[^/\\\r\n]+?),[ \t]*(?P<year>[0-9]{4})-'
    r'(?:0[1-9]|1[0-2])-(?:[0-2][0-9]|3[01])[ \t]+'
    r'\([ \t]*(?P<marker>[#_]?)(?P<number>[0-9]{1,6})[ \t]*\)'
    r'(?P<credit>[ \t]+An \([a-z][^()/\\\r\n]*\) rip, and(?=[ \t]*\())?'
    r'(?P<tags>(?:[ \t]*\([a-z][^()/\\\r\n]*\))*)\.(?P<ext>cb[rz])',
    IGNORECASE,
)
_COLLECTION_TAG = compile(r'\b(?:issues?|vol(?:ume)?|tpb|omnibus|hardcover|one[ -]?shot)\b', IGNORECASE)
_SINGLE_ISSUE_EDIT_TAG = compile(r'\(digital-tpb- +single issue edit\)$', IGNORECASE)
# Scanner notes on the 1938 Adventure Comics run. Match complete feature names
# and known scanner tags so story counts and parallel numbering (DC Giant)
# cannot become the issue number. Digest remix scans have their own dated form.
_ADVENTURE_FEATURES = (
    'Superboy', 'Superboy & the Legion of Super-Heroes', 'Superman', 'Supergirl',
    'First Book Length Supergirl', 'Supergirl-2 stories', 'Aquaman', 'GA',
    'GA w_Speedy 1st DC', 'Congorilla', 'Bizarro', 'Legion of Super-Heroes',
    'Bizarro Legion of Super-Heroe', 'Legion of Super-Heroes 11 stories', 'Legion',
    'DC Giant G-69', 'DC Giant G-81', 'Black Canary', 'Tracy Thompson',
    'Warrior Shepherd', 'Animal Man', 'Zatanna', 'Shining Knight', 'Vigilante',
    'Enchantress', 'Phantom Stranger', 'Doctor Mid-Nite', 'P. S.', 'B. C.',
    'Star Men', 'Captain Fear', "Adventurers' Club", 'Black Orchid', 'Dr. 013',
    'Spectre', 'Seven Soldiers of Victory', 'The Seven Soldiers of Victory',
    'The Seven Soldiers of Victory GA', 'The Seven Soldiers of Victory Crimson Avenger',
    'Creeper', 'Martian Manhunter', 'Aqualad', 'Eclipso', 'Flash', 'Deadman',
    'GL', 'New Gods', 'Elongated Man', 'WW', 'JSA', 'Wonder Woman', 'Starman 2',
    'Plastic Man', 'Dial H for Hero', 'Dial H for Hero 2 stories', 'Dial H for Hero 3 stories',
    'Shazam', 'Sandman', 'Challengers', 'Guardian',
)
_ADVENTURE_FEATURE = '(?:' + '|'.join(map(escape, _ADVENTURE_FEATURES)) + ')'
_ADVENTURE_REVIEW_FILENAME = compile(
    r'Adventure Comics +#?(?P<number>[0-9]{1,6})'
    rf'(?P<credits>-{_ADVENTURE_FEATURE}(?:, +{_ADVENTURE_FEATURE}){{0,7}}'
    r'(?:(?:,)? +& +(?:extra story|2 extra stories))?)?'
    r'(?: +(?:ctc|[0-9]{1,3}p|alt-brighter|\+\(R\))| *\((?:alt(?: +brighter)?|brighter|washed out)\)){0,4}'
    r'(?: *\((?:(?:0[1-9]|1[0-2])-)?(?P<year>[0-9]{4})\))?\.(?P<ext>cb[rz])', IGNORECASE,
)
_ADVENTURE_ISSUE_PREFIX = compile(r'Adventure Comics +#?[0-9]', IGNORECASE)
_ADVENTURE_DIGEST_FILENAME = compile(
    r'Adventure Comics +#?(?P<number>[0-9]{3}) +\(remix\) *'
    r'\((?P<month>0[1-9]|1[0-2])-(?P<year>198[23])\)\.cb[rz]', IGNORECASE,
)


_TEEN_TITANS_VOL05_PREFIX = compile(r'Teen Titans +Vol05\b', IGNORECASE)
_TEEN_TITANS_VOL05_FILENAME = compile(
    r'Teen Titans +Vol05 +(?P<number>[0-9]{3}) +\((?P<year>201[456])\)'
    r' +\(Digital\)(?: +\(HD\))? +\(Thornn-Empire\)\.cb[rz]', IGNORECASE,
)


_BATMAN_LEGENDS_SCAN = compile(
    r'Batman_-_Legends_of_the_Dark_Knight_(?P<number>[0-9]{3})_'
    r'\((?P<year>19[0-9]{2})\)_\(digital-Empire\)\.cb[rz]', IGNORECASE,
)


_SPACE_ODYSSEY_SCAN = compile(r'2001 - A Space Odyssey v1 (0[1-9]|10)\.cb[rz]', IGNORECASE)
_KA_ZAR_SCAN = compile(r'Ka-Zar +v4 +(00[1-9]|01[0-9]|020)\.cb[rz]', IGNORECASE)
_KA_ZAR_HIDDEN_JUNGLE_SCAN = compile(r'Ka-Zar Lord of the Hidden Jungle (0[1-9]|1[0-9]|20)\.cb[rz]', IGNORECASE)
_LEGION_GLORITH_SCAN = compile(
    r'Legion of Super-Heroes (?:1989|199[0-9]|2000)-(?:0[1-9]|1[0-2])-00'
    r' \( *(?P<number>[0-9]{2}|1[01][0-9]|12[0-5])\) \(digital\) \(Glorith-Novus(?:-HD)?\)\.cbz', IGNORECASE,
)


_52_WEEK_SCAN = compile(
    r'52 Week (00[1-9]|0[1-4][0-9]|05[0-2]) +\(200[67]\)'
    r' +\(Digital-HD\) +\(Monafekk-Empire\)\.cb[rz]', IGNORECASE,
)


_SUPERMAN_CONFIDENTIAL_SCAN = compile(
    r'Superman - Confidential 2C (?P<year>200[678])-(?:0[1-9]|1[0-2])-(?:[0-2][0-9]|3[01])'
    r' \( *(?P<number>0[1-9]|1[0-4])\) \(digital\) \(Glorith-Novus-HD\)\.cbz', IGNORECASE,
)
_BRAVE_AND_BOLD_SCAN = compile(
    r"The Brave and the Bold v1 ([0-9]{3})-[a-z][a-z &.,'’\-]{0,150}"
    r'(?:\(1st Appearance\))?(?: +(?:ctc|[0-9]{1,3}p)){0,3}'
    r'(?: +\((?:(?:0[1-9]|1[0-2])-)?(?P<year>19[0-9]{2})\))?'
    r'(?: +flattermann(?: +mazen)?)?\.cb[rz]', IGNORECASE,
)
# Early issues use the printed title More Fun; F marks these fiche scans,
# not a lettered catalog issue. Only handle the observed single-issue format.
_MORE_FUN_SCAN = compile(
    r'More Fun(?:(?P<later> Comics))? (?P<number>[0-9]{3})(?P<fiche>(?(later)F|F?))[ _]+\((?P<year>193[6-9]|194[0-7])\)'
    r'(?:[ _]+\((?:c2c|With p47|Darkmark-DCP|DCIndexer|oldwayne Microfiche, Rolster, BrainDeath|ApplePie| King Faraday|'
    r'Oldwayne, (?:Rolster Scans & Brianzc Edits|rolster Scans, (?:roy|Snard-LiteMite) Edits|'
    r'AP Scan(?:, rolster Edits)?|AP Scans & Edits|AtlantisP Scans & Brianzc(?:-DCP)? Edits|'
    r'(?:Jormungand Scans|rolster Scans?), Ontology Edits|rolster Scans & Edits|Atlantis P Scan, brianzc-DCP Edit)|'
    r'rolster Scan, brianzc-DCP Edits|Atlantis P Scan, brianzc-DCP Edit|AP Microfiche (?:and Scan,|& Scan, )Ontology Edits|'
    r'AP Scan, brianzc-DCP Edit|AP Scan brianzc Edit|AP scans, Snard Edits)\)){0,3}\.cb[rz]',
    IGNORECASE,
)
_SCOPED_SCAN_PREFIX = compile(
    r'(?:Superman - Confidential 2C\b|The Brave and the Bold v1 +[0-9]+ *-|'
    r'More Fun +[0-9]|More Fun Comics +[0-9]+F(?:\b|_))', IGNORECASE,
)
_NON_ISSUE_SCAN = compile(r'\b(?:annuals?|collections?|compendium|facsimile|only|parts?|preview|sampler|specials?)\b', IGNORECASE)


def is_scoped_review_scan(name):
    return _SCOPED_SCAN_PREFIX.match(name) is not None


# These reading-order filenames carry an ordinal before the title, not an issue.
_MILESTONE_RUNS = (
    (5212, 'Blood Syndicate', 1993, 1996, None),
    (5214, 'Icon', 1993, 1996, None),
    (5215, 'Static', 1993, 1997, None),
    (5455, 'Xombi', 1994, 1996, None),
    (5454, 'Shadow Cabinet', 1994, 1996, None),
    (34615, 'My Name is Holocaust', 1995, 1995, None),
    (31166, 'The Long, Hot Summer', 1995, 1995, 'Long Hot Summer'),
    (39362, 'Xombi', 2011, 2011, None),
    (25359, 'Heroes', 1996, 1996, 'The World Needs Heroes'),
    (31655, 'Wise Son: The White Wolf', 1996, 1996, 'Wise Son - The White Wolf'),
    (24145, 'Static Shock: Rebirth of the Cool', 2001, 2001, 'Static Shock - Rebirth of the Cool'),
    (31371, 'Milestone Forever', 2010, 2010, None),
)
_MILESTONE_TAGS = (
    r'Nom-HaCsA|lavalamp|Mart(?:-DCP)?|Kritter-edit|Kman(?:00001)?|re-edit|JHfrail-DCP|'
    r'PsychoSyd-DCP|silvercthulu|c2c|Milestone|Mazen-DCP|Steve(?:-DCP)?|OCD|820am-DCP|'
    r'Tomander|Minutemen-TewSaxony|Minutemen-ToonsOnFiji'
)
_MILESTONE_PREFIX = compile(
    r'[0-9]{3} (?P<title>' + '|'.join(sorted({escape(alias or title) for _, title, _, _, alias in _MILESTONE_RUNS}))
    + r')(?= [0-9])', IGNORECASE,
)
_MILESTONE_FILENAME = compile(
    r' (?P<number>[0-9]{1,3})(?: \(of (?P<total>2)\))?(?: \((?P<year>[0-9]{4})\))?'
    r'(?: [0-9]{1,3}p)?(?: of(?P<tail_total>4))?'
    rf'(?: \((?:{_MILESTONE_TAGS})\)){{0,3}}\.cb[rz]', IGNORECASE,
)


def _review_filename(name):
    # Crossover packs can prefix each filename with its reading-order position.
    return extract_filename_data(_READING_ORDER_PREFIX.sub('', name), assume_volume_number=False, fix_year=True)


def _recommendation_filename(name):
    # Some releases put the issue number in parentheses after the cover date.
    # The normal parser treats that number as metadata. Normalize only for
    # recommendations; do not relax automatic import or file matching.
    dated = _DATED_ISSUE_FILENAME.fullmatch(_READING_ORDER_PREFIX.sub('', name))
    if dated:
        if dated['credit'] and dated['marker'] != '_':
            return None
        tags = dated['tags']
        if dated['marker'] == '_':
            # This exact uploader tag says the TPB was split to a single issue.
            # Keep any other collection/volume tags disqualifying.
            tags = _SINGLE_ISSUE_EDIT_TAG.sub('', tags)
        if not _COLLECTION_TAG.search(tags + (dated['credit'] or '')):
            data = _review_filename(f"{dated['series']} #{dated['number']} ({dated['year']}).{dated['ext']}")
            if data['issue_number'] == int(dated['number']):
                return data
        # Don't let the generic parser recover a number by ignoring an explicit
        # collection or volume qualifier on a recognized dated filename.
        return None
    return _review_filename(name)


def review_issue_number(name, volume_title):
    """Use the issue number when the user has explicitly identified the run."""
    data = _recommendation_filename(name)
    if data is None:
        return None
    number = data['issue_number']
    if (isinstance(number, (int, float)) and data['special_version'] is None
            and data['annual'] == ('annual' in volume_title.lower())):
        # A numeric title without an issue suffix can parse as the issue itself.
        if (not data['series'] and volume_title.isdecimal() and number == int(volume_title)
                and _READING_ORDER_PREFIX.sub('', name).lstrip().startswith(volume_title)):
            return None
        return number
    return None


class ReviewRecommendations:
    """Find a unique filename-based candidate without changing the staged match."""

    def __init__(self, cursor):
        self.cursor = cursor
        self.volumes = cursor.execute('''SELECT id, title, alt_title, year, volume_number, comicvine_id
                                         FROM volumes WHERE special_version IS NULL''').fetchall()
        self.adventure_runs = {v[0] for v in self.volumes if v[1].casefold() == 'adventure comics' and v[3] == 1938}
        by_catalog = {v[5]: v for v in self.volumes}
        self.milestone_runs = {}
        for catalog_id, title, start, end, alias in _MILESTONE_RUNS:
            volume = by_catalog.get(catalog_id)
            if volume and (volume[1].casefold(), volume[3], volume[4]) == (title.casefold(), start, 1):
                self.milestone_runs[volume[0]] = (catalog_id, title, start, end, alias or title)
        self.teen_titans_runs = {row[0] for row in cursor.execute(
            "SELECT id FROM volumes WHERE comicvine_id = 75697 AND title = 'Teen Titans' COLLATE NOCASE "
            "AND year = 2014 AND special_version IS NULL")}
        self.batman_legends_runs = {row[0] for row in cursor.execute(
            "SELECT id FROM volumes WHERE comicvine_id = 4200 AND year = 1989 AND special_version IS NULL")}
        self.exact_scan_runs = [
            (pattern, {row[0] for row in cursor.execute(
                'SELECT id FROM volumes WHERE comicvine_id=? AND title=? COLLATE NOCASE '
                'AND year=? AND volume_number=? AND special_version IS NULL',
                (catalog_id, title, year, number))}, title, year)
            for pattern, catalog_id, title, year, number in (
                (_SPACE_ODYSSEY_SCAN, 2854, '2001, A Space Odyssey', 1976, 1),
                (_KA_ZAR_SCAN, 6006, 'Ka-Zar', 1997, 3),
                (_KA_ZAR_HIDDEN_JUNGLE_SCAN, 2692, 'Ka-Zar', 1974, 2),
                (_LEGION_GLORITH_SCAN, 4201, 'Legion of Super-Heroes', 1989, 4),
                (_52_WEEK_SCAN, 18053, '52', 2006, 1),
                (_SUPERMAN_CONFIDENTIAL_SCAN, 18444, 'Superman Confidential', 2007, 1),
                (_BRAVE_AND_BOLD_SCAN, 1683, 'The Brave and the Bold', 1955, 1),
                (_MORE_FUN_SCAN, 19320, 'More Fun Comics', 1936, 1),
            )
        ]
        # Index the same comparisons as match_release_title. Keep full and
        # suffix-stripped annual keys separate so they cannot cross-match.
        self.title_index = defaultdict(dict)
        for volume in self.volumes:
            annual = 'annual' in volume[1].lower()
            for reference in (volume[1], volume[2]):
                if reference:
                    self.title_index[annual, False, title_match_key(reference)][volume[0]] = volume
                    if annual:
                        key = title_match_key(annual_suffix.sub('', reference))
                        self.title_index[True, True, key][volume[0]] = volume

    def _milestone_target(self, name, prefix, current_volume):
        run = self.milestone_runs.get(current_volume)
        if run is None:
            return None
        catalog_id, title, start, end, alias = run
        if prefix['title'].casefold() != alias.casefold():
            return None
        scan = _MILESTONE_FILENAME.fullmatch(name, prefix.end())
        if scan is None:
            return None
        number = int(scan['number'])
        year = int(scan['year']) if scan['year'] else None
        if ((year is not None and not start <= year <= end)
                or (catalog_id == 39362 and year != 2011)
                or (scan['total'] and (catalog_id != 31371 or number not in (1, 2)))
                or (scan['tail_total'] and (catalog_id != 24145 or not 1 <= number <= 4))):
            return None
        issues = self.cursor.execute(
            'SELECT id, issue_number FROM issues WHERE volume_id=? AND calculated_issue_number=?',
            (current_volume, number)).fetchall()
        if len(issues) != 1:
            return None
        issue_id, issue_number = issues[0]
        return dict(volume_id=current_volume, volume_title=title, volume_year=start,
                    issue_id=issue_id, issue_number=issue_number, guard_competing_copies=True)

    def for_file(self, name, current_volume, *, restrict_volume=False):
        if prefix := _MILESTONE_PREFIX.match(name):
            return self._milestone_target(name, prefix, current_volume)
        # These scan labels differ from catalog naming. Only recommend them
        # inside the exact staged run, never as cross-volume guesses.
        for pattern, runs, title, year in self.exact_scan_runs:
            scan = pattern.fullmatch(name)
            if not scan:
                continue
            if current_volume not in runs:
                return None
            if is_scoped_review_scan(name) and (_COLLECTION_TAG.search(name) or _NON_ISSUE_SCAN.search(name)):
                return None
            number = int(scan['number'] if 'number' in scan.re.groupindex else scan[1])
            if pattern == _BRAVE_AND_BOLD_SCAN and number == 0:
                return None
            if pattern == _MORE_FUN_SCAN and not (
                    (7 <= number <= 17 and not scan['later'] and (scan['fiche'] or number == 11))
                    or (18 <= number <= 127 and scan['later'] and scan['fiche'])):
                return None
            issues = self.cursor.execute(
                'SELECT id, issue_number, date FROM issues WHERE volume_id=? AND calculated_issue_number=?',
                (current_volume, number)).fetchall()
            if len(issues) != 1:
                return None
            issue_id, issue_number, date = issues[0]
            if scan_year := scan.groupdict().get('year'):
                issue_year = extract_year_from_date(date)
                if issue_year is None or abs(issue_year - int(scan_year)) > 1:
                    return None
                if pattern == _MORE_FUN_SCAN and (issue_number != str(number) or (
                        issue_year != int(scan_year) and (number, scan_year, date) != (28, '1937', '1938-01-01'))):
                    return None
            return dict(volume_id=current_volume, volume_title=title, volume_year=year,
                        issue_id=issue_id, issue_number=issue_number, guard_competing_copies=True)
        if is_scoped_review_scan(name):
            return None
        if current_volume in self.batman_legends_runs:
            # This scan uses the continuation's Batman title on the original run.
            scan = _BATMAN_LEGENDS_SCAN.fullmatch(name)
            if scan:
                number, year = int(scan['number']), int(scan['year'])
                if not (1 <= number <= 36 and 1989 <= year <= 1992):
                    return None
                issues = self.cursor.execute(
                    'SELECT id, issue_number, date FROM issues WHERE volume_id=? AND calculated_issue_number=?',
                    (current_volume, number)).fetchall()
                if len(issues) != 1:
                    return None
                issue_id, issue_number, date = issues[0]
                issue_year = extract_year_from_date(date)
                if issue_year is not None and abs(issue_year - year) > 1:
                    return None
                return dict(volume_id=current_volume, volume_title='Legends of the Dark Knight', volume_year=1989,
                            issue_id=issue_id, issue_number=issue_number, guard_competing_copies=True)
        if _TEEN_TITANS_VOL05_PREFIX.match(name):
            # The scan's fifth-run label is not Comic Vine's volume_number.
            # Never apply this alias to another run or the automatic parser.
            parsed = _TEEN_TITANS_VOL05_FILENAME.fullmatch(name)
            if not parsed or current_volume not in self.teen_titans_runs:
                return None
            number, year = int(parsed['number']), int(parsed['year'])
            if not 1 <= number <= 24:
                return None
            issues = self.cursor.execute(
                'SELECT id, issue_number, date FROM issues WHERE volume_id=? AND calculated_issue_number=?',
                (current_volume, number)).fetchall()
            if len(issues) != 1:
                return None
            issue_id, issue_number, date = issues[0]
            issue_year = extract_year_from_date(date)
            if issue_year != year and not (number == 6 and year == 2014 and (date or '').startswith('2015-01-')):
                return None
            return dict(volume_id=current_volume, volume_title='Teen Titans', volume_year=2014,
                        issue_id=issue_id, issue_number=issue_number, guard_competing_copies=True)
        if _ADVENTURE_ISSUE_PREFIX.match(name):
            adventure = _ADVENTURE_REVIEW_FILENAME.fullmatch(name)
            digest = _ADVENTURE_DIGEST_FILENAME.fullmatch(name)
            if current_volume in self.adventure_runs:
                parsed = adventure or digest
                if parsed is None:
                    return None
                number = int(parsed['number'])
                year = int(parsed['year']) if parsed['year'] else None
                if digest and (not 491 <= number <= 503
                               or 12 * (year - 1982) + int(digest['month']) != number - 491 + 9):
                    return None
                issues = self.cursor.execute(
                    'SELECT id, issue_number, date FROM issues WHERE volume_id=? AND calculated_issue_number=?',
                    (current_volume, number)).fetchall()
                if len(issues) != 1:
                    return None
                issue_id, issue_number, date = issues[0]
                issue_year = extract_year_from_date(date)
                if year is not None and (not 1938 <= year <= 1983
                                         or (issue_year is not None and year != 1938 and abs(year - issue_year) > 1)):
                    return None
                return dict(volume_id=current_volume, volume_title='Adventure Comics', volume_year=1938,
                            issue_id=issue_id, issue_number=issue_number, guard_competing_copies=True)
            if digest or (adventure and adventure['credits']):
                return None
        data = _recommendation_filename(name)
        if data is None:
            return None
        series, number, year = data['series'], data['issue_number'], data['year']
        if not series or not isinstance(number, (int, float)) or data['special_version'] is not None:
            return None
        annual = data['annual']
        volumes = self.title_index.get((annual, False, title_match_key(series)), {})
        if annual:
            volumes = volumes | self.title_index.get((True, True, title_match_key(annual_suffix.sub('', series))), {})
        candidates = []
        for volume_id, title, _, start, volume_number, _ in volumes.values():
            if ((restrict_volume and volume_id != current_volume)
                    or data['volume_number'] not in (None, volume_number)):
                continue
            for issue_id, issue_number, date in self.cursor.execute(
                    'SELECT id, issue_number, date FROM issues WHERE volume_id=? AND calculated_issue_number=?',
                    (volume_id, number)):
                issue_year = extract_year_from_date(date)
                if year is not None and year in (start, issue_year):
                    rank = 3
                elif issue_year is not None and year is not None and abs(issue_year - year) == 1:
                    rank = 2
                elif year is not None and start is not None and year < start:
                    continue
                elif volume_id == current_volume:
                    # A queued run breaks weak ties only after title and issue agree.
                    rank = 1
                elif issue_year is None or year is None:
                    rank = 0
                else:
                    continue
                candidates.append((rank, dict(volume_id=volume_id, volume_title=title, volume_year=start,
                                              issue_id=issue_id, issue_number=issue_number)))
        if not candidates:
            return None
        highest = max(rank for rank, _ in candidates)
        best = [target for rank, target in candidates if rank == highest]
        if len(best) != 1:
            return None
        return best[0]


def comic_info_confirms_run(path, volume, number, filename_year):
    """Use a CBZ's explicit run start year as a second signal for undated issues."""
    if volume.year is None or filename_year < volume.year or path.suffix != '.cbz':
        return False
    try:
        with ZipFile(path) as comic:
            matches = [entry for entry in comic.infolist() if not entry.is_dir()
                       and entry.filename.rsplit('/', 1)[-1].lower() == 'comicinfo.xml']
            if len(matches) != 1 or matches[0].file_size > 64 * 1024:
                return False
            xml = comic.read(matches[0]).decode('utf-8-sig')
        # ComicInfo needs neither a DTD nor custom entities. Parse only bounded UTF-8.
        if '<!DOCTYPE' in xml or '\x00' in xml:
            return False
        root = fromstring(xml)
    except (BadZipFile, ParseError, UnicodeError, OSError, RuntimeError, EOFError, ZlibError):
        return False
    if root.tag != 'ComicInfo' or any(len(root.findall(key)) > 1 for key in ('Series', 'Number', 'Volume', 'Year')):
        return False
    series = root.findtext('Series', '').strip()
    issue = root.findtext('Number', '').strip()
    run = root.findtext('Volume', '').strip()
    year = root.findtext('Year', '').strip()
    return (bool(series) and match_release_title(volume.title, volume.alt_title, series,
                                                 'annual' in series.lower())
            and issue.isascii() and issue.isdecimal() and len(issue) <= 6 and int(issue) == number
            and run == str(volume.year) and year in ('', str(filename_year)))


class ImportRunEvidence:
    def __init__(self, cursor, volume, issues, release_title, covered):
        self.cursor = cursor
        self.volume = volume
        self.annual = bool(annual_suffix.search(volume.title))
        release = extract_filename_data(release_title, assume_volume_number=False, fix_year=True)
        self.anchored = (
            covered is not None and release['issue_number'] == covered
            and volume.year is not None and release['year'] == volume.year
            and release['volume_number'] in (None, volume.volume_number)
            and release['special_version'] is None
            and match_release_title(volume.title, volume.alt_title, release['series'], release['annual'])
        )
        self.dates = sorted((i.calculated_issue_number, year) for i in issues
                            if (year := extract_year_from_date(i.date)) is not None)
        self.family = None

    def _related_runs(self):
        if self.family is None:
            self.family = [tuple(row) for row in self.cursor.execute(
                'SELECT id, title, alt_title, year FROM volumes WHERE id != ? AND special_version IS NULL',
                (self.volume.id,)) if any(
                    match_title(annual_suffix.sub('', self.volume.title), annual_suffix.sub('', title))
                    for title in (row[1], row[2]) if title)]
        return self.family

    def _other_run(self, number, low, high):
        for id_, title, _, start in self._related_runs():
            if bool(annual_suffix.search(title)) != self.annual or (start is not None and start > high + 1):
                continue
            for (date,) in self.cursor.execute(
                    'SELECT date FROM issues WHERE volume_id=? AND calculated_issue_number=?', (id_, number)):
                year = extract_year_from_date(date)
                if year is None or low - 1 <= year <= high + 1:
                    return True
        return False

    def accepts(self, issue, filename_year):
        if not self.anchored or filename_year is None:
            return False
        start = self.volume.year
        number = issue.calculated_issue_number
        if number < 1 or number != int(number):
            return False
        if issue.date:
            # An inaugural annual can be tagged with its parent series' start
            # year. Require the separately catalogued parent to span both years.
            if not (self.annual and number == 1 and filename_year == start - 1
                    and extract_year_from_date(issue.date) == start):
                return False
            parents = [id_ for id_, title, _, year in self._related_runs()
                       if not annual_suffix.search(title) and year == filename_year]
            if len(parents) != 1 or not self.cursor.execute(
                    'SELECT 1 FROM issues WHERE volume_id=? AND substr(date, 1, 4) IN (?, ?) '
                    'GROUP BY volume_id HAVING count(DISTINCT substr(date, 1, 4)) = 2',
                    (parents[0], str(filename_year), str(start))).fetchone():
                return False
        else:
            if filename_year < start:
                return False
            before = next(((n, y) for n, y in reversed(self.dates) if n < number), None)
            after = next(((n, y) for n, y in self.dates if n > number), None)
            if not (before or after):
                return False
            # Use the nearest real dates on both sides when available. Annuals
            # publish roughly once a year; for regular issues keep the allowed
            # gap small and allow a year for cover vs. on-sale dates.
            for n, year in (anchor for anchor in (before, after) if anchor):
                delta = number - n
                if self.annual:
                    if abs(delta) > 4 or abs(filename_year - (year + delta)) > 1:
                        return False
                else:
                    gap = min(3, 1 + ceil(abs(delta) / 6))
                    low, high = (year - 1, year + gap) if delta > 0 else (year - gap, year + 1)
                    if abs(delta) > 12 or not low <= filename_year <= high:
                        return False
        return not self._other_run(number, min(start, filename_year), max(start, filename_year))
