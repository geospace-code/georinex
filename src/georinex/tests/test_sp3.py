import importlib.resources as ir

import pytest
from pytest import approx

import georinex as gr


@pytest.mark.parametrize("fn", ["example1.sp3a", "example2.sp3a", "example1.sp3a.gz"])
def test_sp3a(fn):
    dat = gr.load(ir.files(f"{__package__}.data") / fn)

    d0 = dat.sel(time="1994-12-17T00:15:00")

    assert len(d0.sv) == 25

    G2 = d0.sel(sv="2")
    assert G2["position"].data == approx([-22813.261065, -9927.616864, -9816.490189])
    assert G2["clock"].item() == approx(-131.328686)

    if fn.startswith("example1"):
        assert dat["velocity"].isnull().all()
        assert dat["dclock"].isnull().all()
    elif fn.startswith("example2"):
        assert G2["velocity"].data == approx([-8178.97433, -9924.32932, 27813.754308])
        assert G2["dclock"].item() == approx(-0.025238)


def test_sp3_missing_satellites():
    dat = gr.load(ir.files(f"{__package__}.data") / "example2.sp3a")

    # At the second epoch only satellites 1, 2 and 31 have records.
    epoch = dat.isel(time=1)
    last = epoch.sel(sv="31")
    assert last["position"].data == approx([5629.986510, -25241.323751, -5659.769347])
    assert last["clock"].item() == approx(71.118497)
    assert last["velocity"].data == approx([5213.646243, -5585.922919, 30831.379942])
    assert last["dclock"].item() == approx(0.040199)

    for field in ("position", "clock", "velocity", "dclock"):
        assert epoch.sel(sv="4")[field].isnull().all()
        assert dat.isel(time=0).sel(sv="5")[field].isnull().all()


def test_sp3_unlisted_satellite(tmp_path):
    text = (ir.files(f"{__package__}.data") / "minimal.sp3c").read_text()
    path = tmp_path / "unlisted.sp3"
    path.write_text(text.replace("PG01", "PE01"), encoding="ascii")
    with pytest.raises(ValueError, match="E01"):
        gr.load(path)


@pytest.mark.parametrize("fn", ["igs19362.sp3c"])
def test_sp3c(fn):
    dat = gr.load(ir.files(f"{__package__}.data") / fn)

    d0 = dat.sel(time="2017-02-14T00:15:00")

    assert len(d0.sv) == 32

    G20 = d0.sel(sv="G20")

    assert G20["position"].data == approx([-6468.900825, 14715.965428, 20990.8862])
    assert G20["clock"].item() == approx(459.946483)


def test_blank():
    with pytest.raises(ValueError):
        gr.load(ir.files(f"{__package__}.data") / "blank.sp3")


def test_header():
    with pytest.raises(ValueError):
        gr.load(ir.files(f"{__package__}.data") / "header.sp3")


def test_minimal_sp3c():
    dat = gr.load(ir.files(f"{__package__}.data") / "minimal.sp3c")

    d0 = dat.sel(time="2017-02-14T00:00:00")

    assert len(d0.sv) == 32

    G20 = d0.sel(sv="G20")

    assert G20["position"].values == approx([-4091.382501, 15329.987734, 21147.362623])
    assert G20.clock.item() == approx(459.944522)


def test_minimal_sp3d():
    dat = gr.load(ir.files(f"{__package__}.data") / "minimal.sp3d")
    d0 = dat.sel(time="2020-01-24T00:00:00")
    assert len(d0.sv) == 116
    E21 = d0.sel(sv="E21")
    assert E21["position"].values == approx([26228.497812, 1498.630544, -13647.911806])
    assert E21.clock.item() == approx(-578.689388)


# perhaps not a valid test?
# def test_truncated():
#     dat = gr.load(ir.files(f"{__package__}.data") / "truncated.sp3")

#     d0 = dat.sel(time="2017-02-14T00:35:00")

#     G20 = d0.sel(sv="G20")

#     assert np.isnan(G20.clock.item())
