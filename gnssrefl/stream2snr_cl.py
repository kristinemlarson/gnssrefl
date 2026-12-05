"""Command line for stream2snr, which writes real-time SNR files from NTRIP streams.

    stream2snr              every station in $REFL_CODE/input/stream2snr.json
    stream2snr spby bur2    only these stations

The file names each caster and station:

    {
      "casters": {
        "ntrip.data.gnss.ga.gov.au": {"port": 443, "tls": true, "user": "...", "password": "..."}
      },
      "stations": {
        "spby": {"caster": "ntrip.data.gnss.ga.gov.au", "mountpoint": "SPBY00AUS0"}
      }
    }

A station may also give lat, lon (degrees) and ht (ellipsoidal, m). Without
them the coordinates are looked up as they are elsewhere in gnssrefl. It may
also give snr (the SNR file type, default 66) and dec (keep only epochs that
are multiples of this many seconds, default 1), and a "defaults" section sets
those two for every station that does not.
"""

import argparse
import datetime
import logging
import os
import signal
import sys
import threading
from pathlib import Path

import gnssrefl.gps as g
import gnssrefl.stream2snr as s2s


def parse_arguments(argv=None):
    parser = argparse.ArgumentParser(description='Write real-time SNR files from NTRIP streams')
    parser.add_argument('stations', nargs='*', help='stations to stream (default: all in the streams file)')
    parser.add_argument('-streams', default=None, help='streams file (default $REFL_CODE/input/stream2snr.json)')
    parser.add_argument('-loglevel', default='INFO', help='logging level (default INFO)')
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_arguments(argv)
    logging.basicConfig(level=args.loglevel.upper(), format='%(asctime)s %(levelname)s %(message)s')
    for variable in ('REFL_CODE', 'ORBITS'):
        if variable not in os.environ:
            sys.exit(f'The environment variable {variable} must be set')

    path = args.streams or Path(os.environ['REFL_CODE']) / 'input' / 'stream2snr.json'
    try:
        configs = s2s.load_streams(path, args.stations)
    except (OSError, KeyError, ValueError) as err:
        sys.exit(f'Could not read the streams file {path}: {err!r}')

    mjd = (datetime.datetime.now(s2s.UTC) - datetime.datetime(1858, 11, 17, tzinfo=s2s.UTC)).days
    leap = g.read_leapsecond_file(mjd)
    keeper = s2s.OrbitKeeper()
    streams = []
    for config in configs:
        if 'lat' not in config:
            config['lat'], config['lon'], config['ht'] = g.queryUNR_modern(config['station'])
            if config['lat'] == 0 and config['lon'] == 0:
                sys.exit(f"No coordinates for {config['station']}: add lat, lon and ht to {path}")
        streams.append(s2s.Stream(keeper=keeper, leap=leap, **config))

    active = []
    for stream in streams:
        try:
            stream.acquire_lock()
        except s2s.ProcessLockError as err:
            logging.error('%s: stream2snr is %s; this station is stopped', stream.station, err)
        else:
            active.append(stream)
    if not active:
        sys.exit('Every station is already being streamed by another stream2snr process')
    streams = active

    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    keeper.start()
    threads = [threading.Thread(target=stream.run, args=(stop,), name=stream.station) for stream in streams]
    try:
        for thread in threads:
            thread.start()
        # a stream ends by itself only when its caster refuses it
        while not stop.wait(1.0) and any(thread.is_alive() for thread in threads):
            pass
        refused = not stop.is_set()
    finally:
        keeper.stop()
        for thread in threads:
            thread.join()
        for stream in streams:
            stream.release_lock()
    if refused:
        sys.exit('Every station was refused by its caster')


if __name__ == '__main__':
    main()
