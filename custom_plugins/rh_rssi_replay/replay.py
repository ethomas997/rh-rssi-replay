'''Loading recorded RSSI from saved races, and replaying it as mock seat readings.'''

import logging
import os
from contextlib import contextmanager

logger = logging.getLogger(__name__)

MAX_READINGS_PER_UPDATE = 500  # readings returned for one seat in one mock update


class RaceEntry:
    '''A saved race that has RSSI history, as listed in the race picker.'''
    def __init__(self, race_id, heat_id, round_id, duration, seat_count):
        self.race_id = race_id
        self.heat_id = heat_id
        self.round_id = round_id
        self.duration = duration
        self.seat_count = seat_count

    @property
    def short_name(self):
        return "H{}R{}".format(self.heat_id, self.round_id)

    @property
    def label(self):
        return "{} - {}s - Seats: {}".format(self.short_name, int(round(self.duration)), self.seat_count)


class SeatTrace:
    '''Recorded RSSI of one seat in a race, as (seconds from race start, RSSI) points in time order.'''
    def __init__(self, seat_index, points, enter_at, exit_at, callsign):
        self.seat_index = seat_index
        self.points = points
        self.idle_rssi = max(min(value for _offset, value in points), 1) if points else 1
        self.enter_at = enter_at
        self.exit_at = exit_at
        self.callsign = callsign


class LoadedRace:
    '''A race chosen for replay, with the RSSI traces of its seats.'''
    def __init__(self, entry, traces):
        self.entry = entry
        self.traces = traces  # dict of seat index to SeatTrace


class LiveSource:
    '''Reads saved races from the server's own database.'''
    def __init__(self, rhapi):
        self._rhapi = rhapi

    @property
    def races(self):
        return self._rhapi.db.races

    def race_by_id(self, race_id):
        return self._rhapi.db.race_by_id(race_id)

    def pilotruns_by_race(self, race_id):
        return self._rhapi.db.pilotruns_by_race(race_id)

    def pilot_by_id(self, pilot_id):
        return self._rhapi.db.pilot_by_id(pilot_id)


class DbSource:
    '''A database to replay from other than the server's own: a file on the server, or a file's contents
       sent from a browser and kept in memory only.'''
    def __init__(self, path=None, data=None, name=None):
        self.path = path
        self.data = data
        self.name = name or (os.path.basename(path) if path else '(in memory)')

    @property
    def in_memory(self):
        return self.data is not None


@contextmanager
def open_source(rhapi, source):
    '''Saved-race reader for a DbSource, or for the server's database when source is None.'''
    if source is None:
        yield LiveSource(rhapi)
    elif source.in_memory:
        with rhapi.db.open_readonly(source.data, source.name) as reader:
            yield reader
    else:
        with rhapi.db.open_readonly(source.path) as reader:
            yield reader


def _trace_points(rhapi, run, start_time):
    '''(seconds from race start, RSSI) points of a pilot run's history, in time order.'''
    history = rhapi.db.pilotrun_history(run)
    if not history:
        return []
    values, times = history
    if not values or len(values) != len(times):
        return []
    if start_time is None:
        start_time = times[0]
    points = [(t - start_time, int(v)) for v, t in zip(values, times) if v is not None and t is not None]
    points.sort(key=lambda p: p[0])
    return points


def list_races(rhapi, db_source):
    '''RaceEntry list of the saved races in a database that have RSSI history, in the order they were run.'''
    entries = []
    with open_source(rhapi, db_source) as source:
        for race in source.races or []:
            duration = None
            seat_count = 0
            for run in source.pilotruns_by_race(race.id) or []:
                points = _trace_points(rhapi, run, race.start_time)
                if points:
                    seat_count += 1
                    end = points[-1][0]
                    duration = end if duration is None else max(duration, end)
            if duration is not None:
                entries.append(RaceEntry(race.id, race.heat_id, race.round_id, max(duration, 0), seat_count))
    entries.sort(key=lambda e: e.race_id)
    return entries


def load_race(rhapi, db_source, entry):
    '''LoadedRace with the RSSI traces of a saved race's seats.'''
    traces = {}
    with open_source(rhapi, db_source) as source:
        race = source.race_by_id(entry.race_id)
        if race is None:
            raise ValueError("Race {} not found".format(entry.short_name))
        for run in source.pilotruns_by_race(race.id) or []:
            points = _trace_points(rhapi, run, race.start_time)
            if not points:
                continue
            callsign = None
            if run.pilot_id:
                pilot = source.pilot_by_id(run.pilot_id)
                callsign = getattr(pilot, 'callsign', None) if pilot else None
            traces[run.node_index] = SeatTrace(run.node_index, points, run.enter_at, run.exit_at, callsign)
    return LoadedRace(entry, traces)


class SeatPlayback:
    '''Replays one seat's trace, finding crossings and passes from the seat's current EnterAt/ExitAt levels,
       as a node does.'''
    def __init__(self, trace):
        self.trace = trace
        self.pos = 0
        self.lap_id = None
        self.crossing = False
        self.peak = 0
        self.peak_first = 0.0
        self.peak_last = 0.0
        self.last_pass_peak = 0
        self.node_peak = 0
        self.node_nadir = 0
        self.pass_nadir = 0
        self.passes = 0

    @property
    def done(self):
        return self.pos >= len(self.trace.points)

    def advance(self, node, due_time, begin, now, sample_cls):
        '''SignalSamples for the points due by 'now', skipping those due before 'begin'; 'due_time' gives the
           monotonic time of a point from its offset.'''
        if self.lap_id is None:
            self.lap_id = max(node.node_lap_id, 0)
        samples = []
        points = self.trace.points
        while self.pos < len(points) and len(samples) < MAX_READINGS_PER_UPDATE:
            offset, value = points[self.pos]
            due = due_time(offset)
            if due > now:
                break
            self.pos += 1
            if due < begin:
                continue
            samples.append(self._sample(node, due, max(value, 1), sample_cls))
        return samples

    def _sample(self, node, due, value, sample_cls):
        ms_val = 0
        if not self.crossing:
            if value >= node.enter_at_level:
                self.crossing = True
                self.peak = value
                self.peak_first = self.peak_last = due
                self.pass_nadir = value
        else:
            if value > self.peak:
                self.peak = value
                self.peak_first = self.peak_last = due
            elif value == self.peak:
                self.peak_last = due
            self.pass_nadir = min(self.pass_nadir, value)
            if value < node.exit_at_level:
                self.crossing = False
                self.lap_id += 1
                self.passes += 1
                pass_time = (self.peak_first + self.peak_last) / 2.0
                ms_val = int(round((due - pass_time) * 1000))
                self.last_pass_peak = self.peak
        self.node_peak = max(self.node_peak, value)
        self.node_nadir = value if not self.node_nadir else min(self.node_nadir, value)
        return sample_cls(
            lap_id=self.lap_id,
            rssi=value,
            cross_flag=self.crossing,
            ms_val=ms_val,
            node_peak_rssi=self.node_peak,
            pass_peak_rssi=self.peak if self.crossing else self.last_pass_peak,
            pass_nadir_rssi=self.pass_nadir,
            node_nadir_rssi=self.node_nadir,
            peak_rssi=value,
            read_time=due,
        )


class Playback:
    '''Replays a LoadedRace into the mock seats while a race is staging or running, at a multiple of the
       recorded speed that can be changed during the race. The lead-in before the race start is always at the
       recorded speed.'''
    def __init__(self, loaded, speed=1.0):
        self.loaded = loaded
        self.speed = speed
        self.base = None    # monotonic start time of the race being replayed into
        self.begin = None   # monotonic time readings start being given (the race's stage time)
        self.speed_changes = []  # (monotonic time, seconds into the recording, speed from there on)
        self.seats = {}
        self.started = False

    def reset(self, base, begin):
        self.base = base
        self.begin = begin
        self.speed_changes = [(base, 0.0, self.speed)]
        self.seats = {index: SeatPlayback(trace) for index, trace in self.loaded.traces.items()}
        self.started = True

    def set_speed(self, speed, now):
        '''Changes the speed from 'now' on; a change before the race start applies from the start.'''
        self.speed = speed
        if not self.started:
            return
        if now <= self.base:
            self.speed_changes = [(self.base, 0.0, speed)]
        else:
            self.speed_changes.append((now, self.position(now), speed))

    def position(self, now):
        '''Seconds into the recording that playback is at (negative before the race start).'''
        if now <= self.base:
            return now - self.base
        start, offset, speed = self.speed_changes[-1]
        return offset + (now - start) * speed

    def due_time(self, offset):
        '''Monotonic time that a point of the recording is played.'''
        if offset <= 0:
            return self.base + offset
        start, start_offset, speed = next(change for change in reversed(self.speed_changes) if change[1] <= offset)
        return start + (offset - start_offset) / speed

    def read(self, node, base, begin, now, sample_cls):
        if base != self.base:
            self.reset(base, begin)
        seat = self.seats.get(node.index)
        if not seat:
            return None
        return seat.advance(node, self.due_time, begin, now, sample_cls) or None

    def seat_done(self, index):
        seat = self.seats.get(index)
        return seat is None or seat.done

    def idle_sample(self, node, sample_cls):
        '''A quiet reading with no crossing, for a seat outside of replay, so no crossing stays open.'''
        trace = self.loaded.traces.get(node.index)
        return sample_cls(lap_id=max(node.node_lap_id, 0), rssi=trace.idle_rssi if trace else 1, cross_flag=False,
                          history_flag=False)

    @property
    def finished(self):
        return self.started and all(seat.done for seat in self.seats.values())
