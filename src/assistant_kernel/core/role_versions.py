"""Pin the effective config and selected native skill files for an approved employee."""
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from assistant_kernel.core.agents import AgentConfig


def _skill_files(folder):
    yield Path('SKILL.md')
    for sub in ('references', 'scripts'):
        for path in sorted((folder / sub).rglob('*')):
            rel = path.relative_to(folder)
            if path.is_symlink():
                raise ValueError('Cannot pin a linked skill resource')
            if path.is_file() and '__pycache__' not in rel.parts and not any(p.startswith('.') for p in rel.parts):
                yield rel


def _pin_skill(root, source):
    source = Path(source)
    contents = {rel: (source.parent / rel).read_bytes() for rel in _skill_files(source.parent)}
    manifest = [(p.as_posix(), sha256(body).hexdigest()) for p, body in contents.items()]
    dest = root / sha256(json.dumps(manifest).encode()).hexdigest() / source.parent.name
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=dest.parent) as temp:
            staged = Path(temp) / 'skill'
            for rel, body in contents.items():
                (staged / rel).parent.mkdir(parents=True, exist_ok=True)
                (staged / rel).write_bytes(body)
                (staged / rel).chmod((source.parent / rel).stat().st_mode & 0o755)
            try:
                staged.rename(dest)
            except OSError:
                if not dest.is_dir():
                    raise
    if set(_skill_files(dest)) != set(contents) or any((dest / rel).read_bytes() != body for rel, body in contents.items()):
        raise ValueError('Stored approved skill differs from its content address')
    return str(dest / 'SKILL.md')


def capture(settings, project, config):
    value = asdict(config)
    root = settings.data_root / 'runtime' / 'approved-role-skills' / project
    value['selected_skill_paths'] = [_pin_skill(root, p) for p in config.selected_skill_paths]
    value['disabled_skill_paths'] = sorted(set(config.selected_skill_paths) | set(config.disabled_skill_paths))
    return value


def routing_briefs(rows):
    """Expose descriptions from the appointed versions without sharing their paths or bodies."""
    from assistant_kernel.core import skills
    for row in rows:
        briefs = {}
        for path in row.pop('pinned_skills') or ():
            try:
                skill = skills.parse(Path(path))
            except FileNotFoundError:
                continue
            if skill.label in (row.get('installed_skills') or ()) and skill.description:
                briefs[skill.label] = ' '.join(skill.description.split())[:240]
        row['skill_briefs'] = briefs
    return rows


def restore(value):
    return AgentConfig(**{**value, **{key: tuple(value[key]) for key in (
        'allowed_tools', 'skill_labels', 'selected_skill_paths', 'disabled_skill_paths')}})


def skill_reference_packet(paths, limit=131072):
    """Supply selected text and references to bounded sessions without widening filesystem access."""
    packet = []
    used = 0
    for value in paths:
        source = Path(value)
        for rel in _skill_files(source.parent):
            if rel.parts[0] == 'scripts':
                continue
            path = source.parent / rel
            if path.is_symlink() or path.resolve().parent != (source.parent.resolve() / rel.parent):
                raise ValueError('Linked skill resource cannot enter the brief')
            size = path.stat().st_size
            if used + size > limit:
                raise ValueError('Approved skill references exceed the bounded brief budget')
            data = path.read_bytes()
            used += len(data)
            packet.append({'resource': f'{source.parent.name}/{rel.as_posix()}',
                           'sha256': sha256(data).hexdigest(), 'text': data.decode('utf-8')})
    return packet
