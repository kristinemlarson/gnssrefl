#!/usr/bin/env python
# -*- coding: utf-8 -*-
import datetime
import gzip
import numpy as np
import os

from io import BytesIO, StringIO
from pathlib import Path
from gnssrefl.utils import FileManagement


def _parse_snr_filename(obsfile):
    """
    Parse station, year, doy, snr_type from SNR file path.

    Path format: {REFL_CODE}/{yyyy}/snr/{station}/{station}{doy}0.{yy}.snr{type}
    Example: /home/user/.../2024/snr/alby/alby1000.24.snr66

    Parameters
    ----------
    obsfile : str
        path to SNR file

    Returns
    -------
    station : str
        4-character station name
    year : int
        full year (e.g. 2024)
    doy : int
        day of year
    snr_type : int
        SNR file type (e.g. 66)
    """
    basename = os.path.basename(obsfile)  # alby1000.24.snr66
    station = basename[:4]                 # alby
    doy = int(basename[4:7])               # 100
    yy = int(basename[9:11])               # 24
    year = 2000 + yy if yy < 80 else 1900 + yy
    snr_type = int(basename.split('.snr')[1].split('.')[0])  # 66, also from .snr66.gz and .snr66.rt
    return station, year, doy, snr_type


def is_realtime_snr(obsfile):
    """True for a real-time SNR file written by stream2snr (.rt or .rt.gz)."""
    name = os.path.basename(str(obsfile))
    return name.endswith('.rt') or name.endswith('.rt.gz')


def _complete_lines(obsfile, raw):
    """The bytes of an SNR file without a last row that stream2snr has not finished writing."""
    if str(obsfile).endswith('.rt') and not raw.endswith(b'\n'):
        return raw[:raw.rfind(b'\n') + 1]
    return raw


def _get_adjacent_doy(year, doy, offset):
    """
    Get year/doy for adjacent day.

    Parameters
    ----------
    year : int
        full year
    doy : int
        day of year
    offset : int
        -1 for previous day, +1 for next day

    Returns
    -------
    new_year : int
        year of adjacent day
    new_doy : int
        doy of adjacent day
    """
    # Convert to datetime, apply offset, convert back
    date = datetime.datetime(year, 1, 1) + datetime.timedelta(days=doy - 1 + offset)
    new_year = date.year
    new_doy = date.timetuple().tm_yday
    return new_year, new_doy


def load_snr_time_filtered(obsfile, sec_min=None, sec_max=None):
    """Load an SNR file, parsing only rows within a seconds-of-day window.

    Decompresses the full file (unavoidable for gzip), but only passes the
    matching rows to np.loadtxt, which is where most of the time is spent.

    Parameters
    ----------
    obsfile : str or Path
        Path to SNR file (plain text or .gz)
    sec_min : float or None
        Keep rows with seconds > sec_min. None means no lower bound.
    sec_max : float or None
        Keep rows with seconds < sec_max. None means no upper bound.

    Returns
    -------
    data : numpy array (N x cols) or None if no matching rows
    """
    obsfile = str(obsfile)
    if obsfile.endswith('.gz'):
        with gzip.open(obsfile, 'rb') as f:
            raw = f.read()
    else:
        try:
            with open(obsfile, 'rb') as f:
                raw = _complete_lines(obsfile, f.read())
        except FileNotFoundError:
            # Another process may have just gzipped and removed the uncompressed file
            with gzip.open(obsfile + '.gz', 'rb') as f:
                raw = f.read()

    lines = raw.split(b'\n')
    data_lines = [l for l in lines if l and not l.startswith(b'%')]
    if not data_lines:
        return None

    # SNR files are sorted by time (column 3, 0-indexed).
    # Use binary search to find the start/end row indices.
    n = len(data_lines)

    def get_sec(idx):
        return float(data_lines[idx].split(None, 4)[3])

    start = 0
    end = n

    if sec_min is not None:
        lo, hi = 0, n
        while lo < hi:
            mid = (lo + hi) // 2
            if get_sec(mid) <= sec_min:
                lo = mid + 1
            else:
                hi = mid
        start = lo

    if sec_max is not None:
        lo, hi = start, n
        while lo < hi:
            mid = (lo + hi) // 2
            if get_sec(mid) < sec_max:
                lo = mid + 1
            else:
                hi = mid
        end = lo

    if start >= end:
        return None

    subset = b'\n'.join(data_lines[start:end])
    return np.loadtxt(BytesIO(subset))


def read_snr(obsfile, buffer_hours=0, screenstats=False, snr_source='auto'):
    """
    Load the contents of a SNR file into a numpy array, optionally including
    data from adjacent days.

    Parameters
    ----------
    obsfile : str
        name of the snrfile
    buffer_hours : float, optional
        hours of data to include from adjacent days. If > 0, reads last
        buffer_hours from previous day and first buffer_hours from next day.
        Time tags are adjusted: prev day uses negative seconds, next day
        uses seconds > 86400. Default is 0 (single day only).
    screenstats : bool, optional
        print verbose information about buffer data loading. Default is False.
    snr_source : str, optional
        which files may supply the adjacent days: 'auto' (default), 'final' or
        'rt', as in FileManagement.find_snr_file

    Returns
    -------
    allGood : int
        1, file was successfully loaded, 0 if not.
        apparently this variable was defined when I did not know about booleans....
    f : numpy array
        contents of the SNR file
    r : int
        number of rows in SNR file
    c : int
        number of columns in SNR file

    """
    allGood = 1
    if os.path.isfile(obsfile) and str(obsfile).endswith('.rt'):
        with open(obsfile, 'rb') as rt:
            f = np.loadtxt(BytesIO(_complete_lines(obsfile, rt.read())), comments='%')
    elif os.path.isfile(obsfile):
        f = np.loadtxt(obsfile,comments='%')
    else:
        print('No SNR file found')
        allGood = 0
        return allGood, 0, 0, 0
    if f.ndim < 2 or f.size == 0:
        print(f'Empty SNR file: {obsfile}')
        return 0, 0, 0, 0
    r,c = f.shape
    if (r > 0) & (c > 0):
        i= f[:,1] > 0
        f=f[i,:]
    if r == 0:
        print('No rows in this file!')
        allGood = 0
    if c == 0:
        print('No columns in this file!')
        allGood = 0

    # Handle buffer_hours for adjacent day data
    if allGood and buffer_hours > 0:
        station, year, doy, snr_type = _parse_snr_filename(obsfile)
        buffer_seconds = buffer_hours * 3600
        arrays_to_stack = []
        main_cols = c
        prev_loaded, next_loaded = False, False

        # Get previous day data (last buffer_hours only)
        prev_year, prev_doy = _get_adjacent_doy(year, doy, -1)
        prev_obsfile, prev_snre = FileManagement(station, 'snr_file', prev_year, prev_doy, snr_type=snr_type).find_snr_file(snr_source=snr_source)
        if prev_snre:
            threshold = 86400 - buffer_seconds
            prev_data = load_snr_time_filtered(prev_obsfile, sec_min=threshold)
            if prev_data is not None:
                if prev_data.ndim == 1:
                    prev_data = prev_data.reshape(1, -1)
                if prev_data.shape[1] != main_cols:
                    print(f'Warning: Previous day SNR file has different column count ({prev_data.shape[1]} vs {main_cols}). Skipping.')
                else:
                    # Filter positive elevation, adjust time tags to negative seconds
                    mask = prev_data[:, 1] > 0
                    prev_data = prev_data[mask, :]
                    if prev_data.size > 0:
                        prev_data[:, 3] = prev_data[:, 3] - 86400
                        arrays_to_stack.append(prev_data)
                        prev_loaded = True
        else:
            print(f'Warning: no SNR file for previous day ({prev_year}/{prev_doy:03d}), '
                  f'midnight arcs near 0h may be incomplete')

        # Add main day data
        arrays_to_stack.append(f)

        # Get next day data (first buffer_hours only)
        next_year, next_doy = _get_adjacent_doy(year, doy, +1)
        next_obsfile, next_snre = FileManagement(station, 'snr_file', next_year, next_doy, snr_type=snr_type).find_snr_file(snr_source=snr_source)
        if next_snre:
            next_data = load_snr_time_filtered(next_obsfile, sec_max=buffer_seconds)
            if next_data is not None:
                if next_data.ndim == 1:
                    next_data = next_data.reshape(1, -1)
                if next_data.shape[1] != main_cols:
                    print(f'Warning: Next day SNR file has different column count ({next_data.shape[1]} vs {main_cols}). Skipping.')
                else:
                    # Filter positive elevation, adjust time tags past 86400
                    mask = next_data[:, 1] > 0
                    next_data = next_data[mask, :]
                    if next_data.size > 0:
                        next_data[:, 3] = next_data[:, 3] + 86400
                        arrays_to_stack.append(next_data)
                        next_loaded = True
        else:
            print(f'Warning: no SNR file for next day ({next_year}/{next_doy:03d}), '
                  f'midnight arcs near 24h may be incomplete')

        # Log buffer loading status
        if screenstats:
            status = []
            if prev_loaded:
                status.append(f'prev ({prev_year}/{prev_doy})')
            if next_loaded:
                status.append(f'next ({next_year}/{next_doy})')
            if status:
                print(f'  Buffer data loaded: {", ".join(status)}')
            else:
                print(f'  Buffer data: no adjacent day SNR files available')

        # Stack all arrays
        if len(arrays_to_stack) > 1:
            f = np.vstack(arrays_to_stack)

        # Update row/col counts
        r, c = f.shape

    return allGood, f, r, c


def parse_snr_lines(lines, midnight=0.0):
    """Yield ``(time, sat, elevation, azimuth, rate, signals)`` tuples from SNR text lines.

    Comment lines (starting with ``%``) and malformed rows are skipped.
    *midnight* is added to the seconds-of-day column (default ``0.0`` leaves
    seconds-of-day unchanged).  *signals* is always a 6-element list of floats
    in SNR file column order ``[S6, S1, S2, S5, S7, S8]``.
    """
    for line in lines:
        stripped = line.lstrip()
        if not stripped or stripped.startswith('%'):
            continue
        fields = stripped.split()
        if len(fields) < 6:
            continue
        try:
            numbers = [float(one) for one in fields[:11]]
        except ValueError:
            continue
        if len(numbers) < 11:
            numbers += [0.0] * (11 - len(numbers))
        yield (midnight + numbers[3], int(numbers[0]), numbers[1], numbers[2],
               numbers[4], numbers[5:11])


class SnrTailer:
    """Tail a growing SNR file, reading only new complete lines."""

    def __init__(self):
        self.path = None
        self.byte_offset = 0
        self.lines_read = 0
        self.finished = False

    def read_new(self, path, is_final=False):
        """Read and return any new complete lines from *path*."""
        if path is None:
            self.finished = bool(is_final)
            return []
        path = Path(path)
        if path.suffix == '.gz':
            with gzip.open(path, 'rt', encoding='utf-8', errors='replace') as source:
                all_lines = source.readlines()
            new_lines = all_lines[self.lines_read:]
            self.lines_read = len(all_lines)
            self.path = path
            self.finished = True
            return new_lines

        if self.path is not None and path != self.path:
            self.byte_offset = 0
            self.lines_read = 0
        self.path = path
        try:
            with open(path, 'rb') as source:
                source.seek(0, os.SEEK_END)
                size = source.tell()
                if size < self.byte_offset:
                    self.byte_offset = 0
                    self.lines_read = 0
                source.seek(self.byte_offset)
                raw = source.read()
        except FileNotFoundError:
            # Handle the brief window at midnight where stream2snr unlinks .rt after gzipping .rt.gz
            self.finished = bool(is_final)
            return []
        raw = _complete_lines(path, raw)
        self.byte_offset += len(raw)
        new_lines = StringIO(raw.decode('utf-8', errors='replace')).readlines() if raw else []
        self.lines_read += len(new_lines)
        self.finished = bool(is_final) or path.suffix != '.rt'
        return new_lines

    def read_rows(self, path, midnight=0.0, is_final=False):
        """Convenience wrapper yielding parsed SNR tuples for new lines in *path*."""
        return list(parse_snr_lines(self.read_new(path, is_final=is_final), midnight=midnight))
