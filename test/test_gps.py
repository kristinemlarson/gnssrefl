import subprocess
from unittest import mock

import gzip
import io
import os
import shutil
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import wget

from gnssrefl.gps import *


def test_get_sopac_navfile_working(mocker):
    mocker.patch("wget.download")
    mocker.patch("os.path.exists")
    mocker.patch("subprocess.call")
    os.path.exists.return_value = True
    assert (
        get_sopac_navfile("auto1050.20n", "2020", "20", "105")
        == "auto1050.20n"
    )
    wget.download.assert_called_once_with(
        "ftp://garner.ucsd.edu/pub/rinex/2020/105/auto1050.20n.Z",
        "auto1050.20n.Z",
    )
    os.path.exists.assert_called_once_with("auto1050.20n")
    subprocess.call.assert_called_once_with(["uncompress", "auto1050.20n.Z"])


# this should be changed to run on january 1, 2021 which probably 
# has a corrupt file on the sopac database
def test_get_sopac_navfile_error(mocker):
    mocker.patch("wget.download")
    mocker.patch("os.path.exists")
    mocker.patch("subprocess.call")
    wget.download.side_effect = urllib.error.URLError("404")
    os.path.exists.return_value = False
    assert (
        get_sopac_navfile("p1031050.20.snr66", "2020", "20", "105")
        == "p1031050.20.snr66"  # should this return None instead?
    )
    wget.download.assert_called_once_with(
        "ftp://garner.ucsd.edu/pub/rinex/2020/105/p1031050.20.snr66.Z",
        "p1031050.20.snr66.Z",
    )
    os.path.exists.assert_called_once_with("p1031050.20.snr66")
    assert subprocess.call.mock_calls == [
        mock.call(["rm", "-f", "p1031050.20.snr66.Z"]),
        mock.call(["rm", "-f", "p1031050.20.snr66"]),
    ]


def test_store_snrfile_moves_across_filesystems(tmp_path):
    """
    Regression test for issue 417 (bug introduced in commit 165cd4a7).

    Checks that store_snrfile moves an SNR file when the file and REFL_CODE
    are on two different filesystems, which is what the Docker bind-mount
    layout produces and what os.replace cannot do.
    """
    second_device = Path("/dev/shm")
    if not second_device.is_dir() or second_device.stat().st_dev == tmp_path.stat().st_dev:
        pytest.skip("no second filesystem available to exercise a cross-device move")

    refl_code = second_device / f"refl_code_{os.getpid()}"
    refl_code.mkdir()
    try:
        snrfile = tmp_path / "p1010010.25.snr66"
        snrfile.write_text("snr data")
        with mock.patch.dict(os.environ, {"REFL_CODE": str(refl_code)}):
            store_snrfile(str(snrfile), 2025, "p101")
        assert (refl_code / "2025" / "snr" / "p101" / "p1010010.25.snr66").is_file()
    finally:
        shutil.rmtree(refl_code, ignore_errors=True)


def test_checkEGM_creates_missing_files_directory(tmp_path, mocker):
    """
    Regression test for issue 418.

    checkEGM must create REFL_CODE/Files when it does not already exist, which
    is the case in a fresh Docker container. The old code passed the directory
    as the bufsize argument of subprocess.call, raising TypeError.
    """
    mocker.patch("wget.download")
    refl_code = tmp_path / "refl_code"
    refl_code.mkdir()
    with mock.patch.dict(os.environ, {"REFL_CODE": str(refl_code)}):
        checkEGM()
    assert (refl_code / "Files").is_dir()


def test_get_wuhan_orbits_uses_previous_year_on_january_first(tmp_path, mocker):
    """The NRT orbit for January 1 is the previous year's December 31 file."""
    download = mocker.patch("gnssrefl.gps.download_with_timeout")
    mocker.patch("subprocess.call")

    with mock.patch.dict(os.environ, {"ORBITS": str(tmp_path)}):
        filename, orbit_dir, found = get_wuhan_orbits(2025, 1, 1, 0)

    expected = "WUM0MGXNRT_20243660000_02D_05M_ORB.SP3"
    assert filename == expected
    assert orbit_dir == str(tmp_path / "2024" / "sp3")
    assert found is False
    # nothing was downloaded from Wuhan, so the IGN archive is tried next
    assert download.call_args_list == [
        mock.call(f"ftp://igs.gnsswhu.cn/pub/gnss/products/mgex/2347/{expected}.gz", f"{expected}.gz"),
        mock.call(f"ftp://igs.ign.fr/pub/igs/products/2347/{expected}.gz", f"{expected}.gz"),
    ]


def test_get_wuhan_orbits_tries_ign_when_wuhan_stops_answering(tmp_path, mocker, monkeypatch):
    """A Wuhan download that times out is followed by the IGN download."""
    asked = []

    def urlopen(url, timeout):
        asked.append((urlparse(url).hostname, timeout))
        if "igs.gnsswhu.cn" in url:
            raise TimeoutError("timed out")
        return io.BytesIO(gzip.compress(b"orbit"))

    mocker.patch("urllib.request.urlopen", side_effect=urlopen)
    monkeypatch.chdir(tmp_path)

    with mock.patch.dict(os.environ, {"ORBITS": str(tmp_path)}):
        filename, orbit_dir, found = get_wuhan_orbits(2025, 1, 2, 0)

    assert found is True
    assert asked == [("igs.gnsswhu.cn", 20), ("igs.ign.fr", 20)]
    assert (tmp_path / "2025" / "sp3" / filename).read_bytes() == b"orbit"
