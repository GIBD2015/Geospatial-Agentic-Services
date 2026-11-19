"""Regression tests for PR #8 review items.

Covers:
1. Workflow DAG failure detection & dependent step suppression
2. STAC Agent: removal of synthetic fallbacks on failure or empty results
3. GeoParquet: bounding-box filtering and output format verification
4. Security: SSRF protection, authentication, and input validation
5. CRS Handling: validation for missing, ambiguous, and mismatched CRS
6. Benchmarking: actual JSON Schema validation and empirical reproducibility measurements
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import geopandas as gpd
import pytest
from shapely.geometry import Point, box

from gas_server.agents.cloud_native_stac_agent import CloudNativeStacAgent, StacTaskPlan
from gas_server.core.benchmark_suite import (
    GasBenchmarkRunner,
    measure_dag_reproducibility,
    measure_task_reproducibility,
    validate_schema_compliance,
)
from gas_server.core.service_core import _build_task_payload
from gas_server.core.crs_utils import validate_vector_crs_and_bbox
from gas_server.core.security import (
    SecurityValidationError,
    is_safe_remote_url,
    validate_safe_remote_url,
    validate_workflow_plan_input,
    verify_request_auth,
)
from gas_server.core.workflow_dag_executor import (
    GasWorkflowDagExecutor,
    WorkflowDagError,
    auto_reproject_vector_dataset,
    inspect_geojson_crs_and_bbox,
    is_step_result_failed,
)


# ==============================================================================
# 1. Workflow DAG: Failure Detection & Dependent Step Suppression
# ==============================================================================


def test_workflow_dag_upstream_failure_prevents_dependent_step(tmp_path):
    """When an upstream step fails, dependent steps must be skipped, while independent steps continue."""
    executed_steps: list[str] = []

    def mock_runner(step_req: dict) -> dict:
        sid = step_req["step_id"]
        executed_steps.append(sid)
        if sid == "step_fail":
            return {
                "status": "failed",
                "state": "TASK_STATE_FAILED",
                "error": "Simulated upstream agent crash",
            }
        return {
            "status": "successful",
            "state": "TASK_STATE_COMPLETED",
            "outputs": {"dataset_paths": []},
        }

    plan = {
        "steps": [
            {
                "step_id": "step_fail",
                "agent_id": "geospatial_data_inspection_agent",
                "instructions": "Inspect data",
            },
            {
                "step_id": "step_independent",
                "agent_id": "web_mapping_app_agent",
                "instructions": "Independent task",
            },
            {
                "step_id": "step_dependent",
                "agent_id": "spatial_analysis_agent",
                "instructions": "Buffer results",
                "depends_on": ["step_fail"],
            },
        ]
    }

    executor = GasWorkflowDagExecutor(step_runner=mock_runner, work_dir=tmp_path)
    result = executor.execute(plan)

    # step_dependent must NOT have executed
    assert "step_fail" in executed_steps
    assert "step_independent" in executed_steps
    assert "step_dependent" not in executed_steps

    # Overall DAG status must be failed
    assert result["status"] == "failed"
    assert "step_fail" in result["failed_steps"]
    assert "step_dependent" in result["skipped_steps"]

    # Step results contain failure and skip details
    assert result["step_results"]["step_dependent"]["status"] == "skipped"
    assert "step_fail" in result["step_results"]["step_dependent"]["error"]


def test_workflow_dag_runner_exception_detected_and_handled(tmp_path):
    """If a step runner raises an unhandled exception, it is caught and blocks downstream steps."""
    executed_steps: list[str] = []

    def exploding_runner(step_req: dict) -> dict:
        sid = step_req["step_id"]
        executed_steps.append(sid)
        if sid == "step_crash":
            raise RuntimeError("Database connection timed out during execution.")
        return {"status": "successful", "outputs": {}}

    plan = {
        "steps": [
            {"step_id": "step_crash", "agent_id": "mapping_agent", "instructions": "Render map"},
            {"step_id": "step_downstream", "agent_id": "mapping_agent", "instructions": "Export", "depends_on": ["step_crash"]},
        ]
    }

    executor = GasWorkflowDagExecutor(step_runner=exploding_runner, work_dir=tmp_path)
    result = executor.execute(plan)

    assert result["status"] == "failed"
    assert "step_crash" in result["failed_steps"]
    assert "step_downstream" in result["skipped_steps"]
    assert "step_downstream" not in executed_steps
    assert "Database connection timed out" in result["step_results"]["step_crash"]["error"]


# ==============================================================================
# 2. STAC Agent: No Synthetic Results on Failure or Empty Data
# ==============================================================================


def test_stac_agent_avoids_synthetic_results_on_http_failure(tmp_path):
    """When a STAC query encounters an HTTP/network failure, it raises an error, not fake scenes."""
    agent = CloudNativeStacAgent()
    agent.output_dir = tmp_path

    plan = StacTaskPlan(
        action="stac_search",
        catalog_provider="earth_search",
        collection="sentinel-2-l2a",
        bbox=[-77.95, 40.72, -77.75, 40.86],
        datetime_range="2026-01-01T00:00:00Z/2026-02-01T23:59:59Z",
        max_cloud_cover=20.0,
        limit=10,
        output_format="geojson",
        include_map=True,
        include_html_report=True,
        include_markdown_report=False,
        notes=[],
    )

    with patch.object(agent.session, "post") as mock_post:
        mock_resp = MagicMock()
        mock_resp.raise_for_status.side_effect = ConnectionError("Failed to reach Earth Search API")
        mock_post.return_value = mock_resp

        with pytest.raises(RuntimeError, match="STAC catalog query failed"):
            agent.search_stac_catalog(plan)


def test_stac_agent_returns_empty_result_when_no_data(tmp_path):
    """When a STAC query returns 0 features, return an empty-result response, NOT synthetic scenes."""
    agent = CloudNativeStacAgent()
    agent.output_dir = tmp_path

    plan = StacTaskPlan(
        action="stac_search",
        catalog_provider="earth_search",
        collection="sentinel-2-l2a",
        bbox=[-77.95, 40.72, -77.75, 40.86],
        datetime_range="2026-01-01T00:00:00Z/2026-02-01T23:59:59Z",
        max_cloud_cover=5.0,
        limit=10,
        output_format="geojson",
        include_map=True,
        include_html_report=True,
        include_markdown_report=False,
        notes=[],
    )

    with patch.object(agent.session, "post") as mock_post:
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        # Valid 200 OK response with zero matching items
        mock_resp.json.return_value = {"type": "FeatureCollection", "features": []}
        mock_post.return_value = mock_resp

        gdf, query_info = agent.search_stac_catalog(plan)

        assert gdf.empty
        assert len(gdf) == 0
        assert query_info["scene_count"] == 0
        assert query_info["status"] == "empty_result"

        # Ensure NO synthetic scenes were added
        assert "sentinel-2-l2a_tile_sw" not in list(gdf.get("scene_id", []))


# ==============================================================================
# 3. GeoParquet: Bounding-Box Filtering and Format Verification
# ==============================================================================


def test_geoparquet_bbox_filtering_is_actually_applied(tmp_path):
    """Verify that filter_input_dataset strictly removes features outside plan.bbox."""
    # Create dataset with 3 points inside State College and 3 points outside
    gdf = gpd.GeoDataFrame(
        {
            "id": [1, 2, 3, 4, 5, 6],
            "name": ["Inside1", "Inside2", "Inside3", "OutsideNYC", "OutsideSF", "OutsidePHL"],
            "geometry": [
                Point(-77.86, 40.79),  # Inside State College
                Point(-77.85, 40.80),  # Inside State College
                Point(-77.84, 40.81),  # Inside State College
                Point(-74.00, 40.71),  # Outside (NYC)
                Point(-122.41, 37.77),  # Outside (San Francisco)
                Point(-75.16, 39.95),  # Outside (Philadelphia)
            ],
        },
        crs="EPSG:4326",
    )
    dataset_path = tmp_path / "points.geojson"
    gdf.to_file(dataset_path, driver="GeoJSON")

    agent = CloudNativeStacAgent()
    agent.output_dir = tmp_path

    plan = StacTaskPlan(
        action="filter_local_dataset",
        catalog_provider="earth_search",
        collection="local_vector",
        bbox=[-77.95, 40.72, -77.75, 40.86],  # State College bbox
        datetime_range="",
        max_cloud_cover=100.0,
        limit=50,
        output_format="parquet",
        include_map=False,
        include_html_report=False,
        include_markdown_report=False,
        notes=[],
    )

    filtered_gdf, query_info = agent.filter_input_dataset([str(dataset_path)], plan)

    # Exactly 3 points should remain, the 3 outside points must be discarded
    assert len(filtered_gdf) == 3
    assert query_info["initial_feature_count"] == 6
    assert query_info["filtered_feature_count"] == 3
    assert query_info["bbox_filter_applied"] is True
    assert set(filtered_gdf["name"]) == {"Inside1", "Inside2", "Inside3"}


def test_geoparquet_output_file_matches_declared_format(tmp_path):
    """Verify that output files match declared formats: Parquet has PAR1 magic, GPKG is SQLite."""
    agent = CloudNativeStacAgent()
    agent.output_dir = tmp_path

    gdf = gpd.GeoDataFrame(
        {"id": [1, 2], "val": [10.0, 20.0], "geometry": [Point(-77.8, 40.8), Point(-77.7, 40.9)]},
        crs="EPSG:4326",
    )

    # 1. Parquet
    parquet_path = agent.save_dataset(gdf, "test parquet query", "parquet")
    assert parquet_path.endswith(".parquet")
    assert Path(parquet_path).exists()
    header_bytes = Path(parquet_path).read_bytes()[:4]
    assert header_bytes == b"PAR1", "Parquet file must start with PAR1 magic header"

    # 2. GeoPackage
    gpkg_path = agent.save_dataset(gdf, "test gpkg query", "gpkg")
    assert gpkg_path.endswith(".gpkg")
    assert Path(gpkg_path).exists()
    gpkg_header = Path(gpkg_path).read_bytes()[:16]
    assert gpkg_header.startswith(b"SQLite format 3"), "GPKG file must start with SQLite format header"

    # 3. CSV
    csv_path = agent.save_dataset(gdf, "test csv query", "csv")
    assert csv_path.endswith(".csv")
    csv_text = Path(csv_path).read_text(encoding="utf-8")
    assert "longitude,latitude" in csv_text or "id,val" in csv_text


# ==============================================================================
# 4. Security: Remote URLs, Authentication & Input Validation
# ==============================================================================


def test_security_remote_url_validation_blocks_ssrf():
    """Unsafe remote URLs (cloud metadata, loopback, file/ftp schemes) must be blocked."""
    # Link-local / cloud metadata IP
    safe, reason = is_safe_remote_url("http://169.254.169.254/latest/meta-data/")
    assert not safe
    assert "link-local" in reason or "blocked" in reason

    # Prohibited non-HTTP scheme
    safe, reason = is_safe_remote_url("file:///etc/passwd")
    assert not safe
    assert "scheme" in reason

    # Loopback address when local not explicitly permitted
    safe, reason = is_safe_remote_url("http://127.0.0.1:4042/api", allow_local=False)
    assert not safe
    assert "loopback" in reason or "blocked" in reason

    # Valid public HTTPS URL
    safe, _ = is_safe_remote_url("https://earth-search.aws.element84.com/v1/search")
    assert safe


def test_security_auth_verification(monkeypatch):
    """Authentication checks must enforce configured tokens and reject unauthorized requests."""
    monkeypatch.setenv("GAS_API_KEY", "secret-test-token-123")

    # Missing header -> rejected
    ok, err = verify_request_auth({})
    assert not ok
    assert "missing" in str(err).lower()

    # Wrong token -> rejected
    ok, err = verify_request_auth({"Authorization": "Bearer wrong-token"})
    assert not ok
    assert "invalid" in str(err).lower()

    # Correct Bearer token -> accepted
    ok, _ = verify_request_auth({"Authorization": "Bearer secret-test-token-123"})
    assert ok

    # Correct X-API-Key header -> accepted
    ok, _ = verify_request_auth({"X-API-Key": "secret-test-token-123"})
    assert ok


def test_security_workflow_plan_validation():
    """Malformed or oversized workflow plans must be rejected."""
    # Empty plan
    with pytest.raises(SecurityValidationError, match="non-empty"):
        validate_workflow_plan_input({"steps": []})

    # Too many steps (DoS)
    with pytest.raises(SecurityValidationError, match="exceeds maximum"):
        validate_workflow_plan_input({"steps": [{"step_id": f"s_{i}", "agent_id": "a", "instructions": "x"} for i in range(150)]})

    # Invalid step_id characters (injection attempt)
    with pytest.raises(SecurityValidationError, match="Invalid characters"):
        validate_workflow_plan_input({"steps": [{"step_id": "step; rm -rf /", "agent_id": "a", "instructions": "x"}]})


# ==============================================================================
# 5. CRS Handling: Missing and Ambiguous CRS
# ==============================================================================


def test_crs_validation_detects_missing_projected_coordinates(tmp_path):
    """Datasets with metric/projected coordinates and missing CRS must be flagged as ambiguous."""
    # UTM-like coordinates (meters) without CRS
    gdf_utm_nocrs = gpd.GeoDataFrame(
        {"id": [1]},
        geometry=[box(500000.0, 4500000.0, 501000.0, 4501000.0)],
        crs=None,
    )
    utm_path = tmp_path / "utm_missing_crs.geojson"
    gdf_utm_nocrs.to_file(utm_path, driver="GeoJSON")

    info = inspect_geojson_crs_and_bbox(utm_path)
    assert info["crs_status"] == "ambiguous"
    assert info["is_geographic"] is False
    assert "geographic degree" in info["crs_warning"]

    # Attempting to auto-reproject ambiguous metric coordinates must raise ValueError
    with pytest.raises(ValueError, match="ambiguous"):
        auto_reproject_vector_dataset(utm_path)


def test_crs_validation_infers_geographic_coordinates_with_warning(tmp_path):
    """Datasets with missing CRS but degree-like coordinates should infer EPSG:4326 with warning."""
    gdf_deg_nocrs = gpd.GeoDataFrame(
        {"id": [1]},
        geometry=[box(-77.9, 40.7, -77.8, 40.8)],
        crs=None,
    )
    # Direct GeoDataFrame inspection without CRS
    info_gdf = validate_vector_crs_and_bbox(gdf_deg_nocrs)
    assert info_gdf["crs_status"] == "inferred"
    assert info_gdf["crs"] == "EPSG:4326"
    assert info_gdf["is_geographic"] is True
    assert "Inferred EPSG:4326" in info_gdf["crs_warning"]

    # File without explicit CRS metadata in GeoJSON
    deg_path = tmp_path / "deg_missing_crs.geojson"
    gdf_deg_nocrs.to_file(deg_path, driver="GeoJSON")
    info = inspect_geojson_crs_and_bbox(deg_path)
    assert info["crs_status"] == "inferred"
    assert info["crs"] == "EPSG:4326"
    assert info["is_geographic"] is True


# ==============================================================================
# 6. Benchmarking: Schema Compliance & Measured Reproducibility
# ==============================================================================


def test_benchmark_schema_validation_against_json_schema():
    """score_normalized_response must validate strictly against task_response.schema.json."""
    runner = GasBenchmarkRunner()

    valid_payload = _build_task_payload(
        task_id="t-1",
        agent_id="test_agent",
        agent_name="Test Agent",
        agent_version="1.0.0",
        state="TASK_STATE_COMPLETED",
        query="test task",
        requested_skill=None,
        result={
            "outputs": {
                "summary": "Completed successfully.",
                "data_summary": {"feature_count": 5},
                "output_files": ["sample.geojson"],
                "dataset_paths": ["sample.geojson"],
            }
        },
        error_message=None,
        agent_id_for_artifacts="test_agent",
        output_delivery="url",
        public_base_url="https://www.geospatial-agentic-services.online",
    )

    # Valid payload satisfies schema
    score = runner.score_normalized_response(valid_payload)
    assert score["schema_compliant"] is True

    # Corrupting payload (e.g. invalid task.status enum) violates schema
    invalid_payload = json.loads(json.dumps(valid_payload))
    invalid_payload["task"]["status"] = "totally_invalid_status"
    score_invalid = runner.score_normalized_response(invalid_payload)
    assert score_invalid["schema_compliant"] is False


def test_benchmark_reproducibility_is_empirically_measured():
    """Reproducibility metric must be calculated from actual output comparison."""
    run1 = {
        "outputs": {"text": "Done", "output_files": ["a.geojson", "b.png"], "dataset_size": {"feature_count": 10}},
        "complementary": {"Provenance": {"Tool Calls": {"count": 2}}},
    }
    run2_identical = {
        "outputs": {"text": "Done", "output_files": ["a.geojson", "b.png"], "dataset_size": {"feature_count": 10}},
        "complementary": {"Provenance": {"Tool Calls": {"count": 2}}},
    }
    run2_divergent = {
        "outputs": {"text": "Done", "output_files": ["a.geojson"], "dataset_size": {"feature_count": 4}},  # different
        "complementary": {"Provenance": {"Tool Calls": {"count": 1}}},
    }

    score_identical = measure_task_reproducibility(run1, run2_identical)
    assert score_identical == 1.0

    score_divergent = measure_task_reproducibility(run1, run2_divergent)
    assert score_divergent < 1.0
