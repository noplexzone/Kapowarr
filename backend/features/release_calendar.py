from datetime import date

from backend.base.custom_exceptions import InvalidKeyValue
from backend.internals.db import get_db


def calendar_issues(start: str, end: str, monitored_only: bool) -> list[dict]:
    for key, value in (('start', start), ('end', end)):
        try:
            parsed = date.fromisoformat(value)
            if parsed.isoformat() != value:
                raise ValueError
        except (TypeError, ValueError):
            raise InvalidKeyValue(key) from None
    if not 1 <= (date.fromisoformat(end) - date.fromisoformat(start)).days <= 62:
        raise InvalidKeyValue('end')

    return get_db().execute('''
        SELECT i.id, i.volume_id, v.title AS volume_title, v.year AS volume_year,
               v.volume_number, i.title, i.issue_number, i.date,
               (v.monitored AND i.monitored) AS monitored,
               EXISTS(SELECT 1 FROM issues_files WHERE issue_id = i.id) AS downloaded
        FROM issues i JOIN volumes v ON v.id = i.volume_id
        WHERE i.date >= ? AND i.date < ? AND date(i.date, '+0 days') = i.date
            AND (NOT ? OR (v.monitored AND i.monitored))
        ORDER BY i.date, v.title COLLATE NOCASE, v.year, v.volume_number,
                 i.calculated_issue_number, i.id
    ''', (start, end, monitored_only)).fetchalldict()