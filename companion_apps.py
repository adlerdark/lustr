"""Settings -> Other apps: the companion apps (gallery-get, dlp-ui, xcode) and where yours run.

lustr only links to them: each app has a description and its GitHub page, and, once you enter the address of
your copy, an Open button. Opening and the connection test happen in the browser, so the address is the one
your browser uses (it doesn't have to be reachable from the lustr container).

Stored in the metadata table: {"xcode": {"url": "http://192.168.1.10:8484"}, ...}.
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
    {'id': 'xcode', 'name': 'Xcode', 'icon': '🎞️', 'port': 8484,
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


def get(conn):
    """-> {app_id: {url}} for the apps that have an address saved."""
    try:
        row = conn.execute('SELECT value FROM metadata WHERE key = ?', (KEY,)).fetchone()
        saved = json.loads(row[0]) if row and row[0] else {}
    except Exception:
        saved = {}
    out = {}
    for app_id, s in (saved.items() if isinstance(saved, dict) else []):
        if app_id in _IDS and isinstance(s, dict) and s.get('url'):
            out[app_id] = {'url': str(s['url'])}
    return out


def save(conn, apps):
    """Save {app_id: {url}} (all of them; a blank address forgets that app). -> get()"""
    clean = {}
    for app_id, s in (apps or {}).items():
        if app_id not in _IDS:
            raise ValueError(f'Unknown app: {app_id}')
        url = normalize_url((s or {}).get('url'))
        if url:
            clean[app_id] = {'url': url}
    conn.execute('INSERT INTO metadata (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP) '
                 'ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP',
                 (KEY, json.dumps(clean)))
    conn.commit()
    return get(conn)


def listing(conn):
    """The apps with their saved address (or '') for Settings -> Other apps."""
    saved = get(conn)
    return [{**a, 'url': saved.get(a['id'], {}).get('url', '')} for a in APPS]
