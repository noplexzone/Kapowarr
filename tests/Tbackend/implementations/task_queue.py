from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from sqlite3 import connect
from tempfile import TemporaryDirectory
from threading import Event, Thread, local
from unittest import TestCase
from unittest.mock import patch

from backend.base.definitions import EnqueuingDownloadFailureReason, Task
from backend.base.custom_exceptions import EnqueuingDownloadFailure, TaskNotDeletable
from backend.features import tasks


class LibraryJob(Task):
    action = 'library-test'
    display_title = 'Library test'
    stop = False
    message = ''
    @property
    def volume_id(self):
        return 1597

    @property
    def issue_id(self):
        return None

    def __init__(self, run):
        self._run = run

    def run(self):
        return self._run()


class SearchJob(LibraryJob, tasks.DownloadTask):
    action = 'search-test'


class TaskQueueTests(TestCase):
    def test_concurrent_volume_search_requests_share_one_pending_task(self):
        handler = object.__new__(tasks.TaskHandler)
        handler.__init__()
        with (patch.object(tasks, 'Server') as server,
              patch.object(tasks, 'WebSocket') as ws,
              patch.object(handler, '_process_queue'),
              ThreadPoolExecutor(max_workers=8) as pool):
            ids = list(pool.map(lambda _: handler.add(tasks.AutoSearchVolume(1597)), range(32)))

        self.assertEqual(ids, [ids[0]] * 32)
        self.assertEqual(len(handler.queue), 1)
        server.return_value.get_db_thread.assert_called_once()
        ws.return_value.emit.assert_called_once()

    def test_search_reuses_running_task_without_merging_distinct_targets(self):
        handler = object.__new__(tasks.TaskHandler)
        handler.__init__()
        with (patch.object(tasks, 'Server') as server,
              patch.object(tasks, 'WebSocket'), patch.object(handler, '_process_queue')):
            volume = handler.add(tasks.AutoSearchVolume(1597))
            server.return_value.get_db_thread.return_value.is_alive.return_value = True
            self.assertTrue(handler.get_one(volume)['running'])
            self.assertEqual(handler.add(tasks.AutoSearchVolume(1597)), volume)
            issue = handler.add(tasks.AutoSearchIssue(1597, 12))
            self.assertEqual(handler.add(tasks.AutoSearchIssue(1597, 12)), issue)
            other_issue = handler.add(tasks.AutoSearchIssue(1597, 13))
            other_volume = handler.add(tasks.AutoSearchVolume(1598))
            self.assertEqual(len({volume, issue, other_issue, other_volume}), 4)
            handler.queue.pop(0)  # The original volume search has finished.
            self.assertNotEqual(handler.add(tasks.AutoSearchVolume(1597)), volume)

    def test_auto_search_reports_attempts_and_distinguishes_skips_from_failures(self):
        handler = object.__new__(tasks.TaskHandler)
        handler.__init__()
        job = tasks.AutoSearchVolume(1597)
        handler.queue.append({'id': 1, 'task': job, 'thread': Thread()})
        selections = [{'link': link, 'indexer_id': 1} for link in ('new', 'duplicate', 'failure')]
        with (patch.object(tasks, 'Volume'), patch.object(tasks, 'WebSocket') as ws,
              patch.object(tasks, 'auto_search', return_value=selections),
              patch.object(tasks, 'get_db'), patch.object(tasks, 'commit'),
              patch.object(tasks.DownloadHandler, 'add', side_effect=[
                  [{'id': 9}], [], EnqueuingDownloadFailure(EnqueuingDownloadFailureReason.NO_WORKING_LINKS)
              ]), patch('backend.features.download_queue.commit'),
              patch('backend.features.download_queue.sleep'),
              patch.object(tasks, 'DownloadHandler', return_value=object.__new__(tasks.DownloadHandler))):
            getattr(handler, '_TaskHandler__run_task')(1, job)

        bodies = [call.args[0].get_body() for call in ws.return_value.emit.call_args_list]
        for index in range(1, 4):
            self.assertTrue(bodies[index]['message'].endswith(f'Queuing release {index} of 3'))
        self.assertTrue(bodies[-1]['search_summary'].endswith(
            'Queued 1 of 3 selected releases · 1 skipped · 1 could not be queued'))

    def test_library_writes_finish_while_release_provider_is_waiting(self):
        handler = object.__new__(tasks.TaskHandler)
        handler.__init__()
        waiting, release, library_done, next_search = (Event() for _ in range(4))
        selection = [('example', 1, 1597, None)]
        with TemporaryDirectory() as folder:
            database = folder + '/tasks.sqlite'
            with closing(connect(database)) as db:
                db.execute('CREATE TABLE task_history (task_name, display_title, run_at, outcome, finished_at, run_token)')
                db.execute('CREATE TABLE library (action)')

            thread_state = local()

            def cursor():
                return thread_state.db.cursor()

            def threaded(target, name, args):
                def run():
                    with closing(connect(database, timeout=0.5)) as db:
                        thread_state.db = db
                        target(*args)
                return Thread(target=run, name=name)

            def grab(entries):
                self.assertEqual(len(list(entries)), 1)
                waiting.set()
                release.wait(10)
                return 0

            def rename():
                c = cursor()
                c.execute("INSERT INTO library VALUES ('rename')")
                c.connection.commit()

            def scan():
                c = cursor()
                self.assertEqual(c.execute('SELECT action FROM library').fetchone()[0], 'rename')
                c.execute("INSERT INTO library VALUES ('scan')")
                c.connection.commit()
                library_done.set()

            with patch.object(tasks, 'Server') as server, patch.object(tasks, 'WebSocket'), \
                    patch.object(tasks, 'get_db', side_effect=cursor), \
                    patch.object(tasks, 'commit', side_effect=lambda: cursor().connection.commit()), \
                    patch.object(tasks, 'DownloadHandler') as downloads:
                server.return_value.get_db_thread.side_effect = threaded
                downloads.return_value.add_multiple.side_effect = grab
                try:
                    search_id = handler.add(SearchJob(lambda: selection))
                    self.assertTrue(waiting.wait(3))
                    handler.add(SearchJob(lambda: next_search.set()))
                    handler.add(LibraryJob(rename))
                    handler.add(LibraryJob(scan))
                    self.assertTrue(library_done.wait(3))
                    self.assertFalse(next_search.is_set())
                    self.assertTrue(handler.get_one(search_id)['running'])
                    with self.assertRaises(TaskNotDeletable):
                        handler.remove(search_id)
                    release.set()
                    self.assertTrue(next_search.wait(3))
                finally:
                    release.set()
                    handler.stop_handle()
