# stream2snr

`stream2snr` writes SNR files in real time from NTRIP streams. It is the real-time counterpart of [`rinex2snr`](rinex2snr.md): it connects to an NTRIP caster, reads the RTCM 3 MSM messages, and writes the converted stream to a `.snr.rt` file. 

For further details on SNR files, see [Files, Formats, Frequencies](file_structure.md).

## The streams file

List your casters and stations in `$REFL_CODE/input/stream2snr.json`, a file you must create yourself:

```json
{
  "casters": {
    "ntrip.data.gnss.ga.gov.au": {
      "port": 443,
      "tls": true,
      "user": "me",
      "password": "secret"
    }
  },
  "stations": {
    "spby": {
      "caster": "ntrip.data.gnss.ga.gov.au",
      "mountpoint": "SPBY00AUS0"
    },
    "abcd": {
      "caster": "ntrip.data.gnss.ga.gov.au",
      "mountpoint": "ABCD00AUS0",
      "lat": -45.0,
      "lon": 170.0,
      "ht": 12.3,
      "snr": 66,
      "dec": 1
    }
  }
}

```

Each entry in `casters` is named by the caster's hostname and takes these keys:

| Key | Default | Description |
| --- | --- | --- |
| `port` | `443` | Port the caster listens on. |
| `tls` | `true` | Whether to connect with TLS (https). Set to `false` for a plain connection, e.g. on port `2101`. |
| `user` | `anon` | Username for the caster. |
| `password` | `password` | Password for the caster. |

Each entry in `stations` is named by the four character station name and takes these keys:

| Key | Default | Description |
| --- | --- | --- |
| `caster` | *Required* | Name of a caster defined in the `casters` section. |
| `mountpoint` | *Required* | NTRIP mountpoint name on that caster. |
| `lat`, `lon`, `ht` | Local DB | Station coordinates (degrees, ellipsoidal height in m). Looked up in the [local database](file_structure.md#where-should-i-store-station-coordinates) if omitted. |
| `snr` | `66` | SNR file type, setting elevation angle limits (same as `rinex2snr`). |
| `dec` | `1` | Decimation interval in seconds (keeps epochs that are multiples of this value). |

To set `snr` or `dec` for every station, add a top-level `"defaults"` section (e.g., `"defaults": {"dec": 15}`). Per-station values take precedence.

> **Note:** Because this file holds caster passwords, restrict its permissions so it is readable only by you (e.g., `chmod 600 $REFL_CODE/input/stream2snr.json`).

## Running

```bash
stream2snr              # every station in the streams file
stream2snr spby abcd    # only these stations
```

All stations run in a single process.

| Option | Default | Description |
| --- | --- | --- |
| `-streams` | `$REFL_CODE/input/stream2snr.json` | Path to an alternate streams file. |

A stream that drops is reconnected with lengthening intervals up to 5 minutes. Stop the program with `Ctrl-C`.

## Real-time SNR files (`.rt`)

Realtime snrfiles include the extra `.rt` suffix:

```text
$REFL_CODE/2026/snr/spby/spby3290.26.snr66.rt
```

The rows use the same format written by `rinex2snr`: satellite, elevation, azimuth, seconds of the day, elevation rate, then S6, S1, S2, S5, S7, and S8. 

When the day ends, the file is gzipped to `.rt.gz` and the next day's file is started.

For each band, the tracking code is chosen with the same priority list that `rinex2snr` uses for RINEX 3 files.

`gnssir`, `phase` and the rest of the processing chain read a real-time file when there is no regular SNR file for the day. To change this, set `-snr_source` in `gnssir_input`, which stores it in the station's json file:

* `auto` (default): the regular SNR file, or the real-time file if there is none.
* `final`: the regular SNR file only.
* `rt`: the real-time file only.

## Real-time orbits

A separate thread called "the orbit keeper" manages the orbit file for every station being streamed. It uses Wuhan's hourly real-time orbits, the same ones as `-orb wum2` in `rinex2snr`. It falls back to GFZ's (`-orb ultra`) if no Wuhan files are found.
