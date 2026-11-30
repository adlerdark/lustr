# This file is: ./routes/file_plans.py
"""Settings -> File Cleanup: merged files (mark duplicates), files to move, host paths, scripts.
See file_plans.py and host_paths.py."""
from typing import List, Optional

from fastapi import APIRouter
from pydantic import BaseModel

import file_plans
import host_paths
from config import DATA_DIR, MEDIA_ROOTS, VERSION

router = APIRouter(prefix='/api/plans', tags=['file cleanup'])
_model = None


def set_model(model):
    global _model
    _model = model


def _conn():
    return _model.db.get_connection()


def _roots():
    import db_maintenance
    return db_maintenance.roots_from(_model.libraries)


def _maps(conn):
    return host_paths.get(conn)


def _err(e):
    return {'success': False, 'error': str(e)}


# ---------------------------------------------------------------------------
# host paths
# ---------------------------------------------------------------------------
class HostPathsBody(BaseModel):
    mappings: List[dict]


@router.get('/host-paths')
def host_paths_get():
    conn = _conn()
    extra = list(MEDIA_ROOTS) + [DATA_DIR] + [p for ps in (_model.libraries or {}).values() for p in ps or []]
    return {'success': True, 'mappings': host_paths.get(conn), 'detected': host_paths.detected(extra),
            'data_dir': DATA_DIR, 'libraries': {n: list(ps or []) for n, ps in (_model.libraries or {}).items()}}


@router.post('/host-paths')
def host_paths_save(body: HostPathsBody):
    try:
        return {'success': True, 'mappings': host_paths.save(_conn(), body.mappings)}
    except ValueError as e:
        return _err(e)


# ---------------------------------------------------------------------------
# lists
# ---------------------------------------------------------------------------
@router.get('/merged')
def merged(library: Optional[str] = None, q: Optional[str] = None, show: str = 'all', offset: int = 0, limit: int = 200):
    try:
        conn = _conn()
        return {'success': True, **file_plans.merged(conn, _roots(), _maps(conn), library, q, show, offset, limit)}
    except Exception as e:
        return _err(e)


@router.get('/moves')
def moves():
    try:
        conn = _conn()
        return {'success': True, 'items': file_plans.moves(conn, _roots(), _maps(conn)),
                'libraries': {name: list(paths or []) for name, paths in (_model.libraries or {}).items()}}
    except Exception as e:
        return _err(e)


@router.get('/marks')
def marks(paths: str = ''):
    """{path: 'delete' | 'move'} for these files (newline-separated): the right-click menu."""
    pm = file_plans.plan_map(_conn())
    return {'success': True, 'marks': {p: pm[p]['action'] for p in paths.split('\n') if p in pm}}


@router.get('/files')
def files_of(paths: str = ''):
    """The live files of the videos these files belong to (right-click -> Mark for move)."""
    conn = _conn()
    pm = file_plans.plan_map(conn)
    out = []
    for p in [p for p in paths.split('\n') if p]:
        r = conn.execute('SELECT video_id FROM file_versions WHERE path = ?', (p,)).fetchone()
        if not r or any(v['video_id'] == r[0] for v in out):
            continue
        files = [{'path': f[0], 'is_preferred': bool(f[1]), 'resolution': f[2], 'file_size': f[3],
                  'mark': (pm.get(f[0]) or {}).get('action')}
                 for f in conn.execute('SELECT path, is_preferred, resolution, file_size FROM file_versions '
                                       'WHERE video_id = ? AND deleted_at IS NULL ORDER BY is_preferred DESC, part, path', (r[0],))]
        out.append({'video_id': r[0], 'files': files})
    return {'success': True, 'videos': out}


# ---------------------------------------------------------------------------
# marking
# ---------------------------------------------------------------------------
class PathsBody(BaseModel):
    paths: List[str]
    action: Optional[str] = None
    folder: Optional[str] = None


@router.post('/mark-delete')
def mark_delete(body: PathsBody):
    try:
        return {'success': True, 'marked': file_plans.mark_delete(_conn(), body.paths)}
    except ValueError as e:
        return _err(e)


@router.post('/mark-move')
def mark_move(body: PathsBody):
    try:
        if body.folder:
            file_plans.set_target(_conn(), [], body.folder, _roots())         # checks the folder
        return {'success': True, 'marked': file_plans.mark_move(_conn(), body.paths, body.folder)}
    except ValueError as e:
        return _err(e)


@router.post('/unmark')
def unmark(body: PathsBody):
    return {'success': True, 'unmarked': file_plans.unmark(_conn(), body.paths, body.action)}


@router.post('/target')
def target(body: PathsBody):
    try:
        return {'success': True, 'updated': file_plans.set_target(_conn(), body.paths, body.folder, _roots())}
    except ValueError as e:
        return _err(e)


class PrimaryBody(BaseModel):
    video_id: str
    path: str


@router.post('/primary')
def primary(body: PrimaryBody):
    """Make this the video's primary file; a primary file is never a duplicate to delete."""
    conn = _conn()
    file_plans.unmark(conn, [body.path], 'delete')
    ok = _model.db.set_preferred_version(body.video_id, body.path)
    return {'success': bool(ok)} if ok else _err('Could not set the primary file')


# ---------------------------------------------------------------------------
# scripts and rescans
# ---------------------------------------------------------------------------
def _action(a):
    if a not in ('delete', 'move'):
        raise ValueError('action must be delete or move')
    return a


@router.get('/preview')
def preview(action: str):
    try:
        conn = _conn()
        return {'success': True, **file_plans.preview(conn, _action(action), _roots(), _maps(conn), DATA_DIR)}
    except Exception as e:
        return _err(e)


@router.post('/script')
def script(body: PathsBody):
    try:
        conn = _conn()
        return {'success': True, **file_plans.write_script(conn, _action(body.action), _roots(), _maps(conn), DATA_DIR, VERSION)}
    except ValueError as e:
        return _err(e)


@router.get('/scripts')
def scripts():
    return {'success': True, 'scripts': file_plans.list_scripts(DATA_DIR, _maps(_conn())),
            'folder_host': host_paths.to_host(DATA_DIR + '/' + file_plans.SCRIPTS_SUBDIR, _maps(_conn()))}


@router.get('/rescan-folders')
def rescan_folders(action: str):
    try:
        return {'success': True, 'folders': file_plans.affected_folders(_conn(), _roots(), _action(action))}
    except ValueError as e:
        return _err(e)
