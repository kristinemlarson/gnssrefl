"""Real-time water level from SNR data by Kalman filtering.

This is an implementation of

    Strandberg, J., T. Hobiger and R. Haas (2019), Real-time sea-level
    monitoring using Kalman filtering of GNSS-R data, GPS Solutions, 23:61,
    doi:10.1007/s10291-019-0851-1

which is the real-time form of the inverse modelling of SNR data that
gnssrefl distributes as ``invsnr`` (Strandberg et al., 2016).  The detrended
SNR of every satellite in view is modelled as a damped sinusoid

    dSNR = A sin(4 pi h sin(e) / lambda + phi) exp(-4 Lambda k^2 sin(e)^2)

and an unscented Kalman filter estimates the reflector height h, the damping
Lambda and one amplitude A and phase phi for each constellation and frequency
as each epoch of SNR arrives.  The height is a quadratic B-spline in time whose
nodes are knot_space hours apart, from the invsnr input file (default 3 hours);
the filter keeps only the four coefficients that can still change, and exchanges
the oldest for a new one when a node is passed.

The command follows the file ``stream2snr`` is writing

    $REFL_CODE/yyyy/snr/ssss/ssssddd0.yy.snr66.rt

and writes daily plain text files under ``$REFL_CODE/Files/ssss/invsnr_rt/yyyy/``:

    ddd_nowcast.txt     real-time reflector height estimate
    ddd_2hr_lag.txt     smoothed estimate ``-lag`` hours behind nowcast (default 2 h)

    invsnr_rt ssss                                          follow live from today
    invsnr_rt ssss -bootstrap 3                             warm up 3 prior days, then follow live
    invsnr_rt ssss -start 2026-12-01 -bootstrap 3           backfill from Dec 1, then keep streaming
    invsnr_rt ssss -start 2025-12-28 -end 2026-01-05 -bootstrap 3   finite historical run
"""

import argparse
import bisect
import datetime
import math
import os
import sys
import time
from collections import deque
from pathlib import Path

import numpy as np
from numpy.polynomial import Polynomial
from tqdm import tqdm

import gnssrefl.auto_mask as am
import gnssrefl.gps as g
import gnssrefl.refraction as refr
from gnssrefl.auto_mask import (
    periodogram_height,
    read_config,
    refraction_parameters,
    snr_file,
)
from gnssrefl.extract_arcs import LiveArcs, MIN_ARC_POINTS, SNR_COLUMNS, edot_factor_sec
from gnssrefl.read_snr_files import SnrTailer, parse_snr_lines
from gnssrefl.tracks import AZ_TOL
from gnssrefl.utils import (
    FileManagement,
    ProcessLock,
    ProcessLockError,
    circular_distance_deg,
    circular_mean_deg,
)

# -- unscented Kalman filter parameters ----------------------------------------
#: Spread of the sigma points and the two other constants of the unscented transform.
UKF_ALPHA, UKF_KAPPA, UKF_BETA = 1e-3, 0.0, 2.0
#: Seconds between B-spline nodes when the invsnr input file has no knot_space.
NODE_SPACING_SEC = 3 * 3600.0
#: Process noise variances of the random walks, per second.
DAMPING_NOISE = 1e-10
#: Resolution (seconds) of the per-filter damping history for time-aligned lagged queries.
DAMPING_HISTORY_STEP_SEC = 60.0
AMPLITUDE_NOISE = 1e-4
PHASE_NOISE = 5e-11
#: The observation noise of a signal is its mean squared residual over this long.
NOISE_WINDOW_SEC = 3600.0
#: The polynomial removed from an arc is the mean of those of its track's last passes.
TREND_PASSES = 5

# -- filter tuning and gating --------------------------------------------------
#: A new node starts at the newest coefficient with this much more variance, m^2,
#: plus a term that scales with the last node step so large tidal ranges do not lag.
NODE_VARIANCE = 0.3 ** 2
NODE_STEP_SCALE = 0.5
#: Small process noise on the three active B-spline coefficients, m^2/s, preventing covariance
#: collapse below the spline's approximation error.
SPLINE_NOISE = (0.02 ** 2) / 3600.0
#: Minimum interval between epochs fed to the filter, seconds (thins 1 Hz streams to 10 s;
#: leaves 30 s streams untouched).
DECIMATE_SEC = 10.0
#: Order of the polynomial that stands for the direct signal, as in gnssrefl.
POLY_ORDER = 4
#: An arc gives a polynomial if it spans this many degrees of elevation.
MIN_SPAN_DEG = 5.0
#: An arc's periodogram peak over its mean must reach this for its height to be used.
PEAK_TO_NOISE = 3.5
#: The level of the direct signal on a pass is held to that of its trend as if the trend had been seen
#: for this long on the pass: for a track seen before, and for one that has not been.
LEVEL_SEC = (300.0, 90.0)
#: An observation further than this many standard deviations from what the filter expects is left out.
GATE_SIGMA = 5.0
#: The filter starts from the periodogram heights of this many arcs, no older than START_SEC.
START_ARCS = 3
START_SEC = 5400.0
#: First standard deviations: height in metres, damping, phase in radians, amplitude as a fraction.
START_HEIGHT_SIGMA = 0.5
START_DAMPING, START_DAMPING_SIGMA = 1e-3, 2e-3
START_PHASE_SIGMA = 0.5
START_AMPLITUDE_SIGMA = 0.5
#: After this many node spacings with no observation the filter is started again.
OUTAGE_NODES = 2
#: The filter has lost the water when the last LOCK_ARCS arcs put it this far from where it is, metres.
LOCK_ARCS = 6
LOCK_M = 1.0
LOCK_SEC = 3 * 3600.0
#: Observation noise before a signal has residuals of its own, (V/V)^2, and the least it can be.
NOISE_FLOOR = 1.0
#: Minimum seconds between restarts during unmasked Day 0-1 provisional mode.
PROVISIONAL_RESTART_COOLDOWN_SEC = 1800.0
#: Cold-start in-stream auto-mask milestones and rolling history replay lengths (seconds).
STAGE_1D_SEC = 86400.0
STAGE_2D_SEC = 2 * 86400.0
STAGE_7D_SEC = 7 * 86400.0 - 300.0
REPLAY_1D_SEC = 86400.0
REPLAY_2D_SEC = 2 * 86400.0
REPLAY_7D_SEC = 2 * 86400.0
#: Minimum total azimuth coverage (deg) for an early (<7 d) mask upgrade to be accepted.
MIN_EARLY_AZ_SPAN_DEG = 40


class Filter:
    """The unscented Kalman filter: four B-spline coefficients, the damping, then an amplitude and
    a phase for each signal."""

    def __init__(self, when, height, rate=0.0, spacing=NODE_SPACING_SEC):
        self.spacing = float(spacing)
        #: The interval the newest coefficient belongs to; the state holds node-3 .. node.
        self.node = int(math.floor(when / self.spacing))
        # a quadratic B-spline is a straight line when each coefficient is the line's value at the
        # middle of the three intervals it spans
        middles = (self.node - 3 + np.arange(4) + 1.5) * self.spacing
        self.x = np.r_[height + rate * (middles - when), START_DAMPING]
        self.P = np.diag(np.r_[np.full(4, START_HEIGHT_SIGMA ** 2), START_DAMPING_SIGMA ** 2])
        self.signals = []
        self.when = float(when)
        #: Coefficients that have left the state, by node, which no later data changes.
        self.final = {}
        #: Time-ordered damping history (times, values) for time-aligned lagged queries.
        self._damping_t = [float(when)]
        self._damping_v = [float(START_DAMPING)]

    # -- the B-spline --
    def _weights(self, when):
        """The weight of each of the four coefficients in the height at ``when``, or None if out of reach."""
        interval = int(math.floor(when / self.spacing))
        if not self.node - 1 <= interval <= self.node:
            return None
        u = when / self.spacing - interval
        first = interval - self.node + 1
        weights = np.zeros(4)
        weights[first:first + 3] = (0.5 * (1.0 - u) ** 2, 0.5 + u - u * u, 0.5 * u * u)
        return weights

    def height(self, when):
        """The reflector height at ``when`` and its standard deviation, from the state or from
        coefficients that are final; None for an instant before those the filter has kept.  Past
        the newest node the height is what a new node would start at."""
        weights = self._weights(when)
        if weights is not None:
            return float(weights @ self.x[:4]), float(math.sqrt(max(weights @ self.P[:4, :4] @ weights, 0.0)))
        interval = int(math.floor(when / self.spacing))
        u = when / self.spacing - interval
        values = []
        for one in (interval - 2, interval - 1, interval):
            if one >= self.node - 3:
                values.append(self.x[min(one - self.node + 3, 3)])
            elif one in self.final:
                values.append(self.final[one])
            else:
                return None
        sigma = float(math.sqrt(self.P[3, 3])) if interval > self.node else 0.0
        return float(0.5 * (1.0 - u) ** 2 * values[0] + (0.5 + u - u * u) * values[1] + 0.5 * u * u * values[2]), sigma

    def rate(self, when):
        """The reflector height rate dh/dt in m/s at ``when``, or None if out of reach."""
        interval = int(math.floor(when / self.spacing))
        u = when / self.spacing - interval
        values = []
        for one in (interval - 2, interval - 1, interval):
            if one >= self.node - 3:
                values.append(self.x[min(one - self.node + 3, 3)])
            elif one in self.final:
                values.append(self.final[one])
            else:
                return None
        return float((-(1.0 - u) * values[0] + (1.0 - 2.0 * u) * values[1] + u * values[2]) / self.spacing)

    def _record_damping(self, when):
        """Append or update the time-bucketed damping history with the current ``x[4]``."""
        t = float(when)
        val = float(self.x[4])
        if self._damping_t and (
            int(math.floor(t / DAMPING_HISTORY_STEP_SEC))
            <= int(math.floor(self._damping_t[-1] / DAMPING_HISTORY_STEP_SEC))
        ):
            self._damping_t[-1] = t
            self._damping_v[-1] = val
        else:
            self._damping_t.append(t)
            self._damping_v.append(val)

    def damping(self, when):
        """The damping parameter Lambda (m^2) at ``when`` from the time-aligned filter history."""
        if when >= self.when or not self._damping_t:
            return float(self.x[4])
        idx = bisect.bisect_right(self._damping_t, float(when)) - 1
        if idx < 0:
            return float(self._damping_v[0])
        return float(self._damping_v[idx])

    def _new_node(self):
        """Exchange the oldest coefficient for a new one that starts at the newest."""
        self.final[self.node - 3] = float(self.x[0])
        for old in [one for one in self.final if one < self.node - 40]:
            del self.final[old]
        cutoff = (self.node - 40) * self.spacing
        keep = bisect.bisect_right(self._damping_t, cutoff) - 1
        if keep > 0:
            del self._damping_t[:keep]
            del self._damping_v[:keep]
        step = min(abs(float(self.x[3] - self.x[2])), 3.0)
        order = np.r_[1, 2, 3, 3, np.arange(4, len(self.x))]
        self.x = self.x[order]
        self.P = self.P[np.ix_(order, order)]
        self.P[3, 3] += NODE_VARIANCE + (NODE_STEP_SCALE * step) ** 2
        self.node += 1

    # -- the signals --
    def add_signal(self, signal, amplitude, phase):
        self.signals.append(signal)
        size = len(self.x)
        self.x = np.r_[self.x, amplitude, phase]
        P = np.zeros((size + 2, size + 2))
        P[:size, :size] = self.P
        P[size, size] = (START_AMPLITUDE_SIGMA * amplitude) ** 2
        P[size + 1, size + 1] = START_PHASE_SIGMA ** 2
        self.P = P

    # -- one epoch --
    def predict(self, when):
        """Carry the state to ``when``: the random walks spread, and nodes that are passed are exchanged."""
        elapsed = max(when - self.when, 0.0)
        self.when = float(when)
        diagonal = np.einsum('ii->i', self.P)
        diagonal[1:4] += SPLINE_NOISE * elapsed
        diagonal[4] += DAMPING_NOISE * elapsed
        diagonal[5::2] += AMPLITUDE_NOISE * elapsed
        diagonal[6::2] += PHASE_NOISE * elapsed
        while self.node < int(math.floor(when / self.spacing)):
            self._new_node()

    def _model(self, points, weights, index, wavenumber, sin_elevation):
        height = points[:, :4] @ weights
        scale = wavenumber * sin_elevation
        damping = np.exp((-4.0 * points[:, 4:5]) * (scale * scale))
        return points[:, 5 + 2 * index] * np.sin(2.0 * height[:, None] * scale + points[:, 6 + 2 * index]) * damping

    def update(self, when, index, wavenumber, sin_elevation, observed, noise):
        """The unscented update with the observations of one epoch; returns what is left of each
        and which of them were used."""
        self.predict(when)
        weights = self._weights(when)
        size = len(self.x)
        spread = UKF_ALPHA ** 2 * (size + UKF_KAPPA)
        try:
            root = np.linalg.cholesky(spread * self.P)
        except np.linalg.LinAlgError:
            values, vectors = np.linalg.eigh(self.P)
            self.P = (vectors * np.maximum(values, 1e-12 * values.max())) @ vectors.T
            root = np.linalg.cholesky(spread * self.P)
        points = np.empty((2 * size + 1, size))
        points[0] = self.x
        points[1:size + 1] = self.x + root.T
        points[size + 1:] = self.x - root.T
        modelled = self._model(points, weights, index, wavenumber, sin_elevation)
        # the weight of the central point is of the order of -1/alpha^2; working with differences
        # from it keeps the sums exact
        each = 0.5 / spread
        apart = modelled[1:] - modelled[0]
        shift = each * apart.sum(axis=0)
        centre = (spread - size) / spread + (1.0 - UKF_ALPHA ** 2 + UKF_BETA)
        about = apart - shift
        m = len(observed)
        S = each * (about.T @ about) + centre * np.outer(shift, shift)
        S.flat[::m + 1] += noise
        innovation = observed - modelled[0] - shift
        # an observation far outside what the filter expects of it is not a reflection off the water
        kept = np.abs(innovation) <= GATE_SIGMA * np.sqrt(S.flat[::m + 1])
        if not kept.any():
            return innovation, kept
        if kept.all():
            about_k, S_k, inn_k = about, S, innovation
        else:
            about_k, S_k, inn_k = about[:, kept], S[np.ix_(kept, kept)], innovation[kept]
        cross = each * (root @ (about_k[:size] - about_k[size:]))
        gain = np.linalg.solve(S_k, cross.T).T
        self.x = self.x + gain @ inn_k
        # a damping below zero would make the reflection grow without limit as the satellite rises
        self.x[4] = max(self.x[4], 0.0)
        self._record_damping(when)
        self.P = self.P - gain @ S_k @ gain.T
        self.P = 0.5 * (self.P + self.P.T)
        height = float(weights @ self.x[:4])
        scale = wavenumber * sin_elevation
        pred = self.x[5 + 2 * index] * np.sin(2.0 * height * scale + self.x[6 + 2 * index]) * np.exp(-4.0 * self.x[4] * (scale * scale))
        return observed - pred, kept

    # -- keeping it --
    def state(self):
        return {'node': self.node, 'spacing': self.spacing, 'when': self.when, 'x': self.x.tolist(),
                'P': self.P.tolist(), 'signals': [list(one) for one in self.signals],
                'final': [[node, value] for node, value in sorted(self.final.items())],
                'damping_history': [[t, v] for t, v in zip(self._damping_t, self._damping_v)]}

    @classmethod
    def restore(cls, state):
        one = cls(state['when'], 0.0, 0.0, state['spacing'])
        one.node = int(state['node'])
        one.x, one.P = np.array(state['x']), np.array(state['P'])
        one.signals = [tuple(signal) for signal in state['signals']]
        one.final = {int(node): float(value) for node, value in state['final']}
        history = state.get('damping_history')
        if history:
            one._damping_t = [float(t) for t, _ in history]
            one._damping_v = [float(v) for _, v in history]
        else:
            one._damping_t = [float(one.when)]
            one._damping_v = [float(one.x[4])]
        return one


class Estimator:
    """Takes SNR rows in time order and keeps the filter; ``height`` gives the reflector height."""

    def __init__(self, station, rhlims, elvlims, azilims, pressure=1013.25, temperature=15.0,
                 l2c_sats=None, l5_sats=None, provisional=False, on_arc=None, spacing=NODE_SPACING_SEC):
        self.station = station
        self.spacing = float(spacing)
        self.rhlims = [float(one) for one in rhlims]
        self.provisional = bool(provisional)
        self.on_arc = on_arc
        self._last_restart = float('-inf')
        self.pressure, self.temperature = float(pressure), float(temperature)
        self.l2c_sats, self.l5_sats = l2c_sats, l5_sats
        self.stream = LiveArcs(
            elvlims=elvlims,
            azilims=azilims,
            decimate_sec=DECIMATE_SEC,
            refraction_fn=lambda el: refr.corr_el_angles(el, self.pressure, self.temperature),
            l2c_sats=l2c_sats,
            l5_sats=l5_sats,
            min_pts=MIN_ARC_POINTS,
        )
        self.filter = None
        #: Per-open-pass online detrending state, keyed by ``id(arc_pass)``.
        self._pass_trends = {}
        #: The polynomials of each track's last passes, each with the elevations it was fitted over:
        #: (satellite, frequency, rising) -> [[azimuth, [[low, high, coefficients]]]]
        self.trends = {}
        #: The last polynomials of any satellite on a frequency, for a track not yet seen.
        self.common = {}
        #: Arcs that have ended, newest last: time, periodogram height, peak to noise, and what a signal needs to start.
        self.arcs = deque(maxlen=64)
        #: How far the last arcs' own heights were from the filter's.
        self.checks = deque(maxlen=LOCK_ARCS)
        #: Squared residuals of each signal over the last hour, and their sum.
        self.residuals = {}
        self.noise = {}
        self.epoch = None
        self.pending = []
        self.newest = float('-inf')
        self.updated = float('-inf')
        self.restarts = 0
        #: The (satellite, rising, azimuth, frequency) of what fed the last epoch, and of what is inside the limits.
        self.feeding, self.eligible = set(), set()
        self._before = None
        self.interval = 30.0
        self._seen = set()

    @property
    def elvlims(self):
        return self.stream.elvlims

    @elvlims.setter
    def elvlims(self, value):
        self.stream.elvlims = [float(one) for one in value]

    @property
    def azilims(self):
        return self.stream.azilims

    @azilims.setter
    def azilims(self, value):
        self.stream.azilims = [float(one) for one in value]

    def set_l2c_l5(self, l2c_sats, l5_sats):
        self.l2c_sats, self.l5_sats = l2c_sats, l5_sats
        self.stream.set_l2c_l5(l2c_sats, l5_sats)

    # -- the station --
    @classmethod
    def for_station(cls, station, year=None, doy=None, config=None, provisional=False, extension=None, on_arc=None):
        """An estimator with the limits of the station's invsnr input file and gnssrefl's refraction."""
        config = read_config(station, extension=extension) if config is None else config
        pressure, temperature = refraction_parameters(station, config)
        l2c_sats = l5_sats = None
        if year is not None:
            l2c, l5 = g.l2c_l5_list(year, doy)
            l2c_sats, l5_sats = {int(one) for one in l2c}, {int(one) for one in l5}
        return cls(station, config['rhlims'], config['elvlims'], config['azilims'], pressure, temperature,
                   l2c_sats, l5_sats, provisional=provisional, on_arc=on_arc, spacing=3600.0 * config.get('knot_space', 3.0))

    def in_azimuth(self, azimuth):
        """Inside an azimuth region; a region whose first limit is the larger runs through north."""
        return self.stream.in_azimuth(azimuth)

    def frequency(self, column, satellite):
        return self.stream.frequency(column, satellite)

    # -- rows in --
    def row(self, when, satellite, elevation, azimuth, rate, signals):
        """Take one SNR row: time in seconds, satellite, elevation and azimuth in degrees, elevation
        rate, and the six signal strengths in dB-Hz in SNR file order (S6 S1 S2 S5 S7 S8)."""
        if self.epoch is not None and when > self.epoch:
            self._close_epoch()
        self.newest = when
        open_pass, closed = self.stream.push(when, satellite, elevation, azimuth, rate, signals)
        if self.stream.last_decimated:
            return
        self.epoch = when
        for ended in closed:
            self._close_pass(ended)
        if open_pass is None:
            return
        elevation = open_pass.elevation[-1]
        volts = open_pass.volts[-1]
        sin_elevation = math.sin(math.radians(elevation))
        for slot, column in enumerate(SNR_COLUMNS):
            if volts[slot] <= 0.0:
                continue
            frequency = self.stream.frequency(column, open_pass.sat)
            if frequency is None:
                continue
            self._seen.add((open_pass.sat, open_pass.rising, open_pass.azimuth, frequency))
            detrended = self._detrend(open_pass, slot, frequency, elevation, volts[slot])
            if detrended is not None and self.filter is not None:
                signal = (open_pass.sat // 100, frequency)
                if signal in self.filter.signals:
                    self.pending.append((self.filter.signals.index(signal),
                                         self.stream.wavenumber(column, open_pass.sat),
                                         sin_elevation, detrended, signal,
                                         (open_pass.sat, open_pass.rising, open_pass.azimuth, frequency)))

    def advance(self, when):
        """Say that every row up to ``when`` has been given, so that its epoch can be used."""
        if self.epoch is not None and when > self.epoch:
            self._close_epoch()
        self.newest = max(self.newest, when)
        for ended in self.stream.flush(before=when):
            self._close_pass(ended)

    def _close_epoch(self):
        when, pending = self.epoch, self.pending
        self.pending, self.epoch = [], None
        if self._before is not None and 0.0 < when - self._before < self.interval:
            self.interval = when - self._before  # the sampling of the SNR rows, seconds
        self._before = when
        self.feeding = {one[5] for one in pending}
        self.eligible, self._seen = self._seen, set()
        if self.filter is not None and when - max(self.updated, self.filter.when) > OUTAGE_NODES * self.spacing:
            # none of the coefficients in the state describes the present any more
            self.filter, pending = None, []
            self.restarts += 1
        if not pending or self.filter is None:
            return
        noise = np.array([self.noise.get(one[4], NOISE_FLOOR) for one in pending])
        left, kept = self.filter.update(when, np.array([one[0] for one in pending]), np.array([one[1] for one in pending]),
                                        np.array([one[2] for one in pending]), np.array([one[3] for one in pending]), noise)
        if not kept.any():
            self.feeding = set()
            return
        self.updated = when
        self.feeding = {one[5] for one, used in zip(pending, kept) if used}
        for one, residual, used in zip(pending, left, kept):
            if used:
                self._residual(one[4], when, float(residual) ** 2)

    def _residual(self, signal, when, squared):
        """Keep a signal's squared residuals of the last hour; their mean is its observation noise."""
        kept = self.residuals.setdefault(signal, [deque(), 0.0])
        kept[0].append((when, squared))
        kept[1] += squared
        while kept[0][0][0] < when - NOISE_WINDOW_SEC:
            kept[1] -= kept[0].popleft()[1]
        if len(kept[0]) >= MIN_ARC_POINTS:
            self.noise[signal] = max(kept[1] / len(kept[0]), NOISE_FLOOR)

    # -- the trend of the direct signal --
    def _track(self, satellite, frequency, rising, azimuth):
        """The polynomials of the track's last passes, if it has been seen."""
        nearest, found = AZ_TOL, None
        for one in self.trends.get((satellite, frequency, rising), ()):
            apart = float(circular_distance_deg(azimuth, one[0]))
            if apart <= nearest:
                nearest, found = apart, one
        return found

    def _detrend(self, open_pass, slot, frequency, elevation, volts):
        """The row's SNR with the direct signal removed: the mean polynomial of the track's last
        passes, or of the frequency's last arcs for a track not seen before, scaled to this pass."""
        pass_trends = self._pass_trends.setdefault(id(open_pass), {})
        trend = pass_trends.get(slot)
        if trend is None:
            found = self._track(open_pass.sat, frequency, open_pass.rising, open_pass.azimuth)
            if found is not None:
                trend = [max(one[0] for one in found[1]), min(one[1] for one in found[1]),
                         tuple(np.mean([one[2] for one in found[1]], axis=0).tolist()),
                         LEVEL_SEC[0] / self.interval, 0.0, 0.0]
            else:
                common = self.common.get((open_pass.sat // 100, frequency))
                if not common:
                    return None
                trend = [self.elvlims[0], self.elvlims[1], tuple(np.mean(common, axis=0).tolist()),
                         LEVEL_SEC[1] / self.interval, 0.0, 0.0]
            pass_trends[slot] = trend
        low, high, coefficients, weight = trend[:4]
        if not low <= elevation <= high:
            return None
        direct = float(_evaluate(coefficients, elevation, self.elvlims))
        if direct <= 0.0:
            return None
        # the level of the direct signal on this pass, from the rows so far, held near the trend's own
        trend[4] += volts * direct
        trend[5] += direct * direct
        scale = (trend[4] + weight * direct * direct) / (trend[5] + weight * direct * direct)
        return volts - scale * direct

    # -- an arc that has ended --
    def _close_pass(self, ended):
        self._pass_trends.pop(id(ended), None)
        if len(ended.time) < MIN_ARC_POINTS:
            return
        when = np.array(ended.time)
        elevation = np.array(ended.elevation)
        volts = np.array(ended.volts)
        if np.ptp(elevation) < MIN_SPAN_DEG:
            return
        whole = np.ptp(elevation) >= 0.8 * (self.elvlims[1] - self.elvlims[0])
        sin_elevation = np.sin(np.radians(elevation))
        for slot, column in enumerate(SNR_COLUMNS):
            frequency = self.stream.frequency(column, ended.sat)
            seen = volts[:, slot] > 0.0
            if frequency is None or seen.sum() < MIN_ARC_POINTS or np.ptp(elevation[seen]) < MIN_SPAN_DEG:
                continue
            fitted = Polynomial.fit(elevation[seen], volts[seen, slot], POLY_ORDER, domain=self.elvlims)
            key = (ended.sat, frequency, ended.rising)
            found = self._track(ended.sat, frequency, ended.rising, ended.azimuth)
            if found is None:
                found = [ended.azimuth, []]
                self.trends.setdefault(key, []).append(found)
            found[1] = (found[1] + [[float(elevation[seen].min()), float(elevation[seen].max()),
                                     fitted.coef.tolist()]])[-TREND_PASSES:]
            if whole:
                common = self.common.setdefault((ended.sat // 100, frequency), [])
                common.append(fitted.coef.tolist())
                del common[:-4 * TREND_PASSES]
            # the arc with its own polynomial removed: its periodogram height, and a signal's first amplitude and phase
            detrended = volts[seen, slot] - fitted(elevation[seen])
            wavenumber = self.stream.wavenumber(column, ended.sat)
            height, peak = periodogram_height(detrended, wavenumber * sin_elevation[seen], self.rhlims)
            middle = float(np.median(when[seen]))
            # a height changing at a rate r moves the periodogram's peak by r tan(e) / (de/dt)
            rate_time = edot_factor_sec(elevation[seen], when[seen])
            self.arcs.append((middle, height, peak, (ended.sat // 100, frequency), wavenumber,
                              when[seen], sin_elevation[seen], detrended, rate_time))
            if self.on_arc is not None:
                self.on_arc({
                    'satellite': ended.sat,
                    'frequency': frequency,
                    'rising': ended.rising,
                    'start_azimuth': ended.azimuth,
                    'azimuth': float(circular_mean_deg(np.asarray(ended.azimuths)[seen])),
                    'mid_time': middle,
                    'end_time': float(when[seen][-1]),
                    'height': height,
                    'peak_to_noise': peak,
                    'sample_count': int(seen.sum()),
                    'elevation_span': float(np.ptp(elevation[seen])),
                    'accepted': peak >= PEAK_TO_NOISE,
                })
            if self.filter is not None and peak >= PEAK_TO_NOISE:
                now = self.filter.height(middle)
                slope = self.filter.rate(middle)
                if now is not None:
                    expected = now[0] + (slope * rate_time if slope is not None else 0.0)
                    self.checks.append((middle, height - expected))
        if self.filter is None:
            self._start(when[-1])
        else:
            self._new_signals()
            self._check_lock(when[-1])

    def _start(self, when):
        """Start the filter on the line through the periodogram heights of the last arcs, when there
        are enough.  The line's slope is the rate the height is changing at, which also moves each
        arc's peak, so level and rate are found together."""
        strong = [one for one in self.arcs if one[2] >= PEAK_TO_NOISE and when - one[0] <= START_SEC]
        if len(strong) < START_ARCS:
            return
        if self.provisional and len(strong) > START_ARCS:
            # Prefer the tightest coherent height cluster during unmasked Day 0-1 so roofs and water do not mix
            hs = np.array([one[1] for one in strong])
            best_idx = None
            best_key = (-1, -1.0)
            for h_cand in hs:
                in_c = np.abs(hs - h_cand) <= 1.5
                cnt = int(in_c.sum())
                if cnt >= START_ARCS:
                    key = (1 if float(np.median(hs[in_c])) >= 2.0 else 0, cnt)
                    if key > best_key:
                        best_key = key
                        best_idx = in_c
            if best_idx is not None:
                strong = [one for one, keep in zip(strong, best_idx) if keep]
        heights = np.array([one[1] for one in strong])
        lever = np.array([one[0] - when + one[8] for one in strong])
        level, rate = float(np.median(heights)), 0.0
        if len(strong) > START_ARCS and np.ptp(lever) > 0.25 * START_SEC:
            used = np.ones(len(strong), dtype=bool)
            for _ in range(2):  # the line through the heights, then again without those far from it
                rate, level = np.polyfit(lever[used], heights[used], 1)
                apart = np.abs(heights - level - rate * lever)
                used = apart <= max(3.0 * 1.4826 * np.median(apart), 0.1)
                if used.sum() <= START_ARCS:
                    break
            level, rate = float(level), float(rate)
        self.filter = Filter(when, level, rate, self.spacing)
        self.checks.clear()
        self.residuals, self.noise = {}, {}
        self._new_signals(start=when)

    def _new_signals(self, start=None):
        """Give each signal not yet in the filter an amplitude and a phase from the arcs that have ended."""
        waiting = {}
        for one in self.arcs:
            if one[3] not in self.filter.signals and one[2] >= PEAK_TO_NOISE \
                    and (start is None or start - one[0] <= START_SEC):
                waiting.setdefault(one[3], []).append(one)
        for signal, arcs in waiting.items():
            fits = []
            for middle, height, _peak, _signal, wavenumber, when, sin_elevation, detrended, _rate_time in arcs:
                heights = np.full(len(when), height)
                if start is None:
                    reached = [self.filter.height(one) for one in when]
                    if any(one is None for one in reached):
                        continue
                    heights = np.array([one[0] for one in reached])
                scale = wavenumber * sin_elevation
                damping = np.exp(-4.0 * self.filter.x[4] * scale * scale)
                design = np.column_stack([damping * np.sin(2.0 * heights * scale), damping * np.cos(2.0 * heights * scale)])
                solved = np.linalg.lstsq(design, detrended, rcond=None)[0]
                left = detrended - design @ solved
                if np.var(left) < 0.8 * np.var(detrended):
                    fits.append((solved, float(np.mean(left ** 2))))
            if not fits:
                continue
            mean = np.mean([one[0] for one in fits], axis=0)
            amplitude = float(np.median([np.hypot(*one[0]) for one in fits]))
            self.filter.add_signal(signal, amplitude, float(math.atan2(mean[1], mean[0])))
            self.noise[signal] = max(float(np.mean([one[1] for one in fits])), NOISE_FLOOR)

    def _check_lock(self, when):
        """Start again when the last arcs' own heights all sit far from the filter's, on one side."""
        if self.provisional and when - self._last_restart < PROVISIONAL_RESTART_COOLDOWN_SEC:
            return
        recent = [apart for middle, apart in self.checks if when - middle <= LOCK_SEC]
        if len(recent) < LOCK_ARCS or abs(np.median(recent)) < LOCK_M or abs(np.sign(recent).sum()) < len(recent):
            return
        self.filter = None
        self.pending = []
        self.restarts += 1
        self._last_restart = when
        self._start(when)

    # -- heights out --
    def height(self, when):
        """The reflector height in metres at ``when`` and its standard deviation, or None."""
        return None if self.filter is None else self.filter.height(when)

    def rate(self, when):
        """The reflector height rate dh/dt in m/s at ``when``, or None."""
        return None if self.filter is None else self.filter.rate(when)

    def damping(self, when):
        """The damping parameter Lambda (m^2) at ``when``, or None."""
        return None if self.filter is None else self.filter.damping(when)

    # -- keeping it --
    def state(self):
        return {'filter': None if self.filter is None else self.filter.state(),
                'stream': self.stream.state(),
                'trends': [[*key, value] for key, value in self.trends.items()],
                'common': [[*key, value] for key, value in self.common.items()],
                'noise': [[*key, value] for key, value in self.noise.items()],
                'newest': self.newest, 'updated': self.updated, 'interval': self.interval, 'restarts': self.restarts,
                'rhlims': self.rhlims, 'elvlims': self.elvlims, 'azilims': self.azilims,
                'provisional': self.provisional}

    def restore(self, state):
        if 'rhlims' in state:
            self.rhlims = [float(one) for one in state['rhlims']]
        self.stream.restore(state.get('stream', state))
        if 'elvlims' in state:
            self.elvlims = state['elvlims']
        if 'azilims' in state:
            self.azilims = state['azilims']
        self.provisional = bool(state.get('provisional', False))
        self.filter = None if state['filter'] is None else Filter.restore(state['filter'])
        self._pass_trends.clear()
        self.trends = {(sat, freq, bool(rising)): value for sat, freq, rising, value in state['trends']}
        self.common = {(system, freq): value for system, freq, value in state['common']}
        self.noise = {(system, freq): value for system, freq, value in state['noise']}
        self.newest, self.updated, self.restarts = state['newest'], state['updated'], state['restarts']
        self.interval = state.get('interval', 30.0)


def _evaluate(coefficients, elevation, domain):
    """A polynomial of ``Polynomial.fit`` over ``domain``, from its coefficients."""
    scaled = (2.0 * elevation - domain[0] - domain[1]) / (domain[1] - domain[0])
    value = 0.0
    for coef in reversed(coefficients):
        value = value * scaled + coef
    return value


# -- the command -------------------------------------------------------------------

def _last_timestamp(path):
    """Last UTC epoch written to an invsnr_rt output file, or None if empty/absent."""
    if not path.is_file():
        return None
    last = None
    with open(path, 'r', encoding='utf-8', errors='replace') as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped or stripped.startswith('%'):
                continue
            token = stripped.split()[0]
            try:
                dt = datetime.datetime.strptime(token, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=datetime.timezone.utc)
                last = dt.timestamp()
            except ValueError:
                continue
    return last


class Output:
    """Writes per-day nowcast and lagged reflector-height text files under ``{folder}/{YYYY}/``."""

    def __init__(self, folder, station, interval, lag, overwrite=False, min_time=None,
                 echo=False, echo_since=None):
        self.folder = Path(folder)
        self.station = station
        self.interval, self.lag = float(interval), float(lag)
        self.overwrite = bool(overwrite)
        self.min_time = None if min_time is None else float(min_time)
        self.echo = bool(echo)
        self.echo_since = None if echo_since is None else float(echo_since)
        lag_label = f'{self.lag / 3600.0:g}hr_lag'
        self.streams = (('nowcast', 0.0), (lag_label, self.lag))
        #: Active open handle per stream: label -> ((year, doy), file_obj)
        self._handles = {}
        #: Last written UTC timestamp per (label, year, doy) to prevent duplicates on restart.
        self._last_written = {}
        #: Set of (label, year, doy) already opened in this run (controls overwrite mode).
        self._opened = set()
        self.last = None

    def _open_day(self, label, year, doy):
        day_key = (year, doy)
        active = self._handles.get(label)
        if active is not None and active[0] == day_key:
            return active[1]
        if active is not None:
            active[1].close()
        path = self.folder / f'{year:04d}' / f'{doy:03d}_{label}.txt'
        path.parent.mkdir(parents=True, exist_ok=True)
        seen_key = (label, year, doy)
        if self.overwrite and seen_key not in self._opened:
            mode = 'w'
            write_header = True
            self._last_written[seen_key] = float('-inf')
        else:
            mode = 'a'
            write_header = not path.is_file() or path.stat().st_size == 0
            if seen_key not in self._last_written:
                prev = _last_timestamp(path)
                self._last_written[seen_key] = float('-inf') if prev is None else prev
        fh = open(path, mode, encoding='utf-8')
        if write_header:
            fh.write(
                f'% {self.station} invsnr_rt {label}\n'
                f"% {'datetime_utc':<18s} {'MJD':>13s} {'RH_m':>8s} {'damping':>9s}\n"
            )
            fh.flush()
        self._opened.add(seen_key)
        self._handles[label] = (day_key, fh)
        return fh

    def write(self, estimator, when):
        """Write a line to each stream's UTC-day file for every output instant up to ``when``."""
        instant = (math.floor(when / self.interval) if self.last is None else self.last / self.interval + 1) * self.interval
        while instant <= when:
            for label, behind in self.streams:
                t_out = instant - behind
                if self.min_time is not None and t_out < self.min_time - 1e-6:
                    continue
                found = estimator.height(t_out)
                if found is None:
                    continue
                stamp = datetime.datetime.fromtimestamp(t_out, datetime.timezone.utc)
                year, doy = stamp.year, stamp.timetuple().tm_yday
                fh = self._open_day(label, year, doy)
                seen_key = (label, year, doy)
                if t_out <= self._last_written[seen_key] + 1e-6:
                    continue
                mjd = t_out / 86400.0 + 40587.0
                damp = estimator.damping(t_out)
                damp_val = 0.0 if damp is None else float(damp)
                fh.write(f'{stamp:%Y-%m-%dT%H:%M:%SZ} {mjd:13.6f} {found[0]:8.3f} {damp_val:9.5f}\n')
                fh.flush()
                self._last_written[seen_key] = t_out
                if self.echo and label == 'nowcast' and (self.echo_since is None or t_out >= self.echo_since):
                    print(f'invsnr_rt {self.station}: {stamp:%Y-%m-%dT%H:%M:%SZ}  '
                          f'RH = {found[0]:6.3f} m', flush=True)
            self.last = instant
            instant += self.interval

    def close(self):
        for _day_key, fh in self._handles.values():
            fh.close()
        self._handles.clear()


class AutoMaskController:
    """In-stream cold-start auto-masking: best-effort Day 0-1, then fit + replay at 24 h, 48 h, and 7 d."""

    def __init__(self, station, base_config, pressure, temperature,
                 l2c_sats, l5_sats, write_config=False, extension=None):
        self.station = station
        self.base_config = dict(base_config) if base_config else {}
        self.pressure = float(pressure)
        self.temperature = float(temperature)
        self.l2c_sats = l2c_sats
        self.l5_sats = l5_sats
        self.write_config = bool(write_config)
        self.extension = extension
        self.stage = 0  # 0: provisional Day 0-1, 1: 24h, 2: 48h, 3: 7d locked
        self.start_time = None
        self.current_mask = None
        self.accumulator = am.MaskAccumulator(pressure, temperature, l2c_sats, l5_sats)
        self.ring = deque()
        self._ring_ep = float('-inf')

    @property
    def done(self):
        return self.stage >= 3

    def observe(self, row):
        """Record one SNR row while auto-masking is still active."""
        if self.done:
            return
        when = row[0]
        if self.start_time is None:
            self.start_time = when
        self.accumulator.row(*row)
        if when == self._ring_ep or when - self._ring_ep >= DECIMATE_SEC - 1e-6:
            self._ring_ep = when
            self.ring.append(row)
            cutoff = when - REPLAY_7D_SEC
            while self.ring and self.ring[0][0] < cutoff:
                self.ring.popleft()

    def maybe_upgrade(self, when, estimator):
        """Check 24 h / 48 h / 7 d milestones; if upgraded, replay buffered history and return (new_estimator, mask)."""
        if self.done or self.start_time is None:
            return estimator, None
        elapsed = when - self.start_time
        target_stage = None
        replay_sec = REPLAY_1D_SEC
        if self.stage == 0 and elapsed >= STAGE_1D_SEC:
            target_stage, replay_sec = 1, REPLAY_1D_SEC
        elif self.stage == 1 and elapsed >= STAGE_2D_SEC:
            target_stage, replay_sec = 2, REPLAY_2D_SEC
        elif self.stage == 2 and elapsed >= STAGE_7D_SEC:
            target_stage, replay_sec = 3, REPLAY_7D_SEC
        if target_stage is None:
            return estimator, None

        result = am.fit_mask(self.accumulator.records, self.accumulator.dt_obs)
        if result is not None and target_stage < 3:
            if am.azimuth_span_deg(result['azilims']) < MIN_EARLY_AZ_SPAN_DEG:
                result = None
        upgraded = None
        if result is not None and (self.current_mask is None or am.mask_changed(self.current_mask, result)):
            fresh = Estimator(
                self.station, result['rhlims'], result['elvlims'], result['azilims'],
                self.pressure, self.temperature, self.l2c_sats, self.l5_sats,
                provisional=False, on_arc=estimator.on_arc, spacing=estimator.spacing,
            )
            cutoff = when - replay_sec
            for buffered in self.ring:
                if buffered[0] >= cutoff:
                    fresh.row(*buffered)
            fresh.advance(when)
            fresh.stream.rows = estimator.stream.rows
            fresh.stream.rows_decimated = estimator.stream.rows_decimated
            fresh.restarts = estimator.restarts
            estimator = fresh
            self.current_mask = result
            upgraded = result
            if self.write_config:
                end_day = datetime.datetime.fromtimestamp(when, datetime.timezone.utc).date()
                am.write_mask_config(self.station, result, base_config=self.base_config,
                                     end_day=end_day, extension=self.extension)
        self.stage = target_stage
        if self.done:
            self.accumulator = None
            self.ring.clear()
        return estimator, upgraded

    def state(self):
        return {'stage': self.stage, 'start_time': self.start_time, 'current_mask': self.current_mask}

    def restore(self, saved):
        if not isinstance(saved, dict):
            return
        self.stage = int(saved.get('stage', 0))
        self.start_time = saved.get('start_time')
        self.current_mask = saved.get('current_mask')
        if self.done:
            self.accumulator = None
            self.ring.clear()


#: Historical GPS-UTC leap-second MJDs (end-of-day dates, 1981-2016), used if no leapseconds.txt is on disk.
_LEAP_SECOND_MJDS = np.array([
    44785, 45150, 45515, 46246, 47160, 47891, 48256, 48803, 49168,
    49533, 50082, 50629, 51178, 53735, 54831, 56108, 57203, 57753,
])


def gps_utc_offset(day):
    """GPS minus UTC leap-second offset (seconds) for a calendar date ``day``."""
    mjd = (day - datetime.date(1858, 11, 17)).days
    candidates = []
    if os.environ.get('REFL_CODE'):
        candidates.append(Path(os.environ['REFL_CODE']) / 'Files' / 'leapseconds.txt')
    candidates.append(Path(__file__).with_name('leapseconds.txt'))
    for path in candidates:
        if path.is_file():
            mjds = np.atleast_1d(np.loadtxt(path, usecols=(1,), comments='%'))
            return int(np.sum(mjd >= mjds + 1))
    return int(np.sum(mjd >= _LEAP_SECOND_MJDS + 1))


def follow(station, estimator, output, start, stop=None, snr_type=66, poll=1.0,
           auto_mask_ctl=None, output_start=None, progress=False):
    """Feed the estimator the station's SNR files from ``start``, a UTC date: to ``stop`` if it is
    given, and otherwise for as long as stream2snr keeps writing.  Converts SNR GPS timestamps
    to UTC using gnssrefl's leap-second table."""
    out_start = start if output_start is None else output_start
    boot_days = max(0, (out_start - start).days)
    leap_now = float(gps_utc_offset(datetime.datetime.now(datetime.timezone.utc).date()))
    gps_today_init = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=leap_now)).date()
    if stop is not None:
        replay_end = stop
    else:
        replay_end = min(gps_today_init - datetime.timedelta(days=1),
                         out_start - datetime.timedelta(days=1)) if out_start >= gps_today_init else gps_today_init - datetime.timedelta(days=1)
    replay_days = max(0, (replay_end - out_start).days + 1)

    pbar = None
    phase = None
    announced_live = False

    def _switch_bar(new_phase, desc, total):
        nonlocal pbar, phase
        if phase == new_phase:
            return
        if pbar is not None:
            pbar.close()
            pbar = None
        phase = new_phase
        if progress and total > 0:
            pbar = tqdm(total=total, desc=desc, unit='day')

    day = start
    try:
        while stop is None or day <= stop:
            if day < out_start:
                _switch_bar('bootstrap', f'bootstrapping {station}', boot_days)
            elif stop is not None or day <= replay_end:
                _switch_bar('replay', f'replaying {station}', replay_days)
            else:
                _switch_bar('live', '', 0)

            if day != start:
                l2c, l5 = g.l2c_l5_list(day.year, day.timetuple().tm_yday)
                l2c_set, l5_set = {int(x) for x in l2c}, {int(x) for x in l5}
                estimator.set_l2c_l5(l2c_set, l5_set)
                if auto_mask_ctl is not None and auto_mask_ctl.accumulator is not None:
                    auto_mask_ctl.l2c_sats, auto_mask_ctl.l5_sats = l2c_set, l5_set
                    auto_mask_ctl.accumulator.stream.set_l2c_l5(l2c_set, l5_set)
            leap = float(gps_utc_offset(day))
            midnight = datetime.datetime(day.year, day.month, day.day, tzinfo=datetime.timezone.utc).timestamp()
            path = snr_file(station, day, snr_type)
            tailer = SnrTailer()
            gps_today = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=leap)).date()
            is_past = day < gps_today
            while True:
                lines = tailer.read_new(path, is_final=(stop is not None or is_past))
                for row in parse_snr_lines(lines, midnight=midnight - leap):
                    if auto_mask_ctl is not None and not auto_mask_ctl.done:
                        estimator, upgraded = auto_mask_ctl.maybe_upgrade(row[0], estimator)
                        if upgraded is not None:
                            print(f'invsnr_rt {station}: auto_mask upgraded ({am.format_mask_summary(upgraded)})', flush=True)
                        auto_mask_ctl.observe(row)
                    if row[0] > estimator.newest:
                        estimator.advance(row[0])
                        output.write(estimator, row[0] - 1e-3)
                    if row[0] >= estimator.newest:
                        estimator.row(*row)
                if tailer.finished:
                    break
                gps_now = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=leap)
                if gps_now.date() > day and not lines:
                    # the GPS day is over: stream2snr has gzipped its file, which is read once more from where this got to
                    later = snr_file(station, day, snr_type)
                    if later is not None and later != path and later.suffix == '.gz':
                        path = later
                        continue
                    break
                if progress and not announced_live and stop is None:
                    print(f'invsnr_rt {station}: following live stream...', flush=True)
                    announced_live = True
                time.sleep(poll)
                path = snr_file(station, day, snr_type) or path
            if pbar is not None:
                pbar.update(1)
            day += datetime.timedelta(days=1)
    finally:
        if pbar is not None:
            pbar.close()
    if not math.isinf(estimator.newest):
        estimator.advance(estimator.newest + 1e-3)
        output.write(estimator, estimator.newest)


def parse_arguments(argv=None):
    parser = argparse.ArgumentParser(
        description='Real-time water level from the SNR files stream2snr writes',
        epilog=(
            'examples:\n'
            '  invsnr_rt spby -bootstrap 3\n'
            '  invsnr_rt spby -start 2026-12-01 -bootstrap 3\n'
            '  invsnr_rt spby -start 2025-12-28 -end 2026-01-05 -bootstrap 3'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument('station', help='station name (4 characters, lowercase)', type=str)
    parser.add_argument('-start', default=None, type=str,
                        help='first UTC date YYYY-MM-DD to write estimates for (default: today UTC)')
    parser.add_argument('-end', default=None, type=str,
                        help='last UTC date YYYY-MM-DD to process (omit to continue into live streaming)')
    parser.add_argument('-bootstrap', default=0, type=int,
                        help='prior days before -start to feed silently for warm-up (default 0; e.g. 2-3 recommended)')
    parser.add_argument('-lag', default=2.0, type=float, help='hours behind nowcast for the lagged output file (default 2)')
    parser.add_argument('-interval', default=60.0, type=float, help='seconds between output lines (default 60)')
    parser.add_argument('-snr', default=66, type=int, help='SNR file type (default 66)')
    parser.add_argument('-outdir', default=None, type=str, help='folder for the text files (default $REFL_CODE/Files/station/invsnr_rt)')
    parser.add_argument('-extension', default=None, type=str, help='strategy extension name for the invsnr input JSON')
    parser.add_argument('-auto_mask', default=None, type=str,
                        help='auto-detect mask from N recent SNR days on disk (default 7 when unmasked; false to disable)')
    parser.add_argument('-auto_mask_to', default=None, type=str,
                        help='end date YYYY-MM-DD (inclusive) for on-disk auto-mask search')
    return parser.parse_args(argv).__dict__


def _parse_iso_date(value, flag_name):
    try:
        return datetime.date.fromisoformat(value)
    except ValueError:
        raise SystemExit(f'{flag_name} expects YYYY-MM-DD, got {value!r}') from None


def invsnr_rt(station: str, start: str = None, end: str = None, bootstrap: int = 0, lag: float = 2.0,
              interval: float = 60.0, snr: int = 66, outdir: str = None, extension: str = None,
              auto_mask=None, auto_mask_to: str = None):
    """
    Estimates reflector height in real time from the SNR files of a station using an unscented
    Kalman filter, and writes daily text files under
    ``$REFL_CODE/Files/{station}/invsnr_rt/{YYYY}/``.

    When ``-start`` is omitted, begins from today UTC and follows ``stream2snr`` live.
    When ``-start`` is set without ``-end``, processes past days from ``-start`` up to today
    and continues seamlessly into live streaming.  Set ``-end`` for a finite run, and use
    ``-bootstrap N`` (e.g. ``-bootstrap 3``) to feed ``N`` prior days silently to warm up the
    filter and direct-signal trends before writing output from ``-start``.

    The station needs an invsnr input file (see invsnr_input) whose azimuth limits face water;
    when none is configured (or azimuths are still 0-360), auto_mask discovers one automatically
    from recent SNR days on disk (or in-stream after 24 h and 7 d if no earlier days exist).
    """
    station = station.lower()
    if 'REFL_CODE' not in os.environ:
        print('The REFL_CODE environment variable must be set. Exiting.')
        sys.exit()
    if bootstrap < 0:
        raise SystemExit(f'-bootstrap must be >= 0, got {bootstrap}')

    start_date = _parse_iso_date(start, '-start') if start else datetime.datetime.now(datetime.timezone.utc).date()
    stop_date = _parse_iso_date(end, '-end') if end else None
    if stop_date is not None and stop_date < start_date:
        raise SystemExit(f'-end ({stop_date}) cannot be earlier than -start ({start_date})')
    feed_start = start_date - datetime.timedelta(days=int(bootstrap))
    min_time = datetime.datetime(start_date.year, start_date.month, start_date.day,
                                 tzinfo=datetime.timezone.utc).timestamp()

    folder = Path(outdir) if outdir else FileManagement(
        station, 'invsnr_rt_dir', extension=extension or ''
    ).get_directory_path()
    lock = None
    if stop_date is None:
        lock = ProcessLock(folder / '.invsnr_rt.lock')
        try:
            lock.acquire()
        except ProcessLockError as err:
            raise SystemExit(f'invsnr_rt {station}: {err}; exiting') from None

    try:
        explicit_mask = auto_mask is not None
        mask_days = 7 if auto_mask is None else am.parse_auto_mask(auto_mask)
        end_day = _parse_iso_date(auto_mask_to, '-auto_mask_to') if auto_mask_to else (
            start_date - datetime.timedelta(days=1) if start is not None else None
        )
        config = read_config(station, required=(mask_days == 0), extension=extension)
        need_mask = mask_days > 0 and (explicit_mask or config is None or am.is_default_mask(config))
        auto_mask_ctl = None
        provisional = False
        if need_mask:
            discovered = am.discover_mask(station, ndays=mask_days, end_day=end_day, snr_type=snr,
                                          base_config=config, extension=extension)
            if discovered is not None:
                config = am.write_mask_config(station, discovered, extension=extension) if config is None else {**config, **discovered}
                print(f'invsnr_rt {station}: auto_mask {am.format_mask_summary(config)}')
            else:
                fresh = config is None
                config = config or {'station': station, 'rhlims': [0.5, 25.0], 'elvlims': [5, 25], 'azilims': [0, 360]}
                provisional = True
                pressure, temperature = refraction_parameters(station, config) if 'lat' in config else (1013.25, 15.0)
                l2c, l5 = g.l2c_l5_list(feed_start.year, feed_start.timetuple().tm_yday)
                auto_mask_ctl = AutoMaskController(station, config, pressure, temperature,
                                                   {int(x) for x in l2c}, {int(x) for x in l5},
                                                   write_config=fresh, extension=extension)
                print(f'invsnr_rt {station}: no prior SNR days on disk; running provisional Day 1 and auto-masking at 24 h and 7 d')

        estimator = Estimator.for_station(station, feed_start.year, feed_start.timetuple().tm_yday,
                                          config=config, provisional=provisional, extension=extension)
        run_started = datetime.datetime.now(datetime.timezone.utc).timestamp()
        output = Output(folder, station, interval, lag * 3600.0,
                        overwrite=(stop_date is not None), min_time=min_time,
                        echo=(stop_date is None), echo_since=run_started)
        print(f'invsnr_rt {station}: elevation {estimator.elvlims}, azimuth {estimator.azilims}; writing to {folder}/YYYY/')
        try:
            follow(station, estimator, output, feed_start, stop_date, snr,
                   auto_mask_ctl=auto_mask_ctl, output_start=start_date, progress=True)
        except KeyboardInterrupt:
            pass
        finally:
            output.close()
    finally:
        if lock is not None:
            lock.release()


def main(argv=None):
    args = parse_arguments(argv)
    invsnr_rt(**args)


if __name__ == '__main__':
    main()
