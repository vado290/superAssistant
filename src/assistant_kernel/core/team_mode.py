"""Operator entry point: python -m assistant_kernel.core.team_mode PROJECT drain|legacy|team."""
import argparse
import asyncio

from assistant_kernel.core.db import event, lock_project, one


async def switch(kernel, project, target):
    if target not in ('draining', 'legacy', 'team'):
        raise ValueError('Unknown dispatch mode')
    async with kernel.db.tx() as c:
        await lock_project(c, project)
        row = await one(c, 'SELECT dispatch_mode, holder, paused FROM core.pilot_threads WHERE project_id=%s FOR UPDATE', (project,))
        if not row:
            raise ValueError('Project has no team enrollment')
        old = row['dispatch_mode']
        if old == target:
            return old
        if target == 'legacy' and old != 'draining':
            raise ValueError('Drain the project first')
        if target != 'draining':
            busy = await one(c, '''SELECT run_id FROM core.runs WHERE project_id=%s AND
                (status IN ('running','reconciling') OR (status='queued' AND
                 (run_type='role_turn' OR input ?| ARRAY['stage_assignment','role_assignment','staffed_role']
                  OR (run_type='job' AND input->'spec'->>'type'='agent')))) LIMIT 1''', (project,))
            unsafe = await one(c, '''SELECT 1 FROM core.pilot_writers WHERE project_id=%s
                AND revoked AND released_at IS NULL LIMIT 1''', (project,))
            if row['holder'] or row['paused'] or busy or unsafe:
                raise ValueError('Project still has pending work or an unresolved writer handoff')
        await c.execute('UPDATE core.pilot_threads SET dispatch_mode=%s WHERE project_id=%s', (target, project))
        await event(c, project, 'team_dispatch_changed', previous=old, current=target)
        return target


def main():
    from assistant_kernel.config import KernelSettings
    from assistant_kernel.core.kernel import Kernel
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('project')
    parser.add_argument('action', choices=['drain', 'legacy', 'team'])
    args = parser.parse_args()
    print(asyncio.run(switch(Kernel(KernelSettings.from_environment()), args.project,
                             'draining' if args.action == 'drain' else args.action)))


if __name__ == '__main__':
    main()
