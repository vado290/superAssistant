"""Release regressions with real temporary repositories and no service credentials."""
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from assistant_kernel.core import operations, projectgit
from assistant_kernel.core.executors import delivery


def task():
    value = {'kind': 'delivery', 'execution_mode': 'operation', 'source_message_id': 'source', 'documents': {
        'task_contract': {'sha256': 'brief', 'operation_scope': {'effect': 'maintained_files', 'targets': ['a.txt']}}}}
    value['documents']['operation_authority'] = operations.authority(value)
    return value


@pytest.mark.asyncio
@pytest.mark.parametrize('git_mode', [False, True])
async def test_empty_candidate_cannot_validate_or_publish(tmp_path, monkeypatch, git_mode):
    settings = SimpleNamespace(data_root=tmp_path)
    ctx = SimpleNamespace(services={'settings': settings}, kernel=SimpleNamespace(get_task=AsyncMock(return_value=task())))
    monkeypatch.setattr(delivery.gitdelivery, 'config', lambda *args: {'main': 'main'} if git_mode else None)
    run = {'project_id': 'p', 'task_id': 't', 'input': {'bundle_sha': 'no-files:x'}}
    assert not (await delivery.execute_validation(run, ctx))['passed']
    assert (await delivery._execute_publish(run, ctx))['outcome'] == 'failed'
    ctx.kernel.get_task = AsyncMock(return_value={'execution_mode': 'standard'})
    assert (await delivery.execute_validation(run, ctx))['passed']


@pytest.mark.asyncio
@pytest.mark.parametrize('bounded', [True, False])
async def test_publication_external_draft(tmp_path, monkeypatch, bounded):
    external = tmp_path / 'external'
    projectgit.ensure_repo(external)
    projectgit.commit_all(external, 'base')
    draft = external / 'draft.txt'
    draft.write_bytes(b'staged')
    projectgit.git('add', 'draft.txt', cwd=external)
    draft.write_bytes(b'working')
    def snapshot():
        return (projectgit.git('rev-parse', 'HEAD', cwd=external), projectgit.git('ls-files', '--stage', cwd=external),
                projectgit.git('status', '--porcelain', cwd=external), draft.read_bytes())
    before = snapshot()
    settings = SimpleNamespace(data_root=tmp_path / 'data')
    kernel = SimpleNamespace(get_task=AsyncMock(return_value=task() if bounded else {'kind': 'delivery'}),
        grants=AsyncMock(return_value=[{'resource_key': 'external', 'policy_json': {'path': str(external), 'access': 'write'}}]))
    ctx = SimpleNamespace(services={'settings': settings}, kernel=kernel)
    monkeypatch.setattr(delivery, 'operation_error', AsyncMock(return_value=None))
    monkeypatch.setattr(delivery, '_publish', AsyncMock(return_value={'outcome': 'published', 'files': ['a.txt']}))
    result = await delivery._execute_publish({'project_id': 'p', 'task_id': 't', 'input': {'bundle_sha': 'candidate'}}, ctx)
    assert result['outcome'] == 'published'
    assert (snapshot() == before) == bounded
    assert ('external' in [c['repo'] for c in result['commits']]) == (not bounded)


def test_report_selects_exact_versions(tmp_path):
    root = tmp_path / 'runs/t/operation'
    old, current = root / 'first', root / 'second'
    old.mkdir(parents=True)
    current.mkdir()
    for folder, data in ((old, b'1'), (current, b'3')):
        (folder / 'table.csv').write_bytes(data)
    def select(path, data):
        markdown = f'```yaml\noperation_artifacts:\n- path: {path}\n  sha256: {hashlib.sha256(data).hexdigest()}\n```'
        return operations.selected_artifacts(markdown, current, tmp_path)
    assert operations.selected_artifacts('text only', current, tmp_path) == []
    assert select('table.csv', b'3')[0]['path'].endswith('second/table.csv')
    assert select('runs/t/operation/first/table.csv', b'1')[0]['path'].endswith('first/table.csv')
    with pytest.raises(ValueError):
        select('table.csv', b'1')
    assert (old / 'table.csv').read_bytes() == b'1'


def test_continuation_keeps_origin_for_recent_and_compacted_turns():
    from datetime import datetime, timezone
    from assistant_kernel.core.executors.state import FULL_TURNS, render_state
    turns = [{'created_at': datetime.now(timezone.utc), 'input': {'kind': 'operation', 'stage': 'build',
             'instruction': f'check item {i}'}, 'result': {'summary': 'checked'}, 'supplements': []}
             for i in range(FULL_TURNS + 1)]
    state = render_state({'goal': 'check', 'stage': 'build', 'approvals': {}, 'documents': {}},
                         {'turns': turns, 'actions': []}, {})
    assert 'Kernel automatic continuation: check item 0 → checked' in state
    assert f'Kernel automatic continuation: check item {FULL_TURNS}' in state
    assert 'confirmed by the user' not in state


def test_vault_identical_update_rejected(monkeypatch):
    bundle = {'files': [{'operation': 'update', 'target_uri': 'workspace://project/a.txt',
                         'candidate_sha256': 'same', 'original_sha256': 'same'}]}
    monkeypatch.setattr(delivery, '_reseal', lambda *args: (bundle, None))
    with pytest.raises(ValueError, match='unchanged'):
        delivery.operation_changes(None, 'p', 't', bundle_sha='bundle')


def test_recovery_rejects_empty_operation(monkeypatch):
    from assistant_kernel.core import rules
    monkeypatch.setattr(rules, 'validated_bundle', lambda task: 'no-files:x')
    monkeypatch.setattr(rules, 'approval_valid', lambda *args: True)
    with pytest.raises(ValueError, match='no maintained file'):
        delivery.reconcile_publication(None, task(), {'input': {'bundle_sha': 'no-files:x'}})
