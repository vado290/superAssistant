"""Read-only views of exactly the revision named by a Supervisor card."""
from __future__ import annotations

import hashlib
import re
from uuid import UUID

from assistant_kernel.services.document_runtime import TaskDocumentService, resource_ref


def contract_sha(item):
    content = item['content']
    if item['kind'] == 'next_step':
        sha = (content.get('doc_shas') or {}).get('requirements')
    elif content.get('decision') == 'create_project':
        sha = (content.get('data') or {}).get('doc_sha')
    else:
        return None
    return sha if isinstance(sha, str) and re.fullmatch('[0-9a-f]{64}', sha) else None


def design_sha(item):
    if item['kind'] != 'next_step':
        return None
    content = item['content']
    sha = (content.get('doc_shas') or {}).get('design', content.get('display_design_sha'))
    return sha if isinstance(sha, str) and re.fullmatch('[0-9a-f]{64}', sha) else None


def read_contract(settings, project, item):
    return _read_revision(settings, project, item, 'task-contract', contract_sha(item))


def read_design(settings, project, item):
    return _read_revision(settings, project, item, 'solution-design', design_sha(item))


def recover_design_sha(settings, project, item, task):
    """Recover a missing design pin only when the card cites one unambiguous revision prefix.

    Older cards predate ``doc_shas`` and may still cite a design revision in their instruction.
    The cited prefix must identify exactly one submitted revision for the same task. A current
    task document is never assumed to be the historical card's document.
    """
    if design_sha(item) or item.get('kind') != 'next_step' or item.get('target', {}).get('kind') != 'task':
        return None
    text = "\n".join(str(item.get('content', {}).get(key) or '')
                      for key in ('instruction', 'message'))
    prefixes = set(re.findall(r'(?:design|设计)[^0-9a-fA-F]{1,24}([0-9a-fA-F]{12,64})', text, re.I))
    if len(prefixes) != 1:
        return None
    prefix = next(iter(prefixes)).lower()
    task_id = str(UUID(str(item['target']['id'])))
    if str((task or {}).get('task_id') or task_id) != task_id:
        return None
    matches = _submitted_revision_shas(settings, project, task_id, 'solution-design', prefix)
    return matches[0] if len(matches) == 1 else None


def with_recovered_design(settings, project, item, task):
    """Return an item with a safely recovered design pin for legacy cards."""
    if design_sha(item):
        return item
    sha = recover_design_sha(settings, project, item, task)
    if not sha:
        return item
    return {**item, 'content': {**item.get('content', {}), 'display_design_sha': sha}}


def _submitted_revision_shas(settings, project, task_id, kind, prefix):
    service = TaskDocumentService(settings)
    root = service.runtime.describe(project).vault_root
    relative = f'runs/{task_id}/documents/{kind}/revisions'
    folder = service.runtime.resolve_below(root, relative)
    if folder != root.resolve() / relative:
        return []
    matches = []
    for path in folder.glob('rev-*.json'):
        if not re.fullmatch(r'rev-[a-f0-9]{20}', path.stem) or path.is_symlink() or not path.is_file():
            continue
        if path.stat().st_size > 4_000_000:
            continue
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        if not sha.startswith(prefix):
            continue
        ref = resource_ref(kind='document', identity=f'{kind}:{task_id}',
                           uri=f'vault://{project}/{relative}/{path.name}',
                           schema_version=f'core-{kind}.v1', revision_id=path.stem, sha256=sha)
        try:
            doc = service.read(project, ref)
        except (OSError, ValueError, KeyError):
            continue
        if doc.get('task_id') == task_id and doc.get('status') == 'submitted':
            matches.append(sha)
    return sorted(set(matches))


def _read_revision(settings, project, item, kind, sha):
    if not sha or item['target']['kind'] != 'task':
        raise ValueError('no pinned revision')
    task = str(UUID(str(item['target']['id'])))
    service = TaskDocumentService(settings)
    root = service.runtime.describe(project).vault_root
    relative = f'runs/{task}/documents/{kind}/revisions'
    folder = service.runtime.resolve_below(root, relative)
    if folder != root.resolve() / relative:
        raise ValueError('redirected revision directory')
    for path in folder.glob('rev-*.json'):
        if not re.fullmatch('rev-[a-f0-9]{20}', path.stem) or path.is_symlink() or not path.is_file():
            continue
        if path.stat().st_size > 4_000_000 or hashlib.sha256(path.read_bytes()).hexdigest() != sha:
            continue
        ref = resource_ref(kind='document', identity=f'{kind}:{task}',
            uri=f'vault://{project}/{relative}/{path.name}', schema_version=f'core-{kind}.v1',
            revision_id=path.stem, sha256=sha)
        doc = service.read(project, ref)
        if doc['task_id'] == task and doc['status'] == 'submitted':
            return doc['payload']['markdown']
    raise ValueError('pinned revision unavailable')


# Preserve the source lines (including continuations). Never interpret inline references as definitions.
ENTRY = re.compile(r'^\s*(?:[-*+]\s+|\d+[.)、]\s*|\|\s*|#{1,6}\s+)?(?:\*\*|`)?(A[1-9]\d*)(?![A-Za-z0-9])(?=[\s:：.、|（(\-*`｜])')
SECTION = re.compile(r'^#{1,6}\s+(?:§?6\s*[.、:：)）\s]|.*(?:验收标准|验收条件|Acceptance Criteria))', re.I)


def clauses(markdown):
    lines = markdown.splitlines()
    start = next((i for i, line in enumerate(lines) if SECTION.match(line)), None)
    if start is None:
        return {}
    level = len(lines[start]) - len(lines[start].lstrip('#'))
    found, current = {}, None
    for line in lines[start+1:]:
        if re.match(r'^#{1,' + str(level) + r'}\s', line):
            break
        match = ENTRY.match(line)
        if match:
            current = match[1]
            if current in found:
                return {}  # ambiguous: offer the verified document instead
            found[current] = []
        if current:
            found[current].append(line)
    return {key: '\n'.join(value).strip() for key, value in found.items()}
