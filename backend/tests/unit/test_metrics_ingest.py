"""Unit tests for metric segment ingest, idempotency and retention (issue #188)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from backend.services.syncthing_service import (
    SyncthingService,
    clamp_cpu_metric,
    clamp_gpu_metric,
)
from backend.store import get_store
from shared.file_ops.yaml_utils import write_yaml
from shared.schemas.cpu_metric import CPUMetric
from shared.schemas.gpu_metric import GPUInfo, GPUMetric
from shared.schemas.job_paths import Paths
from shared.schemas.job_spec import JobSpec
from shared.schemas.job_state import JobState
from shared.schemas.job_status import JobStatus
from shared.schemas.metric_segment import MetricSegment
from shared.schemas.node_spec import NodeSpec
from shared.schemas.resources import Resources
from shared.schemas.retry import RetryPolicy

pytestmark = pytest.mark.unit

NOW = datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc)


def _node(node_id: str = "node-x") -> NodeSpec:
    return NodeSpec(
        node_id=node_id,
        hostname=f"{node_id}.lan",
        gpus=[GPUInfo(name="NVIDIA RTX 4090", memory_gb=24)],
        cpus=8,
        memory_gb=32,
        os="linux",
        status="ONLINE",
        last_heartbeat=NOW,
    )


def _job_state(job_id: str = "job-1") -> JobState:
    return JobState(
        job_id=job_id,
        spec=JobSpec(
            name="metrics-test",
            command="echo hi",
            working_dir="/workspace",
            env={},
            resources=Resources(gpus=1, cpus=2, memory_gb=4),
            paths=Paths(input="/data/in", output="/data/out"),
            retry=RetryPolicy(max_retries=0, retry_delay_seconds=0),
        ),
        status=JobStatus.PENDING,
        created_at=NOW,
        retry_count=0,
    )


def _segment(
    *,
    node_id: str = "node-x",
    job_id: str | None = None,
    segment_id: str = "metrics-1700000000-abcdef",
    timestamp: datetime | None = None,
    gpus: list[GPUMetric] | None = None,
    cpus: list[CPUMetric] | None = None,
) -> MetricSegment:
    ts = timestamp or NOW
    return MetricSegment(
        segment_id=segment_id,
        node_id=node_id,
        job_id=job_id,
        started_at=ts - timedelta(minutes=5),
        ended_at=ts,
        gpu_metrics=gpus
        if gpus is not None
        else [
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
        cpu_metrics=cpus
        if cpus is not None
        else [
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


# --- clamp helpers (AC-10) -------------------------------------------------


def test_clamp_gpu_metric_bounds() -> None:
    high = GPUMetric.model_construct(
        timestamp=NOW,
        gpu_index=0,
        memory_used_mb=99999,
        memory_total_mb=1000,
        utilization_percent=150,
        temperature_c=200,
        origin="real",
    )
    clamped = clamp_gpu_metric(high)
    assert clamped.utilization_percent == 100
    assert clamped.temperature_c == 150
    assert clamped.memory_used_mb == 1000

    low = GPUMetric.model_construct(
        timestamp=NOW,
        gpu_index=0,
        memory_used_mb=-1,
        memory_total_mb=1000,
        utilization_percent=-5,
        temperature_c=-100,
        origin="real",
    )
    clamped = clamp_gpu_metric(low)
    assert clamped.utilization_percent == 0
    assert clamped.temperature_c == -50
    assert clamped.memory_used_mb == 0


def test_clamp_cpu_metric_bounds() -> None:
    metric = CPUMetric.model_construct(
        timestamp=NOW,
        cpu_percent=150,
        memory_percent=-10,
        temperature_c=500,
        memory_used_gb=1.0,
        origin="real",
    )
    clamped = clamp_cpu_metric(metric)
    assert clamped.cpu_percent == 100
    assert clamped.memory_percent == 0
    assert clamped.temperature_c == 150


# --- ingestion (AC-8, AC-11) ----------------------------------------------


async def test_ingest_node_segment_creates_real_rows(tmp_path: Path, seeding_disabled):
    store = get_store()
    await store.create_node(_node())
    service = SyncthingService(tmp_path)
    path = _write_segment(tmp_path, _segment())

    await service._process_metrics_file("node-x", None, str(path))

    metrics = await store.get_node_metrics("node-x")
    assert metrics is not None
    assert len(metrics.gpu_metrics) == 1
    assert len(metrics.cpu_metrics) == 1
    assert metrics.gpu_metrics[0].origin == "real"
    assert metrics.cpu_metrics[0].origin == "real"
    assert metrics.gpu_metrics[0].utilization_percent == 55
    assert metrics.summary.gpu_util_avg == 55
    assert metrics.summary.cpu_avg_percent == 30
    assert str(path) in service._processed_files


async def test_ingest_job_segment_creates_real_rows(tmp_path: Path, seeding_disabled):
    store = get_store()
    await store.create_node(_node())
    await store.create_job_with_id(_job_state("job-1"))
    service = SyncthingService(tmp_path)
    path = _write_segment(tmp_path, _segment(job_id="job-1"))

    await service._process_metrics_file(None, "job-1", str(path))

    metrics = await store.get_job_metrics("job-1")
    assert metrics is not None
    assert len(metrics.gpu_metrics) == 1
    assert len(metrics.cpu_metrics) == 1
    assert metrics.gpu_metrics[0].origin == "real"


# --- idempotency (AC-9) ----------------------------------------------------


async def test_ingest_is_idempotent_within_service(tmp_path: Path, seeding_disabled):
    store = get_store()
    await store.create_node(_node())
    service = SyncthingService(tmp_path)
    path = _write_segment(tmp_path, _segment())

    await service._process_metrics_file("node-x", None, str(path))
    await service._process_metrics_file("node-x", None, str(path))

    metrics = await store.get_node_metrics("node-x")
    assert metrics is not None
    assert len(metrics.gpu_metrics) == 1
    assert len(metrics.cpu_metrics) == 1


async def test_ingest_is_idempotent_across_restart(tmp_path: Path, seeding_disabled):
    store = get_store()
    await store.create_node(_node())
    path = _write_segment(tmp_path, _segment())

    first = SyncthingService(tmp_path)
    await first._process_metrics_file("node-x", None, str(path))

    # A fresh service has an empty _processed_files (a restart or rescan).
    second = SyncthingService(tmp_path)
    await second._process_metrics_file("node-x", None, str(path))

    metrics = await store.get_node_metrics("node-x")
    assert metrics is not None
    assert len(metrics.gpu_metrics) == 1
    assert len(metrics.cpu_metrics) == 1
    assert str(path) in second._processed_files


# --- rejected / malformed segments (AC-11) --------------------------------


async def test_unknown_node_is_rejected_and_retried(
    tmp_path: Path, seeding_disabled, caplog
):
    store = get_store()
    service = SyncthingService(tmp_path)
    path = _write_segment(tmp_path, _segment(node_id="ghost"))

    with caplog.at_level(logging.ERROR):
        await service._process_metrics_file("ghost", None, str(path))

    assert any("unknown node" in record.message for record in caplog.records)
    assert str(path) not in service._processed_files
    assert await store.get_node_metrics("ghost") is None

    # Once the node registers, a later scan ingests the segment.
    await store.create_node(_node("ghost"))
    await service._process_metrics_file("ghost", None, str(path))
    metrics = await store.get_node_metrics("ghost")
    assert metrics is not None
    assert len(metrics.cpu_metrics) == 1


async def test_unknown_job_is_rejected_and_retried(
    tmp_path: Path, seeding_disabled, caplog
):
    store = get_store()
    await store.create_node(_node())
    service = SyncthingService(tmp_path)
    path = _write_segment(tmp_path, _segment(job_id="job-1"))

    with caplog.at_level(logging.ERROR):
        await service._process_metrics_file(None, "job-1", str(path))

    assert any("unknown job" in record.message for record in caplog.records)
    assert str(path) not in service._processed_files

    # Job appears later -> retried on the next scan.
    await store.create_job_with_id(_job_state("job-1"))
    await service._process_metrics_file(None, "job-1", str(path))
    metrics = await store.get_job_metrics("job-1")
    assert metrics is not None
    assert len(metrics.cpu_metrics) == 1


async def test_malformed_yaml_logs_error_and_retries(
    tmp_path: Path, seeding_disabled, caplog
):
    store = get_store()
    await store.create_node(_node())
    service = SyncthingService(tmp_path)
    path = tmp_path / "nodes" / "node-x" / "metrics" / "metrics-1700000000-abcdef.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not: [valid", encoding="utf-8")

    with caplog.at_level(logging.ERROR):
        await service._process_metrics_file("node-x", None, str(path))

    assert str(path) not in service._processed_files
    metrics = await store.get_node_metrics("node-x")
    assert metrics is not None
    assert metrics.gpu_metrics == []

    # Rewrite with a valid segment -> picked up on retry.
    _write_segment(tmp_path, _segment())
    await service._process_metrics_file("node-x", None, str(path))
    metrics = await store.get_node_metrics("node-x")
    assert metrics is not None
    assert len(metrics.gpu_metrics) == 1


async def test_segment_id_mismatch_is_skipped(tmp_path: Path, seeding_disabled, caplog):
    store = get_store()
    await store.create_node(_node())
    service = SyncthingService(tmp_path)
    segment = _segment(segment_id="metrics-1700000000-abcdef")
    path = _write_segment(tmp_path, segment)
    renamed = path.with_name("metrics-1700000000-123456.yaml")
    path.rename(renamed)

    with caplog.at_level(logging.WARNING):
        await service._process_metrics_file("node-x", None, str(renamed))

    assert any("segment_id mismatch" in record.message for record in caplog.records)
    metrics = await store.get_node_metrics("node-x")
    assert metrics is not None
    assert metrics.gpu_metrics == []


async def test_node_id_mismatch_is_skipped(tmp_path: Path, seeding_disabled, caplog):
    store = get_store()
    await store.create_node(_node("node-x"))
    await store.create_node(_node("node-y"))
    service = SyncthingService(tmp_path)
    path = _write_segment(tmp_path, _segment(node_id="node-x"))

    with caplog.at_level(logging.WARNING):
        await service._process_metrics_file("node-y", None, str(path))

    assert any("node_id mismatch" in record.message for record in caplog.records)
    metrics = await store.get_node_metrics("node-x")
    assert metrics is not None
    assert metrics.gpu_metrics == []


# --- retention (AC-12) -----------------------------------------------------


async def test_retention_deletes_only_old_rows(tmp_path: Path, seeding_disabled):
    store = get_store()
    await store.create_node(_node())
    service = SyncthingService(tmp_path)

    old_ts = NOW - timedelta(days=8)
    boundary_ts = NOW - timedelta(days=7)
    fresh_ts = NOW - timedelta(days=1)
    for suffix, ts in (
        ("aaaaaa", old_ts),
        ("bbbbbb", boundary_ts),
        ("cccccc", fresh_ts),
    ):
        segment = _segment(
            segment_id=f"metrics-{int(ts.timestamp()):010d}-{suffix}",
            timestamp=ts,
        )
        path = _write_segment(tmp_path, segment)
        await service._process_metrics_file("node-x", None, str(path))

    deleted = await service._purge_old_metrics(now=NOW)

    assert deleted == 2  # old GPU row + old CPU row
    metrics = await store.get_node_metrics("node-x")
    assert metrics is not None
    assert len(metrics.gpu_metrics) == 2
    assert len(metrics.cpu_metrics) == 2


async def test_start_purges_expired_metric_rows(tmp_path: Path, seeding_disabled):
    store = get_store()
    await store.create_node(_node())
    old_ts = datetime.now(timezone.utc) - timedelta(days=8)
    segment = _segment(
        segment_id=f"metrics-{int(old_ts.timestamp()):010d}-abcdef",
        timestamp=old_ts,
    )
    _write_segment(tmp_path, segment)

    service = SyncthingService(tmp_path)
    await service.start()
    try:
        metrics = await store.get_node_metrics("node-x")
        assert metrics is not None
        assert metrics.gpu_metrics == []
        assert metrics.cpu_metrics == []
    finally:
        await service.stop()


async def test_delete_metrics_before_helper(tmp_path: Path, seeding_disabled):
    store = get_store()
    await store.create_node(_node())
    service = SyncthingService(tmp_path)
    old_ts = NOW - timedelta(days=10)
    new_ts = NOW - timedelta(hours=1)
    for suffix, ts in (("aaaaaa", old_ts), ("bbbbbb", new_ts)):
        segment = _segment(
            segment_id=f"metrics-{int(ts.timestamp()):010d}-{suffix}",
            timestamp=ts,
        )
        # Ingest directly against the store's rows by routing through a service.
        path = _write_segment(tmp_path, segment)
        await service._process_metrics_file("node-x", None, str(path))

    deleted = await store.delete_metrics_before(NOW - timedelta(days=7))
    assert deleted == 2
    metrics = await store.get_node_metrics("node-x")
    assert metrics is not None
    assert len(metrics.gpu_metrics) == 1
    assert len(metrics.cpu_metrics) == 1
