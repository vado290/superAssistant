"""Structural rules of the rebuilt core: write ownership (P2) and claim exclusivity (P6/P7)."""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

from .sim import next_step

SRC = Path(__file__).parents[2] / "src" / "assistant_kernel"
OWNERS = {
    "core.tasks": {"core/machine.py"},
    "core.interactions": {"core/cards.py"},
    "core.runs": {"core/kernel.py", "core/machine.py"},
    "core.jobs": {"core/jobs.py", "core/machine.py"},   # ROUND3 S3: manifest sync and job results
    "core.iterations": {"core/machine.py"},             # ROUND4: the change stream
    "core.project_grants": {"core/machine.py"},         # ROUND4: directory grants
    "core.skill_updates": {"core/skill_updates.py"},   # only adoption operations, never task stages/approvals
}


def test_only_owning_modules_write_core_tables():
    offenders = []
    for path in SRC.rglob("*.py"):
        relative = path.relative_to(SRC).as_posix()
        text = path.read_text(encoding="utf-8")
        for table, owners in OWNERS.items():
            if re.search(rf"(UPDATE|INSERT INTO|DELETE FROM)\s+{re.escape(table)}\b", text) and relative not in owners:
                offenders.append(f"{relative} writes {table}")
    assert not offenders, offenders


async def test_pilot_thread_has_one_holder_and_keeps_supervisor_available(kernel):
    from psycopg.types.json import Jsonb
    import pytest
    import uuid
    from assistant_kernel.core.kernel import LeaseLost

    async with kernel.db.tx() as c:
        await c.execute("INSERT INTO core.pilot_threads(project_id,shared_scope,public_background) "
                        "VALUES ('p1','synthetic-v1','Public only')")
        for job in ('weekly', 'daily'):
            await c.execute("INSERT INTO core.runs(project_id,run_type,input,mutex_key) VALUES ('p1','job',%s,%s)",
                            (Jsonb({'spec': {'type': 'agent', 'entry': 'agents/analyst', 'id': job}}), job))
        await c.execute("INSERT INTO core.runs(project_id,run_type) VALUES ('p1','supervisor')")
    claims = await asyncio.gather(*(kernel.claim(f'pilot-{i}', pilot_worker=True) for i in range(4)))
    holder, = [run for run in claims if run]
    assert holder['run_type'] == 'job' and holder['pilot_binding']['generation'] == 1
    assert (await kernel.claim('control'))['run_type'] == 'supervisor'
    with pytest.raises(LeaseLost):
        await kernel.complete(holder | {'claim_token': uuid.uuid4()}, {})
    assert await kernel.claim('another', pilot_worker=True) is None


async def test_expired_pilot_lease_rejects_heartbeat_and_completion(kernel):
    import pytest
    from psycopg.types.json import Jsonb
    from assistant_kernel.core.kernel import LeaseLost

    async with kernel.db.tx() as c:
        await c.execute("INSERT INTO core.pilot_threads(project_id,shared_scope,public_background) "
                        "VALUES ('p1','synthetic','Public')")
        await c.execute("INSERT INTO core.runs(project_id,run_type,input) VALUES ('p1','job',%s)",
                        (Jsonb({'spec': {'type': 'agent', 'entry': 'agents/analyst', 'id': 'weekly'}}),))
    run = await kernel.claim('worker', pilot_worker=True)
    assert await kernel.heartbeat(run)
    async with kernel.db.tx() as c:
        await c.execute("UPDATE core.runs SET lease_until=clock_timestamp()-interval '1 second' WHERE run_id=%s",
                        (run['run_id'],))
    assert not await kernel.heartbeat(run)
    with pytest.raises(LeaseLost):
        await kernel.complete(run, {})
    async with kernel.db.tx() as c:
        row = await (await c.execute("SELECT holder,paused FROM core.pilot_threads WHERE project_id='p1'")).fetchone()
    assert row['holder'] == run['run_id'] and not row['paused']


def test_pilot_review_binds_validation_and_requires_actionable_verdict():
    from assistant_kernel.core.rules import pilot_review_basis, pilot_review_valid

    validation = {'bundle_sha': 'candidate-v3', 'passed': False, 'report': 'case 7 failed'}
    task = {'documents': {'implementation_report': {'bundle_sha': 'candidate-v3'}, 'validation': validation}}
    basis = pilot_review_basis(task)
    receipt = {'bundle_sha': basis['bundle_sha'], 'validation_sha': basis['validation_sha'], 'verdict': 'rework',
               'finding': 'Self-test says pass but case 7 failed.', 'return_to': 'build'}
    assert pilot_review_valid(basis, basis, receipt)
    for invalid in ({}, receipt | {'verdict': 'pass', 'return_to': None}, receipt | {'return_to': None},
                    receipt | {'finding': ' '}, receipt | {'bundle_sha': 'old'}, receipt | {'validation_sha': 'old'}):
        assert not pilot_review_valid(basis, basis, invalid)
    validation['report'] = 'updated evidence'
    assert not pilot_review_valid(basis, pilot_review_basis(task), receipt)
    validation['passed'] = True
    passing = pilot_review_basis(task)
    assert pilot_review_valid(passing, passing, receipt | {'validation_sha': passing['validation_sha'],
                              'verdict': 'pass', 'return_to': None, 'finding': 'All cases passed.'})
    validation['bundle_sha'] = 'another candidate'
    assert pilot_review_basis(task) is None


async def test_concurrent_claims_take_a_project_turn_once(kernel, sim):
    await kernel.receive("p1", role="pm", text="并发测试")
    sim.script("supervisor:evaluate", next_step("requirements"))
    await sim.drain()
    await kernel.act("p1", (await sim.item("p1"))["item_id"], "execute")
    claims = await asyncio.gather(*(kernel.claim(f"w{i}") for i in range(6)))
    assert len([run for run in claims if run]) == 1
    await sim.assert_consistent()
