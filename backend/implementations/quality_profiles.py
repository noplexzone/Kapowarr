from dataclasses import dataclass
from json import dumps, loads
from sqlite3 import IntegrityError
from typing import Literal, Optional, TypedDict

from backend.base.custom_exceptions import InvalidKeyValue
from backend.base.definitions import DownloadType, SearchResultData
from backend.internals.db import get_db

DOWNLOAD_TYPES = {'usenet': DownloadType.USENET, 'ddl': DownloadType.DDL, 'torrent': DownloadType.TORRENT}


class ScoreRule(TypedDict):
    kind: Literal['provider', 'phrase']
    text: str
    points: int


@dataclass(frozen=True)
class QualityProfile:
    id: int
    name: str
    protocol: str
    rules: list[ScoreRule]
    download_order: Optional[list[str]] = None

    def priority(self, protocol: DownloadType) -> int:
        if self.download_order:
            return [DOWNLOAD_TYPES[key] for key in self.download_order].index(protocol)
        preferred = DOWNLOAD_TYPES.get(self.protocol)
        return int(preferred is not None and protocol != preferred)

    def matching_rules(self, result: SearchResultData) -> list[ScoreRule]:
        source = result['indexer_title'].strip().casefold()
        title = result['display_title'].casefold()
        return [rule for rule in self.rules if (
            rule['text'].casefold() == source if rule['kind'] == 'provider'
            else rule['text'].casefold() in title
        )]

    def score(self, result: SearchResultData) -> int:
        return sum(rule['points'] for rule in self.matching_rules(result))


def _profile(row: dict) -> QualityProfile:
    order = row['download_order']
    return QualityProfile(row['id'], row['name'], row['protocol'], loads(row['rules']), order.split(',') if order else None)


def list_profiles() -> list[QualityProfile]:
    return [_profile(row) for row in get_db().execute(
        'SELECT * FROM quality_profiles ORDER BY id != 1, name COLLATE NOCASE'
    ).fetchalldict()]


def volume_profile_id(volume_id: int) -> int:
    row = get_db().execute(
        'SELECT profile_id FROM volume_quality_profiles WHERE volume_id = ?', (volume_id,)
    ).fetchone()
    return row[0] if row else 1


def volume_profile(volume_id: int) -> QualityProfile:
    row = get_db().execute('''
        SELECT * FROM quality_profiles WHERE id = COALESCE(
            (SELECT profile_id FROM volume_quality_profiles WHERE volume_id = ?), 1)
    ''', (volume_id,)).fetchonedict()
    assert row is not None
    return _profile(row)


def validate_profile_id(value) -> int:
    if type(value) is not int or not 1 <= value < 2**63 or not get_db().execute(
        'SELECT 1 FROM quality_profiles WHERE id = ?', (value,)
    ).fetchone():
        raise InvalidKeyValue('quality_profile_id')
    return value


def set_volume_profile(volume_id: int, profile_id: int) -> None:
    if profile_id == 1:
        get_db().execute('DELETE FROM volume_quality_profiles WHERE volume_id = ?', (volume_id,))
    else:
        get_db().execute('''
            INSERT INTO volume_quality_profiles (volume_id, profile_id) VALUES (?, ?)
            ON CONFLICT(volume_id) DO UPDATE SET profile_id = excluded.profile_id
        ''', (volume_id, profile_id))


def save_profile(data, profile_id: Optional[int] = None) -> Optional[QualityProfile]:
    if not isinstance(data, dict):
        raise InvalidKeyValue('profile')
    name, protocol, rules = (data.get(key) for key in ('name', 'protocol', 'rules'))
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
        raise InvalidKeyValue('name')
    if protocol not in ('any', 'usenet', 'ddl'):
        raise InvalidKeyValue('protocol')
    order = data.get('download_order')
    if order is not None and (not isinstance(order, list) or len(order) != len(DOWNLOAD_TYPES)
                              or not all(isinstance(key, str) for key in order)
                              or set(order) != DOWNLOAD_TYPES.keys()):
        raise InvalidKeyValue('download_order')
    if not isinstance(rules, list) or len(rules) > 100:
        raise InvalidKeyValue('rules')

    clean_rules: list[ScoreRule] = []
    seen = set()
    for rule in rules:
        if not isinstance(rule, dict):
            raise InvalidKeyValue('rules')
        kind, text, points = (rule.get(key) for key in ('kind', 'text', 'points'))
        if (kind not in ('provider', 'phrase') or not isinstance(text, str)
                or not 1 <= len(text.strip()) <= 160 or type(points) is not int
                or not -1000 <= points <= 1000):
            raise InvalidKeyValue('rules')
        text = text.strip()
        key = kind, text.casefold()
        if key in seen:
            raise InvalidKeyValue('rules')
        seen.add(key)
        clean_rules.append({'kind': kind, 'text': text, 'points': points})

    cursor = get_db()
    values = (name.strip(), protocol, dumps(clean_rules), ','.join(order) if order else None)
    try:
        if profile_id is None:
            profile_id = cursor.execute('INSERT INTO quality_profiles (name, protocol, rules, download_order) VALUES (?, ?, ?, ?)', values).lastrowid
            assert profile_id is not None
        elif not cursor.execute('UPDATE quality_profiles SET name = ?, protocol = ?, rules = ?, download_order = ? WHERE id = ?', (*values, profile_id)).rowcount:
            return None
    except IntegrityError as exc:
        raise InvalidKeyValue('name') from exc
    return QualityProfile(profile_id, values[0], protocol, clean_rules, order)


def delete_profile(profile_id: int) -> bool:
    if profile_id == 1:
        raise InvalidKeyValue('quality_profile_id')
    return bool(get_db().execute('DELETE FROM quality_profiles WHERE id = ?', (profile_id,)).rowcount)