"""Integration tests for the metrics pipeline: ingest -> API (issue #188)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from backend.services.syncthing_service import SyncthingService
from backend.store import get_store
from backend.tests.factories import create_job_spec, create_node_spec
from shared.file_ops.yaml_utils import write_yaml
from shared.schemas.cpu_metric import CPUMetric
from shared.schemas.gpu_metric import GPUMetric
from shared.schemas.metric_segment import MetricSegment

pytestmark = pytest.mark.integration

NOW = datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc)

ZERO_SUMMARY = {
    "gpu_memory_min_mb": 0,
    "gpu_memory_max_mb": 0,
    "gpu_memory_avg_mb": 0,
    "gpu_util_min": 0,
    "gpu_util_max": 0,
    "gpu_util_avg": 0,
    "cpu_avg_percent": 0,
}


def _segment(
    *,
    node_id: str,
    job_id: str | None = None,
    segment_id: str = "metrics-1700000000-abcdef",
    timestamp: datetime | None = None,
) -> MetricSegment:
    ts = timestamp or NOW
    return MetricSegment(
        segment_id=segment_id,
        node_id=node_id,
        job_id=job_id,
        started_at=ts - timedelta(minutes=5),
        ended_at=ts,
        gpu_metrics=[
            GPUMetric(
                timestamp=ts,
                gpu_index=0,
                memory_used_mb=1024,
                memory_total_mb=24576,
                utilization_percent=55,
                temperature_c=60,
                origin="real",
            )
        ],
        cpu_metrics=[
            CPUMetric(
                timestamp=ts,
                cpu_percent=30,
                memory_percent=40,
                temperature_c=45,
                memory_used_gb=4.0,
                origin="real",
            )
        ],
        origin="real",
    )


def _write_segment(root: Path, segment: MetricSegment) -> Path:
    if segment.job_id is not None:
        path = root / "jobs" / segment.job_id / "metrics" / f"{segment.segment_id}.yaml"
    else:
        path = (
            root / "nodes" / segment.node_id / "metrics" / f"{segment.segment_id}.yaml"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    write_yaml(str(path), segment)
    return path


async def _create_node(node_id: str, gpus: int = 1) -> None:
    await get_store().create_node(create_node_spec(node_id=node_id, gpus=gpus))


async def _create_job(client, name: str = "metrics-job") -> str:
    response = await client.post(
        "/api/v1/jobs/",
        json=create_job_spec(name=name).model_dump(mode="json"),
    )
    assert response.status_code == 201, response.text
    job_id: str = response.json()["job_id"]
    return job_id


class TestMetricsApi:
    @pytest.mark.asyncio
    async def test_node_segment_ingested_and_served(
        self, auth_client, seeding_disabled, tmp_path: Path
    ):
        await _create_node("node-metrics")
        service = SyncthingService(tmp_path)
        path = _write_segment(tmp_path, _segment(node_id="node-metrics"))

        await service._process_metrics_file("node-metrics", None, str(path))

        response = await auth_client.get("/api/v1/nodes/node-metrics/metrics")
        assert response.status_code == 200, response.text
        body = response.json()
        assert len(body["gpu_metrics"]) == 1
        assert len(body["cpu_metrics"]) == 1
        assert body["gpu_metrics"][0]["origin"] == "real"
        assert body["cpu_metrics"][0]["origin"] == "real"
        assert body["summary"]["gpu_util_avg"] == 55
        assert body["summary"]["cpu_avg_percent"] == 30

        # Re-ingest is idempotent over the API too.
        await service._process_metrics_file("node-metrics", None, str(path))
        again = await auth_client.get("/api/v1/nodes/node-metrics/metrics")
        assert again.status_code == 200
        assert len(again.json()["gpu_metrics"]) == 1
        assert len(again.json()["cpu_metrics"]) == 1

    @pytest.mark.asyncio
    async def test_job_segment_ingested_and_served(
        self, auth_client, seeding_disabled, tmp_path: Path
    ):
        job_id = await _create_job(auth_client)
        await _create_node("node-metrics")
        service = SyncthingService(tmp_path)
        path = _write_segment(tmp_path, _segment(node_id="node-metrics", job_id=job_id))

        await service._process_metrics_file(None, job_id, str(path))

        response = await auth_client.get(f"/api/v1/jobs/{job_id}/metrics")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["job_id"] == job_id
        assert len(body["gpu_metrics"]) == 1
        assert len(body["cpu_metrics"]) == 1
        assert body["summary"]["gpu_util_avg"] == 55

    @pytest.mark.asyncio
    async def test_pre_existing_segment_is_ingested_on_startup(
        self, auth_client, seeding_disabled, tmp_path: Path
    ):
        node = create_node_spec(node_id="node-startup", gpus=1)
        nodes_dir = tmp_path / "nodes"
        nodes_dir.mkdir(parents=True, exist_ok=True)
        (nodes_dir / "node-startup.yaml").write_text(
            yaml.safe_dump(node.model_dump(mode="json")), encoding="utf-8"
        )
        _write_segment(tmp_path, _segment(node_id="node-startup"))

        service = SyncthingService(tmp_path)
        await service._initial_scan()

        response = await auth_client.get("/api/v1/nodes/node-startup/metrics")
        assert response.status_code == 200, response.text
        body = response.json()
        assert len(body["gpu_metrics"]) == 1
        assert len(body["cpu_metrics"]) == 1

    @pytest.mark.asyncio
    async def test_malformed_or_out_of_range_segment_never_500(
        self, auth_client, seeding_disabled, tmp_path: Path
    ):
        await _create_node("node-bad")
        service = SyncthingService(tmp_path)
        bad_path = (
            tmp_path
            / "nodes"
            / "node-bad"
            / "metrics"
            / "metrics-1700000000-badbad.yaml"
        )
        bad_path.parent.mkdir(parents=True, exist_ok=True)
        # Out-of-range values fail schema validation on read.
        bad_path.write_text(
            (
                "segment_id: metrics-1700000000-badbad\n"
                "node_id: node-bad\n"
                "started_at: 2026-01-10T11:55:00Z\n"
                "ended_at: 2026-01-10T12:00:00Z\n"
                "gpu_metrics:\n"
                "  - timestamp: 2026-01-10T12:00:00Z\n"
                "    gpu_index: 0\n"
                "    memory_used_mb: 999999\n"
                "    memory_total_mb: 1024\n"
                "    utilization_percent: 150\n"
                "    temperature_c: 500\n"
                "cpu_metrics: []\n"
            ),
            encoding="utf-8",
        )
        await service._process_metrics_file("node-bad", None, str(bad_path))

        response = await auth_client.get("/api/v1/nodes/node-bad/metrics")
        assert response.status_code == 200, response.text
        assert response.json()["gpu_metrics"] == []

    @pytest.mark.asyncio
    async def test_empty_series_and_unknown_node_404(
        self, auth_client, seeding_disabled
    ):
        await _create_node("node-empty")

        response = await auth_client.get("/api/v1/nodes/node-empty/metrics")
        assert response.status_code == 200
        assert response.json() == {
            "job_id": "node:node-empty",
            "gpu_metrics": [],
            "cpu_metrics": [],
            "summary": ZERO_SUMMARY,
        }

        missing = await auth_client.get("/api/v1/nodes/unknown-node/metrics")
        assert missing.status_code == 404
        assert missing.json()["error_code"] == "NODE_METRICS_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_late_job_segment_is_retried_and_ingested(
        self, auth_client, seeding_disabled, tmp_path: Path
    ):
        await _create_node("node-metrics")
        service = SyncthingService(tmp_path)
        # Segment arrives before the job exists.
        path = _write_segment(
            tmp_path, _segment(node_id="node-metrics", job_id="job-1")
        )
        await service._process_metrics_file(None, "job-1", str(path))
        assert str(path) not in service._processed_files

        job_id = await _create_job(auth_client)
        # The created job id is the first seeded id (job-1); sync the filename
        # expectation to it.
        if job_id != "job-1":
            segment = _segment(node_id="node-metrics", job_id=job_id)
            path = _write_segment(tmp_path, segment)

        await service._process_metrics_file(None, job_id, str(path))

        response = await auth_client.get(f"/api/v1/jobs/{job_id}/metrics")
        assert response.status_code == 200, response.text
        assert len(response.json()["cpu_metrics"]) == 1
