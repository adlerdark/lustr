"""
Searching within an open collection (the collection page's search box): /api/collections/{id}/items?q=
A manual one keeps the videos the search finds; a smart one adds the search to its own filters.

    docker exec -w /app lustr python3 -m unittest tests.test_collections_search -v
"""
import os
import sys
import tempfile
import types
import unittest

os.environ.setdefault('LUSTR_DATA_DIR', tempfile.mkdtemp(prefix='lustr-test-'))   # before config is imported
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import collections_store as cs                        # noqa: E402
from routes import videos                             # noqa: E402
from tests.test_cast_names import Base                # noqa: E402


class Search(Base):
    """v1: tags a,b  cast Jane Doe   v2: tags a   v3: tags c  title 'Beach Day'"""
    def setUp(self):
        super().setUp()
        for vid, tags in (('v1', 'ab'), ('v2', 'a'), ('v3', 'c')):
            for t in tags:
                row = self.c.execute('SELECT id FROM video_tags WHERE value = ?', (t,)).fetchone()
                tid = row[0] if row else self.c.execute('INSERT INTO video_tags (value) VALUES (?)', (t,)).lastrowid
                self.c.execute('INSERT INTO video_tags_junction (video_id, tags_id) VALUES (?, ?)', (vid, tid))
            self.c.execute("INSERT INTO file_versions (path, video_id, filename, is_preferred) VALUES (?, ?, ?, 1)",
                           (f'/m/Lib/{vid}.mp4', vid, f'{vid}.mp4'))
        self.tag('v1', 'Jane Doe')
        self.c.execute("UPDATE videos SET title = 'Beach Day' WHERE video_id = 'v3'")
        self.c.commit()
        self.model = types.SimpleNamespace(db=self.db, library_groups={}, libraries={'Lib': ['/m/Lib']}, library_settings={},
                                           get_libraries_in_group=lambda g, recursive=True: [])
        real = videos._model
        videos._model = self.model
        self.addCleanup(setattr, videos, '_model', real)

    def found(self, cid, q=None, rules=None):
        d = cs.items(self.model, self.c, cid, paths_only=True, q=q, rules=rules)
        return sorted(x['video_id'] for x in d['paths'])

    def test_manual(self):
        cid = cs.create(self.c, 'Mine', video_ids=['v1', 'v3'])
        self.assertEqual(self.found(cid), ['v1', 'v3'])
        self.assertEqual(self.found(cid, '  '), ['v1', 'v3'])
        self.assertEqual(self.found(cid, 'tags:a'), ['v1'])              # v2 has it too, but isn't in the collection
        self.assertEqual(self.found(cid, 'tags:a OR tags:c'), ['v1', 'v3'])
        self.assertEqual(self.found(cid, '-cast:"Jane Doe"'), ['v3'])
        self.assertEqual(self.found(cid, 'tags:nothing'), [])

    def test_smart(self):
        cid = cs.create(self.c, 'A or C', kind='smart', rules={'query': 'tags:a OR tags:c'})
        self.assertEqual(self.found(cid), ['v1', 'v2', 'v3'])
        self.assertEqual(self.found(cid, 'tags:b'), ['v1'])              # (a OR c) AND b - not a OR (c AND b)
        self.assertEqual(self.found(cid, 'tags:b OR tags:c'), ['v1', 'v3'])
        self.assertEqual(self.found(cid, '-tags:a'), ['v3'])
        # with the sidebar's filters changed while it's open
        self.assertEqual(self.found(cid, 'tags:b', rules={'query': 'tags:c'}), [])
        self.assertEqual(cs.get(self.c, cid)['rules']['query'], 'tags:a OR tags:c')   # nothing saved


if __name__ == '__main__':
    unittest.main()
