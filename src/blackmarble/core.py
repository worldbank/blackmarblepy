import datetime
import os
import re
import tempfile
from pathlib import Path
from typing import List, Literal, Optional, Union

import geopandas as gpd
import h5py
import numpy as np
import pandas as pd
import rasterio
import rioxarray
import xarray as xr

from exactextract import exact_extract
from pydantic import ConfigDict, validate_call
from rasterio.transform import from_bounds
from rioxarray.merge import merge_arrays
from shapely.geometry import mapping
from tqdm.auto import tqdm

from . import TILES, logger
from .download import BlackMarbleDownloader
from .types import Product


class BlackMarble:
    """
    Interface for extracting and processing NASA Black Marble nighttime light products.

    The `BlackMarble` class provides a high-level interface for retrieving and processing
    NASA Black Marble nighttime light data. It supports downloading and
    extracting data over a user-defined region of interest (ROI), and computing zonal
    statistics for selected products and dates.

    Authentication is handled using a NASA Earthdata bearer token, which can be provided
    explicitly or loaded automatically from the `BLACKMARBLE_TOKEN` environment variable.

    Examples
    --------
    >>> # Option 1: Class-based interface
    >>> from blackmarble import BlackMarble, Product
    >>>
    >>> # Create a BlackMarble instance. If no bearer token is passed explicitly,
    >>> # it will attempt to read from the BLACKMARBLE_TOKEN environment variable.
    >>> bm = BlackMarble()  # or: BlackMarble(token="YOUR_BLACKMARBLE_TOKEN")
    >>>
    >>> # Define your region of interest as a GeoDataFrame (gdf)
    >>> # For example: gdf = gpd.read_file("path_to_shapefile.geojson")
    >>>
    >>> # Retrieve VNP46A2 for date range into a Xarray Dataset
    >>> daily = bm.raster(
    >>>     gdf,
    >>>     product_id=Product.VNP46A2,
    >>>     date_range="2020-04-22",
    >>> )

    References
    --------
    NASA Black Marble Products:
        https://blackmarble.gsfc.nasa.gov/#product

    NASA Black Marble User Guide:
        https://viirsland.gsfc.nasa.gov/PDF/BlackMarbleUserGuide_Collection2.0.pdf
    """

    def __init__(
        self,
        token: Optional[str] = None,
        check_all_tiles_exist: bool = True,
        drop_values_by_quality_flag: List[int] = [255],
        output_directory: Optional[Path] = None,
        output_skip_if_exists: bool = True,
        collection: Literal["5000", "5200"] = "5200",
    ):
        """
        Initialize a BlackMarble instance.

        Parameters
        ----------
        token : str, optional
            NASA Earthdata token. If not provided, the environment variable
            `BLACKMARBLE_TOKEN` is used.
        check_all_tiles_exist: bool, default=True
            Check whether all Black Marble nighttime light tiles exist for the region of interest.
        drop_values_by_quality_flag: List[int], optional
               List of the quality flag values for which to drop data values. Each pixel has a quality flag value, where low quality values can be removed. Values are set to ``NA`` for each value in the list.

            For ``VNP46A1`` and ``VNP46A2`` (daily data):

            - ``0``: High-quality, Persistent nighttime lights
            - ``1``: High-quality, Ephemeral nighttime Lights
            - ``2``: Poor-quality, Outlier, potential cloud contamination, or other issues
            - ``255``: No retrieval, Fill value (masked out on ingestion)

            For ``VNP46A3`` and ``VNP46A4`` (monthly and annual data):

            - ``0``: Good-quality, The number of observations used for the composite is larger than 3
            - ``1``: Poor-quality, The number of observations used for the composite is less than or equal to 3
            - ``2``: Gap filled NTL based on historical data
            - ``255``: Fill value
        output_directory : pathlib.Path, optional
            Directory where output data will be saved. If None, a temporary directory is used.
        output_skip_if_exists: bool, default=True
            Whether to skip processing if output already exists.
        collection: str, default="5200"
            NASA Black Marble collection version. Valid options: '5000' for Collection 1, '5200' for Collection 2.
        """
        self._token = token or os.getenv("BLACKMARBLE_TOKEN")
        if not self._token:
            raise ValueError(
                "A NASA Earthdata bearer token must be provided, either via the 'token' argument or the 'BLACKMARBLE_TOKEN' environment variable."
            )

        self.check_all_tiles_exist = check_all_tiles_exist
        self.drop_values_by_quality_flag = drop_values_by_quality_flag
        self.output_skip_if_exists = output_skip_if_exists
        self.collection = collection

        # Default variable names and grid paths by collection
        match self.collection:
            case "5000":
                self.VARIABLE_DEFAULT = {
                    Product.VNP46A1: "DNB_At_Sensor_Radiance_500m",
                    Product.VNP46A2: "Gap_Filled_DNB_BRDF-Corrected_NTL",
                    Product.VNP46A3: "NearNadir_Composite_Snow_Free",
                    Product.VNP46A4: "NearNadir_Composite_Snow_Free",
                }

                self.GRID_PATH = "HDFEOS/GRIDS/VNP_Grid_DNB/Data Fields"

            case "5200":
                self.VARIABLE_DEFAULT = {
                    Product.VNP46A1: "DNB_At_Sensor_Radiance",  # Changed in Collection 5200
                    Product.VNP46A2: "DNB_BRDF-Corrected_NTL",  # Changed in Collection 5200
                    Product.VNP46A3: "NearNadir_Composite_Snow_Free",
                    Product.VNP46A4: "NearNadir_Composite_Snow_Free",
                }

                self.GRID_PATH = "HDFEOS/GRIDS/VIIRS_Grid_DNB_2d/Data Fields"

            case _:
                raise ValueError(
                    "Invalid collection value. Valid options: '5000' for Collection 1, '5200' for Collection 2"
                )

        # Initialize temporary directory
        if output_directory is not None:
            self._output_directory = Path(output_directory).resolve()
        else:
            self._tmpdir = tempfile.TemporaryDirectory()
            self._output_directory = Path(self._tmpdir.name).resolve()

        # Create output directory immediately
        self._output_directory.mkdir(parents=True, exist_ok=True)
        logger.debug(f"Using output directory: {self._output_directory}")

    def close(self):
        """Clean up temporary resources, if used."""
        if self._tmpdir:
            try:
                self._tmpdir.cleanup()
            except Exception as e:
                logger.warning(f"Error cleaning up temporary directory: {e}")
            finally:
                self._tmpdir = None

    @property
    def output_directory(self) -> Path:
        """Return the active output directory path."""
        self._output_directory.mkdir(parents=True, exist_ok=True)
        logger.debug(f"Active output directory: {self._output_directory}")
        return self._output_directory

    def _remove_fill_value(self, x: np.ndarray, variable: str) -> np.array:
        """
        Remove fill values from the given numpy array based on the specified Black Marble variable.
        Reference: https://viirsland.gsfc.nasa.gov/PDF/BlackMarbleUserGuide_v1.2_20220916.pdf
        * Table 3 (page 12)
        * Table 6 (page 16)
        * Table 9 (page 18)

        Parameters
        ----------
        x: np.array
            Numpy array of raster data.
        variable: str
            Black Marble variable name.

        Returns
        -------
        np.array
            Numpy array with fill values replaced by np.nan.
        """

        # Dictionary mapping variables to their fill values
        fill_values = {
            "Granule": 255,
            "Mandatory_Quality_Flag": 255,
            "Latest_High_Quality_Retrieval": 255,
            "Snow_Flag": 255,
            "DNB_Platform": 255,
            "Land_Water_Mask": 255,
            "AllAngle_Composite_Snow_Covered_Quality": 255,
            "AllAngle_Composite_Snow_Free_Quality": 255,
            "NearNadir_Composite_Snow_Covered_Quality": 255,
            "NearNadir_Composite_Snow_Free_Quality": 255,
            "OffNadir_Composite_Snow_Covered_Quality": 255,
            "OffNadir_Composite_Snow_Free_Quality": 255,
            "UTC_Time": -999.9,
            "Sensor_Azimuth": -32768,
            "Sensor_Zenith": -32768,
            "Solar_Azimuth": -32768,
            "Solar_Zenith": -32768,
            "Lunar_Azimuth": -32768,
            "Lunar_Zenith": -32768,
            "Glint_Angle": -32768,
            "Moon_Illumination_Fraction": -32768,
            "Moon_Phase_Angle": -32768,
            "DNB_At_Sensor_Radiance_500m": 65535,
            "BrightnessTemperature_M12": 65535,
            "BrightnessTemperature_M13": 65535,
            "BrightnessTemperature_M15": 65535,
            "BrightnessTemperature_M16": 65535,
            "QF_Cloud_Mask": 65535,
            "QF_DNB": 65535,
            "QF_VIIRS_M10": 65535,
            "QF_VIIRS_M11": 65535,
            "QF_VIIRS_M12": 65535,
            "QF_VIIRS_M13": 65535,
            "QF_VIIRS_M15": 65535,
            "QF_VIIRS_M16": 65535,
            "Radiance_M10": 65535,
            "Radiance_M11": 65535,
            "DNB_BRDF-Corrected_NTL": 65535,
            "DNB_Lunar_Irradiance": 65535,
            "Gap_Filled_DNB_BRDF-Corrected_NTL": 65535,
            "AllAngle_Composite_Snow_Covered": 65535,
            "AllAngle_Composite_Snow_Covered_Num": 65535,
            "AllAngle_Composite_Snow_Free": 65535,
            "AllAngle_Composite_Snow_Free_Num": 65535,
            "NearNadir_Composite_Snow_Covered": 65535,
            "NearNadir_Composite_Snow_Covered_Num": 65535,
            "NearNadir_Composite_Snow_Free": 65535,
            "NearNadir_Composite_Snow_Free_Num": 65535,
            "OffNadir_Composite_Snow_Covered": 65535,
            "OffNadir_Composite_Snow_Covered_Num": 65535,
            "OffNadir_Composite_Snow_Free": 65535,
            "OffNadir_Composite_Snow_Free_Num": 65535,
            "AllAngle_Composite_Snow_Covered_Std": 65535,
            "AllAngle_Composite_Snow_Free_Std": 65535,
            "NearNadir_Composite_Snow_Covered_Std": 65535,
            "NearNadir_Composite_Snow_Free_Std": 65535,
            "OffNadir_Composite_Snow_Covered_Std": 65535,
            "OffNadir_Composite_Snow_Free_Std": 65535,
        }
        fill_value = fill_values.get(variable)
        return np.where(x == fill_value, np.nan, x) if fill_value is not None else x

    def _mask_by_quality_flag(
        self, data: np.ndarray, qf: np.ndarray, drop_values_by_quality_flag: List[int]
    ) -> np.ndarray:
        """
        Set elements in `data` to np.nan where the corresponding element in `qf` matches any value in `drop_values_by_quality_flag`.
        """
        if qf is None or len(drop_values_by_quality_flag) == 0:
            data

        qf = np.asarray(qf)
        drop_values_by_quality_flag = np.asarray(
            drop_values_by_quality_flag, dtype=qf.dtype
        )

        # Create a boolean mask where qf matches any of the drop values
        mask = np.isin(qf, drop_values_by_quality_flag)
        data = np.where(mask, np.nan, data)

        return data

    def _transform(self, tile_id: str, width, height):
        """
        Calculate the affine transform for a given tile ID and raster shape.

        Parameters
        ----------
        tile_id : str
            The NASA Black Marble tile identifier.
        width : int
            The number of columns (pixels) in the raster.
        height : int
            The number of rows (pixels) in the raster.
        """
        tile = TILES[TILES["TileID"] == tile_id]
        minx, miny, maxx, maxy = tile.total_bounds

        return from_bounds(minx, miny, maxx, maxy, width, height)

    def _h5_to_geotiff(
        self,
        f: Path,
        /,
        variable: str = None,
        drop_values_by_quality_flag: List[int] = [255],
        output_directory: Path = None,
    ):
        """
        Convert a NASA Black Marble HDF5 file into a GeoTIFF raster.

        Extracts a selected data variable from a NASA Black Marble HDF5
        product, applies optional quality filtering, and exports the resulting
        raster as a georeferenced GeoTIFF file.

        If no variable is specified, a default variable is selected based
        on the product type.

        Parameters
        ----------
        f : pathlib.Path
            Path to the input NASA Black Marble HDF5 (``.h5``) file.

        variable : str, optional
            Name of the data variable to extract and export as a GeoTIFF raster.

            If ``None``, the default variable is selected based on the product:

            - ``VNP46A1`` : ``DNB_At_Sensor_Radiance_500m``
            - ``VNP46A2`` : ``Gap_Filled_DNB_BRDF-Corrected_NTL``
            - ``VNP46A3`` : ``NearNadir_Composite_Snow_Free``
            - ``VNP46A4`` : ``NearNadir_Composite_Snow_Free``

            For detailed descriptions of the available variables, see the
            `NASA Black Marble User Guide
            <https://ladsweb.modaps.eosdis.nasa.gov/api/v2/content/archives/Document%20Archive/Science%20Data%20Product%20Documentation/VIIRS_Black_Marble_UG_v1.2_April_2021.pdf>`_:

        drop_values_by_quality_flag : list of int, optional
            Quality flag values to exclude from the output raster. Pixels
            matching any of the specified quality flag values are set to
            ``NaN`` before export. This option can be used to filter out
            low-quality observations based on the product's quality flags.

        output_directory : pathlib.Path, optional
            Directory in which to save the output GeoTIFF file.

            If ``None``, the GeoTIFF is saved in the same directory as the
            input HDF5 file.

        Returns
        -------
        pathlib.Path
            Path to the exported GeoTIFF file.
        """

        output_path = Path(output_directory or f.parent, f.name).with_suffix(".tif")
        product_id = Product(f.stem.split(".")[0])

        # Set variable if not provided
        if variable is None:
            variable = self.VARIABLE_DEFAULT[product_id]

        try:
            # Open HDF5 file
            h5_data = h5py.File(f, "r", swmr=True)

            # Obtain TileID
            attrs = h5_data.attrs
            h = attrs["HorizontalTileNumber"].decode("utf-8")
            v = attrs["VerticalTileNumber"].decode("utf-8")

            # Get data fields and quality flags based on product type and collection
            match product_id:
                case Product.VNP46A1:
                    # VNP46A2 path depends on collection
                    data_key = self.GRID_PATH

                    data_fields = h5_data[data_key]
                    dataset = data_fields[variable]
                    qf = None  # No quality flag available

                case Product.VNP46A2:
                    # VNP46A2 path depends on collection
                    data_key = self.GRID_PATH

                    data_fields = h5_data[data_key]
                    dataset = data_fields[variable]
                    qf = data_fields["Mandatory_Quality_Flag"]

                case Product.VNP46A3 | Product.VNP46A4:
                    # VNP46A3/A4 always use same path
                    data_key = "HDFEOS/GRIDS/VIIRS_Grid_DNB_2d/Data Fields"

                    data_fields = h5_data[data_key]
                    dataset = data_fields[variable]
                    variable_short = re.sub("_Num|_Std", "", variable)
                    qf_name = f"{variable_short}_Quality"
                    qf = data_fields.get(qf_name, dataset)

            # Post-processing
            data = dataset[:]
            fill_value = dataset.attrs.get("_FillValue", None)
            if fill_value is not None:
                fill_value = np.asarray(fill_value).flat[0]
                data = np.where(
                    np.isclose(data, fill_value, equal_nan=True), np.nan, data
                )
            else:
                data = self._remove_fill_value(data, variable)
            data = self._mask_by_quality_flag(data, qf, drop_values_by_quality_flag)

            scale = dataset.attrs.get("scale_factor", 1)
            offset = dataset.attrs.get("offset", 0)
            data = scale * data + offset

            # Prepare raster and transformation
            height, width = data.shape
            transform = self._transform(f"h{h}v{v}", width, height)

            with rasterio.open(
                output_path,
                "w",
                driver="GTiff",
                height=height,
                width=width,
                count=1,
                dtype=data.dtype,
                crs="EPSG:4326",
                transform=transform,
            ) as dst:
                dst.write(data, 1)
                dst.update_tags(**attrs)

        except KeyError:
            available_vars = (
                list(h5_data.get(data_key, {}).keys()) if data_key in h5_data else []
            )
            raise KeyError(
                f"Unable to access {product_id} data. Variable '{variable}' not found. Available variables: {available_vars}"
            )
        except Exception as e:
            if h5_data is not None:
                h5_data.close()
            raise e
        finally:
            if h5_data is not None:
                h5_data.close()
            import gc

            gc.collect()

        return output_path

    def collate_tiles(self, gdf, date_range, pathnames, variable):
        """
        Convert HDF5 files to GeoTIFFs, load them as DataArrays, merge, clip, and combine along time.

        Parameters
        ----------
        gdf : geopandas.GeoDataFrame
            Region of interest.
        date_range : iterable
            Sequence of dates to process.
        pathnames : list
            List of HDF5 file paths.
        variable : str
            Name of the variable to extract from the HDF5 files.

        Returns
        -------
        combined : xarray.Dataset
            Dataset containing the processed variable, merged, clipped to the region of interest, and combined along the time dimension.
        """

        def pivot_paths_by_date(paths: List[Path]):
            results = {}
            for p in paths:
                key = datetime.datetime.strptime(p.stem.split(".")[1], "A%Y%j").date()
                results.setdefault(key, []).append(p)
            return results

        pivoted_paths = pivot_paths_by_date(pathnames)
        clipped_arrays = []

        for date in tqdm(
            date_range, desc="COLLATING TILES | Processing...", unit="date"
        ):
            h5_files = pivoted_paths.get(date)
            data_arrays = [
                rioxarray.open_rasterio(
                    self._h5_to_geotiff(
                        h5_file,
                        variable=variable,
                        drop_values_by_quality_flag=self.drop_values_by_quality_flag,
                        output_directory=self.output_directory,
                    )
                )
                for h5_file in h5_files
            ]
            if not data_arrays:
                logger.warning(f"No data available for date: {date}")
                continue  # Skip dates with no data

            # Merge tiles and clip to region of interest
            merged = merge_arrays(data_arrays, nodata=np.nan)
            clipped = merged.rio.clip(
                gdf.geometry.apply(mapping), gdf.crs, drop=True
            ).squeeze()
            clipped["time"] = pd.to_datetime(date)
            clipped_arrays.append(clipped)

        if not clipped_arrays:
            raise ValueError("No data arrays were processed. Check your inputs.")

        # Combine along time dimension
        combined = (
            xr.concat(clipped_arrays, dim="time", combine_attrs="drop_conflicts")
            .to_dataset(name=variable, promote_attrs=True)
            .sortby("time")
            .drop_vars(["band", "spatial_ref"], errors="ignore")
        )

        # Add metadata if standard variable
        if variable in self.VARIABLE_DEFAULT.values():
            combined[variable].attrs = {
                "units": "nW/cm²sr",
                "long_name": variable,
            }

        return combined

    @validate_call(config=ConfigDict(arbitrary_types_allowed=True))
    def raster(
        self,
        gdf: gpd.GeoDataFrame,
        product_id: Product,
        date_range: datetime.date | List[datetime.date],
        variable: Optional[str] = None,
        *,
        interpolate_na: bool = False,
    ) -> xr.Dataset:
        """Create a time series stack of nighttime lights rasters from
        `NASA Black Marble <https://blackmarble.gsfc.nasa.gov>`_ products.

        Parameters
        ----------
        gdf : geopandas.GeoDataFrame
            GeoDataFrame defining the region of interest for which nighttime
            lights rasters will be retrieved.

        product_id : Product
            Identifier of the NASA Black Marble VNP46 product to retrieve.
            For detailed product descriptions, see the
            `NASA Black Marble product documentation
            <https://blackmarble.gsfc.nasa.gov/#product>`_.

        date_range : datetime.date or list of datetime.date
            Date or list of dates for which to retrieve NASA Black Marble data.

        variable : str, default=None
            Name of the product variable to extract and include in the raster
            stack. For detailed descriptions of available variables, refer to
            the `NASA Black Marble User Guide
            <https://ladsweb.modaps.eosdis.nasa.gov/api/v2/content/archives/Document%20Archive/Science%20Data%20Product%20Documentation/VIIRS_Black_Marble_UG_v1.2_April_2021.pdf>`_:

        interpolate_na : bool, default=False
            For the product's default radiance variable only, interpolate
            missing values linearly between two observations of the same pixel,
            using elapsed time. No new dates are added and there is no
            extrapolation. Daily dates must be distinct when this is enabled.

        Returns
        -------
        xarray.Dataset
            Dataset containing a time series stack of nighttime lights rasters.
            Each time step corresponds to a date in ``date_range``.
        """
        # Ensure `date_range` is always a list, even if a single date is provided
        if not isinstance(date_range, list):
            date_range = [date_range]
        if variable is None:
            variable = self.VARIABLE_DEFAULT[product_id]

        # Normalize the date range depending on the product's temporal resolution
        match product_id:
            case Product.VNP46A3:
                # VNP46A3 is monthly. Normalize dates to the first day of their respective months
                date_range = sorted(set([d.replace(day=1) for d in date_range]))
            case Product.VNP46A4:
                # VNP46A4 is annual. Normalize dates to the first day of the year
                date_range = sorted(
                    set([d.replace(day=1, month=1) for d in date_range])
                )

        if interpolate_na:
            if variable != self.VARIABLE_DEFAULT[product_id]:
                raise ValueError(
                    "interpolate_na only supports the product's default radiance variable"
                )
            if len(date_range) != len(set(date_range)):
                raise ValueError("interpolate_na requires distinct observation dates")

        # Download NASA Black Marble tiles for the specified region and dates and
        # returns a mapping of file paths grouped by date for further processing.
        downloader = BlackMarbleDownloader(
            self._token, self.output_directory, collection=self.collection
        )
        pathnames = downloader.download(
            gdf=gdf,
            product_id=product_id,
            date_range=date_range,
            skip_if_exists=self.output_skip_if_exists,
        )

        # Process and combine tiles into a single dataset
        combined = self.collate_tiles(
            gdf=gdf, date_range=date_range, pathnames=pathnames, variable=variable
        )

        if interpolate_na and combined.sizes["time"] >= 3:
            # Never interpolate across space or extrapolate a missing endpoint.
            combined[variable] = combined[variable].interpolate_na(
                dim="time", method="linear", use_coordinate=True, keep_attrs=True
            )
            combined[variable].attrs["temporal_interpolation"] = (
                "linear in elapsed time between observations; no extrapolation"
            )

        return combined

    def extract(
        self,
        gdf: gpd.GeoDataFrame,
        product_id: Product,
        date_range: Union[datetime.date, List[datetime.date]],
        variable: Optional[str] = None,
        aggfunc: Union[str, List[str]] = ["sum"],
        *,
        interpolate_na: bool = False,
    ) -> pd.DataFrame:
        """Extract and aggregate zonal statistics for nighttime lights from
        `NASA Black Marble <https://blackmarble.gsfc.nasa.gov>`_ products.

        Parameters
        ----------
        gdf : geopandas.GeoDataFrame
            GeoDataFrame containing the regions of interest for which zonal
            statistics will be calculated.

        product_id : Product
            Identifier of the NASA Black Marble VNP46 product to use.

        date_range : datetime.date or list of datetime.date
            Date or list of dates for which to retrieve NASA Black Marble data.

        variable : str, default=None
            Name of the product variable to extract and use for generating the
            GeoTIFF raster. For a detailed description of available variables,
            refer to the
            `NASA Black Marble User Guide
            <https://ladsweb.modaps.eosdis.nasa.gov/api/v2/content/archives/Document%20Archive/Science%20Data%20Product%20Documentation/VIIRS_Black_Marble_UG_v1.2_April_2021.pdf>`_:

        aggfunc : str or list of str, default=["sum"]
            Aggregation operation(s) to apply when calculating zonal statistics.
            See the
            `exactextract documentation on available operations
            <https://isciences.github.io/exactextract/operations.html>`_
            for the complete list of supported operations.

        interpolate_na : bool, default=False
            Apply the radiance interpolation described in ``raster`` to each
            pixel before computing zonal statistics. The results can therefore
            include estimates rather than only observations.

        Returns
        -------
        pandas.DataFrame
            DataFrame containing the calculated zonal statistics for each
            region of interest.
        """

        # If no variable is explicitly specified, use the default variable associated
        if variable is None:
            variable = self.VARIABLE_DEFAULT.get(Product(product_id))

        da = self.raster(
            gdf=gdf,
            product_id=product_id,
            date_range=date_range,
            variable=variable,
            interpolate_na=interpolate_na,
        )

        results = []
        for time in da["time"].values:
            rast = da[variable].sel(time=time)
            stats = exact_extract(
                rast=rast,
                vec=gdf,
                ops=aggfunc,
                output="pandas",
            )

            merged = pd.concat(
                [
                    gdf.reset_index(drop=True).copy(),
                    pd.DataFrame(stats).add_prefix("ntl_").reset_index(drop=True),
                ],
                axis=1,
            )
            merged["date"] = pd.Timestamp(time)

            results.append(merged)

        result = pd.concat(results, ignore_index=True)
        if interpolate_na and "temporal_interpolation" in da[variable].attrs:
            result.attrs["temporal_interpolation"] = da[variable].attrs[
                "temporal_interpolation"
            ]
        return result
