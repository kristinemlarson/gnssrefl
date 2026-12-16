import argparse
import datetime

import matplotlib.pyplot as matplt
import numpy as np
import os
import sys

import gnssrefl.sd_libs as sd
import gnssrefl.gps as g
import gnssrefl.spline_functions as spl

from gnssrefl.utils import str2bool

def parse_arguments():
    parser = argparse.ArgumentParser()
    parser.add_argument("station", help="station name", default=None, type=str)
    parser.add_argument("year", default=None, type=int, help="year")
    parser.add_argument("-extension", default=None, type=str, help="analysis strategy name")
    parser.add_argument("-doy1", default=None, type=int, help="optional minimum day of year")
    parser.add_argument("-doy2", default=None, type=int, help="optional maximum day of year")
    parser.add_argument("-plt", default=None, type=str, help="plt to screen")
    parser.add_argument("-rt", default=None, type=str, help="real-time")
    parser.add_argument("-lag", default=None, type=str, help="use lag soln")

    args = parser.parse_args().__dict__

    # convert all expected boolean inputs from strings to booleans
    boolean_args = ['plt']
    args = str2bool(args, boolean_args)

    return {key: value for key, value in args.items() if value is not None}

def imerge(station: str, year: int, extension: str=None, doy1: int=None, doy2: int=None, plt: bool=False,rt: bool=False, lag: bool=False):
    """
    Parameters
    ----------
    station : str
        4 character station name
    year : int
        full year
    extension : str
        analysis strategy name 
    doy1 : int
        day of year, starting
    doy2 : int
        day of year, ending
    rt : bool
        whether you are plotting real-time instead of regular invsnr results
    lag : bool
        whether you are plotting lag instead of nowcast results


    Should change this so that rt takes a string for either the or nowcast.
    Then remove the boolean lag input.

    """
    cyear = str(year)
    if rt:
        xdir = os.environ['REFL_CODE'] + '/Files/' + station + '/invsnr_rt/' 
    else:
        xdir = os.environ['REFL_CODE'] + '/Files/' + station + '/invsnr/' 
    if doy1 is None:
        doy1 = 1
    dec31 = g.dec31(year)
    if doy2 is None:
        doy2 = dec31

    if rt:
        all_lines = read_invfile_rt(station,year,extension, doy1,doy2,xdir,lag)
        mjd = all_lines[:,0]
        rh = all_lines[:,1]
    else:
        mjd, rh,all_lines = read_invfile(station,year,extension, doy1,doy2,xdir)
    if plt:
        fig,ax = matplt.subplots(figsize=(10,6))
        matplt.plot(sd.mjd_to_obstimes(mjd), rh,'-')
        if rt:
            matplt.title('Quasi sea level invsnr_rt: '+station)
        else:
            matplt.title('Quasi sea level invsnr: '+station)
        matplt.ylabel('meters')
        ax.grid()
        fig.autofmt_xdate()
        if rt:
            outplt = f'{xdir}{station}_{cyear}_{extension}_rt.png'
        else:
            outplt = f'{xdir}{station}_{cyear}_{extension}_rt.png'
        print('plot goes to ', outplt)
        matplt.savefig(outplt)

        matplt.show()


def read_invfile_rt(station,year,extension, doy1, doy2,xdirout,lag):
    """
    """
    cyear = str(year)
    if lag:
        fext = '_2hr_lag'
    else:
        fext = '_nowcast'
    if extension is None:
        xdir = os.environ['REFL_CODE'] + '/Files/' + station + '/invsnr_rt/' + cyear + '/' 
        outfile = xdirout + 'mergert_' + station + '_' + cyear + fext + '.txt'
    else:
        xdir = os.environ['REFL_CODE'] + '/Files/' + station + '/invsnr_rt/' + cyear + '/' + extension + '/'
        outfile = xdirout + 'mergert_' + station + '_' + extension + '_' + cyear +  fext + '.txt'
    first = True
    nfiles = 0
    for doy in range(doy1, doy2+1):
        cdoy = '{:03d}'.format(doy)
        ifilename = xdir + cdoy + fext + '.txt'
        if os.path.exists(ifilename):
            nfiles = nfiles + 1
            xxx = np.loadtxt(ifilename, usecols = (1,2), comments='%')
            mjd = xxx[:,0];
            rh = xxx[:,1]
            if first:
                alll = xxx
                first = False
            else:
                alll = np.vstack((alll, xxx)) 

    if (nfiles == 0):
        print('nothing was found') ; sys.exit()

    print('This option does not write out a file, but that can be changed')
    print('Merged output goes to \n', outfile)
    header = '% MJD RH(m)'
    fmt =    '%13.6f  %8.3f   '
    # use this instead
    np.savetxt(outfile, alll, fmt=fmt, delimiter=' ', newline='\n',header=header, comments='%')

    return alll

def read_invfile(station,year,extension, doy1, doy2,xdirout):
    """
    pick up output of invsnr.  assume it is three days
    long but only use the middle part
    filename must be stored as {doy}.txt

    also writes the file now.

    Parameters
    ----------
    year : int
        calendar year
    extension : str
        analysis strategy name
    doy1 : int
        first day of year
    doy2 : int
        last day of year
    """
    cyear = str(year)
    oft = '/invsnr/'
    if extension is None:
        xdir = os.environ['REFL_CODE'] + '/Files/' + station + oft + cyear + '/'
        outfile = xdirout + 'merge_' + station + '_' + cyear + '.txt'
    else:
        xdir = os.environ['REFL_CODE'] + '/Files/' + station + oft + cyear + '/' + extension + '/'
        outfile = xdirout + 'merge_' + station + '_' + extension + '_' + cyear + '.txt'
    allrh = []
    allmjd = []
    alll = []

    first = True
    nfiles = 0
    for doy in range(doy1, doy2+1):
        cdoy = '{:03d}'.format(doy)
        ifilename = xdir + cdoy + '.txt'
        if os.path.exists(ifilename):
            xxx = np.loadtxt(ifilename, comments='%')
    # only use middle doy
            i = xxx[:,7] == doy; 
            xxx = xxx[i,:]

            mjd = xxx[:,8];
            rh = xxx[:,6]

            if first:
                alll = xxx
                first = False
            else:
                alll = np.vstack((alll, xxx)) 

            allrh = np.hstack((allrh,rh))
            allmjd = np.hstack((allmjd,mjd))
            nfiles = nfiles + 1

    if (nfiles == 0):
        print('No result files were found. Exiting')
        sys.exit()


    # write to a file...in xdirout
    H0, Hdate = sd.find_ortho_height(station,extension)
    nr,nc = alll.shape
    d = alll[:,6]
    datum_rh = H0 - np.reshape(d, (nr,1))
    alll = np.hstack((alll, datum_rh))

    print('Merged output goes to \n', outfile)
    head = getheader(station)
    fmt = '%4.0f %2.0f %2.0f %2.0f %2.0f %2.0f %8.3f %3.0f %13.6f  %2.0f  %8.3f '
    # use this instead
    np.savetxt(outfile, alll, fmt=fmt, delimiter=' ', newline='\n',header=head, comments='%')


    return allmjd, allrh, alll


def getheader(station):
    """
    """
    xxx = str(datetime.datetime.now().strftime("%Y-%m-%d %H:%M"))
    line1 = ' Merged invsnr results for ' + station + ' calculated on {xxx} \n'
    line2 = ' gnssrefl, https://github.com/kristinemlarson \n'
    line3 = ' YYYY  MM  DD  HH  MM  SS    RH(m)  doy  MJD  Nval  Quasi-SL(m) \n'
    line4 = '  (1) (2)  (3) (4) (5) (6)   (7)    (8)  (9)  (10)   (11)       \n'


#   put all the lines together ....
    all_lines = line1 + line2 + line3 + line4 
    return all_lines



def main():
    args = parse_arguments()
    imerge(**args)


if __name__ == "__main__":
    main()


