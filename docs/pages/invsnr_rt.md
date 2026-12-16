# invsnr_rt

`invsnr_rt` estimates water-level reflector heights in real time from SNR data using an unscented Kalman filter, following [Strandberg et al. (2019)](#reference). It can provide nowcast and fixed lag causal estimates.

For connecting to a station over NTRIP and more on real time snrfiles, see [`stream2snr`](stream2snr.md). 

> **Note:** `invsnr_rt` is currently experimental.

## Station configuration

`invsnr_rt` uses the station configuration stored at `$REFL_CODE/input/<station>/invsnr/<station>.inv.json` (or `<station>.<extension>.json` when `-extension` is set). Create one with `invsnr_input`, setting reflector height, elevation, and azimuth limits that face water:

```bash
invsnr_input spby -h1 2 -h2 6 -e1 5 -e2 25 -azlist 240 80
```

### Automatic mask discovery

If a station has no station json yet, or its azimuth limits are still the default `[0, 360]`, `invsnr_rt` will run `auto_mask` automatically before starting the filter to find approximate `rhlims`, `elvlims`, and `azilims`: 

* **On-disk discovery (default):** scans up to 7 recent SNR days on disk
* **Cold start:** If there are no existing snrfiles on disk, `invsnr_rt` starts in provisional mode and refines the mask at 24 hours, 48 hours, and 7 days.

If no station json exists, the discovered limits are written to `$REFL_CODE/input/<station>/invsnr/<station>.inv.json`; an existing json is never modified.

For more on auto mask discovery, see [`auto_mask`](auto_mask.md). 

> **Note:** Automatic masks are only an approximate starting point. Check the resulting limits manually (for example with `quickLook` or `refl_zones`) for best results.

## Running

```bash
invsnr_rt spby                                                # follow live from now
invsnr_rt spby -bootstrap 3                                   # warm up estimator for 3 days prior to now, then follow live - bootstrap days are not output
invsnr_rt spby -start 2026-12-01                              # run estimator from Dec 1, then continue live
invsnr_rt spby -start 2026-01-01 -end 2026-02-01 -bootstrap 3 # historical run
```

| Option | Default | Description |
| --- | --- | --- |
| `-start` | Today UTC | First UTC date (`YYYY-MM-DD`) to write estimates for. |
| `-end` | *None* (live) | Last UTC date (`YYYY-MM-DD`) to process. Omit to keep following live after reaching today. |
| `-bootstrap` | `0` | Prior days before `-start` to feed silently to warm up the filter and direct-signal trends (`2`–`3` recommended). |
| `-lag` | `2.0` | Hours behind nowcast for the lagged smoothed output file. |
| `-interval` | `60.0` | Output sampling interval in seconds. |
| `-snr` | `66` | SNR file type to read (prefers `.rt`/`.rt.gz` files, falling back to regular SNR files). |
| `-outdir` | `$REFL_CODE/Files/<station>/invsnr_rt` | Output folder for the daily text files (appends `/<extension>` when `-extension` is set). |
| `-extension` | *None* | Strategy extension name for the `invsnr` input JSON and default output subdirectory. |
| `-auto_mask` | `7` when unmasked | Recent SNR days to scan for automatic mask discovery; `false` or `0` to disable. |
| `-auto_mask_to` | Day before `-start` (or latest SNR day) | Inclusive end date (`YYYY-MM-DD`) for the on-disk `auto_mask` search. |

Live runs (no `-end`) acquire a lock file (`.invsnr_rt.lock`) in the output directory to prevent duplicate live processes for the same station and echo new nowcast estimates to the terminal. Stop a live run with `Ctrl-C`.

## Output files

Daily plain-text files are written under `$REFL_CODE/Files/<station>/invsnr_rt/<YYYY>/` (or `$REFL_CODE/Files/<station>/invsnr_rt/<extension>/<YYYY>/` when `-extension` is set):

```text
$REFL_CODE/Files/spby/invsnr_rt/2026/338_nowcast.txt
$REFL_CODE/Files/spby/invsnr_rt/2026/338_2hr_lag.txt
```

* `DDD_nowcast.txt`: real-time reflector height estimate.
* `DDD_<lag>hr_lag.txt` (default `DDD_2hr_lag.txt`): smoothed estimate evaluated `-lag` hours behind nowcast once subsequent observations have constrained the B-spline.

Output timestamps are logged in UTC, with daily files split on UTC day of year (`DDD`). Each file contains `%` comment headers followed by four whitespace-separated columns (`datetime_utc`, `MJD`, `RH_m`, and `damping`):

```text
% spby invsnr_rt nowcast
% datetime_utc                 MJD     RH_m   damping
2026-12-04T07:00:00Z  61378.291667    4.412   0.00125
```

The `damping` column is related to significant wave height (SWH); further developments are planned to improve the estimation of this value.

For more information please see the cetailed use case at [`use_spby.md`](../use_cases/use_spby.md)

## Reference

J. Strandberg, T. Hobiger, and R. Haas (2019), Real-time sea-level monitoring using Kalman filtering of GNSS-R data, *GPS Solutions*, 23:61, [doi:10.1007/s10291-019-0851-1](https://doi.org/10.1007/s10291-019-0851-1).
