"""
Settings -> Maintenance -> Performers with no videos (db_maintenance.cast_without_videos): someone on a
photo album isn't listed, nor anyone you chose to keep (until you list them again); deleting never
touches either. And the preview's unused values say which ones they are.

    docker run --rm -v "$PWD":/app -w /app lustr:0.1.0 python -m unittest discover -s tests -v
"""
import os
import sys
import tempfile
import unittest

os.environ.setdefault('LUSTR_DATA_DIR', tempfile.mkdtemp(prefix='lustr-test-'))   # before config is imported
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db_maintenance as dm                           # noqa: E402
from tests.test_cast_names import Base                # noqa: E402


class CastWithoutVideos(Base):
    def setUp(self):
        super().setUp()
        self.tag('v1', 'In A Video')
        c = self.c
        c.execute('CREATE TABLE IF NOT EXISTS cast_gender (cast_name TEXT PRIMARY KEY, gender TEXT)')
        c.executemany('INSERT INTO cast_gender (cast_name, gender) VALUES (?, ?)',
                      [(n, 'female') for n in ('In A Video', 'Nowhere', 'Photo Only', 'Photo Alias', 'Keeper')])
        c.execute("INSERT INTO cast_aliases (alias_name, primary_name) VALUES ('P. Alias', 'Photo Alias')")
        c.execute('CREATE TABLE IF NOT EXISTS image_album_meta (folder TEXT, field TEXT, value TEXT)')
        c.executemany('INSERT INTO image_album_meta VALUES (?, ?, ?)',
                      [('/p/a', 'cast', 'photo only'), ('/p/b', 'male_cast', 'P. Alias'), ('/p/c', 'tags', 'Nowhere')])
        c.commit()

    def names(self, key='performers'):
        return [p['name'] for p in dm.cast_without_videos(self.c)[key]]

    def test_photo_albums_count(self):
        got = dm.cast_without_videos(self.c)
        self.assertEqual(self.names(), ['Keeper', 'Nowhere'])          # an album's tags don't count, its cast does
        self.assertEqual(got['in_albums'], 2)                           # any case, or under an alias

    def test_keep_and_list_again(self):
        dm.keep_cast_without_videos(self.c, ['keeper'])                 # any case
        self.assertEqual((self.names(), self.names('kept')), (['Nowhere'], ['Keeper']))
        self.assertEqual([p['name'] for p in dm.orphan_cast_profiles(self.c)], ['Nowhere'])
        dm.keep_cast_without_videos(self.c, ['Keeper'], keep=False)
        self.assertEqual((self.names(), self.names('kept')), (['Keeper', 'Nowhere'], []))

    def test_unused_values_are_named(self):
        self.c.execute("INSERT INTO video_tags (value) VALUES ('stray tag')")
        self.c.execute("INSERT INTO video_cast (value) VALUES ('Bare Name')")
        self.c.commit()
        r = dm.orphan_values(self.c)
        self.assertEqual(sorted(r['samples']), ['cast: Bare Name', 'tags: stray tag'])
        self.assertEqual(r['count'], 2)


if __name__ == '__main__':
    unittest.main()
