"""Unit tests for agent metrics sampling, segments, retention and accumulation."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent import metrics as metrics_mod
from agent.config import build_settings
from agent.loop import METRICS_TASK, Agent
from agent.metrics import (
    MAX_SAMPLES_PER_SEGMENT,
    SAMPLE_INTERVAL_BUSY,
    SAMPLE_INTERVAL_IDLE,
    SEGMENT_WINDOW_SECONDS,
    MetricsAccumulator,
    build_segment,
    clamp_cpu,
    clamp_gpu,
    filter_gpu_indices,
    generate_segment_id,
    parse_cuda_visible_devices,
    prune_old_segments,
    resolve_gpu_indices,
    sample_cpu,
    sample_gpu,
    sample_interval_seconds,
    write_segment,
)
from agent.paths import resolve_paths
from agent.tests.conftest import RecordingWatcher, wait_until
from shared.file_ops.yaml_utils import read_yaml, write_yaml
from shared.schemas.cpu_metric import CPUMetric
from shared.schemas.gpu_metric import GPUInfo, GPUMetric
from shared.schemas.metric_segment import SEGMENT_ID_PATTERN, MetricSegment

pytestmark = pytest.mark.unit


def _fake_pynvml(
    *,
    util: float = 72,
    used_bytes: int = 4096 * 1024 * 1024,
    temperature: int = 65,
    temperature_error: bool = False,
):
    class FakeNVML:
        NVML_TEMPERATURE_GPU = 0

        @staticmethod
        def nvmlInit() -> None:
            return None

        @staticmethod
        def nvmlDeviceGetHandleByIndex(index: int):
            return f"handle-{index}"

        @staticmethod
        def nvmlDeviceGetUtilizationRates(handle):
            return SimpleNamespace(gpu=util)

        @staticmethod
        def nvmlDeviceGetMemoryInfo(handle):
            return SimpleNamespace(used=used_bytes)

        @staticmethod
        def nvmlDeviceGetTemperature(handle, sensor):
            if temperature_error:
                raise RuntimeError("no temperature sensor")
            return temperature

    return FakeNVML


def _fake_gputil(devices):
    class FakeGPUtil:
        @staticmethod
        def getGPUs():
            return list(devices)

    return FakeGPUtil


# --- GPU sampling (AC-1) ---------------------------------------------------


def test_sample_gpu_reads_pynvml_values(monkeypatch) -> None:
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    monkeypatch.setattr(metrics_mod, "_pynvml", lambda: _fake_pynvml())
    monkeypatch.setattr(metrics_mod, "_gputil", lambda: None)

    metric = sample_gpu(0, GPUInfo(name="RTX 4090", memory_gb=24), now=now)

    assert metric.origin == "real"
    assert metric.utilization_percent == 72
    assert metric.memory_used_mb == 4096
    assert metric.memory_total_mb == 24 * 1024
    assert metric.temperature_c == 65


def test_sample_gpu_missing_temperature_falls_back_to_zero(monkeypatch) -> None:
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    monkeypatch.setattr(
        metrics_mod, "_pynvml", lambda: _fake_pynvml(temperature_error=True)
    )
    monkeypatch.setattr(metrics_mod, "_gputil", lambda: None)

    metric = sample_gpu(0, GPUInfo(name="RTX 4090", memory_gb=24), now=now)

    assert metric.temperature_c == 0
    assert metric.utilization_percent == 72
    assert metric.memory_used_mb == 4096


def test_sample_gpu_falls_back_to_gputil(monkeypatch) -> None:
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    monkeypatch.setattr(metrics_mod, "_pynvml", lambda: None)
    monkeypatch.setattr(
        metrics_mod,
        "_gputil",
        lambda: _fake_gputil(
            [SimpleNamespace(load=0.5, memoryUsed=2048, temperature=55)]
        ),
    )

    metric = sample_gpu(0, GPUInfo(name="RTX 4090", memory_gb=24), now=now)

    assert metric.utilization_percent == 50
    assert metric.memory_used_mb == 2048
    assert metric.temperature_c == 55
    assert metric.memory_total_mb == 24 * 1024


def test_sample_gpu_without_any_backend_reports_zeros(monkeypatch) -> None:
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    monkeypatch.setattr(metrics_mod, "_pynvml", lambda: None)
    monkeypatch.setattr(metrics_mod, "_gputil", lambda: None)

    metric = sample_gpu(1, GPUInfo(name="RTX 4090", memory_gb=8), now=now)

    assert metric.gpu_index == 1
    assert metric.utilization_percent == 0
    assert metric.memory_used_mb == 0
    assert metric.memory_total_mb == 8192
    assert metric.temperature_c == 0
    assert metric.origin == "real"


# --- CPU sampling (AC-2) ---------------------------------------------------


def test_sample_cpu_reads_psutil_values(monkeypatch) -> None:
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    monkeypatch.setattr(metrics_mod.psutil, "cpu_percent", lambda interval=None: 42.4)
    monkeypatch.setattr(
        metrics_mod.psutil,
        "virtual_memory",
        lambda: SimpleNamespace(percent=63.2, used=8 * 1024**3),
    )
    monkeypatch.setattr(
        metrics_mod.psutil,
        "sensors_temperatures",
        lambda: {"coretemp": [SimpleNamespace(current=47.0)]},
        raising=False,
    )

    metric = sample_cpu(now=now)

    assert metric.origin == "real"
    assert metric.cpu_percent == 42
    assert metric.memory_percent == 63
    assert metric.temperature_c == 47
    assert metric.memory_used_gb == 8.0


def test_sample_cpu_without_temperature_sensor_returns_zero(monkeypatch) -> None:
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    monkeypatch.setattr(metrics_mod.psutil, "cpu_percent", lambda interval=None: 10.0)
    monkeypatch.setattr(
        metrics_mod.psutil,
        "virtual_memory",
        lambda: SimpleNamespace(percent=20.0, used=2 * 1024**3),
    )
    monkeypatch.setattr(metrics_mod.psutil, "sensors_temperatures", None, raising=False)

    metric = sample_cpu(now=now)

    assert metric.temperature_c == 0
    assert metric.cpu_percent == 10


# --- clamping --------------------------------------------------------------


def test_clamp_gpu_bounds() -> None:
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    high = GPUMetric.model_construct(
        timestamp=now,
        gpu_index=0,
        memory_used_mb=99999,
        memory_total_mb=1000,
        utilization_percent=150,
        temperature_c=200,
        origin="real",
    )
    clamped = clamp_gpu(high)
    assert clamped.utilization_percent == 100
    assert clamped.temperature_c == 150
    assert clamped.memory_used_mb == 1000

    low = GPUMetric.model_construct(
        timestamp=now,
        gpu_index=0,
        memory_used_mb=-5,
        memory_total_mb=1000,
        utilization_percent=-10,
        temperature_c=-100,
        origin="real",
    )
    clamped = clamp_gpu(low)
    assert clamped.utilization_percent == 0
    assert clamped.temperature_c == -50
    assert clamped.memory_used_mb == 0


def test_clamp_cpu_bounds() -> None:
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    metric = CPUMetric.model_construct(
        timestamp=now,
        cpu_percent=180,
        memory_percent=-4,
        temperature_c=999,
        memory_used_gb=1.0,
        origin="real",
    )
    clamped = clamp_cpu(metric)
    assert clamped.cpu_percent == 100
    assert clamped.memory_percent == 0
    assert clamped.temperature_c == 150


# --- GPU index / CUDA_VISIBLE_DEVICES (AC-4) -------------------------------


def test_filter_gpu_indices() -> None:
    assert filter_gpu_indices([0, 1, 2], None) == [0, 1, 2]
    assert filter_gpu_indices([0, 1, 2], [1]) == [1]
    assert filter_gpu_indices([0, 1, 2], [5]) == []


def test_parse_cuda_visible_devices() -> None:
    assert parse_cuda_visible_devices(None) is None
    assert parse_cuda_visible_devices("") is None
    assert parse_cuda_visible_devices("0,2") == [0, 2]
    assert parse_cuda_visible_devices(" 1 ") == [1]


def test_parse_cuda_visible_devices_unparseable_warns(caplog) -> None:
    with caplog.at_level(logging.WARNING):
        assert parse_cuda_visible_devices("gpu0") is None
    assert any("unparseable" in record.message for record in caplog.records)

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert parse_cuda_visible_devices("-1") is None
    assert any("negative" in record.message for record in caplog.records)


def test_resolve_gpu_indices_honours_env_and_config() -> None:
    gpus = [GPUInfo(name="g", memory_gb=8) for _ in range(3)]
    assert resolve_gpu_indices(gpus, env={}) == [0, 1, 2]
    assert resolve_gpu_indices(gpus, env={"CUDA_VISIBLE_DEVICES": "1"}) == [1]
    assert resolve_gpu_indices(gpus, env={"CUDA_VISIBLE_DEVICES": "0,2"}) == [0, 2]
    assert resolve_gpu_indices(gpus, configured=[2], env={}) == [2]
    assert resolve_gpu_indices(
        gpus, configured=[0, 2], env={"CUDA_VISIBLE_DEVICES": "2"}
    ) == [2]
    # Unparseable value falls back to all GPUs.
    assert resolve_gpu_indices(gpus, env={"CUDA_VISIBLE_DEVICES": "nope"}) == [0, 1, 2]


# --- cadence constants (AC-3) ----------------------------------------------


def test_sampling_cadence_constants() -> None:
    assert SAMPLE_INTERVAL_BUSY == 10
    assert SAMPLE_INTERVAL_IDLE == 60
    assert SEGMENT_WINDOW_SECONDS == 300
    assert sample_interval_seconds(busy=True) == 10
    assert sample_interval_seconds(busy=False) == 60


# --- write_segment path resolution (AC-5) ----------------------------------


def _segment(
    *,
    node_id: str = "node-01",
    job_id: str | None = None,
    ended_at: datetime | None = None,
    cpu: list[CPUMetric] | None = None,
    gpu: list[GPUMetric] | None = None,
) -> MetricSegment:
    now = ended_at or datetime(2026, 1, 2, tzinfo=timezone.utc)
    return build_segment(
        node_id=node_id,
        job_id=job_id,
        gpu_metrics=gpu if gpu is not None else [],
        cpu_metrics=cpu if cpu is not None else [],
        started_at=now - timedelta(minutes=5),
        ended_at=now,
        segment_id=generate_segment_id(now),
    )


def test_write_segment_node_level_uses_nodes_dir(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path, "node-01")
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    segment = _segment(ended_at=now)

    path = write_segment(paths, segment)

    expected = paths.nodes_dir / "node-01" / "metrics" / f"{segment.segment_id}.yaml"
    assert path == expected
    assert path.exists()
    assert re.fullmatch(SEGMENT_ID_PATTERN, path.stem)
    assert path.stem == segment.segment_id
    loaded = read_yaml(str(path), MetricSegment)
    assert loaded.node_id == "node-01"
    assert loaded.job_id is None


def test_write_segment_job_level_uses_jobs_dir(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path, "node-01")
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    segment = _segment(job_id="job-1", ended_at=now)

    path = write_segment(paths, segment)

    expected = paths.jobs_dir / "job-1" / "metrics" / f"{segment.segment_id}.yaml"
    assert path == expected
    assert path.exists()
    loaded = read_yaml(str(path), MetricSegment)
    assert loaded.job_id == "job-1"


# --- retention (AC-7) ------------------------------------------------------


def test_prune_old_segments_deletes_only_old_files(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path, "node-01")
    now = datetime(2026, 1, 20, tzinfo=timezone.utc)
    old = write_segment(paths, _segment(ended_at=now - timedelta(days=10)))
    fresh = write_segment(paths, _segment(ended_at=now - timedelta(days=1)))
    boundary = write_segment(paths, _segment(ended_at=now - timedelta(days=7)))
    old_job = write_segment(
        paths, _segment(job_id="job-1", ended_at=now - timedelta(days=8))
    )

    deleted = prune_old_segments(paths, retention_days=7, now=now)

    assert deleted == 2
    assert not old.exists()
    assert not old_job.exists()
    assert fresh.exists()
    assert boundary.exists()


def test_prune_old_segments_falls_back_to_mtime(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path, "node-01")
    now = datetime(2026, 1, 20, tzinfo=timezone.utc)
    metrics_dir = paths.nodes_dir / "node-01" / "metrics"
    metrics_dir.mkdir(parents=True)
    corrupt = metrics_dir / "metrics-1700000000-abcdef.yaml"
    corrupt.write_text("not: [valid", encoding="utf-8")
    old_mtime = (now - timedelta(days=10)).timestamp()
    os.utime(corrupt, (old_mtime, old_mtime))

    deleted = prune_old_segments(paths, retention_days=7, now=now)

    assert deleted == 1
    assert not corrupt.exists()


# --- accumulator / flush (AC-6) --------------------------------------------


def test_accumulator_flushes_at_sample_cap(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path, "node-01")
    gpus = [GPUInfo(name="RTX 4090", memory_gb=24)]
    acc = MetricsAccumulator(paths=paths, node_id="node-01")
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)

    written = None
    for i in range(MAX_SAMPLES_PER_SEGMENT):
        written = acc.sample(now=now + timedelta(seconds=10 * i), gpus=gpus)

    assert written is not None
    assert written.parent == paths.nodes_dir / "node-01" / "metrics"
    segment = read_yaml(str(written), MetricSegment)
    assert len(segment.cpu_metrics) == MAX_SAMPLES_PER_SEGMENT
    assert len(segment.gpu_metrics) == MAX_SAMPLES_PER_SEGMENT
    assert acc.pending_samples == 0
    # Only one segment file was written for the whole window.
    assert len(list(written.parent.glob("*.yaml"))) == 1


def test_accumulator_flushes_when_window_elapses(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path, "node-01")
    gpus = [GPUInfo(name="RTX 4090", memory_gb=24)]
    acc = MetricsAccumulator(paths=paths, node_id="node-01", max_samples=1000)
    start = datetime(2026, 1, 2, tzinfo=timezone.utc)

    assert acc.sample(now=start, gpus=gpus) is None
    assert (
        acc.sample(now=start + timedelta(seconds=SEGMENT_WINDOW_SECONDS), gpus=gpus)
        is not None
    )
    assert acc.pending_samples == 0


def test_accumulator_flushes_on_job_target_change_and_shutdown(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path, "node-01")
    gpus = [GPUInfo(name="RTX 4090", memory_gb=24)]
    acc = MetricsAccumulator(paths=paths, node_id="node-01")
    start = datetime(2026, 1, 2, tzinfo=timezone.utc)

    assert acc.sample(now=start, gpus=gpus, job_id=None) is None
    node_segment_path = acc.sample(
        now=start + timedelta(seconds=10), gpus=gpus, job_id="job-1"
    )
    assert node_segment_path is not None
    assert node_segment_path.parent == paths.nodes_dir / "node-01" / "metrics"
    assert read_yaml(str(node_segment_path), MetricSegment).job_id is None

    shutdown_path = acc.flush(now=start + timedelta(seconds=20))
    assert shutdown_path is not None
    assert shutdown_path.parent == paths.jobs_dir / "job-1" / "metrics"
    job_segment = read_yaml(str(shutdown_path), MetricSegment)
    assert job_segment.job_id == "job-1"
    assert len(job_segment.cpu_metrics) == 1


def test_accumulator_without_gpus_writes_cpu_only_segment(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path, "node-01")
    acc = MetricsAccumulator(paths=paths, node_id="node-01")
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)

    acc.sample(now=now, gpus=[], job_id=None)
    path = acc.flush(now=now)

    assert path is not None
    segment = read_yaml(str(path), MetricSegment)
    assert segment.gpu_metrics == []
    assert len(segment.cpu_metrics) == 1


def test_accumulator_drops_disallowed_gpu_indices(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path, "node-01")
    gpus = [GPUInfo(name="A", memory_gb=8), GPUInfo(name="B", memory_gb=8)]
    acc = MetricsAccumulator(
        paths=paths, node_id="node-01", env={"CUDA_VISIBLE_DEVICES": "1"}
    )
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)

    acc.sample(now=now, gpus=gpus, job_id=None)
    path = acc.flush(now=now)

    assert path is not None
    segment = read_yaml(str(path), MetricSegment)
    assert [m.gpu_index for m in segment.gpu_metrics] == [1]


# --- loop wiring (AC-6, AC-19) ---------------------------------------------


async def test_agent_registers_metrics_task_and_flushes_on_shutdown(
    tmp_path: Path,
) -> None:
    root = tmp_path / "syncthing"
    settings, _ = build_settings(
        ["--node-id", "node-01"],
        environ={
            "SYNCTHING_ROOT": str(root),
            "AGENT_SHUTDOWN_GRACE_S": "0.2",
            "AGENT_FOLDER_WATCH_INTERVAL_S": "0.05",
            "AGENT_WATCHER_LIVENESS_INTERVAL_S": "0.05",
            "AGENT_FOLDER_RETRY_MAX_S": "0.3",
        },
    )
    agent = Agent(settings, watcher=RecordingWatcher(resolve_paths(root, "node-01")))
    running = asyncio.ensure_future(agent.run())
    try:
        await wait_until(
            lambda: (
                agent.supervisor is not None
                and METRICS_TASK in agent.supervisor.task_names
            ),
            "the agent never registered the metrics task",
        )
    finally:
        assert agent.supervisor is not None
        agent.supervisor.stop_event.set()
        code = await asyncio.wait_for(running, 5.0)

    assert code == 0
    metrics_dir = root / "nodes" / "node-01" / "metrics"
    files = list(metrics_dir.glob("*.yaml"))
    assert files, "shutdown must flush the partial metrics segment"
    segment = read_yaml(str(files[0]), MetricSegment)
    assert segment.node_id == "node-01"
    assert segment.job_id is None
    assert len(segment.cpu_metrics) >= 1


def test_write_yaml_round_trip_segment(tmp_path: Path) -> None:
    """Guard helper used by the tests above stays compatible with the schema."""
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    segment = _segment(ended_at=now)
    path = tmp_path / "segment.yaml"
    write_yaml(str(path), segment)
    assert read_yaml(str(path), MetricSegment).segment_id == segment.segment_id
