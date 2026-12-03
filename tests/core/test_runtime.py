"""ROUND3 S3: the shared job and service runtime (manifest → core.jobs → job runs → alerts, /jobs, health)."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from assistant_kernel.core import jobs, runtime
from assistant_kernel.core.db import event
from assistant_kernel.core.dispatch import Dispatcher
from assistant_kernel.core.executors.delivery import check_runtime_manifest
from assistant_kernel.core.executors.digest import render_digest
from assistant_kernel.core.executors.job import JobFailed, execute_job

from .test_dispatch import settle
from .test_gateway import gateway  # noqa: F401  (a fixture)

MANIFEST = """schema_version: runtime-manifest.v1
jobs:
  - id: daily-report
    type: script
    entry: scripts/report.py
    schedule: {kind: cron, expression: "0 8 * * *"}
    retries: 0
services:
  - id: listener
    command: python3 scripts/listen.py
    restart_schedule: {kind: cron, expression: "0 4 1 * *"}
"""


class FakeControl:
    def __init__(self):
        self.applied, self.restarted, self.states = [], [], {}

    def apply(self, project_id, vault, services, removed, home=None):
        self.applied.append((project_id, [s["id"] for s in services], list(removed)))
        return []

    def restart(self, project_id, service_id):
        self.restarted.append(service_id)
        return f"{service_id}: started"

    def status(self):
        return dict(self.states)


@pytest.fixture
def control(monkeypatch):
    fake = FakeControl()
    monkeypatch.setattr(runtime, "CONTROL", fake)
    return fake


@pytest.mark.parametrize("known", [False, True])
async def test_service_last_at_is_change_time_not_a_health_heartbeat(
        kernel, kernel_settings, project_files, control, known):
    from assistant_kernel.core.executors.digest import evolution_material
    old = datetime(2020, 1, 1, tzinfo=timezone.utc) if known else None
    async with kernel.db.tx() as c:
        await c.execute("""INSERT INTO core.jobs(project_id,job_id,kind,spec,manifest_sha,last_status,last_at)
            VALUES ('p1','stable','service','{}','x',%s,%s)""", ("RUNNING" if known else None, old))
    control.states[runtime.program_name("p1", "stable")] = "RUNNING"
    assert await jobs.check_services(kernel) == 0
    assert await jobs.check_services(kernel) == 0
    context = await kernel.evolution_context("p1")
    assert context["runtime"][0]["last_at"] == old
    assert context["runtime"][0]["last_status"] == ("RUNNING" if known else None)
    text = await evolution_material(kernel, kernel_settings, "p1")
    assert "observed_at is when this database read happened, not a health check" in text
    assert "for kind=job last_at is the time of the last run result" in text
    assert "for kind=service the time of the last state change" in text
    assert "that alone does not mean a check is overdue or the service is broken" in text


@pytest.fixture
def vault(kernel_settings):
    root = kernel_settings.data_root / "vaults" / "p1"
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    (root / "scripts" / "report.py").write_text("print('report ok')\n", "utf-8")
    (root / "scripts" / "listen.py").write_text("", "utf-8")
    (root / "runtime").mkdir(exist_ok=True)
    return root


async def release(kernel, vault, text: str, project_id: str = "p1") -> None:
    """Publish a jobs.yaml as a release would: the file plus the release record Kernel registers from."""
    (vault / runtime.MANIFEST).write_text(text, "utf-8")
    async with kernel.db.tx() as c:
        await event(c, project_id, "runtime_manifest_published", manifest_sha=runtime.manifest_sha(text))


def exists_in(root):
    return lambda path: (root / path).exists()


def test_service_home_and_control_failure_semantics(tmp_path, monkeypatch):
    from types import SimpleNamespace
    service = {"id": "listener", "command": ["python3", "scripts/listen.py"], "timezone": "Asia/Shanghai"}
    conf = runtime.program_conf("p1", service, tmp_path / "vault", tmp_path / "repo")
    assert f"directory={tmp_path / 'repo'}" in conf and f"{tmp_path / 'vault'}/runs/services" in conf
    monkeypatch.setattr(runtime.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=3, stdout="proj-p1-listener FATAL", stderr=""))
    ctl = runtime.SupervisorControl(tmp_path)
    assert "FATAL" in ctl._ctl("status")
    with pytest.raises(RuntimeError):
        ctl._ctl("update", "proj-p1-listener")


def test_retirement_retry_accepts_only_the_exact_missing_group(tmp_path, monkeypatch):
    from types import SimpleNamespace
    ctl = runtime.SupervisorControl(tmp_path)
    monkeypatch.setattr(runtime.subprocess, "run", lambda args, **kw: SimpleNamespace(
        returncode=1 if args[-2] == "update" else 0,
        stdout="ERROR: no such group: proj-p1-listener" if args[-2] == "update" else "", stderr=""))
    assert ctl.apply("p1", tmp_path, [], ["listener"])
    with pytest.raises(RuntimeError):
        ctl._ctl("update", "proj-p1-listener")
    with pytest.raises(RuntimeError):
        ctl._ctl("update", "proj-p1-other", missing_ok=True)


async def test_legacy_retired_service_gets_one_confirmed_cleanup(kernel, kernel_settings, vault, control):
    await release(kernel, vault, MANIFEST)
    await jobs.sync_runtime(kernel, kernel_settings)
    async with kernel.db.tx() as c:
        await c.execute("UPDATE core.jobs SET status='retired' WHERE project_id='p1'")  # old release retained the old hash
    (vault / "jobs.yaml").unlink()
    assert await jobs.sync_runtime(kernel, kernel_settings) == 0  # missing file alone is not deletion approval
    assert len(control.applied) == 1
    async with kernel.db.tx() as c:
        await event(c, "p1", "runtime_manifest_published", manifest_sha=None)
    assert await jobs.sync_runtime(kernel, kernel_settings) == 1
    assert control.applied[-1][2] == ["listener"]
    assert await jobs.sync_runtime(kernel, kernel_settings) == 0
    assert len(control.applied) == 2


async def test_git_manifest_read_failure_never_retires_services(kernel, kernel_settings, vault, control, monkeypatch):
    from assistant_kernel.core import gitdelivery
    await release(kernel, vault, MANIFEST)
    await jobs.sync_runtime(kernel, kernel_settings)
    monkeypatch.setattr(gitdelivery, "config", lambda *a: {"main": "main", "repo": vault})
    def git(*args, **kw):
        if args[0] == "show": raise gitdelivery.GitError("cannot read object")
        return "jobs.yaml" if args[0] == "ls-tree" else "abc"
    monkeypatch.setattr(gitdelivery, "git", git)
    with pytest.raises(gitdelivery.GitError):
        await jobs._sync_project(kernel, kernel_settings, "p1")
    assert len(await jobs.list_jobs(kernel, "p1")) == 3 and len(control.applied) == 1
    monkeypatch.setattr(gitdelivery, "git", lambda *a, **kw: "")
    assert jobs.released_manifest(kernel_settings, "p1")[0] is None  # genuinely absent tree entry


async def test_missing_manifest_requires_an_explicit_published_deletion(kernel, kernel_settings, vault, control):
    await release(kernel, vault, MANIFEST)
    await jobs.sync_runtime(kernel, kernel_settings)
    (vault / "jobs.yaml").unlink()
    assert await jobs.sync_runtime(kernel, kernel_settings) == 0
    assert len(await jobs.list_jobs(kernel, "p1")) == 3
    assert len(control.applied) == 1
    async with kernel.db.tx() as c:
        await event(c, "p1", "runtime_manifest_published", manifest_sha=None)
    assert await jobs.sync_runtime(kernel, kernel_settings) == 1
    assert not await jobs.list_jobs(kernel, "p1")
    assert control.applied[-1][2] == ["listener"]


async def test_service_retirement_failure_is_retried_and_reported_once(kernel, sim, kernel_settings, vault, control, monkeypatch):
    await release(kernel, vault, MANIFEST)
    await jobs.sync_runtime(kernel, kernel_settings)
    await jobs.set_status(kernel, "p1", "daily-report", "paused")
    await release(kernel, vault, MANIFEST.split("services:")[0])
    original = control.apply
    def failure(*a, **kw): raise OSError("removal failed")
    monkeypatch.setattr(control, "apply", failure)
    for _ in range(2):
        with pytest.raises(OSError):
            await jobs._sync_project(kernel, kernel_settings, "p1")
    async with kernel.db.tx() as c:
        row = await (await c.execute("SELECT status,manifest_sha FROM core.jobs WHERE project_id='p1' AND job_id='listener'")).fetchone()
    assert row == {"status": "retired", "manifest_sha": ""}
    alerts = [m for m in await sim.outbound("p1") if "stays pending for a retry" in m["body"]["text"]]
    assert len(alerts) == 1
    monkeypatch.setattr(control, "apply", original)
    assert await jobs.sync_runtime(kernel, kernel_settings) == 1
    assert control.applied[-1][2] == ["listener"]
    assert await jobs.sync_runtime(kernel, kernel_settings) == 0
    assert len([m for m in await sim.outbound("p1") if "workspace check recovered" in m["body"]["text"]]) == 1
    assert next(r for r in await jobs.list_jobs(kernel, "p1") if r["job_id"] == "daily-report")["status"] == "paused"


async def test_changed_service_config_is_repaired_without_restarting_unchanged_ones(kernel, kernel_settings, vault, control, monkeypatch):
    await release(kernel, vault, MANIFEST)
    await jobs.sync_runtime(kernel, kernel_settings)
    drift = [True]
    monkeypatch.setattr(control, "needs_update", lambda *a: drift[0], raising=False)
    original = control.apply
    def apply(*args):
        drift[0] = False
        return original(*args)
    monkeypatch.setattr(control, "apply", apply)
    assert await jobs.sync_runtime(kernel, kernel_settings) == 1
    assert len(control.applied) == 2
    assert await jobs.sync_runtime(kernel, kernel_settings) == 0
    assert len(control.applied) == 2


def test_manifest_validation(vault):
    parsed = runtime.parse_manifest(MANIFEST, exists_in(vault))
    assert [j["id"] for j in parsed["jobs"]] == ["listener-restart", "daily-report"]
    assert parsed["services"][0]["command"] == ["python3", "scripts/listen.py"]
    bad = {
        "missing script": MANIFEST.replace("scripts/report.py", "scripts/nope.py"),
        "bad cron": MANIFEST.replace('"0 8 * * *"', '"every day"'),
        "duplicate id": MANIFEST.replace("id: listener", "id: daily-report"),
        "escaping path": MANIFEST.replace("scripts/report.py", "../other/x.py"),
        "unknown type": MANIFEST.replace("type: script", "type: cron"),
        "agent without files": MANIFEST.replace("type: script\n    entry: scripts/report.py",
                                                "type: agent\n    entry: agents/analyst\n    prompt: 写分析"),
    }
    for name, text in bad.items():
        with pytest.raises(runtime.ManifestError):
            runtime.parse_manifest(text, exists_in(vault))
        assert name


async def test_sync_registers_updates_and_retires(kernel, sim, kernel_settings, vault, control):
    await release(kernel, vault, MANIFEST)
    assert await jobs.sync_runtime(kernel, kernel_settings) == 1
    assert await jobs.sync_runtime(kernel, kernel_settings) == 0          # unchanged manifest: nothing to do
    rows = {r["job_id"]: r for r in await jobs.list_jobs(kernel, "p1")}
    assert set(rows) == {"daily-report", "listener", "listener-restart"} and rows["daily-report"]["next_at"]
    assert control.applied == [("p1", ["listener"], [])]
    assert any("The runtime follows the released jobs.yaml" in m["body"]["text"] for m in await sim.outbound("p1"))

    await release(kernel, vault, MANIFEST.split("services:")[0])   # the service is removed
    await jobs.sync_runtime(kernel, kernel_settings)
    assert {r["job_id"] for r in await jobs.list_jobs(kernel, "p1")} == {"daily-report"}
    assert control.applied[-1] == ("p1", [], ["listener"])

    await release(kernel, vault, "schema_version: runtime-manifest.v1\njobs:\n  - id: x\n")
    await jobs.sync_runtime(kernel, kernel_settings)
    await jobs.sync_runtime(kernel, kernel_settings)
    alerts = [m for m in await sim.outbound("p1") if "has errors" in m["body"]["text"]]
    assert len(alerts) == 1                                                # a broken manifest is reported once
    assert {r["job_id"] for r in await jobs.list_jobs(kernel, "p1")} == {"daily-report"}   # and changes nothing


async def test_due_jobs_run_once_and_failures_alert(kernel, sim, kernel_settings, vault, control):
    await release(kernel, vault, MANIFEST)
    await jobs.sync_runtime(kernel, kernel_settings)
    async with kernel.db.tx() as c:
        await c.execute("UPDATE core.jobs SET next_at='2026-11-27 00:00:00+00' WHERE job_id='daily-report'")
    (vault / 'scripts' / 'report.py').write_text("import os\nprint('report ok', os.environ['PLANNED_AT'])\n", 'utf-8')
    now = datetime(2026, 11, 30, 2, tzinfo=timezone.utc)
    assert await jobs.schedule_jobs(kernel, now) == ['daily-report']
    assert await jobs.schedule_jobs(kernel, now) == []
    d = Dispatcher(kernel, {"job": execute_job}, services={"settings": kernel_settings})
    await settle(d)
    row = next(r for r in await jobs.list_jobs(kernel, "p1") if r["job_id"] == "daily-report")
    assert row['last_status'] == 'succeeded' and row['next_at'] == datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert 'report ok 2026-11-30T00:00:00+00:00' in next((vault / "runs" / "jobs" / "daily-report").glob("*.log")).read_text("utf-8")

    (vault / "scripts" / "report.py").write_text("import sys\nprint('boom')\nsys.exit(3)\n", "utf-8")
    await jobs.run_now(kernel, "p1", "daily-report")
    await settle(d)
    row = next(r for r in await jobs.list_jobs(kernel, "p1") if r["job_id"] == "daily-report")
    assert row["last_status"] == "failed" and row["failures"] == 1
    alert = [m["body"]["text"] for m in await sim.outbound("p1") if "failed (after" in m["body"]["text"]]
    assert alert and "exit code 3" in alert[0] and "/jobs run daily-report" in alert[0]

    (vault / "scripts" / "report.py").write_text("print('fixed')\n", "utf-8")
    await jobs.run_now(kernel, "p1", "daily-report")
    await settle(d)
    assert any("is back to normal" in m["body"]["text"] for m in await sim.outbound("p1"))

    # the service restart job restarts only the project's own program
    await jobs.run_now(kernel, "p1", "listener-restart")
    await settle(d)
    assert control.restarted == ["listener"]


async def test_a_job_still_running_is_skipped(kernel, kernel_settings, vault, control):
    await release(kernel, vault, MANIFEST)
    await jobs.sync_runtime(kernel, kernel_settings)
    await jobs.run_now(kernel, "p1", "daily-report")                       # queued, not yet run
    async with kernel.db.tx() as c:
        await c.execute("UPDATE core.jobs SET next_at = now() - interval '1 minute' WHERE job_id='daily-report'")
    assert await jobs.schedule_jobs(kernel) == []
    async with kernel.db.tx() as c:
        skipped = await (await c.execute("SELECT 1 FROM core.task_events WHERE kind='job_skipped'")).fetchone()
    assert skipped


async def test_script_timeout(kernel_settings, vault):
    (vault / "scripts" / "slow.py").write_text("import time\ntime.sleep(30)\n", "utf-8")
    job = {"id": "slow", "type": "script", "entry": "scripts/slow.py", "args": [], "timezone": "Asia/Shanghai",
           "timeout_seconds": 1}
    from assistant_kernel.core.executors.job import run_script
    with pytest.raises(JobFailed, match="timeout"):
        await run_script(vault, job, {}, vault / "slow.log")


@pytest.mark.parametrize("already_exited", [False, True])
async def test_script_cancellation_kills_the_process_group(tmp_path, monkeypatch, already_exited):
    from assistant_kernel.core.executors import job as job_executor
    vault = tmp_path / "vault"
    vault.mkdir()

    class HangingProcess:
        pid = 4242

        waits = 0

        async def wait(self):
            self.waits += 1
            if self.waits == 1:
                entered.set()
                await asyncio.sleep(60)
            return 0

    entered = asyncio.Event()

    async def spawn(*args, **kwargs):
        return HangingProcess()

    killed = []
    monkeypatch.setattr(job_executor.asyncio, "create_subprocess_exec", spawn)
    def kill(pid, sig):
        killed.append((pid, sig))
        if already_exited:
            raise ProcessLookupError("already exited")
    monkeypatch.setattr(job_executor.os, "killpg", kill, raising=False)
    job = {"id": "cancel", "type": "script", "entry": "scripts/slow.py", "args": [],
           "timezone": "Asia/Shanghai", "timeout_seconds": 30}
    work = asyncio.create_task(job_executor.run_script(vault, job, {}, vault / "cancel.log"))
    await entered.wait()
    work.cancel()
    with pytest.raises(asyncio.CancelledError):
        await work
    assert killed and killed[0][0] == 4242


@pytest.mark.skipif(__import__("os").name != "posix", reason="Production script runner uses POSIX process groups")
async def test_real_script_cancellation_stops_descendant_writes(tmp_path, monkeypatch):
    import asyncio
    import sys
    from assistant_kernel.core.executors import job as job_executor
    vault = tmp_path / "vault"
    vault.mkdir()
    child = vault / "child.py"
    child.write_text("import time\nfrom pathlib import Path\nwhile True:\n Path('alive').write_text(str(time.monotonic()))\n time.sleep(0.02)\n", "utf-8")
    parent = vault / "parent.py"
    parent.write_text("import subprocess,sys,time\nsubprocess.Popen([sys.executable,'child.py'])\ntime.sleep(60)\n", "utf-8")
    monkeypatch.setattr(job_executor.runtime, "script_argv", lambda job: [sys.executable, str(parent)])
    work = asyncio.create_task(job_executor.run_script(vault,
        {"timezone": "UTC", "timeout_seconds": 10}, {}, vault / "cancel-real.log"))
    try:
        for _ in range(200):
            if (vault / "alive").exists():
                break
            await asyncio.sleep(0.01)
        assert (vault / "alive").exists(), "descendant did not start"
    finally:
        work.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(work, timeout=3)
    stopped = (vault / "alive").read_text()
    await asyncio.sleep(0.15)
    assert (vault / "alive").read_text() == stopped


async def test_two_projects_share_the_public_runtime_and_observation_flow(kernel, sim, kernel_settings, control):
    """Content and maintenance projects use the same runtime/observation contract and stay isolated."""
    from assistant_kernel.core import machine

    manifest = """schema_version: runtime-manifest.v1
jobs:
  - id: daily-check
    type: script
    entry: scripts/check.py
    schedule: {kind: cron, expression: "0 8 * * *"}
    retries: 0
"""
    for project_id, output in (("p1", "content-ok"), ("p2", "maintenance-ok")):
        root = kernel_settings.data_root / "vaults" / project_id
        (root / "scripts").mkdir(parents=True, exist_ok=True)
        (root / "scripts" / "check.py").write_text(f"print('{output}')\n", "utf-8")
        await release(kernel, root, manifest, project_id)
    assert await jobs.sync_runtime(kernel, kernel_settings) == 2
    async with kernel.db.tx() as c:
        await c.execute("UPDATE core.jobs SET next_at=now()-interval '1 minute'")
    assert sorted(await jobs.schedule_jobs(kernel)) == ["daily-check", "daily-check"]
    dispatcher = Dispatcher(kernel, {"job": execute_job}, services={"settings": kernel_settings})
    await settle(dispatcher)

    p2_script = kernel_settings.data_root / "vaults" / "p2" / "scripts" / "check.py"
    p2_script.write_text("import sys\nprint('maintenance-failed')\nsys.exit(2)\n", "utf-8")
    await jobs.run_now(kernel, "p2", "daily-check")
    await settle(dispatcher)

    observations = await kernel.evolution_context("p1", limit=10)
    assert len(observations["job_observations"]) == 1
    assert observations["job_observations"][0]["payload"]["status"] == "succeeded"
    assert "content-ok" in observations["job_observations"][0]["payload"]["summary"]
    observations = await kernel.evolution_context("p2", limit=10)
    statuses = [row["payload"]["status"] for row in observations["job_observations"]]
    assert statuses == ["failed", "succeeded"]
    assert all(row["payload"]["job_id"] == "daily-check" for row in observations["job_observations"])

    async with kernel.db.tx() as c:   # every observation belongs to its own project's real run, never a NULL project
        rows = await (await c.execute("""SELECT e.project_id, r.project_id AS run_project FROM core.task_events e
            JOIN core.runs r ON r.run_id = e.run_id WHERE e.kind='job_result' ORDER BY e.project_id""")).fetchall()
    assert [row["project_id"] for row in rows] == ["p1", "p2", "p2"]
    assert all(row["project_id"] == row["run_project"] for row in rows)


async def test_jobs_command_and_service_health(kernel, sim, kernel_settings, vault, control, gateway):  # noqa: F811
    await release(kernel, vault, MANIFEST)
    await jobs.sync_runtime(kernel, kernel_settings)
    listing = await gateway.jobs_command("p1", [])
    assert "daily-report" in listing and "service `listener`" in listing
    assert "paused" in await gateway.jobs_command("p1", ["pause", "daily-report"])
    assert "paused" in await gateway.jobs_command("p1", [])
    due = datetime.now(timezone.utc) + timedelta(days=2)
    async with kernel.db.tx() as c:
        await c.execute("UPDATE core.jobs SET next_at=%s WHERE project_id='p1' AND job_id='listener-restart'", (due,))
    scheduled = await jobs.schedule_jobs(kernel, due)
    assert scheduled == ["listener-restart"]
    assert "resumed" in await gateway.jobs_command("p1", ["resume", "daily-report"])
    assert "a service cannot be paused" in await gateway.jobs_command("p1", ["pause", "listener"])
    assert "will run now" in await gateway.jobs_command("p1", ["run", "daily-report"])

    control.states = {"proj-p1-listener": "FATAL"}
    assert await jobs.check_services(kernel) == 1 and await jobs.check_services(kernel) == 0
    control.states = {"proj-p1-listener": "RUNNING"}
    assert await jobs.check_services(kernel) == 1
    texts = [m["body"]["text"] for m in await sim.outbound("p1")]
    assert any("FATAL" in t for t in texts) and any("is running again" in t for t in texts)


def test_validation_checks_a_published_manifest(kernel_settings, vault):
    candidate = vault / "runs" / "t1" / "candidate"
    (candidate / "project" / "runtime").mkdir(parents=True)
    files = [{"operation": "create", "target_uri": "workspace://project/jobs.yaml"},
             {"operation": "create", "target_uri": "workspace://project/scripts/new.py"}]
    (candidate / "manifest.json").write_text(json.dumps({"files": files}), "utf-8")
    good = MANIFEST.replace("scripts/report.py", "scripts/new.py")          # the script comes with the same delivery
    (candidate / "project" / runtime.MANIFEST).write_text(good, "utf-8")
    assert check_runtime_manifest(kernel_settings, "p1", "t1") is None
    (candidate / "project" / runtime.MANIFEST).write_text(good.replace("scripts/new.py", "scripts/missing.py"), "utf-8")
    assert "does not exist" in check_runtime_manifest(kernel_settings, "p1", "t1")


async def test_digest_counts_job_runs(kernel, kernel_settings, vault, control):
    await release(kernel, vault, MANIFEST)
    await jobs.sync_runtime(kernel, kernel_settings)
    await jobs.run_now(kernel, "p1", "daily-report")
    await settle(Dispatcher(kernel, {"job": execute_job}, services={"settings": kernel_settings}))
    digest = await kernel.project_digest("p1")
    assert "Scheduled job daily-report: 1 succeeded, 0 failed" in render_digest(digest)



@pytest.mark.parametrize('retired', [False, True], ids=['deliver-once', 'retired-before-admission'])
async def test_agent_due_across_rollback(kernel, gateway, project_files, monkeypatch, retired):
    from types import SimpleNamespace
    from assistant_kernel.core import team_mode
    from assistant_kernel.core.db import all_rows, one
    from assistant_kernel.core.dispatch import ExecutionContext
    from assistant_kernel.core.executors import job as executor
    from .test_gateway import PM_CH

    due = datetime(2026, 11, 27, 1, tzinfo=timezone.utc)
    latest = datetime(2026, 11, 30, 1, tzinfo=timezone.utc)
    sha = 'c' * 64
    spec = {'id': 'weekly', 'type': 'agent', 'entry': 'agents/analyst', 'prompt': 'Report totals',
            'schedule': {'kind': 'cron', 'expression': '0 9 * * *'}, 'timezone': 'Asia/Shanghai', 'post_result': 'pm'}
    await jobs.apply_manifest(kernel, 'p1', 'released', {'jobs': [spec], 'services': []})
    async with kernel.db.tx() as c:
        await c.execute("UPDATE core.jobs SET next_at=%s WHERE project_id='p1' AND job_id='weekly'", (due,))
        await c.execute("INSERT INTO core.pilot_threads(project_id,shared_scope,public_background) VALUES ('p1','public','weekly')")
        await c.execute("INSERT INTO core.pilot_roles(project_id,role_id,config_sha256) VALUES ('p1','analyst',%s)", (sha,))
    await team_mode.switch(kernel, 'p1', 'draining')
    assert await jobs.schedule_jobs(kernel, latest) == []
    assert await jobs.schedule_jobs(kernel, latest) == []
    async with kernel.db.tx() as c:
        refusals = await all_rows(c, "SELECT payload FROM core.task_events WHERE kind='job_schedule_refused'")
        assert [r['payload']['reason'] for r in refusals] == ['team_offline']
        if retired:
            await c.execute("UPDATE core.pilot_roles SET active=false WHERE project_id='p1' AND role_id='analyst'")
    await team_mode.switch(kernel, 'p1', 'legacy')
    if retired:
        assert await jobs.schedule_jobs(kernel, latest) == []
        async with kernel.db.tx() as c:
            assert (await one(c, "SELECT next_at FROM core.jobs WHERE job_id='weekly'"))['next_at'] == due
            assert await one(c, "SELECT 1 FROM core.task_events WHERE kind='job_schedule_refused' AND payload->>'reason'='retired_role'")
            assert not await one(c, "SELECT 1 FROM core.runs WHERE run_type='job'")
        await gateway.deliver_outbox()
        assert not gateway.transport.in_channel(PM_CH)
        return

    assert await jobs.schedule_jobs(kernel, latest) == ['weekly']
    assert await jobs.schedule_jobs(kernel, latest) == []
    assert await kernel.claim('pilot', pilot_worker=True, run_types=('job',)) is None
    run = await kernel.claim('legacy', run_types=('job',))
    assert datetime.fromisoformat(run['input']['planned_at']) == latest
    config = SimpleNamespace(agent_id='analyst', config_sha256=sha, role_text='Report totals', skills_text='', strict_job_tools=False)
    monkeypatch.setattr(executor, 'load_product_agent', lambda *a, **kw: config)
    async def model(ctx, claimed, agent, prompt, **kwargs):
        assert claimed['run_id'] == run['run_id'] and agent.agent_id == 'analyst'
        assert '2026-11-30 09:00, Asia/Shanghai' in prompt
        return SimpleNamespace(final_text=json.dumps({'outcome':'completed','summary':'Weekly total is 11'}),
                               usage=SimpleNamespace(model_dump=lambda: {}), metadata={})
    monkeypatch.setattr(executor, 'call_model', model)
    result = await execute_job(run, ExecutionContext(kernel, {'settings': kernel.settings}))
    await kernel.complete(run, result)
    assert await kernel.claim('legacy', run_types=('job',)) is None
    await gateway.deliver_outbox()
    assert await gateway.deliver_outbox() == 0
    delivered = [m for m in gateway.transport.messages.values() if 'Weekly total is 11' in m['text']]
    assert [m['channel'] for m in delivered] == [PM_CH]
