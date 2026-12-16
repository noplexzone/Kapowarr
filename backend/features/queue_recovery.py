"""Operator-controlled queue recovery without loading any download clients' jobs."""

from os import environ

from backend.base.custom_exceptions import InvalidKeyValue
from backend.base.definitions import KapowarrException
from backend.internals.db import ImportWriterBusy, begin_import_write, get_db


def queue_paused() -> bool:
    return environ.get('KAPOWARR_PAUSE_QUEUE') == '1'


class QueueRecoveryConflict(KapowarrException):
    @property
    def api_response(self):
        return {'error': type(self).__name__, 'code': 409, 'result': {'message': str(self)}}


def require_running_queue() -> None:
    if queue_paused():
        raise QueueRecoveryConflict('Background jobs are paused for queue recovery.')


def recovery_rows():
    return [dict(row) for row in get_db().execute('''
        SELECT id, volume_id, client_type, needs_import FROM download_queue ORDER BY id
    ''')]


def cancel_recovery_rows(data):
    if not queue_paused():
        raise QueueRecoveryConflict('Restart in queue recovery mode first.')

    def ids(key):
        value = data.get(key) if isinstance(data, dict) else None
        if (not isinstance(value, list) or not value or len(value) > 10000
                or any(type(i) is not int or not 0 < i < 2**63 for i in value)
                or len(value) != len(set(value))):
            raise InvalidKeyValue(key)
        return set(value)

    cancel = ids('incomplete_ids')
    keep = ids('protected_ids')
    if cancel & keep:
        raise QueueRecoveryConflict('Incomplete and protected IDs overlap.')

    cursor = get_db()
    try:
        begin_import_write(cursor)
    except ImportWriterBusy as exc:
        raise QueueRecoveryConflict('The database is busy; no queue rows were removed.') from exc
    with cursor.connection:
        rows = recovery_rows()
        if cancel | keep != {row['id'] for row in rows}:
            raise QueueRecoveryConflict('The selection does not account for the current persisted queue.')
        if any(row['needs_import'] and row['id'] in cancel for row in rows):
            raise QueueRecoveryConflict('A selected row is marked as needing import.')
        cursor.executemany('DELETE FROM download_queue WHERE id=?', [(i,) for i in sorted(cancel)])
    return {'removed_ids': sorted(cancel), 'protected_ids': sorted(keep)}