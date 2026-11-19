"""Coordinate Reference System (CRS) validation, inference, and repair utilities."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import geopandas as gpd


def validate_vector_crs_and_bbox(
    target: str | Path | gpd.GeoDataFrame,
) -> dict[str, Any]:
    """Inspect and thoroughly validate the CRS and bounding box of a vector dataset.

    Categorizes CRS status into:
    - 'explicit': CRS is well-defined and coordinate bounds are consistent.
    - 'inferred': CRS metadata was missing, but coordinate bounds fall cleanly within
      geographic degree ranges ([-180..180], [-90..90]), permitting inferred EPSG:4326.
    - 'ambiguous': CRS metadata is missing and coordinates fall outside degree ranges
      (i.e., projected or arbitrary units without a defined projection), OR declared
      geographic CRS has coordinates far exceeding degree bounds.
    - 'missing': Dataset has no geometries or features and no CRS metadata.
    """
    info: dict[str, Any] = {
        "path": None,
        "crs": None,
        "is_geographic": None,
        "bbox": None,
        "feature_count": 0,
        "crs_status": "missing",
        "crs_warning": None,
    }

    gdf: gpd.GeoDataFrame | None = None
    raw_has_crs = False
    if isinstance(target, (str, Path)):
        path = Path(target)
        info["path"] = str(path)
        if not path.exists():
            info["crs_warning"] = f"File does not exist: {path}"
            return info

        if path.suffix.lower() in {".geojson", ".json"}:
            try:
                raw_json = json.loads(path.read_text(encoding="utf-8"))
                raw_has_crs = bool(raw_json.get("crs"))
            except Exception:
                pass

        try:
            gdf = gpd.read_file(path)
        except Exception:
            # Fallback for raw GeoJSON text inspection
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                features = raw.get("features") if isinstance(raw, dict) else []
                info["feature_count"] = len(features) if isinstance(features, list) else 0
                crs_obj = raw.get("crs") if isinstance(raw, dict) else None
                if isinstance(crs_obj, dict):
                    crs_name = str(crs_obj.get("properties", {}).get("name", ""))
                    match = re.search(r"(\d{4,5})", crs_name)
                    if match:
                        code = int(match.group(1))
                        info["crs"] = f"EPSG:{code}"
                        info["is_geographic"] = code in {4326, 4269, 4267}
                        info["crs_status"] = "explicit"
            except Exception:
                pass
            return info
    elif isinstance(target, gpd.GeoDataFrame):
        gdf = target
        raw_has_crs = target.crs is not None
    else:
        info["crs_warning"] = f"Unsupported input target type: {type(target)}"
        return info

    if gdf is None:
        return info

    info["feature_count"] = int(len(gdf))
    if not gdf.empty and gdf.total_bounds is not None:
        bounds = [float(x) for x in gdf.total_bounds]
        if len(bounds) == 4:
            info["bbox"] = bounds

    if gdf.crs is not None:
        epsg = gdf.crs.to_epsg()
        info["crs"] = f"EPSG:{epsg}" if epsg else str(gdf.crs)
        info["is_geographic"] = bool(gdf.crs.is_geographic)

        if info["is_geographic"] and info["bbox"]:
            minx, miny, maxx, maxy = info["bbox"]
            if minx < -180.0 or maxx > 180.0 or miny < -90.0 or maxy > 90.0:
                info["crs_status"] = "ambiguous"
                info["is_geographic"] = False
                info["crs"] = None
                info["crs_warning"] = (
                    f"Dataset coordinates [{minx:.2f}, {miny:.2f}, {maxx:.2f}, {maxy:.2f}] exceed valid "
                    "geographic degree ranges (-180..180, -90..90). CRS is ambiguous."
                )
            elif not raw_has_crs:
                info["crs_status"] = "inferred"
                info["crs_warning"] = (
                    "Dataset lacks explicit CRS metadata; inferred EPSG:4326 based on coordinate "
                    f"bounds [{minx:.4f}, {miny:.4f}, {maxx:.4f}, {maxy:.4f}] within degree limits."
                )
            else:
                info["crs_status"] = "explicit"
        elif not raw_has_crs:
            info["crs_status"] = "inferred"
        else:
            info["crs_status"] = "explicit"
    else:
        # Missing CRS metadata
        if info["bbox"]:
            minx, miny, maxx, maxy = info["bbox"]
            is_degree_range = (
                -180.0 <= minx <= 180.0
                and -180.0 <= maxx <= 180.0
                and -90.0 <= miny <= 90.0
                and -90.0 <= maxy <= 90.0
            )
            if is_degree_range:
                info["crs"] = "EPSG:4326"
                info["is_geographic"] = True
                info["crs_status"] = "inferred"
                info["crs_warning"] = (
                    "Dataset is missing CRS metadata. Inferred EPSG:4326 based on coordinate "
                    f"bounds [{minx:.4f}, {miny:.4f}, {maxx:.4f}, {maxy:.4f}] within "
                    "[-180..180, -90..90] degree limits."
                )
            else:
                info["crs"] = None
                info["is_geographic"] = False
                info["crs_status"] = "ambiguous"
                info["crs_warning"] = (
                    "Dataset is missing CRS metadata and coordinate bounds "
                    f"[{minx:.2f}, {miny:.2f}, {maxx:.2f}, {maxy:.2f}] are outside "
                    "geographic degree limits (-180..180, -90..90). CRS is ambiguous and "
                    "cannot be inferred without explicit projection metadata."
                )
        else:
            info["crs_status"] = "missing"
            info["crs_warning"] = "Dataset has no geometries and missing CRS metadata."

    return info
