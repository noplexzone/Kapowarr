# -*- coding: utf-8 -*-

from io import BytesIO
from json import dumps
from typing import Any

from flask import Blueprint, redirect, render_template, request, send_file

from backend.base.definitions import Constants
from backend.implementations.library_filters import FIELDS, MAX_RULES, OPERATORS
from backend.internals.server import Server

ui = Blueprint('ui', __name__)
methods = ['GET']
THEMES = {
    'light': 'Light',
    'dark': 'Dark',
    'spider-man': 'Spider-Man',
    'invincible': 'Invincible',
    'hulk': 'Hulk',
}


def render(filename: str, **kwargs: Any) -> str:
    theme = request.cookies.get('theme', 'light')
    if theme == 'dark-mode':
        theme = 'dark'
    if theme not in THEMES:
        theme = 'light'

    return render_template(
        filename,
        url_base=Server.url_base,
        theme=theme,
        themes=THEMES,
        **kwargs
    )


@ui.route('/manifest.json', methods=methods)
def ui_manifest():
    return send_file(
        BytesIO(dumps(
            {
                "name": "Kapowarr",
                "short_name": "Kapowarr",
                "description": "Kapowarr is a software to build and manage a comic book library, fitting in the *arr suite of software.",
                "display": "standalone",
                "orientation": "portrait-primary",
                "start_url": f"{Server.url_base}/",
                "scope": f"{Server.url_base}/",
                "id": f"{Server.url_base}/",
                "background_color": "#464b51",
                "theme_color": "#ebc700",
                "icons": [
                    {
                        "src": f"{Server.url_base}/static/img/favicon.svg",
                        "type": "image/svg+xml",
                        "sizes": "any"
                    }
                ]
            },
            indent=4
        ).encode('utf-8')),
        mimetype="application/manifest+json",
        download_name="manifest.json"
    ), 200


@ui.route('/login', methods=methods)
def ui_login():
    return render('login.html')


@ui.route('/', methods=methods)
def ui_volumes():
    return render('volumes.html', filter_fields=FIELDS, filter_operators=OPERATORS, filter_limit=MAX_RULES)


@ui.route('/add', methods=methods)
def ui_add_volume():
    return render('add_volume.html')


@ui.route('/discover', methods=methods)
def ui_discover():
    return render('discover.html')


@ui.route('/library-import', methods=methods)
def ui_library_import():
    return render('library_import.html')


@ui.route('/library-health', methods=methods)
def ui_library_health():
    return render('library_health.html')


@ui.route('/volumes/<id>', methods=methods)
@ui.route('/volumes/<id>/manual-search/<int:issue_id>', methods=methods)
def ui_view_volume(id, issue_id=None):
    return render('view_volume.html', volume_id=id, search_issue_id=issue_id,
                  upload_max_files=Constants.COMIC_UPLOAD_MAX_FILES,
                  upload_max_bytes=Constants.COMIC_UPLOAD_MAX_BYTES,
                  upload_max_gib=Constants.COMIC_UPLOAD_MAX_GIB)


@ui.route('/wanted/missing', methods=methods)
def ui_missing_issues():
    return render('wanted_missing.html')


@ui.route('/calendar', methods=methods)
def ui_calendar():
    return render('release_calendar.html')


@ui.route('/settings/qualityprofiles', methods=methods)
def ui_quality_profiles():
    return render('settings_quality_profiles.html')


@ui.route('/activity/queue', methods=methods)
def ui_queue():
    return render('queue.html')


@ui.route('/activity/history', methods=methods)
def ui_history():
    return render('history.html')


@ui.route('/activity/blocklist', methods=methods)
def ui_blocklist():
    return render('blocklist.html')


@ui.route('/system/status', methods=methods)
def ui_status():
    return render('status.html')


@ui.route('/system/tasks', methods=methods)
def ui_tasks():
    return render('tasks.html')


@ui.route('/system/backups', methods=methods)
def ui_backup():
    return render('backups.html')


@ui.route('/settings', methods=methods)
def ui_settings():
    return redirect(f'{Server.url_base}/settings/mediamanagement')


@ui.route('/settings/mediamanagement', methods=methods)
def ui_mediamanagement():
    return render('settings_mediamanagement.html')


@ui.route('/settings/indexers', methods=methods)
def ui_indexers():
    return render('settings_indexers.html')


@ui.route('/settings/download', methods=methods)
def ui_download():
    return render('settings_download.html')


@ui.route('/settings/downloadclients', methods=methods)
def ui_download_clients():
    return render('settings_download_clients.html')


@ui.route('/settings/metadata', methods=methods)
def ui_metadata():
    return render('settings_metadata.html')


@ui.route('/settings/general', methods=methods)
def ui_general():
    return render('settings_general.html')
