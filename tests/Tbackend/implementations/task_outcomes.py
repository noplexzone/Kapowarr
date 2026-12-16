from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import Mock, patch

from backend.base.helpers import Singleton
from backend.features import tasks
from backend.internals.db import DBConnection, commit, get_db, setup_db
from backend.internals.server import Server
from backend.internals.settings import Settings


class TaskOutcomesTest(TestCase):
    def test_legacy_rows_and_attempt_outcomes_survive_setup(self):
        with TemporaryDirectory() as temp, patch.object(Singleton, '_instances', {}), \
                patch.object(DBConnection, 'default_file', str(Path(temp) / 'test.db')):
            app = Server().app
            with app.app_context():
                setup_db()
                db = get_db()
                db.execute('DROP TABLE task_history')
                db.execute('CREATE TABLE task_history (task_name, display_title, run_at)')
                db.execute("INSERT INTO task_history VALUES ('backup_db', 'Legacy', 1)")
                Settings().update({'database_version': 58})
                commit()
                setup_db()
                self.assertEqual(tasks.get_task_history()[0]['outcome'], None)
                handler = tasks.TaskHandler()
                for expected in ('completed', 'failed', 'interrupted'):
                    job = Mock(spec=tasks.Task, action='backup_db', display_title=expected, stop=False)
                    if expected == 'failed':
                        job.run.side_effect = RuntimeError('fixture error')
                    if expected == 'interrupted':
                        job.run.side_effect = lambda: setattr(job, 'stop', True)
                    handler.queue.append({'id': 1, 'task': job, 'thread': Thread()})
                    with patch.object(tasks, 'WebSocket'), patch.object(tasks, 'sleep'):
                        getattr(handler, '_TaskHandler__run_task')(1, job)
                    row = tasks.get_task_history()[0]
                    self.assertEqual(row['outcome'], expected)
                    self.assertIsNotNone(row['finished_at'])
                db.execute("INSERT INTO task_history VALUES ('backup_db', 'Stale', 2147483647, 'running', NULL, 'fixture')")
                commit()
                setup_db()
                self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
                self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
                auth = {'api_key': Settings().sv.api_key}
            client = app.test_client()
            route = '/api/system/tasks/history'
            self.assertEqual(client.get(route, query_string=auth, headers={'X-Api-Key': 'invalid'}).status_code, 401)
            response = client.get(route, headers={'X-Api-Key': auth['api_key']})
            self.assertEqual(response.status_code, 200)
            result = response.json['result']
            self.assertEqual([row['outcome'] for row in result],
                             ['interrupted', 'interrupted', 'failed', 'completed', None])
            self.assertIsNone(result[0]['finished_at'])
            plans = client.get('/api/system/tasks/planning', query_string=auth).json['result']
            self.assertEqual(next(row for row in plans if row['task_name'] == 'backup_db')['last_outcome'], 'interrupted')
