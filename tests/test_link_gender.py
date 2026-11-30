"""
Linking a performer (ext_db.gender_check): when the linked record says another gender than yours, it's offered (ext_db.gender_check);
"Keep mine" stops the offer until the record's gender changes.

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


class GenderCheck(unittest.TestCase):
    def setUp(self):
        self.c = sqlite3.connect(':memory:')
        self.c.execute('CREATE TABLE cast_gender (cast_name TEXT PRIMARY KEY, gender TEXT)')
        self.c.execute('CREATE TABLE cast_gender_kept (cast_name TEXT PRIMARY KEY, ext_gender TEXT NOT NULL, kept_at TIMESTAMP)')

    def check(self, mine, theirs, source='stashdb'):
        if mine:
            self.c.execute('INSERT OR REPLACE INTO cast_gender VALUES (?, ?)', ('Jane Doe', mine))
        return ext_db.gender_check(self.c, 'Jane Doe', {'ext_gender': theirs, 'ext_source': source})

    def test_a_different_gender_is_offered(self):
        g = self.check('female', 'MALE')
        self.assertEqual((g['current'], g['suggested'], g['ext_gender'], g['source_label']), ('female', 'male', 'Male', 'StashDB'))

    def test_trans_directions(self):
        self.assertEqual(self.check('female', 'TRANSGENDER_FEMALE')['suggested'], 'trans_female')
        self.assertIsNone(self.check('trans_male', 'TRANSGENDER_MALE'))

    def test_no_gender_of_yours_is_offered_too(self):
        self.assertEqual(self.check(None, 'FEMALE')['current'], None)

    def test_the_same_or_unusable_says_nothing(self):
        self.assertIsNone(self.check('male', 'MALE'))
        for theirs in (None, '', 'NON_BINARY', 'INTERSEX', 'TRANSGENDER'):
            self.assertIsNone(self.check('female', theirs), theirs)

    def test_keep_mine_until_the_record_changes(self):
        self.c.execute('INSERT INTO cast_gender_kept (cast_name, ext_gender) VALUES (?, ?)', ('Jane Doe', 'male'))
        self.assertIsNone(self.check('female', 'MALE'))
        self.assertEqual(self.check('female', 'TRANSGENDER_MALE')['suggested'], 'trans_male')    # it changed: ask again

    def test_not_linked(self):
        self.assertIsNone(ext_db.gender_check(self.c, 'Nobody', {}))


if __name__ == '__main__':
    unittest.main()
