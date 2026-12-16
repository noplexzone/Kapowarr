"""Cached Comic Vine release windows; browsing never changes the library."""
from asyncio import run, wait_for
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from json import dumps, loads
from logging import getLogger
from pathlib import Path
from re import findall
from sqlite3 import Error, connect
from threading import Event, Lock, Thread
from time import time

from flask import current_app

from backend.base.custom_exceptions import (InvalidKeyValue,
                                            MetadataSourceRateLimitReached,
                                            VolumeNotMatched)
from backend.implementations.comicvine import ComicVine
from backend.internals.db import DBConnection, get_db


class DiscoverUnavailable(Exception):
    def __init__(self, retry_at=None):
        self.retry_at = _iso(retry_at) if retry_at is not None else None


class _BudgetReached(Exception):
    pass


_lock = Lock()
_pending = {}
_FRESH_FOR = 3 * 3600
_KEEP_FOR = 14 * 86400
_HISTORY = 180
_HOUR = 3600
_BUDGET = 60  # Combined issue and volume requests per app per rolling hour.
_WINDOW_MAX = 20  # Two resources, up to 10 pages each.
_RETRY_AFTER = 300

# Only dedicated publishers/imprints; the lightweight results lack genre data.
_MANGA_IMPRINTS = frozenset({
    'denpa', 'j novel club', 'kodansha', 'kodansha comics', 'kodansha usa',
    'one peace books', 'seven seas', 'seven seas entertainment', 'shogakukan',
    'shueisha', 'square enix books', 'tokyopop', 'vertical comics',
    'viz', 'viz communications', 'viz media', 'yen press',
})


def _manga_publisher(publisher):
    if not publisher:
        return False
    words = findall(r'\w+', publisher.casefold())
    return 'manga' in words or ' '.join(words) in _MANGA_IMPRINTS


def _iso(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


@contextmanager
def _store(path):
    # A rebuildable sidecar keeps snapshots out of library migrations and exports.
    with closing(connect(path)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS feeds (key TEXT PRIMARY KEY, data TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS requests (sent REAL NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS cooldowns (key TEXT PRIMARY KEY, until REAL NOT NULL)')
        yield db


def _budget_retry(db, now, reserve):
    row = db.execute('SELECT sent FROM requests WHERE sent > ? ORDER BY sent DESC LIMIT 1 OFFSET ?',
                     (now - _HOUR, _BUDGET - reserve)).fetchone()
    return row[0] + _HOUR if row else 0


def _record_request(path):
    with _store(path) as db:
        now = time()
        db.execute('BEGIN IMMEDIATE')
        if _budget_retry(db, now, 1):
            raise _BudgetReached
        db.execute('DELETE FROM requests WHERE sent <= ?', (now - _HOUR,))
        db.execute('INSERT INTO requests VALUES (?)', (now,))


async def _fetch(start, end, before_request):
    return await wait_for(ComicVine().discover_releases(start, end, before_request), timeout=25)


def _update(app, path, key, start, end, earliest, done):
    snapshot = None
    cooldown_key, delay = key, _RETRY_AFTER
    try:
        with app.app_context():
            cards, partial = run(_fetch(start, end, lambda: _record_request(path)))
        snapshot = {'cards': cards, 'partial': partial, 'start': start.isoformat(),
                    'end': end.isoformat(), 'cached_at': time()}
    except MetadataSourceRateLimitReached:
        cooldown_key, delay = 'provider', _HOUR
    except _BudgetReached:
        delay = 0
    except (InvalidKeyValue, VolumeNotMatched, TimeoutError, OSError, KeyError, TypeError, ValueError):
        pass
    except Exception as exc:
        getLogger(__name__).warning('Discover refresh failed (%s)', type(exc).__name__)
    finally:
        with _lock:
            try:
                with _store(path) as db:
                    db.execute("DELETE FROM feeds WHERE key != 'recent' AND key < ?", (earliest.isoformat(),))
                    db.execute('DELETE FROM cooldowns WHERE until <= ?', (time(),))
                    if snapshot is not None:
                        db.execute('INSERT OR REPLACE INTO feeds VALUES (?, ?)', (key, dumps(snapshot)))
                    elif delay:
                        db.execute('INSERT OR REPLACE INTO cooldowns VALUES (?, ?)',
                                   (cooldown_key, time() + delay))
            except (OSError, Error) as exc:
                getLogger(__name__).warning('Discover cache write failed (%s)', type(exc).__name__)
            finally:
                _pending.pop(path, None)
                done.set()


def _state(path, key, now):
    with _store(path) as db:
        row = db.execute('SELECT data FROM feeds WHERE key = ?', (key,)).fetchone()
        cooldown = db.execute('SELECT MAX(until) FROM cooldowns WHERE key IN (?, ?)',
                              (key, 'provider')).fetchone()[0] or 0
        retry = max(cooldown, _budget_retry(db, now, _WINDOW_MAX))
    snapshot = loads(row[0]) if row else None
    if snapshot and key == 'recent' and now - snapshot['cached_at'] >= _KEEP_FOR:
        snapshot = None
    return snapshot, retry


def discover_releases(before=None):
    newest = date.today() + timedelta(days=1)
    earliest = newest - timedelta(days=_HISTORY - 30)
    end = newest
    if before is not None:
        try:
            end = date.fromisoformat(before)
        except ValueError:
            raise InvalidKeyValue('before') from None
        if before != end.isoformat() or not earliest <= end <= newest - timedelta(days=30):
            raise InvalidKeyValue('before')
    start = end - timedelta(days=30)
    key = 'recent' if before is None else end.isoformat()
    path = Path(DBConnection.default_file).with_name('discover-cache.sqlite3')

    def fresh(snapshot, now):
        return bool(snapshot and (before is not None or (
            snapshot['end'] == end.isoformat() and now - snapshot['cached_at'] < _FRESH_FOR)))

    try:
        with _lock:
            now = time()
            snapshot, retry = _state(path, key, now)
            active = _pending.get(path)
            if not fresh(snapshot, now) and active is None and now >= retry:
                active = _pending[path] = (key, Event())
                Thread(target=_update, args=(current_app._get_current_object(), path, key, start, end,
                                             earliest, active[1]), name='DiscoverRefresh', daemon=True).start()
            pending = active[1] if active and active[0] == key else None
            waiting_for_other = active is not None and pending is None
        if snapshot is None and pending is not None:
            pending.wait(timeout=26)
            with _lock:
                snapshot, retry = _state(path, key, time())
        if snapshot is None:
            raise DiscoverUnavailable(max(retry, time() + 2) if waiting_for_other else retry or None)
    except (OSError, Error, ValueError):
        raise DiscoverUnavailable from None

    library = dict(get_db().execute('SELECT comicvine_id, MIN(id) FROM volumes GROUP BY comicvine_id').fetchall())
    cards = [{**card, 'library_id': library.get(card['comicvine_id'])} for card in snapshot['cards']
             if not _manga_publisher(card.get('publisher'))]
    snapshot_start = date.fromisoformat(snapshot['start'])
    stale = not fresh(snapshot, time())
    return {
        'series': cards, 'partial': snapshot['partial'], 'stale': stale,
        'refreshing': stale and pending is not None and not pending.is_set(),
        'retry_at': _iso(retry) if stale and retry > time() else None,
        'start': snapshot['start'], 'end': (date.fromisoformat(snapshot['end']) - timedelta(days=1)).isoformat(),
        'older_before': snapshot['start'] if earliest <= snapshot_start <= newest - timedelta(days=30) else None,
        'updated_at': _iso(snapshot['cached_at']),
    }
