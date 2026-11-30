"""
Suggest metadata, a performer billed under another name ("Real Name (as Other Name)"): both names are offered,
and the one this video already has is known, so picking the other can replace it (ext_db._billed_as).

    docker run --rm -v "$PWD":/app -w /app lustr:0.1.0 python -m unittest discover -s tests -v
"""
import os
import sqlite3
import sys
import tempfile
import unittest

_DATA = tempfile.mkdtemp(prefix='lustr-test-')
os.environ['LUSTR_DATA_DIR'] = _DATA                 # before config is imported
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ext_db                                         # noqa: E402
from ext_db import norm_name                          # noqa: E402


class BilledAs(unittest.TestCase):
    def setUp(self):
        self.c = sqlite3.connect(':memory:')
        self.c.execute('CREATE TABLE cast_aliases (alias_name TEXT, primary_name TEXT)')

    def alt(self, cast, aliases=(), on_video=(), name='Real Name', billed='Other Name'):
        self.c.executemany('INSERT INTO cast_aliases VALUES (?, ?)', aliases)
        idx = {norm_name(n): n for n in cast}
        idx.update({norm_name(a): p for a, p in aliases})
        on = {}
        for n in on_video:
            on.setdefault(ext_db.resolve_primary(self.c, n).lower(), n)
        return ext_db._billed_as(self.c, {'name': name, 'as': billed}, idx, on)

    def test_file_has_the_billed_name_only(self):
        a = self.alt(['Other Name'], on_video=['Other Name'])
        self.assertEqual(a, {'real': 'Real Name', 'billed': 'Other Name', 'real_new': True, 'billed_new': False,
                             'on_video': 'Other Name', 'on_video_is': 'billed'})

    def test_both_names_are_cast_entries(self):
        a = self.alt(['Real Name', 'Other Name'], on_video=['Other Name'])
        self.assertEqual((a['real_new'], a['billed_new'], a['on_video_is']), (False, False, 'billed'))

    def test_the_file_has_an_alias_spelling_of_the_real_name(self):
        a = self.alt(['Real Name'], aliases=[('R. Name', 'Real Name')], on_video=['R. Name'])
        self.assertEqual((a['on_video'], a['on_video_is']), ('R. Name', 'real'))       # exactly as the file has it

    def test_not_on_this_video_yet(self):
        a = self.alt(['Real Name'])
        self.assertEqual((a['on_video'], a['on_video_is'], a['billed_new']), (None, None, True))

    def test_an_alias_of_the_same_performer_needs_no_choice(self):
        self.assertIsNone(self.alt(['Real Name'], aliases=[('Other Name', 'Real Name')], on_video=['Other Name']))

    def test_not_billed_differently(self):
        self.assertIsNone(self.alt(['Real Name'], billed=None))
        self.assertIsNone(self.alt(['Real Name'], billed='real  name'))


if __name__ == '__main__':
    unittest.main()
