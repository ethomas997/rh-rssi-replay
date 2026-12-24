'''RSSI Replay plugin: replays the RSSI recorded in a saved race into mock seats when a race is run.'''

import html
import inspect
import io
import logging
import os
import time
import zipfile

import gevent
from flask import Blueprint

from . import replay

logger = logging.getLogger(__name__)

PLUGIN_LABEL = 'RSSI Replay'
SIGNAL_NAME = 'rssi_replay'
PANEL = 'rssi_replay'
NOTICE_PANEL = 'rssi_replay_inactive'  # shown in place of the panel while a seat is not a mock node
PANEL_ORDER = 150  # Run page: between main_panel (100) and Race Management (200)
HIDDEN_PAGE = None  # page value of a panel not shown on any page
NODES_CHANGE_PRIORITY = 50  # below 100, so the handler runs before the server refreshes the pages
CONFIG_SECTION = 'RSSI_REPLAY'
FIELD_RACE = 'rssi_replay_race'
FIELD_SPEED = 'rssi_replay_speed'
FIELD_FILE = 'rssi_replay_file'
FIELD_STATUS = 'rssi_replay_status'
MD_DETAILS = 'rssi_replay_details'
MD_NOTICE = 'rssi_replay_notice'
BTN_PICK = 'rssi_replay_pick'
BTN_LIVE = 'rssi_replay_live'
NO_RACE = 'none'
# multiples of the recorded speed
SPEEDS = ('0.1', '0.25', '0.5', '0.75', '1', '1.5', '2', '3', '4', '5', '8', '10', '20', '50')
NORMAL_SPEED = '1'
STATIC_URL = '/rssi_replay/static'
ZIP_DATABASE_NAME = 'database.db'      # file used from a picked zip archive
MAX_ZIP_DATABASE_SIZE = 512 * 1024 * 1024
STATUS_INTERVAL = 0.5
END_MARGIN = 1.0  # seconds past the recording's end before the race is stopped, so its last readings are processed


def missing_features(rhapi):
    '''Names of the plugin-support server features this plugin needs that the server lacks.'''
    missing = []
    for obj, name in (
            (rhapi.interface, 'register_mock_signal'),
            (rhapi.interface, 'is_mock_only'),
            (rhapi.db, 'open_readonly'),
            (rhapi.db, 'pilotrun_history'),
            (rhapi.db, 'backup_list'),
            (rhapi.ui, 'update_field'),
            (rhapi.ui, 'update_field_options'),
            (rhapi.ui, 'update_markdown'),
            (rhapi.ui, 'register_script'),
            (rhapi.ui, 'register_stylesheet'),
            (rhapi.ui, 'socket_send_to')):
        if not callable(getattr(obj, name, None)):
            missing.append(name)
    if 'backup_dir' not in dir(type(rhapi.db)):
        missing.append('backup_dir')
    for obj, fn_name, params in (
            (rhapi.ui, 'register_quickbutton', ('requires_auth', 'client_context')),
            (rhapi.ui, 'socket_listen', ('client_context',)),
            (rhapi.fields, 'register_function_binding', ('client_context',)),
            (rhapi.db, 'open_readonly', ('name',))):
        fn = getattr(obj, fn_name, None)
        if not callable(fn):
            continue
        try:
            names = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            names = {}
        missing.extend("{}({})".format(fn.__name__, p) for p in params if p not in names)
    try:
        from RHUI import UIFieldType
        UIFieldType.STATUS
    except (ImportError, AttributeError):
        missing.append('UIFieldType.STATUS')
    return missing


def show_unavailable(rhapi, text, panel=PANEL):
    '''Run-page panel holding only a message, using the API every server version has.'''
    rhapi.ui.register_panel(panel, PLUGIN_LABEL, 'run', order=PANEL_ORDER, open=False)
    rhapi.ui.register_markdown(panel, MD_NOTICE, text)


def initialize(rhapi):
    missing = missing_features(rhapi)
    if missing:
        logger.error("{} plugin not started: server lacks plugin-support features ({})".format(
            PLUGIN_LABEL, ', '.join(missing)))
        show_unavailable(rhapi, "**{} is not available.** This RotorHazard server does not have the plugin-support "
                         "features it needs.".format(PLUGIN_LABEL))
        return
    RssiReplay(rhapi)


class RssiReplay:
    def __init__(self, rhapi):
        from eventmanager import Evt
        self._rhapi = rhapi
        self._evt = Evt
        self._enabled = False
        self._signal_registered = False
        self._panel_registered = False  # panel fields, races and status loop, set up on the first activation
        self._notice_shown = False
        self._unavailable = False   # the mock signal name was in use, so the plugin never activates
        self._db_source = None      # replay.DbSource the races come from; None for the server's own database
        self._races = []            # RaceEntry list from that database
        self._selected = None       # RaceEntry chosen, or None
        self._speed = NORMAL_SPEED  # one of SPEEDS
        self._playback = None       # Playback of the chosen race
        self._signal_active = False
        self._stopped_base = None   # start time of the race this plugin last stopped at the end of playback
        self._last_status = None
        self._last_details = None
        rhapi.config.register_section(CONFIG_SECTION)
        rhapi.events.on(Evt.STARTUP, self.on_startup, name='rssi_replay_startup')
        nodes_change = getattr(Evt, 'NODES_CHANGE', None)
        if nodes_change:
            rhapi.events.on(nodes_change, self.on_nodes_change, priority=NODES_CHANGE_PRIORITY,
                            name='rssi_replay_nodes_change')

    #
    # Startup and seat changes
    #

    def on_startup(self, _args=None):
        from RHRace import RaceStatus
        self._race_status = RaceStatus
        # registered while inactive too, as the server accepts blueprints only before it serves requests
        self._register_assets()
        self._register_handlers()
        if not self._rhapi.interface.is_mock_only():
            self._show_inactive()
            return
        self._activate()

    def on_nodes_change(self, args=None):
        if self._unavailable:
            return
        args = args or {}
        mock_only = self._rhapi.interface.is_mock_only()
        if mock_only and not self._enabled:
            self._activate()
        elif not mock_only and self._enabled:
            self._deactivate()
        elif mock_only:
            logger.info("{}: number of seats now {}".format(PLUGIN_LABEL, args.get('num_nodes')))
            self._update_status(force=True)

    def _activate(self):
        '''Starts replaying into the mock seats; the mock signal, panel fields, races and status loop are set up
           on the first activation only.'''
        rhapi = self._rhapi
        if not self._signal_registered:
            if not rhapi.interface.register_mock_signal(SIGNAL_NAME, PLUGIN_LABEL, self._make_signal()):
                self._unavailable = True
                self._hide_notice()
                show_unavailable(rhapi, "**{} is not available.** Its mock signal name is already in use.".format(
                    PLUGIN_LABEL))
                return
            self._signal_registered = True
        self._enabled = True
        self._hide_notice()
        if not self._panel_registered:
            self._register_panel()
            self._panel_registered = True
            self._load_races(None)
            gevent.spawn(self._status_loop)
        else:
            rhapi.ui.register_panel(PANEL, PLUGIN_LABEL, 'run', order=PANEL_ORDER)
            if self._selected:
                self._set_signal(True)
            self._update_status(force=True)
        logger.info("{} plugin ready".format(PLUGIN_LABEL))

    def _deactivate(self):
        '''Stops any playback and puts the mock signal setting back, once a seat is not a mock node.'''
        self._enabled = False
        if self._playback:
            self._playback = self._new_playback(self._playback.loaded)
        self._set_signal(False)
        self._show_inactive()

    def _show_inactive(self):
        logger.warning("{} plugin inactive: it operates only when every seat is a mock node".format(PLUGIN_LABEL))
        show_unavailable(self._rhapi, "**{} is inactive.** It operates only when every seat is a mock node "
                         "(no timing hardware).".format(PLUGIN_LABEL), panel=NOTICE_PANEL)
        self._notice_shown = True
        if self._panel_registered:
            self._rhapi.ui.register_panel(PANEL, PLUGIN_LABEL, HIDDEN_PAGE, order=PANEL_ORDER)

    def _hide_notice(self):
        if self._notice_shown:
            self._rhapi.ui.register_panel(NOTICE_PANEL, PLUGIN_LABEL, HIDDEN_PAGE, order=PANEL_ORDER)
            self._notice_shown = False

    def _make_signal(self):
        from MockSignal import MockSignalProvider, SignalSample
        self._sample_cls = SignalSample
        controller = self

        class ReplaySignal(MockSignalProvider):
            def start(self):
                controller._signal_active = True

            def stop(self):
                controller._signal_active = False

            def read(self, node, now):
                return controller.read(node, now)

        return ReplaySignal()

    def _register_assets(self):
        static_dir = os.path.join(os.path.dirname(__file__), 'static')
        bp = Blueprint('rssi_replay', __name__, static_folder=static_dir, static_url_path=STATIC_URL)
        self._rhapi.ui.blueprint_add(bp)
        self._rhapi.ui.register_script('run', STATIC_URL + '/rssi_replay.js')
        self._rhapi.ui.register_stylesheet('run', STATIC_URL + '/rssi_replay.css')

    def _register_panel(self):
        from RHUI import UIField, UIFieldSelectOption, UIFieldType
        rhapi = self._rhapi
        rhapi.ui.register_panel(PANEL, PLUGIN_LABEL, 'run', order=PANEL_ORDER)
        rhapi.fields.register_function_binding(
            UIField(FIELD_STATUS, 'Status:', UIFieldType.STATUS),
            lambda _args=None: self._last_status or '', self._ignore_value, panel=PANEL)
        rhapi.fields.register_function_binding(
            UIField(FIELD_RACE, 'Race to Replay:', UIFieldType.SELECT, options=self._race_options(),
                    desc='Saved race whose RSSI is replayed into the seats when a race is run'),
            self._get_race, self._set_race, panel=PANEL, client_context=True)
        rhapi.fields.register_function_binding(
            UIField(FIELD_SPEED, 'Playback Speed:', UIFieldType.SELECT, value=NORMAL_SPEED,
                    options=[UIFieldSelectOption(speed, speed + 'x') for speed in SPEEDS],
                    desc='Lap times are shorter when faster and longer when slower'),
            lambda _args=None: self._speed, self._set_speed, panel=PANEL)
        rhapi.fields.register_function_binding(
            UIField(FIELD_FILE, 'Database:', UIFieldType.STATUS),
            lambda _args=None: self._source_name(), self._ignore_value, panel=PANEL)
        rhapi.ui.register_markdown(PANEL, MD_DETAILS, '')
        rhapi.ui.register_quickbutton(PANEL, BTN_PICK, 'Select DB...', self._on_pick_button, requires_auth=True)
        rhapi.ui.register_quickbutton(PANEL, BTN_LIVE, 'Use Server DB', self._on_live_button,
                                      requires_auth=True, client_context=True)

    def _register_handlers(self):
        ui = self._rhapi.ui
        ui.socket_listen('rssi_replay_hello', self._on_hello, client_context=True)
        ui.socket_listen('rssi_replay_list_dir', self._on_list_dir, requires_auth=True, client_context=True)
        ui.socket_listen('rssi_replay_select_db', self._on_select_db, requires_auth=True, client_context=True)
        ui.socket_listen('rssi_replay_upload', self._on_upload, requires_auth=True, client_context=True)
        evt = self._evt
        for name in ('LAPS_SAVE', 'DATABASE_RESET', 'DATABASE_INITIALIZE', 'DATABASE_RECOVER',
                     'DATABASE_RESTORE', 'DATABASE_IMPORT'):
            event = getattr(evt, name, None)
            if event:
                self._rhapi.events.on(event, self._on_live_db_change, name='rssi_replay_' + name.lower())

    #
    # Database and race selection
    #

    def _source_name(self):
        source = self._db_source
        if source is None:
            return "This server's database"
        return source.name + (' (from this computer)' if source.in_memory else '')

    def _race_options(self):
        from RHUI import UIFieldSelectOption
        options = [UIFieldSelectOption(NO_RACE, 'None')]
        options.extend(UIFieldSelectOption(str(entry.race_id), entry.label) for entry in self._races)
        return options

    def _load_races(self, source):
        '''Makes the races of a DbSource (None for the server's own database) the ones offered; returns an
           error text or None.'''
        try:
            races = replay.list_races(self._rhapi, source)
        except (FileNotFoundError, ValueError) as ex:
            return str(ex)
        except Exception as ex:
            logger.exception("Unable to read races from {}".format(source.name if source else 'server database'))
            return "Unable to read races: {}".format(ex)
        same_source = source is self._db_source or (source is None and self._db_source is None)
        self._db_source = source
        self._races = races
        keep = self._selected if same_source and self._selected else None
        if keep and not any(e.race_id == keep.race_id for e in races):
            keep = None
        self._rhapi.ui.update_field_options(PANEL, FIELD_RACE, self._race_options())
        if keep is None:
            self._select(None)
        self._rhapi.ui.update_field(PANEL, FIELD_FILE, self._source_name())
        self._broadcast_state()
        self._update_status(force=True)
        logger.info("{}: {} race(s) with RSSI history in {}".format(PLUGIN_LABEL, len(races), self._source_name()))
        return None

    @staticmethod
    def _ignore_value(_value=None, _args=None):
        pass  # display-only fields

    def _get_race(self, _args=None):
        return str(self._selected.race_id) if self._selected else NO_RACE

    def _set_race(self, value, _args=None, client=None):
        if self._race_running():
            self._notify(client, "A race is running; choose the replay race after it ends.")
            self._rhapi.ui.update_field(PANEL, FIELD_RACE, self._get_race())
            return
        entry = None
        if value and value != NO_RACE:
            entry = next((e for e in self._races if str(e.race_id) == str(value)), None)
        error = self._select(entry)
        if error:
            self._notify(client, error)

    def _set_speed(self, value, _args=None):
        '''Changes the playback speed, from the current position on if a race is running.'''
        if str(value) in SPEEDS and str(value) != self._speed:
            self._speed = str(value)
            if self._playback and self._race_running():
                self._playback.set_speed(float(self._speed), time.monotonic())
            elif self._playback:
                self._playback = self._new_playback(self._playback.loaded)
        self._rhapi.ui.update_field(PANEL, FIELD_SPEED, self._speed)
        self._update_status(force=True)

    def _new_playback(self, loaded):
        return replay.Playback(loaded, float(self._speed))

    def _select(self, entry):
        '''Chooses the race to replay (None for none); returns an error text or None.'''
        if entry is None:
            self._selected = None
            self._playback = None
            self._set_signal(False)
        else:
            try:
                loaded = replay.load_race(self._rhapi, self._db_source, entry)
            except Exception as ex:
                logger.exception("Unable to load race {}".format(entry.short_name))
                self._selected = None
                self._playback = None
                self._set_signal(False)
                self._rhapi.ui.update_field(PANEL, FIELD_RACE, NO_RACE)
                return "Unable to load {}: {}".format(entry.short_name, ex)
            self._selected = entry
            self._playback = self._new_playback(loaded)
            self._set_signal(True)
        self._rhapi.ui.update_field(PANEL, FIELD_RACE, self._get_race())
        self._update_status(force=True)
        return None

    def _set_signal(self, on):
        '''Points the server's mock signal setting at this plugin, or back at what it was before.'''
        config = self._rhapi.config
        current = str(config.get('GENERAL', 'MOCK_NODE_SIGNAL') or 0)
        if on and current != SIGNAL_NAME:
            config.set(CONFIG_SECTION, 'PREV_SIGNAL', current)
            config.set('GENERAL', 'MOCK_NODE_SIGNAL', SIGNAL_NAME)
        elif not on and current == SIGNAL_NAME:
            prev = str(config.get(CONFIG_SECTION, 'PREV_SIGNAL') or 0)
            config.set('GENERAL', 'MOCK_NODE_SIGNAL', int(prev) if prev.isdigit() else prev)

    def _on_live_db_change(self, _args=None):
        if self._panel_registered and self._db_source is None:
            self._load_races(None)

    #
    # Client requests
    #

    def _on_hello(self, _data=None, client=None):
        if client:
            self._send_state(client.sid)

    def _on_pick_button(self, _args=None):
        pass  # the page's script opens the picker

    def _on_live_button(self, _args=None, client=None):
        if self._race_running():
            self._notify(client, "A race is running; change the database after it ends.")
            return
        error = self._load_races(None)
        if error:
            self._notify(client, error)

    def _on_list_dir(self, data=None, client=None):
        if client and self._enabled:
            listing = self._list_dir((data or {}).get('path'))
            self._rhapi.ui.socket_send_to(client.sid, 'rssi_replay_dir', listing)

    def _list_dir(self, path):
        '''Folders and .db files in a folder within the server's backup folder (the backup folder itself if
           path is not within it).'''
        backup_dir = os.path.abspath(self._rhapi.db.backup_dir)
        path = os.path.abspath(path) if path else backup_dir
        if not self._in_dir(path, backup_dir) or not os.path.isdir(path):
            path = backup_dir
        dirs = []
        files = []
        error = None
        if os.path.isdir(path):
            try:
                with os.scandir(path) as entries:
                    for entry in entries:
                        try:
                            if entry.is_dir():
                                dirs.append(entry.name)
                            elif entry.is_file() and entry.name.lower().endswith('.db'):
                                stat = entry.stat()
                                files.append({'name': entry.name, 'size': stat.st_size, 'mtime': stat.st_mtime})
                        except OSError:
                            pass
            except OSError as ex:
                error = str(ex)
        dirs.sort(key=str.casefold)
        files.sort(key=lambda f: f['name'].casefold())
        source = self._db_source
        return {
            'path': path,
            'display_path': os.path.relpath(path, os.path.dirname(backup_dir)),
            'sep': os.sep,
            'parent': os.path.dirname(path) if path != backup_dir else None,
            'dirs': dirs,
            'files': files,
            'error': error,
            'current': source.path if source and not source.in_memory else None,
        }

    def _on_select_db(self, data=None, client=None):
        if not self._enabled:
            return
        if self._race_running():
            self._notify(client, "A race is running; change the database after it ends.")
            return
        path = (data or {}).get('path')
        if not path:
            error = self._load_races(None)
        else:
            path = os.path.abspath(path)
            if not self._in_dir(path, self._rhapi.db.backup_dir):
                self._notify(client, "Only database files in the server's backup folder can be chosen here.")
                return
            error = self._load_races(replay.DbSource(path=path))
        if error:
            self._notify(client, error)
        else:
            self._notify_if_no_races(client)

    def _on_upload(self, data=None, client=None):
        '''A database file picked in the browser; its contents are read in memory and not saved.'''
        if not self._enabled:
            return
        if self._race_running():
            self._notify(client, "A race is running; change the database after it ends.")
            return
        data = data or {}
        content = data.get('data')
        name = os.path.basename(str(data.get('name') or 'database.db').replace('\\', '/')) or 'database.db'
        if not isinstance(content, (bytes, bytearray)) or not content:
            self._notify(client, "No file data received.")
            return
        logger.info("{}: received {} ({} bytes), kept in memory".format(PLUGIN_LABEL, name, len(content)))
        content = bytes(content)
        if zipfile.is_zipfile(io.BytesIO(content)):
            try:
                member, content = self._database_from_zip(content)
            except ValueError as ex:
                self._notify(client, "{}: {}".format(name, ex))
                return
            name = "{} ({})".format(name, member)
        error = self._load_races(replay.DbSource(data=content, name=name))
        if error:
            self._notify(client, error)
        else:
            self._notify_if_no_races(client)

    def _notify_if_no_races(self, client):
        if not self._races:
            self._notify(client, "{} has no saved races with RSSI data to replay.".format(self._db_source.name
                                                                                          if self._db_source else
                                                                                          "This server's database"))

    @staticmethod
    def _database_from_zip(content):
        '''(member name, contents) of the 'database.db' file in a zip archive's contents, the one nearest the top
           if there are several; raises ValueError if there is none or it can't be read.'''
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                members = [info for info in archive.infolist()
                           if not info.is_dir() and info.filename.replace('\\', '/').rsplit('/', 1)[-1].lower()
                           == ZIP_DATABASE_NAME]
                if not members:
                    raise ValueError("no {} file in the zip archive".format(ZIP_DATABASE_NAME))
                member = min(members, key=lambda info: (info.filename.count('/'), info.filename))
                if member.file_size > MAX_ZIP_DATABASE_SIZE:
                    raise ValueError("{} in the zip archive is too large ({} bytes)".format(
                        member.filename, member.file_size))
                return member.filename, archive.read(member)
        except (zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError, RuntimeError, OSError) as ex:
            raise ValueError("unable to read the zip archive ({})".format(ex)) from None

    @staticmethod
    def _in_dir(path, directory):
        directory = os.path.abspath(directory)
        try:
            return os.path.commonpath([os.path.abspath(path), directory]) == directory
        except ValueError:
            return False

    def _notify(self, client, text):
        self._update_status(force=True)  # replaces a "Reading database..." shown while a request was handled
        if client:
            self._rhapi.ui.socket_send_to(client.sid, 'rssi_replay_notice', {'message': text})
        else:
            logger.info("{}: {}".format(PLUGIN_LABEL, text))

    def _state(self):
        '''Database name and its tooltip text, for the page's script.'''
        source = self._db_source
        if source is None:
            title = "The database this server is using"
        elif source.in_memory:
            title = "{}, picked on a browser's computer and held in memory only (pick it again after a server " \
                    "restart)".format(source.name)
        else:
            title = source.path
        return {'file_name': self._source_name(), 'title': title}

    def _send_state(self, sid):
        self._rhapi.ui.socket_send_to(sid, 'rssi_replay_state', self._state())

    def _broadcast_state(self):
        self._rhapi.ui.socket_broadcast('rssi_replay_state', self._state())

    #
    # Replay
    #

    def _race_running(self):
        status = self._rhapi.race.status
        return status in (self._race_status.STAGING, self._race_status.RACING)

    def read(self, node, now):
        '''Readings for a mock seat; runs in the mock interface's update greenlet, so must not block.'''
        playback = self._playback
        if not playback or not self._enabled:
            return None
        if self._race_running():
            race = self._rhapi.race
            samples = playback.read(node, race.start_time_internal, race.stage_time_internal, now, self._sample_cls)
            if samples or not playback.seat_done(node.index):
                return samples
        return playback.idle_sample(node, self._sample_cls)

    #
    # Status
    #

    def _status_loop(self):
        while True:
            gevent.sleep(STATUS_INTERVAL)
            if not self._enabled:
                continue
            try:
                self._check_playback_end()
                self._update_status()
            except Exception:
                logger.exception("{}: status update failed".format(PLUGIN_LABEL))

    def _playback_ended(self):
        '''Whether the race being run has gone past the end of the recording.'''
        playback = self._playback
        return bool(playback and self._selected and playback.started
                    and playback.base == self._rhapi.race.start_time_internal
                    and time.monotonic() >= playback.due_time(self._selected.duration) + END_MARGIN)

    def _check_playback_end(self):
        '''Stops the race once, when the recording has been played to its end.'''
        playback = self._playback
        if self._rhapi.race.status != self._race_status.RACING or not self._playback_ended():
            return
        if self._stopped_base == playback.base:
            return
        self._stopped_base = playback.base
        logger.info("{}: playback of {} complete; stopping race".format(PLUGIN_LABEL, self._selected.short_name))
        self._rhapi.race.stop()

    def _status_text(self):
        entry = self._selected
        if not entry:
            return "Off"
        if not self._signal_active and str(self._rhapi.config.get('GENERAL', 'MOCK_NODE_SIGNAL')) != SIGNAL_NAME:
            return "Mock Node Signal (Advanced Settings) is not set to {}; nothing is replayed".format(PLUGIN_LABEL)
        playback = self._playback
        num_seats = len(self._rhapi.interface.seats)
        passes = ', '.join("S{} {}".format(i + 1, seat.passes) for i, seat in sorted(playback.seats.items())
                           if i < num_seats)
        name = entry.short_name
        if self._speed != NORMAL_SPEED:
            name += " at {}x".format(self._speed)
        if self._race_running() and playback.base != self._rhapi.race.start_time_internal:
            return "Starting {}".format(name)
        if self._race_running() and playback.started:
            if self._playback_ended():
                return "{}: playback complete; passes {}".format(name, passes or '-')
            return "Playing {}: {:.0f} of {:.0f}s; passes {}".format(
                name, min(max(playback.position(time.monotonic()), 0), entry.duration), entry.duration, passes or '-')
        if playback.started:
            stopped = " Race stopped at end of playback." if self._stopped_base == playback.base else ""
            return "Done {}: passes {}.{} Replays again with the next race.".format(
                name, passes or '-', stopped)
        return "Ready: {} ({:.0f}s) replays when a race is started".format(name, entry.duration)

    def _details_text(self):
        if not self._playback:
            return ''
        seats = self._rhapi.interface.seats
        rows = ['<table class="rssi-replay-seats"><tr><th>Seat</th><th>Pilot</th>'
                '<th>Recorded EnterAt / ExitAt</th><th>Current EnterAt / ExitAt</th></tr>']
        for index, trace in sorted(self._playback.loaded.traces.items()):
            if index < len(seats):
                node = seats[index]
                current = "{} / {}".format(node.enter_at_level, node.exit_at_level)
                if not node.frequency:
                    current += " (no frequency; skipped)"
            else:
                current = "(no such seat; skipped)"
            rows.append("<tr><td>{}</td><td>{}</td><td>{} / {}</td><td>{}</td></tr>".format(
                index + 1, html.escape(trace.callsign or '-'), trace.enter_at, trace.exit_at, current))
        rows.append('</table>')
        return ''.join(rows)

    def _update_status(self, force=False):
        if not self._enabled:
            return
        status = self._status_text()
        if force or status != self._last_status:
            self._last_status = status
            self._rhapi.ui.update_field(PANEL, FIELD_STATUS, status)
        details = self._details_text()
        if force or details != self._last_details:
            self._last_details = details
            self._rhapi.ui.update_markdown(PANEL, MD_DETAILS, details)
