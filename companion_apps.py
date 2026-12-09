"""Settings -> Other apps: the companion apps (gallery-get, dlp-ui, xcode) and where yours run.

lustr only links to them: each app has a description and its GitHub page, and, once you enter the address of
your copy, an Open button. Opening and the connection test happen in the browser, so the address is the one
your browser uses (it doesn't have to be reachable from the lustr container).

Xcode also gets the videos you right-click (Convert in Xcode): the browser opens its /import page with their
paths. Xcode may mount the same files at other folders than lustr does, so the Xcode card has a folder map,
lustr folder -> Xcode folder; a lustr folder not listed is sent as it is (the same path in both).

Stored in the metadata table:
{"xcode": {"url": "http://192.168.1.10:8484", "folders": [{"lustr": "/media", "xcode": "/media1"}]}, ...}.
"""
import json
from urllib.parse import urlsplit

KEY = 'companion_apps'

APPS = [
    {'id': 'gallery-get', 'name': 'gallery-get', 'icon': '🖼️', 'port': 8383,
     'repo': 'https://github.com/adlerdark/gallery-get',
     'summary': 'Scan an image-gallery page, pick thumbnails, and download the full-size images they link to.',
     'details': 'Saves to your browser as one ZIP (so you choose the folder), as separate files, or to a folder '
                'on the server. Comes with a Firefox extension.'},
    {'id': 'dlp-ui', 'name': 'dlp-ui', 'icon': '⬇️', 'port': 8282,
     'repo': 'https://github.com/adlerdark/dlp-ui',
     'summary': 'A web page for yt-dlp: paste a link, pick a format, and download the video to the server.',
     'details': 'yt-dlp, ffmpeg and Deno in one Docker container. Save the downloads into one of your '
                "libraries' folders and lustr's next scan adds them."},
    {'id': 'xcode', 'name': 'Xcode', 'icon': '🎞️', 'port': 8484, 'folders': True,
     'repo': 'https://github.com/adlerdark/xcode',
     'summary': 'Batch-convert videos to H.265 on the GPU (Intel, AMD or NVIDIA) or the CPU, including 4K HDR10 '
                'and Dolby Vision.',
     'details': 'Shrinks a library without visible loss. It runs a queue on the server, keeps a history with undo, '
                'and only replaces a file when the result is the same length and smaller. lustr itself never '
                'changes your files; Xcode needs write access to the folders it converts.'},
]
_IDS = {a['id'] for a in APPS}


def normalize_url(url):
    """'192.168.1.10:8484/' -> 'http://192.168.1.10:8484'. '' stays ''. Raises ValueError on anything else."""
    u = str(url or '').strip()
    if not u:
        return ''
    if '://' not in u:
        u = 'http://' + u
    parts = urlsplit(u)
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        raise ValueError(f'Not a web address: {url}')
    if any(c.isspace() for c in u):
        raise ValueError(f'The address has a space in it: {url}')
    try:
        parts.port                                      # a bad port raises here
    except ValueError:
        raise ValueError(f'Bad port in {url}')
    return u.rstrip('/')


def _norm_dir(p):
    p = str(p or '').strip().replace('\\', '/')
    while '//' in p:
        p = p.replace('//', '/')
    return p.rstrip('/') or ('/' if p.startswith('/') else '')


def normalize_folders(folders):
    """[{lustr, xcode}] -> the rows that differ from the same path (others need no entry). Raises ValueError."""
    out, seen = [], set()
    for f in folders or []:
        a, b = _norm_dir((f or {}).get('lustr')), _norm_dir((f or {}).get('xcode'))
        if not a or not b or a == b:
            continue
        if not a.startswith('/') or not b.startswith('/'):
            raise ValueError(f'Folders must start with / ({a} -> {b})')
        if a in seen:
            raise ValueError(f'{a} is listed twice')
        seen.add(a)
        out.append({'lustr': a, 'xcode': b})
    return out


def to_app(path, folders):
    """A lustr path -> the same file's path in the app (the longest matching lustr folder wins; else unchanged)."""
    best = None
    for f in folders or []:
        a = f['lustr']
        if (path == a or path.startswith(a.rstrip('/') + '/')) and (best is None or len(a) > len(best['lustr'])):
            best = f
    if not best:
        return path
    return best['xcode'] + path[len(best['lustr'].rstrip('/')):]


def get(conn):
    """-> {app_id: {url[, folders]}} for the apps that have an address saved."""
    try:
        row = conn.execute('SELECT value FROM metadata WHERE key = ?', (KEY,)).fetchone()
        saved = json.loads(row[0]) if row and row[0] else {}
    except Exception:
        saved = {}
    out = {}
    for app_id, s in (saved.items() if isinstance(saved, dict) else []):
        if app_id in _IDS and isinstance(s, dict) and s.get('url'):
            out[app_id] = {'url': str(s['url'])}
            if isinstance(s.get('folders'), list):
                out[app_id]['folders'] = [f for f in s['folders'] if isinstance(f, dict) and f.get('lustr') and f.get('xcode')]
    return out


def save(conn, apps):
    """Save {app_id: {url}} (all of them; a blank address forgets that app). -> get()"""
    clean = {}
    for app_id, s in (apps or {}).items():
        if app_id not in _IDS:
            raise ValueError(f'Unknown app: {app_id}')
        url = normalize_url((s or {}).get('url'))
        folders = normalize_folders((s or {}).get('folders'))
        if url:
            clean[app_id] = {'url': url, **({'folders': folders} if folders else {})}
    conn.execute('INSERT INTO metadata (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP) '
                 'ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP',
                 (KEY, json.dumps(clean)))
    conn.commit()
    return get(conn)


def listing(conn, roots=()):
    """The apps with their saved address (or '') for Settings -> Other apps. An app with a folder map gets one row
    per lustr media folder (roots) and per saved folder, the app's folder the same path unless saved otherwise."""
    saved = get(conn)
    out = []
    for a in APPS:
        s = saved.get(a['id'], {})
        item = {**a, 'url': s.get('url', '')}
        if a.get('folders'):
            mapped = {f['lustr']: f['xcode'] for f in s.get('folders', [])}
            names = list(dict.fromkeys([_norm_dir(r) for r in roots if _norm_dir(r)] + list(mapped)))
            item['folders'] = [{'lustr': n, 'xcode': mapped.get(n, n)} for n in names]
        out.append(item)
    return out


def sample_file(conn, folder):
    """One video file lustr knows under folder (for the folder check), or None."""
    folder = _norm_dir(folder).rstrip('/')
    if not folder:
        return None
    row = conn.execute('SELECT path FROM file_versions WHERE substr(path, 1, ?) = ? ORDER BY is_preferred DESC LIMIT 1',
                       (len(folder) + 1, folder + '/')).fetchone()
    return row[0] if row else None
