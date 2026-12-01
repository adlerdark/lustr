# This file is: ./routes/videos.py

"""
Video listing and search routes.
"""

import functools
import os
import re
import urllib.parse
import threading
import time
from fastapi import APIRouter, Depends, HTTPException, Request
from typing import Optional, List, Dict, Tuple, Any
from functools import lru_cache
from helpers import check_auth, get_file_data, get_thumbnail_path
from media_handler import MediaHandler
import video_parts
from search_parser import SearchParser
from config import USE_SQLITE, LIST_FIELDS, HIDE_ZERO_LENGTH_DEFAULT

router = APIRouter(prefix="/api", tags=["videos"])

# Male Cast (ext_db.py): men in straight scenes stay in the cast but don't count
# when sorting by Cast. Falls back to the plain cast if ext_db isn't available.
try:
    from ext_db import male_cast_for_video as _male_cast_for_video, _male_invalidate
except Exception:
    try:
        from routes.ext_db import male_cast_for_video as _male_cast_for_video, _male_invalidate
    except Exception:
        _male_cast_for_video = _male_invalidate = None


# Merging files into one video: the scene link (video_ext_link) and Male Cast marks
# (video_cast_role) are kept per video, so they're carried over by hand.
def _table_exists(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def _merge_links(conn, video_ids):
    """video_id -> its video_ext_link row (dict), for the linked ones."""
    if not video_ids or not _table_exists(conn, 'video_ext_link'):
        return {}
    ids = list(video_ids)
    rows = conn.execute(f'SELECT * FROM video_ext_link WHERE video_id IN ({",".join("?" * len(ids))})', ids).fetchall()
    return {r['video_id']: dict(r) for r in rows}


def _merge_link_key(link):
    return (link.get('ext_source'), link.get('ext_id'), link.get('ext_kind') or 'scene')


def _merge_men(conn, video_ids):
    """Cast ids marked Male Cast on any of these videos."""
    if not video_ids or not _table_exists(conn, 'video_cast_role'):
        return set()
    ids = list(video_ids)
    return {r[0] for r in conn.execute(f'SELECT cast_id FROM video_cast_role WHERE video_id IN ({",".join("?" * len(ids))})', ids)}


def _merge_move_rows(conn, video_id, old_ids):
    """Markers, watch stats, playlist entries, clips, captions and the rest follow the files into the
    merged video. Runs before the old videos are deleted (playlist entries would cascade away)."""
    old = [v for v in old_ids if v != video_id]
    if not old:
        return
    ph = ','.join('?' * len(old))
    # Play counts / time / the watch log: _relink_plays() after the files have moved
    if _table_exists(conn, 'video_captions'):              # the CC badge: every language either one had
        rows = conn.execute(f'SELECT langs, sources FROM video_captions WHERE video_id IN ({ph}, ?)', old + [video_id]).fetchall()
        if rows:
            langs = sorted({x for r in rows for x in (r[0] or '').split(',') if x})
            sources = sorted({x for r in rows for x in (r[1] or '').split(',')})
            conn.execute('INSERT OR REPLACE INTO video_captions (video_id, langs, sources) VALUES (?, ?, ?)',
                         (video_id, ','.join(langs), ','.join(sources)))
            conn.execute(f'DELETE FROM video_captions WHERE video_id IN ({ph})', old)
    # one row per (key, video): keep the merged video's / the first one, drop the doubles
    for table in ('playlist_items', 'marker_dismissed', 'video_ext_bulk_log', 'video_movie'):
        if _table_exists(conn, table):
            conn.execute(f'UPDATE OR IGNORE {table} SET video_id = ? WHERE video_id IN ({ph})', [video_id] + old)
            conn.execute(f'DELETE FROM {table} WHERE video_id IN ({ph})', old)
    for table in ('video_markers', 'clips', 'file_changes'):
        if _table_exists(conn, table):
            conn.execute(f'UPDATE {table} SET video_id = ? WHERE video_id IN ({ph})', [video_id] + old)
    if _table_exists(conn, 'video_markers'):               # the same marker on both copies -> once
        conn.execute("""DELETE FROM video_markers WHERE video_id = ? AND id NOT IN (
                          SELECT MIN(id) FROM video_markers WHERE video_id = ?
                          GROUP BY seconds, COALESCE(end_seconds, -1), COALESCE(title, ''), COALESCE(tag, ''))""",
                     (video_id, video_id))
    conn.commit()


def _relink_plays(model):
    """Play History: plays of videos that are gone (merged, split, re-linked) follow their files."""
    try:
        import library_stats
        if library_stats.relink_plays(model.db.get_connection()):
            import home
            home.invalidate()
    except Exception as e:
        print(f"[play history] relink failed: {e}")


def _snapshot_deleted(conn, video_id):
    """Play History: keep what a played video was (title / cast / library) before it's deleted."""
    try:
        import library_stats
        library_stats.snapshot_videos(conn, [video_id], deleted=True)
    except Exception as e:
        print(f"[play history] snapshot failed: {e}")


def _merge_carry_over(conn, video_id, link, men, old_ids):
    """Give the merged video the chosen link and its Male Cast marks; drop rows of videos that are gone."""
    if link:
        cols = [c for c in link if c != 'video_id']
        conn.execute(f'INSERT OR REPLACE INTO video_ext_link (video_id, {", ".join(cols)}) VALUES (?, {", ".join("?" * len(cols))})',
                     [video_id] + [link[c] for c in cols])
    gone = [v for v in old_ids if v != video_id and not conn.execute('SELECT 1 FROM videos WHERE video_id = ?', (v,)).fetchone()]
    for table in ('video_ext_link', 'video_cast_role'):
        if gone and _table_exists(conn, table):
            conn.execute(f'DELETE FROM {table} WHERE video_id IN ({",".join("?" * len(gone))})', gone)
    for cid in men:
        if conn.execute('SELECT 1 FROM video_cast_junction WHERE video_id = ? AND cast_id = ?', (video_id, cid)).fetchone():
            conn.execute('INSERT OR IGNORE INTO video_cast_role (video_id, cast_id) VALUES (?, ?)', (video_id, cid))
    conn.commit()
    if men and _male_invalidate:
        _male_invalidate()


# Sorting: some list-view columns aren't stored fields (CC, Versions, Male Cast), some are
# named differently (Fav, Date Edited), and some are text that must sort as numbers.
_SORT_ALIASES = {'fav': 'favorite', 'date_edited': 'date_last_edited'}
_SIZE_UNITS = {'b': 1, 'kb': 1024, 'mb': 1024 ** 2, 'gb': 1024 ** 3, 'tb': 1024 ** 4}


def _sort_field_of(sort_by):
    f = (sort_by or '').lower().replace(' ', '_')
    return _SORT_ALIASES.get(f, f)


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _size_bytes(v):
    m = re.match(r'\s*([\d.,]+)\s*([kmgt]?b)?', str(v or ''), re.I)
    if not m:
        return None
    n = _num(m.group(1).replace(',', ''))
    return None if n is None else n * _SIZE_UNITS.get((m.group(2) or 'b').lower(), 1)


def _resolution_num(v):
    t = str(v or '').strip().lower()
    if t in ('4k', 'uhd'):
        return 2160.0
    if t in ('8k',):
        return 4320.0
    m = re.match(r'(\d+)\s*x\s*(\d+)', t) or re.match(r'(\d+)', t)
    return float(m.group(m.lastindex)) if m else None


_SORT_NUMBERS = {
    'cc': _num, 'chapters': _num, 'markers': _num, 'versions': _num, 'favorite': _num, 'rating': _num, 'year': _num,
    'file_size': _size_bytes, 'resolution': _resolution_num,
    'total_bitrate': lambda v: _num(re.sub(r'[^\d.]', '', str(v or '')) or None),
}


def _prepare_sort(conn, rows, field):
    """Fill in a computed sort value (CC, Versions, Male Cast) on the rows being sorted."""
    if not rows:
        return
    if field == 'cc':
        try:
            have = {r[0] for r in conn.execute('SELECT video_id FROM video_captions')}
        except Exception:
            have = set()
        for r in rows:
            r['cc'] = 1 if r.get('video_id') in have else 0
    elif field in ('chapters', 'markers'):
        import chapters
        ch, mk = chapters.counts(conn)
        for r in rows:
            r['chapters'], r['markers'] = ch.get(r.get('video_id')), mk.get(r.get('video_id'), 0)
    elif field == 'versions':
        counts = {r[0]: r[1] for r in conn.execute('SELECT video_id, COUNT(*) FROM file_versions '
                                                   'WHERE deleted_at IS NULL GROUP BY video_id')}
        for r in rows:
            r['versions'] = counts.get(r.get('video_id'), 1)
    elif field == 'male_cast' and _male_cast_for_video:
        for r in rows:
            r['male_cast'] = sorted(_male_cast_for_video(r.get('video_id')) or [])
    elif field == 'movie':                                  # by movie, then scene / part (movies.py)
        import movies
        need = [r for r in rows if 'movie' not in r]
        movies.add_movie_info(conn, need)
        for r in rows:
            r['_movie_sort'] = movies.sort_label(r)


@functools.lru_cache(maxsize=200000)
def _fold(text):
    """Lowercase without accents, so 'Émilie' sorts with the E's (not after Z). Cached: the same
    titles are sorted on every page load."""
    if text.isascii():
        return text.lower()
    import unicodedata
    t = unicodedata.normalize('NFKD', text.lower())
    return ''.join(ch for ch in t if not unicodedata.combining(ch))


def _sort_key(field):
    """-> key function: (0,) for empty values, (1, value) otherwise, so types never mix."""
    to_num = _SORT_NUMBERS.get(field)

    def key(item):
        val = item.get('_movie_sort' if field == 'movie' else field)
        if field == 'cast':
            val = _without_male_cast(item, val)
        if to_num:
            n = to_num(val)
            return (0, 0.0) if n is None else (1, n)
        if isinstance(val, list):
            val = ', '.join(sorted((str(x) for x in val), key=_fold))
        if val is None or val == '':
            return (0, '')
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return (1, f'{float(val):020.6f}')
        return (1, _fold(str(val)))
    return key


_LETTER_FIELDS = ('title', 'cast', 'filename')

# Sorts done by SQLite (ORDER BY ... LIMIT): plain ASCII text, where LOWER() sorts like _fold
_SQL_SORTS = {'date_created': 'fv.date_created', 'date_modified': 'fv.date_modified',
              'date_added': 'v.date_added', 'date_last_edited': 'v.date_last_edited'}


def _scalar_sort_column(db, field):
    """'fv.title AS title'-style select item for a sort field that is one of get_file's plain columns, or None."""
    for item in db.FILE_SCALAR_COLUMNS.split(','):
        expr = item.strip()
        name = expr.split(' AS ')[-1].split('.')[-1].strip()
        if name == field and name not in ('path', 'video_id'):
            return expr
    return None


def _letter_of(k):
    """'#' or 'A'-'Z' for a sort key from _sort_key (accents ignored: 'Émilie' -> E)."""
    import unicodedata
    if not k or k[0] == 0:
        return '#'
    ch = unicodedata.normalize('NFKD', str(k[1]).strip())[:1].upper()
    return ch if 'A' <= ch <= 'Z' else '#'


def _letter_index(rows, field, offset=0):
    """[{letter, index}] - where each letter starts in the already sorted rows (letter jump bar)."""
    if field not in _LETTER_FIELDS:
        return []
    key, out, seen = _sort_key(field), [], set()
    for i, r in enumerate(rows):
        L = _letter_of(key(r))
        if L not in seen:
            seen.add(L)
            out.append({'letter': L, 'index': i + offset})
    return out


def _without_male_cast(item, val):
    if not _male_cast_for_video or not isinstance(val, list):
        return val
    men = _male_cast_for_video(item.get('video_id'))
    if not men:
        return val
    rest = [c for c in val if c not in men]
    return rest or val


# Scene links (ext_db.py): the scene:linked / unlinked / review / stashdb / tpdb search
# keyword. It isn't a metadata field, so it's taken out of field_filters right after
# parsing and applied on its own. Ignored if ext_db isn't available.
try:
    from ext_db import scene_filter_sql as _scene_filter_sql, scene_filter_paths as _scene_filter_paths
except Exception:
    _scene_filter_sql = _scene_filter_paths = None


def _pop_scene_filter(field_filters):
    """Remove the scene: keyword from parsed filters -> its value (lowercase) or None."""
    vals = field_filters.pop('scene', None)
    for group in field_filters.get('__or_groups__') or []:
        group.pop('scene', None)
    if not vals:
        return None
    v = vals[0] if isinstance(vals, list) else vals
    if isinstance(v, tuple):
        v = v[1]
    return str(v).strip().lower() or None


RES_MINIMUMS = {'4k': 2160, 'hd': 670, 'sdhigh': 540, 'sdlow': 1}       # 670: cropped 720p (1280x674) is still HD


def _pop_resolution_filter(field_filters):
    """res:4k / hd / sdhigh / sdlow -> the lowest resolution to show, removed from the parsed filters."""
    vals = field_filters.pop('res', None)
    for group in field_filters.get('__or_groups__') or []:
        group.pop('res', None)
    if field_filters.get('__or_groups__') is not None:
        field_filters['__or_groups__'] = [g for g in field_filters['__or_groups__'] if g]
    if not vals:
        return None
    v = vals[0] if isinstance(vals, list) else vals
    return RES_MINIMUMS.get(str(v[1] if isinstance(v, tuple) else v).strip().lower())


def _pop_rating_filter(field_filters):
    """stars:4 -> 4.0, the lowest rating to show (the sidebar's Min rating), removed from the parsed filters."""
    vals = field_filters.pop('stars', None)
    for group in field_filters.get('__or_groups__') or []:
        group.pop('stars', None)
    if field_filters.get('__or_groups__') is not None:
        field_filters['__or_groups__'] = [g for g in field_filters['__or_groups__'] if g]
    if not vals:
        return None
    v = vals[0] if isinstance(vals, list) else vals
    try:
        n = float(str(v[1] if isinstance(v, tuple) else v).strip().lstrip('>=').strip())
    except ValueError:
        return None
    return n if n > 0 else None


def _add_rating_condition(minimum, conditions, params, col='v.rating'):
    if minimum:
        conditions.append(f"({col} IS NOT NULL AND {col} != '' AND CAST({col} AS REAL) >= ?)")
        params.append(minimum)


def _add_resolution_condition(minimum, conditions, params, conn, col='v.video_id'):
    """A video goes by its preferred version, the one its badge shows."""
    if not minimum:
        return
    values = [r[0] for r in conn.execute('SELECT DISTINCT resolution FROM file_versions')
              if (_resolution_num(r[0]) or 0) >= minimum]
    conditions.append(f"{col} IN (SELECT video_id FROM file_versions WHERE is_preferred = 1 AND deleted_at IS NULL "
                      f"AND resolution IN ({','.join('?' * len(values)) or 'NULL'}))")
    params.extend(values)


def _pop_movie_filter(field_filters):
    """movie:"Name" / movie:yes / movie:no -> its values, removed from the parsed filters (movies.py)."""
    vals = field_filters.pop('movie', None)
    for group in field_filters.get('__or_groups__') or []:
        group.pop('movie', None)
    if not vals:
        return None
    return vals if isinstance(vals, list) else [vals]


def _pop_captions_filter(field_filters):
    """captions:yes / captions:no (or cc:) -> True / False / None, removed from the parsed filters."""
    val = None
    for key in ('captions', 'cc'):
        vals = field_filters.pop(key, None)
        for group in field_filters.get('__or_groups__') or []:
            group.pop(key, None)
        if vals:
            v = vals[0] if isinstance(vals, list) else vals
            v = str(v[1] if isinstance(v, tuple) else v).strip().lower()
            val = v not in ('no', 'none', 'false', '0', 'off', 'n')
    if field_filters.get('__or_groups__') is not None:
        field_filters['__or_groups__'] = [g for g in field_filters['__or_groups__'] if g]
    return val


def _pop_said_filter(field_filters):
    """said:word / said:"a phrase" / said:danc* - what's said in the captions (subtitle_search.py)
    -> [search text per value] (all of them: said:a said:b), or None; removed from the parsed filters."""
    vals = field_filters.pop('said', None)
    for group in field_filters.get('__or_groups__') or []:
        group.pop('said', None)
    if field_filters.get('__or_groups__') is not None:
        field_filters['__or_groups__'] = [g for g in field_filters['__or_groups__'] if g]
    if not vals:
        return None
    out = []
    for v in vals if isinstance(vals, list) else [vals]:
        if isinstance(v, tuple):                                    # ('EXACT', 'a phrase')
            out.append('"' + str(v[1]).replace('"', '') + '"')
        elif str(v).strip():
            out.append(str(v).strip())
    return out or None


def _said_sql(values, col='v.video_id'):
    """-> (sql, params): the videos whose captions have all of these (nothing searchable: none).
    (said:a OR said:b is the boolean search's: one value per said: there.)"""
    import subtitle_search
    subtitle_search.ensure_schema(_model.db.get_connection())
    parts, params = [], []
    for v in values or []:
        sql, p = subtitle_search.video_sql(subtitle_search.terms(v), col)
        if sql:
            parts.append(sql)
            params.extend(p)
    return ('(' + ' AND '.join(parts) + ')', params) if parts else ('0', [])


def _add_chapter_info(conn, items):
    """Chapters / Markers columns (chapters.py)."""
    try:
        import chapters
        chapters.add_info(conn, items)
    except Exception as e:
        print(f"chapter info unavailable: {e}")


def _pop_chapters_filter(field_filters):
    """chapters:yes|no (chapters in the file) / markers:yes|no (any marker, yours or made from chapters)
    -> [(kind, has)], removed from the parsed filters (chapters.py)."""
    out = []
    for key, kind in (('chapters', 'file'), ('markers', 'markers')):
        vals = field_filters.pop(key, None)
        for group in field_filters.get('__or_groups__') or []:
            group.pop(key, None)
        if vals:
            v = vals[0] if isinstance(vals, list) else vals
            v = str(v[1] if isinstance(v, tuple) else v).strip().lower()
            out.append((kind, v not in ('no', 'none', 'false', '0', 'off', 'n')))
    if field_filters.get('__or_groups__') is not None:
        field_filters['__or_groups__'] = [g for g in field_filters['__or_groups__'] if g]
    return out


def _chapters_sql(filters, col='v.video_id'):
    import chapters
    conn = _model.db.get_connection()
    return [chapters.filter_sql(conn, kind, has, col) for kind, has in filters]


def _captions_sql(has, col='v.video_id'):
    """-> SQL condition (the list of captioned videos is kept by routes/captions.py)."""
    _model.db.get_connection().execute('CREATE TABLE IF NOT EXISTS video_captions (video_id TEXT PRIMARY KEY, langs TEXT, '
                                       'sources TEXT, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)')
    return f"{col} {'IN' if has else 'NOT IN'} (SELECT video_id FROM video_captions)"


def _add_scene_condition(kind, conditions, params, col='v.video_id'):
    if not kind or not _scene_filter_sql:
        return
    try:
        cond = _scene_filter_sql(kind, col)
    except Exception as e:
        print(f"scene filter unavailable: {e}")
        return
    if cond:
        conditions.append(cond[0])
        params.extend(cond[1])

def _add_display_condition(conditions, params, model, col='v.video_id', lib_col='v.library'):
    """The current user's library-type / orientation display filter (display_filter.py)."""
    import display_filter
    sql, p = display_filter.condition(model.db.get_connection(), model, col=col, lib_col=lib_col)
    if sql:
        conditions.append(sql)
        params.extend(p)

# Global references (will be set by web_server.py)
_model = None
_watch_history = None
_filter_cache = {}
_scope_cache = {}   # (library, query, favorites, length, display) -> every tag / site in that scope
_cache_lock = threading.Lock()
CACHE_TTL = 30  # seconds - increased from 2 for better performance


def get_available_filters_cached(
    library, query, tags, tags_exclude, sites, sites_exclude, favorites_only, length_filter
):
    """Cache wrapper for available_filters (CACHE_TTL seconds)."""
    import display_filter
    cache_key = (library, query, tags, tags_exclude, sites, sites_exclude, favorites_only, length_filter,
                 display_filter.cache_key(_model.db.get_connection()) if _model and USE_SQLITE else '')
    
    with _cache_lock:
        if cache_key in _filter_cache:
            cached_result, timestamp = _filter_cache[cache_key]
            if time.time() - timestamp < CACHE_TTL:
                return cached_result
    
    # Computed outside the lock: one slow count doesn't hold up every other request
    result = _get_available_filters_uncached(
        library, query, tags, tags_exclude, sites, sites_exclude, favorites_only, length_filter
    )
    
    with _cache_lock:
        _filter_cache[cache_key] = (result, time.time())
        
        # Clean old entries (keep only last 50)
        if len(_filter_cache) > 50:
            sorted_items = sorted(_filter_cache.items(), key=lambda x: x[1][1])
            _filter_cache.clear()
            _filter_cache.update(dict(sorted_items[-25:]))
    
    return result


def clear_filter_caches():
    """Forget cached sidebar counts and scopes (after tags / sites / files change)."""
    with _cache_lock:
        _filter_cache.clear()
        _scope_cache.clear()

def get_model():
    """Dependency function to get model."""
    return _model

def get_watch_history():
    """Dependency function to get watch_history."""
    return _watch_history

def set_model(model):
    """Set the model instance."""
    global _model
    _model = model

def set_watch_history(watch_history):
    """Set the watch_history instance."""
    global _watch_history
    _watch_history = watch_history


def _like_pattern(value):
    """A search value with * / % wildcards -> its LIKE pattern (ESCAPE '\\'; _ stays literal), else None."""
    if '*' not in value and '%' not in value:
        return None
    return value.replace('\\', '\\\\').replace('_', '\\_').replace('*', '%')


def _value_match_sql(col, values):
    """LOWER(col) is one of these search values, or matches one with wildcards (jane*, *tube) -> (sql, params)."""
    exact, parts, params = [], [], []
    for v in _unwrap_values(values):
        pat = _like_pattern(v)
        if pat is None:
            exact.append(v)
        else:
            parts.append(f"LOWER({col}) LIKE ? ESCAPE '\\'")
            params.append(pat)
    if exact:
        parts.insert(0, f"LOWER({col}) IN ({','.join('?' * len(exact))})")
        params[:0] = exact
    return '(' + (' OR '.join(parts) or '0') + ')', params


def _path_match_sql(values, col='fv.path'):
    """path:2023 / path:(a,b) / path:clips/*2023: paths containing any of them (* = any characters) -> (sql, params)."""
    vals = _unwrap_values(values if isinstance(values, list) else [values])
    conds, params = [], []
    for v in vals:
        v = v.strip().replace('\\', '/')
        if v:
            conds.append(f"{col} LIKE ? ESCAPE '\\'")
            params.append('%' + (_like_pattern(v) or v.replace('_', '\\_').replace('%', '\\%')) + '%')
    return '(' + (' OR '.join(conds) or '1') + ')', params


def _cast_match_sql(names):
    """SQL (on vc.value) matching these lowercase names, plus their numbered same-name performers.
    A name with wildcards (jane*) matches as a pattern, the numbered ones too."""
    conds, params = [], []
    for n in names:
        pat = _like_pattern(n)
        if pat is not None:
            conds.append("(LOWER(vc.value) LIKE ? ESCAPE '\\' OR LOWER(vc.value) LIKE ? ESCAPE '\\')")
            params += [pat, pat + ' (%)']
            continue
        conds.append("(LOWER(vc.value) = ? OR LOWER(vc.value) LIKE ? ESCAPE '\\')")
        esc = n.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        params += [n, esc + ' (%)']
    return ' OR '.join(conds) or '0', params


def _unwrap_values(values):
    """
    Unwrap field filter values, extracting the string from ('EXACT', str) tuples.
    The search parser emits tuples for quoted searches like cast:"Abella Danger".
    For SQL purposes (LOWER(x) IN (?)) we just need the lowercase string —
    the distinction between fuzzy and exact matching is handled at the Python
    filter layer, not in the SQL subqueries.
    """
    out = []
    for v in values:
        if isinstance(v, tuple):
            out.append(str(v[1]).lower())
        else:
            out.append(str(v).lower())
    return out


# ---------------------------------------------------------------------------
# boolean search: SearchParser.boolean_tree -> one SQL condition on v.video_id
# ---------------------------------------------------------------------------
_TABLE_NAME = re.compile(r'^[a-z0-9_]+$')


def _junction_sql(conn, field, match_sql):
    """v.video_id IN (the videos whose `field` has a value matching match_sql, on vt.value) - or None (no such field)."""
    if not _TABLE_NAME.match(field) or not _table_exists(conn, f'video_{field}_junction'):
        return None
    return (f'v.video_id IN (SELECT vj.video_id FROM video_{field}_junction vj '
            f'JOIN video_{field} vt ON vj.{field}_id = vt.id WHERE {match_sql})')


def _contains_pattern(value):
    """'%value%' for LIKE ... ESCAPE '\\' (* / % inside it stay wildcards)."""
    v = str(value).lower()
    return '%' + (_like_pattern(v) or v.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')) + '%'


def _text_sql(conn, word):
    """A plain word / "phrase": in the title, the path (filename and folders), or any value (cast, tags, site...)."""
    pat = _contains_pattern(word)
    parts, params = ["LOWER(COALESCE(v.title, '')) LIKE ? ESCAPE '\\'"], [pat]
    sub = ["SELECT video_id FROM file_versions WHERE deleted_at IS NULL AND LOWER(path) LIKE ? ESCAPE '\\'"]
    params.append(pat)
    for f in [x.lower() for x in LIST_FIELDS]:
        if _TABLE_NAME.match(f) and _table_exists(conn, f'video_{f}_junction'):
            sub.append(f"SELECT vj.video_id FROM video_{f}_junction vj JOIN video_{f} vt ON vj.{f}_id = vt.id "
                       f"WHERE LOWER(vt.value) LIKE ? ESCAPE '\\'")
            params.append(pat)
    parts.append('v.video_id IN (' + ' UNION '.join(sub) + ')')
    return '(' + ' OR '.join(parts) + ')', params


def _special_sql(conn, model, name, values):
    """library: / res: / stars: / scene: / captions: / chapters: / markers: / movie: / dates inside a boolean search."""
    ff, conds, params = {name: list(values)}, [], []
    if name == 'library':
        import library_scope
        names = _get_library_names(model, 'All Videos', _unwrap_values_raw(values))
        if names is None:
            return '1', []
        return library_scope.videos_in(names)
    if name == 'res':
        _add_resolution_condition(_pop_resolution_filter(ff), conds, params, conn)
    elif name == 'stars':
        _add_rating_condition(_pop_rating_filter(ff), conds, params)
    elif name == 'scene':
        _add_scene_condition(_pop_scene_filter(ff), conds, params)
    elif name == 'captions':
        cc = _pop_captions_filter(ff)
        if cc is not None:
            conds.append(_captions_sql(cc))
    elif name == 'said':
        said = _pop_said_filter(ff)
        if said:
            sql, p = _said_sql(said)
            conds.append(sql)
            params.extend(p)
    elif name in ('chapters', 'markers'):
        conds.extend(_chapters_sql(_pop_chapters_filter(ff)))
    elif name == 'movie':
        import movies
        msql, mparams = movies.filter_sql(_pop_movie_filter(ff))
        if msql:
            conds.append(msql)
            params.extend(mparams)
    else:                                                         # dates: 2024, 2024-03, 2024-03-15
        col = {'date_added': 'v.date_added', 'added': 'v.date_added'}.get(name)
        for val in _unwrap_values_raw(values):
            if col:
                conds.append(f'{col} LIKE ?')
            else:
                fcol = 'date_created' if name == 'date_created' else 'date_modified'
                conds.append(f'v.video_id IN (SELECT video_id FROM file_versions WHERE deleted_at IS NULL AND {fcol} LIKE ?)')
            params.append(str(val).strip() + '%')
    return ('(' + ' AND '.join(conds) + ')' if conds else '1'), params


def _unwrap_values_raw(values):
    return [str(v[1]) if isinstance(v, tuple) else str(v) for v in values]


def _bool_sql(conn, model, node):
    """A boolean search tree -> (sql on v.video_id, params)."""
    kind = node[0]
    if kind in ('and', 'or'):
        parts, params = [], []
        for kid in node[1]:
            sql, p = _bool_sql(conn, model, kid)
            parts.append(sql)
            params.extend(p)
        return '(' + (' AND ' if kind == 'and' else ' OR ').join(parts) + ')', params
    if kind == 'not':
        sql, p = _bool_sql(conn, model, node[1])
        return f'(NOT {sql})', p
    if kind == 'text':
        return _text_sql(conn, node[1])
    name, values = node[1], node[2]
    if name in SearchParser.SPECIAL_FIELDS:
        return _special_sql(conn, model, name, values)
    if name == 'path':
        sql, p = _path_match_sql(values, col='path')
        return f'v.video_id IN (SELECT video_id FROM file_versions WHERE deleted_at IS NULL AND {sql})', p
    if name == 'title':
        conds, p = [], []
        for v in _unwrap_values(values):
            conds.append("LOWER(COALESCE(v.title, '')) LIKE ? ESCAPE '\\'")
            p.append(_contains_pattern(v))
        return '(' + (' OR '.join(conds) or '0') + ')', p
    if name == 'year':
        vals = _unwrap_values(values)
        return f"(CAST(v.year AS TEXT) IN ({','.join('?' * len(vals)) or 'NULL'}))", vals
    if name == 'cast':
        csql, p = _cast_match_sql(_unwrap_values(values))
        return (f'v.video_id IN (SELECT vcj.video_id FROM video_cast_junction vcj JOIN video_cast vc ON vcj.cast_id = vc.id '
                f'WHERE {csql})'), p
    import fields
    if name in fields.hidden_fields():                               # hidden in Settings: its values aren't searched
        return '0', []
    match_sql, p = _value_match_sql('vt.value', values)
    sql = _junction_sql(conn, name, match_sql)
    return (sql, p) if sql else ('0', [])                           # a field lustr doesn't have: nothing matches


def _add_bool_condition(field_filters, conditions, params, conn, model):
    tree = field_filters.get('__bool__')
    if tree is not None:
        sql, p = _bool_sql(conn, model, tree)
        conditions.append(sql)
        params.extend(p)


def _bool_video_ids(conn, model, field_filters):
    """The videos a boolean search matches (the per-file paths), or None when it isn't one."""
    tree = field_filters.get('__bool__')
    if tree is None:
        return None
    sql, p = _bool_sql(conn, model, tree)
    return {r[0] for r in conn.execute(f'SELECT v.video_id FROM videos v WHERE {sql}', p)}


def _build_or_groups_sql(field_filters, conditions, params, video_id_col='v.video_id'):
    """
    Generate SQL conditions for field_filters, respecting cross-field OR groups.

    Uses the '__or_groups__' key produced by SearchParser.parse_query to group
    OR-connected terms (potentially across different fields) into a single OR
    subquery block, while AND-connected groups each produce a separate condition
    that is ANDed into the WHERE clause.

    Example: "face:braces OR face:goth OR cumshot:bukkake"
      → one OR block:  v.video_id IN (...face=braces...) OR v.video_id IN (...face=goth...)
                        OR v.video_id IN (...cumshot=bukkake...)
      → appended as a single conditions entry

    Falls back to flat AND-of-each-field behaviour for callers that don't pass
    or_groups (i.e. __or_groups__ is missing).
    """
    or_groups = field_filters.get('__or_groups__', None)
    skip_fields = {'cast', 'path', '__or_groups__', '__bool__'}

    # Flat fields not covered by or_groups (date, resolution, etc.) are
    # handled by their own dedicated blocks — we only deal with LIST_FIELDS here.
    list_fields_lower = [f.lower() for f in LIST_FIELDS]
    import fields as _fields
    hidden = set(_fields.hidden_fields())          # a hidden field's values aren't searched: nothing matches

    if or_groups is None:
        # Legacy path: AND all junction fields
        for field, values in field_filters.items():
            if field in skip_fields:
                continue
            if field.lower() in hidden:
                conditions.append('0')
                continue
            if field.lower() not in list_fields_lower:
                continue
            if not isinstance(values, list):
                values = [values]
            field_lower = field.lower()
            table_name = f'video_{field_lower}'
            junction_table = f'video_{field_lower}_junction'
            match_sql, match_params = _value_match_sql('vt.value', values)
            conditions.append(f"""
                {video_id_col} IN (
                    SELECT vj.video_id FROM {junction_table} vj
                    JOIN {table_name} vt ON vj.{field_lower}_id = vt.id
                    WHERE {match_sql}
                )
            """)
            params.extend(match_params)
        return

    # or_groups path: each group is ANDed; within a group, each {field:[values]}
    # is OR'd together.
    for group in or_groups:
        # Build one subquery per field in the group, OR them together
        group_subqueries = []
        group_params = []
        for field, values in group.items():
            if field in skip_fields:
                continue
            if field.lower() in hidden:
                group_subqueries.append('0')
                continue
            if field.lower() not in list_fields_lower:
                continue
            if not isinstance(values, list):
                values = [values]
            field_lower = field.lower()
            table_name = f'video_{field_lower}'
            junction_table = f'video_{field_lower}_junction'
            match_sql, match_params = _value_match_sql('vt.value', values)
            group_subqueries.append(f"""
                {video_id_col} IN (
                    SELECT vj.video_id FROM {junction_table} vj
                    JOIN {table_name} vt ON vj.{field_lower}_id = vt.id
                    WHERE {match_sql}
                )
            """)
            group_params.extend(match_params)

        if group_subqueries:
            conditions.append('(' + ' OR '.join(group_subqueries) + ')')
            params.extend(group_params)


def _get_videos_sql_fast(
    query, sort_by, desc, library, tags, tags_exclude, sites, sites_exclude,
    favorites_only, page, limit, hide_zero_length, length_filter, model, username, watch_history, seed=0, paths_only=False,
    parsed=None
):
    """
    SQL-optimized video list - uses same fast pattern as cast bio.
    
    Strategy:
    1. Build SQL query with JOINs (like cast bio)
    2. Get paths matching filters
    3. Load metadata only for results needed
    
    Expected speedup: 10-20x for large result sets
    """
    import os
    
    # Parse filter sets
    required_tags = set(t.strip().lower() for t in tags.split(',') if t.strip()) if tags else set()
    excluded_tags_set = set(t.strip().lower() for t in tags_exclude.split(',') if t.strip()) if tags_exclude else set()
    required_sites = set(s.strip().lower() for s in sites.split(',') if s.strip()) if sites else set()
    excluded_sites_set = set(s.strip().lower() for s in sites_exclude.split(',') if s.strip()) if sites_exclude else set()
    
    # parsed: what get_videos already worked out (a bare date is a date_added filter there)
    base_query, field_filters, library_filters = parsed or SearchParser.parse_query(query)
    scene_kind = _pop_scene_filter(field_filters)
    cc_filter = _pop_captions_filter(field_filters)
    said_filter = _pop_said_filter(field_filters)
    ch_filters = _pop_chapters_filter(field_filters)
    movie_filter = _pop_movie_filter(field_filters)
    res_min = _pop_resolution_filter(field_filters)
    stars_min = _pop_rating_filter(field_filters)
    import fields
    tag_fields = fields.sidebar_fields()          # the sidebar's Tags tab: single-word fields but Site and Cast
    
    conn = model.db.get_connection()
    cursor = conn.cursor()
    
    # Build WHERE conditions
    conditions = []
    params = []
    
    _add_library_condition(conditions, params, model, library, library_filters)
    conditions.append("fv.is_preferred = 1")
    conditions.append("fv.deleted_at IS NULL")
    _add_display_condition(conditions, params, model)
    if base_query:                                # words in the search box: the full-text index (search_index.py)
        import search_index
        text_sql, text_params = search_index.video_condition(base_query)
        if text_sql:
            conditions.append(text_sql)
            params.extend(text_params)
    
    if favorites_only:
        conditions.append("v.favorite = 1")
    
    if hide_zero_length not in ("hide", "show"):     # not given: the library's setting, else the default (as the slow path)
        lib_setting = model.library_settings.get(library, {}).get('hide_zero_length')
        hide_zero_length = lib_setting or HIDE_ZERO_LENGTH_DEFAULT
    if hide_zero_length == "hide":
        import library_stats
        conditions.append(library_stats.nonzero_length_sql('fv'))
    
    # Length filter (supports multiple ranges)
    if length_filter:
        try:
            ranges = [r.strip() for r in length_filter.split(',') if r.strip()]
            if ranges:
                length_conditions = []
                for range_str in ranges:
                    parts = range_str.split('-')
                    if len(parts) == 2:
                        min_seconds = int(parts[0])
                        max_seconds = int(parts[1])
                        
                        # Simple BETWEEN check with NULL handling
                        length_conditions.append("(fv.length_seconds IS NOT NULL AND fv.length_seconds BETWEEN ? AND ?)")
                        params.extend([min_seconds, max_seconds])
                
                if length_conditions:
                    # Combine with OR (any range matches)
                    conditions.append(f"({' OR '.join(length_conditions)})")
        except (ValueError, IndexError):
            # Invalid format, ignore
            pass
    
    # Cast filter
    if 'cast' in field_filters:
        cast_values = field_filters['cast']
        if not isinstance(cast_values, list):
            cast_values = [cast_values]
        
        # 'Jane Doe' also finds the same-name performers 'Jane Doe (1)', 'Jane Doe (2)', ...
        cast_names_sql, cast_params = _cast_match_sql(_unwrap_values(cast_values))
        conditions.append(f"""
            v.video_id IN (
                SELECT vcj.video_id 
                FROM video_cast_junction vcj
                JOIN video_cast vc ON vcj.cast_id = vc.id
                WHERE {cast_names_sql}
            )
        """)
        params.extend(cast_params)
    
    # Other field filters (respects cross-field OR groups)
    _build_or_groups_sql(field_filters, conditions, params, video_id_col='v.video_id')
    _add_bool_condition(field_filters, conditions, params, conn, model)
    _add_scene_condition(scene_kind, conditions, params)
    _add_resolution_condition(res_min, conditions, params, conn)
    _add_rating_condition(stars_min, conditions, params)
    if cc_filter is not None:
        conditions.append(_captions_sql(cc_filter))
    if said_filter:
        sql, p = _said_sql(said_filter)
        conditions.append(sql)
        params.extend(p)
    conditions.extend(_chapters_sql(ch_filters))
    if movie_filter:
        import movies
        msql, mparams = movies.filter_sql(movie_filter)
        if msql:
            conditions.append(msql)
            params.extend(mparams)

    if 'path' in field_filters:
        path_sql, path_params = _path_match_sql(field_filters['path'])
        conditions.append(path_sql)
        params.extend(path_params)

    # ── Date field filters ─────────────────────────────────────────────────────
    # Supports:  date_added:2024-03-15   date_added:2024-03   date_added:2024
    #            date_created:...        date_modified:...
    # A bare date in base_query (e.g. "2024-03-15") also searches only date_added
    # so it no longer pollutes results with videos merely modified on that date.
    DATE_FIELD_MAP = {
        'date_added':    'v.date_added',
        'added':         'v.date_added',
        'date_created':  'fv.date_created',
        'date_modified': 'fv.date_modified',
        'modified':      'fv.date_modified',
    }
    for filter_key, col in DATE_FIELD_MAP.items():
        if filter_key in field_filters:
            for val in field_filters[filter_key]:
                if isinstance(val, tuple):
                    val = val[1]
                val = str(val).strip()
                # Use LIKE so partial dates (year, year-month) work naturally
                conditions.append(f"{col} LIKE ?")
                params.append(f"{val}%")

    
    # Tag exclusions
    if excluded_tags_set:
        exclude_union_parts = []
        for field in tag_fields:
            table_name = f'video_{field}'
            junction_table = f'video_{field}_junction'
            exclude_tag_placeholders = ','.join(['?' for _ in excluded_tags_set])
            exclude_union_parts.append(f"""
                SELECT vtj.video_id
                FROM {junction_table} vtj
                JOIN {table_name} vt ON vtj.{field}_id = vt.id
                WHERE LOWER(vt.value) IN ({exclude_tag_placeholders})
            """)
        
        exclude_subquery = " UNION ".join(exclude_union_parts)
        conditions.append(f"v.video_id NOT IN ({exclude_subquery})")
        params.extend(list(excluded_tags_set) * len(tag_fields))
    
    # Site exclusions
    if excluded_sites_set:
        exclude_site_placeholders = ','.join(['?' for _ in excluded_sites_set])
        conditions.append(f"""
            v.video_id NOT IN (
                SELECT vsj.video_id
                FROM video_site_junction vsj
                JOIN video_site vs ON vsj.site_id = vs.id
                WHERE LOWER(vs.value) IN ({exclude_site_placeholders})
            )
        """)
        params.extend(list(excluded_sites_set))
    
    # Tag requirements
    for req_tag in required_tags:
        require_union_parts = []
        for field in tag_fields:
            table_name = f'video_{field}'
            junction_table = f'video_{field}_junction'
            require_union_parts.append(f"""
                SELECT vtj.video_id
                FROM {junction_table} vtj
                JOIN {table_name} vt ON vtj.{field}_id = vt.id
                WHERE LOWER(vt.value) = ?
            """)
        
        require_subquery = " UNION ".join(require_union_parts)
        conditions.append(f"v.video_id IN ({require_subquery})")
        params.extend([req_tag] * len(tag_fields))
    
    # Site requirements
    for req_site in required_sites:
        conditions.append(f"""
            v.video_id IN (
                SELECT vsj.video_id
                FROM video_site_junction vsj
                JOIN video_site vs ON vsj.site_id = vs.id
                WHERE LOWER(vs.value) = ?
            )
        """)
        params.append(req_site)
    
    where_clause = " AND ".join(conditions) if conditions else "1=1"
    db = model.db
    sort_field = _sort_field_of(sort_by)
    import library_stats
    special = library_stats.sort_field(sort_by)
    start = (page - 1) * limit

    if not special and not paths_only and sort_field in _SQL_SORTS:
        # Date sorts: sorted and paged by SQLite, so only this page's rows come back (the cost no
        # longer grows with the library). Same order as the Python sort below: empty values first
        # (last when descending), then the value, ties by path.
        col, d = _SQL_SORTS[sort_field], 'DESC' if desc else 'ASC'
        frm = f"FROM file_versions fv JOIN videos v ON fv.video_id = v.video_id WHERE {where_clause}"
        # (no DISTINCT needed: path is file_versions' key and each file joins one video)
        total = cursor.execute(f"SELECT COUNT(*) {frm}", params).fetchone()[0]
        page_rows = [{'path': r[0]} for r in cursor.execute(
            f"SELECT fv.path, ({col} IS NOT NULL AND {col} != '') AS has, LOWER({col}) AS k {frm} "
            f"ORDER BY has {d}, k {d}, fv.path LIMIT ? OFFSET ?", params + [limit, max(0, start)])]
        letters = []
    else:
        # 1. The matching rows with just what sorting needs (the sort column; a list field is only
        #    loaded when it is the sort column)
        sort_col = _scalar_sort_column(db, sort_field)
        cursor.execute(f"""
            SELECT DISTINCT fv.path, v.video_id{', ' + sort_col if sort_col else ''}
            FROM file_versions fv
            JOIN videos v ON fv.video_id = v.video_id
            WHERE {where_clause}
        """, params)
        rows = [dict(r) for r in cursor.fetchall()]
        if sort_field in db.FILE_LIST_FIELDS and rows:
            vids = {r['video_id'] for r in rows}
            values = db.list_values_by_video(sort_field, None if len(vids) > 5000 else vids)
            for r in rows:
                r[sort_field] = list(values.get(r['video_id'], []))
        _prepare_sort(cursor.connection, rows, sort_field)
        sort_key = _sort_key(sort_field)

        # 2. Sort and page
        if special:                                  # Recently Added / Most Played / Last Played / Random
            library_stats.special_sort(cursor.connection, rows, special, username, seed, desc)
        else:
            rows.sort(key=lambda r: r['path'])       # ties keep a stable order (by path) across pages
            rows.sort(key=sort_key, reverse=desc)
        if paths_only:                               # "select all N": every matching video, no records
            return {'paths': [{'path': r['path'], 'video_id': r.get('video_id')} for r in rows]}
        letters = [] if special else _letter_index(rows, sort_field)
        total = len(rows)
        page_rows = rows[start:start + limit]

    # 3. Full records for this page only (in one go: a few queries for the page, not ~19 per video)
    paginated_items = []
    records = db.get_files_bulk([row['path'] for row in page_rows]) if page_rows else {}
    for row in page_rows:
        path = row['path']
        file_data = records.get(path)
        if not file_data:
            continue
        
        # Get cache_id from database (explicit, unique per file_versions row),
        # falling back to MD5(filename) which is the legacy scheme thumbnails
        # were actually generated/keyed under for files with no explicit cache_id.
        cache_id = file_data.get('cache_id')
        if not cache_id:
            cache_id = MediaHandler._get_cache_key(path)
        
        item = file_data.copy()
        item.update({
            'type': 'file',
            'path': path,
            'filename': os.path.basename(path),
            'cache_id': cache_id,
            'thumb': get_thumbnail_path(cache_id),
            'supported': MediaHandler.is_browser_supported(
                file_data.get('extension', ''),
                file_data.get('codec', '')
            )
        })
        
        # Watch progress
        if username:
            progress = watch_history.get_progress(username, path)
            if progress:
                item['watch_progress'] = progress.get('progress', 0)
                item['watch_duration'] = progress.get('duration', 0)
        
        paginated_items.append(item)
    library_stats.add_play_stats(cursor.connection, username, paginated_items)   # Plays / Time Watched columns
    _add_chapter_info(cursor.connection, paginated_items)
    
    # Add version info
    for item in paginated_items:
        video_id = item.get('video_id')
        if video_id:
            try:
                versions = model.db.get_file_versions(video_id)
                video_parts.annotate(item, versions)               # 2+ versions, or a multi-part video's parts
                if item.get('versions'):
                    item['all_codecs'] = model.db.get_all_codecs_for_video(video_id)
            except:
                pass
    
    return {
        "items": paginated_items,
        "total": total,
        "page": page,
        "limit": limit,
        "stats": {"total_files": total, "filtered_files": total},
        "tags": {},
        "sites": {},
        "letters": letters
    }

@router.get("/video")
def get_video(request: Request, path: str, model = Depends(get_model)):
    """One video for File Info: the /api/videos item plus its library and every version's cache ID."""
    username = check_auth(request)
    import home
    item = home.card(model, path, username, get_watch_history())
    if not item:
        raise HTTPException(status_code=404, detail="Video not found")
    full = model.db.get_video_by_id(item['video_id']) if item.get('video_id') else None
    if full:
        item['library'] = full.get('library')
    versions = model.db.get_file_versions(item['video_id']) if item.get('video_id') else []
    for v in versions or []:
        v['cache_id'] = MediaHandler._get_cache_key(v['path'], cache_id=v.get('cache_id'))   # NULL = legacy filename key
    video_parts.annotate(item, versions)
    return item

@router.get("/corrupt")
def list_corrupt(request: Request, model = Depends(get_model)):
    """Settings -> Maintenance -> Corrupt files: every video tagged corrupt.file, with its files."""
    check_auth(request)
    import corrupt
    return {'items': corrupt.listing(model.db.get_connection()), 'tag': corrupt.TAG}

def _search_index_ready(model):
    """Bring the full-text index up to date for a search -> False while it isn't built yet (first start),
    so the search falls back to reading every record."""
    import search_index
    try:
        if not search_index.is_ready(model.db):
            return False
        search_index.refresh(model.db)
        return True
    except Exception as e:
        print(f"search index unavailable, using the slow search: {e}")
        return False


@router.get("/videos")
def get_videos(
    request: Request,
    model = Depends(get_model),
    query: Optional[str] = "", 
    sort_by: str = "Date Created", 
    desc: bool = True,
    library: str = "All Videos",
    tags: Optional[str] = None,  # Required tags (AND logic)
    tags_exclude: Optional[str] = None,  # Excluded tags (AND logic)
    sites: Optional[str] = None,  # Required sites (AND logic)
    sites_exclude: Optional[str] = None,  # Excluded sites (AND logic)
    tag_filter: Optional[str] = None,  # DEPRECATED: Keep for backward compatibility
    tag_exclude: Optional[str] = None,  # DEPRECATED: Keep for backward compatibility
    favorites_only: bool = False,
    page: int = 1,
    limit: int = 50,
    folder_mode: bool = False,
    current_folder: Optional[str] = None,
    hide_zero_length: Optional[str] = None,
    length_filter: Optional[str] = None,  # Format: "min-max" in seconds, e.g., "60-300"
    seed: int = 0,                        # Random sort: same order for one seed (stable paging)
    paths_only: bool = False,             # just {paths: [{path, video_id}]} for every match (select all N)
    watch_history = Depends(get_watch_history)
):
    """
    Enhanced video listing with advanced search capabilities.
    """
    username = check_auth(request)
    
    # Parse the search query for advanced features
    base_query, field_filters, library_filters = SearchParser.parse_query(query)
    
    # ===== FAST SQL PATH (like cast bio) =====
    # Use for simple searches without folder mode or text search
    # This is 10-20x faster than Python iteration

    # Detect bare date queries (e.g. "2024-03-15", "2024-03", "2024") and
    # convert to a date_added field filter so they don't match date_modified too.
    import re as _re
    if base_query and not field_filters.get('date_added') and not field_filters.get('added'):
        date_only = _re.match(r'^(\d{4}(?:-\d{2}(?:-\d{2})?)?)$', base_query.strip())
        if date_only:
            field_filters['date_added'] = [date_only.group(1)]
            base_query = ''  # consumed — don't also do text search

    if USE_SQLITE and not folder_mode and (not base_query or _search_index_ready(model)):
        return _get_videos_sql_fast(
            query, sort_by, desc, library, tags, tags_exclude, sites, sites_exclude,
            favorites_only, page, limit, hide_zero_length, length_filter, model, username, watch_history, seed=seed,
            paths_only=paths_only, parsed=(base_query, field_filters, library_filters)
        )
    
    # ===== LEGACY PYTHON PATH =====
    # For folder mode, text search, or non-SQLite backends
    
    items = []
    folders_found = set()
    
    # Parse selected tags and sites (AND logic - case insensitive)
    required_tags = set(t.strip().lower() for t in tags.split(',') if t.strip()) if tags else set()
    excluded_tags_set = set(t.strip().lower() for t in tags_exclude.split(',') if t.strip()) if tags_exclude else set()
    required_sites = set(s.strip().lower() for s in sites.split(',') if s.strip()) if sites else set()
    excluded_sites_set = set(s.strip().lower() for s in sites_exclude.split(',') if s.strip()) if sites_exclude else set()
    
    # Parse the search query for advanced features
    base_query, field_filters, library_filters = SearchParser.parse_query(query)
    scene_paths = scene_negate = None
    scene_kind = _pop_scene_filter(field_filters)
    cc_filter = _pop_captions_filter(field_filters)
    said_filter = _pop_said_filter(field_filters)
    ch_filters = _pop_chapters_filter(field_filters)
    res_min = _pop_resolution_filter(field_filters)
    stars_min = _pop_rating_filter(field_filters)
    cc_paths = None
    movie_filter = _pop_movie_filter(field_filters)
    bool_vids = _bool_video_ids(model.db.get_connection(), model, field_filters) if USE_SQLITE else None   # (a OR b) AND NOT c
    movie_vids = None
    if movie_filter:
        import movies
        msql, mparams = movies.filter_sql(movie_filter)
        if msql:
            movie_vids = {r[0] for r in model.db.get_connection().execute(f'SELECT v.video_id FROM videos v WHERE {msql}', mparams)}
    if cc_filter is not None:
        cond = _captions_sql(True, 'fv.video_id')
        cc_paths = {r[0] for r in model.db.get_connection().execute(f'SELECT fv.path FROM file_versions fv WHERE {cond}')}
    ch_vids = None
    if said_filter:                                                   # said: - the same narrowing as the chapters'
        sql, p = _said_sql(said_filter, 'fv.video_id')
        ch_vids = {r[0] for r in model.db.get_connection().execute(f'SELECT fv.video_id FROM file_versions fv WHERE {sql}', p)}
    for cond in _chapters_sql(ch_filters, 'fv.video_id'):
        got = {r[0] for r in model.db.get_connection().execute(f'SELECT fv.video_id FROM file_versions fv WHERE {cond}')}
        ch_vids = got if ch_vids is None else ch_vids & got
    if scene_kind and _scene_filter_paths:
        try:
            scene_paths, scene_negate = _scene_filter_paths(scene_kind)
        except Exception as e:
            print(f"scene filter unavailable: {e}")
    
    # Special Detection for Cast Search in All Videos (clicked from UI)
    is_cast_search_all = (library == "All Videos" and 'cast' in field_filters and not library_filters)
    
    # 1. Determine Scope
    allowed_prefixes = []
    if library_filters:
        if 'all' in [lf.lower() for lf in library_filters]:
            allowed_prefixes = []
        else:
            for lib_filter in library_filters:
                if lib_filter in model.library_groups:
                    group_libs = model.get_libraries_in_group(lib_filter, recursive=True)
                    for lib in group_libs:
                        if lib in model.libraries:
                            allowed_prefixes.extend([os.path.normpath(p) for p in model.libraries[lib]])
                elif lib_filter in model.libraries:
                    allowed_prefixes.extend([os.path.normpath(p) for p in model.libraries[lib_filter]])
    elif library != "All Videos":
        if library in model.library_groups:
            group_libs = model.get_libraries_in_group(library, recursive=True)
            for lib in group_libs:
                if lib in model.libraries:
                    allowed_prefixes.extend([os.path.normpath(p) for p in model.libraries[lib]])
        elif library in model.libraries:
            allowed_prefixes = [os.path.normpath(p) for p in model.libraries.get(library, [])]

    # FOLDER NAVIGATION ROOT LOGIC
    if folder_mode and not current_folder:
        target_libs = {}
        if library == "All Videos" and not library_filters:
            target_libs = model.libraries
        elif library in model.library_groups:
            group_libs = model.get_libraries_in_group(library, recursive=True)
            for lib in group_libs:
                if lib in model.libraries:
                    target_libs[lib] = model.libraries[lib]
        elif library in model.libraries and not library_filters:
            target_libs = {library: model.libraries[library]}
        elif library_filters:
            for lib_filter in library_filters:
                if lib_filter in model.library_groups:
                    group_libs = model.get_libraries_in_group(lib_filter, recursive=True)
                    for lib in group_libs:
                        if lib in model.libraries:
                            target_libs[lib] = model.libraries[lib]
                elif lib_filter in model.libraries:
                    target_libs[lib_filter] = model.libraries[lib_filter]
        
        for lib_name, lib_paths in target_libs.items():
            for path in lib_paths:
                items.append({
                    "type": "folder", 
                    "path": path, 
                    "title": f"[{lib_name}] {os.path.basename(path)}", 
                    "file_count": "Lib"
                })
        
        return {
            "items": items, 
            "total": len(items), 
            "page": 1, 
            "limit": 1000, 
            "stats": {"total_files": 0, "filtered_files": 0}, 
            "tags": {},
            "sites": {}
        }

    # 2. Get files based on backend
    if USE_SQLITE:
        conn = model.db.get_connection()
        cursor = conn.cursor()
        if folder_mode:                              # a folder: the files in it, every copy
            if allowed_prefixes:
                conditions = ' OR '.join(['path LIKE ?' for _ in allowed_prefixes])
                query_sql = f'SELECT path FROM file_versions WHERE deleted_at IS NULL AND ({conditions})'
                params = [f"{path}/%" for path in allowed_prefixes]
                cursor.execute(query_sql, params)
            else:
                cursor.execute('SELECT path FROM file_versions WHERE deleted_at IS NULL')
        else:                                        # one card per video (its primary file), in each of its libraries
            conditions, params = ['fv.deleted_at IS NULL', 'fv.is_preferred = 1'], []
            _add_library_condition(conditions, params, model, library, library_filters)
            cursor.execute(f'SELECT fv.path FROM file_versions fv JOIN videos v ON v.video_id = fv.video_id '
                           f'WHERE {" AND ".join(conditions)}', params)
        paths = [row['path'] for row in cursor.fetchall()]
        import display_filter
        hidden = display_filter.hidden_paths(conn, model)
        if hidden:
            paths = [p for p in paths if p not in hidden]
    else:
        paths = list(model.files.keys())
    
    # Stats Collection
    total_files_in_scope = 0
    filtered_files_count = 0
    tag_counts = {}
    site_counts = {}
    browse_root = os.path.normpath(current_folder) if (folder_mode and current_folder) else None
    search_index = model.search_index if not USE_SQLITE else None

    # 3. Iterate through files (SQLite: every record loaded in one go, not ~19 queries per file)
    bulk = model.db.get_files_bulk(paths) if USE_SQLITE else None
    for path in paths:
        if path == "_ui_config": continue 
        data = bulk.get(path) if bulk is not None else get_file_data(model, path)
        if not data: continue
        
        # Scope Check
        in_scope = not folder_mode or not allowed_prefixes or any(path.startswith(p + '/') for p in allowed_prefixes)
        if not in_scope: continue
        
        # Zero-length video filtering
        should_hide_zero = False
        if hide_zero_length == "hide":
            should_hide_zero = True
        elif hide_zero_length == "show":
            should_hide_zero = False
        else:
            lib_setting = model.library_settings.get(library, {}).get('hide_zero_length')
            should_hide_zero = (lib_setting == "hide") if lib_setting else (HIDE_ZERO_LENGTH_DEFAULT == "hide")
        
        if should_hide_zero:
            length_str = data.get('length', '')
            if length_str:
                try:
                    parts = length_str.split(':')
                    if len(parts) == 3 and sum(map(int, parts)) == 0: continue
                except: pass
        
        # Extract metadata for tag counting
        file_tags_lower = set()
        file_sites_lower = set()
        for field in LIST_FIELDS:
            f_lower = field.lower()
            vals = data.get(f_lower, [])
            if vals:
                if f_lower == 'site':
                    file_sites_lower.update(str(v).strip().lower() for v in vals if v)
                elif f_lower != 'cast':
                    file_tags_lower.update(str(v).strip().lower() for v in vals if v)

        # SPECIAL CASE: Restrict sidebar list for cast searches in 'All Videos'
        # In get_videos (this endpoint), we count for the 'total_files_in_scope' and 
        # tag_counts displayed in the header/sidebar.
        should_count_for_sidebar = True
        if is_cast_search_all:
            cast_filter = {'cast': field_filters['cast']}
            if not SearchParser.matches_field_filters(data, cast_filter):
                should_count_for_sidebar = False

        if should_count_for_sidebar:
            total_files_in_scope += 1
            for t in file_tags_lower: tag_counts[t] = tag_counts.get(t, 0) + 1
            for s in file_sites_lower: site_counts[s] = site_counts.get(s, 0) + 1

        # --- FILTERS ---
        if favorites_only and not data.get('favorite', False): continue
        if res_min and (_resolution_num(data.get('resolution')) or 0) < res_min: continue
        if stars_min and (_num(data.get('rating')) or 0) < stars_min: continue
        
        # Length filter (supports multiple ranges)
        if length_filter:
            try:
                ranges = [r.strip() for r in length_filter.split(',') if r.strip()]
                if ranges:
                    # Get length_seconds from data or parse from length string
                    length_seconds = data.get('length_seconds')
                    if length_seconds is None:
                        # Fallback: parse from length string
                        length_str = data.get('length', '')
                        if length_str:
                            try:
                                time_parts = length_str.split(':')
                                if len(time_parts) == 3:  # H:M:S
                                    length_seconds = int(time_parts[0]) * 3600 + int(time_parts[1]) * 60 + int(time_parts[2])
                                elif len(time_parts) == 2:  # M:S
                                    length_seconds = int(time_parts[0]) * 60 + int(time_parts[1])
                                elif len(time_parts) == 1:  # S
                                    length_seconds = int(time_parts[0])
                            except:
                                length_seconds = None
                    
                    # Check if video matches ANY of the selected ranges
                    if length_seconds is not None:
                        matches_any_range = False
                        for range_str in ranges:
                            parts = range_str.split('-')
                            if len(parts) == 2:
                                min_seconds = int(parts[0])
                                max_seconds = int(parts[1])
                                
                                # Simple BETWEEN check
                                if min_seconds <= length_seconds <= max_seconds:
                                    matches_any_range = True
                                    break
                        
                        if not matches_any_range:
                            continue
            except (ValueError, IndexError):
                pass  # Invalid format, ignore filter
            
        if folder_mode and browse_root:
            if not path.startswith(browse_root): continue
            rel_path = os.path.relpath(path, browse_root)
            if rel_path.startswith('..'): continue 
            parts = rel_path.split(os.sep)
            if len(parts) > 1:
                sub_folder_name = parts[0]
                full_sub_path = os.path.join(browse_root, sub_folder_name)
                if full_sub_path not in folders_found:
                    folders_found.add(full_sub_path)
                    items.append({"type": "folder", "path": full_sub_path, "title": sub_folder_name, "file_count": ""})
                continue 
        
        # Sidebar logic (AND)
        if required_tags and not required_tags.issubset(file_tags_lower): continue
        if excluded_tags_set and excluded_tags_set.intersection(file_tags_lower): continue
        if required_sites and not required_sites.issubset(file_sites_lower): continue
        if excluded_sites_set and excluded_sites_set.intersection(file_sites_lower): continue

        # Query Filters
        if scene_paths is not None and (path in scene_paths) == scene_negate: continue
        if cc_paths is not None and (path in cc_paths) != cc_filter: continue
        if movie_vids is not None and data.get('video_id') not in movie_vids: continue
        if ch_vids is not None and data.get('video_id') not in ch_vids: continue
        if field_filters:
            if 'path' in field_filters and not SearchParser.matches_path(path, field_filters['path']): continue
            other_filters = {k: v for k, v in field_filters.items() if k not in ('path', '__or_groups__')}
            if other_filters and not SearchParser.matches_field_filters(data, other_filters): continue
        if bool_vids is not None and data.get('video_id') not in bool_vids: continue

        if base_query:
            if USE_SQLITE:
                search_text = model._create_search_blob(path, data)
                if not SearchParser.matches_base_query(path, data, base_query, {path: search_text}): continue
            else:
                if not SearchParser.matches_base_query(path, data, base_query, search_index): continue
        
        # Add to Results
        filtered_files_count += 1
        item = data.copy()
        # Get cache_id from database (explicit, unique per file_versions row),
        # falling back to MD5(filename) which is the legacy scheme thumbnails
        # were actually generated/keyed under for files with no explicit cache_id.
        _cache_id = data.get('cache_id')
        if not _cache_id:
            _cache_id = MediaHandler._get_cache_key(path)
        item.update({
            'type': 'file', 'path': path, 'filename': os.path.basename(path),
            'cache_id': _cache_id,
            'thumb': get_thumbnail_path(_cache_id),
            'supported': MediaHandler.is_browser_supported(item.get('extension', ''), item.get('codec', ''))
        })
        
        if username:
            progress = watch_history.get_progress(username, path)
            if progress:
                item['watch_progress'] = progress.get('progress', 0)
                item['watch_duration'] = progress.get('duration', 0)
        
        items.append(item)

    # 4. Sort & Paginate
    folders_list = [i for i in items if i.get('type') == 'folder']
    files_list = [i for i in items if i.get('type') == 'file']

    _prepare_sort(model.db.get_connection(), files_list, _sort_field_of(sort_by))
    sort_key = _sort_key(_sort_field_of(sort_by))

    import library_stats
    special = library_stats.sort_field(sort_by)
    if special:
        library_stats.special_sort(model.db.get_connection(), files_list, special, username, seed, desc)
    else:
        files_list.sort(key=sort_key, reverse=desc)
    if paths_only:
        return {'paths': [{'path': i['path'], 'video_id': i.get('video_id')} for i in files_list]}
    letters = [] if special else _letter_index(files_list, _sort_field_of(sort_by), len(folders_list))
    items = folders_list + files_list
    total = len(items)
    start = (page - 1) * limit
    paginated_items = items[start:start + limit]
    if getattr(model, 'db', None):                   # Plays / Time Watched columns
        library_stats.add_play_stats(model.db.get_connection(), username,
                                     [i for i in paginated_items if i.get('type') == 'file'])
        _add_chapter_info(model.db.get_connection(), [i for i in paginated_items if i.get('type') == 'file'])

    # Enrich file items with version data
    for item in paginated_items:
        if item.get('type') == 'file':
            video_id = item.get('video_id')
            if video_id:
                # Get all versions for this video
                try:
                    versions = model.db.get_file_versions(video_id)
                    video_parts.annotate(item, versions)           # 2+ versions, or a multi-part video's parts
                    if item.get('versions'):
                        item['all_codecs'] = model.db.get_all_codecs_for_video(video_id)
                except Exception as e:
                    # If version methods not available yet, silently skip
                    pass

    return {
        "items": paginated_items, "total": total, "page": page, "limit": limit,
        "stats": {"total_files": total_files_in_scope, "filtered_files": filtered_files_count},
        "tags": tag_counts, "sites": site_counts, "letters": letters
    }

@router.get("/available_filters")
def get_available_filters(
    request: Request,
    model = Depends(get_model),
    library: str = "All Videos",
    tags: Optional[str] = None,
    tags_exclude: Optional[str] = None,
    sites: Optional[str] = None,
    sites_exclude: Optional[str] = None,
    query: Optional[str] = "",
    favorites_only: bool = False,
    length_filter: Optional[str] = None
):
    """
    Get available tags and sites - WITH CACHING.
    """
    username = check_auth(request)
    
    # Use cached version
    return get_available_filters_cached(
        library, query, tags, tags_exclude, sites, sites_exclude, favorites_only, length_filter
    )


def _get_library_names(model, library, library_filters):
    """The libraries to list (library:/lib: in the search wins over the selected one); None = everything.
    A video is in every library that holds one of its files (library_scope.py)."""
    wanted = library_filters or ([library] if library != 'All Videos' else [])
    if not wanted or 'all' in [lf.lower() for lf in wanted]:
        return None
    names = []
    for lib in wanted:
        if lib in model.library_groups:
            names += [l for l in model.get_libraries_in_group(lib, recursive=True) if l in model.libraries]
        elif lib in model.libraries:
            names.append(lib)
    return names or None                    # an unknown name lists everything, as before


def _add_library_condition(conditions, params, model, library, library_filters):
    import library_scope
    names = _get_library_names(model, library, library_filters)
    if names is not None:
        sql, p = library_scope.videos_in(names)
        conditions.append(sql)
        params.extend(p)


def _count_tags_sites(cursor, tag_fields, where, params):
    """{tag: videos}, {site: videos} over the videos matching `where`.

    The matching ids are worked out once (CTE) and every tag field reads from them;
    a video with the same value in two fields (Tags and Hair both 'blonde') counts once.
    """
    ids_cte = f"""
        WITH ids AS (
            SELECT DISTINCT v.video_id
            FROM videos v
            JOIN file_versions fv ON v.video_id = fv.video_id
            WHERE {where}
        )
    """
    union_parts = [f"""
            SELECT LOWER(vt.value) AS tag, vtj.video_id AS video_id
            FROM video_{field} vt
            JOIN video_{field}_junction vtj ON vt.id = vtj.{field}_id
            WHERE vtj.video_id IN (SELECT video_id FROM ids)
        """ for field in tag_fields]
    cursor.execute(f"""{ids_cte}
        SELECT tag, COUNT(DISTINCT video_id) AS count
        FROM ({" UNION ALL ".join(union_parts)})
        GROUP BY tag
    """, params)
    tag_counts = {row['tag']: row['count'] for row in cursor.fetchall()}
    
    cursor.execute(f"""{ids_cte}
        SELECT LOWER(vs.value) AS site, COUNT(DISTINCT vsj.video_id) AS count
        FROM video_site vs
        JOIN video_site_junction vsj ON vs.id = vsj.site_id
        WHERE vsj.video_id IN (SELECT video_id FROM ids)
        GROUP BY LOWER(vs.value)
    """, params)
    site_counts = {row['site']: row['count'] for row in cursor.fetchall()}
    return tag_counts, site_counts


def _get_available_filters_uncached(
    library, query, tags, tags_exclude, sites, sites_exclude, favorites_only, length_filter
):
    """
    SQL-OPTIMIZED VERSION: Calculate tag/site counts using database aggregation.
    
    This replaces Python iteration with direct SQL queries that use GROUP BY
    and COUNT. Much faster for large result sets (100x+ speedup for cast searches).
    """
    model = _model  # Access global model
    
    # Parse filters
    base_query, field_filters, library_filters = SearchParser.parse_query(query)
    scene_kind = _pop_scene_filter(field_filters)
    cc_filter = _pop_captions_filter(field_filters)
    said_filter = _pop_said_filter(field_filters)
    ch_filters = _pop_chapters_filter(field_filters)
    res_min = _pop_resolution_filter(field_filters)
    stars_min = _pop_rating_filter(field_filters)
    is_cast_search_all = (library == "All Videos" and 'cast' in field_filters and not library_filters)
    
    required_tags = set(t.strip().lower() for t in tags.split(',') if t.strip()) if tags else set()
    excluded_tags_set = set(t.strip().lower() for t in tags_exclude.split(',') if t.strip()) if tags_exclude else set()
    required_sites = set(s.strip().lower() for s in sites.split(',') if s.strip()) if sites else set()
    excluded_sites_set = set(s.strip().lower() for s in sites_exclude.split(',') if s.strip()) if sites_exclude else set()
    
    conn = model.db.get_connection()
    cursor = conn.cursor()
    
    # Define which fields are "tags" vs "sites"
    # "tags" = all LIST_FIELDS except 'site' and 'cast'
    import fields
    tag_fields = fields.sidebar_fields()          # the sidebar's Tags tab: single-word fields but Site and Cast
    
    # ===== Build base video filter =====
    base_conditions = []
    base_params = []
    
    _add_library_condition(base_conditions, base_params, model, library, library_filters)
    base_conditions.append("fv.deleted_at IS NULL")
    _add_display_condition(base_conditions, base_params, model)
    if base_query and USE_SQLITE and _search_index_ready(model):
        # the sidebar counts the videos the search box finds (a bare date is a Date Added filter, as in get_videos)
        if re.match(r'^\d{4}(?:-\d{2}(?:-\d{2})?)?$', base_query.strip()) and not field_filters.get('date_added'):
            base_conditions.append("v.date_added LIKE ?")
            base_params.append(base_query.strip() + '%')
        else:
            import search_index
            text_sql, text_params = search_index.video_condition(base_query)
            if text_sql:
                base_conditions.append("fv.is_preferred = 1")
                base_conditions.append(text_sql)
                base_params.extend(text_params)
    
    if favorites_only:
        base_conditions.append("v.favorite = 1")
    
    # Length filter (same logic as in get_videos)
    if length_filter:
        try:
            ranges = [r.strip() for r in length_filter.split(',') if r.strip()]
            if ranges:
                length_conditions = []
                for range_str in ranges:
                    parts = range_str.split('-')
                    if len(parts) == 2:
                        min_seconds = int(parts[0])
                        max_seconds = int(parts[1])
                        
                        length_conditions.append("(fv.length_seconds IS NOT NULL AND fv.length_seconds BETWEEN ? AND ?)")
                        base_params.extend([min_seconds, max_seconds])
                
                if length_conditions:
                    base_conditions.append(f"({' OR '.join(length_conditions)})")
        except (ValueError, IndexError):
            pass
    
    # Cast filter
    if 'cast' in field_filters:
        cast_values = field_filters['cast']
        if not isinstance(cast_values, list):
            cast_values = [cast_values]
        
        # 'Jane Doe' also finds the same-name performers 'Jane Doe (1)', 'Jane Doe (2)', ...
        cast_names_sql, cast_params = _cast_match_sql(_unwrap_values(cast_values))
        base_conditions.append(f"""
            v.video_id IN (
                SELECT vcj.video_id 
                FROM video_cast_junction vcj
                JOIN video_cast vc ON vcj.cast_id = vc.id
                WHERE {cast_names_sql}
            )
        """)
        base_params.extend(cast_params)
    
    # Other field filters (respects cross-field OR groups)
    _build_or_groups_sql(field_filters, base_conditions, base_params, video_id_col='v.video_id')
    _add_bool_condition(field_filters, base_conditions, base_params, conn, model)
    _add_scene_condition(scene_kind, base_conditions, base_params)
    _add_resolution_condition(res_min, base_conditions, base_params, conn)
    _add_rating_condition(stars_min, base_conditions, base_params)
    if cc_filter is not None:
        base_conditions.append(_captions_sql(cc_filter))
    if said_filter:
        sql, p = _said_sql(said_filter)
        base_conditions.append(sql)
        base_params.extend(p)
    base_conditions.extend(_chapters_sql(ch_filters))

    if 'path' in field_filters:
        path_sql, path_params = _path_match_sql(field_filters['path'])
        base_conditions.append(path_sql)
        base_params.extend(path_params)

    # Date field filters (mirrors _get_videos_sql_fast)
    _DATE_MAP = {
        'date_added': 'v.date_added', 'added': 'v.date_added',
        'date_created': 'fv.date_created',
        'date_modified': 'fv.date_modified', 'modified': 'fv.date_modified',
    }
    for _fk, _col in _DATE_MAP.items():
        if _fk in field_filters:
            for _val in field_filters[_fk]:
                if isinstance(_val, tuple): _val = _val[1]
                base_conditions.append(f"{_col} LIKE ?")
                base_params.append(f"{str(_val).strip()}%")

    base_where = " AND ".join(base_conditions) if base_conditions else "1=1"
    
    # ===== Get tags/sites in scope =====
    if is_cast_search_all:
        # Scope = videos matching cast only
        scope_conditions = ["fv.deleted_at IS NULL"]
        scope_params = []
        
        if 'cast' in field_filters:
            cast_values = field_filters['cast']
            if not isinstance(cast_values, list):
                cast_values = [cast_values]
            
            cast_names_sql, cast_params = _cast_match_sql(_unwrap_values(cast_values))
            scope_conditions.append(f"""
                v.video_id IN (
                    SELECT vcj.video_id 
                    FROM video_cast_junction vcj
                    JOIN video_cast vc ON vcj.cast_id = vc.id
                    WHERE {cast_names_sql}
                )
            """)
            scope_params.extend(cast_params)
        _add_display_condition(scope_conditions, scope_params, model)
        
        scope_where = " AND ".join(scope_conditions)
    else:
        # Scope = everything in library
        scope_where = base_where
        scope_params = base_params
    
    # Every tag / site in scope: doesn't depend on the tag / site selections, so kept
    # in its own cache and clicking tags in the sidebar never recomputes it
    import display_filter
    scope_key = (library, query, favorites_only, length_filter, display_filter.cache_key(conn))
    with _cache_lock:
        hit = _scope_cache.get(scope_key)
    scope_counts = None
    if hit and time.time() - hit[2] < CACHE_TTL:
        all_tags_in_scope, all_sites_in_scope = hit[0], hit[1]
    else:
        scope_counts = _count_tags_sites(cursor, tag_fields, scope_where, scope_params)
        all_tags_in_scope, all_sites_in_scope = set(scope_counts[0]), set(scope_counts[1])
        with _cache_lock:
            _scope_cache[scope_key] = (all_tags_in_scope, all_sites_in_scope, time.time())
            if len(_scope_cache) > 20:
                for k in sorted(_scope_cache, key=lambda k: _scope_cache[k][2])[:10]:
                    del _scope_cache[k]
    
    # ===== Get counts after all filters =====
    filter_conditions = list(base_conditions)
    filter_params = list(base_params)
    
    # Exclude tags (check ALL tag fields, not just video_tags)
    if excluded_tags_set:
        # Need to check if video has this tag in ANY of the tag fields
        exclude_union_parts = []
        for field in tag_fields:
            table_name = f'video_{field}'
            junction_table = f'video_{field}_junction'
            exclude_tag_placeholders = ','.join(['?' for _ in excluded_tags_set])
            exclude_union_parts.append(f"""
                SELECT vtj.video_id
                FROM {junction_table} vtj
                JOIN {table_name} vt ON vtj.{field}_id = vt.id
                WHERE LOWER(vt.value) IN ({exclude_tag_placeholders})
            """)
        
        exclude_subquery = " UNION ".join(exclude_union_parts)
        filter_conditions.append(f"v.video_id NOT IN ({exclude_subquery})")
        filter_params.extend(list(excluded_tags_set) * len(tag_fields))
    
    # Exclude sites
    if excluded_sites_set:
        exclude_site_placeholders = ','.join(['?' for _ in excluded_sites_set])
        filter_conditions.append(f"""
            v.video_id NOT IN (
                SELECT vsj.video_id
                FROM video_site_junction vsj
                JOIN video_site vs ON vsj.site_id = vs.id
                WHERE LOWER(vs.value) IN ({exclude_site_placeholders})
            )
        """)
        filter_params.extend(list(excluded_sites_set))
    
    # Require tags (check ALL tag fields, not just video_tags)
    for req_tag in required_tags:
        # Need to check if video has this tag in ANY of the tag fields
        require_union_parts = []
        for field in tag_fields:
            table_name = f'video_{field}'
            junction_table = f'video_{field}_junction'
            require_union_parts.append(f"""
                SELECT vtj.video_id
                FROM {junction_table} vtj
                JOIN {table_name} vt ON vtj.{field}_id = vt.id
                WHERE LOWER(vt.value) = ?
            """)
        
        require_subquery = " UNION ".join(require_union_parts)
        filter_conditions.append(f"v.video_id IN ({require_subquery})")
        filter_params.extend([req_tag] * len(tag_fields))
    
    # Require sites
    for req_site in required_sites:
        filter_conditions.append(f"""
            v.video_id IN (
                SELECT vsj.video_id
                FROM video_site_junction vsj
                JOIN video_site vs ON vsj.site_id = vs.id
                WHERE LOWER(vs.value) = ?
            )
        """)
        filter_params.append(req_site)
    
    filter_where = " AND ".join(filter_conditions)
    
    if scope_counts and filter_where == scope_where and filter_params == scope_params:
        filtered_tag_counts, filtered_site_counts = scope_counts      # no tag / site picked: the same counts
    else:
        filtered_tag_counts, filtered_site_counts = _count_tags_sites(cursor, tag_fields, filter_where, filter_params)
    
    return {
        "tags": {tag: filtered_tag_counts.get(tag, 0) for tag in all_tags_in_scope},
        "sites": {site: filtered_site_counts.get(site, 0) for site in all_sites_in_scope}
    }


def _get_available_filters_legacy(
    library, query, tags, tags_exclude, sites, sites_exclude, favorites_only
):
    """
    LEGACY VERSION: Python iteration (kept for rollback if needed).
    """
    model = _model  # Access global model
    
    required_tags = set(t.strip().lower() for t in tags.split(',') if t.strip()) if tags else set()
    excluded_tags_set = set(t.strip().lower() for t in tags_exclude.split(',') if t.strip()) if tags_exclude else set()
    required_sites = set(s.strip().lower() for s in sites.split(',') if s.strip()) if sites else set()
    excluded_sites_set = set(s.strip().lower() for s in sites_exclude.split(',') if s.strip()) if sites_exclude else set()
    
    base_query, field_filters, library_filters = SearchParser.parse_query(query)
    is_cast_search_all = (library == "All Videos" and 'cast' in field_filters and not library_filters)
    
    # Get allowed prefixes
    allowed_prefixes = []
    if library_filters:
        if 'all' in [lf.lower() for lf in library_filters]:
            allowed_prefixes = []
        else:
            for lib_filter in library_filters:
                if lib_filter in model.library_groups:
                    group_libs = model.get_libraries_in_group(lib_filter, recursive=True)
                    for lib in group_libs:
                        if lib in model.libraries:
                            allowed_prefixes.extend([os.path.normpath(p) for p in model.libraries[lib]])
                elif lib_filter in model.libraries:
                    allowed_prefixes.extend([os.path.normpath(p) for p in model.libraries[lib_filter]])
    elif library != 'All Videos':
        if library in model.library_groups:
            group_libs = model.get_libraries_in_group(library, recursive=True)
            for lib in group_libs:
                if lib in model.libraries:
                    allowed_prefixes.extend([os.path.normpath(p) for p in model.libraries[lib]])
        elif library in model.libraries:
            allowed_prefixes = [os.path.normpath(p) for p in model.libraries[library]]
    
    if USE_SQLITE:
        conn = model.db.get_connection()
        cursor = conn.cursor()
        if allowed_prefixes:
            conditions = ' OR '.join(['path LIKE ?' for _ in allowed_prefixes])
            query_sql = f'SELECT path FROM file_versions WHERE deleted_at IS NULL AND ({conditions})'
            params = [f"{path}/%" for path in allowed_prefixes]
            cursor.execute(query_sql, params)
        else:
            cursor.execute('SELECT path FROM file_versions WHERE deleted_at IS NULL')
        paths = [row['path'] for row in cursor.fetchall()]
        import display_filter
        hidden = display_filter.hidden_paths(conn, model)
        if hidden:
            paths = [p for p in paths if p not in hidden]
    else:
        paths = list(model.files.keys())
    
    # Load file data (no batch loading - it's broken)
    file_data_map = {}
    for path in paths:
        if path == "_ui_config":
            continue
        data = get_file_data(model, path)
        if data:
            file_data_map[path] = data
    
    # Now process with the pre-loaded data (MUCH FASTER)
    all_tags_in_scope = set()
    all_sites_in_scope = set()
    filtered_tag_counts = {}
    filtered_site_counts = {}
    search_index = model.search_index if not USE_SQLITE else None

    for path in paths:
        if path == "_ui_config":
            continue
        
        data = file_data_map.get(path)
        if not data:
            continue
        
        in_scope = not allowed_prefixes or any(path.startswith(p + '/') for p in allowed_prefixes)
        if not in_scope:
            continue
        
        file_tags_lower = set()
        file_sites_lower = set()
        for field in LIST_FIELDS:
            f_lower = field.lower()
            vals = data.get(f_lower, [])
            if vals:
                if f_lower == 'site':
                    file_sites_lower.update(str(v).strip().lower() for v in vals if v)
                elif f_lower != 'cast':
                    file_tags_lower.update(str(v).strip().lower() for v in vals if v)
        
        # Scope population logic
        if is_cast_search_all:
            cast_filter = {'cast': field_filters['cast']}
            if SearchParser.matches_field_filters(data, cast_filter):
                all_tags_in_scope.update(file_tags_lower)
                all_sites_in_scope.update(file_sites_lower)
        else:
            all_tags_in_scope.update(file_tags_lower)
            all_sites_in_scope.update(file_sites_lower)
        
        # Filtering logic
        passes_all_filters = True
        if favorites_only and not data.get('favorite', False):
            passes_all_filters = False
        if passes_all_filters and field_filters:
            if 'path' in field_filters and not SearchParser.matches_path(path, field_filters['path']):
                passes_all_filters = False
            if passes_all_filters:
                other_filters = {k: v for k, v in field_filters.items() if k not in ('path', '__or_groups__')}
                if other_filters and not SearchParser.matches_field_filters(data, other_filters):
                    passes_all_filters = False

        if passes_all_filters and base_query:
            if USE_SQLITE:
                search_text = model._create_search_blob(path, data)
                if not SearchParser.matches_base_query(path, data, base_query, {path: search_text}):
                    passes_all_filters = False
            else:
                if not SearchParser.matches_base_query(path, data, base_query, search_index):
                    passes_all_filters = False
        
        if passes_all_filters:
            if required_tags and not required_tags.issubset(file_tags_lower):
                passes_all_filters = False
            if excluded_tags_set and excluded_tags_set.intersection(file_tags_lower):
                passes_all_filters = False
            if required_sites and not required_sites.issubset(file_sites_lower):
                passes_all_filters = False
            if excluded_sites_set and excluded_sites_set.intersection(file_sites_lower):
                passes_all_filters = False
        
        if passes_all_filters:
            for tag in file_tags_lower:
                filtered_tag_counts[tag] = filtered_tag_counts.get(tag, 0) + 1
            for site in file_sites_lower:
                filtered_site_counts[site] = filtered_site_counts.get(site, 0) + 1
    
    return {
        "tags": {tag: filtered_tag_counts.get(tag, 0) for tag in all_tags_in_scope},
        "sites": {site: filtered_site_counts.get(site, 0) for site in all_sites_in_scope}
    }

@router.get("/browse")
def browse_filesystem(path: str = "/", model = Depends(get_model)):
    """
    Browse the filesystem for folder selection.

    Shows a virtual root listing only the allowed mount points (config.MEDIA_ROOTS,
    default /media and /media0 - where the host's media folders are mounted).

    Browsing is restricted to within these roots so nothing else on the
    container filesystem is accessible. Existing library paths stored as
    /media/... are completely unaffected.
    """
    from config import MEDIA_ROOTS
    ALLOWED_ROOTS = list(MEDIA_ROOTS)
    VIRTUAL_ROOT  = "/"

    path = os.path.normpath(path) if path != VIRTUAL_ROOT else VIRTUAL_ROOT

    def is_allowed(p):
        if p == VIRTUAL_ROOT:
            return True
        return any(
            p == root or p.startswith(root + os.sep)
            for root in ALLOWED_ROOTS
        )

    if not is_allowed(path):
        path = VIRTUAL_ROOT
    if path != VIRTUAL_ROOT and not os.path.exists(path):
        path = VIRTUAL_ROOT

    entries = []

    if path == VIRTUAL_ROOT:
        # Virtual root — show only the allowed mount points that exist on disk
        for root in ALLOWED_ROOTS:
            if os.path.isdir(root):
                entries.append({
                    "name": root.lstrip("/"),
                    "path": root,
                    "type": "dir"
                })
    else:
        # ".." goes up, but not above the allowed root into real filesystem
        parent = os.path.dirname(path)
        if parent == path:
            parent = VIRTUAL_ROOT
        entries.append({"name": "..", "path": parent, "type": "dir"})

        try:
            with os.scandir(path) as it:
                for entry in it:
                    if entry.is_dir(follow_symlinks=True):
                        entries.append({
                            "name": entry.name,
                            "path": entry.path,
                            "type": "dir"
                        })
        except PermissionError:
            pass

    entries.sort(key=lambda x: (x["name"] != "..", x["name"].lower()))
    return {"current_path": path, "entries": entries}

@router.post("/videos/set_preferred_version")
async def set_preferred_version(request: Request, model = Depends(get_model)):
    """Set preferred version for a video."""
    from fastapi.responses import JSONResponse
    
    try:
        # Parse request body correctly
        data = await request.json()
        
        video_id = data.get('video_id')
        path = data.get('path')
        
        if not video_id or not path:
            return JSONResponse({
                'error': 'Missing video_id or path'
            }, status_code=400)
        
        # Set preferred version
        success = model.db.set_preferred_version(video_id, path)
        
        if success:
            return JSONResponse({'success': True})
        else:
            return JSONResponse({
                'error': 'Failed to set preferred version'
            }, status_code=500)
            
    except Exception as e:
        print(f"Error setting preferred version: {e}")
        import traceback
        traceback.print_exc()
        return JSONResponse({
            'error': str(e)
        }, status_code=500)


@router.post("/videos/merge")
async def merge_videos(request: Request, model = Depends(get_model)):
    """Manually merge multiple files into a single video."""
    from fastapi.responses import JSONResponse
    from datetime import datetime
    import os
    from collections import defaultdict
    
    try:
        data = await request.json()
        paths = data.get('paths', [])
        primary_path = data.get('primary_path')
        video_title = data.get('title')
        link_from = data.get('link_from')          # which video's scene link to keep when they differ ('' = none)
        as_parts = bool(data.get('as_parts'))      # Join as parts: the files are cd1, cd2 ... of one video, in this order
        
        if len(paths) < 2:
            return JSONResponse({'error': 'Need at least 2 files to merge'}, status_code=400)
        if len(set(paths)) != len(paths):
            return JSONResponse({'error': 'A file is listed twice'}, status_code=400)
        pconn = model.db.get_connection()
        if any(video_parts.is_multipart(pconn, video_parts.video_of(pconn, p)) for p in paths):
            if not as_parts:
                return JSONResponse({'error': "One of these files is part of a multi-part video. Unjoin its parts first - "
                                              "parts and alternate versions can't be mixed."}, status_code=400)
        
        # Get first file to determine library
        first_path = paths[0]
        library = model.db._get_library_for_path(first_path)
        
        # Use provided title or first filename
        # Empty string should default to first filename
        if video_title and video_title.strip():
            filename_base = video_title.strip()
        elif as_parts:
            filename_base = video_parts.title_from(first_path)      # 'Movie cd1' -> 'Movie'
        else:
            filename_base = os.path.splitext(os.path.basename(first_path))[0]
        
        # Generate video_id
        video_id = f"{library}_{filename_base}".replace(' ', '_').replace('/', '_').replace('\\', '_')
        
        # CRITICAL: Collect metadata from source videos BEFORE deleting them
        merged_metadata = defaultdict(set)
        source_video_ids = set()
        files_of = defaultdict(list)
        
        for path in paths:
            try:
                old_video = model.db.get_video_by_path(path)
                if old_video:
                    files_of[old_video['video_id']].append(os.path.basename(path))
                if old_video and old_video['video_id'] != video_id:
                    source_video_ids.add(old_video['video_id'])
                    
                    # Get full video data including list metadata
                    video_data = model.db.get_file(path)
                    
                    # Collect all list field values
                    from config import LIST_FIELDS
                    for field in LIST_FIELDS:
                        field_lower = field.lower()
                        values = video_data.get(field_lower, [])
                        if values:
                            for value in values:
                                merged_metadata[field_lower].add(value)
                    
                    # Collect scalar metadata (take first non-empty value)
                    for key in ['year', 'rating']:
                        value = video_data.get(key)
                        if value and key not in merged_metadata:
                            merged_metadata[key] = value
                    
                    # If any source video is a favorite, the merged video should be too
                    if video_data.get('favorite') and 'favorite' not in merged_metadata:
                        merged_metadata['favorite'] = 1
            except:
                pass
        
        # Scene links: one -> the merged video gets it; different ones -> ask which (nothing changed yet)
        conn = model.db.get_connection()
        old_ids = source_video_ids | {video_id}
        links = _merge_links(conn, old_ids)
        distinct = {}
        for vid in sorted(links, key=lambda v: (v != video_id, v)):
            distinct.setdefault(_merge_link_key(links[vid]), vid)
        if len(distinct) > 1 and link_from is None:
            return JSONResponse({'conflict': 'link', 'links': [
                {'video_id': vid, 'source': links[vid].get('ext_source'), 'kind': links[vid].get('ext_kind') or 'scene',
                 'title': links[vid].get('ext_title') or '', 'studio': links[vid].get('ext_studio_name') or '',
                 'date': links[vid].get('ext_date') or '', 'files': files_of.get(vid, [])}
                for vid in distinct.values()]}, status_code=409)
        if link_from is not None:
            link = links.get(link_from) if link_from else None
        else:
            link = links[next(iter(distinct.values()))] if distinct else None
        men = _merge_men(conn, old_ids)
        
        # Check if video already exists
        try:
            existing_video = model.db.get_video_by_id(video_id)
        except:
            existing_video = None
        
        if not existing_video:
            # Create new video with basic metadata
            base_metadata = {
                'title': filename_base, 
                'date_added': datetime.now().isoformat()
            }
            # Include scalar metadata if collected
            if 'year' in merged_metadata:
                base_metadata['year'] = merged_metadata['year']
            if 'rating' in merged_metadata:
                base_metadata['rating'] = merged_metadata['rating']
            if 'favorite' in merged_metadata:
                base_metadata['favorite'] = merged_metadata['favorite']
            
            model.db.create_video(video_id, filename_base, library, base_metadata)
        else:
            # If merging into an existing video, promote favorite status if any source is favorited
            if 'favorite' in merged_metadata and not existing_video.get('favorite'):
                conn = model.db.get_connection()
                conn.execute('UPDATE videos SET favorite = 1 WHERE video_id = ?', (video_id,))
                conn.commit()
        
        if as_parts:                               # markers on cd2's own video: to their place on the joined timeline
            video_parts.shift_markers_for_join(model.db.get_connection(), video_id, paths)
        _merge_move_rows(model.db.get_connection(), video_id, old_ids)
        
        # Add all paths as versions (this will remove them from old videos)
        for path in paths:
            filename = os.path.basename(path)
            info = MediaHandler.get_file_info(path)
            
            try:
                stats = os.stat(path)
                c_time = datetime.fromtimestamp(stats.st_ctime).strftime('%Y-%m-%d %H:%M')
                m_time = datetime.fromtimestamp(stats.st_mtime).strftime('%Y-%m-%d %H:%M')
            except:
                c_time, m_time = "", ""
            
            metadata = {
                'resolution': info.get('resolution', ''),
                'codec': info.get('codec', ''),
                'extension': info.get('extension', ''),
                'length': info.get('length', ''),
                'total_bitrate': info.get('total_bitrate', ''),
                'file_size': info.get('file_size', ''),
                'date_created': c_time,
                'date_modified': m_time,
                'cache_id': MediaHandler._get_cache_key(path)
            }
            try:                                   # keep the file's own cache (thumbnails, captions, previews)
                row = model.db.get_connection().execute('SELECT cache_id FROM file_versions WHERE path = ?', (path,)).fetchone()
                if row and row[0]:
                    metadata['cache_id'] = row[0]
            except Exception:
                pass
            
            # Remove from old video if exists
            try:
                old_video = model.db.get_video_by_path(path)
                if old_video and old_video['video_id'] != video_id:
                    model.db.remove_file_version(path)
            except:
                pass
            
            # Add to new video
            model.db.add_file_version(video_id, path, filename, metadata)
        
        # Apply merged metadata to the new video
        if merged_metadata:
            conn = model.db.get_connection()
            cursor = conn.cursor()
            
            # Add list field metadata to video-level junction tables
            from config import LIST_FIELDS
            for field in LIST_FIELDS:
                field_lower = field.lower()
                if field_lower not in merged_metadata:
                    continue
                
                values = merged_metadata[field_lower]
                if not values:
                    continue
                
                table_name = f'video_{field_lower}'
                junction_table = f'video_{field_lower}_junction'
                
                # Insert values into junction tables
                for value in values:
                    if not value:
                        continue
                    
                    # Get or create value ID
                    cursor.execute(f'SELECT id FROM {table_name} WHERE value = ?', (value,))
                    row = cursor.fetchone()
                    
                    if row:
                        value_id = row['id']
                    else:
                        cursor.execute(f'INSERT INTO {table_name} (value) VALUES (?)', (value,))
                        value_id = cursor.lastrowid
                    
                    # Create junction entry (use INSERT OR IGNORE to avoid duplicates)
                    cursor.execute(
                        f'INSERT OR IGNORE INTO {junction_table} (video_id, {field_lower}_id) VALUES (?, ?)',
                        (video_id, value_id)
                    )
            
            conn.commit()
        
        # Set primary version (parts: part 1)
        if as_parts:
            video_parts.set_order(model.db.get_connection(), video_id, paths)
        elif primary_path:
            model.db.set_preferred_version(video_id, primary_path)
        else:
            model.db.auto_set_preferred(video_id)
        
        conn = model.db.get_connection()
        if link_from == '' and _table_exists(conn, 'video_ext_link'):
            conn.execute('DELETE FROM video_ext_link WHERE video_id = ?', (video_id,))     # you chose no link
        _merge_carry_over(conn, video_id, link, men, old_ids)
        _relink_plays(model)
        
        return JSONResponse({'success': True, 'video_id': video_id, 'linked': bool(link)})
        
    except Exception as e:
        print(f"Error merging videos: {e}")
        import traceback
        traceback.print_exc()
        return JSONResponse({'error': str(e)}, status_code=500)


@router.post("/videos/parts/order")
async def order_parts(request: Request, model = Depends(get_model)):
    """A multi-part video's parts in a new order: {video_id, paths} (every part, first = part 1)."""
    from fastapi.responses import JSONResponse
    check_auth(request)
    data = await request.json()
    conn = model.db.get_connection()
    video_id, paths = data.get('video_id'), data.get('paths') or []
    if not video_parts.is_multipart(conn, video_id):
        return JSONResponse({'error': 'Not a multi-part video'}, status_code=400)
    if set(paths) != {p['path'] for p in video_parts.parts(conn, video_id)}:
        return JSONResponse({'error': 'List every part once'}, status_code=400)
    try:
        video_parts.set_order(conn, video_id, paths)
    except ValueError as e:
        return JSONResponse({'error': str(e)}, status_code=400)
    return JSONResponse({'success': True})


@router.post("/videos/split")
async def split_video(request: Request, model = Depends(get_model)):
    """Split a video's versions back into separate video entries."""
    from fastapi.responses import JSONResponse
    from datetime import datetime
    import os
    
    try:
        data = await request.json()
        video_id = data.get('video_id')
        
        if not video_id:
            return JSONResponse({'error': 'Missing video_id'}, status_code=400)
        
        video = model.db.get_video_by_id(video_id)
        if not video or not video.get('versions'):
            return JSONResponse({'error': 'Video not found or has no versions'}, status_code=400)
        
        if len(video['versions']) < 2:
            return JSONResponse({'error': 'Video only has one version, cannot split'}, status_code=400)
        
        versions = video['versions'].copy()
        only = data.get('paths')                   # split just these files out (a part of a multi-part video); the rest stay
        if only:
            versions = [v for v in versions if v['path'] in set(only)]
            if not versions or len(versions) >= len(video['versions']):
                return JSONResponse({'error': 'Pick some, but not all, of the files to split out'}, status_code=400)
        
        # CRITICAL: Get metadata from the original video BEFORE deleting it
        original_metadata = {}
        try:
            # Get full video data including list metadata
            conn = model.db.get_connection()
            cursor = conn.cursor()
            
            # Get scalar metadata
            cursor.execute('''
                SELECT title, year, rating, favorite
                FROM videos 
                WHERE video_id = ?
            ''', (video_id,))
            
            video_row = cursor.fetchone()
            if video_row:
                original_metadata['year'] = video_row['year']
                original_metadata['rating'] = video_row['rating']
                original_metadata['favorite'] = video_row['favorite']
            
            # Get all list field metadata
            from config import LIST_FIELDS
            for field in LIST_FIELDS:
                field_lower = field.lower()
                table_name = f'video_{field_lower}'
                junction_table = f'video_{field_lower}_junction'
                
                cursor.execute(f'''
                    SELECT {table_name}.value FROM {table_name}
                    JOIN {junction_table} ON {table_name}.id = {junction_table}.{field_lower}_id
                    WHERE {junction_table}.video_id = ?
                    ORDER BY {table_name}.value
                ''', (video_id,))
                
                original_metadata[field_lower] = [row[0] for row in cursor.fetchall()]
        except Exception as e:
            print(f"Warning: Could not retrieve original metadata: {e}")
        
        # Delete the combined video (its movie goes to each split video, below)
        import movies
        movies.ensure_schema(model.db.get_connection())
        for version in versions:
            model.db.remove_file_version(version['path'])
        
        # Recreate each as separate video with SAME metadata
        new_video_ids = []
        for version in versions:
            path = version['path']
            filename = version['filename']
            filename_base, ext = os.path.splitext(filename)
            library = model.db._get_library_for_path(path)
            
            # Use a hash of the full path to make the video_id unique per file,
            # even when multiple files share the same filename (e.g. "Scene 4.mp4"
            # in ten different folders). Without this, all split versions get the
            # same video_id and immediately re-merge.
            import hashlib
            path_hash = hashlib.md5(path.encode('utf-8')).hexdigest()[:8]
            new_video_id = f"{library}_{filename_base}_{path_hash}".replace(' ', '_').replace('/', '_').replace('\\', '_')
            new_video_ids.append(new_video_id)
            
            # Create video with original scalar metadata
            metadata = {
                'title': filename_base, 
                'date_added': datetime.now().isoformat()
            }
            if original_metadata.get('year'):
                metadata['year'] = original_metadata['year']
            if original_metadata.get('rating'):
                metadata['rating'] = original_metadata['rating']
            if original_metadata.get('favorite'):
                metadata['favorite'] = original_metadata['favorite']
            
            model.db.create_video(new_video_id, filename_base, library, metadata)
            
            # Add this file as only version
            version_metadata = {
                'resolution': version.get('resolution', ''),
                'codec': version.get('codec', ''),
                'extension': version.get('extension', ''),
                'length': version.get('length', ''),
                'total_bitrate': version.get('total_bitrate', ''),
                'file_size': version.get('file_size', ''),
                'date_created': version.get('date_created', ''),
                'date_modified': version.get('date_modified', ''),
                'cache_id': version.get('cache_id', '')
            }
            model.db.add_file_version(new_video_id, path, filename, version_metadata)
            model.db.set_preferred_version(new_video_id, path)
            movies.copy_movie(model.db.get_connection(), video_id, new_video_id)
            
            # Apply original list metadata to this split video
            if original_metadata:
                conn = model.db.get_connection()
                cursor = conn.cursor()
                
                from config import LIST_FIELDS
                for field in LIST_FIELDS:
                    field_lower = field.lower()
                    values = original_metadata.get(field_lower, [])
                    if not values:
                        continue
                    
                    table_name = f'video_{field_lower}'
                    junction_table = f'video_{field_lower}_junction'
                    
                    # Insert values into junction tables
                    for value in values:
                        if not value:
                            continue
                        
                        # Get or create value ID
                        cursor.execute(f'SELECT id FROM {table_name} WHERE value = ?', (value,))
                        row = cursor.fetchone()
                        
                        if row:
                            value_id = row['id']
                        else:
                            cursor.execute(f'INSERT INTO {table_name} (value) VALUES (?)', (value,))
                            value_id = cursor.lastrowid
                        
                        # Create junction entry (use INSERT OR IGNORE to avoid duplicates)
                        cursor.execute(
                            f'INSERT OR IGNORE INTO {junction_table} (video_id, {field_lower}_id) VALUES (?, ?)',
                            (new_video_id, value_id)
                        )
                
                conn.commit()
        if only:                                   # what's left: parts 1..n again (one file left -> a normal video)
            video_parts.renumber(model.db.get_connection(), video_id)
        _relink_plays(model)
        
        return JSONResponse({
            'success': True, 
            'count': len(versions),
            'video_ids': new_video_ids
        })
        
    except Exception as e:
        print(f"Error splitting video: {e}")
        import traceback
        traceback.print_exc()
        return JSONResponse({'error': str(e)}, status_code=500)

@router.get("/duplicates/find")
def find_duplicates(library: str = None, model = Depends(get_model)):
    """
    Find files with same filename in different directories within the same library.
    Returns groups of potential duplicates for user review.
    """
    if not USE_SQLITE:
        return {"duplicates": []}
    
    conn = model.db.get_connection()
    cursor = conn.cursor()
    
    # Build query
    if library and library != "All Videos":
        query = '''
            SELECT 
                fv.filename,
                fv.path,
                fv.video_id,
                fv.file_size,
                fv.length,
                fv.codec,
                fv.total_bitrate,
                fv.resolution,
                fv.date_created,
                v.library
            FROM file_versions fv
            JOIN videos v ON fv.video_id = v.video_id
            WHERE v.library = ? AND fv.deleted_at IS NULL
            ORDER BY fv.filename, fv.path
        '''
        cursor.execute(query, (library,))
    else:
        query = '''
            SELECT 
                fv.filename,
                fv.path,
                fv.video_id,
                fv.file_size,
                fv.length,
                fv.codec,
                fv.total_bitrate,
                fv.resolution,
                fv.date_created,
                v.library
            FROM file_versions fv
            JOIN videos v ON fv.video_id = v.video_id
            WHERE fv.deleted_at IS NULL
            ORDER BY fv.filename, fv.path
        '''
        cursor.execute(query)
    
    rows = cursor.fetchall()
    
    # Group by filename
    from collections import defaultdict
    filename_groups = defaultdict(list)
    
    for row in rows:
        file_dict = dict(row)
        filename = file_dict['filename']
        filename_groups[filename].append(file_dict)
    
    # Find duplicates - same filename, different directories, same library
    duplicates = []
    
    for filename, files in filename_groups.items():
        if len(files) < 2:
            continue
        
        # Group by library
        library_groups = defaultdict(list)
        for f in files:
            library_groups[f['library']].append(f)
        
        # Check each library for duplicates
        for lib, lib_files in library_groups.items():
            if len(lib_files) < 2:
                continue
            
            # Check if they're in different directories
            directories = set()
            for f in lib_files:
                import os
                directory = os.path.dirname(f['path'])
                directories.add(directory)
            
            if len(directories) > 1:
                # These are duplicates - same filename, same library, different dirs
                duplicates.append({
                    'filename': filename,
                    'library': lib,
                    'files': lib_files,
                    'count': len(lib_files)
                })
    
    return {"duplicates": duplicates, "total_groups": len(duplicates)}


@router.get("/file-changes")
def get_file_changes(library: str = None, model = Depends(get_model)):
    """Get file changes for review."""
    if not USE_SQLITE:
        return {"changes": []}
    try:                    # pair up moves again (a deleted file with a new one of the same name and length)
        model.check_cross_library_replacements()
    except Exception as e:
        print(f"[file changes] move check failed: {e}")
    
    # Get changes for the specified library
    changes = model.db.get_file_changes(
        library=library,
        flag_types=['possibly_replaced', 'possible_replacement', 'deleted', 'possible_duplicate']
    )
    
    # For cross-library replacements, we need to fetch the related file from the other library
    all_change_ids = set()
    for change in changes:
        all_change_ids.add(change['id'])
        if change['related_id']:
            all_change_ids.add(change['related_id'])
    
    # Get all related changes (including from other libraries)
    conn = model.db.get_connection()
    cursor = conn.cursor()
    
    if all_change_ids:
        placeholders = ','.join('?' * len(all_change_ids))
        cursor.execute(f'''
            SELECT * FROM file_changes 
            WHERE id IN ({placeholders})
            ORDER BY flagged_at DESC
        ''', list(all_change_ids))
        all_changes = [dict(row) for row in cursor.fetchall()]
    else:
        all_changes = changes
    
    # Group replacements together
    grouped = []
    processed_ids = set()
    
    for change in changes:
        if change['id'] in processed_ids:
            continue
        
        if change['flag_type'] == 'possibly_replaced' and change['related_id']:
            # Find the replacement (might be in a different library)
            replacement = next((c for c in all_changes if c['id'] == change['related_id']), None)
            
            if replacement:
                grouped.append({
                    'type': 'replacement_pair',
                    'original': change,
                    'replacement': replacement
                })
                processed_ids.add(change['id'])
                processed_ids.add(replacement['id'])
        elif change['flag_type'] == 'possible_replacement' and change['related_id']:
            # This is the replacement side - find the original
            original = next((c for c in all_changes if c['id'] == change['related_id']), None)
            
            if original:
                grouped.append({
                    'type': 'replacement_pair',
                    'original': original,
                    'replacement': change
                })
                processed_ids.add(change['id'])
                processed_ids.add(original['id'])
        elif change['flag_type'] == 'possible_duplicate' and change['related_id']:
            # Find the other duplicate
            other = next((c for c in all_changes if c['id'] == change['related_id']), None)
            
            if other and other['id'] not in processed_ids:
                grouped.append({
                    'type': 'duplicate_pair',
                    'file1': change,
                    'file2': other
                })
                processed_ids.add(change['id'])
                processed_ids.add(other['id'])
        elif change['flag_type'] == 'deleted' and not change['related_id']:
            # Deleted without replacement
            grouped.append({
                'type': 'deleted',
                'file': change
            })
            processed_ids.add(change['id'])

    # Enrich each change with cache_id so UI can find thumbnails without spamming 404s.
    # Thumbnails are keyed by cache_id (stored in file_versions), not video_id.
    import hashlib as _hashlib
    def _enrich(ch):
        if not ch:
            return
        fp = ch.get('filepath')
        if not fp:
            return
        cursor.execute('SELECT cache_id FROM file_versions WHERE path = ? LIMIT 1', (fp,))
        row = cursor.fetchone()
        if row and row['cache_id']:
            ch['cache_id'] = row['cache_id']
        else:
            ch['cache_id'] = _hashlib.md5(fp.encode()).hexdigest()

    for g in grouped:
        t = g.get('type')
        if t == 'replacement_pair':
            _enrich(g.get('original'))
            _enrich(g.get('replacement'))
        elif t == 'duplicate_pair':
            _enrich(g.get('file1'))
            _enrich(g.get('file2'))
        elif t == 'deleted':
            _enrich(g.get('file'))

    import db_maintenance
    return {"changes": grouped, "retention_days": db_maintenance.get_settings(conn).get('retention_days')}


@router.post("/file-changes/merge")
async def merge_file_change(request: Request, model = Depends(get_model)):
    """Merge a replaced file with its replacement - transfer metadata from deleted to active file."""
    data = await request.json()
    original_id = data.get('original_id')  # The 'possibly_replaced' (deleted) file
    replacement_id = data.get('replacement_id')  # The 'possible_replacement' (new) file
    
    if not USE_SQLITE:
        return {"success": False, "error": "SQLite required"}
    
    conn = model.db.get_connection()
    cursor = conn.cursor()
    
    # Get both file changes
    cursor.execute('SELECT * FROM file_changes WHERE id = ?', (original_id,))
    original_row = cursor.fetchone()
    
    cursor.execute('SELECT * FROM file_changes WHERE id = ?', (replacement_id,))
    replacement_row = cursor.fetchone()
    
    if not original_row or not replacement_row:
        return {"success": False, "error": "File changes not found"}
    
    original = dict(original_row)
    replacement = dict(replacement_row)
    
    # The "original" should be the 'possibly_replaced' (deleted) one with metadata
    # The "replacement" should be the 'possible_replacement' (new) one
    
    if original['flag_type'] != 'possibly_replaced' or replacement['flag_type'] != 'possible_replacement':
        return {"success": False, "error": "Invalid flag types for merge"}
    
    old_video_id = original['video_id']  # Has the metadata we want to keep
    old_filepath = original['filepath']  # Deleted file path
    new_filepath = replacement['filepath']  # Active file path
    
    if not old_video_id:
        return {"success": False, "error": "No metadata to transfer"}
    
    # ── Discover all junction tables ──────────────────────────────────────────────────
    cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'video_%_junction'"
    )
    junction_tables = [r[0] for r in cursor.fetchall()]

    # ── Get new file's current video_id ──────────────────────────────────────────────
    cursor.execute('SELECT video_id FROM file_versions WHERE path = ?', (new_filepath,))
    row = cursor.fetchone()
    new_video_id = row['video_id'] if row else None

    if not new_video_id:
        return {"success": False, "error": "New file not in database — rescan the target library first"}

    if new_video_id == old_video_id:
        # Already pointing at the right video_id — nothing to do
        conn.commit()
        model.db.clear_file_change(original_id)
        model.db.clear_file_change(replacement_id)
        return {"success": True}

    # ── Ensure old_video_id exists in videos table ───────────────────────────────────────
    # May have been cleaned up by finalize_deletions; reconstruct if needed.
    cursor.execute('SELECT 1 FROM videos WHERE video_id = ?', (old_video_id,))
    if not cursor.fetchone():
        cursor.execute('SELECT * FROM videos WHERE video_id = ?', (new_video_id,))
        nv = cursor.fetchone()
        if not nv:
            return {"success": False, "error": "Cannot restore metadata — videos rows missing for both IDs"}
        d = dict(nv)
        cursor.execute("""
            INSERT OR IGNORE INTO videos
                (video_id, filename_base, library, title, year, rating,
                 favorite, date_added, date_last_edited)
            VALUES (?,?,?,?,?,?,?,?,?)
        """, (old_video_id, d['filename_base'], replacement['library'],
              d['title'], d['year'], d['rating'],
              d['favorite'], d['date_added'], d['date_last_edited']))
    else:
        # Update library to reflect new location
        cursor.execute('UPDATE videos SET library = ? WHERE video_id = ?',
                       (replacement['library'], old_video_id))

    # ── Re-point file_versions to old_video_id (which has all the metadata) ──
    cursor.execute(
        'UPDATE file_versions SET video_id = ? WHERE video_id = ?',
        (old_video_id, new_video_id)
    )

    # ── Delete new_video_id cleanly (junctions first, then videos row) ───────
    for tbl in junction_tables:
        cursor.execute(f'DELETE FROM {tbl} WHERE video_id = ?', (new_video_id,))
    cursor.execute('DELETE FROM videos WHERE video_id = ?', (new_video_id,))

    # ── Remove old deleted file_versions row ───────────────────────────────────
    cursor.execute('DELETE FROM file_versions WHERE path = ?', (old_filepath,))
    import file_plans                                  # clips, fingerprints ... follow the file to its new path
    file_plans.follow_path(conn, old_filepath, new_filepath)

    # ── Refresh technical metadata for new file location ─────────────────────
    from media_handler import MediaHandler
    import os

    if os.path.exists(new_filepath):
        cursor.execute('SELECT 1 FROM file_versions WHERE path = ?', (new_filepath,))
        if cursor.fetchone():
            metadata = MediaHandler.get_extended_metadata(new_filepath)
            info = MediaHandler.get_file_info(new_filepath)
            cursor.execute("""
                UPDATE file_versions
                SET length = ?, length_seconds = ?, file_size = ?,
                    codec = ?, total_bitrate = ?, resolution = ?,
                    is_preferred = 1
                WHERE path = ?
            """, (
                info.get('length', ''),
                int(metadata.get('duration', 0)),
                info.get('file_size'),
                info.get('codec', ''),
                info.get('total_bitrate', ''),
                info.get('resolution', ''),
                new_filepath,
            ))

    conn.commit()

    # Clear file change flags
    model.db.clear_file_change(original_id)
    model.db.clear_file_change(replacement_id)
    _relink_plays(model)

    return {"success": True}

@router.post("/file-changes/ignore")
async def ignore_file_change(request: Request, model = Depends(get_model)):
    """Mark file changes as separate (not a replacement)."""
    data = await request.json()
    change_ids = data.get('change_ids', [])
    
    if not USE_SQLITE:
        return {"success": False}
    
    conn = model.db.get_connection()
    import db_maintenance
    db_maintenance.ensure_schema(conn)          # the reason column
    cursor = conn.cursor()
    
    for change_id in change_ids:
        # Clear related_id to unlink them; 'separate' stops the next scan pairing them up again
        cursor.execute('''
            UPDATE file_changes 
            SET related_id = NULL,
                reason = CASE WHEN flag_type IN ('possibly_replaced', 'possible_replacement', 'possible_duplicate')
                              THEN 'separate' ELSE reason END,
                flag_type = 
                CASE 
                    WHEN flag_type = 'possibly_replaced' THEN 'deleted'
                    WHEN flag_type = 'possible_replacement' THEN 'new'
                    ELSE flag_type
                END
            WHERE id = ?
        ''', (change_id,))
    
    conn.commit()
    
    return {"success": True}


@router.post("/file-changes/backup")
async def file_changes_backup(request: Request, model = Depends(get_model)):
    """File Changes Review, before acting on many rows at once: copy the database first.
    {count, action} -> {success, backup}; on failure the page doesn't go on."""
    from fastapi.responses import JSONResponse
    check_auth(request)
    data = await request.json()
    import db_maintenance as dm
    try:
        name = dm.safety_backup(model.db.get_connection(), f"file-changes {data.get('action') or ''} {int(data.get('count') or 0)}")
    except Exception as e:
        return JSONResponse({'success': False, 'error': f'Could not back up the database: {e}'}, status_code=500)
    return {'success': True, 'backup': name}


@router.post("/file-changes/delete")
async def delete_old_file(request: Request, model = Depends(get_model)):
    """Permanently delete metadata for a deleted file."""
    data = await request.json()
    change_id = data.get('change_id')
    
    if not USE_SQLITE:
        return {"success": False}
    
    conn = model.db.get_connection()
    cursor = conn.cursor()
    
    # Get the file change
    cursor.execute('SELECT * FROM file_changes WHERE id = ?', (change_id,))
    change = cursor.fetchone()
    
    if change:
        change_dict = dict(change)
        video_id = change_dict['video_id']
        path = change_dict.get('filepath')
        
        if video_id and path:
            # Only the missing file goes. The video's other files (e.g. the hevc copy that replaced it) stay,
            # and so does the video - unless this was its last file.
            cursor.execute('DELETE FROM file_versions WHERE path = ? AND video_id = ?', (path, video_id))
            conn.commit()
            others = cursor.execute('SELECT COUNT(*) FROM file_versions WHERE video_id = ? AND deleted_at IS NULL',
                                    (video_id,)).fetchone()[0]
            if others:
                model.db.auto_set_preferred(video_id)
                video_parts.renumber(conn, video_id)          # a part that left: parts 1..n again
                video_id = None                               # keep the video
            elif cursor.execute('SELECT COUNT(*) FROM file_versions WHERE video_id = ?', (video_id,)).fetchone()[0]:
                video_id = None                               # its other files are only missing for now: keep it
        elif video_id and cursor.execute('SELECT COUNT(*) FROM file_versions WHERE video_id = ? AND deleted_at IS NULL',
                                         (video_id,)).fetchone()[0]:
            video_id = None                                   # no file named, and the video still has files: keep it
        
        if video_id:
            # The video's last file is gone: delete the video and all its data
            _snapshot_deleted(conn, video_id)
            cursor.execute('DELETE FROM videos WHERE video_id = ?', (video_id,))
            cursor.execute('DELETE FROM file_versions WHERE video_id = ?', (video_id,))
            
            # Delete from junction tables
            from config import LIST_FIELDS
            for field in LIST_FIELDS:
                junction_table = f'video_{field.lower()}_junction'
                try:
                    cursor.execute(f'DELETE FROM {junction_table} WHERE video_id = ?', (video_id,))
                except:
                    pass
            
            conn.commit()
        
        # Clear the flag
        model.db.clear_file_change(change_id)
    
    return {"success": True}


@router.get("/library/{library}/alert-count")
def get_library_alert_count(library: str, model = Depends(get_model)):
    """Get count of file changes requiring attention."""
    count = model.get_library_alert_count(library)
    return {"count": count}

@router.post("/file-changes/cleanup")
def cleanup_orphaned_file_changes(model = Depends(get_model)):
    """Clean up orphaned file_changes entries."""
    if not USE_SQLITE:
        return {"success": False, "deleted": 0}
    
    try:
        deleted = model.db.cleanup_orphaned_file_changes()
        return {"success": True, "deleted": deleted}
    except Exception as e:
        print(f"Cleanup failed: {e}")
        return {"success": False, "error": str(e), "deleted": 0}