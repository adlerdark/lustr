"""
Boolean search: parentheses, AND / OR / NOT (also NOT(...) and -term), nested as deep as you like,
over fields, cast, paths and plain words (search_parser.boolean_tree -> routes/videos.py _bool_sql).

    docker exec -w /app lustr python3 -m unittest tests.test_search_boolean -v
"""
import os
import sys
import tempfile
import types
import unittest

os.environ.setdefault('LUSTR_DATA_DIR', tempfile.mkdtemp(prefix='lustr-test-'))   # before config is imported
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from routes import videos                             # noqa: E402
from search_parser import SearchParser as SP          # noqa: E402
from tests.test_cast_names import Base                # noqa: E402


class Parse(unittest.TestCase):
    def tree(self, q):
        return SP.parse_query(q)[1].get('__bool__')

    def test_not_forms_are_the_same(self):
        want = ('and', [('field', 'tags', ['a']), ('not', ('field', 'tags', ['b']))])
        for q in ('tags:a NOT tags:b', 'tags:a AND NOT(tags:b)', 'tags:a -tags:b', 'tags:a and not (tags:b)'):
            self.assertEqual(self.tree(q), want, q)

    def test_precedence(self):
        # NOT, then AND (also between neighbours), then OR
        self.assertEqual(self.tree('a OR b c'), ('or', [('text', 'a', False), ('and', [('text', 'b', False), ('text', 'c', False)])]))
        self.assertEqual(self.tree('(a OR b) c'), ('and', [('or', [('text', 'a', False), ('text', 'b', False)]), ('text', 'c', False)]))

    def test_nested(self):
        t = self.tree('(tags:x OR tags:y) AND (cast:"Jane Doe" AND NOT(hair:red OR (site:s AND tags:z)))')
        self.assertEqual(t[0], 'and')
        self.assertEqual(t[1][2], ('not', ('or', [('field', 'hair', ['red']),
                                                         ('and', [('field', 'site', ['s']), ('field', 'tags', ['z'])])])))

    def test_simple_searches_unchanged(self):
        self.assertIsNone(SP.boolean_tree('tags:(a,b) beach'))
        self.assertEqual(SP.parse_query('tags:(a,b) beach')[0], 'beach')
        self.assertIsNone(SP.boolean_tree('semi-vintage tags:x'))          # a hyphen inside a word isn't NOT

    def test_whole_search_keywords_pulled_out(self):
        base, ff, libs = SP.parse_query('library:(A,B) res:hd (tags:a OR tags:b)')
        self.assertEqual((base, libs, ff['res']), ('', ['A', 'B'], ['hd']))
        self.assertEqual(ff['__bool__'][0], 'or')
        self.assertEqual(SP.parse_query('NOT library:A tags:x')[2], [])    # under NOT: part of the expression

    def test_and_queries(self):
        # a search typed inside a smart collection: both must match
        self.assertEqual(SP.and_queries('', 'beach'), 'beach')
        self.assertEqual(SP.and_queries('tags:a', ''), 'tags:a')
        self.assertEqual(SP.and_queries('tags:a beach', 'cast:"Jane Doe"'), 'tags:a beach cast:"Jane Doe"')
        self.assertEqual(SP.and_queries('tags:a OR tags:b', 'x or y'), '(tags:a OR tags:b) (x or y)')
        # ...and what applies to everything is still pulled out of a part that got parentheses
        base, ff, libs = SP.parse_query(SP.and_queries('library:A res:hd tags:a OR tags:b', 'beach'))
        self.assertEqual(ff['__bool__'], ('and', [('or', [('and', [('field', 'library', ['A']), ('field', 'res', ['hd']), ('field', 'tags', ['a'])]),
                                                          ('field', 'tags', ['b'])]), ('text', 'beach', False)]))
        base, ff, libs = SP.parse_query(SP.and_queries('library:A res:hd (tags:a OR tags:b)', 'x OR y'))
        self.assertEqual((libs, ff['res']), (['A'], ['hd']))
        self.assertEqual(ff['__bool__'], ('and', [('or', [('field', 'tags', ['a']), ('field', 'tags', ['b'])]),
                                                  ('or', [('text', 'x', False), ('text', 'y', False)])]))

    def test_unbalanced_is_forgiven(self):
        self.assertEqual(self.tree('(a OR b'), ('or', [('text', 'a', False), ('text', 'b', False)]))
        self.assertEqual(self.tree('a) OR b'), ('and', [('text', 'a', False), ('text', 'b', False)]))


class Results(Base):
    """v1: tags a,b  hair red  cast Jane Doe   v2: tags a  hair blonde   v3: tags c  title 'Beach Day'"""
    def setUp(self):
        super().setUp()
        self.add('tags', 'v1', 'a', 'b')
        self.add('tags', 'v2', 'a')
        self.add('tags', 'v3', 'c')
        self.add('hair', 'v1', 'red')
        self.add('hair', 'v2', 'blonde')
        self.tag('v1', 'Jane Doe')
        self.c.execute("UPDATE videos SET title = 'Beach Day' WHERE video_id = 'v3'")
        for vid in ('v1', 'v2', 'v3'):
            self.c.execute("INSERT INTO file_versions (path, video_id, filename, is_preferred) VALUES (?, ?, ?, 1)",
                           (f'/m/Lib/{vid}.mp4', vid, f'{vid}.mp4'))
        self.c.commit()
        self.model = types.SimpleNamespace(library_groups={}, libraries={'Lib': ['/m/Lib']}, get_libraries_in_group=lambda g, recursive=True: [])

    def add(self, field, vid, *values):
        for v in values:
            row = self.c.execute(f'SELECT id FROM video_{field} WHERE value = ?', (v,)).fetchone()
            vid_ = row[0] if row else self.c.execute(f'INSERT INTO video_{field} (value) VALUES (?)', (v,)).lastrowid
            self.c.execute(f'INSERT INTO video_{field}_junction (video_id, {field}_id) VALUES (?, ?)', (vid, vid_))

    def ids(self, q):
        _b, ff, _l = SP.parse_query(q)
        got = videos._bool_video_ids(self.c, self.model, ff)
        return got & {'v1', 'v2', 'v3'}

    def test_examples(self):
        self.assertEqual(self.ids('(tags:a OR tags:c) AND (tags:a) AND (NOT(tags:b))'), {'v2'})
        self.assertEqual(self.ids('(tags:a OR tags:c) AND (tags:a AND NOT(hair:red))'), {'v2'})
        self.assertEqual(self.ids('NOT tags:a'), {'v3'})
        self.assertEqual(self.ids('-tags:a OR cast:"Jane Doe"'), {'v1', 'v3'})

    def test_same_field_twice_means_both(self):
        self.assertEqual(self.ids('tags:a tags:b'), {'v1'})
        self.assertEqual(self.ids('tags:a OR tags:c'), {'v1', 'v2', 'v3'})

    def test_words_paths_and_titles(self):
        self.assertEqual(self.ids('beach OR hair:blonde'), {'v2', 'v3'})
        self.assertEqual(self.ids('NOT beach AND NOT jane'), {'v2'})               # words also search cast
        self.assertEqual(self.ids('path:v1 OR title:beach'), {'v1', 'v3'})
        self.assertEqual(self.ids('(tags:a* OR tags:c) -tags:b'), {'v2', 'v3'})   # wildcards

    def test_unknown_field_matches_nothing(self):
        self.assertEqual(self.ids('nosuchfield:x OR tags:c'), {'v3'})

    def said(self):
        import subtitle_search
        videos._model = types.SimpleNamespace(db=self.db)
        subtitle_search.ensure_schema(self.c)
        self.c.executemany('INSERT INTO caption_lines (video_id, start, end, lang, text) VALUES (?, 0, 1, ?, ?)',
                           [('v1', 'en', 'Hello there'), ('v1', 'en', 'Pizza time'), ('v2', 'en', 'Well hello'),
                            ('v3', 'en', 'Café au lait')])

    def said_ids(self, q):
        """As the library query does: a said: that applies to everything is pulled out, the rest is boolean."""
        _b, ff, _l = SP.parse_query(q)
        got = {'v1', 'v2', 'v3'}
        said = videos._pop_said_filter(ff)
        if said:
            sql, p = videos._said_sql(said)
            got &= {r[0] for r in self.c.execute(f'SELECT video_id FROM videos v WHERE {sql}', p)}
        bool_ids = videos._bool_video_ids(self.c, self.model, ff)
        return got if bool_ids is None else got & bool_ids

    def test_said_in_the_captions(self):
        self.said()
        self.assertEqual(self.said_ids('said:hello'), {'v1', 'v2'})
        self.assertEqual(self.said_ids('said:"hello there"'), {'v1'})
        self.assertEqual(self.said_ids('said:hello said:pizza'), {'v1'})              # both said
        self.assertEqual(self.said_ids('said:hello AND tags:a AND NOT tags:b'), {'v2'})
        self.assertEqual(self.said_ids('said:pizza OR said:cafe'), {'v1', 'v3'})
        self.assertEqual(self.said_ids('-said:hello OR tags:b'), {'v1', 'v3'})
        self.assertEqual(self.said_ids('(said:hel* OR tags:c) AND NOT tags:b'), {'v2', 'v3'})

    def test_said_through_the_library_query(self):
        self.said()
        sql, p = videos._said_sql(videos._pop_said_filter({'said': ['hello', ('EXACT', 'well hello')]}))
        self.assertEqual({r[0] for r in self.c.execute(f'SELECT video_id FROM videos v WHERE {sql}', p)}, {'v2'})
        self.assertEqual(videos._said_sql(videos._pop_said_filter({'said': ['!!']}) or ['!!']), ('0', []))


if __name__ == '__main__':
    unittest.main()
