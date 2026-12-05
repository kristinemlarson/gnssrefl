import datetime
import gzip
import json
import os
import queue
import threading
from types import SimpleNamespace

import numpy as np
import pytest

import gnssrefl.gps as g
import gnssrefl.stream2snr as s2s
from gnssrefl.extract_arcs import extract_arcs_from_file, extract_arcs_from_station
from gnssrefl.read_snr_files import _parse_snr_filename, load_snr_time_filtered, read_snr
from gnssrefl.utils import FileManagement

UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 11, 21, 12, 30, tzinfo=UTC)


def gps_seconds(when):
    return (when - s2s.GPS_EPOCH).total_seconds()


def cached(tmp_path, product, epoch, content=b'x'):
    path = tmp_path / f"{epoch.year}" / 'sp3' / s2s.orbit_filename(product, epoch)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


@pytest.fixture
def orbits(tmp_path, monkeypatch):
    monkeypatch.setenv('ORBITS', str(tmp_path))
    return tmp_path


# --- real-time orbits ---------------------------------------------------------

def test_an_orbit_filename_gives_its_epoch_and_span():
    epoch = datetime.datetime(2026, 11, 20, 15, tzinfo=UTC)
    name = s2s.orbit_filename(s2s.WUM, epoch)
    assert name == 'WUM0MGXNRT_20263241500_02D_05M_ORB.SP3'
    assert s2s.orbit_epoch(name) == epoch
    assert s2s.orbit_epoch('igs12345.sp3') is None
    assert s2s.hours_left(name, epoch + datetime.timedelta(hours=40, minutes=30)) == 7.5
    assert s2s.hours_left(None, NOW) < 0


def test_newest_cached_takes_the_newest_file_that_covers_now(orbits):
    cached(orbits, s2s.WUM, NOW - datetime.timedelta(hours=60))
    cached(orbits, s2s.WUM, NOW + datetime.timedelta(hours=1))
    cached(orbits, s2s.WUM, NOW - datetime.timedelta(hours=2, minutes=30), content=b'')
    cached(orbits, s2s.GFZ, NOW - datetime.timedelta(hours=1, minutes=30))
    assert s2s.newest_cached(s2s.WUM, NOW) is None
    cached(orbits, s2s.WUM, NOW - datetime.timedelta(hours=30))
    newest = cached(orbits, s2s.WUM, NOW - datetime.timedelta(hours=5, minutes=30))
    assert s2s.newest_cached(s2s.WUM, NOW) == newest


def test_newest_cached_looks_in_last_year_just_after_new_year(orbits):
    now = datetime.datetime(2027, 1, 1, 6, tzinfo=UTC)
    path = cached(orbits, s2s.WUM, datetime.datetime(2026, 12, 31, 3, tzinfo=UTC))
    assert s2s.newest_cached(s2s.WUM, now) == path


def downloads(monkeypatch, published):
    """Replace gnssrefl's wum2 and ultra downloads; they find only the published file names."""
    asked = []

    def download(product, shift):
        def fake(year, month, day, hour):
            epoch = datetime.datetime(year, month, day, hour, tzinfo=UTC) - shift
            name = s2s.orbit_filename(product, epoch)
            asked.append(name)
            if name in published:
                path = s2s.cache_path(name, epoch.year)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('orbit')
        return fake

    # wum2 is asked by the hour its file's first day ends, ultra by the epoch in the name
    monkeypatch.setattr(s2s.g, 'get_wuhan_orbits', download(s2s.WUM, datetime.timedelta(hours=24)))
    monkeypatch.setattr(s2s.g, 'new_ultra_gfz_orbits', download(s2s.GFZ, datetime.timedelta(0)))
    return asked


def name_at(product, hours_ago):
    epoch = (NOW - datetime.timedelta(hours=hours_ago)).replace(minute=0)
    return s2s.orbit_filename(product, epoch)


def test_the_newest_published_wuhan_file_is_fetched(orbits, monkeypatch):
    asked = downloads(monkeypatch, {name_at(s2s.WUM, 27), name_at(s2s.WUM, 28)})
    assert s2s.fetch_wum(NOW).name == name_at(s2s.WUM, 27)
    assert asked == [name_at(s2s.WUM, 25), name_at(s2s.WUM, 26), name_at(s2s.WUM, 27)]


def test_no_wuhan_file_older_than_the_cached_one_is_asked_for(orbits, monkeypatch):
    path = cached(orbits, s2s.WUM, (NOW - datetime.timedelta(hours=26)).replace(minute=0))
    asked = downloads(monkeypatch, set())
    assert s2s.fetch_wum(NOW) == path
    assert asked == [name_at(s2s.WUM, 25)]


def test_the_search_for_a_wuhan_file_stops_at_the_fallback_threshold(orbits, monkeypatch):
    asked = downloads(monkeypatch, set())
    assert s2s.fetch_wum(NOW) is None
    assert asked[-1] == name_at(s2s.WUM, 44)


def test_the_newest_published_gfz_file_is_fetched(orbits, monkeypatch):
    names = [s2s.orbit_filename(s2s.GFZ, datetime.datetime(2026, 11, 20, hour, tzinfo=UTC)) for hour in (12, 9, 6)]
    asked = downloads(monkeypatch, {names[2]})
    assert s2s.fetch_gfz(NOW + datetime.timedelta(hours=2)).name == names[2]
    assert asked == names


HOUR = NOW.replace(minute=0)


def left(product, hours):
    """Name of a file of a product with this many hours of its span left at HOUR, or None."""
    return None if hours is None else s2s.orbit_filename(product, HOUR - datetime.timedelta(hours=48 - hours))


@pytest.mark.parametrize('wum, gfz, chosen', [
    (21, 20, 'wum'),
    (3, 20, 'wum'),
    (2, 20, 'gfz'),
    (2, 1, 'wum'),
    (2, None, 'wum'),
    (None, 20, 'gfz'),
    (0, 0, None),
    (None, None, None),
])
def test_gfz_replaces_wuhan_only_under_three_hours(wum, gfz, chosen):
    files = {'wum': left(s2s.WUM, wum), 'gfz': left(s2s.GFZ, gfz), None: None}
    assert s2s.choose_orbit(files['wum'], files['gfz'], HOUR) == files[chosen]


def test_gfz_is_not_asked_for_while_wuhan_is_fresh(orbits, monkeypatch):
    fresh = s2s.cache_path(left(s2s.WUM, 21), NOW.year)
    monkeypatch.setattr(s2s, 'fetch_wum', lambda now: fresh)
    monkeypatch.setattr(s2s, 'fetch_gfz', lambda now: pytest.fail('GFZ was asked for'))
    assert s2s.select_realtime_orbit(NOW) == fresh


def test_the_cache_is_used_when_every_download_fails(orbits, monkeypatch):
    cached(orbits, s2s.WUM, NOW - datetime.timedelta(hours=46, minutes=30))
    gfz = cached(orbits, s2s.GFZ, NOW - datetime.timedelta(hours=30, minutes=30))

    def down(now):
        raise TimeoutError
    monkeypatch.setattr(s2s, 'fetch_wum', down)
    monkeypatch.setattr(s2s, 'fetch_gfz', down)
    assert s2s.select_realtime_orbit(NOW) == gfz


def test_checks_quicken_as_the_orbit_runs_out():
    assert [s2s.check_interval(hours) for hours in (20, 6.5, 5, -1)] == [43200, 2700, 900, 900]


def write_sp3(path, start, epochs=40, step_min=5):
    """An SP3 file with GPS 1 and BeiDou 20 on circular orbits and Galileo 5 missing a position."""
    lines = []
    for i in range(epochs):
        when = start + datetime.timedelta(minutes=step_min * i)
        lines.append(f"*  {when.year} {when.month:2d} {when.day:2d} {when.hour:2d} {when.minute:2d}  0.00000000")
        angle = 2 * np.pi * i * step_min / 720.0
        x, y = 26560 * np.cos(angle), 26560 * np.sin(angle)
        lines.append(f"PG01 {x:13.6f} {y:13.6f} {0.0:13.6f} 999999.999999")
        lines.append(f"PC20 {y:13.6f} {0.0:13.6f} {x:13.6f} 999999.999999")
        lines.append(f"PE05 {'nan' if i == 3 else x:>13} {y:13.6f} {0.0:13.6f} 999999.999999")
    path.write_text('\n'.join(lines) + '\n')
    return path


def test_an_orbit_stays_continuous_across_a_gps_week_rollover(tmp_path):
    # 2026-11-22 is a Sunday, so the file straddles the start of a GPS week
    start = datetime.datetime(2026, 11, 21, 23, 0, tzinfo=UTC)
    orbit = s2s.Orbit(write_sp3(tmp_path / 'a.sp3', start))
    t0 = gps_seconds(start)
    assert (orbit.t_first, orbit.t_last) == (t0, t0 + 39 * 300)
    assert sorted(orbit.splines) == [1, 320]
    after_rollover = t0 + 3600 + 150
    assert orbit.covers(after_rollover)
    angle = 2 * np.pi * (3600 + 150) / 43200.0
    x, y, z = (float(spline(after_rollover)) for spline in orbit.splines[1])
    assert (x, y, z) == pytest.approx((26560e3 * np.cos(angle), 26560e3 * np.sin(angle), 0.0), abs=1.0)
    assert not orbit.covers(t0 - 1) and not orbit.covers(orbit.t_last + 1)


def test_geometry_gives_elevation_azimuth_and_elevation_rate(tmp_path):
    start = datetime.datetime(2026, 11, 21, 23, 0, tzinfo=UTC)
    orbit = s2s.Orbit(write_sp3(tmp_path / 'a.sp3', start))
    lat, lon = 0.0, 10.0
    recv = np.array(g.llh2xyz(lat, lon, 0.0))
    up, east, north = (np.asarray(v) for v in g.up(np.radians(lat), np.radians(lon)))
    t = orbit.t_first + 1000.0
    ele, azi, edot = orbit.geometry(1, t, recv, up, east, north)
    later = orbit.geometry(1, t + 0.5, recv, up, east, north)
    # the satellite is in the equatorial plane, just west of a receiver on the equator
    assert (ele, azi) == pytest.approx((87.81, 270.0), abs=0.01)
    assert edot == pytest.approx(2 * (later[0] - ele))
    assert orbit.geometry(99, t, recv, up, east, north) is None


def test_the_keeper_loads_a_new_file_once_and_reports_when_to_look_again(orbits, monkeypatch):
    path = write_sp3(cached(orbits, s2s.WUM, NOW - datetime.timedelta(hours=28)), NOW)
    monkeypatch.setattr(s2s, 'select_realtime_orbit', lambda now: path)
    keeper = s2s.OrbitKeeper()
    assert keeper.orbit is None
    assert keeper.refresh(NOW) == s2s.REFRESH_SEC
    first = keeper.orbit
    assert first.path == path
    keeper.refresh(NOW)
    assert keeper.orbit is first
    # on the fallback product it looks again soon
    fallback = write_sp3(cached(orbits, s2s.GFZ, NOW - datetime.timedelta(hours=3, minutes=30)), NOW)
    monkeypatch.setattr(s2s, 'select_realtime_orbit', lambda now: fallback)
    assert keeper.refresh(NOW) == s2s.RETRY_SEC


def test_the_keeper_starts_from_the_cache_before_asking_the_archives(orbits, monkeypatch):
    path = write_sp3(cached(orbits, s2s.GFZ, NOW - datetime.timedelta(hours=3, minutes=30)), NOW)
    keeper = s2s.OrbitKeeper()
    seen = []

    def slow_archives(now):
        seen.append(keeper.orbit.path)
        return None
    monkeypatch.setattr(s2s, 'select_realtime_orbit', slow_archives)
    keeper.refresh(NOW)
    assert seen == [path]


def test_the_keeper_keeps_its_orbit_and_retries_when_a_refresh_fails(orbits, monkeypatch):
    keeper = s2s.OrbitKeeper()
    keeper.orbit = 'loaded'
    monkeypatch.setattr(s2s, 'select_realtime_orbit', lambda now: None)
    assert keeper.refresh(NOW) == s2s.RETRY_SEC

    def broken(now):
        raise RuntimeError
    monkeypatch.setattr(s2s, 'select_realtime_orbit', broken)
    assert keeper.refresh(NOW) == s2s.RETRY_SEC
    assert keeper.orbit == 'loaded'


# --- RTCM messages ------------------------------------------------------------

LEAP = 18


def exactly(seconds):
    return pytest.approx(seconds, rel=0, abs=1e-6)


def test_gps_galileo_and_beidou_epochs_are_seconds_of_the_week():
    now = gps_seconds(NOW) + LEAP
    sow = now % 604800 - 1.0
    for con, behind_gps in (('G', 0), ('E', 0), ('C', 14)):
        assert s2s.gps_time_of_epoch(con, (sow - behind_gps) * 1000, now, LEAP) == exactly(now - 1.0)


def test_an_epoch_just_after_a_week_rollover_is_not_placed_a_week_back():
    rollover = gps_seconds(datetime.datetime(2026, 11, 22, tzinfo=UTC))
    assert rollover % 604800 == 0
    # the computer clock is two seconds behind the receiver, still in the old week
    assert s2s.gps_time_of_epoch('G', 1000, rollover - 1.0, LEAP) == exactly(rollover + 1.0)
    # BeiDou's week starts 14 s later, so its last seconds of week are GPS's first
    assert s2s.gps_time_of_epoch('C', (604800 - 13) * 1000, rollover, LEAP) == exactly(rollover + 1.0)


def test_glonass_time_of_day_is_utc_plus_three_hours():
    utc = datetime.datetime(2026, 11, 21, 23, 59, 50, tzinfo=UTC)
    now = gps_seconds(utc) + LEAP
    glonass_tod = (23 + 3 - 24) * 3600 + 59 * 60 + 50
    assert s2s.gps_time_of_epoch('R', glonass_tod * 1000, now + 0.7, LEAP) == exactly(now)
    # the same message arriving after UTC midnight still belongs to the day before
    assert s2s.gps_time_of_epoch('R', glonass_tod * 1000, now + 30, LEAP) == exactly(now)


def test_the_best_code_present_is_chosen():
    gps_l2 = s2s.signal_priorities()['G']['2']
    assert s2s.choose_code('2', gps_l2, {'1C': 40, '2W': 30, '2L': 35}) == '2L'
    # legacy P(Y) L2 is not a signal rinex2snr keeps
    assert s2s.choose_code('2', gps_l2, {'1C': 40, '2W': 30}) is None
    assert s2s.choose_code('5', [], {'1C': 40, '5X': 30, '5Q': 31}) == '5Q'
    assert s2s.choose_code('5', [], {'1C': 40}) is None
    # every band in rinex2snr's list has a column in the SNR file
    for con, bands in s2s.signal_priorities().items():
        for band in bands:
            assert s2s.signal_label_to_freq(con, 'L' + band)


def test_an_msm_message_is_reduced_to_snr_by_satellite_and_code():
    msm7 = SimpleNamespace(ismsm=True, identity='1077', DF003=0, DF004=432000000, NSat=3, NCell=5,
                           PRN_01='005', PRN_02='017', PRN_03='N/A',
                           CELLPRN_01='005', CELLSIG_01='1C', DF408_01=44.5,
                           CELLPRN_02='005', CELLSIG_02='2W', DF408_02=0,
                           CELLPRN_03='017', CELLSIG_03='2L', DF408_03=38.25,
                           CELLPRN_04='N/A', CELLSIG_04='1C', DF408_04=40.0,
                           CELLPRN_05='017', CELLSIG_05='N/A', DF408_05=40.0)
    assert s2s.parse_msm_message(msm7) == ('G', 432000000.0, {5: {'1C': 44.5}, 17: {'2L': 38.25}})
    msm4 = SimpleNamespace(ismsm=True, identity='1124', DF003=0, DF427=1000, NSat=1, NCell=1, PRN_01='020',
                           CELLPRN_01='020', CELLSIG_01='2I', DF403_01=41)
    assert s2s.parse_msm_message(msm4) == ('C', 1000.0, {20: {'2I': 41.0}})
    assert s2s.parse_msm_message(SimpleNamespace(ismsm=False, identity='1006')) is None
    assert s2s.parse_msm_message(SimpleNamespace(ismsm=True, identity='1117')) is None
    assert s2s.parse_msm_message('Error parsing data stream') is None


# --- streams ------------------------------------------------------------------

class FakeOrbit:
    """Every satellite but 99 sits at a fixed place in the sky; 30 is above the SNR66 window."""

    def __init__(self, covers=True):
        self.inside = covers

    def covers(self, t):
        return self.inside

    def geometry(self, sat, t, recv, up, east, north):
        if sat == 99:
            return None
        return (45.0 if sat == 30 else 12.5), 200.25, 0.004


def new_stream():
    return s2s.Stream('abcd', 'caster.example', 'ABCD00XXX0', -45.0, 170.0, 10.0, SimpleNamespace(orbit=FakeOrbit()), LEAP)


@pytest.fixture
def stream(tmp_path, monkeypatch):
    monkeypatch.setenv('REFL_CODE', str(tmp_path))
    # messages in these tests are already (constellation, epoch ms, snr) tuples
    monkeypatch.setattr(s2s, 'parse_msm_message', lambda parsed: parsed)
    # a finished day is gzipped at once instead of in the background
    monkeypatch.setattr(s2s.threading, 'Thread', lambda target, args, daemon: SimpleNamespace(start=lambda: target(*args)))
    return new_stream()


def gps_message(when, snr):
    t = gps_seconds(when) + LEAP
    return ('G', (t % 604800) * 1000, snr), t


def test_rows_have_the_format_of_an_snr_file(stream, tmp_path):
    message, now = gps_message(datetime.datetime(2026, 11, 21, 1, 0, 0, tzinfo=UTC),
                               {5: {'1C': 44.5, '2L': 38.25, '2W': 20.0, '5Q': 50.0}, 30: {'1C': 50.0}, 99: {'1C': 50.0}})
    assert stream.handle(message, now) == 1
    path = tmp_path / '2026' / 'snr' / 'abcd' / 'abcd3250.26.snr66.rt'
    assert path.read_text() == ('  5   12.5000  200.2500    3618.0  0.004000'
                                '   0.00  44.50  38.25  50.00   0.00   0.00\n')
    # BeiDou satellites are numbered from 300, and a restarted stream adds to the day's file
    message, now = gps_message(datetime.datetime(2026, 11, 21, 1, 0, 15, tzinfo=UTC), {20: {'2I': 41.0}})
    assert new_stream().handle(('C', message[1], message[2]), now) == 1
    assert [row.split()[0] for row in path.read_text().splitlines()] == ['5', '320']


def test_a_satellite_keeps_its_first_code_for_the_day(stream):
    start = datetime.datetime(2026, 11, 21, 1, 0, 0, tzinfo=UTC)
    message, now = gps_message(start, {5: {'1X': 30.0}})
    stream.handle(message, now)
    message, now = gps_message(start + datetime.timedelta(seconds=1), {5: {'1X': 31.0, '1C': 45.0}})
    stream.handle(message, now)
    message, now = gps_message(start + datetime.timedelta(seconds=2), {5: {'1C': 45.0}})
    assert stream.handle(message, now) == 0
    rows = np.loadtxt(stream.file.name)
    assert list(rows[:, 6]) == [30.0, 31.0]


def test_a_new_gps_day_starts_a_new_file_and_gzips_the_last(stream, tmp_path):
    midnight = datetime.datetime(2026, 11, 22, tzinfo=UTC) - datetime.timedelta(seconds=LEAP)
    for offset in (-1, 0, 1):
        message, now = gps_message(midnight + datetime.timedelta(seconds=offset), {5: {'1C': 40.0 + offset}})
        assert stream.handle(message, now) == 1
    # a late message from the day before is not written into the new day's file
    message, now = gps_message(midnight - datetime.timedelta(seconds=1), {7: {'1C': 40.0}})
    assert stream.handle(message, now + 2) == 0

    folder = tmp_path / '2026' / 'snr' / 'abcd'
    today = np.loadtxt(folder / 'abcd3260.26.snr66.rt')
    assert list(today[:, 3]) == [0.0, 1.0]
    assert not (folder / 'abcd3250.26.snr66.rt').exists()
    with gzip.open(folder / 'abcd3250.26.snr66.rt.gz', 'rt') as f:
        assert float(f.read().split()[3]) == 86399.0


def test_nothing_is_written_without_an_orbit_that_covers_the_epoch(stream, tmp_path):
    message, now = gps_message(datetime.datetime(2026, 11, 21, 1, tzinfo=UTC), {5: {'1C': 44.5}})
    stream.keeper.orbit = None
    assert stream.handle(message, now) == 0
    stream.keeper.orbit = FakeOrbit(covers=False)
    assert stream.handle(message, now) == 0
    assert not (tmp_path / '2026').exists()
    stream.keeper.orbit = FakeOrbit()
    assert stream.handle(message, now) == 1


def test_decimation_keeps_whole_multiples_of_the_interval(stream):
    stream.dec = 15
    start = datetime.datetime(2026, 11, 21, 1, 0, 0, tzinfo=UTC) - datetime.timedelta(seconds=LEAP)
    written = []
    for second in range(31):
        message, now = gps_message(start + datetime.timedelta(seconds=second), {5: {'1C': 44.5}})
        written.append(stream.handle(message, now))
    assert [second for second, n in enumerate(written) if n] == [0, 15, 30]


def connections(stream, monkeypatch, *delivered):
    """Run the stream over connections that each deliver the given items and no more. Returns how many were dropped."""
    stop = s2s.threading.Event()
    dropped = []
    waits = []

    class Client:
        status = {}

        def __init__(self, **kwargs):
            self.items = delivered[len(dropped)]

        def run(self, output, **kwargs):
            for item in self.items:
                output.put(item)

        def drop(self):
            dropped.append(self)
            if len(dropped) == len(delivered):
                stop.set()

    class Queue(queue.Queue):
        def get(self, timeout):
            waits.append(timeout)
            if len(waits) > 1000:  # a connection that is never dropped ends the test
                stop.set()
            return super().get(block=False)

    monkeypatch.setattr(s2s, 'NTRIPClient', Client)
    monkeypatch.setattr(s2s, 'queue', SimpleNamespace(Queue=Queue, Empty=queue.Empty))
    monkeypatch.setattr(s2s, 'SILENCE_SEC', 0.0)
    monkeypatch.setattr(s2s, 'RECONNECT_MIN_SEC', 0.0)
    stream.run(stop)
    assert len(waits) <= 1000
    return len(dropped)


def test_a_connection_that_delivers_no_message_is_dropped_and_another_is_made(stream, monkeypatch, tmp_path):
    message = gps_message(datetime.datetime(2026, 11, 21, 1, 0, 0, tzinfo=UTC), {5: {'1C': 44.5}})[0]
    assert connections(stream, monkeypatch, [], [(b'rtcm', message)]) == 2
    assert stream.file.closed


def test_a_connection_whose_read_times_out_or_is_closed_is_dropped(stream, monkeypatch):
    monkeypatch.setattr(stream, 'handle', lambda parsed: pytest.fail('an empty message was used'))
    monkeypatch.setattr(s2s.time, 'monotonic', lambda: 0.0)  # the silence limit is never reached
    assert connections(stream, monkeypatch, [(b'', None)], [(b'', None)]) == 2


def test_dropping_a_client_shuts_its_socket_down(monkeypatch):
    shut = []
    sock = SimpleNamespace(shutdown=shut.append)
    monkeypatch.setattr(s2s.GNSSNTRIPClient, '_open_connection', lambda self, settings: sock)
    client = s2s.NTRIPClient()
    assert client._open_connection({}) is sock
    client.drop()
    assert shut == [s2s.socket.SHUT_RDWR]


def test_the_streams_file_gives_each_station_its_caster(tmp_path):
    path = tmp_path / 'stream2snr.json'
    path.write_text(json.dumps({
        'casters': {'caster.example': {'port': 2101, 'tls': False, 'user': 'me', 'password': 'secret'}},
        'stations': {'abcd': {'caster': 'caster.example', 'mountpoint': 'ABCD00XXX0'},
                     'efgh': {'caster': 'caster.example', 'mountpoint': 'EFGH00XXX0', 'lat': 1, 'lon': 2, 'ht': 3}},
    }))
    both = s2s.load_streams(path)
    assert [config['station'] for config in both] == ['abcd', 'efgh']
    assert both[0] == {'station': 'abcd', 'caster': 'caster.example', 'mountpoint': 'ABCD00XXX0',
                       'port': 2101, 'tls': False, 'user': 'me', 'password': 'secret', 'snr': 66, 'dec': 1}
    assert s2s.load_streams(path, ['efgh'])[0]['ht'] == 3
    with pytest.raises(KeyError):
        s2s.load_streams(path, ['zzzz'])


def test_snr_and_dec_come_from_the_station_then_the_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv('REFL_CODE', str(tmp_path))
    path = tmp_path / 'stream2snr.json'
    config = {'defaults': {'dec': 15},
              'casters': {'caster.example': {}},
              'stations': {'abcd': {'caster': 'caster.example', 'mountpoint': 'A', 'lat': 1, 'lon': 2, 'ht': 3},
                           'efgh': {'caster': 'caster.example', 'mountpoint': 'E', 'lat': 1, 'lon': 2, 'ht': 3,
                                    'dec': 5, 'snr': 88}}}
    path.write_text(json.dumps(config))
    abcd, efgh = s2s.load_streams(path)
    assert (abcd['snr'], abcd['dec']) == (66, 15)
    assert (efgh['snr'], efgh['dec']) == (88, 5)
    assert s2s.Stream(keeper=None, leap=LEAP, **efgh).emax == 90

    config['stations']['abcd']['snr'] = 77
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError):
        s2s.load_streams(path)


# --- reading .rt files --------------------------------------------------------

def snr_rows(start, minutes=70, sat=1):
    """Rows of one satellite rising from 4 to 26 degrees, starting at start seconds of the day."""
    seconds = start + np.arange(0, minutes * 60, 15.0)
    elevation = np.linspace(4, 26, len(seconds))
    snr = 45 + 5 * np.sin(4 * np.pi * 3.0 / 0.19 * np.sin(np.radians(elevation)))
    rows = np.zeros((len(seconds), 11))
    rows[:, 0], rows[:, 1], rows[:, 2], rows[:, 3], rows[:, 4], rows[:, 6] = sat, elevation, 100.0, seconds, 0.005, snr
    return rows


def write_snr(refl_code, doy, rows, suffix=''):
    path = refl_code / '2026' / 'snr' / 'abcd' / f'abcd{doy:03d}0.26.snr66{suffix}'
    path.parent.mkdir(parents=True, exist_ok=True)
    text = ''.join(s2s.SNR_ROW_FMT % tuple(row) for row in rows)
    if suffix.endswith('.gz'):
        with gzip.open(path, 'wt') as f:
            f.write(text)
    else:
        path.write_text(text)
    return path


@pytest.fixture
def refl_code(tmp_path, monkeypatch):
    monkeypatch.setenv('REFL_CODE', str(tmp_path))
    return tmp_path


def find(doy=100, **kwargs):
    return FileManagement('abcd', 'snr_file', 2026, doy, snr_type=66).find_snr_file(**kwargs)


def test_the_snr_file_is_preferred_and_the_rt_file_is_the_fallback(refl_code):
    assert find(snr_source='rt')[0].name == 'abcd1000.26.snr66.rt'
    finished = write_snr(refl_code, 100, snr_rows(3600), '.rt.gz')
    assert find() == find(snr_source='rt') == (finished, True)
    realtime = write_snr(refl_code, 100, snr_rows(3600), '.rt')
    assert find() == find(snr_source='rt') == (realtime, True)
    assert find(snr_source='final')[1] is False
    final = write_snr(refl_code, 100, snr_rows(3600))
    assert find() == find(snr_source='final') == (final, True)
    assert find(snr_source='rt') == (realtime, True)
    with pytest.raises(ValueError):
        find(snr_source='realtime')


def test_rt_files_are_never_compressed_or_removed(refl_code):
    # at the end of a day stream2snr briefly has both the .rt file and its gzipped copy
    realtime = write_snr(refl_code, 100, snr_rows(3600), '.rt')
    finished = write_snr(refl_code, 100, snr_rows(3600), '.rt.gz')
    for gzip_option in (None, True, False):
        assert find(gzip=gzip_option) == (realtime, True)
    assert realtime.exists() and finished.exists()


def test_rt_filenames_are_parsed():
    for name in ('abcd1000.26.snr66', 'abcd1000.26.snr66.gz', 'abcd1000.26.snr66.rt', 'abcd1000.26.snr66.rt.gz'):
        assert _parse_snr_filename('/x/' + name) == ('abcd', 2026, 100, 66)


def test_a_row_that_is_still_being_written_is_left_out(refl_code):
    rows = snr_rows(3600)
    path = write_snr(refl_code, 100, rows, '.rt')
    with open(path, 'a') as f:
        f.write('  1   26.1000  100.0')
    ok, data, nrows, ncols = read_snr(str(path))
    assert (ok, nrows, ncols) == (1, len(rows), 11)
    assert len(load_snr_time_filtered(path, sec_min=3600)) == len(rows) - 1


def test_arcs_from_an_rt_file_say_so(refl_code):
    realtime = write_snr(refl_code, 100, snr_rows(3600), '.rt.gz')
    arcs = extract_arcs_from_station('abcd', 2026, 100, freq=1, buffer_hours=0)
    assert [meta['snr_source'] for meta, _ in arcs] == ['rt']
    arcs = extract_arcs_from_file(str(realtime), freq=1, buffer_hours=0)
    assert [meta['snr_source'] for meta, _ in arcs] == ['rt']
    with pytest.raises(FileNotFoundError):
        extract_arcs_from_station('abcd', 2026, 100, freq=1, buffer_hours=0, snr_source='final')

    write_snr(refl_code, 100, snr_rows(3600))
    arcs = extract_arcs_from_station('abcd', 2026, 100, freq=1, buffer_hours=0, gzip=False)
    assert [meta['snr_source'] for meta, _ in arcs] == ['final']
    arcs = extract_arcs_from_station('abcd', 2026, 100, freq=1, buffer_hours=0, snr_source='rt')
    assert [meta['snr_source'] for meta, _ in arcs] == ['rt']
    # as it is when the station's json file (gnssir_input -snr_source) asks for it
    arcs = extract_arcs_from_station('abcd', 2026, 100, freq=1, buffer_hours=0, station_config={'snr_source': 'rt'})
    assert [meta['snr_source'] for meta, _ in arcs] == ['rt']


def test_stream_lock_blocks_duplicate_station_and_allows_other(refl_code, caplog):
    first = new_stream()
    second = new_stream()
    other = s2s.Stream('efgh', 'caster.example', 'EFGH00XXX0', -45.0, 170.0, 10.0,
                       SimpleNamespace(orbit=FakeOrbit()), LEAP)

    first.acquire_lock()
    try:
        with pytest.raises(s2s.ProcessLockError) as exc:
            second.acquire_lock()
        assert str(os.getpid()) in str(exc.value)

        # run() exits immediately with refusal log when station is already locked
        with caplog.at_level('ERROR', logger='gnssrefl.stream2snr'):
            second.run(threading.Event())
        assert any('abcd: stream2snr is already running' in rec.message and 'this station is stopped' in rec.message
                   for rec in caplog.records)

        # A different station is not blocked
        other.acquire_lock()
        other.release_lock()
    finally:
        first.release_lock()

    # After release, the station lock can be acquired again
    second.acquire_lock()
    second.release_lock()


def test_stream_retries_on_404_and_stops_on_401(refl_code, monkeypatch, caplog):
    stop = threading.Event()
    outcomes = [404, 200, 401]
    attempts = []

    class FakeClient:
        def __init__(self, timeout=60, retries=2):
            self.status = {}

        def run(self, *, output, stopevent, **kwargs):
            code = outcomes.pop(0)
            attempts.append(code)
            self.status = {'code': code}
            if code == 200:
                output.put((b'raw', ('G', 0, {})))
            stopevent.set()

        def drop(self):
            pass

    monkeypatch.setattr(s2s, 'NTRIPClient', FakeClient)
    monkeypatch.setattr(s2s, 'RECONNECT_MIN_SEC', 0.01)
    monkeypatch.setattr(s2s, 'RECONNECT_MAX_SEC', 0.02)
    monkeypatch.setattr(s2s, 'parse_msm_message', lambda parsed: None)

    st = new_stream()
    with caplog.at_level('WARNING', logger='gnssrefl.stream2snr'):
        st.run(stop)

    # 404 retried -> 200 connected & delivered data -> 401 stopped permanently
    assert attempts == [404, 200, 401]
    assert any('answered 404' in rec.message and 'reconnecting' in rec.message for rec in caplog.records)
    assert any('answered 401' in rec.message and 'this station is stopped' in rec.message for rec in caplog.records)
