"""Verify the request boundary without Codex, credentials, or a live database."""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from assistant_kernel.core import models
from assistant_kernel.core.executors import common, job
from assistant_kernel.harness.base import AgentTurnResult
from assistant_kernel.storage import ProjectRuntimeManager


@pytest.mark.parametrize('strict', [True, False])
def test_scheduled_request_and_pm_resume(tmp_path, monkeypatch, strict):
    settings = SimpleNamespace(data_root=tmp_path, project_access_enabled=True, postgres_database='test',
                               agent_timeout_seconds=60, default_codex_model=None, default_codex_provider='test')
    vault = ProjectRuntimeManager(tmp_path).ensure('p1').vault_root
    (vault / 'project.yaml').write_text('layout_version: 2\n', encoding='utf-8')
    role = vault / 'agents' / 'reader'
    role.mkdir(parents=True, exist_ok=True)
    (role / 'config.yaml').write_text('schema_version: agent-config.v2\nagent_key: project:p1:reader\n'
                                      'tools: [map_lookup, host_submit]\n' + ('strict_job_tools: true\n' if strict else ''), encoding='utf-8')
    for name, purpose in [('selected', 'job'), ('ignored', 'triage')]:
        path = role / '.agents' / 'skills' / name / 'SKILL.md'
        path.parent.mkdir(parents=True)
        path.write_text(f'---\nname: {name}\nmetadata:\n  load: {{roles: [reader], purposes: [{purpose}]}}\n---\nRules for {name}.', encoding='utf-8')
    monkeypatch.setattr(models, 'resolve', lambda s, r, c, **kw: (c, None))
    monkeypatch.setattr(models, 'load', lambda s: {})
    monkeypatch.setattr(models, 'version', lambda m: 'test')
    monkeypatch.setitem(sys.modules, 'assistant_kernel.core.executors.auth_sync',
                        SimpleNamespace(sync=lambda *a, **kw: None))
    monkeypatch.setattr(common, 'workspace_snapshot', lambda *a, **kw: ('test', 'test'))
    result = AgentTurnResult('s', SimpleNamespace(model_dump=lambda: {}), [],
                             '{"outcome":"needs_pm","question":"Which rule?","progress":"Checked map"}')
    capture = AsyncMock(return_value=result)
    ctx = SimpleNamespace(services={'settings': settings, 'harness': SimpleNamespace(run_turn=capture)},
                          kernel=SimpleNamespace(project_kind=AsyncMock(return_value='business')), cancel=None)
    run = dict(project_id='p1', run_id='r1', attempt=1, worker_id='w', claim_token='test',
               input={'planned_at': '2026-11-24T00:00:00+00:00'})
    spec = dict(entry='agents/reader', id='daily', timezone='UTC', prompt='Review evidence', post_result='supervisor')
    output = asyncio.run(job.run_agent(run, ctx, vault, spec, vault / 'test.log'))
    req = capture.await_args.args[0]
    assert output['outcome'] == 'needs_pm' and 'Kernel posts completed reports to `supervisor`' in req.prompt
    assert 'Project `p1`, role `reader`, run `r1`' in req.prompt and '2026-11-24 00:00' in req.prompt
    assert 'Rules for selected' in req.prompt and 'Rules for ignored' not in req.prompt
    assert any(Path(p).parent.name == 'selected' for p in req.selected_skill_paths)
    assert any(Path(p).parent.name == 'ignored' for p in req.disabled_skill_paths)
    if strict:
        assert req.scoped_tools == ('map_lookup',)
        assert req.scope_context['KERNEL_SCOPE_ALLOWED_TOOLS'] == 'map_lookup'
    else:
        assert 'get_authorized_workspace' in req.scoped_tools
    cfg = job.load_product_agent(settings, 'p1', 'reader')
    asyncio.run(common.call_model(ctx, run, cfg, 'Resume', task_id='t2', stage='build', session_id='old',
                                  tools=frozenset(), sandbox='read-only', subagents=2))
    resumed = capture.await_args.args[0]
    assert 'task `t2`, stage `build`' in resumed.prompt and 'parent PM' in resumed.prompt
    assert resumed.physical_session_id == 'old' and resumed.multi_agent_enabled
