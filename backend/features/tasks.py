# -*- coding: utf-8 -*-

from __future__ import annotations

from abc import abstractmethod
from threading import RLock
from time import sleep, time
from typing import TYPE_CHECKING, Any, Dict, List, Tuple, Type, TypeVar, Union
from uuid import uuid4

from backend.base.custom_exceptions import (InvalidKeyValue,
                                            TaskNotDeletable, TaskNotFound)
from backend.base.definitions import QueuedTaskData, Task
from backend.base.helpers import Singleton, get_schedules_next_run
from backend.base.logging import LOGGER
from backend.features.download_queue import DownloadHandler
from backend.features.queue_recovery import queue_paused, require_running_queue
from backend.features.library_health import maintain_library
from backend.features.search_discover import discover_downloads
from backend.features.search_full import auto_search
from backend.implementations.conversion import mass_convert
from backend.implementations.naming import mass_rename
from backend.implementations.volumes import Volume, refresh_and_scan
from backend.internals.db import commit, get_db
from backend.internals.db_backup_import import backup_database
from backend.internals.server import (Server, TaskAddedEvent, TaskEndedEvent,
                                      TaskStatusEvent, WebSocket)

if TYPE_CHECKING:
    from threading import Timer


# region Task Handler
TASK_INTERVALS = {
    # Note: If there are tasks that should be run at the same time,
    #   but per se after each other, put them in that order in the dict.
    'update_all': '0 * * * *', # every hour at minute 0
    'backup_db': '0 0 * * 1', # every Monday at 00:00
    'rss_sync': '0,30 * * * *' # every half hour
}


TaskType = TypeVar(
    "TaskType",
    bound=Task
)


class TaskHandler(metaclass=Singleton):
    tasks: Dict[str, Type[Task]] = {}

    def __init__(self) -> None:
        self.queue: List[QueuedTaskData] = []
        self.task_interval_waiter: Union[Timer, None] = None
        self._queue_lock = RLock()
        self._next_id = 1
        self._stopping = False
        self._maintenance_results = {}

    @classmethod
    def register_task(cls, identifier: str):
        """Register a task.

        ```
        @TaskHandler.register_task("my_task")
        class MyTask(Task):
            ...
        ```

        Args:
            identifier (str): The string identifier for the task.

        Raises:
            RuntimeError: A task for the given identifier is already registered.
        """
        def wrapper(action: Type[TaskType]) -> Type[TaskType]:
            if identifier in cls.tasks:
                raise RuntimeError(
                    f"Task with {identifier=} registered multiple times"
                )
            action.action = identifier
            cls.tasks[identifier] = action
            return action
        return wrapper

    @classmethod
    def get_task_class(cls, identifier: str) -> Type[Task]:
        """Get a task implementation based on its identifier.

        Args:
            identifier (str): The identifer of the class.

        Raises:
            TaskNotFound: No task implementation found with the given identifier.

        Returns:
            Type[Task]: The task implementation.
        """
        try:
            return cls.tasks[identifier]
        except KeyError:
            raise TaskNotFound(identifier)

    def __run_task(self, task_id: int, task: Task) -> None:
        """Run a task.

        Args:
            task (Task): The task to run.
        """
        LOGGER.debug(f'Running task {task.display_title}')

        socket = WebSocket()
        token = uuid4().hex
        recorded = False
        outcome = 'completed'
        try:
            get_db().execute(
                "INSERT INTO task_history (task_name, display_title, run_at, outcome, run_token) "
                "VALUES (?, ?, ?, 'running', ?)",
                (task.action, task.display_title, round(time()), token)
            )
            commit()
            recorded = True
            result = task.run()
            if not task.stop:
                if isinstance(task, DownloadTask) and result:
                    commit()
                    total = len(result)
                    search = isinstance(task, AutoSearchTask)
                    if not search:
                        task.message = f'{task.display_title}: Queuing {total} selected releases'
                        socket.emit(TaskStatusEvent(task.message))

                    def entries():
                        for number, (link, indexer_id, volume_id, issue_id, *mode) in enumerate(result, 1):
                            if task.stop:
                                break
                            if isinstance(task, AutoSearchTask):
                                task.report(f'Queuing release {number} of {total}')
                            yield (link, indexer_id, volume_id, issue_id, False, *mode)

                    if isinstance(task, AutoSearchTask):
                        skipped = 0

                        def note_skip():
                            nonlocal skipped
                            skipped += 1

                        failures = DownloadHandler().add_multiple(entries(), on_skip=note_skip)
                        if failures:
                            outcome = 'partial'
                        if not task.stop:
                            queued = total - failures - skipped
                            task.search_summary = f'{task.search_target} — Queued {queued} of {total} selected releases'
                            if skipped:
                                task.search_summary += f' · {skipped} skipped'
                            if failures:
                                task.search_summary += f' · {failures} could not be queued'
                    elif (failures := DownloadHandler().add_multiple(entries())):
                        outcome = 'partial'
                        task.message = (
                            f'{task.display_title}: Could not queue {failures} of '
                            f'{len(result)} selected releases. Check the logs for details.'
                        )
                        socket.emit(TaskStatusEvent(task.message))
                        sleep(4)

                if isinstance(task, AutoSearchTask) and not task.stop and not result:
                    task.search_summary = task.message

        except Exception:
            outcome = 'failed'
            get_db().connection.rollback()
            LOGGER.exception(
                'An error occured while trying to run a task: ')
            if isinstance(task, AutoSearchTask):
                task.search_summary = f'{task.search_target} — Auto Search stopped unexpectedly. Check the logs.'
                task.message = task.search_summary
            else:
                task.message = 'AN ERROR OCCURED'
            socket.emit(TaskStatusEvent(task.message))
            sleep(1.5)

        finally:
            if recorded:
                try:
                    get_db().execute(
                        'UPDATE task_history SET outcome = ?, finished_at = ? WHERE run_token = ?',
                        ('interrupted' if task.stop and outcome != 'failed' else outcome,
                         round(time()), token)
                    )
                    commit()
                except Exception:
                    get_db().connection.rollback()
                    LOGGER.exception('Could not save task run outcome')
            with self._queue_lock:
                self._remember_maintenance(task)
                self.queue.remove(self.__get_raw_entry(task_id))
                try:
                    if not self._stopping:
                        socket.emit(TaskEndedEvent(task))
                finally:
                    self._process_queue()

        return

    def _process_queue(self) -> None:
        """
        Handle the queue. In the case that there is something in the queue and
        it isn't already running, start the task. This can safely be called
        multiple times while a task is going or while there is nothing in the queue.
        """
        with self._queue_lock:
            if self._stopping:
                return
            # Each lane is FIFO. Keep library jobs serialized with each other,
            # but never put them behind indexer or download-provider requests.
            seen = set()
            for entry in self.queue:
                lane = isinstance(entry['task'], DownloadTask)
                if lane not in seen:
                    seen.add(lane)
                    if not entry['thread'].is_alive():
                        entry['thread'].start()

    def add(self, task: Task) -> int:
        """Add a task to the queue.

        Args:
            task (Task): The task to add to the queue.

        Returns:
            int: The ID of the entry in the queue, reused for an identical Auto Search.
        """
        require_running_queue()
        LOGGER.debug(f'Adding task to queue: {task.display_title}')
        with self._queue_lock:
            if isinstance(task, AutoSearchTask):
                for entry in self.queue:
                    queued = entry['task']
                    if (queued.action == task.action
                            and queued.volume_id == task.volume_id
                            and queued.issue_id == task.issue_id):
                        return entry['id']
            task_id = self._next_id
            self._next_id += 1
            self.queue.append({
                'id': task_id,
                'task': task,
                'thread': Server().get_db_thread(
                    target=self.__run_task,
                    name=f"TaskThread-{task_id}",
                    args=(task_id, task)
                )
            })
            LOGGER.info(f'Added task: {task.display_title} ({task_id})')
            try:
                WebSocket().emit(TaskAddedEvent(task))
            finally:
                self._process_queue()
            return task_id

    @staticmethod
    def task_for_volume_running(volume_id: int) -> bool:
        """Whether or not there is a task in the queue that targets the volume.

        Args:
            volume_id (int): The volume ID to check for.

        Returns:
            bool: Whether or not a task is in the queue targeting the volume.
        """
        handler = TaskHandler()
        with handler._queue_lock:
            return any(isinstance(t['task'], LibraryTask) or t['task'].volume_id == volume_id
                       for t in handler.queue)

    def __check_intervals(self) -> None:
        "Check if any interval task needs to be run and add to queue if so"
        LOGGER.debug('Checking task intervals')
        current_time = time()

        cursor = get_db()
        interval_tasks = cursor.execute(
            "SELECT task_name, schedule, next_run FROM task_intervals;"
        ).fetchall()
        LOGGER.debug(f'Task intervals: {list(map(dict, interval_tasks))}')
        for task in interval_tasks:
            if task['next_run'] <= current_time:
                # Add task to queue
                TaskClass = self.tasks[task['task_name']]
                if TaskClass is UpdateAll:
                    inst = TaskClass(allow_skipping=True)
                else:
                    inst = TaskClass()
                self.add(inst)

                # Update next_run from cron schedule
                next_run = get_schedules_next_run(task["schedule"])
                cursor.execute(
                    "UPDATE task_intervals SET next_run = ? WHERE task_name = ?;",
                    (next_run, task['task_name']))

        self.handle_intervals()
        return

    def handle_intervals(self) -> None:
        "Find next time an interval task needs to be run"
        if queue_paused():
            return
        next_run: int = get_db().execute(
            "SELECT MIN(next_run) FROM task_intervals"
        ).fetchone()[0]
        timedelta = next_run - round(time()) + 1
        LOGGER.debug(f'Next interval task is in {timedelta} seconds')

        with self._queue_lock:
            if not self._stopping:
                self.task_interval_waiter = Server().get_db_timer_thread(
                    interval=timedelta,
                    target=self.__check_intervals,
                    name="TaskIntervalThread"
                )
                self.task_interval_waiter.start()
        return

    def update_task_schedule(self, task_identifier: str, schedule: str) -> None:
        """Update the cron schedule for a background task.

        Args:
            task_identifier (str): The identifier of the task to change it for.
            schedule (str): The cron schedule to set.

        Raises:
            TaskNotFound: No task found with the given identifier.
            InvalidKeyValue: Invalid cron schedule.
        """
        # Validate task exists
        self.get_task_class(task_identifier)

        # Validate schedule string
        try:
            next_run = get_schedules_next_run(schedule)
        except ValueError:
            raise InvalidKeyValue('schedule', schedule)

        get_db().execute(
            """
            UPDATE task_intervals
            SET schedule = ?, next_run = ?
            WHERE task_name = ?;
            """,
            (schedule, next_run, task_identifier)
        )

        self.handle_intervals()
        return

    def stop_handle(self) -> None:
        "Stop the task handler"
        LOGGER.debug('Stopping task thread')

        with self._queue_lock:
            self._stopping = True
            if self.task_interval_waiter:
                self.task_interval_waiter.cancel()
            active = [entry for entry in self.queue if entry['thread'].is_alive()]
            self.queue[:] = active
            for entry in active:
                entry['task'].stop = True
        for entry in active:
            entry['thread'].join()

        return

    def __format_entry(self, task: QueuedTaskData) -> Dict[str, Any]:
        """Format a queue entry for API response.

        Args:
            task (QueuedTaskData): The queue entry.

        Returns:
            Dict[str, Any]: The formatted queue entry.
        """
        return {
            'id': task['id'],
            'action': task['task'].action,
            'display_title': task['task'].display_title,
            'running': task['thread'].is_alive(),
            'message': task['task'].message,
            'volume_id': task['task'].volume_id,
            'issue_id': task['task'].issue_id
        }

    def get_all(self) -> List[Dict[str, Any]]:
        """Get all tasks in the queue.

        Returns:
            List[Dict[str, Any]]: A list with all tasks in the queue.
        """
        with self._queue_lock:
            return [self.__format_entry(t) for t in self.queue]

    def get_one(self, task_id: int) -> Dict[str, Any]:
        """Get one task from the queue based on its ID.

        Args:
            task_id (int): The ID of the task to get from the queue.

        Raises:
            TaskNotFound: The ID doesn't match with any task in the queue.

        Returns:
            Dict[str, Any]: The info of the task in the queue.
        """
        with self._queue_lock:
            return self.__format_entry(self.__get_raw_entry(task_id))

    def _remember_maintenance(self, task):
        if isinstance(task, LibraryMaintenance):
            self._maintenance_results[task.job_id] = task.snapshot()
            if len(self._maintenance_results) > 50:
                del self._maintenance_results[next(iter(self._maintenance_results))]

    def get_maintenance_result(self, job_id):
        with self._queue_lock:
            for entry in self.queue:
                task = entry['task']
                if isinstance(task, LibraryMaintenance) and task.job_id == job_id:
                    return task.snapshot()
            return self._maintenance_results.get(job_id)

    def __get_raw_entry(self, task_id: int) -> QueuedTaskData:
        """Get the raw entry from the queue based on its ID.

        Args:
            task_id (int): The ID of the task to get from the queue.

        Raises:
            TaskNotFound: The ID doesn't match with any task in the queue.

        Returns:
            QueuedTaskData: The raw entry of the task in the queue.
        """
        for entry in self.queue:
            if entry['id'] == task_id:
                return entry
        raise TaskNotFound(task_id)

    def remove(self, task_id: int) -> None:
        """Remove a task from the queue.

        Args:
            task_id (int): The ID of the task to delete from the queue.

        Raises:
            TaskNotDeletable: The task is not allowed to be deleted from the queue.
            TaskNotFound: The id doesn't map to any task in the queue.
        """
        with self._queue_lock:
            task = self.__get_raw_entry(task_id)
            if task['thread'].is_alive():
                raise TaskNotDeletable(task_id)
            if isinstance(task['task'], LibraryMaintenance):
                task['task'].cancel()
                self._remember_maintenance(task['task'])
            self.queue.remove(task)
            LOGGER.info(f'Removed task: {task["task"].display_title} ({task_id})')
            WebSocket().emit(TaskEndedEvent(task['task']))
        return

    def get_task_planning(self) -> List[Dict[str, Any]]:
        """Get the planning of each interval task (schdule, next run and last run).

        Returns:
            List[Dict[str, Any]]: List of interval tasks and their planning.
        """
        tasks = get_db().execute(
            """
            SELECT
                i.task_name, schedule, next_run, h.run_at AS last_run,
                h.outcome AS last_outcome, h.finished_at AS last_finished_at
            FROM task_intervals i
            LEFT JOIN task_history h ON h.rowid = (
                SELECT prior.rowid FROM task_history prior
                WHERE prior.task_name = i.task_name
                ORDER BY prior.run_at DESC, prior.rowid DESC LIMIT 1
            )
            ORDER BY i.task_name;
            """
        ).fetchalldict()

        for t in tasks:
            t['display_name'] = self.tasks[t['task_name']].display_title

        return tasks


def insert_task_intervals() -> None:
    "Fill the database table for task intervals"
    get_db().executemany(
        """
        INSERT OR IGNORE INTO task_intervals
        VALUES (?, ?, ?);
        """,
        (
            (task_name, schedule, get_schedules_next_run(schedule))
            for task_name, schedule in TASK_INTERVALS.items()
        )
    )
    return


# region History
def get_task_history(offset: int = 0) -> List[dict]:
    """Get the task history in blocks of 50.

    Args:
        offset (int, optional): The offset of the list. The higher the number,
            the deeper into history you go.
            Defaults to 0.

    Returns:
        List[dict]: The history entries.
    """
    result = get_db().execute(
        """
        SELECT
            task_name, display_title, run_at, outcome, finished_at
        FROM task_history
        ORDER BY run_at DESC, rowid DESC
        LIMIT 50
        OFFSET ?;
        """,
        (offset * 50,)
    ).fetchalldict()
    return result


def delete_task_history() -> None:
    "Delete the complete task history"
    LOGGER.info(f'Deleting task history')
    get_db().execute("DELETE FROM task_history WHERE outcome IS NULL OR outcome <> 'running';")
    return


# region Task types
class LibraryTask(Task):
    """
    Tasks that inherit from this class signify that they don't work
    on one specific volume or issue but on all of them
    """


class DownloadTask(Task):
    """
    Tasks that inherit from this class signify that they return downloads
    """

    @abstractmethod
    def run(self) -> List[Tuple[str, int, int, Union[int, None]]]:
        ...


class AutoSearchTask(DownloadTask):
    search_target = 'Auto Search'
    search_summary: Union[str, None] = None

    def report(self, stage: str) -> None:
        self.message = f'{self.search_target} — {stage}'
        WebSocket().emit(TaskStatusEvent(self.message))


# region Issue tasks
@TaskHandler.register_task('auto_search_issue')
class AutoSearchIssue(AutoSearchTask):
    "Do an automatic search for an issue"

    stop = False
    message = ''
    display_title = 'Auto Search'

    @property
    def volume_id(self) -> int:
        return self._volume_id

    @property
    def issue_id(self) -> int:
        return self._issue_id

    def __init__(self, volume_id: int, issue_id: int) -> None:
        """Create the task

        Args:
            volume_id (int): The ID of the volume in which the issue is.
            issue_id (int): The ID of the issue to search for.
        """
        self._volume_id = volume_id
        self._issue_id = issue_id
        return

    def run(self):
        volume = Volume(self._volume_id)
        volume_title = volume.vd.title
        issue_number = volume.get_issue(self._issue_id).get_data().issue_number
        self.search_target = f'{volume_title} #{issue_number}'
        self.report('Checking whether this issue needs a search…')

        # Get search results and download them
        results = auto_search(self._volume_id, self._issue_id, include_usenet=True, progress=self.report)
        downloads: List[Tuple[str, int, int, Union[int, None]]] = [
            (result['link'], result["indexer_id"], self._volume_id, self._issue_id)
            for result in results
        ]
        return downloads


@TaskHandler.register_task('mass_rename_issue')
class MassRenameIssue(Task):
    "Trigger a mass rename for an issue"

    stop = False
    message = ''
    display_title = 'Mass Rename'

    @property
    def volume_id(self) -> int:
        return self._volume_id

    @property
    def issue_id(self) -> int:
        return self._issue_id

    def __init__(
        self,
        volume_id: int,
        issue_id: int,
        filepath_filter: List[str] = []
    ) -> None:
        """Create the task.

        Args:
            volume_id (int): The ID of the volume for which to perform the task.
            issue_id (int): The ID of the issue for which to perform the task.
            filepath_filter (List[str], optional): Only rename files in this
                list.
                Defaults to [].
        """
        self._volume_id = volume_id
        self._issue_id = issue_id
        self.filepath_filter = filepath_filter
        return

    def run(self) -> None:
        volume = Volume(self._volume_id)
        volume_title = volume.vd.title
        issue_number = volume.get_issue(self._issue_id).get_data().issue_number
        self.message = f'Renaming files for {volume_title} #{issue_number}'
        WebSocket().emit(TaskStatusEvent(self.message))

        mass_rename(
            self._volume_id,
            self._issue_id,
            filepath_filter=self.filepath_filter,
            update_websocket=True
        )

        return


@TaskHandler.register_task('mass_convert_issue')
class MassConvertIssue(Task):
    "Trigger a mass convert for an issue"

    stop = False
    message = ''
    display_title = 'Mass Convert'

    @property
    def volume_id(self) -> int:
        return self._volume_id

    @property
    def issue_id(self) -> int:
        return self._issue_id

    def __init__(
        self,
        volume_id: int,
        issue_id: int,
        filepath_filter: List[str] = []
    ) -> None:
        """Create the task

        Args:
            volume_id (int): The ID of the volume for which to perform the task.
            issue_id (int): The ID of the issue for which to perform the task.
            filepath_filter (List[str], optional): Only rename files in this
                list.
                Defaults to [].
        """
        self._volume_id = volume_id
        self._issue_id = issue_id
        self.filepath_filter = filepath_filter
        return

    def run(self) -> None:
        volume = Volume(self._volume_id)
        volume_title = volume.vd.title
        issue_number = volume.get_issue(self._issue_id).get_data().issue_number
        self.message = f'Converting files for {volume_title} #{issue_number}'
        WebSocket().emit(TaskStatusEvent(self.message))

        mass_convert(
            self._volume_id,
            self._issue_id,
            filepath_filter=self.filepath_filter,
            update_websocket_progress=True,
            update_websocket_files=True
        )

        return


# region Volume tasks
@TaskHandler.register_task('auto_search')
class AutoSearchVolume(AutoSearchTask):
    "Do an automatic search for a volume"

    stop = False
    message = ''
    display_title = 'Auto Search'

    @property
    def volume_id(self) -> int:
        return self._volume_id

    @property
    def issue_id(self) -> None:
        return None

    def __init__(self, volume_id: int) -> None:
        """Create the task.

        Args:
            volume_id (int): The ID of the volume to search for.
        """
        self._volume_id = volume_id
        return

    def run(self):
        self.search_target = Volume(self._volume_id).vd.title
        self.report('Checking for missing monitored issues…')

        # Get search results and download them
        results = auto_search(self._volume_id, include_usenet=True, progress=self.report)
        downloads: List[Tuple[str, int, int, Union[int, None]]] = [
            (result["link"], result["indexer_id"], self._volume_id, None,
             *((True,) if result.get('_members_only') else ()))
            for result in results
        ]
        return downloads


@TaskHandler.register_task('refresh_and_scan')
class RefreshAndScanVolume(Task):
    "Trigger a refresh and scan for a volume"

    stop = False
    message = ''
    display_title = 'Refresh And Scan'
    scan_summary = None

    @property
    def volume_id(self) -> int:
        return self._volume_id

    @property
    def issue_id(self) -> None:
        return None

    def __init__(self, volume_id: int) -> None:
        """Create the task.

        Args:
            volume_id (int): The ID of the volume for which to refresh and scan.
        """
        self._volume_id = volume_id
        return

    def run(self) -> None:
        volume_title = Volume(self._volume_id).vd.title
        self.message = f'Updating info on {volume_title}'
        WebSocket().emit(TaskStatusEvent(self.message))

        try:
            self.scan_summary = refresh_and_scan(self._volume_id, update_websocket=True)
        except InvalidKeyValue:
            self.scan_summary = {'error': 'Check the Comic Vine API key in Settings.'}

        return


@TaskHandler.register_task('mass_rename')
class MassRenameVolume(Task):
    "Trigger a mass rename for a volume"

    stop = False
    message = ''
    display_title = 'Mass Rename'

    @property
    def volume_id(self) -> int:
        return self._volume_id

    @property
    def issue_id(self) -> None:
        return None

    def __init__(
        self,
        volume_id: int,
        filepath_filter: List[str] = []
    ) -> None:
        """Create the task

        Args:
            volume_id (int): The ID of the volume for which to perform the task.
            filepath_filter (List[str], optional): Only rename files in this
                list.
                Defaults to [].
        """
        self._volume_id = volume_id
        self.filepath_filter = filepath_filter
        return

    def run(self) -> None:
        volume_title = Volume(self._volume_id).vd.title
        self.message = f'Renaming files for {volume_title}'
        WebSocket().emit(TaskStatusEvent(self.message))

        mass_rename(
            self._volume_id,
            filepath_filter=self.filepath_filter,
            update_websocket=True
        )

        return


@TaskHandler.register_task('mass_convert')
class MassConvertVolume(Task):
    "Trigger a mass convert for a volume"

    stop = False
    message = ''
    display_title = 'Mass Convert'

    @property
    def volume_id(self) -> int:
        return self._volume_id

    @property
    def issue_id(self) -> None:
        return None

    def __init__(
        self,
        volume_id: int,
        filepath_filter: List[str] = []
    ) -> None:
        """Create the task

        Args:
            volume_id (int): The ID of the volume for which to perform the task.
            filepath_filter (List[str], optional): Only convert files in this
                list.
                Defaults to [].
        """
        self._volume_id = volume_id
        self.filepath_filter = filepath_filter
        return

    def run(self) -> None:
        volume_title = Volume(self._volume_id).vd.title
        self.message = f'Converting files for {volume_title}'
        WebSocket().emit(TaskStatusEvent(self.message))

        mass_convert(
            self._volume_id,
            filepath_filter=self.filepath_filter,
            update_websocket_progress=True,
            update_websocket_files=True
        )

        return


# region Library tasks
@TaskHandler.register_task('library_maintenance')
class LibraryMaintenance(Task):
    stop = False
    message = ''
    display_title = 'Library Health'

    @property
    def volume_id(self) -> None:
        return None

    @property
    def issue_id(self) -> None:
        return None

    def __init__(self, action, selection, track_metadata=False):
        self.operation = action
        self.track_metadata = track_metadata
        if track_metadata:
            self.display_title = 'Metadata tagging'
        self.selection = selection
        self.job_id = uuid4().hex
        self.state = 'queued'
        self.results = []
        self._result_lock = RLock()

    def snapshot(self):
        with self._result_lock:
            # Avoid retransmitting an ever-growing list on every progress poll.
            return dict(state=self.state, total=len(self.selection), processed=len(self.results),
                        results=[] if self.state in ('queued', 'running') else self.results.copy())

    def cancel(self):
        self.state = 'cancelled'
        if self.track_metadata:
            from backend.features.metadata_progress import set_state
            set_state(self.job_id, self.state, 'The queued run was cancelled.')

    def run(self):
        from backend.features.metadata_progress import add_result, set_state
        with self._result_lock:
            self.state = 'running'
        reason = ''
        recent_errors = []
        try:
            if self.track_metadata:
                set_state(self.job_id, 'running')
            if self.operation == 'comic-info':
                from backend.features.comic_metadata_bulk import maintain_comic_metadata
                results = maintain_comic_metadata(self.selection)
            else:
                results = maintain_library(self.operation, self.selection)
            for result in results:
                if self.track_metadata:
                    add_result(self.job_id, result)
                with self._result_lock:
                    self.results.append(result)
                    self.message = f'{self.display_title}: processed {len(self.results)} of {len(self.selection)} selected files.'
                if self.track_metadata and result['status'] != 'held':
                    recent_errors.append(result['status'] != 'updated')
                    if result['status'] == 'updated' and result['message']:
                        reason = result['message']
                    elif sum(recent_errors) >= 5:
                        reason = 'Safety stop: several files failed or changed after review. Review the results before retrying.'
                    if len(recent_errors) == 100:
                        recent_errors.clear()
                    if reason:
                        break
                if self.stop:
                    reason = 'The run was interrupted before all selected files were processed.'
                    break
        except Exception:
            with self._result_lock:
                self.state = 'interrupted'
            if self.track_metadata:
                set_state(self.job_id, self.state, 'The run stopped unexpectedly. Check the application log.')
            raise
        with self._result_lock:
            self.state = 'finished' if not reason and len(self.results) == len(self.selection) else 'interrupted'
        if self.track_metadata:
            set_state(self.job_id, self.state, reason)


@TaskHandler.register_task('update_all')
class UpdateAll(LibraryTask):
    "Trigger a refresh and scan for each volume in the library"

    stop = False
    message = ''
    display_title = 'Update All'

    @property
    def volume_id(self) -> None:
        return None

    @property
    def issue_id(self) -> None:
        return None

    def __init__(self, allow_skipping: bool = False) -> None:
        """Create the task.

        Args:
            allow_skipping (bool, optional): Skip volumes that have been updated
                in the last 24 hours.
                Defaults to False.
        """
        self.allow_skipping = allow_skipping
        return

    def run(self) -> None:
        self.message = f'Updating info on all volumes'
        WebSocket().emit(TaskStatusEvent(self.message))

        try:
            refresh_and_scan(
                update_websocket=True,
                allow_skipping=self.allow_skipping
            )

        except InvalidKeyValue:
            # API key invalid
            pass

        return


@TaskHandler.register_task('update_volumes')
class UpdateVolumes(LibraryTask):
    """Refresh and scan only the volumes captured when the task was queued."""

    stop = False
    message = ''
    display_title = 'Update Volumes'
    volume_id = None
    issue_id = None

    def __init__(self, volume_ids: List[int]) -> None:
        self.volume_ids = tuple(dict.fromkeys(volume_ids))

    def run(self) -> None:
        self.message = f'Refreshing {len(self.volume_ids)} series'
        WebSocket().emit(TaskStatusEvent(self.message))
        refresh_and_scan(
            update_websocket=True, allow_skipping=False, volume_ids=self.volume_ids
        )


# region System tasks
@TaskHandler.register_task("backup_db")
class BackupDatabase(Task):
    "Create a backup of the database"

    stop = False
    message = ''
    display_title = 'Database Backup'

    @property
    def volume_id(self) -> None:
        return None

    @property
    def issue_id(self) -> None:
        return None

    def __init__(self) -> None:
        return

    def run(self):
        self.message = 'Creating database backup'
        WebSocket().emit(TaskStatusEvent(self.message))

        backup_database()
        return


@TaskHandler.register_task('rss_sync')
class RssSync(DownloadTask):
    "Do an RSS sync"

    stop = False
    message = ''
    display_title = 'RSS Sync'

    @property
    def volume_id(self) -> None:
        return None

    @property
    def issue_id(self) -> None:
        return None

    def __init__(self) -> None:
        return

    def run(self):
        self.message = 'Performing RSS Sync'
        WebSocket().emit(TaskStatusEvent(self.message))

        results = discover_downloads()
        downloads: List[Tuple[str, int, int, Union[int, None]]] = [
            (download['link'], download["indexer_id"], volume_id, None)
            for volume_id, downloads in results.items()
            for download in downloads
        ]
        return downloads
