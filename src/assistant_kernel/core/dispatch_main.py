"""Process entry point for the core dispatcher (assistant-kernel-core-dispatcher)."""
from __future__ import annotations

import asyncio
import logging
import os
import signal

from assistant_kernel.config import KernelSettings
from assistant_kernel.core.dispatch import Dispatcher
from assistant_kernel.core.executors import build_executors
from assistant_kernel.core.kernel import Kernel
from assistant_kernel.harness import CodexCliHarness
from assistant_kernel.storage import ProjectRuntimeManager


def env_flag(name: str, default: bool) -> bool:
    """Strict switch: 1/true/yes/on turn it on, 0/false/no/off turn it off; unset or anything else is the default."""
    value = os.environ.get(name, "").strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    if value:
        logging.warning("%s=%r is not a recognised switch value; using the default (%s)", name, value, default)
    return default


def build_dispatcher(settings, harness):
    from assistant_kernel.storage.project_runtime import ProjectRuntimeManager
    services = {'settings': settings, 'harness': harness}
    project = os.environ.get('CORE_TEAM_PROJECT', '').strip()
    if project:
        runtime = ProjectRuntimeManager(settings.data_root).describe(project)
        public = ProjectRuntimeManager.resolve_below(runtime.runtime_root, 'team-workspace')
        public.mkdir(mode=0o700, parents=True, exist_ok=True)
        services.update(team_project=project, pilot_public_root=public, pilot_harness=harness, pilot_briefs={})
    cap = os.environ.get("CORE_MODEL_CAP")
    # The weekly model review is optional (off by default); recovery, idle expiry, vault sync, jobs and services
    # are maintenance steps of their own and do not depend on it.
    return Dispatcher(Kernel(settings), build_executors(), services=services,
                            model_cap=int(cap) if cap else None,
                            weekly_evolution=env_flag("CORE_WEEKLY_EVOLUTION", False),
                            run_jobs=env_flag("CORE_RUN_JOBS", True))


async def _serve() -> None:
    settings = KernelSettings.from_environment()
    dispatcher = build_dispatcher(settings, CodexCliHarness(ProjectRuntimeManager(settings.data_root)))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    logging.info("core dispatcher serving (model cap: %s)", dispatcher.model_cap or "off")
    await dispatcher.serve(stop)
    logging.info("core dispatcher drained and stopped")


def run() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_serve())


if __name__ == "__main__":
    run()
