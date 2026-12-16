"""Compare invsnr_rt reflector heights at sc02 with the Friday Harbor tide gauge.

Run it after the steps of use_sc02_rt.md:

    python sc02_rt_usecase.py                   # results of sc02.inv.json
    python sc02_rt_usecase.py -extension e5_13  # results of sc02.e5_13.json

It needs only numpy and matplotlib, which are installed with gnssrefl. Input is read
from $REFL_CODE/Files; two png files are written to the current directory.
"""
import argparse
import os
from pathlib import Path

import matplotlib
matplotlib.use('Agg')
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np

YEAR, DOY1, DOY2 = 2026, 343, 349
SERIES = (('nowcast', 'nowcast', 'tab:orange'), ('2hr_lag', '2 h lag', 'tab:green'))
MJD_1970 = 40587.0


def read_invsnr_rt(folder, label):
    """MJD (UTC) and reflector height (m) of the daily files."""
    data = [np.loadtxt(folder / str(YEAR) / f'{doy:03d}_{label}.txt', comments='%', usecols=(1, 2))
            for doy in range(DOY1, DOY2 + 1)]
    return np.vstack(data).T


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('-extension', default='', help='extension used with invsnr_input and invsnr_rt')
    extension = parser.parse_args().extension

    files = Path(os.environ['REFL_CODE']) / 'Files'
    folder = files / 'sc02' / 'invsnr_rt' / extension
    gauge_mjd, gauge = np.loadtxt(files / '9449880_noaa.txt', comments='%', usecols=(8, 6)).T
    dates = mdates.num2date(gauge_mjd - MJD_1970)  # matplotlib dates count days from 1970
    name = f'sc02_rt_{extension}' if extension else 'sc02_rt'

    fig1, (top, bottom) = plt.subplots(2, 1, figsize=(11, 6.5), sharex=True, height_ratios=[1.7, 1],
                                       layout='constrained')
    fig2, panels = plt.subplots(1, 2, figsize=(10, 4), sharex=True, sharey=True, layout='constrained')
    top.plot(dates, gauge, 'k', lw=2, label='tide gauge')

    for (label, text, color), panel in zip(SERIES, panels):
        mjd, rh = read_invsnr_rt(folder, label)
        # water level is a constant minus RH; that constant is the mean over the whole period
        level = -np.interp(gauge_mjd, mjd, rh, left=np.nan, right=np.nan)
        offset = np.nanmean(level - gauge)
        diff = 100 * (level - offset - gauge)
        used = diff[np.isfinite(diff)]
        print(f'{text:8s} n = {used.size}  std = {used.std(ddof=1):.1f} cm  '
              f'largest = {np.abs(used).max():.1f} cm  within 5 cm = {100 * np.mean(np.abs(used) <= 5):.1f}%')

        top.plot(dates, level - offset, color=color, lw=1, label=f'invsnr_rt {text}')
        bottom.plot(dates, diff, color=color, lw=1, label=f'{text}: std {used.std(ddof=1):.1f} cm')
        panel.hist(used, bins=np.arange(-20, 20.1, 0.5), color=color, edgecolor='white', lw=0.5)
        panel.set_title(f'{text}: std {used.std(ddof=1):.1f} cm, n = {used.size}')
        panel.set_xlabel('invsnr_rt minus tide gauge (cm)')
        panel.grid(alpha=0.3)

    top.set_title('sc02, Friday Harbor: invsnr_rt and NOAA tide gauge 9449880')
    top.set_ylabel('water level (m, MLLW)')
    top.set_ylim(gauge.min() - 0.3, gauge.max() + 0.9)
    top.legend(loc='upper right', ncol=3)
    bottom.set_ylabel('difference (cm)')
    bottom.set_ylim(-20, 20)
    bottom.axhline(0, color='k', lw=0.7)
    bottom.legend(loc='upper right', ncol=2)
    bottom.xaxis.set_major_formatter(mdates.DateFormatter('%b %d'))
    bottom.set_xlabel(f'UTC, {YEAR}')
    for ax in (top, bottom):
        ax.grid(alpha=0.3)
    panels[0].set_ylabel('number of 6-minute epochs')
    fig1.savefig(f'{name}_timeseries.png', dpi=150)
    fig2.savefig(f'{name}_histogram.png', dpi=150)


if __name__ == '__main__':
    main()
