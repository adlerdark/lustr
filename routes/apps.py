# This file is: ./routes/apps.py
"""Settings -> Other apps: the companion apps and the addresses of your copies. See companion_apps.py."""
from typing import Dict

from fastapi import APIRouter
from pydantic import BaseModel

import companion_apps
from config import MEDIA_ROOTS

router = APIRouter(prefix='/api/apps', tags=['other apps'])
_model = None


def set_model(model):
    global _model
    _model = model


class AppsBody(BaseModel):
    apps: Dict[str, dict]


@router.get('')
def apps_get():
    return {'success': True, 'apps': companion_apps.listing(_model.db.get_connection(), MEDIA_ROOTS)}


@router.post('')
def apps_save(body: AppsBody):
    conn = _model.db.get_connection()
    try:
        companion_apps.save(conn, body.apps)
    except ValueError as e:
        return {'success': False, 'error': str(e)}
    return {'success': True, 'apps': companion_apps.listing(conn, MEDIA_ROOTS)}


@router.get('/sample')
def apps_sample(folder: str):
    """A video under this lustr folder, for Settings -> Other apps -> Xcode -> Folders -> Check."""
    path = companion_apps.sample_file(_model.db.get_connection(), folder)
    return {'success': bool(path), 'path': path, **({} if path else {'error': f'lustr has no videos under {folder}'})}
