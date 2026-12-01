"""
Searching what's said in the videos (subtitle_search.py): reading caption files, one track per
language, the search box's words / "phrases" / prefix* / -words, and keeping the index current.

    docker run --rm -v "$PWD":/app -w /app lustr:0.1.0 python -m unittest discover -s tests -v
"""
import os
import sqlite3
import sys
import tempfile
import time
import unittest

_DATA = tempfile.mkdtemp(prefix='lustr-test-')
os.environ['LUSTR_DATA_DIR'] = _DATA                 # before config is imported
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import captions                                       # noqa: E402
import subtitle_search as ss                          # noqa: E402

VTT = ('WEBVTT\n\nNOTE made by hand\n\n00:00:01.000 --> 00:00:02.500\nHello <i>there</i>,\nfriend\n\n'
       '1\n00:01:03.250 --> 00:01:05.000 align:start\nI\'m at the café\n\n00:02.000 --> 00:03.000\n  \n')


def write_track(cache_id, file, lang, source, text, mtime=None):
    d = captions.folder(cache_id)
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, file)
    with open(p, 'w', encoding='utf-8') as fh:
        fh.write(text)
    if mtime:
        os.utime(p, (mtime, mtime))
    captions._add_track(cache_id, file, lang, source)


def vtt(*lines):
    return 'WEBVTT\n\n' + ''.join(f'00:00:{i:02d}.000 --> 00:00:{i + 1:02d}.000\n{t}\n\n' for i, t in enumerate(lines))


class Reading(unittest.TestCase):
    def test_parse_vtt(self):
        self.assertEqual(ss.parse_vtt(VTT), [(1.0, 2.5, 'Hello there, friend'), (63.25, 65.0, "I'm at the café")])

    def test_parse_srt(self):
        self.assertEqual(ss.parse_vtt('1\r\n00:00:01,5 --> 00:00:02,000\r\nHi\r\n'), [(1.5, 2.0, 'Hi')])

    def test_one_track_per_language_existing_first(self):
        cid = 'pick1'
        write_track(cid, 'captions.en.whisper.vtt', 'en', 'whisper', vtt('a'))
        write_track(cid, 'captions.en.sidecar.vtt', 'en', 'sidecar', vtt('b'))
        write_track(cid, 'captions.de.whisper.vtt', 'de', 'whisper', vtt('c'))
        self.assertEqual(ss.pick_tracks(cid), [('captions.de.whisper.vtt', 'de'), ('captions.en.sidecar.vtt', 'en')])


class Terms(unittest.TestCase):
    def test_words_phrases_prefixes_and_not(self):
        self.assertEqual(ss.terms('Hello "the café" danc* -bye -"go away" !! don\'t'),
                         [('"Hello"', False), ('"the café"', False), ('"danc"*', False), ('"bye"', True),
                          ('"go away"', True), ('"don t"', False)])

    def test_nothing_to_look_for(self):
        self.assertIsNone(ss.positive_expr(ss.terms('-bye')))
        self.assertEqual(ss.video_sql(ss.terms('-bye ""')), (None, []))

    def test_quotes_cannot_break_out(self):
        self.assertEqual(ss.terms('"a" OR "b'), [('"a"', False), ('"OR"', False), ('"b"', False)])


class Index(unittest.TestCase):
    def setUp(self):
        self.c = sqlite3.connect(':memory:')
        self.c.execute('CREATE TABLE videos (video_id TEXT)')
        self.c.executemany('INSERT INTO videos VALUES (?)', [('v1',), ('v2',), ('v3',)])
        self.ids = {}
        for vid, lines in (('v1', ['Hello there my friend', 'We went dancing at the Café', 'hello again']),
                           ('v2', ['Hello world', 'The dancer is here']),
                           ('v3', ['Nothing of note'])):
            cid = 'c-' + vid + str(id(self))
            write_track(cid, 'captions.en.whisper.vtt', 'en', 'whisper', vtt(*lines))
            self.ids[vid] = cid
        self.r = ss.reconcile(self.c, self.ids)

    def found(self, q, any_of=False):
        sql, p = ss.video_sql(ss.terms(q), 'video_id', any_of)
        return sorted(r[0] for r in self.c.execute(f'SELECT video_id FROM videos v WHERE {sql}', p))

    def test_built(self):
        self.assertEqual(self.r, {'videos': 3, 'read': 3, 'dropped': 0, 'lines': 6})

    def test_search(self):
        self.assertEqual(self.found('hello'), ['v1', 'v2'])
        self.assertEqual(self.found('HELLO cafe'), ['v1'])                       # every word, any case, no accents
        self.assertEqual(self.found('"hello there"'), ['v1'])
        self.assertEqual(self.found('"there hello"'), [])
        self.assertEqual(self.found('danc*'), ['v1', 'v2'])
        self.assertEqual(self.found('dance'), [])                                # whole words
        self.assertEqual(self.found('hello -dancer'), ['v1'])
        self.assertEqual(self.found('note world', any_of=True), ['v2', 'v3'])

    def test_counts_and_lines(self):
        ts = ss.terms('hello')
        self.assertEqual(ss.hit_counts(self.c, ts), {'v1': 2, 'v2': 1})
        got = ss.lines(self.c, ts, ['v1', 'v3'])
        self.assertEqual([(l['start'], l['text']) for l in got['v1']],
                         [(0.0, '\x01Hello\x02 there my friend'), (2.0, '\x01hello\x02 again')])
        self.assertEqual(got['v3'], [])
        self.assertEqual(len(ss.lines(self.c, ts, ['v1'], per_video=1)['v1']), 1)

    def test_only_changes_are_read_again(self):
        self.assertEqual(ss.reconcile(self.c, self.ids)['read'], 0)
        cid = self.ids['v3']
        write_track(cid, 'captions.en.whisper.vtt', 'en', 'whisper', vtt('Now hello'), mtime=time.time() + 5)
        self.assertEqual(ss.reconcile(self.c, self.ids)['read'], 1)
        self.assertEqual(self.found('hello'), ['v1', 'v2', 'v3'])

    def test_videos_without_captions_drop_out(self):
        ids = dict(self.ids)
        del ids['v2']
        r = ss.reconcile(self.c, ids)
        self.assertEqual((r['dropped'], r['videos']), (1, 2))
        self.assertEqual(self.found('world'), [])
        captions.remove(self.ids['v1'])
        self.assertEqual(ss.index_video(self.c, 'v1', self.ids['v1']), 0)
        self.assertEqual(self.found('hello'), [])
        self.assertEqual(ss.stats(self.c), {'videos': 1, 'lines': 1})


if __name__ == '__main__':
    unittest.main()
