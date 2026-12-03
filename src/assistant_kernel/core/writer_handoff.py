"""Grant-bound native pilot writers. Files are only observed, never rolled back."""
import hashlib
import os
import stat
from pathlib import Path

from psycopg.types.json import Jsonb
from assistant_kernel.core.db import lock_project, one


def snapshot(root):
    """Hash ordinary files without following links; retain directory identity across handoff."""
    def fail(exc):
        raise exc
    root = Path(root)
    if root.resolve(strict=True) != root:
        raise ValueError('Workspace path changed')
    identity = root.stat()
    files = {}
    for base, dirs, names, fd in os.fwalk(root, onerror=fail, follow_symlinks=False):
        for name in dirs:
            if not stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                raise ValueError('Unexpected directory link in workspace')
        for name in names:
            flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
            with os.fdopen(os.open(name, flags, dir_fd=fd), 'rb') as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError('Expected ordinary unlinked workspace files')
                digest = hashlib.sha256()
                for chunk in iter(lambda: source.read(65536), b''):
                    digest.update(chunk)
                files[str((Path(base) / name).relative_to(root))] = digest.hexdigest()
    return {'identity': [identity.st_dev, identity.st_ino], 'files': files}


def process_domain():
    """A local process group can only be checked in its original boot and namespace."""
    try:
        return [Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                os.readlink('/proc/self/ns/pid'), os.readlink('/proc/self/ns/mnt')]
    except OSError:
        return None


def group_gone(pid):
    if not pid:
        return False
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return True
    return False


async def register(kernel, run, root):
    """Called before spawning. Previously managed roots always need a current write grant."""
    async with kernel.db.tx() as c:
        project = run['project_id']
        await lock_project(c, project)
        held = await kernel._held(c, run, require_live=True)
        binding = await one(c, '''SELECT generation FROM core.pilot_threads WHERE project_id=%s
            AND holder=%s AND holder_token=%s AND NOT paused''', (project, run['run_id'], run['claim_token']))
        if not binding or held['cancel_requested']:
            raise PermissionError('Writer claim is inactive')
        grants = await (await c.execute("""SELECT grant_id,policy_json,status FROM core.project_grants
            WHERE project_id=%s AND grant_kind='file'""", (project,))).fetchall()
        relevant = [g for g in grants if (p := Path(g['policy_json']['path'])) == root or p in root.parents or root in p.parents]
        if not relevant:
            return False  # Original isolated public working copy, outside managed grants.
        # Keep one exact, unambiguous authorization boundary for automatic handoffs.
        active = [g for g in relevant if g['status'] == 'active']
        if len(active) != 1 or Path(active[0]['policy_json']['path']) != root or active[0]['policy_json']['access'] != 'write':
            raise PermissionError('Workspace requires an active exact write grant')
        await c.execute('''INSERT INTO core.pilot_writers(run_id,project_id,generation,token,grant_id,root,baseline)
            VALUES (%s,%s,%s,%s,%s,%s,%s)''', (run['run_id'],project,binding['generation'],run['claim_token'],
            active[0]['grant_id'],str(root),Jsonb(dict(snapshot(root), process_domain=process_domain()))))
        return True


async def bind_process(kernel, run, pid, ticks):
    if ticks is None:
        raise ValueError('Cannot identify the writer process')
    async with kernel.db.tx() as c:
        await lock_project(c, run['project_id'])
        row = await one(c, '''UPDATE core.pilot_writers SET pgid=%s,start_ticks=%s
            WHERE run_id=%s AND token=%s AND pgid IS NULL RETURNING revoked''',
            (pid,ticks,run['run_id'],run['claim_token']))
        if not row:
            raise PermissionError('Writer process registration failed')
    if row['revoked']:
        raise PermissionError('Workspace was revoked during process startup')


async def recover_revoked(kernel, run_id):
    """Operator recovery for a recorded, revoked writer after dispatcher loss."""
    async with kernel.db.tx() as c:
        row = await one(c, 'SELECT run_id,project_id,token AS claim_token,pgid,baseline FROM core.pilot_writers WHERE run_id=%s AND revoked AND released_at IS NULL AND start_ticks IS NOT NULL', (run_id,))
    if not row or not row['baseline'].get('process_domain') or row['baseline']['process_domain'] != process_domain():
        return False
    return await settle(kernel, row, row['pgid'])


async def settle(kernel, run, pid):
    """Verify exit and compare files under the project lock."""
    if not group_gone(pid):
        return False
    async with kernel.db.tx() as c:
        project = run['project_id']
        await lock_project(c, project)
        row = await one(c, '''SELECT w.* FROM core.pilot_writers w JOIN core.pilot_threads b USING(project_id)
            JOIN core.runs r ON r.run_id=w.run_id WHERE w.run_id=%s AND w.project_id=%s AND w.token=%s
            AND b.paused AND b.holder=w.run_id AND b.holder_token=w.token AND b.generation=w.generation
            AND w.pgid=%s AND w.revoked AND w.released_at IS NULL AND r.status='cancelled' FOR UPDATE OF w,b''',
            (run['run_id'],project,run['claim_token'],pid))
        if not row:
            return False
        before = row['baseline']; after = snapshot(row['root'])
        changed = {p:{'before':before['files'].get(p),'after':after['files'].get(p)}
                   for p in sorted(before['files'].keys() | after['files'].keys())
                   if before['files'].get(p) != after['files'].get(p)}
        safe = before['identity'] == after['identity'] and not any(p in before['files'] for p in changed)
        await c.execute('''UPDATE core.pilot_writers SET evidence=%s,
            released_at=CASE WHEN %s THEN clock_timestamp() END WHERE run_id=%s''',
            (Jsonb({'group_exited':True,'pgid':pid,'changes':changed,'root_identity':after['identity']}),safe,run['run_id']))
        if safe:
            await c.execute('''UPDATE core.pilot_threads SET paused=false,holder=NULL,holder_token=NULL
                WHERE project_id=%s''',(project,))
        return safe


if __name__ == '__main__':
    import argparse
    import asyncio
    from uuid import UUID
    from assistant_kernel.config import KernelSettings
    from assistant_kernel.core.kernel import Kernel

    parser = argparse.ArgumentParser(description='Reconcile one revoked writer on its original host. Exit 0 only on handoff.')
    parser.add_argument('run_id', type=UUID)
    args = parser.parse_args()
    raise SystemExit(0 if asyncio.run(recover_revoked(Kernel(KernelSettings.from_environment()), args.run_id)) else 1)
