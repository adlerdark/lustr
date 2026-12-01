# This file is: ./subtitle_search.py
"""
Searching what's said in the videos: every caption line in an SQLite FTS5 table.

The captions themselves live in each video's cache folder (captions.py). This keeps their text
searchable: one row per caption line (video, start, end, language, text), words matched whole,
ignoring case and accents ('cafe' finds 'Café'); 'danc*' is a prefix, "a phrase" is a phrase and
-word / -"a phrase" leaves out the videos that have it.

A video's lines come from one track per language (a subtitle file or a track in the file before
Whisper's), and caption_lines_state remembers which files and dates they were read from, so
reconcile() only rereads what changed. routes/captions.py keeps it current alongside the list
of captioned videos (sync_one / sync_all).

No FastAPI imports.
"""
import os
import re

import captions

TABLE = 'caption_lines'
STATE = 'caption_lines_state'
TEXT_COL = 4                                     # highlight() column: video_id, start, end, lang, text
SOURCE_ORDER = {'manual': 0, 'sidecar': 1, 'embedded': 2, 'whisper': 3}       # an edited track comes first of all


# ---------- schema ----------
def ensure_schema(conn):
    conn.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS {TABLE} USING fts5(video_id UNINDEXED, start UNINDEXED, "
                 f"end UNINDEXED, lang UNINDEXED, text, tokenize = 'unicode61 remove_diacritics 2')")
    # one row per captioned video, also when its captions hold no text (so it isn't read again and again);
    # its lines are the index rows first_row..last_row (deleting by video_id would scan the whole index)
    conn.execute(f'CREATE TABLE IF NOT EXISTS {STATE} (video_id TEXT PRIMARY KEY, cache_id TEXT, stamp TEXT, '
                 f'lines INTEGER, first_row INTEGER, last_row INTEGER)')


# ---------- reading caption files ----------
_TIME = re.compile(r'(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})')
_TAG = re.compile(r'<[^>]*>')


def _secs(m):
    h, mi, s, ms = m.groups()
    return int(h or 0) * 3600 + int(mi) * 60 + int(s) + int(ms.ljust(3, '0')) / 1000


def parse_vtt(text, keep_breaks=False):
    """WebVTT (or SRT) text -> [(start, end, text)]: tags dropped, a cue's lines joined with a space
    (keep_breaks: with a line break, for the editor)."""
    text = (text or '').lstrip('﻿').replace('\r\n', '\n').replace('\r', '\n')
    out = []
    for block in re.split(r'\n\s*\n', text):
        lines = [l for l in block.split('\n') if l.strip()]
        k = next((i for i, l in enumerate(lines) if '-->' in l), None)
        if k is None:
            continue                                         # the header, NOTE / STYLE blocks
        a, _, b = lines[k].partition('-->')
        ma, mb = _TIME.search(a), _TIME.search(b)
        if not (ma and mb):
            continue
        t = '\n'.join(_TAG.sub('', l).strip() for l in lines[k + 1:])
        t = t.replace('&nbsp;', ' ').replace('&amp;', '&').replace('&lt;', '<').replace('&gt;', '>')
        t = '\n'.join(re.sub(r'[ \t]+', ' ', l).strip() for l in t.split('\n') if l.strip()) if keep_breaks \
            else re.sub(r'\s+', ' ', t).strip()
        if t:
            out.append((round(_secs(ma), 3), round(_secs(mb), 3), t))
    return out


def pick_tracks(cache_id):
    """One track per language, your own / existing subtitles before Whisper's. -> [(file, lang)]"""
    best = {}
    for t in captions.tracks(cache_id):
        lang = t.get('lang') or 'und'
        rank = -1 if t.get('edited') else SOURCE_ORDER.get(t.get('source'), 9)
        if lang not in best or rank < best[lang][0]:
            best[lang] = (rank, t['file'])
    return [(f, lang) for lang, (_, f) in sorted(best.items())]


def stamp(cache_id):
    """What the video's lines are read from: the chosen files and their dates ('' = no captions)."""
    parts = []
    for f, lang in pick_tracks(cache_id):
        try:
            parts.append(f'{f}@{int(os.path.getmtime(os.path.join(captions.folder(cache_id), f)))}')
        except OSError:
            pass
    return '|'.join(parts)


# ---------- keeping it current ----------
def _drop_lines(conn, video_id):
    row = conn.execute(f'SELECT first_row, last_row FROM {STATE} WHERE video_id = ?', (video_id,)).fetchone()
    if row and row[0] is not None:
        conn.execute(f'DELETE FROM {TABLE} WHERE rowid BETWEEN ? AND ?', row)


def forget(conn, video_id):
    ensure_schema(conn)
    _drop_lines(conn, video_id)
    conn.execute(f'DELETE FROM {STATE} WHERE video_id = ?', (video_id,))


def index_video(conn, video_id, cache_id, st=None):
    """(Re)read one video's caption lines. -> number of lines (0: none, and it's left out)."""
    ensure_schema(conn)
    st = stamp(cache_id) if st is None else st
    _drop_lines(conn, video_id)
    rows = []
    for f, lang in pick_tracks(cache_id) if st else []:
        try:
            with open(os.path.join(captions.folder(cache_id), f), encoding='utf-8', errors='replace') as fh:
                rows += [(video_id, s, e, lang, t) for s, e, t in parse_vtt(fh.read())]
        except OSError:
            pass
    if not st:                                               # no captions at all: not a captioned video
        conn.execute(f'DELETE FROM {STATE} WHERE video_id = ?', (video_id,))
        return 0
    first = last = None
    if rows:
        last_id = conn.execute(f'SELECT rowid FROM {TABLE} ORDER BY rowid DESC LIMIT 1').fetchone()
        first = (last_id[0] if last_id else 0) + 1
        last = first + len(rows) - 1
        conn.executemany(f'INSERT INTO {TABLE} (rowid, video_id, start, end, lang, text) VALUES (?, ?, ?, ?, ?, ?)',
                         [(first + i, *r) for i, r in enumerate(rows)])
    conn.execute(f'INSERT OR REPLACE INTO {STATE} (video_id, cache_id, stamp, lines, first_row, last_row) '
                 f'VALUES (?, ?, ?, ?, ?, ?)', (video_id, cache_id, st, len(rows), first, last))
    return len(rows)


def reconcile(conn, wanted, force=False):
    """wanted: {video_id: cache_id} of every captioned video. Rereads the videos whose caption files
    changed, drops the ones no longer there. -> {'videos', 'read', 'dropped', 'lines'}"""
    ensure_schema(conn)
    have = {v: (c, s) for v, c, s in conn.execute(f'SELECT video_id, cache_id, stamp FROM {STATE}')}
    read = dropped = 0
    for vid in set(have) - set(wanted):
        forget(conn, vid)
        dropped += 1
    for i, (vid, cid) in enumerate(wanted.items()):
        st = stamp(cid)
        if force or have.get(vid) != (cid, st):
            index_video(conn, vid, cid, st)
            read += 1
            if read % 200 == 0:
                conn.commit()
    conn.commit()
    return {**stats(conn), 'read': read, 'dropped': dropped}


def stats(conn):
    ensure_schema(conn)
    n, lines = conn.execute(f'SELECT COUNT(*), COALESCE(SUM(lines), 0) FROM {STATE} WHERE lines > 0').fetchone()
    return {'videos': n, 'lines': lines}


# ---------- the query ----------
_TERM = re.compile(r'(-)?(?:"([^"]*)"?|(\S+))')
_WORD = re.compile(r'\w+', re.UNICODE)


def terms(query):
    """The search box -> [(fts5 expression, negated)]. Each word, "phrase" or prefix* is one term;
    punctuation inside it is ignored ("don't" = "don t", as the index splits it)."""
    out = []
    for m in _TERM.finditer(query or ''):
        neg, phrase, word = bool(m.group(1)), m.group(2), m.group(3)
        raw = phrase if phrase is not None else word
        prefix = phrase is None and raw.endswith('*')
        words = _WORD.findall(raw)
        if not words:
            continue
        expr = '"' + ' '.join(words) + '"' + ('*' if prefix else '')
        out.append((expr, neg))
    return out


def positive_expr(ts):
    """The terms to find lines by (any of them) -> fts5 expression, or None."""
    pos = [e for e, neg in ts if not neg]
    return ' OR '.join(pos) if pos else None


def video_sql(ts, col='v.video_id', any_of=False):
    """Videos whose captions have every term (any_of: at least one), none of the -terms -> (sql, params).
    Without a term to look for: (None, [])."""
    pos = [e for e, neg in ts if not neg]
    if not pos:
        return None, []
    sub = f'SELECT video_id FROM {TABLE} WHERE {TABLE} MATCH ?'
    if any_of:
        parts, params = [f'{col} IN ({sub})'], [' OR '.join(pos)]
    else:
        parts, params = [f'{col} IN ({sub})' for _ in pos], list(pos)
    for e, neg in ts:
        if neg:
            parts.append(f'{col} NOT IN ({sub})')
            params.append(e)
    return '(' + ' AND '.join(parts) + ')', params


def hit_counts(conn, ts):
    """{video_id: matching lines} for the terms to look for."""
    expr = positive_expr(ts)
    if not expr:
        return {}
    ensure_schema(conn)
    return dict(conn.execute(f'SELECT video_id, COUNT(*) FROM {TABLE} WHERE {TABLE} MATCH ? GROUP BY video_id', (expr,)))


MARK_ON, MARK_OFF = '\x01', '\x02'


def lines(conn, ts, video_ids, per_video=None):
    """The matching lines of these videos -> {video_id: [{start, end, lang, text}]}, in time order;
    the matched words are between MARK_ON and MARK_OFF."""
    expr = positive_expr(ts)
    out = {v: [] for v in video_ids}
    if not expr or not video_ids:
        return out
    ensure_schema(conn)
    q = ','.join('?' * len(video_ids))
    for vid, s, e, lang, text in conn.execute(
            f"SELECT video_id, start, end, lang, highlight({TABLE}, {TEXT_COL}, char(1), char(2)) FROM {TABLE} "
            f"WHERE {TABLE} MATCH ? AND video_id IN ({q}) ORDER BY video_id, start", (expr, *video_ids)):
        if per_video is None or len(out[vid]) < per_video:
            out[vid].append({'start': s, 'end': e, 'lang': lang, 'text': text})
    return out
