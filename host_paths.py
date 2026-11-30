"""Host paths: where the container's folders are on the server itself.

lustr only sees container paths (/media/...). The scripts File Cleanup writes (Settings -> File Cleanup)
run on the host, so they need the host's path for each container folder. You set these by hand: Docker
doesn't tell the container, and /proc/self/mountinfo only gives a hint (for an NFS share it names the
export on the NAS, not where the host mounted it).

Stored in the metadata table: [{"container": "/media", "host": "/mnt/videos"}, ...].
"""
import json
import os

KEY = 'host_paths'
_SKIP = ('/proc', '/sys', '/dev', '/etc/hosts', '/etc/hostname', '/etc/resolv.conf')


def _norm(p):
    p = str(p or '').strip().replace('\\', '/')
    while '//' in p:
        p = p.replace('//', '/')
    return p.rstrip('/') or ('/' if p.startswith('/') else '')


def get(conn):
    """-> [{container, host}] as saved (blank rows dropped)."""
    try:
        row = conn.execute('SELECT value FROM metadata WHERE key = ?', (KEY,)).fetchone()
        saved = json.loads(row[0]) if row and row[0] else []
    except Exception:
        saved = []
    out = []
    for m in saved if isinstance(saved, list) else []:
        c, h = _norm((m or {}).get('container')), _norm((m or {}).get('host'))
        if c and h:
            out.append({'container': c, 'host': h})
    return out


def save(conn, mappings):
    """Save the list (blank or relative rows are refused, the same container folder only once). -> get()"""
    clean, seen = [], set()
    for m in mappings or []:
        c, h = _norm((m or {}).get('container')), _norm((m or {}).get('host'))
        if not c and not h:
            continue
        if not c.startswith('/') or not h.startswith('/'):
            raise ValueError(f'Both paths must start with / ({c or "?"} -> {h or "?"})')
        if c in seen:
            raise ValueError(f'{c} is listed twice')
        seen.add(c)
        clean.append({'container': c, 'host': h})
    conn.execute('INSERT INTO metadata (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP) '
                 'ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP',
                 (KEY, json.dumps(clean)))
    conn.commit()
    return get(conn)


def to_host(path, mappings):
    """Container path -> host path (the longest matching container folder wins); None when unmapped."""
    p = _norm(path)
    best = None
    for m in mappings or []:
        c = m['container']
        if p == c or p.startswith(c.rstrip('/') + '/'):
            if best is None or len(c) > len(best['container']):
                best = m
    if best is None:
        return None
    rest = p[len(best['container']):].lstrip('/')
    return best['host'].rstrip('/') + ('/' + rest if rest else '') if best['host'] != '/' else '/' + rest


def _unescape(s):
    """mountinfo escapes spaces etc. as octal (\\040)."""
    out, i = '', 0
    while i < len(s):
        if s[i] == '\\' and len(s[i + 1:i + 4]) == 3 and s[i + 1:i + 4].isdigit():
            out += chr(int(s[i + 1:i + 4], 8))
            i += 4
        else:
            out += s[i]
            i += 1
    return out


def parse_mountinfo(text):
    """-> [{container, hint}] for the folders mounted into the container (not /, /proc, /sys, /dev ...)."""
    out = []
    for line in (text or '').splitlines():
        parts = line.split(' - ', 1)
        if len(parts) != 2:
            continue
        left, right = parts[0].split(), parts[1].split()
        if len(left) < 5 or len(right) < 2:
            continue
        root, point = _unescape(left[3]), _unescape(left[4])
        fstype, source = right[0], _unescape(right[1])
        if point == '/' or any(point == s or point.startswith(s + '/') for s in _SKIP):
            continue
        if fstype in ('proc', 'sysfs', 'tmpfs', 'devpts', 'mqueue', 'cgroup', 'cgroup2', 'overlay', 'shm'):
            continue
        if fstype.startswith('nfs') or fstype.startswith('cifs') or fstype.startswith('smb'):
            hint = f'{fstype} share {source}' + ('' if root == '/' else root) + ' (where is it mounted on the host?)'
        else:
            hint = root if root != '/' else ''
        out.append({'container': point, 'hint': hint})
    return out


def detected(extra=()):
    """The container's mounted folders with a hint each, plus `extra` folders (media roots, data folder)
    that lustr uses. The hint is a guess, shown next to the field, never saved for you."""
    try:
        with open('/proc/self/mountinfo', encoding='utf-8', errors='replace') as f:
            found = parse_mountinfo(f.read())
    except Exception:
        found = []
    by = {m['container']: m for m in found}
    for p in extra:
        p = _norm(p)
        if p and not any(p == c or p.startswith(c + '/') for c in by):
            by[p] = {'container': p, 'hint': ''}
    return sorted(by.values(), key=lambda m: m['container'])
