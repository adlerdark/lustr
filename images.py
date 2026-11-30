# This file is: ./images.py
"""
Images in your library folders: an Images tab per library, albums by folder, a viewer.

The library scan (model.scan_library) hands over every image file it walked past; sync() keeps the
`images` table in step (new / gone / back / moved). A photo that turns up somewhere else - a folder moved,
or split into other folders or libraries - is the same photo (its row, id, favorite and thumbnail), and its
album's data goes with it (_find_moves, _move_album_data). Its library is the most specific library
folder it's in, like a video's (relabel). Folders named like screenshot folders (skip_folders,
Settings -> Browsing) are left out when listing, so changing that list shows at once.
Thumbnails are made on first view (Pillow) and kept in CACHE_DIR/images.

A .zip counts as a folder: its images are rows like any other, path <zip>/<name inside>, so albums,
skipped folders and favorites just work. Nothing is unpacked: `archive` + `member` say where to read
one from. What's in a zip is kept in image_archives and only read again when the zip changes.

A video file can be an image too (media_kind.py: a .webm, one you moved here, anything in an images-only
library): kind 'video', played looping with sound in the viewer, its thumbnail one frame (ffmpeg). Not in zips.

An album (a folder) has what a scene has, album-wide: a title of your own, cast, site, tags and the other
list fields (image_album_meta, one row per value), and the videos it goes with (image_album_videos, by
video_id). Photos themselves have no tags. Albums can be put in galleries of your own (image_galleries): the album list
then shows the gallery instead, and opening it shows its albums. Width / height are read from the file's header when an album
is first opened (fill_sizes), so its grid can show every photo whole.

No FastAPI imports.
"""
import io
import json
import os
import re
import sqlite3
import threading
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp', '.avif'}
SKIP_KEY = 'image_skip_folders'
DEFAULT_SKIP = ['screens', 'screen', 'thumbnails', 'thumbs', 'screenshots']
THUMB_SIZE = 480
TYPES = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png', '.webp': 'image/webp',
         '.gif': 'image/gif', '.bmp': 'image/bmp', '.avif': 'image/avif',
         '.webm': 'video/webm', '.mp4': 'video/mp4', '.m4v': 'video/mp4', '.mov': 'video/mp4', '.mkv': 'video/webm'}

ARCHIVE_EXTENSIONS = {'.zip'}
ZIP_METHODS = {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA}     # what Python can read

_thumb_slots = threading.Semaphore(6)         # a big album opening doesn't make 50 at once (reading the file is half the time)


def ensure_schema(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS images (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        path TEXT UNIQUE NOT NULL,
        library TEXT,
        root TEXT,
        folder TEXT,
        filename TEXT,
        size INTEGER,
        mtime INTEGER,
        width INTEGER,
        height INTEGER,
        favorite INTEGER DEFAULT 0,
        added_at TEXT,
        deleted_at TEXT)''')
    have = {r[1] for r in conn.execute('PRAGMA table_info(images)')}
    for col in ('archive', 'member', 'kind'):           # in a zip: which one, and its name there; kind 'video': a moving one
        if col not in have:
            conn.execute(f'ALTER TABLE images ADD COLUMN {col} TEXT')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_images_lib_folder ON images(library, folder)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_images_deleted ON images(deleted_at)')
    if {'filename', 'size'} <= have:
        conn.execute('CREATE INDEX IF NOT EXISTS idx_images_name_size ON images(filename, size)')   # finding a moved photo
    conn.execute('''CREATE TABLE IF NOT EXISTS image_albums (
        folder TEXT PRIMARY KEY,
        favorite INTEGER DEFAULT 0,
        cover_id INTEGER)''')
    if 'title' not in {r[1] for r in conn.execute('PRAGMA table_info(image_albums)')}:
        conn.execute('ALTER TABLE image_albums ADD COLUMN title TEXT')         # your own name; NULL = the folder's
    conn.execute('''CREATE TABLE IF NOT EXISTS image_archives (
        path TEXT PRIMARY KEY,
        size INTEGER,
        mtime INTEGER,
        members TEXT)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS image_album_meta (
        folder TEXT NOT NULL, field TEXT NOT NULL, value TEXT NOT NULL,
        PRIMARY KEY (folder, field, value))''')
    conn.execute('''CREATE TABLE IF NOT EXISTS image_album_videos (
        folder TEXT NOT NULL, video_id TEXT NOT NULL,
        PRIMARY KEY (folder, video_id))''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_image_album_videos_video ON image_album_videos(video_id)')
    # galleries: your own groups of albums (in lustr only; nothing moves on disk). An album is in one at most.
    conn.execute('''CREATE TABLE IF NOT EXISTS image_galleries (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS image_gallery_albums (
        folder TEXT PRIMARY KEY, gallery_id INTEGER NOT NULL)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_image_gallery_albums_g ON image_gallery_albums(gallery_id)')
    if 'cover_id' not in {r[1] for r in conn.execute('PRAGMA table_info(image_galleries)')}:
        conn.execute('ALTER TABLE image_galleries ADD COLUMN cover_id INTEGER')       # a photo you chose; NULL = its first album's
    conn.commit()


def is_image(name):
    return os.path.splitext(name)[1].lower() in IMAGE_EXTENSIONS


def is_video(name):
    import media_kind
    return media_kind.is_moving(name)


def is_archive(name):
    return os.path.splitext(name)[1].lower() in ARCHIVE_EXTENSIONS


# ---------------------------------------------------------------------------
# scan
# ---------------------------------------------------------------------------
def sync(conn, library, roots, paths):
    """After a scan: `paths` = the images now found under `roots` (the library's roots that were
    walked; a .zip stands for the images in it). New ones are added, ones no longer there are marked gone, ones back are restored,
    and a new one that is a photo moved from somewhere else takes over that photo's row (and its album's data).
    Roots that weren't walked (an offline share) are left alone. -> {added, removed, restored, moved}"""
    ensure_schema(conn)
    roots = [os.path.normpath(r) for r in roots]
    found = {os.path.normpath(p) for p in paths}
    zips = {p for p in found if is_archive(p)}
    in_zips, reread = _zip_contents(conn, zips)                             # before any write: slow on a network share
    found = (found - zips) | set(in_zips)
    now = datetime.now().isoformat()
    under = ' OR '.join(['path LIKE ? ESCAPE \'\\\''] * len(roots)) or '0'
    likes = [_like_prefix(r) for r in roots]
    known = {r[0]: r[1] for r in conn.execute(f'SELECT path, deleted_at FROM images WHERE {under}', likes)}
    gone_here = {p for p, d in known.items() if d is None and p not in found}
    info = {}                                                               # the new ones: path -> (size, mtime, zip, name inside)
    for p in found:
        if p in known:
            continue
        archive, member, size, mtime = in_zips.get(p, (None, None, None, None))
        if not archive:
            try:
                st = os.stat(p)
            except OSError:
                continue
            size, mtime = st.st_size, int(st.st_mtime)
        info[p] = (size, mtime, archive, member)
    moves = _find_moves(conn, info, found, gone_here)
    added = restored = removed = moved = 0
    pairs = Counter()                                                       # (old folder, new folder) -> photos moved
    for p, (size, mtime, archive, member) in info.items():
        old = moves.get(p)
        if old and _relocate(conn, old[0], p, library, roots, size, mtime, archive, member):
            pairs[(old[1], os.path.dirname(p))] += 1
            gone_here.discard(old[2])
            moved += 1
        else:
            _insert(conn, p, library, roots, size, mtime, now, archive, member)
            added += 1
    for p in found:
        if p in known and known[p] is not None:
            conn.execute('UPDATE images SET deleted_at = NULL, library = ? WHERE path = ?', (library, p))
            restored += 1
    if pairs:
        _move_album_data(conn, pairs)
    changed = {r[0] for r in reread}
    for z, size, mtime, members in reread:
        conn.execute('INSERT OR REPLACE INTO image_archives (path, size, mtime, members) VALUES (?, ?, ?, ?)',
                     (z, size, mtime, json.dumps(members)))
    for p, (z, _member, size, mtime) in in_zips.items():
        if p in known and z in changed:                      # replaced: the thumbnail goes with its time
            conn.execute('UPDATE images SET size = ?, mtime = ? WHERE path = ?', (size, mtime, p))
    gone = sorted(gone_here)
    for k in range(0, len(gone), 500):
        chunk = gone[k:k + 500]
        removed += conn.execute(f'UPDATE images SET deleted_at = ? WHERE path IN ({",".join("?" * len(chunk))}) AND deleted_at IS NULL',
                                [now] + chunk).rowcount
    conn.commit()
    return {'added': added, 'removed': removed, 'restored': restored, 'moved': moved}


def _find_moves(conn, info, found, gone_here):
    """New photos that are ones moved from somewhere else -> {new path: (old id, old folder, old path)}.
    The same photo = the same file name and size, and its old file isn't there any more: gone at this scan,
    gone before, or (another library not scanned yet) a file that's missing from a share that is there.
    Matched folder by folder, so a stray same-named file doesn't count: a new folder takes photos from the
    old folders that gave it at least two of them (or all of them, for a folder of one); the old folder
    giving most comes first. A copy (the old file still there) is a new photo."""
    if not info:
        return {}
    want = {(os.path.basename(p), v[0]) for p, v in info.items()}
    names = sorted({n for n, _ in want})
    cands = {}                                                              # (name, size) -> [(id, folder, path, mtime)]
    for k in range(0, len(names), 500):
        chunk = names[k:k + 500]
        for i, path, folder, name, size, mtime, deleted, root, archive in conn.execute(
                f'SELECT id, path, folder, filename, size, mtime, deleted_at, root, archive FROM images '
                f'WHERE filename IN ({",".join("?" * len(chunk))})', chunk):
            if (name, size) not in want or path in found:
                continue
            if deleted is None and path not in gone_here:          # in another library, or not walked now
                if os.path.exists(archive or path) or not (root and os.path.isdir(root)):
                    continue                                       # still there (a copy), or its share is offline
            cands.setdefault((name, size), []).append((i, folder, path, mtime))
    if not cands:
        return {}
    by_folder = {}
    for p in info:
        by_folder.setdefault(os.path.dirname(p), []).append(p)
    used, out = set(), {}
    for new_folder, ps in sorted(by_folder.items()):
        key = {p: (os.path.basename(p), info[p][0]) for p in ps}
        count = Counter()
        for p in ps:
            count.update({c[1] for c in cands.get(key[p], ()) if c[0] not in used})
        rank = {g: n for n, (g, m) in enumerate(count.most_common()) if m >= 2 or m == len(ps)}
        for p in ps:
            opts = [c for c in cands.get(key[p], ()) if c[0] not in used and c[1] in rank]
            if not opts:
                continue
            opts.sort(key=lambda c: (rank[c[1]], c[3] != info[p][1], os.path.basename(c[1]) != os.path.basename(new_folder), c[0]))
            used.add(opts[0][0])
            out[p] = (opts[0][0], opts[0][1], opts[0][2])
    return out


def _relocate(conn, image_id, p, library, roots, size, mtime, archive=None, member=None):
    """A photo moved to p: its row follows (same id: its favorite, a cover, the thumbnail). -> done"""
    root = max((r for r in roots if p.startswith(r + os.sep)), key=len, default=None)
    kind = 'video' if not archive and is_video(p) else None
    try:
        return conn.execute('UPDATE images SET path = ?, library = ?, root = ?, folder = ?, filename = ?, size = ?, mtime = ?, '
                            'archive = ?, member = ?, kind = ?, deleted_at = NULL WHERE id = ?',
                            (p, library, root, os.path.dirname(p), os.path.basename(p), size, mtime, archive, member, kind,
                             image_id)).rowcount > 0
    except sqlite3.IntegrityError:                                          # that path has a row already
        return False


def _move_album_data(conn, pairs):
    """Albums whose photos moved: their title, favorite, cover, fields and videos go to the new folder (what the new
    folder has of its own stays; a field gets both). Copied when the photos split up; the old folder keeps
    its data until none of its photos are left there at all."""
    for (old, new), _n in sorted(pairs.items(), key=lambda x: -x[1]):
        if old == new:
            continue
        a = conn.execute('SELECT favorite, cover_id, title FROM image_albums WHERE folder = ?', (old,)).fetchone()
        if a:
            fav, cover, title = a
            if cover is not None and not conn.execute('SELECT 1 FROM images WHERE id = ? AND folder = ?', (cover, new)).fetchone():
                cover = None                                                # that photo went elsewhere
            conn.execute('INSERT OR IGNORE INTO image_albums (folder) VALUES (?)', (new,))
            conn.execute('UPDATE image_albums SET favorite = MAX(COALESCE(favorite, 0), ?), cover_id = COALESCE(cover_id, ?), '
                         'title = COALESCE(title, ?) WHERE folder = ?', (fav or 0, cover, title, new))
        conn.execute('INSERT OR IGNORE INTO image_album_meta (folder, field, value) '
                     'SELECT ?, field, value FROM image_album_meta WHERE folder = ?', (new, old))
        conn.execute('INSERT OR IGNORE INTO image_album_videos (folder, video_id) '
                     'SELECT ?, video_id FROM image_album_videos WHERE folder = ?', (new, old))
        conn.execute('INSERT OR IGNORE INTO image_gallery_albums (folder, gallery_id) '
                     'SELECT ?, gallery_id FROM image_gallery_albums WHERE folder = ?', (new, old))
    for old in {o for o, n in pairs if o != n}:
        if not conn.execute('SELECT 1 FROM images WHERE folder = ? LIMIT 1', (old,)).fetchone():
            for t in ('image_albums', 'image_album_meta', 'image_album_videos', 'image_gallery_albums'):
                conn.execute(f'DELETE FROM {t} WHERE folder = ?', (old,))


def relabel(conn, lib_roots):
    """Every photo's library and root: the most specific library folder it's in, like a video's (a folder moved
    to another library in Settings, or one library's folder inside another's). lib_roots = [(library, root)].
    Photos in no library's folders keep theirs. -> how many changed"""
    ensure_schema(conn)
    roots = sorted(((lib, os.path.normpath(r)) for lib, r in lib_roots if r), key=lambda x: len(x[1]), reverse=True)
    if not roots:
        return 0
    changed = []
    for i, path, lib, root in conn.execute('SELECT id, path, library, root FROM images'):
        m = next(((l, r) for l, r in roots if path.startswith(r + os.sep)), None)
        if m and (m[0] != lib or m[1] != root):
            changed.append((m[0], m[1], i))
    if changed:
        conn.executemany('UPDATE images SET library = ?, root = ? WHERE id = ?', changed)
        conn.commit()
    return len(changed)


def _insert(conn, p, library, roots, size, mtime, now, archive=None, member=None):
    root = max((r for r in roots if p.startswith(r + os.sep)), key=len, default=None)
    kind = 'video' if not archive and is_video(p) else None
    conn.execute('INSERT OR IGNORE INTO images (path, library, root, folder, filename, size, mtime, added_at, archive, member, kind) '
                 'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                 (p, library, root, os.path.dirname(p), os.path.basename(p), size, mtime, now, archive, member, kind))


def add_files(conn, library, roots, paths):
    """Plain files that just became images (a video moved to Images): added now, not at the next scan.
    -> how many are there now."""
    ensure_schema(conn)
    roots = [os.path.normpath(r) for r in roots]
    now, n = datetime.now().isoformat(), 0
    for p in (os.path.normpath(x) for x in paths):
        try:
            st = os.stat(p)
        except OSError:
            continue
        if conn.execute('UPDATE images SET deleted_at = NULL, library = ? WHERE path = ?', (library, p)).rowcount:
            n += 1
            continue
        _insert(conn, p, library, roots, st.st_size, int(st.st_mtime), now)
        n += 1
    conn.commit()
    return n


def remove_files(conn, paths):
    """These are videos now (moved to the video library): gone from Images."""
    now = datetime.now().isoformat()
    n = sum(conn.execute('UPDATE images SET deleted_at = ? WHERE path = ? AND deleted_at IS NULL', (now, os.path.normpath(p))).rowcount
            for p in paths)
    conn.commit()
    return n


def _read_zip(path):
    """[[name inside, size]] of the images in a zip we can read. Not a zip, or still downloading -> [].
    A share that dropped raises OSError."""
    try:
        with zipfile.ZipFile(path) as z:
            return [[i.filename, i.file_size] for i in z.infolist()
                    if not i.is_dir() and is_image(i.filename) and not i.flag_bits & 1      # 1: password protected
                    and i.compress_type in ZIP_METHODS and _inside(i.filename)]
    except (zipfile.BadZipFile, ValueError, NotImplementedError, EOFError) as e:
        print(f'[images] skipping {path}: {e}')
        return []


def _inside(member):
    """No Mac leftovers, nothing that points outside the zip ('../x.jpg')."""
    parts = member.replace('\\', '/').split('/')
    return not (parts[0] in ('', '__MACOSX') or '..' in parts or parts[-1].startswith('._'))


def _zip_contents(conn, zips):
    """-> {path: (zip, name inside, size, zip's time)}, [(zip, size, mtime, members) read again]."""
    cached = {r[0]: r[1:] for r in conn.execute('SELECT path, size, mtime, members FROM image_archives')}
    out, reread = {}, []
    for z in zips:
        old = cached.get(z)
        try:
            st = os.stat(z)
            size, mtime = st.st_size, int(st.st_mtime)
            if old and old[:2] == (size, mtime):
                members = json.loads(old[2])
            else:
                members = _read_zip(z)
                reread.append((z, size, mtime, members))
        except OSError:                                                     # unreachable: keep what we knew
            if not old:
                continue
            mtime, members = old[1], json.loads(old[2])
        for name, bytes_ in members:
            p = os.path.normpath(os.path.join(z, name.replace('\\', '/')))
            out[p] = (z, name, bytes_, mtime)
    return out, reread


def _like_prefix(root):
    return re.sub(r'([\\%_])', r'\\\1', root.rstrip(os.sep) + os.sep) + '%'


# ---------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------
def skip_folders(conn):
    try:
        row = conn.execute('SELECT value FROM metadata WHERE key = ?', (SKIP_KEY,)).fetchone()
        if row:
            return [s for s in json.loads(row[0]) if s]
    except Exception:
        pass
    return list(DEFAULT_SKIP)


def set_skip_folders(conn, names):
    clean = []
    for n in names or []:
        n = str(n).strip().lower()
        if n and n not in clean:
            clean.append(n)
    conn.execute('INSERT INTO metadata (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP) '
                 'ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP',
                 (SKIP_KEY, json.dumps(clean)))
    conn.commit()
    return clean


def skipped(folder, root, skip):
    """Is this folder (or a folder above it, below the library root) named one of the skipped names,
    or has one as a word ('Straight screens')?"""
    if not skip:
        return False
    rel = os.path.relpath(folder, root) if root and (folder == root or folder.startswith(root + os.sep)) else folder
    for part in rel.split(os.sep):
        p = part.lower()
        if p not in ('', '.') and (p in skip or any(w in skip for w in re.findall(r'[a-z0-9]+', p))):
            return True
    return False


# ---------------------------------------------------------------------------
# listing
# ---------------------------------------------------------------------------
def _natural(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r'(\d+)', s or '')]


def _folders(conn, libraries):
    """{folder: {root, library, count, newest, first_id}} for these libraries, skipped folders left out."""
    if not libraries:
        return {}
    skip = set(skip_folders(conn))
    rows = conn.execute(f'''SELECT folder, root, library, COUNT(*), MAX(mtime), SUM(favorite) FROM images
                            WHERE deleted_at IS NULL AND library IN ({",".join("?" * len(libraries))})
                            GROUP BY folder''', list(libraries)).fetchall()
    return {r[0]: {'root': r[1], 'library': r[2], 'count': r[3], 'newest': r[4] or 0, 'favorites': r[5] or 0}
            for r in rows if not skipped(r[0], r[1], skip)}


def title(folder):
    """An album's name: its folder's, a zip's without the .zip."""
    base = os.path.basename(folder)
    return os.path.splitext(base)[0] if is_archive(base) else base


def counts(conn, libraries):
    """{library: images shown} (skipped folders left out)."""
    out = {}
    for f in _folders(conn, libraries).values():
        out[f['library']] = out.get(f['library'], 0) + f['count']
    return out


CAST_FIELDS = ('cast', 'male_cast')
TEXT_FIELDS = ('year', 'rating')                  # one value each; the title lives in image_albums


def _tag_fields():
    try:
        from config import LIST_FIELDS
        return {f.lower() for f in LIST_FIELDS} - {'site', 'cast'}
    except Exception:
        return {'tags'}


def _csv(v):
    if isinstance(v, str):
        return {x.strip().lower() for x in v.split(',') if x.strip()}
    return {str(x).strip().lower() for x in (v or []) if str(x).strip()}


def albums(conn, libraries, sort='name', q='', tags=None, tags_exclude=None, sites=None, sites_exclude=None,
           cast=None, favorites=False, covers=True, gallery=None):
    """The albums of these libraries, searched (folder, name and every value), filtered like the sidebar
    filters movies (tags = every list field but site / cast, lowercase; sites; cast) and sorted.
    Galleries: gallery=<id> -> just its albums. Otherwise an album in a gallery is shown as the gallery (a card
    {gallery, name, albums, count ...}, galleries first) - unless you're searching or filtering: then every album
    that matches, each saying its gallery, and the galleries whose name matches."""
    folders = _folders(conn, libraries)
    if not folders:
        return []
    member = dict(conn.execute('SELECT folder, gallery_id FROM image_gallery_albums').fetchall())
    gnames, gcover = {}, {}
    for gid, gname, cid in conn.execute('SELECT g.id, g.name, i.id FROM image_galleries g LEFT JOIN images i '
                                        'ON i.id = g.cover_id AND i.deleted_at IS NULL '
                                        'AND i.folder IN (SELECT folder FROM image_gallery_albums WHERE gallery_id = g.id)'):
        gnames[gid] = gname
        if cid:
            gcover[gid] = cid                                      # still there, and still in one of its albums
    gallery = int(gallery) if gallery not in (None, '') else None
    extra = {r[0]: (r[1], r[2], r[3]) for r in conn.execute('SELECT folder, favorite, cover_id, title FROM image_albums')}
    meta = album_meta(conn)
    base_count = {}
    for f in folders:
        b = os.path.basename(f).lower()
        base_count[b] = base_count.get(b, 0) + 1
    out = []
    ql = (q or '').strip().lower()
    inc_t, exc_t, inc_s, exc_s, inc_c = _csv(tags), _csv(tags_exclude), _csv(sites), _csv(sites_exclude), _csv(cast)
    tag_fields = _tag_fields()
    flat = bool(ql or favorites or inc_t or exc_t or inc_s or exc_s or inc_c)       # searching / filtering
    cards = {}                                                     # gallery id -> its card (its albums in these libraries)
    for f, d in folders.items():
        g = member.get(f)
        if g in gnames and gallery is None:
            c = cards.setdefault(g, {'folder': f'gallery:{g}', 'gallery': g, 'name': gnames[g], 'library': d['library'],
                                     'count': 0, 'albums': 0, 'newest': 0, 'favorite': False, 'cover_id': None,
                                     'cast': set(), 'renamed': False, 'first': None})
            c['count'] += d['count']
            c['albums'] += 1
            c['newest'] = max(c['newest'], d['newest'])
            m = meta.get(f, {})
            c['cast'] |= set(m.get('cast', []))
            nm = extra.get(f, (0, None, None))[2] or title(f)
            if c['first'] is None or _natural(nm) < _natural(c['first'][0]):
                c['first'] = (nm, f, extra.get(f, (0, None, None))[1])
    for f, d in folders.items():
        g = member.get(f) if member.get(f) in gnames else None
        if gallery is not None and g != gallery:
            continue
        if gallery is None and g is not None and not flat:
            continue                                               # shown as its gallery
        fav, cover, own = extra.get(f, (0, None, None))
        m = meta.get(f, {})
        base = os.path.basename(f)
        name = own or title(f)
        if not own and base_count[base.lower()] > 1 and f != d['root']:     # several 'Images' folders: 'Set / Images'
            name = f'{os.path.basename(os.path.dirname(f))} / {base}'
        if ql and ql not in f.lower() and ql not in name.lower() and not any(ql in v.lower() for vs in m.values() for v in vs):
            continue
        if favorites and not fav:
            continue
        people = sorted({v for k in CAST_FIELDS for v in m.get(k, [])}, key=str.lower)
        if inc_c and not inc_c <= {p.lower() for p in people}:
            continue
        if inc_t or exc_t or inc_s or exc_s:
            t = {v.lower() for k, vs in m.items() if k in tag_fields for v in vs}
            s = {v.lower() for v in m.get('site', [])}
            if not (inc_t <= t and not (exc_t & t) and inc_s <= s and not (exc_s & s)):
                continue
        out.append({'folder': f, 'name': name, 'library': d['library'], 'count': d['count'], 'newest': d['newest'],
                    'favorite': bool(fav), 'cover_id': cover, 'cast': sorted(m.get('cast', []), key=str.lower) or people,
                    'renamed': bool(own), 'gallery_name': gnames.get(g) if g else None})
    shown_cards = []
    for c in cards.values():
        if flat and not (ql and ql in c['name'].lower()):
            continue
        c['cast'] = sorted(c['cast'], key=str.lower)
        c['cover_set'] = c['gallery'] in gcover
        c['cover_id'] = gcover.get(c['gallery']) or c['first'][2]
        c['cover_from'] = c['first'][1]
        del c['first']
        shown_cards.append(c)
    keys = {'newest': lambda a: (-a['newest'], _natural(a['name'])),
            'count': lambda a: (-a['count'], _natural(a['name'])),
            'favorites': lambda a: (not a['favorite'], _natural(a['name'])),
            'cast': lambda a: (not a['cast'], (a['cast'] or [''])[0].lower(), _natural(a['name']))}
    key = keys.get(sort, lambda a: _natural(a['name']))
    shown_cards.sort(key=key)
    out.sort(key=key)
    out = shown_cards + out                                        # galleries first
    if covers:
        add_covers(conn, out)
    return out


def listing(conn, libraries, sort='name', q='', page=1, limit=120, **filters):
    """One page of albums() -> {albums, total, letters}. letters: where each # A-Z starts (by name, or by
    first cast name when sorted by cast; albums without cast come last and get none)."""
    out = albums(conn, libraries, sort, q, covers=False, **filters)
    letters = _letter_index(out, sort) if sort in ('name', 'cast') else []
    limit = max(1, int(limit or 120))
    start = (max(1, int(page or 1)) - 1) * limit
    shown = out[start:start + limit]
    add_covers(conn, shown)
    return {'albums': shown, 'total': len(out), 'letters': letters}


def _letter_index(albums_, sort):
    out, seen = [], set()
    for i, a in enumerate(albums_):
        if a.get('gallery'):
            continue                                               # galleries come first, out of A-Z order
        text = (a['cast'] or [''])[0] if sort == 'cast' else a['name']
        if not text:
            continue
        ch = text.strip()[:1].upper()
        L = ch if 'A' <= ch <= 'Z' else '#'
        if L not in seen:
            seen.add(L)
            out.append({'letter': L, 'index': i})
    return out


def filter_counts(conn, libraries, q='', **filters):
    """The sidebar's Tags / Sites for the Images tab: how many of the shown albums have each one."""
    shown = albums(conn, libraries, 'name', q, covers=False, **filters)
    meta, tag_fields = album_meta(conn, [a['folder'] for a in shown]), _tag_fields()
    tc, sc, spell = Counter(), Counter(), {}
    for a in shown:
        m = meta.get(a['folder'], {})
        tc.update({v.lower() for k, vs in m.items() if k in tag_fields for v in vs})
        for v in {v.strip() for v in m.get('site', [])}:
            sc[v.lower()] += 1
            spell.setdefault(v.lower(), v)
    return {'tags': dict(tc), 'sites': {spell[k]: n for k, n in sc.items()}}


def add_covers(conn, out):
    """Each album's cover: the chosen one if it's still there, else the first image by name."""
    need = [a for a in out if not a['cover_id']]
    chosen = [a['cover_id'] for a in out if a['cover_id']]
    alive = set()
    for k in range(0, len(chosen), 500):
        chunk = chosen[k:k + 500]
        alive |= {r[0] for r in conn.execute(f'SELECT id FROM images WHERE deleted_at IS NULL AND id IN ({",".join("?" * len(chunk))})', chunk)}
    for a in out:
        if a['cover_id'] and a['cover_id'] not in alive:
            a['cover_id'] = None
            need.append(a)
    firsts = {}
    folders_needed = [a.get('cover_from') or a['folder'] for a in need]
    for k in range(0, len(folders_needed), 500):
        chunk = folders_needed[k:k + 500]
        for fid, folder, fn in conn.execute(f'SELECT id, folder, filename FROM images WHERE deleted_at IS NULL '
                                            f'AND folder IN ({",".join("?" * len(chunk))})', chunk):
            if folder not in firsts or _natural(fn) < _natural(firsts[folder][1]):
                firsts[folder] = (fid, fn)
    for a in out:
        src = a.get('cover_from') or a['folder']
        if not a['cover_id'] and src in firsts:
            a['cover_id'] = firsts[src][0]
    covers, ids = {}, [a['cover_id'] for a in out if a['cover_id']]
    for k in range(0, len(ids), 500):
        chunk = ids[k:k + 500]
        covers.update({r[0]: tuple(r[1:]) for r in conn.execute(f'SELECT id, mtime, width, height, path, archive, member FROM images '
                                                                 f'WHERE id IN ({",".join("?" * len(chunk))})', chunk)})
    unsized = [(i, c[3], c[4], c[5]) for i, c in covers.items() if not (c[1] and c[2])]
    if unsized and _read_sizes(conn, unsized):                             # the list shows each cover's own shape
        for i, *_rest in unsized:
            covers[i] = covers[i][:1] + tuple(conn.execute('SELECT width, height FROM images WHERE id = ?', (i,)).fetchone()) + covers[i][3:]
    for a in out:
        c = covers.get(a['cover_id']) or (0, None, None)
        a['cover_v'], a['cover_w'], a['cover_h'] = c[0], c[1], c[2]


# ---------------------------------------------------------------------------
# galleries: your own groups of albums
# ---------------------------------------------------------------------------
def galleries(conn):
    """[{id, name, albums}] every gallery, by name (albums = how many it has, gone ones included)."""
    ensure_schema(conn)
    rows = conn.execute('SELECT g.id, g.name, COUNT(m.folder) FROM image_galleries g '
                        'LEFT JOIN image_gallery_albums m ON m.gallery_id = g.id GROUP BY g.id').fetchall()
    return sorted(({'id': r[0], 'name': r[1], 'albums': r[2]} for r in rows), key=lambda g: _natural(g['name']))


def _prune_galleries(conn):
    conn.execute('DELETE FROM image_galleries WHERE id NOT IN (SELECT DISTINCT gallery_id FROM image_gallery_albums)')


def gallery_add(conn, folders, gallery_id=None, name=None):
    """Put these albums in a gallery (out of the one they were in): an existing one, or a new one by name - one you
    have by that name already (any case) is used. -> the gallery {id, name}"""
    ensure_schema(conn)
    folders = [f for f in dict.fromkeys(folders or []) if f]
    if not folders:
        raise ValueError('No albums')
    if gallery_id is not None:
        row = conn.execute('SELECT id, name FROM image_galleries WHERE id = ?', (int(gallery_id),)).fetchone()
        if not row:
            raise ValueError('That gallery is gone')
    else:
        name = (name or '').strip()
        if not name:
            raise ValueError('Give the gallery a name')
        row = conn.execute('SELECT id, name FROM image_galleries WHERE name = ? COLLATE NOCASE', (name,)).fetchone()
        if not row:
            gid = conn.execute('INSERT INTO image_galleries (name) VALUES (?)', (name,)).lastrowid
            row = (gid, name)
    conn.executemany('INSERT OR REPLACE INTO image_gallery_albums (folder, gallery_id) VALUES (?, ?)',
                     [(f, row[0]) for f in folders])
    _prune_galleries(conn)
    conn.commit()
    return {'id': row[0], 'name': row[1]}


def gallery_remove(conn, folders):
    """These albums out of their gallery, back in the album list. A gallery left empty goes. -> how many"""
    ensure_schema(conn)
    n = 0
    for f in folders or []:
        n += conn.execute('DELETE FROM image_gallery_albums WHERE folder = ?', (f,)).rowcount
    _prune_galleries(conn)
    conn.commit()
    return n


def gallery_of(conn, folder):
    """The gallery this album is in: {id, name, cover_id} or None."""
    r = conn.execute('SELECT g.id, g.name, g.cover_id FROM image_gallery_albums m JOIN image_galleries g ON g.id = m.gallery_id '
                     'WHERE m.folder = ?', (folder,)).fetchone()
    return {'id': r[0], 'name': r[1], 'cover_id': r[2]} if r else None


def gallery_set_cover(conn, gallery_id, image_id=None):
    """A photo from one of the gallery's albums as its cover; None: back to its first album's cover."""
    if image_id is not None:
        ok = conn.execute('SELECT 1 FROM images i JOIN image_gallery_albums m ON m.folder = i.folder '
                          'WHERE i.id = ? AND m.gallery_id = ? AND i.deleted_at IS NULL', (int(image_id), int(gallery_id))).fetchone()
        if not ok:
            raise ValueError("That photo isn't in one of this gallery's albums")
    n = conn.execute('UPDATE image_galleries SET cover_id = ? WHERE id = ?', (image_id, int(gallery_id))).rowcount
    conn.commit()
    return n


def gallery_rename(conn, gallery_id, name):
    name = (name or '').strip()
    if not name:
        raise ValueError('Give the gallery a name')
    other = conn.execute('SELECT id FROM image_galleries WHERE name = ? COLLATE NOCASE AND id != ?', (name, int(gallery_id))).fetchone()
    if other:
        raise ValueError(f'You have a gallery called "{name}" already')
    n = conn.execute('UPDATE image_galleries SET name = ? WHERE id = ?', (name, int(gallery_id))).rowcount
    conn.commit()
    return n


def gallery_delete(conn, gallery_id):
    """The gallery goes; its albums go back to the album list (nothing else changes). -> its albums"""
    n = conn.execute('DELETE FROM image_gallery_albums WHERE gallery_id = ?', (int(gallery_id),)).rowcount
    conn.execute('DELETE FROM image_galleries WHERE id = ?', (int(gallery_id),))
    conn.commit()
    return n


def album_images(conn, folder):
    rows = conn.execute('SELECT id, filename, width, height, mtime, favorite, size, path, kind FROM images '
                        'WHERE deleted_at IS NULL AND folder = ?', (folder,)).fetchall()
    items = [{'id': r[0], 'filename': r[1], 'width': r[2], 'height': r[3], 'mtime': r[4] or 0,
              'favorite': bool(r[5]), 'size': r[6], 'path': r[7], 'kind': r[8] or 'image'} for r in rows]
    items.sort(key=lambda i: _natural(i['filename']))
    return items


def image_info(conn, image_id):
    """What the right-click File Info shows for an image; None if it's gone."""
    r = conn.execute('SELECT path, library, folder, size, width, height, mtime, added_at, archive, member, kind FROM images '
                     'WHERE id = ? AND deleted_at IS NULL', (image_id,)).fetchone()
    if not r:
        return None
    info = dict(zip(('path', 'library', 'folder', 'size', 'width', 'height', 'mtime', 'added_at', 'archive', 'member', 'kind'), r))
    if info['kind'] == 'video':                                            # its length and codec too
        try:
            from media_handler import MediaHandler
            v = MediaHandler.get_file_info(info['path'])
            info.update({k: v.get(k) for k in ('length', 'codec', 'total_bitrate')})
        except Exception:
            pass
    return info


def album_info(conn, folder):
    """The same for an album; None if it has no images left."""
    r = conn.execute('SELECT COUNT(*), SUM(size), MAX(mtime), MAX(library), MAX(archive) FROM images '
                     'WHERE folder = ? AND deleted_at IS NULL', (folder,)).fetchone()
    if not r or not r[0]:
        return None
    return {'path': folder, 'name': album_title(conn, folder), 'count': r[0], 'size': r[1] or 0, 'mtime': r[2],
            'library': r[3], 'archive': r[4]}


def get(conn, image_id):
    """(path, mtime) of an image that's still there, else None."""
    r = conn.execute('SELECT path, mtime FROM images WHERE id = ? AND deleted_at IS NULL', (image_id,)).fetchone()
    return (r[0], r[1]) if r else None


def archived(conn, image_id):
    """The bytes of an image kept in a zip; None for a plain file, or if it can't be read now."""
    r = conn.execute('SELECT archive, member FROM images WHERE id = ?', (image_id,)).fetchone()
    if not r or not r[0]:
        return None
    try:
        with zipfile.ZipFile(r[0]) as z:
            return z.read(r[1])
    except (OSError, KeyError, RuntimeError, ValueError, NotImplementedError, EOFError, zipfile.BadZipFile) as e:
        print(f'[images] can\'t read {r[1]} in {r[0]}: {e}')
        return None


def library_of(conn, image_id=None, folder=None):
    if image_id is not None:
        r = conn.execute('SELECT library FROM images WHERE id = ?', (image_id,)).fetchone()
    else:
        r = conn.execute('SELECT library FROM images WHERE folder = ? LIMIT 1', (folder,)).fetchone()
    return r[0] if r else None


# ---------------------------------------------------------------------------
# favorites / covers
# ---------------------------------------------------------------------------
def set_favorite(conn, ids=None, folder=None, on=True):
    if folder:
        conn.execute('INSERT INTO image_albums (folder, favorite) VALUES (?, ?) '
                     'ON CONFLICT(folder) DO UPDATE SET favorite = excluded.favorite', (folder, 1 if on else 0))
    for k in range(0, len(ids or []), 500):
        chunk = list(ids[k:k + 500])
        conn.execute(f'UPDATE images SET favorite = ? WHERE id IN ({",".join("?" * len(chunk))})', [1 if on else 0] + chunk)
    conn.commit()


def set_cover(conn, folder, image_id):
    conn.execute('INSERT INTO image_albums (folder, cover_id) VALUES (?, ?) '
                 'ON CONFLICT(folder) DO UPDATE SET cover_id = excluded.cover_id', (folder, image_id))
    conn.commit()


# ---------------------------------------------------------------------------
# album metadata: title, year, rating and the list fields (cast, site, tags, ...)
# ---------------------------------------------------------------------------
_FIELD = re.compile(r'^[a-z][a-z0-9_]{0,39}$')


def album_meta(conn, folders=None):
    """{folder: {field: [values]}} (every album with any, or just these)."""
    out = {}
    if folders is None:
        rows = conn.execute('SELECT folder, field, value FROM image_album_meta').fetchall()
    else:
        folders, rows = list(folders), []
        for k in range(0, len(folders), 500):
            chunk = folders[k:k + 500]
            rows += conn.execute(f'SELECT folder, field, value FROM image_album_meta WHERE folder IN ({",".join("?" * len(chunk))})',
                                 chunk).fetchall()
    for folder, field, value in rows:
        out.setdefault(folder, {}).setdefault(field, []).append(value)
    for m in out.values():
        for vs in m.values():
            vs.sort(key=str.lower)
    return out


def album_title(conn, folder):
    r = conn.execute('SELECT title FROM image_albums WHERE folder = ?', (folder,)).fetchone()
    return (r and r[0]) or title(folder)


def set_album_meta(conn, folders, updates=None, add=None, remove=None):
    """Edit Album, for one album or several at once (the same shape the scene editor saves):
    updates {title / year / rating: text ('' clears)}, add / remove {field: [values]}.
    A value already there in another case isn't added twice. New values in the house format (value_format.py)."""
    import value_format
    add = value_format.house_lists(conn, add)
    for folder in folders:
        for k, v in (updates or {}).items():
            v = (v or '').strip()
            if k == 'title':
                conn.execute('INSERT INTO image_albums (folder, title) VALUES (?, ?) '
                             'ON CONFLICT(folder) DO UPDATE SET title = excluded.title', (folder, v or None))
            elif k in TEXT_FIELDS:
                if k == 'rating':                                     # half stars, like videos
                    from database import stars
                    v = stars(v)
                conn.execute('DELETE FROM image_album_meta WHERE folder = ? AND field = ?', (folder, k))
                if v:
                    conn.execute('INSERT INTO image_album_meta (folder, field, value) VALUES (?, ?, ?)', (folder, k, v))
        for field, values in (remove or {}).items():
            for v in values or []:
                conn.execute('DELETE FROM image_album_meta WHERE folder = ? AND field = ? AND value = ?', (folder, field, v))
        for field, values in (add or {}).items():
            if not _FIELD.match(field or '') or field in TEXT_FIELDS:
                continue
            have = {r[0].lower() for r in conn.execute('SELECT value FROM image_album_meta WHERE folder = ? AND field = ?',
                                                       (folder, field))}
            for v in values or []:
                v = str(v).strip()
                if v and v.lower() not in have:
                    conn.execute('INSERT INTO image_album_meta (folder, field, value) VALUES (?, ?, ?)', (folder, field, v))
                    have.add(v.lower())
    conn.commit()


# ---------------------------------------------------------------------------
# the videos an album goes with
# ---------------------------------------------------------------------------
def linked_videos(conn, folder):
    """[(video_id, path)] of the album's videos that still have a file (the preferred one first)."""
    rows = conn.execute('SELECT l.video_id, (SELECT path FROM file_versions fv WHERE fv.video_id = l.video_id '
                        'AND fv.deleted_at IS NULL ORDER BY fv.is_preferred DESC LIMIT 1) FROM image_album_videos l '
                        'WHERE l.folder = ? ORDER BY l.rowid', (folder,)).fetchall()
    return [r for r in rows if r[1]]


def link_videos(conn, folder, video_ids, on=True):
    for vid in video_ids or []:
        if on:
            conn.execute('INSERT OR IGNORE INTO image_album_videos (folder, video_id) VALUES (?, ?)', (folder, str(vid)))
        else:
            conn.execute('DELETE FROM image_album_videos WHERE folder = ? AND video_id = ?', (folder, str(vid)))
    conn.commit()


def linked_video_ids(conn, libraries):
    """The videos with an album (one of these libraries', with photos left): the video cards' 📷."""
    if not libraries:
        return []
    return [r[0] for r in conn.execute(f'SELECT DISTINCT l.video_id FROM image_album_videos l JOIN images i ON i.folder = l.folder '
                                       f'AND i.deleted_at IS NULL WHERE i.library IN ({",".join("?" * len(libraries))})', list(libraries))]


def albums_of_video(conn, video_id):
    """[{folder, name}] of the albums (still with photos) linked to this video."""
    out = []
    for (folder,) in conn.execute('SELECT folder FROM image_album_videos WHERE video_id = ? ORDER BY rowid', (str(video_id),)):
        if conn.execute('SELECT 1 FROM images WHERE folder = ? AND deleted_at IS NULL LIMIT 1', (folder,)).fetchone():
            out.append({'folder': folder, 'name': album_title(conn, folder)})
    return out


# words that say nothing about who / what is in it
_STOP = {'hd', 'sd', 'uhd', 'fhd', 'hq', 'lq', 'photos', 'photo', 'pics', 'pic', 'pictures', 'images', 'image', 'img', 'imgs',
         'set', 'sets', 'gallery', 'galleries', 'new', 'high', 'res', 'web', 'zip', 'jpg', 'jpeg', 'png', 'mp4', 'mkv', 'big',
         'small', 'large', 'full', 'the', 'and', 'of', 'a', 'an', 'by', 'with', 'in', 'on', 'at', 'to', 'for', 'scene', 'video'}
_TECH = re.compile(r'^(\d{3,4}p|[hx]26[45]|hevc|av1|s\d{1,2}|e\d{1,2}|\d+k|\d+fps)$')


def _words(text):
    """'JaneRoe_s01_720p' -> ['jane', 'roe', 's01', '720p']"""
    text = re.sub(r'([a-z])([A-Z])', r'\1 \2', text or '')
    return [w.lower() for w in re.findall(r'[A-Za-z0-9]+', text)]


def _name_words(words):
    return {w for w in words if not w.isdigit() and len(w) > 1 and w not in _STOP and not _TECH.match(w)}


_index_cache = {}


def _video_index(conn):
    """[(video_id, path, title, words, text)] - every video once (its preferred file): the words of its file /
    folder name, title and cast, and all of that as lowercase text (search). Rebuilt when the videos change."""
    key = (id(conn),) + tuple(conn.execute('SELECT COUNT(*), MAX(rowid), SUM(is_preferred) FROM file_versions WHERE deleted_at IS NULL').fetchone())
    if _index_cache.get('key') == key:
        return _index_cache['rows']
    try:
        titles = dict(conn.execute('SELECT video_id, title FROM videos').fetchall())
    except Exception:
        titles = {}
    cast = {}
    try:
        for vid, name in conn.execute('SELECT j.video_id, t.value FROM video_cast_junction j JOIN video_cast t ON t.id = j.cast_id'):
            cast.setdefault(vid, []).append(name)
    except Exception:
        pass
    rows, seen = [], set()
    for vid, path in conn.execute('SELECT video_id, path FROM file_versions WHERE deleted_at IS NULL ORDER BY is_preferred DESC'):
        if vid in seen:
            continue
        seen.add(vid)
        stem = os.path.splitext(os.path.basename(path))[0]
        title, people = titles.get(vid) or '', cast.get(vid, [])
        words = set(_words(stem)) | _name_words(_words(os.path.basename(os.path.dirname(path)))) | set(_words(title))   # a folder's numbers aren't the video's
        for c in people:
            words |= set(_words(c))
        rows.append((vid, path, title, words, ' '.join([path, title] + people).lower()))
    _index_cache.update(key=key, rows=rows)
    return rows


def _album_place(conn, folder):
    """(root, base, names, numbers, cast) of an album: base = the real folder it's in (a zip's folder);
    names / numbers: what its title, cast, the zip and the folders below the library folder are called."""
    r = conn.execute('SELECT root, archive FROM images WHERE folder = ? AND deleted_at IS NULL LIMIT 1', (folder,)).fetchone()
    if not r:
        return None
    root, archive = r
    base = os.path.dirname(archive) if archive else folder
    meta = album_meta(conn, [folder]).get(folder, {})
    texts = [album_title(conn, folder)]
    rel = os.path.relpath(folder, root) if root and folder.startswith(root.rstrip(os.sep) + os.sep) else os.path.basename(folder)
    texts += [os.path.splitext(p)[0] if is_archive(p) else p for p in rel.split(os.sep) if p not in ('', '.')]
    cast = {c.lower() for k in CAST_FIELDS for c in meta.get(k, [])}
    words = [w for t in list(texts) + list(cast) for w in _words(t)]
    return root, base, _name_words(words), {w for w in words if w.isdigit()}, cast


def _nearness(path, base, root):
    """3: in the album's folder or below it · 2: next to it (its parent folder, anything below that) ·
    1: in the same library folder · 0: elsewhere."""
    if path.startswith(base + os.sep):
        return 3
    parent = os.path.dirname(base)
    inside = not root or parent == root or parent.startswith(root.rstrip(os.sep) + os.sep)       # never above the library folder
    if parent and inside and path.startswith(parent.rstrip(os.sep) + os.sep):
        return 2
    return 1 if root and path.startswith(root.rstrip(os.sep) + os.sep) else 0


def _match(v, names, numbers, cast):
    """How well a video's names fit the album's: the same person / set name (most of its words), its cast,
    an id number (4+ digits), a small number ('_2')."""
    words = v[3]
    hit = len(names & words)
    score = 10.0 * hit / len(names) if names and hit >= min(2, len(names)) else 0.0
    if cast and any(c in v[4] for c in cast):
        score += 8
    for n in numbers & words:
        score += 6 if len(n) >= 4 else 1
    return score


def suggest_videos(conn, folder, limit=8):
    """[(video_id, path)], not linked yet, best first: the videos in the album's own folder, and the ones whose
    names match the album's (its title, cast, the zip and folders it's in - 'jane_roe_2.zip' says who's in
    it), nearer ones first; if there are none, the videos next to it."""
    place = _album_place(conn, folder)
    if not place:
        return []
    root, base, names, numbers, cast = place
    linked = {x[0] for x in conn.execute('SELECT video_id FROM image_album_videos WHERE folder = ?', (folder,))}
    scored, near = [], []
    for v in _video_index(conn):
        if v[0] in linked:
            continue
        m, n = _match(v, names, numbers, cast), _nearness(v[1], base, root)
        if m > 0 or n == 3:
            scored.append((-(m + 2 * n + (4 if n == 3 else 0)), -n, v[1].lower(), v))      # a match next to it beats one far away
        elif n >= 2:
            near.append((-n, v[1].lower(), v))
    pick = [x[-1] for x in sorted(scored)] or [x[-1] for x in sorted(near)]
    return [(v[0], v[1]) for v in pick[:limit]]


def search_videos(conn, folder, q, limit=30):
    """[(video_id, path)] with every word of q in their path, title or cast - the ones in the album's folder
    (or below it) first, then next to it, then its library folder, then the rest; better name matches first."""
    words = re.findall(r'\w+', (q or '').lower())
    place = _album_place(conn, folder)
    if not words or not place:
        return []
    root, base, names, numbers, cast = place
    hits = [v for v in _video_index(conn) if all(w in v[4] for w in words)]
    hits.sort(key=lambda v: (-_nearness(v[1], base, root), -_match(v, names, numbers, cast), (v[2] or os.path.basename(v[1])).lower()))
    return [(v[0], v[1]) for v in hits[:limit]]


# ---------------------------------------------------------------------------
# photo sizes (the album grid shows each photo whole, so it needs them before the thumbnails load)
# ---------------------------------------------------------------------------
def _upright(im):
    """(width, height) the way the photo is shown: EXIF says 5-8 when it's stored sideways."""
    w, h = im.size
    try:
        if (im.getexif() or {}).get(0x0112) in (5, 6, 7, 8):
            return h, w
    except Exception:
        pass
    return w, h


def _video_size(path):
    """(width, height) as shown (a rotation tag of 90 / 270 swaps them), by ffprobe."""
    import subprocess
    try:
        out = subprocess.run(['ffprobe', '-v', 'quiet', '-select_streams', 'v:0', '-show_entries',
                              'stream=width,height:stream_tags=rotate:stream_side_data=rotation', '-of', 'json', path],
                             capture_output=True, text=True, timeout=30).stdout
        s = (json.loads(out or '{}').get('streams') or [{}])[0]
        w, h = int(s.get('width') or 0), int(s.get('height') or 0)
        rot = s.get('tags', {}).get('rotate') or next((d.get('rotation') for d in s.get('side_data_list') or [] if 'rotation' in d), 0)
        if abs(int(float(rot or 0))) % 180 == 90:
            w, h = h, w
        return (w, h) if w and h else None
    except Exception:
        return None


def _size_of(path):
    if is_video(path):
        return _video_size(path)
    from PIL import Image
    try:
        with Image.open(path) as im:                                       # reads the header only
            return _upright(im)
    except Exception:
        return None


def fill_sizes(conn, folder, limit=None):
    """Read width / height for the album's photos that don't have them yet (once per photo), the first
    `limit` in name order (None: all). -> how many were read. ~3 ms a photo on a network share."""
    rows = conn.execute('SELECT id, path, archive, member, filename FROM images WHERE folder = ? AND deleted_at IS NULL '
                        'AND (width IS NULL OR height IS NULL)', (folder,)).fetchall()
    return _read_sizes(conn, [r[:4] for r in sorted(rows, key=lambda r: _natural(r[4]))][:limit])


def _read_sizes(conn, rows):
    """rows: (id, path, archive, member) -> width / height stored; how many could be read."""
    if not rows:
        return 0
    sizes = {}
    plain = [(i, p) for i, p, a, _m in rows if not a]
    if plain:
        with ThreadPoolExecutor(max_workers=8) as pool:                     # a network share answers faster in parallel
            for (i, _p), s in zip(plain, pool.map(lambda x: _size_of(x[1]), plain)):
                sizes[i] = s
    zips = {}
    for i, _p, a, m in rows:
        if a:
            zips.setdefault(a, []).append((i, m))
    for a, members in zips.items():
        try:
            from PIL import Image
            with zipfile.ZipFile(a) as z:
                for i, m in members:
                    try:
                        with z.open(m) as f, Image.open(f) as im:          # seekable: only the header is read
                            sizes[i] = _upright(im)
                    except Exception:
                        sizes[i] = None
        except (OSError, zipfile.BadZipFile, ValueError) as e:
            print(f'[images] can\'t read {a}: {e}')
    n = 0
    for i, s in sizes.items():
        if s:
            conn.execute('UPDATE images SET width = ?, height = ? WHERE id = ?', (s[0], s[1], i))
            n += 1
    conn.commit()
    return n


_filling = set()


def fill_sizes_later(get_conn, folder):
    """The rest of a big album in the background (its own connection); one run per album at a time."""
    if folder in _filling:
        return
    _filling.add(folder)

    def run():
        conn = None
        try:
            conn = get_conn()
            fill_sizes(conn, folder)
        except Exception as e:
            print(f'[images] sizes for {folder}: {e}')
        finally:
            _filling.discard(folder)
            if conn is not None:
                conn.close()
    threading.Thread(target=run, daemon=True, name='image-sizes').start()


def sizes(conn, folder):
    """{id: [width, height]} of the album's photos whose size is known (the grid catching up)."""
    return {r[0]: [r[1], r[2]] for r in conn.execute('SELECT id, width, height FROM images WHERE folder = ? AND deleted_at IS NULL '
                                                     'AND width IS NOT NULL AND height IS NOT NULL', (folder,))}


# ---------------------------------------------------------------------------
# thumbnails
# ---------------------------------------------------------------------------
def _video_frame(path):
    """One frame (PNG bytes), a second in (or the first, for a shorter one)."""
    import subprocess
    for at in ('1', '0'):
        try:
            r = subprocess.run(['ffmpeg', '-v', 'quiet', '-ss', at, '-i', path, '-frames:v', '1',
                                '-vf', f'scale={THUMB_SIZE * 2}:-2', '-f', 'image2pipe', '-vcodec', 'png', '-'],
                               capture_output=True, timeout=60)
            if r.stdout:
                return r.stdout
        except Exception:
            pass
    return None


def thumb(conn, image_id, cache_dir):
    """A WebP thumbnail's file path (made on first use), or None (gone / not an image Pillow can read)."""
    g = get(conn, image_id)
    if not g:
        return None
    path, mtime = g
    out_dir = os.path.join(cache_dir, 'images')
    out = os.path.join(out_dir, f'{image_id}_{mtime or 0}.webp')
    if os.path.exists(out):
        return out
    with _thumb_slots:
        if os.path.exists(out):                                            # made while this one waited
            return out
        try:
            from PIL import Image, ImageOps
            data = archived(conn, image_id)
            moving = data is None and is_video(path)
            if moving:                                                     # a moving one: a frame from it
                data = _video_frame(path)
                if data is None:
                    raise ValueError('no frame')
            with Image.open(path if data is None else io.BytesIO(data)) as im:
                w, h = (_video_size(path) or im.size) if moving else _upright(im)
                if im.format == 'JPEG':
                    im.draft('RGB', (THUMB_SIZE * 2, THUMB_SIZE * 2))              # decode at a fraction of the size: much faster
                im = ImageOps.exif_transpose(im)
                if im.mode not in ('RGB', 'RGBA'):
                    im = im.convert('RGBA' if 'A' in im.getbands() else 'RGB')
                im.thumbnail((THUMB_SIZE, THUMB_SIZE))
                os.makedirs(out_dir, exist_ok=True)
                tmp = out + '.tmp'
                im.save(tmp, 'WEBP', quality=80)
                os.replace(tmp, out)
        except Exception as e:
            print(f'[images] thumbnail failed for {path}: {e}')
            return None
    conn.execute('UPDATE images SET width = ?, height = ? WHERE id = ?', (w, h, image_id))
    conn.commit()
    return out


# ---------------------------------------------------------------------------
# a photo as a performer's cast photo
# ---------------------------------------------------------------------------
CAST_PHOTO_MAX = 2000           # px on the long side: big enough to crop from, small enough to keep in the database


def cast_photo_bytes(conn, image_id):
    """The photo, upright, as JPEG (scaled down past CAST_PHOTO_MAX) -> bytes; None if it can't be read
    (gone, a moving one)."""
    from PIL import Image, ImageOps
    r = conn.execute('SELECT path, kind FROM images WHERE id = ? AND deleted_at IS NULL', (image_id,)).fetchone()
    if not r or r[1] == 'video':
        return None
    data = archived(conn, image_id)
    try:
        with Image.open(r[0] if data is None else io.BytesIO(data)) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode != 'RGB':
                im = im.convert('RGB')
            im.thumbnail((CAST_PHOTO_MAX, CAST_PHOTO_MAX))
            out = io.BytesIO()
            im.save(out, 'JPEG', quality=90)
            return out.getvalue()
    except Exception as e:
        print(f'[images] cast photo from {r[0]}: {e}')
        return None
