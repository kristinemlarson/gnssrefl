"""Real-time SNR files from NTRIP streams.

A Stream reads RTCM 3 MSM messages for one station from an NTRIP caster and
appends a row per satellite and epoch to that day's SNR file, which carries
the extra suffix .rt while it is being written:

    $REFL_CODE/yyyy/snr/ssss/ssssddd0.yy.snr66.rt

The rows have the format rinex2snr writes. When the GPS day ends the file is
gzipped to .rt.gz and the next day's file is started.
"""

import contextlib
import datetime
import gzip
import io
import json
import logging
import os
import queue
import shutil
import socket
import threading
import time
from pathlib import Path

import numpy as np
from pygnssutils import GNSSNTRIPClient
from pyrtcm import parse_msm
from scipy.interpolate import CubicSpline

import gnssrefl.gps as g
import gnssrefl.rinpy as rinpy
from gnssrefl.gnss_frequencies import get_snr_column, signal_label_to_freq
from gnssrefl.snrfile_functions import (compute_continuous_seconds, constants, elev_limits,
                                        propagate_and_azel_sp3)
from gnssrefl.utils import ProcessLock, ProcessLockError

log = logging.getLogger(__name__)

UTC = datetime.timezone.utc
GPS_EPOCH = datetime.datetime(1980, 1, 6, tzinfo=UTC)

# ---------------------------------------------------------------------------
# Real-time orbits
#
# The only orbits that cover the present are the predicted halves of the
# ultra-rapid products, each of which spans 48 hours from the epoch in its
# name. Wuhan's WUM0MGXNRT (the wum2 orbit option elsewhere in gnssrefl) is the
# default because it is the only one with GPS, GLONASS, Galileo and BeiDou.
# GFZ's GFZ0OPSULT (the ultra option), which has no BeiDou, is used only when
# no Wuhan file has FALLBACK_HOURS of its span left.
# ---------------------------------------------------------------------------

WUM = 'WUM0MGXNRT'
GFZ = 'GFZ0OPSULT'
SPAN_HOURS = 48
FETCH_TIMEOUT_SEC = 20
# the keeper looks for a newer file this often, and this often once under URGENT_HOURS
REFRESH_SEC = 12 * 3600
RETRY_SEC = 900
URGENT_HOURS = 6
# GFZ replaces a Wuhan file only when the Wuhan file has less than this left
FALLBACK_HOURS = 3


def orbit_filename(product, epoch):
    """Name of the real-time SP3 file of a product for a UTC epoch."""
    return f"{product}_{epoch:%Y%j%H}00_02D_05M_ORB.SP3"


def orbit_epoch(path):
    """UTC epoch in a real-time SP3 filename, or None if it has none."""
    for token in Path(path).name.split('_'):
        if len(token) == 11 and token.isdigit():
            return datetime.datetime.strptime(token, '%Y%j%H%M').replace(tzinfo=UTC)
    return None


def hours_left(path, now):
    """Hours of a file's 48 hour span that remain at now; negative with no file."""
    if path is None:
        return -1.0
    end = orbit_epoch(path) + datetime.timedelta(hours=SPAN_HOURS)
    return (end - now).total_seconds() / 3600.0


def newest_of(*paths):
    """The path with the latest epoch among those that are not None."""
    present = [p for p in paths if p is not None]
    return max(present, key=orbit_epoch) if present else None


def cache_path(name, year):
    """Where a real-time orbit file is kept under $ORBITS."""
    return Path(os.environ['ORBITS']) / f"{year:04d}" / 'sp3' / name


def newest_cached(product, now):
    """Newest file of a product in the $ORBITS cache whose span covers now."""
    best = None
    # a file is stored under the year of its epoch, which can be last year
    for year in (now.year, now.year - 1):
        for path in cache_path('x', year).parent.glob(f"{product}_*_02D_05M_ORB.SP3"):
            epoch = orbit_epoch(path)
            if epoch is None or path.stat().st_size == 0:
                continue
            if epoch <= now and hours_left(path, now) > 0:
                best = newest_of(best, path)
    return best


def quietly(download, *args):
    """Call one of gnssrefl's orbit downloads without its progress on stdout."""
    with contextlib.redirect_stdout(io.StringIO()):
        return download(*args)


def fetch_wum(now):
    """Newest in-span Wuhan file, by gnssrefl's wum2 orbit download.

    A file is published about an hour after the first 24 hours of its span,
    and wum2 is asked for it by the hour at which that first half ends.
    """
    have = newest_cached(WUM, now)
    asked = (now - datetime.timedelta(minutes=70)).replace(minute=0, second=0, microsecond=0)
    while True:
        epoch = asked - datetime.timedelta(hours=24)
        dest = cache_path(orbit_filename(WUM, epoch), epoch.year)
        if hours_left(dest, now) < FALLBACK_HOURS or (have and orbit_epoch(have) >= epoch):
            return have
        quietly(g.get_wuhan_orbits, asked.year, asked.month, asked.day, asked.hour)
        if dest.is_file():
            return dest
        asked -= datetime.timedelta(hours=1)


def fetch_gfz(now):
    """Newest in-span GFZ file, by gnssrefl's ultra orbit download.

    GFZ publishes every three hours, after the first 24 hours of the span.
    """
    have = newest_cached(GFZ, now)
    epoch = (now - datetime.timedelta(hours=24)).replace(minute=0, second=0, microsecond=0)
    epoch -= datetime.timedelta(hours=epoch.hour % 3)
    while True:
        dest = cache_path(orbit_filename(GFZ, epoch), epoch.year)
        if hours_left(dest, now) <= 0 or (have and orbit_epoch(have) >= epoch):
            return have
        quietly(g.new_ultra_gfz_orbits, epoch.year, epoch.month, epoch.day, epoch.hour)
        if dest.is_file():
            return dest
        epoch -= datetime.timedelta(hours=3)


def attempt(fetch, now):
    """Run one fetcher, returning None and logging the reason if it fails."""
    try:
        return fetch(now)
    except Exception as err:
        log.warning("%s failed: %s: %s", fetch.__name__, type(err).__name__, err)
        return None


def choose_orbit(wum, gfz, now):
    """The file to use at now of the newest Wuhan and GFZ files, or None.

    The Wuhan file is used while it has FALLBACK_HOURS left. Otherwise the
    choice is whichever of the two covers longer.
    """
    if hours_left(wum, now) >= FALLBACK_HOURS:
        return wum
    best = gfz if hours_left(gfz, now) > hours_left(wum, now) else wum
    return best if hours_left(best, now) > 0 else None


def cached_orbit(now):
    """The file to use at now among those already in the $ORBITS cache."""
    return choose_orbit(newest_cached(WUM, now), newest_cached(GFZ, now), now)


def select_realtime_orbit(now):
    """Path of the orbit file to use at now, after looking for newer ones."""
    wum = attempt(fetch_wum, now) or newest_cached(WUM, now)
    gfz = newest_cached(GFZ, now)
    if hours_left(wum, now) < FALLBACK_HOURS:
        gfz = attempt(fetch_gfz, now) or gfz
    return choose_orbit(wum, gfz, now)


def check_interval(left):
    """Seconds until the keeper should look for a newer file than one with left hours."""
    if left < URGENT_HOURS:
        return RETRY_SEC
    return min(REFRESH_SEC, (left - URGENT_HOURS) * 3600.0 + RETRY_SEC)


class Orbit:
    """One SP3 file as splines of satellite position against GPS time.

    Time is seconds since the GPS epoch, so it stays continuous across a GPS
    week rollover. Satellite numbers carry the gnssrefl constellation offset.
    """

    def __init__(self, path):
        sp3 = g.read_sp3file(str(path))
        if len(sp3) == 0:
            raise ValueError(f"no satellite positions in {path}")
        self.path = Path(path)
        t = compute_continuous_seconds(sp3[:, 1], sp3[:, 2], 0)
        self.t_first = float(t.min())
        self.t_last = float(t.max())
        self.splines = {}
        for sat in np.unique(sp3[:, 0]).astype(int):
            rows = sp3[:, 0] == sat
            if rows.sum() < 4 or not np.isfinite(sp3[rows, 3:6]).all():
                continue
            self.splines[int(sat)] = [CubicSpline(t[rows], sp3[rows, k]) for k in (3, 4, 5)]

    def covers(self, t):
        """True if GPS time t lies inside the file, where no extrapolation is needed."""
        return self.t_first <= t <= self.t_last

    def geometry(self, sat, t, recv, up, east, north):
        """Elevation, azimuth (degrees) and elevation rate of a satellite at GPS time t.

        The rate is twice the elevation change over half a second, as in SNR files
        written by rinex2snr. Returns None for a satellite the file does not have.
        """
        spline = self.splines.get(sat)
        if spline is None:
            return None
        elv, azm = propagate_and_azel_sp3(*spline, np.array([t, t + 0.5]), recv, up, east, north,
                                          constants.omegaEarth, constants.c)
        return float(elv[0]), float(azm[0]), float(2.0 * (elv[1] - elv[0]))


class OrbitKeeper:
    """A thread that keeps the newest real-time orbit loaded as its orbit attribute.

    Streams read the attribute at each epoch. It is None until a file has been
    loaded, and is replaced as a whole, so a reader never sees a half-built orbit.
    """

    def __init__(self):
        self.orbit = None
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.run, name='orbit-keeper', daemon=True)

    def use(self, path, now):
        """Load path unless it is already the loaded orbit."""
        if path is not None and (self.orbit is None or path != self.orbit.path):
            self.orbit = Orbit(path)
            log.info("using orbit %s with %.1f h left", path.name, hours_left(path, now))

    def refresh(self, now=None):
        """Load a newer file if there is one. Returns seconds until the next check."""
        now = now or datetime.datetime.now(UTC)
        try:
            if self.orbit is None:
                # start from the cache, since the archives can take minutes to answer
                self.use(cached_orbit(now), now)
            path = select_realtime_orbit(now)
            if path is None:
                log.warning("no real-time orbit covers %s", now)
                return RETRY_SEC
            self.use(path, now)
            left = hours_left(path, now)
            if left < URGENT_HOURS:
                log.warning("orbit %s has %.1f h left", path.name, left)
            # on the fallback product, keep looking for the default one
            return check_interval(left) if path.name.startswith(WUM) else RETRY_SEC
        except Exception:
            log.exception("orbit refresh failed")
            return RETRY_SEC

    def run(self):
        # gnssrefl's orbit downloads set no timeout, and an archive that never answers would hang this thread
        socket.setdefaulttimeout(FETCH_TIMEOUT_SEC)
        wait = 0.0
        while not self.stop_event.wait(wait):
            wait = self.refresh()

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()


# ---------------------------------------------------------------------------
# RTCM messages
# ---------------------------------------------------------------------------

# first three digits of an MSM message number -> RINEX constellation letter
MSM_CONSTELLATION = {'107': 'G', '108': 'R', '109': 'E', '112': 'C'}
# the row format of rinex2snr.write_snr_from_sp3
SNR_ROW_FMT = "%3.0f%10.4f%10.4f%10.1f%10.6f%7.2f%7.2f%7.2f%7.2f%7.2f%7.2f\n"


def signal_priorities():
    """Tracking codes that may fill each band of each constellation, best first.

    This is the list rinex2snr uses for RINEX 3 (gps.myfavoriteobs), keyed as
    {constellation: {band digit: [codes]}} with codes such as '1C'. An empty
    list means any code of that band.
    """
    return {con: {band[1]: [obs[1:] for obs in codes] for band, codes in bands.items()}
            for con, bands in rinpy.get_favourite_obs_dict().items()}


def choose_code(band, candidates, present):
    """The best of the candidate codes among those present, or None."""
    if not candidates:
        candidates = sorted(code for code in present if code[0] == band)
    return next((code for code in candidates if code in present), None)


def parse_msm_message(parsed):
    """Constellation letter, epoch field (ms) and {prn: {code: SNR}} of an MSM message.

    Returns None for any other message. The meaning of the epoch field depends
    on the constellation and is resolved by gps_time_of_epoch.
    """
    if not getattr(parsed, 'ismsm', False):
        return None
    con = MSM_CONSTELLATION.get(parsed.identity[:3])
    if con is None:
        return None
    meta, _, cells = parse_msm(parsed)
    snr = {}
    for cell in cells:
        # MSM6 and MSM7 carry SNR as DF408, MSM4 and MSM5 as DF403
        value = cell.get('DF408', cell.get('DF403'))
        # a satellite or signal the standard does not name arrives as 'N/A'
        if value and str(cell['CELLPRN']).isdigit() and cell['CELLSIG'] != 'N/A':
            snr.setdefault(int(cell['CELLPRN']), {})[str(cell['CELLSIG'])] = float(value)
    return con, float(meta['epoch']), snr


def gps_time_of_epoch(con, epoch_ms, now, leap):
    """GPS time, in seconds since the GPS epoch, of an MSM epoch field.

    GPS and Galileo send GPS seconds of week and BeiDou sends BeiDou seconds of
    week, 14 s behind. GLONASS sends its time of day, which is UTC plus three
    hours. Each fixes the time only within a week or a day, so the instant
    nearest to now (also GPS seconds) is returned.
    """
    if con == 'R':
        period, phase = 86400.0, epoch_ms / 1000.0 - 10800.0 + leap
    else:
        period, phase = 604800.0, epoch_ms / 1000.0 + (14.0 if con == 'C' else 0.0)
    return now + (phase - now + period / 2) % period - period / 2


# ---------------------------------------------------------------------------
# Streams
# ---------------------------------------------------------------------------

RECONNECT_MIN_SEC = 10.0
RECONNECT_MAX_SEC = 300.0
# a connection that delivers no message for this long is dropped and reconnected
SILENCE_SEC = 120.0
# caster replies that reconnecting cannot cure: bad credentials
REFUSED = {401: 'unauthorized, check the user and password',
           403: 'forbidden, check that the user may read this mountpoint'}


def snr_rt_path(station, day, snr_type):
    """The .rt SNR file of a station for a GPS day counted from the GPS epoch."""
    date = GPS_EPOCH + datetime.timedelta(days=day)
    name = f"{station}{date:%j}0.{date:%y}.snr{snr_type}.rt"
    return Path(os.environ['REFL_CODE']) / f"{date:%Y}" / 'snr' / station / name


def stream_lock_path(station):
    """Per-station lock file preventing duplicate stream2snr writers."""
    return Path(os.environ['REFL_CODE']) / 'Files' / station / '.stream2snr.lock'


def gzip_rt_file(path):
    """Replace a finished .rt file by its gzipped copy."""
    try:
        tmp = Path(str(path) + '.gz.tmp')
        with open(path, 'rb') as fin, gzip.open(tmp, 'wb', compresslevel=6) as fout:
            shutil.copyfileobj(fin, fout)
        os.replace(tmp, str(path) + '.gz')
        path.unlink()
    except OSError:
        log.exception("could not gzip %s", path)


class NTRIPClient(GNSSNTRIPClient):
    """pygnssutils' NTRIP client, keeping its socket so that a read which never returns can be ended."""

    sock = None

    def _open_connection(self, settings):
        self.sock = super()._open_connection(settings)
        return self.sock

    def drop(self):
        """Stop the client and shut its socket down, which ends a read blocked on it."""
        self.stop()
        if self.sock is not None:
            with contextlib.suppress(OSError):
                self.sock.shutdown(socket.SHUT_RDWR)


class Stream:
    """One station's NTRIP stream written to .rt SNR files."""

    def __init__(self, station, caster, mountpoint, lat, lon, ht, keeper, leap,
                 port=443, tls=True, user='anon', password='password', snr=66, dec=1):
        self.station = station
        self.caster, self.port, self.tls = caster, port, tls
        self.mountpoint, self.user, self.password = mountpoint, user, password
        self.keeper = keeper
        self.leap = leap
        self.snr = snr
        self.dec = dec
        self.emin, self.emax = elev_limits(snr)
        self.recv = np.array(g.llh2xyz(lat, lon, ht))
        self.up, self.east, self.north = (np.asarray(v) for v in g.up(np.radians(lat), np.radians(lon)))
        self.priorities = signal_priorities()
        self.day = None
        self.file = None
        self.codes = {}
        self.has_orbit = True
        self._lock = None

    def acquire_lock(self):
        """Acquire this station's exclusive stream lock, raising ProcessLockError if held."""
        if self._lock is None:
            self._lock = ProcessLock(stream_lock_path(self.station)).acquire()

    def release_lock(self):
        """Release this station's stream lock if held."""
        if self._lock is not None:
            self._lock.release()
            self._lock = None

    def start_day(self, day):
        """Close the open file, gzip it in the background and open the file of a new day."""
        if self.file is not None:
            self.file.close()
            threading.Thread(target=gzip_rt_file, args=(Path(self.file.name),), daemon=True).start()
        path = snr_rt_path(self.station, day, self.snr)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.file = open(path, 'a')
        self.day = day
        # a satellite keeps one tracking code per band for the whole day
        self.codes = {}
        log.info("%s: writing %s", self.station, path)

    def handle(self, parsed, now=None):
        """Append the rows of one RTCM message to the day's file. Returns the number written."""
        message = parse_msm_message(parsed)
        if message is None:
            return 0
        con, epoch_ms, snr = message
        if now is None:
            now = (datetime.datetime.now(UTC) - GPS_EPOCH).total_seconds() + self.leap
        t = gps_time_of_epoch(con, epoch_ms, now, self.leap)
        if self.dec > 1 and round(t) % self.dec != 0:
            return 0

        orbit = self.keeper.orbit
        has_orbit = orbit is not None and orbit.covers(t)
        if has_orbit != self.has_orbit:
            self.has_orbit = has_orbit
            log.warning("%s: %s", self.station,
                        "orbit available, writing again" if has_orbit else "no orbit covers now, not writing")
        if not has_orbit:
            return 0

        day = int(t // 86400)
        if self.day is None or day > self.day:
            self.start_day(day)
        elif day < self.day:
            return 0

        offset = g.findConstell(con)
        written = 0
        for prn, present in snr.items():
            sat = prn + offset
            geometry = orbit.geometry(sat, t, self.recv, self.up, self.east, self.north)
            if geometry is None or not self.emin <= geometry[0] <= self.emax:
                continue
            row = [sat, geometry[0], geometry[1], t - day * 86400.0, geometry[2], 0, 0, 0, 0, 0, 0]
            codes = self.codes.setdefault(sat, {})
            for band, candidates in self.priorities[con].items():
                if band not in codes:
                    code = choose_code(band, candidates, present)
                    if code is None:
                        continue
                    codes[band] = code
                column = get_snr_column(signal_label_to_freq(con, 'L' + band))
                row[column - 1] = present.get(codes[band], 0)
            if any(row[5:]):
                self.file.write(SNR_ROW_FMT % tuple(row))
                written += 1
        self.file.flush()
        return written

    def run(self, stop_event):
        """Read the stream until stop_event is set, reconnecting whenever it ends or falls silent.

        Returns early, leaving other streams running, if the station is already locked
        by another stream2snr process or if the caster refuses the request.
        """
        try:
            self.acquire_lock()
        except ProcessLockError as err:
            log.error("%s: stream2snr is %s; this station is stopped", self.station, err)
            return
        try:
            backoff = RECONNECT_MIN_SEC
            while not stop_event.is_set():
                # pygnssutils sets the event it is given when it gives up, so each
                # connection gets its own and stop_event stays ours
                ended = threading.Event()
                messages = queue.Queue()
                client = NTRIPClient(timeout=60, retries=2)
                log.info("%s: connecting to %s:%d/%s", self.station, self.caster, self.port, self.mountpoint)
                client.run(server=self.caster, port=self.port, https=int(self.tls),
                           mountpoint=self.mountpoint, ntripuser=self.user, ntrippassword=self.password,
                           version='2.0', datatype='RTCM', output=messages, stopevent=ended)
                heard = time.monotonic()
                while not (stop_event.is_set() or ended.is_set()):
                    try:
                        raw, parsed = messages.get(timeout=1.0)
                    except queue.Empty:
                        # a connection can keep delivering bytes that never make a message
                        if time.monotonic() - heard > SILENCE_SEC:
                            log.warning("%s: no message for %.0f s", self.station, SILENCE_SEC)
                            break
                        continue
                    if not raw:
                        # pygnssutils passes on an empty message, and carries on, when
                        # a read times out or the caster has closed the connection
                        break
                    heard = time.monotonic()
                    backoff = RECONNECT_MIN_SEC
                    try:
                        self.handle(parsed)
                    except Exception:
                        log.exception("%s: could not use a message", self.station)
                client.drop()
                code = client.status.get('code')
                if code in REFUSED:
                    log.error("%s: %s:%d/%s answered %d (%s); this station is stopped",
                              self.station, self.caster, self.port, self.mountpoint, code, REFUSED[code])
                    break
                if not stop_event.is_set():
                    if code == 404:
                        log.warning("%s: %s:%d/%s answered 404 (mountpoint not available), reconnecting in %.0f s",
                                    self.station, self.caster, self.port, self.mountpoint, backoff)
                    else:
                        log.warning("%s: stream ended, reconnecting in %.0f s", self.station, backoff)
                    stop_event.wait(backoff)
                    backoff = min(2 * backoff, RECONNECT_MAX_SEC)
        finally:
            if self.file is not None:
                self.file.close()
            self.release_lock()


def load_streams(path, stations=None):
    """Keyword arguments for a Stream per station in a stream2snr.json file.

    "casters" maps a caster hostname to its port, tls, user and password.
    "stations" maps a four character station name to its caster and mountpoint,
    and optionally lat, lon and ht. A station may also set snr (the SNR file
    type, default 66) and dec (keep only epochs that are multiples of this many
    seconds, default 1); an optional "defaults" section sets them for every
    station that does not. Only the named stations are returned when stations
    is given.
    """
    with open(path) as f:
        config = json.load(f)
    defaults = {'snr': 66, 'dec': 1, **config.get('defaults', {})}
    unknown = set(stations or ()) - set(config['stations'])
    if unknown:
        raise KeyError(f"{sorted(unknown)} not in {path}")
    streams = []
    for station, entry in config['stations'].items():
        if stations and station not in stations:
            continue
        stream = {'station': station, **defaults, **config['casters'][entry['caster']], **entry}
        if stream['snr'] not in (50, 66, 88, 99):
            raise ValueError(f"snr for {station} must be 50, 66, 88 or 99")
        streams.append(stream)
    return streams
