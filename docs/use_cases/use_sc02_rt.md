# Friday Harbor, Washington, USA (real-time code, archived data)

This use case runs [`invsnr_rt`](../pages/invsnr_rt.md) on one week of archived data and compares the
water levels with a tide gauge. You do not need NTRIP credentials or a live stream. To set up a live
station, see the [Spring Bay use case](use_spby.md). For `gnssir` and `subdaily` at the same site, see
the [sc02 use case](use_sc02.md).

## metadata

**Station Name:** sc02

**Location:** Friday Harbor, Washington, USA

**Ellipsoidal Coordinates:**

- Latitude: 48.546 degrees
- Longitude: -123.008 degrees
- Height: -15.049 meters

**Archive:** SOPAC (no account needed)

**Tide gauge:** [NOAA 9449880, Friday Harbor](https://tidesandcurrents.noaa.gov/stationhome.html?id=9449880)

## Processing settings

| Setting | Value | Where it is set |
|---|---|---|
| Software | gnssrefl 4.4.0 | |
| Evaluation period | December 9-15, 2026 (doy 343-349) | `invsnr_rt -start -end` |
| Filter warm-up (not evaluated) | December 6-8, 2026 (doy 340-342) | `invsnr_rt -bootstrap 3` |
| Data | daily RINEX 2.11, 15 s sampling | `rinex2snr -archive sopac` |
| Constellations in these files | GPS, GLONASS, Galileo | |
| Orbits | GFZ rapid (`GFZ0OPSRAP`) | `rinex2snr -orb rapid` |
| SNR file type | 66 (elevation angles below 30 degrees) | default |
| Reflector height limits | 3 - 12 m | `invsnr_input -h1 -h2` |
| Elevation angles | 2 - 30 degrees | `invsnr_input -e1 -e2` |
| Azimuths | 60 - 220 degrees | `invsnr_input -azlist` |
| B-spline knot spacing | 3 hours | default |
| Output interval | 60 seconds | default |
| Lagged output | 2 hours | default |
| Tide gauge | 6-minute water levels, UTC, MLLW | `download_tides` |

## Step 1: Make the SNR files

Ten days: three to warm up the filter and seven to evaluate.

```bash
rinex2snr sc02 2026 340 -doy_end 349 -archive sopac -orb rapid
```

If the rapid orbit of a day is not available, run that day again with `-orb gnss`. It uses
a different GFZ product, so your results can differ slightly from the numbers below.

## Step 2: Save the analysis settings

```bash
invsnr_input sc02 -h1 3 -h2 12 -e1 2 -e2 30 -azlist 60 220
```

The settings are stored in `$REFL_CODE/input/sc02/invsnr/sc02.inv.json`.

## Step 3: Run the real-time filter on the past week

```bash
invsnr_rt sc02 -start 2026-12-09 -end 2026-12-15 -bootstrap 3
```

With `-end`, the code processes the files in time order and stops. The nowcast at each epoch uses only
the SNR data up to that epoch, as in a live run. The daily results are in
`$REFL_CODE/Files/sc02/invsnr_rt/2026/`: `DDD_nowcast.txt` and `DDD_2hr_lag.txt`.

## Step 4: Download the tide gauge data

```bash
download_tides 9449880 noaa -date1 20261209 -date2 20261215 -datum MLLW -plt F
```

## Step 5: Compare

Download [sc02_rt_usecase.py](sc02_rt_usecase.py) and run it:

```bash
python sc02_rt_usecase.py
```

```text
nowcast  n = 1677  std = 2.0 cm  largest = 12.2 cm  within 5 cm = 98.9%
2 h lag  n = 1657  std = 1.7 cm  largest = 5.4 cm  within 5 cm = 99.9%
```

Reflector height is measured down from the antenna, so water level is a constant minus RH. The script
estimates that constant as the mean difference over the week. The comparison therefore tests how well
the changes in water level are recovered, not the absolute level.

<img src="../_static/sc02_rt_timeseries.png" width="700"/>

<img src="../_static/sc02_rt_histogram.png" width="700"/>

## Effect of the elevation angle limits

The [sc02 use case](use_sc02.md) recommends elevation angles of 5 to 13 degrees for `gnssir`, because
higher angles include rocks and soil. You can keep both strategies by using an extension:

```bash
invsnr_input sc02 -h1 3 -h2 12 -e1 5 -e2 13 -azlist 60 220 -extension e5_13
invsnr_rt sc02 -start 2026-12-09 -end 2026-12-15 -bootstrap 3 -extension e5_13
python sc02_rt_usecase.py -extension e5_13
```

Standard deviation of the difference from the tide gauge:

| Elevation angles | nowcast | 2 hour lag |
|---|---|---|
| 2 - 30 degrees | 2.0 cm | 1.7 cm |
| 5 - 13 degrees | 2.5 cm | 1.6 cm |

For this week, the wider range helped the nowcast, and the lagged results were nearly the same. This is
one week at one site, so test the limits at your own station.

## What this use case does not show

- **It is a replay, not a live test.** The rapid orbits used here are not available in real time, and the
  delay of a live stream is not included.
- **The data have no gaps.** If a live stream stops, `invsnr_rt` keeps writing values that are
  extrapolated from the last data.
