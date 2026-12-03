from datetime import date

from assistant_kernel.core.profile import summary


def test_correction_replaces_only_one_aspect_and_rejects_stale_input():
    log = '## User A\n- priority@new · price · quote · [user]\n- goal@new · publish · request · [user]\n'
    version = summary(log, 'A').splitlines()[0].split(' · ')[0]
    log += f'{version} · quality · correction · [user]\n{version} · stale value · earlier task · [user]\n'
    current = summary(log, 'A')
    assert 'quality' in current and 'publish' in current and 'price' not in current and 'stale value' not in current
    current_version = current.splitlines()[0].split(' · ')[0]
    assert summary(log + f'{current_version} · guess · hint · [inferred]\n', 'A') == current


def test_distinct_users_legacy_and_unknown_identity():
    log = '## 用户 U\n- 喜欢图表\n## User u\n- prefers prose\n## User u (guest)\n- other\n'
    assert '图表' in summary(log, 'U') and 'prose' not in summary(log, 'U')
    assert 'prose' in summary(log, 'u') and 'other' not in summary(log, 'u')
    assert not summary(log, None) and not summary(log, 'unknown')


def test_expiry_and_retirement_hide_the_old_contents():
    log = '## User A\n- time@new · rush · deadline · [user] [until 2026-11-22]\n'
    assert 'rush' in summary(log, 'A', date(2026, 11, 22))
    current = summary(log, 'A', date(2026, 11, 23))
    assert 'rush' not in current
    key = current.split(' · ')[0]
    assert 'relaxed' in summary(log + f'{key} · relaxed · fresh evidence · [user]', 'A')
    assert 'rush' not in summary(log + f'{key} · [retired] · correction · [user]', 'A')


def test_shared_methods_are_selected_skills_and_local_role_survives(tmp_path):
    from assistant_kernel.config import KernelSettings
    from assistant_kernel.core import skills
    from assistant_kernel.core.executors.common import load_agent

    settings = KernelSettings.from_environment().model_copy(update={'data_root': tmp_path})
    vault = tmp_path / 'vaults' / 'p1'
    home = vault / 'agents' / 'pm'
    home.mkdir(parents=True)
    (vault / 'project.yaml').write_text('project_id: p1\nlayout_version: 2\ncapabilities: [project_management]\n', 'utf-8')
    (home / 'config.yaml').write_text(
        'schema_version: agent-config.v2\nagent_id: pm\nagent_key: project:p1:manager\nkind: manager\n'
        'status: active\nrole: role.md\nharness: {provider: openai, model: test-model, timeout_seconds: 60}\ntools: []\n',
        'utf-8')
    local_role = 'Include the project-specific cost estimate.'
    (home / 'role.md').write_text(local_role, 'utf-8')
    skills.install_templates(vault, frozenset({'project_management'}))
    for stage, kind, chartering, evolution in [('requirements', 'bootstrap', True, False),
                                               ('requirements', 'delivery', False, False),
                                               ('evolution', 'evolution', False, True)]:
        agent = load_agent(settings, 'p1', 'pm', stage=stage, task_kind=kind)
        assert agent.role_text.strip() == local_role
        assert 'aspect@revision' in agent.skills_text
        assert ('### Skill assistant-project-chartering (' in agent.skills_text) == chartering
        assert ('### Skill assistant-evolution-review (' in agent.skills_text) == evolution
    supervisor = skills.select(vault, tmp_path, role='supervisor', purpose='consult')
    assert any(s.name == 'assistant-user-insight' for s in supervisor.always)
    assert all(s.name != 'assistant-evolution-review' for s in supervisor.always)
