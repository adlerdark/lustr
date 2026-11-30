"""File Cleanup (Settings -> File Cleanup): files you marked to delete (duplicates of a merged video) or to
move to another library / folder, and the host scripts that do it.

lustr never deletes or moves your files itself (the media folders are usually mounted read-only). You
mark them here, lustr writes a bash script for the host (data/scripts/), you run it, and the next scan
sees what happened: a moved file keeps its video (metadata, play history, markers), a deleted duplicate
just leaves its video - neither shows up in File Changes Review. Writing a script changes no marks.

file_plans: one row per marked file.
  path           the file (container path, a file_versions.path)
  video_id       its video when it was marked
  action         'delete' | 'move'
  target_folder  move: the folder it goes to (container path, inside a library's folder)
  expected_size  bytes when it was marked: the script leaves the file alone if its size changed since
"""
import os
import shlex
from datetime import datetime

import host_paths

SUB_EXTS = ('.srt', '.ass', '.ssa', '.vtt', '.sub', '.idx')
SCRIPTS_SUBDIR = 'scripts'


# ---------------------------------------------------------------------------
# schema
# ---------------------------------------------------------------------------
def ensure_schema(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS file_plans (
                        path TEXT PRIMARY KEY,
                        video_id TEXT,
                        action TEXT NOT NULL,
                        target_folder TEXT,
                        expected_size INTEGER,
                        created_at TEXT,
                        note TEXT)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_file_plans_action ON file_plans(action)')
    conn.commit()


def _norm(p):
    return os.path.normpath(p) if p else p


def _now():
    return datetime.now().isoformat(timespec='seconds')


def _size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return None


def _live_files(conn, video_id):
    return [dict(zip(('path', 'is_preferred', 'part'), r)) for r in conn.execute(
        'SELECT path, is_preferred, part FROM file_versions WHERE video_id = ? AND deleted_at IS NULL', (video_id,))]


def plans(conn, action=None):
    ensure_schema(conn)
    sql, args = 'SELECT path, video_id, action, target_folder, expected_size, created_at, note FROM file_plans', ()
    if action:
        sql, args = sql + ' WHERE action = ?', (action,)
    cols = ('path', 'video_id', 'action', 'target_folder', 'expected_size', 'created_at', 'note')
    return [dict(zip(cols, r)) for r in conn.execute(sql + ' ORDER BY path', args)]


def plan_map(conn):
    return {p['path']: p for p in plans(conn)}


# ---------------------------------------------------------------------------
# marking
# ---------------------------------------------------------------------------
def mark_delete(conn, paths):
    """Mark copies of a merged video as duplicates (to delete). A video always keeps one file that isn't
    marked, its primary file can't be marked, and the parts of a multi-part video aren't copies."""
    ensure_schema(conn)
    paths = [_norm(p) for p in paths or []]
    rows = {}
    for p in paths:
        r = conn.execute('SELECT video_id, is_preferred, part FROM file_versions WHERE path = ? AND deleted_at IS NULL',
                         (p,)).fetchone()
        if not r:
            raise ValueError(f'Not in your library: {p}')
        rows[p] = r
    marked = {r[0] for r in conn.execute("SELECT path FROM file_plans WHERE action = 'delete'")}
    for vid in {r[0] for r in rows.values()}:
        files = _live_files(conn, vid)
        if len(files) < 2:
            raise ValueError('Only a video with more than one file has duplicates to delete')
        keep = [f for f in files if f['path'] not in marked and f['path'] not in rows]
        if not keep:
            raise ValueError('At least one of the files has to stay')
    for p, r in rows.items():
        if r[2] is not None:
            raise ValueError(f"{os.path.basename(p)} is a part of a multi-part video, not a duplicate")
        if r[1]:
            raise ValueError(f"The primary file can't be marked as a duplicate: {os.path.basename(p)}")
    now = _now()
    for p, r in rows.items():
        conn.execute('INSERT INTO file_plans (path, video_id, action, target_folder, expected_size, created_at) '
                     "VALUES (?, ?, 'delete', NULL, ?, ?) ON CONFLICT(path) DO UPDATE SET action = 'delete', "
                     'video_id = excluded.video_id, target_folder = NULL, expected_size = excluded.expected_size, '
                     'created_at = excluded.created_at', (p, r[0], _size(p), now))
    conn.commit()
    return len(rows)


def mark_move(conn, paths, target_folder=None):
    """Mark files to move (the folder can be chosen later, in Files to move)."""
    ensure_schema(conn)
    n = 0
    now = _now()
    for p in [_norm(p) for p in paths or []]:
        r = conn.execute('SELECT video_id FROM file_versions WHERE path = ? AND deleted_at IS NULL', (p,)).fetchone()
        if not r:
            raise ValueError(f'Not in your library: {p}')
        old = conn.execute('SELECT action, target_folder FROM file_plans WHERE path = ?', (p,)).fetchone()
        folder = _norm(target_folder) if target_folder else (old[1] if old and old[0] == 'move' else None)
        conn.execute('INSERT INTO file_plans (path, video_id, action, target_folder, expected_size, created_at) '
                     "VALUES (?, ?, 'move', ?, ?, ?) ON CONFLICT(path) DO UPDATE SET action = 'move', "
                     'video_id = excluded.video_id, target_folder = excluded.target_folder, '
                     'expected_size = excluded.expected_size, created_at = excluded.created_at',
                     (p, r[0], folder, _size(p), now))
        n += 1
    conn.commit()
    return n


def unmark(conn, paths, action=None):
    ensure_schema(conn)
    n = 0
    for p in [_norm(p) for p in paths or []]:
        if action:
            n += conn.execute('DELETE FROM file_plans WHERE path = ? AND action = ?', (p, action)).rowcount
        else:
            n += conn.execute('DELETE FROM file_plans WHERE path = ?', (p,)).rowcount
    conn.commit()
    return n


def folder_library(folder, roots):
    """The library a (target) folder is in: one of its folders or anything under one. None if neither."""
    f = (folder or '').replace('\\', '/').rstrip('/')
    for root, name in roots:
        if f == root or f.startswith(root + '/'):
            return name
    return None


def root_of(path, roots, folder=False):
    """-> (library folder, library) holding a file (or, folder=True, a folder)."""
    p = (path or '').replace('\\', '/').rstrip('/')
    for root, name in roots:
        if p.startswith(root + '/') or (folder and p == root):
            return root, name
    return None, None


def set_target(conn, paths, folder, roots):
    """Where these files go: a folder inside one of the libraries' folders (it needn't exist yet)."""
    ensure_schema(conn)
    folder = _norm(folder)
    if not folder or not folder.startswith('/') or '/../' in folder + '/':
        raise ValueError('Pick a folder')
    if not folder_library(folder, roots):
        raise ValueError(f"{folder} isn't inside any library's folders")
    n = 0
    for p in [_norm(p) for p in paths or []]:
        n += conn.execute("UPDATE file_plans SET target_folder = ? WHERE path = ? AND action = 'move'", (folder, p)).rowcount
    conn.commit()
    return n


# ---------------------------------------------------------------------------
# listing
# ---------------------------------------------------------------------------
_FILE_COLS = ('path', 'video_id', 'filename', 'is_preferred', 'part', 'resolution', 'codec', 'length',
              'length_seconds', 'total_bitrate', 'file_size', 'library', 'date_modified', 'added_at')


def merged(conn, roots, mappings, library=None, q=None, show='all', offset=0, limit=200):
    """Videos with more than one copy (the parts of a multi-part video count as one), with their files and marks.
    show: 'all' | 'marked' (has a duplicate marked) | 'unmarked' (none marked yet)
    Only the page asked for is checked on disk (size, still there): that's slow over a network share."""
    ensure_schema(conn)
    fcols = {r[1] for r in conn.execute('PRAGMA table_info(file_versions)')}
    cols = [f'fv.{c}' if c in fcols else f'NULL AS {c}' for c in _FILE_COLS]
    # a multi-part video's parts are one copy of it, not several: such a video is only listed when
    # something else was merged into it as well
    copies = ('SUM(part IS NULL) + MAX(part IS NOT NULL)' if 'part' in fcols else 'COUNT(*)')
    rows = conn.execute(
        f'SELECT {", ".join(cols)}, v.title, v.library, v.favorite FROM file_versions fv JOIN videos v ON v.video_id = fv.video_id '
        'WHERE fv.deleted_at IS NULL AND fv.video_id IN (SELECT video_id FROM file_versions WHERE deleted_at IS NULL '
        f'GROUP BY video_id HAVING {copies} > 1) ORDER BY fv.is_preferred DESC, fv.part, fv.path').fetchall()
    by = {}
    n = len(_FILE_COLS)
    for r in rows:
        f = dict(zip(_FILE_COLS, r[:n]))
        v = by.setdefault(f['video_id'], {'video_id': f['video_id'], 'title': r[n], 'library': r[n + 1],
                                          'favorite': bool(r[n + 2]), 'files': []})
        v['files'].append(f)
    pm = plan_map(conn)
    needle = (q or '').strip().lower()
    out = []
    for v in by.values():
        files = v['files']
        for f in files:
            f['library'] = f['library'] or root_of(f['path'], roots)[1]
        if library and library != 'All Videos' and v['library'] != library and not any(f['library'] == library for f in files):
            continue
        if not v['title']:
            v['title'] = os.path.splitext(files[0]['filename'])[0]
        if needle and needle not in v['title'].lower() and not any(needle in f['path'].lower() for f in files):
            continue
        v['marked'] = sum(1 for f in files if (pm.get(f['path']) or {}).get('action') == 'delete')
        if (show == 'marked' and not v['marked']) or (show == 'unmarked' and v['marked']):
            continue
        v['multipart'] = any(f['part'] is not None for f in files)
        out.append(v)
    out.sort(key=lambda v: v['title'].lower())
    page = out[offset:offset + limit]
    for v in page:
        for f in v['files']:
            f['host_path'] = host_paths.to_host(f['path'], mappings)
            f['bytes'] = _size(f['path'])
            f['exists'] = f['bytes'] is not None
            plan = pm.get(f['path'])
            f['mark'] = plan['action'] if plan else None
            f['target_folder'] = plan['target_folder'] if plan else None
    return {'total': len(out), 'items': page,
            'marked_files': sum(1 for p in pm.values() if p['action'] == 'delete')}


def moves(conn, roots, mappings):
    """The files marked to move, with where they're going and what's in the way."""
    ensure_schema(conn)
    out = []
    for p in plans(conn, 'move'):
        r = conn.execute('SELECT fv.filename, fv.video_id, v.title, fv.file_size, fv.resolution, fv.codec, fv.length, '
                         'fv.is_preferred, fv.deleted_at FROM file_versions fv LEFT JOIN videos v ON v.video_id = fv.video_id '
                         'WHERE fv.path = ?', (p['path'],)).fetchone()
        filename = r[0] if r else os.path.basename(p['path'])
        src_root, src_lib = root_of(p['path'], roots)
        target = os.path.join(p['target_folder'], filename) if p['target_folder'] else None
        status = 'ready'
        if not r:
            status = 'gone'
        elif not os.path.exists(p['path']):
            status = 'moved' if target and os.path.exists(target) else 'missing'
        elif not p['target_folder']:
            status = 'no_target'
        elif os.path.normpath(p['target_folder']) == os.path.dirname(p['path']):
            status = 'same_folder'
        elif os.path.exists(target):
            status = 'target_exists'
        out.append({**p, 'filename': filename, 'title': (r[2] if r else None) or os.path.splitext(filename)[0],
                    'video_id': (r[1] if r else p['video_id']), 'file_size': r[3] if r else None,
                    'resolution': r[4] if r else None, 'codec': r[5] if r else None, 'length': r[6] if r else None,
                    'is_preferred': bool(r[7]) if r else False, 'library': src_lib,
                    'target_library': folder_library(p['target_folder'], roots) if p['target_folder'] else None,
                    'target_path': target, 'status': status,
                    'host_path': host_paths.to_host(p['path'], mappings),
                    'host_target': host_paths.to_host(target, mappings) if target else None})
    return out


def deletes(conn, roots, mappings):
    ensure_schema(conn)
    out = []
    for p in plans(conn, 'delete'):
        r = conn.execute('SELECT fv.filename, v.title, fv.file_size, fv.resolution, fv.codec, fv.length FROM file_versions fv '
                         'LEFT JOIN videos v ON v.video_id = fv.video_id WHERE fv.path = ?', (p['path'],)).fetchone()
        filename = r[0] if r else os.path.basename(p['path'])
        out.append({**p, 'filename': filename, 'title': (r[1] if r else None) or os.path.splitext(filename)[0],
                    'file_size': r[2] if r else None, 'resolution': r[3] if r else None, 'codec': r[4] if r else None,
                    'length': r[5] if r else None, 'library': root_of(p['path'], roots)[1],
                    'status': 'ready' if os.path.exists(p['path']) else 'missing',
                    'host_path': host_paths.to_host(p['path'], mappings)})
    return out


def sidecars(path, leaving=()):
    """Subtitle files that belong to this video file (same name: 'Movie.srt', 'Movie.en.srt') and go
    with it - unless another video file with the same name stays in the folder (it uses them too)."""
    folder, name = os.path.split(path)
    stem = os.path.splitext(name)[0]
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    leaving = {os.path.basename(p) for p in leaving} | {name}
    from config import VIDEO_EXTENSIONS
    if any(os.path.splitext(n)[0] == stem and os.path.splitext(n)[1].lower() in VIDEO_EXTENSIONS and n not in leaving
           for n in names):
        return []
    out = []
    for n in sorted(names):
        base, ext = os.path.splitext(n)
        if ext.lower() in SUB_EXTS and (base == stem or base.startswith(stem + '.')):
            out.append(os.path.join(folder, n))
    return out


def affected_folders(conn, roots, action):
    """The folders to rescan after a script ran: only the ones holding the marked files (and, for
    moves, the folders they go to) - not the rest of their libraries. A folder inside another one on
    the list is left out (scanning the outer one covers it); a target folder that doesn't exist yet
    (the script hasn't run) is left out too."""
    want = {}
    for p in plans(conn, action):
        folders = [os.path.dirname(p['path'])]
        if action == 'move' and p['target_folder']:
            folders.append(p['target_folder'])
        for f in folders:
            f = os.path.normpath(f)
            lib = root_of(f, roots, folder=True)[1]
            if lib and os.path.isdir(f):
                want.setdefault(f, lib)
    out = []
    for f in sorted(want):
        if any(f.startswith(o.rstrip('/') + '/') and want[o] == want[f] for o in want):
            continue
        out.append({'library': want[f], 'folder': f})
    return out


# ---------------------------------------------------------------------------
# scripts
# ---------------------------------------------------------------------------
def preview(conn, action, roots, mappings, data_dir):
    """What a script would do, and anything that stops it being written.
    -> {items: [{path, host_path, size, target_host, sidecars: [host...]}], problems: [...], skipped: [...]}"""
    items, problems, skipped = [], [], []
    rows = deletes(conn, roots, mappings) if action == 'delete' else moves(conn, roots, mappings)
    if host_paths.to_host(data_dir, mappings) is None:
        problems.append(f'The data folder ({data_dir}) has no host path, so lustr can\'t tell you where the script is. '
                        'Add it in Host paths.')
    leaving_by_dir = {}
    for r in rows:
        leaving_by_dir.setdefault(os.path.dirname(r['path']), []).append(r['path'])
    for r in rows:
        if action == 'move' and r['status'] != 'ready':
            skipped.append({'path': r['path'], 'reason': {
                'no_target': 'no folder chosen', 'same_folder': 'already in that folder',
                'target_exists': 'a file with that name is already there', 'missing': 'not found',
                'moved': 'already moved (rescan to finish)', 'gone': 'no longer in the library'}.get(r['status'], r['status'])})
            continue
        if action == 'delete' and r['status'] != 'ready':
            skipped.append({'path': r['path'], 'reason': 'not found (already deleted? rescan to finish)'})
            continue
        if not r['host_path']:
            problems.append(f'No host path for {r["path"]}')
            continue
        if action == 'move' and not r['host_target']:
            problems.append(f'No host path for {r["target_folder"]}')
            continue
        subs = sidecars(r['path'], leaving_by_dir.get(os.path.dirname(r['path']), ()))
        items.append({'path': r['path'], 'title': r['title'], 'host_path': r['host_path'],
                      'size': r['expected_size'] if r['expected_size'] is not None else _size(r['path']),
                      'target_folder': r.get('target_folder'), 'target_library': r.get('target_library'),
                      'target_host': host_paths.to_host(r['target_folder'], mappings) if action == 'move' else None,
                      'sidecars': [host_paths.to_host(s, mappings) for s in subs if host_paths.to_host(s, mappings)]})
    return {'action': action, 'items': items, 'problems': problems, 'skipped': skipped,
            'total_bytes': sum(i['size'] or 0 for i in items)}


def _human(n):
    n = float(n or 0)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024 or unit == 'TB':
            return f'{n:.0f} {unit}' if unit == 'B' else f'{n:.2f} {unit}'
        n /= 1024


_HELPERS = r'''
OK=0; SKIPPED=0; FAILED=0
size_of() { stat -c %s -- "$1" 2>/dev/null || echo "?"; }

# check FILE EXPECTED_SIZE -> 0 when it's there and unchanged since it was marked
check() {
    if [ ! -f "$1" ]; then
        echo "SKIP    not found: $1"; SKIPPED=$((SKIPPED + 1)); return 1
    fi
    if [ -n "$2" ]; then
        local have; have=$(size_of "$1")
        if [ "$have" != "$2" ]; then
            echo "SKIP    size is $have bytes, lustr saw $2 when it was marked (changed since?): $1"
            SKIPPED=$((SKIPPED + 1)); return 1
        fi
    fi
    return 0
}
'''

_DELETE_FN = r'''
# delete FILE EXPECTED_SIZE [SUBTITLE...]
delete() {
    local f="$1" want="$2"; shift 2
    check "$f" "$want" || return 0
    if [ "$DRY" = 1 ]; then
        echo "WOULD DELETE  $f"
        for s in "$@"; do [ -e "$s" ] && echo "WOULD DELETE  $s  (subtitles)"; done
        OK=$((OK + 1)); return 0
    fi
    if rm -v -- "$f"; then
        OK=$((OK + 1))
        for s in "$@"; do [ -e "$s" ] && { rm -v -- "$s" || echo "WARNING could not delete subtitles: $s"; }; done
    else
        echo "FAILED  could not delete: $f"; FAILED=$((FAILED + 1))
    fi
}
'''

_MOVE_FN = r'''
# move FILE EXPECTED_SIZE TARGET_FOLDER [SUBTITLE...]
move() {
    local f="$1" want="$2" dir="$3"; shift 3
    local dst="$dir/$(basename -- "$f")"
    check "$f" "$want" || return 0
    if [ -e "$dst" ]; then
        echo "SKIP    already a file at the target (nothing overwritten): $dst"; SKIPPED=$((SKIPPED + 1)); return 0
    fi
    if [ "$DRY" = 1 ]; then
        echo "WOULD MOVE    $f"
        echo "          ->  $dst"
        for s in "$@"; do [ -e "$s" ] && echo "WOULD MOVE    $s  (subtitles)"; done
        OK=$((OK + 1)); return 0
    fi
    if ! mkdir -p -- "$dir"; then
        echo "FAILED  could not create folder: $dir"; FAILED=$((FAILED + 1)); return 0
    fi
    if mv -nv -- "$f" "$dst" && [ -e "$dst" ] && [ ! -e "$f" ]; then
        OK=$((OK + 1))
        for s in "$@"; do
            [ -e "$s" ] || continue
            local sd="$dir/$(basename -- "$s")"
            if [ -e "$sd" ]; then echo "WARNING subtitles already at the target, left in place: $s"
            else mv -nv -- "$s" "$sd" || echo "WARNING could not move subtitles: $s"; fi
        done
    else
        echo "FAILED  could not move: $f"; FAILED=$((FAILED + 1))
    fi
}
'''


def build_script(action, items, log_host, version='', now=None):
    """The bash script for a preview()'s items. Pure text: no files are touched here."""
    now = now or datetime.now()
    q = shlex.quote
    what = 'delete duplicate files' if action == 'delete' else 'move files to other libraries / folders'
    total = sum(i.get('size') or 0 for i in items)
    lines = [
        '#!/usr/bin/env bash',
        f'# lustr {version} - {what}'.replace('  ', ' '),
        f'# Written {now.strftime("%Y-%m-%d %H:%M:%S")}: {len(items)} file{"s" if len(items) != 1 else ""}, {_human(total)}.',
        '#',
        '# Run it on the server (the host), as a user who may change these folders:',
        '#     bash <this file> --dry-run     shows what it would do, changes nothing',
        '#     bash <this file>               does it',
        '# Every file is checked first: it must still be there with the size lustr saw when you marked it,',
        '# otherwise it is left alone. ' + ('Nothing at the target is ever overwritten. ' if action == 'move' else '')
        + 'Everything is shown here and written to the log:',
        f'#     {log_host}',
        '# Then rescan in lustr (Settings -> File Cleanup -> Rescan) and the library catches up.',
        '',
        'set -u',
        'DRY=0',
        'case "${1:-}" in --dry-run|-n) DRY=1 ;; "") ;; *) echo "usage: bash $0 [--dry-run]"; exit 2 ;; esac',
        f'LOG={q(log_host)}',
        # lustr runs as root in its container, so the folder may not be writable for the user running this
        'if ! { [ -w "$LOG" ] || { [ ! -e "$LOG" ] && [ -w "$(dirname "$LOG")" ]; }; }; then',
        '  ALT="${TMPDIR:-/tmp}/$(basename "$LOG")"',
        '  echo "lustr: no permission to write $LOG - logging to $ALT instead" >&2',
        '  LOG="$ALT"',
        'fi',
        'exec > >(tee -a "$LOG") 2>&1',
        'echo "=== lustr: ' + what + ' - started $(date \'+%Y-%m-%d %H:%M:%S\')$([ "$DRY" = 1 ] && echo \' (dry run: nothing is changed)\')"',
        f'echo "=== {len(items)} file(s), {_human(total)}; log: $LOG"',
        _HELPERS.strip('\n'),
        (_DELETE_FN if action == 'delete' else _MOVE_FN).strip('\n'),
        '',
    ]
    for i in items:
        subs = ' '.join(q(s) for s in i.get('sidecars') or [])
        size = '' if i.get('size') is None else str(int(i['size']))
        if action == 'delete':
            lines.append(f'delete {q(i["host_path"])} {q(size)}' + (f' {subs}' if subs else ''))
        else:
            lines.append(f'move {q(i["host_path"])} {q(size)} {q(i["target_host"])}' + (f' {subs}' if subs else ''))
    verb = 'deleted' if action == 'delete' else 'moved'
    lines += [
        '',
        f'echo "=== finished $(date \'+%Y-%m-%d %H:%M:%S\'): $OK {verb}$([ "$DRY" = 1 ] && echo \' (would be)\'), '
        '$SKIPPED skipped, $FAILED failed"',
        '[ "$FAILED" = 0 ] || exit 1',
        '',
    ]
    return '\n'.join(lines)


def write_script(conn, action, roots, mappings, data_dir, version='', now=None):
    """Write the script into data/scripts. Marks stay as they are.
    -> {name, path (container), host_path, log_host, count, skipped} or raises ValueError (problems)"""
    pv = preview(conn, action, roots, mappings, data_dir)
    if pv['problems']:
        raise ValueError('\n'.join(pv['problems']))
    if not pv['items']:
        raise ValueError('Nothing to do: ' + (', '.join(sorted({s['reason'] for s in pv['skipped']})) or 'no files are marked'))
    now = now or datetime.now()
    folder = os.path.join(data_dir, SCRIPTS_SUBDIR)
    os.makedirs(folder, exist_ok=True)
    name = f'lustr-{action}-{now.strftime("%Y%m%d-%H%M%S")}.sh'
    path = os.path.join(folder, name)
    host = host_paths.to_host(path, mappings)
    log_host = host[:-3] + '.log'
    text = build_script(action, pv['items'], log_host, version, now)
    with open(path, 'w', encoding='utf-8', newline='\n') as f:
        f.write(text)
    os.chmod(path, 0o755)
    try:                                   # lustr usually runs as root: let whoever runs the script write the log
        log = path[:-3] + '.log'
        open(log, 'a').close()
        os.chmod(log, 0o666)
    except OSError:
        pass
    return {'name': name, 'path': path, 'host_path': host, 'log_host': log_host,
            'count': len(pv['items']), 'skipped': pv['skipped'], 'total_bytes': pv['total_bytes']}


def list_scripts(data_dir, mappings):
    folder = os.path.join(data_dir, SCRIPTS_SUBDIR)
    out = []
    try:
        names = os.listdir(folder)
    except OSError:
        return out
    for n in sorted(names, reverse=True):
        if n.startswith('lustr-') and n.endswith('.sh'):
            p = os.path.join(folder, n)
            log = p[:-3] + '.log'
            out.append({'name': n, 'host_path': host_paths.to_host(p, mappings),
                        'written': datetime.fromtimestamp(os.path.getmtime(p)).isoformat(timespec='seconds'),
                        'ran': os.path.exists(log)})
    return out[:20]


# ---------------------------------------------------------------------------
# scans: finish what the scripts did
# ---------------------------------------------------------------------------
def _drop_video_if_empty(conn, vid):
    if conn.execute('SELECT 1 FROM file_versions WHERE video_id = ?', (vid,)).fetchone():
        return
    for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'video_%_junction'").fetchall():
        conn.execute(f'DELETE FROM {t} WHERE video_id = ?', (vid,))
    conn.execute('DELETE FROM videos WHERE video_id = ?', (vid,))


def _ensure_preferred(conn, vid):
    files = _live_files(conn, vid)
    if files and not any(f['is_preferred'] for f in files):
        conn.execute('UPDATE file_versions SET is_preferred = 1 WHERE path = ?', (sorted(f['path'] for f in files)[0],))


def _relabel(conn, vid):
    """The video's library follows its primary file."""
    r = conn.execute('SELECT library FROM file_versions WHERE video_id = ? AND is_preferred = 1 AND deleted_at IS NULL '
                     'AND library IS NOT NULL', (vid,)).fetchone()
    if r and r[0]:
        conn.execute('UPDATE videos SET library = ? WHERE video_id = ?', (r[0], vid))


_FOLLOW = (('clips', 'source_path'), ('chapter_checks', 'path'), ('file_fingerprints', 'path'), ('media_kind', 'path'))


def follow_path(conn, src, dst):
    """A video file now at dst instead of src: what's kept per file (clips, fingerprints, chapters read, Images/Videos
    choice) follows it. File Cleanup's moves, the scan's own move detection and a File Changes merge all use this."""
    for table, col in _FOLLOW:
        try:
            conn.execute(f'UPDATE OR IGNORE {table} SET {col} = ? WHERE {col} = ?', (dst, src))
        except Exception:
            pass                                      # no such table (yet)


def apply_pending(conn, library_of, on_moved=None):
    """Run at the start of every scan, before the folders are walked. For each marked file that is gone:
      move   - found at its target: the same file_versions row takes the new path (the video, its
               metadata, play history and markers stay), so the scan doesn't see a new video there
      delete - its row is removed (the video keeps its other files); no File Changes flag
    Files still where they were keep their mark. library_of(path) -> library name.
    -> {'moved': n, 'deleted': n}"""
    import db_maintenance as dm
    ensure_schema(conn)
    done = {'moved': 0, 'deleted': 0}
    for p in plans(conn):
        src = p['path']
        if os.path.exists(src):
            continue
        row = conn.execute('SELECT video_id, filename, is_preferred FROM file_versions WHERE path = ?', (src,)).fetchone()
        if not row:                                   # gone from the library some other way
            conn.execute('DELETE FROM file_plans WHERE path = ?', (src,))
            continue
        vid = row[0]
        if p['action'] == 'delete':
            others = [f for f in _live_files(conn, vid) if f['path'] != src and os.path.exists(f['path'])]
            if not others:                            # its last file: leave it to the usual deleted-file handling
                continue
            conn.execute('DELETE FROM file_versions WHERE path = ?', (src,))
            dm.forget_path(conn, src)
            _ensure_preferred(conn, vid)
            _relabel(conn, vid)
            conn.execute('DELETE FROM file_plans WHERE path = ?', (src,))
            done['deleted'] += 1
            print(f'[File Cleanup] duplicate deleted: {src}')
        elif p['action'] == 'move' and p['target_folder']:
            dst = os.path.normpath(os.path.join(p['target_folder'], row[1]))
            if not os.path.exists(dst):
                continue                              # not where it was meant to go: shows as missing
            taken = conn.execute('SELECT video_id FROM file_versions WHERE path = ?', (dst,)).fetchone()
            if taken:
                if taken[0] != vid:
                    # a scan that didn't know the plan added it as a video of its own: if that's all
                    # the video is, it goes and the marked file's video takes the file back
                    if conn.execute('SELECT COUNT(*) FROM file_versions WHERE video_id = ?', (taken[0],)).fetchone()[0] > 1:
                        print(f'[File Cleanup] {dst} already belongs to another video with other files - left for review')
                        continue
                conn.execute('DELETE FROM file_versions WHERE path = ?', (dst,))
                if taken[0] != vid:
                    _drop_video_if_empty(conn, taken[0])
                dm.forget_path(conn, dst)
            conn.execute('UPDATE file_versions SET path = ?, filename = ?, deleted_at = NULL, library = ?, last_seen = CURRENT_TIMESTAMP '
                         'WHERE path = ?', (dst, os.path.basename(dst), library_of(dst), src))
            dm.forget_path(conn, src)
            follow_path(conn, src, dst)
            _relabel(conn, vid)
            conn.execute('DELETE FROM file_plans WHERE path = ?', (src,))
            done['moved'] += 1
            print(f'[File Cleanup] moved: {src} -> {dst}')
            if on_moved:
                try:
                    on_moved(src, dst)
                except Exception as e:
                    print(f'[File Cleanup] after move {dst}: {e}')
    conn.commit()
    return done
