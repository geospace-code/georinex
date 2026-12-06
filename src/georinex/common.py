import typing as T
from collections.abc import Hashable
from pathlib import Path
from datetime import timedelta
import numpy as np
import logging

try:
    import psutil
except ImportError:
    psutil = None


def check_unique_times(times) -> bool:
    Nuniq = np.unique(times).size
    Ntimes = times.size

    if not (ok := Ntimes == Nuniq):
        logging.error(f"only {Nuniq} times out of {Ntimes} are unique times")

    return ok


def rinex_string_to_float(s: str) -> float:
    return float(s.replace("D", "E"))


def check_ram(memneed: int, fn: T.TextIO | Path):
    if psutil is None:
        return

    mem = psutil.virtual_memory()

    if memneed > 0.5 * mem.available:  # because of array copy Numpy => Xarray
        errmsg = (
            f"needs {memneed / 1e9} GBytes RAM, but only {mem.available / 1e9} Gbytes available \n"
            "try fast=False to reduce RAM usage, raise a GitHub Issue to let us help"
        )
        if isinstance(fn, Path):
            errmsg = f"{fn}" + errmsg
        raise RuntimeError(errmsg)


def determine_time_system(header: dict[Hashable, T.Any]) -> str:
    """Determine which time system is used in an observation file."""
    # Current implementation is quite inconsistent in terms what is put into
    # header.
    try:
        file_type = header["RINEX VERSION / TYPE"][40]
    except KeyError:
        file_type = header["systems"]

    match file_type:
        case "G":
            ts = "GPS"
        case "R":
            ts = "GLO"
        case "E":
            ts = "GAL"
        case "J":
            ts = "QZS"
        case "C":
            ts = "BDT"
        case "I":
            ts = "IRN"
        case "M":
            ts = header["TIME OF FIRST OBS"][48:51].strip()
        # Else the type is mixed and the time system must be specified in
        # TIME OF FIRST OBS row.
        case _:
            raise ValueError(f"unknown file type {file_type}")

    return ts


def check_time_interval(interval: float | int | timedelta | None) -> timedelta | None:
    if isinstance(interval, (float, int)):
        if interval < 0:
            raise ValueError("time interval must be non-negative")
        interval = timedelta(seconds=interval)
    elif isinstance(interval, timedelta):
        pass
    elif interval is None:
        pass
    else:
        raise TypeError("expect time interval in seconds (float,int) or datetime.timedelta")

    return interval


FIELD_WIDTH = 16  # F14.3 observation + I1 LLI + I1 SSI


def parse_obs_records(lines: list[str], ncol: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    parse fixed-width observation records: ncol slots of F14.3, I1 (LLI), I1 (SSI),
    as in RINEX 2 and RINEX 3 OBS data records.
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
