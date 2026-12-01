"""
The subtitle editor (captions.read_cues / save_cues / revert / to_srt): saving keeps the original,
an edited track is left alone when captions are made again, Revert puts it back, a track can be
made by hand, and the subtitle search reads an edited track first.

    docker run --rm -v "$PWD":/app -w /app lustr:0.1.0 python -m unittest discover -s tests -v
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

_DATA = tempfile.mkdtemp(prefix='lustr-test-')
os.environ['LUSTR_DATA_DIR'] = _DATA                 # before config is imported
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import captions                                       # noqa: E402
import subtitle_search                                # noqa: E402

WHISPER = 'captions.en.whisper.vtt'
VTT = 'WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello Jon\n\n00:00:03.000 --> 00:00:04.500\nTwo lines\nhere\n'


class Editing(unittest.TestCase):
    def setUp(self):
        self.cid = tempfile.mkdtemp(dir=captions.folder('')).rsplit('/', 1)[1]
        with open(self.file(WHISPER), 'w', encoding='utf-8') as fh:
            fh.write(VTT)
        captions._add_track(self.cid, WHISPER, 'en', 'whisper', 'small')

    def file(self, name):
        return os.path.join(captions.folder(self.cid), name)

    def read(self, name):
        with open(self.file(name), encoding='utf-8') as fh:
            return fh.read()

    def test_read_keeps_line_breaks(self):
        self.assertEqual(captions.read_cues(self.cid, WHISPER),
                         [{'start': 1.0, 'end': 2.0, 'text': 'Hello Jon'}, {'start': 3.0, 'end': 4.5, 'text': 'Two lines\nhere'}])

    def test_save_keeps_the_original_and_marks_it(self):
        cues = captions.read_cues(self.cid, WHISPER)
        cues[0]['text'] = 'Hello John & <you>'
        cues.append({'start': 0.2, 'end': 0.8, 'text': 'First, added'})
        cues.append({'start': 9, 'end': 10, 'text': '   '})                        # empty: dropped
        captions.save_cues(self.cid, WHISPER, cues)
        self.assertEqual([c['text'] for c in captions.read_cues(self.cid, WHISPER)],
                         ['First, added', 'Hello John & <you>', 'Two lines\nhere'])     # in time order, text as typed
        self.assertIn('&amp; &lt;you&gt;', self.read(WHISPER))
        self.assertEqual(self.read(WHISPER + '.orig'), VTT)
        t = captions.tracks(self.cid)[0]
        self.assertTrue(t['edited'])
        self.assertTrue(t['label'].endswith('✎'))
        captions.save_cues(self.cid, WHISPER, [{'start': 1, 'end': 2, 'text': 'Again'}])
        self.assertEqual(self.read(WHISPER + '.orig'), VTT)   # still the first original

    def test_revert(self):
        self.assertFalse(captions.revert(self.cid, WHISPER))                       # nothing to undo
        captions.save_cues(self.cid, WHISPER, [{'start': 1, 'end': 2, 'text': 'Changed'}])
        self.assertTrue(captions.revert(self.cid, WHISPER))
        self.assertEqual(captions.read_cues(self.cid, WHISPER)[0]['text'], 'Hello Jon')
        self.assertFalse(os.path.exists(self.file(WHISPER + '.orig')))
        self.assertFalse(captions.tracks(self.cid)[0]['edited'])

    def test_bad_times_are_refused(self):
        with self.assertRaisesRegex(ValueError, 'Line 2'):
            captions.save_cues(self.cid, WHISPER, [{'start': 1, 'end': 2, 'text': 'a'}, {'start': 5, 'end': 4, 'text': 'b'}])
        with self.assertRaisesRegex(ValueError, 'not numbers'):
            captions.save_cues(self.cid, WHISPER, [{'start': 'x', 'end': 2, 'text': 'a'}])
        self.assertFalse(captions.is_edited(self.cid, WHISPER))

    def test_making_captions_again_leaves_an_edited_track(self):
        captions.save_cues(self.cid, WHISPER, [{'start': 1, 'end': 2, 'text': 'Mine'}])
        fake = mock.MagicMock()
        fake.transcribe.return_value = (iter([mock.Mock(start=0, end=1, text='Whisper again')]),
                                        mock.Mock(language='en', duration=1))
        with mock.patch.object(captions, '_audio'), mock.patch.object(captions, '_load_model', return_value=fake):
            self.assertEqual(captions.transcribe('/x.mp4', self.cid, {'model': 'small', 'cpu_threads': 1, 'language': 'auto'}),
                             ('en', 0))
        self.assertEqual(captions.read_cues(self.cid, WHISPER)[0]['text'], 'Mine')

    def test_a_track_by_hand(self):
        f = captions.save_cues(self.cid, None, [{'start': 1, 'end': 2, 'text': 'Hallo'}], lang='de')
        self.assertEqual(f, 'captions.de.manual.vtt')
        t = next(t for t in captions.tracks(self.cid) if t['file'] == f)
        self.assertEqual((t['lang'], t['source'], t['edited']), ('de', 'manual', False))
        with self.assertRaisesRegex(ValueError, 'already'):
            captions.save_cues(self.cid, None, [], lang='de')
        captions.remove(self.cid)
        self.assertEqual(os.listdir(captions.folder(self.cid)), [])

    def test_the_search_reads_the_edited_track_first(self):
        with open(self.file('captions.en.sidecar.vtt'), 'w', encoding='utf-8') as fh:
            fh.write(VTT)
        captions._add_track(self.cid, 'captions.en.sidecar.vtt', 'en', 'sidecar')
        self.assertEqual(subtitle_search.pick_tracks(self.cid), [('captions.en.sidecar.vtt', 'en')])
        captions.save_cues(self.cid, WHISPER, [{'start': 1, 'end': 2, 'text': 'x'}])
        self.assertEqual(subtitle_search.pick_tracks(self.cid), [(WHISPER, 'en')])

    def test_srt(self):
        self.assertEqual(captions.to_srt(captions.read_cues(self.cid, WHISPER)),
                         '1\n00:00:01,000 --> 00:00:02,000\nHello Jon\n\n2\n00:00:03,000 --> 00:00:04,500\nTwo lines\nhere\n')


if __name__ == '__main__':
    unittest.main()
