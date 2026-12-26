"""Offline round trips with tiny, synthetic HDF5 tiles and the actual raster tools."""

import datetime

import h5py
import numpy as np
import pandas as pd
import pytest
import xarray as xr

from blackmarble import TILES, BlackMarble, Product, bm_extract, bm_raster
from blackmarble.download import BlackMarbleDownloader

PRODUCT = Product.VNP46A2
RADIANCE = "DNB_BRDF-Corrected_NTL"
FILL = 65535
BASE = datetime.date(2024, 1, 1)
DAYS = [BASE + datetime.timedelta(days=d) for d in (0, 1, 4, 8, 10)]


@pytest.fixture
def local_tiles(tmp_path, monkeypatch):
    # Four independent pixel histories: interior gap plus edges, two gaps,
    # one observation only, and no observations at any date.
    layers = [
        [[FILL, 5], [FILL, FILL]],
        [[0, FILL], [FILL, FILL]],
        [[999, 13], [100, FILL]],
        [[14, FILL], [FILL, FILL]],
        [[FILL, 25], [FILL, FILL]],
    ]
    paths = {}
    for day, values in zip(DAYS, layers):
        path = tmp_path / f"VNP46A2.A{day:%Y%j}.h18v07.002.h5"
        with h5py.File(path, "w") as tile:
            tile.attrs["HorizontalTileNumber"] = np.bytes_("18")
            tile.attrs["VerticalTileNumber"] = np.bytes_("07")
            fields = tile.create_group("HDFEOS/GRIDS/VIIRS_Grid_DNB_2d/Data Fields")
            fields.create_dataset(RADIANCE, data=np.array(values, dtype="uint16"))
            flags = np.zeros((2, 2), dtype="uint8")
            if day == DAYS[2]:
                flags[0, 0] = 255  # this measured value must not be an anchor
            fields.create_dataset("Mandatory_Quality_Flag", data=flags)
        paths[day] = path

    def get_tiles(self, *, date_range, **kwargs):
        return [paths[day] for day in date_range]

    monkeypatch.setattr(BlackMarbleDownloader, "download", get_tiles)
    return TILES.loc[TILES.TileID == "h18v07", ["geometry"]].copy()


def test_interpolate_with_elapsed_time_and_no_extrapolation(local_tiles):
    bm = BlackMarble(token="offline")
    original = bm.raster(local_tiles, PRODUCT, DAYS)
    unchanged = bm.raster(local_tiles, PRODUCT, DAYS, interpolate_na=False)
    xr.testing.assert_identical(original, unchanged)
    assert np.isnan(original[RADIANCE].values[2, 0, 0])

    result = bm.raster(local_tiles, PRODUCT, DAYS[::-1], interpolate_na=True)
    values = result[RADIANCE].transpose("time", "y", "x").values
    n = np.nan
    np.testing.assert_allclose(values[:, 0, 0], [n, 0, 6, 14, n], equal_nan=True)
    np.testing.assert_allclose(values[:, 0, 1], [5, 7, 13, 21, 25])
    np.testing.assert_allclose(values[:, 1, 0], [n, n, 100, n, n], equal_nan=True)
    assert np.isnan(values[:, 1, 1]).all()
    np.testing.assert_array_equal(result.time, original.time)
    np.testing.assert_array_equal(result.x, original.x)
    np.testing.assert_array_equal(result.y, original.y)
    assert result[RADIANCE].attrs["units"] == original[RADIANCE].attrs["units"]
    assert "temporal_interpolation" not in original[RADIANCE].attrs
    assert "linear" in result[RADIANCE].attrs["temporal_interpolation"]


def test_procedural_api_and_zonal_statistics(local_tiles):
    args = (local_tiles, PRODUCT, DAYS, "offline")
    raster = bm_raster(*args, drop_values_by_quality_flag=[255], interpolate_na=True)
    assert raster[RADIANCE].values[2, 0, 0] == pytest.approx(6)
    for interpolate, expect, count in [(False, 113, 2), (True, 119, 3)]:
        result = bm_extract(
            *args,
            aggfunc=["sum", "count"],
            drop_values_by_quality_flag=[255],
            interpolate_na=interpolate,
        )
        middle = result.loc[result.date == pd.Timestamp(DAYS[2])].iloc[0]
        assert middle.ntl_sum == pytest.approx(expect)
        assert middle.ntl_count == pytest.approx(count)
        assert ("temporal_interpolation" in result.attrs) == interpolate


def test_single_date_is_unchanged(local_tiles):
    bm = BlackMarble(token="offline")
    normal = bm.raster(local_tiles, PRODUCT, DAYS[0])
    opted_in = bm.raster(local_tiles, PRODUCT, DAYS[0], interpolate_na=True)
    xr.testing.assert_equal(normal, opted_in)


@pytest.mark.parametrize("variable", ["Mandatory_Quality_Flag", "QF_Cloud_Mask"])
def test_nonradiance_rejected_before_download(monkeypatch, variable):
    def no_download(*args, **kwargs):
        pytest.fail("unexpected download")

    monkeypatch.setattr(BlackMarbleDownloader, "download", no_download)
    roi = TILES.iloc[:1][["geometry"]]
    with pytest.raises(ValueError, match="radiance"):
        BlackMarble(token="offline").raster(
            roi, PRODUCT, DAYS, variable=variable, interpolate_na=True
        )


def test_duplicate_daily_dates_rejected_before_download(monkeypatch):
    def no_download(*args, **kwargs):
        pytest.fail("unexpected download")

    monkeypatch.setattr(BlackMarbleDownloader, "download", no_download)
    with pytest.raises(ValueError, match="distinct observation dates"):
        BlackMarble(token="offline").raster(
            TILES.iloc[:1][["geometry"]],
            PRODUCT,
            [DAYS[0], DAYS[0]],
            interpolate_na=True,
        )
