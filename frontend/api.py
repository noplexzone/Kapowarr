# -*- coding: utf-8 -*-

from asyncio import run
from io import BytesIO
from dataclasses import asdict
from datetime import datetime
from functools import partial
from io import BytesIO
from os import remove
from os.path import basename, splitext
from typing import Any, Dict, List, Tuple, Union

from flask import Blueprint, Response, after_this_request, request, send_file
from werkzeug.exceptions import RequestEntityTooLarge

from backend.base.custom_exceptions import (InvalidDatabaseFile,
                                            InvalidKeyValue, KeyNotFound)
from backend.base.definitions import (BlocklistReason, BlocklistReasonID, Constants,
                                      CredentialData, CredentialSource,
                                      DownloadService, DownloadType, FileMatch,
                                      IndexerClientField,
                                      InvalidDatabaseReason, KapowarrException,
                                      LibraryFilter, LibrarySorting,
                                      MonitorScheme, SpecialVersion, StartType,
                                      StatusType, VolumeData)
from backend.base.files import folder_path
from backend.base.helpers import hash_credential
from backend.base.logging import LOGGER, get_log_file_contents
from backend.features.completed_usenet import check_sab_import_paths
from backend.features.discover import DiscoverUnavailable, discover_releases
from backend.features.bundle_import import (
    MAX_MEMBERS, BundleBlocked, BundleBusy, match_bundle_import, rematch_bundle_volume,
    pending_bundle_count, pending_bundle_imports, resolve_bundle_import, stage_comic_uploads, staged_cover,
)
from backend.features.download_queue import (DownloadHandler,
                                             delete_download_history,
                                             get_download_history)
from backend.features.library_import import (import_library,
                                             propose_library_import)
from backend.features.comic_metadata_bulk import audit_comic_metadata
from backend.features.library_health import (ACTIONS, MAX_SELECTION_BYTES,
                                             audit_library, duplicate_cover,
                                             preview_duplicate_removal,
                                             remove_duplicate, save_duplicate_preference)
from backend.features.mass_edit import MassEditorActionManager
from backend.features.queue_recovery import cancel_recovery_rows, queue_paused, recovery_rows
from backend.features.release_calendar import calendar_issues
from backend.features.scan_credits import (REFERENCES, CreditReviewBlocked, credit_series, metadata_preview_page,
                                            reviewed_credit_file, scan_credit_page)
from backend.features.search_full import manual_search
from backend.features.tasks import (LibraryMaintenance, TaskHandler, delete_task_history,
                                    get_task_history)
from backend.implementations.blocklist import (add_to_blocklist,
                                               delete_blocklist,
                                               delete_blocklist_entry,
                                               get_blocklist,
                                               get_blocklist_entry)
from backend.implementations.library_filters import (delete_library_filter,
                                                     list_library_filters,
                                                     save_library_filter)
from backend.implementations.comicvine import ComicVine
from backend.implementations.conversion import preview_mass_convert
from backend.implementations.converters import ConvertersManager
from backend.implementations.credentials import Credentials
from backend.implementations.external_client_manager import ExternalClients
from backend.implementations.file_matching import (delete_managed_files, get_file_matching,
                                                   set_file_matching)
from backend.implementations.indexer_client_manager import IndexerClients
from backend.implementations.naming import (generate_volume_folder_name,
                                            preview_mass_rename)
from backend.implementations.quality_profiles import (
    delete_profile, list_profiles, save_profile, set_volume_profile,
    validate_profile_id, volume_profile_id,
)
from backend.implementations.remote_mapping import RemoteMappings
from backend.implementations.root_folders import RootFolders
from backend.implementations.volumes import Library, delete_issue_file
from backend.internals.db_backup_import import (create_database_copy,
                                                get_backup, get_backups,
                                                import_db, import_db_backup)
from backend.internals.db_models import FilesDB
from backend.internals.server import SearchProgressEvent, Server, StartTypeHandlers, WebSocket
from backend.internals.settings import Settings, get_about_data
from backend.internals.status import StatusHandlers

api = Blueprint('api', __name__)


def return_api(
    result: Any,
    error: Union[str, None] = None,
    code: int = 200
) -> Tuple[Dict[str, Any], int]:
    return {'error': error, 'result': result}, code


def error_handler(method) -> Any:
    """Used as decodator. Catches the errors that can occur in the endpoint and returns the correct api error
    """
    def wrapper(*args, **kwargs):
        try:
            return method(*args, **kwargs)

        except KapowarrException as e:
            return return_api(**e.api_response)

    wrapper.__name__ = method.__name__
    return wrapper


def extract_key(request, key: str, check_existence: bool = True, *, query_only: bool = False) -> Any:
    """Extract and format a value of a parameter from a request

    Args:
        request (Request): The request from which to get the values.
        key (str): The key of which to get and format the value.
        check_existence (bool, optional): Require the key to be given in the request. Defaults to True.
        query_only (bool, optional): Look in the query string without parsing the body.

    Raises:
        KeyNotFound: The key is not found in the request.
        InvalidKeyValue: The value of a key is invalid.
        TaskNotFound: The task was not found

    Returns:
        Any: The formatted value of the key.
    """
    value: Any = (request.args if query_only else request.values).get(key)
    if check_existence and value is None:
        raise KeyNotFound(key)

    if value is not None:
        # Check value
        if key in ('volume_id', 'issue_id'):
            try:
                value = int(value)
                if key == 'volume_id':
                    Library.get_volume(value)
                else:
                    Library.get_issue(value)
            except (ValueError, TypeError):
                raise InvalidKeyValue(key, value)

        elif key == 'api_key':
            if not value or value != Settings().sv.api_key:
                raise InvalidKeyValue(key)

        elif key == 'sort':
            try:
                value = LibrarySorting[value.upper()]
            except KeyError:
                raise InvalidKeyValue(key, value)

        elif key == 'filter':
            try:
                value = LibraryFilter[value.upper()] if value else None
            except KeyError:
                raise InvalidKeyValue(key, value)

        elif key in (
            'root_folder_id', 'root_folder',
            'offset', 'limit', 'index'
        ):
            try:
                value = int(value)
            except (ValueError, TypeError):
                raise InvalidKeyValue(key, value)

        elif key in ('monitor', 'delete_folder', 'rename_files', 'only_english',
                    'limit_parent_folder', 'force_match'):
            if value == 'true':
                value = True
            elif value == 'false':
                value = False
            else:
                raise InvalidKeyValue(key, value)

        elif key in ('query', 'folder_filter'):
            if not value:
                raise InvalidKeyValue(key, value)

    else:
        # Default value
        if key == 'sort':
            value = LibrarySorting.TITLE

        elif key == 'filter':
            value = None

        elif key == 'monitor':
            value = True

        elif key == 'delete_folder':
            value = False

        elif key == 'offset':
            value = 0

        elif key == 'rename_files':
            value = False

        elif key == 'limit':
            value = 20

        elif key == 'only_english':
            value = True

        elif key == 'limit_parent_folder':
            value = False

        elif key == 'force_match':
            value = False

    return value


# region Authentication
def auth(method=None, *, query_only=False):
    """Used as decorator and, if applied to route, restricts the route to authorized users only
    """
    if method is None:
        return partial(auth, query_only=query_only)

    def wrapper(*args, **kwargs):
        if not request.path.endswith('/cover'):
            LOGGER.debug(f'{request.method} {request.path}')

        try:
            header_key = request.headers.get('X-Api-Key')
            if header_key is None:
                extract_key(request, 'api_key', query_only=query_only)
            elif not header_key or header_key != Settings().sv.api_key:
                raise InvalidKeyValue('api_key')
        except (KeyNotFound, InvalidKeyValue):
            ip = request.environ.get(
                'HTTP_X_FORWARDED_FOR',
                request.remote_addr
            )
            LOGGER.warning(f'Unauthorised request from {ip}')
            return return_api({}, 'ApiKeyInvalid', 401)

        StartTypeHandlers.diffuse_timer(StartType.RESTART_HOSTING_CHANGES)
        StartTypeHandlers.diffuse_timer(StartType.RESTART_DB_CHANGES)

        result = method(*args, **kwargs)

        if result[1] > 300:
            LOGGER.debug(
                f'{request.method} {request.path} {result[1]} {result[0]}')

        return result

    wrapper.__name__ = method.__name__
    return wrapper


@api.route('/auth', methods=['POST'])
def api_auth():
    settings = Settings().get_settings()

    ip = request.environ.get('HTTP_X_FORWARDED_FOR', request.remote_addr)

    if settings.auth_password:
        username_correct = True
        if settings.auth_username:
            given_username = request.get_json().get('username') or ''
            hashed_username = hash_credential(
                settings.auth_salt,
                given_username
            )
            username_correct = hashed_username == settings.auth_username

        given_password = request.get_json().get('password') or ''
        hashed_password = hash_credential(
            settings.auth_salt,
            given_password
        )
        password_correct = hashed_password == settings.auth_password

        if not (username_correct and password_correct):
            LOGGER.warning(f'Login attempt failed from {ip}')
            return return_api({}, 'PasswordInvalid', 401)

    LOGGER.info(f'Login attempt successful from {ip}')
    return return_api({'api_key': settings.api_key})


@api.route('/auth/check', methods=['POST'])
@error_handler
@auth
def api_auth_check():
    return return_api({})


@api.route('/public', methods=['GET'])
@error_handler
def api_public():
    settings = Settings().get_settings()

    if settings.auth_username and settings.auth_password:
        authentication_method = 2
    elif settings.auth_password:
        authentication_method = 1
    else:
        authentication_method = 0

    result = {
        'authentication_method': authentication_method
    }

    return return_api(result)


# region System
@api.route('/system/about', methods=['GET'])
@error_handler
@auth
def api_about():
    return return_api(get_about_data())


@api.route('/system/status/sab-import', methods=['GET'])
@error_handler
@auth
def api_sab_import_paths():
    return return_api(check_sab_import_paths())


@api.route('/system/status', methods=['GET', 'DELETE'])
@error_handler
@auth
def api_status_checks():
    if request.method == 'GET':
        return return_api(StatusHandlers().get_all())

    elif request.method == 'DELETE':
        status_type = extract_key(
            request, 'type', check_existence=False
        )
        if status_type:
            StatusHandlers().clear(StatusType(status_type))
        else:
            StatusHandlers().clear_all()
        return return_api({})


@api.route('/system/logs', methods=['GET'])
@error_handler
@auth
def api_logs():
    sio = get_log_file_contents()

    return send_file(
        BytesIO(sio.getvalue().encode('utf-8')),
        mimetype="application/octet-stream",
        download_name=f'Kapowarr_log_{datetime.now().strftime("%Y_%m_%d_%H_%M")}.txt'
    ), 200


@api.route('/system/tasks', methods=['GET', 'POST'])
@error_handler
@auth
def api_tasks():
    task_handler = TaskHandler()

    if request.method == 'GET':
        tasks = task_handler.get_all()
        return return_api(tasks)

    elif request.method == 'POST':
        data = request.get_json()
        if not isinstance(data, dict):
            raise InvalidKeyValue(value=data)

        TaskClass = TaskHandler.get_task_class(data.get('cmd', ''))

        kwargs = {}
        if TaskClass.action in (
            'refresh_and_scan',
            'auto_search', 'auto_search_issue',
            'mass_rename', 'mass_rename_issue',
            'mass_convert', 'mass_convert_issue'
        ):
            volume_id = data.get('volume_id')
            if not volume_id or not isinstance(volume_id, int):
                raise InvalidKeyValue('volume_id', volume_id)
            kwargs['volume_id'] = volume_id

        if TaskClass.action in (
            'auto_search_issue',
            'mass_rename_issue',
            'mass_convert_issue'
        ):
            issue_id = data.get('issue_id')
            if not issue_id or not isinstance(issue_id, int):
                raise InvalidKeyValue('issue_id', issue_id)
            kwargs['issue_id'] = issue_id

        if TaskClass.action in (
            'mass_rename', 'mass_rename_issue',
            'mass_convert', 'mass_convert_issue'
        ):
            filepath_filter = data.get('filepath_filter')
            if not (
                filepath_filter is None
                or isinstance(filepath_filter, list)
            ):
                raise InvalidKeyValue('filepath_filter', filepath_filter)
            kwargs['filepath_filter'] = filepath_filter or []

        if TaskClass.action == 'library_maintenance':
            raise InvalidKeyValue('cmd', TaskClass.action)

        if TaskClass.action == 'update_all':
            allow_skipping = data.get('allow_skipping', True)
            if not isinstance(allow_skipping, bool):
                raise InvalidKeyValue('allow_skipping', allow_skipping)
            kwargs['allow_skipping'] = allow_skipping

        elif TaskClass.action == 'update_volumes':
            volume_ids = data.get('volume_ids')
            if not isinstance(volume_ids, list) or not volume_ids or any(
                type(volume_id) is not int or not 0 < volume_id < 2**63
                for volume_id in volume_ids
            ):
                raise InvalidKeyValue('volume_ids')
            kwargs['volume_ids'] = volume_ids

        task_instance = TaskClass(**kwargs)
        result = task_handler.add(task_instance)
        return return_api({'id': result}, code=201)


@api.route('/system/tasks/history', methods=['GET', 'DELETE'])
@error_handler
@auth
def api_task_history():
    if request.method == 'GET':
        offset = extract_key(request, 'offset', False)
        tasks = get_task_history(offset)
        return return_api(tasks)

    elif request.method == 'DELETE':
        delete_task_history()
        return return_api({})


@api.route('/system/tasks/planning', methods=['GET', 'PUT'])
@error_handler
@auth
def api_task_planning():
    th = TaskHandler()

    if request.method == 'GET':
        result = th.get_task_planning()
        return return_api(result)

    elif request.method == 'PUT':
        data = request.get_json()
        if not isinstance(data, dict):
            raise InvalidKeyValue(value=data)
        if 'task_name' not in data:
            raise KeyNotFound('task_name')
        if 'schedule' not in data:
            raise KeyNotFound('schedule')
        if not isinstance(data['task_name'], str):
            raise InvalidKeyValue('task_name', data['task_name'])
        if not isinstance(data['schedule'], str):
            raise InvalidKeyValue('schedule', data['schedule'])

        th.update_task_schedule(data["task_name"], data["schedule"])

        result = th.get_task_planning()
        return return_api(result)


@api.route('/system/tasks/<int:task_id>', methods=['GET', 'DELETE'])
@error_handler
@auth
def api_task(task_id: int):
    task_handler = TaskHandler()

    if request.method == 'GET':
        task = task_handler.get_one(task_id)
        return return_api(task)

    elif request.method == 'DELETE':
        task_handler.remove(task_id)
        return return_api({})


@api.route('/system/power/shutdown', methods=['POST'])
@error_handler
@auth
def api_shutdown():
    Server().shutdown()
    return return_api({})


@api.route('/system/power/restart', methods=['POST'])
@error_handler
@auth
def api_restart():
    Server().restart()
    return return_api({})


# region Database Backup
@api.route('/system/database', methods=['GET', 'POST'])
@error_handler
@auth
def api_database():
    if request.method == "GET":
        filepath = create_database_copy(folder_path('db'))

        @after_this_request
        def remove_file(response):
            remove(filepath)
            return response

        return send_file(
            filepath,
            mimetype="application/x-sqlite3",
            download_name=basename(filepath)
        ), 200

    elif request.method == "POST":
        if "file" not in request.files:
            raise KeyNotFound("file")

        db_file = request.files["file"]
        if not (db_file.filename and splitext(db_file.filename)[1] == ".db"):
            raise InvalidDatabaseFile(
                db_file.filename or '',
                InvalidDatabaseReason.NOT_KAPOWARR_DB
            )

        if "copy_hosting_settings" not in request.form:
            raise KeyNotFound("copy_hosting_settings")

        if not request.form["copy_hosting_settings"] in ("true", "false"):
            raise InvalidKeyValue(
                "copy_hosting_settings",
                request.form["copy_hosting_settings"]
            )

        copy_hosting_settings = request.form["copy_hosting_settings"] == "true"

        save_path = folder_path("db", "Kapowarr_upload.db")
        db_file.save(save_path)

        import_db(save_path, copy_hosting_settings)
        return return_api({})


@api.route('/system/database/backups', methods=['GET'])
@error_handler
@auth
def api_backups():
    return return_api(get_backups())


@api.route('/system/database/backups/<int:b_idx>', methods=['GET', 'POST'])
@error_handler
@auth
def api_backup(b_idx: int):
    if request.method == "GET":
        filepath = get_backup(b_idx)['filepath']
        return send_file(
            filepath,
            mimetype="application/x-sqlite3",
            download_name=basename(filepath)
        ), 200

    elif request.method == "POST":
        data = request.get_json()

        if not isinstance(data, dict):
            raise InvalidKeyValue(value=data)

        if 'copy_hosting_settings' not in data:
            raise KeyNotFound("copy_hosting_settings")

        if not isinstance(data["copy_hosting_settings"], bool):
            raise InvalidKeyValue(
                "copy_hosting_settings",
                data["copy_hosting_settings"]
            )

        import_db_backup(b_idx, data['copy_hosting_settings'])
        return return_api({})


# region Settings
@api.route('/settings', methods=['GET', 'PUT', 'DELETE'])
@error_handler
@auth
def api_settings():
    settings = Settings()
    if request.method == 'GET':
        result = settings.get_public_settings().todict()
        return return_api(result)

    elif request.method == 'PUT':
        data = request.get_json()

        hosting_changes = any(
            s in data
            and data[s] is not None
            and data[s] != getattr(settings.sv, s)
            for s in ('host', 'port', 'url_base')
        )
        proxy_changes = any(
            s in data
            and data[s] != getattr(settings.sv, s)
            for s in (
                'proxy_type', 'proxy_host', 'proxy_port',
                'proxy_username', 'proxy_password', 'proxy_ignored_addresses'
            )
        )

        if hosting_changes:
            settings.backup_hosting_settings()

        settings.update(data, from_public=True)

        if hosting_changes:
            Server().restart(StartType.RESTART_HOSTING_CHANGES)
        elif proxy_changes:
            Server().restart()

        return return_api(settings.get_public_settings().todict())

    elif request.method == 'DELETE':
        data = request.get_json()

        reset_keys = data.get('reset_keys')
        if not (
            isinstance(reset_keys, list)
            and all((
                isinstance(k, str)
                for k in reset_keys
            ))
        ):
            raise InvalidKeyValue('reset_keys', reset_keys)

        hosting_changes = any(
            s in data
            and data[s] is not None
            and data[s] != getattr(settings.sv, s)
            for s in ('host', 'port', 'url_base')
        )
        proxy_changes = any(
            s in data
            and data[s] != getattr(settings.sv, s)
            for s in (
                'proxy_type', 'proxy_host', 'proxy_port',
                'proxy_username', 'proxy_password', 'proxy_ignored_addresses'
            )
        )

        if hosting_changes:
            settings.backup_hosting_settings()

        for reset_key in reset_keys:
            settings.reset(reset_key, from_public=True)

        if hosting_changes:
            Server().restart(StartType.RESTART_HOSTING_CHANGES)
        elif proxy_changes:
            Server().restart()

        return return_api(settings.get_public_settings().todict())


@api.route('/settings/api_key', methods=['POST'])
@error_handler
@auth
def api_settings_api_key():
    settings = Settings()
    settings.generate_api_key()
    return return_api(settings.get_public_settings().todict())


@api.route('/settings/availableformats', methods=['GET'])
@error_handler
@auth
def api_settings_available_formats():
    result = list(ConvertersManager.get_available_formats())
    return return_api(result)


@api.route('/rootfolder', methods=['GET', 'POST'])
@error_handler
@auth
def api_rootfolder():
    root_folders = RootFolders()

    if request.method == 'GET':
        result = [
            rf.todict()
            for rf in root_folders.get_all()
        ]
        return return_api(result)

    elif request.method == 'POST':
        data: dict = request.get_json()
        folder = data.get('folder')
        if folder is None:
            raise KeyNotFound('folder')
        root_folder = root_folders.add(folder).todict()
        return return_api(root_folder, code=201)


@api.route('/rootfolder/<int:id>', methods=['GET', 'PUT', 'DELETE'])
@error_handler
@auth
def api_rootfolder_id(id: int):
    root_folders = RootFolders()

    if request.method == 'GET':
        root_folder = root_folders.get_one(id).todict()
        return return_api(root_folder)

    elif request.method == 'PUT':
        folder: Union[str, None] = request.get_json().get('folder')
        if not folder:
            raise KeyNotFound('folder')
        root_folders.rename(id, folder)
        return return_api({})

    elif request.method == 'DELETE':
        root_folders.delete(id)
        return return_api({})


@api.route('/remotemapping', methods=['GET', 'POST'])
@error_handler
@auth
def api_remote_mappings():
    remote_mappings = RemoteMappings

    if request.method == 'GET':
        return return_api(remote_mappings.get_all())

    elif request.method == 'POST':
        data: dict = request.get_json()

        external_download_client_id = data.get('external_download_client_id')
        remote_path = data.get('remote_path')
        local_path = data.get('local_path')

        if (
            not isinstance(external_download_client_id, int)
            or external_download_client_id < 1
        ):
            raise InvalidKeyValue(
                'external_download_client_id',
                external_download_client_id
            )

        if not isinstance(remote_path, str) or not remote_path:
            raise InvalidKeyValue('remote_path', remote_path)

        if not isinstance(local_path, str) or not local_path:
            raise InvalidKeyValue('local_path', local_path)

        result = remote_mappings.add(
            external_download_client_id,
            remote_path,
            local_path
        ).get()
        return return_api(result, code=201)


@api.route('/remotemapping/<int:id>', methods=['GET', 'PUT', 'DELETE'])
@error_handler
@auth
def api_remote_mapping(id: int):
    remote_mapping = RemoteMappings.get_one(id)

    if request.method == 'GET':
        return return_api(remote_mapping.get())

    elif request.method == 'PUT':
        data: dict = request.get_json()

        external_download_client_id = data.get('external_download_client_id')
        remote_path = data.get('remote_path')
        local_path = data.get('local_path')

        if not (
            external_download_client_id is None
            or (
                isinstance(external_download_client_id, int)
                and external_download_client_id >= 1
            )
        ):
            raise InvalidKeyValue(
                'external_download_client_id',
                external_download_client_id
            )

        if not (
            remote_path is None
            or (
                isinstance(remote_path, str)
                and remote_path
            )
        ):
            raise InvalidKeyValue('remote_path', remote_path)

        if not (
            local_path is None
            or (
                isinstance(local_path, str)
                and local_path
            )
        ):
            raise InvalidKeyValue('local_path', local_path)

        result = remote_mapping.update(
            external_download_client_id,
            remote_path,
            local_path
        )
        return return_api(result, code=201)

    elif request.method == 'DELETE':
        remote_mapping.delete()
        return return_api({})


# region Indexers
@api.route('/indexers', methods=['GET', 'POST'])
@error_handler
@auth
def api_indexers():
    if request.method == 'GET':
        result = IndexerClients.get_all_data()
        return return_api(result)

    elif request.method == 'POST':
        data: dict = request.get_json()
        data = {
            k: data.get(k)
            for k in (
                'download_type', 'client_type',
                *IndexerClientField._value2member_map_
            )
        }

        if not isinstance(data["download_type"], int):
            raise InvalidKeyValue("download_type", data["download_type"])
        try:
            data["download_type"] = DownloadType(data["download_type"])
        except ValueError:
            raise InvalidKeyValue("download_type", data["download_type"])

        result = IndexerClients.add(**data).get_indexer_data()
        return return_api(result, code=201)


@api.route('/indexers/options', methods=['GET'])
@error_handler
@auth
def api_indexers_options():
    result = {
        dt.value: {
            ct: {
                "required_tokens": [rt.value for rt in client.required_tokens],
                "allow_multiple_instances": client.allow_multiple_instances
            }
            for ct, client in v.items()
        }
        for dt, v in IndexerClients.clients.items()
    }
    return return_api(result)


@api.route('/indexers/test', methods=['POST'])
@error_handler
@auth
def api_indexers_test():
    data: dict = request.get_json()
    data = {
        k: data[k]
        for k in (
            'download_type', 'client_type',
            *IndexerClientField._value2member_map_
        )
        if k in data
    }

    if 'download_type' not in data:
        raise KeyNotFound('download_type')
    if 'client_type' not in data:
        raise KeyNotFound('client_type')
    if 'url' not in data:
        raise KeyNotFound('url')

    if not isinstance(data["download_type"], int):
        raise InvalidKeyValue("download_type", data["download_type"])
    try:
        data["download_type"] = DownloadType(data["download_type"])
    except ValueError:
        raise InvalidKeyValue("download_type", data["download_type"])

    result = IndexerClients.test(**data)
    return return_api(result)


@api.route('/indexers/<int:id>', methods=['GET', 'PUT', 'DELETE'])
@error_handler
@auth
def api_indexer(id: int):
    if request.method == 'GET':
        client = IndexerClients.get_client(id)
        result = client.get_indexer_data()
        return return_api(result)

    elif request.method == 'PUT':
        client = IndexerClients.get_client(id)
        data: dict = request.get_json()
        data = {
            k: data.get(k)
            for k in IndexerClientField._value2member_map_
        }
        client.update_indexer(data)
        return return_api(client.get_indexer_data())

    elif request.method == 'DELETE':
        IndexerClients.get_client(id).delete_indexer()
        return return_api({})


# region Library Import
@api.route('/library-health/<action>', methods=['GET', 'POST'])
@error_handler
@auth(query_only=True)
def api_library_health(action):
    if request.method == 'GET' and action in (*ACTIONS, 'unlinked', 'duplicates'):
        return return_api(audit_library(action))
    if request.method == 'POST' and action in ACTIONS:
        request.max_content_length = MAX_SELECTION_BYTES
        try:
            selection = request.get_json()
        except RequestEntityTooLarge:
            return return_api({}, 'SelectionTooLarge', 413)
        if (not isinstance(selection, list) or not selection
                or any(not isinstance(item, dict)
                       or type(item.get('volume_id')) is not int or not 0 < item['volume_id'] < 2**63
                       or not isinstance(item.get('before'), str) or not 0 < len(item['before']) <= 4096
                       or '\0' in item['before']
                       or not isinstance(item.get('token'), str) or len(item['token']) != 64
                       or any(c not in '0123456789abcdef' for c in item['token']) for item in selection)
                or len({item['before'] for item in selection}) != len(selection)):
            raise InvalidKeyValue('selection', 'Select distinct reviewed files.')
        reviewed = [{k: item[k] for k in ('volume_id', 'before', 'token')} for item in selection]
        job = LibraryMaintenance(action, reviewed)
        task = TaskHandler().add(job)
        return return_api({'id': task, 'job_id': job.job_id}, code=201)
    raise InvalidKeyValue('action', action)


def _valid_duplicate_token(token):
    return (isinstance(token, str) and len(token) == 64
            and all(ch in '0123456789abcdef' for ch in token))


def _credit_references(value):
    if not isinstance(value, str) or (value and not _valid_duplicate_token(value)):
        raise InvalidKeyValue('reference', 'Use a lowercase SHA-256 image digest.')
    return frozenset({value}) if value else REFERENCES


@api.route('/library-health/scan-credits/series')
@error_handler
@auth(query_only=True)
def api_credit_series():
    query = request.args.get('query', '').strip()
    if not 1 <= len(query) <= 160:
        raise InvalidKeyValue('query', 'Enter a series title.')
    return return_api(credit_series(query))


@api.route('/library-health/scan-credits/<int:volume_id>')
@error_handler
@auth(query_only=True)
def api_credit_scan(volume_id):
    after = request.args.get('after', 0, type=int)
    if not 0 < volume_id < 2**63 or not 0 <= after < 2**63:
        raise InvalidKeyValue('selection', 'Choose a valid series.')
    try:
        return return_api(scan_credit_page(volume_id, after, _credit_references(request.args.get('reference', ''))))
    except CreditReviewBlocked as error:
        return return_api({'message': str(error)}, 'CreditReviewBlocked', 409)


@api.route('/library-health/comic-info/<int:volume_id>')
@error_handler
@auth(query_only=True)
def api_comic_info_preview(volume_id):
    after = request.args.get('after', 0, type=int)
    if not 0 < volume_id < 2**63 or not 0 <= after < 2**63:
        raise InvalidKeyValue('selection', 'Choose a valid series.')
    try:
        return return_api(metadata_preview_page(volume_id, after))
    except CreditReviewBlocked as error:
        return return_api({'message': str(error)}, 'CreditReviewBlocked', 409)


@api.route('/library-health/comic-info', methods=['GET', 'POST'])
@error_handler
@auth(query_only=True)
def api_comic_info_bulk():
    def file_id(value):
        if isinstance(value, str) and 0 < len(value) <= 19 and value.isascii() and value.isdecimal():
            number = int(value)
            if number < 2**63 and str(number) == value:
                return number
        raise InvalidKeyValue('selection', 'Use valid file IDs and review the selection again.')

    if request.method == 'GET':
        after = file_id(request.args.get('after', '0'))
        through = file_id(request.args['through']) if 'through' in request.args else None
        try:
            return return_api(audit_comic_metadata(after, through))
        except CreditReviewBlocked as error:
            return return_api({'message': str(error)}, 'CreditReviewBlocked', 409)

    request.max_content_length = MAX_SELECTION_BYTES
    try:
        data = request.get_json()
    except RequestEntityTooLarge:
        return return_api({}, 'SelectionTooLarge', 413)
    selection = data.get('files') if isinstance(data, dict) and data.get('confirmed') is True else None
    if not isinstance(selection, list) or not 0 < len(selection) <= 100000:
        raise InvalidKeyValue('selection', 'Confirm a nonempty selection of reviewed files.')
    reviewed = {}
    for row in selection:
        if not isinstance(row, dict) or not _valid_duplicate_token(row.get('token')):
            raise InvalidKeyValue('selection', 'Select files from the Metadata review.')
        id = file_id(row.get('id'))
        if not id or id in reviewed:
            raise InvalidKeyValue('selection', 'Select distinct reviewed files.')
        reviewed[id] = dict(file_id=id, token=row['token'])
    job = LibraryMaintenance('comic-info', list(reviewed.values()), track_metadata=data.get('track_run') is True)
    if job.track_metadata:
        from backend.features.metadata_progress import set_state, start_run
        if not start_run(job.job_id, len(reviewed)):
            return return_api({}, 'MetadataRunActive', 409)
    try:
        task_id = TaskHandler().add(job)
    except Exception:
        if job.track_metadata:
            set_state(job.job_id, 'interrupted', 'Could not confirm that the run was queued. Review before retrying.')
        raise
    return return_api({'id': task_id, 'job_id': job.job_id}, code=201)


@api.route('/library-health/metadata-progress')
@error_handler
@auth(query_only=True)
def api_metadata_progress():
    from backend.features.metadata_progress import read_run
    return return_api(read_run(details=request.args.get('details') == '1'))


@api.route('/library-health/scan-credits/<int:volume_id>/<int:file_id>', methods=['GET', 'POST'])
@error_handler
@auth(query_only=True)
def api_credit_review(volume_id, file_id):
    download = request.method == 'POST'
    request.max_content_length = 4096
    data = request.get_json(silent=True) if download else request.args.to_dict()
    page = None if download else request.args.get('page', type=int)
    if (not 0 < volume_id < 2**63 or not 0 < file_id < 2**63 or not isinstance(data, dict)
            or not _valid_duplicate_token(data.get('token'))
            or (download and data.get('confirmed') is not True)
            or (not download and page is None)):
        raise InvalidKeyValue('selection', 'Review and confirm the exact pages first.')
    try:
        result = reviewed_credit_file(volume_id, file_id, _credit_references(data.get('reference', '')),
                                      data['token'], page)
    except CreditReviewBlocked as error:
        return return_api({'message': str(error)}, 'CreditReviewBlocked', 409)
    if not download:
        return _review_cover_response(result)
    stream, name = result
    response = send_file(stream, mimetype='application/vnd.comicbook+zip',
                         as_attachment=True, download_name=name, conditional=False)
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response, 200


@api.route('/library-health/duplicates/<int:issue_id>/removal', methods=['GET', 'POST'])
@api.route('/library-health/duplicates/<int:issue_id>/removals', methods=['GET', 'POST'], defaults={'batch': True})
@error_handler
@auth(query_only=True)
def api_duplicate_removal(issue_id, batch=False):
    keys = ('keep_id',) if batch else ('keep_id', 'remove_id')
    request.max_content_length = 4096
    if request.method != 'POST':
        data = {key: request.args.get(key, type=int) for key in keys}
        data['token'] = request.args.get('token')
    else:
        data = request.get_json(silent=True)
    if (not isinstance(data, dict) or not 0 < issue_id < 2**63
            or any(type(data.get(k)) is not int or not 0 < data[k] < 2**63 for k in keys)
            or not _valid_duplicate_token(data.get('token'))):
        raise InvalidKeyValue('selection', 'Choose a valid copy to keep and review the removal.')
    action = remove_duplicate if request.method == 'POST' else preview_duplicate_removal
    try:
        return return_api(action(issue_id, data['keep_id'], None if batch else data['remove_id'], data['token']))
    except BundleBlocked as error:
        return return_api({'message': str(error)}, 'DuplicateRemovalBlocked', 409)


@api.route('/library-health/duplicates/<int:issue_id>/files/<int:file_id>/cover', methods=['GET'])
@error_handler
@auth
def api_duplicate_cover(issue_id, file_id):
    token = request.args.get('token')
    if not (0 < issue_id < 2**63 and 0 < file_id < 2**63 and _valid_duplicate_token(token)):
        return _review_cover_response(None)
    return _review_cover_response(duplicate_cover(issue_id, file_id, token))


@api.route('/library-health/duplicates/<int:issue_id>/preference', methods=['PUT'])
@error_handler
@auth(query_only=True)
def api_duplicate_preference(issue_id):
    request.max_content_length = 4096
    data = request.get_json(silent=True)
    if (not 0 < issue_id < 2**63 or not isinstance(data, dict)
            or type(data.get('file_id')) is not int or not 0 < data['file_id'] < 2**63
            or not _valid_duplicate_token(data.get('token'))):
        raise InvalidKeyValue('selection', 'Choose a file from the reviewed issue.')
    result = save_duplicate_preference(issue_id, data['file_id'], data['token'])
    if result is None:
        return return_api({'message': 'The linked files changed. Refresh the scan and compare again.'},
                          'DuplicateReviewChanged', 409)
    return return_api(result)


@api.route('/library-health/jobs/<job_id>', methods=['GET'])
@error_handler
@auth
def api_library_health_job(job_id):
    result = TaskHandler().get_maintenance_result(job_id)
    if result is None:
        return return_api({}, 'ResultUnavailable', 404)
    return return_api(result)


@api.route('/libraryimport', methods=['GET', 'POST'])
@error_handler
@auth
def api_library_import():
    if request.method == 'GET':
        folder_filter = extract_key(
            request,
            'folder_filter',
            check_existence=False
        )
        limit = extract_key(
            request,
            'limit',
            check_existence=False
        )
        only_english = extract_key(
            request,
            'only_english',
            check_existence=False
        )
        limit_parent_folder = extract_key(
            request,
            'limit_parent_folder',
            check_existence=False
        )
        result = propose_library_import(
            folder_filter,
            limit,
            limit_parent_folder,
            only_english
        )
        return return_api(result)

    elif request.method == 'POST':
        data = request.get_json()
        rename_files = extract_key(request, 'rename_files', False)

        if (
            not isinstance(data, list)
            or not all(
                isinstance(e, dict) and 'filepath' in e and 'id' in e
                for e in data
            )
        ):
            raise InvalidKeyValue

        import_library(data, rename_files)
        return return_api({}, code=201)


# region Library + Volumes
@api.route('/volumes/search', methods=['GET', 'POST'])
@error_handler
@auth
def api_volumes_search():
    if request.method == 'GET':
        query = extract_key(request, 'query')
        search_results = run(ComicVine().search_volumes(query))
        for r in search_results:
            del r["cover"] # type: ignore
        return return_api(search_results)

    elif request.method == 'POST':
        data: Dict[str, Any] = request.get_json()
        for key in (
            'comicvine_id',
            'title', 'year', 'volume_number',
            'publisher'
        ):
            if key not in data:
                raise KeyNotFound(key)

        vd = VolumeData(
            id=0,
            comicvine_id=data['comicvine_id'],
            title=data['title'],
            alt_title=data['title'],
            year=data['year'],
            publisher=data['publisher'],
            volume_number=data['volume_number'],
            description="",
            site_url="",
            monitored=True,
            monitor_new_issues=True,
            root_folder=1,
            folder="",
            custom_folder=False,
            special_version=SpecialVersion(data.get('special_version')),
            special_version_locked=False,
            last_cv_fetch=0
        )

        folder = generate_volume_folder_name(vd)
        return return_api({'folder': folder})


@api.route('/volumes', methods=['GET', 'POST'])
@error_handler
@auth
def api_volumes():
    if request.method == 'GET':
        query = extract_key(request, 'query', False)
        sort = extract_key(request, 'sort', False)
        filter = extract_key(request, 'filter', False)
        direction = request.args.get('direction')
        if direction not in (None, 'asc', 'desc'):
            raise InvalidKeyValue('direction', direction)
        descending = None if direction is None else direction == 'desc'
        if query:
            volumes = Library.search(query, sort, filter, descending)
        else:
            volumes = Library.get_public_volumes(sort, filter, descending)

        return return_api(volumes)

    elif request.method == 'POST':
        data: dict = request.get_json()

        comicvine_id = data.get('comicvine_id')
        if comicvine_id is None:
            raise KeyNotFound('comicvine_id')

        root_folder_id = data.get('root_folder_id')
        if root_folder_id is None:
            raise KeyNotFound('root_folder_id')

        monitor = data.get('monitor', True)
        if not isinstance(monitor, bool):
            raise InvalidKeyValue('monitor', monitor)

        monitoring_scheme = data.get('monitoring_scheme') or "all"
        try:
            monitoring_scheme = MonitorScheme(monitoring_scheme)
        except ValueError:
            raise InvalidKeyValue("monitoring_scheme", monitoring_scheme)

        monitor_new_issues = data.get('monitor_new_issues', True)
        if not isinstance(monitor_new_issues, bool):
            raise InvalidKeyValue('monitor_new_issues', monitor_new_issues)

        volume_folder = data.get('volume_folder') or None

        auto_search = data.get('auto_search', True)
        if not isinstance(auto_search, bool):
            raise InvalidKeyValue('auto_search', auto_search)

        special_version = data.get('special_version') or None
        if special_version == 'auto':
            sv = None
        else:
            try:
                sv = SpecialVersion(special_version)
            except ValueError:
                raise InvalidKeyValue('special_version', special_version)

        volume_id = Library.add(
            comicvine_id,
            root_folder_id,
            monitor,
            monitoring_scheme,
            monitor_new_issues,
            volume_folder,
            sv,
            auto_search
        )
        volume_info = Library.get_volume(volume_id).get_public_data()
        return return_api(volume_info, code=201)


@api.route('/library/volumes/query', methods=['POST'])
@error_handler
@auth
def api_library_volumes_query():
    """Read-only query. JSON keeps multi-rule filters out of the URL."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise InvalidKeyValue('query')
    sort = extract_key(request, 'sort', False)
    filter = extract_key(request, 'filter', False)
    direction = request.args.get('direction')
    if direction not in (None, 'asc', 'desc'):
        raise InvalidKeyValue('direction', direction)
    query, page, ids_only = data.get('query', ''), data.get('page', 1), data.get('ids_only', False)
    if not isinstance(query, str) or len(query) > 2048:
        raise InvalidKeyValue('query')
    if type(page) is not int or page < 1:
        raise InvalidKeyValue('page')
    if type(ids_only) is not bool:
        raise InvalidKeyValue('ids_only')
    return return_api(Library.query_volumes(sort, filter, None if direction is None else direction == 'desc',
                                           query, data.get('rules', []), page, ids_only))


@api.route('/library/filters', methods=['GET', 'POST'])
@error_handler
@auth
def api_library_filters():
    if request.method == 'GET':
        return return_api(list_library_filters())
    return return_api(save_library_filter(request.get_json(silent=True)), code=201)


@api.route('/library/filters/<int:id>', methods=['PUT', 'DELETE'])
@error_handler
@auth
def api_library_filter(id: int):
    if id <= 2**53 - 1:
        if request.method == 'PUT':
            saved = save_library_filter(request.get_json(silent=True), id)
            if saved is not None:
                return return_api(saved)
        elif delete_library_filter(id):
            return return_api({})
    return return_api({'id': id}, error='LibraryFilterNotFound', code=404)


@api.route('/wanted/missing', methods=['GET'])
@error_handler
@auth
def api_missing_issues():
    recent = request.args.get('recent', 'false')
    if recent not in ('true', 'false'):
        raise InvalidKeyValue('recent')
    rows, has_more, total = Library.get_missing_issues(
        extract_key(request, 'offset', False), recent == 'true', request.args.get('search', '')
    )
    return return_api({'issues': rows, 'has_more': has_more, 'total': total})


@api.route('/discover', methods=['GET'])
@error_handler
@auth
def api_discover():
    try:
        return return_api(discover_releases(request.args.get('before')))
    except DiscoverUnavailable as exc:
        return return_api({'retry_at': exc.retry_at}, error='DiscoverUnavailable', code=503)


@api.route('/calendar', methods=['GET'])
@error_handler
@auth
def api_calendar():
    monitored = request.args.get('monitored', 'true')
    if monitored not in ('true', 'false'):
        raise InvalidKeyValue('monitored')
    start, end = (request.args.get(key, '') for key in ('start', 'end'))
    return return_api({
        'issues': calendar_issues(start, end, monitored == 'true'),
        'date_type': Settings().sv.date_type.value,
    })


@api.route('/quality-profiles', methods=['GET', 'POST'])
@error_handler
@auth
def api_quality_profiles():
    if request.method == 'GET':
        return return_api([asdict(profile) for profile in list_profiles()])
    profile = save_profile(request.get_json())
    assert profile is not None
    return return_api(asdict(profile), code=201)


@api.route('/quality-profiles/<int:id>', methods=['PUT', 'DELETE'])
@error_handler
@auth
def api_quality_profile(id: int):
    if not 1 <= id < 2**63:
        raise InvalidKeyValue('quality_profile_id')
    if request.method == 'PUT':
        profile = save_profile(request.get_json(), id)
        if profile is not None:
            return return_api(asdict(profile))
    elif delete_profile(id):
        return return_api({})
    return return_api({'id': id}, error='QualityProfileNotFound', code=404)


@api.route('/volumes/stats', methods=['GET'])
@error_handler
@auth
def api_volumes_stats():
    result = Library.get_stats()
    return return_api(result)


@api.route('/volumes/<int:id>', methods=['GET', 'PUT', 'DELETE'])
@error_handler
@auth
def api_volume(id: int):
    volume = Library.get_volume(id)

    if request.method == 'GET':
        volume_info = volume.get_public_data()
        volume_info['quality_profile_id'] = volume_profile_id(id)
        return return_api(volume_info)

    elif request.method == 'PUT':
        edit_info: Dict[str, Any] = request.get_json()
        profile_id = (validate_profile_id(edit_info['quality_profile_id'])
                      if 'quality_profile_id' in edit_info else None)

        if 'root_folder' in edit_info:
            volume.change_root_folder(edit_info['root_folder'])

        if 'volume_folder' in edit_info:
            volume.change_volume_folder(edit_info['volume_folder'])

        if 'monitoring_scheme' in edit_info:
            try:
                monitoring_scheme = MonitorScheme(
                    edit_info['monitoring_scheme']
                )

            except ValueError:
                raise InvalidKeyValue(
                    'monitoring_scheme',
                    edit_info['monitoring_scheme']
                )

            volume.apply_monitor_scheme(monitoring_scheme)

        volume.update({
            k: v
            for k, v in edit_info.items()
            if k not in ('root_folder', 'volume_folder', 'monitoring_scheme', 'quality_profile_id')
        })
        if profile_id is not None:
            set_volume_profile(id, profile_id)
        return return_api(None)

    elif request.method == 'DELETE':
        delete_folder = extract_key(request, 'delete_folder')
        volume.delete(delete_folder=delete_folder)
        return return_api({})


@api.route('/volumes/<int:id>/cover', methods=['GET'])
@error_handler
@auth
def api_volume_cover(id: int):
    cover = Library.get_volume(id).get_cover()
    return send_file(
        cover,
        mimetype='image/jpeg'
    ), 200


@api.route('/issues/<int:id>/cover', methods=['GET'])
@error_handler
@auth
def api_issue_cover(id: int):
    issue = Library.get_issue(id).get_data()
    try:
        provider = ComicVine()
        with provider.ssn:
            cover = run(provider.fetch_issue_cover(issue.comicvine_id))
    except InvalidKeyValue:
        cover = None
    return return_api({'url': cover})


@api.route('/issues/<int:id>', methods=['GET', 'PUT'])
@error_handler
@auth
def api_issues(id: int):
    issue = Library.get_issue(id)

    if request.method == 'GET':
        result = issue.get_data()
        return return_api(result)

    elif request.method == 'PUT':
        edit_info: dict = request.get_json()
        monitored = edit_info.get('monitored')
        if monitored is not None:
            issue.update({'monitored': monitored})

        result = issue.get_data()
        return return_api(result)


@api.route('/volumes/<int:id>/import-files', methods=['POST'])
@error_handler
@auth(query_only=True)
def api_upload_comics(id: int):
    if request.mimetype != 'multipart/form-data':
        raise InvalidKeyValue('files', None)
    limit = Constants.COMIC_UPLOAD_REQUEST_BYTES
    if request.content_length is None:
        return return_api({'message': 'Upload requires a content length.'}, 'UploadLengthRequired', 411)
    try:
        if request.content_length > limit:
            raise RequestEntityTooLarge()
        request.max_content_length = limit
        request.max_form_parts = Constants.COMIC_UPLOAD_MAX_FILES
        group = stage_comic_uploads(id, request.files.getlist('files'))
    except RequestEntityTooLarge:
        return return_api({'message': f'Select at most {Constants.COMIC_UPLOAD_MAX_FILES} files '
                                     f'and {Constants.COMIC_UPLOAD_MAX_GIB} GiB per batch.'}, 'UploadTooLarge', 413)
    except BundleBusy as e:
        return return_api({'message': str(e)}, 'ImportBusy', 409)
    except BundleBlocked as e:
        return return_api({'message': str(e)}, 'UploadBlocked', 400)
    except OSError:
        return return_api({'message': 'Could not stage the upload. Check server storage and permissions.'}, 'UploadBlocked', 409)
    return return_api({'group': group}, code=201)


# region Manual File Match
@api.route('/volumes/<int:id>/manualmatch', methods=['GET', 'PUT', 'DELETE'])
@error_handler
@auth
def api_manual_match(id: int):
    Library.get_volume(id)

    if request.method == 'GET':
        result = get_file_matching(id)
        return return_api(result)

    elif request.method == 'DELETE':
        delete_managed_files(id, request.get_json())
        return return_api({})

    elif request.method == 'PUT':
        file_matching_changes = request.get_json()
        if not isinstance(file_matching_changes, list):
            raise InvalidKeyValue('body', file_matching_changes)

        entry_types = FileMatch.__annotations__
        for entry in file_matching_changes:
            if not isinstance(entry, dict):
                raise InvalidKeyValue('body', file_matching_changes)
            if not all(
                key in entry_types
                and (
                    (
                        isinstance(value, list)
                        and all(isinstance(i_id, int) for i_id in value)
                    )
                    if entry_types[key] == List[int] else
                    isinstance(value, entry_types[key])
                )
                for key, value in entry.items()
            ):
                raise InvalidKeyValue('body', file_matching_changes)

        set_file_matching(id, file_matching_changes)

        return return_api({})


# region Renaming
@api.route('/volumes/<int:id>/rename', methods=['GET'])
@error_handler
@auth
def api_rename(id: int):
    Library.get_volume(id)
    all_namings = preview_mass_rename(id)[0]
    only_renamings = {
        before: after
        for before, after in all_namings.items()
        if before != after
    }
    return return_api(only_renamings)


@api.route('/issues/<int:id>/rename', methods=['GET'])
@error_handler
@auth
def api_rename_issue(id: int):
    volume_id = Library.get_issue(id).get_data().volume_id
    all_namings = preview_mass_rename(volume_id, id)[0]
    only_renamings = {
        before: after
        for before, after in all_namings.items()
        if before != after
    }
    return return_api(only_renamings)


# region File Conversion
@api.route('/volumes/<int:id>/convert', methods=['GET'])
@error_handler
@auth
def api_convert(id: int):
    Library.get_volume(id)
    result = preview_mass_convert(id)
    return return_api(result)


@api.route('/issues/<int:id>/convert', methods=['GET'])
@error_handler
@auth
def api_convert_issue(id: int):
    volume_id = Library.get_issue(id).get_data().volume_id
    result = preview_mass_convert(volume_id, id)
    return return_api(result)


# region Search + Download
@api.route('/volumes/<int:id>/manualsearch', methods=['GET'])
@error_handler
@auth
def api_volume_manual_search(id: int):
    Library.get_volume(id)
    return _manual_search_response(id)


def _manual_search_response(volume_id: int, issue_id=None):
    if request.args.get('details') != 'true':
        return return_api(manual_search(volume_id, issue_id))
    search_id = request.args.get('search_id', '')
    if search_id and (len(search_id) != 32 or any(c not in '0123456789abcdef' for c in search_id)):
        raise InvalidKeyValue('search_id')

    def report(phase):
        WebSocket().emit(SearchProgressEvent(search_id, phase))

    details = {}
    results = manual_search(volume_id, issue_id, details=details, progress=report if search_id else None)
    return return_api({'releases': results, **details})


@api.route('/volumes/<int:id>/download', methods=['POST'])
@error_handler
@auth
def api_volume_download(id: int):
    Library.get_volume(id)
    return _manual_download(id, None)


def _manual_download(volume_id: int, issue_id: Union[int, None]):
    data = request.get_json()

    if not isinstance(data, dict):
        raise InvalidKeyValue("body", data)

    if "link" not in data:
        raise KeyNotFound("link")
    if not isinstance(data["link"], str):
        raise InvalidKeyValue("link", data["link"])

    if "force_match" not in data:
        raise KeyNotFound("force_match")
    if not isinstance(data["force_match"], bool):
        raise InvalidKeyValue("force_match", data["force_match"])

    if "indexer_id" not in data:
        raise KeyNotFound("indexer_id")
    if not isinstance(data["indexer_id"], int):
        raise InvalidKeyValue("indexer_id", data["indexer_id"])

    target_issue_id = data.get('target_issue_id')
    if target_issue_id is not None and (type(target_issue_id) is not int or target_issue_id <= 0):
        raise InvalidKeyValue('target_issue_id', target_issue_id)
    allow_unmatched = data.get('allow_unmatched', False)
    if not isinstance(allow_unmatched, bool):
        raise InvalidKeyValue('allow_unmatched', allow_unmatched)

    result = DownloadHandler().add(
        data["link"],
        indexer_id=data["indexer_id"],
        volume_id=volume_id,
        issue_id=issue_id,
        force_match=data["force_match"],
        target_issue_id=target_issue_id,
        allow_unmatched=allow_unmatched
    )
    return return_api(result, code=201)


@api.route('/issues/<int:id>/manualsearch', methods=['GET'])
@error_handler
@auth
def api_issue_manual_search(id: int):
    volume_id = Library.get_issue(id).get_data().volume_id
    return _manual_search_response(volume_id, id)


@api.route('/issues/<int:id>/download', methods=['POST'])
@error_handler
@auth
def api_issue_download(id: int):
    volume_id = Library.get_issue(id).get_data().volume_id
    return _manual_download(volume_id, id)


@api.route('/activity/queue', methods=['GET', 'DELETE'])
@error_handler
@auth
def api_downloads():
    download_handler = DownloadHandler()

    if request.method == 'GET':
        result = download_handler.get_all()
        return return_api(result)

    elif request.method == 'DELETE':
        download_handler.remove_all()
        return return_api({})


@api.route('/activity/queue/recovery', methods=['GET', 'POST'])
@error_handler
@auth(query_only=True)
def api_queue_recovery():
    if not queue_paused():
        return return_api({}, 'QueueRecoveryDisabled', 409)
    if request.method == 'GET':
        return return_api(recovery_rows())
    return return_api(cancel_recovery_rows(request.get_json(silent=True)))


@api.route(
    '/activity/queue/<int:download_id>',
    methods=['GET', 'PUT', 'DELETE']
)
@error_handler
@auth
def api_delete_download(download_id: int):
    download_handler = DownloadHandler()

    if request.method == 'GET':
        result = download_handler.get_one(download_id).as_dict()
        return return_api(result)

    elif request.method == 'PUT':
        index: int = extract_key(request, 'index')
        download_handler.set_queue_location(download_id, index)
        return return_api({})

    elif request.method == 'DELETE':
        data: Dict[str, Any] = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            raise InvalidKeyValue('request body')
        blocklist = data.get('blocklist', False)
        if not isinstance(blocklist, bool):
            raise InvalidKeyValue('blocklist', blocklist)
        search = data.get('search', False)
        if not isinstance(search, bool):
            raise InvalidKeyValue('search', search)

        task_id = download_handler.remove(download_id, blocklist, search)
        return return_api({'search_task_id': task_id} if task_id is not None else {})


@api.route('/activity/queue/<int:download_id>/import', methods=['POST'])
@error_handler
@auth
def api_import_completed_download(download_id: int):
    DownloadHandler().import_completed(download_id)
    return return_api({})


@api.route('/activity/queue/<int:download_id>/import/review', methods=['GET', 'POST'])
@error_handler
@auth
def api_review_completed_download(download_id: int):
    handler = DownloadHandler()
    if request.method == 'GET':
        return return_api(handler.review_completed(download_id))
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise InvalidKeyValue('match', None)
    if data.get('action') == 'stage':
        token = data.get('token')
        if not isinstance(token, str) or len(token) != 64:
            raise InvalidKeyValue('token', None)
        return return_api({'group': handler.stage_completed_review(download_id, token)})
    volume_id, issue_id, token = data.get('volume_id'), data.get('issue_id'), data.get('token')
    if (type(volume_id) is not int or volume_id <= 0 or type(issue_id) is not int or issue_id <= 0
            or not isinstance(token, str) or len(token) != 64):
        raise InvalidKeyValue('match', None)
    handler.import_completed(download_id, (volume_id, issue_id, token))
    return return_api({})


def _review_cover_response(image):
    if image is None:
        return Response(status=404, headers={'Cache-Control': 'no-store'}), 404
    response = send_file(BytesIO(image), mimetype='image/jpeg', conditional=False)
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response, 200


@api.route('/activity/queue/<int:download_id>/import/review/cover', methods=['GET'])
@error_handler
@auth
def api_completed_review_cover(download_id: int):
    token = request.args.get('token', '')
    if len(token) != 64:
        return _review_cover_response(None)
    return _review_cover_response(DownloadHandler().completed_review_cover(download_id, token))


@api.route('/activity/bundle-imports/<int:entry_id>/cover', methods=['GET'])
@error_handler
@auth
def api_staged_cover(entry_id: int):
    return _review_cover_response(staged_cover(entry_id))


@api.route('/activity/queue/count', methods=['GET'])
@error_handler
@auth
def api_queue_count():
    return return_api(len(DownloadHandler().queue) + pending_bundle_count())


@api.route('/activity/bundle-imports', methods=['GET'])
@error_handler
@auth
def api_bundle_imports():
    return return_api(pending_bundle_imports())


@api.route('/activity/bundle-imports/volume', methods=['POST'])
@error_handler
@auth
def api_rematch_bundle_volume():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise InvalidKeyValue('volume', None)
    volume_id, files = data.get('volume_id'), data.get('files')
    if type(volume_id) is not int or volume_id <= 0:
        raise InvalidKeyValue('volume_id', None)
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_MEMBERS:
        raise InvalidKeyValue('files', None)
    entries = {}
    for file in files:
        if not isinstance(file, dict):
            raise InvalidKeyValue('files', None)
        entry_id, token = file.get('id'), file.get('token')
        if (type(entry_id) is not int or not 1 <= entry_id <= 2**63 - 1 or entry_id in entries
                or not isinstance(token, str) or len(token) != 64):
            raise InvalidKeyValue('files', None)
        entries[entry_id] = token
    try:
        rematch_bundle_volume(volume_id, entries.items())
    except (BundleBlocked, OSError) as e:
        message = str(e) if isinstance(e, BundleBlocked) else 'Could not review the staged files. Refresh the queue and try again.'
        return {'error': 'BundleImportBlocked', 'result': {'message': message}}, 409
    return return_api({})


@api.route('/activity/bundle-imports/<int:entry_id>', methods=['POST'])
@error_handler
@auth
def api_bundle_import(entry_id: int):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise InvalidKeyValue('action', None)
    action = data.get('action')
    token = data.get('token')
    if action not in ('import', 'discard', 'match') or (action != 'discard' and not isinstance(token, str)):
        raise InvalidKeyValue('action', action)
    volume_id, issue_id = data.get('volume_id'), data.get('issue_id')
    if action == 'match' and (type(volume_id) is not int or volume_id <= 0
                              or (issue_id is not None and (type(issue_id) is not int or issue_id <= 0))):
        raise InvalidKeyValue('match', None)
    try:
        if action == 'match':
            match_bundle_import(entry_id, volume_id, issue_id, token)
        else:
            resolve_bundle_import(entry_id, action, token)
    except BundleBlocked as e:
        return {'error': 'BundleImportBlocked', 'result': {'message': str(e)}}, 409
    except OSError:
        return {'error': 'BundleImportBlocked', 'result': {'message': 'Could not update the library or staged file. Check filesystem permissions and refresh Activity.'}}, 409
    return return_api({})


@api.route('/activity/history', methods=['GET', 'DELETE'])
@error_handler
@auth
def api_download_history():
    if request.method == 'GET':
        volume_id: int = extract_key(request, 'volume_id', False)
        issue_id: int = extract_key(request, 'issue_id', False)
        offset: int = extract_key(request, 'offset', False)
        result, has_more = get_download_history(
            volume_id, issue_id, offset, request.args.get('outcome'),
            **{key: request.args.get(key, '') for key in ('search', 'source', 'start', 'end')}
        )
        return {'error': None, 'result': result, 'has_more': has_more}, 200

    elif request.method == 'DELETE':
        delete_download_history()
        return return_api({})


@api.route('/activity/folder', methods=['DELETE'])
@error_handler
@auth
def api_empty_download_folder():
    DownloadHandler().empty_download_folder()
    return return_api({})


# region Blocklist
@api.route('/blocklist', methods=['GET', 'POST', 'DELETE'])
@error_handler
@auth
def api_blocklist():
    if request.method == 'GET':
        offset = extract_key(request, 'offset', False)

        search = request.args.get('search', '')
        if len(search) > 500:
            raise InvalidKeyValue('search', None)
        blocklist = get_blocklist(offset, search)
        result = [
            b.todict()
            for b in blocklist
        ]
        return return_api(result)

    elif request.method == 'POST':
        data = request.get_json()
        if not isinstance(data, dict):
            raise InvalidKeyValue(value=data)

        web_link = data.get('web_link')
        if web_link is not None and not (web_link and isinstance(web_link, str)):
            raise InvalidKeyValue('web_link', web_link)

        web_title = data.get('web_title')
        if not (
            web_title is None
            or web_title
                and isinstance(web_title, str)
        ):
            raise InvalidKeyValue('web_title', web_title)

        web_sub_title = data.get('web_sub_title')
        if not (
            web_sub_title is None
            or web_sub_title
                and isinstance(web_sub_title, str)
        ):
            raise InvalidKeyValue('web_sub_title', web_sub_title)

        download_link = data.get('download_link')
        if not (
            download_link is None
            or download_link
                and isinstance(download_link, str)
        ):
            raise InvalidKeyValue('download_link', download_link)

        download_service = data.get('download_service')
        if not (
            download_service is None
            or download_service
                and isinstance(download_service, str)
        ):
            raise InvalidKeyValue('download_service', download_service)

        if not data.get('download_service'):
            download_service = None
        else:
            try:
                download_service = DownloadService(data['download_service'])
            except ValueError:
                raise InvalidKeyValue(
                    'download_service', data['download_service']
                )

        if web_link is None and not (download_service == DownloadService.USENET and download_link):
            raise InvalidKeyValue('web_link', web_link)

        volume_id = data.get('volume_id')
        if not (volume_id and isinstance(volume_id, int)):
            raise InvalidKeyValue('volume_id', volume_id)

        issue_id = data.get('issue_id')
        if not (
            issue_id is None
            or issue_id
                and isinstance(issue_id, int)
        ):
            raise InvalidKeyValue('issue_id', issue_id)

        try:
            reason = BlocklistReason[
                BlocklistReasonID(data.get('reason_id')).name
            ]

        except ValueError:
            raise InvalidKeyValue('reason_id', data.get('reason_id'))

        result = add_to_blocklist(
            web_link=web_link,
            web_title=web_title,
            web_sub_title=web_sub_title,
            download_link=download_link,
            download_service=download_service,
            volume_id=volume_id,
            issue_id=issue_id,
            reason=reason
        ).todict()
        return return_api(result, code=201)

    elif request.method == 'DELETE':
        delete_blocklist()
        return return_api({})


@api.route('/blocklist/<int:id>', methods=['GET', 'DELETE'])
@error_handler
@auth
def api_blocklist_entry(id: int):
    if request.method == 'GET':
        result = get_blocklist_entry(id).todict()
        return return_api(result)

    elif request.method == 'DELETE':
        delete_blocklist_entry(id)
        return return_api({})


# region Credentials
@api.route('/credentials', methods=['GET', 'POST'])
@error_handler
@auth
def api_credentials():
    cred = Credentials()

    if request.method == 'GET':
        result = [
            c.todict(hide_password=True)
            for c in cred.get_all()
        ]
        return return_api(result)

    elif request.method == 'POST':
        data = request.get_json()
        if not isinstance(data, dict):
            raise InvalidKeyValue(value=data)

        if 'source' not in data:
            raise KeyNotFound('source')

        try:
            source = CredentialSource(
                data["source"]
            )

        except ValueError:
            raise InvalidKeyValue('source', data["source"])

        result = cred.add(CredentialData(
            id=-1,
            source=source,
            username=data.get("username"),
            email=data.get("email"),
            password=data.get("password"),
            api_key=data.get("api_key")
        ))
        return return_api(result.todict(hide_password=True), code=201)


@api.route('/credentials/<int:id>', methods=['GET', 'DELETE'])
@error_handler
@auth
def api_credential(id: int):
    cred = Credentials()
    if request.method == 'GET':
        result = cred.get_one(id).todict(hide_password=True)
        return return_api(result)

    elif request.method == 'DELETE':
        cred.delete(id)
        return return_api({})


# region External Clients
@api.route('/externalclients', methods=['GET', 'POST'])
@error_handler
@auth
def api_external_clients():
    if request.method == 'GET':
        result = ExternalClients.get_clients()
        return return_api(result)

    elif request.method == 'POST':
        data: dict = request.get_json()
        data = {
            k: data.get(k)
            for k in (
                'download_type', 'client_type',
                'title', 'enabled',
                'base_url',
                'username', 'password', 'api_token', 'category'
            )
        }

        if not isinstance(data["download_type"], int):
            raise InvalidKeyValue("download_type", data["download_type"])
        try:
            data["download_type"] = DownloadType(data["download_type"])
        except ValueError:
            raise InvalidKeyValue("download_type", data["download_type"])

        result = ExternalClients.add(**data).get_client_data()
        return return_api(result, code=201)


@api.route('/externalclients/options', methods=['GET'])
@error_handler
@auth
def api_external_clients_keys():
    result = {
        dt.value: {
            ct: [rt.value for rt in client.required_tokens]
            for ct, client in v.items()
        }
        for dt, v in ExternalClients.clients.items()
    }
    return return_api(result)


@api.route('/externalclients/test', methods=['POST'])
@error_handler
@auth
def api_external_clients_test():
    data: dict = request.get_json()
    data = {
        k: data.get(k)
        for k in (
            'download_type', 'client_type', 'base_url',
            'username', 'password', 'api_token', 'category'
        )
    }

    if not isinstance(data["download_type"], int):
        raise InvalidKeyValue("download_type", data["download_type"])
    try:
        data["download_type"] = DownloadType(data["download_type"])
    except ValueError:
        raise InvalidKeyValue("download_type", data["download_type"])

    result = ExternalClients.test(**data)
    return return_api(result)


@api.route('/externalclients/<int:id>', methods=['GET', 'PUT', 'DELETE'])
@error_handler
@auth
def api_external_client(id: int):
    if request.method == 'GET':
        client = ExternalClients.get_client(id)
        result = client.get_client_data()
        return return_api(result)

    elif request.method == 'PUT':
        client = ExternalClients.get_client(id)
        data: dict = request.get_json()
        data = {
            k: data.get(k)
            for k in (
                'title', 'enabled', 'base_url',
                'username', 'password', 'api_token'
            )
        } | ({'category': data['category']} if 'category' in data else {})
        client.update_client(data)
        return return_api(client.get_client_data())

    elif request.method == 'DELETE':
        ExternalClients.delete_client(id)
        return return_api({})


# region Mass Editor
@api.route('/masseditor', methods=['POST'])
@error_handler
@auth
def api_mass_editor():
    data = request.get_json()
    if not isinstance(data, dict):
        raise InvalidKeyValue('body', data)
    if 'action' not in data:
        raise KeyNotFound('action')
    if 'volume_ids' not in data:
        raise KeyNotFound('volume_ids')

    action: str = data['action']
    volume_ids: Union[List[int], Any] = data['volume_ids']
    args: Dict[str, Any] = data.get('args', {})

    if not (
        isinstance(volume_ids, list)
        and all(isinstance(v, int) for v in volume_ids)
    ):
        raise InvalidKeyValue('volume_ids', volume_ids)

    if not isinstance(args, dict):
        raise InvalidKeyValue('args', args)

    MassEditorActionManager.run_action(
        action, volume_ids, **args
    )
    return return_api({})


# region Files
@api.route('/files/<int:f_id>', methods=['GET', 'DELETE'])
@error_handler
@auth
def api_files(f_id: int):
    if request.method == 'GET':
        result = FilesDB.fetch(file_id=f_id)[0]
        return return_api(result)

    elif request.method == 'DELETE':
        delete_issue_file(f_id)
        return return_api({})
