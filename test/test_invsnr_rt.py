import datetime
import gzip
import json
import math

import numpy as np
import pytest

import gnssrefl.auto_mask as am
import gnssrefl.gnss_frequencies as gf
import gnssrefl.gps as g
import gnssrefl.invsnr_rt as rt
from gnssrefl.read_snr_files import SnrTailer, parse_snr_lines
from gnssrefl.utils import FileManagement, ProcessLock

UTC = datetime.timezone.utc


def _synthetic_tide(t, mean_h=6.0, amp_m2=1.2, amp_k1=0.35, phase_m2=0.4, phase_k1=1.1):
    """Smooth tidal reflector height h(t) and its derivative dh/dt (m/s)."""
    h = (mean_h
         + amp_m2 * np.cos(am.W_M2 * t + phase_m2)
         + amp_k1 * np.cos(am.W_K1 * t + phase_k1))
    dhdt = (-amp_m2 * am.W_M2 * np.sin(am.W_M2 * t + phase_m2)
            - amp_k1 * am.W_K1 * np.sin(am.W_K1 * t + phase_k1))
    return h, dhdt


def _synth_snr_dbhz(el_deg, h, wn, direct_v=400.0, amp=45.0, phi=0.7, damping=1e-3):
    """Forward SNR model in dB-Hz: polynomial direct trend + damped reflection sinusoid."""
    sin_e = np.sin(np.radians(el_deg))
    direct = direct_v * (0.65 + 0.025 * el_deg - 0.0002 * el_deg ** 2)
    scale = wn * sin_e
    refl = amp * np.sin(2.0 * h * scale + phi) * np.exp(-4.0 * damping * scale * scale)
    volts = np.maximum(direct + refl, 1.0)
    return 20.0 * np.log10(volts)


def _generate_synthetic_stream(t0, duration_sec, dt=30.0, water_az=(90.0, 250.0),
                               clutter_az=None, clutter_h=1.8, mean_h=6.0, amp_m2=1.2, amp_k1=0.35):
    """Generate time-ordered synthetic SNR rows for rising/setting GPS satellites."""
    wn_l1 = 2.0 * math.pi / gf.get_wavelength(1, 1)
    wn_l2 = 2.0 * math.pi / gf.get_wavelength(20, 1)
    passes = []
    n_passes = int(duration_sec / 900.0) + 4
    rng = np.random.default_rng(42)
    for idx in range(n_passes):
        start_t = t0 + idx * 900.0 - 900.0
        dur = 2100.0  # 35-minute pass from 5 to 25 deg
        sat = 1 + (idx % 12)
        rising = (idx % 2 == 0)
        if clutter_az is not None and idx % 3 == 0:
            az = float(rng.uniform(clutter_az[0], clutter_az[1]))
            is_clutter = True
        else:
            az = float(water_az[0] + ((idx * 37) % int(water_az[1] - water_az[0])))
            is_clutter = False
        passes.append((start_t, dur, sat, rising, az, is_clutter))

    rows = []
    t = t0
    while t <= t0 + duration_sec:
        h_water, _ = _synthetic_tide(t - t0, mean_h=mean_h, amp_m2=amp_m2, amp_k1=amp_k1)
        for start_t, dur, sat, rising, az, is_clutter in passes:
            if not (start_t <= t <= start_t + dur):
                continue
            frac = (t - start_t) / dur
            el = (5.0 + 20.0 * frac) if rising else (25.0 - 20.0 * frac)
            rate = (20.0 / dur) if rising else (-20.0 / dur)
            h_eff = clutter_h if is_clutter else float(h_water)
            s1 = float(_synth_snr_dbhz(el, h_eff, wn_l1, amp=50.0, phi=0.5))
            s2 = float(_synth_snr_dbhz(el, h_eff, wn_l2, amp=35.0, phi=-0.4))
            # SNR file order: S6, S1, S2, S5, S7, S8
            rows.append((t, sat, el, az, rate, [0.0, s1, s2, 0.0, 0.0, 0.0]))
        t += dt
    return rows


# --- Filter & B-spline --------------------------------------------------------

def test_filter_linear_init_and_rate():
    t0 = 1_700_000_400.0
    rate = 0.0002  # 0.72 m/hr
    flt = rt.Filter(t0, height=5.5, rate=rate)

    for offset in (0.0, 1200.0, -1800.0):
        h, sigma = flt.height(t0 + offset)
        assert h == pytest.approx(5.5 + rate * offset, abs=1e-9)
        assert sigma > 0.0
        assert flt.rate(t0 + offset) == pytest.approx(rate, abs=1e-12)


def test_filter_node_exchange_scales_variance_and_archives_final():
    t0 = rt.NODE_SPACING_SEC * 100.0 + 100.0
    flt = rt.Filter(t0, height=4.0, rate=0.0)
    flt.x[2] = 4.0
    flt.x[3] = 5.0  # 1 m step
    old_var = float(flt.P[3, 3])
    old_oldest = float(flt.x[0])

    flt.predict(t0 + rt.NODE_SPACING_SEC)
    assert flt.node == 101
    assert flt.final[97] == pytest.approx(old_oldest)
    expected_added = rt.NODE_VARIANCE + (rt.NODE_STEP_SCALE * 1.0) ** 2
    assert flt.P[3, 3] == pytest.approx(old_var + rt.SPLINE_NOISE * rt.NODE_SPACING_SEC + expected_added, rel=1e-6)


def test_filter_update_converges_and_gates_outliers():
    t0 = 1_700_000_000.0
    true_h = 6.05
    wn = 2.0 * math.pi / gf.get_wavelength(1, 1)
    flt = rt.Filter(t0, height=6.0)
    flt.add_signal((0, 1), amplitude=40.0, phase=0.5)

    els = np.linspace(6.0, 22.0, 8)
    sin_e = np.sin(np.radians(els))
    scale = wn * sin_e
    obs = 40.0 * np.sin(2.0 * true_h * scale + 0.5) * np.exp(-4.0 * 1e-3 * scale * scale)
    idx = np.zeros(len(els), dtype=int)
    wns = np.full(len(els), wn)
    noise = np.full(len(els), 4.0)

    for step in range(1, 15):
        left, kept = flt.update(t0 + step * 30.0, idx, wns, sin_e, obs, noise)
        assert kept.all()
        assert np.all(np.isfinite(left))

    est_h, _ = flt.height(t0 + 14 * 30.0)
    assert abs(est_h - true_h) < 0.01
    assert flt.x[4] >= 0.0

    # Gross outlier must be gated out while clean observations are kept
    obs_bad = obs.copy()
    obs_bad[0] += 5000.0
    _, kept_bad = flt.update(t0 + 15 * 30.0, idx, wns, sin_e, obs_bad, noise)
    assert not kept_bad[0]
    assert kept_bad[1:].all()


def test_filter_state_roundtrip():
    t0 = 1_700_000_500.0
    flt = rt.Filter(t0, height=7.1, rate=-1e-4)
    flt.add_signal((0, 1), 35.0, 0.3)
    flt.x[4] = 0.0025
    flt._record_damping(t0 + 120.0)
    flt.x[4] = 0.0040
    flt._record_damping(t0 + 240.0)
    flt.predict(t0 + 2 * rt.NODE_SPACING_SEC)

    saved = flt.state()
    restored = rt.Filter.restore(saved)
    assert restored.node == flt.node
    assert restored.signals == flt.signals
    assert restored.final == flt.final
    assert np.allclose(restored.x, flt.x)
    assert np.allclose(restored.P, flt.P)
    assert restored.height(t0 + 2 * rt.NODE_SPACING_SEC) == pytest.approx(flt.height(t0 + 2 * rt.NODE_SPACING_SEC))
    assert restored.damping(t0 + 120.0) == pytest.approx(0.0025)
    assert restored.damping(t0 + 240.0) == pytest.approx(0.0040)

    # Legacy state without damping_history falls back cleanly to current x[4]
    legacy = dict(saved)
    legacy.pop('damping_history')
    restored_legacy = rt.Filter.restore(legacy)
    assert restored_legacy.damping(t0 + 120.0) == pytest.approx(0.0040)


def test_filter_damping_history_time_aligned_and_pruned(tmp_path):
    t0 = datetime.datetime(2026, 6, 1, 0, 0, tzinfo=UTC).timestamp()
    flt = rt.Filter(t0, height=5.0)

    # Record distinct damping values at t0, t0+1h, t0+2h, t0+3h
    for hour, val in ((0, 0.0010), (1, 0.0025), (2, 0.0040), (3, 0.0080)):
        t = t0 + hour * 3600.0
        flt.predict(t)
        flt.x[4] = val
        flt._record_damping(t)

    # Querying historical times returns the causal damping at that time, not the latest 0.0080
    assert flt.damping(t0) == pytest.approx(0.0010)
    assert flt.damping(t0 + 1800.0) == pytest.approx(0.0010)
    assert flt.damping(t0 + 3600.0) == pytest.approx(0.0025)
    assert flt.damping(t0 + 7200.0) == pytest.approx(0.0040)
    assert flt.damping(t0 + 3 * 3600.0) == pytest.approx(0.0080)
    # Before filter start falls back to earliest recorded value
    assert flt.damping(t0 - 1800.0) == pytest.approx(0.0010)

    # Output writes time-aligned damping to both nowcast and 2hr_lag
    class _FilterEstimator:
        def __init__(self, f):
            self.filter = f

        def height(self, when):
            return self.filter.height(when)

        def damping(self, when):
            return self.filter.damping(when)

    out = rt.Output(tmp_path, 'spby', interval=3600.0, lag=7200.0, overwrite=True)
    try:
        out.write(_FilterEstimator(flt), t0 + 3 * 3600.0)
    finally:
        out.close()
    now_rows = [ln.split() for ln in (tmp_path / '2026' / '152_nowcast.txt').read_text().splitlines()
                if not ln.startswith('%')]
    lag_rows = [ln.split() for ln in (tmp_path / '2026' / '152_2hr_lag.txt').read_text().splitlines()
                if not ln.startswith('%')]
    # At 03:00Z, nowcast logs 0.00800 while 2hr_lag (01:00Z) logs 0.00250
    assert float(now_rows[-1][3]) == pytest.approx(0.0080, abs=1e-5)
    lag_01 = [r for r in lag_rows if r[0] == '2026-06-01T01:00:00Z']
    assert len(lag_01) == 1
    assert float(lag_01[0][3]) == pytest.approx(0.0025, abs=1e-5)

    # Advancing well past 40 node spacings prunes old damping history
    flt.predict(t0 + 50 * rt.NODE_SPACING_SEC)
    assert flt._damping_t[0] >= t0 + 3 * 3600.0


# --- Estimator ----------------------------------------------------------------

def test_estimator_in_azimuth_regions():
    est = rt.Estimator('test', [1, 10], [5, 25], [130, 270])
    assert est.in_azimuth(130.0)
    assert est.in_azimuth(200.0)
    assert not est.in_azimuth(50.0)

    est_north = rt.Estimator('test', [1, 10], [5, 25], [340, 170])
    assert est_north.in_azimuth(355.0)
    assert est_north.in_azimuth(10.0)
    assert est_north.in_azimuth(170.0)
    assert not est_north.in_azimuth(250.0)

    est_two = rt.Estimator('test', [1, 10], [5, 25], [70, 170, 200, 260])
    assert est_two.in_azimuth(100.0)
    assert est_two.in_azimuth(220.0)
    assert not est_two.in_azimuth(185.0)
    assert not est_two.in_azimuth(300.0)


def test_estimator_decimates_high_rate_stream():
    est = rt.Estimator('test', [2, 12], [5, 25], [0, 360], l2c_sats={1}, l5_sats=set())
    t0 = 1_700_000_000.0
    for sec in range(25):
        est.row(t0 + sec, 1, 10.0 + 0.01 * sec, 150.0, 0.01, [0.0, 45.0, 0.0, 0.0, 0.0, 0.0])
    assert est.stream.rows == 25
    # Kept epochs at t=0, 10, 20 -> 3 kept, 22 decimated
    assert est.stream.rows_decimated == 22


def test_estimator_tracks_synthetic_tide_and_restores():
    t0 = 1_700_000_000.0
    rows = _generate_synthetic_stream(t0, duration_sec=10 * 3600.0, dt=30.0, water_az=(90.0, 250.0))
    l2c = set(range(1, 33))
    est = rt.Estimator('test', [2.0, 12.0], [5.0, 25.0], [90.0, 250.0], l2c_sats=l2c, l5_sats=set())

    errors_live = []
    errors_lag = []
    mid = len(rows) // 2
    for i, row in enumerate(rows):
        est.row(*row)
        if i == mid:
            saved = est.state()
            est = rt.Estimator('test', [2.0, 12.0], [5.0, 25.0], [90.0, 250.0], l2c_sats=l2c, l5_sats=set())
            est.restore(saved)
        if row[0] - t0 >= 5 * 3600.0 and int(row[0] - t0) % 600 == 0:
            live = est.height(row[0])
            lag = est.height(row[0] - rt.NODE_SPACING_SEC)
            if live is not None:
                h_true, _ = _synthetic_tide(row[0] - t0)
                errors_live.append(live[0] - float(h_true))
            if lag is not None:
                h_true_lag, _ = _synthetic_tide(row[0] - rt.NODE_SPACING_SEC - t0)
                errors_lag.append(lag[0] - float(h_true_lag))

    assert est.filter is not None
    assert est.restarts == 0
    assert len(errors_live) > 10
    assert float(np.sqrt(np.mean(np.square(errors_live)))) < 0.15
    assert float(np.sqrt(np.mean(np.square(errors_lag)))) < 0.10


# --- Output, follow, SnrTailer, CLI, AutoMaskController -----------------------

def test_follow_and_output_replay_day_file(tmp_path, monkeypatch):
    monkeypatch.setenv('REFL_CODE', str(tmp_path))
    day = datetime.date(2025, 6, 1)
    midnight = datetime.datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp()
    rows = _generate_synthetic_stream(midnight, duration_sec=6 * 3600.0, dt=30.0, water_az=(90.0, 250.0))

    snr_dir = tmp_path / '2025' / 'snr' / 'abcd'
    snr_dir.mkdir(parents=True)
    snr_path = snr_dir / f'abcd{day:%j}0.25.snr66.gz'
    lines = []
    for when, sat, el, az, rate, sigs in rows:
        sod = when - midnight
        lines.append(
            f'{sat:3d} {el:9.4f} {az:9.4f} {sod:9.1f} {rate:9.5f} '
            + ' '.join(f'{v:7.2f}' for v in sigs) + '\n'
        )
    snr_path.write_bytes(gzip.compress(''.join(lines).encode('utf-8')))

    est = rt.Estimator('abcd', [2.0, 12.0], [5.0, 25.0], [90.0, 250.0],
                       l2c_sats=set(range(1, 33)), l5_sats=set())
    out_dir = tmp_path / 'out'
    out = rt.Output(out_dir, 'abcd', interval=600.0, lag=7200.0)
    try:
        rt.follow('abcd', est, out, day, stop=day, snr_type=66)
    finally:
        out.close()

    nowcast_path = out_dir / '2025' / f'{day:%j}_nowcast.txt'
    lag_path = out_dir / '2025' / f'{day:%j}_2hr_lag.txt'
    nowcast_raw = nowcast_path.read_text().splitlines()
    lag_raw = lag_path.read_text().splitlines()
    assert nowcast_raw[0] == '% abcd invsnr_rt nowcast'
    assert lag_raw[0] == '% abcd invsnr_rt 2hr_lag'
    assert 'damping' in nowcast_raw[1]
    assert 'damping' in lag_raw[1]
    nowcast_lines = [ln for ln in nowcast_raw if not ln.startswith('%')]
    lag_lines = [ln for ln in lag_raw if not ln.startswith('%')]
    assert len(nowcast_lines) > 10
    assert len(lag_lines) > 5
    # Verify column format: ISO-8601 UTC datetime (Z), MJD, RH_m, damping (4 fields)
    fields = nowcast_lines[-1].split()
    assert len(fields) == 4
    assert fields[0].endswith('Z') and 'T' in fields[0]
    assert float(fields[3]) >= 0.0
    lag_fields = lag_lines[-1].split()
    assert len(lag_fields) == 4
    assert float(lag_fields[3]) >= 0.0

    # Restarting in live (append) mode over the same timestamps must not append duplicates
    out2 = rt.Output(out_dir, 'abcd', interval=600.0, lag=7200.0, overwrite=False)
    try:
        out2.write(est, est.newest)
    finally:
        out2.close()
    assert [ln for ln in nowcast_path.read_text().splitlines() if not ln.startswith('%')] == nowcast_lines


def test_output_splits_files_across_utc_midnight(tmp_path):
    # Cross 2025-12-31 (DOY 365) -> 2026-01-01 (DOY 001): nowcast rolls to 2026/001 while 2hr_lag stays on 2025/365
    midnight_2026 = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=UTC).timestamp()

    class _StubEstimator:
        def height(self, when):
            return (4.5, 0.05)

        def damping(self, when):
            return 0.00125

    out = rt.Output(tmp_path, 'spby', interval=1800.0, lag=7200.0, overwrite=True)
    try:
        out.write(_StubEstimator(), midnight_2026 - 1800.0)  # 23:30 UTC Dec 31
        out.write(_StubEstimator(), midnight_2026 + 1800.0)  # 00:00 & 00:30 UTC Jan 1
        out.write(_StubEstimator(), midnight_2026 + 7200.0)  # 02:00 UTC Jan 1 (2hr_lag hits 00:00 Jan 1)
    finally:
        out.close()

    assert (tmp_path / '2025' / '365_nowcast.txt').is_file()
    assert (tmp_path / '2026' / '001_nowcast.txt').is_file()
    assert (tmp_path / '2025' / '365_2hr_lag.txt').is_file()
    assert (tmp_path / '2026' / '001_2hr_lag.txt').is_file()
    lag_2026 = [ln for ln in (tmp_path / '2026' / '001_2hr_lag.txt').read_text().splitlines() if not ln.startswith('%')]
    assert lag_2026[0].startswith('2026-01-01T00:00:00Z')


def test_output_echo_since_suppresses_pre_run_prints(tmp_path, capsys):
    t0 = datetime.datetime(2026, 12, 4, 7, 0, tzinfo=UTC).timestamp()

    class _StubEstimator:
        def height(self, when):
            return (4.4, 0.02)

        def damping(self, when):
            return 0.00125

    out = rt.Output(tmp_path, 'spby', interval=60.0, lag=7200.0,
                    min_time=t0, echo=True, echo_since=t0 + 180.0)
    try:
        out.write(_StubEstimator(), t0)
        out.write(_StubEstimator(), t0 + 240.0)
    finally:
        out.close()

    # All 5 minutes (07:00..07:04) written to disk, but only >= 07:03 printed
    written = [ln for ln in (tmp_path / '2026' / '338_nowcast.txt').read_text().splitlines() if not ln.startswith('%')]
    assert len(written) == 5
    printed = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert len(printed) == 2
    assert '2026-12-04T07:03:00Z' in printed[0]
    assert '2026-12-04T07:04:00Z' in printed[1]
    assert '±' not in printed[0]


def test_gps_utc_offset_and_follow_applies_leap_seconds(tmp_path, monkeypatch):
    monkeypatch.setenv('REFL_CODE', str(tmp_path))
    # Verify both packaged leapseconds.txt and built-in fallback (non-editable wheel install)
    for fake_file in (rt.__file__, str(tmp_path / 'no_pkg_dir' / 'invsnr_rt.py')):
        monkeypatch.setattr(rt, '__file__', fake_file)
        assert rt.gps_utc_offset(datetime.date(1980, 6, 1)) == 0
        assert rt.gps_utc_offset(datetime.date(2016, 12, 31)) == 17
        assert rt.gps_utc_offset(datetime.date(2017, 1, 1)) == 18
        assert rt.gps_utc_offset(datetime.date(2026, 12, 4)) == 18

    # Write a single SNR row at 07:16:18 GPST (26178.0 s) and verify follow feeds 07:16:00 UTC
    day = datetime.date(2026, 12, 4)
    snr_dir = tmp_path / '2026' / 'snr' / 'abcd'
    snr_dir.mkdir(parents=True)
    (snr_dir / f'abcd{day:%j}0.26.snr66').write_text(
        '  1  12.0  150.0  26178.0  0.01  0.0  45.0  0.0  0.0  0.0  0.0\n'
    )
    seen = []

    class _CaptureEstimator:
        newest = float('-inf')

        def set_l2c_l5(self, l2c, l5):
            pass

        def advance(self, when):
            self.newest = max(self.newest, when)

        def row(self, when, *rest):
            seen.append(when)
            self.newest = when

        def height(self, when):
            return None

    out = rt.Output(tmp_path / 'out', 'abcd', interval=60.0, lag=7200.0)
    try:
        rt.follow('abcd', _CaptureEstimator(), out, day, stop=day, snr_type=66)
    finally:
        out.close()
    expected_utc = datetime.datetime(2026, 12, 4, 7, 16, 0, tzinfo=UTC).timestamp()
    assert seen == [pytest.approx(expected_utc)]


def test_parse_arguments_defaults_and_overrides():
    defaults = rt.parse_arguments(['spby'])
    assert defaults['start'] is None
    assert defaults['end'] is None
    assert defaults['bootstrap'] == 0
    assert defaults['interval'] == 60.0

    args = rt.parse_arguments(['spby', '-start', '2025-12-28', '-end', '2026-01-05', '-bootstrap', '3',
                               '-auto_mask', 'false', '-lag', '1.5', '-interval', '600'])
    assert args['station'] == 'spby'
    assert args['start'] == '2025-12-28'
    assert args['end'] == '2026-01-05'
    assert args['bootstrap'] == 3
    assert args['auto_mask'] == 'false'
    assert args['lag'] == 1.5
    assert args['interval'] == 600.0


def test_auto_mask_controller_stages_and_restore(tmp_path, monkeypatch):
    monkeypatch.setenv('REFL_CODE', str(tmp_path))
    monkeypatch.setattr(g, 'queryUNR_modern', lambda station: (0.0, 0.0, 0.0))
    ctl = rt.AutoMaskController('abcd', {}, 1013.25, 15.0, set(range(1, 33)), set(), write_config=True)
    est = rt.Estimator('abcd', [0.5, 25.0], [5, 25], [0, 360], provisional=True)

    t0 = 1_700_000_000.0
    ctl.start_time = t0
    rng = np.random.default_rng(19)
    for step in range(320):
        t = t0 + step * 500.0
        h, dhdt = _synthetic_tide(t - t0, mean_h=8.0, amp_m2=1.0, amp_k1=0.25)
        rt_val = 220.0 if step % 2 == 0 else -220.0
        ctl.accumulator.records.append((step % 3, 12 + (step % 12), t, float(h + dhdt * rt_val + rng.normal(0, 0.04)), 6.0, rt_val))

    # Stage 0 -> 1 at 24 h
    est, up1 = ctl.maybe_upgrade(t0 + rt.STAGE_1D_SEC + 10.0, est)
    assert ctl.stage == 1
    assert up1 is not None
    assert not est.provisional
    assert est.azilims == up1['azilims']

    # State roundtrip while still active
    saved = ctl.state()
    ctl2 = rt.AutoMaskController('abcd', {}, 1013.25, 15.0, set(range(1, 33)), set(), write_config=False)
    ctl2.restore(saved)
    assert ctl2.stage == 1
    assert ctl2.current_mask == up1

    # Stage 1 -> 2 at 48 h, then 2 -> 3 at 7 d completes controller and clears buffers
    est, _ = ctl.maybe_upgrade(t0 + rt.STAGE_2D_SEC + 10.0, est)
    assert ctl.stage == 2
    est, _ = ctl.maybe_upgrade(t0 + rt.STAGE_7D_SEC + 10.0, est)
    assert ctl.done
    assert ctl.accumulator is None
    assert len(ctl.ring) == 0


def test_invsnr_rt_cli_end_to_end_with_on_disk_auto_mask(tmp_path, monkeypatch):
    monkeypatch.setenv('REFL_CODE', str(tmp_path))
    st_dir = tmp_path / 'input' / 'abcd'
    st_dir.mkdir(parents=True)
    (st_dir / 'abcd.json').write_text(json.dumps({'lat': -42.5, 'lon': 147.9, 'ht': 12.3}))

    # Write 2 prior days (DOY 152-153) for auto_mask + 1 replay day (DOY 154)
    day0 = datetime.date(2025, 6, 1)  # DOY 152
    t0 = datetime.datetime(day0.year, day0.month, day0.day, tzinfo=UTC).timestamp()
    rows = _generate_synthetic_stream(
        t0, duration_sec=56 * 3600.0, dt=30.0,
        water_az=(100.0, 240.0), clutter_az=(0.0, 80.0), clutter_h=1.8,
        mean_h=7.5, amp_m2=1.1, amp_k1=0.3,
    )
    snr_dir = tmp_path / '2025' / 'snr' / 'abcd'
    snr_dir.mkdir(parents=True)
    for d_off in (0, 1, 2):
        day = day0 + datetime.timedelta(days=d_off)
        mid = t0 + d_off * 86400.0
        day_rows = [r for r in rows if mid <= r[0] < mid + 86400.0]
        text = ''.join(
            f'{sat:3d} {el:9.4f} {az:9.4f} {when - mid:9.1f} {rate:9.5f} '
            + ' '.join(f'{v:7.2f}' for v in sigs) + '\n'
            for when, sat, el, az, rate, sigs in day_rows
        )
        (snr_dir / f'abcd{day:%j}0.25.snr66').write_text(text)

    # Replay DOY 154 (2025-06-03) with -bootstrap 2: warms up silently on Jun 1-2 (DOY 152-153),
    # writing output files ONLY for Jun 3 (DOY 154) starting right at 00:00:00Z!
    rt.main(['abcd', '-start', '2025-06-03', '-end', '2025-06-03', '-bootstrap', '2', '-interval', '600'])

    assert (tmp_path / 'input' / 'abcd' / 'invsnr' / 'abcd.inv.json').is_file()
    out_dir = tmp_path / 'Files' / 'abcd' / 'invsnr_rt' / '2025'
    assert not (out_dir / '152_nowcast.txt').exists()
    assert not (out_dir / '153_nowcast.txt').exists()
    assert not (out_dir / '153_2hr_lag.txt').exists()
    nowcast_lines = [ln for ln in (out_dir / '154_nowcast.txt').read_text().splitlines() if not ln.startswith('%')]
    lag_lines = [ln for ln in (out_dir / '154_2hr_lag.txt').read_text().splitlines() if not ln.startswith('%')]
    assert len(nowcast_lines) > 10
    assert len(lag_lines) > 5
    # Because bootstrap warmed up the filter on Jun 1-2, output starts cleanly at 00:00:00Z of Jun 3
    assert nowcast_lines[0].startswith('2025-06-03T00:00:00Z')
    assert lag_lines[0].startswith('2025-06-03T00:00:00Z')


def test_file_management_invsnr_rt_dir(tmp_path, monkeypatch):
    monkeypatch.setenv('REFL_CODE', str(tmp_path))
    fm_out = FileManagement('spby', 'invsnr_rt_dir')
    assert fm_out.get_directory_path(ensure_directory=False) == tmp_path / 'Files' / 'spby' / 'invsnr_rt'
    fm_out_ext = FileManagement('spby', 'invsnr_rt_dir', extension='test1')
    assert fm_out_ext.get_directory_path(ensure_directory=False) == tmp_path / 'Files' / 'spby' / 'invsnr_rt' / 'test1'


def test_snr_tailer_byte_offset_partial_line_and_gz_rollover(tmp_path):
    rt_path = tmp_path / 'abcd1520.25.snr66.rt'
    gz_path = tmp_path / 'abcd1520.25.snr66.rt.gz'
    line1 = '  1  10.0  150.0   30.0  0.01  0.0  45.0  42.0  0.0  0.0  0.0\n'
    line2 = '  1  10.5  150.2   60.0  0.01  0.0  46.0  43.0  0.0  0.0  0.0\n'
    line3 = '  1  11.0  150.4   90.0  0.01  0.0  47.0  44.0  0.0  0.0  0.0\n'

    # First write: line1 complete + half of line2
    rt_path.write_text(line1 + line2[:18])
    tailer = SnrTailer()
    got1 = tailer.read_new(rt_path)
    assert got1 == [line1]
    assert not tailer.finished
    assert tailer.byte_offset == len(line1.encode('utf-8'))

    # Finish line2: tailer reads only the newly completed line2 from saved offset
    with open(rt_path, 'a') as fh:
        fh.write(line2[18:])
    got2 = tailer.read_new(rt_path)
    assert got2 == [line2]
    assert len(list(parse_snr_lines(got2, midnight=1000.0))) == 1

    # Midnight rollover: stream2snr appends line3, gzips to .rt.gz, and unlinks .rt
    gz_path.write_bytes(gzip.compress((line1 + line2 + line3).encode('utf-8')))
    rt_path.unlink()
    # Brief missing-.rt window returns empty without crashing
    assert tailer.read_new(rt_path) == []
    # Switching to .rt.gz yields only unseen line3 and marks finished
    got3 = tailer.read_new(gz_path)
    assert got3 == [line3]
    assert tailer.finished


def test_live_invsnr_rt_lock_blocks_duplicate_but_allows_finite_end(tmp_path, monkeypatch):
    monkeypatch.setenv('REFL_CODE', str(tmp_path))
    cfg_path = tmp_path / 'input' / 'abcd' / 'invsnr' / 'abcd.inv.json'
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text(json.dumps({
        'station': 'abcd', 'lat': -42.5, 'lon': 147.9, 'ht': 12.3,
        'rhlims': [2.0, 10.0], 'elvlims': [5.0, 25.0], 'azilims': [100.0, 240.0],
    }))
    called = []
    monkeypatch.setattr(rt, 'follow', lambda *a, **kw: called.append((a, kw)))

    lock_path = tmp_path / 'Files' / 'abcd' / 'invsnr_rt' / '.invsnr_rt.lock'
    with ProcessLock(lock_path):
        # Live run (no -end) stops immediately when another live invsnr_rt holds the lock
        with pytest.raises(SystemExit) as exc:
            rt.invsnr_rt('abcd', auto_mask='false')
        assert 'already running' in str(exc.value)
        assert called == []

        # Finite run (with -end) is not blocked by the live lock
        rt.invsnr_rt('abcd', start='2025-06-03', end='2025-06-03', auto_mask='false')
        assert len(called) == 1

    # Once released, a new live run acquires and releases cleanly
    rt.invsnr_rt('abcd', auto_mask='false')
    assert len(called) == 2
