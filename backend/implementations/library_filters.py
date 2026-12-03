"""Named presets for the existing library filters."""
from sqlite3 import IntegrityError
from typing import Any, Dict, List, Optional

from backend.base.custom_exceptions import InvalidKeyValue
from backend.base.definitions import LibraryFilter
from backend.internals.db import get_db


def list_library_filters() -> List[Dict[str, Any]]:
    rows = get_db().execute('''SELECT id, name, builtin, publisher, year, root, missing
        FROM library_filters ORDER BY name_key;''').fetchalldict()
    return [_preset(row) for row in rows]


def _preset(row) -> Dict[str, Any]:
    return {'id': row['id'], 'name': row['name'], 'builtin': row['builtin'],
            'criteria': {key: row[key] for key in ('publisher', 'year', 'root', 'missing')}}


def save_library_filter(data: Any, filter_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    if not isinstance(data, dict) or not isinstance(data.get('criteria'), dict):
        raise InvalidKeyValue('criteria')
    name = data.get('name')
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60:
        raise InvalidKeyValue('name')
    name = name.strip()
    builtin = data.get('builtin', '')
    if builtin not in ('', *(item.name.lower() for item in LibraryFilter)):
        raise InvalidKeyValue('builtin')
    criteria = data['criteria']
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
    if not (builtin or publisher.strip() or year or root or missing):
        raise InvalidKeyValue('criteria')

    cursor = get_db()
    try:
        # Resolve the root and write in one transaction so concurrent removal
        # cannot leave a preset pointing at an ID that SQLite can reuse.
        with cursor:
            if root is not None and not cursor.execute('SELECT id FROM root_folders WHERE id=?;', (root,)).exists():
                raise InvalidKeyValue('root')
            values = (name, name.casefold(), builtin, publisher.strip(), year, root, missing)
            if filter_id is None:
                cursor.execute('''INSERT INTO library_filters (name, name_key, builtin, publisher, year, root, missing)
                    VALUES (?, ?, ?, ?, ?, ?, ?);''', values)
                filter_id = cursor.lastrowid
            elif not cursor.execute('''UPDATE library_filters SET name=?, name_key=?, builtin=?, publisher=?,
                    year=?, root=?, missing=? WHERE id=?;''', (*values, filter_id)).rowcount:
                return None
            return _preset(cursor.execute('SELECT * FROM library_filters WHERE id=?;', (filter_id,)).fetchone())
    except IntegrityError:
        raise InvalidKeyValue('name', 'A filter with this name already exists') from None


def delete_library_filter(filter_id: int) -> bool:
    return bool(get_db().execute('DELETE FROM library_filters WHERE id=?;', (filter_id,)).rowcount)
