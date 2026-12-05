# auto_mask

`auto_mask` attempts to automatically identify an approximate water-level mask (reflector height (`rhlims`), elevation (`elvlims`), and azimuth (`azilims`) limits) by separating tidal water reflections from static clutter.

> **Note:** `auto_mask` is designed for tidal sites only and provides an approximate starting point. Check the resulting limits manually (for example with `quickLook` or `refl_zones`) for best results.

## Running

The standalone `auto_mask` command prints the discovered limits along with suggested `invsnr_input` and `gnssir_input` commands without modifying any files on disk.

```bash
auto_mask spby                          # scan up to 7 most recent SNR days
auto_mask spby -days 5 -to 2026-12-01   # scan up to 5 days ending 2026-12-01
auto_mask spby -json                    # print the discovered mask as JSON
```

| Option | Default | Description |
| --- | --- | --- |
| `-days` | `7` | Number of recent SNR days on disk to scan. |
| `-to` | Latest SNR day | Inclusive end date (`YYYY-MM-DD`) for the search. |
| `-snr` | `66` | SNR file type to scan. |
| `-json` | `false` | Print the discovered mask as JSON instead of a formatted report. |

## Use with `invsnr_rt`

When [`invsnr_rt`](invsnr_rt.md) is started for a station with no `invsnr` JSON (or default `[0, 360]` azimuths), it runs `auto_mask` automatically. If no JSON exists, the discovered limits are written to `$REFL_CODE/input/<station>/invsnr/<station>.inv.json`; an existing JSON is never modified. If prior SNR files exist on disk it scans up to 7 recent days before starting; on a cold start with no prior files it runs provisionally and refines the mask in-stream at 24 hours, 48 hours, and 7 days.

Pass `-auto_mask false` to `invsnr_rt` to require an existing manual config, `-auto_mask N` to scan `N` days, or `-auto_mask_to YYYY-MM-DD` to set the inclusive end date of the on-disk search.
