from collections.abc import Hashable
from pathlib import Path
import numpy as np
import logging
from datetime import datetime, timedelta
import xarray
import typing as T

try:
    from pymap3d import ecef2geodetic
except ImportError:
    ecef2geodetic = None
#
from .rio import opener, rinexinfo
from .common import determine_time_system, check_time_interval, check_unique_times

"""https://github.com/mvglasow/satstat/wiki/NMEA-IDs"""

SBAS = 100  # offset for ID
GLONASS = 37
QZSS = 192
BEIDOU = 0

__all__ = ["rinexobs3", "obsheader3", "obstime3"]


def rinexobs3(
    fn: T.TextIO | Path,
    use: set[str] | None = None,
    tlim: tuple[datetime, datetime] | None = None,
    useindicators: bool = False,
    meas: list[str] | None = None,
    verbose: bool = False,
    *,
    fast: bool = False,
    interval: float | int | timedelta | None = None,
):
    """
    process RINEX 3 OBS data

    fn: RINEX OBS 3 filename
    use: 'G'  or ['G', 'R'] or similar

    tlim: read between these time bounds
    useindicators: SSI, LLI are output
    meas:  'L1C'  or  ['L1C', 'C1C'] or similar

    fast:
          TODO: FUTURE, not yet enabled for OBS3
          speculative preallocation based on minimum SV assumption and file size.
          Avoids double-reading file and more complicated linked lists.
          Believed that Numpy array should be faster than lists anyway.
          Reduce Nsvmin if error (let us know)

    interval: allows decimating file read by time e.g. every 5 seconds.
                Useful to speed up reading of very large RINEX files
    """

    interval = check_time_interval(interval)

    if isinstance(use, str):
        use = {use}

    if isinstance(meas, str):
        meas = [meas]

    if not meas or not meas[0].strip():
        meas = None
    if tlim is not None and not isinstance(tlim[0], datetime):
        raise TypeError("time bounds are specified as datetime.datetime")

    last_epoch = None
    # Records of the selected systems are collected as text and parsed in one
    # vectorized pass at the end. Growing an xarray.Dataset epoch by epoch
    # (concat/merge) copies all previous data each time, i.e. O(epochs^2).
    rec_lines: list[str] = []
    rec_time: list[datetime] = []
    rec_sv: list[str] = []
    # %% loop
    with opener(fn) as f:
        hdr = obsheader3(f, use, meas)
        systems = set(hdr["fields"])

        # %% process OBS file
        time_offset = []
        for ln in f:
            if not ln.startswith(">"):  # end of file
                break

            try:
                time = _timeobs(ln)
            except ValueError:  # garbage between header and RINEX data
                logging.debug(f"garbage detected in {fn}, trying to parse at next time step")
                continue

            try:
                time_offset.append(float(ln[41:56]))
            except ValueError:
                pass
            # %% get SV records
            sv = []
            raw = []
            # Number of visible satellites this time %i3  pg. A13
            for _ in range(int(ln[33:35])):
                ln = f.readline()
                sv.append(ln[:3])
                raw.append(ln[3:].rstrip("\r\n"))

            if tlim is not None:
                if time < tlim[0]:
                    continue
                elif time > tlim[1]:
                    break

            if interval is not None:
                if last_epoch is None:  # initialization
                    last_epoch = time
                else:
                    if time - last_epoch < interval:
                        continue
                    else:
                        last_epoch += interval

            if verbose:
                print(time, end="\r")

            # this time epoch is complete, keep the records of the selected systems
            for s, r in zip(sv, raw):
                if s[:1] in systems:
                    rec_lines.append(r)
                    rec_time.append(time)
                    rec_sv.append(s)

    data = _assemble(rec_lines, rec_time, rec_sv, hdr, useindicators)

    # %% patch SV names in case of "G 7" => "G07"
    data = data.assign_coords(sv=[s.replace(" ", "0") for s in data.sv.values.tolist()])
    # %% other attributes
    data.attrs["version"] = hdr["version"]

    # Get interval from header or derive it from the data
    if "interval" in hdr.keys():
        data.attrs["interval"] = hdr["interval"]
    elif "time" in data.coords.keys():
        # median is robust against gaps
        try:
            data.attrs["interval"] = np.median(np.diff(data.time) / np.timedelta64(1, "s"))
        except TypeError:
            pass
    else:
        data.attrs["interval"] = np.nan

    data.attrs["rinextype"] = "obs"
    data.attrs["fast_processing"] = 0  # bool is not allowed in NetCDF4
    data.attrs["time_system"] = determine_time_system(hdr)
    if isinstance(fn, Path):
        data.attrs["filename"] = fn.name

    if "position" in hdr.keys():
        data.attrs["position"] = hdr["position"]
        if ecef2geodetic is not None:
            data.attrs["position_geodetic"] = hdr["position_geodetic"]

    if time_offset:
        data.attrs["time_offset"] = time_offset

    if "RCV CLOCK OFFS APPL" in hdr.keys():
        try:
            data.attrs["receiver_clock_offset_applied"] = int(hdr["RCV CLOCK OFFS APPL"])
        except ValueError:
            pass

    return data


def _timeobs(ln: str) -> datetime:
    """
    convert time from RINEX 3 OBS text to datetime
    """

    if not ln.startswith("> "):  # pg. A13
        raise ValueError('RINEX 3 line beginning "> " is not present')

    return datetime(
        int(ln[2:6]),
        int(ln[7:9]),
        int(ln[10:12]),
        hour=int(ln[13:15]),
        minute=int(ln[16:18]),
        second=int(ln[19:21]),
        microsecond=int(float(ln[19:29]) % 1 * 1000000),
    )


def obstime3(fn: T.TextIO | Path, verbose: bool = False):
    """
    return all times in RINEX file
    """

    times = []

    with opener(fn) as f:
        for ln in f:
            if ln.startswith("> "):
                try:
                    times.append(_timeobs(ln))
                except (ValueError, IndexError):
                    logging.debug(f"was not a time:\n{ln}")
                    continue

    times = np.asarray(times, dtype="datetime64[ms]")

    check_unique_times(times)

    return times


FIELD_WIDTH = 16  # F14.3 observation + I1 LLI + I1 SSI, RINEX 3 Table A3


def _assemble(
    lines: list[str],
    times: list[datetime],
    svs: list[str],
    hdr: dict[Hashable, T.Any],
    useindicators: bool,
) -> xarray.Dataset:
    """
    build the (time, sv) Dataset from all observation records at once.

    Each record is one satellite at one epoch; systems share variables of the same
    name (e.g. C1C for G and R), with NaN where a satellite lacks that observable.
    """
    if not lines:
        return xarray.Dataset({}, coords={"time": [], "sv": []})

    utimes = sorted(set(times))
    usvs = sorted(set(svs))
    tmap = {t: i for i, t in enumerate(utimes)}
    smap = {s: i for i, s in enumerate(usvs)}
    ti = np.fromiter((tmap[t] for t in times), dtype=np.intp, count=len(times))
    si = np.fromiter((smap[s] for s in svs), dtype=np.intp, count=len(svs))
    syschar = np.array([s[:1] for s in svs])

    ncol = max([hdr["Fmax"]] + [len(f) for f in hdr["fields"].values()])
    vals, lli, ssi = _parse_records(lines, ncol)

    shape = (len(utimes), len(usvs))
    out: dict[str, np.ndarray] = {}

    def _put(name: str, rows: np.ndarray, src: np.ndarray) -> None:
        if name not in out:
            out[name] = np.full(shape, np.nan)
        out[name][ti[rows], si[rows]] = src[rows]

    for sk, fields in hdr["fields"].items():  # for each satellite system type (G,R,S, etc.)
        rows = np.flatnonzero(syschar == sk)
        if rows.size == 0:
            continue

        for k, c in zip(fields, _field_columns(hdr["fields_ind"][sk], len(fields))):
            _put(k, rows, vals[:, c])
            if useindicators:
                # LLI (loss of lock) and SSI (signal strength)
                if k.startswith(("L1", "L2")):
                    _put(k + "lli", rows, lli[:, c])
                _put(k + "ssi", rows, ssi[:, c])

    return xarray.Dataset(
        {k: (("time", "sv"), v) for k, v in out.items()},
        coords={"time": np.array(utimes, dtype="datetime64[ns]"), "sv": usvs},
    )


def _field_columns(ind: T.Any, nfields: int) -> list[int]:
    """
    column (observation slot) of each selected field in the records of one system.
    `ind` is hdr["fields_ind"][system]: a slice for all fields, or a boolean mask
    over the (obs, LLI, SSI) triplets of the selected fields.
    """
    if isinstance(ind, slice):
        return list(range(nfields))
    return np.flatnonzero(np.asarray(ind)[::3]).tolist()[:nfields]


def _parse_records(lines: list[str], ncol: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    parse fixed-width observation records: ncol slots of F14.3, I1 (LLI), I1 (SSI).
    Missing or blank entries are NaN.
    Returns observation values, LLI and SSI, each with shape (len(lines), ncol).
    """
    width = ncol * FIELD_WIDTH
    buf = "".join(ln[:width].ljust(width) for ln in lines).encode("ascii", errors="replace")
    a = np.frombuffer(buf, dtype=np.uint8).reshape(len(lines), ncol, FIELD_WIDTH)

    num = np.ascontiguousarray(a[:, :, :14])
    txt = num.view("S14").reshape(len(lines), ncol)
    txt = np.where((num == ord(" ")).all(axis=2), b"nan", txt)
    try:
        vals = txt.astype(np.float64)
    except ValueError:  # malformed entry somewhere: convert one by one
        vals = np.array([_float_or_nan(x) for x in txt.ravel()]).reshape(txt.shape)

    def _digit(c: np.ndarray) -> np.ndarray:
        return np.where((c >= ord("0")) & (c <= ord("9")), c.astype(np.float64) - ord("0"), np.nan)

    return vals, _digit(a[:, :, 14]), _digit(a[:, :, 15])


def _float_or_nan(x: bytes) -> float:
    try:
        return float(x)
    except ValueError:
        return np.nan


def obsheader3(
    f: T.TextIO, use: set[str] | None = None, meas: list[str] | None = None
) -> dict[Hashable, T.Any]:
    """
    get RINEX 3 OBS types, for each system type
    optionally, select system type and/or measurement type to greatly
    speed reading and save memory (RAM, disk)
    """
    if isinstance(f, (str, Path)):
        with opener(f, header=True) as h:
            return obsheader3(h, use, meas)

    fields = {}
    Fmax = 0

    # %% first line
    hdr = rinexinfo(f)

    for ln in f:
        if "END OF HEADER" in ln:
            break

        hd = ln[60:80]
        c = ln[:60]
        if "SYS / # / OBS TYPES" in hd:
            k = c[0]
            fields[k] = c[6:60].split()
            NobsTypes = int(c[3:6])
            # %% maximum number of fields in a file, to allow fast Numpy parse.
            Fmax = max(NobsTypes, Fmax)

            NfieldsPerLine = 13
            """
            GNSS OBSERVATION DATA FILE - HEADER SECTION DESCRIPTION

            Rinex 3.03, Table A2 on pages A6, A7
            Rinex 3.04, Table A2 on page A7
            Rinex 3.05, Table A2  on pages 52, 53
            """
            for _ in range(NobsTypes // NfieldsPerLine):
                ln = f.readline()
                assert "SYS / # / OBS TYPES" in ln[60:]
                fields[k] += ln[6:60].split()

            if k == "S":
                # https://server.gage.upc.edu/gLAB/HTML/Observation_Rinex_v3.05.html
                assert len(fields[k]) in {NobsTypes, NobsTypes * 2}
            else:
                assert len(fields[k]) == NobsTypes

            continue

        if hd.strip() not in hdr:  # Header label
            hdr[hd.strip()] = c  # don't strip for fixed-width parsers
            # string with info
        else:  # concatenate to the existing string
            hdr[hd.strip()] += " " + c

    # %% list with x,y,z cartesian (OPTIONAL)
    # Rinex 3.03, pg. A6, Table A2
    try:
        # some RINEX files have bad headers with mulitple APPROX POSITION XYZ.
        # we choose to use the first such header.
        hdr["position"] = [float(j) for j in hdr["APPROX POSITION XYZ"].split()][:3]
        if ecef2geodetic is not None and len(hdr["position"]) == 3:
            hdr["position_geodetic"] = ecef2geodetic(*hdr["position"])
    except (KeyError, ValueError):
        pass
    # %% time
    try:
        t0s = hdr["TIME OF FIRST OBS"]
        # NOTE: must do second=int(float()) due to non-conforming files
        hdr["t0"] = datetime(
            year=int(t0s[:6]),
            month=int(t0s[6:12]),
            day=int(t0s[12:18]),
            hour=int(t0s[18:24]),
            minute=int(t0s[24:30]),
            second=int(float(t0s[30:36])),
            microsecond=int(float(t0s[30:43]) % 1 * 1000000),
        )
    except (KeyError, ValueError):
        pass

    try:
        hdr["interval"] = float(hdr["INTERVAL"][:10])
    except (KeyError, ValueError):
        pass
    # %% select specific satellite systems only (optional)
    if use:
        if not set(fields.keys()).intersection(use):
            raise KeyError(f"system type {use} not found in RINEX file")

        fields = {k: fields[k] for k in use if k in fields}

    # perhaps this could be done more efficiently, but it's probably low impact on overall program.
    # simple set and frozenset operations do NOT preserve order, which would completely mess up reading!
    sysind: dict[str, T.Any] = {}
    if isinstance(meas, (tuple, list, np.ndarray)):
        for sk in fields:  # iterate over each system
            # ind = np.isin(fields[sk], meas)  # boolean vector
            ind = np.zeros(len(fields[sk]), dtype=bool)
            for m in meas:
                for i, field in enumerate(fields[sk]):
                    if field.startswith(m):
                        ind[i] = True

            fields[sk] = np.array(fields[sk])[ind].tolist()
            sysind[sk] = np.zeros(Fmax * 3, dtype=bool)  # *3 due to LLI, SSI
            for j, i in enumerate(ind):
                sysind[sk][j * 3 : j * 3 + 3] = i
    else:
        sysind = {k: np.s_[:] for k in fields}

    hdr["fields"] = fields
    hdr["fields_ind"] = sysind
    hdr["Fmax"] = Fmax

    return hdr
