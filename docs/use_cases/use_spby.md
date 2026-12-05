# Spring Bay, Tasmania, Australia (Real-time)

A minimal real-time tide gauge setup using [`stream2snr`](../pages/stream2snr.md), [`auto_mask`](../pages/auto_mask.md), and [`invsnr_rt`](../pages/invsnr_rt.md).

## metadata

**Station Name:** spby (`spby00aus`)

**Location:** Spring Bay, Tasmania, Australia

**Ellipsoidal Coordinates:**

- Latitude: -42.546 degrees
- Longitude: 147.931 degrees
- Height: 1.065 meters

[Station Page at Nevada Geodetic Laboratory](http://geodesy.unr.edu/NGLStationPages/stations/SPBY.sta)

**Archive & NTRIP caster:** Geoscience Australia (`ga` / `ntrip.data.gnss.ga.gov.au`)

## Step 1: Add NTRIP credentials

Create `$REFL_CODE/input/stream2snr.json` with your Geoscience Australia NTRIP credentials (free registration is available from Geoscience Australia):

```json
{
  "casters": {
    "ntrip.data.gnss.ga.gov.au": {
      "port": 443,
      "tls": true,
      "user": "YOUR_USER",
      "password": "YOUR_PASSWORD"
    }
  },
  "stations": {
    "spby": {
      "caster": "ntrip.data.gnss.ga.gov.au",
      "mountpoint": "SPBY00AUS0"
    }
  }
}
```

Restrict permissions on the credentials file:

```bash
chmod 600 $REFL_CODE/input/stream2snr.json
```

## Step 2: Download 7 prior days with `rinex2snr`

Download the 7 days immediately before today (UTC) using `-orb ultra` so orbits are available right up to yesterday. Replace `<YYYY>`, `<DOY_START>`, and `<DOY_END>` with your 7-day range (for example, if today is day 338 of 2026):

```bash
rinex2snr spby00aus 2026 331 -doy_end 337 -archive ga -orb ultra
```

These 7 days let `invsnr_rt` automatically discover the station's water mask and warm up the Kalman filter before live output begins.

## Step 3: Stream and estimate water levels in real time

In one terminal, start streaming live `.rt` SNR files:

```bash
stream2snr spby
```

In a second terminal, start `invsnr_rt` with a 7-day bootstrap:

```bash
invsnr_rt spby -bootstrap 7
```

Example terminal output for the first few minutes:

```text
invsnr_rt spby: elevation [5.0, 25.0], azimuth [240.0, 80.0]; writing to $REFL_CODE/Files/spby/invsnr_rt/YYYY/
bootstrapping spby: 100%|██████████████████████████████| 7/7 [00:35<00:00,  5.02s/day]
invsnr_rt spby: following live stream...
invsnr_rt spby: 2026-12-04T10:15:00Z  RH =  4.577 m
invsnr_rt spby: 2026-12-04T10:16:00Z  RH =  4.574 m
invsnr_rt spby: 2026-12-04T10:17:00Z  RH =  4.574 m
```

Because no `invsnr` configuration exists for `spby` yet, `invsnr_rt` runs [`auto_mask`](../pages/auto_mask.md) over the downloaded days and writes `$REFL_CODE/input/spby/invsnr/spby.inv.json`. It then silently warms up on the 7 prior days and transitions to live streaming, echoing nowcast reflector heights to the terminal and writing output files to `$REFL_CODE/Files/spby/invsnr_rt/<YYYY>/` (`DDD_nowcast.txt` and `DDD_2hr_lag.txt`).

See [`invsnr_rt`](../pages/invsnr_rt.md) and [`stream2snr`](../pages/stream2snr.md) for all options and output details.
