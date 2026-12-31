"""Metrics sampling for the file-only agent (issue #102, #188)."""

from __future__ import annotations

import logging
import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, List, Mapping, Optional, Sequence

import psutil

from shared.file_ops.yaml_utils import read_yaml, write_yaml
from shared.schemas.gpu_metric import GPUInfo, GPUMetric
from shared.schemas.cpu_metric import CPUMetric
from shared.schemas.metric_segment import MetricSegment

logger = logging.getLogger(__name__)

SAMPLE_INTERVAL_BUSY = 10
SAMPLE_INTERVAL_IDLE = 60
SEGMENT_WINDOW_SECONDS = 300
RETENTION_DAYS = 7

#: One 5-minute busy window at the busy cadence (300 / 10).
MAX_SAMPLES_PER_SEGMENT = 30

#: How often the agent walks its own metrics directories looking for expired
#: segments. Retention runs on the first tick after start-up and then daily.
PRUNE_INTERVAL_SECONDS = 24 * 60 * 60

_BYTES_PER_GIB = 1024**3
_BYTES_PER_MIB = 1024 * 1024


@dataclass(frozen=True)
class _GPUSensorReading:
    """One raw GPU reading, before clamping into the shared schema."""

    utilization_percent: int
    memory_used_mb: int
    temperature_c: int


def _pynvml() -> Any:
    """Import ``pynvml`` lazily, or report its absence as ``None``.

    Imported inside the function for the same reason as ``GPUtil`` in
    ``agent/hardware.py``: the package is optional, and a node without it must
    still import and run the agent.
    """
    try:
        import pynvml
    except ImportError:
        logger.debug("pynvml is not installed; GPU metrics fall back to GPUtil")
        return None
    return pynvml


def _gputil() -> Any:
    """Import ``GPUtil`` lazily, or report its absence as ``None``."""
    try:
        import GPUtil
    except ImportError:
        logger.debug("GPUtil is not installed; GPU metrics are unavailable")
        return None
    return GPUtil


def _read_gpu_sensor(gpu_index: int) -> Optional[_GPUSensorReading]:
    """Read one GPU from pynvml, falling back to GPUtil, or ``None``.

    Missing temperature sensors are reported as ``0`` rather than failing:
    the shared schema requires the field, and ``0`` is the documented
    "unavailable" sentinel (spec #188 Q1).
    """
    nvml = _pynvml()
    if nvml is not None:
        try:
            nvml.nvmlInit()
            handle = nvml.nvmlDeviceGetHandleByIndex(gpu_index)
            util = nvml.nvmlDeviceGetUtilizationRates(handle).gpu
            memory = nvml.nvmlDeviceGetMemoryInfo(handle)
            try:
                temperature = nvml.nvmlDeviceGetTemperature(
                    handle, nvml.NVML_TEMPERATURE_GPU
                )
            except Exception:
                temperature = 0
            return _GPUSensorReading(
                utilization_percent=int(round(util)),
                memory_used_mb=int(memory.used // _BYTES_PER_MIB),
                temperature_c=int(round(temperature)),
            )
        except Exception:
            logger.warning(
                "pynvml could not read GPU %d; trying GPUtil", gpu_index, exc_info=True
            )

    gputil = _gputil()
    if gputil is not None:
        try:
            devices = gputil.getGPUs()
            if 0 <= gpu_index < len(devices):
                device = devices[gpu_index]
                return _GPUSensorReading(
                    utilization_percent=int(round(getattr(device, "load", 0.0) * 100)),
                    memory_used_mb=int(round(getattr(device, "memoryUsed", 0))),
                    temperature_c=int(round(getattr(device, "temperature", 0) or 0)),
                )
        except Exception:
            logger.warning(
                "GPUtil could not read GPU %d; reporting zeros",
                gpu_index,
                exc_info=True,
            )

    return None


def sample_gpu(
    gpu_index: int,
    gpu: GPUInfo,
    *,
    now: datetime,
    reading: Optional[_GPUSensorReading] = None,
) -> GPUMetric:
    """Sample one GPU, returning a clamped ``GPUMetric`` with ``origin="real"``.

    ``reading`` is an injection hook for tests; when omitted the real sensor
    backend is read. A missing sensor backend degrades to zeros (the GPU is
    enumerated, we just cannot read it).
    """
    if reading is None:
        reading = _read_gpu_sensor(gpu_index)
    if reading is None:
        reading = _GPUSensorReading(0, 0, 0)

    metric = GPUMetric(
        timestamp=now,
        gpu_index=gpu_index,
        memory_used_mb=reading.memory_used_mb,
        memory_total_mb=gpu.memory_gb * 1024,
        utilization_percent=reading.utilization_percent,
        temperature_c=reading.temperature_c,
        origin="real",
    )
    return clamp_gpu(metric)


def _cpu_temperature() -> int:
    """Read a CPU temperature when the platform exposes one, else ``0``."""
    sensors = getattr(psutil, "sensors_temperatures", None)
    if sensors is None:
        return 0
    try:
        readings = sensors()
    except Exception:
        logger.debug("psutil.sensors_temperatures() unavailable", exc_info=True)
        return 0
    if not readings:
        return 0
    for entries in readings.values():
        for entry in entries:
            current = getattr(entry, "current", None)
            if current is not None:
                return int(round(current))
    return 0


def sample_cpu(*, now: datetime) -> CPUMetric:
    """Sample CPU and system memory via psutil."""
    cpu_percent = int(round(psutil.cpu_percent(interval=None)))
    memory = psutil.virtual_memory()
    metric = CPUMetric(
        timestamp=now,
        cpu_percent=cpu_percent,
        memory_percent=int(round(memory.percent)),
        temperature_c=_cpu_temperature(),
        memory_used_gb=round(memory.used / _BYTES_PER_GIB, 2),
        origin="real",
    )
    return clamp_cpu(metric)


def clamp_gpu(metric: GPUMetric) -> GPUMetric:
    metric.utilization_percent = max(0, min(100, metric.utilization_percent))
    metric.temperature_c = max(-50, min(150, metric.temperature_c))
    metric.memory_used_mb = max(0, min(metric.memory_total_mb, metric.memory_used_mb))
    return metric


def clamp_cpu(metric: CPUMetric) -> CPUMetric:
    metric.cpu_percent = max(0, min(100, metric.cpu_percent))
    metric.memory_percent = max(0, min(100, metric.memory_percent))
    metric.temperature_c = max(-50, min(150, metric.temperature_c))
    return metric


def filter_gpu_indices(indices: List[int], allowed: Optional[List[int]]) -> List[int]:
    if allowed is None:
        return list(indices)
    allowed_set = set(allowed)
    return [i for i in indices if i in allowed_set]


def parse_cuda_visible_devices(value: Optional[str]) -> Optional[List[int]]:
    """Parse ``CUDA_VISIBLE_DEVICES`` into a list of indices.

    Returns ``None`` when the variable is unset/empty (meaning "all GPUs") or
    when it cannot be parsed (logged as a WARNING and treated as "all", per
    spec #188 AC-4).
    """
    if value is None or not value.strip():
        return None

    indices: List[int] = []
    for raw in value.split(","):
        token = raw.strip()
        try:
            index = int(token)
        except ValueError:
            logger.warning(
                "CUDA_VISIBLE_DEVICES %r is unparseable; sampling all GPUs", value
            )
            return None
        if index < 0:
            logger.warning(
                "CUDA_VISIBLE_DEVICES %r contains a negative index; sampling all GPUs",
                value,
            )
            return None
        if index not in indices:
            indices.append(index)
    return indices


def resolve_gpu_indices(
    gpu_infos: Sequence[GPUInfo],
    *,
    configured: Optional[Sequence[int]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> List[int]:
    """Return the indices the agent is allowed to sample.

    Starts from every enumerated GPU, narrows by ``CUDA_VISIBLE_DEVICES`` when
    set, then by any explicitly configured indices. Disallowed or out-of-range
    indices never reach the sampler.
    """
    available = list(range(len(gpu_infos)))
    environment = os.environ if env is None else env
    allowed = filter_gpu_indices(
        available, parse_cuda_visible_devices(environment.get("CUDA_VISIBLE_DEVICES"))
    )
    if configured is not None:
        allowed = filter_gpu_indices(allowed, list(configured))
    return allowed


def sample_interval_seconds(*, busy: bool) -> int:
    """Sampling cadence: 10 s while a job is in flight, 60 s when idle."""
    return SAMPLE_INTERVAL_BUSY if busy else SAMPLE_INTERVAL_IDLE


def generate_segment_id(now: datetime) -> str:
    """Build a segment id matching ``SEGMENT_ID_PATTERN``."""
    stamp = f"{int(now.timestamp()):010d}"
    return f"metrics-{stamp}-{secrets.token_hex(3)}"


def build_segment(
    *,
    node_id: str,
    job_id: Optional[str],
    gpu_metrics: List[GPUMetric],
    cpu_metrics: List[CPUMetric],
    started_at: datetime,
    ended_at: datetime,
    segment_id: str,
) -> MetricSegment:
    return MetricSegment(
        segment_id=segment_id,
        node_id=node_id,
        job_id=job_id,
        started_at=started_at,
        ended_at=ended_at,
        gpu_metrics=gpu_metrics,
        cpu_metrics=cpu_metrics,
        origin="real",
    )


def write_segment(paths: Any, segment: MetricSegment) -> Path:
    """Write ``segment`` to its job- or node-level metrics directory.

    Job segments go to ``jobs/<job_id>/metrics/``; node segments go to
    ``nodes/<node_id>/metrics/``, using the ``AgentPaths`` fields directly
    (there is no ``node_dir`` attribute).
    """
    if segment.job_id is not None:
        base = getattr(paths, "jobs_dir", None)
        if base is None:
            raise ValueError("paths must expose jobs_dir for job-level segments")
        metrics_dir = Path(base) / segment.job_id / "metrics"
    else:
        base = getattr(paths, "nodes_dir", None)
        if base is None:
            raise ValueError("paths must expose nodes_dir for node-level segments")
        metrics_dir = Path(base) / segment.node_id / "metrics"

    metrics_dir.mkdir(parents=True, exist_ok=True)
    path = metrics_dir / f"{segment.segment_id}.yaml"
    write_yaml(str(path), segment)
    return path


def _as_aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def prune_old_segments(  # noqa: C901
    paths: Any, *, retention_days: int, now: datetime
) -> int:
    """Delete segment files older than ``retention_days``; return the count.

    Age is taken from the segment's ``ended_at`` when the file parses, and
    falls back to the file's mtime (e.g. a corrupt file). Files exactly at the
    cutoff are kept: only strictly older files are deleted.
    """
    cutoff = _as_aware_utc(now) - timedelta(days=retention_days)
    deleted = 0

    roots: List[Path] = []
    jobs_dir = getattr(paths, "jobs_dir", None)
    nodes_dir = getattr(paths, "nodes_dir", None)
    if jobs_dir is not None:
        roots.append(Path(jobs_dir))
    if nodes_dir is not None:
        roots.append(Path(nodes_dir))

    for root in roots:
        if not root.is_dir():
            continue
        for metrics_dir in root.glob("*/metrics"):
            if not metrics_dir.is_dir():
                continue
            for segment_path in metrics_dir.glob("*.yaml"):
                if not segment_path.is_file():
                    continue
                ended_at: Optional[datetime] = None
                try:
                    segment = read_yaml(str(segment_path), MetricSegment)
                    ended_at = _as_aware_utc(segment.ended_at)
                except Exception:
                    try:
                        mtime = segment_path.stat().st_mtime
                        ended_at = datetime.fromtimestamp(mtime, tz=timezone.utc)
                    except OSError:
                        continue
                if ended_at < cutoff:
                    try:
                        segment_path.unlink()
                        deleted += 1
                    except OSError:
                        logger.warning(
                            "could not delete old metric segment %s",
                            segment_path,
                            exc_info=True,
                        )
    return deleted


class MetricsAccumulator:
    """Accumulates samples and flushes one segment per window / target.

    A target is either the running job (``job_id`` set → job-level segment)
    or the node itself (``job_id`` ``None`` → node-level segment). Switching
    target mid-window flushes the pending samples to the old target first so
    job metrics never leak into the node series or vice versa.
    """

    def __init__(
        self,
        *,
        paths: Any,
        node_id: str,
        gpu_indices: Optional[Sequence[int]] = None,
        env: Optional[Mapping[str, str]] = None,
        window_seconds: int = SEGMENT_WINDOW_SECONDS,
        max_samples: int = MAX_SAMPLES_PER_SEGMENT,
    ) -> None:
        self._paths = paths
        self._node_id = node_id
        self._configured_gpu_indices = (
            list(gpu_indices) if gpu_indices is not None else None
        )
        self._env = env
        self._window_seconds = window_seconds
        self._max_samples = max_samples
        self._gpu_metrics: List[GPUMetric] = []
        self._cpu_metrics: List[CPUMetric] = []
        self._started_at: Optional[datetime] = None
        self._ended_at: Optional[datetime] = None
        self._job_id: Optional[str] = None

    @property
    def pending_samples(self) -> int:
        return max(len(self._cpu_metrics), len(self._gpu_metrics))

    def sample(
        self,
        *,
        now: datetime,
        gpus: Sequence[GPUInfo],
        job_id: Optional[str] = None,
    ) -> Optional[Path]:
        """Take one sample; flush and return the written path if due."""
        written: Optional[Path] = None
        if self._started_at is not None and self._job_id != job_id:
            written = self.flush(now=now)

        self._job_id = job_id
        self._cpu_metrics.append(sample_cpu(now=now))
        allowed = resolve_gpu_indices(
            gpus, configured=self._configured_gpu_indices, env=self._env
        )
        allowed_set = set(allowed)
        for index in allowed:
            if index < 0 or index >= len(gpus):
                logger.warning("dropping GPU metric for out-of-range index %d", index)
                continue
            self._gpu_metrics.append(sample_gpu(index, gpus[index], now=now))
        # Any GPU sample that somehow slipped past the allowed set is dropped.
        self._gpu_metrics = [m for m in self._gpu_metrics if m.gpu_index in allowed_set]

        if self._started_at is None:
            self._started_at = now
        self._ended_at = now

        window_elapsed = (
            self._started_at is not None
            and (now - self._started_at).total_seconds() >= self._window_seconds
        )
        cap_reached = self.pending_samples >= self._max_samples
        if window_elapsed or cap_reached:
            written = self.flush(now=now)
        return written

    def flush(self, *, now: Optional[datetime] = None) -> Optional[Path]:
        """Write the accumulated samples as one segment and reset."""
        if not self._gpu_metrics and not self._cpu_metrics:
            self._reset()
            return None
        ended_at = now or self._ended_at or datetime.now(timezone.utc)
        started_at = self._started_at or ended_at
        segment = build_segment(
            node_id=self._node_id,
            job_id=self._job_id,
            gpu_metrics=list(self._gpu_metrics),
            cpu_metrics=list(self._cpu_metrics),
            started_at=started_at,
            ended_at=ended_at,
            segment_id=generate_segment_id(ended_at),
        )
        path = write_segment(self._paths, segment)
        self._reset()
        return path

    def _reset(self) -> None:
        self._gpu_metrics = []
        self._cpu_metrics = []
        self._started_at = None
        self._ended_at = None
        self._job_id = None
