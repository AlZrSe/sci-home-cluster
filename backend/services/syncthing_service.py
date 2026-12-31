"""
Syncthing service for scanning and monitoring the Syncthing shared folder.
Provides read-only access to job and node state files.
"""

import asyncio
import concurrent.futures
import logging
import time
import yaml
from pathlib import Path
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from typing import Dict, Optional, Set, Any
from datetime import datetime, timedelta, timezone
from watchdog.observers import Observer as ObserverType
from watchdog.events import FileSystemEventHandler

from shared.schemas.job_state import JobState
from shared.schemas.node_spec import NodeSpec
from shared.schemas.job_status import JobStatus
from shared.schemas.job_command import JobCommand
from shared.schemas.job_command_ack import JobCommandAck
from shared.schemas.log_segment import LogSegment
from shared.schemas.metric_segment import MetricSegment
from shared.metrics.node_key import node_metrics_job_id
from backend.store import get_store
from backend.store.database import LogEntryModel, GPUMetricModel, CPUMetricModel
from backend.core.database import get_session
from shared.file_ops import read_yaml
from backend.core.config import settings

logger = logging.getLogger(__name__)

#: Metric rows older than this are deleted by the backend retention task
#: (spec #102 §5.8 / issue #188 AC-12).
METRICS_RETENTION_DAYS = 7

#: How often the retention task runs after the startup purge (daily).
METRICS_RETENTION_INTERVAL_SECONDS = 24 * 60 * 60


def _naive_timestamp(value: datetime) -> datetime:
    """Match the naive UTC convention used by the metric tables."""
    if value.tzinfo is not None:
        return value.replace(tzinfo=None)
    return value


def clamp_gpu_metric(metric: Any) -> Any:
    """Clamp a GPU sample into the ranges the schema and dashboard expect."""
    metric.utilization_percent = max(0, min(100, int(metric.utilization_percent)))
    metric.temperature_c = max(-50, min(150, int(metric.temperature_c)))
    metric.memory_total_mb = max(0, int(metric.memory_total_mb))
    metric.memory_used_mb = max(
        0, min(metric.memory_total_mb, int(metric.memory_used_mb))
    )
    return metric


def clamp_cpu_metric(metric: Any) -> Any:
    """Clamp a CPU sample into the ranges the schema and dashboard expect."""
    metric.cpu_percent = max(0, min(100, int(metric.cpu_percent)))
    metric.memory_percent = max(0, min(100, int(metric.memory_percent)))
    metric.temperature_c = max(
        -50, min(150, int(getattr(metric, "temperature_c", 0) or 0))
    )
    return metric


class SyncthingEventHandler(FileSystemEventHandler):
    """Handle file system events for Syncthing folder."""

    def __init__(self, service: Any) -> None:
        self.service: Any = service
        self._pending_events: Dict[str, float] = {}  # file_path -> timestamp
        self._debounce_ms = 500
        self._loop: asyncio.AbstractEventLoop | None = None
        # Futures for debounced work scheduled onto the event loop. They are
        # tracked so they can be cancelled on shutdown; without this they are
        # destroyed while still pending.
        self._pending_futures: Set["concurrent.futures.Future[None]"] = set()

    def set_loop(self, loop: asyncio.AbstractEventLoop):
        """Set the event loop for async operations."""
        self._loop = loop

    def on_created(self, event):
        if not event.is_directory and self._is_relevant_file(event.src_path):
            self._schedule_process(event.src_path)

    def on_modified(self, event):
        if not event.is_directory and self._is_relevant_file(event.src_path):
            self._schedule_process(event.src_path)

    def on_deleted(self, event):
        if not event.is_directory and self._is_relevant_file(event.src_path):
            self._schedule_delete(event.src_path)

    def on_moved(self, event):
        """
        A file renamed INTO the folder is a delivery, and this is it.

        The sibling of ``agent/watcher.py``'s ``on_moved``, added for the same
        reason and kept in step with it on purpose: neither handler implemented
        it, and without it every atomically published file is invisible.
        ``write_yaml`` (``shared/file_ops/yaml_utils.py``) publishes by
        writing a temp file and ``os.replace``-ing it into place, and Syncthing
        does the same when it delivers a file from another node. Linux inotify
        reports a rename-in as IN_MOVED_TO, watchdog surfaces that as
        FileMovedEvent, and ``FileSystemEventHandler.dispatch`` routes it to
        this method - which, absent, silently dropped it.

        The destination is the path that matters: on a FileMovedEvent
        ``src_path`` is the *old* name (the temp file the filter rejects) and
        ``dest_path`` is the state file.
        """
        destination = getattr(event, "dest_path", None)
        if destination is None or event.is_directory:
            return
        if self._is_relevant_file(destination):
            self._schedule_process(destination)

    def _is_relevant_file(self, path: str) -> bool:
        """Check if the file is a relevant YAML state file."""
        path_obj = Path(path)
        # Only process .yaml files (case-insensitive)
        if path_obj.suffix.lower() != ".yaml":
            return False
        # Ignore temporary files
        if path_obj.name.startswith(".") or path_obj.name.endswith(".tmp"):
            return False
        return True

    def _schedule_process(self, file_path: str):
        """Schedule a file for processing with debouncing."""
        self._pending_events[file_path] = time.time()
        # Schedule debounced processing
        if self._loop and not self._loop.is_closed():
            self._track(
                asyncio.run_coroutine_threadsafe(
                    self._debounced_process(file_path), self._loop
                )
            )

    def _schedule_delete(self, file_path: str):
        """Schedule a file deletion for processing."""
        if self._loop and not self._loop.is_closed():
            self._track(
                asyncio.run_coroutine_threadsafe(
                    self._process_delete(file_path), self._loop
                )
            )

    def _track(self, future: "concurrent.futures.Future[None]") -> None:
        """Remember a scheduled future so it can be cancelled on shutdown."""
        self._pending_futures.add(future)
        future.add_done_callback(self._pending_futures.discard)

    def cancel_pending(self) -> None:
        """Cancel every debounced/deletion task still in flight."""
        for future in list(self._pending_futures):
            future.cancel()
        self._pending_futures.clear()
        self._pending_events.clear()

    async def _debounced_process(self, file_path: str):
        """Process file after debounce period."""
        await asyncio.sleep(self._debounce_ms / 1000.0)
        # Check if another event came in during debounce
        if (
            self._pending_events.get(file_path, 0)
            > time.time() - self._debounce_ms / 1000.0
        ):
            return  # Another event will handle it
        self._pending_events.pop(file_path, None)
        await self._process_file(file_path)

    async def _process_file(self, file_path: str):
        """Process a created/modified YAML file."""
        try:
            path_obj = Path(file_path)
            relative_path = path_obj.relative_to(self.service.root_path)

            # Determine if it's a job or node file
            if relative_path.parts[0] == "jobs" and len(relative_path.parts) >= 3:
                job_id = relative_path.parts[1]
                if relative_path.parts[2] == "state.yaml":
                    await self.service._process_job_file(job_id, file_path)
                elif (
                    relative_path.parts[2] == "logs"
                    and len(relative_path.parts) == 4
                    and relative_path.parts[3].endswith(".yaml")
                ):
                    await self.service._process_log_segment_file(job_id, file_path)
                elif (
                    relative_path.parts[2] == "metrics"
                    and len(relative_path.parts) == 4
                    and relative_path.parts[3].endswith(".yaml")
                ):
                    await self.service._process_metrics_file(None, job_id, file_path)
                elif (
                    relative_path.parts[2] in ("commands", "acks")
                    and len(relative_path.parts) == 4
                    and relative_path.parts[3].endswith(".yaml")
                ):
                    command_id = relative_path.parts[3][:-5]
                    await self.service._process_command_file(
                        job_id, command_id, file_path
                    )
                else:
                    logger.debug(
                        "ignoring %s: not a recognised file under a job directory",
                        file_path,
                    )
            elif relative_path.parts[0] == "nodes" and len(relative_path.parts) == 2:
                node_id = relative_path.parts[1].replace(".yaml", "")
                await self.service._process_node_file(node_id, file_path)
            elif (
                relative_path.parts[0] == "nodes"
                and len(relative_path.parts) == 4
                and relative_path.parts[2] == "metrics"
                and relative_path.parts[3].endswith(".yaml")
            ):
                node_id = relative_path.parts[1]
                await self.service._process_metrics_file(node_id, None, file_path)
            elif relative_path.parts[0] == "nodes":
                logger.debug("ignoring %s: not a top-level node file", file_path)
            else:
                logger.debug("ignoring %s: not under jobs/ or nodes/", file_path)

        except Exception as e:
            logger.error(f"Error processing file {file_path}: {e}")

    async def _process_delete(self, file_path: str):
        """Process a deleted YAML file."""
        try:
            path_obj = Path(file_path)
            relative_path = path_obj.relative_to(self.service.root_path)

            if relative_path.parts[0] == "jobs" and len(relative_path.parts) >= 3:
                job_id = relative_path.parts[1]
                if relative_path.parts[2] == "state.yaml":
                    await self.service._handle_job_deleted(job_id)
                elif relative_path.parts[2] in ("commands", "acks", "logs", "metrics"):
                    logger.debug("file removed: %s", file_path)
                else:
                    logger.debug("ignoring deletion of %s", file_path)
            elif relative_path.parts[0] == "nodes" and len(relative_path.parts) == 2:
                node_id = relative_path.parts[1].replace(".yaml", "")
                await self.service._handle_node_deleted(node_id)

        except Exception as e:
            logger.error(f"Error processing delete for {file_path}: {e}")


class SyncthingService:
    """Service for scanning and monitoring Syncthing shared folder."""

    def __init__(self, root_path: Path):
        self.root_path = Path(root_path)
        self.observer: Optional[Any] = None  # ObserverType has no stubs
        self.event_handler: Optional[SyncthingEventHandler] = None
        self._running = False
        self._scan_task: Optional[asyncio.Task] = None
        self._heartbeat_check_task: Optional[asyncio.Task] = None
        self._rescan_task: Optional[asyncio.Task] = None
        self._retention_task: Optional[asyncio.Task] = None
        self._rescan_interval_seconds: int = 60  # Configurable via settings
        self._processed_files: Set[str] = set()
        self._command_log: Dict[str, Dict[str, Dict[str, Any]]] = {}

    async def start(self):
        """Start the Syncthing watcher."""
        if self._running:
            return

        logger.info(f"Starting Syncthing service with root: {self.root_path}")

        # Ensure directories exist
        jobs_dir = self.root_path / "jobs"
        nodes_dir = self.root_path / "nodes"
        jobs_dir.mkdir(parents=True, exist_ok=True)
        nodes_dir.mkdir(parents=True, exist_ok=True)

        # Initial scan
        await self._initial_scan()

        # Start file system watcher
        self.event_handler = SyncthingEventHandler(self)
        # Set the event loop for cross-thread async operations
        self.event_handler.set_loop(asyncio.get_running_loop())
        self.observer = ObserverType()
        self.observer.schedule(self.event_handler, str(jobs_dir), recursive=True)
        self.observer.schedule(self.event_handler, str(nodes_dir), recursive=True)
        self.observer.start()

        # Start periodic heartbeat check
        self._running = True
        self._heartbeat_check_task = asyncio.create_task(self._heartbeat_monitor())

        # Start periodic rescan task (issue #178)
        self._rescan_interval_seconds = settings.SYNCTHING_RESCAN_INTERVAL_SECONDS
        self._rescan_task = asyncio.create_task(self._periodic_rescan())

        # Metric retention: purge once on start-up, then daily (issue #188 AC-12).
        try:
            await self._purge_old_metrics()
        except Exception as e:
            logger.error(f"Error during startup metrics retention: {e}")
        self._retention_task = asyncio.create_task(self._metrics_retention_loop())

        try:
            from backend.core.metrics import set_syncthing_available

            set_syncthing_available(self.root_path.exists())
        except Exception:
            pass

        logger.info("Syncthing service started")

    async def stop(self):
        """Stop the Syncthing watcher."""
        if not self._running:
            return

        logger.info("Stopping Syncthing service")

        # Cancel debounced file processing still in flight. These futures are
        # not owned by the observer thread, so they must be cancelled
        # explicitly or they are destroyed while pending at shutdown.
        if self.event_handler:
            self.event_handler.cancel_pending()

        # Stop observer
        if self.observer:
            self.observer.stop()
            self.observer.join(timeout=5.0)
            self.observer = None

        # Cancel tasks BEFORE setting _running = False so they get cancelled
        # rather than exiting naturally
        if self._heartbeat_check_task:
            self._heartbeat_check_task.cancel()
            try:
                await self._heartbeat_check_task
            except asyncio.CancelledError:
                pass

        # Cancel periodic rescan task (issue #178)
        if self._rescan_task:
            self._rescan_task.cancel()
            try:
                await self._rescan_task
            except asyncio.CancelledError:
                pass

        # Cancel metrics retention task (issue #188)
        if self._retention_task:
            self._retention_task.cancel()
            try:
                await self._retention_task
            except asyncio.CancelledError:
                pass

        self._running = False

        logger.info("Syncthing service stopped")

    async def _initial_scan(self):  # noqa: C901
        """Perform initial scan of existing files."""
        logger.info("Performing initial scan of Syncthing folder")

        jobs_dir = self.root_path / "jobs"
        nodes_dir = self.root_path / "nodes"

        # Scan jobs
        if jobs_dir.exists():
            for job_dir in jobs_dir.iterdir():
                if job_dir.is_dir():
                    state_file = job_dir / "state.yaml"
                    if state_file.exists():
                        await self._process_job_file(job_dir.name, str(state_file))
                    # sweep commands/ and acks/
                    for kind in ("commands", "acks"):
                        kind_dir = job_dir / kind
                        if kind_dir.exists() and kind_dir.is_dir():
                            for yaml_file in kind_dir.glob("*.yaml"):
                                if yaml_file.is_file():
                                    command_id = yaml_file.stem
                                    await self._process_command_file(
                                        job_dir.name, command_id, str(yaml_file)
                                    )
                    # sweep logs/
                    logs_dir = job_dir / "logs"
                    if logs_dir.exists() and logs_dir.is_dir():
                        for yaml_file in logs_dir.glob("*.yaml"):
                            if yaml_file.is_file():
                                await self._process_log_segment_file(
                                    job_dir.name, str(yaml_file)
                                )
                    # sweep metrics/
                    metrics_dir = job_dir / "metrics"
                    if metrics_dir.exists() and metrics_dir.is_dir():
                        for yaml_file in metrics_dir.glob("*.yaml"):
                            if yaml_file.is_file():
                                await self._process_metrics_file(
                                    None, job_dir.name, str(yaml_file)
                                )

        # Scan nodes. Node registration files are processed before the
        # per-node metrics directories so a pre-existing segment is not
        # rejected as "unknown node" merely because the directory entry was
        # enumerated first (issue #188).
        if nodes_dir.exists():
            for entry in nodes_dir.iterdir():
                if entry.is_file() and entry.suffix.lower() == ".yaml":
                    node_id = entry.stem
                    await self._process_node_file(node_id, str(entry))
            for entry in nodes_dir.iterdir():
                if entry.is_dir():
                    node_id = entry.name
                    metrics_dir = entry / "metrics"
                    if metrics_dir.exists() and metrics_dir.is_dir():
                        for yaml_file in metrics_dir.glob("*.yaml"):
                            if yaml_file.is_file():
                                await self._process_metrics_file(
                                    node_id, None, str(yaml_file)
                                )

        logger.info(
            f"Initial scan complete. Processed {len(self._processed_files)} files"
        )

    async def _process_job_file(self, job_id: str, file_path: str):
        """Process a job state YAML file."""
        try:
            # Validate job ID format
            if not job_id.startswith("job-") or not job_id[4:].isdigit():
                logger.warning(f"Invalid job ID format: {job_id}")
                return

            # Read and parse YAML. read_yaml raises on any parse or
            # validation failure, so there is no None case to check.
            job_state = read_yaml(str(Path(file_path)), JobState)

            # Update store
            store = get_store()
            existing_job = await store.get_job(job_id)
            if existing_job:
                # MONOTONICITY: If existing job is in a terminal state, reject any
                # write that would change status. Agreement is the normal path of
                # every cancel (issue #106 Q9) and is logged at DEBUG; disagreement
                # is the case that matters and stays at WARNING.
                if existing_job.status in (
                    JobStatus.COMPLETED,
                    JobStatus.FAILED,
                    JobStatus.CANCELLED,
                ):
                    if existing_job.status == job_state.status:
                        logger.debug(
                            "Job %s is already %s; agent write agrees " "(%s)",
                            job_id,
                            existing_job.status.value,
                            job_state.status.value,
                        )
                    else:
                        logger.warning(
                            "Job %s is already %s; "
                            "ignoring agent write attempting to set %s",
                            job_id,
                            existing_job.status.value,
                            job_state.status.value,
                        )
                    return

                # Allow PENDING -> RUNNING, RUNNING -> terminal
                # But not RUNNING -> PENDING (that's retry_job's job)
                if (
                    existing_job.status == JobStatus.RUNNING
                    and job_state.status == JobStatus.PENDING
                ):
                    logger.warning(
                        "Job %s is RUNNING; ignoring agent write "
                        "attempting to set PENDING",
                        job_id,
                    )
                    return

                # Update only fields from YAML
                await store.update_job(
                    job_state.job_id,
                    status=job_state.status,
                    node_id=job_state.node_id,
                    started_at=job_state.started_at,
                    completed_at=job_state.completed_at,
                    exit_code=job_state.exit_code,
                    error=job_state.error,
                    retry_count=job_state.retry_count,
                )
            else:
                # Create new job with the job_id from YAML
                await store.create_job_with_id(job_state)

            self._processed_files.add(file_path)
            logger.debug(f"Processed job file: {job_id}")

        except Exception as e:
            logger.error(f"Error processing job file {file_path}: {e}")

    async def _process_command_file(self, job_id: str, command_id: str, file_path: str):
        """Process a command or ack YAML file under a job directory."""
        try:
            path_obj = Path(file_path)
            kind = path_obj.parent.name  # "commands" or "acks"
            if kind == "commands":
                command = read_yaml(str(path_obj), JobCommand)
                if command.command_id != command_id:
                    logger.warning(
                        "command_id mismatch for %s: file says %s",
                        file_path,
                        command.command_id,
                    )
                    return
                if command.command.value != "cancel":
                    logger.warning(
                        "unsupported command %r in %s", command.command, file_path
                    )
                    return
                # record in the in-memory command log
                log = self._command_log.setdefault(job_id, {})
                log[command_id] = {
                    "command": command,
                    "ack": log.get(command_id, {}).get("ack"),
                }
            elif kind == "acks":
                ack = read_yaml(str(path_obj), JobCommandAck)
                if ack.command_id != command_id:
                    logger.warning(
                        "command_id mismatch for %s: file says %s",
                        file_path,
                        ack.command_id,
                    )
                    return
                log = self._command_log.setdefault(job_id, {})
                entry = log.setdefault(command_id, {"command": None, "ack": None})
                entry["ack"] = ack
            else:
                logger.debug("ignoring %s: not a command or ack", file_path)
                return

            self._processed_files.add(file_path)
            logger.debug("Processed command file: %s", file_path)
        except yaml.YAMLError as e:
            logger.error(f"Error processing command file {file_path}: {e}")
        except Exception as e:
            logger.warning(f"Error processing command file {file_path}: {e}")

    async def _process_node_file(self, node_id: str, file_path: str):
        """Process a node state YAML file.

        This method is idempotent: processing the same file multiple times
        produces the same store state. A race condition between get_node and
        create_node is handled by catching ValueError and retrying as update.
        """
        try:
            # Read and parse YAML. read_yaml raises on failure.
            node_spec = read_yaml(str(Path(file_path)), NodeSpec)

            # Update store
            store = get_store()
            existing_node = await store.get_node(node_id)
            if existing_node:
                await store.update_node(
                    node_id,
                    hostname=node_spec.hostname,
                    gpus=node_spec.gpus,
                    cpus=node_spec.cpus,
                    memory_gb=node_spec.memory_gb,
                    os=node_spec.os,
                    status=node_spec.status,
                    last_heartbeat=node_spec.last_heartbeat,
                    current_job_id=node_spec.current_job_id,
                )
            else:
                try:
                    await store.create_node(node_spec)
                except (ValueError, IntegrityError) as e:
                    if "already exists" in str(e) or isinstance(e, IntegrityError):
                        # Race condition: node was created between get_node
                        # and create_node. Retry as update with the same fields.
                        await store.update_node(
                            node_id,
                            hostname=node_spec.hostname,
                            gpus=node_spec.gpus,
                            cpus=node_spec.cpus,
                            memory_gb=node_spec.memory_gb,
                            os=node_spec.os,
                            status=node_spec.status,
                            last_heartbeat=node_spec.last_heartbeat,
                            current_job_id=node_spec.current_job_id,
                        )
                    else:
                        raise

            self._processed_files.add(file_path)
            logger.debug(f"Processed node file: {node_id}")

        except Exception as e:
            logger.error(f"Error processing node file {file_path}: {e}")

    async def _process_log_segment_file(self, job_id: str, file_path: str):
        """Ingest a log segment file into log_entries (origin=real)."""
        try:
            segment = read_yaml(str(Path(file_path)), LogSegment)
            if segment.job_id != job_id:
                logger.warning(
                    "log segment job_id mismatch: %s != %s", segment.job_id, job_id
                )
                return
            if segment.sequence < 1:
                logger.warning("log segment sequence < 1: %s", file_path)
                return
            store = get_store()
            job = await store.get_job(job_id)
            if job is None:
                logger.error("logs for unknown job %s", job_id)
                return
            # idempotency: skip if already processed
            if file_path in self._processed_files:
                return
            async with get_session() as session:
                for entry in segment.lines:
                    # skip duplicates
                    existing = await session.execute(
                        select(LogEntryModel).where(
                            LogEntryModel.job_id == job_id,
                            LogEntryModel.timestamp == entry.timestamp,
                            LogEntryModel.line == entry.line,
                        )
                    )
                    if existing.scalars().first() is not None:
                        continue
                    session.add(
                        LogEntryModel(
                            job_id=job_id,
                            timestamp=(
                                entry.timestamp.replace(tzinfo=None)
                                if hasattr(entry.timestamp, "tzinfo")
                                and entry.timestamp.tzinfo
                                else entry.timestamp
                            ),
                            line=entry.line,
                            origin="real",
                        )
                    )
                await session.commit()
            self._processed_files.add(file_path)
            try:
                store.mark_job_has_real_logs(job_id)
            except Exception:
                pass
            logger.debug("Processed log segment: %s", file_path)
        except Exception as e:
            logger.error("Error processing log segment %s: %s", file_path, e)

    async def _process_metrics_file(self, node_id, job_id, file_path):  # noqa: C901
        """Ingest a metric segment file (idempotent, clamped)."""
        try:
            # Idempotency guard: a re-delivered/re-scanned already-processed
            # path is a no-op. Durable idempotency (across restarts/scan
            # resets) is checked against the stored rows below.
            if file_path in self._processed_files:
                return
            segment = read_yaml(str(Path(file_path)), MetricSegment)
            # validate segment_id == filename stem
            if segment.segment_id != Path(file_path).stem:
                logger.warning(
                    "metric segment_id mismatch: %s != %s",
                    segment.segment_id,
                    Path(file_path).stem,
                )
                return
            if node_id is not None and segment.node_id != node_id:
                logger.warning(
                    "metric segment node_id mismatch: %s != %s",
                    segment.node_id,
                    node_id,
                )
                return
            if job_id is not None and segment.job_id != job_id:
                logger.warning(
                    "metric segment job_id mismatch: %s != %s",
                    segment.job_id,
                    job_id,
                )
                return
            store = get_store()
            # node existence check
            if node_id is not None:
                node = await store.get_node(node_id)
                if node is None:
                    logger.error("metrics for unknown node %s", node_id)
                    return
            if job_id is not None:
                job = await store.get_job(job_id)
                if job is None:
                    logger.error("metrics for unknown job %s", job_id)
                    return
            target_node_id = node_id if node_id is not None else segment.node_id
            # node may still need existence check for node-level via segment.node_id
            node = await store.get_node(target_node_id)
            if node is None:
                logger.error("metrics for unknown node %s", target_node_id)
                return
            # determine db key
            if job_id is not None:
                db_key = job_id
            else:
                db_key = node_metrics_job_id(target_node_id)

            # memory coherence check (warning only)
            try:
                node_spec = await store.get_node(target_node_id)
                if node_spec is not None:
                    # try gpus
                    gpus = getattr(node_spec, "gpus", None)
                    if gpus:
                        # compare per sample below
                        pass
            except Exception:
                pass
            async with get_session() as session:
                if await self._metrics_segment_already_ingested(
                    session, db_key, segment
                ):
                    self._processed_files.add(file_path)
                    logger.debug(
                        "metric segment %s already ingested; skipping", file_path
                    )
                    return
                for m in segment.gpu_metrics:
                    cm = clamp_gpu_metric(m)
                    # memory coherence warning
                    try:
                        if node_spec is not None and getattr(node_spec, "gpus", None):
                            # best-effort: use gpu_index
                            gpus = node_spec.gpus
                            if isinstance(gpus, list) and cm.gpu_index < len(gpus):
                                gpu = gpus[cm.gpu_index]
                                reg_gb = (
                                    gpu.memory_gb if hasattr(gpu, "memory_gb") else None
                                )
                                expected = int(reg_gb * 1024)
                                if (
                                    reg_gb is not None
                                    and cm.memory_total_mb != expected
                                ):
                                    logger.warning(
                                        "memory total mismatch: %s vs %s",
                                        cm.memory_total_mb,
                                        int(reg_gb * 1024),
                                    )
                    except Exception:
                        pass
                    session.add(
                        GPUMetricModel(
                            job_id=db_key,
                            timestamp=(
                                cm.timestamp.replace(tzinfo=None)
                                if hasattr(cm.timestamp, "tzinfo")
                                and cm.timestamp.tzinfo
                                else cm.timestamp
                            ),
                            gpu_index=cm.gpu_index,
                            memory_used_mb=cm.memory_used_mb,
                            memory_total_mb=cm.memory_total_mb,
                            utilization_percent=cm.utilization_percent,
                            temperature_c=cm.temperature_c,
                            origin="real",
                        )
                    )
                for m in segment.cpu_metrics:
                    cm = clamp_cpu_metric(m)
                    session.add(
                        CPUMetricModel(
                            job_id=db_key,
                            timestamp=(
                                cm.timestamp.replace(tzinfo=None)
                                if hasattr(cm.timestamp, "tzinfo")
                                and cm.timestamp.tzinfo
                                else cm.timestamp
                            ),
                            cpu_percent=int(cm.cpu_percent),
                            memory_percent=int(cm.memory_percent),
                            temperature_c=int(getattr(cm, "temperature_c", 0) or 0),
                            memory_used_gb=float(
                                getattr(cm, "memory_used_gb", 0.0) or 0.0
                            ),
                            origin="real",
                        )
                    )
                await session.commit()
            if file_path not in self._processed_files:
                self._processed_files.add(file_path)
            logger.debug("Processed metric segment: %s", file_path)
        except Exception as e:
            logger.error("Error processing metric segment %s: %s", file_path, e)
            # leave unprocessed for retry
            self._processed_files.discard(file_path)

    async def _metrics_segment_already_ingested(
        self, session, db_key: str, segment: MetricSegment
    ) -> bool:
        """Durable idempotency check: have this segment's rows been written?

        ``_processed_files`` is in-memory and reset by periodic scans, so a
        restart or re-scan could otherwise duplicate rows. The segment is
        identified by its first sample timestamp (plus GPU index) for the
        target series.
        """
        if segment.gpu_metrics:
            first_gpu = segment.gpu_metrics[0]
            result = await session.execute(
                select(GPUMetricModel.id)
                .where(
                    GPUMetricModel.job_id == db_key,
                    GPUMetricModel.timestamp == _naive_timestamp(first_gpu.timestamp),
                    GPUMetricModel.gpu_index == first_gpu.gpu_index,
                    GPUMetricModel.origin == "real",
                )
                .limit(1)
            )
            if result.first() is not None:
                return True
        if segment.cpu_metrics:
            first_cpu = segment.cpu_metrics[0]
            result = await session.execute(
                select(CPUMetricModel.id)
                .where(
                    CPUMetricModel.job_id == db_key,
                    CPUMetricModel.timestamp == _naive_timestamp(first_cpu.timestamp),
                    CPUMetricModel.origin == "real",
                )
                .limit(1)
            )
            if result.first() is not None:
                return True
        return False

    async def _purge_old_metrics(self, *, now: Optional[datetime] = None) -> int:
        """Delete metric rows older than the retention window."""
        if now is None:
            now = datetime.now(timezone.utc)
        cutoff = now - timedelta(days=METRICS_RETENTION_DAYS)
        cutoff_naive = _naive_timestamp(cutoff)
        store = get_store()
        deleted = await store.delete_metrics_before(cutoff_naive)
        if deleted:
            logger.info(
                "Deleted %d metric row(s) older than %s",
                deleted,
                cutoff_naive.isoformat(),
            )
        return deleted

    async def _metrics_retention_loop(self):
        """Run the metric retention purge daily (startup purge is separate)."""
        try:
            while self._running:
                await asyncio.sleep(METRICS_RETENTION_INTERVAL_SECONDS)
                if not self._running:
                    break
                try:
                    await self._purge_old_metrics()
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.error(f"Error in metrics retention: {e}")
        except asyncio.CancelledError:
            raise

    async def _handle_job_deleted(self, job_id: str):
        """Handle job file deletion."""
        store = get_store()
        await store.delete_job(job_id)
        logger.info(f"Deleted job from store: {job_id}")

    async def _handle_node_deleted(self, node_id: str):
        """Handle node file deletion."""
        store = get_store()
        await store.delete_node(node_id)
        logger.info(f"Deleted node from store: {node_id}")

    def list_commands(self, job_id: str):
        """Return the in-memory command log for a job as a list of pairs."""
        log = self._command_log.get(job_id, {})
        items = []
        for command_id in sorted(log.keys()):
            entry = log[command_id]
            items.append({"command": entry.get("command"), "ack": entry.get("ack")})
        return items

    async def _heartbeat_monitor(self):
        """Monitor node heartbeats and mark offline nodes.

        Uses HEARTBEAT_CHECK_INTERVAL_SECONDS for the check cadence and
        HEARTBEAT_TIMEOUT_SECONDS for the offline threshold. The validator in
        Settings ensures check_interval < timeout so a healthy node is observed
        at least twice within the timeout window.
        """
        while self._running:
            try:
                await asyncio.sleep(settings.HEARTBEAT_CHECK_INTERVAL_SECONDS)
                await self._heartbeat_monitor_iteration()

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in heartbeat monitor: {e}")

    async def _periodic_rescan(self):
        """Periodically rescan nodes/ and jobs/ directories for missed changes.

        This task runs at the interval configured by
        SYNCTHING_RESCAN_INTERVAL_SECONDS (default 60 seconds) and calls
        manual_scan() to detect any files that were missed by the file system
        watcher (e.g., due to watcher restart, Syncthing delay, or file system
        event loss).
        """
        try:
            while self._running:
                await asyncio.sleep(self._rescan_interval_seconds)
                if not self._running:
                    break
                logger.debug("Starting periodic rescan of Syncthing folder")
                await self.manual_scan()
        except asyncio.CancelledError:
            # Re-raise so the task is marked as cancelled, not completed
            raise
        except Exception as e:
            logger.error(f"Error in periodic rescan: {e}")

    async def _heartbeat_monitor_iteration(self, now: datetime | None = None):
        """Run one iteration of the heartbeat monitor.

        This method is factored out for testability. It uses the current time
        by default but accepts a fixed `now` for deterministic testing.

        Args:
            now: The reference time to compare heartbeats against. Defaults to
                ``datetime.now(timezone.utc)``.
        """
        store = get_store()
        nodes = await store.list_nodes()
        if now is None:
            now = datetime.now(timezone.utc)
        timeout = settings.HEARTBEAT_TIMEOUT_SECONDS

        for node in nodes:
            # Calculate time since last heartbeat
            if node.last_heartbeat:
                # Both now and node.last_heartbeat are aware UTC
                # (column is timezone=True). No coercion needed —
                # comparing aware-to-aware UTC.
                last_hb = node.last_heartbeat
                delta = (now - last_hb).total_seconds()
                if delta > timeout and node.status == "ONLINE":
                    await store.update_node(node.node_id, status="OFFLINE")
                    logger.info(
                        f"Node {node.node_id} marked OFFLINE "
                        f"(last heartbeat {delta:.0f}s ago, timeout={timeout}s)"
                    )
                elif delta <= timeout and node.status == "OFFLINE":
                    await store.update_node(node.node_id, status="ONLINE")
                    logger.info(
                        f"Node {node.node_id} marked ONLINE "
                        f"(last heartbeat {delta:.0f}s ago, timeout={timeout}s)"
                    )

        # Recovery sweep (issue #103): fail jobs orphaned by offline nodes.
        # Runs every iteration; idempotent — only RUNNING jobs are touched.
        await self._recover_orphaned_jobs(now)

    async def _recover_orphaned_jobs(self, now: datetime | None = None) -> None:  # noqa: C901
        """Fail jobs whose node went offline mid-run (issue #103).

        A node that is OFFLINE and still references a job in
        ``current_job_id`` almost certainly died while running it. The job
        is transitioned to FAILED with ``error="orphaned:node_offline"`` and
        the node's ``current_job_id`` is cleared so it can take new work.
        Only RUNNING jobs are touched, so the sweep is idempotent.
        """
        if now is None:
            now = datetime.now(timezone.utc)
        store = get_store()
        try:
            nodes = await store.list_nodes()
        except Exception as e:
            logger.error(f"Recovery sweep: could not list nodes: {e}")
            return
        for node in nodes:
            if node.status != "OFFLINE":
                continue
            job_id = getattr(node, "current_job_id", None)
            if not job_id:
                continue
            try:
                job = await store.get_job(job_id)
            except Exception as e:
                logger.error(f"Recovery sweep: could not read job {job_id}: {e}")
                continue
            if job is None:
                # Dangling reference — clear it.
                try:
                    await store.update_node(node.node_id, current_job_id=None)
                except Exception as e:
                    logger.error(
                        f"Recovery sweep: could not clear current_job_id for "
                        f"{node.node_id}: {e}"
                    )
                continue
            if isinstance(job, dict):
                job_status = job.get("status", "")
            else:
                job_status = getattr(job, "status", "")
            if str(job_status).upper() != "RUNNING":
                # Already terminal (or PENDING) — just clear the dangling ref.
                try:
                    await store.update_node(node.node_id, current_job_id=None)
                except Exception as e:
                    logger.error(
                        f"Recovery sweep: could not clear current_job_id for "
                        f"{node.node_id}: {e}"
                    )
                continue
            try:
                await store.update_job(
                    job_id,
                    status=JobStatus.FAILED,
                    error="orphaned:node_offline",
                    exit_code=None,
                    completed_at=now,
                )
                await store.update_node(node.node_id, current_job_id=None)
                logger.info(
                    f"Recovered orphaned job {job_id} on offline node "
                    f"{node.node_id}"
                )
            except Exception as e:
                logger.error(f"Recovery sweep: failed to recover job {job_id}: {e}")

    async def manual_scan(self) -> Dict[str, int]:
        """Manually trigger a full scan of the Syncthing folder."""
        logger.info("Manual scan triggered")

        current_files = self._scan_folder_structure()
        await self._process_deleted_files(current_files)
        new_count = await self._process_new_files(current_files)
        self._processed_files = current_files

        return {"scanned": new_count, "total_processed": len(self._processed_files)}

    def _scan_folder_structure(self) -> Set[str]:  # noqa: C901
        """Scan jobs and nodes directories for current YAML files."""
        current_job_files: Set[str] = set()
        current_node_files: Set[str] = set()

        jobs_dir = self.root_path / "jobs"
        nodes_dir = self.root_path / "nodes"

        if jobs_dir.exists():
            for job_dir in jobs_dir.iterdir():
                if job_dir.is_dir():
                    state_file = job_dir / "state.yaml"
                    if state_file.exists():
                        current_job_files.add(str(state_file))
                    for subdir in ("commands", "acks", "logs", "metrics"):
                        sub = job_dir / subdir
                        if sub.exists() and sub.is_dir():
                            for f in sub.glob("*.yaml"):
                                if f.is_file():
                                    current_job_files.add(str(f))

        if nodes_dir.exists():
            for entry in nodes_dir.iterdir():
                if entry.is_file() and entry.suffix.lower() == ".yaml":
                    current_node_files.add(str(entry))
                elif entry.is_dir():
                    metrics_dir = entry / "metrics"
                    if metrics_dir.exists() and metrics_dir.is_dir():
                        for f in metrics_dir.glob("*.yaml"):
                            if f.is_file():
                                current_node_files.add(str(f))

        return current_job_files | current_node_files

    async def _process_deleted_files(self, current_files: Set[str]) -> None:
        """Detect and handle deleted files."""
        deleted_files = self._processed_files - current_files
        for file_path in deleted_files:
            try:
                path_obj = Path(file_path)
                relative_path = path_obj.relative_to(self.root_path)

                if relative_path.parts[0] == "jobs" and len(relative_path.parts) >= 3:
                    job_id = relative_path.parts[1]
                    if relative_path.parts[2] == "state.yaml":
                        await self._handle_job_deleted(job_id)
                elif (
                    relative_path.parts[0] == "nodes" and len(relative_path.parts) >= 2
                ):
                    node_id = relative_path.parts[1].replace(".yaml", "")
                    await self._handle_node_deleted(node_id)
            except Exception as e:
                logger.error(f"Error handling deleted file {file_path}: {e}")

    async def _process_new_files(self, current_files: Set[str]) -> int:
        """Process new/updated files and return count of new files."""
        initial_count = len(self._processed_files)
        await self._initial_scan()
        return len(self._processed_files) - initial_count

    def get_status(self) -> Dict:
        """Get current service status."""
        return {
            "running": self._running,
            "root_path": str(self.root_path),
            "jobs_dir_exists": (self.root_path / "jobs").exists(),
            "nodes_dir_exists": (self.root_path / "nodes").exists(),
            "processed_files_count": len(self._processed_files),
        }
