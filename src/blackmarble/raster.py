import datetime
from pathlib import Path
from typing import List, Optional, Union

import geopandas as gpd

from .core import BlackMarble
from .types import Product


# Backward-compatible procedural API
def bm_raster(
    gdf: gpd.GeoDataFrame,
    product_id: Product,
    date_range: Union[datetime.date, List[datetime.date]],
    token: str,
    variable: Optional[str] = None,
    drop_values_by_quality_flag: List[int] = [],
    check_all_tiles_exist: bool = True,
    output_directory: Optional[Path] = None,
    output_skip_if_exists: bool = True,
):
    """
    Create a time-series stack of nighttime light rasters from NASA Black Marble
    satellite products.

    This function retrieves the specified NASA Black Marble product for a
    given date or date range, extracts the selected variable over a
    user-defined region of interest (ROI), and combines the resulting
    rasters into an Xarray Dataset.

    For more information, see the
    `NASA Black Marble website <https://blackmarble.gsfc.nasa.gov>`_.

    Parameters
    ----------
    gdf : geopandas.GeoDataFrame
        GeoDataFrame defining the region of interest (ROI) used to
        spatially subset the nighttime light rasters.

    product_id : Product
        Identifier of the NASA Black Marble product to retrieve.

        Supported products include:

        - ``VNP46A1`` : Daily top-of-atmosphere (TOA) radiance.
        - ``VNP46A2`` : Daily moonlight-corrected nighttime light radiance.
        - ``VNP46A3`` : Monthly gap-filled nighttime light composites.
        - ``VNP46A4`` : Annual gap-filled nighttime light composites.

        For detailed product descriptions, see the
        `NASA Black Marble Product Guide
        <https://blackmarble.gsfc.nasa.gov/#product>`_.

    date_range : datetime.date or list of datetime.date
        Date or list of dates for which NASA Black Marble data will be
        retrieved and processed. Each date corresponds to a raster
        in the resulting time-series stack.

    token : str
        NASA Earthdata bearer token required to authenticate and download
        Black Marble products.

    variable : str, optional
        Name of the data variable to extract from the NASA Black Marble
        product and convert into a raster.

        If ``None``, the default variable is selected based on the
        specified product.

    drop_values_by_quality_flag : list of int, optional
        Quality flag values to exclude from the analysis. Pixels matching
        any of the specified quality flag values are set to ``NaN``
        before the rasters are assembled into the output Dataset.

        Quality flag definitions differ between daily and composite products.

        **Daily products (``VNP46A1`` and ``VNP46A2``):**

        - ``0`` : High quality.
        - ``1`` : Poor quality; main algorithm (outlier, potential cloud
          contamination, or other issues).
        - ``2`` : Poor quality; high solar zenith angle (102–108 degrees).
        - ``3`` : Poor quality; lunar eclipse.
        - ``4`` : Poor quality; aurora.
        - ``5`` : Poor quality; glint.

        **Monthly and annual products (``VNP46A3`` and ``VNP46A4``):**

        - ``0`` : Good quality; more than three observations contributed
          to the composite.
        - ``1`` : Poor quality; three or fewer observations contributed
          to the composite.
        - ``2`` : Gap-filled nighttime light data based on historical
          observations.
        - ``255`` : Fill value.

    check_all_tiles_exist : bool, default=True
        Whether to verify that all Black Marble tiles covering the ROI
        are available before processing.

        If ``True``, processing is skipped when one or more required tiles
        are unavailable. This prevents generating incomplete raster
        coverage for the requested region.

    output_directory : pathlib.Path, optional
        Directory in which downloaded data, intermediate files, and
        generated outputs are stored.

        If ``None``, a temporary directory is used.

    output_skip_if_exists : bool, default=True
        Whether to skip downloading and processing when the corresponding
        output file for a given date already exists.

    Returns
    -------
    xarray.Dataset
        Xarray Dataset containing the nighttime light raster stack.

        The Dataset represents the requested dates along a temporal
        dimension, with spatial coordinates describing the ROI and
        raster values corresponding to the selected product variable.

    Notes
    -----
    The temporal resolution of the resulting raster stack depends on
    the selected product:

    - ``VNP46A1`` and ``VNP46A2`` provide daily observations.
    - ``VNP46A3`` provides monthly composites.
    - ``VNP46A4`` provides annual composites.

    The availability of products and tiles may vary by date and
    geographic location. Missing tiles or unavailable observations
    may result in incomplete spatial coverage or skipped processing,
    depending on the value of ``check_all_tiles_exist``.

    References
    ----------
    NASA Black Marble Products:
        https://blackmarble.gsfc.nasa.gov/#product

    NASA Black Marble User Guide:
        https://viirsland.gsfc.nasa.gov/PDF/BlackMarbleUserGuide_Collection2.0.pdf
    """

    return BlackMarble(
        token,
        check_all_tiles_exist=check_all_tiles_exist,
        drop_values_by_quality_flag=drop_values_by_quality_flag,
        output_directory=output_directory,
        output_skip_if_exists=output_skip_if_exists,
    ).raster(gdf=gdf, product_id=product_id, date_range=date_range, variable=variable)
