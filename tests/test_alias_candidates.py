"""
Suggest attributes on a linked performer: the linked record's aliases they don't have yet, each with what adding it
would mean here (ext_db.alias_candidates). None is added by itself.

    docker run --rm -v "$PWD":/app -w /app lustr:0.1.0 python -m unittest discover -s tests -v
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest

_DATA = tempfile.mkdtemp(prefix='lustr-test-')
os.environ['LUSTR_DATA_DIR'] = _DATA                 # before config is imported
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ext_db                                         # noqa: E402


class AliasCandidates(unittest.TestCase):
    def setUp(self):
        c = self.c = sqlite3.connect(':memory:')
        c.execute('CREATE TABLE cast_aliases (primary_name TEXT, alias_name TEXT)')
        c.execute('CREATE TABLE video_cast (id INTEGER PRIMARY KEY, value TEXT)')
        c.execute('CREATE TABLE video_cast_junction (video_id TEXT, cast_id INTEGER)')
        c.executemany('INSERT INTO cast_aliases VALUES (?, ?)', [('Jane Doe', 'J. Doe'), ('Someone Else', 'Janie'),
                                                                 ('Jade D', 'Jade Dee')])
        c.executemany('INSERT INTO video_cast VALUES (?, ?)', [(1, 'Jane Doe'), (2, 'jade d'), (3, 'Jade D')])
        c.executemany('INSERT INTO video_cast_junction VALUES (?, ?)', [('v1', 1), ('v2', 2), ('v3', 2), ('v4', 3)])

    def cands(self, aliases):
        return ext_db.alias_candidates(self.c, 'Jane Doe', {'ext_aliases': json.dumps(aliases)})

    def test_what_each_alias_would_mean(self):
        got = {a['name']: a for a in self.cands(['J. Doe', 'jane doe', 'Janie', 'Jade D', 'Brand New', 'brand new', ''])}
        self.assertEqual(list(got), ['Janie', 'Jade D', 'Brand New'])     # hers already, a repeat, a blank: left out
        self.assertEqual(got['Janie']['alias_of'], 'Someone Else')                            # can't be added here
        self.assertEqual((got['Jade D']['videos'], got['Jade D']['has_aliases']), (1, 1))     # its own entry: merged
        self.assertEqual((got['Brand New']['videos'], got['Brand New']['alias_of']), (0, None))

    def test_your_library_spelling_is_used(self):
        self.c.execute('DELETE FROM video_cast WHERE id = 3')
        self.assertEqual(self.cands(['JADE D'])[0]['name'], 'jade d')

    def test_no_link_or_no_aliases(self):
        self.assertEqual(ext_db.alias_candidates(self.c, 'Jane Doe', {}), [])
        self.assertEqual(self.cands([]), [])


if __name__ == '__main__':
    unittest.main()
