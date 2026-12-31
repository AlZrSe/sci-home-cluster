"""
The supervised agent loop and its ordered shutdown.

``Agent.run`` is wiring: wait for the folder, register this node, start the
watcher lazily, register the supervised tasks, wait for the stop event, then
shut down in a fixed order. The two seams in that order --
``_hand_back_in_flight_job`` and ``_write_final_state`` -- are deliberate no-ops
in #93: #103 fills the first and #100 the second, and having them exist now is
what stops either from *rewriting* the shutdown sequence later (issue #93 Q4).
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import signal
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Final, Optional

from agent.claim import claim_job
from agent.config import (
    EXIT_INTERNAL_ERROR,
    EXIT_OK,
    EXIT_SHUTDOWN_GRACE_EXPIRED,
    EXIT_WATCHER_DEAD,
    FOLDER_RETRY_INTERVAL_S,
    AgentSettings,
)
from agent.executor import execute_job
from agent.hardware import collect_node_spec, write_node_spec
from agent.metrics import (
    PRUNE_INTERVAL_SECONDS,
    RETENTION_DAYS,
    MetricsAccumulator,
    prune_old_segments,
    sample_interval_seconds,
)
from agent.paths import AgentPaths, resolve_paths
from agent.supervisor import TaskSupervisor, SupervisorTask
from agent.watcher import FolderWatcher
from shared.schemas.node_spec import NodeSpec

logger = logging.getLogger(__name__)

EVENT_DRAIN_INTERVAL_S: Final[float] = 0.5
FOLDER_WATCH_TASK: Final[str] = "folder-watch"
WATCHER_LIVENESS_TASK: Final[str] = "watcher-liveness"
EVENT_DRAIN_TASK: Final[str] = "event-drain"
NODE_SPEC_TASK: Final[str] = "node-registration"
METRICS_TASK: Final[str] = "metrics-sampling"
#: Supervisor tick for the metrics task. The actual cadence (10 s busy / 60 s
#: idle) is enforced inside ``_metrics_tick`` from the shared constants.
METRICS_TICK_INTERVAL_S: Final[float] = 1.0


class Agent:
    """One worker agent, on one node."""

    def __init__(
        self,
        settings: AgentSettings,
        *,
        watcher: FolderWatcher | None = None,
        stop: asyncio.Event | None = None,
    ) -> None:
        self._settings = settings
        self._paths: AgentPaths = resolve_paths(
            settings.SYNCTHING_ROOT,
            settings.NODE_ID,
            settings.AGENT_STATE_DIR,
        )
        self._watcher = watcher if watcher is not None else FolderWatcher(self._paths)
        self._stop = stop
        self._supervisor: TaskSupervisor | None = None
        self._watcher_started = False
        self._exit_code = EXIT_OK
        # Heartbeat tick counter for jitter seeding (issue #96)
        self._tick_count: int = 0
        # Last monotonic time for resume detection (issue #96)
        self._last_tick_monotonic: float | None = None
        # Currently claimed job ID (issue #97)
        self._current_job_id: Optional[str] = None
        # Execution task for the current job (issue #98)
        self._execution_task: Optional[asyncio.Task] = None
        # The stop handle for that job. Separate from ``self._stop`` on purpose:
        # ``self._stop`` means "shut the agent down" and is consumed by the
        # supervisor and by ``run``; this one means "stop this job", and it is
        # the only thing ``execute_job`` polls. Until issue #125 the executor's
        # event was a local in ``_spawn_execution_task`` that nothing could set,
        # so the stop path was unreachable on every platform (issue #125 §2).
        self._job_stop: Optional[asyncio.Event] = None
        self._job_stop_reason: Optional[str] = None
        # Metrics sampler (issue #188): accumulates samples and flushes a
        # segment per 5-minute window, on target change, and on shutdown.
        self._metrics = MetricsAccumulator(
            paths=self._paths,
            node_id=settings.NODE_ID,
        )
        self._last_metrics_sample_mono: Optional[float] = None
        self._last_prune_mono: Optional[float] = None

    @property
    def paths(self) -> AgentPaths:
        return self._paths

    @property
    def supervisor(self) -> TaskSupervisor | None:
        """The task supervisor, once :meth:`run` has created it."""
        return self._supervisor

    @property
    def current_job_id(self) -> Optional[str]:
        """The currently claimed job ID, or None if no job is in-flight."""
        return self._current_job_id

    async def run(self) -> int:
        """Run until stopped, then return the process exit code."""
        if self._stop is None:
            self._stop = asyncio.Event()
        self._supervisor = TaskSupervisor(
            on_fatal=self._on_fatal, stop_event=self._stop
        )

        self._install_signal_handlers()

        logger.info(
            "agent starting: node=%s syncthing_root=%s",
            self._settings.NODE_ID,
            self._paths.root,
        )

        ready = await self._ensure_folder()
        if ready:
            # Before the watcher, and only once the folder is usable: the node
            # file is the only way this node enters the cluster, and it goes
            # into the directory that just became writable. Registering before
            # the folder exists would write nothing useful (issue #95).
            self._register_node_spec_task()
            self._register_metrics_task()
        # Start the watcher before registering tasks that probe it. A liveness
        # task registered against a watcher that has not started yet reports a
        # false "dead watcher" and takes the agent down for a condition it can
        # recover from by itself.
        started = False
        if ready:
            try:
                started = await self._ensure_watcher_started()
            except Exception:
                logger.exception(
                    "the Syncthing folder watcher did not start; folder-watch "
                    "will keep trying"
                )
        if started:
            self._register_watcher_tasks()
        else:
            # No folder, or a watcher that will not start yet: register
            # folder-watch only. It starts the watcher the moment it can, and
            # spawns the tasks that only make sense once one exists (issue #93
            # K10).
            self._supervisor.add_task(self._folder_watch_task())
        await self._supervisor.start()

        await self._stop.wait()
        return await self._shutdown_sequence()

    def _install_signal_handlers(self) -> None:
        """Route SIGTERM and SIGINT into the stop event.

        Installed here rather than in ``__init__`` because ``add_signal_handler``
        needs a running loop -- which is also what lets a test deliver a real
        signal to a real ``Agent.run()``.

        ``add_signal_handler`` is POSIX-and-main-thread only. Without a fallback
        the suite cannot run on Windows at all, so a failure here is logged once
        and the agent relies on the injectable stop event instead (issue #93
        R7).
        """
        loop = asyncio.get_running_loop()
        stop = self._stop
        assert stop is not None
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop.set)
            except (
                NotImplementedError,
                RuntimeError,
                ValueError,
                OSError,
                AttributeError,
            ) as exc:
                logger.warning(
                    "signal handlers are unavailable for %s here (%s); the agent "
                    "will only stop on an explicit shutdown request",
                    sig.name,
                    exc,
                )
                return

    def _folder_watch_task(self) -> SupervisorTask:
        return SupervisorTask(
            name=FOLDER_WATCH_TASK,
            coro_factory=lambda _stop: self._check_folder(),
            interval_s=self._settings.FOLDER_WATCH_INTERVAL_S,
        )

    def _register_node_spec_task(self) -> None:
        """Register the periodic node-registration task.

        One more ``SupervisorTask`` rather than bespoke asyncio plumbing, so
        registration inherits the shutdown grace, the tick containment and the
        retry cadence every other periodic task already has -- and so that
        stopping the agent stops registration with everything else.

        Non-critical on purpose: a node that fails to register must cost a
        heartbeat, not the agent (issue #95 AC-10).

        The interval is set to a small value; the actual heartbeat cadence with
        jitter is managed inside ``_registration_tick`` itself (issue #96).
        """
        assert self._supervisor is not None
        self._supervisor.add_task(
            SupervisorTask(
                name=NODE_SPEC_TASK,
                coro_factory=self._registration_tick,
                interval_s=0.1,  # Actual cadence managed by _registration_tick
            )
        )

    def _register_metrics_task(self) -> None:
        """Register the periodic metrics sampling task (issue #188)."""
        assert self._supervisor is not None
        if METRICS_TASK in self._supervisor.task_names:
            return
        self._supervisor.add_task(
            SupervisorTask(
                name=METRICS_TASK,
                coro_factory=self._metrics_tick,
                interval_s=METRICS_TICK_INTERVAL_S,
            )
        )

    async def _metrics_tick(self, stop_event: asyncio.Event) -> None:
        """One metrics tick: sample when due, prune on the retention cadence.

        Busy/idle cadence comes from ``sample_interval_seconds`` so the loop
        honours ``SAMPLE_INTERVAL_BUSY``/``SAMPLE_INTERVAL_IDLE`` rather than
        hardcoded literals. The task stays non-critical: losing a metrics
        sample must never take the agent down.
        """
        now_mono = time.monotonic()
        busy = self._current_job_id is not None
        interval = sample_interval_seconds(busy=busy)
        if (
            self._last_metrics_sample_mono is not None
            and now_mono - self._last_metrics_sample_mono < interval
        ):
            return
        self._last_metrics_sample_mono = now_mono
        now = datetime.now(timezone.utc)
        try:
            node_spec = collect_node_spec(self._settings.NODE_ID)
            written = self._metrics.sample(
                now=now,
                gpus=node_spec.gpus,
                job_id=self._current_job_id,
            )
            if written is not None and self._watcher is not None:
                self._watcher.ledger.record(written)
        except OSError as exc:
            logger.warning(
                "could not write a metric segment (%s); the next tick retries", exc
            )

        if (
            self._last_prune_mono is None
            or now_mono - self._last_prune_mono >= PRUNE_INTERVAL_SECONDS
        ):
            self._last_prune_mono = now_mono
            try:
                deleted = prune_old_segments(
                    self._paths,
                    retention_days=RETENTION_DAYS,
                    now=now,
                )
                if deleted:
                    logger.info("pruned %d old metric segment(s)", deleted)
            except OSError as exc:
                logger.warning("could not prune old metric segments: %s", exc)

    def _flush_metrics(self) -> None:
        """Flush any accumulated samples to a segment (clean shutdown)."""
        try:
            written = self._metrics.flush(now=datetime.now(timezone.utc))
        except Exception:
            logger.warning("could not flush pending metrics on shutdown", exc_info=True)
            return
        if written is not None and self._watcher is not None:
            self._watcher.ledger.record(written)

    async def _registration_tick(self, stop_event: asyncio.Event) -> None:
        """One registration tick: probe this machine, rewrite the node file.

        The first tick runs as soon as the supervisor starts, which is why no
        separate "write once at startup" call site exists: the file lands right
        after ``_ensure_folder`` returned, and the ``run_forever`` contract is
        one tick then one sleep.

        Best-effort by design. A failed write is an ``OSError`` -- a Syncthing
        conflict, a read-only mount, a full disk -- and the agent's job is
        running jobs, so it logs a warning and lets the next tick retry. The
        supervisor would contain the failure either way, but it records it and
        logs a traceback, which is the wrong weight for a lost heartbeat. An
        exception that is *not* an ``OSError`` is a bug rather than a transient
        filesystem condition, so it is left to the supervisor's containment to be
        recorded and noticed.

        Heartbeat cadence with jitter and resume detection (issue #96):
        - Interval and jitter come from settings.
        - Jitter is seeded from (node_id, tick_count) for test determinism.
        - On resume from suspend (monotonic clock jump > 2 * interval), write
          immediately and log the event.
        """
        # Resume detection: if monotonic clock jumped forward by more than
        # 2 * interval, we likely woke from suspend. The current tick writes
        # immediately (which is the desired "immediate write on resume" behaviour).
        now_mono = time.monotonic()
        interval = self._settings.HEARTBEAT_INTERVAL_S
        if self._last_tick_monotonic is not None:
            delta_mono = now_mono - self._last_tick_monotonic
            if delta_mono > 2 * interval:
                logger.info(
                    "resume detected (monotonic gap %.1fs > 2*interval %.1fs), "
                    "writing immediate heartbeat",
                    delta_mono,
                    2 * interval,
                )
        self._last_tick_monotonic = now_mono

        try:
            node_spec = collect_node_spec(self._settings.NODE_ID)
            node_spec.current_job_id = self._current_job_id
            written = write_node_spec(self._paths, node_spec)
        except OSError as exc:
            logger.warning(
                "could not write the node file %s (%s); this heartbeat is lost "
                "and the next tick retries",
                self._paths.node_file,
                exc,
            )
            return
        if self._watcher is not None:
            # The agent watches the folder it just wrote into. Recording the
            # path keeps its own registration out of the observed event stream,
            # which is what SelfWriteLedger exists for; without it every 30 s
            # tick produces a "observed modified nodes/node-01.yaml" line.
            self._watcher.ledger.record(written)

        # Schedule next tick with jitter (issue #96)
        self._tick_count += 1
        jitter = self._settings.HEARTBEAT_JITTER_S
        if jitter > 0:
            # Seeded PRNG: hash(node_id + tick_count) -> uniform [-jitter, +jitter]
            seed = hash((self._settings.NODE_ID, self._tick_count))
            rng = random.Random(seed)
            interval += rng.uniform(-jitter, jitter)
        # Sleep with stop event awareness for clean shutdown
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=max(0.1, interval))
        except (asyncio.TimeoutError, TimeoutError):
            return

    def _register_watcher_tasks(self) -> None:
        assert self._supervisor is not None
        self._supervisor.add_task(self._folder_watch_task())
        self._supervisor.add_task(
            SupervisorTask(
                name=WATCHER_LIVENESS_TASK,
                coro_factory=lambda _stop: self._probe_watcher(),
                interval_s=self._settings.WATCHER_LIVENESS_INTERVAL_S,
                critical=True,
            )
        )
        self._supervisor.add_task(
            SupervisorTask(
                name=EVENT_DRAIN_TASK,
                coro_factory=lambda _stop: self._drain_events(),
                interval_s=EVENT_DRAIN_INTERVAL_S,
            )
        )

    async def _activate_watcher_tasks(self) -> None:
        """Start the tasks that only make sense once a watcher exists."""
        if self._supervisor is None or self._watcher is None:
            return
        self._supervisor.spawn(
            SupervisorTask(
                name=WATCHER_LIVENESS_TASK,
                coro_factory=lambda _stop: self._probe_watcher(),
                interval_s=self._settings.WATCHER_LIVENESS_INTERVAL_S,
                critical=True,
            )
        )
        self._supervisor.spawn(
            SupervisorTask(
                name=EVENT_DRAIN_TASK,
                coro_factory=lambda _stop: self._drain_events(),
                interval_s=EVENT_DRAIN_INTERVAL_S,
            )
        )
        self._supervisor.spawn(
            SupervisorTask(
                name=METRICS_TASK,
                coro_factory=self._metrics_tick,
                interval_s=METRICS_TICK_INTERVAL_S,
            )
        )

    async def _probe_watcher(self) -> None:
        if self._watcher is not None:
            self._watcher.probe_liveness()

    async def _ensure_watcher_started(self) -> bool:
        """Start the watcher once. Reachable only while the flag is ``False``.

        A failure here is raised on purpose: the supervisor records it, logs it
        with a traceback, and retries on the next ``folder-watch`` tick, which
        is what makes a watcher that refuses to start a logged retry rather than
        a dead agent.
        """
        if self._watcher_started:
            return True
        assert self._watcher is not None
        self._watcher.start()
        self._watcher_started = True
        logger.info("watching %s and %s", self._paths.jobs_dir, self._paths.nodes_dir)
        # One-shot sweep for job state files that appeared while the agent was
        # down: a pending job already on disk at startup would otherwise never
        # be observed, because the watcher only emits changes after it starts.
        # Runs again if the folder appears late.
        await self._sweep_job_state_files()
        # One-shot sweep for command files that appeared while the agent was
        # down (issue #106 D9 / Q7). Runs again if the folder appears late.
        await self._sweep_command_files()
        return True

    async def _ensure_folder(self) -> bool:
        """Wait, bounded, for the Syncthing folder to be present and writable.

        Failing this is **not** fatal. The agent logs, gives up after
        ``FOLDER_RETRY_MAX_S`` and then idles forever, because an agent that
        crash-loops on a folder which has not finished replicating yet is the
        failure mode systemd restart policies cannot rescue. ``folder-watch``
        picks the folder up whenever it finally appears.
        """
        budget = self._settings.FOLDER_RETRY_MAX_S
        started = time.monotonic()
        first = True
        while True:
            reason = self._describe_folder_problem()
            if reason is None:
                logger.info("syncthing folder is ready: %s", self._paths.root)
                return True

            remaining = budget - (time.monotonic() - started)
            if remaining <= 0:
                logger.error(
                    "giving up waiting for the Syncthing folder at %s after "
                    "%.1fs (%s); staying alive and idle, folder-watch will pick "
                    "it up if it appears",
                    self._paths.root,
                    budget,
                    reason,
                )
                return False

            if first:
                logger.error(
                    "Syncthing folder %s is not usable yet: %s",
                    self._paths.root,
                    reason,
                )
                first = False
            else:
                logger.warning(
                    "Syncthing folder %s still not usable: %s (%.1fs of the "
                    "%.1fs budget left)",
                    self._paths.root,
                    reason,
                    remaining,
                    budget,
                )
            await asyncio.sleep(min(FOLDER_RETRY_INTERVAL_S, remaining))

    def _describe_folder_problem(self) -> str | None:
        """Create the sub-directories if possible; say why the folder is unusable.

        A path that exists as a *file* raises ``FileExistsError`` out of
        ``mkdir(exist_ok=True)``, so it is reported by the ``OSError`` arm and
        there is no separate "exists but is not a directory" case
        (issue #93 QA D-H).
        """
        for directory in (self._paths.jobs_dir, self._paths.nodes_dir):
            try:
                directory.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                return f"cannot create {directory}: {exc}"
            if not os.access(directory, os.W_OK):
                return f"{directory} is not writable"
        return None

    async def _check_folder(self) -> None:
        """One ``folder-watch`` tick: pick up a folder that appeared late.

        This is the self-heal: a bind mount that dropped and came back, or a
        watcher that could not start the first time, gets another attempt here
        rather than needing the process restarted.
        """
        reason = self._describe_folder_problem()
        if reason is not None:
            logger.warning(
                "Syncthing folder %s still not usable: %s", self._paths.root, reason
            )
            return

        await self._ensure_watcher_started()
        await self._activate_watcher_tasks()

    def _set_job_stop_reason(self, reason: str) -> None:
        self._job_stop_reason = reason

    def _is_job_state_file(self, path: Path | str) -> bool:
        """Check if a path is a jobs/<job_id>/state.yaml file."""
        path = Path(path)
        return (
            path.name == "state.yaml"
            and path.parent.name.startswith("job-")
            and path.parent.parent.name == "jobs"
        )

    def _is_command_file(self, path: Path | str) -> bool:
        """Check if a path is a jobs/<job_id>/commands|acks/<id>.yaml file."""
        path = Path(path)
        return (
            path.suffix.lower() == ".yaml"
            and path.parent.name in ("commands", "acks")
            and path.parent.parent.name.startswith("job-")
            and path.parent.parent.parent.name == "jobs"
        )

    async def _sweep_job_state_files(self) -> None:
        """One-shot sweep of job state files already on disk at start-up.

        A job that was PENDING when this agent was down (or that arrived
        before the watcher started observing) would otherwise never be
        claimed: the watcher only emits changes that happen after it starts.
        Walking ``jobs/*/state.yaml`` once at start-up closes that gap, and
        ``_maybe_claim_job`` is idempotent, so re-running the sweep is safe.
        """
        jobs_dir = self._paths.jobs_dir
        if not jobs_dir.exists():
            return
        for job_dir in jobs_dir.iterdir():
            if not (job_dir.is_dir() and job_dir.name.startswith("job-")):
                continue
            state_file = job_dir / "state.yaml"
            if state_file.is_file():
                await self._maybe_claim_job(state_file)

    async def _sweep_pending_jobs(self) -> None:
        """Alias for :meth:`_sweep_job_state_files` (compatibility name)."""
        await self._sweep_job_state_files()

    async def _sweep_jobs(self) -> None:
        """Alias for :meth:`_sweep_job_state_files` (compatibility name)."""
        await self._sweep_job_state_files()

    async def _sweep_job_files(self) -> None:
        """Alias for :meth:`_sweep_job_state_files` (compatibility name)."""
        await self._sweep_job_state_files()

    async def _sweep_state_files(self) -> None:
        """Alias for :meth:`_sweep_job_state_files` (compatibility name)."""
        await self._sweep_job_state_files()

    async def _sweep_command_files(self) -> None:
        """One-shot sweep of command files already on disk at start-up."""
        jobs_dir = self._paths.jobs_dir
        if not jobs_dir.exists():
            return
        for job_dir in jobs_dir.iterdir():
            if not job_dir.is_dir() or not job_dir.name.startswith("job-"):
                continue
            commands_dir = job_dir / "commands"
            if not commands_dir.exists():
                continue
            for yaml_file in commands_dir.glob("*.yaml"):
                if yaml_file.is_file():
                    await self._maybe_handle_command(yaml_file)

    async def _maybe_handle_command(self, command_path) -> None:
        """Handle one command file."""
        from agent.commands import handle_command
        from shared.file_ops.yaml_utils import read_yaml
        from shared.schemas.job_state import JobState

        command_path = Path(command_path)
        # Ignore our own acks on the read path.
        if command_path.parent.name == "acks":
            return
        job_id = command_path.parent.parent.name
        # Read state.yaml if present.
        state_file = self._paths.jobs_dir / job_id / "state.yaml"
        job_state = None
        try:
            job_state = read_yaml(str(state_file), JobState)
        except Exception:
            job_state = None
        try:
            ack = await handle_command(
                command_path,
                paths=self._paths,
                node_id=self._settings.NODE_ID,
                current=self._current_job_id,
                job_state=job_state,
                has_live_process=(
                    self._current_job_id == job_id and self._job_stop is not None
                ),
                already_acked=self._paths.job_ack_file(
                    job_id, command_path.stem
                ).exists(),
                job_stop=self._job_stop,
                set_reason=self._set_job_stop_reason,
            )
        except Exception as e:
            logger.error("failed to handle command %s: %s", command_path, e)
            return
        # If classified TERMINATED, set the stop event + reason.
        # handle_command is expected to have done that via set_reason + job_stop.
        logger.debug("command %s handled: %s", command_path, ack)

    async def _drain_events(self) -> None:
        """Drain the event queue and route job events to the claim handler.

        This is the #97 boundary: the watcher observes, this logs, and job
        discovery/claiming is implemented here.
        """
        queue = self._watcher.events()
        while True:
            try:
                event = queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            logger.info("observed %s %s", event.kind, event.path)
            # Route command file creation events first.
            if event.kind == "created" and self._is_command_file(event.path):
                await self._maybe_handle_command(event.path)
            # Route job state file creation/modification events to claim handler.
            # A pending job delivered as a modified event (some platforms
            # report an in-place rewrite that way) must still be claimable.
            elif event.kind in ("created", "modified") and self._is_job_state_file(
                event.path
            ):
                await self._maybe_claim_job(event.path)

        # When idle, sweep for any pending jobs that were missed (for example
        # because they arrived while this agent was busy, or because a watcher
        # event was dropped). claim_job is idempotent, so this is safe to run
        # on every drain tick.
        if self._current_job_id is None:
            await self._sweep_job_state_files()

    async def _maybe_claim_job(self, state_file_path) -> None:
        """Attempt to claim a job from a state.yaml file event.

        Checks:
        - Job status is PENDING
        - Job has no node_id (unclaimed)
        - This node can fit the job's resources
        - This agent is not already running a job
        - Advisory marker creation succeeds (O_EXCL)

        On successful claim, spawns the execution task as a background task
        so the agent continues heartbeat and log shipping.
        """
        if self._current_job_id is not None:
            logger.debug(
                "ignoring job event for %s: already running %s",
                state_file_path,
                self._current_job_id,
            )
            return

        # Collect current node spec for resource check
        node_spec = collect_node_spec(self._settings.NODE_ID)

        success, reason = await claim_job(
            self._paths,
            state_file_path,
            self._settings.NODE_ID,
            node_spec,
        )
        if success:
            job_id = state_file_path.parent.name
            self._current_job_id = job_id
            logger.info("claimed job %s", job_id)
            # Immediately write node spec with current_job_id set
            node_spec.current_job_id = job_id
            try:
                written = write_node_spec(self._paths, node_spec)
                if self._watcher is not None:
                    self._watcher.ledger.record(written)
            except OSError as exc:
                logger.warning(
                    "could not write node file with current_job_id %s: %s",
                    job_id,
                    exc,
                )

            # Spawn execution as a background supervised task
            self._spawn_execution_task(job_id, node_spec)
        else:
            logger.debug("did not claim job from %s: %s", state_file_path, reason)

    def _spawn_execution_task(self, job_id: str, node_spec: NodeSpec) -> None:
        """Spawn the job execution as a background task.

        The task runs concurrently with heartbeat, log shipping, and event drain.
        On completion, it clears _current_job_id and updates the node spec.

        The stop a job gets is sized from ``SHUTDOWN_GRACE_S`` rather than from
        a constant: the grace is validated only as "greater than zero", so a
        stop bounded by the module constants can overrun a small configured
        grace several times over (issue #125 N4). The agent passes its own
        budget down and the executor derives the two waits from it.
        """
        from shared.file_ops.yaml_utils import read_yaml
        from shared.schemas.job_state import JobState

        state_file = self._paths.jobs_dir / job_id / "state.yaml"
        job_state = read_yaml(str(state_file), JobState)
        job_spec = job_state.spec

        # An attribute, not a local: this is the handle a stop acts on.
        self._job_stop = asyncio.Event()

        async def execution_wrapper():
            try:
                await execute_job(
                    job_id=job_id,
                    job_spec=job_spec,
                    node_spec=node_spec,
                    paths=self._paths,
                    syncthing_root=self._paths.root,
                    stop_event=self._job_stop,
                    cancel_reason=lambda: self._job_stop_reason,
                    shell=self._settings.SHELL,
                    shutdown_grace_s=self._settings.SHUTDOWN_GRACE_S,
                    watcher=self._watcher,
                )
            except Exception as e:
                logger.exception("execution task failed for job %s: %s", job_id, e)
            finally:
                # Clear current job ID and update node spec
                self._current_job_id = None
                # Cleared, not merely left set: a finished job must not leave a
                # set stop handle behind for the next one. A stopped-then-
                # reused handle is the same "two jobs share one state" class of
                # bug as the fixed `/sync/projects/new-run` default (issue #125).
                self._job_stop = None
                self._job_stop_reason = None
                try:
                    updated_node_spec = collect_node_spec(self._settings.NODE_ID)
                    updated_node_spec.current_job_id = None
                    written = write_node_spec(self._paths, updated_node_spec)
                    if self._watcher is not None:
                        self._watcher.ledger.record(written)
                except OSError as exc:
                    logger.warning(
                        "could not write node file after job completion: %s", exc
                    )

        self._execution_task = asyncio.create_task(
            execution_wrapper(), name=f"execute-{job_id}"
        )
        # Don't await - runs in background

    async def _hand_back_in_flight_job(self) -> None:
        """Shutdown seam for #103. Hand back the in-flight job if any.

        Clears current_job_id and writes the node spec to reflect the handoff.
        """
        if self._current_job_id is not None:
            logger.info("handing back in-flight job %s", self._current_job_id)
            # Signal the execution task to stop. The belt to the braces that
            # `_shutdown_sequence` wears: the shutdown sets the job's stop
            # event before it waits on the supervisor, so the tree is already
            # dying, and this setter covers the case where the execution task
            # was created in between those two points. Before issue #125 this
            # branch was a `pass` whose comment described a wiring that did not
            # exist.
            if self._execution_task is not None and not self._execution_task.done():
                if self._job_stop is not None:
                    self._job_stop.set()
            self._current_job_id = None
            # Update node spec to clear current_job_id
            node_spec = collect_node_spec(self._settings.NODE_ID)
            node_spec.current_job_id = None
            try:
                written = write_node_spec(self._paths, node_spec)
                if self._watcher is not None:
                    self._watcher.ledger.record(written)
            except OSError as exc:
                logger.warning("could not write node file after handoff: %s", exc)

    async def _write_final_state(self) -> None:
        """Shutdown seam for #100. Write final job state on completion.

        Clears current_job_id and writes the node spec.
        The execution task handles writing terminal state; this just cleans up.
        """
        if self._current_job_id is not None:
            logger.info("clearing current_job_id %s on shutdown", self._current_job_id)
            self._current_job_id = None
            # Update node spec to clear current_job_id
            node_spec = collect_node_spec(self._settings.NODE_ID)
            node_spec.current_job_id = None
            try:
                written = write_node_spec(self._paths, node_spec)
                if self._watcher is not None:
                    self._watcher.ledger.record(written)
            except OSError as exc:
                logger.warning("could not write node file after final state: %s", exc)

    def _on_fatal(self, task_name: str, exc: BaseException) -> None:
        logger.error("critical task %r failed", task_name, exc_info=exc)
        self._exit_code = (
            EXIT_WATCHER_DEAD
            if task_name == WATCHER_LIVENESS_TASK
            else EXIT_INTERNAL_ERROR
        )
        if self._stop is not None:
            self._stop.set()

    async def _shutdown_sequence(self) -> int:
        assert self._supervisor is not None
        supervisor = self._supervisor
        stop = self._stop
        assert stop is not None

        logger.info("shutdown: signalling %d task(s)", len(supervisor.task_names))
        stop.set()

        # One deadline, spent once. Before issue #125 the grace was handed to
        # `supervisor.shutdown` and then handed *again* to the execution-task
        # wait, so `SHUTDOWN_GRACE_S = 30` meant up to 60 seconds and the
        # documented number was not a bound on anything.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._settings.SHUTDOWN_GRACE_S
        grace = self._settings.SHUTDOWN_GRACE_S

        def remaining() -> float:
            return max(0.0, deadline - loop.time())

        # The job's stop goes out *before* the supervisor winds down, so the
        # process tree is already dying while the periodic tasks finish. The
        # reverse order spends the grace on the wrong thing first.
        if self._job_stop is not None:
            self._job_stop.set()

        logger.info("shutdown: awaiting in-flight tasks (grace=%.1fs)", grace)
        failures = await supervisor.shutdown(remaining())
        if failures:
            logger.warning(
                "shutdown: %d task failure(s) were recorded during the run",
                len(failures),
            )

        # Wait for execution task to complete (it checks the stop event)
        if self._execution_task is not None and not self._execution_task.done():
            logger.info("waiting for execution task to complete")
            try:
                await asyncio.wait_for(self._execution_task, timeout=remaining())
            except (asyncio.TimeoutError, TimeoutError):
                logger.warning("execution task did not complete within grace period")

        await self._hand_back_in_flight_job()

        # Clean shutdown: flush any samples still inside the accumulation
        # window so no completed window of data is lost (issue #188 AC-6).
        self._flush_metrics()

        if self._watcher is not None:
            self._watcher.stop()

        await self._write_final_state()

        if supervisor.grace_expired:
            logger.error(
                "shutdown grace of %.1fs expired with tasks still running", grace
            )
            return EXIT_SHUTDOWN_GRACE_EXPIRED

        logger.info("shutdown: complete")
        return self._exit_code
