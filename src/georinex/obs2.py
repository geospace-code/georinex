import typing as T
from collections.abc import Hashable
from pathlib import Path
import numpy as np
import logging
from math import ceil
from datetime import datetime, timedelta
import xarray


try:
    from pymap3d import ecef2geodetic
except ImportError:
    ecef2geodetic = None

from .rio import opener, rinexinfo
from .common import (
    determine_time_system,
    check_ram,
    check_time_interval,
    check_unique_times,
    parse_obs_records,
)

__all__ = ["rinexobs2", "rinexsystem2", "obsheader2", "obstime2"]


def rinexobs2(
    fn: T.TextIO | Path,
    use: set[str] | None = None,
    tlim: tuple[datetime, datetime] | None = None,
    useindicators: bool = False,
    meas: list[str] | None = None,
    verbose: bool = False,
    *,
    fast: bool = True,
    interval: float | int | timedelta | None = None,
) -> xarray.Dataset:
    """
    process RINEX OBS 2 data

    fn: RINEX OBS 2 filename
    use: satellite systems to read e.g. {'G', 'R'}, default all

    tlim: read between these time bounds
    useindicators: SSI, LLI are output
    meas:  'L1'  or  ['L1', 'C1'] or similar

    fast: no effect, kept for compatibility. The file is read in a single pass
          without preallocation.

    interval: allows decimating file read by time e.g. every 5 seconds.
              Useful to speed up reading of very large RINEX files
    """
    if isinstance(use, str):
        use = {use}

    if not use:
        use = {"C", "E", "G", "J", "R", "S"}

    if tlim is not None and not isinstance(tlim[0], datetime):
        raise TypeError("time bounds are specified as datetime.datetime")

    interval = check_time_interval(interval)

    hdr = obsheader2(fn, useindicators, meas)

    systems = set(use) if hdr["systems"] == "M" else set(use) & {hdr["systems"]}
    if not systems:
        logging.debug(f"systems {use} in {fn} were not present")
        return xarray.Dataset(
            {},
            coords={
                "time": np.array([], dtype="datetime64[ns]"),
                "sv": np.array([], dtype="<U3"),
            },
        )

    Nl_sv = hdr["Nl_sv"]
    # Records of the selected systems are collected as text and parsed in one
    # vectorized pass at the end, so the file is read only once for all systems.
    rec_lines: list[str] = []
    rec_time: list[datetime] = []
    rec_sv: list[str] = []
    # %% start reading
    with opener(fn) as f:
        _skip_header(f)

        last_epoch = None
        # %% time handling / skipping
        for ln in f:
            try:
                time_epoch = _timeobs(ln)
            except ValueError:
                continue

            if tlim is not None:
                if time_epoch < tlim[0]:  # before specified start-time
                    _skip(f, ln, Nl_sv)
                    continue
                elif time_epoch > tlim[1]:  # reached end-time of read
                    break

            if interval is not None:
                if last_epoch is None:  # initialization
                    last_epoch = time_epoch
                else:
                    if time_epoch - last_epoch < interval:
                        _skip(f, ln, Nl_sv)
                        continue
                    else:
                        last_epoch += interval

            if verbose:
                print(time_epoch, end="\r")
            # %% get SV indices
            try:
                sv = _getsvind(f, ln)
            except ValueError as e:
                logging.debug(e)
                continue
            # %% keep the records of the selected systems
            for s in sv:
                # NOT readline(80), but readline()[:80] is needed!
                raw = [f.readline().rstrip("\r\n")[:80].ljust(80) for _ in range(Nl_sv)]
                if s[0] not in systems:
                    continue
                try:
                    name = f"{s[0]}{int(s[1:]):02d}"  # "G 7" => "G07"
                except ValueError:
                    logging.debug(f"{time_epoch}: bad satellite ID {s}")
                    continue

                rec_lines.append("".join(raw))
                rec_time.append(time_epoch)
                rec_sv.append(name)

    obs = _assemble(rec_lines, rec_time, rec_sv, hdr, useindicators, fn)
    # %% attributes
    obs.attrs["version"] = hdr["version"]

    # Get interval from header or derive it from the data
    if "interval" in hdr.keys():
        obs.attrs["interval"] = hdr["interval"]
    elif obs.time.size > 1:
        # median is robust against gaps
        obs.attrs["interval"] = np.median(np.diff(obs.time) / np.timedelta64(1, "s"))
    else:
        obs.attrs["interval"] = np.nan

    obs.attrs["rinextype"] = "obs"
    obs.attrs["fast_processing"] = 0  # bool is not allowed in NetCDF4
    obs.attrs["time_system"] = determine_time_system(hdr)
    if isinstance(fn, Path):
        obs.attrs["filename"] = fn.name
    if "rxmodel" in hdr.keys():
        obs.attrs["rxmodel"] = hdr["rxmodel"]
    if "position" in hdr.keys():
        obs.attrs["position"] = hdr["position"]

    if "position_geodetic" in hdr.keys():
        obs.attrs["position_geodetic"] = hdr["position_geodetic"]

    return obs


def rinexsystem2(
    fn: T.TextIO | Path,
    system: str,
    tlim: tuple[datetime, datetime] | None = None,
    useindicators: bool = False,
    meas: list[str] | None = None,
    verbose: bool = False,
    *,
    fast: bool = True,
    interval: float | int | timedelta | None = None,
) -> xarray.Dataset:
    """
    process RINEX OBS 2 data of one satellite system, e.g. 'G' or 'R'.
    See rinexobs2() for the other parameters.
    """
    if not isinstance(system, str):
        raise TypeError("System type() must be str")

    return rinexobs2(
        fn,
        use={system},
        tlim=tlim,
        useindicators=useindicators,
        meas=meas,
        verbose=verbose,
        fast=fast,
        interval=interval,
    )


def _assemble(
    lines: list[str],
    times: list[datetime],
    svs: list[str],
    hdr: dict[Hashable, T.Any],
    useindicators: bool,
    fn: T.TextIO | Path,
) -> xarray.Dataset:
    """
    build the (time, sv) Dataset from all observation records at once.
    Each record is one satellite at one epoch, all its Nl_sv lines joined.
    Satellites or epochs without any data are dropped.
    """
    utimes = sorted(set(times))
    usvs = sorted(set(svs))
    tmap = {t: i for i, t in enumerate(utimes)}
    smap = {s: i for i, s in enumerate(usvs)}
    ti = np.fromiter((tmap[t] for t in times), dtype=np.intp, count=len(times))
    si = np.fromiter((smap[s] for s in svs), dtype=np.intp, count=len(svs))

    shape = (len(utimes), len(usvs))
    # one observation variable per field, plus LLI and SSI (the same as earlier
    # versions of this reader: LLI for L1, L2, L5 only, no indicators for S1, S2, S5)
    fields = hdr["fields"]
    Nvar = len(fields) * (3 if useindicators else 1)
    check_ram(Nvar * shape[0] * shape[1] * 8, fn)  # 8 bytes => 64-bit float

    if lines:
        vals, lli, ssi = parse_obs_records(lines, max(hdr["Nobs"], 1))
    else:
        vals = lli = ssi = np.empty((0, max(hdr["Nobs"], 1)))

    def _grid(src: np.ndarray | None) -> np.ndarray:
        g = np.full(shape, np.nan)
        if src is not None:
            g[ti, si] = src
        return g

    out: dict[str, np.ndarray] = {}
    for field, c in zip(fields, hdr["fields_ind"]):
        out[field] = _grid(vals[:, c])
        if useindicators and field not in {"S1", "S2", "S5"}:
            if field in {"L1", "L2", "L5"}:
                out[f"{field}lli"] = _grid(lli[:, c])
            out[f"{field}ssi"] = _grid(None if field.startswith("S") else ssi[:, c])

    obs = xarray.Dataset(
        {k: (("time", "sv"), v) for k, v in out.items()},
        coords={
            "time": np.array(utimes, dtype="datetime64[ns]"),
            "sv": np.array(usvs, dtype="<U3"),
        },
    )

    obs = obs.dropna(dim="sv", how="all")
    obs = obs.dropna(dim="time", how="all")  # when tlim specified

    return obs


def obsheader2(
    f: T.TextIO | Path, useindicators: bool = False, meas: list[str] | None = None
) -> dict[Hashable, T.Any]:
    """
    End users should use rinexheader()
    """

    if isinstance(f, (str, Path)):
        with opener(f, header=True) as h:
            return obsheader2(h, useindicators, meas)

    f.seek(0)
    # %% selection
    if isinstance(meas, str):
        meas = [meas]

    if not meas or not meas[0].strip():
        meas = None

    hdr = rinexinfo(f)
    Nobs = 0  # not None due to type checking

    for ln in f:
        if "END OF HEADER" in ln:
            break

        hd = ln[60:80].strip()
        c = ln[:60]
        # %% measurement types
        if "# / TYPES OF OBSERV" in hd:
            if Nobs == 0:
                Nobs = int(c[:6])
                hdr[hd] = c[6:].split()
            else:
                hdr[hd] += c[6:].split()
        elif hd not in hdr:  # Header label
            hdr[hd] = c  # string with info
        else:  # concatenate
            hdr[hd] += " " + c
    # %% useful values
    try:
        hdr["systems"] = hdr["RINEX VERSION / TYPE"][40]
    except KeyError:
        pass

    hdr["Nobs"] = Nobs
    # %% list with receiver location in x,y,z cartesian ECEF (OPTIONAL)
    try:
        hdr["position"] = [float(j) for j in hdr["APPROX POSITION XYZ"].split()]
        if ecef2geodetic is not None:
            hdr["position_geodetic"] = ecef2geodetic(*hdr["position"])
    except (KeyError, ValueError):
        pass
    # %% observation types
    try:
        hdr["fields"] = hdr["# / TYPES OF OBSERV"]
        if hdr["Nobs"] != len(hdr["fields"]):
            logging.error(
                f"{f.name} number of observations declared in header does not match fields"
            )
            hdr["Nobs"] = len(hdr["fields"])

        if isinstance(meas, (tuple, list, np.ndarray)):
            ind: T.Any = np.zeros(len(hdr["fields"]), dtype=bool)
            for m in meas:
                for i, field in enumerate(hdr["fields"]):
                    if field.startswith(m):
                        ind[i] = True

            hdr["fields_ind"] = np.nonzero(ind)[0]
        else:
            ind = np.s_[:]
            hdr["fields_ind"] = np.arange(hdr["Nobs"])

        hdr["fields"] = np.array(hdr["fields"])[ind].tolist()
    except KeyError:
        pass

    # 5 observations per line (incorporating LLI, SSI).
    # After the Nobs correction above: a wrong declared count must not misalign the records.
    hdr["Nl_sv"] = ceil(hdr["Nobs"] / 5)

    hdr["Nobsused"] = hdr["Nobs"]
    if useindicators:
        hdr["Nobsused"] *= 3

    # %%
    try:
        hdr["# OF SATELLITES"] = int(hdr["# OF SATELLITES"][:6])
    except (KeyError, ValueError):
        pass
    # %% time
    try:
        hdr["t0"] = _timehdr(hdr["TIME OF FIRST OBS"])
    except (KeyError, ValueError):
        pass

    try:
        hdr["t1"] = _timehdr(hdr["TIME OF LAST OBS"])
    except (KeyError, ValueError):
        pass

    try:  # This key is OPTIONAL
        hdr["interval"] = float(hdr["INTERVAL"][:10])
    except (KeyError, ValueError):
        pass

    try:
        s = " "
        hdr["rxmodel"] = s.join(hdr["REC # / TYPE / VERS"].split()[1:-1])
    except (KeyError, ValueError):
        pass

    return hdr


def _getsvind(f: T.TextIO, ln: str) -> list[str]:
    if len(ln) < 32:
        raise ValueError(f"satellite index line truncated:  {ln}")

    Nsv = int(ln[29:32])  # Number of visible satellites this time %i3
    # get first 12 SV ID's
    sv = _getSVlist(ln, min(12, Nsv), [])

    # any more SVs?
    n = Nsv - 12
    while n > 0:
        sv = _getSVlist(f.readline(), min(12, n), sv)
        n -= 12

    if Nsv != len(sv):
        raise ValueError("satellite list read incorrectly")

    return sv


def _getSVlist(ln: str, N: int, sv: list[str]) -> list[str]:
    """parse a line of text from RINEX2 SV list"""
    sv.extend([ln[32 + i * 3 : 35 + i * 3] for i in range(N)])

    # compatibility for early rinex where a space
    # in SSI position is assumed to be GPS
    for i, s in enumerate(sv):
        if s[0] == " ":
            sv[i] = "G" + s[1:3]

    return sv


def obstime2(fn: T.TextIO | Path, verbose: bool = False):
    """
    read all times in RINEX2 OBS file
    """

    times = []
    with opener(fn) as f:
        # Capture header info
        hdr = obsheader2(f)

        for ln in f:
            try:
                time_epoch = _timeobs(ln)
            except ValueError:
                continue

            times.append(time_epoch)

            _skip(f, ln, hdr["Nl_sv"])

    times = np.asarray(times, dtype="datetime64[ms]")

    check_unique_times(times)

    return times


def _skip(f: T.TextIO, ln: str, Nl_sv: int, sv: list[str] | None = None):
    """
    skip ahead to next time step
    """
    if sv is None:
        sv = _getsvind(f, ln)

    # f.seek(len(sv)*Nl_sv*80, 1)  # not for io.TextIOWrapper ?
    for _ in range(len(sv) * Nl_sv):
        f.readline()


def _timehdr(ln: str) -> datetime:
    """
    handles malformed header dates
    NOTE: must do second=int(float()) due to non-conforming files that don't line up decimal point.
    """

    try:
        second = int(float(ln[30:36]))
    except ValueError:
        second = 0

    if not 0 <= second <= 59:
        second = 0

    try:
        usec = int(float(ln[30:43]) % 1 * 1000000)
    except ValueError:
        usec = 0

    if not 0 <= usec <= 999999:
        usec = 0

    return datetime(
        year=int(ln[:6]),
        month=int(ln[6:12]),
        day=int(ln[12:18]),
        hour=int(ln[18:24]),
        minute=int(ln[24:30]),
        second=second,
        microsecond=usec,
    )


def _timeobs(ln: str) -> datetime:
    year = int(ln[1:3])
    if year < 80:
        year += 2000
    else:
        year += 1900

    try:
        usec = int(float(ln[16:26]) % 1 * 1000000)
    except ValueError:
        usec = 0

    t = datetime(
        year=year,
        month=int(ln[4:6]),
        day=int(ln[7:9]),
        hour=int(ln[10:12]),
        minute=int(ln[13:15]),
        second=int(ln[16:18]),
        microsecond=usec,
    )
    # %% check if valid time
    eflag = int(ln[28])
    if eflag not in {0, 1, 5, 6}:  # EPOCH FLAG
        raise ValueError(f"{t}: epoch flag {eflag}")

    return t


def _skip_header(f: T.TextIO):
    for ln in f:
        if "END OF HEADER" in ln:
            break
