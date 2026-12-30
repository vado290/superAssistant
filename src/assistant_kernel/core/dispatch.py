"""Dispatcher: claims runs on demand and executes each one as its own asyncio task.

Executors only build input, call a model or tool, and return a result dict; they
never change task state. The dispatcher reports the outcome to the Kernel:
complete() on success, fail() on any exception (the Kernel decides retry or not).
"""
from __future__ import annotations

import asyncio
import logging
import socket
import os
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from assistant_kernel.core.kernel import CONTROL_RUNS, Kernel, LeaseLost
from assistant_kernel.core import jobs
from assistant_kernel.core.vault_sync import sync_vaults

log = logging.getLogger(__name__)
# Agent jobs share the per-dispatcher model valve; scripts and service restarts do not.
MODEL_RUNS = ("pm_turn", "supervisor", "triage", "role_turn")


@dataclass
class ExecutionContext:
    kernel: Kernel
    services: dict[str, Any] = field(default_factory=dict)   # harness, settings, ... shared by executors
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    writer_pid: int | None = None
    readonly_exit: dict | None = None


Executor = Callable[[dict[str, Any], ExecutionContext], Awaitable[dict[str, Any]]]


class Dispatcher:
    def __init__(self, kernel: Kernel, executors: dict[str, Executor], *,
                 services: dict[str, Any] | None = None, worker_id: str | None = None,
                 lease_seconds: int = 900, poll_seconds: float = 1.0,
                 recover_every_seconds: float = 30.0, model_cap: int | None = None,
                 weekly_evolution: bool = False, run_jobs: bool = False, pilot_worker: bool = False):
        self.kernel = kernel
        self.pilot_worker = pilot_worker
        if pilot_worker:
            from assistant_kernel.core.executors.job import execute_pilot_turn
            required = {'settings', 'pilot_public_root', 'pilot_harness', 'pilot_briefs'}
            if not required.issubset(services or {}):
                raise ValueError('Pilot worker requires isolated harness, public workspace, settings and approved briefs')
            executors = {kind: execute_pilot_turn for kind in ('pm_turn', 'job', 'role_turn')}
        self.executors = executors
        self.services = services or {}
        self.team_project = self.services.get('team_project')
        if self.team_project and pilot_worker:
            raise ValueError('Choose one team worker mode')
        self._prefer_team = True
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}:dispatcher"
        self.lease_seconds = lease_seconds
        self.poll_seconds = poll_seconds
        self.recover_every_seconds = recover_every_seconds
        self.model_cap = model_cap                  # per-dispatcher resource valve, off by default
        self.weekly_evolution = weekly_evolution    # only the production dispatcher schedules reviews
        self.run_jobs = run_jobs                    # ... and owns the project runtime (jobs, supervisord services)
        self.inflight: dict[str, tuple[dict[str, Any], asyncio.Task]] = {}

    def _model_capacity_available(self) -> bool:
        if self.model_cap is None:
            return True
        busy = sum(1 for run, _ in self.inflight.values()
                   if run["run_type"] in MODEL_RUNS
                   or (run["run_type"] == "job" and run["input"]["spec"]["type"] == "agent"))
        return busy < self.model_cap

    def _claimable_types(self) -> tuple[str, ...]:
        return tuple(t for t in CONTROL_RUNS if t in self.executors
                     and (self._model_capacity_available() or t not in MODEL_RUNS))

    async def claim_and_start(self) -> dict[str, Any] | None:
        """Claim one run and start executing it in the background; None when nothing is runnable."""
        types = self._claimable_types()
        if not types:
            return None
        capacity = self._model_capacity_available()
        if self.pilot_worker and not capacity:
            return None
        async def team_claim():
            return await self.kernel.claim(self.worker_id, lease_seconds=self.lease_seconds,
                run_types=('role_turn', 'pm_turn', 'job'), pilot_worker=True, team_project=self.team_project)

        enabled = self.team_project and capacity
        run = await team_claim() if enabled and self._prefer_team else None
        if run is None:
            run = await self.kernel.claim(self.worker_id, lease_seconds=self.lease_seconds, run_types=types,
                                          allow_agent_jobs=capacity, **({'pilot_worker': True} if self.pilot_worker else {}))
        if run is None and enabled and not self._prefer_team:
            run = await team_claim()
        if run and enabled:
            self._prefer_team = 'pilot_binding' not in run
        if run is None:
            return None
        task = asyncio.create_task(self._execute(run), name=f"run-{run['run_id']}")
        self.inflight[str(run["run_id"])] = (run, task)
        task.add_done_callback(lambda _: self.inflight.pop(str(run["run_id"]), None))
        return run

    async def _execute(self, run: dict[str, Any]) -> None:
        context = ExecutionContext(self.kernel, self.services)
        try:
            await self._run_and_report(run, context)
        finally:
            if context.writer_pid is not None:
                from assistant_kernel.core import writer_handoff
                await writer_handoff.settle(self.kernel, run, context.writer_pid)

    async def _run_and_report(self, run, context):
        if self.team_project and 'pilot_binding' in run:
            from assistant_kernel.core.executors.job import execute_pilot_turn
            executor = execute_pilot_turn
        else:
            executor = self.executors[run['run_type']]
        work = asyncio.create_task(executor(run, context))
        beat = asyncio.create_task(self._heartbeat(run, context, work))
        try:
            result = await work
        except asyncio.CancelledError:
            await self._report_failure(run, {"type": "cancelled", "message": "run was cancelled or lost its lease"},
                                       retryable=False)
            return
        except Exception as exc:  # executor failure: let the Kernel retry or hand it to the user
            log.exception("run %s failed", run["run_id"])
            # A publish may have partly applied files: never retry it blindly, go to reconciliation.
            await self._report_failure(run, {"type": type(exc).__name__, "message": str(exc)[:2000],
                                            **({"model_metadata": exc.model_metadata} if hasattr(exc, "model_metadata") else {})},
                                       retryable=run["run_type"] != "publish", readonly_exit=context.readonly_exit)
            return
        finally:
            beat.cancel()
        try:
            await self.kernel.complete(run, result)
        except LeaseLost:
            log.warning("run %s finished after losing its lease; result dropped", run["run_id"])
        except Exception:   # e.g. the database was unreachable: the lease expires and recovery takes over
            log.exception("reporting the result of run %s failed", run["run_id"])

    async def _report_failure(self, run, error, *, retryable: bool, readonly_exit=None) -> None:
        try:
            await self.kernel.fail(run, error, retryable=retryable, **({'readonly_exit': readonly_exit} if readonly_exit else {}))
        except LeaseLost:
            log.warning("run %s failed after losing its lease", run["run_id"])
        except Exception:   # e.g. the database is out of reach: the lease expires and recovery takes over
            log.exception("reporting the failure of run %s failed", run["run_id"])

    SELF_STOP_FRACTION = 0.8   # stop our own work when the lease could not be renewed for this share of it

    async def _heartbeat(self, run, context: ExecutionContext, work: asyncio.Task) -> None:
        """Renew the lease. Unable to renew it for SELF_STOP_FRACTION of the lease (e.g. the database is out of
        reach), stop the work ourselves, so it is not still running when lease recovery hands the run on."""
        loop = asyncio.get_running_loop()
        interval = max(0.1, self.lease_seconds / 3)   # always several beats before the self-stop deadline
        deadline = loop.time() + self.lease_seconds * self.SELF_STOP_FRACTION   # the claim set the lease just now
        while True:
            await asyncio.sleep(max(0.0, min(interval, deadline - loop.time())))
            alive = None
            if loop.time() < deadline:
                try:
                    alive = await asyncio.wait_for(self.kernel.heartbeat(run, self.lease_seconds),
                                                   timeout=max(0.1, deadline - loop.time()))
                except Exception:
                    log.exception("heartbeat for run %s failed; will retry", run["run_id"])
            if alive:
                deadline = loop.time() + self.lease_seconds * self.SELF_STOP_FRACTION
                continue
            if alive is None and loop.time() < deadline:
                continue
            # Cancelled, lease taken, or not renewable in time: stop the work.
            if alive is None:
                log.warning("run %s: lease not renewable for %.0f s; stopping its work", run["run_id"],
                            self.lease_seconds * self.SELF_STOP_FRACTION)
            context.cancel.set()
            work.cancel()
            return

    async def serve(self, stop: asyncio.Event) -> None:
        """Main loop: start every runnable run; recover expired leases periodically; drain on stop."""
        loop = asyncio.get_running_loop()
        next_recovery = 0.0
        while not stop.is_set():
            if loop.time() >= next_recovery:   # a failing step is logged and retried next period, never blocks claiming
                next_recovery = loop.time() + self.recover_every_seconds
                await self.maintain()
            try:
                started = await self.claim_and_start()
            except Exception:
                log.exception("dispatcher loop error")
                started = None
            if started is None:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=self.poll_seconds)
                except asyncio.TimeoutError:
                    pass
        await self.drain()

    async def maintain(self) -> None:
        """Periodic upkeep; each step on its own, so one broken step cannot stop the others or the claiming."""
        settings = self.services.get("settings")
        from assistant_kernel.core import project_memory
        steps = [("recover", self.kernel.recover_expired), ("cursor_check", self.kernel.check_missing_cursors),
                 ("idle_tasks", self.kernel.expire_idle_tasks), ("followups", lambda: project_memory.schedule(self.kernel))]
        if self.weekly_evolution:
            steps.append(("evolution", self.kernel.schedule_evolution))
        if settings is not None:
            steps.append(("vaults", lambda: sync_vaults(self.kernel, settings)))
        if self.run_jobs:
            steps += [("runtime", lambda: jobs.sync_runtime(self.kernel, settings)),
                      ("jobs", lambda: jobs.schedule_jobs(self.kernel)),
                      ("services", lambda: jobs.check_services(self.kernel))]
        for name, step in steps:
            try:
                await step()
            except Exception:
                log.exception("dispatcher maintenance step %s failed", name)

    async def drain(self, timeout: float | None = None) -> None:
        """Wait for in-flight runs; whatever is still running after `timeout` is left to lease recovery."""
        tasks = [task for _, task in self.inflight.values()]
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)
