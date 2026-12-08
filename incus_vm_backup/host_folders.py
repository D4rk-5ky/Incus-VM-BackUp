"""Host folder support for incus_vm_backup.py: snapshots, archives and UID/GID shifting.

A "host folder" is an Incus disk device whose source is an absolute host directory
(for example a datastore bind-mounted into a container). Incus never exports its data,
so this module copies it with GNU tar, optionally from a short-lived ZFS or btrfs
snapshot so the instance only has to be stopped while the snapshot is taken.

Commands are passed in by the caller (`execute`) so they are printed and logged like
Incus commands, run without a shell, and get an empty standard input.
"""
import json
import os
import shutil
import stat
from pathlib import Path

SNAPSHOT_PREFIX = 'incus-vm-backup-'
BTRFS_SNAPSHOT_DIR = '.incus-vm-backup-snapshots'
TOOL_PATH = '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'


class FolderError(RuntimeError):
    """A host folder problem with a message written by this module."""


def tool(name):
    """Find a system tool also when cron/systemd give a short PATH (zfs and btrfs live in sbin)."""
    found = shutil.which(name, path=os.environ.get('PATH', '') + ':' + TOOL_PATH)
    if not found:
        raise FolderError(f'required command not found: {name}')
    return found


def _unescape(field):
    """Decode the octal escapes (\\040 for a space) used in /proc/self/mountinfo."""
    out, i = bytearray(), 0
    raw = field.encode('utf-8', 'surrogateescape')
    while i < len(raw):
        if raw[i:i + 1] == b'\\' and raw[i + 1:i + 4].isdigit():
            out.append(int(raw[i + 1:i + 4], 8)); i += 4
        else:
            out.append(raw[i]); i += 1
    return out.decode('utf-8', 'surrogateescape')


def mounts(mountinfo='/proc/self/mountinfo'):
    """List mounts as dicts with target, root, fstype and source."""
    result = []
    with open(mountinfo, encoding='utf-8', errors='surrogateescape') as handle:
        for line in handle:
            left, _, right = line.rstrip('\n').partition(' - ')
            fields, tail = left.split(' '), right.split(' ')
            if len(fields) < 5 or len(tail) < 2:
                continue
            result.append({'root': _unescape(fields[3]), 'target': _unescape(fields[4]),
                           'fstype': tail[0], 'source': _unescape(tail[1])})
    return result


def inside(path, parent):
    """True if path equals parent or lies below it (both absolute, normalized)."""
    path, parent = os.path.normpath(path), os.path.normpath(parent)
    return path == parent or path.startswith(parent.rstrip('/') + '/')


def mount_for(path, table=None):
    """The mount containing path (longest matching target; the last one wins for stacked mounts)."""
    best = None
    for entry in table if table is not None else mounts():
        if inside(path, entry['target']) and (best is None or len(entry['target']) >= len(best['target'])):
            best = entry
    if best is None:
        raise FolderError(f'no mount found for {path}')
    return best


def submounts(path, table=None):
    """Mount targets strictly below path; a snapshot of the folder's filesystem would not contain them."""
    return sorted({e['target'] for e in (table if table is not None else mounts())
                   if inside(e['target'], path) and os.path.normpath(e['target']) != os.path.normpath(path)})


def folder_facts(path):
    """Owner, group and mode of the folder itself, recorded for restore checks."""
    info = os.lstat(path)
    return {'uid': info.st_uid, 'gid': info.st_gid, 'mode': stat.S_IMODE(info.st_mode)}


def snapshot_plan(path, name, execute):
    """Describe how to snapshot the filesystem holding `path`, or return (None, reason).

    ZFS: snapshot the dataset and read from `<mountpoint>/.zfs/snapshot/<name>/<relative path>`.
    btrfs: snapshot the subvolume containing the folder, read-only, into
    `<mount target>/.incus-vm-backup-snapshots/<name>`.
    """
    table = mounts()
    nested = submounts(path, table)
    if nested:
        return None, f'other filesystems are mounted below it ({", ".join(nested)})'
    mount = mount_for(path, table)
    relative = os.path.relpath(path, mount['target'])
    if mount['fstype'] in ('zfs', 'fuse.zfs'):
        dataset = mount['source']
        if '@' in dataset or not dataset:
            return None, f'unexpected ZFS source {dataset!r}'
        return {'kind': 'zfs', 'dataset': dataset, 'name': name, 'snapshot': f'{dataset}@{name}',
                'read_path': os.path.normpath(os.path.join(mount['target'], '.zfs', 'snapshot', name, relative))}, ''
    if mount['fstype'] == 'btrfs':
        subvolume = Path(path)
        while subvolume.stat().st_ino != 256:  # 256 is the root inode of every btrfs subvolume.
            if os.path.normpath(subvolume) == os.path.normpath(mount['target']) or subvolume.parent == subvolume:
                return None, 'btrfs subvolume of the folder not found'
            subvolume = subvolume.parent
        location = os.path.join(mount['target'], BTRFS_SNAPSHOT_DIR, name)
        if inside(location, path):
            return None, 'the snapshot would have to be stored inside the folder itself'
        btrfs = tool('btrfs')
        own = execute([btrfs, 'subvolume', 'show', str(subvolume)], capture=True).splitlines()[0].strip()
        prefix = '' if own == '/' else own.rstrip('/') + '/'
        folder_rel = os.path.normpath(os.path.relpath(path, subvolume))
        for line in execute([btrfs, 'subvolume', 'list', '-o', str(subvolume)], capture=True).splitlines():
            child = line.split(' path ', 1)[-1].strip()
            child_rel = child[len(prefix):] if child.startswith(prefix) else child
            if folder_rel == '.' or inside(child_rel, folder_rel):
                return None, f'it contains a nested btrfs subvolume ({child}), which a snapshot leaves empty'
        return {'kind': 'btrfs', 'subvolume': str(subvolume), 'name': name, 'location': location,
                'read_path': os.path.normpath(os.path.join(location, os.path.relpath(path, subvolume)))}, ''
    return None, f'its filesystem ({mount["fstype"]}) has no snapshot support in this utility'


def create_snapshot(plan, execute):
    if plan['kind'] == 'zfs':
        execute([tool('zfs'), 'snapshot', plan['snapshot']])
    else:
        os.makedirs(os.path.dirname(plan['location']), mode=0o700, exist_ok=True)
        execute([tool('btrfs'), 'subvolume', 'snapshot', '-r', plan['subvolume'], plan['location']])


def destroy_snapshot(plan, execute):
    """Remove exactly the snapshot this run created; nothing else."""
    if not plan['name'].startswith(SNAPSHOT_PREFIX):
        raise FolderError(f'refusing to remove unexpected snapshot {plan["name"]!r}')
    if plan['kind'] == 'zfs':
        execute([tool('zfs'), 'destroy', plan['snapshot']])
    else:
        execute([tool('btrfs'), 'subvolume', 'delete', plan['location']])
        try:
            os.rmdir(os.path.dirname(plan['location']))  # Only if empty.
        except OSError:
            pass


def removal_command(plan):
    if plan['kind'] == 'zfs':
        return f"zfs destroy {plan['snapshot']}"
    return f"btrfs subvolume delete {plan['location']}"


def require_gnu_tar(execute):
    path = tool('tar')
    if 'GNU tar' not in execute([path, '--version'], capture=True):
        raise FolderError('host folder archives require GNU tar')
    return path


TAR_OPTIONS = ['--numeric-owner', '--acls', '--xattrs', '--xattrs-include=*', '--sparse']


def archive_folder(source, archive, execute):
    """Uncompressed GNU tar of the folder contents with numeric owners, ACLs and xattrs."""
    tar = require_gnu_tar(execute)
    execute([tar, '--create', f'--file={archive}', *TAR_OPTIONS, '--one-file-system',
             f'--directory={source}', '.'])


def extract_folder(archive, target, execute):
    tar = require_gnu_tar(execute)
    execute([tar, '--extract', f'--file={archive}', *TAR_OPTIONS, '--same-owner', '--same-permissions',
             f'--directory={target}'])


def parse_idmap(text):
    """Parse an Incus volatile idmap JSON list; empty or missing means no mapping (privileged/VM)."""
    if not text:
        return []
    entries = json.loads(text) if isinstance(text, str) else text
    result = []
    for e in entries:
        result.append({'uid': bool(e.get('Isuid')), 'gid': bool(e.get('Isgid')), 'host': int(e['Hostid']),
                       'ns': int(e['Nsid']), 'range': int(e['Maprange'])})
    return result


def instance_idmap(config):
    """The ID map in effect for an instance's files: current (running), last used, or next."""
    for key in ('volatile.idmap.current', 'volatile.last_state.idmap', 'volatile.idmap.next'):
        entries = parse_idmap((config or {}).get(key))
        if entries:
            return entries
    return []


def _translate(value, kind, old, new):
    """Host ID under `old` -> host ID under `new`, or None if `value` is outside the old map."""
    for e in old:
        if e[kind] and e['host'] <= value < e['host'] + e['range']:
            inner = value - e['host'] + e['ns']
            for n in new:
                if n[kind] and n['ns'] <= inner < n['ns'] + n['range']:
                    return inner - n['ns'] + n['host']
            return None
    return None


def shift_tree(root, old, new):
    """Re-own every entry below root from the old instance ID map to the new one.

    IDs outside the old map are left unchanged and counted. Set-user/group-ID bits, which
    the kernel clears on chown, are restored. POSIX ACL entries naming specific users or
    groups are not rewritten.
    """
    changed = unmapped = 0

    def fix(path, info):
        nonlocal changed, unmapped
        uid = _translate(info.st_uid, 'uid', old, new)
        gid = _translate(info.st_gid, 'gid', old, new)
        unmapped += (uid is None) + (gid is None)
        uid = info.st_uid if uid is None else uid
        gid = info.st_gid if gid is None else gid
        if (uid, gid) != (info.st_uid, info.st_gid):
            os.lchown(path, uid, gid)
            changed += 1
            if not stat.S_ISLNK(info.st_mode) and info.st_mode & (stat.S_ISUID | stat.S_ISGID):
                os.chmod(path, stat.S_IMODE(info.st_mode))

    fix(root, os.lstat(root))
    stack = [root]
    while stack:
        with os.scandir(stack.pop()) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                fix(entry.path, info)
                if stat.S_ISDIR(info.st_mode):
                    stack.append(entry.path)
    return changed, unmapped


def translate_owner(owner, old, new):
    """Expected (uid, gid) of a recorded folder owner after shifting; unchanged if unmapped."""
    uid = _translate(owner['uid'], 'uid', old, new)
    gid = _translate(owner['gid'], 'gid', old, new)
    return (owner['uid'] if uid is None else uid, owner['gid'] if gid is None else gid)
