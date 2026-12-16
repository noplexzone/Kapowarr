"""Durable summary of the most recent confirmed metadata tagging run."""
from contextlib import closing, contextmanager
from pathlib import Path
from sqlite3 import connect
from time import time
from uuid import uuid4

from backend.internals.db import DBConnection

_SESSION = uuid4().hex
_ACTIVE = ('queued', 'running')


@contextmanager
def _store(write=False):
    path = Path(DBConnection.default_file).absolute().with_name('metadata-progress.sqlite')
    if not write and not path.is_file():
        yield None
        return
    target = str(path) if write else path.as_uri() + '?mode=ro'
    with closing(connect(target, uri=not write)) as db, db:
        if write:
            db.execute('''CREATE TABLE IF NOT EXISTS run (
                slot INTEGER PRIMARY KEY CHECK (slot=1), id TEXT NOT NULL,
                session TEXT NOT NULL, state TEXT NOT NULL, total INTEGER NOT NULL,
                updated INTEGER NOT NULL DEFAULT 0, skipped INTEGER NOT NULL DEFAULT 0,
                failed INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT '',
                changed INTEGER NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS outcome (
                file_id INTEGER PRIMARY KEY, file TEXT NOT NULL,
                status TEXT NOT NULL, reason TEXT NOT NULL)''')
            db.execute("CREATE INDEX IF NOT EXISTS held_outcome ON outcome(status) WHERE status='held'")
        yield db


def start_run(job_id, total):
    with _store(write=True) as db:
        db.execute('BEGIN IMMEDIATE')
        active = db.execute('SELECT state FROM run WHERE session=?', (_SESSION,)).fetchone()
        if active and active[0] in _ACTIVE:
            return False
        db.execute('DELETE FROM outcome')
        db.execute('''INSERT OR REPLACE INTO run(slot,id,session,state,total,changed)
                      VALUES (1,?,?, 'queued',?,?)''', (job_id, _SESSION, total, int(time())))
    return True


def set_state(job_id, state, reason=''):
    with _store(write=True) as db:
        db.execute('UPDATE run SET state=?,reason=?,changed=? WHERE id=?',
                   (state, reason, int(time()), job_id))


def add_result(job_id, result):
    status = result['status']
    if status not in ('updated', 'skipped', 'failed', 'held'):
        raise ValueError('Invalid metadata result')
    with _store(write=True) as db:
        count = f'{status}={status}+1,' if status != 'held' else ''
        changed = db.execute(f'UPDATE run SET {count}changed=? WHERE id=? AND state=\'running\'',
                             (int(time()), job_id))
        if changed.rowcount != 1:
            raise RuntimeError('Metadata checkpoint is not active')
        db.execute('INSERT INTO outcome VALUES (?,?,?,?)',
                   (result['file_id'], result['before'], status, result['message']))


def read_run(details=False):
    with _store() as db:
        if db is None:
            return None
        db.execute('BEGIN')
        row = db.execute('SELECT id,session,state,total,updated,skipped,failed,reason,changed FROM run').fetchone()
        if row is None:
            return None
        job_id, session, state, total, updated, skipped, failed, reason, changed = row
        if session != _SESSION and state in _ACTIVE:
            state = 'interrupted'
            reason = 'Kapowarr restarted before the run finished. Review the library again before applying changes.'
        held = db.execute("SELECT COUNT(*) FROM outcome WHERE status='held'").fetchone()[0]
        result = dict(id=job_id, state=state, total=total, processed=updated + skipped + failed + held,
                      updated=updated, skipped=skipped, failed=failed, held=held, reason=reason, changed=changed)
        if details:
            result['exceptions'] = [dict(file=file, status=status, reason=message) for file, status, message in
                                    db.execute("SELECT file,status,reason FROM outcome WHERE status!='updated' OR reason!='' ORDER BY rowid DESC LIMIT 100")]
            result['reasons'] = [dict(reason=reason, count=count) for reason, count in db.execute(
                "SELECT reason,COUNT(*) FROM outcome WHERE status!='updated' OR reason!='' GROUP BY reason ORDER BY COUNT(*) DESC LIMIT 20")]
        return result
