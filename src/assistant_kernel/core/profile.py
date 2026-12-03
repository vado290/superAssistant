"""Current per-user projection of the existing project-local Markdown observation stream."""
from __future__ import annotations

import hashlib
import re
from datetime import date


def user_bounds(lines: list[str], user: str):
    """Identity headings match exactly (business heading normalization is too permissive)."""
    for i, line in enumerate(lines):
        if line in (f'## User {user}', f'## 用户 {user}'):
            end = next((j for j in range(i + 1, len(lines)) if re.match(r'^#{1,2}\s', lines[j])), len(lines))
            return i, end
    return None


def summary(markdown: str, user: str | None, today: date | None = None) -> str:
    if not user or len(user.splitlines()) != 1:
        return ''
    lines = markdown.splitlines()
    bounds = user_bounds(lines, user)
    if not bounds:
        return ''
    today = today or date.today()
    items = {}
    marker = ''
    for raw in lines[bounds[0] + 1:bounds[1]]:
        if raw.startswith('### '):
            marker = raw
            continue
        line = raw.strip().removeprefix('- ').removeprefix('* ').strip()
        if not line or line.startswith(('#', '<!--')):
            continue
        head, sep, value = line.partition(' · ')
        if not sep:  # old unstructured notes remain addressable for later consolidation
            head, value = 'legacy-' + hashlib.sha256(line.encode()).hexdigest()[:10], line
        key, at, base = head.rpartition('@')
        if not at:
            key = head
        old_rev, old_value, _, guarded = items.get(key, ('new', '', None, False))
        if not key or (at and base != old_rev) or (not at and guarded):
            continue
        inferred = re.search(r'\[(?:inferred|推断)\]', value, re.I)
        if inferred and re.search(r'\[(?:user|用户)\]', old_value, re.I):
            continue
        expiry = None
        until = re.search(r'\[until ([^\]]*)\]', value)
        if until:
            try:
                expiry = date.fromisoformat(until[1])
            except ValueError:
                continue
        revision = hashlib.sha256(f'{old_rev}\0{marker}\0{line}'.encode()).hexdigest()[:12]
        items[key] = revision, value, expiry, bool(at)
    result = []
    for key, (revision, value, expiry, _) in items.items():
        if (expiry and expiry < today) or value.split(' · ', 1)[0] == '[retired]':
            value = '[inactive key; reuse this revision for fresh evidence]'
        result.append(f'- {key}@{revision} · {value}')
    return '\n'.join(result)
