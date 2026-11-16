"""
Scene matching uses the video's own tags and orientation (ext_db.py: score_scene), and a search can be
kept to the performers / sites you pick (_force_clues, find_scene_candidates).

    docker exec -w /app lustr python3 -m unittest tests.test_scene_tags -v
"""
import os
import sys
import tempfile
import unittest

os.environ.setdefault('LUSTR_DATA_DIR', tempfile.mkdtemp(prefix='lustr-test-'))   # before config is imported
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ext_db                                         # noqa: E402
from tests.test_cast_names import Base                # noqa: E402

TAGMAP = {
    'creampie': {'field': 'cumshot', 'value': 'creampie', 'status': 'confirmed', 'type_values': '{"gay": "breeding"}'},
    'anal': {'field': 'feature', 'value': 'anal', 'status': 'auto', 'type_values': None},
    'blonde': {'field': 'hair', 'value': 'blonde', 'status': 'ignored', 'type_values': None},
    'gay': {'field': 'orientation', 'value': 'gay', 'status': 'confirmed', 'type_values': None},
    'straight': {'field': 'orientation', 'value': 'straight', 'status': 'confirmed', 'type_values': None},
}


def clues(tags=None, types=None, source='tag', **over):
    c = {'video_id': 'v1', 'title': 'A Scene', 'date': None, 'year': None, 'duration': None, 'cast': [],
         'movie_title': None, 'scene_number': None, 'sites': [],
         'tags': tags or {}, 'types': types or [], 'types_source': source if types else None, '_tagmap': TAGMAP}
    c.update(over)
    return c


def scene(tags=(), genders=(), **over):
    sc = {'id': 's1', 'source': 'stashdb', 'kind': 'scene', 'title': 'A Scene', 'date': '', 'duration': None,
          'studio_id': None, 'studio_name': None, 'parent_id': None, 'parent_name': None, 'tags': list(tags),
          'performers': [{'id': f'p{i}', 'name': f'Person {i}', 'as': None, 'gender': g} for i, g in enumerate(genders)]}
    sc.update(over)
    return sc


def reason(sc, cl, start):
    return next((r for r in ext_db.score_scene(sc, cl)[1] if r.startswith(start)), None)


class Tags(unittest.TestCase):
    def test_mapped_tag_the_video_has(self):
        cl = clues({'cumshot': ['Creampie'], 'feature': ['anal']})
        self.assertEqual(reason(scene(['Creampie', 'Anal']), cl, 'tags:'), 'tags: Creampie, anal')
        plain = ext_db.score_scene(scene(), cl)[0]
        self.assertEqual(ext_db.score_scene(scene(['Creampie', 'Anal']), cl)[0], plain + 2 * ext_db.TAG_MATCH_POINTS)

    def test_value_for_this_videos_orientation(self):
        gay = clues({'cumshot': ['breeding']}, ['gay'])
        self.assertEqual(reason(scene(['Creampie']), gay, 'tags:'), 'tags: breeding')
        self.assertIsNone(reason(scene(['Creampie']), clues({'cumshot': ['breeding']}, ['straight']), 'tags:'))

    def test_ignored_mapping_and_other_field_dont_count(self):
        self.assertIsNone(reason(scene(['Blonde']), clues({'hair': ['blonde']}), 'tags:'))
        self.assertIsNone(reason(scene(['Anal']), clues({'tags': ['anal']}), 'tags:'))        # mapped to feature

    def test_unmapped_tag_matches_a_value_of_that_name(self):
        self.assertEqual(reason(scene(['Hot Tub']), clues({'theme': ['hot.tub']}), 'tags:'), 'tags: hot.tub')

    def test_points_are_capped_and_nothing_is_taken_off(self):
        cl = clues({'theme': ['a', 'b', 'c', 'd', 'e', 'f']})
        plain = ext_db.score_scene(scene(), cl)[0]
        self.assertEqual(ext_db.score_scene(scene(list('abcdef')), cl)[0], plain + ext_db.TAG_MATCH_MAX)
        self.assertEqual(ext_db.score_scene(scene(['x', 'y']), cl)[0], plain)

    def test_clues_without_tags_still_score(self):
        old = {k: v for k, v in clues().items() if k not in ('tags', 'types', 'types_source', '_tagmap')}
        self.assertIsNone(reason(scene(['Creampie', 'Gay']), old, 'tags:'))


class Orientation(unittest.TestCase):
    def test_same_and_different_by_tag(self):
        gay = clues(types=['gay'])
        self.assertEqual(reason(scene(['Gay']), gay, 'orientation'), 'orientation: gay')
        self.assertEqual(reason(scene(['Straight']), gay, 'different'), 'different orientation: straight (yours: gay)')
        same, other = ext_db.score_scene(scene(['Gay']), gay)[0], ext_db.score_scene(scene(['Straight']), gay)[0]
        self.assertEqual(same - other, ext_db.ORIENTATION_SAME + ext_db.ORIENTATION_DIFFERENT)

    def test_guess_from_performers(self):
        t = lambda *g: ext_db._scene_types(scene(genders=g))[0]
        self.assertEqual(t('MALE', 'MALE'), {'gay'})
        self.assertEqual(t('FEMALE', 'FEMALE'), {'lesbian'})
        self.assertEqual(t('MALE', 'FEMALE'), {'straight'})
        self.assertEqual(t('MALE', 'TRANSGENDER_FEMALE'), {'trans'})
        self.assertEqual(t('MALE'), set())                      # a solo says nothing
        self.assertEqual(t('MALE', None), set())                # someone's gender isn't known
        self.assertTrue(reason(scene(genders=['MALE', 'FEMALE']), clues(types=['gay']), 'different orientation'))
        self.assertEqual(reason(scene(['Gay'], ['MALE', 'FEMALE']), clues(types=['gay']), 'orientation'), 'orientation: gay')   # its tags decide

    def test_unknown_on_either_side_is_not_judged(self):
        self.assertIsNone(reason(scene(['Gay']), clues(), 'different'))
        self.assertIsNone(reason(scene(), clues(types=['gay']), 'different'))

    def test_loose_cases(self):
        v = ext_db.orientation_verdict
        self.assertIsNone(v(['bisexual'], {'straight'}))
        self.assertIsNone(v(['straight'], {'bisexual'}))
        self.assertIsNone(v(['trans'], {'straight'}))
        self.assertIsNone(v(['straight'], {'trans'}, guess=True))
        self.assertEqual(v(['straight'], {'trans'}), 'different')
        self.assertIsNone(v(['straight'], {'lesbian'}))         # girl-girl on a straight site, "Lesbian" on a threesome
        self.assertIsNone(v(['lesbian'], {'straight'}, guess=True))
        self.assertEqual(v(['lesbian'], {'gay'}), 'different')
        self.assertEqual(v(['straight'], {'gay'}, guess=True), 'different')


class VideoClues(Base):
    def test_clues_carry_tags_types_and_mappings(self):
        self.c.execute("INSERT INTO file_versions (video_id, path, filename) VALUES ('v1', '/lib/a.mp4', 'a.mp4')")
        for field, value in (('feature', 'anal'), ('orientation', 'Gay')):
            vid = self.c.execute(f'INSERT INTO video_{field} (value) VALUES (?)', (value,)).lastrowid
            self.c.execute(f'INSERT INTO video_{field}_junction (video_id, {field}_id) VALUES (?, ?)', ('v1', vid))
        self.c.execute("INSERT INTO ext_tag_map (ext_source, ext_tag, field, value, status) VALUES ('any', 'anal sex', 'feature', 'anal', 'confirmed')")
        self.c.commit()
        cl = ext_db.video_clues(self.c, '/lib/a.mp4')
        self.assertEqual((cl['tags'], cl['types'], cl['types_source']), ({'feature': ['anal']}, ['gay'], 'tag'))
        self.assertEqual(reason(scene(['Anal Sex']), cl, 'tags:'), 'tags: anal')
        self.assertNotIn('_tagmap', ext_db._public_clues(cl))


class Forced(Base):
    """Only cast / Only site: the search is about your picks, and only their scenes come back."""
    def setUp(self):
        super().setUp()
        self.saved = {n: getattr(ext_db, n) for n in ('scenes_search', 'scenes_query', 'performer_catalog', 'api_key')}
        self.queries = []
        mine = scene(id='s-mine', studio_id='st-1', studio_name='Good Studio')
        mine['performers'] = [{'id': 'p-jane', 'name': 'Jane Doe', 'as': None, 'gender': 'FEMALE'}]
        other = scene(id='s-other', studio_id='st-2', studio_name='Other Studio')
        other['performers'] = [{'id': 'p-x', 'name': 'Someone Else', 'as': None, 'gender': 'FEMALE'}]
        aka = scene(id='s-aka', studio_id='st-2', studio_name='Other Studio')
        aka['performers'] = [{'id': 'p-y', 'name': 'J. Doe', 'as': None, 'gender': 'FEMALE'}]
        ext_db.api_key = lambda source: 'key' if source == 'stashdb' else ''
        ext_db.scenes_search = lambda source, term, per_page=25: [dict(mine), dict(other), dict(aka)]
        ext_db.scenes_query = lambda source, inp, pages=1, per_page=100: self.queries.append(inp) or [dict(mine)]
        ext_db.performer_catalog = lambda conn, source, pid, refresh=False: ([], True)
        self.c.execute("INSERT INTO cast_ext_link (cast_name, ext_source, ext_id) VALUES ('Jane Doe', 'stashdb', 'p-jane')")
        self.c.execute("INSERT INTO cast_aliases (alias_name, primary_name) VALUES ('J. Doe', 'Jane Doe')")
        ext_db._save_site_link(self.c, ext_db.site_key('good.studio'), 'stashdb', {'ext_id': 'st-1', 'name': 'Good Studio'}, 'studio')
        self.c.commit()

    def tearDown(self):
        for n, f in self.saved.items():
            setattr(ext_db, n, f)

    def find(self, cast=None, sites=None, query=None):
        cl = ext_db._force_clues(self.c, clues(path=None), cast, sites)
        results, notes = ext_db.find_scene_candidates(self.c, 'stashdb', cl, query, 'stashdb')
        return [r['id'] for r in results], notes, cl

    def test_nothing_forced_keeps_everything(self):
        ids, _, cl = self.find()
        self.assertEqual(sorted(ids), ['s-aka', 's-mine', 's-other'])
        self.assertNotIn('forced', cl)

    def test_only_cast_by_link_or_any_of_their_names(self):
        ids, notes, cl = self.find(cast=['J. Doe'])                        # an alias: the performer it belongs to
        self.assertEqual(sorted(ids), ['s-aka', 's-mine'])
        self.assertEqual((cl['cast'], cl['cast_source']), ([{'name': 'Jane Doe', 'ext_id': 'p-jane'}], 'your pick'))
        self.assertIn('1 left out (not your cast)', notes)

    def test_only_site(self):
        ids, _, cl = self.find(sites=['good.studio'])
        self.assertEqual(ids, ['s-mine'])
        self.assertEqual(cl['site_source'], 'your pick')

    def test_cast_and_site_are_searched_together(self):
        ids, notes, _ = self.find(cast=['Jane Doe'], sites=['good.studio'])
        self.assertEqual(ids, ['s-mine'])
        self.assertIn('performer + studio', notes)
        self.assertEqual(self.queries[0]['studios']['value'], ['st-1'])
        self.assertEqual(self.queries[0]['performers']['value'], ['p-jane'])

    def test_a_typed_search_is_filtered_too(self):
        ids, _, _ = self.find(sites=['good.studio'], query='anything')
        self.assertEqual(ids, ['s-mine'])

    def test_unlinked_site_goes_by_name(self):
        ids, _, _ = self.find(sites=['Other Studio'])
        self.assertEqual(sorted(ids), ['s-aka', 's-other'])


if __name__ == '__main__':
    unittest.main()
