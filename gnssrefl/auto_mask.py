"""Automatic detection of approximate azimuth/elevation masks for water-level sites.

This is only an approximate starting mask and should be manually checked
(e.g. with ``quickLook`` or ``refl_zones``) for best results.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import gzip
import io
import json
import math
import os
import sys
from pathlib import Path

import numpy as np
from numpy.polynomial import Polynomial

import gnssrefl.gps as g
import gnssrefl.refraction as refr
from gnssrefl.extract_arcs import LiveArcs, MIN_ARC_POINTS, SNR_COLUMNS, edot_factor_sec
from gnssrefl.read_snr_files import parse_snr_lines
from gnssrefl.utils import FileManagement, circular_mean_deg

#: Elevation bands and azimuth bin size used to map water vs clutter across the sky.
MASK_BANDS = ((5.0, 12.0), (11.0, 18.0), (17.0, 25.0))
MASK_AZ_STEP = 10.0
MASK_N_AZ = int(360 // MASK_AZ_STEP)
#: Candidate standard elevation windows paired with the MASK_BANDS indices they span.
ELV_CANDIDATES = (
    ((5, 20), (0, 1)),
    ((10, 25), (1, 2)),
    ((5, 25), (0, 1, 2)),
)
#: Principal semidiurnal (M2) and diurnal (K1) angular frequencies, rad/s.
W_M2 = 2.0 * math.pi / (12.4206 * 3600.0)
W_K1 = 2.0 * math.pi / (23.9345 * 3600.0)
#: Minimum elevation span and peak-to-noise ratio for mask arc periodograms.
MIN_SPAN_DEG = 5.0
PEAK_TO_NOISE = 3.5
#: The peak is set against the periodogram from this height to this far above the station's limits, metres.
NOISE_HEIGHTS = (0.5, 4.0)
DECIMATE_SEC = 10.0
#: Minimum width (deg) for keeping a second azimuth sector.
MIN_SECOND_SECTOR_DEG = 30
#: M2 vs K1 Rayleigh beat period is 25.8 h; fit M2-only below this span to avoid collinearity.
MIN_M2_K1_SPAN_SEC = 30.0 * 3600.0


def is_default_mask(config: dict | None) -> bool:
    """True when an invsnr config is absent or still uses the unconfigured 0-360 default azimuths."""
    if not isinstance(config, dict):
        return True
    az = [float(one) for one in config.get('azilims', [0, 360])]
    return az == [0.0, 360.0]


def parse_auto_mask(value) -> int | None:
    """Parse ``-auto_mask``: false/0 disables it; true/T uses 7 days; a positive integer sets the day count."""
    if value is None:
        return None
    if isinstance(value, bool):
        return 7 if value else 0
    if isinstance(value, int):
        if value < 0:
            raise SystemExit(f'-auto_mask expects false or a positive integer, got {value!r}')
        return value
    text = str(value).strip().lower()
    if text in ('false', 'f', '0', 'no', 'n', 'off'):
        return 0
    if text in ('true', 't', 'yes', 'y', 'on'):
        return 7
    try:
        days = int(text)
    except ValueError:
        raise SystemExit(f'-auto_mask expects false or a positive integer, got {value!r}') from None
    if days < 0:
        raise SystemExit(f'-auto_mask expects false or a positive integer, got {value!r}')
    return days


def to_gnssir_azlist(azilims: list[float]) -> list[float]:
    """Convert ``azilims`` (which may wrap through north, e.g. ``[240, 80]``) to ``gnssir`` ``azlist2`` pairs.

    Any pair with ``low > high`` is split into ``[0, high]`` and ``[low, 360]`` and pairs are
    sorted by start azimuth so ``gnssir`` / ``extract_arcs`` accept them directly.
    """
    pairs = []
    for low, high in zip(azilims[0::2], azilims[1::2]):
        low_v, high_v = float(low), float(high)
        if low_v <= high_v:
            pairs.append((low_v, high_v))
        else:
            if high_v > 0.0:
                pairs.append((0.0, high_v))
            if low_v < 360.0:
                pairs.append((low_v, 360.0))
    pairs.sort(key=lambda item: item[0])
    out = []
    for a0, a1 in pairs:
        out.append(int(a0) if a0.is_integer() else round(a0, 1))
        out.append(int(a1) if a1.is_integer() else round(a1, 1))
    return out


def to_gnssir_rhlims(rhlims: list[float], min_span: float = 6.0) -> list[float]:
    """Widen ``rhlims`` if needed to satisfy ``gnssir``'s requirement of ``maxH - minH >= 5`` m."""
    h1, h2 = float(rhlims[0]), float(rhlims[1])
    if h2 - h1 < min_span:
        mid = 0.5 * (h1 + h2)
        h1 = max(0.5, mid - 0.5 * min_span)
        h2 = h1 + min_span
    return [round(h1, 1), round(h2, 1)]


def _tidal_design(t: np.ndarray, rt: np.ndarray, include_k1: bool = True) -> np.ndarray:
    c1, s1 = np.cos(W_M2 * t), np.sin(W_M2 * t)
    cols = [
        np.ones_like(t),
        c1 - W_M2 * rt * s1,
        s1 + W_M2 * rt * c1,
    ]
    if include_k1:
        c2, s2 = np.cos(W_K1 * t), np.sin(W_K1 * t)
        cols += [
            c2 - W_K1 * rt * s2,
            s2 + W_K1 * rt * c2,
        ]
    return np.column_stack(cols)


def _az_runs(row_bool: np.ndarray) -> list[list[int]]:
    """Contiguous True runs in a circular boolean azimuth array, as [[start_deg, end_deg], ...]."""
    n_az = len(row_bool)
    step = 360.0 / n_az
    if not row_bool.any():
        return []
    if row_bool.all():
        return [[0, 360]]
    runs = []
    start0 = int(np.argmin(row_bool))
    in_run = False
    r0 = 0
    for k in range(n_az + 1):
        idx = (start0 + k) % n_az
        val = bool(row_bool[idx]) and k < n_az
        if val and not in_run:
            in_run = True
            r0 = idx
        elif not val and in_run:
            in_run = False
            r1 = idx
            runs.append([int(round(r0 * step)), int(round(r1 * step)) if r1 != 0 else 360])
    return runs


def _run_width(run: list[int]) -> int:
    return 360 if run == [0, 360] else (run[1] - run[0]) % 360


def azimuth_span_deg(azilims: list[float]) -> int:
    """Total angular width (deg) covered by an ``azilims`` list of [low, high] pairs."""
    return sum(_run_width([int(round(azilims[i])), int(round(azilims[i + 1]))])
               for i in range(0, len(azilims), 2))


def _bins_in_runs(runs: list[list[int]]) -> list[int]:
    """Azimuth bin indices covered by a list of [start_deg, end_deg] runs."""
    bins = []
    for a0, a1 in runs:
        if a0 == 0 and a1 == 360:
            return list(range(MASK_N_AZ))
        i0 = int(round(a0 / MASK_AZ_STEP)) % MASK_N_AZ
        n = int(round(_run_width([a0, a1]) / MASK_AZ_STEP))
        for k in range(n):
            bins.append((i0 + k) % MASK_N_AZ)
    return bins


def _select_box(water_n: np.ndarray, clutter_n: np.ndarray) -> tuple[list[int], list[int]] | None:
    """Choose the best standard (elvlims, azilims) with 1 or 2 azimuth ranges from per-cell water/clutter counts."""
    best = None
    for (e_lo, e_hi), bands in ELV_CANDIDATES:
        w_az = water_n[list(bands), :].sum(axis=0)
        c_az = clutter_n[list(bands), :].sum(axis=0)
        strong_az = w_az + c_az
        # Water purity among strong reflections: keep azimuth bins where >=65% of strong peaks match water
        clean = (w_az >= 3) & (w_az >= 0.65 * strong_az)
        if not clean.any():
            continue
        # Bridge isolated 1-bin (10 deg) quiet gaps between clean water bins when there is negligible clutter
        bridged = clean.copy()
        for ai in range(MASK_N_AZ):
            if not clean[ai] and c_az[ai] <= 1 and clean[(ai - 1) % MASK_N_AZ] and clean[(ai + 1) % MASK_N_AZ]:
                bridged[ai] = True
        runs = sorted(_az_runs(bridged), key=_run_width, reverse=True)
        kept_runs = []
        for idx, run in enumerate(runs[:2]):
            if idx == 0 or _run_width(run) >= MIN_SECOND_SECTOR_DEG:
                kept_runs.append(run)
        if not kept_runs:
            continue
        kept_runs.sort(key=lambda r: r[0])
        kept_bins = _bins_in_runs(kept_runs)
        if not kept_bins:
            continue
        # For [5, 25], require both the lowest and highest bands to have clean water across kept azimuths
        if (e_lo, e_hi) == (5, 25):
            lo_ok = (water_n[0, kept_bins] >= 2) & (water_n[0, kept_bins] >= 0.65 * (water_n[0, kept_bins] + clutter_n[0, kept_bins]))
            hi_ok = (water_n[2, kept_bins] >= 2) & (water_n[2, kept_bins] >= 0.65 * (water_n[2, kept_bins] + clutter_n[2, kept_bins]))
            if int(lo_ok.sum()) < max(3, int(0.35 * len(kept_bins))) or int(hi_ok.sum()) < max(3, int(0.35 * len(kept_bins))):
                continue
        # Per-band cell counts inside the kept azimuth bins
        b_w = water_n[list(bands), :][:, kept_bins]
        b_c = clutter_n[list(bands), :][:, kept_bins]
        clean_cells = int(((b_w >= 2) & (b_w >= 0.65 * (b_w + b_c))).sum())
        bad_cells = int(((b_c >= 3) & (b_c > b_w)).sum())
        # Reward clean (band, az) cells and azimuth coverage; strongly penalize clutter-dominated bands (e.g. breakwater)
        score = clean_cells + 0.4 * len(kept_bins) - 4.0 * bad_cells
        if e_hi - e_lo == 15:
            score += 0.5
        azilims = [deg for run in kept_runs for deg in run]
        cand = (score, [int(e_lo), int(e_hi)], azilims)
        if best is None or cand[0] > best[0]:
            best = cand
    if best is None:
        return None
    return best[1], best[2]


def periodogram_height(detrended, scale, rhlims, step=0.01):
    """The reflector height at the peak of an arc's periodogram inside ``rhlims``, and the peak
    over the mean of the periodogram from NOISE_HEIGHTS[0] to NOISE_HEIGHTS[1] above the limits.

    ``scale`` is the wavenumber times the sine of the elevation of each sample."""
    h_max = rhlims[1] + NOISE_HEIGHTS[1]
    # an arc sampled faster than its highest height needs is thinned: eight samples to the shortest cycle
    needed = 8.0 * h_max * np.ptp(scale) / math.pi
    if len(scale) > 2.0 * needed:
        thin = int(len(scale) / needed)
        scale, detrended = scale[::thin], detrended[::thin]
    coarse_step = 5.0 * step
    heights = np.arange(NOISE_HEIGHTS[0], h_max, coarse_step)
    phase = -2.0 * scale
    power = np.abs(np.exp(1j * (heights[:, None] * phase)) @ detrended)
    mean_power = float(np.mean(power))
    inside = (heights >= rhlims[0]) & (heights <= rhlims[1])
    best = float(heights[int(np.argmax(np.where(inside, power, 0.0)))])
    fine = np.arange(max(rhlims[0], best - coarse_step), min(rhlims[1], best + coarse_step) + 0.5 * step, step)
    fine_power = np.abs(np.exp(1j * (fine[:, None] * phase)) @ detrended)
    peak = int(np.argmax(fine_power))
    return float(fine[peak]), float(fine_power[peak] / mean_power)


class MaskAccumulator:
    """Collect multi-band arc periodogram peaks across 0-360 deg via :class:`LiveArcs`."""

    def __init__(self, pressure: float = 1013.25, temperature: float = 15.0,
                 l2c_sats=None, l5_sats=None):
        self.pressure = float(pressure)
        self.temperature = float(temperature)
        self.l2c_sats = l2c_sats
        self.l5_sats = l5_sats
        self.stream = LiveArcs(
            elvlims=(5.0, 25.0),
            azilims=(0.0, 360.0),
            decimate_sec=DECIMATE_SEC,
            refraction_fn=lambda el: refr.corr_el_angles(el, self.pressure, self.temperature),
            l2c_sats=l2c_sats,
            l5_sats=l5_sats,
            min_pts=MIN_ARC_POINTS,
        )
        self.first_time = None
        self.last_time = None
        self.records = []

    @property
    def dt_obs(self) -> float:
        return self.stream.dt_obs

    def _rh_hi(self) -> float:
        return min(25.0, round(400.0 / max(self.dt_obs, DECIMATE_SEC), 1))

    def row(self, when: float, sat: int, el: float, az: float, rate: float, signals) -> None:
        """Feed one SNR row (time_s, sat, el_deg, az_deg, el_rate, signals_dbhz)."""
        if self.first_time is None:
            self.first_time = when
        self.last_time = when
        _, closed = self.stream.push(when, sat, el, az, rate, signals)
        for ended in closed:
            self._close_pass(ended)

    def _close_pass(self, ended) -> None:
        if len(ended.time) < MIN_ARC_POINTS:
            return
        sat = ended.sat
        ts = np.asarray(ended.time, dtype=float)
        els = np.asarray(ended.elevation, dtype=float)
        azs = np.asarray(ended.azimuths, dtype=float)
        vs = np.asarray(ended.volts, dtype=float)
        rh_search = [1.0, self._rh_hi()]
        for bi, (e0, e1) in enumerate(MASK_BANDS):
            bm = (els >= e0) & (els <= e1)
            if int(bm.sum()) < MIN_ARC_POINTS or float(np.ptp(els[bm])) < MIN_SPAN_DEG:
                continue
            tb, eb, ab, vb = ts[bm], els[bm], azs[bm], vs[bm]
            az_mean = float(circular_mean_deg(ab))
            az_bin = int(az_mean // MASK_AZ_STEP) % MASK_N_AZ
            ang = np.radians(eb)
            sin_e = np.sin(ang)
            for slot, col in enumerate(SNR_COLUMNS):
                if self.stream.frequency(col, sat) is None:
                    continue
                seen = vb[:, slot] > 0.0
                if int(seen.sum()) < MIN_ARC_POINTS or float(np.ptp(eb[seen])) < MIN_SPAN_DEG:
                    continue
                fit = Polynomial.fit(eb[seen], vb[seen, slot], 3, domain=[e0, e1])
                det = vb[seen, slot] - fit(eb[seen])
                wn = self.stream.wavenumber(col, sat)
                h, pk = periodogram_height(det, wn * sin_e[seen], rh_search, step=0.02)
                mid_t = float(np.median(tb[seen]))
                rt = edot_factor_sec(eb[seen], tb[seen])
                self.records.append((bi, az_bin, mid_t, h, pk, rt))

    def finish(self) -> None:
        """Close any remaining open passes into records."""
        for ended in self.stream.flush():
            self._close_pass(ended)


def fit_mask(records: list, dt_obs: float = 30.0) -> dict | None:
    """Fit standard (rhlims, elvlims, azilims) from accumulated arc records."""
    if not records:
        return None
    eff_dt = max(float(dt_obs), DECIMATE_SEC)
    rh_hi = min(25.0, round(400.0 / eff_dt, 1))
    strong = [r for r in records if r[4] >= PEAK_TO_NOISE]
    if len(strong) < 12:
        return None

    t_all = np.array([r[2] for r in records])
    t0 = float(t_all.min())
    span_sec = max(float(t_all.max() - t0), 3600.0)
    span_days = span_sec / 86400.0

    t_s = np.array([r[2] for r in strong])
    h_s = np.array([r[3] for r in strong])
    rt_s = np.array([r[5] for r in strong])
    use_k1 = span_sec >= MIN_M2_K1_SPAN_SEC
    X_all = _tidal_design(t_s - t0, rt_s, include_k1=use_k1)
    min_inliers = max(12, min(20, int(0.10 * len(strong))))

    best_score = -1.0
    best_coef = None
    for h0 in np.arange(2.0, rh_hi - 0.5, 1.0):
        used = np.abs(h_s - h0) <= 4.5
        if used.sum() < min_inliers:
            continue
        coef = None
        for tol in (2.5, 1.0, 0.5, 0.35):
            if used.sum() < max(10, min_inliers - 4):
                coef = None
                break
            coef = np.linalg.lstsq(X_all[used], h_s[used], rcond=None)[0]
            resid = np.abs(h_s - X_all @ coef)
            used = resid <= tol
        if coef is None or used.sum() < min_inliers:
            continue
        amp = math.hypot(coef[1], coef[2]) + (math.hypot(coef[3], coef[4]) if use_k1 else 0.0)
        if amp < 0.15:
            continue
        resid_in = h_s[used] - X_all[used] @ coef
        var_tot = float(np.var(h_s[used]))
        r2 = 1.0 - float(np.var(resid_in)) / max(var_tot, 1e-6)
        if r2 < 0.45:
            continue
        score = float(used.sum()) * r2
        if score > best_score:
            best_score = score
            best_coef = coef

    if best_coef is not None:
        water_n = np.zeros((len(MASK_BANDS), MASK_N_AZ), dtype=int)
        clutter_n = np.zeros((len(MASK_BANDS), MASK_N_AZ), dtype=int)
        clutter_h_by_az: dict[int, list[float]] = {}
        for bi, az_bin, mid_t, h, pk, rt in strong:
            pred = float((_tidal_design(np.array([mid_t - t0]), np.array([rt]), include_k1=use_k1) @ best_coef)[0])
            err = abs(h - pred)
            if err <= 0.35:
                water_n[bi, az_bin] += 1
            elif err >= 0.6:
                clutter_n[bi, az_bin] += 1
                clutter_h_by_az.setdefault(az_bin, []).append(h)
        box = _select_box(water_n, clutter_n)
        if box is not None:
            elvlims, azilims = box
            t_grid = np.linspace(0.0, max(span_sec, 86400.0), 200)
            h_curve = _tidal_design(t_grid, np.zeros_like(t_grid), include_k1=use_k1) @ best_coef
            amp = math.hypot(best_coef[1], best_coef[2]) + (math.hypot(best_coef[3], best_coef[4]) if use_k1 else 0.0)
            margin_lo = max(1.0, 0.40 * amp)
            margin_hi = max(1.0, 0.45 * amp)
            h_min, h_max = float(h_curve.min()), float(h_curve.max())
            rh_lo = max(0.5, h_min - margin_lo)
            rh_hi_val = min(rh_hi, h_max + margin_hi)
            # Keep rhlims clear of observed low-height structure clutter and high-height harmonic/alias clutter
            kept_bins = set(_bins_in_runs([azilims[i:i + 2] for i in range(0, len(azilims), 2)]))
            low_clutter = [h for ai in kept_bins for h in clutter_h_by_az.get(ai, ()) if h < h_min - 0.5]
            if len(low_clutter) >= 5:
                clutter_top = float(np.percentile(low_clutter, 85)) + 0.3
                rh_lo = max(rh_lo, min(clutter_top, h_min - 0.5))
            high_clutter = [h for ai in kept_bins for h in clutter_h_by_az.get(ai, ()) if h > h_max + 0.5]
            if len(high_clutter) >= 5:
                clutter_bot = float(np.percentile(high_clutter, 15)) - 0.3
                rh_hi_val = min(rh_hi_val, max(clutter_bot, h_max + 0.8))
            rh_lo = round(rh_lo, 1)
            rh_hi_out = round(rh_hi_val, 1)
            return {
                'rhlims': [rh_lo, rh_hi_out],
                'elvlims': elvlims,
                'azilims': azilims,
                'auto_mask': {
                    'days': round(span_days, 2),
                    'dt_sec': round(float(dt_obs), 1),
                    'mean_rh_m': round(float(best_coef[0]), 2),
                    'tidal_amp_m': round(float(amp), 2),
                    'mode': 'tidal',
                },
            }

    # Fallback for micro-tidal / lake / river sites: height band with widest contiguous azimuth arc
    best_fb = (-1.0, None, None, None)
    for h0 in np.arange(2.0, rh_hi - 0.5, 0.5):
        water_n = np.zeros((len(MASK_BANDS), MASK_N_AZ), dtype=int)
        clutter_n = np.zeros((len(MASK_BANDS), MASK_N_AZ), dtype=int)
        inlier_h = []
        for bi, az_bin, _mid_t, h, _pk, _rt in strong:
            if abs(h - h0) <= 0.5:
                water_n[bi, az_bin] += 1
                inlier_h.append(h)
            else:
                clutter_n[bi, az_bin] += 1
        box = _select_box(water_n, clutter_n)
        if box is None:
            continue
        runs = [box[1][i:i + 2] for i in range(0, len(box[1]), 2)]
        widest = max((_run_width(r) for r in runs), default=0)
        score = float(widest) * float(water_n.sum())
        if score > best_fb[0]:
            best_fb = (score, box[0], box[1], float(np.median(inlier_h)))
    if best_fb[1] is None:
        return None
    h_med = best_fb[3]
    return {
        'rhlims': [max(0.5, round(h_med - 2.0, 1)), min(rh_hi, round(h_med + 2.0, 1))],
        'elvlims': best_fb[1],
        'azilims': best_fb[2],
        'auto_mask': {
            'days': round(span_days, 2),
            'dt_sec': round(float(dt_obs), 1),
            'mean_rh_m': round(h_med, 2),
            'tidal_amp_m': 0.0,
            'mode': 'static',
        },
    }


def mask_changed(old_cfg: dict | None, new_cfg: dict | None) -> bool:
    """True when an updated mask differs enough from the previous one to warrant a filter replay."""
    if old_cfg is None or new_cfg is None:
        return True
    if old_cfg.get('elvlims') != new_cfg.get('elvlims'):
        return True
    if old_cfg.get('azilims') != new_cfg.get('azilims'):
        return True
    old_rh, new_rh = old_cfg.get('rhlims'), new_cfg.get('rhlims')
    if old_rh is None or new_rh is None:
        return True
    return abs(old_rh[0] - new_rh[0]) > 0.35 or abs(old_rh[1] - new_rh[1]) > 0.35


def format_mask_summary(result: dict) -> str:
    """One-line human-readable summary of a discovered mask."""
    meta = result.get('auto_mask') or {}
    return (f"rhlims={result['rhlims']} elvlims={result['elvlims']} azilims={result['azilims']} "
            f"mode={meta.get('mode', '?')} mean_h={meta.get('mean_rh_m', '?')}m "
            f"amp={meta.get('tidal_amp_m', '?')}m")


def config_path(station: str, extension: str | None = None) -> Path:
    """Canonical path for a station's invsnr input JSON via FileManagement."""
    return FileManagement(station, 'invsnr_json', extension=extension or '').get_file_path(ensure_directory=False)


def read_config(station: str, required: bool = True, extension: str | None = None):
    """The station's invsnr input file, via FileManagement (canonical input/{station}/invsnr/)."""
    fm = FileManagement(station, 'invsnr_json', extension=extension or '')
    path, fmt = fm.find_invsnr_json()
    if fmt != 'new_format':
        config = json.loads(path.read_text())
        if len(config.get('azilims', [0, 360])) not in (2, 4):
            raise SystemExit(f'{path}: azilims holds one azimuth region or two')
        config.setdefault('azilims', [0, 360])
        return config
    if not required:
        return None
    raise SystemExit(f'no invsnr input file for {station}: make one with invsnr_input, at {path}')


def refraction_parameters(station: str, config: dict) -> tuple[float, float]:
    """Pressure in hPa and temperature in Celsius for gnssrefl's refraction correction, from its
    GPT2 grid as gnssir takes them, or a standard atmosphere when the grid cannot be read."""
    height = float(config.get('ht') or 0.0)
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            refr.readWrite_gpt2_1w(os.environ['REFL_CODE'], station, config['lat'], config['lon'])
            found = refr.gpt2_1w(station, 59580, math.radians(config['lat']), math.radians(config['lon']), height, 1)
        return float(found[0]), float(found[1])
    except (Exception, SystemExit):
        return 1013.25 * (1.0 - 2.2557e-5 * height) ** 5.2568, 15.0 - 0.0065 * height


def snr_file(station: str, day: datetime.date, snr_type: int = 66) -> Path | None:
    """A day's SNR file via FileManagement: stream2snr's real-time file first, then finished ones."""
    fm = FileManagement(station, 'snr_file', day.year, day.timetuple().tm_yday, snr_type=snr_type)
    for source in ('rt', 'final'):
        path, found = fm.find_snr_file(gzip=None, snr_source=source)
        if found:
            return path
    return None


def resolve_station_coords(station: str, existing: dict | None = None, query_unr: bool = True) -> dict:
    """Populate missing lat/lon/ht from station gnssir JSON and optionally the UNR database."""
    out = dict(existing) if isinstance(existing, dict) else {}
    if 'lat' in out and 'lon' in out:
        return out
    json_path, fmt = FileManagement(station, 'make_json').find_json_file()
    if fmt != 'new_format' and json_path.is_file():
        try:
            st_doc = json.loads(json_path.read_text())
            for key in ('lat', 'lon', 'ht'):
                if key in st_doc and key not in out:
                    out[key] = st_doc[key]
        except Exception:
            pass
    if query_unr and ('lat' not in out or 'lon' not in out):
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                lat, lon, ht = g.queryUNR_modern(station)
            if lat != 0 or lon != 0:
                out.setdefault('lat', float(lat))
                out.setdefault('lon', float(lon))
                out.setdefault('ht', float(ht))
        except Exception:
            pass
    return out


def write_mask_config(station: str, mask_result: dict, base_config: dict | None = None,
                      end_day: datetime.date | None = None, extension: str | None = None) -> dict:
    """Write a standard gnssrefl invsnr input JSON at ``input/{station}/invsnr/`` with the discovered limits."""
    path = config_path(station, extension=extension)
    existing = dict(base_config) if isinstance(base_config, dict) else (
        read_config(station, required=False, extension=extension) or {}
    )
    existing = resolve_station_coords(station, existing, query_unr=True)
    merged = {
        'station': station,
        'lat': float(existing.get('lat', 0.0)),
        'lon': float(existing.get('lon', 0.0)),
        'ht': float(existing.get('ht', 0.0)),
        'rhlims': mask_result['rhlims'],
        'elvlims': mask_result['elvlims'],
        'azilims': mask_result['azilims'],
        'knot_space': float(existing.get('knot_space', 2.0)),
        'threedays': bool(existing.get('threedays', False)),
        'pktnlim': float(existing.get('pktnlim', PEAK_TO_NOISE)),
        'precision': float(existing.get('precision', 0.005)),
        'l2c_only': bool(existing.get('l2c_only', False)),
        'auto_mask': dict(mask_result['auto_mask']),
    }
    if end_day is not None:
        merged['auto_mask']['to'] = end_day.isoformat()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(merged, indent=2) + '\n')
    os.replace(tmp, path)
    return merged


def _latest_snr_day(station: str, snr_type: int = 66) -> datetime.date | None:
    """Latest calendar date with an SNR file on disk for ``station``, or None."""
    root = Path(os.environ['REFL_CODE'])
    best = None
    for year_dir in sorted(root.glob('[0-9][0-9][0-9][0-9]'), reverse=True):
        snr_dir = year_dir / 'snr' / station
        if not snr_dir.is_dir():
            continue
        year = int(year_dir.name)
        for path in snr_dir.iterdir():
            name = path.name
            if not name.startswith(station) or f'.snr{snr_type}' not in name:
                continue
            try:
                doy = int(name[len(station):len(station) + 3])
                day = datetime.date(year, 1, 1) + datetime.timedelta(days=doy - 1)
            except (ValueError, OverflowError):
                continue
            if best is None or day > best:
                best = day
        if best is not None:
            return best
    return None


def find_snr_days(station: str, end_day: datetime.date | None = None,
                  ndays: int = 7, snr_type: int = 66) -> list[tuple[datetime.date, Path]]:
    """Up to ``ndays`` available SNR files walking backward from ``end_day`` within max(2*ndays, 14) days."""
    if end_day is None:
        end_day = _latest_snr_day(station, snr_type)
    if end_day is None:
        return []
    lookback = max(2 * int(ndays), 14)
    found = []
    for offset in range(lookback):
        day = end_day - datetime.timedelta(days=offset)
        path = snr_file(station, day, snr_type)
        if path is not None:
            found.append((day, path))
            if len(found) >= ndays:
                break
    found.reverse()
    return found


def discover_mask(station: str, ndays: int = 7, end_day: datetime.date | None = None,
                  snr_type: int = 66, base_config: dict | None = None,
                  extension: str | None = None) -> dict | None:
    """Scan up to ``ndays`` SNR files on disk and return ``{rhlims, elvlims, azilims, auto_mask}`` without writing files."""
    station = station.lower()
    days = find_snr_days(station, end_day=end_day, ndays=ndays, snr_type=snr_type)
    if not days:
        return None
    cfg = dict(base_config) if isinstance(base_config, dict) else (
        read_config(station, required=False, extension=extension) or {}
    )
    cfg = resolve_station_coords(station, cfg, query_unr=False)
    pressure, temperature = (refraction_parameters(station, cfg)
                             if 'lat' in cfg and 'lon' in cfg else (1013.25, 15.0))
    first_day = days[0][0]
    l2c, l5 = g.l2c_l5_list(first_day.year, first_day.timetuple().tm_yday)
    acc = MaskAccumulator(pressure, temperature, {int(x) for x in l2c}, {int(x) for x in l5})
    for day, path in days:
        midnight = datetime.datetime(day.year, day.month, day.day, tzinfo=datetime.timezone.utc).timestamp()
        opener = gzip.open if path.suffix == '.gz' else open
        with opener(path, 'rt', encoding='utf-8', errors='replace') as fh:
            for row in parse_snr_lines(fh, midnight=midnight):
                acc.row(*row)
    acc.finish()
    if acc.first_time is None or acc.last_time - acc.first_time < 18 * 3600.0:
        return None
    result = fit_mask(acc.records, acc.dt_obs)
    if result is None:
        return None
    result['auto_mask']['from'] = days[0][0].isoformat()
    result['auto_mask']['to'] = days[-1][0].isoformat()
    result['auto_mask']['files'] = len(days)
    return result


def discover_mask_from_disk(station: str, ndays: int = 7, end_day: datetime.date | None = None,
                            snr_type: int = 66, base_config: dict | None = None,
                            extension: str | None = None) -> dict | None:
    """Scan up to ``ndays`` SNR files on disk, fit (rhlims, elvlims, azilims), and write ``<station>.inv.json``."""
    result = discover_mask(station, ndays=ndays, end_day=end_day, snr_type=snr_type,
                           base_config=base_config, extension=extension)
    if result is None:
        return None
    end_date = datetime.date.fromisoformat(result['auto_mask']['to'])
    return write_mask_config(station, result, base_config=base_config, end_day=end_date, extension=extension)


# -- standalone read-only CLI --------------------------------------------------

def format_cli_report(station: str, result: dict) -> str:
    """Format a discovered mask and suggested input commands for terminal display."""
    meta = result.get('auto_mask') or {}
    rh = result['rhlims']
    elv = result['elvlims']
    az = result['azilims']
    gnssir_rh = to_gnssir_rhlims(rh)
    gnssir_az = to_gnssir_azlist(az)
    az_str = ' '.join(str(x) for x in az)
    gnssir_az_str = ' '.join(str(x) for x in gnssir_az)

    span = ''
    if 'from' in meta and 'to' in meta:
        span = f", {meta['from']} to {meta['to']}"
    files = meta.get('files', meta.get('days', '?'))
    lines = [
        f"Station: {station} ({files} SNR days{span}, dt={meta.get('dt_sec', '?')}s)",
        f"Mode:    {meta.get('mode', '?')} (mean RH = {meta.get('mean_rh_m', '?')} m, "
        f"tidal amplitude = {meta.get('tidal_amp_m', '?')} m)",
        f"rhlims:  {rh}",
        f"elvlims: {elv}",
        f"azilims: {az}",
        "",
        "Suggested commands (approximate mask; check manually for best results):",
        f"  invsnr_input {station} -h1 {rh[0]} -h2 {rh[1]} -e1 {elv[0]} -e2 {elv[1]} -azlist {az_str}",
        f"  gnssir_input {station} -h1 {gnssir_rh[0]} -h2 {gnssir_rh[1]} -e1 {elv[0]} -e2 {elv[1]} -azlist2 {gnssir_az_str}",
    ]
    return '\n'.join(lines)


def parse_arguments(argv=None):
    parser = argparse.ArgumentParser(
        description='Automatic detection of approximate water-level azimuth, elevation, and RH masks from SNR files (check manually for best results)'
    )
    parser.add_argument('station', help='station name (4 characters, lowercase)', type=str)
    parser.add_argument('-days', default=7, type=int, help='number of recent SNR days on disk to scan (default 7)')
    parser.add_argument('-to', default=None, type=str, help='end date YYYY-MM-DD (inclusive; default latest SNR day)')
    parser.add_argument('-snr', default=66, type=int, help='SNR file type (default 66)')
    parser.add_argument('-json', dest='as_json', action='store_true', help='print the discovered mask as JSON')
    return parser.parse_args(argv).__dict__


def auto_mask(station: str, days: int = 7, to: str | None = None, snr: int = 66, as_json: bool = False):
    """Discover and print a station's water-level mask without modifying any files on disk."""
    station = station.lower()
    if 'REFL_CODE' not in os.environ:
        print('The REFL_CODE environment variable must be set. Exiting.')
        sys.exit(1)
    end_day = datetime.date.fromisoformat(to) if to else None
    result = discover_mask(station, ndays=days, end_day=end_day, snr_type=snr)
    if result is None:
        print(f'auto_mask {station}: could not determine a mask from SNR files on disk.')
        sys.exit(1)
    if as_json:
        print(json.dumps(result, indent=2))
    else:
        print(format_cli_report(station, result))
    return result


def main(argv=None):
    args = parse_arguments(argv)
    auto_mask(**args)


if __name__ == '__main__':
    main()
