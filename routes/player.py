# This file is: ./routes/player.py
"""
The new player (roadmap #8): stream list, HLS per resolution, settings.
Separate from routes/streaming.py (the classic player); see transcoder.py.

Settings live in the metadata table under 'player'.
"""
import json
import os
from typing import List, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel

import sprites
import transcoder
import video_parts
from media_handler import MediaHandler

router = APIRouter(prefix='/api/player', tags=['player'])
_model = None

SETTINGS_KEY = 'player'
DEFAULTS = {'hw': True, 'max_res': 'original', 'default_source': 'auto', 'sprites_on_open': True}
SOURCES = ('auto', 'direct') + tuple(r for r, _ in transcoder.RESOLUTIONS)
DIRECT_TYPES = {'mp4': 'video/mp4', 'm4v': 'video/mp4', 'mov': 'video/mp4', 'webm': 'video/webm',
                'mkv': 'video/webm', 'ogv': 'video/ogg'}


def set_model(model):
    global _model
    _model = model


def get_model():
    return _model


def _conn():
    return _model.db.get_connection()


def _err(e):
    return {'success': False, 'error': str(e)}


# ---------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------
def get_settings(conn):
    s = dict(DEFAULTS)
    try:
        row = conn.execute('SELECT value FROM metadata WHERE key = ?', (SETTINGS_KEY,)).fetchone()
        saved = json.loads(row[0]) if row else {}
    except Exception:
        saved = {}
    for k in ('hw', 'sprites_on_open'):
        if k in saved:
            s[k] = bool(saved[k])
    if saved.get('max_res') in dict(transcoder.RESOLUTIONS):
        s['max_res'] = saved['max_res']
    if saved.get('default_source') in SOURCES:
        s['default_source'] = saved['default_source']
    return s


def save_settings(conn, changes):
    s = get_settings(conn)
    for k in ('hw', 'sprites_on_open'):
        if k in changes:
            s[k] = bool(changes[k])
    if changes.get('max_res') in dict(transcoder.RESOLUTIONS):
        s['max_res'] = changes['max_res']
    if changes.get('default_source') in SOURCES:
        s['default_source'] = changes['default_source']
    conn.execute('INSERT INTO metadata (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP) '
                 'ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP',
                 (SETTINGS_KEY, json.dumps(s)))
    conn.commit()
    return s


class SettingsBody(BaseModel):
    changes: dict = {}


@router.get('/settings')
def settings_get(model=Depends(get_model)):
    try:
        return {'success': True, 'settings': get_settings(_conn()), 'hw': transcoder.HW,
                'resolutions': [r for r, _ in transcoder.RESOLUTIONS], 'streams': transcoder.manager.status()}
    except Exception as e:
        return _err(e)


@router.post('/settings')
def settings_set(body: SettingsBody, model=Depends(get_model)):
    try:
        return {'success': True, 'settings': save_settings(_conn(), body.changes or {}), 'hw': transcoder.HW}
    except Exception as e:
        return _err(e)


# ---------------------------------------------------------------------------
# streams
# ---------------------------------------------------------------------------
def _file_row(conn, path):
    return conn.execute('SELECT video_id, cache_id, codec, extension, length_seconds FROM file_versions '
                        'WHERE path = ? AND deleted_at IS NULL', (path,)).fetchone()


def hls_url(path, res, name='index.m3u8', audio=None, max_kbps=None):
    url = f'/api/player/hls/{res}/{name}?path={quote(path, safe="")}'
    if audio and audio != 'stereo':                  # the defaults stay out of the URL
        url += f'&audio={audio}'
    if max_kbps:
        url += f'&max_kbps={int(max_kbps)}'
    return url


def _hls_opts(audio, max_kbps):
    """Checked HLS options: audio = stereo | surround | copy, max_kbps = a cap on the video bitrate."""
    if audio not in transcoder.AUDIO_MODES:
        raise ValueError(f'Unknown audio: {audio}')
    if max_kbps is not None and max_kbps <= 0:
        raise ValueError('max_kbps must be positive')
    return audio, (max(transcoder.MIN_K, max_kbps) if max_kbps else None)


def stream_list(conn, path, settings=None):
    """-> {video_id, duration, width, height, codec, fps, cache_id, sources} for one file."""
    row = _file_row(conn, path)
    if not row:
        raise FileNotFoundError('Not in your library: ' + path)
    s = settings or get_settings(conn)
    info = transcoder.probe(path)
    duration = info['duration'] or float(row[4] or 0)
    ext = (row[3] or os.path.splitext(path)[1].lstrip('.')).lower()
    codec = info['codec'] or row[2] or ''
    likely = MediaHandler.is_browser_supported(ext, codec)
    sources = [{'kind': 'direct', 'label': 'Direct', 'res': 'direct', 'likely': bool(likely),
                'type': DIRECT_TYPES.get(ext, 'video/mp4'), 'src': '/files' + quote(path)}]
    for r in transcoder.resolutions(info['width'], info['height'], s['max_res']):
        sources.append({'kind': 'hls', 'label': 'HLS ' + transcoder.resolution_label(r, info['width'], info['height']),
                        'res': r, 'likely': True, 'type': 'application/x-mpegURL', 'src': hls_url(path, r)})
    cache_id = MediaHandler._get_cache_key(path, row[0], row[1])
    return {'video_id': row[0], 'path': path, 'duration': duration, 'width': info['width'], 'height': info['height'],
            'codec': codec, 'fps': info.get('fps', 0), 'audio': info['audio'], 'audio_channels': info.get('audio_channels', 0),
            'audio_codec': info.get('audio_codec', ''), 'bit_rate': info.get('bit_rate', 0), 'cache_id': cache_id, 'sources': sources,
            'start_source': pick_source(sources, s['default_source']), 'sprite': sprite_info(cache_id)}


def joined_stream_list(conn, path, settings=None):
    """stream_list() for a multi-part video: every part's sources, where it starts, and the qualities they all have.
    -> None for a normal file."""
    ps = video_parts.parts(conn, video_parts.video_of(conn, path))
    if not ps:
        return None
    s = settings or get_settings(conn)
    lists = [stream_list(conn, p['path'], s) for p in ps]
    parts, offset = [], 0.0
    for p, d in zip(ps, lists):
        parts.append({'path': p['path'], 'part': p['part'], 'offset': offset, 'duration': d['duration'],
                      'cache_id': d['cache_id'], 'width': d['width'], 'height': d['height'], 'sources': d['sources']})
        offset += d['duration']
    first = lists[0]
    common = [x for x in first['sources'] if all(any(y['res'] == x['res'] for y in d['sources']) for d in lists[1:])]
    for x in common:                       # Direct is "likely" only when every part's file plays as it is
        x['likely'] = all(y['likely'] for d in lists for y in d['sources'] if y['res'] == x['res'])
    return {**first, 'path': ps[0]['path'], 'duration': offset, 'parts': parts, 'sources': common,
            'start_source': pick_source(common, s['default_source']), 'sprite': joined_sprite_info(conn, ps)}


def joined_sprite_info(conn, ps):
    ids = [MediaHandler._get_cache_key(p['path'], video_parts.video_of(conn, p['path']), p['cache_id']) for p in ps]
    vid = video_parts.video_of(conn, ps[0]['path'])
    v = max(sprites.version(c) for c in ids)
    return {'ready': all(sprites.ready(c) for c in ids), 'cache_ids': ids,
            'vtt': f'/api/player/sprites/joined.vtt?video_id={quote(vid, safe="")}&v={v}'}


def _vtt_seconds(t):
    h, m, rest = t.strip().split(':')
    return int(h) * 3600 + int(m) * 60 + float(rest)


def joined_vtt(conn, video_id):
    """One seek-preview VTT for a multi-part video: each part's cues, moved to where the part starts."""
    out, offset = ['WEBVTT', ''], 0.0
    for p in video_parts.parts(conn, video_id):
        cid = MediaHandler._get_cache_key(p['path'], video_id, p['cache_id'])
        try:
            with open(os.path.join(sprites.folder(cid), sprites.VTT), encoding='utf-8') as f:
                lines = f.read().splitlines()
        except OSError:
            lines = []
        dur = float(p['length_seconds'] or 0) or video_parts.length_of(conn, p['path'])
        img = f'/cache/{cid}/'
        for i, line in enumerate(lines):
            if '-->' in line and i + 1 < len(lines):
                a, b = line.split('-->')
                out += [f'{sprites._vtt_time(_vtt_seconds(a) + offset)} --> {sprites._vtt_time(_vtt_seconds(b) + offset)}',
                        img + lines[i + 1].strip(), '']
        offset += dur
    return '\n'.join(out)


def sprite_info(cache_id):
    return {'ready': sprites.ready(cache_id), 'vtt': f'/cache/{cache_id}/{sprites.VTT}?v={sprites.version(cache_id)}'}


def pick_source(sources, default):
    """Index of the source to start with."""
    by_res = {x['res']: i for i, x in enumerate(sources)}
    if default == 'direct' or (default == 'auto' and sources[0]['likely']):
        return 0
    if default in by_res:
        return by_res[default]
    return 1 if len(sources) > 1 else 0          # auto with an unlikely direct: the best HLS


@router.get('/streams')
def streams(path: str = Query(...), model=Depends(get_model)):
    try:
        conn = _conn()
        s = get_settings(conn)
        d = joined_stream_list(conn, path, s)
        if d:                                        # a multi-part video: one timeline over its parts
            if not d['sprite']['ready'] and s['sprites_on_open']:
                for p in d['parts']:
                    if not sprites.ready(p['cache_id']):
                        sprites.worker.enqueue(p['path'], p['cache_id'], front=True)
                d['sprite']['queued'] = True
            try:
                import chapters
                ensure_markers(conn)
                d['chapters_added'] = sum(chapters.import_file(conn, p['path'], offset=p['offset']) for p in d['parts'])
            except Exception as e:
                d['chapters_added'] = 0
                print(f'[chapters] {os.path.basename(path)}: {e}')
            d['captions'] = {'tracks': [], 'queued': False, 'whisper': False}     # not joined (yet)
            return {'success': True, **d}
        d = stream_list(conn, path, s)
        if not d['sprite']['ready'] and s['sprites_on_open']:
            sprites.worker.enqueue(path, d['cache_id'], front=True)
            d['sprite']['queued'] = True
        try:                                         # chapters in the file -> markers (once per file)
            import chapters
            ensure_markers(conn)
            d['chapters_added'] = chapters.import_file(conn, path)
        except Exception as e:
            d['chapters_added'] = 0
            print(f'[chapters] {os.path.basename(path)}: {e}')
        try:
            import routes.captions
            d['captions'] = routes.captions.player_info(conn, path, d['cache_id'])
        except Exception as e:
            d['captions'] = {'tracks': [], 'queued': False, 'whisper': False, 'error': str(e)}
        return {'success': True, **d}
    except Exception as e:
        return _err(e)


# ---------------------------------------------------------------------------
# seek-bar previews (sprites)
# ---------------------------------------------------------------------------
@router.get('/sprites/joined.vtt')
def sprites_joined(video_id: str = Query(...), model=Depends(get_model)):
    return PlainTextResponse(joined_vtt(_conn(), video_id), media_type='text/vtt', headers={'Cache-Control': 'no-store'})


@router.get('/sprites/check')
def sprites_check(path: str = Query(...), model=Depends(get_model)):
    try:
        conn = _conn()
        row = _file_row(conn, path)
        if not row:
            raise FileNotFoundError('Not in your library')
        ps = video_parts.parts(conn, row[0])
        if ps:
            return {'success': True, **joined_sprite_info(conn, ps)}
        return {'success': True, **sprite_info(MediaHandler._get_cache_key(path, row[0], row[1]))}
    except Exception as e:
        return _err(e)


def library_files(model, conn, library=None):
    """[(path, cache_id)] of the preferred files in a library, a group, or everything."""
    where, params = 'fv.is_preferred = 1 AND fv.deleted_at IS NULL', []
    import library_scope
    libs = library_scope.expand(model, library)
    if libs is not None:
        sql, p = library_scope.videos_in(libs)
        where += f' AND {sql}'
        params += p
    rows = conn.execute(f'SELECT fv.path, fv.video_id, fv.cache_id FROM file_versions fv JOIN videos v ON v.video_id = fv.video_id '
                        f'WHERE {where} ORDER BY fv.path', params).fetchall()
    return [(r[0], MediaHandler._get_cache_key(r[0], r[1], r[2])) for r in rows]


class SpriteBulkBody(BaseModel):
    library: str = 'All Videos'
    force: bool = False


@router.post('/sprites/generate')
def sprites_generate(body: SpriteBulkBody, model=Depends(get_model)):
    try:
        items = library_files(_model, _conn(), body.library)
        n = sprites.worker.start_bulk(items, force=body.force)
        return {'success': True, 'files': len(items), 'queued': n, 'status': sprites.worker.status()}
    except Exception as e:
        return _err(e)


@router.get('/sprites/status')
def sprites_status(model=Depends(get_model)):
    return {'success': True, 'status': sprites.worker.status()}


@router.post('/sprites/stop')
def sprites_stop(model=Depends(get_model)):
    return {'success': True, 'dropped': sprites.worker.stop_bulk(), 'status': sprites.worker.status()}


def _check(path, res):
    if res not in dict(transcoder.RESOLUTIONS):
        raise ValueError(f'Unknown resolution: {res}')
    if not _file_row(_conn(), path):
        raise FileNotFoundError('Not in your library')


@router.get('/hls/{res}/index.m3u8')
def hls_playlist(res: str, path: str = Query(...), audio: str = 'stereo', max_kbps: Optional[int] = None,
                 model=Depends(get_model)):
    try:
        audio, max_kbps = _hls_opts(audio, max_kbps)
    except ValueError as e:
        return PlainTextResponse(str(e), status_code=400)
    try:
        _check(path, res)
    except Exception as e:
        return PlainTextResponse(str(e), status_code=404)
    info = transcoder.probe(path)
    text = transcoder.playlist(info['duration'], lambda n: hls_url(path, res, f'{n}.ts', audio, max_kbps))
    return PlainTextResponse(text, media_type='application/vnd.apple.mpegurl', headers={'Cache-Control': 'no-store'})


@router.get('/hls/{res}/{segment}.ts')
def hls_segment(res: str, segment: int, path: str = Query(...), audio: str = 'stereo', max_kbps: Optional[int] = None,
                model=Depends(get_model)):
    try:
        audio, max_kbps = _hls_opts(audio, max_kbps)
        _check(path, res)
        hw = get_settings(_conn())['hw']
        f = transcoder.manager.segment(path, res, segment, hw=hw, audio=audio, max_kbps=max_kbps)
    except FileNotFoundError as e:
        return PlainTextResponse(str(e), status_code=404)
    except transcoder.SegmentError as e:
        return PlainTextResponse(str(e), status_code=500)
    except ValueError as e:
        return PlainTextResponse(str(e), status_code=400)
    return FileResponse(f, media_type='video/mp2t')


# ---------------------------------------------------------------------------
# markers: named points (or ranges) in a video, per video_id
# ---------------------------------------------------------------------------
_markers_ready = False


def ensure_markers(conn):
    global _markers_ready
    if _markers_ready:
        return
    conn.execute('''CREATE TABLE IF NOT EXISTS video_markers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        video_id TEXT NOT NULL,
        seconds REAL NOT NULL,
        end_seconds REAL,                  -- NULL = a point, else a range
        title TEXT,
        tag TEXT,                          -- one of your 'tags' values (colours the marker)
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_video_markers_video ON video_markers(video_id, seconds)')
    import chapters                      # where a marker came from (chapters in the file) + which files were checked
    chapters.ensure_schema(conn)
    conn.commit()
    _markers_ready = True


def list_markers(conn, video_id):
    ensure_markers(conn)
    return [{'id': r[0], 'seconds': r[1], 'end_seconds': r[2], 'title': r[3] or '', 'tag': r[4] or '', 'source': r[5] or 'user'}
            for r in conn.execute('SELECT id, seconds, end_seconds, title, tag, source FROM video_markers WHERE video_id = ? '
                                  'ORDER BY seconds, id', (video_id,))]


def tag_vocab(conn, limit=2000):
    """Your tags values, most used first (marker tag suggestions)."""
    try:
        cols = [r[1] for r in conn.execute('PRAGMA table_info(video_tags_junction)')]
        fk = next(c for c in cols if c.endswith('_id') and c != 'video_id')
        return [r[0] for r in conn.execute(f'SELECT t.value FROM video_tags t JOIN video_tags_junction j ON j.{fk} = t.id '
                                           f'GROUP BY t.value ORDER BY COUNT(*) DESC, t.value LIMIT ?', (limit,))]
    except Exception:
        return []


class MarkerBody(BaseModel):
    id: Optional[int] = None
    video_id: str
    seconds: float
    end_seconds: Optional[float] = None
    title: str = ''
    tag: str = ''


class MarkerDeleteBody(BaseModel):
    id: int


def save_marker(conn, b):
    ensure_markers(conn)
    title, tag = (b.title or '').strip(), (b.tag or '').strip()
    if not title and not tag:
        raise ValueError('Give the marker a title or a tag')
    if b.seconds is None or b.seconds < 0:
        raise ValueError('The marker needs a time')
    end = b.end_seconds
    if end is not None and end <= b.seconds:
        raise ValueError('The end must be after the start')
    if not conn.execute('SELECT 1 FROM videos WHERE video_id = ?', (b.video_id,)).fetchone():
        raise ValueError('Unknown video')
    if b.id:
        n = conn.execute('UPDATE video_markers SET seconds = ?, end_seconds = ?, title = ?, tag = ?, updated_at = CURRENT_TIMESTAMP '
                         'WHERE id = ? AND video_id = ?', (b.seconds, end, title, tag, b.id, b.video_id)).rowcount
        if not n:
            raise ValueError('That marker no longer exists')
        mid = b.id
    else:
        mid = conn.execute('INSERT INTO video_markers (video_id, seconds, end_seconds, title, tag) VALUES (?, ?, ?, ?, ?)',
                           (b.video_id, b.seconds, end, title, tag)).lastrowid
    conn.commit()
    return mid


@router.get('/markers')
def markers_get(video_id: str = Query(...), model=Depends(get_model)):
    try:
        conn = _conn()
        import chapters
        ch = chapters.counts(conn, [video_id])[0].get(video_id)        # the list's Chapters column (file checked on open)
        return {'success': True, 'markers': list_markers(conn, video_id), 'tags': tag_vocab(conn), 'chapters': ch}
    except Exception as e:
        return _err(e)


@router.post('/markers')
def markers_save(body: MarkerBody, model=Depends(get_model)):
    try:
        conn = _conn()
        mid = save_marker(conn, body)
        return {'success': True, 'id': mid, 'markers': list_markers(conn, body.video_id)}
    except Exception as e:
        return _err(e)


@router.post('/markers/delete')
def markers_delete(body: MarkerDeleteBody, model=Depends(get_model)):
    try:
        conn = _conn()
        ensure_markers(conn)
        row = conn.execute('SELECT video_id FROM video_markers WHERE id = ?', (body.id,)).fetchone()
        import chapters
        chapters.dismiss(conn, body.id)              # a deleted chapter marker isn't imported again
        conn.execute('DELETE FROM video_markers WHERE id = ?', (body.id,))
        conn.commit()
        return {'success': True, 'markers': list_markers(conn, row[0]) if row else []}
    except Exception as e:
        return _err(e)


class ChapterScanBody(BaseModel):
    libraries: Optional[List[str]] = None     # these libraries' files (a group: its libraries)
    paths: Optional[List[str]] = None         # ...or these files
    label: str = ''                           # what the header chip says it's checking


@router.post('/chapters/scan')
def chapters_scan(body: Optional[ChapterScanBody] = None, model=Depends(get_model)):
    """Import chapters (background): from every file not checked yet, or from some libraries / files."""
    import chapters
    ensure_markers(_conn())
    b = body or ChapterScanBody()
    started = chapters.bulk.start(lambda: _model.db.get_connection(), libraries=b.libraries, paths=b.paths, label=b.label)
    return {'success': True, 'started': started, 'status': chapters.bulk.status()}


class ChapterCountsBody(BaseModel):
    video_ids: List[str]


@router.post('/chapters/counts')
def chapters_counts(body: ChapterCountsBody, model=Depends(get_model)):
    """Chapters / Markers for the videos on screen (refreshed after a chapter check)."""
    import chapters
    ch, mk = chapters.counts(_conn(), body.video_ids[:5000])
    return {'success': True, 'chapters': ch, 'markers': mk}


@router.get('/chapters/status')
def chapters_status(model=Depends(get_model)):
    import chapters
    return {'success': True, 'status': chapters.bulk.status()}


@router.post('/chapters/stop')
def chapters_stop(model=Depends(get_model)):
    import chapters
    chapters.bulk.stop()
    return {'success': True, 'status': chapters.bulk.status()}


def start_background():
    """Called once at server start: clean the HLS folder, start the monitor, test VAAPI."""
    import threading
    transcoder.manager.start()
    threading.Thread(target=transcoder.detect_hw, name='player-hw-detect', daemon=True).start()
