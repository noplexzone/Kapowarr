"""Shared, named library filters and their typed condition schema."""
from json import dumps, loads
from operator import eq, ge, gt, le, lt, ne
from sqlite3 import IntegrityError
from typing import Any, Dict, List, Optional

from backend.base.custom_exceptions import InvalidKeyValue
from backend.base.definitions import LibraryFilter
from backend.internals.db import get_db


MAX_RULES = 20
OPERATORS = {
    'text': {'contains': 'contains', 'not_contains': 'does not contain',
             'eq': 'is', 'ne': 'is not', 'starts': 'starts with', 'not_starts': 'does not start with',
             'ends': 'ends with', 'not_ends': 'does not end with'},
    'integer': {'eq': '=', 'gt': '>', 'gte': '≥', 'lt': '<', 'lte': '≤', 'ne': '≠'},
    'choice': {'eq': 'is', 'ne': 'is not'},
}
FIELDS = {
    'monitored': {'label': 'Monitored', 'kind': 'boolean'},
    'title': {'label': 'Title', 'kind': 'text'},
    'publisher': {'label': 'Publisher', 'kind': 'text'},
    'year': {'label': 'Year', 'kind': 'integer', 'min': 1, 'max': 9999},
    'volume_number': {'label': 'Volume Number', 'kind': 'integer'},
    'comicvine_id': {'label': 'Comic Vine ID', 'kind': 'integer', 'min': 1},
    'quality_profile_name': {'label': 'Quality Profile', 'kind': 'text'},
    'folder': {'label': 'Path', 'kind': 'text'},
    'root_folder': {'label': 'Root Folder Path', 'kind': 'root'},
    'missing_issues': {'label': 'Missing Issues', 'kind': 'integer'},
    'issue_count': {'label': 'Issue Count', 'kind': 'integer'},
    'issue_count_monitored': {'label': 'Issues Monitored', 'kind': 'integer'},
    'issues_downloaded': {'label': 'Issues Downloaded', 'kind': 'integer'},
    'wanted': {'label': 'Wanted', 'kind': 'boolean'},
    'monitor_new_issues': {'label': 'Monitor New Issues', 'kind': 'boolean'},
    'issue_progress': {'label': 'Issue Progress (%)', 'kind': 'integer', 'max': 100},
    'size_mib': {'label': 'Size on Disk (MiB)', 'kind': 'integer'},
}


def _normalize_rules(rules, *, allow_removed_roots=False):
    if not isinstance(rules, list) or not 1 <= len(rules) <= MAX_RULES:
        raise InvalidKeyValue('rules')
    result = []
    for rule in rules:
        if not isinstance(rule, dict) or rule.keys() != {'field', 'operator', 'value'}:
            raise InvalidKeyValue('rules')
        field, op, value = rule['field'], rule['operator'], rule['value']
        spec = FIELDS.get(field) if isinstance(field, str) else None
        if not spec:
            raise InvalidKeyValue('rules')
        kind = spec['kind']
        if not isinstance(op, str) or op not in OPERATORS.get(kind, OPERATORS['choice']):
            raise InvalidKeyValue('rules')
        if kind == 'text':
            if not isinstance(value, str) or not 1 <= len(value.strip()) <= 255:
                raise InvalidKeyValue('rules')
            value = value.strip()
        elif kind == 'boolean':
            if type(value) is not bool:
                raise InvalidKeyValue('rules')
        else:
            minimum = -(2**53 - 1) if kind == 'root' and allow_removed_roots else spec.get('min', int(kind == 'root'))
            if type(value) is not int or not minimum <= value <= spec.get('max', 2**53 - 1):
                raise InvalidKeyValue('rules')
        result.append({'field': field, 'operator': op, 'value': value})
    return result


_RULE_EXPRESSIONS = {
    'wanted': '(issue_count_monitored > issues_downloaded_monitored)',
    'issue_progress': '(100 * issues_downloaded / NULLIF(issue_count, 0))',
    'size_mib': '(COALESCE(total_size, 0) / 1048576)',
}
_NUMBER_COMPARISONS = {'eq': eq, 'ne': ne, 'gt': gt, 'gte': ge, 'lt': lt, 'lte': le}


def _matches_rule(current, kind, operator, value):
    if kind == 'text':
        current = (current or '').strip().lower()
        value = value.lower()
        if operator in ('eq', 'ne'):
            return _NUMBER_COMPARISONS[operator](current, value)
        negative = operator.startswith('not_')
        operation = operator.removeprefix('not_')
        matches = (value in current if operation == 'contains' else
                   current.startswith(value) if operation == 'starts' else current.endswith(value))
        return matches != negative
    if current is None:
        return False
    return _NUMBER_COMPARISONS[operator](current, value)


def library_rule_predicates(cursor, raw_rules):
    """Return validated, parameterized WHERE terms over the public volume query."""
    if raw_rules == []:
        return [], []
    rules = _normalize_rules(raw_rules, allow_removed_roots=True)
    cursor.connection.create_function('library_rule_matches', 4, _matches_rule, deterministic=True)
    clauses, parameters = [], []
    for rule in rules:
        field, operator, value = rule['field'], rule['operator'], rule['value']
        kind = FIELDS[field]['kind']
        if kind == 'root':
            # Both equality and inequality fail closed for an unavailable root.
            clauses.append('(?>0 AND EXISTS (SELECT 1 FROM root_folders WHERE id=?))')
            parameters.extend((value, value))
        clauses.append(f'library_rule_matches({_RULE_EXPRESSIONS.get(field, field)}, ?, ?, ?)')
        parameters.extend((kind, operator, value))
    return clauses, parameters


def list_library_filters() -> List[Dict[str, Any]]:
    rows = get_db().execute(_SELECT + ' ORDER BY name_key').fetchalldict()
    return [_preset(row) for row in rows]


_SELECT = """SELECT library_filters.*, rules FROM library_filters
             LEFT JOIN library_filter_rules ON filter_id = id"""


def _preset(row) -> Dict[str, Any]:
    preset = {'id': row['id'], 'name': row['name'], 'builtin': row['builtin'],
              'criteria': {key: row[key] for key in ('publisher', 'year', 'root', 'missing')}}
    if row['rules'] is not None:
        preset['rules'] = loads(row['rules'])
    return preset


def save_library_filter(data: Any, filter_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    if not isinstance(data, dict):
        raise InvalidKeyValue('criteria')
    rules = _normalize_rules(data['rules']) if 'rules' in data else None
    if rules is None and not isinstance(data.get('criteria'), dict):
        raise InvalidKeyValue('criteria')
    name = data.get('name')
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60:
        raise InvalidKeyValue('name')
    name = name.strip()
    builtin = '' if rules else data.get('builtin', '')
    if builtin not in ('', *(item.name.lower() for item in LibraryFilter)):
        raise InvalidKeyValue('builtin')
    criteria = {} if rules else data['criteria']
    if criteria.keys() - {'publisher', 'year', 'root', 'missing'}:
        raise InvalidKeyValue('criteria')
    publisher = criteria.get('publisher', '')
    if not isinstance(publisher, str) or len(publisher.strip()) > 255:
        raise InvalidKeyValue('publisher')
    year, root, missing = criteria.get('year'), criteria.get('root'), criteria.get('missing', False)
    if year is not None and (type(year) is not int or not 1 <= year <= 9999):
        raise InvalidKeyValue('year')
    if root is not None and (type(root) is not int or not 1 <= root <= 2**53 - 1):
        raise InvalidKeyValue('root')
    if type(missing) is not bool:
        raise InvalidKeyValue('missing')
    if not (rules or builtin or publisher.strip() or year or root or missing):
        raise InvalidKeyValue('criteria')

    cursor = get_db()
    try:
        # Resolve the root and write in one transaction so concurrent removal
        # cannot leave a preset pointing at an ID that SQLite can reuse.
        with cursor:
            roots = {rule['value'] for rule in rules or () if rule['field'] == 'root_folder'}
            if root is not None:
                roots.add(root)
            for folder in roots:
                if not cursor.execute('SELECT id FROM root_folders WHERE id=?;', (folder,)).exists():
                    raise InvalidKeyValue('rules' if rules else 'root')
            values = (name, name.casefold(), builtin, publisher.strip(), year, root, missing)
            if filter_id is None:
                cursor.execute('''INSERT INTO library_filters (name, name_key, builtin, publisher, year, root, missing)
                    VALUES (?, ?, ?, ?, ?, ?, ?);''', values)
                filter_id = cursor.lastrowid
            elif not cursor.execute('''UPDATE library_filters SET name=?, name_key=?, builtin=?, publisher=?,
                    year=?, root=?, missing=? WHERE id=?;''', (*values, filter_id)).rowcount:
                return None
            if rules:
                cursor.execute('INSERT OR REPLACE INTO library_filter_rules VALUES (?, ?);', (filter_id, dumps(rules)))
            else:
                cursor.execute('DELETE FROM library_filter_rules WHERE filter_id=?;', (filter_id,))
            return _preset(cursor.execute(_SELECT + ' WHERE id=?', (filter_id,)).fetchone())
    except IntegrityError:
        raise InvalidKeyValue('name', 'A filter with this name already exists') from None


def delete_library_filter(filter_id: int) -> bool:
    return bool(get_db().execute('DELETE FROM library_filters WHERE id=?;', (filter_id,)).rowcount)
