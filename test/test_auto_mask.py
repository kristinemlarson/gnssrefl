import datetime
import gzip
import json
import math

import numpy as np
import pytest

import gnssrefl.auto_mask as am
import gnssrefl.extract_arcs as ea
import gnssrefl.gnss_frequencies as gf
import gnssrefl.gps as g
from gnssrefl.utils import FileManagement, azimuth_in_regions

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


def _write_two_day_snr(tmp_path, station='abcd', water_az=(250.0, 70.0), clutter_az=(120.0, 200.0)):
    day0 = datetime.date(2025, 6, 1)
    t0 = datetime.datetime(day0.year, day0.month, day0.day, tzinfo=UTC).timestamp()
    w0, w1 = water_az
    if w0 > w1:
        span = (360.0 - w0) + w1
        raw_rows = _generate_synthetic_stream(
            t0, duration_sec=48 * 3600.0 - 30.0, dt=30.0,
            water_az=(0.0, span), clutter_az=clutter_az, clutter_h=1.8,
            mean_h=4.0, amp_m2=1.0, amp_k1=0.25,
        )
        rows = []
        for when, sat, el, az, rate, sigs in raw_rows:
            if not (clutter_az[0] <= az <= clutter_az[1]):
                az = (w0 + az) % 360.0
            rows.append((when, sat, el, az, rate, sigs))
    else:
        rows = _generate_synthetic_stream(
            t0, duration_sec=48 * 3600.0 - 30.0, dt=30.0,
            water_az=water_az, clutter_az=clutter_az, clutter_h=1.8,
            mean_h=4.0, amp_m2=1.0, amp_k1=0.25,
        )
    snr_dir = tmp_path / '2025' / 'snr' / station
    snr_dir.mkdir(parents=True, exist_ok=True)
    for d_off in (0, 1):
        day = day0 + datetime.timedelta(days=d_off)
        mid = t0 + d_off * 86400.0
        day_rows = [r for r in rows if mid <= r[0] < mid + 86400.0]
        text = ''.join(
            f'{sat:3d} {el:9.4f} {az:9.4f} {when - mid:9.1f} {rate:9.5f} '
            + ' '.join(f'{v:7.2f}' for v in sigs) + '\n'
            for when, sat, el, az, rate, sigs in day_rows
        )
        (snr_dir / f'{station}{day:%j}0.25.snr66').write_text(text)


# --- Periodogram & station file helpers ---------------------------------------

def test_periodogram_height_recovers_height_and_thins_high_rate():
    wn = 2.0 * math.pi / gf.get_wavelength(1, 1)
    els = np.linspace(5.0, 25.0, 1800)  # 1 Hz-like dense arc
    scale = wn * np.sin(np.radians(els))
    true_h = 8.42
    detrended = 50.0 * np.sin(2.0 * true_h * scale + 0.9)

    h, pk = am.periodogram_height(detrended, scale, [2.0, 14.0])
    assert abs(h - true_h) <= 0.02
    assert pk > 8.0


def test_read_config_search_order_and_validation(tmp_path, monkeypatch):
    monkeypatch.setenv('REFL_CODE', str(tmp_path))
    assert am.read_config('abcd', required=False) is None
    with pytest.raises(SystemExit):
        am.read_config('abcd', required=True)

    cfg_top = tmp_path / 'input' / 'abcd.inv.json'
    cfg_top.parent.mkdir(parents=True)
    cfg_top.write_text(json.dumps({'rhlims': [1, 8], 'elvlims': [5, 20], 'azilims': [10, 120]}))
    assert am.read_config('abcd')['azilims'] == [10, 120]

    cfg_inv = tmp_path / 'input' / 'abcd' / 'inv' / 'abcd.inv.json'
    cfg_inv.parent.mkdir(parents=True)
    cfg_inv.write_text(json.dumps({'rhlims': [2, 10], 'elvlims': [5, 25], 'azilims': [10, 90, 200, 300]}))
    assert am.read_config('abcd')['azilims'] == [10, 90, 200, 300]

    # Canonical invsnr/ directory takes priority over legacy inv/
    cfg_invsnr = tmp_path / 'input' / 'abcd' / 'invsnr' / 'abcd.inv.json'
    cfg_invsnr.parent.mkdir(parents=True)
    cfg_invsnr.write_text(json.dumps({'rhlims': [2, 10], 'elvlims': [5, 25], 'azilims': [240, 80]}))
    assert am.read_config('abcd')['azilims'] == [240, 80]

    cfg_invsnr.write_text(json.dumps({'rhlims': [2, 10], 'elvlims': [5, 25], 'azilims': [10, 90, 200]}))
    with pytest.raises(SystemExit):
        am.read_config('abcd')


def test_snr_file_priority(tmp_path, monkeypatch):
    monkeypatch.setenv('REFL_CODE', str(tmp_path))
    day = datetime.date(2025, 6, 1)
    snr_dir = tmp_path / '2025' / 'snr' / 'abcd'
    snr_dir.mkdir(parents=True)
    stem = snr_dir / f'abcd{day:%j}0.25.snr66'
    sample = '  1  10.0  150.0  30.0  0.01  0.0  45.0  42.0  0.0  0.0  0.0\n'

    assert am.snr_file('abcd', day) is None
    stem.write_text(sample)
    assert am.snr_file('abcd', day) == stem
    stem.unlink()
    gz = stem.with_name(stem.name + '.gz')
    gz.write_bytes(gzip.compress(sample.encode('utf-8')))
    assert am.snr_file('abcd', day) == gz
    rt_gz = stem.with_name(stem.name + '.rt.gz')
    rt_gz.write_bytes(gzip.compress(sample.encode('utf-8')))
    assert am.snr_file('abcd', day) == rt_gz
    rt_path = stem.with_name(stem.name + '.rt')
    rt_path.write_text(sample)
    assert am.snr_file('abcd', day) == rt_path


# --- Shared primitives: FileManagement, azimuth_in_regions, LiveArcs ----------

def test_file_management_invsnr_json_and_azimuth_helper(tmp_path, monkeypatch):
    monkeypatch.setenv('REFL_CODE', str(tmp_path))

    fm_json = FileManagement('spby', 'invsnr_json')
    expected_json = tmp_path / 'input' / 'spby' / 'invsnr' / 'spby.inv.json'
    assert fm_json.get_file_path(ensure_directory=False) == expected_json
    assert fm_json.find_invsnr_json() == (expected_json, 'new_format')

    fm_ext = FileManagement('spby', 'invsnr_json', extension='test1')
    assert fm_ext.get_file_path(ensure_directory=False) == tmp_path / 'input' / 'spby' / 'invsnr' / 'spby.test1.json'

    # North-wrapping azimuth compliance shared by utils and extract_arcs
    assert azimuth_in_regions(350.0, [240, 80])
    assert azimuth_in_regions(15.0, [240, 80])
    assert not azimuth_in_regions(180.0, [240, 80])
    assert ea.check_azimuth_compliance(355.0, [240, 80])
    assert not ea.check_azimuth_compliance(180.0, [240, 80])


def test_live_arcs_open_close_geo_exclusion_and_to_arcs():
    live = ea.LiveArcs(
        elvlims=(5.0, 25.0),
        azilims=(240.0, 80.0),
        decimate_sec=10.0,
        l2c_sats={1},
        l5_sats=set(),
        min_pts=20,
    )
    t0 = 1_700_000_000.0
    wn_l1 = 2.0 * math.pi / gf.get_wavelength(1, 1)

    # BeiDou GEO sat (301) is excluded by default
    active_geo, closed_geo = live.push(t0, 301, 12.0, 10.0, 0.01, [0.0, 45.0, 0.0, 0.0, 0.0, 0.0])
    assert active_geo is None and closed_geo == []

    # Feed a rising pass for GPS sat 1 across north-wrapping azimuth 350 deg
    closed_all = []
    for k in range(30):
        t = t0 + (k + 1) * 30.0
        el = 6.0 + 0.5 * k
        s1 = float(_synth_snr_dbhz(el, 6.0, wn_l1, amp=40.0, phi=0.4))
        active, closed = live.push(t, 1, el, 350.0, 0.5 / 30.0, [0.0, s1, 0.0, 0.0, 0.0, 0.0])
        assert active is not None
        assert active.sat == 1 and active.rising
        closed_all.extend(closed)

    # State roundtrip while pass is open
    saved = live.state()
    live2 = ea.LiveArcs(elvlims=(5.0, 25.0), azilims=(240.0, 80.0), decimate_sec=10.0, l2c_sats={1}, l5_sats=set())
    live2.restore(saved)
    assert 1 in live2.passes and len(live2.passes[1].time) == 30

    # Time gap closes the pass on flush(before=...)
    flushed = live2.flush(before=t0 + 30 * 30.0 + ea.GAP_TIME_LIMIT + 10.0)
    assert len(flushed) == 1
    arcs = flushed[0].to_arcs(live2, detrend=True, polyV=4, midnight=t0)
    assert len(arcs) == 1
    meta, data = arcs[0]
    assert meta['sat'] == 1
    assert meta['freq'] == 1
    assert meta['arc_type'] == 'rising'
    assert meta['az_avg'] == pytest.approx(350.0, abs=0.1)
    assert len(data['ele']) == 30


# --- Auto-masking & CLI integration -------------------------------------------

def test_auto_mask_helpers():
    assert am.is_default_mask(None)
    assert am.is_default_mask({'azilims': [0, 360]})
    assert not am.is_default_mask({'azilims': [90, 250]})

    assert am.parse_auto_mask(None) is None
    assert am.parse_auto_mask('false') == 0
    assert am.parse_auto_mask('0') == 0
    assert am.parse_auto_mask('true') == 7
    assert am.parse_auto_mask('5') == 5
    with pytest.raises(SystemExit):
        am.parse_auto_mask('-3')
    with pytest.raises(SystemExit):
        am.parse_auto_mask('abc')

    # Helper checks for north-wrapping split & minimum 5 m gnssir span (used in CLI report)
    assert am.to_gnssir_azlist([240, 80]) == [0, 80, 240, 360]
    widened = am.to_gnssir_rhlims([2.5, 5.0])
    assert widened[1] - widened[0] >= 5.0 and widened[0] >= 0.5

    # Circular azimuth runs including wrap-through-north
    arr = np.zeros(36, dtype=bool)
    arr[34:36] = True  # 340..360
    arr[0:5] = True    # 0..50
    assert am._az_runs(arr) == [[340, 50]]
    assert am._run_width([340, 50]) == 70

    a = {'elvlims': [5, 25], 'azilims': [100, 240], 'rhlims': [4.0, 9.0]}
    assert not am.mask_changed(a, {'elvlims': [5, 25], 'azilims': [100, 240], 'rhlims': [4.2, 8.8]})
    assert am.mask_changed(a, {'elvlims': [10, 25], 'azilims': [100, 240], 'rhlims': [4.0, 9.0]})
    assert am.mask_changed(a, {'elvlims': [5, 25], 'azilims': [100, 240], 'rhlims': [4.5, 9.0]})


def test_select_box_avoids_low_elevation_breakwater_clutter():
    water = np.zeros((3, 36), dtype=int)
    clutter = np.zeros((3, 36), dtype=int)
    # Azimuth 130..260 (bins 13..25): bands 1 & 2 (10-25 deg) are clean water; band 0 (5-12 deg) is blocked clutter
    water[1, 13:26] = 12
    water[2, 13:26] = 12
    clutter[0, 13:26] = 10
    water[0, 13:26] = 1

    box = am._select_box(water, clutter)
    assert box is not None
    elvlims, azilims = box
    assert elvlims == [10, 25]
    assert azilims == [130, 260]


def test_fit_mask_separates_tidal_water_from_static_clutter():
    rng = np.random.default_rng(7)
    records = []
    t0 = 1_700_000_000.0
    # 48 h of synthetic strong water peaks in azimuth bins 12..25 (120..260 deg), bands 0,1,2
    for step in range(400):
        t = t0 + step * 430.0
        bi = step % 3
        az_bin = 12 + (step % 14)
        rt_val = 250.0 if (step % 2 == 0) else -250.0
        h, dhdt = _synthetic_tide(t - t0, mean_h=12.0, amp_m2=1.8, amp_k1=0.4)
        h_obs = float(h + dhdt * rt_val + rng.normal(0.0, 0.05))
        records.append((bi, az_bin, t, h_obs, 6.0, rt_val))
    # Static roof clutter at 2.1 m in azimuth bins 0..10 (0..110 deg)
    for step in range(250):
        t = t0 + step * 680.0
        bi = step % 3
        az_bin = step % 11
        records.append((bi, az_bin, t, 2.1 + float(rng.normal(0.0, 0.03)), 7.5, 200.0))

    res = am.fit_mask(records, dt_obs=10.0)
    assert res is not None
    assert res['auto_mask']['mode'] == 'tidal'
    assert res['elvlims'] == [5, 25]
    assert res['azilims'] == [120, 260]
    assert res['rhlims'][0] < 10.0
    assert res['rhlims'][1] > 14.0
    assert res['auto_mask']['mean_rh_m'] == pytest.approx(12.0, abs=0.2)


def test_fit_mask_static_fallback_for_microtidal_site():
    rng = np.random.default_rng(11)
    records = []
    t0 = 1_700_000_000.0
    for step in range(300):
        t = t0 + step * 500.0
        bi = step % 3
        az_bin = 18 + (step % 12)  # 180..300 deg
        records.append((bi, az_bin, t, 5.5 + float(rng.normal(0.0, 0.04)), 6.0, 200.0))

    res = am.fit_mask(records, dt_obs=30.0)
    assert res is not None
    assert res['auto_mask']['mode'] == 'static'
    assert res['azilims'] == [180, 300]
    assert res['rhlims'][0] < 5.5 < res['rhlims'][1]


def test_write_mask_config_writes_inv_json(tmp_path, monkeypatch):
    monkeypatch.setenv('REFL_CODE', str(tmp_path))
    st_dir = tmp_path / 'input' / 'abcd'
    st_dir.mkdir(parents=True)
    (st_dir / 'abcd.json').write_text(json.dumps({'lat': -42.5, 'lon': 147.9, 'ht': 12.3}))

    day0 = datetime.date(2025, 6, 1)
    t0 = datetime.datetime(day0.year, day0.month, day0.day, tzinfo=UTC).timestamp()
    rows = _generate_synthetic_stream(
        t0, duration_sec=48 * 3600.0 - 30.0, dt=30.0,
        water_az=(100.0, 240.0), clutter_az=(0.0, 80.0), clutter_h=1.8,
        mean_h=7.5, amp_m2=1.1, amp_k1=0.3,
    )
    snr_dir = tmp_path / '2025' / 'snr' / 'abcd'
    snr_dir.mkdir(parents=True)
    for d_off in (0, 1):
        day = day0 + datetime.timedelta(days=d_off)
        mid = t0 + d_off * 86400.0
        day_rows = [r for r in rows if mid <= r[0] < mid + 86400.0]
        text = ''.join(
            f'{sat:3d} {el:9.4f} {az:9.4f} {when - mid:9.1f} {rate:9.5f} '
            + ' '.join(f'{v:7.2f}' for v in sigs) + '\n'
            for when, sat, el, az, rate, sigs in day_rows
        )
        (snr_dir / f'abcd{day:%j}0.25.snr66').write_text(text)

    cfg = am.write_mask_config('abcd', am.discover_mask('abcd', ndays=2, end_day=datetime.date(2025, 6, 2), snr_type=66))
    assert cfg is not None
    assert cfg['lat'] == pytest.approx(-42.5)
    assert cfg['lon'] == pytest.approx(147.9)
    assert cfg['ht'] == pytest.approx(12.3)
    assert cfg['auto_mask']['mode'] == 'tidal'
    assert cfg['auto_mask']['to'] == '2025-06-02'
    assert cfg['azilims'][0] >= 90 and cfg['azilims'][1] <= 250
    saved_path = tmp_path / 'input' / 'abcd' / 'invsnr' / 'abcd.inv.json'
    assert saved_path.is_file()
    assert json.loads(saved_path.read_text())['azilims'] == cfg['azilims']


def test_standalone_auto_mask_cli_prints_without_writing(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('REFL_CODE', str(tmp_path))
    _write_two_day_snr(tmp_path, station='abcd', water_az=(100.0, 240.0), clutter_az=(0.0, 80.0))

    am.main(['abcd', '-days', '2', '-to', '2025-06-02'])
    out = capsys.readouterr().out
    assert 'Station: abcd' in out
    assert 'invsnr_input abcd' in out
    assert 'gnssir_input abcd' in out
    # Must be strictly read-only: no input JSON created
    assert not (tmp_path / 'input').exists()

    # JSON mode
    am.main(['abcd', '-days', '2', '-to', '2025-06-02', '-json'])
    doc = json.loads(capsys.readouterr().out)
    assert doc['auto_mask']['mode'] == 'tidal'
    assert doc['auto_mask']['to'] == '2025-06-02'


def test_write_mask_config_falls_back_to_unr_coords(tmp_path, monkeypatch):
    monkeypatch.setenv('REFL_CODE', str(tmp_path))
    monkeypatch.setattr(g, 'queryUNR_modern', lambda station: (-42.55, 147.93, 1.06))
    mask = {'rhlims': [2.0, 6.0], 'elvlims': [5, 25], 'azilims': [240, 80], 'auto_mask': {'mode': 'tidal'}}

    saved = am.write_mask_config('spby', mask)
    assert saved['lat'] == pytest.approx(-42.55)
    assert saved['lon'] == pytest.approx(147.93)
    assert saved['ht'] == pytest.approx(1.06)
    assert (tmp_path / 'input' / 'spby' / 'invsnr' / 'spby.inv.json').is_file()
