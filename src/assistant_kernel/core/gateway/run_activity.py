"""Bounded, project-scoped projection of execution facts for Discord."""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from stat import S_ISREG

from assistant_kernel.core import cards, i18n
from assistant_kernel.core.db import all_rows


KINDS = {'command_execution': '命令执行', 'mcp_tool_call': '工具调用', 'web_search': '搜索',
         'file_change': '文件变更', 'agent_message': '助手消息', 'todo_list': '计划更新'}
COLLAB = {'spawn_agent': '派发子代理', 'wait': '等待子代理', 'send_input': '向子代理补充输入',
          'close_agent': '关闭子代理', 'resume_agent': '恢复子代理'}
ROLES = {'pm_turn': 'PM', 'supervisor': 'Supervisor', 'triage': '需求分流', 'job': '项目作业'}
STATES = {'queued': '排队中', 'running': '执行中', 'succeeded': '回合成功', 'failed': '回合失败',
          'reconciling': '正在核对执行结果', 'cancelled': '已取消'}


def event_label(event):
    if not isinstance(event, dict):
        return None
    phase, item = event.get('type'), event.get('item')
    if phase not in ('item.started', 'item.updated', 'item.completed') or not isinstance(item, dict):
        return None
    typ = item.get('type')
    if not isinstance(typ, str):
        return None
    label = KINDS.get(typ)
    if typ == 'collab_tool_call':
        tool = item.get('tool')
        label = COLLAB.get(tool, '子代理协作') if isinstance(tool, str) else '子代理协作'
    if not label:
        return None
    state = {'item.started': '开始', 'item.updated': '更新', 'item.completed': '结束'}[phase]
    if phase == 'item.completed' and (item.get('status') == 'failed' or item.get('error') or
            (typ == 'command_execution' and isinstance(item.get('exit_code'), int) and item['exit_code'] != 0)):
        state = '失败'
    detail = ''
    if typ == 'command_execution' and phase == 'item.completed' and type(item.get('exit_code')) is int:
        detail = f"（退出码 {item['exit_code']}）"
    elif typ == 'collab_tool_call' and isinstance(item.get('agents_states'), dict):
        counts = {}
        for value in item['agents_states'].values():
            status = value.get('status') if isinstance(value, dict) else None
            name = {'completed': '完成', 'running': '执行中', 'errored': '失败', 'shutdown': '关闭'}.get(status) if isinstance(status, str) else None
            if name:
                counts[name] = counts.get(name, 0) + 1
        if counts:
            detail = '（' + '、'.join(f'{n} 个{key}' for key, n in counts.items()) + '）'
    return f'{label} · {state}{detail}'


def trace_tail(data_root, row, limit=6):
    """Only complete recent lines of the latest matching invocation, never free text."""
    pid = row['project_id']
    if not re.fullmatch(r'[a-zA-Z0-9_-]+', pid):
        return []
    root = Path(data_root) / 'vaults'
    parent = root / pid / 'runs' / 'agent-traces' / 'invocations'
    try:
        if parent.resolve() != root.resolve() / pid / 'runs' / 'agent-traces' / 'invocations':
            return []
        paths = [p for p in parent.glob(f"{row['run_id']}-a{int(row['attempt'])}-*/stdout.jsonl")
                 if not p.parent.is_symlink() and not p.is_symlink() and S_ISREG(p.stat().st_mode)]
        if not paths:
            return []
        path = max(paths, key=lambda p: p.stat().st_mtime_ns)
        with path.open('rb') as stream:
            size = stream.seek(0, 2)
            start = max(0, size - 256 * 1024)
            stream.seek(start)
            lines = stream.read(256 * 1024).split(b'\n')[:-1]
        labels = []
        for line in lines[bool(start):]:
            try:
                label = event_label(json.loads(line))
            except (ValueError, RecursionError):
                continue
            if label:
                labels.append(label)
        return labels[-limit:]
    except OSError:
        return []


async def rows(kernel, projects, watching=(), *, latest=False):
    if not projects:
        return []
    # Watch terminal transitions by exact run id, even if another run has already started.
    predicate = '' if latest else "AND (r.status IN ('running','reconciling') AND r.started_at < now()-interval '15 seconds' OR r.run_id=ANY(%s::uuid[]))"
    params = (list(projects),) if latest else (list(projects), list(watching))
    async with kernel.db.tx() as conn:
        return await all_rows(conn, f'''SELECT r.project_id,r.task_id,r.run_id,r.run_type,r.attempt,r.status,r.started_at,r.ended_at,
            t.state AS task_state FROM core.runs r LEFT JOIN core.tasks t ON t.task_id=r.task_id AND t.project_id=r.project_id
            WHERE r.project_id=ANY(%s) {predicate} ORDER BY r.created_at DESC {'LIMIT 5' if latest else ''}''', params)


async def detail_text(kernel, project, run_id):
    async with kernel.db.tx() as conn:
        rows = await all_rows(conn, 'SELECT project_id,run_id,attempt FROM core.runs WHERE project_id=%s AND run_id=%s', (project, run_id))
    if not rows:
        return '当前项目没有这个回合。'
    events = await asyncio.to_thread(trace_tail, kernel.settings.data_root, rows[0], 30)
    return '**最近可见活动 · 按发生顺序**\n' + ('\n'.join(f'{i}. {e}' for i, e in enumerate(events, 1)) or '暂无可展示事件')


async def describe(kernel, row, supervisor_channel):
    events = await asyncio.to_thread(trace_tail, kernel.settings.data_root, row)
    start, end = row['started_at'], row['ended_at']
    text = f"{ROLES.get(row['run_type'], 'Kernel')} · {STATES.get(row['status'], '状态未知')}"
    if start:
        text += f'\n开始 <t:{int(start.timestamp())}:T>'
    if end:
        text += f' · 结束 <t:{int(end.timestamp())}:T>'
    if start and not end:
        text += f' · <t:{int(start.timestamp())}:R>'
    if events and not end:
        text += '\n' + events[-1]
    if row['task_state'] == 'awaiting_user' and row.get('task_id'):
        item = cards.task_item(await kernel.card(row['project_id']), row['task_id'])
        if not item or cards.dependency(item):
            return text
        text += "\n" + i18n.t("gw.activity_action", channel=supervisor_channel)
    return text
